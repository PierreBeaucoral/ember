"""Browser tests: the Project graph screen (#scr-graph, GET /api/graph).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_graph.py
Same harness as tests/test_browser.py (throwaway home; fake codex and headless claude).
A small project (a.py imports b.py, tests/test_b.py tests it, README.md links a.py)
draws as cards and links; search, selection, the inspector, keyboard moves, the task
view after a real (fake Codex) edit, agent activity markers from the runs' steps,
Ask about selection sending the files' paths, a 400-file project capped, and the
900 px drawer.
"""
import json

from test_browser import ember, page  # noqa: F401 (fixtures)
from test_browser_team import open_thread_task, settled

NODES = "#scr-graph .gx-node"


def small_project(folder):
    (folder / "tests").mkdir(parents=True, exist_ok=True)
    (folder / "a.py").write_text("import b\n")
    (folder / "b.py").write_text("X = 1\n")
    (folder / "tests" / "test_b.py").write_text("import b\n")
    (folder / "README.md").write_text("See [a](a.py)\n")
    (folder / "note.txt").write_text("hello\n")


def ids(page):
    return sorted(page.eval_on_selector_all(NODES, "bs => bs.map(b => b.dataset.gxid)"))


def open_folder(page, folder):
    page.evaluate("c => setScreen('graph', {cwd: c})", str(folder))
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length > 0")


def test_a_folder_draws_searches_selects_and_moves_by_keyboard(page, ember):
    # no task, no folder given: the project picked in the sidebar
    (ember["home"] / "Alpha" / "main.py").write_text("import util\n")
    (ember["home"] / "Alpha" / "util.py").write_text("X = 1\n")
    page.evaluate("state.openProject = state.projects.find(p => /Alpha$/.test(p.path)).slug; setScreen('graph')")
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length === 2")
    assert ids(page) == ["main.py", "util.py"] and "Alpha" in page.locator("#gxmeta").inner_text()
    folder = ember["home"] / "Proj"
    small_project(folder)
    open_folder(page, folder)
    assert ids(page) == ["README.md", "a.py", "b.py", "note.txt", "tests/test_b.py"]
    assert page.locator("#scr-graph .gx-lines path").count() == 3          # imports, tests, references
    assert page.locator("#gxv-task").is_disabled()                        # no task: the project only
    assert "Up to date" in page.locator("#gxstatus").inner_text()
    # the same graph lays out the same way
    assert page.evaluate("""() => { const v = GRAPH.visible(), a = GRAPH.layout(v), b = GRAPH.layout(v);
        return [...a.pos].every(([k, p]) => b.pos.get(k).x === p.x && b.pos.get(k).y === p.y); }""")
    # search filters by name or path
    page.locator("#gxq").fill("test_")
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length === 1")
    assert ids(page) == ["tests/test_b.py"]
    page.locator("#gxq").fill("zzz")
    page.wait_for_function("() => /No files match/.test($('#gxmsg').textContent) && !$('#gxmsg').hidden")
    page.locator("#gxq").fill("")
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length === 5")
    # select a.py: its links fill the inspector; the rest is muted
    page.locator(f'{NODES}[data-gxid="a.py"]').click()
    insp = page.locator("#gxinsp").inner_text()
    assert "a.py" in insp and "b.py" in insp and "README.md" in insp
    assert "Outgoing · imports" in insp and "Incoming · references" in insp
    assert page.locator(f'{NODES}.muted[data-gxid="tests/test_b.py"]').count() == 1
    assert "imports" in page.locator("#scr-graph .gx-labels").text_content()   # labels only around the selection
    label = page.get_attribute(f'{NODES}[data-gxid="a.py"]', "aria-label")
    assert label == "a.py, module, 2 links"
    # a relationship selects that file
    page.locator('#gxinsp [data-gxgo="b.py"]').click()
    page.wait_for_function("() => GRAPH.state.sel === 'b.py'")
    assert "Incoming · tests" in page.locator("#gxinsp").inner_text()
    assert page.locator('#gxinsp [data-gxa="diff"]').is_disabled()       # unchanged: no diff, with a reason
    # keyboard: arrows move between files, Enter selects, Escape clears
    page.locator(f'{NODES}[data-gxid="b.py"]').focus()
    seen = set()
    for key in ("ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"):
        page.keyboard.press(key)
        seen.add(page.evaluate("document.activeElement.dataset.gxid"))
    seen.discard(None)
    assert seen - {"b.py"}, seen                                           # moved to another file
    moved = page.evaluate("document.activeElement.dataset.gxid")
    page.keyboard.press("Enter")
    page.wait_for_function("id => GRAPH.state.sel === id", arg=moved)
    page.keyboard.press("Escape")
    page.wait_for_function("() => GRAPH.state.sel === null")
    assert page.evaluate("document.activeElement.classList.contains('gx-node')")   # focus stays in the graph
    # Ask about selection without a task: the draft is there, Send says why it cannot
    page.locator(f'{NODES}[data-gxid="a.py"]').click()
    page.keyboard.press("Meta+Enter" if page.evaluate("IS_MAC") else "Control+Enter")
    page.wait_for_selector("#gxask", state="visible")
    assert "a.py" in page.locator("#gxdraft").input_value()
    assert page.locator("#gxasksend").is_disabled()
    assert "open a task" in page.locator("#gxaskwhy").inner_text()
    page.keyboard.press("Escape")
    page.wait_for_selector("#gxask", state="hidden")
    # Expand fills the window; Escape collapses
    page.locator("#gxexpand").click()
    assert page.evaluate("$('#scr-graph').classList.contains('gx-exp') && $('#gxmain').getBoundingClientRect().top === 0")
    page.locator(f'{NODES}[data-gxid="a.py"]').focus()
    page.keyboard.press("Escape")
    assert not page.evaluate("$('#scr-graph').classList.contains('gx-exp')")
    # Open file: the Files pane previews it
    page.locator('#gxinsp [data-gxa="open"]').click()
    page.wait_for_function("() => /a\\.py/.test(decodeURIComponent($('#fsframe').getAttribute('src') || ''))")


