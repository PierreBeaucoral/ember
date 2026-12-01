"""Browser tests: two tasks stay apart through a handoff, task switches and a restart.

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_tasks.py
Same harness as tests/test_browser.py (throwaway home, fake claude and codex).
A task's sessions are (provider, profile root, id); these tests check from the
page that one task's handoff, conversation, agent and folder never leak into
another's, and that all of it reads back the same after Ember restarts.
"""
import json
import subprocess
import sys
import time
import urllib.request

import pytest

from test_browser import ROOT, serve, page, _new_task, show_task_list, transcript  # noqa: F401 (page is a fixture)


@pytest.fixture
def ember():
    """serve(), driven by hand so a test can restart the server (restart())."""
    gen = serve()
    d = next(gen)
    d["gen"] = gen
    yield d
    if d.get("gen"):
        next(d["gen"], None)            # serve() stops its server after the yield
    if d.get("proc"):
        d["proc"].terminate()
        d["proc"].wait(timeout=10)


def restart(ember):
    """Stop the server and start server.py again with the same home, port and
    environment as serve() (its own env, fake binaries included), so the page keeps
    its origin (cookie, localStorage)."""
    next(ember.pop("gen"), None)
    port = ember["url"].rsplit(":", 1)[1]
    p = subprocess.Popen([sys.executable, "-B", str(ROOT / "server.py"), "--port", port],
                         env=ember["env"], cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    ember["proc"] = p
    for _ in range(100):
        try:
            urllib.request.urlopen(ember["url"] + "/", timeout=1)
            return
        except OSError:
            if p.poll() is not None:
                break
            time.sleep(0.1)
    pytest.fail("server did not restart: " + p.stderr.read().decode()[-2000:])


def tasks(page):
    return {t["id"]: t for t in page.evaluate("api('/api/tasks')")["tasks"]}


def shape(t):
    """What must never change behind the person's back: folder and session links."""
    return t["cwd"], [(s["provider"], s["root"], s["id"], s["linked"]) for s in t["sessions"]]


def open_task(page, tid, expect, timeout=20000):
    """Pick a task in the list and wait for its conversation to show `expect`.
    20 s by default: longer than one orphaned 15 s Codex long poll, which on
    WebKit can hold the page's requests back (see the xfail tests below)."""
    show_task_list(page)
    page.locator(f'#tklist [data-task="{tid}"]').click()
    page.wait_for_function("([id, s]) => TK.cur && TK.cur.id === id && $('#tkconv').textContent.includes(s)",
                           arg=[tid, expect], timeout=timeout)


def claude_transcript(home, profile, cwd, sid, said):
    d = home / profile / "projects" / str(cwd).replace("/", "-")
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text(transcript(cwd, said, 1).replace(f'"sessionId": "{said}"', f'"sessionId": "{sid}"'))


def test_two_tasks_stay_apart_through_a_handoff_task_switches_and_a_restart(page, ember):
    home = ember["home"]
    alpha, beta = home / "Alpha", home / "Beta"
    _new_task(page, alpha, "codex", "alpha brief")
    page.wait_for_function("() => /echo: alpha brief/.test($('#tkconv').textContent)", timeout=10000)
    a = page.evaluate("TK.cur.id")
    _new_task(page, beta, "codex", "beta brief")
    page.wait_for_function("() => /echo: beta brief/.test($('#tkconv').textContent)", timeout=10000)
    b = page.evaluate("TK.cur.id")
    b_before = tasks(page)[b]

    # hand Alpha over to Claude Code
    open_task(page, a, "echo: alpha brief")
    page.locator("#tkMore").click()
    page.get_by_role("menuitem", name="Hand over to Claude Code…").click()
    page.wait_for_selector("#tkhand", state="visible")
    assert "alpha brief" in page.locator("#tkhtext").input_value()
    assert "beta brief" not in page.locator("#tkhtext").input_value()
    page.locator("#tkhgo").click()
    page.wait_for_selector("#tkhand", state="hidden", timeout=10000)
    page.wait_for_function("() => TK.cur && TK.cur.sessions.length === 2")
    now = tasks(page)
    ta, tb = now[a], now[b]
    assert [s["provider"] for s in ta["sessions"]] == ["codex", "claude"]
    assert ta["cwd"] == str(alpha) and ta["sessions"][1]["root"] == str(home / ".claude")
    assert {k: v for k, v in tb.items() if k != "attention"} == \
        {k: v for k, v in b_before.items() if k != "attention"}            # Beta: not touched at all
    a_codex, a_claude, b_codex = ta["sessions"][0]["id"], ta["sessions"][1]["id"], tb["sessions"][0]["id"]
    assert len({a_codex, a_claude, b_codex}) == 3
    term = next(t for t in page.evaluate("api('/api/term/list')") if t.get("sid") == a_claude)
    assert term["cwd"] == str(alpha)                                   # Claude Code runs in Alpha
    claude_transcript(home, ".claude", alpha, a_claude, "claude on alpha")

    # switching shows each task's own conversation, agent and folder
    for _ in range(2):
        open_task(page, b, "echo: beta brief")
        assert "alpha" not in page.locator("#tkconv").inner_text()
        meta = page.locator("#tkmeta").inner_text()
        assert "Codex" in meta and "Beta" in meta and "Alpha" not in meta
        assert page.evaluate("tkSession(TK.cur).id") == b_codex
        open_task(page, a, "claude on alpha")
        assert "beta" not in page.locator("#tkconv").inner_text()
        meta = page.locator("#tkmeta").inner_text()
        assert "Claude Code" in meta and "Alpha" in meta and "Beta" not in meta
        assert page.evaluate("tkSession(TK.cur).id") == a_claude
    # Beta's Codex thread still answers in its own thread
    open_task(page, b, "echo: beta brief")
    page.locator("#tktext").fill("beta again")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /echo: beta again/.test($('#tkconv').textContent)", timeout=10000)
    before = {k: shape(t) for k, t in tasks(page).items()}
    assert before[a] == shape(ta) and before[b] == shape(tb)
    raw = next(home.rglob("claude-devtools/tasks.json"))
    raw_before = raw.read_bytes()

    # restart Ember (the page leaves first so its polls do not hit a dead server)
    page.goto("about:blank")
    (home / "codex-threads.json").unlink()          # Codex's store was wiped: its threads are gone
    restart(ember)
    assert raw.read_bytes() == raw_before
    page.goto(ember["url"] + "/launch?k=" + ember["token"])
    page.wait_for_function("() => typeof AD !== 'undefined' && AD.list.length > 0")
    # the launch opens a live session from Home (Alpha's Claude chat was written a minute ago): wait for
    # that to land, or a Tasks screen picked meanwhile is left for the Workspace under the test
    page.wait_for_function("() => HOME && !(HOME.continue && HOME.continue.live && state.layout === 'home')")
    page.evaluate("setLayout('task')")
    page.wait_for_selector(f'#tklist [data-task="{a}"]', state="attached")       # in the folded list
    assert {k: shape(t) for k, t in tasks(page).items()} == before
    open_task(page, a, "claude on alpha")
    assert page.evaluate("tkSession(TK.cur).id") == a_claude and "Claude Code" in page.locator("#tkmeta").inner_text()
    # Beta: the fake Codex's store was wiped before the restart, so the thread is
    # unknown. Ember must say so, and must not start another thread.
    open_task(page, b, "Could not read the conversation")
    assert page.evaluate("tkSession(TK.cur).id") == b_codex and "Codex" in page.locator("#tkmeta").inner_text()
    with page.expect_request("**/api/codex/send") as req:
        page.locator("#tktext").fill("after the restart")
        page.locator("#tktext").press("Enter")
    assert json.loads(req.value.post_data)["thread"] == b_codex       # resumes the original thread
    page.locator("#toasts .toast[data-kind=err]", has_text="Not sent").wait_for(timeout=10000)
    assert page.locator("#tktext").input_value() == "after the restart"   # the text is kept
    assert {k: shape(t) for k, t in tasks(page).items()} == before    # no new link, no moved folder
    assert page.evaluate("api('/api/codex/threads')")["data"] == []   # no new thread anywhere
    assert raw.read_bytes() == raw_before


# ---------------------------------------------------------------- defects found here
# Each is one assertion for a defect these tests found on 2026-11-26 and that
# was fixed the same day; they stay as regression tests.

# Both Codex approval cards come from tkFollowCodex(gen, thread), which starts
# at the global TK.seq. The loop of the task on screen before keeps moving
# TK.seq past every event (of any thread) until openTask bumps TK.gen, and
# openTask also clears TK.asks; an approval asked meanwhile is never replayed.
def test_a_second_codex_task_shows_its_approval(page, ember):
    _new_task(page, ember["home"] / "Alpha", "codex", "say hi")
    page.wait_for_function("() => /echo: say hi/.test($('#tkconv').textContent)", timeout=10000)
    _new_task(page, ember["home"] / "Beta", "codex", "please run the tests")
    page.locator(".tkask").wait_for(timeout=10000)


def test_a_pending_codex_approval_survives_switching_tasks(page, ember):
    _new_task(page, ember["home"] / "Beta", "codex", "please run the tests")
    page.locator(".tkask").wait_for(timeout=10000)                     # first task: the card shows
    b = page.evaluate("TK.cur.id")
    _new_task(page, ember["home"] / "Alpha", "codex", "say hi")
    page.wait_for_function("() => /echo: say hi/.test($('#tkconv').textContent)", timeout=10000)
    assert "needs attention" in page.locator("#tkgroups").inner_text().lower()   # the server knows
    show_task_list(page)
    page.locator(f'#tklist [data-task="{b}"]').click()
    page.wait_for_function("id => TK.cur.id === id", arg=b)
    page.locator(".tkask").wait_for(timeout=5000)


def _two_codex_tasks(page, ember):
    ids = []
    for name in ("alpha", "beta"):
        _new_task(page, ember["home"] / name.capitalize(), "codex", name + " brief")
        page.wait_for_function("s => $('#tkconv').textContent.includes(s)", arg="echo: " + name + " brief",
                               timeout=10000)
        ids.append(page.evaluate("TK.cur.id"))
    return ids


def test_switching_tasks_never_shows_the_previous_tasks_conversation(page, ember):
    a, b = _two_codex_tasks(page, ember)                               # Beta on screen
    held = []
    page.route("**/api/task/messages*", lambda r: held.append(r))      # Alpha's read is slow
    show_task_list(page)
    page.locator(f'#tklist [data-task="{a}"]').click()
    page.wait_for_function("id => TK.cur.id === id && /Alpha/.test($('#tkmeta').textContent)", arg=a)
    try:
        assert "beta brief" not in page.locator("#tkconv").inner_text()
    finally:
        for r in held:
            r.continue_()
        page.unroute("**/api/task/messages*")


def test_switching_between_codex_tasks_never_stalls_the_page(page, ember, request):
    a, b = _two_codex_tasks(page, ember)
    for _ in range(4):
        for tid, brief in ((a, "alpha brief"), (b, "beta brief")):
            open_task(page, tid, "echo: " + brief, timeout=3000)


def _work_profile_task(page, ember, folder):
    """A task whose one Claude Code session was linked under ~/.claude-work,
    while the profile on screen is the default one."""
    home = ember["home"]
    folder.mkdir(exist_ok=True)
    claude_transcript(home, ".claude-work", folder, "11111111-0000-4000-8000-000000000000", "said under work")
    t = page.evaluate("cwd => api('/api/tasks', {cwd, brief: 'work-profile task'})", str(folder))
    page.evaluate("([id, root]) => api('/api/tasks', {id, link: {provider: 'claude', "
                  "id: '11111111-0000-4000-8000-000000000000', root}})", [t["id"], str(home / ".claude-work")])
    page.evaluate("setLayout('task')")
    page.evaluate("loadTasks()")
    page.evaluate("id => openTask(id)", t["id"])                       # resolves once its messages are read
    return t["id"]


def test_a_claude_session_of_another_profile_shows_its_conversation_and_a_send_starts_none(page, ember):
    _work_profile_task(page, ember, ember["home"] / "Alpha")            # Alpha has a default-profile chat too
    assert "said under work" in page.locator("#tkconv").inner_text()
    tid = _work_profile_task(page, ember, ember["home"] / "Gamma")      # no chat in the default profile
    page.evaluate("async () => { $('#tktext').value = 'carry on'; "
                  "await $('#tkcomposer').onsubmit(new Event('submit')); }")
    s = tasks(page)[tid]["sessions"]
    assert [(x["provider"], x["root"]) for x in s] == [("claude", str(ember["home"] / ".claude-work"))]


# ---------------------------------------------------------------- Tasks is where you chat (2026-11-27)
# Opening Tasks with no task open is a new chat: pick the project, type, send. The first
# message makes the task (its title), the agent you picked leads it, and the folder is
# remembered for the next chat. An existing task is a click away in the list.

def test_opening_tasks_starts_a_chat_in_the_picked_project(page, ember):
    alpha, beta = ember["home"] / "Alpha", ember["home"] / "Beta"
    page.evaluate("cwd => api('/api/tasks', {cwd, brief: 'an older test chat'}).then(loadTasks)", str(alpha))
    page.locator('#areatabs [data-area="tasks"]').click()
    page.wait_for_function("() => TK.draft && !TK.cur && document.activeElement.id === 'tktext'")
    assert page.locator("#tkin").is_visible()
    assert page.locator("#tkfolder").input_value() == str(alpha)       # the newest project
    assert page.locator("#tklist .tkrow", has_text="an older test chat").count() == 1   # one click away
    page.locator("#tktext").fill("hello beta")
    page.evaluate("loadTasks()")                                         # the 5 s poll keeps the draft
    assert page.evaluate("!!TK.draft && !TK.cur")
    assert page.locator("#tktext").input_value() == "hello beta"
    page.locator("#tkfolder").select_option(str(beta))
    assert len(tasks(page)) == 1                                         # choosing a folder creates no task
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => TK.cur && tkThreadOn() && /echo:[\\s\\S]*hello beta/.test($('#tkconv').textContent)"
                           " && THR.th.runs.every(r => r.status !== 'running')", timeout=30000)
    t = page.evaluate("({cwd: TK.cur.cwd, title: TK.cur.title, layout: state.layout, pane: TK.inPane,"
                      " lead: roleOf(TK.cur).lead.agent, picker: !$('#tkin').hidden})")
    assert t == {"cwd": str(beta), "title": "hello beta", "layout": "task", "pane": False, "lead": "claude", "picker": False}
    assert page.locator('#tklist .tkrow[aria-current="true"]', has_text="hello beta").count() == 1
    ran = (ember["home"] / "claude-headless-ran.json").read_text().strip().splitlines()
    assert json.loads(ran[-1])["cwd"] == str(beta)                       # Claude ran in the picked folder


