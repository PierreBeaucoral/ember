"""Live-session cost in the browser: receipt-to-render of one new turn.

    python tools/bench_live_browser.py [--root CODE_DIR] [500 5000 20000]

Needs Playwright with Chromium (python -m pip install playwright &&
python -m playwright install chromium). Starts CODE_DIR/server.py (default:
this checkout; point it at an older checkout for a before/after) in a
throwaway home holding one synthetic transcript (tools/bench_live.py turn()),
opens it, scrolls to the end (every turn rendered, as when following a live
session), then 30 times appends a turn and runs one live poll by hand:
  transport = poll start → reply parsed (server work + transfer + JSON.parse)
  applyTail = the synchronous JS of applying it (no frame wait)
  render    = reply parsed → applyTail done → two animation frames (style,
              layout, paint; quantized to the 60 Hz frame clock)
  total     = poll start → painted (transport + render, per sample)
Reports the median and p95 of each, and for the open: the /api/session body
size and open → first paint (openSession resolved + two frames).
--scroll: instead, scroll the open session 400 px a frame for 300 frames,
up from the end where it opens there (paged), else down from the top, so
turns are rendered (and fetched) as they come into view; reports frame-time
median / p95 / max and long tasks (count, total ms). Chromium only.
"""
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_live import turn  # noqa: E402

SAMPLES = 30
# applyTail wrapped: the time the reply reached it, and when the frame after it painted
WRAP = """() => { const real = applyTail; window.__t = {};
  applyTail = function(L, r){ window.__t.recv = performance.now(); const ok = real(L, r);
    window.__t.work = performance.now() - window.__t.recv;
    window.__t.done = new Promise(res => requestAnimationFrame(() => requestAnimationFrame(() => res(performance.now()))));
    return ok; }; }"""
SAMPLE = """async () => { LIVE.busy = false; window.__t = {}; const t0 = performance.now();
  await liveTick(); const end = await window.__t.done;
  return [window.__t.recv - t0, window.__t.work, end - window.__t.recv]; }"""


OPEN = """async ([slug, id]) => { const t0 = performance.now(); await openSession(slug, id);
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  const e = performance.getEntriesByType('resource').filter(x => x.name.includes('/api/session?')).pop();
  return [performance.now() - t0, e ? e.decodedBodySize : 0]; }"""
SCROLLS = """async () => { const m = $('#main'), gaps = []; let lt = 0, ltn = 0;
  const po = new PerformanceObserver(l => { for(const e of l.getEntries()){ ltn++; lt += e.duration; } });
  po.observe({type: 'longtask'});
  let last = await new Promise(r => requestAnimationFrame(r)), d = m.scrollTop > 0 ? -400 : 400;
  for(let i = 0; i < 300; i++){ m.scrollTop += d;
    const t = await new Promise(r => requestAnimationFrame(r)); gaps.push(t - last); last = t; }
  po.disconnect(); gaps.sort((a, b) => a - b);
  return [gaps[gaps.length >> 1], gaps[Math.floor(gaps.length * 0.95)], gaps[gaps.length - 1], ltn, lt,
          document.querySelectorAll('#timeline .turn').length]; }"""


