"""Browser tests: the seams between the redesign's screens (2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_seams.py
Each screen was built and tested on its own; these check what one screen hands
another: Agent activity's Diff opens that exact revision, the Project graph's Open
diff selects the file, and another task never inherits a screen's file. (A verdict from
Code review showing in the conversation with the open-comment count is checked in
test_browser_design_review.py.)
"""
import json

from test_browser import ember, page, git, git_repo, png, thread_task  # noqa: F401 (fixtures)


def _repo_task(page, ember):
    repo = ember["home"] / "Seams"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("import b\n")
    (repo / "src" / "b.py").write_text("X = 1\n")
    git_repo(repo)
    thread_task(page, repo, "Change b\n@write src/b.py: X = 2\n")
    return repo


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
    a = ember["home"] / "TaskA"
    a.mkdir()
    (a / "fig.png").write_bytes(png(40, 30))
    thread_task(page, a, "first task")
    ta = page.evaluate("TK.cur.id")
    b = ember["home"] / "TaskB"
    b.mkdir()
    thread_task(page, b, "second task")
    tb = page.evaluate("TK.cur.id")
    page.wait_for_function("() => document.activeElement.id === 'tktitle'")   # thread_task's own openTask(B) settles (its last step)
    page.evaluate("id => openTask(id)", ta)
    page.wait_for_function("id => TK.cur && TK.cur.id === id", arg=ta)
    page.evaluate("([p, id]) => openReview(p, 'task', id)", [str(a / "fig.png"), ta])
    page.wait_for_function("id => SCREEN === 'output' && RV.task === id", arg=ta)
    page.evaluate("id => openTask(id)", tb)
    page.wait_for_function("id => TK.cur.id === id && SCREEN === 'conversation'", arg=tb)
    assert "fig.png" not in page.locator("#tktext").input_value()