def test_a_tasks_chat_keeps_its_agent_and_last_project_after_reload(page, ember):
    beta = ember["home"] / "Beta"
    page.locator('#areatabs [data-area="tasks"]').click()
    page.locator("#tkto").click()
    page.locator('[data-toa="claude"]').uncheck()
    page.locator('[data-toa="codex"]').check()
    page.locator("#tktodlg [data-tom=codex]:not([data-loading])").wait_for()
    page.locator("#tktodone").click()
    assert "Codex" in page.locator("#tktitle").inner_text()
    page.locator("#tkfolder").select_option(str(beta))
    page.locator("#tktext").fill("hello codex")
    # A rejected first run leaves a retryable draft backed by the same task.
    page.route("**/api/runs", lambda r: r.fulfill(status=503, json={"error": "test refusal"}), times=1)
    page.locator("#tktext").press("Enter")
    page.get_by_text("Not started: test refusal", exact=False).wait_for()
    assert page.evaluate("!!TK.draft && !TK.cur")
    assert page.locator("#tktext").input_value() == "hello codex"
    created = tasks(page)
    assert len(created) == 1
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => TK.cur && tkThreadOn() && /echo:.*hello codex/s.test($('#tkconv').textContent)"
                           " && !TEAM.loading && TEAM.cat && TK.diffFor === TK.cur.id", timeout=30000)
    assert page.evaluate("[TK.cur.id, roleOf(TK.cur).lead.agent, TK.cur.cwd]") == [next(iter(created)), "codex", str(beta)]
    assert tasks(page).keys() == created.keys()
    page.reload()
    page.wait_for_function("() => typeof setArea === 'function' && state.projects && state.projects.length")
    page.locator('#areatabs [data-area="tasks"]').click()
    page.wait_for_function("() => TK.draft && !TK.cur")
    assert page.locator("#tkfolder").input_value() == str(beta)          # the last folder you chatted in
    assert page.evaluate("tkTo().targets[0].agent") == "claude"
    # + in the list while a task is open: a new chat in that task's folder, To: back to the default
    show_task_list(page)                                                 # Conversation: the list is behind ☰
    page.locator("#tklist .tkrow", has_text="hello codex").click()
    page.wait_for_function("() => TK.cur && TK.cur.title === 'hello codex' && tkThreadOn()"
                           " && !TEAM.loading && TEAM.cat && TK.diffFor === TK.cur.id")
    assert page.evaluate("tkTo().targets[0].agent") == "codex"
    show_task_list(page)
    page.locator("#tkNew").click()
    page.wait_for_function("cwd => TK.draft && !TK.cur && $('#tkfolder').value === cwd", arg=str(beta))
    assert page.evaluate("tkTo().targets[0].agent") == "claude"


