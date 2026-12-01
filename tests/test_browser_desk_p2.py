"""Browser tests: the Desk and its docket (editor's desk P2, 2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_desk_p2.py
Same harness as tests/test_browser.py. The docket lists every decision waiting on you: the live
"needs you" box, tasks whose agents need you, a review loop's verdict not yet answered, and figures
redrawn after your pins (GET /api/tasks: attention, review_ready, redrawn); the top bar counts them.
"""
from test_browser import ember, page, thread_task  # noqa: F401 (fixtures)


def test_the_desk_leads_with_its_docket_and_the_count_ignores_empty_attention(page, ember):
    # Home's cards (the 2026-11-27 design): projects, the side cards, a border and the panel colour
    page.wait_for_selector("#homemain .hcard [data-act=open]")
    assert page.locator("#homemain .htable tr[data-id]").count() == 2
    assert page.locator("#homeside .hsection, #homeside .hcard").count() >= 2
    style = page.evaluate("(() => { const s = getComputedStyle($('#homemain .htable').closest('section'));"
                          " return [s.borderTopWidth, s.backgroundColor]; })()")
    assert style[0] == "1px" and style[1] != "rgba(0, 0, 0, 0)"
    # the top bar's usage meter
    assert page.locator("#areabar #tnUsageT").is_visible()
    page.wait_for_function("() => /5h/.test($('#tnUsageT').textContent)")
    page.wait_for_selector("#homemain .hdocket #hdock")
    assert page.locator("#homemain .hdocket #hdock").is_visible()           # the Desk leads with its docket
    assert page.evaluate("$('#needs').parentNode.id") == "deskNeeds"          # the live box sits in the docket
    # a task with an empty attention list waits on nothing
    page.evaluate("TK.tasks = [{id: 'aaaaaaaaaaaa', title: 'Quiet', cwd: '/x', attention: [], sessions: []}];"
                  " renderHome()")
    assert page.locator("#abWait").is_hidden()
    assert page.locator("#hdock").inner_text() == "Nothing waits on you"
    # leaving the Desk hands the box back to History's sidebar (History: the projects sidebar)
    page.locator('#areatabs [data-area="history"]').click()
    page.wait_for_function("() => state.layout === 'workspace'")
    page.wait_for_function("() => $('#needs').closest('#sidebar') !== null")


def test_finished_reviews_and_redrawn_figures_are_decisions_on_the_desk(page, ember):
    folder = ember["home"] / "Alpha"
    thread_task(page, folder, "first task")
    tid = page.evaluate("TK.cur.id")
    page.evaluate("setLayout('home')")
    page.evaluate(f"""TK.tasks = TK.tasks.map(t => t.id === {tid!r}
        ? Object.assign(t, {{attention: [], review_ready: {{verdict: 'changes', run: 'r1'}},
                             redrawn: [{str(folder / 'fig.png')!r}]}}) : t); renderHome()""")
    assert page.locator("#abWaitT").inner_text() == "2 waiting"
    assert page.locator("#hdock").inner_text() == "2 decisions wait on you"
    rows = page.locator("#homemain .hdocket [data-dk]")
    assert rows.count() == 2
    assert "the reviewer asks for changes" in rows.nth(0).inner_text()
    assert "fig.png was redrawn after your pins" in rows.nth(1).inner_text()
    rows.nth(0).click()
    page.wait_for_function(f"() => state.layout === 'task' && SCREEN === 'review' && TK.cur && TK.cur.id === {tid!r}")
    assert page.locator('#tasktabs [data-screen="review"]').get_attribute("aria-current") == "page"
