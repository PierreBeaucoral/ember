"""Browser tests: the real page against a real server, in a throwaway home.

Run:  python -m pip install -r tests/requirements-browser.txt && python -m playwright install chromium webkit
      python -m pytest -q tests/test_browser.py
Skipped when Playwright is not installed. EMBER_BROWSERS picks the engines
(default "chromium"; CI also runs "webkit" for the narrow-layout checks).
Each test reproduces a failure the 2026-11-26 diagnostic found by hand:
lost review edits, the wrong folder after a Home refresh, long plan items.
"""
import json
import re
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parent.parent
BROWSERS = os.environ.get("EMBER_BROWSERS", "chromium").split(",")


def png(w, h):
    """A plain grey PNG, stdlib only."""
    raw = b"".join(b"\0" + b"\x80\x80\x80" * w for _ in range(h))
    chunk = lambda t, d: (struct.pack(">I", len(d)) + t + d
                          + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def transcript(cwd, title, minutes_ago):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 60 * minutes_ago))
    return "\n".join(json.dumps(r) for r in [
        {"type": "user", "uuid": "u1", "timestamp": ts, "cwd": str(cwd), "sessionId": title,
         "message": {"role": "user", "content": title}},
        {"type": "assistant", "requestId": "r1", "timestamp": ts, "cwd": str(cwd),
         "message": {"role": "assistant", "model": "claude-sonnet-5-5",
                     "content": [{"type": "text", "text": "Done with " + title}],
                     "usage": {"input_tokens": 10, "output_tokens": 20,
                               "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}},
    ]) + "\n"


def serve(setup=None, projects=("Alpha", "Beta")):
    """A server on a free port with two projects (Alpha newest; `projects` renames them), a fake claude
    a fake codex (tests/fake_codex.py) and a fake opencode (tests/fake_opencode.py). setup(home) may add more and return
    extra details. A generator: yields the details, stops the server when resumed."""
    home = Path(tempfile.mkdtemp(prefix="ember-browser-")).resolve()
    claude = home / ".claude"
    for i, name in enumerate(projects):
        cwd = home / name
        (cwd / ".claude").mkdir(parents=True)
        proj = claude / "projects" / str(cwd).replace("/", "-")
        proj.mkdir(parents=True)
        f = proj / f"0000000{i}-0000-4000-8000-000000000000.jsonl"
        f.write_text(transcript(cwd, name.lower() + " chat", 120 + i))
        os.utime(f, (time.time() - 60 * (120 + i),) * 2)
    fake = home / "bin" / "claude"
    fake.parent.mkdir()
    # headless runs (-p) go to the stream-json stand-in; a terminal gets the line and waits
    fake.write_text(f'#!/bin/sh\ncase " $* " in *" -p "*) exec "{sys.executable}" "{ROOT / "tests" / "fake_claude_headless.py"}" "$@";; esac\n'
                    'echo "FAKE-CLAUDE cwd=$PWD"\nsleep 60\n')
    fake.chmod(0o755)
    codex = home / "bin" / "codex"
    codex.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "fake_codex.py"}" "$@"\n')
    codex.chmod(0o755)
    pi = home / "bin" / "pi"          # optional terminal agent: records where and with what it ran
    pi.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" "$@" > "$HOME/pi-ran.txt"\necho FAKE-PI\nsleep 60\n')
    pi.chmod(0o755)
    markitdown = home / "bin" / "markitdown"            # document preview's converter
    markitdown.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "fake_markitdown.py"}" "$@"\n')
    markitdown.chmod(0o755)
    opencode = home / "bin" / "opencode"
    opencode.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "fake_opencode.py"}" "$@"\n')
    opencode.chmod(0o755)
    extra = setup(home) if setup else {}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "AppData"),
               XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local" / "share"),
               CLAUDE_ROOT=str(claude),
               CLAUDE_BIN=str(fake), CODEX_BIN=str(codex), PI_BIN=str(pi), MARKITDOWN_BIN=str(markitdown),
               OPENCODE_BIN=str(opencode), LMS_BIN=str(ROOT / "tests" / "fake_lms.py"),
               FAKE_LMS_STATE=str(home / "lms.json"), FAKE_CODEX_STORE=str(home / "codex-threads.json"),
               CDL_UPDATES="0", CDL_IMPROVE="0", CDL_NO_OPEN="1", CDL_VIZ_DIR=str(home / "viz"))
    p = subprocess.Popen([sys.executable, "-B", str(ROOT / "server.py"), "--port", str(port)],
                         env=env, cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    token = None
    for _ in range(100):
        tok = next(home.rglob("claude-devtools/token"), None)
        if tok and tok.read_text().strip():
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
                token = tok.read_text().strip()
                break
            except OSError:
                pass
        time.sleep(0.1)
    if not token:
        p.kill()
        pytest.fail("server did not start: " + p.stderr.read().decode()[-2000:])
    yield {"home": home, "url": f"http://127.0.0.1:{port}", "token": token, "env": env, **extra}
    p.terminate()
    p.wait(timeout=10)


@pytest.fixture
def ember():                    # a fresh home per test: no state leaks between engines
    yield from serve()


@pytest.fixture(params=BROWSERS)
def page(request, ember):
    yield from _page(request.param, ember)


_PW = {}          # one Playwright driver, and one browser per engine, for the whole run


def browser(engine):
    """The run's browser for `engine`, started on first use (conftest.py stops them at the end).
    Each test still gets its own context (_page), server and home."""
    if "pw" not in _PW:
        _PW["pw"] = sync_api.sync_playwright().start()
    b = _PW.get(engine)
    if b is None or not b.is_connected():          # a crashed browser is not shared on
        b = _PW[engine] = getattr(_PW["pw"], engine).launch()
    return b


def stop_browsers():
    pw = _PW.pop("pw", None)
    for b in _PW.values():
        b.close()
    _PW.clear()
    if pw:
        pw.stop()


def missing_addons(ember):
    """What the page's missingIds() gives for this home (index.html: not installed, not an agent,
    sorted, joined): the launch-time add-ons dialog stays shut for exactly this set."""
    req = urllib.request.Request(ember["url"] + "/api/addons", headers={"X-Devtools-Token": ember["token"]})
    addons = json.loads(urllib.request.urlopen(req, timeout=30).read())["addons"]
    return ",".join(sorted(a["id"] for a in addons if not a.get("installed") and not a.get("agent")))


def _page(engine, ember):
    ctx = browser(engine).new_context(viewport={"width": 1440, "height": 900})
    # before the page's own script, and only while unset (a value a test or the page writes stays):
    # full mode, the tour seen, and the launch-time add-ons dialog silenced for this home's missing set
    seed = {"ember-simple": "0", "ember-tour-seen": "1", "cdl-addons-quiet": missing_addons(ember)}
    ctx.add_init_script("(s => { try { for (const k in s) if (localStorage.getItem(k) === null) localStorage.setItem(k, s[k]); }"
                        " catch (e) {} })(%s)" % json.dumps(seed))       # (about:blank has no localStorage)
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    try:
        pg.goto(ember["url"] + "/launch?k=" + ember["token"])
        pg.evaluate("setLayout('home')")
        pg.wait_for_selector("#hfolder")
        yield pg
    finally:
        ctx.close()
    assert not errors, errors


def test_home_refresh_keeps_the_chosen_folder_focus_and_options(page, ember):
    sel = page.locator("#hfolder")
    beta = [o for o in sel.locator("option").all() if o.inner_text() == "Beta"][0].get_attribute("value")
    sel.select_option(beta)
    page.locator("#hopts summary").click()
    page.evaluate("loadHome()")
    page.wait_for_timeout(200)
    assert page.evaluate("document.activeElement.matches('#hopts > summary')")
    sel.focus()
    page.evaluate("loadHome()")                     # the 30 s refresh
    page.evaluate("refreshUsage()")                 # the usage refresh re-renders Home too
    page.wait_for_timeout(300)
    assert sel.input_value() == beta
    assert page.evaluate("document.activeElement.id") == "hfolder"
    assert page.locator("#hopts").get_attribute("open") is not None
    assert str(ember["home"] / "Beta") in page.locator("#hwhere").inner_text()


def test_new_chat_starts_in_the_folder_shown(page, ember):
    sel = page.locator("#hfolder")
    beta = [o for o in sel.locator("option").all() if o.inner_text() == "Beta"][0].get_attribute("value")
    sel.select_option(beta)
    page.evaluate("loadHome()")
    page.wait_for_timeout(200)
    page.locator("[data-act=new]").click()
    page.wait_for_function("() => [...TM.terms.values()].some(t => t.cwd || t.label)", timeout=5000)
    terms = page.evaluate("api('/api/term/list')")
    cwds = [t.get("cwd") for t in (terms.get("terms") if isinstance(terms, dict) else terms)]
    assert str(ember["home"] / "Beta") in cwds


def test_plan_ticks_a_long_item(page, ember):
    plan = ember["home"] / "Beta" / ".claude" / "plan.md"
    long = "- [ ] " + "a long checklist item " * 25
    plan.write_text("# Plan\n" + long + "\n")
    page.evaluate("setLayout('workspace'); setRight(true); inspMark('plan')")
    page.evaluate(f"setPlanProject({json.dumps(str(plan.parent.parent))})")
    row = page.locator(".plan-task").first
    row.wait_for()
    row.click()
    page.wait_for_function("() => document.querySelector('.plan-task.done')", timeout=5000)
    assert plan.read_text() == "# Plan\n" + long.replace("[ ]", "[x]", 1) + "\n"


def _open_figure(page, ember, name):
    fig = ember["home"] / "Beta" / name
    fig.write_bytes(png(240, 120))
    page.evaluate("setLayout('workspace'); setRight(true)")
    page.evaluate(f"openReview({json.dumps(str(fig))})")
    page.wait_for_selector("#reviewview", state="visible")
    page.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth > 0")
    return fig


def test_an_edit_during_a_slow_save_is_saved_before_close(page, ember):
    fig = _open_figure(page, ember, "slow.png")
    slow = {"n": 0}

    def delay_first(route):
        slow["n"] += 1
        if slow["n"] == 1:
            time.sleep(1.5)                         # the first save is in flight...
        route.continue_()
    page.route("**/api/review", lambda r: delay_first(r) if r.request.method == "POST" else r.continue_())
    page.locator("#rvlayer").click()
    ta = page.locator("#rvlist textarea").first
    ta.type("first")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saving…'", timeout=5000)
    ta.type(" second")                              # ...while this edit is typed
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden", timeout=10000)
    saved = json.loads((fig.parent / ".review" / "slow.png.json").read_text())
    assert saved["comments"][0]["text"] == "first second"


def test_a_failed_save_keeps_the_review_open_and_does_not_send(page, ember):
    _open_figure(page, ember, "fail.png")
    page.route("**/api/review", lambda r: r.fulfill(status=500, body='{"error":"disk full"}')
               if r.request.method == "POST" else r.continue_())
    page.locator("#rvlayer").click()
    page.locator("#rvlist textarea").first.type("keep me")
    n_terms = page.evaluate("TM.terms.size")
    page.locator("#rvsend").click()
    page.wait_for_function("() => $('#rvsaved').textContent === 'not saved'", timeout=5000)
    page.locator("#rvclose").click()
    page.wait_for_timeout(300)
    assert page.locator("#reviewview").is_visible()
    assert page.locator("#rvlist textarea").first.input_value() == "keep me"
    assert page.evaluate("TM.terms.size") == n_terms


def test_two_tabs_on_one_review_conflict_instead_of_overwriting(page, ember):
    fig = _open_figure(page, ember, "shared.png")
    other = page.context.new_page()
    other.goto(ember["url"] + "/")
    other.evaluate("setLayout('workspace'); setRight(true)")
    other.evaluate(f"openReview({json.dumps(str(fig))})")
    other.wait_for_selector("#reviewview", state="visible")
    other.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth > 0")
    page.locator("#rvlayer").click()
    page.locator("#rvlist textarea").first.type("from tab one")
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    other.locator("#rvlayer").click()
    other.locator("#rvlist textarea").first.type("from tab two")
    other.locator("#rvclose").click()
    other.wait_for_function("() => $('#rvsaved').textContent === 'not saved'", timeout=5000)
    saved = json.loads((fig.parent / ".review" / "shared.png.json").read_text())
    assert [c["text"] for c in saved["comments"]] == ["from tab one"]     # not overwritten
    assert other.locator("#rvlist textarea").first.input_value() == "from tab two"
    other.get_by_role("button", name="Close without saving").click()
    other.wait_for_selector("#reviewview", state="hidden")


def open_brief_sheet(page):
    """The New task sheet (folder, agent, model, brief): ⋯ → New task with a brief… (+ is a new chat)."""
    page.locator("#tkWsMore").click()
    page.locator("#menu [role=menuitem]", has_text="New task with a brief").click()
    page.wait_for_selector("#tknew", state="visible")


def _new_task(page, folder, agent, brief):
    page.evaluate("setLayout('task')")
    if not page.locator("#tkWsMore").is_visible():                    # compact: the list is folded
        page.locator("#tkListToggle").click()
    open_brief_sheet(page)
    page.locator("#tknpath").fill(str(folder))
    page.locator("#tknagent").select_option(agent)
    page.locator("#tknbrief").fill(brief)
    assert str(folder) in page.locator("#tknwhere").inner_text()       # shown before launch
    page.locator("#tkngo").click()
    page.wait_for_selector("#tknew", state="hidden")


# ---- helpers the browser test files share

def git(repo, *a):
    return subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def git_repo(repo):
    """`repo` (made if needed) as a Git repository with everything in it committed."""
    Path(repo).mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q"); git(repo, "config", "user.email", "t@t"); git(repo, "config", "user.name", "t")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "start")


def show_task_list(page):
    if not page.locator("#tklist").is_visible():                       # Conversation: the list is a drawer behind ☰
        page.locator("#tkListToggle").click()


def send(page, text):
    page.locator("#tktext").fill(text)
    page.locator("#tktext").press("Enter")


def settled(page, n, timeout=30000):
    page.wait_for_function(f"() => THR.th && THR.th.runs.length >= {n} && THR.th.runs.every(r => r.status !== 'running')",
                           timeout=timeout)


def thread_task(page, folder, text="hello", stay_in_panes=False):
    """A Codex thread task in `folder` whose first message is `text` (the fake Codex runs @write lines),
    once its run has ended; then on the task screen, unless it stays in the Session pane it started in."""
    page.evaluate("setLayout('panes')")
    page.evaluate("tkDraftChat('codex', %s)" % json.dumps(str(folder)))
    send(page, text)
    page.wait_for_function("t => tkThreadOn() && $('#tkconv').textContent.includes(t) && THR.th.runs.length"
                           " && THR.th.runs.every(r => r.status !== 'running')", arg=text.split("\n")[0], timeout=20000)
    if not stay_in_panes:
        page.evaluate("setLayout('task')")
        page.wait_for_function("() => state.layout === 'task' && TK.cur && !TK.inPane")


def pin(page, fx=0.5, fy=0.5):
    """A click on the review's marks layer at a fraction of its box: a new pin there."""
    box = page.locator("#rvlayer").bounding_box()
    page.mouse.click(box["x"] + box["width"] * fx, box["y"] + box["height"] * fy)


def mcp_run(ember, **body):
    """POST /api/mcp/run as an agent does (ember_mcp.py): its own token, from the MCP config Ember
    wrote for the Codex run started before."""
    cfg = next(ember["home"].rglob("mcp/codex-*.json"))
    env = json.loads(cfg.read_text())["mcpServers"]["ember"]["env"]
    req = urllib.request.Request(ember["url"] + "/api/mcp/run", method="POST",
                                 data=json.dumps(dict(body, task=env["EMBER_TASK"])).encode(),
                                 headers={"Content-Type": "application/json", "X-Ember-Run-Token": env["EMBER_RUN_TOKEN"]})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def test_a_codex_task_in_a_plain_folder_asks_then_answers_and_reviews(page, ember):
    folder = ember["home"] / "Notes"
    folder.mkdir()
    (folder / "draft.md").write_text("old line\n")
    _new_task(page, folder, "codex", "please run the tests")
    ask = page.locator(".tkask")
    ask.wait_for(timeout=10000)
    assert "make test" in ask.inner_text()
    assert page.locator("#tkgroups").inner_text().startswith("NEEDS ATTENTION") or \
        "Needs attention" in page.locator("#tkgroups").inner_text()
    page.get_by_role("button", name="Allow", exact=True).click()
    page.wait_for_function("() => /echo: please run the tests/.test($('#tkconv').textContent)", timeout=10000)
    # the answered card goes on the next refresh, which can land just after the reply (v2.5.0 tag CI, chromium)
    page.wait_for_function("() => !document.querySelector('.tkask')", timeout=5000)
    # the plain folder was copied when the task started: an edit shows up in Review changes
    (folder / "draft.md").write_text("new line\n")
    page.evaluate("tkSummary()")
    page.wait_for_function("() => /1 file changed/.test($('#tksum').textContent)")
    page.locator("#tkReview").click()
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('docked')")
    page.wait_for_function("() => /draft.md/.test($('#gdfiles').textContent)")
    assert page.locator("#gdclose").is_visible()                     # Changes (desk · p4): the way back sits above the file list
    page.locator("#gdclose").click()
    page.wait_for_function("() => document.activeElement.id === 'tkReview'")      # the dialog's async "close" moves it
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_the_compact_task_screen_uses_a_list_toggle_and_a_review_drawer(page, ember):
    page.set_viewport_size({"width": 900, "height": 600})
    _new_task(page, ember["home"] / "Beta", "codex", "say hi")
    page.wait_for_function("() => /echo: say hi/.test($('#tkconv').textContent)", timeout=10000)
    assert not page.locator("#tklist").is_visible()
    page.locator("#tkListToggle").click()
    assert page.locator("#tklist").is_visible()
    page.keyboard.press("Escape")
    assert not page.locator("#tklist").is_visible()
    assert page.evaluate("document.activeElement.id") == "tkListToggle"
    page.locator("#tkReview").click()
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('drawer')")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !$('#gd').open")
    page.wait_for_function("() => document.activeElement.id === 'tkReview'")      # the dialog's async "close" moves it
    assert page.locator("#tkcomposer").is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for w in (900, 1024, 1440):                                       # no overflow at any width
        page.set_viewport_size({"width": w, "height": 768})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), w


