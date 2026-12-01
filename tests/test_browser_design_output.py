"""Browser tests: the Output review screen (design 2026-11-27).

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_design_output.py
Same harness as tests/test_browser.py. A figure opens on the screen with its pins,
a reply and Accept output (which resolves the comments on disk); a PDF draws every page
(the vendored pdf.js and its codecs) and gets a page strip and page navigation; a deck shows as slides through LibreOffice (the fake
tests/fake_soffice.py) or, without it, as text with a card to install it; Versions
lists the task's start and a run's copy; the drawer folds; 900 x 700 does not scroll
sideways.
"""
import base64
import json
import os
import sys

import pytest

from test_browser import BROWSERS, ROOT, _page, ember, git_repo, page, pin, png_with_box, serve  # noqa: F401


def _open(page, path):
    page.evaluate(f"openReview({json.dumps(str(path))})")
    page.wait_for_selector("#reviewview", state="visible")


# an 8x8 green JPEG 2000 codestream (sips' JP2 with its ICC box stripped)
J2K = ("/0//UQAvAAAAAAAIAAAACAAAAAAAAAAAAAAACAAAAAgAAAAAAAAAAAADBwEBBwEBBwEB/1IADAAAAAEB"
       "BQQEAAD/XAAjIncedup26na8bwBvAG7iZ0xnTGdkUANQA1BFV9JX0ldh/2QAEQABS2FrYWR1LXY1Lj"
       "IuMf+QAAoAAAAAACwAAf+Tw+MCB8+8CAc9z+wGBY5ogICAgICAgICAgICAgICA/9k=")


def four_page_pdf():
    """Red, blue, a CCITT G4 image (black) and a JPX image (green), each filling
    its page, so a page that failed to draw stays white. Stdlib only."""
    def stream(d, data):
        return b"<<%s/Length %d>>stream\n" % (d, len(data)) + data + b"\nendstream"
    img = b"/Type/XObject/Subtype/Image/Width 8/Height 8"
    # G4 of an all-white 8x8 image (one V0 per row, then EOFB), drawn inverted
    ccitt = stream(img + b"/ColorSpace/DeviceGray/BitsPerComponent 1/Decode[1 0]"
                   b"/Filter/CCITTFaxDecode/DecodeParms<</K -1/Columns 8/Rows 8>>",
                   b"\xff\x00\x10\x01")
    jpx = stream(img + b"/ColorSpace/DeviceRGB/BitsPerComponent 8/Filter/JPXDecode",
                 base64.b64decode(J2K))
    draws = [(b"1 0 0 rg 0 0 300 300 re f", None), (b"0 0 1 rg 0 0 300 300 re f", None),
             (b"q 300 0 0 300 0 0 cm /Im Do Q", ccitt), (b"q 300 0 0 300 0 0 cm /Im Do Q", jpx)]
    objs, kids = [b"<</Type/Catalog/Pages 2 0 R>>", None], []
    for content, image in draws:
        n = len(objs) + 1                       # this page's object number
        res = b"<</XObject<</Im %d 0 R>>>>" % (n + 2) if image else b"<<>>"
        objs += [b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 300]/Resources %s/Contents %d 0 R>>"
                 % (res, n + 1), stream(b"", content)] + ([image] if image else [])
        kids.append(b"%d 0 R" % n)
    objs[1] = b"<</Type/Pages/Kids[%s]/Count %d>>" % (b" ".join(kids), len(kids))
    out, offs = b"%PDF-1.5\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offs)
    return out + b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)


# the colour covering most of the drawn page: r, b, k(black), g, or null
COLOUR = """() => {
  const i = $('#rvimg');
  if(!i.complete || !i.naturalWidth) return null;
  const c = document.createElement('canvas');
  c.width = i.naturalWidth; c.height = i.naturalHeight;
  const x = c.getContext('2d'); x.drawImage(i, 0, 0);
  const d = x.getImageData(0, 0, c.width, c.height).data, n = {r: 0, b: 0, k: 0, g: 0};
  for(let p = 0; p < d.length; p += 4){
    const [R, G, B] = [d[p], d[p + 1], d[p + 2]];
    if(R > 200 && G < 60 && B < 60) n.r++;
    else if(B > 200 && R < 60 && G < 60) n.b++;
    else if(G > 150 && R < 60 && B < 60) n.g++;
    else if(R < 40 && G < 40 && B < 40) n.k++;
  }
  const [k, v] = Object.entries(n).sort((a, b) => b[1] - a[1])[0];
  return v > d.length / 4 / 2 ? k : null;
}"""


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
    pin(page, 0.7, 0.3)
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