def serve(root, n):
    home = Path(tempfile.mkdtemp(prefix="ember-livebench-")).resolve()
    claude = home / ".claude"
    cwd = home / "proj"
    cwd.mkdir()
    proj = claude / "projects" / str(cwd).replace("/", "-")
    proj.mkdir(parents=True)
    f = proj / "00000000-0000-4000-8000-000000000000.jsonl"
    f.write_text("".join(turn(i) for i in range(n)))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, HOME=str(home), CLAUDE_ROOT=str(claude), XDG_CONFIG_HOME=str(home / ".config"),
               CDL_UPDATES="0", CDL_IMPROVE="0", CDL_NO_OPEN="1")
    p = subprocess.Popen([sys.executable, "-B", str(root / "server.py"), "--port", str(port)],
                         env=env, cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        tok = next(home.rglob("claude-devtools/token"), None)
        if tok and tok.read_text().strip():
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
                return p, f, proj.name, f"http://127.0.0.1:{port}/launch?k={tok.read_text().strip()}"
            except OSError:
                pass
        time.sleep(0.1)
    p.kill()
    raise SystemExit("server did not start")


def p95(xs):
    return sorted(xs)[max(0, round(0.95 * len(xs)) - 1)]


def bench(pw, root, n):
    proc, f, slug, url = serve(root, n)
    try:
        browser = pw.chromium.launch()
        pg = browser.new_page(viewport={"width": 1440, "height": 900})
        pg.goto(url)
        pg.evaluate("localStorage.setItem('ember-tour-seen', '1'); localStorage.setItem('cdl-addons-quiet', '1')")
        pg.reload()
        pg.wait_for_function("() => typeof openSession === 'function' && typeof state !== 'undefined'")
        pg.evaluate(f"toggleProject({json.dumps(slug)})")
        open_ms, body = pg.evaluate(OPEN, [slug, f.stem])
        pg.wait_for_function("() => LIVE && LIVE.turns.length > 0", timeout=300_000)
        if SCROLL:
            out = pg.evaluate(SCROLLS)
            browser.close()
            return open_ms, body, out
        pg.evaluate("() => { while(LIVE.rendered < LIVE.turns.length) renderChunk(LIVE); }")
        pg.evaluate(WRAP)
        nxt, tr, wk, rd = n, [], [], []
        for k in range(SAMPLES + 1):
            pg.wait_for_function("() => !LIVE.busy")
            pg.evaluate("LIVE.busy = true")           # keep the 3 s timer out of the way
            with open(f, "a") as fh:
                fh.write(turn(nxt))
            nxt += 1
            a, w, b = pg.evaluate(SAMPLE)
            if k:                                     # the first poll may only learn the key
                tr.append(a); wk.append(w); rd.append(b)
        shown = pg.evaluate("[LIVE.rendered, LIVE.turns.length, LIVE.s.entries.length]")
        assert shown[0] == shown[1] == n + SAMPLES + 1 and shown[2] == 2 * shown[1], shown
        browser.close()
        return open_ms, body, (tr, wk, rd)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


SCROLL = False


def main(args):
    global SCROLL
    root = Path(__file__).resolve().parent.parent
    if args[:1] == ["--root"]:
        root, args = Path(args[1]).resolve(), args[2:]
    if args[:1] == ["--scroll"]:
        SCROLL, args = True, args[1:]
        print(f"{root} · Chromium · scrolling up 400 px a frame, 300 frames\n")
        print("| Turns | Open body | Open → paint | Frame median | Frame p95 | Frame max | Long tasks | Long-task total | Turns in DOM after |")
        print("|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        with sync_playwright() as pw:
            for n in [int(a) for a in args] or [500, 5000, 20000]:
                o, b, (fm, fp, fx, ln, lt, dom) = bench(pw, root, n)
                print(f"| {n:,} | {b / 1e6:.2f} MB | {o:.0f} ms | {fm:.1f} ms | {fp:.1f} ms | {fx:.0f} ms "
                      f"| {ln} | {lt:.0f} ms | {dom:,} |", flush=True)
        return
    print(f"{root} · Chromium · {SAMPLES} polls per size, one new turn each\n")
    print("| Turns | Open body | Open → paint | Transport median | Transport p95 | applyTail median | applyTail p95 "
          "| Receipt-to-render median | Receipt-to-render p95 | Total median | Total p95 |")
    print("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    with sync_playwright() as pw:
        for n in [int(a) for a in args] or [500, 5000, 20000]:
            o, body, (tr, wk, rd) = bench(pw, root, n)
            tot = [a + b for a, b in zip(tr, rd)]
            print(f"| {n:,} | {body / 1e6:.2f} MB | {o:.0f} ms | {statistics.median(tr):.1f} ms | {p95(tr):.1f} ms "
                  f"| {statistics.median(wk):.1f} ms | {p95(wk):.1f} ms "
                  f"| {statistics.median(rd):.1f} ms | {p95(rd):.1f} ms "
                  f"| {statistics.median(tot):.1f} ms | {p95(tot):.1f} ms |", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
