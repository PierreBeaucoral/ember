"""Browser tests: Tasks › Conversation as the editor's desk draws it (P3, 2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_desk_p3.py
Same harness as tests/test_browser.py. The context spine (ctxSpine) draws one row per request with your
prompts, compactions and errors marked, jumps on click and keys, and frames what is on screen; a task
draws it from its Claude Code runs' transcripts, else per-turn tokens. Each answer has a margin of facts
("not reported" when the agent did not say), the plan's ticks cycle [ ] → [~] → [x] in the file, the left
column lists what changed, and the side columns fold into drawers on narrow windows.
"""
import json
import re
from datetime import datetime, timezone

from test_browser import ember, page, _new_task, send, settled, thread_task  # noqa: F401 (fixtures)


def to_conversation(page):
    page.evaluate("setLayout('task'); setScreen('conversation')")
    page.evaluate("openTask(TK.cur.id)")
    page.wait_for_function("() => tkThreadOn() && $('#tkconv .run') && !$('#tkspine').hidden", timeout=10000)


def test_ctxspine_draws_rows_marks_a_frame_and_jumps(page):
    out = page.evaluate("""() => {
      const el = document.createElement('div'); el.id = 'spt'; el.style.height = '200px'; document.body.appendChild(el);
      const jumps = [];
      const series = [{context: 0, you: true}, {context: 40000, model: 'claude-sonnet-5-5'},
                      {context: 190000, model: 'claude-sonnet-5-5'}, {context: 30000, compaction: true, model: 'claude-sonnet-5-5'},
                      {context: 50000, error: true, model: 'claude-sonnet-5-5'}];
      const api = ctxSpine(el, series, {onJump: (p, i) => jumps.push(i), visible: [1, 2]});
      const rows = [...el.querySelectorAll('.sr')], frame = el.querySelector('.sframe');
      const r = {n: rows.length, cls: rows.map(x => x.className), w: rows.map(x => x.querySelector('b').style.getPropertyValue('--w')),
                 label: rows[2].getAttribute('aria-label'), frameTop: frame.offsetTop, row1: rows[1].offsetTop,
                 frameH: frame.offsetHeight, rows12: rows[2].offsetTop + rows[2].offsetHeight - rows[1].offsetTop};
      rows[3].click();
      el.focus(); el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Home'})); el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter'}));
      api.setVisible(4, 4);
      r.frame4 = frame.offsetTop === rows[4].offsetTop;
      r.jumps = jumps;
      const big = Array.from({length: 1000}, (_, i) => ({context: 1000 + i, model: 'm'}));
      ctxSpine(el, big, {});
      r.bigRows = el.querySelectorAll('.sr').length;
      ctxSpine(el, [], {});
      r.emptyHidden = el.hidden;
      el.remove();
      return r;
    }""")
    assert out["n"] == 5
    assert "you" in out["cls"][0] and "comp" in out["cls"][3] and "err" in out["cls"][4]
    assert "hot" in out["cls"][2] and "hot" not in out["cls"][1]                 # past 80% of the window
    assert out["w"][1] == "20.0%" and out["w"][2] == "95.0%"                     # 40k and 190k of 200k
    assert "190.0k of ≈200k (95%)" in out["label"]                              # ≈: guessed from the model's name
    assert out["frameTop"] == out["row1"] and out["frameH"] == out["rows12"]     # the frame covers rows 1–2
    assert out["frame4"]
    assert out["jumps"] == [3, 0]                                                # a click, then Home + Enter
    assert out["bigRows"] <= 300                                                 # grouped, each at its peak
    assert out["emptyHidden"]


