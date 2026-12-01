"""Browser tests: every agent and model from All panes, without leaving it.

Run:  EMBER_BROWSERS=chromium,webkit python -m pytest -q tests/test_browser_agents.py
Same harness as tests/test_browser.py (throwaway home; fake claude, codex,
opencode and pi). New chats use one choice of agent and model; Codex and
OpenCode chats (and a project's + chat with Claude Code) live in the Session
pane and the sidebar, are followed while on screen, and give the pane back to
Claude's timeline when a session opens.
"""
import json

from test_browser import ember, page, send, settled, thread_task  # noqa: F401 (fixtures)


def choose(page, agent, model=None):
    """Options for new chats: the agent, and the model when it has a list."""
    page.evaluate("openChatOpts()")
    page.wait_for_selector("#chatopts", state="visible")
    page.locator("#coagent").select_option(agent)
    if model is not None:
        page.wait_for_function("(m) => [...$('#comodel').options].some(o => o.value === m)", arg=model)
        page.locator("#comodel").select_option(model)
    page.locator("#coclose").click()


def new_chat_in(page, folder):
    page.locator("#btnNewChat").click()
    page.locator(f'#menu [role=menuitem][title="{folder}"]').click()


def test_a_codex_chat_runs_in_the_session_pane_with_its_model(page, ember):
    alpha = ember["home"] / "Alpha"
    page.evaluate("setLayout('panes')")
    choose(page, "codex", "gpt-x")
    assert page.evaluate("chatAgent()") == "codex" and page.evaluate("chatModel('codex')") == "gpt-x"

    page.locator("#btnNewChat").click()
    agent_item = page.locator("#menu [role=menuitem]").first
    assert "Codex · GPT-X" in agent_item.inner_text()                 # the choice, named where you start
    page.keyboard.press("Escape")
    new_chat_in(page, alpha)
    page.wait_for_function("() => $('#cell-main').classList.contains('agentchat')")
    assert page.locator("#tktitle").inner_text() == "New chat with Codex"
    assert page.evaluate("state.layout") == "panes"
    assert not page.evaluate("TK.cur")                                 # nothing created before you send

    page.locator("#tktext").fill("hello pane")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /echo: hello pane/.test($('#tkconv').textContent)", timeout=15000)
    assert page.evaluate("state.layout") == "panes" and page.evaluate("TK.inPane")
    t = page.evaluate("TK.cur")
    assert t["cwd"] == str(alpha) and t["sessions"][0]["provider"] == "codex"
    assert t["sessions"][0]["model"] == "gpt-x"
    assert "GPT-X" in page.locator("#tkmeta").inner_text()                # the header: each agent, its model, its state
    assert "GPT-X" in page.locator("#tkconv .run").first.inner_text() and "hosted" in page.locator("#tkconv .run").first.inner_text()

    # the sidebar lists it under its project
    row = page.locator("#tree .sess", has=page.locator(".agentmark", has_text="Codex"))
    page.wait_for_function("() => [...document.querySelectorAll('#tree .sess .agentmark')].some(e => e.textContent === 'Codex')")
    assert "hello pane" in row.first.inner_text()

    # an approval is answered in the pane
    page.locator("#tktext").fill("please run the tests")
    page.locator("#tktext").press("Enter")
    page.wait_for_selector("#tkconv .tkask", timeout=15000)
    page.locator('#tkconv .tkask [data-d="accept"]').click()
    page.wait_for_function("() => /echo: please run the tests/.test($('#tkconv').textContent)", timeout=15000)

    # a Claude session takes the pane back; the chat's follow stops
    page.wait_for_selector("#tree .sess >> text=alpha chat")          # its project's Claude sessions, listed too
    page.locator("#tree .sess", has_text="alpha chat").first.click()
    page.wait_for_function("() => !$('#cell-main').classList.contains('agentchat')")
    assert page.evaluate("TK.inPane") is False and page.evaluate("TK.abort") is None
    assert page.locator("#main").is_visible() and page.locator("#tkmain").is_hidden()

    # and the row brings the chat back, followed again
    page.locator("#tree .sess", has=page.locator(".agentmark", has_text="Codex")).first.click()
    page.wait_for_function("() => TK.inPane && /echo: hello pane/.test($('#tkconv').textContent)", timeout=15000)
    assert page.evaluate("!!TK.abort")

    # Home and back: the chat is followed again, in the same pane
    page.evaluate("setLayout('home')")
    assert page.evaluate("TK.abort") is None
    page.evaluate("setLayout('panes')")
    page.wait_for_function("() => !!TK.abort && TK.inPane && $('#cell-main').classList.contains('agentchat')")


