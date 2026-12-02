"""Usage-limit controls and the composer notice in the live conversation."""
import re

from test_browser import ember, page  # noqa: F401 (fixtures)
from test_browser_live_morph import CARD, live_task


def waiting_card(page, ember, kind, hours):
    rid = live_task(page, ember)
    task, reset = page.evaluate("""([rid, kind, hours]) => {
        const run = THR.th.entries.find(e => e.run === rid);
        const ts = Date.now() / 1000, until = ts + hours * 3600 + 60;
        THR.th.entries.push({kind: "wait", run: rid, agent: run.agent, model: run.model, until, type: kind, ts});
        THR.th.entries.push({kind: "reply", run: rid, status: "waiting", ts});
        THR.th.runs = THR.th.runs.filter(r => r.id !== rid);  // the saved entries are enough after a restart
        renderThread();
        const d = new Date((until - 60) * 1000);
        const opts = {hour: "2-digit", minute: "2-digit", hourCycle: "h23"};
        const reset = (hours > 20 ? d.toLocaleDateString([], {weekday: "short"}) + " " : "")
            + d.toLocaleTimeString([], opts);
        return [TK.cur.id, reset];
    }""", [rid, kind, hours])
    return rid, task, reset, page.locator(CARD % rid)


def test_five_hour_wait_and_cancel(page, ember):
    rid, task, reset, card = waiting_card(page, ember, "five_hour", 1.33)
    assert card.locator(".cvnow").inner_text() == f"Waiting for the 5-hour limit to reset at {reset} (in 1h20)"
    assert card.locator(".cvwaiting button").all_inner_texts() == ["Continue now", "Hand over…", "Cancel"]
    url = "**/api/runs/wait"
    page.route(url, lambda route: route.fulfill(json={"ok": True}))
    with page.expect_request(url) as sent:
        card.get_by_role("button", name="Cancel", exact=True).click()
    assert sent.value.post_data_json == {"task": task, "run": rid, "action": "cancel"}
    page.evaluate("""rid => {
        THR.th.entries.push({kind: "wait_end", run: rid, how: "cancelled"});
        renderThread();
    }""", rid)
    assert card.locator(".cvwaiting").count() == 0
    assert page.get_by_text("Codex had its wait cancelled.", exact=True).is_visible()


def test_weekly_wait_shows_a_weekday(page, ember):
    _, _, reset, card = waiting_card(page, ember, "seven_day", 48)
    assert re.fullmatch(r"\S+ \d{2}:\d{2}", reset), reset
    assert card.locator(".cvnow").inner_text() == f"Waiting for the weekly limit to reset on {reset} (in 2 days)"


def test_near_limit_notice_does_not_block_sending(page, ember):
    live_task(page, ember)
    page.evaluate("""() => {
        const resets_at = Date.now() / 1000 + 3600;
        lastUsage = {official: {five_hour: {used_percentage: 93, resets_at}}};
        lastCodexUsage = {windows: [{mins: 300, used: 90, resets_at}]};
    }""")
    url = "**/api/runs"
    page.route(url, lambda route: route.fulfill(json={"turns": [], "runs": []}))
    page.locator("#tktext").fill("@claude @codex please continue")
    with page.expect_request(url) as sent:
        page.locator("#tksend").click()
    assert sent.value.post_data_json["text"] == "please continue"
    notice = page.locator("#tklimit")
    assert notice.is_visible()
    assert "Claude's 5-hour window is at 93%" in notice.inner_text()
    assert "Codex's 5-hour window is at 90%" in notice.inner_text()