def test_a_claude_task_links_its_new_session_and_everything_stays_reachable(page, ember):
    _new_task(page, ember["home"] / "Beta", "claude", "fix the labels")
    page.wait_for_function("() => TK.cur && TK.cur.sessions.length === 1", timeout=10000)
    s = page.evaluate("TK.cur.sessions[0]")
    assert s["provider"] == "claude" and s["root"].endswith(".claude")
    terms = page.evaluate("api('/api/term/list')")
    assert str(ember["home"] / "Beta") in [t.get("cwd") for t in terms]
    # every pane is one step away from the task screen
    page.locator("#tkMore").click()
    page.get_by_role("menuitem", name="Plan").click()
    page.wait_for_function("() => state.layout === 'workspace'")
    assert page.locator("#cell-plan").is_visible()
    for layout in ("panes", "task", "home", "workspace"):
        page.evaluate(f"setLayout('{layout}')")
    page.keyboard.press("Meta+k" if sys.platform == "darwin" else "Control+k")
    page.wait_for_function("() => $('#cp').open", timeout=3000)           # the command palette


def test_review_comments_go_to_the_tasks_own_agent_and_resizing_keeps_review_usable(page, ember):
    folder = ember["home"] / "Doc"
    folder.mkdir()
    (folder / "a.md").write_text("one\n")
    _new_task(page, folder, "codex", "edit a")
    page.wait_for_function("() => /echo: edit a/.test($('#tkconv').textContent)", timeout=10000)
    (folder / "a.md").write_text("two\n")
    page.locator("#tkReview").click()
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('docked')")
    assert page.locator("#gdsend").inner_text() == "Add to the message to Codex"
    page.set_viewport_size({"width": 900, "height": 700})            # crossing the breakpoint
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('drawer')")
    page.locator(".gdl code").last.click()
    page.locator("#gdtext").fill("say two, not 2")
    page.locator("#gdtext").press("Control+Enter")
    page.locator("#gdsend").click()
    page.wait_for_function("() => !$('#gd').open")
    assert "say two, not 2" in page.locator("#tktext").input_value()
    page.wait_for_function("() => document.activeElement.id === 'tktext'")   # after the async "close"


