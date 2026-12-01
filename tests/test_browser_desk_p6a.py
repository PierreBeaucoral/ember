"""Browser tests: History and Ledger of the editor's desk (phase P6, part a).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_desk_p6a.py
Same harness as tests/test_browser.py. History is the session view in three columns (the spine
mount, the session with its answers set for reading, "Context window now" and Memory), the right
column a drawer below 1320 px. Ledger is a page of its own, tested here by un-hiding its section
until the shell opens it.
"""
import json
import os
import sqlite3
import time

import pytest

from test_browser import BROWSERS, NO_OVERFLOW, _page, serve

RICH = "11111111-0000-4000-8000-000000000000"


def rich_transcript(cwd):
    """Two turns: a prompt, a Read and a Bash, an answer; a second prompt and answer."""
    t0 = time.time() - 3600
    ts = lambda k: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t0 + 30 * k))
    use = lambda inp, out: {"input_tokens": inp, "output_tokens": out,
                            "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 500}
    base = {"cwd": str(cwd), "sessionId": RICH}
    recs = [
        {"type": "user", "uuid": "u1", "timestamp": ts(0), **base,
         "message": {"role": "user", "content": "Tune the classifier on the donor reports"}},
        {"type": "assistant", "requestId": "r1", "timestamp": ts(1), **base,
         "message": {"role": "assistant", "model": "claude-opus-5-5", "usage": use(1200, 80),
                     "content": [{"type": "tool_use", "id": "tu1", "name": "Read",
                                  "input": {"file_path": str(cwd / "train.py")}}]}},
        {"type": "user", "uuid": "u2", "timestamp": ts(2), **base,
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1",
                                                  "content": "import torch\n" * 40}]}},
        {"type": "assistant", "requestId": "r2", "timestamp": ts(3), **base,
         "message": {"role": "assistant", "model": "claude-opus-5-5", "usage": use(2400, 60),
                     "content": [{"type": "tool_use", "id": "tu2", "name": "Bash",
                                  "input": {"command": "python train.py --seeds 1 2 3"}}]}},
        {"type": "user", "uuid": "u3", "timestamp": ts(4), **base,
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu2",
                                                  "content": "macro-F1 0.842"}]}},
        {"type": "assistant", "requestId": "r3", "timestamp": ts(5), **base,
         "message": {"role": "assistant", "model": "claude-opus-5-5", "usage": use(2600, 400),
                     "content": [{"type": "text", "text": "The validation sample is held out by report id. "
                                  "Macro-F1 across seeds: 0.836, 0.842, 0.848 (mean 0.842). " * 4}]}},
        {"type": "user", "uuid": "u4", "timestamp": ts(6), **base,
         "message": {"role": "user", "content": "Good. Report the standard deviation too."}},
        {"type": "assistant", "requestId": "r4", "timestamp": ts(7), **base,
         "message": {"role": "assistant", "model": "claude-opus-5-5", "usage": use(2900, 120),
                     "content": [{"type": "text", "text": "The standard deviation is 0.006."}]}},
    ]
    return "\n".join(json.dumps(r) for r in recs) + "\n"


def rich_setup(home):
    cwd = home / "Alpha"
    proj = home / ".claude" / "projects" / str(cwd).replace("/", "-")
    f = proj / f"{RICH}.jsonl"
    f.write_text(rich_transcript(cwd))
    os.utime(f, (time.time() - 3 * 3600,) * 2)      # not live: Home would open it at launch
    mem = proj / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("# Memory\n\n- [Label noise](label_noise.md): keep the 0.8 threshold\n")
    (mem / "label_noise.md").write_text("---\nname: label-noise\ndescription: Label-noise threshold\n"
                                        "type: feedback\n---\nKeep the 0.8 agreement threshold for silver labels.\n")
    claude = home / ".claude"                       # a config with something resident (the context tax)
    (claude / "CLAUDE.md").write_text("# House rules\n\n" + "Prefer fixest; cluster by donor.\n" * 60)
    (claude / "skills" / "graphify").mkdir(parents=True)
    (claude / "skills" / "graphify" / "SKILL.md").write_text(
        "---\nname: graphify\ndescription: turn any input into a knowledge graph\n---\nBody.\n" * 5)
    return {"slug": str(cwd).replace("/", "-")}


@pytest.fixture
def rich():
    yield from serve(rich_setup)


@pytest.fixture(params=BROWSERS)
def rpage(request, rich):
    yield from _page(request.param, rich)


