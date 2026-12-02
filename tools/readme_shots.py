"""README screenshots and GIF from a made-up workspace: the real page, a real server, fake agents.

    python3 tools/readme_shots.py            # every scene -> docs/assets/readme/
    python3 tools/readme_shots.py gif        # one scene (stills, gif)

Needs the browser-test setup (tests/requirements-browser.txt, `playwright install chromium`), and ffmpeg
for the GIF. Nothing from your own home is read: the server runs in a throwaway one (tests/test_browser.serve),
and the fake Claude and Codex answer from DEMO (FAKE_DEMO, see tests/fake_claude_headless.py).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import test_browser as tb                                   # noqa: E402  (serve, git_repo, send, settled)

OUT = ROOT / "docs" / "assets" / "readme"
PROJECT = "aid-effects"
VIEW = {"width": 1440, "height": 900}

ASK = "Why does the event study show a dip two years before treatment?"
FIX = "Re-date treatment by the commitment year and redraw the figure."
PIN = "Dip at t = -2: dated by disbursement. Re-date by commitment."
DEMO = {"replies": [
    {"match": "Re-date treatment by the commitment", "agent": "codex", "limit": True, "text": ""},
    {"match": "dip two years before", "agent": "codex", "pause": 0.9, "delay": 0.07,
     "tools": [{"name": "shell", "input": {"command": "Rscript -e 'table(panel$first_disb - panel$first_commit)'"},
                "result": "0: 39   1: 8   2: 14"}],
     "text": "Agreed on the cause: in **14 countries** disbursement starts two years after commitment, so their "
             "t = -2 already has aid. Dating by `first_commit` removes the dip in a quick check "
             "(pre-period estimates within ±0.03). I can make that change in `build_panel.R` and redraw "
             "`figures/event_study.png` if you want."},
    {"match": "dip two years before", "agent": "claude", "pause": 0.7, "delay": 0.06,
     "tools": [{"name": "Read", "input": {"file_path": "analysis/event_study.R"},
                "result": "feols(y ~ i(rel_year, ref = -1) | iso3 + year, cluster = ~iso3)"},
               {"name": "Grep", "input": {"pattern": "first_disb", "path": "data/"},
                "result": "data/build_panel.R:41: first_disb <- min(year[aid > 0])"}],
     "text": "The dip at t = -2 comes from the panel, not the estimator. **14 of 61 countries** enter treatment "
             "in 2009, and `build_panel.R` dates treatment by the first disbursement, which lags the commitment "
             "by about two years. Those countries are already treated at t = -2.\n\n"
             "1. Date treatment by the commitment year (`first_commit`).\n"
             "2. Re-run with the Sun and Abraham estimator, so early cohorts are not used as controls.\n\n"
             "I would not trim the window: the dip is a timing error, and trimming would hide it."},
]}


def make_project(home):
    """aid-effects: an R analysis, a figure with a pre-trend dip, in Git."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    p = home / PROJECT
    (p / "analysis").mkdir(parents=True)
    (p / "data").mkdir()
    (p / "figures").mkdir()
    (p / "analysis" / "event_study.R").write_text(
        'library(fixest)\npanel <- readRDS(here::here("data", "panel.rds"))\n'
        "es <- feols(y ~ i(rel_year, ref = -1) | iso3 + year, data = panel, cluster = ~iso3)\n"
        'iplot(es)\n')
    (p / "data" / "build_panel.R").write_text("first_disb <- min(year[aid > 0])\n")
    x = list(range(-5, 6))
    est = [0.01, -0.02, 0.0, -0.11, 0, 0.08, 0.14, 0.17, 0.2, 0.19, 0.22]
    fig, ax = plt.subplots(figsize=(7, 4), dpi=150)
    ax.axhline(0, color="#888", lw=0.8)
    ax.axvline(-0.5, color="#bbb", lw=0.8, ls="--")
    ax.errorbar(x, est, yerr=[0.05] * len(x), fmt="o", color="#c2410c", capsize=3)
    ax.set_xlabel("Years relative to first aid disbursement")
    ax.set_ylabel("Effect on log GDP per capita")
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(p / "figures" / "event_study.png")
    plt.close(fig)
    (p / ".claude").mkdir(exist_ok=True)
    (p / ".claude" / "plan.md").write_text(
        "## Event study\n- [x] Build the country-year panel\n- [x] Estimate the TWFE event study\n"
        "- [~] Explain the dip at t = -2\n- [ ] Re-date treatment by commitment year\n"
        "- [ ] Sun and Abraham robustness\n- [ ] Redraw figures/event_study.png\n")
    tb.git_repo(p)
    return {"project": p}


def seed_usage(ember):
    """A Claude statusline snapshot (official_limits): a calm 5-hour meter instead of the empty home's estimate."""
    status = next(ember["home"].rglob("claude-devtools/token")).parent / "status"
    status.mkdir(exist_ok=True)
    later = time.time() + 3 * 3600
    (status / "demo.json").write_text(json.dumps({"session_id": "demo", "rate_limits": {
        "five_hour": {"used_percentage": 38, "resets_at": later},
        "seven_day": {"used_percentage": 21, "resets_at": later + 4 * 86400}}}))


def new_page(browser, ember, video=None):
    ctx = browser.new_context(viewport=VIEW, device_scale_factor=2,
                              **({"record_video_dir": str(video), "record_video_size": VIEW} if video else {}))
    seed = {"ember-simple": "0", "ember-tour-seen": "1", "cdl-addons-quiet": tb.missing_addons(ember)}
    ctx.add_init_script("(s => { try { for (const k in s) if (localStorage.getItem(k) === null) localStorage.setItem(k, s[k]); }"
                        " catch (e) {} })(%s)" % json.dumps(seed))
    pg = ctx.new_page()
    pg.goto(ember["url"] + "/launch?k=" + ember["token"])
    pg.wait_for_function("() => typeof setLayout === 'function'")
    return ctx, pg