def test_send_now_joins_codexs_turn_and_its_session_survives_a_restart(page, ember):
    """Ctrl+Enter (Claude Code's Ctrl+X Ctrl+S) while Codex answers: the message joins its turn. After an
    Ember restart, the next message to Codex continues the same Codex thread (2026-11-30)."""
    folder = ember["home"] / "Beta"
    tid = page.evaluate("api('/api/tasks', {cwd: %s, brief: 'x'})" % json.dumps(str(folder)))["id"]
    page.evaluate("setLayout('task')")
    page.evaluate(f"api('/api/runs', {{task: '{tid}', text: 'steer-me please', targets: [{{agent: 'codex', model: '', mode: 'edit'}}]}})")
    page.evaluate(f"openTask('{tid}')")
    page.wait_for_function("() => /now, into Codex/.test($('#tktext').placeholder)", timeout=10000)
    page.locator("#tktext").fill("and BANANA")
    if page.evaluate("IS_MAC"):                                        # Claude Code's own chord (macOS only)
        page.locator("#tktext").press("Control+x")
        page.locator("#tktext").press("Control+s")
    else:                                                              # Ctrl+X is Cut elsewhere
        page.locator("#tktext").press("Control+Enter")
    page.wait_for_function("() => /steer-me please \\+ and BANANA/.test($('#tkconv').textContent)", timeout=15000)
    assert "sent now, into its turn" in page.locator("#tkconv").inner_text()
    # The streamed answer can appear before the run is marked done.
    first = page.wait_for_function("""async tid => {
        const {runs} = await api('/api/thread?task=' + tid);
        const codexRuns = runs.filter(r => r.agent === 'codex');
        return codexRuns.some(r => r.status === 'done') && codexRuns;
    }""", arg=tid, polling=100, timeout=15000).json_value()
    assert len(first) == 1 and first[0]["status"] == "done"            # one turn, not a queued second one

    restart(ember)
    page.reload()
    page.evaluate(f"api('/api/runs', {{task: '{tid}', text: 'again', targets: [{{agent: 'codex', model: '', mode: 'edit'}}]}})")
    for _ in range(100):
        th = page.evaluate(f"api('/api/thread?task={tid}')")
        again = [r for r in th["runs"] if r["agent"] == "codex" and r["status"] == "done"]
        if again:
            break
        time.sleep(0.1)
    assert again and again[0]["continues"] == first[0]["id"] and again[0]["session"] == first[0]["session"]