def test_the_thread_is_a_manuscript_with_a_spine_margins_and_a_left_column(page, ember):
    alpha = ember["home"] / "Alpha"
    plan = alpha / ".claude" / "plan.md"
    plan.write_text("# Plan\n- [ ] keep the never-treated units\n- [x] find where they leave\n")
    (alpha / "notes.md").write_text("one\n")
    thread_task(page, alpha, stay_in_panes=True)                                # Codex answers "hello"
    send(page, "@claude name three risks")
    settled(page, 2)
    (alpha / "notes.md").write_text("one\ntwo\n")
    to_conversation(page)
    page.evaluate("tkSummary()")
    # three columns at 1440: brief and plan | thread | team; the task list folds behind ☰
    assert page.locator("#tkside").is_visible() and page.locator("#tkteam").is_visible()
    assert not page.locator("#tklist").is_visible() and page.locator("#tkListToggle").is_visible()
    side = page.locator("#tkside").bounding_box(); main = page.locator("#tkmain").bounding_box()
    team = page.locator("#tkteam").bounding_box()
    assert side["x"] < main["x"] < team["x"] and main["width"] > 600
    assert "hello" in page.locator("#tkbrief").inner_text()
    page.wait_for_function("() => /1 file changed since the task started/.test($('#tkchanged').textContent)")
    assert "notes.md" in page.locator("#tkchanged").inner_text()
    assert re.search(r"\d+ agents?", page.locator("#tmhead").inner_text())
    # the spine: your two messages as rules and one row per answer (no transcript: per-turn tokens)
    rows = page.locator("#tkspine .sr")
    assert rows.count() == 4 and page.locator("#tkspine .sr.you").count() == 2
    assert "per-request" in page.locator("#tkspine").get_attribute("aria-label")
    assert not page.locator("#tkspine .sframe").is_hidden()
    # the margin: Claude Code reported usage, Codex did not
    claude = page.locator("#tkconv .run", has_text="Claude Code").locator(".cvmargin")
    codex = page.locator("#tkconv .run", has_text="Codex").first.locator(".cvmargin")
    assert "tokens out" in claude.inner_text() and "context: not reported" in claude.inner_text()
    assert "tokens: not reported" in codex.inner_text()
    # Team → Only: the other agents' answers fold to their header line, margin and all
    page.locator("#tmnow [data-only]").first.click()                           # only Codex
    page.wait_for_function("() => $('#tkconv .run.tkother')")
    assert not page.locator("#tkconv .run.tkother .cvmargin").is_visible()
    assert page.evaluate("getComputedStyle($('#tkconv .run.tkother')).display") == "block"
    page.locator("#tmnow [data-only][aria-pressed=true]").click()              # every agent again
    page.wait_for_function("() => !$('#tkconv .run.tkother')")
    # answers in the serif at 17 px, 66ch at most; your message on the accent wash
    prose = page.evaluate("(() => { const s = getComputedStyle($('#tkconv .run .rbody')); return [s.fontFamily, s.fontSize, s.maxWidth]; })()")
    assert "Source Serif" in prose[0] and prose[1] == "17px"
    bg = page.evaluate("getComputedStyle($('#tkconv .cvbubble')).backgroundColor")
    assert bg != page.evaluate("getComputedStyle(document.body).backgroundColor")
    # the plan: a tick cycles [ ] → [~] → [x] and is written into the file
    page.wait_for_function("() => /Plan: 1 of 2 done/.test($('#tkplan').textContent)")
    box = page.locator("#tkplan .tkpl").first
    assert box.get_attribute("aria-checked") == "false"
    box.click()
    page.wait_for_function("() => $('#tkplan .tkpl').getAttribute('aria-checked') === 'mixed'")
    assert "- [~] keep the never-treated units" in plan.read_text()
    page.locator("#tkplan .tkpl").first.click()
    page.wait_for_function("() => /Plan: 2 of 2 done/.test($('#tkplan').textContent)")
    assert "- [x] keep the never-treated units" in plan.read_text()
    # a click on the spine's first row jumps to the first message; the frame follows the scroll
    page.set_viewport_size({"width": 1440, "height": 420})
    page.evaluate("$('#tkscroll').scrollTop = $('#tkscroll').scrollHeight")
    page.wait_for_function("() => $('#tkspine .sframe').offsetTop > $('#tkspine .sr').offsetTop")
    assert page.evaluate("$('#tkscroll').scrollTop") > 40
    rows.first.click()                                         # the first message comes to the top of the thread
    page.wait_for_function("() => Math.abs($('#tkconv .thmsg').getBoundingClientRect().top - $('#tkscroll').getBoundingClientRect().top - 12) < 3")
    page.wait_for_function("() => $('#tkspine .sframe').offsetTop === $('#tkspine .sr').offsetTop")