def open_rich(page, rich, width=1440):
    page.set_viewport_size({"width": width, "height": 900})
    page.evaluate("setLayout('workspace'); setRight(false)")
    page.evaluate(f"openSession({json.dumps(rich['slug'])}, {json.dumps(RICH)})")
    page.wait_for_function("() => /standard deviation is 0.006/.test($('#main').textContent)")


def box(page, sel):
    return page.evaluate(f"(() => {{ const r = $('{sel}').getBoundingClientRect();"
                         " return {l: r.left, r: r.right, t: r.top, w: r.width, h: r.height}; })()")


def test_history_reads_in_three_columns(rpage, rich):
    page = rpage
    page.evaluate("localStorage.removeItem('ember-ctxpanel')")
    open_rich(page, rich)
    assert not page.evaluate("$('#main').classList.contains('hist-narrow')")
    spine, tl, side = box(page, "#histSpine"), box(page, "#timeline"), box(page, "#ctxpanel")
    assert page.locator("#histSpine.spine-mount").count() == 1 and spine["w"] > 0
    assert spine["r"] <= tl["l"] + 1 and tl["r"] <= side["l"] + 1          # spine | session | context
    assert spine["h"] > 300                                                 # as tall as the scroller
    # the answer: the reading serif at 17 px in a 66-character column
    css = page.evaluate("(() => { const s = getComputedStyle($('#timeline .turn > .entry.assistant > .body'));"
                        " return [s.fontFamily, s.fontSize, s.maxWidth]; })()")
    assert "Source Serif" in css[0] and css[1] == "17px" and css[2] != "none"
    # the right column: the window now, by source, the tools, and the project's memory
    text = page.locator("#ctxpanel").inner_text()
    assert "Context window now" in text and "Tool calls in this chat" in text
    page.wait_for_function("() => /Memory, 2 files/.test($('#ctxpanel').textContent)")
    assert "Label-noise threshold" in page.locator("#ctxpanel .hs-mem").inner_text()
    assert page.locator("#ctxpanel .hs-stack i").count() >= 1
    page.locator('#ctxpanel .chip[data-tool="Bash"]').click()               # jumps to that call
    page.wait_for_function("() => $('#timeline .entry.row.k-bash.flash, #timeline .entry.row.k-bash.openx')")
    # the session header keeps its controls; Context closes and reopens the column
    for sel in ("#btnExport", "#btnCtx", "#btnResume", "#btnResumeMore", "#btnView", ".seg [data-mode=prompts]"):
        assert page.locator("#shead " + sel).count() == 1, sel
    page.locator("#btnCtx").click()
    assert page.locator("#ctxpanel").is_hidden()
    assert page.evaluate("localStorage.getItem('ember-ctxpanel')") == "0"
    page.locator("#btnCtx").click()
    assert page.locator("#ctxpanel").is_visible()
    assert page.evaluate(NO_OVERFLOW)


def test_the_right_column_is_a_drawer_below_1320(rpage, rich):
    page = rpage
    open_rich(page, rich, width=1319)
    page.wait_for_function("() => $('#main').classList.contains('hist-narrow')")
    assert page.locator("#ctxpanel").is_hidden()                            # out of the way at first
    page.locator("#btnCtx").click()
    assert page.locator("#ctxpanel").is_visible()
    tl, side = box(page, "#timeline"), box(page, "#ctxpanel")
    assert side["l"] < tl["r"]                                              # over the session
    assert page.evaluate("$('#btnCtx').getAttribute('aria-pressed')") == "true"
    page.keyboard.press("Escape")
    assert page.locator("#ctxpanel").is_hidden()
    assert page.evaluate("document.activeElement.id") == "btnCtx"
    assert page.evaluate(NO_OVERFLOW)
    page.set_viewport_size({"width": 1440, "height": 900})                  # wide again: a column
    page.wait_for_function("() => !$('#main').classList.contains('hist-narrow')")
    assert page.locator("#ctxpanel").is_visible()
    page.evaluate("setRight(true)")                                         # the inspector beside: a narrow pane
    page.wait_for_function("() => $('#main').classList.contains('hist-narrow')")
    assert page.evaluate(NO_OVERFLOW)


