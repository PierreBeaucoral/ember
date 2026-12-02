# Changelog

## 2.5.1 (2026-12-02): review from Files, tasks in the order you use them

- **Review from Files › Output folder.** A PDF or figure previewed there (or in Files) now has its own Review button in the screen header; before, it only existed in the hidden side pane.
- **Recent tasks follow you.** The task list puts the task you last wrote in (a message, a steer or a verdict) on top, instead of keeping creation order.
- **A README with real screenshots and a demo GIF,** made from a made-up project by `tools/readme_shots.py` (re-run it at each release).
- **Two flaky tests fixed.** A browser test checked for the answered approval card once instead of waiting; the run tests' helper acted before a run's reply was written (macOS, Python 3.9).
- **CI: the browser job stops after 20 minutes.** A stuck browser install on the v2.5.0 tag would otherwise have hung for up to 6 hours.

## 2.5.0 (2026-12-02): long runs you can follow, limits you can wait out

- **The conversation stays still while an agent writes.** Ember patches the conversation in place
  instead of rebuilding it at every streamed word: your selection, an open detail, the scroll position
  and the Stop button survive. Each update of a task now sends only what changed (one update of a
  200-entry test thread: 1.6 MB before, 1 KB now), and a run in another task no longer reloads this one.
- **See what a running agent is doing now.** A line on its card names the tool it runs and shows a
  clock, its steps, the context it reads (flagged from 200k tokens), and "Needs you" when it waits for
  you. Its latest to-do list is pinned above it, "Thinking · ~n tokens" shows while it thinks (the
  thinking itself is not shown), and sub-agent steps sit under the step that started them.
- **Real usage for every agent.** Claude, Codex and OpenCode runs report their context and tokens
  while they run. Claude's last real 5-hour and weekly reading stays shown until its window resets,
  with its age ("as of 27 min ago"), instead of giving way to the estimate after ten minutes. Codex's
  limits update live.
- **A usage limit is waited out, not failed.** A run stopped by Claude's, Codex's or z.ai's limit
  waits for the reset, 5-hour or weekly, then continues the same session on its own, once. You can
  also Continue now, Hand over to another agent or Cancel. The wait survives an Ember restart, and Ember
  warns before you send when an agent's 5-hour window is above 90%.
- **Start fresh past 200k tokens.** When a session you continue reads more than 200k tokens a message,
  Ember asks whether to start a fresh one. Yes writes a hand-off note (brief, conversation, changed
  files, to-dos, last failure) without a model call; No asks again 100k later.
- **Every step keeps its detail.** Command outputs and diffs are saved on disk and load when you open
  a step; the largest runs used to keep none. A run that did not finish reaches the next agent as a
  summary of what it did instead of a half sentence, and the reviewer is told when its diff was cut.

## 2.0.1 (2026-12-01)

- Keep keyboard focus in the message box when a conversation finishes loading,
  so Enter sends the message you are composing after switching sessions.
- Stabilized browser checks for PDF full-screen exit, Codex session recovery
  after a restart, and keyboard navigation in long histories.

## 2.0.0 (2026-12-01): agents that work together, on the editor's desk

Released as v2.0.0. Below: what came after the desk was built (27 Nov), then the desk itself.

- **Allow and Decline on a Codex approval reach Codex again.** Codex numbers its requests (0, 1…); the
  page sent the number back as text, so Ember answered "that request is no longer waiting" and the
  command waited until Codex gave up. The two now compare as text, for OpenCode's approvals too. An
  approval of a run that ended (stopped, or Codex moved on) leaves the chat and the status bar.

- **A council member knows what was said before the council.** Members got the question only, so one
  could answer a different question than the conversation was about. Each now gets the conversation
  before the council and the map of the folder, never another member's answer: they still answer
  independently, and the chair compares.

- **Send now, as Ctrl+X Ctrl+S in Claude Code.** While Claude Code or Codex answers you, **Ctrl+Enter** (on
  macOS also ⌃X ⌃S) sends your message into the turn they are working on instead of after it; Enter still
  waits for the turn. The box says so while it applies. Claude Code takes it in at its next step, or answers
  it as a second turn if it was already writing its last words, and Ember waits for that answer before the
  run ends (checked live with Claude Code 2.1.332). Codex takes it through its `turn/steer`. A message that
  comes too late, or one for OpenCode, goes as the next turn: never lost. The message shows "sent now, into
  its turn".

- **A fresh session gets a map of the folder.** When an agent starts a new session in a task (not when it
  continues one), Ember attaches up to 2,400 characters from its own file index: the uncommitted changes
  and what each touches, used by and tested by, or the entry points of a clean folder, and the test files.
  A folder with nothing to map (figures only) gets none, and a map that cannot be built never stops a run.

