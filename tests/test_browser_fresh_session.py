"""Fresh-session choices go through the real composer without launching an agent."""
import json
from test_browser import ember, page  # noqa: F401
from test_browser_live_morph import bare_task


def test_fresh_prompt_choices_and_growth(page, ember):
    bare_task(page, ember)
    bodies = []
    def intercept(route):
        bodies.append(json.loads(route.request.post_data))
        route.fulfill(status=200, content_type="application/json", body='{"turns": [], "runs": []}')
    page.route("**/api/runs", intercept)
    def context(size):
        page.evaluate("n => { THR.th.entries.find(e => e.kind === 'reply').ctx = {context:n}; }", size)
    def send():
        page.locator("#tktext").fill("next")
        page.locator("#tkcomposer").evaluate("f => f.requestSubmit()")
    context(245000)
    send()
    assert page.locator("#tkfresh").is_visible()
    assert "245k" in page.locator("#tkfreshtext").inner_text()
    page.locator("#tkfreshno").click()
    page.wait_for_function("() => !$('#tksend').disabled")
    assert not bodies[-1]["targets"][0].get("fresh")
    context(260000)
    send()
    page.wait_for_function("() => !$('#tksend').disabled")
    assert len(bodies) == 2 and page.locator("#tkfresh").is_hidden()
    context(350000)
    send()
    assert page.locator("#tkfresh").is_visible()
    page.locator("#tkfreshyes").click()
    page.wait_for_function("() => !$('#tksend').disabled")
    assert bodies[-1]["targets"][0]["fresh"] is True
    context(450000)
    send()
    assert page.locator("#tkfresh").is_visible()
    page.keyboard.press("Escape")
    page.wait_for_function("() => !$('#tksend').disabled")
    assert not bodies[-1]["targets"][0].get("fresh")
    context(199999)
    send()
    page.wait_for_function("() => !$('#tksend').disabled")
    assert len(bodies) == 5 and page.locator("#tkfresh").is_hidden()
