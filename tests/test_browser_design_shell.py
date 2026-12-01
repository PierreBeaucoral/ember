"""Browser tests: Home, Workspace, All panes, the status bar and the settings in the 2026-11-27 design.

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_shell.py
Same harness as tests/test_browser.py. The restyle must keep everything reachable: the settings
(the Setup area and the sidebar's More…), the sidebar's utility list, and a 900 px window without
horizontal overflow. (+ chat's model menu: test_browser_agents.py; Home's cards and the top bar's
usage meter: test_browser_desk_p2.py; the Setup pages: test_browser_desk_p6b.py.)
"""
import json

from test_browser import NO_OVERFLOW, ember, page  # noqa: F401 (fixtures)


def menu_items(page):
    page.wait_for_selector("#menu")
    return page.locator("#menu [role^=menuitem]").all_inner_texts()


def test_the_setup_tab_and_the_sidebar_more_reach_setup_and_the_themes(page, ember):
    # Setup is an area of pages (Appearance, Add-ons, App and privacy…: test_browser_desk_p6b.py)
    page.locator('#areatabs [data-area="setup"]').click()
    page.wait_for_selector("#area-setup #setup-nav", state="visible")
    page.evaluate("setLayout('workspace')")
    page.locator("#btnSideMore").click()
    assert "Theme…" in menu_items(page)
    page.get_by_role("menuitem", name="Theme…").click()
    page.wait_for_function("() => document.querySelectorAll('#menu [role^=menuitem]').length > 3")   # the theme list


def test_the_utility_list_opens_the_panes(page, ember):
    page.evaluate("setLayout('workspace')")
    page.locator('#sidefoot [data-util="usage"]').click()
    page.wait_for_function("() => INSP === 'usage' && !$('#workspace').classList.contains('noright')")
    page.locator('#sidefoot [data-util="files"]').click()
    page.wait_for_function("() => INSP === 'files'")
    page.locator('#sidefoot [data-util="term"]').click()
    page.wait_for_function("() => !$('#console').hidden")             # the terminal lives in the console


def test_the_workspace_at_900_has_no_horizontal_overflow(page, ember):
    slug = str(ember["home"] / "Alpha").replace("/", "-")
    page.set_viewport_size({"width": 900, "height": 700})
    page.evaluate("setLayout('workspace')")
    page.evaluate(f"openSession({json.dumps(slug)}, '00000000-0000-4000-8000-000000000000')")
    page.wait_for_function("() => /Done with alpha chat/.test($('#main').textContent)")
    assert page.evaluate(NO_OVERFLOW)
    assert page.locator("#sidefoot [data-util=term]").is_visible()
    # the message rows: an avatar beside the name, the text indented under it
    pad = page.evaluate("getComputedStyle($('#timeline .turn > .entry.user')).paddingLeft")
    assert pad == "42px"
    for layout in ("panes", "home"):
        page.evaluate(f"setLayout('{layout}')")
        assert page.evaluate(NO_OVERFLOW), layout