def test_a_pdf_draws_every_page_and_has_a_page_strip_and_page_navigation(page, ember):
    """The vendored pdf.js draws every page, including the image codecs pdf.js 6 loads as separate
    files (CCITT and JBIG2 from jbig2.wasm, JPEG 2000 from openjpeg.wasm), under the page's CSP."""
    pdf = ember["home"] / "Beta" / "doc.pdf"
    pdf.write_bytes(four_page_pdf())
    logs, bad = [], []
    page.on("console", lambda m: logs.append(f"{m.type}: {m.text}"))
    page.on("response", lambda r: bad.append(f"{r.status} {r.url}")
            if "/vendor/" in r.url and r.status != 200 else None)
    _open(page, pdf)
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 1 / 4'", timeout=10000)
    page.wait_for_function(f"() => ({COLOUR})() === 'r'", timeout=10000)
    assert page.locator("#orStripLabel").inner_text().lower() == "pages"
    assert page.locator("#orThumbs .or-thumb").count() == 4
    page.wait_for_function("() => document.querySelector('#orThumbs .or-thumb canvas')", timeout=10000)
    page.locator("#rvnext").click()
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 2 / 4'", timeout=10000)
    page.wait_for_function(f"() => ({COLOUR})() === 'b'", timeout=10000)
    page.get_by_role("button", name="Page 3", exact=True).click()
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 3 / 4'", timeout=10000)
    page.wait_for_function(f"() => ({COLOUR})() === 'k'", timeout=10000)          # CCITT
    page.locator("#rvnext").click()
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 4 / 4'", timeout=10000)
    page.wait_for_function(f"() => ({COLOUR})() === 'g'", timeout=10000)          # JPEG 2000
    assert page.locator("#orThumbs .or-thumb[data-page='4']").get_attribute("aria-current") == "page"
    assert page.locator("#rvnext").is_disabled()
    pin(page)
    page.keyboard.type("on the last page")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved'", timeout=5000)
    assert page.locator("#orThumbs .or-thumb[data-page='4'] em").inner_text() == "1"
    assert page.locator("#orThumbs .or-thumb[data-page='1'] em").is_hidden()
    # a check Ember ran on the PDF itself, and the caption's facts
    page.wait_for_function("() => /All 4 pages the same size · 300 × 300 pt/.test($('#orChecks').textContent)", timeout=5000)
    assert "4 pages" in page.locator("#orCapText").inner_text()
    saved = json.loads((pdf.parent / ".review" / "doc.pdf.json").read_text())
    assert [(c["page"], c["text"]) for c in saved["comments"]] == [(4, "on the last page")]
    assert not bad, bad
    # a refused module worker makes pdf.js fall back to a "fake worker" quietly
    noise = [m for m in logs if m.startswith("error") or any(
        s in m for s in ("Content Security Policy", "Refused", "fake worker", "Warning"))]
    assert not noise, noise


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
    # (openTask's last step focuses the title: the chat has finished loading there)
    page.wait_for_function("() => state.layout !== 'task' && TK.inPane && tkThreadOn() && THR.th && $('#tktext').offsetWidth > 0"
                           " && document.activeElement.id === 'tktitle'")
    page.locator("#tktext").fill("@write fig.png: v3")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /echo: @write fig.png/.test($('#tkconv').textContent) && THR.th.runs.length === 2"
                           " && THR.th.runs.every(r => r.status !== 'running')", timeout=20000)
    # the run's end hooks (after its reply is in the thread) keep the agent's copy
    page.wait_for_function("p => api(`/api/versions?task=${TK.cur.id}&path=${encodeURIComponent(p)}`)"
                           ".then(d => d.versions.some(v => v.by === 'codex'))", arg=str(fig), timeout=10000)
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
    pin(page)                                       # a new comment opens the drawer on it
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


