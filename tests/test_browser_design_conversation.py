"""Browser tests: the Conversation screen of the 2026-11-27 design.

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_conversation.py
Same harness as tests/test_browser.py. The task sidebar groups tasks and shows each
agent's live state, the feed turns thread events (verdicts, comments, accepted outputs)
into coordination rows, the change card opens Review changes, the paperclip attaches a
file of the task's folder, and 900 px folds the sidebar into a drawer without overflow.
"""
import json
import time

from test_browser import ember, page  # noqa: F401 (fixtures)
from test_browser_team import open_thread_task, send, settled


def to_task_view(page):
    page.evaluate("setLayout('task')")
    page.evaluate("openTask(TK.cur.id)")
    page.wait_for_function("() => tkThreadOn() && $('#tkconv .run')", timeout=10000)


def append(page, ember, entries):
    """Thread events as the server writes them (thread_add), then the view reads the file again."""
    tid = page.evaluate("TK.cur.id")
    f = next(ember["home"].rglob(f"threads/{tid}.jsonl"))
    with open(f, "a") as h:
        for i, e in enumerate(entries):
            h.write(json.dumps({"id": f"t{i}", "ts": time.time(), **e}) + "\n")
    page.evaluate("openTask(TK.cur.id)")


def test_the_sidebar_groups_tasks_and_shows_each_agents_state(page, ember):
    open_thread_task(page, ember["home"] / "Alpha")
    send(page, "@claude @opencode name three risks")
    settled(page, 3)
    to_task_view(page)
    assert "RECENT" in page.locator("#tkgroups").inner_text().upper()
    assert page.locator("#tkgroups .tkrow[aria-current=true]").count() == 1
    assert page.locator("#tkProj b").inner_text() == "Alpha"
    rows = page.locator("#tkagents .tkag")
    page.wait_for_function("() => $('#tkagents').querySelectorAll('.tkag').length === 3")
    text = page.locator("#tkagents").inner_text()
    assert "Codex" in text and "Claude" in text and "OpenCode" in text and "Ready" in text
    assert rows.first.locator(".stat.done").count() == 1                      # colour and text
    # a run that works and an approval that waits: Working, Needs you, and the top bar says so
    page.evaluate("TK.abort.abort()")                                          # the live poll would undo these
    page.evaluate("THR.th.runs.find(r => r.agent === 'codex').status = 'running'; renderTaskHead()")
    assert "Working" in page.locator("#tkagents").inner_text()
    assert page.locator("#tkstate").inner_text() == "Waiting for Codex"
    page.evaluate("THR.th.asks = [{id: 'x', agent: 'claude', run: 'r'}]; renderTaskHead()")
    assert "Needs you" in page.locator("#tkagents").inner_text()
    assert page.locator("#tkstate").inner_text() == "Needs you"
    # participants and the branch card (a plain folder)
    assert "4 participants" in page.locator("#tkmeta").inner_text()
    page.wait_for_function("() => /Plain folder/.test($('#tkbranch').textContent)")
    # the + of Agents opens the To: dialog (the list is a drawer behind ☰ on Conversation, desk P3)
    page.locator("#tkListToggle").click()
    page.locator("#tkAgentAdd").click()
    page.wait_for_selector("#tktodlg", state="visible")


def test_thread_events_become_coordination_rows(page, ember):
    open_thread_task(page, ember["home"] / "Alpha")
    to_task_view(page)
    run = page.evaluate("THR.th.runs[0].id")
    append(page, ember, [
        {"kind": "verdict", "run": run, "verdict": "changes", "revision": "a74cb91f00", "unresolved": 1},
        {"kind": "comment", "by": "claude", "path": str(ember["home"] / "Alpha" / "nav.ts"), "line": 84,
         "text": "Handle keyboard activation too."},
        {"kind": "resolved", "by": "you", "path": str(ember["home"] / "Alpha" / "nav.ts")},
        {"kind": "verdict", "by": "claude", "verdict": "approve", "revision": "e8f31c2aa0"},
        {"kind": "accepted", "path": str(ember["home"] / "Alpha" / "chart.png"), "resolved": 2},
        {"kind": "comment", "text": "no author given"},
        {"kind": "something-new", "text": "NOT SHOWN"},
    ])
    page.wait_for_function("() => /accepted output/.test($('#tkconv').textContent)", timeout=10000)
    rows = [r.strip() for r in page.locator("#tkconv .coordination").all_inner_texts()]
    joined = "\n".join(rows)
    assert "Codex accepted the task" in joined                                 # the first run
    assert any("Codex requested a change" in r and "1 unresolved comment" in r for r in rows)
    assert any("Claude commented on" in r and "nav.ts:84" in r for r in rows)
    assert any("You resolved a comment" in r for r in rows)
    assert any("You commented" in r and "no author given" in r for r in rows)       # never an agent by default
    assert any("Claude approved revision" in r and "e8f31c2a" in r and "Approved" in r for r in rows)
    assert any("You accepted output" in r and "chart.png" in r and "2 comments resolved" in r for r in rows)
    assert "NOT SHOWN" not in page.locator("#tkconv").inner_text()             # unknown kinds: ignored
    # the answer's ⋯ menu: Send on…, Compare, Copy
    page.locator("#tkconv [data-runmenu]").first.click()
    items = page.locator("#menu [role=menuitem]").all_inner_texts()
    assert items[:2] == ["Send on…", "Compare"] and "Copy the answer" in items


