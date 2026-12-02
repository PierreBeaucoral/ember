"""Browser tests for what a running card pins from its agent: its latest to-do list over the live line,
sub-agent steps nested under their own Task by parent id, and the thinking count on the live line.

Run: EMBER_BROWSERS=chromium,webkit python3 -m pytest -q -s tests/test_browser_todos.py
Same harness as tests/test_browser_live_line.py: the live follow is stopped; tests set a run's fields
in THR.th and call renderThread(), as the next poll would.
"""
from test_browser import ember, page  # noqa: F401 (fixtures)
from test_browser_live_line import LINE, set_run, line_text
from test_browser_live_morph import CARD, SAME_DOM, STEP, live_task, stream

TODOS = [{"text": "Read the code", "status": "completed"}, {"text": "Edit server.py", "status": "in_progress"},
         {"text": "Run the tests", "status": "pending"}]


def test_the_latest_to_do_list_is_pinned_over_the_live_line(page, ember):
    """The list is static markup patched in place by morph with the card's other parts: after each update
    the card is what innerHTML would have made of it (SAME_DOM)."""
    rid = live_task(page, ember)
    card = page.locator(CARD % rid)
    assert card.locator(".cvtodo").count() == 0                 # nothing to pin yet
    set_run(page, rid, todos=TODOS)
    todo = card.locator("ul.cvtodo")
    assert todo.locator(".cvth").inner_text() == "To-do · 1 of 3 done"
    items = todo.locator("li:not(.cvth)")
    assert items.locator("span").all_inner_texts() == ["Read the code", "Edit server.py", "Run the tests"]
    assert [items.nth(i).get_attribute("class") for i in range(3)] == ["done", "now", ""]
    assert (items.nth(0).locator("i").inner_text(), items.nth(1).locator("i").inner_text()) == ("✓", "•")
    assert todo.evaluate("el => el.nextElementSibling.className") == "cvnow"   # right over the live line
    assert page.evaluate(SAME_DOM) is True
    stream(page, rid, step=dict(STEP))
    assert card.locator(".cvmain > .cvsteps + .cvtodo + .cvnow").count() == 1   # the last steps, the list, the line
    assert page.evaluate(SAME_DOM) is True

    set_run(page, rid, todos=TODOS[:2] + [{"text": "Run the tests", "status": "completed"}])   # the latest replaces
    assert todo.locator(".cvth").inner_text() == "To-do · 2 of 3 done" and card.locator(".cvtodo").count() == 1
    many = [{"text": f"Step {i + 1}", "status": "completed" if i < 11 else "in_progress"} for i in range(12)]
    set_run(page, rid, todos=many)
    assert todo.locator("li:not(.cvth):not(.more)").count() == 8 and todo.locator(".more").inner_text() == "+4 more"
    assert todo.locator("li.now span").inner_text() == "Step 12"  # the eight shown hold the one in progress
    set_run(page, rid, todos=[{"text": "Old plan", "status": "cancelled"}, TODOS[2]])
    assert todo.locator(".cvth").inner_text() == "To-do · 1 of 2 done" and todo.locator("li.done em").inner_text() == "cancelled"
    assert page.evaluate(SAME_DOM) is True
    set_run(page, rid, status="done")
    assert card.locator(".cvtodo, .cvnow").count() == 0           # the run ended: nothing is pinned any more
    assert page.evaluate(SAME_DOM) is True


def test_sub_agent_steps_nest_under_their_own_task_by_parent_id(page, ember):
    """Two sub-agents at once interleave their steps: each goes under the Task/Agent row whose tool_use id
    launched it (parent), wherever that row is; one whose parent is not in the list stays flat."""
    def sub(kind, text, parent):
        return {"kind": kind, "text": text, "status": "completed", "sub": True, "parent": parent}
    steps = [STEP,
             {"kind": "Task", "text": "Task: review the server", "status": "completed", "tool": "ta"},
             {"kind": "Agent", "text": "Agent: map the page", "status": "started", "tool": "tb"},
             sub("read", "read: index.html", "tb"),       # B's step, right after A's row
             sub("bash", "ran pytest -q", "ta"),
             sub("read", "read: server.py", "ta"),
             sub("read", "read: nowhere.md", "gone")]     # its Task is not in this list
    rid = live_task(page, ember, steps=steps)
    card = page.locator(CARD % rid)
    details = card.locator("details.cvused")
    details.locator("summary").click()
    top = details.locator(":scope > .act > ul.cvsteps > li.cvstep")
    assert [row.locator(":scope > span").inner_text() for row in top.all()] == [
        "Ran ls", "Ran agent review the server", "Ran agent map the page", "sub-agent · Read nowhere.md"]
    assert top.nth(1).locator(":scope > ul.cvsteps.sub > li.cvstep").all_inner_texts() == [
        "sub-agent · Ran pytest -q", "sub-agent · Read server.py"]
    assert top.nth(2).locator(":scope > ul.cvsteps.sub > li.cvstep").all_inner_texts() == ["sub-agent · Read index.html"]
    assert details.locator(".cvsteps.sub").count() == 2 and details.locator("li.cvstep").count() == 7
    # the compact card shows the last three steps: their Tasks are cut off, so they stay flat
    compact = card.locator(".cvmain > .cvsteps > li.cvstep")
    assert compact.count() == 3 and card.locator(".cvmain > .cvsteps .cvsteps.sub").count() == 0


def test_the_live_line_says_how_much_the_agent_thought(page, ember):
    rid = live_task(page, ember)
    line = page.locator(LINE % rid)
    assert line.locator("b").inner_text() == "Thinking"          # nothing thought, or an agent that does not say
    set_run(page, rid, thinking=1200)
    assert line.locator("b").inner_text() == "Thinking · ~1.2k tokens"
    assert line_text(page, rid).startswith("Thinking · ~1.2k tokens · 0:2")
    set_run(page, rid, thinking=500)
    assert line.locator("b").inner_text() == "Thinking · ~500 tokens"
    stream(page, rid, words="The answer has started.")
    assert line.locator("b").inner_text() == "Writing" and "~" not in line_text(page, rid)
    stream(page, rid, step={"kind": "bash", "text": "ran ls", "status": "started"})
    assert line.locator("b").inner_text() == "Ran ls" and "~" not in line_text(page, rid)
