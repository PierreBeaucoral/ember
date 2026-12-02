# ![Ember](docs/assets/ember-banner.svg)

<p align="center">
  <a href="https://github.com/PierreBeaucoral/ember/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/PierreBeaucoral/ember?color=c2410c"></a>
  <a href="https://github.com/PierreBeaucoral/ember/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/PierreBeaucoral/ember/ci.yml?branch=main&label=tests"></a>
  <img alt="macOS, Windows, Linux" src="https://img.shields.io/badge/macOS%20%C2%B7%20Windows%20%C2%B7%20Linux-desktop-informational">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

**One window for your coding agents.** Ember gives tasks to **Claude Code, Codex and OpenCode**, lets you
follow every tool call as it happens, and puts the review in the same place: diffs, figures, PDFs.
It runs on your computer, with the agents and accounts you already use.

<p align="center">
  <img src="docs/assets/readme/demo.gif" width="900"
       alt="A question sent to Claude Code and Codex at once; each reads the project, then answers in the same task">
</p>

<p align="center">
  <b><a href="https://github.com/PierreBeaucoral/ember/releases/latest">Download Ember</a></b>
  · <a href="#from-source">Run from source</a> · <a href="CHANGELOG.md">What's new</a>
</p>

## Why Ember

- **Several agents, one conversation.** Write `@claude @codex` and both answer the same question, each
  seeing what the other said. A **Council** asks two to four of them for independent answers; a
  **Review loop** sends one agent's work to another.
- **You see the work, not only the answer.** Each run shows its tool calls live, the commands it ran,
  the files it changed, its tokens and context when the agent reports them, and the exact prompt Ember sent.
- **Your review stays in charge.** Comment on a diff line, pin a note on a figure or a PDF page, and
  send it back as the next instruction. Agents edit files only when you allow it, and every change
  waits in **Changes** for your review.

<table>
  <tr>
    <td width="50%"><img src="docs/assets/readme/hero.png" alt="A task where Claude Code and Codex both answered, with the plan on the left and the roles on the right"></td>
    <td width="50%"><img src="docs/assets/readme/review.png" alt="A figure in review with a note pinned on the point at t = -2"></td>
  </tr>
  <tr>
    <td><b>Tasks.</b> Both agents answer in one thread. The plan file ticks along on the left; roles
        (lead, reviewer, implementers) and their state sit on the right.</td>
    <td><b>Review outputs.</b> Pin a note where the figure is wrong. It goes back to the agent as the
        next message, and Ember shows when the figure is redrawn.</td>
  </tr>
  <tr>
    <td><img src="docs/assets/readme/runs.png" alt="The Runs screen: a timeline of both agents' runs and the prompt Ember sent"></td>
    <td><img src="docs/assets/readme/limit.png" alt="A Codex run waiting for its 5-hour limit, with Continue now, Hand over and Cancel"></td>
  </tr>
  <tr>
    <td><b>Runs.</b> A timeline of who worked when, each step's output, and the exact prompt, so a
        surprising answer can be traced.</td>
    <td><b>Limits are waited out.</b> A run stopped by a usage limit waits for the reset and continues
        the same session, or you hand it to another agent.</td>
  </tr>
</table>

<sub>Screenshots from a made-up project with stand-in agents (`tools/readme_shots.py`); the interface is Ember 2.5's.</sub>

## Install and run

### Download the app