def _mark_at(page):
    """The first pin's place, as a fraction of the marks layer (where it was put, whatever the zoom)."""
    mk, layer = page.locator("#rvlayer .rvmark").first.bounding_box(), page.locator("#rvlayer").bounding_box()
    return (mk["x"] - layer["x"]) / layer["width"], (mk["y"] - layer["y"]) / layer["height"]


def test_a_pdf_goes_full_screen_and_back_with_its_page_zoom_and_comment(page, ember):
    """Full screen for a PDF (2026-11-30): the review fills the screen as it is and leaves everything where
    it was: the page, a chosen zoom, the comment and its pin. The window-filling fallback is forced here,
    as in a packaged webview (no element fullscreen); a native one is followed out where the engine has it."""
    pdf = ember["home"] / "Beta" / "doc.pdf"
    pdf.write_bytes(four_page_pdf())
    page.evaluate("() => { Element.prototype.requestFullscreen = () => Promise.reject(new Error('off here')); }")
    _open(page, pdf)
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 1 / 4'", timeout=10000)
    assert page.locator("#orFull").is_visible() and page.locator("#orFull").get_attribute("aria-pressed") == "false"
    page.locator("#rvnext").click()
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 2 / 4'", timeout=10000)
    pin(page, 0.3, 0.4)
    page.keyboard.type("seen in full screen")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved'", timeout=5000)
    page.locator("#orZoomIn").click()                                 # a chosen zoom: it stays through full screen
    page.wait_for_function("() => RV.zoom && $('#orZoomPct').textContent")
    zoom = page.locator("#orZoomPct").inner_text()
    before = page.evaluate("({rect: $('#reviewview').getBoundingClientRect().toJSON(), w: $('#rvimg').clientWidth,"
                           " parent: $('#reviewview').parentElement.id})")
    at = _mark_at(page)
    assert abs(at[0] - 0.3) < 0.03 and abs(at[1] - 0.4) < 0.03
    page.locator("#orFull").click()
    page.wait_for_function("() => OR.full === 'window' && $('#reviewview').getBoundingClientRect().height >= innerHeight - 1")
    r = page.evaluate("$('#reviewview').getBoundingClientRect().toJSON()")
    vw, vh = page.evaluate("innerWidth"), page.evaluate("innerHeight")
    assert (r["x"], r["y"], r["width"], r["height"]) == (0, 0, vw, vh)          # the whole window, nothing else
    assert page.locator("#orFull").get_attribute("aria-pressed") == "true" and page.locator("#orFull").inner_text() == "Exit full screen"
    assert page.evaluate("RV.page") == 2 and page.locator("#orZoomPct").inner_text() == zoom
    assert page.evaluate("$('#reviewview').parentElement.id") == before["parent"]
    at = _mark_at(page)                                               # the same zoom: the pin where it was put
    assert abs(at[0] - 0.3) < 0.03 and abs(at[1] - 0.4) < 0.03
    assert page.locator("#rvlist .comment-card textarea").input_value() == "seen in full screen"
    page.locator("#orFull").focus()                                   # ← → still turn the pages (Safari does not focus a clicked button)
    page.keyboard.press("ArrowRight")
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 3 / 4'", timeout=10000)
    assert page.locator("#rvlayer .rvmark").first.is_hidden()         # that pin is on page 2
    page.keyboard.press("ArrowLeft")
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 2 / 4'", timeout=10000)
    assert page.evaluate("$('#rvlayer .rvmark').style.display") == ""        # shown again (a point has no size: not "visible")
    page.keyboard.press("Escape")
    page.wait_for_function("() => OR.full === null")
    assert not page.evaluate("document.body.classList.contains('or-full')")
    after = page.evaluate("$('#reviewview').getBoundingClientRect().toJSON()")
    assert all(abs(after[k] - before["rect"][k]) < 1 for k in ("x", "y", "width", "height"))   # the same place in the app
    assert page.evaluate("document.activeElement.id") == "orFull" and page.locator("#orFull").get_attribute("aria-pressed") == "false"
    assert page.locator("#orZoomPct").inner_text() == zoom and page.evaluate("RV.page") == 2
    # closing the review leaves full screen too: nothing stays covering the app
    page.locator("#orFull").click()
    page.wait_for_function("() => OR.full === 'window'")
    page.locator("#rvclose").click()
    page.wait_for_selector("#reviewview", state="hidden")
    assert page.evaluate("OR.full === null && !document.body.classList.contains('or-full')")
    saved = json.loads((pdf.parent / ".review" / "doc.pdf.json").read_text())
    assert [(c["page"], c["text"]) for c in saved["comments"]] == [(2, "seen in full screen")]