def test_a_task_shows_its_changes_agent_activity_and_asks_with_paths(page, ember):
    folder = ember["home"] / "Proj"
    small_project(folder)                                    # before the task: the snapshot is the baseline
    open_thread_task(page, folder)
    page.evaluate("setScreen('graph')")
    page.wait_for_selector("#gxtext:not([disabled])")
    page.wait_for_function("() => /hello/.test($('#gxthread').textContent)")   # the task's messages
    # the mini composer sends to the task, the same path as the conversation's
    page.locator("#gxtext").fill("@write b.py: X = 2")
    page.locator("#gxtext").press("Enter")
    settled(page, 2)
    assert (folder / "b.py").read_text() == "X = 2"
    assert page.locator("#gxtext").input_value() == ""
    # This task: the changed file, its neighbours and linked tests
    try:
        page.wait_for_function("() => document.querySelector('#scr-graph .gx-node.changed[data-gxid=\"b.py\"]')", timeout=15000)
    except Exception:
        raise AssertionError(page.evaluate("JSON.stringify({v: GRAPH.state.view, ctx: GRAPH.state.ctx, err: GRAPH.state.err, load: GRAPH.state.loading, data: Object.fromEntries(Object.entries(GRAPH.state.data).map(([k, d]) => [k, d.g.nodes.map(n => n.id + (n.changed ? '*' : ''))])), th: GRAPH.state.thSeq, msg: $('#gxmsg').textContent, scr: SCREEN, lay: state.layout})"))
    assert page.evaluate("GRAPH.state.view") == "task"
    assert ids(page) == ["a.py", "b.py", "tests/test_b.py"]
    assert "1 changed file" in page.locator("#gxscope").inner_text()
    assert page.locator("#gxcount").inner_text() == "1"
    # a headless Claude run reads note.txt (an absolute path in its step)
    page.locator("#gxtext").fill("@claude read the note")
    page.locator("#gxtext").press("Enter")
    settled(page, 3)
    # once the run's reload is done, an idle screen asks the server nothing
    page.wait_for_timeout(1500)
    asked = []
    page.on("request", lambda r: asked.append(r.url) if "/api/graph" in r.url else None)
    page.wait_for_timeout(3000)
    assert not asked, asked
    # Agent activity: what each agent's steps name, marked and labelled as reported
    # (desk p5: "What the lead touched" follows the lead first, Claude Code by default; Codex is one click)
    page.locator("#gxv-agents").click()
    page.wait_for_selector('#scr-graph [data-gxagent="claude"].active')
    page.wait_for_selector(f'{NODES}[data-gxid="note.txt"] .gx-mark.read')
    page.locator('#scr-graph [data-gxagent="codex"]').click()
    page.wait_for_selector(f'{NODES}[data-gxid="b.py"] .gx-mark.edited')
    assert "edited by Codex (reported)" in page.get_attribute(f'{NODES}[data-gxid="b.py"]', "aria-label")
    # the inspector: changed counts, the run that edited it
    page.locator("#gxv-task").click()
    page.wait_for_selector(f'{NODES}[data-gxid="b.py"]')
    page.locator(f'{NODES}[data-gxid="b.py"]').click()
    insp = page.locator("#gxinsp").inner_text()
    assert "Changed in this task".upper() in insp.upper() and "+1" in insp
    assert "Codex edited this file" in insp
    assert not page.locator('#gxinsp [data-gxa="diff"]').is_disabled()
    # Ask about selection: the draft names the To: agent, the message carries the paths
    page.locator('#gxinsp [data-gxa="ask"]').click()
    page.wait_for_selector("#gxask", state="visible")
    draft = page.locator("#gxdraft").input_value()
    assert draft.startswith("@codex ") and "b.py" in draft
    assert "b.py" in page.locator("#gxchips").inner_text() and "a.py" in page.locator("#gxchips").inner_text()
    page.locator("#gxtext").fill("half-typed")                    # the task's own draft box is left alone
    page.evaluate("$('#tktext').value = 'my draft'")
    page.locator("#gxasksend").click()
    page.wait_for_selector("#gxask", state="hidden")
    settled(page, 4)
    sent = [e["text"] for e in page.evaluate("THR.th.entries") if e["kind"] == "message"][-1]
    assert "relationships around b.py" in sent and "Graph context" in sent
    assert "- b.py (selected)" in sent and "- a.py" in sent and "- tests/test_b.py" in sent
    assert page.evaluate("$('#tktext').value") == "my draft"
    assert page.locator("#gxtext").input_value() == "half-typed"
    # Recent activity opens that run in Agent activity
    page.locator("#gxinsp [data-gxrun]").first.click()
    page.wait_for_function("() => SCREEN === 'activity'")


