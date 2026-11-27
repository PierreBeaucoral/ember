"""Browser tests: Tasks › Changes (editor's desk, phase P4, 2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_desk_p4.py
Same harness as tests/test_browser.py. Code review and Output review are one screen per revision:
the file list groups Code, Outputs and Plan (with +/− and comment counts), a figure opens in the
centre with the same list and verdict bar around it, Checks say "Ember verified" or "Reported",
Request changes writes code comments and figure pins into one message to the agent that wrote the
revision, Accept revision resolves the threads and accepts the outputs, Hand over opens its sheet.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_browser import ember, page, png_with_box  # noqa: F401,E402 (fixtures)
from test_browser_design_review import comments, git, thread_task  # noqa: E402

NO_OVERFLOW = "() => document.documentElement.scrollWidth <= innerWidth"


def _changeset(page, ember):
    """A git task whose agent changed a script, plus a redrawn figure and a ticked plan."""
    repo = ember["home"] / "Paper"
    (repo / "R").mkdir(parents=True)
    (repo / ".claude").mkdir()
    git(repo, "init", "-q"); git(repo, "config", "user.email", "t@t"); git(repo, "config", "user.name", "t")
    (repo / "R" / "panel.R").write_text("panel <- aid\n")
    (repo / "fig.png").write_bytes(png_with_box(120, 80))
    (repo / ".claude" / "plan.md").write_text("- [ ] build the panel\n- [ ] draw the figure\n")
    git(repo, "add", "."); git(repo, "commit", "-qm", "base")
    thread_task(page, repo, "Keep never-treated donors\n@write R/panel.R: panel <- keep(aid)\\n")
    (repo / "fig.png").write_bytes(png_with_box(120, 80, (20, 20, 60, 50)))
    (repo / ".claude" / "plan.md").write_text("- [x] build the panel\n- [ ] draw the figure\n")
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && GD.data && GD.data.files.length === 3")
    return repo


def _pin(page, fx=0.5, fy=0.5):
    box = page.locator("#rvlayer").bounding_box()
    page.mouse.click(box["x"] + box["width"] * fx, box["y"] + box["height"] * fy)


def test_one_changeset_lists_code_outputs_and_plan_and_shows_a_figure_in_the_centre(page, ember):
    repo = _changeset(page, ember)
    files = page.locator("#gdfiles")
    assert files.locator(".gdgrp").all_inner_texts() == ["Code", "Outputs", "Plan"]
    plan = files.locator("[role=option]", has_text="plan.md")
    assert "1 ticked" in plan.inner_text() and "+1" in plan.inner_text()
    assert page.locator("#chgbar").is_visible() and page.locator("#gdapprove").inner_text().strip() == "Accept revision"
    assert page.locator("#chgsum").inner_text().startswith("The working tree has no check Ember ran.")
    assert page.locator(".chg-note").is_visible()                              # read-only git, the review keys
    assert page.evaluate(NO_OVERFLOW)

    # the figure: the output screen, the same frame around it (file list, header, verdict bar)
    files.locator("[role=option][data-out]").click()
    page.wait_for_function("() => SCREEN === 'output' && $('#chgout').contains($('#reviewview')) && $('#rvimg').naturalWidth > 0")
    assert page.evaluate("$('#gd').parentElement.id") == "scr-output"
    assert page.locator("#scr-output").is_visible() and page.locator("#gdfiles").is_visible()
    assert page.locator("#gddiff").is_hidden() and page.locator("#chgbar").is_visible()
    assert files.locator("[role=option][data-out]").get_attribute("aria-selected") == "true"
    _pin(page, 0.3, 0.4)
    page.keyboard.type("label the axis")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved'", timeout=5000)
    page.wait_for_function("() => $('#gdchanges').textContent === 'Request changes (1)'")
    assert files.locator("[role=option][data-out] i").inner_text() == "1"     # its open pin, in the list
    assert page.evaluate(NO_OVERFLOW)

    # back to a code file: the diff again, the figure's pin still counted; a line comment adds one
    files.locator("[role=option]", has_text="panel.R").click()
    page.wait_for_function("() => SCREEN === 'review' && $('#gd').parentElement.id === 'scr-review' && $('#gddiff').offsetParent")
    page.locator(".gdl.p code").first.click()
    page.locator("#gdtext").fill("why keep()?")
    page.locator("#gdtext").press("Control+Enter")
    page.wait_for_function("() => GD.comments[0] && GD.comments[0].id && $('#gdchanges').textContent === 'Request changes (2)'")

    # Checks: what Ember ran is "Ember verified", with shape and colour
    page.evaluate("""THR.th.entries.push({kind: 'check', command: 'make test', exit: 0, elapsed: 1.5, ts: Date.now() / 1000}); gdStrip(); gdCount()""")
    assert page.locator("#chgchecks h3").inner_text() == "1 check Ember verified"
    assert page.locator("#chgchecks .stat.done").inner_text() == "Ember verified"
    assert "The working tree passes its check" in page.locator("#chgsum").inner_text()

    # Request changes: the code comment and the figure's pin in one message to the agent that wrote it
    page.locator("#gdchanges").click()
    page.wait_for_function("() => !$('#gd').open && SCREEN === 'conversation'")
    msg = page.locator("#tktext").input_value()
    assert msg.startswith("@codex ") and "why keep()?" in msg
    assert "Output fig.png: 1 open comment" in msg and "label the axis" in msg
    th = page.evaluate("api('/api/thread?task=' + TK.cur.id)")
    v = [e for e in th["entries"] if e["kind"] == "verdict"][-1]
    assert v["verdict"] == "changes" and v["note"] == "2 open comments"
    page.locator("#tktext").fill("")

    # setScreen('output') opens the same screen focused on the figure; Accept revision settles everything
    page.evaluate("setScreen('output', {path: %s})" % json.dumps(str(repo / "fig.png")))
    page.wait_for_function("() => $('#chgout').contains($('#reviewview')) && $('#gd').open")
    page.locator("#gdapprove").click()
    page.wait_for_function("() => /You accepted these changes: 1 thread resolved, 1 output accepted/.test($('#toasts').textContent)",
                           timeout=10000)
    assert all(c["status"] == "resolved" for c in comments(page) if not c.get("parent"))
    saved = json.loads((repo / ".review" / "fig.png.json").read_text())
    assert [c["status"] for c in saved["comments"]] == ["resolved"]
    th = page.evaluate("api('/api/thread?task=' + TK.cur.id)")
    kinds = [e["kind"] for e in th["entries"]]
    assert "accepted" in kinds and [e for e in th["entries"] if e["kind"] == "verdict"][-1]["verdict"] == "approve"
    assert page.locator("#gdchanges").is_disabled() and page.locator("#gdchanges").inner_text() == "Request changes"

    # Hand over: today's sheet
    page.locator("#chgHand").click()
    page.wait_for_function("() => $('#tkhand').open && $('#tkhtext').value.length > 0", timeout=10000)
    page.locator("#tkhclose").click()

    # leaving for the conversation closes the frame and puts the output back in its own screen
    page.evaluate("setScreen('conversation')")
    page.wait_for_function("() => !$('#gd').open && $('#reviewview').parentElement.id === 'scr-output'")


def test_below_1200_the_output_and_the_diff_work_on_their_own(page, ember):
    _changeset(page, ember)
    page.locator("#gdfiles [role=option][data-out]").click()
    page.wait_for_function("() => $('#chgout').contains($('#reviewview'))")
    page.set_viewport_size({"width": 1000, "height": 700})
    page.wait_for_function("() => !$('#gd').open && $('#reviewview').parentElement.id === 'scr-output'")
    assert page.locator("#reviewview").is_visible() and page.evaluate("SCREEN") == "output"
    assert page.evaluate(NO_OVERFLOW)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_function("() => $('#gd').open && $('#chgout').contains($('#reviewview'))", timeout=10000)
    # the keyboard: arrows move through the list in its order, across the groups
    page.locator("#gdfiles [role=option][data-out]").focus()
    page.keyboard.press("ArrowUp")
    page.wait_for_function("() => SCREEN === 'review' && /panel\\.R/.test(GD.data.files[GD.file].path)")
    assert "panel.R" in page.evaluate("document.activeElement.textContent")


def test_the_revision_select_lists_the_tasks_revisions_and_opens_one(page, ember):
    repo = _changeset(page, ember)
    assert page.locator("#chgrevl").is_hidden()                              # no revision made yet
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-qam", "the lead's revision")
    rev = git(repo, "rev-parse", "HEAD")
    # a review loop's revision entry, as server.py's loop writes it
    page.evaluate("([b, r]) => { THR.th.entries.push({kind: 'revision', revision: r, base: b, run: 'r1', ts: Date.now() / 1000}); gdStrip(); }",
                  [base, rev])
    assert page.locator("#chgrevl").is_visible()
    assert page.locator("#chgrev option").all_inner_texts()[0] == "Working tree"
    page.locator("#chgrev").select_option(f"{base}..{rev}")
    page.wait_for_function(f"() => GD.data && GD.data.revision === '{rev}'")
    assert page.locator("#gdrev").inner_text() == rev[:7]
    assert page.locator("#chgrev").input_value() == f"{base}..{rev}"


def test_the_output_screen_with_nothing_to_show_never_leaves_an_empty_frame(page, ember):
    repo = _changeset(page, ember)
    page.evaluate("setScreen('output')")                                     # the rail, no file
    page.wait_for_function("() => !$('#gd').open && $('#orEmpty').offsetParent")
    assert "No output open" in page.locator("#orEmpty").inner_text()
    page.evaluate("setScreen('review')")
    page.wait_for_function("() => $('#gd').open && $('#gd').parentElement.id === 'scr-review' && GD.data")
    page.evaluate("setScreen('output', {path: %s})" % json.dumps(str(repo / "gone.png")))   # a file that does not load
    page.wait_for_function("() => !$('#gd').open && $('#orEmpty').offsetParent")
    assert page.evaluate(NO_OVERFLOW)


def test_checks_mark_what_the_agent_only_reported(page, ember):
    _changeset(page, ember)
    page.evaluate("""(() => { const w = gdWriter();
        THR.th.entries.push({kind: 'reply', run: w.run, agent: w.agent, text: 'done', ts: Date.now() / 1000,
                             steps: [{text: 'ran pytest -q: 3 passed'}]});
        gdStrip(); })()""")
    assert page.locator("#chgchecks h3").inner_text() == "1 reported, not verified"
    row = page.locator("#chgchecks .chg-check")
    assert row.locator(".stat.waiting").inner_text() == "Reported by Codex" and "pytest -q" in row.inner_text()