def png_with_box(w, h, box=None):
    """A white PNG, with an optional black box (x0, y0, x1, y1)."""
    rows = []
    for y in range(h):
        row = bytearray(b"\0")
        for x in range(w):
            ink = box and box[0] <= x < box[2] and box[1] <= y < box[3]
            row += b"\0\0\0" if ink else b"\xff\xff\xff"
        rows.append(bytes(row))
    chunk = lambda t, d: (struct.pack(">I", len(d)) + t + d
                          + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


def test_compare_shows_the_reviewed_figure_and_the_pixels_that_changed(page, ember):
    fig = ember["home"] / "Beta" / "chart.png"
    fig.write_bytes(png_with_box(100, 50))
    page.evaluate("setLayout('workspace'); setRight(true)")
    page.evaluate(f"openReview({json.dumps(str(fig))})")
    page.wait_for_selector("#reviewview", state="visible")
    assert page.locator("#rvcmp").is_hidden()                     # nothing to compare yet
    page.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth > 0")
    page.locator("#rvlayer").click()
    page.locator("#rvlist textarea").first.type("add a bar")
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    fig.write_bytes(png_with_box(100, 50, (10, 10, 20, 20)))      # the agent re-renders: 100 new pixels
    page.evaluate(f"openReview({json.dumps(str(fig))})")
    page.wait_for_selector("#rvcmp", state="visible")
    page.get_by_role("button", name="Difference").click()
    page.wait_for_function("() => /100 pixels differ/.test($('#rvcmpinfo').textContent)", timeout=10000)
    assert page.locator("#rvlayer .rvmark").count() == 1          # the comment is still there
    page.get_by_role("button", name="Before").click()
    assert "reviewed" in page.locator("#rvimg").get_attribute("src")
    # different sizes are said, not silently stretched
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    fig.write_bytes(png_with_box(120, 50))
    page.evaluate(f"openReview({json.dumps(str(fig))})")
    page.get_by_role("button", name="Difference").click()
    page.wait_for_function("() => /Sizes differ \\(before 100×50, now 120×50\\)/.test($('#rvcmpinfo').textContent)")


def test_handoff_from_codex_to_claude_starts_a_linked_session_and_the_original_resumes(page, ember):
    folder = ember["home"] / "Beta"
    _new_task(page, folder, "codex", "draft the summary")
    page.wait_for_function("() => /echo: draft the summary/.test($('#tkconv').textContent)", timeout=10000)
    page.locator("#tkMore").click()
    page.get_by_role("menuitem", name="Hand over to Claude Code…").click()
    page.wait_for_selector("#tkhand", state="visible")
    text = page.locator("#tkhtext").input_value()
    assert "draft the summary" in text and "Codex session" in text and "echo: draft the summary" in text
    assert "Not sent yet" not in text                                          # nothing was waiting
    page.locator("#tkhtext").fill(text + "\nAlso: keep it under 200 words.")   # the person edits it
    page.locator("#tkhgo").click()
    page.wait_for_selector("#tkhand", state="hidden", timeout=10000)
    page.wait_for_function("() => TK.cur && TK.cur.sessions.length === 2")
    assert [x["provider"] for x in page.evaluate("TK.cur.sessions")] == ["codex", "claude"]
    assert "Claude Code" in page.locator("#tkmeta").inner_text()
    # the original is still there: pick it and send, Codex resumes it natively
    messages = re.compile(r"/api/task/messages\?provider=codex&")
    held = []
    page.route(messages, lambda route: held.append(route), times=1)
    page.locator("#tkMore").click()
    with page.expect_request(messages):
        page.get_by_role("menuitemradio", name=re.compile("Codex session")).click()
    page.locator("#tktext").fill("one more line")
    # Finish loading the old messages while the person is typing the next one.
    held[0].continue_()
    page.wait_for_function("() => /echo: draft the summary/.test($('#tkconv').textContent)")
    assert page.evaluate("document.activeElement.id") == "tktext"
    page.keyboard.press("Enter")
    page.wait_for_function("() => /echo: one more line/.test($('#tkconv').textContent)", timeout=10000)


def test_an_opencode_task_asks_answers_labels_its_local_model_and_hands_over(page, ember):
    folder = ember["home"] / "Notes"
    folder.mkdir()
    _new_task(page, folder, "opencode", "please run the tests")
    ask = page.locator(".tkask")
    ask.wait_for(timeout=10000)
    assert "OpenCode asks to run a command" in ask.inner_text() and "make test" in ask.inner_text()
    page.wait_for_function("() => /Needs attention/i.test($('#tkgroups').textContent)")
    page.get_by_role("button", name="Allow", exact=True).click()
    page.wait_for_function("() => /echo: please run the tests/.test($('#tkconv').textContent)", timeout=10000)
    # the answered card goes on the next refresh, which can land just after the reply (v2.5.0 tag CI, chromium)
    page.wait_for_function("() => !document.querySelector('.tkask')", timeout=5000)
    page.wait_for_function("() => /OpenCode · ollama\\/qwen-fake · local/.test($('#tkmeta').textContent)")
    page.locator("#tktext").fill("one more line")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /echo: one more line/.test($('#tkconv').textContent)", timeout=10000)
    page.locator("#tktext").fill("run it again")                     # Stop while it waits for an answer
    page.locator("#tktext").press("Enter")
    page.locator(".tkask").wait_for(timeout=10000)
    page.locator("#tkstop").click()
    page.wait_for_function("() => /stopped/.test($('#tkconv').textContent) && !$('.tkask')", timeout=10000)
    assert page.locator("#tkstop").is_hidden()
    page.locator("#tkMore").click()                                   # every other agent is offered
    assert page.get_by_role("menuitem", name="Hand over to Claude Code…").is_visible()
    page.get_by_role("menuitem", name="Hand over to Codex…").click()
    page.wait_for_selector("#tkhand", state="visible")
    assert "OpenCode session" in page.locator("#tkhtext").input_value()
    page.locator("#tkhgo").click()
    page.wait_for_selector("#tkhand", state="hidden", timeout=10000)
    page.wait_for_function("() => TK.cur && TK.cur.sessions.length === 2")
    assert [x["provider"] for x in page.evaluate("TK.cur.sessions")] == ["opencode", "codex"]


def test_a_failed_handoff_keeps_the_edited_text(page, ember):
    _new_task(page, ember["home"] / "Beta", "codex", "first")
    page.wait_for_function("() => /echo: first/.test($('#tkconv').textContent)", timeout=10000)
    page.route("**/api/term/start", lambda r: r.fulfill(status=500, body='{"error":"no claude"}'))
    page.locator("#tkMore").click()
    page.get_by_role("menuitem", name="Hand over to Claude Code…").click()
    page.locator("#tkhtext").fill("my careful edit")
    page.locator("#tkhgo").click()
    page.wait_for_timeout(1000)
    assert page.locator("#tkhand").is_visible()
    assert page.locator("#tkhtext").input_value() == "my careful edit"


SHOTS = os.environ.get("EMBER_SHOTS")              # a folder: save the drawer screenshots there
RECT = ("sel => { const r = document.querySelector(sel).getBoundingClientRect(); "
        "return {l: r.left, r: r.right, t: r.top, b: r.bottom, w: r.width}; }")
NO_OVERFLOW = "() => document.documentElement.scrollWidth <= innerWidth"


def test_the_narrow_inspector_is_a_drawer_over_a_full_width_conversation(page, ember, request):
    slug = str(ember["home"] / "Alpha").replace("/", "-")
    page.evaluate("setLayout('workspace')")
    page.evaluate(f"openSession({json.dumps(slug)}, '00000000-0000-4000-8000-000000000000')")
    page.wait_for_function("() => /Done with alpha chat/.test($('#main').textContent)")
    page.evaluate("openTerm('shell', {label: 'shell'})")       # a live terminal under the drawer
    page.wait_for_selector("#termbody .xterm")
    rect = lambda sel: page.evaluate(RECT, sel)
    for w, h in ((900, 600), (1024, 768)):
        page.set_viewport_size({"width": w, "height": h})
        page.wait_for_function("() => $('#workspace').classList.contains('noright')")
        page.keyboard.press("Control+1")                         # the opener: the transcript
        assert page.evaluate("document.activeElement.id") == "main"
        col = rect("#colL")["w"]
        assert rect("#main")["w"] >= 0.9 * col
        assert page.evaluate(NO_OVERFLOW)
        if SHOTS:
            page.screenshot(path=f"{SHOTS}/drawer-{w}-closed-{request.node.callspec.id}.png")
        page.keyboard.press("Control+0")                         # open the drawer
        page.wait_for_function("() => $('#workspace').classList.contains('drawer')")
        assert page.evaluate("document.activeElement.closest('#insptabs') !== null")
        assert rect("#main")["w"] >= 0.9 * col and rect("#colL")["w"] == col   # not squeezed
        ws, insp = rect("#workspace"), rect("#colR")
        assert (insp["r"], insp["t"], insp["b"]) == (ws["r"], ws["t"], ws["b"]) and insp["l"] > ws["l"]
        assert page.evaluate(NO_OVERFLOW)
        if SHOTS:
            page.screenshot(path=f"{SHOTS}/drawer-{w}-open-{request.node.callspec.id}.png")
        for _ in range(12):                                      # Tab stays out of the covered conversation
            page.keyboard.press("Tab")
            assert page.evaluate("!document.activeElement.closest('#colL')")
        page.locator('#insptabs [aria-selected="true"]').focus()  # the inspector tabs work by keyboard
        page.keyboard.press("Home")
        page.keyboard.press("ArrowRight")
        assert page.evaluate("INSP") == "usage"
        assert page.locator("#cell-usage").is_visible()
        page.keyboard.press("Escape")                            # Esc closes, focus goes back
        page.wait_for_function("() => $('#workspace').classList.contains('noright')")
        assert page.evaluate("!$('#workspace').classList.contains('drawer') && !$('#colL').inert")
        assert page.evaluate("document.activeElement.id") == "main"
        page.keyboard.press("Control+0")                         # Ctrl+2 from the drawer: the terminal
        page.wait_for_function("() => $('#workspace').classList.contains('drawer')")
        page.keyboard.press("Control+2")
        assert page.evaluate("$('#workspace').classList.contains('noright')")
        assert page.evaluate("document.activeElement.closest('#cell-term') !== null")
        page.keyboard.press("Meta+k" if sys.platform == "darwin" else "Control+k")
        page.wait_for_function("() => $('#cp').open", timeout=3000)   # the palette opens it too
        page.keyboard.type("Show the inspector")
        page.keyboard.press("Enter")
        page.wait_for_function("() => $('#workspace').classList.contains('drawer')")
        page.mouse.click(rect("#colL")["l"] + 40, rect("#colL")["t"] + 100)   # a click beside closes it
        page.wait_for_function("() => $('#workspace').classList.contains('noright')")
    page.evaluate("toggleMax('cell-main')")                    # a maximized transcript gives way
    page.keyboard.press("Control+0")
    assert page.evaluate("!maxedCell") and page.locator("#colR").is_visible()
    page.locator("#usagebody").focus()
    page.keyboard.press("Meta+Shift+m" if sys.platform == "darwin" else "Control+Shift+m")
    assert page.evaluate("maxedCell") == "cell-usage"            # a pane maximized in the drawer...
    page.keyboard.press("Escape")                                # ...restores first, the drawer stays
    assert page.evaluate("!maxedCell && $('#workspace').classList.contains('drawer')")
    box = rect("#colR")                                          # a drag out of the drawer keeps it
    page.mouse.move(box["l"] + 60, box["t"] + 150)
    page.mouse.down()
    page.mouse.move(rect("#colL")["l"] + 40, box["t"] + 150)
    page.mouse.up()
    assert page.evaluate("$('#workspace').classList.contains('drawer')")
    page.evaluate("setLayout('home')")                           # leaving the Workspace closes it
    page.evaluate("setLayout('workspace')")
    assert page.evaluate("$('#workspace').classList.contains('noright') && !$('#colL').inert")
    page.keyboard.press("Control+0")                             # widening with it open: beside again
    page.set_viewport_size({"width": 1440, "height": 900})       # wide: beside, as before
    page.wait_for_function("() => !$('#workspace').classList.contains('drawer')")
    assert page.evaluate("!$('#workspace').classList.contains('noright') && !$('#colL').inert")
    assert page.evaluate("getComputedStyle($('#colR')).position") == "static"
    assert rect("#colL")["r"] <= rect("#colR")["l"]
    page.set_viewport_size({"width": 900, "height": 600})       # a window that loads narrow
    page.reload()
    page.wait_for_function("() => typeof AD !== 'undefined'")
    page.evaluate("setLayout('workspace')")
    assert page.evaluate("$('#workspace').classList.contains('noright')")
    page.keyboard.press("Control+0")
    page.wait_for_function("() => $('#workspace').classList.contains('drawer')")
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement.id") == "main"   # no opener: the transcript


def test_one_agent_is_enough_and_the_others_are_offered_once(page, ember):
    page.evaluate("setLayout('home')")
    page.evaluate("AD.list.forEach(a => { if(a.agent) a.installed = a.id === 'agent-codex'; }); renderHome()")
    card = page.locator("#hagents")
    assert "OpenCode and Pi" in card.inner_text()
    page.get_by_role("button", name="Install OpenCode…").click()
    page.wait_for_function("() => $('#addons').open && AD.picked.has('agent-opencode') && AD.picked.size === 1")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Not now").click()
    assert card.count() == 0
    page.reload()
    page.evaluate("setLayout('home')")
    page.wait_for_selector("#hfolder")
    assert page.locator("#hagents").count() == 0                     # dismissed for good
    # Codex only: setup counts it, and New task starts with Codex picked
    page.wait_for_function("() => SETUP")                              # the setup facts have loaded
    page.evaluate("SETUP.claude = false; AD.list.forEach(a => { if(a.agent) a.installed = a.id === 'agent-codex'; })")
    assert page.evaluate("setupSteps(SETUP)[0].text") == "Codex is installed"
    page.evaluate("openNewTask()")
    page.wait_for_selector("#tknew", state="visible")
    assert page.locator("#tknagent").input_value() == "codex"


def test_usage_shows_claude_and_codex_and_the_meter_follows_the_agent(page, ember):
    page.evaluate("setLayout('workspace'); setRight(true); inspMark('usage'); refreshUsage()")
    page.wait_for_function("() => /once you start a Codex task/.test($('#usagebody').textContent)", timeout=10000)
    _new_task(page, ember["home"] / "Beta", "codex", "hi")             # Codex now used in Ember
    page.wait_for_function("() => /echo: hi/.test($('#tkconv').textContent)", timeout=10000)
    page.evaluate("refreshUsage()")
    page.wait_for_function("() => /Codex · plus/.test($('#usagebody').textContent)", timeout=10000)
    body = page.locator("#usagebody").inner_text()
    assert "Claude Code" in body and "5-hour limit" in body and "60%" in body and "7-day limit" in body
    page.wait_for_function("() => $('#tnUsageT').textContent === 'Codex 5h 60%'")   # the task's agent
    page.evaluate("setLayout('workspace')")
    assert not page.locator("#tnUsageT").inner_text().startswith("Codex")


# ---- Phase 5: the same flow in a plain folder and in a Git repo. The agent is the fake Codex
# making real edits ("@write"); Ember's side is real: task, Review changes, a line comment into
# the composer, a second turn, handoff. One kind of work: the flow never depended on the kind
# (research, software and docs ran the same steps); docs keeps a file in a subfolder.
@pytest.mark.parametrize("kind", ["plain", "git"])
def test_the_same_task_flow_in_a_plain_folder_and_in_a_git_repo(page, ember, kind):
    brief, target, new = "Fix the install page for macOS", "docs/index.md", "# Install\\n\\nRun ./install.sh on macOS.\\n"
    folder = ember["home"] / f"docs-{kind}"
    files = {target: "# Install\n\nRun setup.exe\n"}
    (folder / "docs").mkdir(parents=True)
    (folder / target).write_text(files[target])
    if kind == "git":
        git_repo(folder)
    _new_task(page, folder, "codex", f"{brief}\n@write {target}: {new}")
    page.wait_for_function(f"() => /echo: {brief}/.test($('#tkconv').textContent)", timeout=10000)
    assert (folder / target).read_text() != files[target]                 # the agent changed it
    page.evaluate("tkSummary()")
    page.wait_for_function("() => /1 file changed/.test($('#tksum').textContent)")
    page.locator("#tkReview").click()
    page.wait_for_function(f"() => $('#gd').open && $('#gdfiles').textContent.includes({json.dumps(target)})")
    page.locator(".gdl code").last.click()
    page.locator("#gdtext").fill("keep a comment explaining why")
    page.locator("#gdtext").press("Control+Enter")
    page.locator("#gdsend").click()
    page.wait_for_function("() => document.activeElement.id === 'tktext'")
    page.locator("#tktext").press("Enter")                               # the review goes to Codex
    page.wait_for_function("() => /keep a comment explaining why/.test($('#tkconv').textContent)", timeout=10000)
    page.locator("#tkMore").click()
    page.get_by_role("menuitem", name="Hand over to Claude Code…").click()
    page.wait_for_function("() => $('#tkhand').open && $('#tkhtext').value.length > 0")
    draft = page.locator("#tkhtext").input_value()
    assert brief in draft and target in draft and "Codex session" in draft
    page.locator("#tkhclose").click()


def _pi_ran(ember):
    f = ember["home"] / "pi-ran.txt"
    for _ in range(50):
        if f.exists() and f.read_text().strip():
            return f.read_text().splitlines()
        time.sleep(0.1)
    pytest.fail("the fake pi never ran")


def test_pi_is_offered_only_when_installed_and_starts_in_the_chosen_folder(page, ember):
    page.evaluate("setLayout('workspace')")
    page.locator("#sbConsole").click()                          # the terminal lives in the console drawer
    page.locator("#btnPi").click()
    page.get_by_role("menuitem", name="Alpha").click()
    page.wait_for_function("() => [...TM.terms.values()].some(t => t.kind === 'pi' && t.id)", timeout=5000)
    assert _pi_ran(ember) == [str(ember["home"] / "Alpha")]
    assert page.locator("#tknagent option[value=pi]").count() == 1
    # the palette entry opens the folder menu, also in simple mode where + pi is hidden
    for simple in ("false", "true"):
        (ember["home"] / "pi-ran.txt").unlink()
        page.evaluate(f"document.body.classList.toggle('simple', {simple})")
        page.evaluate("openPalette()")
        page.keyboard.type("New Pi terminal")
        page.keyboard.press("Enter")
        page.wait_for_selector("#menu")
        box = page.locator("#menu").bounding_box()
        assert box["width"] > 0 and box["y"] > 0
        page.get_by_role("menuitem", name="Beta").click()
        assert _pi_ran(ember) == [str(ember["home"] / "Beta")]
    page.evaluate("document.body.classList.remove('simple')")
    # not installed: no button, no task option, no palette entry
    page.route("**/api/agents", lambda r: r.fulfill(status=200, content_type="application/json",
               body='{"agents": {"pi": {"found": false, "path": null}}}'))
    page.reload()
    page.wait_for_function("() => typeof AGENTS !== 'undefined' && 'pi' in AGENTS")
    assert page.locator("#btnPi").count() == 0
    assert page.locator("#tknagent option[value=pi]").count() == 0
    assert not any("Pi" in a for a in page.evaluate("cpActions().map(a => a.label)"))


def test_a_pi_task_opens_a_pi_terminal_in_the_task_folder_with_the_brief(page, ember):
    folder = ember["home"] / "Notes"
    folder.mkdir()
    page.wait_for_selector("#tknagent option[value=pi]", state="attached")
    _new_task(page, folder, "pi", "- tidy the notes")
    page.wait_for_function("() => [...TM.terms.values()].some(t => t.kind === 'pi' && t.id)", timeout=5000)
    assert _pi_ran(ember) == [str(folder), " - tidy the notes"]       # a leading "-" is not a flag
    assert page.locator("#termbody").is_visible()                      # the console drawer opens over the task
    assert page.evaluate("!$('#console').hidden")


def test_the_release_pdf_self_test_draws_a_page_and_reports_it(ember):
    """What tools/smoke_app.py window checks in WebView2 and WebKitGTK."""
    for name in BROWSERS:
        pg = browser(name).new_page()
        pg.goto(ember["url"] + "/launch?k=" + ember["token"] + "&selftest=pdf")
        for _ in range(100):
            f = next(ember["home"].rglob("claude-devtools/selftest.json"), None)
            if f and f.read_text():
                break
            time.sleep(0.1)
        assert f and json.loads(f.read_text())["pdf"] == "ok", (name, f and f.read_text())
        f.unlink()
        pg.context.close()


def test_copying_a_diff_gives_the_code_without_plus_and_minus(page, ember):
    folder = ember["home"] / "Copy"
    folder.mkdir()
    (folder / "a.txt").write_text("keep\nold\n")
    _new_task(page, folder, "codex", "edit")
    page.wait_for_function("() => /echo: edit/.test($('#tkconv').textContent)", timeout=10000)
    (folder / "a.txt").write_text("keep\nnew\n")
    page.locator("#tkReview").click()
    page.wait_for_function("() => $('#gd').open && $('#gddiff .gdl.p')")
    marks = page.evaluate("[...document.querySelectorAll('#gddiff .gdl:not(.h) code')].map(c => getComputedStyle(c, '::before').content)")
    assert marks == ['" "', '"-"', '"+"']                                  # still shown
    copied = page.evaluate("""() => { const s = getSelection(); s.removeAllRanges();
        const r = document.createRange(); r.selectNodeContents($('#gddiff')); s.addRange(r); return s.toString(); }""")
    assert "+new" not in copied and "-old" not in copied and "new" in copied and "old" in copied


def test_a_document_previews_as_text_and_goes_into_the_task_or_the_handoff(page, ember):
    import hashlib
    repo = ember["home"] / "Docs"
    folder = repo / "papers"                     # the task works in a subfolder of the repository
    folder.mkdir(parents=True)
    doc = folder / "report.docx"
    doc.write_bytes(b"PK\x03\x04\x00 first")                 # a NUL byte: git calls it binary
    git_repo(repo)
    # converter not set up: the preview says so and offers the add-on
    page.route("**/api/doc/markdown*", lambda r: r.fulfill(status=503, content_type="application/json", body=json.dumps(
        {"error": "Document preview is not set up: install MarkItDown from Add-ons.", "setup": True})))
    page.evaluate("vizTab('files')")
    page.evaluate(f"loadFs({json.dumps(str(folder))})")
    page.locator("#fslist .fname", has_text="report.docx").click()
    page.get_by_role("button", name="Set up document preview").click()
    page.wait_for_function("() => $('#addons').open && AD.picked.has('markitdown')")
    page.locator("#adclose").click()
    page.unroute("**/api/doc/markdown*")
    # Files pane: a click converts the document (it used to only copy the path)
    page.locator("#fslist .fname", has_text="report.docx").click()
    page.wait_for_function("() => $('#docpv').open && $('#docpvbody table')")
    body = page.locator("#docpvbody")
    assert "Coffee" in body.locator("table").inner_text()
    assert body.locator("img").count() == 0 and "<img src=x" in body.inner_text()   # escaped
    sha = hashlib.sha256(doc.read_bytes()).hexdigest()
    assert "sha256 " + sha[:12] in page.locator("#docpvmeta").inner_text()
    assert page.locator("#docpvadd").inner_text() == "Copy the text"            # no task open
    page.locator("#docpvorig").click()
    page.wait_for_function("() => !$('#docpv').open && /papers/.test($('#fscrumb').textContent)")
    # Review changes: a changed or a new document offers the same preview (diff paths are
    # from the repository root, not the task's subfolder); the text goes to the composer
    doc.write_bytes(b"PK\x03\x04\x00 second")
    sha = hashlib.sha256(doc.read_bytes()).hexdigest()
    (folder / "deck.pptx").write_bytes(b"PK\x03\x04\x00 new")              # untracked
    _new_task(page, folder, "codex", "summarise the report")
    page.wait_for_function("() => /echo: summarise the report/.test($('#tkconv').textContent)", timeout=10000)
    page.locator("#tkReview").click()
    page.wait_for_function("() => $('#gd').open && /deck.pptx/.test($('#gdfiles').textContent)")
    page.locator("#gdfiles li", has_text="deck.pptx").click()
    page.get_by_role("button", name="Preview as text").click()
    page.wait_for_function("() => $('#docpv').open && /Report pptx/.test($('#docpvbody').textContent)")
    page.locator("#docpvclose").click()
    page.locator("#gdfiles li", has_text="report.docx").click()
    page.get_by_role("button", name="Preview as text").click()
    page.wait_for_function("() => $('#docpv').open && $('#docpvbody table')")
    page.get_by_role("button", name="Add to the task message").click()
    text = page.locator("#tktext").input_value()
    assert text.startswith("--- Document: " + str(doc)) and "sha256: " + sha in text
    assert "| Coffee | 3 |" in text and not page.evaluate("$('#docpv').open")
    # Hand over with this: the handoff draft opens with the text at its end, nothing is sent
    page.get_by_role("button", name="Preview as text").click()
    page.wait_for_function("() => $('#docpv').open && $('#docpvbody table')")
    page.get_by_role("button", name="Hand over with this").click()
    page.wait_for_selector("#tkhand", state="visible")
    after = page.locator("#tkhtext").input_value()
    assert "summarise the report" in after and after.rstrip().endswith("--- End of document: report.docx")
    assert "sha256: " + sha in after and page.locator("#tkhand").is_visible()


@pytest.mark.parametrize("kind", ["plain", "git"])
def test_a_tasks_output_figure_compares_with_the_tasks_start(page, ember, kind):
    folder = ember["home"] / f"Figs-{kind}"
    folder.mkdir()
    (folder / "plot.png").write_bytes(png_with_box(60, 40))
    if kind == "git":
        git_repo(folder)
    _new_task(page, folder, "codex", "please run make test and redraw the plot")
    page.locator(".tkask").wait_for(timeout=10000)
    page.get_by_role("button", name="Allow", exact=True).click()
    page.wait_for_function("() => /echo: please run make test/.test($('#tkconv').textContent)", timeout=10000)
    (folder / "plot.png").write_bytes(png_with_box(60, 40, (5, 5, 15, 15)))   # the agent's new figure
    page.evaluate("tkSummary()")
    page.wait_for_function("() => /1 file changed.*1 output.*1 check run/s.test($('#tksum').textContent)")
    page.locator("#tkReview").click()
    page.get_by_role("button", name="Compare the figure").click()
    page.wait_for_selector("#rvcmp", state="visible")
    page.get_by_role("button", name="Difference").click()
    page.wait_for_function("() => /100 pixels differ/.test($('#rvcmpinfo').textContent)", timeout=10000)
    page.get_by_role("button", name="Before").click()
    assert page.locator("#rvcmpinfo").inner_text() == "The version when the task started."


def test_comments_waiting_in_the_composer_go_into_the_handoff(page, ember):
    _new_task(page, ember["home"] / "Beta", "codex", "draft it")
    page.wait_for_function("() => /echo: draft it/.test($('#tkconv').textContent)", timeout=10000)
    page.locator("#tktext").fill("Code review: (1) a.md:2 [new] say two, not 2")
    page.locator("#tkMore").click()
    page.get_by_role("menuitem", name="Hand over to Claude Code…").click()
    page.wait_for_function("() => /Not sent yet[\\s\\S]*say two, not 2/.test($('#tkhtext').value)")


def test_a_small_brief_offers_a_local_model_and_the_choice_reaches_opencode(page, ember):
    page.route("**/api/opencode/suggest*", lambda r: r.fulfill(json={
        "suggest": True, "runtime": "lmstudio", "model": "google/gemma-4-12b", "size_bytes": 6773464929,
        "ram": 34359738368, "model_ref": "lmstudio/google/gemma-4-12b"}))
    sent = []
    page.on("request", lambda q: sent.append(q.post_data_json) if q.url.endswith("/api/opencode/start") else None)
    page.evaluate("setLayout('task')")
    show_task_list(page)
    open_brief_sheet(page)
    page.locator("#tknpath").fill(str(ember["home"] / "Beta"))
    page.locator("#tknbrief").fill("Fix the typo in the README title")
    page.wait_for_selector("#tknlocal", state="visible")
    assert "gemma-4-12b" in page.locator("#tknlocal").inner_text() and "32.0 GB" in page.locator("#tknlocal").inner_text()
    page.get_by_role("button", name="Use it with OpenCode").click()
    assert page.locator("#tknagent").input_value() == "opencode"
    page.locator("#tkngo").click()
    page.wait_for_function("() => TK.cur && TK.cur.sessions.length === 1", timeout=10000)
    assert sent and sent[0]["model"] == "lmstudio/google/gemma-4-12b"


# ---------------------------------------------------------------- paging a long session

LONG_TURNS = 1500                # 3,000 entries: three server.py WINDOW_ENTRIES (1,000)


def _long_session(home):
    """A session too long to send whole: the initial load is its last turns,
    stubs before them. Turn 3's answer holds a word to search for. Not live
    (no 3 s poll mid-test); the live test polls by hand."""
    sys.path.insert(0, str(ROOT / "tools"))
    from bench_live import turn
    cwd = home / "Long"
    cwd.mkdir()
    slug = str(cwd).replace("/", "-")
    proj = home / ".claude" / "projects" / slug
    proj.mkdir(parents=True)
    f = proj / "10000000-0000-4000-8000-000000000000.jsonl"
    f.write_text("".join(turn(i) for i in range(LONG_TURNS)).replace("Answer 3:", "Answer 3: needle-early"))
    os.utime(f, (time.time() - 7200,) * 2)
    # and one whose first turn (1,201 entries) is longer than a fetched page
    big = proj / "20000000-0000-4000-8000-000000000000.jsonl"
    steps = [{"type": "assistant", "requestId": f"big{i}", "timestamp": "2026-11-26T00:00:00.000Z",
              "message": {"role": "assistant", "content": [{"type": "text", "text": f"Step {i}"}]}} for i in range(1200)]
    big.write_text(turn(0).split("\n")[0] + "\n" + "".join(json.dumps(r) + "\n" for r in steps)
                   + "".join(turn(i) for i in range(1, 601)))
    os.utime(big, (time.time() - 7300,) * 2)
    return {"slug": slug, "sid": f.stem, "file": f, "big": big.stem}


@pytest.fixture
def long_ember():
    yield from serve(_long_session)


@pytest.fixture(params=BROWSERS)
def long_page(request, long_ember):
    for pg in _page(request.param, long_ember):
        pg.evaluate(f"toggleProject({json.dumps(long_ember['slug'])})")
        yield pg


def _open(pg, ember, find=None, jump=None):
    pg.evaluate(f"openSession({json.dumps(ember['slug'])}, {json.dumps(ember['sid'])}, "
                f"{json.dumps(find)}, {json.dumps(jump)})")
    pg.wait_for_function("() => VIEW && VIEW.ctx.id === %s && VIEW.rendered > 0" % json.dumps(ember["sid"]))


def _flashed(pg, text):
    pg.wait_for_function("t => [...document.querySelectorAll('#timeline .flash')].some(x => x.textContent.includes(t))",
                         arg=text, timeout=10_000)


def test_a_long_session_opens_on_its_last_turns_and_deep_links_load_early_ones(long_page, long_ember):
    pg = long_page
    _open(pg, long_ember)
    v = pg.evaluate("""() => ({from: VIEW.s.from, n: VIEW.s.entries.length, lo: VIEW.lo, rendered: VIEW.rendered,
      turns: VIEW.turns.length, stubs: VIEW.s.entries.filter(e => e.stub).length,
      prompts: VIEW.s.entries.filter(e => e.kind === 'user').length,
      bottom: Math.abs($('#main').scrollTop + $('#main').clientHeight - $('#main').scrollHeight) < 2})""")
    assert v["n"] == 2 * LONG_TURNS and v["from"] == v["stubs"] and 0 < v["from"] <= v["n"] - 1000 + 2
    assert v["rendered"] == v["turns"] == LONG_TURNS and v["lo"] == LONG_TURNS - 75 and v["bottom"]   # 150 entries shown
    assert v["prompts"] == LONG_TURNS                     # whole-session scans still see every turn
    # #e= link to an early turn: its range is fetched, the run restarts there, the turn flashes
    _open(pg, long_ember, jump=10)
    _flashed(pg, "Prompt 5:")
    assert pg.evaluate("VIEW.lo") <= 5 and pg.evaluate("!VIEW.s.entries[10].stub")   # turns above may load too
    # a search hit in an old turn (the server finds it among the stubs)
    _open(pg, long_ember, find="needle-early")
    _flashed(pg, "needle-early")
    # the chart's first bar: request 0, entry 1
    pg.evaluate("jumpTo(VIEW, VIEW.s.context_series[0].entry)")
    _flashed(pg, "Answer 0:")


def test_scrolling_up_loads_older_turns_in_place_and_j_k_cross_the_edges(long_page, long_ember):
    pg = long_page
    _open(pg, long_ember)
    lo = pg.evaluate("VIEW.lo")
    # scroll to the top: earlier turns load above, the first turn shown stays put
    y0 = pg.evaluate("() => { $('#main').scrollTop = 0; return VIEW.turnEls[VIEW.lo].getBoundingClientRect().top; }")
    pg.wait_for_function(f"() => VIEW.lo < {lo} && !VIEW.loading")
    pg.wait_for_timeout(300)
    y1 = pg.evaluate(f"VIEW.turnEls[{lo}].getBoundingClientRect().top")
    assert abs(y1 - y0) < 2, (y0, y1)
    assert pg.evaluate("$('#main').scrollTop") > 1000
    # k from the first turn shown: the one above it, fetched when needed
    _open(pg, long_ember, jump=2 * 400)                   # far: a run that starts at turn 400
    _flashed(pg, "Prompt 400:")                          # the deep link's scheduled scroll has happened
    pg.wait_for_function("() => !VIEW.loading")
    first = pg.evaluate("() => { const m = $('#main'); m.onscroll = null; const k = VIEW.lo;"
                        " m.scrollTop += VIEW.turnEls[k].getBoundingClientRect().top - m.getBoundingClientRect().top - 8; return k; }")
    pg.evaluate(f"VIEW.turnEls[{first}].querySelector('.thead').focus({{preventScroll: true}})")   # keys need the timeline
    pg.keyboard.press("k")
    pg.wait_for_function(f"() => VIEW.turnEls[{first - 1}] && Math.abs(VIEW.turnEls[{first - 1}].getBoundingClientRect().top"
                         " - $('#main').getBoundingClientRect().top - 8) < 3")
    # j past the last turn loaded (no auto-load: the bottom button is gone): j fetches the next page
    pg.evaluate("() => { while(VIEW.rendered < 900) renderChunk(VIEW); VIEW.more.remove(); }")
    assert pg.evaluate("[VIEW.rendered, VIEW.s.entries[1800].stub]") == [900, True]
    at_top = ("() => VIEW.turnEls[900] && Math.abs(VIEW.turnEls[900].getBoundingClientRect().top"
              " - $('#main').getBoundingClientRect().top - 8) < 3")
    pg.evaluate("() => { const m = $('#main'); m.scrollTop += VIEW.turnEls[890].getBoundingClientRect().top - m.getBoundingClientRect().top - 8; }")
    for _ in range(30):
        pg.keyboard.press("j")
        pg.wait_for_timeout(100)
        if pg.evaluate(at_top):
            break
    assert pg.evaluate(at_top) and not pg.evaluate("VIEW.s.entries[1800].stub")


def test_export_has_every_entry_and_a_live_append_still_renders(long_page, long_ember):
    pg = long_page
    _open(pg, long_ember)
    html = pg.evaluate("""async () => { const real = api; let got = null;
      api = (u, b) => u === '/api/export' ? (got = b.html, Promise.resolve({path: '/x/s.html'})) : real(u, b);
      await buildExport(VIEW.s, {thinking: true, tools: true, system: true, redact: false}, VIEW);
      api = real; return got; }""")
    assert html and "Prompt 0:" in html and f"Answer {LONG_TURNS - 1}:" in html
    assert html.count('class="entry') == 2 * LONG_TURNS
    sys.path.insert(0, str(ROOT / "tools"))
    from bench_live import turn
    with open(long_ember["file"], "a") as fh:
        fh.write(turn(LONG_TURNS).replace("Prompt", "Live prompt"))
    pg.evaluate("async () => { LIVE.busy = false; LIVE.lastChange = Date.now() / 1000; await liveTick(); }")
    pg.wait_for_function("() => [...document.querySelectorAll('#timeline .turn')].some(x => x.textContent.includes('Live prompt'))")
    assert pg.evaluate("[VIEW.rendered, VIEW.turns.length]") == [LONG_TURNS + 1] * 2


def test_a_stale_cursor_and_a_turn_longer_than_a_page_still_load(long_page, long_ember):
    pg = long_page
    _open(pg, long_ember)
    # the server no longer holds our parse (evicted, restarted): the snapshot comes back, the jump still lands
    pg.evaluate("() => { VIEW.cursor = 'x:0'; jumpTo(VIEW, 10); }")
    _flashed(pg, "Prompt 5:")
    assert pg.evaluate("VIEW.cursor") != "x:0"
    # scrolling up into a 1,201-entry turn among the stubs fetches it whole
    _open(pg, dict(long_ember, sid=long_ember["big"]))
    assert pg.evaluate("VIEW.s.from") == 1401 and pg.evaluate("VIEW.s.entries[600].stub")
    for _ in range(100):
        if pg.evaluate("VIEW.lo === 0"):
            break
        pg.evaluate("$('#main').scrollTop = 0")
        pg.wait_for_timeout(100)
    assert pg.evaluate("VIEW.lo === 0 && !!VIEW.turnEls[0] && VIEW.s.entries.every(e => !e.stub)")


def test_a_task_in_a_new_worktree_leaves_the_folder_untouched(page, ember):
    repo = ember["home"] / "WtRepo"
    repo.mkdir()
    (repo / "nav.js").write_text("closeMenu();\n")
    git_repo(repo)
    page.evaluate("setLayout('task')")
    show_task_list(page)
    open_brief_sheet(page)
    page.locator("#tknpath").fill(str(repo))
    page.locator("#tknagent").select_option("codex")
    page.locator("#tknwt").check()
    page.locator("#tknbrief").fill("Fix the menu\n@write nav.js: e.stopPropagation();\\n")
    page.locator("#tkngo").click()
    page.wait_for_function("() => /echo: Fix the menu/.test($('#tkconv').textContent)", timeout=10000)
    wt = Path(page.evaluate("TK.cur.worktree"))
    assert (wt / "nav.js").read_text() == "e.stopPropagation();\n"
    assert (repo / "nav.js").read_text() == "closeMenu();\n"
    page.evaluate("tkSummary()")
    page.wait_for_function("() => /1 file changed/.test($('#tksum').textContent)")
    assert "worktree" in page.locator("#tkmeta").inner_text()


def test_back_on_tasks_a_waiting_approval_can_still_be_answered(page, ember):
    _new_task(page, ember["home"] / "Beta", "codex", "please run the tests")
    page.locator(".tkask").wait_for(timeout=10000)
    page.evaluate("setLayout('workspace')")                         # away while Codex waits
    page.evaluate("setLayout('task')")
    page.get_by_role("button", name="Allow", exact=True).click()
    page.wait_for_function("() => /echo: please run the tests/.test($('#tkconv').textContent)", timeout=10000)


def test_a_figure_that_fails_to_open_leaves_the_open_review_saving_where_it_was(page, ember):
    a, b = ember["home"] / "Beta" / "a.png", ember["home"] / "Beta" / "b.png"
    a.write_bytes(png_with_box(40, 30)); b.write_bytes(png_with_box(40, 30))
    page.evaluate("setLayout('workspace'); setRight(true)")
    page.evaluate(f"openReview({json.dumps(str(a))})")
    page.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth > 0")
    page.route("**/api/review?path=*b.png*", lambda r: r.fulfill(status=500, body='{"error":"boom"}'))
    page.evaluate(f"openReview({json.dumps(str(b))})")
    page.wait_for_timeout(300)
    assert page.evaluate("RV.path") == str(a)
    page.locator("#rvlayer").click()
    page.locator("#rvlist textarea").first.type("on a")
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    assert json.loads((a.parent / ".review" / "a.png.json").read_text())["comments"][0]["text"] == "on a"
    assert not (b.parent / ".review" / "b.png.json").exists()


def test_opencode_in_a_worktree_task_works_in_the_worktree(page, ember):
    repo = ember["home"] / "OcRepo"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n")
    git_repo(repo)
    bodies = []
    page.on("request", lambda q: bodies.append(q.post_data_json) if "/api/opencode/" in q.url and q.method == "POST" else None)
    page.evaluate("setLayout('task')")
    show_task_list(page)
    open_brief_sheet(page)
    page.locator("#tknpath").fill(str(repo))
    page.locator("#tknagent").select_option("opencode")
    page.locator("#tknwt").check()
    page.locator("#tknbrief").fill("hello")
    page.locator("#tkngo").click()
    page.wait_for_function("() => TK.cur && TK.cur.sessions.length === 1 && TK.cur.worktree", timeout=10000)
    wt = page.evaluate("TK.cur.worktree")
    page.wait_for_function("() => /hello/.test($('#tkconv').textContent)", timeout=10000)
    page.locator("#tktext").fill("again")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /again/.test($('#tkconv').textContent)", timeout=10000)
    cwds = {b.get("cwd") for b in bodies if b and "cwd" in b}
    assert cwds == {wt}, cwds


def test_a_slow_earlier_figure_never_replaces_the_one_opened_after_it(page, ember):
    a, b = ember["home"] / "Beta" / "slow.png", ember["home"] / "Beta" / "fast.png"
    a.write_bytes(png_with_box(40, 30)); b.write_bytes(png_with_box(40, 30))
    page.evaluate("setLayout('workspace'); setRight(true)")
    page.evaluate("""() => { const f = window.fetch;                 // the first figure's reply comes late
        window.fetch = (u, o) => /api\\/review\\?path=.*slow\\.png/.test(u)
          ? new Promise(r => setTimeout(r, 1500)).then(() => f(u, o)) : f(u, o); }""")
    # both started without waiting: the first one's reply arrives after the second has opened
    page.evaluate(f"() => {{ openReview({json.dumps(str(a))}); openReview({json.dumps(str(b))}); }}")
    page.wait_for_function("() => RV.path && RV.path.endsWith('fast.png') && $('#rvimg').naturalWidth > 0")
    page.locator("#rvlayer").click()
    page.locator("#rvlist textarea").first.type("on fast")
    page.wait_for_timeout(2000)                                       # the slow reply has come and gone
    assert page.evaluate("RV.path").endswith("fast.png")
    assert page.locator("#rvlist textarea").first.input_value() == "on fast"
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    assert json.loads((b.parent / ".review" / "fast.png.json").read_text())["comments"][0]["text"] == "on fast"


def test_a_comment_typed_while_the_next_figure_loads_is_saved(page, ember):
    a, b = ember["home"] / "Beta" / "first.png", ember["home"] / "Beta" / "second.png"
    a.write_bytes(png_with_box(40, 30)); b.write_bytes(png_with_box(40, 30))
    page.evaluate("setLayout('workspace'); setRight(true)")
    page.evaluate(f"openReview({json.dumps(str(a))})")
    page.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth > 0")
    page.evaluate("""() => { const f = window.fetch;                 // the next figure loads slowly
        window.fetch = (u, o) => /api\\/review\\?path=.*second\\.png/.test(u)
          ? new Promise(r => setTimeout(r, 400)).then(() => f(u, o)) : f(u, o); }""")
    page.locator("#rvlayer").click()
    page.evaluate(f"() => {{ openReview({json.dumps(str(b))}); }}")    # the next figure starts loading…
    page.locator("#rvlist textarea").first.type("typed meanwhile")    # …while this is typed on the first
    # openReview saves the open figure (rvFlush, awaited) before it switches RV.path: no wait after
    page.wait_for_function("() => RV.path && RV.path.endsWith('second.png')", timeout=5000)
    saved = json.loads((a.parent / ".review" / "first.png.json").read_text())
    assert [c["text"] for c in saved["comments"]] == ["typed meanwhile"]
