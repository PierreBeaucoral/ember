"""Browser tests: one task thread with several agents.

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_team.py
Same harness as tests/test_browser.py (throwaway home; fake claude, headless
claude, codex and opencode). @mentions and the To: chip route a message, a
council answers side by side and its chair cites the answers, Compare runs
lines runs up, Pause holds the chair, and an agent's run shows who asked.
"""
import json

from test_browser import ember, page, git, git_repo, mcp_run, send, settled, thread_task  # noqa: F401 (fixtures)


def test_mentions_route_one_message_to_several_agents_with_labels(page, ember):
    alpha = ember["home"] / "Alpha"
    thread_task(page, alpha, stay_in_panes=True)
    send(page, "@claude @opencode compare the two loops")
    settled(page, 3)
    cards = page.locator("#tkconv .run")
    texts = [cards.nth(i).inner_text() for i in range(cards.count())]
    assert any(t.startswith("C") and "Claude Code" in t and "hosted" in t for t in texts)
    assert any("OpenCode" in t for t in texts)
    assert "You → Claude, OpenCode" in page.locator("#tkconv").inner_text()
    # the run's Activity: the exact prompt sent and the folder
    page.locator("#tkconv .run details summary").last.click()
    act = page.locator("#tkconv .run .act").last.inner_text()
    assert "Prompt sent" in act and "compare the two loops" in act and str(alpha) in act
    chips = page.locator("#tkmeta .runchips").inner_text()
    assert "Codex" in chips and "Claude" in chips and "OpenCode" in chips


def test_a_council_answers_side_by_side_and_the_chair_cites_them(page, ember):
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    page.locator("#tkto").click()
    page.wait_for_selector("#tktodlg", state="visible")
    for a in ("claude", "codex"):
        page.locator(f'[data-toa="{a}"]').check()
    page.locator("[name=tokind][value=council]").check()
    page.locator("#tochair").select_option("codex")
    page.locator("#tktodone").click()
    assert "council of 2" in page.locator("#tkto").inner_text()
    send(page, "which approach is safer?")
    settled(page, 4, timeout=30000)                        # 1 first run + 2 members + the chair
    council = page.locator("#tkconv .council")
    assert council.locator(".grid .run").count() == 2
    chair = council.locator(".run").last
    assert "chair" in chair.inner_text()
    cite = council.locator(".cite").first
    cite.click()                                           # [A1] scrolls to and marks that answer
    page.wait_for_function("() => document.querySelector('.council .grid .run.on')")
    th = page.evaluate("THR.th")
    members = [r for r in th["runs"] if r["role"] == "member"]
    assert all(r["mode"] == "read" for r in members)


def test_compare_runs_and_send_on(page, ember):
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    send(page, "@claude @opencode name three risks")
    settled(page, 3)
    boxes = page.locator("[data-runpick]")
    boxes.nth(1).check()
    boxes.nth(2).check()
    assert "Compare runs (2)" in page.locator("#tkCompare").inner_text()
    page.locator("#tkCompare").click()
    page.wait_for_selector("#tkcmp", state="visible")
    body = page.locator("#tkcmpbody").inner_text()
    assert "Findings" in body and "Checks (Ember verified)" in body and "not reported" in body
    page.locator("[data-review]").first.click()            # ask another agent to review it
    assert page.locator("#tktext").input_value().startswith("@")
    page.locator("#tktext").fill("")
    page.locator("[data-runfwd]").first.click()
    page.locator("#menu [role=menuitem]").first.click()
    assert "said:" in page.locator("#tktext").input_value()


def test_thread_updates_keep_the_reader_in_place_and_activity_open(page, ember):
    """Every run event re-renders the thread: the reader must stay on the same card, even when a card
    above grows (two agents streaming), and an opened Activity must stay open."""
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    send(page, "@claude @opencode name three risks")
    settled(page, 3)
    page.evaluate("TK.gen++")                               # stop the live follow: it would put the server's thread back
    page.set_viewport_size({"width": 1000, "height": 600})
    grow = "(i, n) => { const r = THR.th.entries.filter(e => e.kind === 'reply')[i]; r.text = (r.text || '') + '\\nline'.repeat(n); renderThread(); }"
    page.evaluate(f"({grow})(0, 40)")                       # long cards above and below the one we read
    page.evaluate(f"({grow})(2, 80)")
    page.locator("#tkconv .run details summary").first.click()
    y = page.evaluate("""() => { const c = document.querySelectorAll('#tkconv .run')[1]; c.scrollIntoView({block: 'start'});
                                return c.getBoundingClientRect().top; }""")
    page.evaluate("$('#tkconv').firstElementChild.dataset.kept = '1'; renderThread()")
    assert page.evaluate("$('#tkconv').firstElementChild.dataset.kept") == "1"   # nothing new: DOM left alone
    page.evaluate(f"({grow})(0, 60)")                       # the first card grows above the view
    after = page.evaluate("document.querySelectorAll('#tkconv .run')[1].getBoundingClientRect().top")
    assert abs(after - y) <= 2, (y, after)
    assert page.evaluate("document.querySelector('#tkconv .run details').open")


