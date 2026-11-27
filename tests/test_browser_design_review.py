"""The Code review screen (design 2026-11-27): Review changes as a full screen beside the
task's condensed conversation (>= 1200 px), a drawer below; line comments kept per task as
threads (reply, resolve), your Approve / Request changes in the thread.
Run: EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_review.py"""
import json
import subprocess

import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import ember, page, _new_task  # noqa: F401,E402 (fixtures)


def thread_task(page, folder, text):
    """A Codex thread task in `folder` whose first message is `text` (the fake Codex runs @write lines)."""
    page.evaluate("setLayout('panes')")
    page.evaluate("tkDraftChat('codex', %s)" % json.dumps(str(folder)))
    page.locator("#tktext").fill(text)
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => tkThreadOn() && THR.th.runs.length && THR.th.runs.every(r => r.status !== 'running')",
                           timeout=20000)
    page.evaluate("setLayout('task')")
    page.wait_for_function("() => state.layout === 'task' && TK.cur && !TK.inPane")


def comments(page):
    return page.evaluate("api('/api/task/comments?task=' + TK.cur.id)")["comments"]


def git(repo, *a):
    return subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def test_the_review_screen_comments_threads_and_verdicts(page, ember):
    repo = ember["home"] / "Repo"
    (repo / "src").mkdir(parents=True)
    git(repo, "init", "-q"); git(repo, "config", "user.email", "t@t"); git(repo, "config", "user.name", "t")
    (repo / "src" / "nav.js").write_text("function onTap(e){\n  closeMenu();\n}\n")
    git(repo, "add", "."); git(repo, "commit", "-qm", "base")
    thread_task(page, repo, "Fix the menu\n@write src/nav.js: function onTap(e){\\n  e.stopPropagation();\\n}\\n")
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('docked') && GD.data && GD.data.files.length")
    assert page.evaluate("$('#gd').parentElement.id") == "scr-review"
    assert page.locator("#scr-review").is_visible() and not page.locator("#tkmain").is_visible()
    assert "src/nav.js" in page.locator("#gdfiles").text_content()
    assert "Fix the menu" in page.locator("#gdchat").inner_text()            # the condensed conversation
    assert page.locator("#gdtask").inner_text() == page.evaluate("TK.cur.title")
    assert "Working tree" in page.locator("#gdrev").inner_text() and "Codex" in page.locator("#gdrevby").inner_text()
    assert page.locator("#gdapprove").is_enabled() and page.locator("#gdchanges").is_disabled()   # nothing to request yet
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # a comment on a line: stored in the task (a thread), a pin on the line, and still ready to send
    page.locator(".gdl.p code").first.click()
    page.locator("#gdtext").fill("Say why it stops here")
    page.locator("#gdtext").press("Control+Enter")
    page.wait_for_function("() => document.querySelector('#gddiff .inline-comment') && GD.comments[0] && GD.comments[0].id")
    cs = comments(page)
    assert len(cs) == 1 and cs[0]["text"] == "Say why it stops here" and cs[0]["by"] == "you"
    assert (cs[0]["path"], cs[0]["side"], cs[0]["rev"], cs[0]["status"]) == ("src/nav.js", "new", "", "open")
    assert page.locator("#gddiff .comment-pin").inner_text() == "1"
    assert "1 open / 1 comment" in page.locator("#gdncom").inner_text()
    assert page.locator("#gdchanges").is_enabled()

    # an agent's comment shows its avatar; a write meanwhile (409) is re-applied on the new revision
    page.evaluate("""api('/api/task/comments', {task: TK.cur.id, op: 'add', path: 'src/nav.js', line: 1, side: 'new',
                     text: 'Check the keyboard path too', by: 'claude'})""")
    page.evaluate("GD.cdoc.revision = 0")                                 # stale for sure: the reply gets a 409
    mine = page.locator("#gddiff .inline-comment", has_text="Say why it stops here")
    mine.get_by_role("button", name="Reply in thread").click()
    page.locator("#gdrtext").fill("It stops the bubbling")
    page.locator("#gdrtext").press("Control+Enter")
    page.wait_for_function("() => GD.cdoc.comments.some(c => c.parent && c.text === 'It stops the bubbling')")
    cs = comments(page)
    assert [c["parent"] for c in cs].count(cs[0]["id"]) == 1             # the reply, after a 409 and a retry
    page.wait_for_function("() => document.querySelectorAll('#gddiff .inline-comment').length === 2")
    assert page.locator("#gddiff .av-claude").count() == 1
    mine.get_by_role("button", name="Mark resolved").click()
    page.wait_for_function("() => GD.cdoc.comments.some(c => c.status === 'resolved')")
    assert page.get_by_role("button", name="Reopen").count() == 1
    assert "Resolved by You" in page.locator("#gddiff .comment-resolved").inner_text()

    # Request changes: the verdict, and the open comments into the message to Codex; back to the conversation
    assert page.locator("#gdchanges").inner_text() == "Request changes (1)"            # the agent's open thread
    page.locator("#gdchanges").click()
    page.wait_for_function("() => !$('#gd').open && SCREEN === 'conversation'")
    msg = page.locator("#tktext").input_value()
    assert msg.startswith("@codex ") and "Check the keyboard path too" in msg and "Say why it stops here" not in msg  # resolved: not sent
    page.wait_for_function("() => document.activeElement.id === 'tktext'")
    th = page.evaluate("api('/api/thread?task=' + TK.cur.id)")
    assert [e["verdict"] for e in th["entries"] if e["kind"] == "verdict"][-1] == "changes"

    # Accept revision (desk · p4, the verdict bar): the open thread resolved, then your approval in the thread
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.files.length")
    page.locator("#gdapprove").click()
    page.wait_for_function("() => /You accepted/.test($('#toasts').textContent)")
    assert all(c["status"] == "resolved" for c in comments(page) if not c.get("parent"))
    th = page.evaluate("api('/api/thread?task=' + TK.cur.id)")
    v = [e for e in th["entries"] if e["kind"] == "verdict"]
    assert v and v[-1]["verdict"] == "approve" and v[-1]["by"] == "you" and v[-1]["rev"] == ""

    # an exact revision (a thread's revision chip): its sha in the top bar and on new comments
    (repo / "src" / "nav.js").write_text("function onTap(e){\n  e.preventDefault();\n}\n")
    git(repo, "commit", "-qam", "two")
    a, b = git(repo, "rev-parse", "HEAD~1"), git(repo, "rev-parse", "HEAD")
    page.evaluate(f"openChanges(tkDir(TK.cur), TK.cur.id, false, {{from: '{a}', to: '{b}'}})")
    page.wait_for_function(f"() => $('#gd').open && GD.data && GD.data.revision === '{b}'")
    assert page.locator("#gdsum").inner_text().startswith("Revision " + b[:7])
    assert page.locator("#gdrev").inner_text() == b[:7] and not page.locator("#gdbase").is_visible()
    page.locator(".gdl.p code").first.click()
    page.locator("#gdtext").fill("on the commit")
    page.locator("#gdtext").press("Control+Enter")
    page.wait_for_function("() => GD.comments.length && GD.comments.every(c => c.id)")
    assert comments(page)[-1]["rev"] == b
    # the rail back to the conversation closes the screen; a reload never lands on an empty one
    page.locator("#tasktabs [data-screen=conversation]").click()
    page.wait_for_function("() => !$('#gd').open && $('#tkmain').offsetParent")
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open")
    page.reload()
    page.wait_for_function("() => typeof SCREEN !== 'undefined'")
    assert page.evaluate("SCREEN") == "conversation"