def test_the_change_card_opens_review_changes(page, ember):
    alpha = ember["home"] / "Alpha"
    (alpha / "notes.md").write_text("one\n")
    open_thread_task(page, alpha)
    to_task_view(page)
    (alpha / "notes.md").write_text("one\ntwo\n")
    page.evaluate("tkSummary()")
    page.wait_for_function("() => /1 file changed/.test($('#tksum .change-card').textContent)")
    assert "+1" in page.locator("#tksum .change-card").inner_text()
    page.wait_for_function("() => $('#tkReviewN').textContent === '1' && !$('#tkReviewN').hidden")
    # View diff switches to the Code review screen, with this task's changes in it
    page.locator("#tksum [data-tk=review]").click()
    page.wait_for_function("() => SCREEN === 'review' && $('#gd').open && $('#scr-review').contains($('#gd'))")
    page.wait_for_function("() => /notes\\.md/.test($('#gdfiles').textContent)")
    page.locator("#gdclose").click()                                   # ← Conversation
    page.wait_for_function("() => SCREEN === 'conversation' && !$('#gd').open")
    page.evaluate("setScreen('conversation')")


def test_the_paperclip_attaches_a_file_of_the_task_folder_and_sends_it(page, ember):
    alpha = ember["home"] / "Alpha"
    (alpha / "brief.md").write_text("the brief\n")
    open_thread_task(page, alpha)
    to_task_view(page)
    page.locator("#tkclip").click()
    page.locator("#menu [role=menuitem]", has_text="brief.md").click()
    page.wait_for_selector("#tkattach .attachment")
    assert "brief.md" in page.locator("#tkattach").inner_text()
    assert f"Attached: {alpha / 'brief.md'}" in page.locator("#tktext").input_value()
    page.locator("#tktext").press("Home")
    page.locator("#tktext").type("read this")
    page.locator("#tktext").press("Meta+Enter")                                 # ⌘↵ sends too
    settled(page, 2)
    page.wait_for_function("() => [...document.querySelectorAll('#tkconv .thmsg .attachment')].some(a => /brief.md/.test(a.textContent))",
                           timeout=10000)
    assert page.locator("#tkattach").is_hidden()                               # the box is empty again
    assert "read this" in page.locator("#tkconv .thmsg").last.inner_text()


def test_900px_folds_the_sidebar_into_a_drawer_without_overflow(page, ember):
    open_thread_task(page, ember["home"] / "Alpha")
    page.set_viewport_size({"width": 900, "height": 700})
    to_task_view(page)
    assert not page.locator("#tklist").is_visible()
    page.locator("#tkListToggle").click()
    assert page.locator("#tklist").is_visible() and page.locator("#tkNew").is_visible()
    page.keyboard.press("Escape")
    assert not page.locator("#tklist").is_visible()
    assert page.locator("#tkcomposer").is_visible() and page.locator("#tksend").is_visible()
    box = page.locator("#tkReview").bounding_box()
    assert box["x"] + box["width"] <= 900
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("$('#tkmain').scrollWidth <= $('#tkmain').clientWidth")
    # Pause folds into More when the top bar is narrow, and stays reachable
    page.set_viewport_size({"width": 1440, "height": 900})
    page.evaluate("$('#gd').classList.add('docked'); document.body.classList.add('tk-review')")
    page.wait_for_function("() => !$('#tkPause').offsetParent")
    page.locator("#tkMore").click()
    page.locator("#menu [role=menuitem]", has_text="Pause").click()
    page.wait_for_function("() => THR.th.paused")