- **graphify stays current and every agent can ask it.** After a run that could edit code, Ember runs
  `graphify update` on the folder (code only, no AI model, about 5 s on Ember itself), only where Git
  ignores `graphify-out/`, so it never shows up as the agent's edits. The agents you start in a task get
  a `graph_query` tool (a bounded `graphify query`), and the folder map mentions it. A graph whose
  communities a model named ("Panes And API Client") is left alone: graphify's update would rename them
  after their main node (all 37 on Ember's own graph); its age shows, and **Rebuild with /graphify**
  refreshes it whole.

- **Full screen for PDF review.** **Full screen** in the review bar of a PDF fills the screen with the
  review as it is: page, zoom, comments and pins stay. In a browser tab it uses the browser's full
  screen; in the packaged app it covers the window. Esc leaves it.

- **An agent's session survives an Ember restart.** Ember looked for the session to continue only in
  memory, so quitting Ember (or picking `opus` where the default had run) started the next message in a
  new session that got only a summary of the chat. The session is now saved in the task's conversation
  when the run starts; `opus` continues a run that reported `claude-opus-…`, and the default continues
  the model the default reported (Claude only: Codex and OpenCode names stay exact). A Claude session
  whose transcript is gone, or a Codex thread its server lost, starts once more, fresh, with the whole
  conversation, and the chat says so. A read-only follow-up to an editing run (or the reverse) continues
  the same session too: Claude Code and OpenCode get that turn's tools, Codex that turn's sandbox (its
  `turn/start` sandbox policy; a Codex that refuses it starts fresh, with the conversation).

- **Codex replies arrive faster after an approval.** Ember read Codex's output one byte per system call;
  after you answered an approval, the burst that ends the turn could arrive late (on Windows, seconds:
  the likely cause of two CI failures there, diagnosed by Codex; to be confirmed by the next CI run).
  The pipe is buffered now; on this Mac the approval test went from 0.9 s to 0.3 s.

- **A terminal that fails to start no longer raises an error in Safari's engine.** The empty terminal was
  closed while it still had a frame to draw.

- **CI fixes.** The tests used the Codex, OpenCode and LM Studio installed
  on the Mac they ran on; they now use the fakes everywhere. The fake servers skip a reverse-DNS lookup that
  stalled GitHub's Mac runners past OpenCode's 30 s start-up wait (macOS jobs: 13 min → 1 min). On Windows,
  the fake `lms` runs through a `.cmd`, the fake `claude` finds the test's home, and six graph tests have
  short names instead of 200 KB ones (that was what crashed the Windows 3.9 job). Linux tests Python 3.9 on
  Ubuntu 24.04, as Ubuntu 26.04 has no 3.9.

- **The file graph reads a CSS file with thousands of `url(` 100 times faster** (1.3 s → 0.01 s for 200 KB):
  an unquoted CSS url cannot hold `(`, so a run of unclosed ones no longer rescans 1,000 characters each.

- **Claude Code in the chat works as in the terminal: your skills and sub-agents.** Every Claude Code run
  Ember starts (the task chat, a council, a chair, a reviewer) can load your skills (`/review`, `/write`…)
  and dispatch your agents (writer-critic, coder, explorer…); typing `/review note.md` in the chat starts
  the skill. An editing run sees every built-in tool and may search and fetch the web (the librarian's
  tools); Ember still refuses `git push`, `rm -rf`, `sudo` and `git reset --hard`, in sub-agents too. A
  read-only run stays read-only and offline, sub-agents and skills included: checked live, a `coder`
  sub-agent and a skill that grants Bash created nothing. Sub-agents answer before the run ends, even when
  asked to work in the background. A sub-agent's tool calls show under "Used N tools" as "sub-agent · …";
  its own words stay out of the reply. Skills you marked `disable-model-invocation` (`deepread`,
  `new-project`) start only from the terminal. Each run's first request now carries your skills and agents
  (about 38k tokens, mostly cached, against about 13k). Your connectors (Gmail, Drive, Notion…) still do
  not load in these runs.

- **Read-only runs have a shell, a read-only one.** A council member, a chair, a reviewer or an agent's
  read-only helper can run commands (`graphify query`, `git log`, `Rscript -e` that only reads…) inside
  Claude Code's OS sandbox: writing in the task's folder or your home fails with "Operation not
  permitted", and the sandbox cannot be turned off from inside. Checked live in a real project: graphify
  answered, `touch` was refused. macOS, and Linux with `bubblewrap` and `socat`; on Windows read-only
  runs keep no shell.

- **A council names each member's model** in its To: label, so a local model (slow on a long brief) shows.

- **A long prompt or answer stays where you scrolled.** In a council, the member's prompt, its answer
  and Agent activity's exact prompt jumped back to their top at every update while a member ran.

- **Agents in parallel.** In the chat's **To:**, choose **In parallel (Git)**: 2–4 agents (or two models of
  one, `@codex:a @codex:b`) work at once on the same brief, each in its own Git worktree that starts from the
  folder as it is now, uncommitted and new files included. Each one's change shows as a revision you open,
  then **Apply to folder** (only when it applies cleanly; working tree only, your index and other changes
  untouched) or **Discard** (worktree and branch deleted). A plain folder is refused. Editing councils now
  start from the folder as it is too, and their worktrees no longer run the repository's hooks.

- **z.ai in the Ledger, estimated.** Below Claude Code and Codex, the Ledger shows z.ai's GLM Coding Plan:
  credits used in the last 5 hours and 7 days, computed from the tokens OpenCode stores (read-only) with z.ai's
  published rates and its half rate off-peak, and labelled "Estimated, not official". Pick Lite, Pro or Max
  to see a share of the plan's limits. An OpenCode task on z.ai moves the status-bar meter to z.ai.
  New `GET /api/subscriptions`: a later subscription is one source function and one table line.

- **Open each tool call under "Used N tools".** A command shows what ran and its output, a search its
  query and results, an edit or a write its diff; a file it names opens in the Files viewer. Works live and
  after the run, for Claude Code, Codex and OpenCode. Ember keeps up to 8,000 characters a step and
  24,000 a run; a read keeps its path only.

- **Drop files on the chat box.** Each dropped file is copied into `.ember-attachments/` in the task's
  folder (never overwritten; the folder is added to `.git/info/exclude`) and attached as a path the agent
  reads, as the paperclip does. Up to 20 MB a file; secret-looking names are refused. Images go as a path
  too: no agent Ember drives takes image bytes directly.

- **A project's + chat with Claude Code opens the in-app chat**, as Codex and OpenCode do, with the
  model picked in its menu. **+ claude** and ⌘K "New claude terminal" still open a terminal.

- **History includes local chats across agents.** Ember groups Claude Code, Codex and OpenCode
  conversations by project, including folders with only Codex or OpenCode sessions. Model labels
  identify z.ai where available. Open a local chat to read it, then select **Continue chat** to
  send in the same session. Linked task conversations stay together after a handoff.

- **Start a project chat from Tasks.** Choose a project in **In** and an agent in **To**.
  The first message creates the task, and Ember remembers the project. The task list opens
  with **Show tasks**, and its **⋯** menu has **New task with a brief…** for custom folders and worktrees.

- **Smaller code, same app** (audit: quality_reports/2026-11-27_simplify-audit-code-simplifier.md).
  The hidden old shell is gone: the icon rail, the Layout menu, Home's nav, the top-bar crumb and
  the terminal-fold leftovers. Also removed: 38 dead CSS rules, 81 overridden declarations and
  duplicate helpers. Duplicate CSS selectors are down from 86 to 66, and the cap test now holds 66.
  index.html is 15,606 lines, down from 15,802. A computed-style diff across 144 states, themes and
  widths shows no visual change.
- Fixes:
  - ⌘K's terminal item read a class that no longer existed, so it always said "Hide the terminal".
  - ⌘⇧M, or ⌘K's Maximize, pressed with focus in the console terminal hid History's conversation column.
  - Arrow keys at the end of the Files, Output-drawer and Map tabs left focus and selection on different tabs.
  - Nested projects resolved to the parent project in Files and Map.
- Removed server routes no client called: `/api/codex/thread` and `/api/opencode/sessions`.
  `project_graph.graph_for_files` is also gone.
- Tests:
  - CI runs all 14 unit-test files (it ran 4).
  - The browser suite shares one browser per engine. It is down from 282 runs to 238 and from about
    650 s to about 380 s, with every assertion kept.
  - `restart()` keeps the fake `lms` and `opencode`.
  - The local-models fixture no longer leaks into the OpenCode tests.

### The editor's desk (built 2026-11-27)

