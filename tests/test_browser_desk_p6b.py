"""Browser tests: Setup (editor's desk, phase P6b).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_desk_p6b.py
Same harness as tests/test_browser.py. Until the shell hosts the area, each test un-hides
#area-setup and lays it over the window. Setup re-uses today's code: the add-ons list and the
new-chat options are the dialogs' own nodes, borrowed by the page and given back, so the old
entry points (the settings menu, the palette) must keep working after a visit.
"""
import json
import os
import re
from pathlib import Path

import pytest

from test_browser import ember, page  # noqa: F401 (fixtures)

PAGES = ["config", "memory", "guard", "agents", "defaults", "accounts",
         "addons", "alerts", "look", "help", "app"]
SHOTS = os.environ.get("EMBER_SHOTS")          # a folder: the screenshot test saves the pages there


def open_setup(page, name=None):
    page.evaluate("""() => {
      if(!document.getElementById('p6b-host')){
        const s = document.createElement('style'); s.id = 'p6b-host';
        s.textContent = '#area-setup{position:fixed;top:0;right:0;bottom:24px;left:0;z-index:50}';
        document.head.appendChild(s);
      }
      $('#area-setup').hidden = false; }""")
    if name:
        page.evaluate(f"showSetup({json.dumps(name)})")
        claim(page, name)


def claim(page, name):
    page.wait_for_function(f"() => {{ const h = document.querySelector('#sp-{name} > h2'); return h && h.textContent.trim(); }}")
    return page.locator(f"#sp-{name} > h2").inner_text()


def test_every_page_is_reached_from_the_nav_and_heads_with_a_claim(page, ember):
    open_setup(page, "config")
    nav = page.locator("#setup-nav [data-sp]")
    assert nav.evaluate_all("bs => bs.map(b => b.dataset.sp)") == PAGES
    for name in PAGES:
        page.locator(f'#setup-nav [data-sp="{name}"]').click()
        text = claim(page, name)
        assert text != text.upper(), text                    # a sentence, not caps
        assert page.locator(f'#setup-nav [data-sp="{name}"]').get_attribute("aria-current") == "page"
        assert page.locator("#setup-nav [aria-current=page]").count() == 1
        assert page.evaluate("() => $('#setup-page').scrollWidth <= $('#setup-page').clientWidth + 1"), name
    # an unknown page falls back to the last one, and the last one is remembered
    page.evaluate("showSetup('nope')")
    claim(page, "app")
    assert page.evaluate("lsGet('ember-setup')") == "app"


def test_the_config_guard_accounts_and_help_pages(page, ember):
    """Pages that read and open dialogs: the config inventory (today's renderer, and the old Config
    pane that shares it), the guard log, accounts, help."""
    # Config, and the old pane
    open_setup(page, "config")
    assert re.match(r"~[\d.]+k? tokens of setup ride along on every request|Nothing from your setup rides along",
                    claim(page, "config"))
    assert page.locator("#sp-config .cfgsum").count() >= 1           # renderConfigSide's header
    page.evaluate("planTab('config')")                                # the old pane: guard log + inventory
    page.wait_for_selector("#configbody #guardlog .cfgsum", state="attached")
    assert page.locator("#configbody .cfgsum").count() >= 2
    # Guards
    open_setup(page, "guard")
    assert "Session guards is not installed" in claim(page, "guard") or "Guards" in claim(page, "guard")
    assert page.locator("#sp-guardlog .cfgsum").count() == 1
    page.evaluate("GV.enabled = true; GV.list = [{guard: 'careful', rule: 'rm -rf', tool_name: 'Bash', cwd: '/x', ts: Date.now()/1000}]; renderGuardLog()")
    assert claim(page, "guard") == "Guards blocked 1 action"
    assert page.locator("#sp-guardlog .cfgrow").count() == 1
    # Accounts
    open_setup(page, "accounts")
    assert claim(page, "accounts") == "One Claude account on this computer"
    assert page.locator("#sp-accounts tbody tr .stat.done").count() == 1
    page.locator('#sp-accounts [data-k="newprof"]').click()
    page.wait_for_selector("#newprof", state="visible")
    page.locator("#npcancel").click()
    # Help
    open_setup(page, "help")
    assert page.locator("#sp-help .sp-gloss dt").count() == page.evaluate("Object.keys(GLOSS).length")
    page.locator('#sp-help [data-k="keys"]').click()
    page.wait_for_selector("#keys", state="visible")
    page.locator("#keysclose").click()
    assert page.locator("#sp-help .btn-primary").count() == 1          # one primary per view