def test_new_task_from_all_panes_picks_a_model_and_stays(page, ember):
    alpha = ember["home"] / "Alpha"
    page.evaluate("setLayout('panes')")
    page.evaluate("openNewTask()")
    page.wait_for_selector("#tknew", state="visible")
    page.locator("#tknpath").fill(str(alpha))
    page.locator("#tknagent").select_option("codex")
    page.wait_for_function("() => [...$('#tknmodel').options].some(o => o.value === 'gpt-x')")
    labels = page.evaluate("[...$('#tknmodel').options].map(o => o.textContent)")
    assert labels[0] == "default model" and "GPT-X (default)" in labels
    assert "Old" not in labels                                          # hidden models stay hidden
    page.locator("#tknmodel").select_option("gpt-x")
    page.locator("#tknbrief").fill("task from panes")
    page.locator("#tkngo").click()
    page.wait_for_function("() => /echo: task from panes/.test($('#tkconv').textContent)", timeout=15000)
    assert page.evaluate("state.layout") == "panes" and page.evaluate("TK.inPane")
    assert page.evaluate("TK.cur.sessions[0].model") == "gpt-x"

    # OpenCode's list: its providers' models, by provider
    page.evaluate("openNewTask()")
    page.locator("#tknagent").select_option("opencode")
    page.wait_for_function("() => [...$('#tknmodel').options].some(o => o.value === 'opencode/big-pickle')")
    groups = page.evaluate("[...$('#tknmodel').querySelectorAll('optgroup')].map(g => g.label)")
    assert "OpenCode" in groups
    page.locator("#tknclose").click()


def test_codex_terminal_starts_with_the_chosen_model(page, ember):
    alpha = ember["home"] / "Alpha"
    page.evaluate("setLayout('panes')")
    page.locator("#sbConsole").click()                          # the terminal lives in the console drawer
    page.wait_for_selector("#btnCodex")
    choose(page, "codex-term", "gpt-x")
    page.locator("#btnCodex").click()
    first = page.locator("#menu [role=menuitem]").first.inner_text()
    assert first.startswith("Model: GPT-X")
    page.locator(f'#menu [role=menuitem][title="{alpha}"]').click()
    ran = ember["home"] / "codex-ran.txt"
    page.wait_for_function("async () => (await api('/api/term/list')).some(t => t.kind === 'codex')", timeout=10000)
    for _ in range(50):
        if ran.exists() and ran.read_text().strip():
            break
        page.wait_for_timeout(100)
    args = ran.read_text().splitlines()
    assert args[0] == str(alpha)                                        # in the folder picked
    assert args[args.index("-m") + 1] == "gpt-x" and "--oss" not in args
    assert any(a.startswith("developer_instructions=") for a in args)   # Ember's note
    assert page.evaluate("[...TM.terms.values()].find(t => t.kind === 'codex').kind") == "codex"
    # never answered as a Claude tab
    assert page.evaluate("tabWaiting([...TM.terms.values()].find(t => t.kind === 'codex'))") is False


def test_the_choice_survives_a_reload_and_falls_back_when_the_agent_is_gone(page, ember):
    choose(page, "opencode")
    page.reload()
    page.wait_for_function("() => Object.keys(AGENTS).length > 0")
    assert page.evaluate("chatAgent()") == "opencode"
    page.evaluate("AGENTS.opencode.found = false")
    assert page.evaluate("chatAgent()") == "claude"                     # never a missing agent
    assert json.loads(page.evaluate("localStorage.getItem('ember-agent')"))["agent"] == "opencode"


def test_review_comments_from_a_pane_chat_go_to_its_message_box(page, ember):
    """Review changes from a chat in the Session pane: a drawer, and line comments
    go into that chat's composer, never typed into a terminal in the folder."""
    folder = ember["home"] / "Alpha"
    (folder / "a.md").write_text("one\n")
    page.evaluate("setLayout('panes')")
    choose(page, "codex")
    page.evaluate("openTerm('codex', {cwd: %s, label: 'codex · Alpha'})" % json.dumps(str(folder)))   # a Codex TUI in that folder
    page.wait_for_function("[...TM.terms.values()].some(t => t.kind === 'codex' && t.id)")
    new_chat_in(page, folder)
    page.locator("#tktext").fill("edit a")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /echo: edit a/.test($('#tkconv').textContent)", timeout=15000)
    (folder / "a.md").write_text("two\n")
    page.locator("#tkReview").click()
    page.wait_for_function("() => $('#gd').open && $('#gd').classList.contains('drawer')")   # never docked in the pane
    assert page.locator("#gdsend").inner_text() == "Add to the message box"     # a thread: whoever it is addressed to
    page.locator(".gdl code").last.click()
    page.locator("#gdtext").fill("say two, not 2")
    page.locator("#gdtext").press("Control+Enter")
    page.locator("#gdsend").click()
    page.wait_for_function("() => !$('#gd').open")
    assert "say two, not 2" in page.locator("#tktext").input_value()
    assert page.evaluate("state.layout") == "panes" and page.evaluate("TK.inPane")
    page.wait_for_function("() => document.activeElement.id === 'tktext'")


