"""The Local models screen (desk · p6c, 2026-11-27): LM Studio's server on/off, the loaded models with
Unload, the downloaded ones with Load, what to download, each with a fit badge (shape plus colour), the
progress of a download, and the same advice in the model pickers. Against the fake `lms`
(tests/fake_lms.py); sizes are fractions of this machine's memory, so the verdicts hold on any machine.
Setup mounts the screen as renderLocalModels($("#setLocalModels")); here it is a test-only box.
Run: EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_desk_p6c.py"""
import json
import os
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from test_browser import ember, page  # noqa: F401,E402 (fixtures)

G = 1024 ** 3
SHOTS = os.environ.get("EMBER_SHOTS")       # a folder: save screenshots of the screen there

MOUNT = """() => {
  let box = document.getElementById('lmbox');
  if(!box){
    box = document.createElement('div'); box.id = 'lmbox';
    box.style.cssText = 'position:fixed;inset:0;z-index:9999;overflow:auto;padding:32px 40px;background:var(--bg)';
    box.innerHTML = '<section id="lmtest"></section>';
    document.body.appendChild(box);
  }
  return renderLocalModels(document.getElementById('lmtest'));
}"""


def lms_state(ember, **change):
    f = Path(ember["home"]) / "lms.json"
    st = json.loads(f.read_text()) if f.exists() else {"server": True, "loaded": [], "calls": []}
    if change:
        st.update(change)
        f.write_text(json.dumps(st))
    return st


def heading(page):
    return page.locator("#lmtest h2").inner_text()


def row(page, lst, model):
    return page.locator(f'#lmtest [data-list="{lst}"] tr', has_text=model)


