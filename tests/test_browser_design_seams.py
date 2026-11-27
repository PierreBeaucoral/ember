"""Browser tests: the seams between the redesign's screens (2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_seams.py
Each screen was built and tested on its own; these check what one screen hands
another: a verdict from Code review shows in the conversation with its revision
and the open-comment count, Agent activity's Diff opens that exact revision, and
the Project graph's Open diff selects the file.
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_browser import ember, page  # noqa: F401,E402 (fixtures)
from test_browser_design_review import thread_task, git  # noqa: E402


def _repo_task(page, ember):
    repo = ember["home"] / "Seams"
    (repo / "src").mkdir(parents=True)
    git(repo, "init", "-q"); git(repo, "config", "user.email", "t@t"); git(repo, "config", "user.name", "t")
    (repo / "src" / "a.py").write_text("import b\n")
    (repo / "src" / "b.py").write_text("X = 1\n")
    git(repo, "add", "."); git(repo, "commit", "-qm", "base")
    thread_task(page, repo, "Change b\n@write src/b.py: X = 2\\n")
    return repo


def test_request_changes_shows_in_the_conversation_with_the_open_comment_count(page, ember):
    _repo_task(page, ember)
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.files.length")
    page.locator(".gdl.p code").first.click()
    page.locator("#gdtext").fill("Why 2?")
    page.locator("#gdtext").press("Control+Enter")
    page.wait_for_function("() => GD.comments[0] && GD.comments[0].id")
    page.locator("#gdchanges").click()                                   # verdict + comments into the message
    page.wait_for_function("() => SCREEN === 'conversation' && /Why 2\\?/.test($('#tktext').value)")
    page.wait_for_function("() => /requested a change/.test($('#tkconv').textContent)", timeout=15000)
    text = page.locator("#tkconv").inner_text()
    assert "1 unresolved comment" in text                                 # the last comment entry's `open`


def test_activity_diff_opens_the_exact_revision_and_graph_opens_the_file(page, ember):
    repo = _repo_task(page, ember)
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-qam", "b = 2")
    rev = git(repo, "rev-parse", "HEAD")
    # Agent activity's Diff: setScreen("review", {run, rev, base}) → that range
    page.evaluate("setScreen('review', %s)" % json.dumps({"rev": rev, "base": head}))
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.files.length")
    assert page.evaluate("GD.data.revision") == rev
    assert "src/b.py" in page.locator("#gdfiles").text_content()
    page.evaluate("setScreen('conversation')")
    page.wait_for_function("() => !$('#gd').open")
    # the Project graph's Open diff: {path} relative to the task folder selects that file
    (repo / "src" / "a.py").write_text("import b\nY = 3\n")
    page.evaluate("setScreen('review', {path: 'src/a.py'})")
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.files.length >= 1")
    page.wait_for_function("() => GD.data.files[GD.file] && GD.data.files[GD.file].path.endsWith('src/a.py')")


def test_opening_another_task_leaves_a_screen_showing_the_first_tasks_file(page, ember):
    """Referee 2026-11-27 M3: Output review on task A's figure, then task B opened (Home, the
    project menu): the screen must not stay on A's file, nor send it into B's message box."""
    from test_browser import png
    a = ember["home"] / "TaskA"
    a.mkdir()
    (a / "fig.png").write_bytes(png(40, 30))
    thread_task(page, a, "first task")
    ta = page.evaluate("TK.cur.id")
    b = ember["home"] / "TaskB"
    b.mkdir()
    thread_task(page, b, "second task")
    tb = page.evaluate("TK.cur.id")
    page.wait_for_timeout(500)                                           # thread_task's own openTask(B) settles
    page.evaluate("id => openTask(id)", ta)
    page.wait_for_function("id => TK.cur && TK.cur.id === id", arg=ta)
    page.evaluate("([p, id]) => openReview(p, 'task', id)", [str(a / "fig.png"), ta])
    page.wait_for_function("id => SCREEN === 'output' && RV.task === id", arg=ta)
    page.evaluate("id => openTask(id)", tb)
    page.wait_for_function("id => TK.cur.id === id && SCREEN === 'conversation'", arg=tb)
    assert "fig.png" not in page.locator("#tktext").input_value()