def test_addons_page_borrows_the_dialog_list_and_gives_it_back(page, ember):
    open_setup(page, "addons")
    page.wait_for_selector("#area-setup #adlist .adrow")
    n = page.locator("#adlist .adrow").count()
    assert re.match(rf"\d+ of {n} add-ons installed", claim(page, "addons"))
    assert page.locator("#area-setup #adquiet").count() == 1          # Don't show at launch
    assert not page.locator("#adclose").is_visible()                  # the dialog's Close stays the dialog's
    # tick one: the commands and the install button follow, as in the dialog
    row = page.locator("#adlist .adrow", has_text="caveman")
    row.locator("input").check()
    page.wait_for_function("() => AD.picked.has('caveman') && /caveman/.test($('#adcmds').textContent)")
    assert "Install" in page.locator("#adgo").inner_text()
    # the settings menu opens the dialog with the list inside it
    page.evaluate("openAddons()")
    page.wait_for_selector("#addons #adlist .adrow")
    assert page.locator("#adclose").is_visible()
    page.locator("#adclose").click()
    page.wait_for_selector("#area-setup #adlist .adrow")              # the page draws it again
    # another page: the nodes go home, the 4 s re-check stops
    page.locator('#setup-nav [data-sp="help"]').click()
    claim(page, "help")
    assert page.evaluate("$('#addons').contains($('#adlist')) && $('#addons').contains($('#adgo')) && AD.timer === null")
    # a deep link ticks the add-on it names
    page.evaluate("showSetup('addons:session-guards')")
    page.wait_for_function("() => AD.picked.has('session-guards') && $('#area-setup').contains($('#adlist'))")


def test_hiding_setup_returns_the_borrowed_nodes(page, ember):
    open_setup(page, "defaults")
    page.wait_for_selector("#area-setup #coagent")
    page.evaluate("$('#area-setup').hidden = true")
    page.wait_for_function("() => $('#chatopts').contains($('#cobody'))")
    page.evaluate("openChatOpts()")                                   # the palette's entry
    page.wait_for_selector("#chatopts #coagent", state="visible")
    page.keyboard.press("Escape")


def test_the_agents_defaults_alerts_app_and_appearance_pages(page, ember):
    """Pages that change something: a model download, the new-chat options, the bell, the retention and
    the retrospective, then the theme, simple mode and the layout (last: they change the whole window)."""
    # Agents and local models
    open_setup(page, "agents")
    assert re.match(r"\d of 4 agents found; \d+ local models? on this computer", claim(page, "agents"))
    assert page.locator("#sp-agents tbody tr").first.locator(".stat.done").count() == 1   # the fake claude
    page.locator("#sp-get").fill("qwen-test")
    page.locator('#sp-agents [data-k="get"]').click()
    page.wait_for_function("() => /qwen-test is downloaded/.test(($('#sp-getst') || {}).textContent || '')", timeout=15000)
    # LM Studio's server off (not up to the host here, so the status is stubbed): the pickers' Start button
    page.evaluate("localModels = async () => { LOCALST = {installed: true, running: false}; return []; }; setupRender()")
    page.wait_for_selector('#sp-lmsnote [data-lms="start"]')
    # New-chat defaults: the options dialog's own nodes
    open_setup(page, "defaults")
    page.wait_for_selector("#area-setup #coagent")
    assert claim(page, "defaults").startswith("New chats start with Claude Code")
    page.locator("#area-setup [data-co=model]").select_option("opus")
    page.wait_for_function("() => /Opus/.test($('#sp-defaults > h2').textContent)")
    assert page.evaluate("chatOpts().model") == "opus"
    page.locator("#area-setup [data-co=worktree]").check()
    page.wait_for_function("() => /worktree/.test($('#sp-defaults > h2').textContent)")
    # Alerts
    open_setup(page, "alerts")
    assert claim(page, "alerts") == "Alerts are off"
    # the checkbox runs the bell's own handler (a spy here: headless has no permission prompt), then redraws
    page.evaluate("window.bellCalls = 0; $('#btnNotify').onclick = async () => { bellCalls++; NOTIFY.on = !NOTIFY.on; }; 0")   # 0: evaluate would call a function result
    page.locator('#sp-alerts [data-k="notify"]').click()             # click: check() re-clicks a box the redraw replaced
    page.wait_for_function("() => $('#sp-alerts > h2').textContent === 'Alerts are on'")
    assert page.evaluate("bellCalls") == 1
    assert page.locator('#sp-alerts [data-k="notify"]').is_checked()
    # App and privacy
    open_setup(page, "app")
    assert claim(page, "app").startswith("Ember runs only on this computer")
    on = page.locator("#sp-improve").is_checked()
    page.locator("#sp-improve").click()
    page.wait_for_function(f"async () => (await api('/api/state')).improve === {str(not on).lower()}")
    page.locator('#sp-app [data-k="keep"]').click()                  # cleanupPeriodDays, in the fixture home
    page.wait_for_selector("#sp-app .sp-form .stat.done:has-text('Chats are kept for 10 years')")
    page.locator('#sp-app [data-k="quit"]').click()                  # the same confirm as the status bar's Quit
    page.wait_for_selector("#ask", state="visible")
    page.locator("#askcancel").click()
    assert page.locator("#area-setup").is_visible()
    # Appearance
    open_setup(page, "look")
    names = page.locator("#sp-look .sp-themes button").evaluate_all("bs => bs.map(b => b.dataset.theme)")
    assert names[0] == "Natural History" and len(names) == page.evaluate("Object.keys(THEMES).length")
    page.locator('#sp-look [data-theme="Natural History Light"]').focus()    # from the keyboard (WebKit's click never focuses)
    page.keyboard.press("Enter")
    page.wait_for_function("() => themeName() === 'Natural History Light' && /Natural History Light is on/.test($('#sp-look > h2').textContent)")
    assert page.locator('#sp-look [data-theme="Natural History Light"]').get_attribute("aria-pressed") == "true"
    page.wait_for_function("() => document.activeElement.dataset.theme === 'Natural History Light'")   # focus kept across the redraw
    page.locator('#sp-look [data-k="simple"]').check()
    page.wait_for_function("() => document.body.classList.contains('simple') && /Simple mode is on/.test($('#sp-look > h2').textContent)")
    page.locator('#sp-look [data-k="simple"]').uncheck()
    page.locator('#sp-look [data-k="panes"]').click()
    page.wait_for_function("() => state.layout === 'panes'")