def ask_two_agents(pg, ember):
    pg.evaluate("setLayout('task')")
    pg.evaluate("tkDraftChat('claude', %s)" % json.dumps(str(ember["project"])))
    tb.send(pg, "@claude @codex " + ASK)
    tb.settled(pg, 2, timeout=60000)
    pg.evaluate("setLayout('task')")
    pg.wait_for_function("() => state.layout === 'task' && TK.cur && !TK.inPane")
    time.sleep(1.5)


def scroll_to(pg, text):
    """The conversation scrolled so the element holding `text` is at the top."""
    pg.evaluate("t => [...document.querySelectorAll('#tkconv *')].find(e => e.children.length === 0"
                " && e.textContent.includes(t)).scrollIntoView({block: 'start'})", text)
    # scrollIntoView also scrolls the page's own boxes: put them back, only the conversation moves
    pg.evaluate("() => { for (const e of [document.documentElement, document.body, ...document.querySelectorAll('body > *')])"
                " if (!e.contains($('#tkconv')) || e === document.body || e === document.documentElement) e.scrollTop = 0;"
                " scrollTo(0, 0); }")
    time.sleep(0.8)


def scene_stills(browser, ember):
    """hero.png (two agents on one question), runs.png, limit.png (a run waiting for its limit), review.png."""
    ctx, pg = new_page(browser, ember)
    ask_two_agents(pg, ember)
    scroll_to(pg, ASK[:40])
    pg.screenshot(path=str(OUT / "hero.png"))

    pg.evaluate("setScreen('activity')")
    time.sleep(1.5)
    pg.screenshot(path=str(OUT / "runs.png"))
    pg.evaluate("setScreen('conversation')")

    tb.send(pg, "@codex " + FIX)
    pg.wait_for_selector(".cvwaiting", timeout=30000)
    time.sleep(1)
    scroll_to(pg, FIX[:40])
    pg.screenshot(path=str(OUT / "limit.png"))

    fig = ember["project"] / "figures" / "event_study.png"
    pg.evaluate("setLayout('workspace'); setRight(true)")
    pg.evaluate("openReview(%s)" % json.dumps(str(fig)))
    pg.wait_for_function("() => $('#rvimg').complete && $('#rvimg').naturalWidth > 0")
    tb.pin(pg, 0.386, 0.70)                               # the t = -2 point of the figure
    pg.locator("#rvlist textarea").first.type(PIN)
    time.sleep(1.5)
    pg.screenshot(path=str(OUT / "review.png"))
    ctx.close()


def scene_gif(browser, ember):
    """demo.gif: the question typed and sent, both agents' tools and answers arriving."""
    video = Path(tempfile.mkdtemp(prefix="ember-video-"))
    t0 = time.time()
    ctx, pg = new_page(browser, ember, video=video)
    pg.evaluate("setLayout('task')")
    pg.evaluate("tkDraftChat('claude', %s)" % json.dumps(str(ember["project"])))
    pg.evaluate("setRight(false)")                         # this view's Plan pane has no project picked: empty
    time.sleep(1)
    start = time.time() - t0 - 0.5                         # the GIF starts here, not on the loading page
    pg.locator("#tktext").type("@claude @codex " + ASK, delay=25)
    time.sleep(0.4)
    pg.locator("#tksend").click()                          # Enter would pick from the @ suggestions
    tb.settled(pg, 2, timeout=60000)
    time.sleep(2.5)
    ctx.close()                                          # writes the video
    webm = next(video.glob("*.webm"))
    gif = OUT / "demo.gif"
    # ponytail: 10 fps, 1000 px, 64 colours keep it near 2-3 MB; raise them if GitHub's size is no worry
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", str(webm), "-vf",
                    "fps=10,scale=1000:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=64:stats_mode=diff[p];"
                    "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle", str(gif)], check=True)


SCENES = {"stills": scene_stills, "gif": scene_gif}


def main(names):
    OUT.mkdir(parents=True, exist_ok=True)
    demo = Path(tempfile.mkdtemp(prefix="ember-demo-")) / "demo.json"
    demo.write_text(json.dumps(DEMO))
    os.environ["FAKE_DEMO"] = str(demo)                    # serve() passes os.environ on to the fake agents
    # a short, plain folder path on screen (Folder: /Users/Shared/ember-demo/aid-effects), not the temp dir's
    home = Path("/Users/Shared/ember-demo") if Path("/Users/Shared").is_dir() else Path(tempfile.gettempdir()) / "ember-demo"
    mkdtemp = tempfile.mkdtemp                              # one module: only serve()'s home is redirected

    def demo_home(prefix="", **kw):
        if prefix != "ember-browser-":
            return mkdtemp(prefix=prefix, **kw)
        shutil.rmtree(home, ignore_errors=True)
        home.mkdir()
        return str(home)
    tempfile.mkdtemp = demo_home
    try:
        for name in names or list(SCENES):
            server = tb.serve(make_project, projects=(PROJECT, "website"))
            ember = next(server)
            seed_usage(ember)
            try:
                SCENES[name](tb.browser("chromium"), ember)
                print("made", name)
            finally:
                next(server, None)
    finally:
        tb.stop_browsers()
        tempfile.mkdtemp = mkdtemp
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv[1:])