- **The editor's desk redesign** (plan: quality_reports/plans/2026-11-27_editors-desk-implementation.md; mockup:
  quality_reports/plans/2026-11-27_ember-reimagined/). Agents write, you referee.
  - Shell: a top bar of five areas (Desk, Tasks, History, Ledger, Setup), the task's tabs (Conversation,
    Changes, Runs, Files, Map), one "◆ N waiting" count, the 5-hour meter, search (⌘K) and light/dark (⌘⇧L).
    The icon rail is gone; the terminal lives in a console drawer over any area (Terminal in the status bar,
    ⌃`). Keys: g then d/t/h/l/s for areas, ⌥1–5 for task tabs. All panes stays as a view (⌘K, Setup › Appearance).
  - Desk (was Home): a docket of every decision waiting on you first (permission prompts with Allow once,
    your turn, tasks whose agents need you) under a claim heading; then Continue, Tasks, recent chats.
  - Changes: Code review and Output review are one screen per revision (code, outputs, plan.md, checks
    marked Reported or Ember verified) ending in one verdict bar: Accept revision, Request changes, Hand over.
  - Runs: the task's runs as lanes on a time axis (state as shape and colour, "waiting for your Allow"),
    council answers side by side with linked citations. Files: the explorer, its preview, the watched Output
    folder and graphify as a task tab. Map: restyled, scope Whole project / This task / What the lead touched.
  - History: three columns (projects, the session set in a reading serif, Context window now and Memory).
    Ledger: limits side by side (official, or the P90 estimate labelled), today and this week, the heatmap,
    where the week went, what fills the context. Setup: eleven pages (config inventory, memory, guard log,
    agents and models, new chat defaults, accounts, add-ons, alerts, appearance, help, app and privacy).
  - Local models (Setup › Agents and models): LM Studio's server on/off, loaded models (Unload), downloaded
    (Load), candidates to download, each marked fits well / tight / too big for this computer's memory
    (fits ≤ 0.5×RAM − 2 GB, tight ≤ 0.7×RAM − 2 GB); the same mark in every model picker. Routes
    GET /api/local/models, POST /api/local/server, /api/local/load, /api/local/unload.
  - Look: the Natural History theme (MVZlibrary palette by E. A. Chambers, MIT) in dark and light is the new
    default; a saved theme is kept. Public Sans for the interface and Source Serif 4 for agents' prose
    (vendored, OFL); type scale 12·13·14·16·17·20·26·34; sentence-case labels; headings as claims.
  - Fix: opening a task while Output review showed another task's file could leave the screen up (a race;
    the WebKit seams test failed 3 runs in 6, now 6 in 6).
- **Project graph: a graphify tab.** A project with `graphify-out/graph.html` gets a fourth tab that
  shows graphify's own graph (functions, classes, concepts and their communities) in the screen,
  with when it was built and **Rebuild with /graphify**. Why it differs from the other tabs: Ember's
  graph is its own live file-level index (`project_graph.py`, files linked by imports, tests and
  references, changed files marked); graphify's is a symbol and concept graph from its last run.
- **Design fixes from the 2026-11-27 audit** (plan: quality_reports/plans/2026-11-27_design-fixes.md).
  - Accessibility: the primary hover in Ember Light was 2.72:1 (now mixes the fill it sits on, 5.13:1);
    the five text composers show the same 2px focus ring as every control; small buttons, the status bar
    (now 24px) and pane tabs reach 24px targets; one disabled look for every button; faded text (other
    agents' runs, closed comment cards, muted graph nodes) keeps 4.5:1; the two scripted smooth scrolls
    respect reduced motion; the Files-row buttons get their 11px font back (an invalid shorthand was dropped).
  - Theme colours: Output review and Graph follow the theme (focus, selection, fills) instead of a fixed
    coral; coral stays for the rail, the Ember mark and comment pins. One primary per view (Accept output and
    the graph's Ask are secondary). Eyebrows dim, stat numbers in the text colour, memory links as links.
    Config rows, plan text and Team inputs at the meta size.
  - One system: legacy buttons (.copy, .copy.go, the Output screen's buttons) share the canonical button
    looks; icons drawn at one stroke width, status pills and checks use the shape glyphs, back buttons one
    arrow, chevrons for page navigation, one "+" sign; empty states share spacing and use real buttons;
    one top-bar height and side padding token for the task screens; uppercase labels one tracking token.
  - Code blocks are coloured by language (Python, JS/TS, R, shell, CSS, JSON); step chips carry an icon;
    every theme has its own teal and violet (kRead, kAgent), checked >= 4.5:1 on every surface and chip.
  - Under 760px (browser) the rail narrows to 48px instead of disappearing. Breakpoints use range syntax
    with one boundary per size (1000/1100/1200/1300); 1200px no longer matches two layouts.
  - CSS: 59 later same-selector copies folded into their first rule (checked: computed styles identical
    across 8 screens in both themes); the 87 left would change which rule wins, and a frontend check stops
    the number growing. Dead top-bar CSS removed.
- **Claude can use a shell in the conversation.** Headless Claude runs that can edit now get Bash
  (minus `git push`, `git reset --hard`, `rm -rf`, `sudo`), so it runs the tests itself instead of
  answering "this session has no shell". Read-only runs still have none. These are prefix rules,
  not a sandbox, and a shell can read Ember's token, so an edit run is as trusted as a terminal
  session. Agent-started edit runs still wait for your Allow.
- **OpenCode with no model chosen works with local models.** OpenCode's own default was a
  catalogue model that was not downloaded (`lmstudio/qwen/qwen3-coder-30b`: "No models loaded"),
  and Ember checked a different model (the first per-provider default) for loading. Ember now
  names the model itself: the largest downloaded local model (else OpenCode's first default),
  loads it in LM Studio if needed, and sends it explicitly. New OpenCode chats, and follow-up
  messages after LM Studio unloaded an idle model, load it in the background instead of failing.
  Checked live: gemma-4-12b loaded in 13 s; a 12B model takes minutes per agent turn. `LMS_BIN` points Ember at another `lms` (tests use a fake).
- **The change card lists what your last message changed.** In a conversation, "N files changed"
  counts files written since your last message (by modification time), not earlier work; +/− stay
  against the task's start. Review changes still shows everything. It applies to team threads and to
  messages sent from the page; a Claude terminal chat, or a chat just after reloading the page, still
  lists every change. Unit-tested; no browser test yet.
- **The conversation is easier to scan** (plan: quality_reports/plans/2026-11-27_conversation-colour.md).
  Your prompts sit in a blue-tinted panel under a blue "You"; "Claude" is peach on dark themes, rust on
  light ones; answer text and bold are back to full contrast. Each step row carries a tinted chip for its
  kind (read/search teal, edit green, shell amber, web blue, agent violet, thinking dashed) and a failed
  step's row is tinted red. The folded turn line adds the kind counts, an error chip and lines added/removed;
  a "Turn N · time" divider starts each prompt; inline code is tinted. Teal and violet are mixed from each
  theme's own colours, so every theme gets them.
- **A task is a group chat with roles** (plan: quality_reports/plans/2026-11-27_task-single-chat.md).
  - **Roles, any model each**: a lead (default Claude Code), a reviewer (default Codex) and
    implementers, chosen per task in the new **Team** column (right of the conversation from 1300px,
    a drawer behind **Team** below). Every agent and model Ember reaches is offered: Claude, Codex,
    and what OpenCode has connected (z.ai, Gemini, OpenRouter…, local models), labelled by family.
  - **What each run is told depends on its role**: your own runs (the lead, or whoever you
    addressed) get the chat so far; a run an agent asked for (an implementer) gets that agent's brief
    only and ends with a summary of at most 10 lines; a reviewer gets the brief and the diff; a council
    member the question only. The shared excerpt is 8,000 characters (was 24,000), older lines
    shortened first. Fewer tokens, and an independent reviewer.
  - **Turns**: a message without @ goes to the lead; "@claude @codex" answer one after the other, the
    second having read the first; a message sent while a turn runs waits ("answers next", Cancel).
  - **@ picks who answers**: typing @ lists the roles, the council and every model (↑↓, Enter/Tab, Esc);
    `@lead`, `@reviewer`, `@glm`/`@zai`, `@gemini`, `@local`, `@claude:opus`, `@opencode:<provider/model>`.
  - **The lead can run the task's test command** (MCP tool `run_check`; the command the person set in
    Team, nothing else) and dispatch to every model in the catalogue (`list_agents` shows the roles).
  - **Team → Now**: who answered, their role and state, the runs each asked for, Claude's own subagents;
    turns waiting; approvals waiting, also as a badge in the status bar.
  - Tests: tests/test_task_roles.py (roles, context per role, turns, catalogue, run_check, the Z.AI
    Coding Plan); tests/test_live_zai.py (live, `EMBER_LIVE=1`: GLM answers through Ember).
- Fixed: the sub-agent list dropped underscores from prompts (`test_frontend.js` → `testfrontend.js`).
- **The conversation reads like a Claude Code chat in the Claude app**: one 760px column; your messages
  as bubbles; answers as text under a one-line header (status only while not done); tool calls as
  compact rows ("Read server.py", "Ran `pytest -q`", "Edited index.html"), the last three live, folded
  into "Used N tools" when done (the old Activity details inside); a typing indicator while it streams;
  system lines (verdicts, checks, hand-offs, "answers next") quiet and centred; **Stop** in the
  composer stops your running turns. Run details (hosted, can edit, asked by…) moved to the ⋯ menu.
- **Local models work**: before a run on an LM Studio model, Ember starts LM Studio's server if needed
  and loads the model (`lms load --auto`, or LM Studio's own GPU offload without the Bionic backend;
  unloaded after an idle hour). The card says "Loading … in LM Studio" meanwhile. Cause of the earlier
  failure: the server was on with no model loaded ("No models loaded").
- **Download a local model from Team**: `lms get -y`, so LM Studio picks the staff pick and the variant
  that fits the machine; progress in Team; the model then appears in every picker.
- Hardened after Codex's review: an agent's MCP call can never pass as you (it always needs your
  approval to edit); only the lead runs the test command (one line, ≤ 500 characters, refused rather
  than cut); Stop during an agent's start-up is applied once it has started; the next turn waits until
  the previous reply is in the thread; a message is validated before it is recorded; your turn never
  continues a session started for an agent; a Git failure in a review loop is said, never "nothing to
  review"; review diffs ignore external diff and textconv helpers.
- Referee 2026-11-27 Lows fixed: L2 (Esc after a resize returns from a folder review), L5 (thread
  numbers escaped), L6 (the graph stops listing at its cap), L7 (a council member's run opens its
  council in Agent activity), L8 (a HEAD blob's size checked before reading it), L9 (office cache
  byte budget; a cached PDF evicted meanwhile is converted again).
- **Statuses have a shape, not just a colour** (from the Lovable prototype): Working a coral spinner,
  waiting/stopped a dashed ring, needs you an amber diamond, done a green check, failed a red cross
  (failed is no longer drawn as "needs you"; Working and Ready were both a green dot).
- **@ list grouped by family** (Claude, Codex, z.ai, local…); the model catalogue is kept 2 minutes per
  folder (a task's first @ took 9.6 s while Codex and OpenCode listed their models; now 14 ms).
- **Team → Now "Only"** (from the Emergent prototype's suggestions): show one agent's answers, the
  others folded to their header line. **Long answers get a jump list** of their sections.
- **README picture** (`docs/assets/layout.svg`) redrawn with the left rail and status bar; the Home
  tour's 8 boxes moved onto it.
- Fixed after a live council review of the day (Claude, Codex, GLM; gemma timed out; report:
  quality_reports/2026-11-27_council-review.md, chair's score ~75): a failed reply write can no longer
  leave the queue busy; **Stop** also cancels the turns waiting behind it; `@local` with no local model
  is refused instead of going to OpenCode's default (possibly hosted); a download can no longer stay
  "running"; the lead's `run_check` is bound to a per-agent signature agents cannot forge;
  `list_agents` returns the catalogue once. Known limits: `git add -A` in a snapshot honours the
  repository's own clean filters; `@reviewer` in the chat sees the conversation (the independent review
  is the review loop).
- Tests: tests/test_live_council.py (live, `EMBER_LIVE=1`, optional `EMBER_COUNCIL_QUESTION_FILE`);
  tests/fake_lms.py; tests/test_live_local.py (live, `EMBER_LIVE=1`: gemma-4-12b loaded by
  Ember and answering, 4 min on first load).

- **Agents' answers in a task are formatted**: bold, headings, lists, tables, code, links and maths
  (the session view's renderer, escaped first). A local image in an answer, `![](path)`, is a file
  card that opens in Output; a web image is a link.
- **Review loop, fixed for real**: the work tree is snapshotted in a temporary index (`read-tree`,
  `add -A`, `write-tree`, `commit-tree`). `git add -N .` + `git stash create` failed in any checkout
  with new files ("not uptodate. Cannot merge"), so every loop diffed HEAD against HEAD, and it marked
  the person's untracked files intent-to-add in their own index. Neither happens now.
- **All panes** (Figma "AI Collaboration Workspace"): one pane header (title, tabs as a segmented
  control, actions right); Session and Terminal lead, the right-hand panes step down; a 1px coral
  outline on the focused pane's header; in a window under 1200px the right column shows one pane at a
  time behind the inspector tabs.

- **A task is one conversation.** Every run gets the task's conversation so far (your messages,
  every agent's answers, review verdicts, hand-overs, Ember's checks) as attached context, shown in
  Activity under "Context Ember attached"; a run that continues its own session gets only what is new
  since its last answer. Capped at 24,000 characters (the newest kept). Council members see only what
  came before the council, so they still answer independently; the chair gets the answers as before.
  Each agent still keeps its own session (Ember cannot merge sessions across providers).
- **Review loop**: the base is the work tree when the loop starts, not HEAD, so in a checkout with
  uncommitted work the reviewer sees only the writer's change; a writer that changed nothing is said
  so ("changed no files: there is nothing to review") and no review of an empty diff starts (the check
  still runs). Found in a real loop: Codex was asked to review an empty diff and asked for a revision.
- **Sub-agents in the task sidebar**: an agent's row (▸ and a count) opens the agents it started: the
  runs it asked for through Ember's tools (agent · model, the first line of what it asked, status;
  a click shows that run's card in the conversation) and, for Claude Code, the subagents its own
  sessions started (type, the task Claude gave it, Running/Done/Stopped, tool calls, time; a click
  opens its transcript). `GET /api/task/subagents`. "Running" means the subagent's file was written in
  the last 90 s (Claude Code records no end marker). Ember's own headless Claude runs have no Task
  tool, so their sub-agents are the runs they ask for.
- Scrolling a task's conversation while agents worked pushed the reader back up (fix to be confirmed
  by Pierre). Every run event anywhere in Ember rebuilt the whole thread, closing any open Activity or
  output panel; the thread now redraws only when its content changed, keeps open panels open, and
  keeps the first visible block in place.

- **New design: the "AI Collaboration Workspace"** (plan: quality_reports/plans/2026-11-27_figma-workspace-design.md).
  A **left rail** replaces the top bar: Home, the five screens of a task (Conversation, Code review,
  Output review, Agent activity, Project graph), search (⌘K), Layout, and Settings (theme, add-ons,
  alerts, account, help, quit). The 5-hour meter moves to the status bar. **Instrument Sans** and
  **IBM Plex Mono** are bundled (vendor/, SIL OFL); Ember Dark and Ember Light are warm charcoal and
  warm white with a coral accent (Ember Light's primary buttons are coral with dark text). Home, the
  Workspace, All panes, menus, dialogs and the palette take the same look; every feature stays where
  it was or in the rail.
  - **Conversation**: a task sidebar (project, tasks, the task's agents with model and status, branch
    or worktree, Terminal/Plan/Usage/Files/Config), messages with avatars and model tags,
    coordination rows (accepted the task, checks, verdicts, comments, accepted outputs, handoffs), a
    change card ("N files changed · View diff"), output cards, and a docked composer with a paperclip
    (attach a file of the task folder), `@` and the To: avatars.
  - **Code review** is a screen (≥ 1200 px; a drawer below): the conversation condensed on the left,
    the revision under review and its latest check, changed files, the diff with **stored comment
    threads** (reply, resolve, reopen; "addressed in <rev> by <agent>"), and your **Approve** /
    **Request changes**.
  - **Output review** is a screen: page or slide thumbnails, zoom, page navigation, Before / Now /
    Difference, pins, and a drawer with Comments, Details and **Versions** (the task start and each
    run's copy), checks Ember really ran, **Request update** and **Accept output**. Decks
    (.pptx/.ppt/.odp) show as slides with the optional **LibreOffice** add-on, as text otherwise.
  - **Agent activity**: every run of the task on a timeline, and for each the exact prompt sent, the
    folder, attached context, tool calls with durations ("≈" for Claude: receipt times), checks and the
    result; **Export log** (Markdown or JSON).
  - **Project graph**: the folder's files and how they link (imports, renders, tests, sources,
    produces, documents, …) for the whole project, this task (changed files, their neighbours and
    linked tests) or what each agent read, edited and tested; an inspector with relationships,
    recent activity, Open file / Open diff, and **Ask about selection** (the file and its neighbours
    go to the team). Indexed by `project_graph.py` (stdlib heuristics; Python, JS/TS, R, Stata,
    LaTeX, Markdown, HTML, CSS). R scripts are followed through `here()`, `file.path()`, `paste0()`,
    `glue()` and variables assigned in the same file, for ggsave, fwrite, save_kable, saveRDS,
    write_csv, readRDS, fread and the like; logs and reports (session_logs/, quality_reports/) do not
    link to every file they mention. On a 3,517-file R project: 543 script → output links (was 2).
  - Server: `GET/POST /api/task/comments`, `POST /api/task/verdict`, `POST /api/review/accept`,
    `GET /api/task/export`, `GET /api/office`, `GET /api/office/pdf`, `GET /api/versions`,
    `GET /api/versions/file`, `GET /api/graph`; run steps carry `ts` and `done`; thread entries
    `comment`, `resolved`, `reopened`, `accepted`, and `verdict` with `by: "you"`.
  - Fixed: a task's thread re-rendered on every run event anywhere in Ember, which closed an opened
    Activity and, when a card above the view grew (two agents streaming), pushed the reader up. It now
    re-renders only when the thread changed, keeps open Activity and output panels, and holds the
    first visible block in place.
  - Fixed: a review loop's run could end before Ember attached the loop to it (the reviewer then
    never started); the packaged apps now include `claude_client.py`, `ember_mcp.py` and
    `project_graph.py`; switching or closing a PDF review no longer throws (pdf.js 6 documents have
    no `destroy()`); tests use their own Viz folder (`CDL_VIZ_DIR`).
  - Not as drawn: no static "fonts embedded" or "screenshot is current" ticks (only checks Ember
    runs); slides need LibreOffice; the mock's 7–10 px labels use Ember's type scale; 900 px windows
    still work (drawers).

- **Talk to any agent from a task** (plan: quality_reports/plans/2026-11-26_team-conversation.md).
  The task composer gets a **To:** chip and a **Send to** dialog: tick Claude Code, Codex and
  OpenCode, pick each one's model, choose **Can edit files** or read-only, and send to **each**,
  to a **council** (with a chair) or to a **review loop** (with a check command). For one
  message, type `@claude`, `@codex`, `@opencode`, `@local` (OpenCode with a model on this
  computer), `@council`, or `@codex:<model>`. Each answer is a run card: agent · model · local
  or hosted · read-only or can edit · asked by (you or an agent), with Stop, approvals inside
  the card, **Send on…** to pass an answer to another agent, and a follow-up to the same agent
  and model that continues its session.
- **Activity, folded under each card**: the exact prompt sent, the context Ember attached, the
  folder, the tool calls and files the agent reported, and usage. What an agent does not
  provide says "not reported" (Codex and OpenCode report no usage here).
- **Councils**: one question to 2–4 agents/models at once, read-only, answers side by side
  (A1, A2…). When all have ended, the chair writes Agreement / Disagreement / Open questions,
  citing [A1]…; each citation links to that answer's card. A member that cannot start is
  noted, and the others go on.
- **Review loop** (Git): one agent edits; Ember records the exact revision it left; a second
  agent reviews that diff, read-only, and ends with `VERDICT: approve` or `VERDICT: changes`;
  one asked-for change goes back to the writer (one round from the page); then Ember runs the
  check command and shows **Ember verified: passed / failed** with its exit code and output.
  Revision chips open Review changes on that exact revision (⛶ fills the window).
- **Compare runs**: tick 2 or 3 answers to see findings, files, time, usage, checks the agent
  reported and checks Ember verified side by side, then choose one or ask another agent to
  review it. **Pause / Resume** holds relays, chairs and next steps. Header chips show each
  agent's latest state.
- **Agents launch agents**: Claude Code and Codex, in a terminal or a run you started, get
  Ember's tools (`list_agents`, `start_run`, `run_result`) and can ask another agent to work;
  the run shows in the thread as "asked by". Runs launched from a terminal outside a task go
  to one task per folder.
- **Ask agents…** in the figure/PDF review bar and the document preview puts the file and its
  open comments into the task's message box (`@council` by default; change it before sending).
- **Tasks list** grouped as Needs attention, Running, Recent.
- **Limits**: councils are read-only from the page. At most 3 runs started by agents run at
  once, and an agent's run gets no Ember tools, so it cannot launch further (depth 1). An
  agent's request for an editing run waits on the card until you press Allow (the review
  loop's relayed change is the exception: you started that loop to edit). Headless Claude
  gets Read, Grep and Glob, plus Edit and Write when it can edit, never Bash, so your own
  allow rules cannot widen a run; it cannot ask approvals, so a refused tool shows as a failed
  step. It runs with `--strict-mcp-config` (none of your connectors), which cut its fixed cost
  from about 101k to about 13k cache tokens per run. Ember's tools reach a terminal only when
  Ember serves it (not Pi, not through a Windows `.cmd` shim). OpenCode can be launched but
  does not get Ember's tools.
- **Engine and API**: a run is one agent (`claude` | `codex` | `opencode`), a model, local or
  hosted, mode `read` | `edit`, started by `you` or an agent, with the prompt and context as
  sent. Codex runs through its App Server (sandbox `read-only` or `workspace-write`), OpenCode
  through `opencode serve` (`plan` or `build` agent), Claude through `claude_client.py` (headless
  `claude -p --output-format stream-json`, `--permission-mode dontAsk`). Each task keeps a thread
  log, `threads/<task>.jsonl`, in the app folder; runs live in memory until Ember restarts.
  `ember_mcp.py` is a stdio MCP server that calls Ember with its own run token, valid for
  `/api/mcp/*` only. Endpoints: `GET /api/thread`, `POST /api/runs` (up to 4 targets),
  `/api/council` (`mode: "edit"` puts each member in its own Git worktree, API only),
  `/api/loop` (up to 3 rounds), `/api/run/stop`, `/api/run/approve`, `/api/task/pause`,
  `GET /api/mcp/agents`, `POST` and `GET /api/mcp/run`; `/api/gitdiff` takes `from` and `to`
  commits for one exact revision, recorded with `git stash create` after `git add -N .`
  (files and the stash list stay as they are; new files are marked intent-to-add).
- Checked for real on 2026-11-26: headless Claude in read mode tried Write and was refused (no
  file created, no shell); Codex accepts the `mcp_servers.ember` `-c` overrides (`config/read`
  shows them, `tool_timeout_sec` 330). Tests: `tests/test_runs.py`,
  `tests/test_claude_client.py`, `tests/test_ember_mcp.py`, `tests/test_browser_team.py`.
  Real use on 2026-11-27 (one task, Pierre): the real council was not run (Pierre chose a review
  loop instead). One real review loop ran end to end (Claude writes, Codex reviews): Ember recorded
  the revision, parsed Codex's `VERDICT: changes` and relayed it, but the writer had changed nothing,
  so Codex reviewed an empty diff (fixed above). Claude launched six Codex runs through Ember's tools
  (read and edit; the edit ones waited for Allow). Codex `workspace-write` could not bind 127.0.0.1,
  so Ember's HTTP and browser tests cannot run inside a Codex run. No agent-launched local run yet.

- **Every agent and model from All panes** (plan: quality_reports/plans/2026-11-26_all-panes-agents.md).
  **＋ New chat → Agent** (also ⌘K "New chats: agent and model") picks the agent and its model
  for every new chat: Claude Code (terminal), Codex or OpenCode (a chat in the Session pane),
  Codex's own terminal UI, or Pi. Codex's list is what the account offers (`model/list`, hidden
  ones left out); OpenCode's is every model its config offers; both add the LM Studio and Ollama
  models downloaded on this computer, named `<runtime>/<model>`. A project's **+ chat** uses
  the same agent and first asks which model (the current one ticked; the pick is kept for new
  chats; **Other agent or options…** at the bottom); the choice falls back to Claude Code when the agent is no longer installed.
- **Codex and OpenCode chats in the Session pane**: the task conversation (streaming, approvals,
  Stop, Review changes as a drawer) moves into All panes / Workspace instead of switching to
  the Tasks view. Nothing is created until the first message, which becomes the chat's task.
  They are listed under their project in the sidebar (marked Codex / OpenCode), followed while
  on screen only (one long poll, aborted when a Claude session opens or you go Home, resumed
  when you come back). **New task** (⌘K, or New chat's menu) gets a **Model** list and, started
  from All panes or the Workspace, stays there. The model picked is kept on the task's session.
- **+ codex**: Codex's own terminal UI in a folder (when Codex is found, including the copy in
  ChatGPT.app), with the chosen model; a local one runs through `--oss --local-provider`.
  An explicit terminal kind: an unknown kind is refused instead of starting Claude Code, a
  reloaded page keeps each tab's kind, and only Claude tabs are tied to sessions or answered
  with typed digits.
- **Codex and OpenCode get Ember's instructions** (Viz, Plan, figure comments), with the Viz
  folder written out: Codex as developer instructions (thread start, resume, and `-c` for the
  terminal), added after the person's own `developer_instructions`, with the Viz folder added
  to their writable roots, never replacing either (read with `config/read`); OpenCode as
  `system` on each prompt.
- **OpenCode with LM Studio and Ollama**: Ember's own `opencode serve` gets the downloaded local
  models through `OPENCODE_CONFIG_CONTENT`, merged over the person's config, which is never
  written; a provider they configured keeps its address. It restarts to pick up a new model only
  while no session works or waits. Model lists show only models on this computer, not LM
  Studio's catalog. **Start LM Studio's server** (`lms server start`, on click only) when a
  local LM Studio model is picked and its server is off.
- Checked for real on 2026-11-26: OpenCode with `lmstudio/google/gemma-4-12b` read and edited a
  file (glob, read, edit; 396 s from prompt to idle, the model's load included). Codex with the same model answered, then
  trailed `<|channel>` tokens: its local mode speaks gpt-oss's format, so the model list says so
  for Codex with a non-gpt-oss local model.

- **Tasks**: a fourth layout next to Home, Workspace and All panes. A task is a brief, the
  folder it happens in (a plain folder or a Git repo, before any transcript exists) and the
  agent sessions that worked on it, each kept as (provider, profile, id). The task screen has
  the conversation, a docked composer, the agent and its status, and Review changes docked on
  the right (a drawer under 1100px, focus back on its button when it closes). Line comments
  go into the composer for whichever agent the task uses. Home lists tasks, those that need
  you first. Stored in the app folder (`tasks.json`); progress and "needs you" are derived.
- **Hardening from the referee audit** (quality_reports/referee_reports/2026-11-26_audit.md):
  a `.review` folder or file that is a link is refused, and kept copies are written by
  rename, never through a link; a task's "start" figures live in the app folder (a GET writes
  nothing into the project); creating a worktree runs none of the repository's hooks or
  filters; Codex and OpenCode are found and run with the login shell's PATH; a stale figure
  keeps the version its open comments were written on; SIGTERM stops the agents' servers;
  the OpenCode add-on installs the 1.19 line Ember supports.
- **A task can work in its own Git worktree** (New task → "Work in a new Git worktree"): Ember
  creates it on a branch `ember/task-<id>` under `.claude/worktrees/`, every agent works there,
  and the folder itself stays as it is. Review changes and the handoff read the worktree.
- **Task switching is safe**: the previous task's long poll is cancelled (WebKit allows six
  connections per host: a few switches used to freeze the macOS window), pending approvals are
  read back from the server, a fast reply is never skipped, and a Claude session linked under
  another profile is read, and resumed, under that profile only.
- **One adapter for every agent** (`PROVIDERS` in server.py): name, installed, a session's plain
  messages, sessions waiting for you; Claude Code's launch and resume in `claude_argv`. One
  contract test runs the same checks on Claude Code, Codex and OpenCode.
- **Codex**, natively, through its local App Server (`codex_client.py`; `CODEX_BIN`, PATH, or
  the ChatGPT app's bundled CLI): start, stream, stop, resume after a restart, history.
  Approvals wait for you and are answered by Codex's own request id, never automatically,
  and declined when Ember stops. A method a Codex build lacks is reported as unavailable.
- **Hand over** a task between Claude Code and Codex: an editable draft with the brief, where
  the last session got to, plan progress, changed files and the revision they compare with,
  open figure/PDF comments, recent checks and the source session, which stays resumable
  from the task's menu.
- **Review a plain folder**: when a task starts outside Git, Ember keeps a copy of its text
  files (500 files / 20 MB at most, hidden and secret-looking files left out) and Review
  changes compares with it.
- **Compare a regenerated figure**: comments keep the version they were written on
  (`.review/<file>.reviewed.<ext>`); Now, Before and Difference (pixelmatch 8.0.0, vendored)
  with the count of changed pixels. Different sizes are said, not stretched.
- **Usage for Claude Code and Codex**: Codex's own windows (used %, reset) under Claude's once
  you use Codex in Ember; the top-bar meter follows the open task's agent.
- **Any one agent is enough**: Claude Code only, Codex only, or both. Codex, OpenCode and Pi
  are add-ons with Install buttons; one "Ember also works with…" card on Home until you
  dismiss it. They are never part of the launch-time add-ons prompt.
- **Saves you can trust**: figure and PDF comments track the edit the server last
  acknowledged, an edit made during a save is saved right after it, and Close, Send or
  switching tabs wait for it; a failed save keeps the review open (with "Close without
  saving"). Plan ticks check a revision of the whole line, so items over 400 characters tick,
  and keep spacing, line endings and permissions. Plan, review and task writes are
  serialized per file and refuse when the file changed on disk meanwhile.
- **Home keeps your choices** across its refreshes: the folder for a new chat, keyboard focus,
  open panels, scroll; it says where a new chat starts before you start it.
- **Context chart**: one Tab stop (arrows, Home/End, Enter), at most 400 points with every
  compaction and the peak kept, a text summary (peak, compactions, now), and a limit per
  model, marked "≈" when estimated.
- **Narrow windows**: under 1200px the Workspace inspector opens as a drawer over the
  conversation instead of squeezing it; Esc closes it and focus returns.
- **PDF.js 6.5.438** (legacy build, with its JBIG2 and JPEG 2000 decoders) instead of 3.11.174;
  needs Safari 18 / WebKitGTK 2.46 for PDF comments. `vendor/VERSIONS.md` lists every vendored
  file with its source and sha256.
- **Diffs copy as code**: the +/− markers are drawn, not part of the text.
- **Tests in a real browser**: `tests/test_browser*.py` (Playwright, Chromium and WebKit, a
  throwaway home, fake claude/codex/pi) run in CI. The release check now makes the native
  window draw a PDF with pdf.js and report it.

- **Pi as an optional terminal agent**: when `pi` is installed (`PI_BIN`, then the
  login-shell PATH), a **+ pi** terminal button, a **New Pi terminal…** palette entry and a
  **Pi (terminal)** choice in New task (Pi opens in the task folder with the brief as its
  first message, a leading `-` or `@` defused since Pi has no `--`). All absent when Pi is
  not installed. `GET /api/agents` says which of claude, codex, opencode and pi are found.
  Pi's RPC mode was evaluated, not built (quality_reports/2026-11-26_pi-evaluation.md).

- **Documents as text** (optional MarkItDown add-on): `.docx`, `.pptx` and `.xlsx`
  open as text and tables from the Files pane and from Review changes
  (`GET /api/doc/markdown`). The converter lives in its own uv environment in Ember's
  data folder and runs as a subprocess on the file's bytes, cached by path, mtime and
  size; the reply carries the sha256 of what was converted. **Add to the task message**
  and **Hand over with this** append the text with its path and sha256 for you to edit
  before sending. `MARKITDOWN_BIN` points at another converter (the tests' stub).

- **OpenCode in tasks**: a task can start, continue, stop and hand over an
  OpenCode session next to Claude Code and Codex (`opencode_client.py`: one
  `opencode serve` child on 127.0.0.1 with a random password, OpenCode 1.19.x
  only, anything else refused as unsupported). Its permission asks wait for
  you, answered by OpenCode's id, and are rejected when Ember stops. A dropped
  event stream reconnects, re-reads pending asks and reloads the conversation.
  The task line names the model and whether it runs here or hosted
  (`OpenCode · ollama/qwen2.5:0.5b · local`), from the model's API address;
  Ollama and LM Studio models on this machine are listed by
  `/api/opencode/local-models`. The handoff menu offers every other agent.
- **Live sessions stay cheap as they grow**: the server keeps each followed
  transcript's parse at its last byte offset and reads only what was appended;
  a poll gets a patch (new entries, late tool results by `tool_use_id`, new chart
  points) instead of a re-parse and the whole chart series. At 20,000 turns one
  new turn costs the server 0.5 ms and 1.8 KB instead of 305 ms and 3.4 MB;
  poll to paint drops from ~680 ms to ~320 ms, the rest being the browser's
  redraw of the chart and timeline. A rewritten, truncated or replaced file,
  or an unknown cursor, gets a full snapshot
  (quality_reports/2026-11-26_live-benchmark.md, `tools/bench_live.py`).

- **Long sessions load in pages**: a session over 1,000 timeline entries opens at
  its end with its last turns in full and small stubs before them; earlier turns
  are fetched (`GET /api/session/range`) as you scroll up, jump (`#e=` links,
  search hits, chart clicks, j/k and the jump keys) or export. At 20,000 turns
  the open sends 5.6 MB instead of 22.9 MB and a live turn paints in 29 ms (p95)
  instead of 264 ms. Shorter sessions open at the top as before. TanStack Virtual
  was evaluated and not adopted
  (quality_reports/2026-11-26_paging-and-virtualization.md).

## 1.6.0 (2026-10-12): a context chart against the limit, one set of sizes

- **Context chart**: drawn against the model's context window (200k, or 1M when the
  model id says `[1m]` or the session went past 200k) instead of the session's own
  peak, so full means full. One solid area at full opacity (the faint cache-read
  part was below 2:1 in every theme), a dashed line at the limit, a red tick per
  compaction, 48px tall. Hover or focus a request for its numbers (cache read,
  write, new, output); click or Enter still jumps to the turn.
- **Step rows**: `cd <the project's folder> &&` is dropped from Bash rows, other home
  paths read `~/…`; a Skill call and the skill text it loaded are one row with the
  loaded size (skills loaded in parallel stay separate rows).
- **One set of sizes**: six font sizes (11, 12.5, 14, 16, 18, 30) and three corner
  radii (4, 6, 10) instead of twenty and twelve; a test fails on any new raw size.
- **Icons** drawn in the text colour (maximize, restore, refresh, collapse, close)
  instead of Unicode glyphs that differ between macOS, Windows and Linux; icon
  buttons are 28px targets.
- **Motion**: the tour highlight names what it animates and shares one easing curve.

## 1.5.1 (2026-10-12): design fixes

From the design assessment (quality_reports/2026-10-12_design-assessment.md),
checked in all ten themes.

- **Narrow windows**: below 1200px the inspector starts closed (Ctrl+0 brings it
  back), and a terminal pane with no tab is just its bar, so the conversation
  keeps its height. In a narrow conversation column the transcript no longer
  runs past the right edge.
- **All panes**: the right column keeps at least 300px; the Retrospective button
  shrinks instead of overlapping the Plan and Config tabs.
- **One main button per screen**: the top-bar Resume is gone (the session
  header's **Resume in terminal** and ⌘K remain); **New chat** is an outline
  button. Usage numbers are plain text, "You" and "Claude" are labelled in the
  text colour, and "Context +N" reads "+N in context", so the accent marks only
  what you can act on. Cobalt gets its own selected-row tint.
- **Home**: Continue first, then Recent chats, then Start something new. Runs
  started by `claude -p` (digests, retrospectives, scripts) are listed apart
  under **Automated runs** and are never the chat to continue. The tour comes
  last and folds to its title once taken. Sections drop their borders and
  uppercase labels; only Continue stays a card.
- **Colour is never the only signal**: a failed step shows a diamond, a step
  with no result a ring, a successful one a dot. "New activity" on a project is
  an accent ring, no longer a second green dot.
- **Themes**: Solarized Dark and Light use base2 / base02 for text, so titles
  stand apart from details; Ember Light's thinking colour moves away from blue.
  A test keeps text and secondary text at least 12 lightness points apart.
- **Add-ons**: taste-skill, hallmark and Obsidian skills join the list and start
  ticked when missing; caveman is offered unticked, labelled "recommended only
  for coding" (once installed it changes every reply until `/caveman off`).

## 1.5.0 (2026-10-09): what Claude Code users ask for

Eight changes picked from a feature map of the Claude Desktop app and 309 public
issues and comments about Claude Code (quality_reports/replica/).

- **Keep your chats**: Claude Code deletes conversations older than 30 days unless
  `cleanupPeriodDays` says otherwise, and Ember can only show what is still on
  disk. A setup step says so and, with one click, sets it to 10 years: only that
  key changes, after a copy of settings.json is saved (a symlinked settings.json
  is written through, so a dotfiles link survives).
- **Review changes**: the project's working tree in git against HEAD, or against
  where it left any local branch, with new files included. Click a line, or move
  with ↑ ↓ and press Enter, to comment on it; **Send to Claude** types every
  comment, as one line, into the Claude tab (you press Enter). From the session
  header (**Changes**), the end-of-session card and the palette. Read-only: the
  repository's own diff drivers, textconv and fsmonitor are switched off;
  untracked symlinks and secret-looking files are listed but not read, and new
  files stop being read past 2 MB in total (data folders). Names with accents or
  spaces, binary deletions, mode changes and the user's own diff settings keep
  paths and line numbers exact; the repository's own git filters are switched off
  too, git never goes to the network (no lazy fetch) and submodules are summarised,
  not diffed; a git failure (dubious ownership, a 20 s timeout) is shown, not taken
  for "no changes". The session-end card's file count gets the same protections.
- **Needs you**: with the Live activity add-on, sessions waiting on a permission
  prompt appear above the projects with what they ask (read from the transcript;
  the hook still records metadata only), then the ones where it is your turn, for
  an hour. Click to go to the terminal or open the conversation. Background
  subagents and parallel tools no longer flip the state. **Allow once** answers a
  permission prompt only in the Ember tab started with that session and when the
  hook and the transcript name the same call, and it is the only open call of
  that tool; never on a question, a plan approval or a subagent's prompt. Ember
  never types a prompt of its own into a terminal showing a permission prompt.
  The *Live activity* hook now also records `PermissionDenied` (reinstall it from
  Add-ons) so a denied prompt leaves the list.
- **New chat options**: model, effort, permission mode and a git worktree for every
  new chat (Home, the New chat menu, the palette), checked against the CLI's own
  choices. A folder that is not a git repository starts without the worktree, and
  says so; tasks Ember starts for a file (figure feedback, a review) never get one.
  **Fork** (the ▾ next to Resume, or the palette) continues a conversation as a new
  one (`--fork-session`).
- **Account profiles**: Ember lists `~/.claude` and every `~/.claude-<name>` folder
  as an account, switches between them from **Account** in the sidebar, and starts
  terminals with `CLAUDE_CONFIG_DIR` set to the one on screen. **New account
  profile** creates the folder and opens a terminal to sign in. Ember started with
  `CLAUDE_CONFIG_DIR` shows that folder; official limits and the usage baseline
  only come from the profile on screen, and running terminals keep the account
  they started with.
- **Compactions you can see**: a marker above every turn where the context was
  compacted, and a *compactions* jump chip (key **c**). Everything before it stays
  readable.
- **Where the week went**: in the Usage tab, output by who wrote it (your chats, each
  kind of subagent) and an estimate of what each MCP server, skill and tool put into
  the context window over 7 days.
- **Open edits with their diff** (View menu): edit rows open on their own and lead
  with the diff, the raw input folded below. A Write that creates a file shows its
  content as added lines.

## 1.4.3 (2026-10-06): tests

- Removes a Windows unit test for the mark-clearing code that 1.4.2 deleted;
  the release smoke test, which opens the window with the mark in place,
  covers that case. The app itself is unchanged from 1.4.2.

## 1.4.2 (2026-10-06): Windows window from Program Files

- **Windows**: Ember opens its own window again when installed in a folder
  users can't write to, such as `C:\Program Files`. There, the copy unzipped
  from a download kept Windows' "from the internet" mark, and .NET refused
  pythonnet's `Python.Runtime.dll` ("Failed to resolve
  Python.Runtime.Loader.Initialize"), so Ember fell back to the browser. 1.4.1
  removed the mark at launch, which needs write access. Now an `Ember.exe.config`
  next to the exe tells .NET to load the bundle's DLLs anyway, and the release
  smoke test opens the window with the mark still in place.

## 1.4.1 (2026-10-05): the tour on Home

- **Tour on Home**: a "Tour of the screen" card walks the eight steps over the
  1.4 layout picture (docs/assets/layout.svg, now served at /assets/ and bundled
  in the installers), outlining each part in turn. It sits above Recent chats
  until the tour has been taken once, then below. "Show me on the real screen"
  runs the spotlight tour, which gains a first step for the top bar and wording
  for the inspector tabs.

## 1.4.0 (2026-10-05): the redesign

A calmer screen, built from three directions: a Home page, a Workspace, and
the old grid kept as an option.

### Layouts
- **Home** is the first screen unless a conversation is live: continue where you
  left off (with Claude's last words and the plan's progress), start a new chat in
  a folder, recent chats across projects, the setup checklist until it is done,
  usage in a sentence, and the latest outputs.
- **Workspace** is the default once a chat is open: the conversation in the
  centre, the terminal docked below (Hide folds it), and one inspector on the right
  with tabs for Plan, Usage, Output, Files and Config. Ctrl+0 hides and shows it.
- **All panes** keeps the resizable grid, with 1px separators and quiet labels.
- A top bar on every screen: Home, where you are, the ⌘K palette as a search
  field, a 5-hour usage meter, the Layout menu and Resume.

### Conversations
- A quiet session header: project above the title, Export and Context as text
  buttons, Resume in terminal as the one primary action, one line of numbers.
- Everything / Prompts and answers, plus a View menu for thinking, tool calls,
  system messages and agents (remembered). Jump-to chips for errors, agents and
  skills; tool counts moved to the Context panel.
- Each turn folds into one line that says what Claude did ("Read server.py, edited
  2 files, ran 3 commands · 12 steps · 3m 12s") and opens into aligned step rows.
- The sidebar shows turn counts instead of file sizes, a live dot, and a New chat
  button; Add-ons, Theme, Alerts and Quit moved to a bar at its foot.

### Everything else
- The palette opens on suggestions (Resume, New chat, next error, Home) and your
  recent chats.
- The end-of-session card has one main action, Add to session log.
- Words instead of emoji icons; Ember Dark, Ember Light, GitHub Dark and GitHub
  Light lead the theme menu. No hard-coded colours outside the theme tables (tested).
- Server: `GET /api/home`, and a per-session turn count.