def test_a_chat_outside_any_project_is_listed_under_other_agent_chats(page, ember):
    elsewhere = ember["home"] / "Scratch"
    elsewhere.mkdir()
    page.evaluate("setLayout('panes')")
    page.evaluate("tkDraftChat('codex', %s)" % json.dumps(str(elsewhere)))
    page.locator("#tktext").fill("hello scratch")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => /echo: hello scratch/.test($('#tkconv').textContent)", timeout=15000)
    page.wait_for_function("() => /Other agent chats/.test($('#tree').textContent)")
    page.locator("#tree .sess", has_text="hello scratch").click()
    assert page.evaluate("TK.inPane && TK.cur.cwd") == str(elsewhere)


def test_history_opens_local_chats_and_continues_the_same_session(page, ember):
    codex_dir = ember["home"] / "Codex-only"
    zai_dir = ember["home"] / "Zai-only"
    codex_dir.mkdir()
    zai_dir.mkdir()
    codex = page.evaluate("cwd => api('/api/codex/start', {cwd, text: 'codex history', model: 'gpt-x'})", str(codex_dir))
    zai = page.evaluate("cwd => api('/api/opencode/start', {cwd, text: 'zai history', model: 'zai-coding-plan/glm-5.4'})", str(zai_dir))
    page.wait_for_function("""async ([cwd, id]) => {
        const params = new URLSearchParams({provider: 'opencode', cwd, id});
        const {messages} = await api('/api/task/messages?' + params);
        return messages.some(m => m.text === 'echo: zai history');
    }""", arg=[str(zai_dir), zai["session"]["id"]])

    page.locator('#areatabs [data-area="history"]').click()
    sidebar = page.locator("#tree")
    sidebar.get_by_text("Codex-only", exact=True).wait_for()
    sidebar.get_by_text("Zai-only", exact=True).wait_for()
    sidebar.get_by_text("Alpha", exact=True).click()
    sidebar.locator(".sess", has_text="alpha chat").wait_for()
    page.locator("#search").fill("glm-5.4")
    zai_row = sidebar.locator(".sess", has_text="zai history")
    zai_row.wait_for()
    assert "z.ai" in zai_row.inner_text()
    zai_row.click()
    page.locator("#main").get_by_text("echo: zai history", exact=True).wait_for()
    assert page.evaluate("api('/api/tasks').then(r => r.tasks.length)") == 0

    page.locator("#search").fill("")
    sidebar.get_by_text("Codex-only", exact=True).click()
    codex_row = sidebar.locator(".sess", has_text="codex history")
    codex_row.click()
    page.locator("#main").get_by_text("echo: codex history", exact=True).wait_for()
    page.locator("#historyContinue").click()
    page.wait_for_function("() => TK.inPane && $('#tkconv').textContent.includes('echo: codex history')")
    assert page.evaluate("tkSession(TK.cur).id") == codex["thread"]["id"]
    assert codex_row.count() == 1
    page.locator("#tktext").fill("same thread")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => $('#tkconv').textContent.includes('echo: same thread')")
    assert page.evaluate("api('/api/codex/threads').then(r => r.data.length)") == 1
    page.wait_for_function("() => HIST.sources.every(s => !s.loading) && !TEAM.loading && TK.diffFor === TK.cur.id")
    page.reload()
    page.locator('#areatabs [data-area="history"]').click()
    sidebar.get_by_text("Codex-only", exact=True).click()
    codex_row.wait_for()
    assert codex_row.count() == 1
    page.wait_for_function("() => HIST.sources.every(s => !s.loading)")


def test_history_list_survives_an_unavailable_provider(page, ember):
    page.route("**/api/history?source=opencode", lambda r: r.fulfill(status=502, json={"error": "unavailable"}))
    page.locator('#areatabs [data-area="history"]').click()
    page.get_by_role("button", name="Retry OpenCode history").wait_for()
    page.locator("#tree").get_by_text("Alpha", exact=True).click()
    page.locator("#tree .sess", has_text="alpha chat").click()
    page.wait_for_function("() => VIEW && VIEW.s")
    page.wait_for_function("() => HIST.sources.every(s => !s.loading)")


