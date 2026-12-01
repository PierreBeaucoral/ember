# ![Ember](docs/assets/ember-banner.svg)

Ember is a desktop workspace for **Claude Code, Codex, and OpenCode**. Pick a
project folder, give an agent a task, and review what comes back in the same
window. You can open a terminal, inspect a diff, or pin a comment on a PDF
without leaving the task.

**[Download Ember](https://github.com/PierreBeaucoral/ember/releases/latest)** for macOS,
Windows, or Linux, or [run it from source](#from-source).
[What's new in 2.0](CHANGELOG.md)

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

If you use Ember without Claude Code, version 2.0 still looks for the Claude
history folder at startup. Create it if it's missing. An empty folder works.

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
