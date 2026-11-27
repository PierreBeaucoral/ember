"""Browser test for the vendored pdf.js: a PDF opened for comments draws every
page, including the image codecs pdf.js 6 loads as separate files (CCITT and
JBIG2 from jbig2.wasm, JPEG 2000 from openjpeg.wasm), under the page's CSP.

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_pdf.py
Skipped when Playwright is not installed; reuses test_browser.py's fixtures.
"""
import base64
import json

from test_browser import ember, page  # noqa: F401  (pytest fixtures)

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


def test_a_pdf_draws_every_page_and_takes_a_comment(page, ember):
    pdf = ember["home"] / "Beta" / "doc.pdf"
    pdf.write_bytes(four_page_pdf())
    logs, bad = [], []
    page.on("console", lambda m: logs.append(f"{m.type}: {m.text}"))
    page.on("response", lambda r: bad.append(f"{r.status} {r.url}")
            if "/vendor/" in r.url and r.status != 200 else None)
    page.evaluate("setLayout('workspace'); setRight(true)")
    page.evaluate(f"openReview({json.dumps(str(pdf))})")
    page.wait_for_selector("#reviewview", state="visible")
    for n, colour in enumerate("rbkg", 1):
        if n > 1:
            page.locator("#rvnext").click()
        page.wait_for_function(f"() => $('#rvpage').textContent === 'p. {n} / 4'", timeout=10000)
        page.wait_for_function(f"() => ({COLOUR})() === '{colour}'", timeout=10000)
    page.locator("#rvlayer").click()
    page.locator("#rvlist textarea").first.type("on the JPX page")
    page.wait_for_function("() => $('#rvsaved').textContent === 'saved'", timeout=5000)
    saved = json.loads((pdf.parent / ".review" / "doc.pdf.json").read_text())
    assert [(c["page"], c["text"]) for c in saved["comments"]] == [(4, "on the JPX page")]
    assert not bad, bad
    # a refused module worker makes pdf.js fall back to a "fake worker" quietly
    noise = [m for m in logs if m.startswith("error") or any(
        s in m for s in ("Content Security Policy", "Refused", "fake worker", "Warning"))]
    assert not noise, noise
