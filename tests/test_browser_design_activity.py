"""Browser tests: the Agent activity screen (design 2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_activity.py
Same harness as tests/test_browser.py (throwaway home; fake codex and headless claude).
A task with a few runs: the timeline lists them with their times; the selected one shows
the exact prompt, the folder, the tool calls with their durations (≈ for Claude) and the
checks; Jump to Message goes back to its card; Export log downloads the log; the filter
and the keyboard pick events; no task and 900 × 700 still work.
"""
import json
import re

from test_browser import ember, page, git_repo, send, settled, thread_task  # noqa: F401 (fixtures)


def task_with_runs(page, folder, checks=False):
    """Codex edits a file, Claude reads it (a Read and a refused Bash), optionally Codex runs `make test`."""
    thread_task(page, folder, "Fix the notes title\n@write notes.md: # Notes", stay_in_panes=True)
    send(page, "@claude read notes.md and check the title")
    settled(page, 2)
    if checks:
        send(page, "@codex run the tests")
        page.wait_for_selector("#tkconv [data-thask][data-d=accept]", timeout=20000)
        page.locator("#tkconv [data-thask][data-d=accept]").first.click()
        settled(page, 3)
        # Allow reached Codex's request (its id is a number, the button's attribute is text): the command
        # ran and the turn answered, not "declined" after the fake's 30 s of waiting (2026-11-30)
        th = page.evaluate("api('/api/thread?task=' + TK.cur.id)")
        assert (th["entries"][-1].get("text") or "").endswith("run the tests"), th["entries"][-1].get("text")
        assert page.locator("#toasts .toast[data-kind=err]").count() == 0


def show(page):
    page.evaluate("setScreen('activity')")
    page.wait_for_selector("#scr-activity #acList [role=option]")


def test_the_timeline_lists_runs_and_the_detail_shows_what_was_sent(page, ember):
    alpha = ember["home"] / "Alpha"
    task_with_runs(page, alpha, checks=True)
    show(page)
    assert page.locator("#tkmain").is_hidden() and page.locator("#tklist").is_visible()
    opts = page.locator("#acList [role=option]")
    assert opts.count() == 3
    for i in range(3):
        assert re.match(r"\d\d:\d\d", opts.nth(i).locator("time").inner_text())
    assert "3 events" in page.locator("#acHead").inner_text()
    # the newest is selected first; Claude's run: the exact prompt, the folder, ≈ tool times
    assert opts.nth(2).get_attribute("aria-selected") == "true"
    opts.nth(1).click()
    det = page.locator("#acDetail")
    assert "Claude Code" in det.locator(".detail-head").inner_text()
    assert "read notes.md and check the title" in det.locator(".prompt-box").inner_text()
    assert str(alpha) in det.locator(".path-box").inner_text()
    calls = det.locator(".tool-call")
    assert calls.count() == 2
    assert "Read" in calls.nth(0).inner_text() and "Bash" in calls.nth(1).inner_text()
    assert calls.nth(0).locator("time").inner_text().startswith("≈")
    calls.nth(1).locator("summary").click()                       # expands to the step's text
    assert "touch made.txt" in calls.nth(1).locator("pre").inner_text()
    # Codex's edit: exact times (no ≈), the file it changed
    opts.nth(0).click()
    t = det.locator(".tool-call time").first.inner_text()
    assert re.match(r"\d", t), t
    assert "notes.md" in det.inner_text()
    # the run that ran `make test`: a check the agent reported (not verified by Ember)
    opts.nth(2).click()
    out = det.locator(".detail-section", has_text="Test output")
    assert "Reported" in out.inner_text() and "make test" in out.inner_text()
    # Jump to Message: back in the conversation, at that run's card
    run_id = page.evaluate("THR.th.entries.filter(e => e.kind === 'run')[2].run")
    det.locator("[data-jump=message]").click()
    page.wait_for_function("() => SCREEN === 'conversation'")
    assert page.locator("#tkmain").is_visible()
    page.wait_for_function("id => { const r = document.getElementById('run-' + id).getBoundingClientRect();"
                           " return r.top < innerHeight && r.bottom > 0; }", arg=run_id)