def test_send_now_joins_claude_codes_turn_and_once_it_answered_is_the_next_message(page, ember):
    """The same through Claude Code: Ctrl+Enter while it answers joins its turn (one run, both messages).
    Once it has answered, Ctrl+Enter is an ordinary send: the message is never lost. (The fake here keeps
    no transcript, so the follow-up starts a fresh session: the same-session case is test_runs.py's.)"""
    tid = page.evaluate("api('/api/tasks', {cwd: %s, brief: 'x'})" % json.dumps(str(ember["home"] / "Beta")))["id"]
    page.evaluate("setLayout('task')")
    page.evaluate(f"api('/api/runs', {{task: '{tid}', text: 'steer-me please', targets: [{{agent: 'claude', model: '', mode: 'edit'}}]}})")
    page.evaluate(f"openTask('{tid}')")
    page.wait_for_function("() => /now, into Claude/.test($('#tktext').placeholder)", timeout=15000)
    page.locator("#tktext").fill("and BANANA")
    page.locator("#tktext").press("Control+Enter")
    page.wait_for_function("() => /steer-me please \\+ and BANANA/.test($('#tkconv').textContent)", timeout=15000)
    page.wait_for_function("() => !/now, into/.test($('#tktext').placeholder)", timeout=15000)   # it answered
    th = page.evaluate(f"api('/api/thread?task={tid}')")
    first = [r for r in th["runs"] if r["agent"] == "claude"]
    assert len(first) == 1 and first[0]["status"] == "done"            # one run: the message joined its turn
    page.locator("#tktext").fill("again")
    page.locator("#tktext").press("Control+Enter")
    runs = []
    for _ in range(300):
        th = page.evaluate(f"api('/api/thread?task={tid}')")
        runs = [r for r in th["runs"] if r["agent"] == "claude" and r["status"] == "done"]
        if len(runs) == 2:
            break
        time.sleep(0.1)
    assert len(runs) == 2 and runs[-1]["result"].rstrip().endswith("again")   # the next turn: not lost