def test_a_claude_runs_transcript_gives_a_row_per_request_and_its_context_share(page, ember):
    alpha = ember["home"] / "Alpha"
    thread_task(page, alpha, stay_in_panes=True)
    send(page, "@claude look at the panel")
    settled(page, 2)
    run = page.evaluate("THR.th.runs.find(r => r.agent === 'claude')")
    # Claude Code's transcript of that session, where it keeps it: two requests inside the run's time
    folder = ember["home"] / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", run["cwd"])
    folder.mkdir(parents=True, exist_ok=True)
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    recs = [{"type": "user", "uuid": "u1", "timestamp": iso(run["started"]), "cwd": run["cwd"], "sessionId": run["session"],
             "message": {"role": "user", "content": "look at the panel"}}]
    for i, tok in enumerate((30000, 50000)):
        recs.append({"type": "assistant", "requestId": f"r{i}", "timestamp": iso(run["started"] + 0.05 * (i + 1)), "cwd": run["cwd"],
                     "message": {"role": "assistant", "model": "claude-sonnet-5-5", "content": [{"type": "text", "text": "step"}],
                                 "usage": {"input_tokens": tok, "output_tokens": 10, "cache_read_input_tokens": 0,
                                           "cache_creation_input_tokens": 0}}})
    (folder / f"{run['session']}.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    to_conversation(page)
    page.wait_for_function("() => SPINE.real", timeout=10000)
    margin = page.locator(f"#run-{run['id']} .cvmargin").inner_text()
    assert "context 25% of ≈200k" in margin                                      # the last request: 50k of 200k
    assert page.locator("#tkspine .sr").count() == 2 + 2 + 1                     # 2 messages, 2 requests, Codex's turn
    assert "Context window per request" in page.locator("#tkspine").get_attribute("aria-label")
    assert page.locator("#tkspine .sr.unk").count() == 1                         # Codex: no window size known


def test_a_folder_without_a_plan_offers_to_create_one(page, ember):
    beta = ember["home"] / "Beta"
    thread_task(page, beta, stay_in_panes=True)
    to_conversation(page)
    page.locator("#tkplan [data-plancreate]").click()
    page.wait_for_function("() => /Plan|no steps/.test($('#tkplanH').textContent) && !$('#tkplan [data-plancreate]')")
    assert (beta / ".claude" / "plan.md").is_file()


def test_a_single_agent_task_reads_as_a_manuscript_with_estimated_rows(page, ember):
    _new_task(page, ember["home"] / "Beta", "codex", "say hi")
    page.wait_for_function("() => /echo: say hi/.test($('#tkconv').textContent) && !$('#tkspine').hidden", timeout=10000)
    size = page.evaluate("getComputedStyle($('#tkconv .tkmsg.agent .tkbody')).fontSize")
    assert size == "17px"
    assert page.locator("#tkspine .sr.you").count() >= 1
    assert "estimated" in page.locator("#tkspine .sr:not(.you)").first.get_attribute("aria-label")
    assert "say hi" in page.locator("#tkbrief").inner_text()


def test_the_side_columns_fold_into_drawers_and_a_phone_has_one_column(page, ember):
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    page.set_viewport_size({"width": 1200, "height": 800})
    to_conversation(page)
    assert page.locator("#tkside").is_visible() and not page.locator("#tkteam").is_visible()
    page.locator("#tkTeamBtn").click()
    assert page.locator("#tkteam").is_visible()
    page.keyboard.press("Escape")
    assert not page.locator("#tkteam").is_visible()
    page.set_viewport_size({"width": 1000, "height": 800})
    assert not page.locator("#tkside").is_visible()
    page.locator("#tkSideBtn").click()
    assert page.locator("#tkside").is_visible() and page.locator("#tkSideBtn").get_attribute("aria-expanded") == "true"
    page.keyboard.press("Escape")
    assert not page.locator("#tkside").is_visible()
    page.set_viewport_size({"width": 1440, "height": 900})                     # wide again: columns, not drawers
    page.locator("#tkside").wait_for()
    assert page.evaluate("getComputedStyle($('#tkteam')).position") == "static"
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(200)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#tkspine").is_visible() and page.locator("#tkcomposer").is_visible()
    assert page.locator("#tktitle").is_visible() and page.locator("#tksend").is_visible()
    for b in ("#tkSideBtn", "#tkTeamBtn"):
        box = page.locator(b).bounding_box()
        assert box["height"] >= 24
