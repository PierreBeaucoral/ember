"""Browser tests: the Output review screen (design 2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_output.py
Same harness as tests/test_browser.py. A figure opens on the screen with its pins,
a reply and Accept output (which resolves the comments on disk); a PDF gets a page
strip and page navigation; a deck shows as slides through LibreOffice (the fake
tests/fake_soffice.py) or, without it, as text with a card to install it; Versions
lists the task's start and a run's copy; the drawer folds; 900 x 700 does not scroll
sideways.
"""
import json
import os
import sys

import pytest

from test_browser import BROWSERS, ROOT, _page, ember, page, png_with_box, serve  # noqa: F401
from test_browser_pdf import four_page_pdf


def _open(page, path):
    page.evaluate(f"openReview({json.dumps(str(path))})")
    page.wait_for_selector("#reviewview", state="visible")


def _pin(page, fx=0.5, fy=0.5):
    box = page.locator("#rvlayer").bounding_box()
    page.mouse.click(box["x"] + box["width"] * fx, box["y"] + box["height"] * fy)


def test_a_figure_opens_on_the_screen_takes_pins_and_accept_resolves_them(page, ember):
    fig = ember["home"] / "Beta" / "chart.png"
    fig.write_bytes(png_with_box(200, 100, (10, 10, 50, 50)))
    page.evaluate("setLayout('workspace')")
    _open(page, fig)
    page.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth > 0")
    assert page.evaluate("state.layout === 'task' && SCREEN === 'output'")
    assert page.locator("#scr-output").is_visible() and not page.locator("#tkmain").is_visible()
    assert page.locator("#rvname").inner_text() == "chart.png"
    assert page.locator("#orBackLabel").inner_text() == "Back to the panes"
    assert page.locator("#orThumbs .or-thumb").count() == 1            # a figure: one thumbnail
    assert page.locator("#orFormat").is_hidden()                       # no format switch that does nothing
    _pin(page, 0.7, 0.3)
    page.keyboard.type("larger axis labels")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved'", timeout=5000)
    assert page.locator("#rvlayer .rvmark").count() == 1
    assert page.locator("#orCount").inner_text() == "1 comment open"
    assert page.locator("#orOpenN").inner_text() == "1 open comment"
    assert page.locator("#orThumbs em").inner_text() == "1"
    # a reply: a comment of its own, linked in its text, shown under the first, with no second pin
    page.get_by_label("Reply to comment 1").fill("and the unit")
    page.get_by_label("Reply to comment 1").press("Enter")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved' && RV.comments.length === 2", timeout=5000)
    assert page.locator("#rvlist .rvitem.reply textarea").input_value() == "Re: comment 1: and the unit"
    assert page.evaluate("[...$('#rvlayer').children].filter(m => m.style.display !== 'none').length") == 1
    # Accept output: every open comment resolved on disk, the drawer says so
    page.locator("#orAccept").click()
    page.wait_for_function("() => $('#orCount').textContent === 'All resolved'", timeout=5000)
    saved = json.loads((fig.parent / ".review" / "chart.png.json").read_text())
    assert [c["status"] for c in saved["comments"]] == ["resolved", "resolved"]
    assert page.locator("#orOpenN").inner_text() == "0 open comments"
    assert "Output accepted: 2 comments resolved." in page.locator("body").inner_text()
    # Back returns to where the review was opened from
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    assert page.evaluate("state.layout") == "workspace"


def test_a_pdf_has_a_page_strip_and_page_navigation(page, ember):
    pdf = ember["home"] / "Beta" / "doc.pdf"
    pdf.write_bytes(four_page_pdf())
    _open(page, pdf)
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 1 / 4'", timeout=10000)
    assert page.locator("#orStripLabel").inner_text().lower() == "pages"
    assert page.locator("#orThumbs .or-thumb").count() == 4
    page.wait_for_function("() => document.querySelector('#orThumbs .or-thumb canvas')", timeout=10000)
    page.get_by_role("button", name="Page 3", exact=True).click()
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 3 / 4'", timeout=10000)
    page.locator("#rvnext").click()
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 4 / 4'", timeout=10000)
    assert page.locator("#orThumbs .or-thumb[data-page='4']").get_attribute("aria-current") == "page"
    assert page.locator("#rvnext").is_disabled()
    _pin(page)
    page.keyboard.type("on the last page")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved'", timeout=5000)
    assert page.locator("#orThumbs .or-thumb[data-page='4'] em").inner_text() == "1"
    assert page.locator("#orThumbs .or-thumb[data-page='1'] em").is_hidden()
    # a check Ember ran on the PDF itself, and the caption's facts
    page.wait_for_function("() => /All 4 pages the same size · 300 × 300 pt/.test($('#orChecks').textContent)", timeout=5000)
    assert "4 pages" in page.locator("#orCapText").inner_text()
    saved = json.loads((pdf.parent / ".review" / "doc.pdf.json").read_text())
    assert [(c["page"], c["text"]) for c in saved["comments"]] == [(4, "on the last page")]