def test_runs_with_no_task_narrow_lanes_keyboard_filter_and_export(page, ember):
    """One task where Codex edits, then Claude reads (task_with_runs): no task first, then 900 x 700,
    the Runs lanes and a bar's actions (desk p5), the keyboard, the filter, Export log, a live run."""
    page.evaluate("setScreen('activity')")
    empty = page.locator("#acEmpty")
    empty.wait_for()
    assert "Open a task to see what its agents did" in empty.inner_text()
    assert page.locator("#acLayout").is_hidden()
    assert page.locator("#acExport").is_disabled() and page.locator("#acFilterBtn").is_disabled()
    empty.locator("[data-act=new]").click()
    page.wait_for_selector("#tknew", state="visible")
    page.keyboard.press("Escape")
    task_with_runs(page, ember["home"] / "Alpha")
    page.set_viewport_size({"width": 900, "height": 700})
    show(page)
    lay = page.locator("#acLayout")
    assert page.locator("#acList").is_visible() and page.locator("#acDetail").is_hidden()
    page.locator("#acList [role=option]").first.click()           # the list, then the detail
    assert page.locator("#acDetail").is_visible() and page.locator("#acList").is_hidden()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("[...document.querySelectorAll('#scr-activity *')].every(e => e.getBoundingClientRect().right <= innerWidth + 1 || e.closest('.tool-call code, .detail-scroll'))")
    page.locator("#acDetail .ac-back").click()
    assert page.locator("#acList").is_visible() and "open" not in (lay.get_attribute("class") or "")
    page.locator("#acTasks").click()                              # the task list as a drawer
    assert page.locator("#tklist").is_visible()
    # Runs (desk p5): the task's runs as bars on lanes over one time axis
    page.set_viewport_size({"width": 1440, "height": 900})
    show(page)
    lanes = page.locator("#acLanes")
    assert lanes.is_visible()
    bars = lanes.locator(".ac-bar")
    assert bars.count() == 2 and lanes.locator(".ac-bar.st-done").count() == 2
    names = lanes.locator(".ac-lname > span:last-child").all_inner_texts()
    assert names[0] == "You" and any("Codex" in n for n in names) and any("Claude Code" in n for n in names)
    assert lanes.locator(".ac-tick").count() == 2                     # your two messages
    assert re.match(r"\d\d:\d\d", lanes.locator(".ac-axis span").first.text_content())
    assert page.locator("#acClaim").inner_text() == "2 runs on this task, all finished"
    # a bar selects its run in the list and opens its detail
    claude = bars.nth(1)                                               # lanes in order of first run: Codex, Claude
    claude.click()
    assert claude.get_attribute("aria-pressed") == "true"
    det = page.locator("#acDetail")
    assert "Claude Code" in det.locator(".detail-head").inner_text()
    assert page.locator("#acList [aria-selected=true]").get_attribute("data-ev") == claude.get_attribute("data-ev")
    usage = det.locator(".detail-section", has_text="Usage")
    assert usage.count() == 1 and usage.inner_text().strip() != "Usage"   # values, or "not reported by …"
    # Compare: a box in each run's detail, then the header's Compare runs
    det.locator("[data-acpick]").check()
    bars.nth(0).click()
    det.locator("[data-acpick]").check()
    assert page.evaluate("THR.pick.size") == 2
    page.locator("#acCompare").click()
    page.wait_for_selector("#tkcmp", state="visible")
    assert page.locator("#tkcmpbody tr").first.locator("td").count() == 2
    page.locator("#tkcmpbody [data-choose]").first.click()             # fills the composer: Runs shows it
    page.wait_for_function("() => SCREEN === 'conversation' && /^I choose/.test($('#tktext').value)")
    show(page)
    # Send on…: a menu of agents; Continue: the same agent answers next, in the conversation
    det.locator("[data-act=sendon]").click()
    page.wait_for_selector("#menu .mi")
    assert "Send to" in page.locator("#menu").inner_text()
    page.keyboard.press("Escape")
    det.locator("[data-act=continue]").click()
    page.wait_for_function("() => SCREEN === 'conversation'")
    assert page.locator("#tktext").input_value() == "@codex "
    # Files, docked Office text: Add to the task message lands in the (shown) composer
    (ember["home"] / "Alpha" / "report.docx").write_bytes(b"PK\x03\x04\x00 first")
    page.locator("#tktext").fill("")
    page.evaluate("setScreen('files')")
    page.locator("#fslist .fname", has_text="report.docx").click()
    page.wait_for_function("() => $('#docpv').open && $('#docpv').classList.contains('docked') && $('#docpvbody table')")
    page.locator("#docpvadd").click()
    page.wait_for_function("() => SCREEN === 'conversation' && $('#tktext').value.startsWith('--- Document: ')")
    # the keyboard, the filter and Export log
    show(page)
    opts = page.locator("#acList [role=option]")
    opts.nth(1).focus()
    page.keyboard.press("ArrowUp")
    assert opts.nth(0).get_attribute("aria-selected") == "true"
    assert page.evaluate("document.activeElement.dataset.ev") == opts.nth(0).get_attribute("data-ev")
    page.keyboard.press("End")
    assert opts.nth(1).get_attribute("aria-selected") == "true"
    page.keyboard.press("Enter")                                  # opens: the focus goes to the detail
    assert page.evaluate("document.activeElement.tagName") == "H2"
    title = page.locator("#acDetail h2").inner_text().strip()          # the event opened: its own title
    assert title and title[:40] in opts.nth(1).inner_text()
    # filter by agent, then by text
    page.locator("#acFilterBtn").click()
    page.locator("#acAgent").select_option("claude")
    assert opts.count() == 1 and "Cl" in opts.first.inner_text()
    assert "Filter · 1" in page.locator("#acFilterBtn").inner_text()
    page.locator("#acClear").click()
    page.locator("#acQ").fill("notes title")
    # the fake agents echo what they were sent, and the second run was sent the chat so far: it matches too
    assert any("Fix the notes title" in t for t in opts.all_inner_texts())
    page.locator("#acClear").click()
    assert opts.count() == 2
    # Export log: a Markdown download with the exact prompt; JSON the same, as data
    page.locator("#acExport").click()
    with page.expect_download() as dl:
        page.locator("#menu .mi", has_text="Markdown").click()
    d = dl.value
    assert d.suggested_filename.endswith(".md")
    md = open(d.path(), encoding="utf-8").read()
    assert "Fix the notes title" in md and "read notes.md and check the title" in md
    js = page.evaluate("fetch(`/api/task/export?task=${TK.cur.id}&format=json`).then(r => r.json())")
    assert any("read notes.md" in (r.get("sent") or "") for r in js["runs"])
    # live: a run started while the screen is shown appears without a reload
    page.evaluate("api('/api/runs', {task: TK.cur.id, text: 'one more look', targets: [{agent: 'codex', model: '', mode: 'read'}]})")
    page.wait_for_function("() => document.querySelectorAll('#acList [role=option]').length === 3", timeout=15000)
    page.locator("#acList [role=option]").last.click()
    assert "one more look" in page.locator("#acDetail .prompt-box").inner_text()