def test_the_local_models_screen_drives_lm_studio_and_marks_what_fits(page, ember):
    page.wait_for_function("() => LMSIZE.mem")                          # the boot fetch is done: the fake is idle
    mem = page.evaluate("LMSIZE.mem")
    small, mid, huge = int(0.2 * mem), int(0.6 * mem - 2 * G), int(0.9 * mem)
    lms_state(ember, server=True, loaded=["acme/small"], downloaded=[
        {"modelKey": "acme/small", "sizeBytes": small}, {"modelKey": "acme/mid", "sizeBytes": mid},
        {"modelKey": "acme/huge", "sizeBytes": huge}])
    page.evaluate(MOUNT)
    page.wait_for_selector("#lmtest h2")
    n = len(page.evaluate("api('/api/local/models')")["loaded"])       # a real Ollama may hold one too
    assert heading(page).startswith(f"{n} model") and heading(page).endswith(" of " + page.evaluate("lmGB(LMSIZE.mem)"))
    assert "fits well" in page.locator("#lmtest .lmxnote").first.inner_text()          # the thresholds, said once
    assert "LM Studio's server is on, port 1234" in page.locator("#lmtest .lmxsrv").inner_text()

    # each verdict is a glyph (mask) plus a colour plus a word
    for model, cls, word in (("acme/small", "fits", "fits well"), ("acme/mid", "tight", "tight"), ("acme/huge", "big", "too big")):
        b = row(page, "downloaded", model).locator(".lmfit")
        assert b.get_attribute("class") == "lmfit " + cls and b.inner_text() == word
        assert "data:image/svg" in b.evaluate("e => { const s = getComputedStyle(e, '::before'); return s.maskImage || s.webkitMaskImage; }")
    tones = page.evaluate("""() => ['fits', 'tight', 'big'].map(c => getComputedStyle(document.querySelector('#lmtest .lmfit.' + c)).color)""")
    assert len(set(tones)) == 3
    assert row(page, "loaded", "acme/small").locator(".lmfit.fits").count() == 1
    assert row(page, "downloaded", "acme/small").get_by_text("Loaded").count() == 1

    # candidates: fits, then tight, then too big
    order = page.evaluate("""() => [...document.querySelectorAll('#lmtest [data-list="candidates"] .lmfit')]
                             .map(b => ({fits: 0, tight: 1, big: 2})[b.classList[1]])""")
    assert order and order == sorted(order)

    # Unload, Load: through lms, the heading follows, the keyboard stays in the screen
    page.get_by_role("button", name="Unload acme/small").click()
    page.wait_for_function("() => !document.querySelector('#lmtest [data-list=\"loaded\"] [data-id=\"acme/small\"]')")
    assert ["unload", "acme/small"] in lms_state(ember)["calls"]
    assert page.evaluate("!!document.activeElement.closest('#lmtest')")
    page.get_by_role("button", name="Load acme/mid").click()
    page.wait_for_function("() => document.querySelector('#lmtest [data-list=\"loaded\"]')?.textContent.includes('acme/mid')")
    assert ["load", "acme/mid", "--auto", "-y", "--ttl", "3600"] in lms_state(ember)["calls"]
    assert row(page, "loaded", "acme/mid").locator(".lmfit.tight").count() == 1

    # the server, off then on
    page.get_by_role("button", name="Turn LM Studio's server off").click()
    page.wait_for_function("() => /server is off/.test(document.querySelector('#lmtest .lmxsrv').textContent)")
    assert lms_state(ember)["server"] is False
    assert page.locator("#lmtest .lmxsrv .stat.waiting").count() == 1
    page.get_by_role("button", name="Turn LM Studio's server on").click()
    page.wait_for_function("() => /server is on/.test(document.querySelector('#lmtest .lmxsrv').textContent)")
    assert page.locator("#lmtest .lmxsrv .stat.done").count() == 1

    # the advice in the pickers: the New task sheet's model list, and the Team roles' option line
    page.evaluate("openNewTask()")
    page.wait_for_selector("#tknew", state="visible")
    page.locator("#tknagent").select_option("codex")
    page.wait_for_function("() => [...$('#tknmodel').options].some(o => o.value === 'lmstudio/acme/mid')")
    labels = page.evaluate("Object.fromEntries([...$('#tknmodel').options].map(o => [o.value, o.textContent]))")
    assert labels["lmstudio/acme/small"].endswith("· ✓ fits well") and labels["lmstudio/acme/mid"].endswith("· ◆ tight")
    assert labels["lmstudio/acme/huge"].endswith("· ✕ too big") and "fits" not in labels["gpt-x"]
    page.locator("#tknclose").click()
    team = page.evaluate("""() => { TEAM.cat = [{agent: 'opencode', model: 'lmstudio/acme/huge', label: 'acme/huge',
                                                 where: 'local', family: 'local'}];
                                    return teamSelect('lmx', {agent: 'opencode', model: 'lmstudio/acme/huge'}, 'x'); }""")
    assert "(this computer) · ✕ too big" in team

    if SHOTS:
        page.evaluate(MOUNT)
        page.wait_for_selector("#lmtest [data-list=candidates]")
        eng = page.context.browser.browser_type.name
        page.locator("#lmbox").screenshot(path=str(Path(SHOTS) / f"p6c-{eng}-dark.png"))
        page.evaluate("applyTheme('Natural History Light')")
        page.locator("#lmbox").screenshot(path=str(Path(SHOTS) / f"p6c-{eng}-light.png"))
        page.evaluate("applyTheme('Natural History')")

    # a download: the bar and its percent while it runs, every Download waits, then the screen refreshes
    lms_state(ember, get_delay=3)
    page.evaluate(MOUNT)
    page.wait_for_selector("#lmtest [data-lmx=get]:not([disabled])")
    first = page.locator("#lmtest [data-lmx=get]").first
    pick = first.get_attribute("data-id")
    first.click()
    page.wait_for_function("() => /: 50%/.test(document.querySelector('#lmtest .lmxprog')?.textContent || '')", timeout=10000)
    assert page.locator("#lmtest .lmxprog progress").is_visible()
    assert page.evaluate("[...document.querySelectorAll('#lmtest [data-lmx=get]')].every(b => b.disabled)")
    page.wait_for_function("() => !LMX.polling && document.querySelector('#lmtest .lmxprog').hidden", timeout=20000)
    assert ["get", pick, "-y"] in lms_state(ember)["calls"]

    # a hand-made view: candidates out of order (one downloaded), LM Studio not installed
    page.evaluate("""() => lmxDraw(document.getElementById('lmtest'), {
        hardware: {chip: 'Test chip', ram: 32 * 1024 ** 3, mem: 32 * 1024 ** 3, unified: true, gpus: []},
        lmstudio: {installed: false, running: false, port: null}, loaded: [], downloaded: [], download: null,
        candidates: [{id: 'x/huge', label: 'Huge', size_bytes: 60 * 1024 ** 3, note: '', fit: 'too big', downloaded: false},
                     {id: 'x/mid', label: 'Mid', size_bytes: 16 * 1024 ** 3, note: '', fit: 'tight', downloaded: false},
                     {id: 'x/have', label: 'Have', size_bytes: 1024 ** 3, note: '', fit: 'fits', downloaded: true},
                     {id: 'x/small', label: 'Small', size_bytes: 4 * 1024 ** 3, note: '', fit: 'fits', downloaded: false}]})""")
    assert heading(page) == "LM Studio is not installed"
    assert page.locator("#lmtest .lmxsrv").count() == 0 and "Install LM Studio" in page.locator("#lmtest").inner_text()
    ids = page.evaluate("[...document.querySelectorAll('#lmtest [data-lmx=get]')].map(b => b.dataset.id)")
    assert ids == ["x/small", "x/mid", "x/huge"]                         # fits, tight, too big; the downloaded one gone
    assert page.evaluate("[...document.querySelectorAll('#lmtest [data-lmx=get]')].every(b => b.disabled)")

    # no sideways scroll at phone width
    page.set_viewport_size({"width": 375, "height": 800})
    assert page.evaluate("document.getElementById('lmbox').scrollWidth <= document.getElementById('lmbox').clientWidth")
    if SHOTS:
        page.locator("#lmbox").screenshot(path=str(Path(SHOTS) / f"p6c-{page.context.browser.browser_type.name}-phone.png"))
