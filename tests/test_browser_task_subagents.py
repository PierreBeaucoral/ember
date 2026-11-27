"""Browser regressions for Claude Code's task sidebar and the live thread.

Run: EMBER_BROWSERS=chromium,webkit python3 -m pytest -q tests/test_browser_task_subagents.py
"""
import json

from test_browser import ember, page, sync_api, transcript  # noqa: F401 (fixtures)
from test_browser_team import open_thread_task, settled


def test_the_claude_sidebar_row_opens_and_collapses_its_subagents(page, ember):
    home = ember["home"]
    folder = home / "Alpha"
    root = home / ".claude"
    project = root / "projects" / str(folder).replace("/", "-")
    session = next(project.glob("*.jsonl")).stem
    subagents = project / session / "subagents"
    subagents.mkdir(parents=True)
    for name, prompt in (("library", "Find related papers"), ("explore", "Find the relevant files")):
        records = [dict(json.loads(line), isSidechain=True) for line in transcript(folder, prompt, 1).splitlines()]
        (subagents / f"agent-{name}.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )
    (subagents / "agent-library.meta.json").write_text(
        json.dumps({"agentType": "librarian", "description": "Map the literature"}), encoding="utf-8"
    )

    task = page.evaluate("cwd => api('/api/tasks', {cwd, brief: 'Research task'})", str(folder))
    page.evaluate(
        "([id, root, session]) => api('/api/tasks', {id, link: {provider: 'claude', id: session, root}})",
        [task["id"], str(root), session],
    )
    page.locator('#areatabs [data-area="tasks"]').click()            # the task tabs show inside Tasks
    conversation = page.locator('#tasktabs [data-screen="conversation"]')
    conversation.click()
    if not page.locator("#tklist").is_visible():                       # Conversation: the list is a drawer behind ☰
        page.locator("#tkListToggle").click()
    page.locator(f'#tklist [data-task="{task["id"]}"]').click()
    page.locator("#tkListToggle").click()                          # picking a task folds the list again
    row = page.locator('#tkagents button.tkagc[data-subs="claude"]')
    listing = page.locator("#tksubs-claude")
    expect = sync_api.expect
    expect(row).to_have_attribute("aria-expanded", "false")
    expect(listing).to_have_count(0)

    row.click()
    expect(row).to_have_attribute("aria-expanded", "true")
    items = listing.locator("button.tksub")
    expect(items).to_have_count(2)
    expect(listing.locator('button.tksub[data-sfile="agent-explore.jsonl"]')).to_be_visible()
    librarian = listing.locator('button.tksub[data-sfile="agent-library.jsonl"]')
    expect(librarian).to_contain_text("librarian")
    expect(librarian).to_contain_text("Map the literature")

    with page.expect_response("**/api/subagent?**") as response:
        librarian.click()
    assert response.value.status == 200
    expect(page.locator("#shead h2")).to_have_text("Subagent agent-library")
    expect(page.locator("#main").get_by_text("Done with Find related papers", exact=True)).to_be_visible()

    # The transcript opens in History's session pane. Return to the task to collapse its list.
    page.locator('#areatabs [data-area="tasks"]').click()
    conversation.click()
    expect(row).to_have_attribute("aria-expanded", "true")
    row.click()
    expect(row).to_have_attribute("aria-expanded", "false")
    expect(listing).to_have_count(0)


def test_a_live_thread_update_keeps_the_finished_runs_activity_open(page, ember):
    open_thread_task(page, ember["home"] / "Alpha")
    settled(page, 1)
    page.locator('#areatabs [data-area="tasks"]').click()
    page.locator('#tasktabs [data-screen="conversation"]').click()

    expect = sync_api.expect
    run = page.locator("#tkconv .run")
    page.wait_for_function("() => THR.th && (THR.th.runs || []).length && THR.th.runs.every(r => r.status === 'done')")
    expect(run.locator(".stat")).to_have_count(0)                 # a finished answer shows no status pill
    run_id = run.get_attribute("data-run")
    activity = page.locator(f'#tkconv .run[data-run="{run_id}"] details')
    activity.locator("summary").click()
    expect(activity).to_have_js_property("open", True)
    assert activity.evaluate("node => { renderThread(); return node.isConnected; }")

    # A posted verdict wakes the live poll and adds a row without reopening the task.
    page.evaluate("() => api('/api/task/verdict', {task: TK.cur.id, verdict: 'approve'})")
    expect(page.locator("#tkconv .coordination").filter(has_text="approved revision")).to_be_visible()
    expect(activity).to_have_js_property("open", True)
    expect(activity.get_by_text("Prompt sent", exact=True)).to_be_visible()