def test_a_review_loop_shows_the_review_and_the_check_ember_ran(page, ember):
    repo = ember["home"] / "Repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n")
    git_repo(repo)
    thread_task(page, repo, stay_in_panes=True)
    # the writer first asks to run `make test` (fake Codex waits on "run"): server.py's start_loop tags the
    # run with its loop only after starting it, so an instant writer could end before it is tagged
    page.evaluate("api('/api/loop', {task: TK.cur.id, brief: '@write app.py: x = 2\\nthen run the tests', writer: {agent: 'codex', model: ''},"
                  " reviewer: {agent: 'claude', model: ''}, check: 'grep -q 2 app.py', rounds: 1})")
    page.wait_for_function("() => THR.th.asks && THR.th.asks.length", timeout=20000)
    page.evaluate("api('/api/codex/approve', {id: THR.th.asks[0].id, decision: 'accept'})")
    try:
        page.wait_for_function("() => THR.th.entries.some(e => e.kind === 'check')", timeout=40000)
    except Exception:
        raise AssertionError(json.dumps(page.evaluate("({e: THR.th.entries.map(e => [e.kind, e.verdict, e.exit, (e.text||e.error||'').slice(0,80)]),"
                                                      " r: THR.th.runs.map(r => [r.agent, r.role, r.status, r.error])})"))[:3000])
    show(page)
    opts = page.locator("#acList [role=option]")
    page.wait_for_function("() => /Reviewed revision [0-9a-f]{7}/.test(document.querySelector('#acList').textContent)")
    # the fake reviewer's echo holds the prompt's "VERDICT: approve" first, which server.py's greedy match keeps
    assert re.search(r"Reviewed revision [0-9a-f]{7}\nApproved", page.locator("#acList").inner_text())
    writer = opts.filter(has_text="check passed")
    assert writer.count() == 1
    writer.click()
    out = page.locator("#acDetail .detail-section", has_text="Test output")
    assert "Passed" in out.inner_text() and "Ember verified" in out.inner_text() and "grep -q 2 app.py" in out.inner_text()
    # Jump to Diff: the review screen at that run's exact revision
    page.evaluate("document.addEventListener('ember:screen', e => window.__scr = e.detail)")
    page.locator("#acDetail [data-jump=diff]").click()
    d = page.evaluate("window.__scr")
    rev = page.evaluate("THR.th.entries.find(e => e.kind === 'revision').revision")
    assert d["name"] == "review" and d["opts"]["rev"] == rev and d["opts"]["run"]