def test_full_screen_from_changes_returns_to_the_changeset_around_the_pdf(page, ember):
    """Opened from Changes (the PDF in the centre of the changeset): full screen covers all of it and Esc
    brings back that same layout, the Changes panel as it was."""
    repo = ember["home"] / "Repo"
    repo.mkdir()
    (repo / "doc.pdf").write_bytes(four_page_pdf())
    git_repo(repo)
    (repo / "doc.pdf").write_bytes(four_page_pdf() + b"\n% changed\n")   # a changed output of the changeset
    page.evaluate("() => { Element.prototype.requestFullscreen = () => Promise.reject(new Error('off here')); }")
    page.evaluate("setLayout('task')")
    tid = page.evaluate("api('/api/tasks', {cwd: %s, brief: 'check the pdf'})" % json.dumps(str(repo)))["id"]
    page.evaluate("loadTasks()")
    page.evaluate(f"openTask('{tid}')")
    page.wait_for_function(f"() => TK.cur && TK.cur.id === '{tid}' && state.layout === 'task'")
    page.evaluate("setScreen('output', {path: %s, task: %s})" % (json.dumps(str(repo / "doc.pdf")), json.dumps(tid)))
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 1 / 4'", timeout=10000)
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('docked') && $('#reviewview').parentElement.id === 'chgout'"
                           " && $('#gd').parentElement.id === 'scr-output'", timeout=10000)
    files = page.locator("#gdfiles").inner_text()
    gd = page.evaluate("$('#gd').getBoundingClientRect().toJSON()")
    page.locator("#orFull").click()
    page.wait_for_function("() => !!OR.full")
    page.wait_for_function("() => $('#reviewview').getBoundingClientRect().top === 0 && $('#reviewview').getBoundingClientRect().left === 0")
    assert page.evaluate("$('#reviewview').getBoundingClientRect().height") >= page.evaluate("innerHeight") - 1
    assert page.evaluate("!!document.elementFromPoint(innerWidth - 5, 5).closest('#reviewview')")   # over the Changes panel
    page.keyboard.press("Escape")
    page.wait_for_function("() => OR.full === null")
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('docked') && $('#reviewview').parentElement.id === 'chgout'")
    assert page.locator("#gdfiles").inner_text() == files
    now = page.evaluate("$('#gd').getBoundingClientRect().toJSON()")
    assert all(abs(now[k] - gd[k]) < 1 for k in ("x", "y", "width", "height"))
    assert page.evaluate("$('#rvpage').textContent") == "p. 1 / 4"


def test_a_native_fullscreen_is_followed_out_when_the_browser_leaves_it(page, ember):
    """Where the engine has the Fullscreen API and allows it, the review goes truly full screen and the
    browser's own exit (fullscreenchange) brings the window layout back; where it refuses, the fallback
    holds. Either way the state ends consistent."""
    pdf = ember["home"] / "Beta" / "doc.pdf"
    pdf.write_bytes(four_page_pdf())
    _open(page, pdf)
    page.wait_for_function("() => $('#rvpage').textContent === 'p. 1 / 4'", timeout=10000)
    full_button = page.locator("#orFull")
    full_button.click()
    # The button updates after the native request settles. OR.full starts in window mode.
    page.wait_for_function("() => $('#orFull').getAttribute('aria-pressed') === 'true'")
    mode, fullscreen_id = page.evaluate("[OR.full, document.fullscreenElement?.id ?? null]")
    if mode == "native":
        assert fullscreen_id == "reviewview"
        page.evaluate("document.exitFullscreen()")
        page.wait_for_function("() => OR.full === null && !document.fullscreenElement")
    else:
        assert mode == "window" and fullscreen_id is None
        page.keyboard.press("Escape")
        page.wait_for_function("() => OR.full === null")
    assert not page.evaluate("document.body.classList.contains('or-full')")
    assert full_button.get_attribute("aria-pressed") == "false"

