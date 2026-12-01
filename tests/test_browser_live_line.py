"""Browser tests for the live "what the agent does now" line on a run card.

Run: EMBER_BROWSERS=chromium,webkit python3 -m pytest -q -s tests/test_browser_live_line.py
Uses the same throwaway-home fixtures as test_browser_live_morph.py. The live follow is stopped;
tests update THR.th and call renderThread(), as the next poll would.
"""
import re

from test_browser import ember, page  # noqa: F401 (fixtures)
from test_browser_live_morph import CARD, STEP, live_task, stream

LINE = CARD % "%s" + " .cvnow"
TASK = {"kind": "Task", "text": "Task: inspect the project", "status": "completed"}
SUB_READ = {"kind": "read", "text": "read: notes.md", "status": "completed", "sub": True}
SUB_BASH = {"kind": "bash", "text": "ran pytest -q", "status": "completed", "sub": True}


def set_run(page, rid, **fields):
    """Apply one run update and render it, as the next thread poll would."""
    page.evaluate(
        "([rid, fields]) => { Object.assign(THR.th.runs.find(x => x.id === rid), fields); renderThread(); }",
        [rid, fields],
    )


def line_text(page, rid):
    return page.locator(LINE % rid).inner_text()


def test_line_shows_the_running_step_or_writing_or_thinking(page, ember):
    rid = live_task(page, ember)
    line = page.locator(LINE % rid)
    assert line.get_attribute("role") == "status"
    assert line.locator(".cvtyping i").count() == 3
    assert line.locator("b").inner_text() == "Thinking"
    assert line_text(page, rid).startswith("Thinking · 0:20"), line_text(page, rid)

    set_run(page, rid, ctx=None)  # the base fixture may report context; this case is deliberately absent
    stream(page, rid, words="The answer has started.")
    assert line.locator("b").inner_text() == "Writing"

    stream(page, rid, step={"kind": "bash", "text": "ran /bin/zsh -lc 'pytest -q tests/x.py'", "status": "started"})
    assert line.locator("b").inner_text() == "Ran pytest -q tests/x.py"
    assert line_text(page, rid).endswith(" · 1 step"), line_text(page, rid)

    set_run(page, rid, steps=[dict(STEP, text="ran ls", status="completed")])
    assert line.locator("b").inner_text() == "Writing"  # live answer plus only a finished tool step
    assert " · 1 step" in line_text(page, rid), line_text(page, rid)


def test_context_and_needs_you_appear_on_the_line(page, ember):
    rid = live_task(page, ember)
    line = page.locator(LINE % rid)
    set_run(page, rid, ctx=None)
    assert line.locator('span:has-text("context")').count() == 0

    set_run(page, rid, ctx={"context": 182000, "window": 258000})
    context = line.locator('span:has-text("context")')
    assert context.inner_text() == "182k / 258k context"
    assert "warn" not in (context.get_attribute("class") or "")

    set_run(page, rid, ctx={"context": 210000, "window": 258000})
    assert context.inner_text() == "210k / 258k context"
    assert context.get_attribute("class") == "warn"

    asks = [{"id": "q1", "run": rid, "agent": "codex", "kind": "command",
             "params": {"command": "pytest -q"}}]
    page.evaluate("asks => { THR.th.asks = asks; renderThread(); }", asks)
    assert line.locator(".stat.needs").inner_text() == "Needs you"


def test_elapsed_time_ticks_without_rendering_the_thread_again(page, ember):
    rid = live_task(page, ember)
    page.bring_to_front()
    # Headless browsers can report this tab hidden; emulate a visible user tab so poll() runs.
    page.evaluate("Object.defineProperty(document, 'hidden', {configurable: true, get: () => false})")
    line = page.locator(LINE % rid)
    clock = line.locator("[data-since]")
    started = page.evaluate("rid => String(THR.th.runs.find(x => x.id === rid).started)", rid)
    assert clock.get_attribute("data-since") == started
    before = clock.inner_text()
    assert re.fullmatch(r"0:2\d", before), before
    page.evaluate("() => new Promise(resolve => setTimeout(resolve, 1300))")
    after = clock.inner_text()
    if after == before:
        page.evaluate("tickSince()")  # drive the registered clock updater; no renderThread() or new markup
        after = clock.inner_text()
    assert after != before and re.fullmatch(r"0:2\d", after), (before, after)


def test_subagent_steps_nest_under_agent_in_the_full_tool_calls_list(page, ember):
    rid = live_task(page, ember, steps=[STEP, TASK, SUB_READ, SUB_BASH])
    card = page.locator(CARD % rid)
    details = card.locator("details.cvused")
    details.locator("summary").click()

    top = details.locator(":scope > .act > ul.cvsteps > li.cvstep")
    assert [row.locator(":scope > span").inner_text() for row in top.all()] == ["Ran ls", "Ran agent inspect the project"]
    nested = top.nth(1).locator(":scope > ul.cvsteps.sub > li.cvstep")
    assert nested.all_inner_texts() == ["sub-agent · Read notes.md", "sub-agent · Ran pytest -q"]
    assert details.locator(".cvsteps.sub").count() == 1
    assert details.locator("li.cvstep").count() == 4

    # The compact running card shows only the last three steps, so its slice starts mid-group.
    compact = card.locator(".cvmain > .cvsteps > li.cvstep")
    assert compact.count() == 1
    assert compact.locator(":scope > ul.cvsteps.sub > li.cvstep").count() == 2
    assert card.locator(".cvmain > .cvsteps > li > ul.cvsteps.sub").count() == 1
    assert " · 4 steps · 2 by sub-agents" in line_text(page, rid)