def test_councils_verdicts_comments_and_a_running_run(page, ember):
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    page.evaluate("api('/api/council', {task: TK.cur.id, question: 'which is safer?', mode: 'read',"
                  " members: [{agent: 'claude', model: ''}, {agent: 'codex', model: ''}], chair: {agent: 'codex', model: ''}})")
    settled(page, 4)
    page.evaluate("api('/api/task/verdict', {task: TK.cur.id, verdict: 'changes', note: 'rename x'})")
    page.evaluate("api('/api/task/comments', {task: TK.cur.id, op: 'add', path: 'notes.md', line: 1, side: 'new', rev: '', text: 'typo here'})")
    show(page)
    lst = page.locator("#acList")
    page.wait_for_function("() => /commented on notes.md:1/.test(document.querySelector('#acList').textContent)")
    assert "Council: which is safer?" in lst.inner_text() and "You requested changes" in lst.inner_text()
    # Runs (desk p5): the council's answers side by side, the chair's citations linked
    assert page.locator("#acLanes .ac-lname", has_text="Council").count() == 1
    page.locator("#acLanes .ac-bar.ag-council").click()
    det = page.locator("#acDetail")
    ans = det.locator(".ac-ans")
    assert ans.count() == 2 and "A1" in ans.nth(0).inner_text() and "A2" in ans.nth(1).inner_text()
    # the fake chair echoes its prompt, which asks it to cite [A1], [A2]: each is a link to that answer
    cite = det.locator(".ac-chair .ac-cite").first
    cite.wait_for()
    n = cite.get_attribute("data-n")
    cite.click()
    assert page.evaluate("document.activeElement.id") == "ac-ans-" + n
    lst.locator("[role=option]", has_text="Council").click()
    det = page.locator("#acDetail")
    assert det.locator(".ac-members .attached-row").count() == 2 and "Chair" in det.inner_text()
    page.locator("#acFilterBtn").click()
    page.locator("#acKind").select_option("comments")
    assert lst.locator("[role=option]").count() == 1 and "typo here" in det.inner_text()
    page.locator("#acKind").select_option("verdicts")
    assert lst.locator("[role=option]").count() == 1 and "rename x" in det.inner_text()
    page.locator("#acClear").click()
    # a run going: Live, Working, and the detail is not rebuilt under the reader every second
    page.evaluate("api('/api/runs', {task: TK.cur.id, text: 'slow please', targets: [{agent: 'claude', model: '', mode: 'read'}]})")
    page.wait_for_function("() => /Live/.test(document.querySelector('#acHead').textContent)", timeout=15000)
    lst.locator("[role=option]").last.click()
    assert "Running" in det.locator(".detail-head").inner_text() and "Working" in lst.locator("[role=option]").last.inner_text()
    page.evaluate("window.__h2 = document.querySelector('#acDetail h2')")
    page.wait_for_timeout(2500)
    assert page.evaluate("document.querySelector('#acDetail h2') === window.__h2")
    page.evaluate("api('/api/run/stop', {run: THR.th.runs.find(r => r.status === 'running').id})")
    page.wait_for_function("() => /Stopped/.test(document.querySelector('#acDetail .detail-head').textContent)", timeout=15000)
    assert "Live" not in page.locator("#acHead").inner_text()


