"""Browser tests: editor's desk phase 5, Tasks › Runs, Files and Map (2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_desk_p5.py
Same harness as tests/test_browser.py (throwaway home; fake codex, claude and opencode).
Runs: the task's runs as bars on lanes over one time axis, a claim for a heading, a bar opens
its run, Usage says "not reported", Send on… / Continue / Compare; an agent's editing run is
hatched "Waiting for your Allow"; a council's answers side by side with the chair's [A1]
citations linked. Files: the Workspace pane's explorer and Output folder re-parented into the
screen and handed back; an Office file's text docked in the preview; the Knowledge graph
sub-view. Map: the scope switch's labels, the claim, Open file going to Files.
"""
import json
import re
import urllib.request

from test_browser import ember, page  # noqa: F401 (fixtures)
from test_browser_design_activity import send, settled, show, task_with_runs
from test_browser_design_graph import NODES, open_folder, small_project
from test_browser_team import open_thread_task


def test_runs_draw_lanes_and_a_bar_opens_its_run_with_its_actions(page, ember):
    task_with_runs(page, ember["home"] / "Alpha")                 # Codex edits, then Claude reads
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


def test_an_agents_editing_run_waits_for_your_allow_on_its_lane(page, ember):
    open_thread_task(page, ember["home"] / "Alpha")
    cfg = next(ember["home"].rglob("mcp/codex-*.json"))
    env = json.loads(cfg.read_text())["mcpServers"]["ember"]["env"]
    req = urllib.request.Request(ember["url"] + "/api/mcp/run", method="POST", data=json.dumps(
        {"agent": "opencode", "prompt": "edit the notes", "mode": "edit", "task": env["EMBER_TASK"], "caller": "codex"}).encode(),
        headers={"Content-Type": "application/json", "X-Ember-Run-Token": env["EMBER_RUN_TOKEN"]})
    asked = json.loads(urllib.request.urlopen(req, timeout=30).read())
    assert asked["status"] == "asking"
    page.wait_for_function("() => THR.th.runs.some(r => r.status === 'asking')", timeout=10000)
    show(page)
    bar = page.locator("#acLanes .ac-bar.asking")
    bar.wait_for()
    assert bar.text_content().strip() == "Waiting for your Allow" and "st-needs" in bar.get_attribute("class")
    assert "1 waiting for your Allow" in page.locator("#acClaim").inner_text()
    page.evaluate("id => api('/api/run/approve', {run: id})", asked["run"])
    page.wait_for_function("() => !document.querySelector('#acLanes .ac-bar.asking')", timeout=15000)


def test_a_council_shows_its_answers_side_by_side_with_linked_citations(page, ember):
    page.evaluate("setLayout('panes')")
    page.evaluate("tkDraftChat('codex', %s)" % json.dumps(str(ember["home"] / "Alpha")))
    send(page, "hello")
    settled(page, 1)
    page.evaluate("api('/api/council', {task: TK.cur.id, question: 'which is safer?', mode: 'read',"
                  " members: [{agent: 'claude', model: ''}, {agent: 'codex', model: ''}], chair: {agent: 'codex', model: ''}})")
    settled(page, 4)
    show(page)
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