def test_a_plain_folder_task_reviews_since_the_start_and_narrow_is_a_drawer(page, ember):
    folder = ember["home"] / "Notes"
    folder.mkdir()
    (folder / "draft.md").write_text("old line\n")
    thread_task(page, folder, "Fix the draft\n@write draft.md: new line\\n")
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.snapshot && GD.data.files.length")
    assert page.locator("#gdsum").inner_text() == "Since the task started · 1 file"
    assert page.locator("#gdrev").inner_text() == "Since the task started"
    page.locator(".gdl.p code").first.click()
    page.locator("#gdtext").fill("Keep the old line too")
    page.locator("#gdtext").press("Control+Enter")
    page.wait_for_function("() => GD.comments[0] && GD.comments[0].id")
    assert comments(page)[0]["rev"] == ""                                  # no commit in a plain folder
    # desk · p4: Changes has no reply box of its own (the Conversation tab is beside it); its file column says how to move
    assert not page.locator("#gdreply").is_visible() and page.locator("#gdclose").is_visible()

    # 900 x 700: a drawer over the conversation, the files a select, nothing wider than the window
    page.set_viewport_size({"width": 900, "height": 700})
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('drawer')")
    assert page.evaluate("$('#gd').parentElement === document.body")
    assert page.locator("#gdfilesel").is_visible() and not page.locator("#gdfiles").is_visible()
    assert page.locator("#gdback").is_visible() and not page.locator("#gdchat").is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#gdback").click()
    page.wait_for_function("() => !$('#gd').open && SCREEN === 'conversation'")
    assert page.locator("#tkcomposer").is_visible()
    # the Code review button in the rail opens the drawer at this width too
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('drawer')")
    page.keyboard.press("Escape")
    page.wait_for_function("() => !$('#gd').open && SCREEN === 'conversation'")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_folder_without_a_task_and_the_screen_controls(page, ember):
    alpha = ember["home"] / "Alpha"
    git(alpha, "init", "-q"); git(alpha, "config", "user.email", "t@t"); git(alpha, "config", "user.name", "t")
    (alpha / "README.md").write_text("# Alpha\nold\n")
    git(alpha, "add", "README.md"); git(alpha, "commit", "-qm", "b")
    (alpha / "README.md").write_text("# Alpha\nnew\n")
    # from the Workspace: the screen, no verdict without a task, and back to the Workspace
    page.evaluate("setLayout('workspace')")
    page.evaluate("openTerm('claude', {cwd: %s, label: 'claude · Alpha'})" % json.dumps(str(alpha)))
    page.wait_for_function("[...TM.terms.values()].some(t => t.kind === 'claude' && t.id)")
    page.evaluate("openChanges(%s)" % json.dumps(str(alpha)))
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.files.length && $('#gd').parentElement.id === 'scr-review'")
    assert page.locator("#gdapprove").is_disabled() and "task" in page.locator("#gdapprove").get_attribute("title")
    assert page.locator("#gdchanges").is_disabled() and page.locator("#gdreply").is_disabled()
    assert page.locator("#gdtask").inner_text() == "Alpha"
    page.locator("#gdclose").click()
    page.wait_for_function("() => !$('#gd').open && state.layout === 'workspace' && SCREEN === 'conversation'")
    # Send to Claude types the comments into the Claude terminal in that folder, back in the Workspace
    page.evaluate("openChanges(%s)" % json.dumps(str(alpha)))
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('docked') && GD.data")
    page.locator(".gdl.p code").first.click()
    page.locator("#gdtext").fill("keep the old title")
    page.locator("#gdtext").press("Control+Enter")
    page.locator("#gdsend").click()
    page.wait_for_function("() => !$('#gd').open && state.layout === 'workspace' && /typed in the Claude terminal/.test($('#toasts').textContent)")

    # a one-agent task: a stored comment does not turn its conversation into a thread
    _new_task(page, ember["home"] / "Beta", "codex", "say hi")
    page.wait_for_function("() => /echo: say hi/.test($('#tkconv').textContent)", timeout=10000)
    (ember["home"] / "Beta" / "b.md").write_text("b\n")
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.files.length")
    page.locator(".gdl.p code").first.click()
    page.locator("#gdtext").fill("why b")
    page.locator("#gdtext").press("Control+Enter")
    page.wait_for_function("() => GD.comments[0] && GD.comments[0].id")
    # ⋯ in the drawer (a modal): its menu shows and fills the window; Esc closes the menu only
    page.set_viewport_size({"width": 900, "height": 700})
    page.wait_for_function("() => $('#gd').classList.contains('drawer')")
    page.locator("#gdfull").click()
    page.get_by_role("menuitem", name="Fill the window").click()
    assert page.evaluate("$('#gd').classList.contains('full')")
    page.locator("#gdfull").click()
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.getElementById('menu')")
    assert page.evaluate("$('#gd').open")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_function("() => $('#gd').classList.contains('docked')")
    # Open file: the Files pane shows it
    page.locator("#gdopen").click()
    page.wait_for_function("() => state.layout !== 'task' && /b\\.md/.test(decodeURIComponent($('#fsframe').src || ''))")
    page.evaluate("openTask(TK.cur.id)")
    page.wait_for_function("() => state.layout === 'task' && /echo: say hi/.test($('#tkconv').textContent)")
    assert not page.evaluate("tkThreadOn()")


def test_leaving_the_review_drawer_for_another_screen_closes_it(page, ember):
    folder = ember["home"] / "Drawer"
    folder.mkdir()
    (folder / "a.md").write_text("one\n")
    thread_task(page, folder, "Edit a\n@write a.md: two\\n")
    page.set_viewport_size({"width": 900, "height": 700})
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && !$('#gd').classList.contains('docked')")   # the drawer below 1200 px
    for name in ("activity", "graph", "output", "conversation"):
        page.evaluate("setScreen('review')")
        page.wait_for_function("() => $('#gd').open")
        page.evaluate(f"setScreen('{name}')")
        page.wait_for_function("() => !$('#gd').open")                  # never left over the next screen