def test_a_scrolled_prompt_keeps_its_place_when_the_view_is_rebuilt(page, ember):
    """Pierre, 2026-11-27: scrolling down a council member's prompt jumped back up at each poll."""
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    q = "\n".join(f"line {i} of a long question" for i in range(80))
    page.evaluate("q => api('/api/council', {task: TK.cur.id, question: q, mode: 'read',"
                  " members: [{agent: 'claude', model: ''}, {agent: 'codex', model: ''}], chair: {agent: 'codex', model: ''}})", q)
    settled(page, 4)
    # the conversation: a member's Details open, its prompt scrolled, then a re-render (each poll does one)
    page.locator("#tkconv .council .cvused summary").first.click()
    prompt = "[...document.querySelectorAll('#tkconv .council h5')].find(h => h.textContent === 'Prompt sent').nextElementSibling"
    assert page.evaluate(f"(() => {{ const p = {prompt}; p.scrollTop = 120; return p.scrollTop; }})()") == 120
    edit = ("THR.th = {...THR.th, entries: THR.th.entries.map("    # new content, as a member's answer streaming in
            "e => e.kind === 'run' && e.council ? {...e, sent: e.sent + ' (edited)'} : e)}")
    page.evaluate(f"{edit}; renderThread()")
    assert page.evaluate(f"{prompt}.textContent.endsWith('(edited)') && {prompt}.scrollTop") == 120   # the new prompt is in, and in place
    # Agent activity: the same, in the council's exact prompt
    show(page)
    page.locator("#acLanes .ac-bar.ag-council").click()
    box = "document.querySelector('#acDetail .prompt-box')"
    assert page.evaluate(f"(() => {{ {box}.scrollTop = 90; return {box}.scrollTop; }})()") == 90
    # a change in the thread (as a member's answer streaming in): the next poll rebuilds the detail
    page.evaluate(f"window.__box = {box}; {edit}")
    page.wait_for_function(f"() => {box} !== window.__box", timeout=5000)
    assert page.evaluate(f"{box}.scrollTop") == 90


def test_a_sub_agents_tools_are_marked_and_its_words_stay_out_of_the_reply(page, ember):
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    send(page, "@claude call a subagent")
    settled(page, 2)
    card = page.locator("#tkconv article.run").last
    assert "SUBTEXT" not in card.inner_text()             # the critic's own words are not the reply
    card.locator(".cvused > summary").click()
    rows = card.locator(".cvused > .act").inner_text()
    assert "Ran agent" in rows and "sub-agent · Read" in rows and "sub-agent · Ran agent" not in rows