@pytest.fixture(params=[True, False], ids=["libreoffice", "no-libreoffice"])
def deck_ember(request):
    """serve() with SOFFICE_BIN at the fake soffice, or at a path that does not exist."""
    def setup(home):
        exe = home / "bin" / "soffice"
        if request.param:
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "fake_soffice.py"}" "$@"\n')
            exe.chmod(0o755)
        os.environ["SOFFICE_BIN"] = str(exe)
        return {"office": request.param}
    old = os.environ.get("SOFFICE_BIN")
    gen = serve(setup)
    try:
        d = next(gen)
    finally:                                        # the server has copied the environment
        if old is None:
            os.environ.pop("SOFFICE_BIN", None)
        else:
            os.environ["SOFFICE_BIN"] = old
    yield d
    next(gen, None)


@pytest.fixture(params=BROWSERS)
def deck_page(request, deck_ember):
    yield from _page(request.param, deck_ember)


def test_a_deck_shows_as_slides_with_libreoffice_and_as_text_without(deck_page, deck_ember):
    page = deck_page
    deck = deck_ember["home"] / "Beta" / "release.pptx"
    deck.write_bytes(b"PK not really a deck")
    _open(page, deck)
    if deck_ember["office"]:
        page.wait_for_function("() => $('#rvpage').textContent === '1 / 1' && $('#rvimg').naturalWidth > 0", timeout=10000)
        assert page.locator("#orFormat").is_visible()
        assert page.locator("#orStripLabel").inner_text().lower() == "slides"
        assert page.locator("#orThumbs .or-thumb").count() == 1
        page.wait_for_function("() => /Converted by LibreOffice/.test($('#orCapText').textContent)", timeout=5000)
        page.locator("#orFormat [data-fmt=text]").click()
        page.wait_for_function("() => /Report/.test($('#orText').textContent)", timeout=10000)
        assert "install LibreOffice" not in page.locator("#orText").inner_text()
        page.locator("#orFormat [data-fmt=slides]").click()
        assert page.locator("#rvwrap").is_visible() and page.locator("#orText").is_hidden()
    else:
        page.wait_for_function("() => /Report/.test($('#orText').textContent)", timeout=10000)
        assert page.locator("#orFormat").is_hidden() and page.locator("#rvwrap").is_hidden()
        assert "Show slides: install LibreOffice" in page.locator("#orText").inner_text()
        page.get_by_role("button", name="Install LibreOffice…").click()
        page.wait_for_selector("#addons", state="visible")
    # view-only: no pins, no Accept (the server keeps comments for images and PDFs only)
    assert page.locator("#orAccept").is_disabled() and page.locator("#orResolve").is_disabled()
    assert page.locator("#orCount").inner_text() == "View only"


def test_versions_lists_the_task_start_and_a_runs_copy(page, ember):
    folder = ember["home"] / "Plots"
    folder.mkdir()
    fig = folder / "fig.png"
    fig.write_bytes(png_with_box(60, 40))
    # a thread task (its runs end with the hooks that keep versions)
    page.evaluate("setLayout('task')")
    page.evaluate("tkDraftChat('codex', %s)" % json.dumps(str(folder)))
    page.locator("#tktext").fill("hello")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => tkThreadOn() && /echo: hello/.test($('#tkconv').textContent) && THR.th.runs.every(r => r.status !== 'running')",
                           timeout=20000)
    _open(page, fig)                                 # in the task: its versions are kept from now on
    assert page.evaluate("RV.task") == page.evaluate("TK.cur.id")
    page.get_by_role("tab", name="Versions").click()
    page.wait_for_function("() => /Task start/.test($('#orPanel-versions').textContent)", timeout=5000)
    assert page.locator("#orPanel-versions .or-ver").count() == 2           # now + task start
    # a run changes the file: its copy is kept, credited to the agent
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    # back in the Session pane the review was opened from, with the task's chat reloaded there
    page.wait_for_function("() => state.layout !== 'task' && TK.inPane && tkThreadOn() && THR.th && $('#tktext').offsetWidth > 0")
    page.wait_for_timeout(300)
    page.locator("#tktext").fill("@write fig.png: v3")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /echo: @write fig.png/.test($('#tkconv').textContent) && THR.th.runs.length === 2"
                           " && THR.th.runs.every(r => r.status !== 'running')", timeout=20000)
    page.wait_for_timeout(500)                       # the run's end hooks
    fig.write_bytes(png_with_box(60, 40, (5, 5, 15, 15)))   # by hand: no version of its own
    _open(page, fig)
    page.get_by_role("tab", name="Versions").click()
    page.wait_for_function("() => document.querySelectorAll('#orPanel-versions .or-ver').length === 3", timeout=10000)
    rows = page.locator("#orPanel-versions .or-vershow b").all_inner_texts()
    assert rows == ["Now", "Codex", "Task start"]
    assert page.locator("#orUpdated").inner_text().startswith("Updated by Codex · ")
    # an earlier version shows read-only; Back to now returns
    page.locator("#orPanel-versions .or-vershow").nth(2).click()
    page.wait_for_function("() => /read-only/.test($('#orCapText').textContent)")
    assert page.locator("#orAccept").is_disabled()
    assert "/api/versions/file" in page.locator("#rvimg").get_attribute("src")
    page.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth === 60")   # the kept PNG, served
    page.get_by_role("button", name="Back to now").click()
    page.wait_for_function("() => !/read-only/.test($('#orCapText').textContent)")
    assert not page.locator("#orAccept").is_disabled()
    # Compare with now: Before / Now / Difference against the task's start
    page.locator("#orPanel-versions .or-ver").nth(2).get_by_role("button", name="Compare with now").click()
    page.wait_for_function("() => /100 pixels differ/.test($('#rvcmpinfo').textContent)", timeout=10000)
    page.get_by_role("button", name="Before").click()
    assert page.locator("#rvcmpinfo").inner_text() == "The version when the task started."
    # Request update goes to the agent that last changed the file
    page.locator("#rvask").click()
    page.wait_for_function("() => SCREEN === 'conversation' && /^@codex Review /.test($('#tktext').value)")


