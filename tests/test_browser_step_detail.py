"""Browser coverage for lazy tool output and older replies with inline detail."""
from test_browser import ember, page  # noqa: F401 (fixtures)
from test_browser_live_morph import CARD, STEP, live_task, stream
from playwright.sync_api import expect


def test_step_detail_loads_on_open_and_survives_the_next_render(page, ember):
    rid = live_task(page, ember, steps=[
        dict(STEP, n=1, has=True),
        dict(STEP, text="ran old command", detail="Earlier inline output"),
    ])
    requests = []
    page.route("**/api/run/step?*", lambda route: requests.append(route))
    calls = page.locator(CARD % rid + " details.cvused")
    calls.locator(":scope > summary").click()
    inline = calls.locator("details").filter(has_text="Earlier inline output")
    inline.locator("summary").click()
    expect(inline.locator("pre")).to_have_text("Earlier inline output")
    assert not requests

    step = calls.locator(f'details[data-step="{rid}:1"]')
    with page.expect_request("**/api/run/step?*"):
        step.locator("summary").click()
    expect(step.locator("pre")).to_have_text("Loading…")
    assert len(requests) == 1 and requests[0].request.url.endswith(f"?run={rid}&n=1")
    requests[0].fulfill(json={"detail": "Fetched tool output", "fmt": ""})
    expect(step.locator("pre")).to_have_text("Fetched tool output")

    stream(page, rid, words="More from the agent.")
    expect(step.locator("pre")).to_be_visible()
    expect(step.locator("pre")).to_have_text("Fetched tool output")
    step.locator("summary").click()
    step.locator("summary").click()
    expect(step.locator("pre")).to_be_visible()
    assert len(requests) == 1