Pick the installer for your machine from the [latest release](https://github.com/PierreBeaucoral/ember/releases/latest).

| Platform | Download |
| --- | --- |
| macOS | `Ember-macos-arm64.dmg` for Apple silicon or `Ember-macos-x86_64.dmg` for Intel. Open the image and drag Ember into Applications. |
| Windows | `Ember-Setup-x64.exe` adds Ember to the Start menu. For a portable copy, unzip `Ember-windows-x64.zip` and open `Ember.exe`. |
| Linux | Make `Ember-linux-x86_64.AppImage` executable and open it. A `.tar.gz` build is also available. |

The macOS and Windows downloads are unsigned, so you may see a system warning
on first launch. The desktop builds and their smoke tests run in GitHub Actions.
[Release workflow](.github/workflows/release.yml)

### From source

Requires Python 3.9 or later. The source server uses the Python standard library.

```sh
git clone https://github.com/PierreBeaucoral/ember.git
cd ember
python3 server.py
```

In a second terminal, run `python3 server.py --launch-url` and open the one-time
login link it prints. On Windows, use `python` in both commands.

### Connect your agents

Install and sign in to the agents you want to use, then check
**Setup → Agents and models**. Codex uses its own app server. Through OpenCode
you can use GLM, Gemini, and models served locally by Ollama or LM Studio.
Pi is available in the terminal.

If you use Ember without Claude Code, it still looks for the Claude history
folder at startup. Create it if it's missing. An empty folder works.

```sh
mkdir -p "$HOME/.claude/projects"
```

On Windows PowerShell, use
`New-Item -ItemType Directory -Force -Path "$HOME\.claude\projects"`.
Existing installations of Claude DevTools can keep their settings and history.

## Usage

1. On the **Desk**, choose **New task** and open your project folder.
2. Use **To** to pick an agent and model. Turn on **Can edit files** when you
   want the agent to make changes.
3. Send your brief. Follow the answer in **Conversation** and open **Runs** to
   see the prompt, tool calls, files, and checks.
4. Open **Changes** to review the code or output. Leave a line comment, pin a
   note on a figure or PDF, or ask for another pass.

A task can continue the same session after an Ember restart. While Claude Code
or Codex is answering, **Ctrl+Enter** sends a follow-up into the active turn.
On macOS, **Ctrl+X**, then **Ctrl+S** also works. A regular send waits for the
next turn.

![Ember with project history, the current conversation, and a context panel](docs/assets/layout.svg)

## Features

- **Ask a second agent.** Address it with `@claude`, `@codex`, or `@opencode`.
  Use **Hand over** to send an editable brief with the plan, changed files, and
  review notes.
- **Get independent answers.** A **Council** gives the same question to two to
  four read-only agents. Each sees the earlier discussion and project map. A
  chair compares their answers afterward.
- **Compare implementations.** Choose **In parallel (Git)** to give each
  agent its own worktree and pick a change to apply. A **Review loop** sends
  the exact revision to another agent for review.
- **Review the output.** Comment on code, pin feedback on figures or PDFs,
  compare versions, and open a PDF full screen.
- **Find sessions and files.** **History** groups local sessions by project.
  **Ledger** shows available usage and limits, with estimates labelled.
  **Files** gives you the project browser, while **Map** shows relationships
  between files and tests. The Plan pane keeps a Markdown checklist in sync.

### Optional add-ons

Open **Setup → Add-ons** for Graphify project queries, MarkItDown document
previews, or LibreOffice slide previews in Output Review. Ember shows the
install commands before running them.

## Security

Ember listens on localhost by default and stores task history locally. If you
choose a hosted model, the agent sends your prompt and its context to the
provider using the credentials you set up for that agent. You can turn off
Ember's daily update check in the command palette.

The local server can launch shells. Keep it on loopback. Agents can change
files when granted edit access, and approvals appear in the task.

## Development

```sh
python3 -m pip install pytest
python3 -m pytest -q --ignore-glob='tests/test_browser*.py' tests/
node tests/test_frontend.js
```

For the browser suite, install the test dependencies and the Playwright
browsers. [Test dependencies](tests/requirements-browser.txt)

```sh
python3 -m pip install -r tests/requirements-browser.txt
python3 -m playwright install chromium webkit
EMBER_BROWSERS=chromium,webkit python3 -m pytest -q tests/test_browser*.py
```

Bug reports and pull requests are welcome. [GitHub issues](https://github.com/PierreBeaucoral/ember/issues)

## License

MIT. [License](LICENSE) · [Bundled libraries](vendor/VERSIONS.md)

Ember started as `claude-devtools-lite` and drew on
[claude-devtools](https://github.com/matt1398/claude-devtools) and
[Claude Code Usage Monitor](https://github.com/Maciek-roboblog/Claude-Code-Usage-Monitor).
If Ember saves you time, you can [buy me a coffee](https://www.paypal.me/pb63000).
