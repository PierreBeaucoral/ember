"""Browser tests: Home, Workspace, All panes, the status bar and the settings in the 2026-11-27 design.

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_shell.py
Same harness as tests/test_browser.py. The restyle must keep everything reachable: the settings
(rail menu and the sidebar's More…), + chat's model menu, the sidebar's utility list, Home's cards,
and a 900 px window without horizontal overflow.
"""
import json

from test_browser import ember, page  # noqa: F401 (fixtures)

NO_OVERFLOW = "() => document.documentElement.scrollWidth <= innerWidth"


def menu_items(page):
    page.wait_for_selector("#menu")
    return page.locator("#menu [role^=menuitem]").all_inner_texts()


def test_the_rail_settings_and_the_sidebar_more_reach_theme_addons_and_quit(page, ember):
    page.locator("#btnMe").click()
    items = menu_items(page)
    for name in ("Theme…", "Add-ons", "Quit Ember"):
        assert name in items, items
    page.get_by_role("menuitem", name="Add-ons").click()
    page.wait_for_selector("#addons", state="visible")
    page.locator("#adclose").click()
    page.evaluate("setLayout('workspace')")
    page.locator("#btnSideMore").click()
    assert "Theme…" in menu_items(page)
    page.get_by_role("menuitem", name="Theme…").click()
    page.wait_for_function("() => document.querySelectorAll('#menu [role^=menuitem]').length > 3")   # the theme list


def test_plus_chat_still_opens_its_model_menu(page, ember):
    alpha = ember["home"] / "Alpha"
    page.evaluate("setLayout('workspace')")
    row = page.locator("#tree .proj", has=page.locator(f'.name[title="{alpha}"]'))
    row.hover()
    row.locator(".cli").click()
    page.wait_for_selector("#menu")
    assert page.locator("#menu [role=menuitemradio]").count() > 0
    assert page.locator("#treeN").inner_text() == "2"                   # the Projects label counts


def test_the_utility_list_opens_the_panes(page, ember):
    page.evaluate("setLayout('workspace')")
    page.locator('#sidefoot [data-util="usage"]').click()
    page.wait_for_function("() => INSP === 'usage' && !$('#workspace').classList.contains('noright')")
    page.locator('#sidefoot [data-util="files"]').click()
    page.wait_for_function("() => INSP === 'files'")
    page.locator('#sidefoot [data-util="term"]').click()
    page.wait_for_function("() => !$('#colL').classList.contains('termhidden')")


def test_home_renders_its_cards(page, ember):
    page.wait_for_selector("#homemain .hcard [data-act=open]")
    assert page.locator("#homemain .htable tr[data-id]").count() == 2
    assert page.locator("#homeside .hsection, #homeside .hcard").count() >= 2
    # cards: a border and the panel colour, not bare sections
    style = page.evaluate("(() => { const s = getComputedStyle($('#homemain .htable').closest('section'));"
                          " return [s.borderTopWidth, s.backgroundColor]; })()")
    assert style[0] == "1px" and style[1] != "rgba(0, 0, 0, 0)"
    page.locator("#homenav [data-h=chats]").click()
    page.wait_for_function("() => state.layout !== 'home'")                # Chats: the projects sidebar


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


def test_the_status_bar_shows_the_usage_meter(page, ember):
    assert page.locator("#statusbar #tnUsageT").is_visible()
    page.wait_for_function("() => /5h/.test($('#tnUsageT').textContent)")