def test_the_drawer_folds_and_900_by_700_does_not_scroll_sideways(page, ember):
    pdf = ember["home"] / "Beta" / "doc.pdf"
    pdf.write_bytes(four_page_pdf())
    _open(page, pdf)
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 1 / 4'", timeout=10000)
    page.locator("#orDrawerBtn").click()
    assert page.locator("#orDrawer").is_hidden()
    assert page.locator("#orDrawerBtn").inner_text().strip() == "Open review"
    assert page.locator("#orDrawerBtn").get_attribute("aria-expanded") == "false"
    page.locator("#orDrawerBtn").click()
    assert page.locator("#orDrawer").is_visible()
    page.locator("#orDrawerX").click()
    assert page.locator("#orDrawer").is_hidden()
    # 900 x 700: the strip becomes a page select, the drawer covers the canvas, nothing overflows
    page.set_viewport_size({"width": 900, "height": 700})
    page.wait_for_timeout(200)
    assert page.locator("#orStrip").is_hidden() and page.locator("#orPageSel").is_visible()
    page.locator("#orPageSel").select_option("2")
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 2 / 4'", timeout=10000)
    _pin(page)                                       # a new comment opens the drawer on it
    page.keyboard.type("narrow")
    assert page.locator("#orDrawer").is_visible()
    assert page.evaluate("getComputedStyle($('#orDrawer')).position") == "absolute"
    for sel in ("#orAccept", "#orDrawerBtn", "#rvclose", "#rvnext"):
        assert page.locator(sel).is_visible(), sel
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("$('#scr-output').scrollWidth <= $('#scr-output').clientWidth")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved'", timeout=5000)


def test_other_screens_open_a_file_with_set_screen_and_leaving_keeps_the_panes_chat(page, ember):
    fig = ember["home"] / "Beta" / "via-screen.png"
    fig.write_bytes(png_with_box(40, 30))
    page.evaluate(f"setScreen('output', {{path: {json.dumps(str(fig))}}})")
    page.wait_for_function("() => RV.path && RV.path.endsWith('via-screen.png') && $('#rvimg').naturalWidth > 0")
    assert page.locator("#reviewview").is_visible() and page.locator("#orEmpty").is_hidden()
    # a file that does not load leaves the screen with its list, not blank
    page.evaluate("closeReview()")
    page.evaluate(f"setScreen('output', {{path: {json.dumps(str(fig.parent / 'gone.png'))}}})")
    page.wait_for_selector("#orEmpty", state="visible")
    # the Output screen class stays on body in the panes layouts: it must not hide their chat
    page.evaluate("setLayout('panes')")
    page.evaluate("tkDraftChat('codex', %s)" % json.dumps(str(ember["home"] / "Beta")))
    assert page.locator("#tktext").is_visible()


def test_the_rail_with_no_file_lists_outputs_to_open(page, ember):
    page.evaluate("setScreen('output')")
    page.wait_for_selector("#orEmpty", state="visible")
    assert "No output open" in page.locator("#orEmpty").inner_text()
    assert page.locator("#reviewview").is_hidden()