def test_pause_holds_the_chair_and_an_agents_run_says_who_asked(page, ember):
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    page.locator("#tkPause").click()
    page.wait_for_function("() => THR.th.paused && $('#tkPause').textContent === 'Resume'")
    send(page, "@council is this safe?")
    page.wait_for_function("() => /Paused: the chair waits/.test($('#tkconv').textContent)", timeout=25000)
    assert not page.evaluate("THR.th.runs.some(r => r.role === 'chair')")
    page.locator("#tkPause").click()
    page.wait_for_function("() => THR.th.runs.some(r => r.role === 'chair')", timeout=10000)
    # an agent launches a run through Ember (ember_mcp.py's endpoint, its own token, from
    # the MCP config Ember wrote for the Codex run started above)
    out = mcp_run(ember, agent="opencode", prompt="check the loop bounds", caller="codex", wait=15)
    assert out["status"] == "done"
    page.wait_for_function("() => /asked by Codex/.test($('#tkconv').textContent)", timeout=10000)


def test_review_loop_links_the_exact_revision_and_ember_verifies(page, ember):
    repo = ember["home"] / "Repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n")
    git_repo(repo)
    thread_task(page, repo, stay_in_panes=True)
    page.locator("#tkto").click()
    page.wait_for_selector("#tktodlg", state="visible")
    for a in ("codex", "opencode"):
        page.locator(f'[data-toa="{a}"]').check()
    page.locator('[data-toa="claude"]').uncheck()
    page.locator("[name=tokind][value=loop]").check()
    page.locator("#tocheck").fill("grep -q 2 app.py")
    page.locator("#tktodone").click()
    assert "writes" in page.locator("#tkto").inner_text()
    send(page, "@write app.py: x = 2")
    try:
        page.wait_for_function("() => /Ember verified: passed/.test($('#tkconv').textContent)", timeout=40000)
    except Exception:
        raise AssertionError(json.dumps(page.evaluate("({to: TK.to, e: THR.th.entries.map(e => [e.kind, e.verdict, e.exit, (e.text||'').slice(0,60)]), r: THR.th.runs.map(r => [r.agent, r.role, r.status, r.error])})"))[:3000])
    th = page.locator("#tkconv").inner_text()
    # the fake reviewer echoes the prompt, whose first VERDICT is "approve" (server.py takes the last match;
    # the greedy (.*) under re.S makes that the first): always an approval
    assert "Review loop:" in th and "Revision" in th and "OpenCode approved revision" in th
    page.locator("#tkconv .revchip").first.click()
    page.wait_for_function("() => $('#gd').open && /revision [0-9a-f]{7,} against/.test(GD.data && GD.data.label || '')")
    assert "app.py" in page.locator("#gdfiles").inner_text()
    assert git(repo, "stash", "list") == ""                                  # nothing added to the person's stash list


def test_agents_in_parallel_each_in_a_worktree_and_one_is_applied(page, ember):
    repo = ember["home"] / "Par"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n")
    git_repo(repo)
    (repo / "app.py").write_text("x = 2\n")                                   # uncommitted: the copies start from it
    thread_task(page, repo, stay_in_panes=True)
    page.locator("#tkto").click()
    page.wait_for_selector("#tktodlg", state="visible")
    for a in ("claude", "codex"):
        page.locator(f'[data-toa="{a}"]').check()
    page.locator("[name=tokind][value=parallel]").check()
    page.locator("#tktodone").click()
    assert "in parallel" in page.locator("#tkto").inner_text()
    send(page, "@codex:gpt-x @codex:gpt-y\n@write new.py: y = 1")           # two models of one agent race
    page.wait_for_function("() => document.querySelectorAll('#tkconv [data-wt=apply]').length === 2", timeout=40000)
    th = page.locator("#tkconv").inner_text()
    assert "In parallel, each in its own worktree" in th and "You → agents in parallel" in th
    assert not (repo / "new.py").exists()
    page.locator("#tkconv [data-wt=apply]").first.click()
    page.wait_for_function("() => /Applied/.test($('#tkconv').textContent)", timeout=10000)
    assert (repo / "new.py").read_text() == "y = 1" and (repo / "app.py").read_text() == "x = 2\n"
    assert page.locator("#tkconv [data-wt=apply]").count() == 1                # the other copy stays to compare
    page.locator("#tkconv [data-wt=discard]").last.click()
    page.locator("#askok").click()
    page.wait_for_function("() => /Discarded/.test($('#tkconv').textContent)", timeout=10000)
    assert page.locator("#tkconv [data-wt=apply]").count() == 0