def test_setup_at_phone_width_has_no_horizontal_overflow(page, ember):
    page.set_viewport_size({"width": 420, "height": 800})
    open_setup(page, "addons")
    page.wait_for_selector("#area-setup #adlist .adrow")
    for name in ("addons", "app", "look", "agents"):
        page.evaluate(f"showSetup('{name}')")
        claim(page, name)
        assert page.evaluate("() => $('#setup-page').scrollWidth <= $('#setup-page').clientWidth + 1"), name


def seed_setup(home):
    """A ~/.claude with something in it: instructions, a rule, an agent, an orphan hook, and memory."""
    claude = home / ".claude"
    (claude / "rules").mkdir(parents=True, exist_ok=True)
    (claude / "agents").mkdir(exist_ok=True)
    (claude / "hooks").mkdir(exist_ok=True)
    (claude / "CLAUDE.md").write_text("# Global instructions\n" + "Plan first, verify after.\n" * 400)
    (claude / "rules" / "invariants.md").write_text("Every table has notes.\n" * 200)
    (claude / "agents" / "critic.md").write_text("---\nname: critic\ndescription: Reviews code.\n---\n" + "Check it.\n" * 300)
    (claude / "hooks" / "old_notify.sh").write_text("#!/bin/sh\n# reads tool_name from the hook payload\ncat > /dev/null\n")
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {"context7": {"command": "npx", "args": ["x"]}}}))
    mem = claude / "projects" / str(home / "Alpha").replace("/", "-") / "memory"
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "MEMORY.md").write_text("- [[threshold]] label-noise threshold\n")
    (mem / "threshold.md").write_text("---\nname: threshold\ndescription: Label-noise threshold\ntype: feedback\n---\n"
                                      "Keep the 0.8 agreement threshold; see [[validation-sample]].\n")
    (mem / "crs-codes.md").write_text("CRS purpose codes used in the pipeline.\n")


def test_the_memory_and_config_pages_with_a_seeded_setup(page, ember):
    seed_setup(ember["home"])
    open_setup(page, "memory")
    assert claim(page, "memory") == "3 memory files, 1 not in the index"
    assert page.locator("#sp-memory .memlint").count() == 1            # memoryView's memory check
    assert page.locator("#sp-memory .entry").count() == 3
    # Config: an orphan hook counted
    open_setup(page, "config")
    page.wait_for_selector("#sp-config .sp-note .stat.needs")
    assert "1 hook no settings.json points at" in page.locator("#sp-config .sp-note").inner_text()
    assert page.locator("#sp-config .cfgrow.dead").count() == 1


@pytest.mark.skipif(not SHOTS, reason="EMBER_SHOTS is not set")
def test_screenshots_in_natural_history_dark_and_light(page, ember):
    if page.context.browser.browser_type.name != "chromium":
        pytest.skip("the screenshots are taken in Chromium")
    shots = Path(SHOTS)
    seed_setup(ember["home"])
    shots.mkdir(parents=True, exist_ok=True)
    for theme, tag in (("Natural History", "dark"), ("Natural History Light", "light")):
        page.evaluate(f"applyTheme({json.dumps(theme)})")
        for name in PAGES:
            open_setup(page, name)
            if name == "addons":
                page.wait_for_selector("#area-setup #adlist .adrow")
            if name == "defaults":
                page.wait_for_selector("#area-setup #coagent")
            page.screenshot(path=str(shots / f"p6b-{name}-{tag}.png"))
    page.set_viewport_size({"width": 420, "height": 800})
    open_setup(page, "app")
    page.screenshot(path=str(shots / "p6b-app-phone.png"))