def test_history_keeps_a_mixed_agent_task_as_one_conversation(page, ember):
    thread_task(page, ember["home"] / "Alpha", text="codex main chat", stay_in_panes=True)
    send(page, "@claude read the note")
    settled(page, 2)
    page.evaluate("loadTasks()")
    page.wait_for_function("() => TK.cur.sessions.some(s => s.provider === 'claude')")
    task_id = page.evaluate("TK.cur.id")
    page.evaluate("id => api('/api/tasks', {id, archived: true}).then(loadTasks)", task_id)
    page.locator('#areatabs [data-area="history"]').click()
    sidebar = page.locator("#tree")
    row = sidebar.locator(".sess", has_text="codex main chat")
    row.wait_for()
    assert row.count() == 1
    assert all(label in row.inner_text() for label in ("Codex", "Claude Code", "archived"))
    row.click()
    page.wait_for_function("""id => TK.inPane && TK.cur.id === id &&
        ['codex main chat', 'read the note'].every(t => $('#tkconv').textContent.includes(t))""", arg=task_id)
    page.wait_for_function("() => HIST.sources.every(s => !s.loading) && !TEAM.loading && TK.diffFor === TK.cur.id")


def test_a_projects_plus_chat_asks_for_the_model(page, ember):
    alpha = ember["home"] / "Alpha"
    # in the Workspace too: the row's + shows on hover and opens the model menu
    page.evaluate("setLayout('workspace')")
    row = page.locator("#tree .proj", has=page.locator(f'.name[title="{alpha}"]'))
    row.hover()
    row.locator(".cli").click()
    page.wait_for_selector("#menu")
    assert page.locator("#menu [role=menuitemradio]").count() > 0
    assert page.locator("#treeN").inner_text() == "2"                   # the Projects label counts
    page.keyboard.press("Escape")
    page.evaluate("setLayout('panes')")
    plus = page.locator("#tree .proj", has=page.locator(f'.name[title="{alpha}"]')).locator(".cli")

    # Claude Code: its models, the current one ticked; the pick is kept for new chats
    # and opens the Tasks chat with it (as Codex and OpenCode do), not a terminal
    plus.dispatch_event("click")
    page.wait_for_selector("#menu")
    items = page.locator("#menu [role=menuitemradio]")
    assert items.first.inner_text().startswith("✓") and "default model" in items.first.inner_text()
    page.locator("#menu [role=menuitemradio]", has_text="Sonnet").click()
    assert page.evaluate("chatOpts().model") == "sonnet"
    page.wait_for_function("() => /Sonnet · Alpha/.test($('#tkmeta').textContent)")
    assert page.evaluate("[TK.draft.agent, TK.draft.model, TK.draft.cwd]") == ["claude", "sonnet", str(alpha)]
    assert page.locator("#tktitle").inner_text() == "New chat with Claude Code"
    assert page.evaluate("state.layout") == "panes" and page.evaluate("TK.inPane")

    # the first message runs Claude Code there, with the model picked
    page.locator("#tktext").fill("hello from history")
    page.locator("#tktext").press("Enter")
    page.wait_for_function("() => TK.cur && TK.inPane"
                           " && /echo:[\\s\\S]*hello from history/.test($('#tkconv').textContent)", timeout=30000)
    ran = json.loads((ember["home"] / "claude-headless-ran.json").read_text().strip().splitlines()[-1])
    assert ran["flags"]["--model"] == "sonnet" and ran["cwd"] == str(alpha)
    no_terminal = "api('/api/term/list').then(l => !l.some(t => t.kind === 'claude'))"
    assert page.evaluate(no_terminal)                                   # + chat opened no terminal

    # Codex: the account's models; picking one starts the chat with it
    choose(page, "codex")
    plus.dispatch_event("click")
    page.locator("#menu [role=menuitemradio]", has_text="GPT-X").click()
    page.wait_for_function("() => TK.draft && TK.draft.agent === 'codex' && $('#cell-main').classList.contains('agentchat')")
    assert page.evaluate("TK.draft.model") == "gpt-x" and page.evaluate("chatModel('codex')") == "gpt-x"

    # the terminal stays one step away: + claude opens one in the folder picked
    page.locator("#sbConsole").click()                          # the terminal lives in the console drawer
    page.wait_for_selector("#btnClaudeHome")
    page.locator("#btnClaudeHome").click()
    page.locator(f'#menu [role=menuitem][title="{alpha}"]').click()
    page.wait_for_function("async () => !(%s)" % no_terminal, timeout=10000)