def test_the_sidebar_filters_hints_and_picks_the_account(rpage, rich):
    page = rpage
    page.evaluate("setLayout('workspace')")
    assert page.locator("#search").get_attribute("placeholder") == "Filter projects and chats"
    assert "subagents included" in page.locator("#searchHint").inner_text()
    assert page.locator("#histAccount").is_hidden()                         # one account: nothing to pick
    page.evaluate("PROF = {active: '/a', profiles: [{name: 'default', path: '/a', active: true},"
                  " {name: 'work', path: '/b', active: false}]}; $('#btnAccount').hidden = false; histAccountSync()")
    assert page.locator("#histAccount").inner_text().startswith("Account: ~/.claude")
    page.locator("#histAccount").click()
    page.wait_for_selector("#menu")
    assert "New account profile…" in page.locator("#menu").inner_text()


def show_ledger(page):
    page.evaluate("$('#app').style.display = 'none'; $('#home').style.display = 'none';"
                  " $('#area-ledger').hidden = false; showLedger()")


def test_ledger_puts_usage_on_one_page(rpage, rich):
    page = rpage
    show_ledger(page)
    page.wait_for_function("() => $('#ldLimits .ld-meter') && $('#ldHist svg.hgrid') && /Your chats/.test($('#ldWeek').textContent)",
                           timeout=15000)
    assert page.locator("#ldLimits .ld-meter").count() >= 3                 # Claude 5-hour and 7 days, Codex
    limits = page.locator("#ldLimits").inner_text()
    assert "Claude Code" in limits and "Codex" in limits
    assert page.locator("#ldToday svg.ld-hours rect").count() == 24         # hourly
    assert "opus" in page.locator("#ldToday").inner_text()                  # by model
    # the context tax: the config inventory, heaviest first, and a claim with its size
    page.wait_for_function("() => $('#ldCfg .cfggroup')", timeout=10000)
    assert "Instructions" in page.locator("#ldCfg").inner_text() and "Skills" in page.locator("#ldCfg").inner_text()
    assert page.locator("#ldTaxH").inner_text().endswith("tokens of config ride along with every request")
    # Ledger renders before the Usage pane: it keeps working once that pane is gone
    page.evaluate("async () => { $('#usagebody').remove(); await refreshUsage().catch(() => {}); }")
    assert page.locator("#ldLimits .ld-meter").count() >= 3
    # official figures: the claim says where the block stands, the P90 estimate is a tick
    page.evaluate("""(() => { const now = Date.now() / 1000;
        lastUsage.official = {at: now - 60, five_hour: {used_percentage: 41, resets_at: now + 3600},
                              seven_day: {used_percentage: 63, resets_at: now + 4 * 86400}};
        lastUsage.block = {start: now - 3600, end: now + 3600, output: 500, requests: 3};
        lastUsage.baseline = {p90: 1000, max: 2000, blocks: 12};
        renderLedger(); })()""")
    assert page.locator("#ldClaim").inner_text().startswith("41% of this 5-hour block used; it resets at")
    tick = page.locator("#ldLimits .ld-tick").first
    assert tick.get_attribute("style").startswith("left:50.0%")
    assert "Official, from Claude Code's statusline" in page.locator("#ldLimits").inner_text()
    # no official figure: the estimate leads, labelled
    page.evaluate("lastUsage.official = null; renderLedger()")
    assert page.locator("#ldClaim").inner_text().startswith("About 50% of a busy 5-hour block used")
    assert "Estimated, not official" in page.locator("#ldLimits").inner_text()
    # Codex's own windows, side by side with Claude Code's
    page.evaluate("""(() => { const now = Date.now() / 1000;
        lastCodexUsage = {found: true, plan: 'plus', windows: [{used: 18, mins: 300, resets_at: now + 7200},
                                                               {used: 22, mins: 10080, resets_at: now + 3 * 86400}]};
        renderLedger(); })()""")
    limits = page.locator("#ldLimits").inner_text()
    assert "Codex, 5-hour" in limits and "Codex, 7-day" in limits and "plus plan" in limits
    assert "Codex at 18%" in page.locator("#ldLimitsH").inner_text()
    # the heatmap range
    page.locator(".ld-range [data-days='30']").click()
    page.wait_for_function("() => /of the last 30 days/.test($('#ldHistH').textContent)")
    assert page.locator(".ld-range [data-days='30']").get_attribute("aria-pressed") == "true"
    assert page.evaluate(NO_OVERFLOW)
    page.set_viewport_size({"width": 900, "height": 800})
    assert page.evaluate(NO_OVERFLOW)


