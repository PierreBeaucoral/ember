"""Browser test: the context chart's keyboard model, in a real page.

Run:  python -m pip install -r tests/requirements-browser.txt && python -m playwright install chromium
      python -m pytest -q tests/test_browser_chart.py
Skipped when Playwright is not installed. The 2026-11-26 diagnostic found
180 sequential Tab stops on a 180-request chart; this opens a 500-request
session (a compaction, a model switch) and checks it is one stop.
"""
import json
import os
import time
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
import test_browser  # noqa: E402  (same folder: its serve() starts the server)

ROOT = Path(__file__).resolve().parent.parent
N = 500


def context_at(i):
    """Sonnet grows to ~194k, compacts at request 251, Opus takes over at 301,
    peaks at 260k on request 421 (past 200k: a 1M window, estimated) then holds 200k."""
    if i < 250:
        return 20000 + i * 700
    if i < 300:
        return 30000 + (i - 250) * 1000
    if i <= 420:
        return 80000 + (i - 300) * 1500
    return 200000


def long_transcript(cwd, sid):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 7200))
    rows = []
    for i in range(N):
        if i % 10 == 0:
            rows.append({"type": "user", "uuid": f"u{i}", "timestamp": ts, "cwd": str(cwd), "sessionId": sid,
                         "message": {"role": "user", "content": f"prompt {i}"}})
        rows.append({"type": "assistant", "requestId": f"r{i}", "timestamp": ts, "cwd": str(cwd),
                     "message": {"role": "assistant",
                                 "model": "claude-sonnet-5-5" if i < 300 else "claude-opus-5-5",
                                 "content": [{"type": "text", "text": f"answer {i}"}],
                                 "usage": {"input_tokens": 10, "output_tokens": 20,
                                           "cache_read_input_tokens": context_at(i) - 10,
                                           "cache_creation_input_tokens": 0}}})
    return "\n".join(json.dumps(r) for r in rows) + "\n"


def long_session(home):
    """One long session, not live (no 3 s re-render mid-test)."""
    cwd = home / "Long"
    (cwd / ".claude").mkdir(parents=True)
    slug = str(cwd).replace("/", "-")
    proj = home / ".claude" / "projects" / slug
    proj.mkdir(parents=True)
    sid = "00000000-0000-4000-8000-000000000000"
    f = proj / f"{sid}.jsonl"
    f.write_text(long_transcript(cwd, sid))
    os.utime(f, (time.time() - 7200,) * 2)
    return {"slug": slug, "sid": sid}


def serve():
    yield from test_browser.serve(long_session)


@pytest.fixture(scope="module")
def ember():
    yield from serve()


@pytest.fixture
def page(ember):
    with sync_api.sync_playwright() as pw:
        browser = pw.chromium.launch()
        pg = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(ember["url"] + "/launch?k=" + ember["token"])
        pg.evaluate("localStorage.setItem('ember-simple', '0'); localStorage.setItem('ember-tour-seen', '1')")
        pg.wait_for_function("() => typeof AD !== 'undefined' && AD.list.length > 0")
        pg.evaluate("localStorage.setItem('cdl-addons-quiet', missingIds())")
        pg.reload()
        pg.wait_for_function("() => typeof openSession === 'function'")
        pg.evaluate(f"openSession({json.dumps(ember['slug'])}, {json.dumps(ember['sid'])})")
        pg.wait_for_selector("#chart .cplot")
        yield pg
        browser.close()
        assert not errors, errors


def in_chart(pg):
    return pg.evaluate("document.getElementById('chart').contains(document.activeElement)")


def active(pg):
    return pg.locator("#chart .cplot").get_attribute("aria-activedescendant")


def test_chart_is_one_tab_stop_with_arrow_keys_and_a_text_summary(page):
    bars = page.locator("#chart .cbar").count()
    assert 0 < bars <= 400                               # 500 requests, bucketed

    # real Tab presses: from just before the chart, exactly one lands in it
    page.locator("#chart .cplot").focus()
    page.keyboard.press("Shift+Tab")
    assert not in_chart(page)
    hits = []
    for _ in range(8):
        page.keyboard.press("Tab")
        hits.append(in_chart(page))
    assert hits[0] and hits.count(True) == 1, hits

    page.locator("#chart .cplot").focus()
    assert active(page) == f"cbar{bars - 1}"             # starts on the current context
    page.keyboard.press("Home")
    assert active(page) == "cbar0"
    page.keyboard.press("ArrowRight")
    assert active(page) == "cbar1"
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowLeft")                     # stays on the first
    assert active(page) == "cbar0"
    page.wait_for_function("() => /requests? 1\\b/.test(document.getElementById('sr-live').textContent)")
    assert page.evaluate("getComputedStyle(document.querySelector('#chart .cbar.on')).stroke") != "none"
    assert not page.locator("#chart .ctip").is_hidden()
    page.keyboard.press("End")
    assert active(page) == f"cbar{bars - 1}"

    # a live refresh rebuilds the chart: focus and the active point stay
    page.keyboard.press("Home")
    page.evaluate("document.getElementById('chart').replaceWith(renderChart(VIEW.s.context_series, i => jumpTo(VIEW, i)))")
    page.wait_for_function("() => document.activeElement.matches('#chart .cplot')")
    assert active(page) == "cbar0"

    summary = page.locator("#chart .csum").inner_text()
    assert "Peak 260.0k of ≈1M (26%) at request 421 of 500" in summary, summary
    assert "1 compaction, at request 251" in summary, summary
    assert "now 200.0k of ≈1M (20%)" in summary, summary
    assert "≈200k / ≈1M limit (estimated from the model name and the peak)" in page.locator("#chart .clim").inner_text()

    # Enter does what a click does: jump to that turn
    page.locator("#chart .cplot").focus()
    page.keyboard.press("Home")
    page.keyboard.press("Enter")
    page.wait_for_selector(".flash", state="attached", timeout=5000)