def test_files_holds_the_explorer_and_output_folder_and_hands_them_back(page, ember):
    alpha = ember["home"] / "Alpha"
    (alpha / "notes.txt").write_text("hello notes\n")
    (alpha / "report.docx").write_bytes(b"PK\x03\x04\x00 first")
    page.evaluate("setScreen('files')")
    page.wait_for_selector("#scr-files", state="visible")
    assert page.evaluate("$('#filesview').parentElement.id") == "fxFiles"
    assert page.evaluate("$('#vizview').parentElement.id") == "fxOutput"
    assert page.locator("#fxv-files").get_attribute("aria-selected") == "true"
    page.evaluate("loadFs(%s)" % json.dumps(str(alpha)))
    page.wait_for_function("() => /Alpha holds \\d+ files? and \\d+ folders?/.test($('#fxClaim').textContent)")
    # tree on the left, the preview on the right
    page.locator("#fslist .fname", has_text="notes.txt").click()
    page.wait_for_function("() => /notes\\.txt/.test(decodeURIComponent($('#fsframe').getAttribute('src') || ''))")
    assert "notes.txt" in page.locator("#fslist .fsrow[aria-current]").inner_text()
    lst, pv = page.locator("#fslist").bounding_box(), page.locator("#filesview > .previewwrap").bounding_box()
    assert lst["x"] + lst["width"] <= pv["x"] + 1
    # an Office file: its text docked in the preview column, the same buttons and sha256
    page.locator("#fslist .fname", has_text="report.docx").click()
    page.wait_for_function("() => $('#docpv').open && $('#docpvbody table')")
    assert page.evaluate("$('#docpv').parentElement.id") == "filesview" and page.evaluate("$('#docpv').classList.contains('docked')")
    assert "sha256 " in page.locator("#docpvmeta").inner_text() and page.locator("#docpvadd").is_visible()
    page.locator("#fslist .fname", has_text="notes.txt").click()   # another file closes it
    assert not page.evaluate("$('#docpv').open")
    # Output folder: the watched folder, and the explorer's folder offered to watch
    page.locator("#fxv-output").click()
    assert page.locator("#vizview").is_visible() and page.locator("#filesview").is_hidden()
    assert "Watching" in page.locator("#fxWatch").inner_text()
    assert page.locator("#fxWatch [data-fxa=watch]").inner_text() == "Watch Alpha"
    # Knowledge graph: none yet, then graphify's own page
    page.locator("#fxv-graph").click()
    assert "Alpha has no knowledge graph yet" in page.locator("#fxClaim").inner_text()
    assert page.locator("#fxGbar .graphoffer").is_visible()
    gfy = alpha / "graphify-out" / "graph.html"
    gfy.parent.mkdir()
    gfy.write_text("<!doctype html><title>g</title><p id=gfy>GRAPHIFY-PAGE</p>")
    page.evaluate("g => { state.projects.find(p => /Alpha$/.test(p.path)).graph = g; fxRender(); }", str(gfy))
    page.wait_for_function("() => /graphify-out/.test(decodeURIComponent($('#fxgfy').getAttribute('src') || ''))")
    assert page.frame_locator("#fxgfy").locator("#gfy").inner_text() == "GRAPHIFY-PAGE"
    assert "Rebuild with /graphify" in page.locator("#fxGbar").inner_text()
    # the keyboard moves between the sub-views
    page.locator("#fxv-graph").focus()
    page.keyboard.press("ArrowRight")
    assert page.locator("#fxv-files").get_attribute("aria-selected") == "true"
    # leaving gives the pane its elements back, where they were, and the pane still works
    page.evaluate("setScreen('conversation')")
    page.wait_for_function("() => $('#filesview').parentElement.id === 'cell-viz' && $('#vizview').parentElement.id === 'cell-viz'")
    assert page.evaluate("[...$('#cell-viz').children].slice(-2).map(e => e.id)") == ["vizview", "filesview"]
    page.evaluate("setLayout('workspace'); vizTab('files')")
    page.wait_for_function("() => $('#filesview').offsetParent && $('#fslist .fsrow')")
    page.locator("#fslist .fname", has_text="report.docx").click()
    page.wait_for_function("() => $('#docpv').open")
    assert page.evaluate("$('#docpv').parentElement === document.body && !$('#docpv').classList.contains('docked')")


def test_map_has_the_scope_switch_a_claim_and_opens_files_in_the_files_tab(page, ember):
    folder = ember["home"] / "Proj"
    small_project(folder)
    open_folder(page, folder)
    tabs = page.locator("#scr-graph .gx-tabs [role=tab]:visible").all_inner_texts()
    assert [t.strip() for t in tabs][:3] == ["Whole project", "This task", "What the lead touched"]
    page.wait_for_function("() => /^Proj has 5 files and 3 links$/.test($('#gxclaim').textContent)")
    assert page.locator("#scr-graph .gx-lines path.r-tests").count() == 1
    page.locator(f'{NODES}[data-gxid="a.py"]').click()
    page.locator('#gxinsp [data-gxa="open"]').click()
    page.wait_for_function("() => SCREEN === 'files' && /a\\.py/.test(decodeURIComponent($('#fsframe').getAttribute('src') || ''))")
    assert page.evaluate("$('#filesview').parentElement.id") == "fxFiles"