def test_the_old_usage_pane_still_works_beside_the_ledger(rpage, rich):
    page = rpage
    page.evaluate("setLayout('workspace'); setRight(true); inspMark('usage'); refreshUsage()")
    page.wait_for_function("() => /Output tokens/.test($('#usagebody').textContent)", timeout=10000)
    assert page.locator("#usagebody #sparkline rect").count() == 24
    page.locator("#uSrc").click()
    page.wait_for_function("() => /Your chats/.test($('#usrc').textContent)", timeout=10000)
    assert "Context added by tools" in page.locator("#usrc").inner_text()
    # a stale official reading: the statusline snapshot is 30 min old (only an interactive Claude
    # terminal writes them), and its 5-hour window has not reset: still the real figure, with its age
    now = time.time()
    status = next(rich["home"].rglob("claude-devtools"), None) / "status"
    status.mkdir(parents=True)
    f = status / f"{RICH}.json"
    f.write_text(json.dumps({"session_id": RICH, "transcript_path": str(rich["home"] / ".claude" / "projects" / "p" / "x.jsonl"),
                             "rate_limits": {"five_hour": {"used_percentage": 41, "resets_at": now + 3600},
                                             "seven_day": {"used_percentage": 63, "resets_at": now + 4 * 86400}}}))
    os.utime(f, (now - 1800,) * 2)
    page.evaluate("refreshUsage()")
    page.wait_for_function("() => /as of 30 min ago/.test($('#usagebody').textContent)", timeout=10000)
    body = page.locator("#usagebody").inner_text()
    assert "41%" in body and "of your 5-hour limit" in body and "resets in 0h" in body and "7-day limit" in body
    assert "estimated from your transcripts" not in body and "Limit reached" not in body
    # a limit one of Ember's own Claude runs found full: a red row until it resets
    page.evaluate("""async () => { const real = api;
        api = (u, b) => u === '/api/usage' ? Promise.resolve({...lastUsage, official: {...lastUsage.official,
            reached: {type: 'five_hour', resets_at: Date.now() / 1000 + 5000}}}) : real(u, b);
        await refreshUsage(); api = real; }""")
    row = page.locator("#usagebody .urow", has_text="Limit reached (5-hour)")
    assert row.count() == 1 and "resets in 1h" in row.inner_text()
    assert "var(--err)" in row.get_attribute("style")
    assert page.evaluate(NO_OVERFLOW)


def zai_setup(home):
    """rich_setup plus an OpenCode store with one z.ai answer a minute ago (100k input, 1k output on GLM-5.4)."""
    db = home / ".local" / "share" / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE message (id text primary key, session_id text, time_created integer,"
                " time_updated integer, data text)")
    ms = int(time.time() * 1000) - 60_000
    con.execute("INSERT INTO message VALUES ('m1', 's1', ?, ?, ?)", (ms, ms, json.dumps({
        "role": "assistant", "time": {"created": ms, "completed": ms + 1000}, "modelID": "glm-5.4",
        "providerID": "zai-coding-plan", "tokens": {"input": 100_000, "output": 1000, "reasoning": 0,
                                                    "cache": {"read": 0, "write": 0}}})))
    con.commit()
    con.close()
    return rich_setup(home)


@pytest.fixture
def zai():
    yield from serve(zai_setup)


@pytest.fixture(params=BROWSERS)
def zpage(request, zai):
    yield from _page(request.param, zai)


def test_the_ledger_shows_zai_as_an_estimate_with_its_plan(zpage, zai):
    page = zpage
    show_ledger(page)
    page.wait_for_function("() => /z\\.ai, 5-hour/.test($('#ldLimits').textContent)", timeout=15000)
    lim = page.locator("#ldLimits").inner_text()
    assert "z.ai, weekly" in lim and "Estimated, not official" in lim and "credits" in lim
    assert "Pick your plan" in lim and "Claude Code" in lim and "Codex" in lim     # the others stay
    assert "z.ai used about" in page.locator("#ldLimitsH").inner_text()
    # a plan turns credits into a share of its limits, and is kept
    page.locator("#ldLimits [data-subplan=lite]").click()
    page.wait_for_function("() => /z\\.ai at about \\d+%/.test($('#ldLimitsH').textContent)", timeout=10000)
    assert page.locator("#ldLimits [data-subplan=lite]").get_attribute("aria-pressed") == "true"
    assert page.evaluate("api('/api/subscriptions').then(r => r.subscriptions[0].plan)") == "lite"
    assert page.evaluate(NO_OVERFLOW)