def test_a_400_file_project_is_capped_and_stays_responsive(page, ember):
    folder = ember["home"] / "Big"
    folder.mkdir()
    for i in range(400):
        deps = sorted({j for j in (i - 1, i // 2, i // 3) if 0 <= j < i})
        (folder / f"m{i:03d}.py").write_text("".join(f"import m{j:03d}\n" for j in deps))
    r = page.evaluate("""async c => {
        const t0 = performance.now();
        setScreen('graph', {cwd: c});
        while(!document.querySelector('#scr-graph .gx-node')) await new Promise(r => setTimeout(r, 20));
        return {wall: performance.now() - t0, ms: GRAPH.state.ms, n: document.querySelectorAll('#scr-graph .gx-node').length,
                scope: $('#gxscope').textContent};
    }""", str(folder))
    assert r["n"] == 250, r
    assert "Showing 250 of 400 files" in r["scope"], r
    assert r["ms"] < 1500, r                                       # the client's layout and drawing
    assert r["wall"] < 8000, r                                     # with the server's indexing
    # search reaches files beyond the cap, quickly
    page.locator("#gxq").fill("m399")
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length === 1")
    assert page.evaluate("GRAPH.state.ms") < 500
    page.locator("#gxq").fill("")
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length === 250")


def test_the_900_px_screen_is_a_drawer_over_the_conversation(page, ember):
    page.set_viewport_size({"width": 900, "height": 700})
    folder = ember["home"] / "Proj"
    small_project(folder)
    open_folder(page, folder)
    toggle = page.locator("#gxtoggle")
    assert toggle.is_visible() and "Close graph" in toggle.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator(f'{NODES}[data-gxid="a.py"]').click()
    assert "Outgoing · imports" in page.locator("#gxinsp").inner_text()
    toggle.click()
    assert "Open graph" in toggle.inner_text() and toggle.get_attribute("aria-expanded") == "false"
    assert page.evaluate("$('#gxmain').hasAttribute('inert')")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    toggle.click()
    assert not page.evaluate("$('#gxmain').hasAttribute('inert')")
    page.set_viewport_size({"width": 1280, "height": 800})              # wide again: no drawer, no toggle
    page.wait_for_function("() => !$('#gxtoggle').offsetParent")
    assert json.loads(page.evaluate("JSON.stringify(GRAPH.state.drawer)")) is True
    # a folder the graph may not read: the reason, as text, never a blank stage
    page.evaluate("setScreen('graph', {cwd: '/etc'})")
    page.wait_for_function("() => /Could not index this folder: .*home folder/.test($('#gxmsg').textContent) && !$('#gxmsg').hidden")
    assert "Not indexed" in page.locator("#gxstatus").inner_text()


def test_a_project_with_a_graphify_graph_gets_its_tab(page, ember):
    """graphify's graph.html (functions, concepts) next to Ember's live file graph; only when it exists."""
    alpha = ember["home"] / "Alpha"
    (alpha / "main.py").write_text("import util\n")
    (alpha / "util.py").write_text("X = 1\n")
    page.evaluate("state.openProject = state.projects.find(p => /Alpha$/.test(p.path)).slug; setScreen('graph')")
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length === 2")
    assert page.locator("#gxv-graphify").is_hidden()                       # no graphify-out: no tab
    gfy = alpha / "graphify-out" / "graph.html"
    gfy.parent.mkdir()
    gfy.write_text("<!doctype html><title>g</title><p id=gfy>GRAPHIFY-PAGE</p>")
    page.evaluate("g => { state.projects.find(p => /Alpha$/.test(p.path)).graph = g; setScreen('graph'); }", str(gfy))
    page.locator("#gxv-graphify").click()
    page.wait_for_function("() => /graphify-out/.test(decodeURIComponent($('#gxgfy').getAttribute('src') || ''))")
    assert page.locator("#gxgfy").is_visible() and page.locator("#gxstage").is_hidden()
    assert page.frame_locator("#gxgfy").locator("#gfy").inner_text() == "GRAPHIFY-PAGE"
    page.wait_for_function("() => /built (just now|\\d+ min ago)/.test($('#gxscope').textContent)")
    assert page.locator("#gxscope").is_visible() and "Rebuild with /graphify" in page.locator("#gxscope").inner_text()
    assert page.locator("#gxstatus").is_hidden()                           # "Up to date" is Ember's index, not graphify's
    page.locator("#gxv-project").click()                                   # back to Ember's graph
    page.wait_for_function("() => document.querySelectorAll('#scr-graph .gx-node').length === 2")
    assert page.locator("#gxgfy").is_hidden() and page.locator("#gxstage").is_visible()
