#!/usr/bin/env python3
"""
Ember — local, read-only inspector for Claude Code sessions.

Reads ~/.claude/projects/<slug>/*.jsonl transcripts (plus subagent transcripts
and project memory) and serves a single-page dashboard on localhost.

Zero dependencies: Python 3.9+ standard library only.
Reads ~/.claude; writes only its own state, a plan checkbox you click, ~/.claude/improve-reports/,
and on a click: a session_logs/ entry, an export in ~/Downloads, figure comments (.review/),
cleanupPeriodDays in settings.json (Keep your chats), a new ~/.claude-<name> profile folder.

Usage:
    python3 server.py [--port 3456] [--root ~/.claude]
"""
import argparse
import atexit
import base64
import bisect
import hashlib
import collections
import difflib
import json
import logging
import logging.handlers
import os
import traceback
import re
import secrets
import select
import shlex
import shutil
import signal
import socketserver
import sqlite3
import stat
import subprocess
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath, PureWindowsPath

# POSIX pseudo-terminals power the embedded terminal. macOS/Linux have them;
# Windows does not (ConPTY needs a third-party package), so there the
# dashboard runs fully except for the terminal pane, which reports why.
try:
    import fcntl
    import pty
    import termios
    HAS_PTY = True
except ImportError:                                   # Windows
    fcntl = pty = termios = None
    HAS_PTY = False

# Windows: ConPTY gives the same capability through kernel32 (ctypes only)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import winconpty  # noqa: E402
import codex_client  # noqa: E402
import opencode_client  # noqa: E402

HAS_TERMINAL = HAS_PTY or winconpty.unsupported_reason() is None


VERSION = "2.5.0"      # single source: build-app.sh and the HTTP header read it
HERE = Path(__file__).resolve().parent
# Inside Ember.app (Contents/Resources) or a PyInstaller build, the code folder
# is replaced wholesale on every update: nothing may be written there.
BUNDLED = (bool(getattr(sys, "frozen", False))
           or ".app/Contents/Resources" in HERE.as_posix())
# CLAUDE_CONFIG_DIR is where Claude Code itself keeps everything when set, so
# it is also what Ember shows (CLAUDE_ROOT, Ember's own override, wins)
CLAUDE_ROOT = Path(os.environ.get("CLAUDE_ROOT") or os.environ.get("CLAUDE_CONFIG_DIR")
                   or str(Path.home() / ".claude")).expanduser()

# --- private data dir ------------------------------------------------------
# Token and state live OUTSIDE the source folder: the source folder is a git
# repo, and one `git add -f` would publish the token permanently.
if sys.platform == "darwin":
    APP_DIR = Path.home() / "Library" / "Application Support" / "claude-devtools"
elif os.name == "nt":
    APP_DIR = Path(os.environ.get("APPDATA",
                                  Path.home() / "AppData" / "Roaming")) / "claude-devtools"
else:
    APP_DIR = Path(os.environ.get("XDG_CONFIG_HOME",
                                  Path.home() / ".config")) / "claude-devtools"
APP_DIR.mkdir(parents=True, exist_ok=True)

# Log: stderr (the launchers' redirect) + a small rotating file in APP_DIR, so
# the macOS app — whose stderr goes nowhere — still leaves a trace. Only
# non-2xx and slow requests are logged: polls would add ~46k lines a day.
LOG = logging.getLogger("devtools")
LOG.setLevel(logging.INFO)
LOG.propagate = False
STARTED = time.time()
RECENT_ERRORS = collections.deque(maxlen=20)      # for /api/health
SLOW_REQUEST_S = 0.5


def setup_logging():
    fmt = logging.Formatter("%(asctime)s [devtools] %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers = [logging.StreamHandler(sys.stderr)]
    try:
        handlers.append(logging.handlers.RotatingFileHandler(
            APP_DIR / "server.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8"))
        os.chmod(APP_DIR / "server.log", 0o600)
    except OSError:
        pass
    for h in handlers:
        h.setFormatter(fmt)
        LOG.addHandler(h)
try:
    os.chmod(APP_DIR, 0o700)
except OSError:
    pass

# --- auth token: protects every /api endpoint from other local users -------
# Persisted (0600) so bookmarks keep working across restarts. The app exchanges
# it for a same-site cookie at /launch; the UI also sends X-Devtools-Token.
TOKEN_FILE = APP_DIR / "token"
LEGACY_TOKEN_FILE = HERE / ".token"


def load_token():
    for f in (TOKEN_FILE, LEGACY_TOKEN_FILE):
        try:
            tok = f.read_text().strip()
        except OSError:
            continue
        if re.fullmatch(r"[a-f0-9]{32,64}", tok):
            if f is LEGACY_TOKEN_FILE:      # migrate out of the repo
                TOKEN_FILE.write_text(tok)
                os.chmod(TOKEN_FILE, 0o600)
                try:
                    LEGACY_TOKEN_FILE.unlink()
                except OSError:
                    pass
            return tok
    tok = secrets.token_hex(24)
    TOKEN_FILE.write_text(tok)
    os.chmod(TOKEN_FILE, 0o600)
    return tok


SERVER_TOKEN = None   # set in main()

# One-time launch codes: launchers trade the token (sent in a header) for a
# 60 s single-use code, so the long-lived token never lands in a browser's
# argv, shell history or URL bar.
_launch_codes = {}
_launch_lock = threading.Lock()


def launch_code_new():
    code = secrets.token_hex(16)
    with _launch_lock:
        now = time.time()
        for c in [c for c, exp in _launch_codes.items() if exp < now]:
            del _launch_codes[c]
        _launch_codes[code] = now + 60
    return code


def launch_code_take(code):
    with _launch_lock:
        exp = _launch_codes.pop(code, 0)
    return exp >= time.time()


def hello_mac(token, nonce):
    """Proof that this server holds `token`, without revealing it: a launcher
    checks it before sending the token to whatever answers on the port."""
    import hmac
    return hmac.new(token.encode(), b"cdl-hello:" + nonce.encode(), "sha256").hexdigest()
# DNS-rebinding guard: loopback by default; main() adds an explicit --host
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}

# --- small persistent state (usage baseline cache, layout) -----------------
STATE_FILE = APP_DIR / "state.json"
_LEGACY_STATE = HERE / ".state.json"
if not STATE_FILE.exists() and _LEGACY_STATE.exists():
    try:
        STATE_FILE.write_text(_LEGACY_STATE.read_text())
        _LEGACY_STATE.unlink()
    except OSError:
        pass
_state_lock = threading.Lock()


def state_read():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def state_write(patch):
    with _state_lock:
        st = state_read()
        st.update(patch)
        # atomic: a crash mid-write must not leave a truncated file (which
        # state_read would silently read back as {})
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        os.replace(tmp, STATE_FILE)


# --- update notice -----------------------------------------------------------
# At most once a day, ask GitHub for the latest release; the UI shows a notice
# with a download link. Nothing is installed automatically. The only request
# Ember makes on its own to the internet; off with the palette or CDL_UPDATES=0.
# the web redirect, not the REST API: the API allows 60 unauthenticated calls
# an hour per IP, which a shared (university, office) address can use up
UPDATE_URL = "https://github.com/PierreBeaucoral/ember/releases/latest"
UPDATE_EVERY_S = 86400
_update = {"at": 0.0, "info": None}


def open_in():
    """Where the desktop apps open the dashboard: their own window (default)
    or the default browser. Read at launch by native/main.swift and
    native/window.py; the browser launchers ignore it."""
    return "browser" if state_read().get("open_in") == "browser" else "window"


def updates_enabled():
    if os.environ.get("CDL_UPDATES", "1") == "0":
        return False
    return bool(state_read().get("updates", True))


def version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3])


def latest_release_url():
    """…/releases/latest redirects to …/releases/tag/vX.Y.Z."""
    import urllib.request
    req = urllib.request.Request(UPDATE_URL, method="HEAD",
                                 headers={"User-Agent": "ember/" + VERSION})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.geturl()


def update_info(force=False, fetch=latest_release_url):
    """{current, enabled, latest, url, newer}; latest/url stay None until a
    check succeeded."""
    out = {"current": VERSION, "enabled": updates_enabled(),
           "latest": None, "url": None, "newer": False}
    if not out["enabled"]:
        return out
    now = time.time()
    if force or now - _update["at"] > UPDATE_EVERY_S:
        _update["at"] = now     # also on failure: offline means retry tomorrow
        try:
            url = str(fetch())
            m = re.fullmatch(r"https://github\.com/PierreBeaucoral/ember/releases/tag/"
                             r"v?(\d+(?:\.\d+){0,2})", url)
            if m:
                _update["info"] = {"latest": m.group(1), "url": url}
        except (OSError, ValueError) as e:
            LOG.info("update check failed: %s", e)
    if _update["info"]:
        out.update(_update["info"])
        out["newer"] = version_tuple(out["latest"]) > version_tuple(VERSION)
    return out


MAX_RESULT_CHARS = 20_000     # per tool-result payload sent to the UI
MAX_TEXT_CHARS = 120_000      # per text/thinking block sent to the UI
SEARCH_MAX_RESULTS = 300
LIST_HEAD_BYTES = 512 * 1024  # how much of a big file to scan for list metadata
LIST_TAIL_BYTES = 256 * 1024
LIVE_WINDOW = 600             # seconds; a session written this recently is "live" (as in index.html)

_meta_cache = {}              # path -> (mtime, size, meta dict)
_cache_lock = threading.Lock()


# ---------------------------------------------------------------- helpers

def projects_dir(root):
    return Path(root) / "projects"


def safe_project_path(root, slug):
    """Resolve a project slug to its directory, refusing path traversal."""
    if "/" in slug or "\\" in slug or slug.startswith("."):
        raise ValueError("bad project slug")
    p = projects_dir(root) / slug
    if not p.is_dir():
        raise FileNotFoundError(slug)
    return p


def iter_jsonl(path, max_bytes=None):
    """Yield parsed objects from a JSONL file, skipping malformed lines."""
    read = 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            read += len(line)
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue
            if max_bytes is not None and read > max_bytes:
                return


def tail_lines(path, n_bytes):
    """Return the last complete lines within n_bytes of the end of a file."""
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > n_bytes:
            f.seek(size - n_bytes)
            f.readline()  # drop the partial first line
        return [ln.decode("utf-8", "replace") for ln in f.read().splitlines()]


def truncate(s, limit):
    if s is None:
        return None
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n… [truncated, {len(s):,} chars total]"


def block_text(content):
    """Flatten a message content (str or list of blocks) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    parts.append(b.get("text", ""))
                elif b.get("type") == "tool_result":
                    parts.append(block_text(b.get("content")))
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(p for p in parts if p)
    return ""


# ---------------------------------------------------------------- session listing

def session_meta(path):
    """Cheap metadata for the session list: title, times, model, counts."""
    st = path.stat()
    key = str(path)
    with _cache_lock:
        hit = _meta_cache.get(key)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2]

    meta = {
        "id": path.stem,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "title": None,
        "first_ts": None,
        "last_ts": None,
        "model": None,
        "version": None,
        "cwd": None,
        "gitBranch": None,
        "user_msgs": 0,
        "prompts": 0,               # real user turns: not tool results or injected reminders
        "assistant_msgs": 0,
        "has_subagents": (path.parent / path.stem / "subagents").is_dir(),
        "api_error": None,
        "headless": False,          # started by `claude -p` (a script or Ember's own runs), not typed
    }

    small = st.st_size <= LIST_HEAD_BYTES + LIST_TAIL_BYTES

    def absorb(o):
        t = o.get("type")
        ts = o.get("timestamp")
        if ts:
            if meta["first_ts"] is None or ts < meta["first_ts"]:
                meta["first_ts"] = ts
            if meta["last_ts"] is None or ts > meta["last_ts"]:
                meta["last_ts"] = ts
        if t == "custom-title" and o.get("customTitle"):
            meta["title"] = o["customTitle"]
        elif t == "summary" and o.get("summary") and not meta["title"]:
            meta["title"] = o["summary"]
        elif t == "user" and not o.get("isSidechain"):
            meta["user_msgs"] += 1
            if meta["user_msgs"] == 1:          # how the session began; a later --resume does not change it
                meta["headless"] = o.get("entrypoint") == "sdk-cli"
            meta["cwd"] = meta["cwd"] or o.get("cwd")
            meta["version"] = meta["version"] or o.get("version")
            meta["gitBranch"] = meta["gitBranch"] or o.get("gitBranch")
            c = o.get("message", {}).get("content")
            texts = [c] if isinstance(c, str) else [   # a tool_result-only record has none
                b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text"]
            if not o.get("isMeta") and not o.get("isCompactSummary") and any(
                    not t.lstrip().startswith(("<system-reminder>", "<local-command-")) for t in texts):
                meta["prompts"] += 1
            if meta["title"] is None and not o.get("isMeta"):
                txt = block_text(o.get("message", {}).get("content"))
                if txt and not txt.startswith(UNTITLED_PREFIXES):
                    meta["title"] = txt.strip()[:120]
        elif t == "assistant" and not o.get("isSidechain"):
            meta["assistant_msgs"] += 1
            m = o.get("message", {})
            # ended on an API error (rate limit, auth, overload)? a later real
            # reply clears it. Records arrive in file order, head then tail.
            meta["api_error"] = (o.get("error") or "error") if o.get("isApiErrorMessage") else None
            if m.get("model") != "<synthetic>":
                meta["model"] = m.get("model") or meta["model"]

    if small:
        for o in iter_jsonl(path):
            absorb(o)
    else:
        for o in iter_jsonl(path, max_bytes=LIST_HEAD_BYTES):
            absorb(o)
        for ln in tail_lines(path, LIST_TAIL_BYTES):
            try:
                absorb(json.loads(ln))
            except json.JSONDecodeError:
                continue
        # counts are partial for big files; mark that
        meta["counts_partial"] = True

    if not meta["title"]:
        meta["title"] = "(untitled session)"
    with _cache_lock:
        _meta_cache[key] = (st.st_mtime, st.st_size, meta)
    return meta


def list_projects(root):
    out = []
    pdir = projects_dir(root)
    if not pdir.is_dir():
        return out
    for d in sorted(pdir.iterdir()):
        if not d.is_dir():
            continue
        sessions = list(d.glob("*.jsonl"))
        if not sessions and not (d / "memory").is_dir():
            continue
        newest = max((s.stat().st_mtime for s in sessions), default=d.stat().st_mtime)
        # authoritative cwd from the newest session, not the lossy slug
        cwd = newest_cwd(sessions, 3)
        graph = None
        if cwd:
            g = Path(cwd) / "graphify-out" / "graph.html"
            try:
                if g.is_file():
                    graph = str(g)
            except OSError:
                pass
        out.append({
            "slug": d.name,
            "path": cwd or d.name.replace("-", "/"),
            "sessions": len(sessions),
            "mtime": newest,
            "has_memory": (d / "memory" / "MEMORY.md").is_file(),
            "graph": graph,
        })
    out.sort(key=lambda p: p["mtime"], reverse=True)
    return out


def newest_cwd(sessions, n):
    """First cwd recorded in the n newest of these session files."""
    for s in sorted(sessions, key=lambda p: p.stat().st_mtime, reverse=True)[:n]:
        for o in iter_jsonl(s, max_bytes=64 * 1024):
            if o.get("cwd"):
                return o["cwd"]
    return None


def project_cwd(root, slug):
    """Real working directory of a project, read from its newest session."""
    return newest_cwd(safe_project_path(root, slug).glob("*.jsonl"), 5)


def last_assistant_text(path):
    """The last main-thread assistant reply that has text, collapsed and cut to 200 chars."""
    for ln in reversed(tail_lines(path, LIST_TAIL_BYTES)):
        try:
            o = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if o.get("type") != "assistant" or o.get("isSidechain") or o.get("isApiErrorMessage"):
            continue
        txt = " ".join(block_text(o.get("message", {}).get("content")).split())
        if txt:                     # tool_use/thinking-only replies flatten to ""
            return txt[:200]
    return ""


def home_summary(root, viz_dir=None):
    """The Home screen: newest sessions across all projects, the one to
    continue (with its last reply and plan progress), and the newest previews.
    Headless runs (`claude -p`: digests, retrospectives) are listed apart and
    never become the one to continue."""
    now = time.time()
    files = []
    if projects_dir(root).is_dir():
        for f in projects_dir(root).glob("*/*.jsonl"):
            try:
                files.append((f.stat().st_mtime, f))
            except OSError:
                continue            # removed mid-scan
    files.sort(key=lambda x: x[0], reverse=True)
    recent, automated, first = [], [], None
    for n, (_, f) in enumerate(files):
        # ponytail: headless runs are looked for among the newest 60 files only,
        # so an install without any never reads every transcript's metadata
        if len(recent) == 5 and (len(automated) == 5 or n >= 60):
            break
        try:
            m = dict(session_meta(f))   # a copy: session_meta's dict is cached
        except OSError:
            continue
        d = f.parent
        # same path /api/projects shows; the slug is lossy, so it is the last resort
        cwd = m["cwd"] or newest_cwd(d.glob("*.jsonl"), 3)
        m.update(slug=d.name, path=cwd or d.name.replace("-", "/"),
                 live=m["mtime"] > now - LIVE_WINDOW)
        group = automated if m["headless"] else recent
        if len(group) < 5:
            group.append(m)
            if not m["headless"]:
                first = first or (f, cwd)
    cont = None
    if recent:
        (f, cwd), plan = first, None
        if cwd:
            try:
                pr = plan_read(cwd)
                if pr["total"]:
                    plan = {"done": pr["done"], "total": pr["total"], "file": pr["file"]}
            except (ValueError, OSError):
                pass                # cwd outside $HOME or unreadable: no plan
        cont = {k: recent[0][k] for k in ("slug", "path", "id", "title", "mtime", "live",
                                          "user_msgs", "model", "api_error")}
        cont.update(last_assistant=last_assistant_text(f), plan=plan)
    try:
        viz, vdir = viz_list(viz_dir)   # the folder the Output tab watches
    except (ValueError, OSError):
        viz, vdir = viz_list()
    return {"now": now, "continue": cont, "recent": recent, "automated": automated,
            "viz": viz[:2], "viz_dir": str(vdir)}


# ---------------------------------------------------------------- session parsing

def summarize_tool_result(name, tur, block_content):
    """Produce a compact, human-useful string for a tool result."""
    if isinstance(tur, dict):
        if "stdout" in tur or "stderr" in tur:  # Bash
            parts = []
            if tur.get("stdout"):
                parts.append(tur["stdout"])
            if tur.get("stderr"):
                parts.append("[stderr]\n" + tur["stderr"])
            return "\n".join(parts) or "(no output)"
        if tur.get("type") == "text" and isinstance(tur.get("file"), dict):  # Read
            return tur["file"].get("content", "")
        if "oldString" in tur or "structuredPatch" in tur:  # Edit / Write
            return None  # rendered as a diff from the input side
        if "plan" in tur:
            return tur.get("plan")
        if "results" in tur:  # WebSearch etc.
            try:
                return json.dumps(tur["results"], indent=2, ensure_ascii=False)
            except (TypeError, ValueError):
                pass
        if "result" in tur and isinstance(tur["result"], str):  # WebFetch
            return tur["result"]
    txt = block_text(block_content)
    if txt:
        return txt
    if tur is not None:
        try:
            return json.dumps(tur, indent=2, ensure_ascii=False)[:MAX_RESULT_CHARS]
        except (TypeError, ValueError):
            return str(tur)
    return None


COMMAND_PREFIXES = ("<local-command", "<command-name", "<command-message")
# a title never comes from command output or a built-in (/clear, /model);
# a skill command (<command-message>…) does: "/improve config audit"
UNTITLED_PREFIXES = ("<local-command", "<command-name")
CMD_RE = {k: re.compile(rf"<{k}>(.*?)</{k}>", re.S)
          for k in ("command-name", "command-args", "local-command-stdout", "local-command-stderr")}
AGENT_FROM_RE = re.compile(r'<agent-message from="([^"]+)"')
TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
TASK_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.S)


def est_tok(n_chars):
    """~4 characters per token: an estimate, always shown with a `~`."""
    return max(1, n_chars // 4) if n_chars else 0


def parse_command(txt):
    """<command-name>/x</command-name><command-args>…</command-args> → fields;
    local-command output keeps its text. Values are the tag contents."""
    out = {}
    for tag, key in (("command-name", "cmd"), ("command-args", "args"),
                     ("local-command-stdout", "out"), ("local-command-stderr", "out")):
        m = CMD_RE[tag].search(txt)
        if m and m.group(1).strip():
            out[key] = m.group(1).strip()
    return out


def first_heading_text(txt):
    for line in txt.splitlines()[:40]:
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()[:80]
    return None


def meta_entry(txt, o, prev):
    """A message Claude Code injected as 'user' (isMeta): a skill's body, a
    subagent's report, a compaction summary, an image note. Never a prompt."""
    origin = o.get("origin") if isinstance(o.get("origin"), dict) else {}
    if o.get("isCompactSummary"):
        sub, title = "summary", "Compaction summary"
    elif origin.get("kind") == "peer" or txt.startswith("Another Claude session"):
        m = AGENT_FROM_RE.search(txt[:400])
        sub, title = "agent", "Report from " + (origin.get("name") or (m and m.group(1)) or "agent")
    elif txt.startswith("Base directory for this skill:"):
        path = txt.split("\n", 1)[0].split(":", 1)[1].strip().rstrip("/\\")
        sub, title = "skill", "Skill " + re.split(r"[\\/]", path)[-1]
    elif prev and prev.get("kind") == "command" and prev.get("cmd"):
        sub, title = "skill", "Skill " + prev["cmd"]
    elif txt.startswith("[Image"):
        sub, title = "note", txt.split("\n", 1)[0][:100]
    else:
        sub, title = "note", first_heading_text(txt) or txt.strip().split("\n", 1)[0][:100]
    return {"kind": "meta", "sub": sub, "title": title}


def context_item(a, n_entries):
    """What an `attachment` record put into the context window, as one or more
    {entry, cat, label, tok}. Unknown types give nothing: the schema is
    Claude Code's, undocumented, and changes between versions."""
    t = a.get("type")
    size = lambda v: len(v) if isinstance(v, str) else len(json.dumps(v, ensure_ascii=False))
    item = lambda cat, label, chars, **kw: dict(entry=n_entries, cat=cat, label=label,
                                                tok=est_tok(chars), **kw)
    if t == "instructions":
        return [item("claude-md", f.get("path") or "?", size(f.get("content") or ""),
                     scope=f.get("type") or "")
                for f in a.get("files") or [] if isinstance(f, dict)]
    if t == "prompt_snapshot" and a.get("systemPrompt"):
        return [item("system", "System prompt", size(a["systemPrompt"]))]
    if t == "skill_listing":
        return [item("skills", f"Skill list ({a.get('skillCount') or len(a.get('names') or [])})",
                     size(a.get("content") or ""))]
    if t == "agent_listing_delta":
        return [item("agents", "Agent list", size(a.get("addedLines") or ""))]
    if t == "mcp_instructions_delta":
        names = ", ".join(a.get("addedNames") or [])[:80]
        return [item("mcp", "MCP instructions" + (f": {names}" if names else ""),
                     size(a.get("addedBlocks") or ""))]
    if t == "deferred_tools_delta":
        return [item("mcp", "Deferred tool list", size(a.get("addedLines") or ""))]
    if t == "hook_additional_context":
        return [item("hooks", a.get("hookName") or "hook", size(a.get("content") or ""))]
    if t == "file":
        c = a.get("content")
        body = (c.get("file") or {}).get("content") if isinstance(c, dict) else c
        return [item("mentions", a.get("displayPath") or a.get("filename") or "file",
                     size(body or ""))]
    if t == "edited_text_file":
        return [item("mentions", (a.get("filename") or "file") + " (changed)",
                     size(a.get("snippet") or ""))]
    return []


AGENT_STATS = {}            # path -> ((mtime_ns, size), stats)
AGENT_STATS_MAX = 400


def agent_stats(f):
    """Cheap one-pass summary of a subagent transcript, cached per file, so a
    Task row shows the agent's cost before anyone expands it."""
    st = f.stat()
    key = (st.st_mtime_ns, st.st_size)
    hit = AGENT_STATS.get(f)
    if hit and hit[0] == key:
        return hit[1]
    seen, out, peak, tools, first, last, model = set(), 0, 0, 0, None, None, None
    for o in iter_jsonl(f):
        ts = o.get("timestamp")
        if ts:
            first = first or ts
            last = ts
        if o.get("type") != "assistant":
            continue
        msg = o.get("message") or {}
        if msg.get("model") and msg["model"] != "<synthetic>":
            model = msg["model"]
        tools += sum(1 for b in msg.get("content") or []
                     if isinstance(b, dict) and b.get("type") == "tool_use")
        rid, u = o.get("requestId"), msg.get("usage")
        if rid and u and rid not in seen:
            seen.add(rid)
            out += u.get("output_tokens", 0)
            peak = max(peak, u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                       + u.get("cache_creation_input_tokens", 0))
    a, b = _ts_epoch(first), _ts_epoch(last)
    stats = {"model": model, "tools": tools, "output": out, "peak": peak,
             "duration": round(b - a, 1) if a and b else None, "mtime": st.st_mtime}
    try:
        meta = json.loads(f.with_name(f.stem + ".meta.json").read_text(encoding="utf-8"))
        stats["type"] = meta.get("agentType")
    except (OSError, ValueError, AttributeError):
        pass
    if len(AGENT_STATS) >= AGENT_STATS_MAX:
        AGENT_STATS.clear()
    AGENT_STATS[f] = (key, stats)
    return stats


class SessionParse:
    """parse_session's state, fed one record at a time, so a live transcript
    is parsed from where the last poll stopped (see live_state). Entries are
    append-only; the one later change is a tool row getting its result, and
    `updated` lists the indices of those rows for the live patch."""

    def __init__(self, include_sidechain=False, window=None):
        self.include_sidechain = include_sidechain
        self.window = window         # (model, context window size) from the statusline, or None
        self.entries = []            # ordered timeline
        self.tool_index = {}         # tool_use_id -> entry index
        self.tool_ep = {}            # tool_use_id -> epoch of the call (for durations)
        self.seen_requests = set()   # requestIds counted (dedupe multi-block responses)
        self.context_series = []     # one point per API request
        self.context = []            # attachment-injected context, see parse_session
        self.title = self.model = self.cache_ttl = None
        self.sidechain_count = 0
        self.sums = {"output_tokens": 0, "input_tokens": 0, "cache_read": 0, "cache_creation": 0}
        self.peak = 0                # peak context
        self.tool_counts = {}        # tool call histogram
        self.updated = []            # indices of earlier entries a record changed

    def feed(self, o):
        entries, tool_index, tool_ep = self.entries, self.tool_index, self.tool_ep
        context_series = self.context_series
        t = o.get("type")
        ts = o.get("timestamp")

        if t == "custom-title" and o.get("customTitle"):
            self.title = o["customTitle"]
            return
        if t == "summary" and o.get("summary"):
            self.title = self.title or o["summary"]
            return
        if o.get("isSidechain") and not self.include_sidechain:
            self.sidechain_count += 1
            return
        if t == "attachment":
            a = o.get("attachment") if isinstance(o.get("attachment"), dict) else {}
            at = a.get("type")
            if at in ("hook_non_blocking_error", "hook_cancelled"):
                err = (a.get("stderr") or "").strip() or (
                    "timed out" if a.get("timedOut") else "cancelled")
                entries.append({"kind": "hook", "ts": ts, "name": a.get("hookName") or "hook",
                                "exit": a.get("exitCode"), "text": truncate(err, 4000),
                                "command": a.get("command")})
            elif at == "queued_command":
                origin = a.get("origin") if isinstance(a.get("origin"), dict) else {}
                txt = a.get("prompt") if isinstance(a.get("prompt"), str) else block_text(a.get("prompt"))
                if not txt:
                    return
                if origin.get("kind") == "task-notification" or txt.startswith("<task-notification>"):
                    m = TASK_SUMMARY_RE.search(txt)
                    entries.append({"kind": "meta", "sub": "agent", "ts": ts,
                                    "title": (m.group(1).strip() if m else "Agent notification")[:120],
                                    "text": truncate(txt, MAX_TEXT_CHARS), "tok": est_tok(len(txt))})
                elif origin.get("kind") in (None, "human"):
                    # typed while Claude was working: a prompt, but not a new turn
                    entries.append({"kind": "user", "queued": True, "ts": ts,
                                    "text": truncate(txt, MAX_TEXT_CHARS), "tok": est_tok(len(txt)),
                                    "system_reminder": False})
            else:
                self.context.extend(context_item(a, len(entries)))
            return
        if t in ("queue-operation", "last-prompt", "file-history-snapshot"):
            return

        if t == "user":
            msg = o.get("message", {})
            content = msg.get("content")
            # tool results come back as user messages
            if isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                for b in content:
                    if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                        continue
                    ix = tool_index.get(b.get("tool_use_id"))
                    if ix is None:
                        continue
                    entry = entries[ix]
                    self.updated.append(ix)
                    tur = o.get("toolUseResult")
                    if isinstance(tur, dict) and "structuredPatch" in tur:
                        entry["patch"] = tur.get("structuredPatch")
                        entry["file_path"] = tur.get("filePath")
                        if tur.get("type") in ("create", "update"):
                            entry["write_type"] = tur["type"]   # a Write that made the file
                    res = summarize_tool_result(entry["name"], tur, b.get("content"))
                    entry["result"] = truncate(res, MAX_RESULT_CHARS)
                    entry["is_error"] = bool(b.get("is_error"))
                    entry["tok"] = entry.get("tok", 0) + est_tok(len(res or ""))
                    t0, t1 = tool_ep.get(b.get("tool_use_id")), _ts_epoch(ts)
                    if t0 is not None and t1 is not None:
                        entry["dur"] = round(max(0.0, t1 - t0), 2)
                    if isinstance(tur, dict) and tur.get("agentId"):
                        entry["agent_id"] = tur.get("agentId")
                return
            txt = block_text(content)
            if not txt:
                return
            if txt.startswith("<task-notification>"):          # older layouts: a plain user message
                m = TASK_SUMMARY_RE.search(txt)
                entries.append({"kind": "meta", "sub": "agent", "ts": ts,
                                "title": (m.group(1).strip() if m else "Agent notification")[:120],
                                "text": truncate(txt, MAX_TEXT_CHARS), "tok": est_tok(len(txt))})
                return
            if o.get("isMeta") or o.get("isCompactSummary"):
                if txt.startswith("<local-command-caveat>"):
                    return                  # "the next message ran locally": noise
                e = meta_entry(txt, o, entries[-1] if entries else None)
                e.update(ts=ts, text=truncate(txt, MAX_TEXT_CHARS), tok=est_tok(len(txt)))
                entries.append(e)
                return
            kind = "command" if txt.startswith(COMMAND_PREFIXES) else "user"
            sysrem = "<system-reminder>" in txt
            if self.title is None and not sysrem and not txt.startswith(UNTITLED_PREFIXES):
                self.title = txt.strip()[:120]
            e = {"kind": kind, "ts": ts, "text": truncate(txt, MAX_TEXT_CHARS),
                 "system_reminder": sysrem, "uuid": o.get("uuid"), "tok": est_tok(len(txt))}
            if kind == "command":
                e.update(parse_command(txt))
            entries.append(e)

        elif t == "assistant":
            msg = o.get("message", {})
            if o.get("isApiErrorMessage"):
                entries.append({"kind": "assistant", "ts": ts, "api_error": o.get("error") or "error",
                                "text": truncate(block_text(msg.get("content")) or "API error",
                                                 MAX_TEXT_CHARS)})
                return
            if msg.get("model") and msg["model"] != "<synthetic>":
                self.model = msg["model"]
            rid = o.get("requestId")
            usage = msg.get("usage")
            if rid and usage and rid not in self.seen_requests:
                self.seen_requests.add(rid)
                sums = self.sums
                sums["output_tokens"] += usage.get("output_tokens", 0)
                sums["input_tokens"] += usage.get("input_tokens", 0)
                sums["cache_read"] += usage.get("cache_read_input_tokens", 0)
                sums["cache_creation"] += usage.get("cache_creation_input_tokens", 0)
                ctx = (usage.get("input_tokens", 0)
                       + usage.get("cache_read_input_tokens", 0)
                       + usage.get("cache_creation_input_tokens", 0))
                self.peak = max(self.peak, ctx)
                cc = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
                if cc.get("ephemeral_1h_input_tokens"):
                    self.cache_ttl = 3600
                elif cc.get("ephemeral_5m_input_tokens"):
                    self.cache_ttl = 300
                point = {
                    "ts": ts, "context": ctx,
                    "output": usage.get("output_tokens", 0),
                    "cache_read": usage.get("cache_read_input_tokens", 0),
                    "cache_creation": usage.get("cache_creation_input_tokens", 0),
                    "input": usage.get("input_tokens", 0),
                    "entry": len(entries),   # first timeline row of this request
                    "model": msg.get("model"),
                }
                # a probable compaction: context drops >35% between requests
                prev = context_series[-1] if context_series else None
                if prev and prev["context"] > 60_000 and ctx < prev["context"] * 0.65:
                    point["compaction"] = True
                if self.window and point["model"] == self.window[0]:
                    point["context_window"] = self.window[1]
                context_series.append(point)
            for b in msg.get("content", []) or []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and b.get("text"):
                    entries.append({"kind": "assistant", "ts": ts, "tok": est_tok(len(b["text"])),
                                    "text": truncate(b["text"], MAX_TEXT_CHARS)})
                elif bt == "thinking" and b.get("thinking"):
                    entries.append({"kind": "thinking", "ts": ts, "tok": est_tok(len(b["thinking"])),
                                    "text": truncate(b["thinking"], MAX_TEXT_CHARS)})
                elif bt == "tool_use":
                    entry = {"kind": "tool", "ts": ts, "name": b.get("name", "?"),
                             "input": b.get("input", {}), "id": b.get("id"),
                             "result": None, "is_error": False}
                    try:  # keep giant inputs (Write content) bounded
                        raw = json.dumps(entry["input"], ensure_ascii=False)
                        entry["tok"] = est_tok(len(raw))
                        if len(raw) > MAX_RESULT_CHARS:
                            entry["input_truncated"] = True
                            entry["input"] = {
                                k: (truncate(v, 4000) if isinstance(v, str) else v)
                                for k, v in entry["input"].items()}
                    except (TypeError, ValueError):
                        entry["input"] = {}
                    if b.get("id"):
                        tool_index[b["id"]] = len(entries)
                        tool_ep[b["id"]] = _ts_epoch(ts)
                    entries.append(entry)
                    self.tool_counts[entry["name"]] = self.tool_counts.get(entry["name"], 0) + 1

        elif t == "system":
            txt = o.get("content") or o.get("text") or ""
            sub = o.get("subtype", "")
            if "compact" in sub or "compact" in str(txt)[:200].lower():
                entries.append({"kind": "compact", "ts": ts,
                                "text": "Context compaction boundary"})
            elif txt:
                entries.append({"kind": "system", "ts": ts,
                                "text": truncate(block_text(txt) or str(txt), 4000)})

    def totals(self):
        series = self.context_series
        return {
            "requests": len(self.seen_requests), **self.sums,
            "peak_context": self.peak,
            # prompt cache: warm until the last request + its TTL (5 min or 1 h)
            "last_request_ts": series[-1]["ts"] if series else None,
            "cache_ttl": self.cache_ttl,
        }

    def result(self, path):
        return {
            "id": path.stem,
            "title": self.title,
            "model": self.model,
            "entries": self.entries,
            "context_series": self.context_series,
            "context": self.context,
            "totals": self.totals(),
            "tool_counts": self.tool_counts,
            "subagents": subagents_of(path),
            "sidechain_msgs": self.sidechain_count,
        }


def subagents_of(path):
    """Subagent transcripts on disk, with their cost (agent-<id>.jsonl)."""
    subagents = []
    subdir = path.parent / path.stem / "subagents"
    if subdir.is_dir():
        for f in sorted(subdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
            try:
                stats = agent_stats(f)
            except OSError:
                stats = {}
            subagents.append({"file": f.name, "size": f.stat().st_size,
                              "mtime": f.stat().st_mtime, "stats": stats})
    return subagents


def status_window(path):
    """The window size Claude Code's statusline reported for this session (Live
    limits add-on), as (model, size). Transcripts carry none, so only requests
    on the model the statusline named get it; the chart estimates the others.
    ponytail: read when a parse starts; a later statusline is seen on the next full parse."""
    try:
        st = json.loads((APP_DIR / "status" / (path.stem + ".json")).read_text(encoding="utf-8"))
        size = (st.get("context_window") or {}).get("context_window_size")
        model = re.sub(r"\[1m\]$", "", str((st.get("model") or {}).get("id") or ""), flags=re.I)
    except (OSError, ValueError, AttributeError):
        return None
    return (model, size) if isinstance(size, int) and size > 0 else None


def parse_session(path, include_sidechain=False):
    """Parse a transcript into UI-ready timeline entries + usage series.

    Subagent transcripts mark every record isSidechain=true, so those are
    parsed with include_sidechain=True; main transcripts skip sidechain
    records (they live in their own files in recent Claude Code versions).

    Besides the timeline it returns `context`: what attachment records put into
    the context window (CLAUDE.md files, skill list, @-files…), each tagged
    with the timeline index it precedes, so the UI can attribute it to a turn.
    """
    p = SessionParse(include_sidechain, status_window(path))
    for o in iter_jsonl(path):
        p.feed(o)
    return p.result(path)


# ---------------------------------------------------------------- live state

LIVE_MAX = 3          # ponytail: 3 parsed transcripts held in memory, LRU (~1.9x the file each: 48 MB for 26 MB)
LIVE_MARKS = 64       # cursors a state answers with a patch; an older one gets a snapshot
LIVE_CHECK = 64       # bytes before the offset that must still be there on the next read
_live = collections.OrderedDict()      # path -> _Live
_live_lock = threading.Lock()          # ponytail: one lock for all live files; per-file if many tabs follow big sessions


class _Live:
    """A SessionParse fed up to byte `off` of one file (inode `ino`). `marks`
    maps the offsets a client may hold as its cursor to the entry, series and
    context counts at that point; `upd` lists (offset, index) of earlier tool
    rows a later read changed, sorted, so a patch knows what to resend."""

    def __init__(self, ino, window=None):
        self.parse = SessionParse(window=window)
        self.ino, self.off, self.check = ino, 0, b""
        self.epoch = secrets.token_hex(4)    # random: a restarted server never matches an old cursor
        self.marks = collections.OrderedDict()
        self.upd = []

    def read(self, fh):
        """Feed complete lines from fh's position (== self.off) on. A last line
        without its newline is taken only if it already parses."""
        p = self.parse
        for line in fh:                      # binary: split on b"\n" only, like the writer
            done = line.endswith(b"\n")
            s = line.decode("utf-8", "replace").strip()
            if s:
                try:
                    o = json.loads(s)
                except json.JSONDecodeError:
                    if not done:
                        break                # still being written: wait for the rest
                    o = None
                if o is not None:
                    p.feed(o)
            self.off += len(line)
        upd = sorted(set(p.updated))
        p.updated.clear()
        self.upd.extend((self.off, i) for i in upd)
        self.marks[self.off] = (len(p.entries), len(p.context_series), len(p.context))
        self.marks.move_to_end(self.off)
        while len(self.marks) > LIVE_MARKS:
            self.marks.popitem(last=False)
            oldest = next(iter(self.marks))  # no cursor older than this: drop its updates
            del self.upd[:bisect.bisect_right(self.upd, (oldest, float("inf")))]


def live_state(path):
    """The live parse of `path`, brought up to the end of the file, and the
    stat key taken before reading (so the key never claims unread bytes).
    A new inode, a shorter file, or changed bytes before the offset mean the
    file was replaced or rewritten: parse it again from 0 under a new epoch.
    Call with _live_lock held."""
    st = path.stat()
    key = f"{st.st_mtime_ns}:{st.st_size}"
    ino = (st.st_dev, st.st_ino)
    lv = _live.pop(path, None)
    with open(path, "rb") as fh:
        if lv is not None and (lv.ino != ino or st.st_size < lv.off or lv.check != _bytes_before(fh, lv.off)):
            lv = None
        lv = lv or _Live(ino, status_window(path))
        fh.seek(lv.off)
        lv.read(fh)                          # raises → the state is dropped, never half-fed
        lv.check = _bytes_before(fh, lv.off)
    _live[path] = lv
    while len(_live) > LIVE_MAX:
        _live.popitem(last=False)
    return lv, key


def _bytes_before(fh, off):
    # ponytail: a rewrite that keeps the inode, the length and these 64 bytes reads as an append
    fh.seek(max(0, off - LIVE_CHECK))
    return fh.read(off - max(0, off - LIVE_CHECK))


WINDOW_ENTRIES = 1000     # ponytail: a count, not bytes; real entries average ~3 KB, synthetic ~0.6 KB
STUB_FIELDS = ("kind", "sub", "queued", "cmd", "name", "id", "agent_id", "is_error", "api_error", "tok")
# index.html isPrompt's /^\s*<system-reminder>/, with JavaScript's \s
# ponytail: a copy of a JS regex; a drift moves a turn start among the stubs (costs a refetch)
_REMINDER = re.compile("[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*<system-reminder>")


def window_start(entries, cap=None):
    """First entry the initial load sends in full: the start of the earliest
    turn (a prompt, as index.html isPrompt has it) within the last `cap`
    entries; the whole last turn even when it is longer. 0 = everything."""
    cap = cap or WINDOW_ENTRIES
    n, start = len(entries), None
    if n <= cap:
        return 0
    for i in range(n - 1, -1, -1):
        e = entries[i]
        k = e.get("kind")
        if (k == "user" and not e.get("queued") and not _REMINDER.match(e.get("text") or "")) \
                or (k == "command" and e.get("cmd")):
            if start is not None and n - i > cap:
                return start
            start = i
    return start or 0


def stub(e):
    """What index.html reads from an entry it has not rendered: turn starts
    (isPrompt), jump targets (NAV, tool chips), the Context panel (entryCat,
    tok) and the live patch's id check."""
    s = {k: e[k] for k in STUB_FIELDS if e.get(k) not in (None, False)}
    if s.get("kind") == "user" and _REMINDER.match(e.get("text") or ""):
        s["text"] = "<system-reminder>"
    s["stub"] = 1
    return s          # ponytail: ~42 bytes each (1.7 MB at 40,000 entries); columnar if the open body matters


def _snapshot(path, lv, key):
    """The session as the client opens it: entries before `from` as stubs,
    the last turns (window_start) in full; /api/session/range fills the rest."""
    d = lv.parse.result(path)
    E = d["entries"]
    start = window_start(E)
    if start:
        d["entries"] = [stub(e) for e in E[:start]] + E[start:]
    d.update({"key": key, "cursor": f"{lv.epoch}:{lv.off}", "snapshot": True, "from": start})
    return json.dumps(d, ensure_ascii=False).encode("utf-8")


def _find_in(e, q):
    # index.html's search deep link: text, or a tool's input + result (JSON.stringify spacing)
    if q in (e.get("text") or "").lower():
        return True
    return e.get("kind") == "tool" and q in (
        json.dumps(e.get("input") or {}, ensure_ascii=False, separators=(",", ":"))
        + (e.get("result") or "")).lower()


def session_range(path, cursor, a, b, find=None):
    """Entries [a, b) of the live parse, or with `find` the index of the first
    entry containing it (-1). A cursor from another epoch (replaced file,
    evicted state, restarted server) holds other indices: the reply is then
    a snapshot, as /api/session/tail would send."""
    with _live_lock:
        lv, key = live_state(path)
        if (cursor or "").partition(":")[0] != lv.epoch:
            return _snapshot(path, lv, key)
        E = lv.parse.entries
        if find is not None:
            q = find.lower()
            return json.dumps({"index": next((i for i, e in enumerate(E) if _find_in(e, q)), -1)}).encode("utf-8")
        a, b = max(0, a), min(len(E), b)
        return json.dumps({"from": a, "entries": E[a:b]}, ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------- search

_session_cache = {}              # path -> ((mtime_ns, size), encoded JSON)
_session_lock = threading.Lock()
SESSION_CACHE_MAX = 3


def session_json(path):
    """The session as encoded JSON, cached on (mtime, size): reopening
    a session, or coming back from a subagent, skips a re-parse that costs
    ~0.7 s on a 100 MB transcript. A live session changes size, so it misses."""
    st = path.stat()
    key = (st.st_mtime_ns, st.st_size)
    with _session_lock:
        hit = _session_cache.get(path)
        if hit and hit[0] == key:
            _session_cache[path] = _session_cache.pop(path)      # most recent
            return hit[1]
    with _live_lock:                 # the snapshot carries the cursor of the live parse
        body = _snapshot(path, *live_state(path))
    with _session_lock:
        _session_cache[path] = (key, body)
        while len(_session_cache) > SESSION_CACHE_MAX:           # evict oldest
            del _session_cache[next(iter(_session_cache))]
    return body


STATUS_TTL = 600          # s: an official reading older than this is shown with its age (stale)
STATUS_MAX_AGE = 8 * 86400        # no snapshot older than this is read: both windows have reset
CLAUDE_LIMIT = {}         # window type -> {"status", "resets_at"}: a limit one of Ember's own Claude runs found full


def official_limits():
    """Newest statusline snapshot (tools/devtools_hooks.py statusline): Claude Code's
    own 5-hour / 7-day usage %, reset times, and the context % and cost of that
    session. Only an interactive Claude terminal writes snapshots, so one older
    than STATUS_TTL still counts (stale, with its age) while its window has not
    reset: a reading 27 min old beats the P90 estimate. None → the estimate
    stands, unless a run of ours was refused: then reached says which window."""
    now = time.time()
    snaps = []
    try:
        for f in (APP_DIR / "status").glob("*.json"):
            m = f.stat().st_mtime
            if now - m < STATUS_MAX_AGE:
                snaps.append((m, f))
    except OSError:
        pass
    best = d = None
    root = str(Path(CLAUDE_ROOT).resolve())
    for m, f in sorted(snaps, reverse=True):
        try:
            cand = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        # another profile's session reports another account's limits
        tp = cand.get("transcript_path") if isinstance(cand, dict) else None
        if isinstance(tp, str) and tp and not str(Path(tp).resolve()).startswith(root + os.sep):
            continue
        best, d = (m, f), cand
        break
    d = d if isinstance(d, dict) else {}
    age = int(now - best[0]) if best else None
    fresh = age is not None and age <= STATUS_TTL
    rl = d.get("rate_limits") or {}

    def live(w):                  # a window that has not reset; past the TTL only its reset time can vouch for it
        if not isinstance(w, dict):
            return None
        ra = w.get("resets_at")
        return w if (ra > now if isinstance(ra, (int, float)) else fresh) else None

    # a window one of our runs found full (run_follow keeps the refusals), while it has not
    # reset; several: the one that resets last
    hit = max(((l["resets_at"], t) for t, l in list(CLAUDE_LIMIT.items())
               if isinstance(l.get("resets_at"), (int, float)) and l["resets_at"] > now), default=None)
    reached = {"type": hit[1], "resets_at": hit[0]} if hit else None
    five, seven = live(rl.get("five_hour")), live(rl.get("seven_day"))
    if not (five or seven or reached):
        return None
    cw = d.get("context_window") or {}
    return {"at": best[0] if best else None, "session_id": d.get("session_id"),
            "five_hour": five, "seven_day": seven,
            "context_pct": cw.get("used_percentage"),
            "cost_usd": (d.get("cost") or {}).get("total_cost_usd"),
            "model": (d.get("model") or {}).get("display_name"),
            "age": age, "stale": age is not None and age > STATUS_TTL, "reached": reached}


EVENTS_FILE = APP_DIR / "events.jsonl"
GUARDS_FILE = APP_DIR / "guards.jsonl"      # blocks by the Session guards tee


def events_since(since, limit=500, path=None):
    """Hook events appended after byte offset `since` (tools/devtools_hooks.py
    event). since < 0 → just the current end, so a fresh page starts live.
    A file smaller than `since` was rotated: start again from 0."""
    path = path or EVENTS_FILE
    try:
        size = path.stat().st_size
    except OSError:
        return {"events": [], "offset": 0, "enabled": False}
    if since < 0:
        return {"events": [], "offset": size, "enabled": True}
    if since > size:
        since = 0
    out = []
    with open(path, "rb") as fh:
        fh.seek(since)
        data = fh.read(2_000_000)
    end = data.rfind(b"\n") + 1                 # only complete lines
    for line in data[:end].splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return {"events": out[-limit:], "offset": since + end, "enabled": True}


def session_tail(path, key, cursor=""):
    """Live-follow, as encoded JSON. `key` is the (mtime_ns:size) the client
    last saw: unchanged → a stat, nothing more, no lock. Changed → the file is
    read from the client's `cursor` (epoch:offset) on and the reply is a patch:
    entries from `base` on, earlier tool rows whose result landed since
    (`updates`, keyed by tool_use_id with their index), and the new chart
    points and context items. An unknown cursor (first poll, other epoch,
    evicted, replaced file) gets a full snapshot instead."""
    st = path.stat()
    now_key = f"{st.st_mtime_ns}:{st.st_size}"
    if key == now_key:
        return json.dumps({"key": now_key, "unchanged": True}).encode("utf-8")
    with _live_lock:                         # entries are shared: dump before letting go
        lv, key = live_state(path)
        ep, _, off = (cursor or "").partition(":")
        mark = lv.marks.get(int(off)) if ep == lv.epoch and off.isdigit() else None
        if mark is None:
            return _snapshot(path, lv, key)
        n0, s0, c0 = mark
        p = lv.parse
        late = sorted({i for _, i in lv.upd[bisect.bisect_right(lv.upd, (int(off), float("inf"))):]
                       if i < n0})
        return json.dumps({
            "key": key, "cursor": f"{lv.epoch}:{lv.off}",
            "base": n0, "entries": p.entries[n0:],
            "updates": [{"i": i, "id": p.entries[i].get("id"), "e": p.entries[i]} for i in late],
            "series_base": s0, "context_series": p.context_series[s0:],
            "context_base": c0, "context": p.context[c0:],
            "totals": p.totals(), "tool_counts": p.tool_counts, "subagents": subagents_of(path),
            "title": p.title, "model": p.model,
        }, ensure_ascii=False).encode("utf-8")


SEARCH_CHUNK = 8 * 1024 * 1024


def _file_may_contain(path, needles):
    """Cheap byte-level pre-check (ASCII queries only): lower-cased 8 MB
    chunks with an overlap, so a big transcript that cannot match is skipped
    without decoding a single line."""
    keep = max(len(n) for n in needles) - 1
    tail = b""
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(SEARCH_CHUNK)
                if not chunk:
                    return False
                buf = tail + chunk.lower()
                if any(n in buf for n in needles):
                    return True
                tail = buf[-keep:] if keep else b""
    except OSError:
        return False


def _search_file(path, q, needles):
    """(record, text) for each user/assistant record whose text contains q."""
    if needles and not _file_may_contain(path, needles):
        return
    # the raw line holds JSON-escaped text: `"x"` is stored as `\"x\"`, and
    # some writers store `è` as `\u00e8`
    raw = {q, json.dumps(q, ensure_ascii=False)[1:-1].lower(), json.dumps(q)[1:-1].lower()}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                low = line.lower()
                if not any(r in low for r in raw):
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("type") not in ("user", "assistant"):
                    continue
                txt = block_text(o.get("message", {}).get("content"))
                if txt and q in txt.lower():
                    yield o, txt
    except OSError:
        return


def search_all(root, query, project=None, limit=SEARCH_MAX_RESULTS):
    """Full-text search over sessions AND their subagent transcripts, newest
    first; `project` scopes it to one project (much faster)."""
    q = query.lower()
    needles = None
    if q.isascii():
        needles = {q.encode(), json.dumps(q)[1:-1].lower().encode()}
    results = []
    pdir = projects_dir(root)
    dirs = [safe_project_path(root, project)] if project else \
        sorted((d for d in pdir.iterdir() if d.is_dir()),
               key=lambda d: d.stat().st_mtime, reverse=True)
    for d in dirs:
        for f in sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
            files = [(f, None)] + [(a, a.name) for a in
                                   sorted((d / f.stem / "subagents").glob("*.jsonl"))]
            for path, agent in files:
                for o, txt in _search_file(path, q, needles):
                    i = txt.lower().find(q)
                    lo, hi = max(0, i - 120), min(len(txt), i + len(q) + 160)
                    hit = {
                        "project": d.name,
                        "session": f.stem,
                        "type": o.get("type"),
                        "ts": o.get("timestamp"),
                        "snippet": ("…" if lo else "") + txt[lo:hi] + ("…" if hi < len(txt) else ""),
                    }
                    if agent:
                        hit["agent"] = agent
                    results.append(hit)
                    if len(results) >= limit:
                        return results
    return results


# ---------------------------------------------------------------- memory

def read_memory(root, slug):
    d = safe_project_path(root, slug) / "memory"
    if not d.is_dir():
        return {"files": []}
    files = []
    for f in sorted(d.glob("*.md")):
        try:
            files.append({"name": f.name,
                          "content": truncate(f.read_text(encoding="utf-8", errors="replace"),
                                              MAX_TEXT_CHARS)})
        except OSError:
            continue
    files.sort(key=lambda x: (x["name"] != "MEMORY.md", x["name"]))
    return {"files": files}


# ---------------------------------------------------------------- usage aggregation
#
# Token usage across ALL projects, computed from the transcripts themselves.
# Claude limits work in ~5-hour blocks anchored to first activity, so we
# reconstruct the current block ccusage-style (new block after a >5h-from-
# block-start request, start floored to the hour).

from datetime import datetime, timedelta, timezone

_usage_cache = {}  # path -> (mtime, size, [(epoch, out, model), ...])
BLOCK_HOURS = 5


def _ts_epoch(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError, TypeError):
        return None


def file_usage_records(path):
    st = path.stat()
    key = str(path)
    with _cache_lock:
        hit = _usage_cache.get(key)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2]
    recs, seen = [], set()
    for o in iter_jsonl(path):
        if o.get("type") != "assistant":
            continue
        rid = o.get("requestId")
        u = o.get("message", {}).get("usage")
        if not rid or not u or rid in seen or o.get("isApiErrorMessage"):
            continue
        seen.add(rid)
        ep = _ts_epoch(o.get("timestamp"))
        if ep is None:
            continue
        recs.append((ep, u.get("output_tokens", 0),
                     o.get("message", {}).get("model") or "?"))
    with _cache_lock:
        _usage_cache[key] = (st.st_mtime, st.st_size, recs)
    return recs


def blocks_from_records(recs):
    """Group sorted (epoch, out, model) records into 5h blocks; return
    [(start, end, output_total), ...]."""
    blocks = []
    start = end = None
    total = 0
    for ep, out, _ in recs:
        if start is None or ep >= end:
            if start is not None:
                blocks.append((start, end, total))
            start = ep - (ep % 3600)
            end = start + BLOCK_HOURS * 3600
            total = 0
        total += out
    if start is not None:
        blocks.append((start, end, total))
    return blocks


def compute_baseline(root):
    """Scan ALL history once (background thread) for the Usage-Monitor-style
    baseline: max and P90 of output tokens per 5h block. Cached in .state.json
    keyed on the newest transcript mtime, and ratcheted up over time."""
    recs = []
    for f in projects_dir(root).rglob("*.jsonl"):
        try:
            recs.extend(file_usage_records(f))
        except OSError:
            continue
    recs.sort(key=lambda r: r[0])
    totals = sorted(b[2] for b in blocks_from_records(recs) if b[2] > 0)
    if not totals:
        return
    if str(root) != str(CLAUDE_ROOT):
        return                           # the profile changed during the scan: not this one's
    p90 = totals[max(0, int(len(totals) * 0.9) - 1)]
    prev = state_read()
    if prev.get("baseline_root", str(root)) != str(root):
        prev = {}                        # another account's history: no ratchet from it
    state_write({"baseline_max": max(totals[-1], prev.get("baseline_max", 0)),
                 "baseline_p90": max(p90, prev.get("baseline_p90", 0)),
                 "baseline_blocks": len(totals),
                 "baseline_at": time.time(), "baseline_root": str(root)})


def usage_summary(root):
    now = time.time()
    cutoff = now - 8 * 86400
    recs = []
    pdir = projects_dir(root)
    for f in pdir.rglob("*.jsonl"):
        try:
            if f.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        recs.extend(r for r in file_usage_records(f) if r[0] >= cutoff)
    recs.sort(key=lambda r: r[0])

    # reconstruct 5h blocks over the last 8 days; keep the one containing `now`
    block_start = block_end = None
    for ep, _, _ in recs:
        if block_start is None or ep >= block_end:
            block_start = ep - (ep % 3600)          # floor to the hour
            block_end = block_start + BLOCK_HOURS * 3600
    block = None
    if block_start is not None and now < block_end:
        brecs = [r for r in recs if block_start <= r[0] < block_end]
        bymodel = {}
        for _, out, model in brecs:
            bymodel[model] = bymodel.get(model, 0) + out
        block = {"start": block_start, "end": block_end,
                 "output": sum(r[1] for r in brecs), "requests": len(brecs),
                 "by_model": bymodel}

    midnight = datetime.now().replace(hour=0, minute=0, second=0,
                                      microsecond=0).timestamp()
    today = [r for r in recs if r[0] >= midnight]
    week = [r for r in recs if r[0] >= now - 7 * 86400]
    wmodel = {}
    for _, out, model in week:
        wmodel[model] = wmodel.get(model, 0) + out
    hourly = [0] * 24                                # last 24h sparkline
    for ep, out, _ in recs:
        if ep >= now - 86400:
            # min(): a live session can write a record stamped after `now`
            hourly[min(23, int((ep - (now - 86400)) // 3600))] += out
    st = state_read()
    return {
        "block": block,
        "today": {"output": sum(r[1] for r in today), "requests": len(today)},
        "week": {"output": sum(r[1] for r in week), "requests": len(week)},
        "week_by_model": wmodel,
        "hourly": hourly,
        "baseline": {"max": st.get("baseline_max"), "p90": st.get("baseline_p90"),
                     "blocks": st.get("baseline_blocks")}
        if st.get("baseline_max") and st.get("baseline_root") == str(root) else None,
        "generated": now,
    }


def usage_history(root, days=90):
    """Output tokens per local day over the last `days` days, with the
    split by project and by model, for the heatmap. Reuses the per-file
    record cache (the baseline scan has usually warmed it already)."""
    days = max(7, min(366, int(days)))
    now = time.time()
    cutoff = now - days * 86400
    pdir = projects_dir(root)
    per_day, per_proj, per_model = {}, {}, {}
    for f in pdir.rglob("*.jsonl"):
        try:
            if f.stat().st_mtime < cutoff:
                continue
            recs = file_usage_records(f)
        except OSError:
            continue
        slug = f.relative_to(pdir).parts[0]      # subagent files count for their project
        for ep, out, model in recs:
            if ep < cutoff:
                continue
            d = datetime.fromtimestamp(ep).strftime("%Y-%m-%d")      # local day
            day = per_day.setdefault(d, {"output": 0, "requests": 0})
            day["output"] += out
            day["requests"] += 1
            per_proj[slug] = per_proj.get(slug, 0) + out
            per_model[model] = per_model.get(model, 0) + out
    return {"days": per_day, "since": cutoff, "generated": now, "span": days,
            "projects": sorted(({"slug": k, "output": v} for k, v in per_proj.items()),
                               key=lambda x: -x["output"])[:15],
            "by_model": per_model}


_sources_cache = {}             # path -> (mtime, size, (outs, adds))


def _tool_source(name, inp):
    """Who a tool call belongs to, for the breakdown: an MCP server, a skill,
    or the built-in tool itself."""
    if name.startswith("mcp__"):
        return "mcp", name.split("__")[1] or name
    if name == "Skill" and isinstance(inp, dict) and inp.get("skill"):
        return "skill", str(inp["skill"])[:60]
    return "tool", name


def file_sources(path):
    """One pass over a transcript: output records [(epoch, tokens)] (deduped
    by request) and context records [(epoch, kind, name, chars)] for what tool
    results and skill bodies put into the context window."""
    st = path.stat()
    key = str(path)
    with _cache_lock:
        hit = _sources_cache.get(key)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2]
    outs, adds, seen, calls = [], [], set(), {}
    for o in iter_jsonl(path):
        ep = _ts_epoch(o.get("timestamp"))
        if ep is None:
            continue
        msg = o.get("message") or {}
        content = msg.get("content")
        if o.get("type") == "assistant":
            rid, u = o.get("requestId"), msg.get("usage")
            if rid and u and rid not in seen and not o.get("isApiErrorMessage"):
                seen.add(rid)
                outs.append((ep, u.get("output_tokens", 0)))
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                    calls[b["id"]] = _tool_source(str(b.get("name") or "?"), b.get("input"))
        elif o.get("type") == "user":
            if isinstance(content, str):
                if o.get("isMeta") and content.startswith("Base directory for this skill:"):
                    path_ = content.split("\n", 1)[0].split(":", 1)[1].strip().rstrip("/\\")
                    adds.append((ep, "skill", re.split(r"[\\/]", path_)[-1][:60], len(content)))
                continue
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                    kind, name = calls.pop(b["tool_use_id"])
                    if kind != "skill":     # the skill's body arrives next, as its own record
                        adds.append((ep, kind, name, len(block_text(b.get("content")))))
                elif isinstance(b, dict) and b.get("type") == "text" and o.get("isMeta") \
                        and str(b.get("text", "")).startswith("Base directory for this skill:"):
                    t = b["text"]
                    path_ = t.split("\n", 1)[0].split(":", 1)[1].strip().rstrip("/\\")
                    adds.append((ep, "skill", re.split(r"[\\/]", path_)[-1][:60], len(t)))
    data = (outs, adds)
    with _cache_lock:
        _sources_cache[key] = (st.st_mtime, st.st_size, data)
    return data


def usage_sources(root, days=7):
    """Where the last `days` days went. Output tokens by who wrote them (your
    chats, or each kind of subagent), and an ESTIMATE (~4 chars a token) of
    what MCP servers, skills and built-in tools added to the context window.
    Claude Code's own /usage breakdown is the official one; this is the same
    question answered from the transcripts on this machine."""
    days = max(1, min(90, int(days)))
    cutoff = time.time() - days * 86400
    pdir = projects_dir(root)
    writers, adds = {}, {}
    for f in pdir.rglob("*.jsonl"):
        try:
            if f.stat().st_mtime < cutoff:
                continue
            outs, ctx = file_sources(f)
        except OSError:
            continue
        who = "Your chats"
        if f.parent.name == "subagents":
            who = "Subagent: " + (agent_stats(f).get("type") or "agent")
        n = sum(o for ep, o in outs if ep >= cutoff)
        if n:
            writers[who] = writers.get(who, 0) + n
        for ep, kind, name, chars in ctx:
            if ep < cutoff:
                continue
            a = adds.setdefault((kind, name), {"kind": kind, "name": name, "calls": 0, "tok": 0})
            a["calls"] += 1
            a["tok"] += est_tok(chars)
    total = sum(writers.values())
    return {"days": days, "output": total,
            "writers": sorted(({"name": k, "output": v} for k, v in writers.items()),
                              key=lambda x: -x["output"]),
            "context": sorted(adds.values(), key=lambda x: -x["tok"])[:25]}


# ---------------------------------------------------------------- viz inbox
#
# A watched folder Claude Code sessions can write into to "show" you output.
# Lives in this tool's own directory (never inside ~/.claude); a bundled app
# keeps it in its private data dir, since an update replaces the bundle.

# CDL_VIZ_DIR: tests point it into their throwaway home, so the checkout's viz/ never leaks in
VIZ_DIR = Path(os.environ["CDL_VIZ_DIR"]) if os.environ.get("CDL_VIZ_DIR") else (APP_DIR if BUNDLED else HERE) / "viz"
VIZ_TYPES = {".html": "text/html", ".htm": "text/html", ".svg": "image/svg+xml",
             ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".gif": "image/gif", ".webp": "image/webp", ".pdf": "application/pdf",
             ".md": "text/plain", ".txt": "text/plain", ".json": "text/plain",
             ".csv": "text/plain"}


FS_TEXT = {".r", ".py", ".jl", ".do", ".tex", ".bib", ".qmd", ".rmd", ".yml",
           ".yaml", ".toml", ".js", ".ts", ".sh", ".zsh", ".log", ".sql",
           ".org", ".ini", ".cfg", ".gitignore", ".env"}
SERVER_PORT = 3456  # overwritten in main()
TERM_TOOLS = False  # main() turns it on: terminals get Ember's tools (ember_mcp.py) only from a serving Ember


def safe_home_path(raw):
    """Resolve a filesystem path, refusing anything outside $HOME."""
    home = Path.home().resolve()
    p = Path(raw or str(home)).expanduser().resolve()
    if p != home and home not in p.parents:
        raise ValueError("path outside home directory")
    return p


# Never serve credential-shaped files, even when their extension is otherwise
# previewable (.json/.yml/.toml/…). Deliberately over-broad: a blocked
# "tokens_analysis.json" is a smaller cost than a leaked API key.
SENSITIVE_SUBSTRINGS = ("credential", "secret", "password", "passwd", "apikey",
                        "api_key", "private_key", "privatekey", "token",
                        "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa")
SENSITIVE_EXACT = (".netrc", ".npmrc", ".pypirc", ".git-credentials",
                   ".htpasswd", "hosts.yml", "hosts.yaml", "auth.json",
                   "credentials", ".env")
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks",
                      ".asc", ".gpg", ".kdbx")


def is_sensitive(path):
    """True if this filename looks like it holds secrets."""
    name = Path(path).name.lower()
    if name in SENSITIVE_EXACT or name.startswith(".env"):
        return True
    if name.endswith(SENSITIVE_SUFFIXES):
        return True
    return any(s in name for s in SENSITIVE_SUBSTRINGS)


UPLOAD_MAX = 20 * 1024 * 1024
ATTACH_DIR = ".ember-attachments"


def save_upload(folder, name, b64):
    """Save a file dropped on the chat under <folder>/.ember-attachments/; return its path.

    The browser never tells where a dropped file lives, so every drop is copied
    in and attached as a path the agent reads itself (no agent client takes
    image bytes). Never overwrites: a second "a.txt" becomes "a-1.txt".
    """
    if not isinstance(folder, str) or not isinstance(name, str) or not isinstance(b64, str):
        raise ValueError("dir, name and data must be text")
    root = safe_home_path(folder)
    if not root.is_dir():
        raise ValueError("not a folder")
    if is_sensitive(Path(name).name):           # before the leading dot goes (.env, .netrc…)
        raise ValueError("refused: the file name looks like it holds secrets")
    name = re.sub(r"[^\w.\- ]", "_", Path(name).name).strip().lstrip(".") or "file"
    if is_sensitive(name):
        raise ValueError("refused: the file name looks like it holds secrets")
    data = base64.b64decode(b64, validate=True)
    if len(data) > UPLOAD_MAX:
        raise ValueError("file too large (20 MB max)")
    d = root / ATTACH_DIR
    if d.is_symlink():
        raise ValueError("refused: the attachments folder is a link")
    d.mkdir(exist_ok=True)
    # kept out of git status (and of Ember's snapshots): the repository's exclude file, worktrees included
    ex = (git_out(str(root), "rev-parse", "--git-path", "info/exclude") or "").strip()
    if ex:
        exclude = Path(ex) if Path(ex).is_absolute() else root / ex
        if exclude.parent.is_dir():
            old = exclude.read_text() if exclude.exists() else ""
            if ATTACH_DIR + "/" not in old.split("\n"):
                exclude.write_text(old + ("" if not old or old.endswith("\n") else "\n") + ATTACH_DIR + "/\n")
    stem, suf = Path(name).stem, Path(name).suffix
    for i in range(1000):                       # O_EXCL: never overwrites, never follows a link, no race
        dest = d / (name if not i else f"{stem}-{i}{suf}")
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return {"path": str(dest)}
    raise ValueError("too many files with that name")


# ---------------------------------------------------------------- graph fit
# graphify's graph.html docks a fixed 280px sidebar (search + node info +
# community legend) next to a flex:1 canvas. That is fine full-screen, but the
# viz pane here is ~320px wide by default, so the sidebar swallows the panel
# and the graph itself becomes a sliver. We inject a responsive override on the
# way out: below ~900px the sidebar becomes an off-canvas drawer behind a ☰
# button and the canvas gets the whole pane. Injected at serve time rather than
# patched into the file so it survives `graphify` regenerating/upgrading.
#
# The stylesheet must land in <head>: vis-network sizes its camera to the
# container it is built in, so the layout has to be wide *before* the inline
# init script runs, or the graph opens absurdly zoomed in.
GRAPH_FIT_CSS = b"""
<style id="cdl-graph-fit">
  #cdl-drawer-btn { display: none; position: fixed; top: 8px; right: 8px;
                    z-index: 30; align-items: center; justify-content: center;
                    width: 30px; height: 30px; padding: 0;
                    border: 1px solid #3a3a5e; border-radius: 7px;
                    background: rgba(26,26,46,.92); color: #e0e0e0;
                    font-size: 14px; line-height: 1; cursor: pointer;
                    transition: right .18s ease; }
  #cdl-drawer-btn:hover { border-color: #4E79A7; }
  @media (max-width: 900px) {
    #sidebar { position: fixed; top: 0; right: 0; bottom: 0;
               width: min(280px, 84vw); z-index: 20;
               transform: translateX(101%); transition: transform .18s ease;
               box-shadow: -10px 0 26px rgba(0,0,0,.6); }
    body.cdl-drawer #sidebar { transform: translateX(0); }
    #graph { width: 100%; }
    #cdl-drawer-btn { display: flex; }
    body.cdl-drawer #cdl-drawer-btn { right: calc(min(280px, 84vw) + 8px); }
  }
</style>
"""

GRAPH_FIT_JS = b"""
<script>
(function () {
  var b = document.createElement('button');
  b.id = 'cdl-drawer-btn';
  b.type = 'button';
  b.textContent = '\\u2630';
  b.title = 'show / hide search, node info and legend';
  b.addEventListener('click', function () {
    var open = document.body.classList.toggle('cdl-drawer');
    b.textContent = open ? '\\u2715' : '\\u2630';
    // the canvas width changes under vis-network, which only re-measures on
    // a window resize; fire one once the drawer transition has finished
    setTimeout(function () {
      window.dispatchEvent(new Event('resize'));
    }, 220);
  });
  document.body.appendChild(b);
})();
</script>
"""


def fit_graph_html(body):
    """Make a graphify graph.html usable inside a narrow preview pane."""
    if b'id="sidebar"' not in body or b'id="graph"' not in body:
        return body
    if b"Search nodes" not in body or b"cdl-graph-fit" in body:
        return body
    if b"</head>" in body:
        body = body.replace(b"</head>", GRAPH_FIT_CSS + b"</head>", 1)
    else:
        body = GRAPH_FIT_CSS + body
    if b"</body>" in body:
        return body.replace(b"</body>", GRAPH_FIT_JS + b"</body>", 1)
    return body + GRAPH_FIT_JS


def viz_list(dir_override=None):
    """List previews, retrying one interrupted scan without duplicating entries."""
    d = safe_home_path(dir_override) if dir_override else VIZ_DIR
    if not d.is_dir():
        return [], d        # a watched folder that was deleted: empty, not a crash
    for attempt in range(2):
        try:
            return _scan_viz(d), d
        except InterruptedError:
            if attempt:
                raise


def _scan_viz(d):
    """Take one scan; files removed during the scan are harmless."""
    out = []
    for f in d.iterdir():
        try:
            if f.is_file() and f.suffix.lower() in VIZ_TYPES:
                st = f.stat()
                out.append({"name": f.name, "size": st.st_size,
                            "mtime": st.st_mtime,
                            "kind": VIZ_TYPES[f.suffix.lower()]})
        except FileNotFoundError:
            continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out[:50]


def fs_listing(raw_path):
    d = safe_home_path(raw_path)
    if not d.is_dir():
        raise FileNotFoundError(raw_path)
    dirs, files = [], []
    for f in sorted(d.iterdir(), key=lambda p: p.name.lower()):
        if f.name.startswith(".") and f.name not in (".claude",):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        if f.is_dir():
            dirs.append({"name": f.name, "dir": True})
        else:
            ext = f.suffix.lower()
            sens = is_sensitive(f.name)
            files.append({"name": f.name, "dir": False, "size": st.st_size,
                          "mtime": st.st_mtime, "sensitive": sens,
                          "viewable": (not sens)
                                      and (ext in VIZ_TYPES or ext in FS_TEXT)})
    home = str(Path.home().resolve())
    return {"path": str(d), "home": home,
            "parent": str(d.parent) if str(d) != home else None,
            "entries": (dirs + files)[:600]}


# ---------------------------------------------------------------- plan / checklist
#
# The plan pane reads a markdown checklist out of the selected project and
# renders it with live checkboxes. Ticking one rewrites the `- [ ]` marker in
# the file itself, so the plan is a shared artefact: Claude Code writes it,
# you tick it, the next Claude Code session reads the ticks back.
#
# Discovery order (first hit wins, the rest stay selectable in the UI):
#   1. .claude/plan.md                 — the live plan the pane owns
#   2. quality_reports/plans/*.md      — newest first (research-workflow layout)
#   3. PLAN.md / TODO.md / TASKS.md / ROADMAP.md at the project root
#   4. docs/plan.md

PLAN_MAX_BYTES = 512 * 1024
PLAN_ROOT_NAMES = ("PLAN.md", "TODO.md", "TASKS.md", "ROADMAP.md")
PLAN_LIVE = (".claude", "plan.md")

# "- [ ] text", "* [x] text", "1. [~] text" — indentation preserved
PLAN_ITEM_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+\[([ xX~/\-])\]\s?(.*)$")
PLAN_HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")

PLAN_TEMPLATE = """# Plan

<!-- Ember reads this file into its Plan pane.
     Keep one task per line as a markdown checkbox; tick them off as you go. -->

Status: DRAFT

## Steps

- [ ] First step
- [ ] Second step
"""


def plan_candidates(cwd):
    """Ordered, de-duplicated list of plan files for a project directory."""
    try:
        root = safe_home_path(cwd)
    except (ValueError, OSError):
        return []
    if not root.is_dir():
        return []
    out = []

    def add(f):
        try:
            if f.is_file() and f.stat().st_size <= PLAN_MAX_BYTES and f not in out:
                out.append(f)
        except OSError:
            pass

    add(root.joinpath(*PLAN_LIVE))
    plans = root / "quality_reports" / "plans"
    if plans.is_dir():
        try:
            md = [p for p in plans.glob("*.md") if p.is_file()]
            md.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            md = []
        for f in md[:12]:
            add(f)
    for n in PLAN_ROOT_NAMES:
        add(root / n)
    add(root / "docs" / "plan.md")
    return out


def parse_plan_text(text):
    """Markdown -> a flat list of headings and checkbox items."""
    items, done, total = [], 0, 0
    in_comment = in_fence = False
    for i, raw in enumerate(text.splitlines()):
        stripped = raw.strip()
        if in_comment:
            in_comment = "-->" not in stripped
            continue
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("<!--"):
            in_comment = "-->" not in stripped
            continue
        m = PLAN_ITEM_RE.match(raw)
        if m:
            mark = m.group(3)
            state = ("done" if mark in "xX"
                     else "doing" if mark in "~/" else "open")
            total += 1
            if state == "done":
                done += 1
            items.append({"kind": "task", "line": i, "state": state,
                          "rev": line_rev(raw),
                          "depth": min(len(m.group(1)) // 2, 4),
                          "text": truncate(m.group(4).strip(), 400)})
            continue
        h = PLAN_HEAD_RE.match(raw)
        if h:
            items.append({"kind": "head", "line": i,
                          "level": len(h.group(1)),
                          "text": truncate(h.group(2).strip(), 200)})
            continue
        if stripped and not stripped.startswith("|") and len(items) < 400:
            # keep a little prose for context (status lines, one-line rationale)
            items.append({"kind": "text", "line": i,
                          "text": truncate(stripped, 300)})
    return items[:800], done, total


def plan_entry(f, root):
    try:
        rel = str(f.relative_to(root))
    except ValueError:
        rel = f.name
    return {"path": str(f), "rel": rel, "name": f.name,
            "mtime": f.stat().st_mtime}


def plan_read(cwd, which=None):
    """The plan pane's payload: the chosen file, its items, and the alternatives."""
    cands = plan_candidates(cwd)
    root = safe_home_path(cwd)
    out = {"dir": str(root), "candidates": [plan_entry(f, root) for f in cands],
           "file": None, "items": [], "done": 0, "total": 0}
    if not cands:
        return out
    chosen = cands[0]
    if which:
        w = safe_home_path(which)
        if w in cands:
            chosen = w
    try:
        text = chosen.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        out["error"] = str(e)
        return out
    items, done, total = parse_plan_text(text)
    out.update(plan_entry(chosen, root))
    out["file"] = str(chosen)
    out["items"], out["done"], out["total"] = items, done, total
    return out


def line_rev(body):
    """Revision of one plan line (EOL excluded): independent of the shown label,
    which is truncated, so a long item can still be ticked."""
    return hashlib.sha1(body.encode("utf-8", "surrogatepass")).hexdigest()[:12]


_file_locks = {}


def file_lock(f):
    # ponytail: one Lock per file ever written, never pruned; a few hundred at most
    return _file_locks.setdefault(str(f), threading.Lock())


def replace_if_unchanged(f, data, before):
    """Atomically write `data` to f, unless f no longer holds `before` (bytes;
    None = did not exist). Callers hold file_lock(f), so Ember's own writes are
    serialized; this recheck catches an outside edit since the caller read f.
    Keeps the file's permission bits."""
    fd, tmp = tempfile.mkstemp(dir=f.parent, prefix="." + f.name + ".", suffix=".cdl-tmp")
    try:
        with os.fdopen(fd, "wb") as h:
            h.write(data)                           # bytes: keep EOLs as-is on Windows
        try:
            shutil.copymode(f, tmp)
        except OSError:
            pass
        try:
            now = f.read_bytes()
        except FileNotFoundError:
            now = None
        if now != before:
            raise ValueError("file changed on disk — refresh and try again")
        os.replace(tmp, f)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def plan_toggle(cwd, path, line, expect, state):
    """Flip one checkbox in place. Refuses anything that is not a discovered
    plan file, and refuses if the line moved or changed under us. `expect` is
    the item's `rev` from plan_read (None skips the check)."""
    f = safe_home_path(path)
    if f not in plan_candidates(cwd):
        raise ValueError("not a plan file for this project")
    mark = {"done": "x", "doing": "~", "open": " "}.get(state)
    if mark is None:
        raise ValueError("bad state")
    with file_lock(f):
        raw = f.read_bytes()
        if len(raw) > PLAN_MAX_BYTES:
            raise ValueError("plan file too large")
        lines = raw.decode("utf-8", errors="surrogateescape").splitlines(keepends=True)
        if not isinstance(line, int) or not 0 <= line < len(lines):
            raise ValueError("line out of range")
        body = lines[line]
        eol = body[len(body.rstrip("\r\n")):]
        body = body[:len(body) - len(eol)]
        m = PLAN_ITEM_RE.match(body)
        if not m:
            raise ValueError("line is not a checkbox")
        if expect is not None and line_rev(body) != expect:
            raise ValueError("plan changed on disk — refresh and try again")
        lines[line] = body[:m.start(3)] + mark + body[m.end(3):] + eol
        replace_if_unchanged(f, "".join(lines).encode("utf-8", "surrogateescape"), raw)
    return plan_read(cwd, str(f))


def plan_create(cwd):
    """Create .claude/plan.md so the pane has somewhere to live."""
    root = safe_home_path(cwd)
    if not root.is_dir():
        raise FileNotFoundError(cwd)
    f = root.joinpath(*PLAN_LIVE)
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(PLAN_TEMPLATE, encoding="utf-8")
    return plan_read(cwd, str(f))


# ---------------------------------------------------------------- practice project
# A hands-on tutorial for people coming from the Claude app: a folder with a
# small made-up dataset and a checklist in the Plan pane. Steps Ember can see on
# disk tick themselves; the others the user ticks, which teaches the pane.
PRACTICE_MARK = PurePosixPath(".claude", "ember-practice.json")
PRACTICE_STEPS = (
    (None, "Tick this box by clicking it: you and Claude share this checklist"),
    ("asked", "In the terminal below, ask Claude: what is in this folder?"),
    ("chart", "Ask Claude: make a chart of cups sold per month. It appears in the Output pane"),
    ("comment", "In Output, click Comment, click the chart, write a change, then Send to Claude"),
    (None, "In the sidebar, open this conversation and look at each step Claude took"),
    (None, "Look at the Token use pane: how much of your 5-hour allowance this used"),
)
PRACTICE_CSV = """month,espresso,latte,tea
Jan,412,388,150
Feb,398,371,162
Mar,431,402,140
Apr,455,436,121
May,470,451,98
Jun,502,480,77
Jul,540,515,64
Aug,533,498,70
Sep,489,470,101
Oct,451,433,133
Nov,420,401,158
Dec,465,477,190
"""
PRACTICE_README = """# Ember practice

Made-up data for learning Ember: cups sold per month in an imaginary café
(`coffee.csv`). Nothing here is real, and you can delete this folder at any time.

Follow the checklist in Ember's Plan pane. Claude works on the files in this
folder; it asks before it runs a command or changes a file.
"""
PRACTICE_IMAGES = (".png", ".svg", ".jpg", ".jpeg", ".html", ".pdf")


def practice_dir():
    return Path.home() / "Ember-practice"


def practice_create():
    """Write the practice folder; never overwrite a file the user changed."""
    d = practice_dir()
    (d / ".claude").mkdir(parents=True, exist_ok=True)
    plan = "# Ember practice\n\n<!-- Ember ticks some of these for you when it sees them happen. -->\n\n"
    plan += "".join(f"- [ ] {text}\n" for _, text in PRACTICE_STEPS)
    for name, body in (("coffee.csv", PRACTICE_CSV), ("README.md", PRACTICE_README),
                       (str(PurePosixPath(*PLAN_LIVE)), plan),
                       (str(PRACTICE_MARK), json.dumps({"created": time.time()}))):
        f = d / name
        if not f.exists():
            f.write_text(body, encoding="utf-8")
    return practice_sync(None)


def _newer_files(folders, since, pick):
    for folder in folders:
        try:
            for f in folder.iterdir():
                if pick(f) and f.stat().st_mtime >= since:
                    return True
        except OSError:
            continue
    return False


def practice_sync(root):
    """Tick the steps that already happened. Idempotent; returns the state."""
    d = practice_dir()
    try:
        created = json.loads((d / PRACTICE_MARK).read_text(encoding="utf-8"))["created"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"cwd": None, "done": []}
    done = []
    pdir = project_dir_for_cwd(root, d) if root else None
    if pdir and any(pdir.glob("*.jsonl")):
        done.append("asked")
    figure = lambda f: f.suffix.lower() in PRACTICE_IMAGES and not f.name.startswith(".")
    if _newer_files((VIZ_DIR, d), created, figure):
        done.append("chart")
    if _newer_files((VIZ_DIR / ".review", d / ".review"), created,
                    lambda f: f.suffix == ".json"):
        done.append("comment")
    f = d.joinpath(*PLAN_LIVE)
    try:
        text = f.read_text(encoding="utf-8")
        new = text
        for key, step in PRACTICE_STEPS:
            if key in done:
                new = new.replace(f"- [ ] {step}", f"- [x] {step}")
        if new != text:
            f.write_text(new, encoding="utf-8")
    except OSError:
        pass
    return {"cwd": str(d), "done": done}


# ---------------------------------------------------------------- figure review
#
# Spatial comments on a rendered figure, after paulgp/exhibit-review: click a
# point or drag a region on an image in the Viz pane, type what should change.
# The review lives next to the figure as plain JSON so a Claude Code session
# can read it, regenerate the figure from its script, and mark comments
# resolved — the figure itself is never written.
#
#   <dir>/wealth.png
#   <dir>/.review/wealth.png.json   {schema_version, figure{file,content_hash},
#                                    revision, updated_at, comments[...]}
#
# Coordinates are fractions of the image (0–1, origin top-left), so they
# survive a re-render at a different size. On a PDF each comment also has
# `page` (1-based) and the fractions are of that page. content_hash is the sha256 of the
# image bytes when the review was saved: a mismatch means the figure was
# regenerated since, and the UI says so.

REVIEW_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".pdf"}
REVIEW_MAX_COMMENTS = 200
REVIEW_STATUSES = ("open", "resolved", "wontfix")
REVIEW_KEEP_MAX = 20 * 1024 * 1024     # figures kept for Compare (PDFs are not: May item)
BASES_DIR = APP_DIR / "bases"          # a task's figures as they were at its start (Compare)


def review_paths(raw):
    img = safe_home_path(raw)
    if img.suffix.lower() not in REVIEW_TYPES or is_sensitive(img.name):
        raise ValueError("not a reviewable image or PDF")
    if not img.is_file():
        raise FileNotFoundError(raw)
    d = img.parent / ".review"
    f = d / (img.name + ".json")
    # a link here could send Ember's writes (comments, kept copies) outside $HOME
    if d.is_symlink() or f.is_symlink() or reviewed_copy(img).is_symlink():
        raise ValueError("refused: the .review folder or a file in it is a link")
    return img, f


def write_new(path, data):
    """Write bytes beside `path` and rename over it: a link at `path` is
    replaced, never written through."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".cdl-tmp")
    try:
        with os.fdopen(fd, "wb") as h:
            h.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _sha256(path):
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def review_read(raw, task=None):
    img, f = review_paths(raw)
    cur = _sha256(img)
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {"revision": 0, "comments": [], "figure": {}}
    saved = (doc.get("figure") or {}).get("content_hash")
    stale = bool(saved and saved != cur and doc.get("comments"))
    keep = reviewed_copy(img)
    # Compare's "before": the figure as the comments saw it, else (in a task) as it was at the start
    kept = str(keep) if stale and keep.is_file() and img.suffix.lower() != ".pdf" else None
    base = None if kept or not task else task_base(img, task)
    return {"image": str(img), "file": str(f), "revision": doc.get("revision", 0),
            "comments": [c for c in (doc.get("comments") or []) if isinstance(c, dict)],   # a hand-broken file
            "content_hash": cur, "stale": stale,
            "before": kept or base, "before_kind": "comments" if kept else "task" if base else None}


def task_base(img, task):
    """For a figure in a task with no comments to compare from: the version at the
    task's start (the plain folder's snapshot) or at HEAD (a Git repo), written
    next to the review as .review/<name>.base<ext>. None when it is unchanged or new."""
    if img.suffix.lower() == ".pdf" or img.stat().st_size > REVIEW_KEEP_MAX:
        return None
    data = task_start_bytes(img, task)
    if not data or data == img.read_bytes() or len(data) > REVIEW_KEEP_MAX:
        return None
    # in Ember's own folder, named by content: nothing is written into the project
    base = BASES_DIR / task / (hashlib.sha256(data).hexdigest()[:16] + img.suffix.lower())
    if not base.is_file():
        base.parent.mkdir(parents=True, exist_ok=True)
        write_new(base, data)
    return str(base)


def task_start_bytes(img, task):
    """The file's bytes when the task started: at HEAD in a Git repo, else in the
    plain folder's snapshot. None when the task, the file or that copy is unknown."""
    t = next((x for x in tasks_load() if x["id"] == task), None)
    if t is None:
        return None
    where = t.get("worktree") or t["cwd"]          # where the agents work
    try:
        rel = img.relative_to(Path(where))
    except ValueError:
        return None
    top = (git_out(where, "rev-parse", "--show-toplevel") or "").strip()
    if top:
        spec = "HEAD:" + img.relative_to(Path(top).resolve()).as_posix()
        size = (git_out(top, "cat-file", "-s", spec) or "").strip()      # the size first: never hold a huge blob
        if not size.isdigit() or int(size) > VERSIONS_MAX_BYTES:
            return None
        r = subprocess.run([shutil.which("git", path=login_path()) or "git", *GIT_SAFE_CONFIG, "-C", top, "show",
                            spec],
                           capture_output=True, timeout=10, stdin=subprocess.DEVNULL, **NO_WINDOW)
        return r.stdout if r.returncode == 0 else None
    snap = SNAP_DIR / task / rel
    return snap.read_bytes() if snap.is_file() else None


def reviewed_copy(img):
    """.review/<name>.reviewed<ext>: the figure the saved comments point at."""
    return img.parent / ".review" / (img.name + ".reviewed" + img.suffix)


def _unit(v):
    if not isinstance(v, (int, float)) or v != v:        # rejects NaN
        raise ValueError("coordinate must be a number")
    return round(min(1.0, max(0.0, float(v))), 5)


def review_clean(c, n):
    kind = c.get("type")
    if kind not in ("point", "region"):
        raise ValueError("comment type must be point or region")
    out = {"id": str(c.get("id") or uuid.uuid4())[:64], "n": n, "type": kind,
           "x": _unit(c.get("x")), "y": _unit(c.get("y")),
           "text": str(c.get("text") or "")[:4000],
           "status": c.get("status") if c.get("status") in REVIEW_STATUSES else "open"}
    if kind == "region":
        out["w"] = _unit(c.get("w"))
        out["h"] = _unit(c.get("h"))
    page = c.get("page")
    if page is not None:
        if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= 100000:
            raise ValueError("page must be a page number")
        out["page"] = page
    return out


def review_write(raw, comments, expect_revision):
    """Replace the review. Refuses when someone (e.g. Claude) saved a newer
    revision since the page loaded it, so neither side silently loses edits."""
    img, f = review_paths(raw)
    if not isinstance(comments, list) or len(comments) > REVIEW_MAX_COMMENTS:
        raise ValueError("comments must be a list of at most %d" % REVIEW_MAX_COMMENTS)
    clean = [review_clean(c, i + 1) for i, c in enumerate(comments)
             if isinstance(c, dict)]
    f.parent.mkdir(exist_ok=True)
    with file_lock(f):
        try:
            before = f.read_bytes()
        except FileNotFoundError:
            before = None
        cur = review_read(raw)
        if expect_revision is not None and expect_revision != cur["revision"]:
            raise ValueError("review changed on disk — reload the figure and try again")
        # regenerated since the comments: they still point at the kept version, so it stays
        # (and Compare with it) until the comments are all resolved
        keep_old = cur["stale"] and any(c["status"] == "open" for c in clean)
        try:
            prev_hash = (json.loads(before or b"{}").get("figure") or {}).get("content_hash")
        except ValueError:
            prev_hash = None
        doc = {"schema_version": 1,
               "figure": {"file": img.name,
                          "content_hash": prev_hash if keep_old and prev_hash else cur["content_hash"]},
               "revision": cur["revision"] + 1,
               "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "coordinates": ("fractions of the page given by `page` (1-based), origin top-left"
                               if img.suffix.lower() == ".pdf"
                               else "fractions of the image, origin top-left"),
               "comments": clean}
        replace_if_unchanged(f, json.dumps(doc, indent=2, ensure_ascii=False).encode("utf-8"),
                             before)
        keep = reviewed_copy(img)
        if not keep_old and img.suffix.lower() != ".pdf" and img.stat().st_size <= REVIEW_KEEP_MAX and (
                not keep.is_file() or _sha256(keep) != cur["content_hash"]):
            write_new(keep, img.read_bytes())   # comments now point at this version
        return review_read(raw)


class Stale(ValueError):
    """A write against an old revision. Carries the current doc, which the
    handler sends back with the 409 so the page can merge and retry."""

    def __init__(self, msg, doc):
        super().__init__(msg)
        self.doc = doc


def review_accept(raw, task=None, expect_revision=None):
    """Accept output: every open comment of a figure/PDF review becomes
    resolved, through review_write (same revision check), and the task's thread
    records it. Raises Stale when the review changed since the page read it."""
    cur = review_read(raw)
    if task:
        task_get(task)                      # an unknown task: refused before anything is written
    if expect_revision is not None and expect_revision != cur["revision"]:
        raise Stale("review changed on disk — reload the figure and try again", cur)
    n = sum(1 for c in cur["comments"] if c.get("status") == "open")
    if n:
        try:
            review_write(raw, [dict(c, status="resolved") if c.get("status") == "open" else c
                               for c in cur["comments"]], cur["revision"])
        except ValueError as e:
            if "changed" not in str(e):
                raise
            raise Stale(str(e), review_read(raw))
    doc = review_read(raw, task)
    if task:
        thread_add(task, {"kind": "accepted", "path": doc["image"], "resolved": n,
                          "review_revision": doc["revision"]})   # the review doc's counter, not a commit
    return doc


# ---------------------------------------------------------------- versions of a reviewed output
#
# A figure or PDF under review in a task keeps its versions in Ember's data folder:
#   versions/<sha256(path)[:16]>/index.json  {path, tasks[], seen, versions[...]}
#   versions/<sha256(path)[:16]>/<id><ext>   one copy per version
# A file is tracked once it is opened for review in a task (or its versions are
# asked for): the task-start copy when Ember has one, then a copy each time a run
# of that task ends and the file's bytes changed. Never written into the project.
VERSIONS_MAX, VERSIONS_MAX_BYTES = 20, 50 * 1024 * 1024


def versions_dir(img):
    return APP_DIR / "versions" / hashlib.sha256(str(img).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def versions_index(d):
    try:
        idx = json.loads((d / "index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return idx if isinstance(idx, dict) and isinstance(idx.get("versions"), list) else None


def version_save(d, idx, img, data, by, run, task):
    """Keep `data` as a new version; the oldest go past 20 versions or 50 MB."""
    vid = uuid.uuid4().hex[:12]
    write_new(d / (vid + img.suffix.lower()), data)
    vs = idx["versions"]
    vs.append({"id": vid, "ts": time.time(), "by": by, "run": run, "task": task,
               "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    while len(vs) > 1 and (len(vs) > VERSIONS_MAX or sum(v["size"] for v in vs) > VERSIONS_MAX_BYTES):
        old = vs.pop(0)
        try:
            (d / (old["id"] + img.suffix.lower())).unlink()
        except OSError:
            pass


def versions_track(img, task):
    """Start keeping versions of `img` for `task` (idempotent). Returns the index."""
    d = versions_dir(img)
    d.mkdir(parents=True, exist_ok=True)
    f = d / "index.json"
    with file_lock(f):
        idx = versions_index(d) or {"path": str(img), "tasks": [], "seen": None, "versions": []}
        if task in idx["tasks"]:
            return idx
        start = task_start_bytes(img, task) if img.stat().st_size <= VERSIONS_MAX_BYTES else None
        if start and len(start) <= VERSIONS_MAX_BYTES and not any(
                v.get("task") == task and v["by"] == "task start" for v in idx["versions"]):
            version_save(d, idx, img, start, "task start", None, task)
        idx["tasks"].append(task)
        if img.stat().st_size <= VERSIONS_MAX_BYTES:
            # what it is now: a later run that leaves it alone adds no version
            idx["seen"] = idx["seen"] or hashlib.sha256(img.read_bytes()).hexdigest()
        write_new(f, json.dumps(idx, indent=1).encode("utf-8"))
        return idx


def version_read(img):
    """The bytes of a tracked output, or None unless it is still a plain file under $HOME
    of at most VERSIONS_MAX_BYTES. An agent may have swapped it for a link (out of $HOME),
    a FIFO (a read that never returns) or a device: opened without following links and
    without blocking, checked on the open file, read with a bound."""
    try:
        if safe_home_path(img) != Path(os.path.abspath(img)):
            return None                     # a link somewhere on the way (or outside $HOME)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(img, flags)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > VERSIONS_MAX_BYTES:
            return None
        with os.fdopen(fd, "rb", closefd=False) as h:
            data = h.read(VERSIONS_MAX_BYTES + 1)
        return data if len(data) <= VERSIONS_MAX_BYTES else None
    except OSError:
        return None
    finally:
        os.close(fd)


def versions_after_run(r):
    """run_end hook: a copy of each output this run's task tracks, when it changed.
    ponytail: a change is credited to the run that ends next; a hand edit between
    runs, or another run working at once, is credited to it too. Exact credit would
    need the run's own file events (Codex/OpenCode have them, Claude does not)."""
    root = APP_DIR / "versions"
    if not root.is_dir():
        return
    # ponytail: reads every tracked file's index per run end; a per-task list if hundreds are tracked
    for f in root.glob("*/index.json"):
        if r["task"] not in ((versions_index(f.parent) or {}).get("tasks") or []):
            continue
        with file_lock(f):
            idx = versions_index(f.parent)
            if not idx:
                continue
            img = Path(idx["path"])
            data = version_read(img)
            if data is None:
                continue                    # deleted, moved, too big, or no longer a plain file
            sha = hashlib.sha256(data).hexdigest()
            if sha == idx.get("seen"):
                continue
            version_save(f.parent, idx, img, data, r["agent"], r["id"], r["task"])
            idx["seen"] = sha
            write_new(f, json.dumps(idx, indent=1).encode("utf-8"))


def versions_list(raw, task):
    """GET /api/versions: the kept versions of a figure/PDF, oldest first."""
    img, _ = review_paths(raw)
    task_get(task)
    idx = versions_track(img, task)
    return {"path": str(img), "versions": idx["versions"]}


def version_file(raw, vid):
    """GET /api/versions/file: one kept version's bytes and content type."""
    img = safe_home_path(raw)
    if not re.fullmatch(r"[0-9a-f]{12}", str(vid or "")):
        raise ValueError("bad version id")
    d = versions_dir(img)
    if not any(v["id"] == vid for v in (versions_index(d) or {}).get("versions", [])):
        raise FileNotFoundError("no such version")
    return (d / (vid + img.suffix.lower())).read_bytes(), VIZ_TYPES.get(img.suffix.lower(), "application/octet-stream")


# ---------------------------------------------------------------- tasks
#
# A task is what the person is getting done: a brief, the folder it happens
# in (an ordinary folder or a Git repo, before any transcript exists), an
# optional worktree and plan, and the agent sessions that worked on it, each
# kept as (provider, profile root, session id) so a Claude Code session and a
# Codex thread never get mixed up. Progress, changed files and "needs you"
# are derived from those on each read, never stored.
TASKS_FILE = APP_DIR / "tasks.json"


def tasks_load():
    try:
        d = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    t = d.get("tasks") if isinstance(d, dict) else None      # another shape ([] or null): none
    return [x for x in t if isinstance(x, dict) and x.get("id") and x.get("cwd")] if isinstance(t, list) else []


def link_root(root, provider, sid):
    """The profile a Claude session was linked under (it may not be the one on
    screen after a profile switch); `root` when the session is not in a task."""
    for t in tasks_load():
        for r in t.get("sessions") or []:
            if r["provider"] == provider == "claude" and r["id"] == sid and r.get("root"):
                return Path(r["root"])
    return root


def task_put(body):
    """Create a task (no id) or update one: brief, title, cwd, worktree, plan,
    archived, and `link` = one session to add. Returns the saved task."""
    if not isinstance(body, dict):
        raise ValueError("task must be an object")
    with file_lock(TASKS_FILE):
        try:
            before = TASKS_FILE.read_bytes()
        except FileNotFoundError:
            before = None
        tasks = tasks_load()
        if before and not tasks:
            try:
                ok = isinstance(json.loads(before).get("tasks"), list)
            except (ValueError, AttributeError):
                ok = False
            if not ok:                                   # unreadable: keep it aside, then start afresh
                shutil.copyfile(TASKS_FILE, TASKS_FILE.with_name(f"tasks.json.corrupt-{int(time.time())}"))
        t = next((x for x in tasks if x["id"] == body.get("id")), None) if body.get("id") else None
        if body.get("id") and t is None:
            raise ValueError("no such task")
        link = body.get("link")
        if t is None and body.get("reuse_link") and isinstance(link, dict):
            # Continue from History may be clicked in two tabs. Link the provider
            # session once, without replacing any existing task or handoff.
            for existing in tasks:
                if any(r["provider"] == link.get("provider") and r["id"] == link.get("id")
                       for r in existing["sessions"]):
                    return existing
        new = t is None
        if new:
            t = {"id": uuid.uuid4().hex[:12], "created": time.time(), "sessions": []}
            tasks.insert(0, t)
            if not body.get("cwd"):
                raise ValueError("a task needs a folder")
        for k in ("title", "brief"):
            if k in body:
                t[k] = str(body[k] or "")[:4000]
        make_worktree = body.get("worktree") is True       # create one (below), not a path given
        for k in ("cwd", "worktree", "plan"):
            if body.get(k) and not (k == "worktree" and make_worktree):
                f = safe_home_path(body[k])
                if k != "plan" and not f.is_dir():
                    raise ValueError(f"{k} is not a folder")
                t[k] = str(f)
        if "archived" in body:
            t["archived"] = bool(body["archived"])
        if body.get("touched"):                          # the person wrote to its session (tasks_view's order)
            t["touched"] = time.time()
        if "roles" in body:                              # lead · reviewer · implementers, any agent and model each
            rb = body["roles"] or {}
            if not isinstance(rb, dict) or not isinstance(rb.get("implementers") or [], list):
                raise ValueError("roles: {lead, reviewer, implementers: [...]}")
            t["roles"] = {"lead": role_pick(rb.get("lead") or ROLE_DEFAULTS["lead"]),
                          "reviewer": role_pick(rb.get("reviewer") or ROLE_DEFAULTS["reviewer"]),
                          "implementers": [role_pick(x) for x in rb.get("implementers") or []][:6]}
        if "check" in body:                              # the one command the lead may run (MCP run_check)
            cmd = str(body["check"] or "").strip()
            if len(cmd) > 500 or "\n" in cmd:
                raise ValueError("the test command is one line of at most 500 characters")
            t["check"] = cmd
        if new and body.get("from_terminal") in ("claude", "codex", "opencode"):
            t["from_terminal"] = body["from_terminal"]   # runs an agent launched from its terminal
        if make_worktree and new:
            t["worktree"] = task_worktree(t["id"], t["cwd"])
        if link:
            if link.get("provider") not in TASK_PROVIDERS or not re.fullmatch(
                    r"[A-Za-z0-9_.:-]{1,128}", str(link.get("id") or "")):
                raise ValueError("bad session link")
            root = str(link.get("root") or (CLAUDE_ROOT if link["provider"] == "claude" else ""))
            # later read as a transcript root: the profile on screen, or another one under $HOME
            if link["provider"] == "claude" and Path(root).resolve() != Path(CLAUDE_ROOT).resolve():
                root = str(safe_home_path(root))
                if not (Path(root) / "projects").is_dir():
                    raise ValueError("not a Claude Code profile folder")
            ref = {"provider": link["provider"], "id": link["id"], "root": root, "linked": time.time()}
            if link.get("model") and AGENT_MODEL_RE.fullmatch(str(link["model"])):
                ref["model"] = str(link["model"])        # what the person picked, shown on the task
            if not any((r["provider"], r["root"], r["id"]) == (ref["provider"], ref["root"], ref["id"])
                       for r in t["sessions"]):
                t["sessions"].append(ref)
        t["title"] = t.get("title") or (t.get("brief") or "").split("\n")[0][:80] or Path(t["cwd"]).name
        t["updated"] = time.time()
        TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        replace_if_unchanged(TASKS_FILE, json.dumps({"tasks": tasks}, indent=1).encode("utf-8"), before)
    if (new or body.get("snapshot")) and not git_out(t["cwd"], "rev-parse", "--git-dir"):
        try:
            task_snapshot(t["id"], t["cwd"])    # a plain folder: keep its "before"
        except OSError as e:
            LOG.warning("snapshot of %s failed: %s", t["cwd"], e)
    return t


def task_worktree(task_id, cwd):
    """A Git worktree for the task, on a new branch ember/task-<id>, under the
    repository's .claude/worktrees/: every agent works there and the main
    folder stays as it was. Refuses outside a Git repository."""
    top = (git_out(cwd, "rev-parse", "--show-toplevel") or "").strip()
    if not top:
        raise ValueError("a worktree needs a Git repository: this folder is not one")
    path = Path(top) / ".claude" / "worktrees" / f"task-{task_id}"
    # the repository's own hooks and smudge filters never run (an agent could have written them)
    r = subprocess.run([shutil.which("git", path=login_path()) or "git", *GIT_SAFE_CONFIG,
                        "-c", "core.hooksPath=" + os.devnull, *git_review_filters(top), "-C", top, "worktree", "add",
                        "-q", "-b", f"ember/task-{task_id}", str(path)],
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, **NO_WINDOW)
    if r.returncode != 0:
        raise ValueError("could not create the worktree: " + (r.stderr.strip().splitlines() or ["git failed"])[-1])
    return str(path.resolve())


def tasks_view():
    """Tasks with what is derived: plan progress and whether one needs you."""
    waiting = {pid: p.waiting() for pid, p in PROVIDERS.items()}
    out = []
    for t in tasks_load():
        v = dict(t)
        v["roles"] = task_roles(t)
        v["queued"] = [dict(x, text=x["text"][:200]) for x in TURNS.get(t["id"], [])]
        try:
            pr = plan_read(t.get("worktree") or t["cwd"], t.get("plan"))
            v["plan_progress"] = {"done": pr["done"], "total": pr["total"], "file": pr["file"]}
        except (ValueError, OSError):
            v["plan_progress"] = None
        # Codex approvals are known here; Claude Code's "waiting" comes from its
        # hook events, which the page already has (EV.sess) and adds itself
        v["attention"] = [{"provider": r["provider"], "id": r["id"], "why": "approval"}
                          for r in t["sessions"] if r["id"] in waiting.get(r["provider"], ())]
        # an agent's editing run waits for the person's Allow (the Desk's docket)
        v["attention"] += [{"provider": r["agent"], "id": r["id"], "why": "allow"}
                           for r in list(RUNS.values()) if r["task"] == t["id"] and r["status"] == "asking"]
        try:
            entries = thread_read(t["id"])
        except ValueError:
            entries = []
        v["thread_chat"] = any(e.get("kind") == "message" for e in entries)
        v["review_ready"] = review_ready(t["id"], entries)
        v["redrawn"] = redrawn_outputs(t.get("worktree") or t["cwd"])
        # the person's last word here (a message, steer or verdict; "touched" = one sent straight to the
        # session), else its creation: newest first (2026-12-02)
        # ponytail: typing in the session's own terminal tab does not move its task
        v["touched"] = max([t.get("created") or 0, t.get("touched") or 0] + [e.get("ts") or 0 for e in entries
                                                       if e.get("from") == "you" or e.get("by") == "you"])
        out.append(v)
    out.sort(key=lambda v: -v["touched"])          # stable: ties keep the file's order
    return out


def review_ready(task_id, entries=None):
    """The last verdict of a review loop, when the person has not answered it since (accept or
    changes): the Desk lists it as a decision waiting. None otherwise."""
    if entries is None:
        try:
            entries = thread_read(task_id)
        except ValueError:
            return None
    for e in reversed(entries):
        if e.get("kind") != "verdict":
            continue
        if e.get("by") == "you" or not e.get("loop"):
            return None
        return {"verdict": e.get("verdict"), "run": e.get("run"), "revision": e.get("revision"), "ts": e.get("ts")}
    return None


REDRAWN_CACHE = {}                           # folder -> (when, result); ponytail: 30 s, a walk per /api/tasks is costly


def redrawn_outputs(top, ttl=30):
    """Figures and PDFs redrawn since their pinned comments were saved (review_read's "stale"),
    for the Desk. Only files newer than their .review/*.json are hashed."""
    hit = REDRAWN_CACHE.get(top)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    out = []
    for f in review_files(top):
        img = f.parent.parent / f.name[:-len(".json")]
        try:
            if img.stat().st_mtime <= f.stat().st_mtime:
                continue
            if review_read(str(img))["stale"]:
                out.append(str(img))
        except (OSError, ValueError):
            continue
    REDRAWN_CACHE[top] = (time.time(), out)
    return out


# ---------------------------------------------------------------- codex
# One App Server child for the whole Ember server (codex_client.py). It is
# started on first use, so people without Codex never run it.
CODEX = None


def codex_bin():
    """Codex's CLI: CODEX_BIN, the login shell's PATH (an app opened from the
    Finder has a minimal one, so npm installs are missed), else the copy inside
    the ChatGPT / Codex desktop app."""
    return agent_bin("codex", "CODEX_BIN") or codex_client.find_codex()


def codex():
    global CODEX
    if CODEX is None:
        CODEX = codex_client.AppServer(binary=codex_bin(), env=agent_env())
        CODEX.instructions = lambda: codex_instructions(CODEX)
    return CODEX


# Local models run through a runtime on this computer; Ember names them
# "<runtime>/<model>" (LM Studio's own ids contain a slash: split once).
LOCAL_RUNTIMES = ("ollama", "lmstudio")


def split_local_model(model):
    """"lmstudio/google/gemma-4-12b" -> ("lmstudio", "google/gemma-4-12b");
    a hosted model -> (None, model)."""
    pv, _, mid = str(model or "").partition("/")
    return (pv, mid) if pv in LOCAL_RUNTIMES and mid else (None, model or None)


def codex_instructions(c):
    """(developer instructions, config overrides) for a Codex thread: Ember's
    note added to the person's own developer_instructions, and the Viz folder
    added to their writable roots, never replacing either. Cached 5 minutes."""
    if time.time() - _codex_inst["t"] < 300:
        return _codex_inst["v"]
    try:
        own = c.config()
    except Exception:                       # an older Codex without config/read: Ember's note alone
        own = {}
    dev = "\n\n".join(x for x in (own.get("developer_instructions") or "", agent_note()) if x)
    roots = list((own.get("sandbox_workspace_write") or {}).get("writable_roots") or [])
    if str(VIZ_DIR) not in roots:
        roots.append(str(VIZ_DIR))
    v = (dev, {"sandbox_workspace_write": {"writable_roots": roots}})
    _codex_inst.update(t=time.time(), v=v)
    return v


_codex_inst = {"t": 0, "v": (None, None)}


def task_messages(root, provider, cwd, sid, limit=40):
    """The last plain messages of one session of any agent: [{role, text}]
    with role user | agent | tool. The task view's conversation; the full
    trace stays in the Workspace timeline."""
    p = PROVIDERS.get(provider)
    if p is None:
        raise ValueError("unknown agent")
    return p.messages(root, cwd, sid, limit)


def local_history(source, cursor=None):
    """One page of root conversations from a local provider store."""
    limit = 50
    if source in ("codex", "codex-archive"):
        provider = "codex"
        c = codex()
        if not c.binary:
            return {"sessions": [], "next": None}
        result = c.threads(limit=limit, cursor=cursor, history=True, archived=source == "codex-archive")
        records, next_cursor = result.get("data", []), result.get("nextCursor")
    elif source == "opencode":
        provider = source
        c = opencode()
        if not c.binary:
            return {"sessions": [], "next": None}
        records, next_cursor = c.history(cursor, limit)
    else:
        raise ValueError("unknown history source")

    sessions = []
    for record in records:
        sid = record.get("id", "")
        raw_cwd = record.get("cwd") if provider == "codex" else record.get("directory")
        if not isinstance(raw_cwd, str) or not Path(raw_cwd).is_absolute():
            continue
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", sid):
            continue
        try:
            cwd = str(safe_home_path(raw_cwd))
        except (ValueError, OSError):
            continue
        if provider == "codex":
            title = record.get("name") or record.get("preview")
            model = record.get("model")
            updated = record.get("updatedAt") or record.get("createdAt") or 0
            archived = source == "codex-archive"
        else:
            title = record.get("title")
            model_ref = record.get("model") or {}
            model_provider = model_ref.get("providerID")
            model_id = model_ref.get("id") or model_ref.get("modelID")
            model = f"{model_provider}/{model_id}" if model_provider and model_id else ""
            times = record.get("time") or {}
            updated = (times.get("updated") or times.get("created") or 0) / 1000
            archived = bool(times.get("archived"))
        sessions.append({"id": sid, "provider": provider, "cwd": cwd,
                         "title": str(title or "Untitled conversation")[:180],
                         "model": model or "", "updated": updated, "archived": archived})
    return {"sessions": sessions, "next": next_cursor}


SUBAGENT_LIVE_S = 90                        # a subagent file written this recently counts as running


def task_subagents(root, task_id, limit=60):
    """The subagents Claude Code started in this task's Claude sessions (terminal chats and
    Ember's runs), newest first: type, the task it was given (Claude's own description),
    running/done/stopped, tools, time. `slug`/`session`/`file` open it with /api/subagent.
    ponytail: "running" = written in the last 90 s (Claude Code records no end marker in
    meta.json); reading the parent's tool_result would be exact but parses the whole session."""
    t = task_get(task_id)
    sids = [s["id"] for s in t.get("sessions") or [] if s.get("provider") == "claude"]
    sids += [r["session"] for r in list(RUNS.values()) if r["task"] == task_id and r["agent"] == "claude" and r.get("session")]
    out, now = [], time.time()
    for sid in dict.fromkeys(sids):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(sid or "")):
            continue
        r0 = link_root(root, "claude", sid)
        for cwd in dict.fromkeys(x for x in (t.get("worktree"), t.get("cwd")) if x):
            d = project_dir_for_cwd(r0, cwd)
            if not d or not (d / f"{sid}.jsonl").is_file():
                continue
            for a in subagents_of(d / f"{sid}.jsonl"):
                f = d / sid / "subagents" / a["file"]
                try:
                    meta = json.loads(f.with_name(f.stem + ".meta.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    meta = {}
                st = a.get("stats") or {}
                status = ("stopped" if meta.get("stoppedByUser") else
                          "running" if now - a["mtime"] < SUBAGENT_LIVE_S else "done")
                out.append({"slug": d.name, "session": sid, "file": a["file"], "type": meta.get("agentType") or st.get("type"),
                            "description": meta.get("description") or "", "status": status, "tools": st.get("tools"),
                            "duration": st.get("duration"), "model": st.get("model"), "mtime": a["mtime"]})
            break
    out.sort(key=lambda x: -x["mtime"])
    return out[:limit]


def codex_messages(sid, limit):
    out = []
    for turn in (codex().read(sid)["thread"].get("turns") or []):
        for it in turn.get("items") or []:
            k = it.get("type")
            if k == "userMessage":
                txt = " ".join(c.get("text", "") for c in it.get("content") or [] if c.get("type") == "text")
                out.append({"role": "user", "text": txt})
            elif k == "agentMessage":
                out.append({"role": "agent", "text": it.get("text") or ""})
            elif k == "commandExecution":
                out.append({"role": "tool", "text": f"ran {it.get('command')} ({it.get('status')})"})
            elif k == "fileChange":
                out.append({"role": "tool", "text": f"changed {len(it.get('changes') or [])} file(s)"})
    return out[-limit:]


def claude_messages(root, cwd, sid, limit):
    out = []
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(sid or "")):
        raise ValueError("bad session id")
    root = link_root(root, "claude", sid)
    d = project_dir_for_cwd(root, cwd) if cwd else None
    f = d / f"{sid}.jsonl" if d else None
    if not f or not f.is_file():
        return []
    for line in tail_lines(f, 512 * 1024):
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("isSidechain") or o.get("isMeta") or o.get("type") not in ("user", "assistant"):
            continue
        c = (o.get("message") or {}).get("content")
        blocks = [{"type": "text", "text": c}] if isinstance(c, str) else c if isinstance(c, list) else []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text", "").strip() and not b["text"].startswith("<"):
                out.append({"role": "user" if o["type"] == "user" else "agent", "text": b["text"]})
            elif b.get("type") == "tool_use":
                out.append({"role": "tool", "text": f"{b.get('name')}: {tool_brief(b.get('name'), b.get('input'))}"})
    return out[-limit:]




class Provider:
    """What Ember needs from a coding agent, the same for each: its name,
    whether it is installed, one session's plain messages, and which of its
    sessions wait for the person. Claude Code also launches and resumes in a
    terminal (claude_argv); Codex and OpenCode run through their own servers
    (codex_client.py, opencode_client.py). Pi is a terminal only (pi_argv)."""

    def __init__(self, name, found, messages, waiting):
        self.name, self.found, self.messages, self.waiting = name, found, messages, waiting


PROVIDERS = {
    "claude": Provider("Claude Code", lambda: bool(find_claude()),
                       lambda root, cwd, sid, limit: claude_messages(root, cwd, sid, limit),
                       lambda: set()),       # its "waiting" comes from hook events, on the page (EV.sess)
    "codex": Provider("Codex", lambda: bool(codex_bin()),
                      lambda root, cwd, sid, limit: codex_messages(sid, limit),
                      lambda: {a["threadId"] for a in CODEX.pending.values()} if CODEX else set()),
    "opencode": Provider("OpenCode", lambda: bool(opencode().binary),
                         lambda root, cwd, sid, limit: opencode_messages(cwd, sid, limit),
                         lambda: {a["sessionID"] for a in OPENCODE.pending.values()} if OPENCODE else set()),
}
TASK_PROVIDERS = tuple(PROVIDERS)


# ---------------------------------------------------------------- runs: any agent, councils
# A run = one agent (claude | codex | opencode) with one model on one prompt, in a
# task's folder, read-only or allowed to edit. The person starts runs from the
# composer (To:, @mentions, a council); agents start them through ember_mcp.py.
# Each task keeps a thread log (threads/<task>.jsonl): your messages, the runs that
# answered (agent, model, where inference runs, mode, who launched them, the exact
# prompt and the context Ember attached), their replies and how they ended. Replies
# are recorded here, so the thread is complete whether or not a page was watching.
THREADS_DIR = APP_DIR / "threads"
RUN_TOKEN = secrets.token_hex(24)          # ember_mcp.py's token: /api/mcp/* only
_CALLER_KEY = secrets.token_bytes(32)      # never given to an agent: signs (task, caller) for each MCP server


def caller_sig(task_id, caller):
    import hmac
    return hmac.new(_CALLER_KEY, f"{task_id}|{caller}".encode(), hashlib.sha256).hexdigest()
RUNS = {}                                  # run id -> live state (this server's lifetime)
RUNS_COND = threading.Condition()
RUNS_SEQ = [0]                             # shared clock for thread and run changes
RUNS_TASK_SEQ = {}                          # task id -> last change on that clock
RUNS_ALL_SEQ = [0]                         # last change without a task, visible to every poll
AGENT_RUN_LIMIT = 3                        # runs started by agents, at once
RUN_AGENTS = ("claude", "codex", "opencode")
CLAUDE_RUNS = None
COUNCILS = {}                              # council id -> {task, question, members, chair, chair_run}


def claude_runs():
    """Headless Claude Code runs (claude_client.py), started on first use."""
    global CLAUDE_RUNS
    if CLAUDE_RUNS is None:
        import claude_client                # ponytail: imported late; only runs need it
        CLAUDE_RUNS = claude_client.Runs(binary=find_claude(), env=agent_env())
    return CLAUDE_RUNS


def task_get(task_id):
    t = next((x for x in tasks_load() if x["id"] == task_id), None)
    if t is None:
        raise ValueError("no such task")
    return t


def thread_file(task_id):
    if not re.fullmatch(r"[0-9a-f]{12}", str(task_id or "")):
        raise ValueError("bad task id")
    return THREADS_DIR / f"{task_id}.jsonl"


def runs_bump(task=None):
    with RUNS_COND:
        RUNS_SEQ[0] += 1
        if task is None:
            RUNS_ALL_SEQ[0] = RUNS_SEQ[0]
        else:
            RUNS_TASK_SEQ[task] = RUNS_SEQ[0]
        RUNS_COND.notify_all()


def thread_add(task_id, entry):
    entry = {"id": uuid.uuid4().hex[:12], "ts": time.time(), **entry}
    f = thread_file(task_id)
    f.parent.mkdir(parents=True, exist_ok=True)
    with RUNS_COND:
        with open(f, "a", encoding="utf-8") as h:
            h.write(json.dumps(entry) + "\n")
        runs_bump(task_id)
    return entry


def thread_read(task_id):
    try:
        lines = thread_file(task_id).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass                            # a line cut by a crash: the rest stays readable
    return out


def run_where(agent, model, cwd=None):
    """"local" | "hosted" | None (not known): where this model's inference runs."""
    if agent == "claude":
        return "hosted"
    runtime, mid = split_local_model(model)
    if runtime:
        return "local"
    if agent == "codex":
        return "hosted"                     # Codex's own models (local ones are "<runtime>/…")
    pv, _, m = str(model or "").partition("/")
    if not m:
        return None                         # OpenCode's default model: not known before it answers
    try:
        return opencode().where(cwd or str(Path.home()), pv, m)
    except Exception:
        return None


def run_public(r):
    """What the page and ember_mcp.py see of a run."""
    keys = ("id", "task", "agent", "model", "where", "mode", "by", "council", "role", "status", "started",
            "ended", "result", "error", "live", "steps", "session", "usage", "continues", "cwd", "worktree",
            "revision", "loop", "ctx", "limit", "todos", "thinking", "wait", "wait_end")
    out = {k: r.get(k) for k in keys}
    if r.get("status") not in ("running", "asking") and out["steps"]:   # the reply entry has the details
        out["steps"] = [{k: v for k, v in x.items() if k != "detail"} for x in out["steps"]]
    return out


def mcp_config_for(task_id, cwd, caller):
    """The ember MCP server for an agent Ember starts: (claude --mcp-config file,
    codex config entry). Only runs started by the person get it: an agent's run
    cannot launch more (depth 1)."""
    env = {"EMBER_URL": f"http://127.0.0.1:{SERVER_PORT}", "EMBER_RUN_TOKEN": RUN_TOKEN,
           "EMBER_TASK": task_id or "", "EMBER_CWD": cwd or "", "EMBER_CALLER": caller,
           "EMBER_CALLER_SIG": caller_sig(task_id or "", caller)}
    entry = {"command": sys.executable, "args": [str(HERE / "ember_mcp.py")], "env": env}
    if caller == "codex":
        entry["tool_timeout_sec"] = 330      # run_result may wait 300 s (+15 s for the request)
    d = APP_DIR / "mcp"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{caller}-{task_id or 'none'}-{hashlib.sha1(str(cwd).encode()).hexdigest()[:8]}.json"
    f.write_text(json.dumps({"mcpServers": {"ember": entry}}))
    try:
        os.chmod(f, 0o600)                  # it holds the run token
    except OSError:
        pass
    return f, entry


def run_prompt_note(r):
    """The context Ember attaches, recorded as sent."""
    bits = []
    if r["mode"] == "read":
        bits.append("Read-only: do not change any file; answer from what you read.")
    if r.get("by") not in (None, "you"):
        bits.append(f"This request comes from {tkname(r['by'])}, another agent working with the person in Ember. "
                    "Answer it directly; the person reads the exchange. Work from these instructions only. "
                    "End with a summary of at most 10 lines: what you did, which files, what is left.")
    return " ".join(bits)


# A task's roles (Pierre, 2026-11-27): the lead talks with the person and dispatches; implementers get
# the lead's brief only; the reviewer gets brief + diff only; any agent and model for each.
ROLE_DEFAULTS = {"lead": {"agent": "claude", "model": ""}, "reviewer": {"agent": "codex", "model": ""}}


def role_pick(x):
    if not isinstance(x, dict) or x.get("agent") not in ("claude", "codex", "opencode"):
        raise ValueError("a role needs an agent: claude, codex or opencode")
    m = str(x.get("model") or "")
    if m and not AGENT_MODEL_RE.fullmatch(m):
        raise ValueError("bad model name")
    return {"agent": x["agent"], "model": m}


def task_roles(t):
    r = t.get("roles") or {}
    return {"lead": r.get("lead") or dict(ROLE_DEFAULTS["lead"]),
            "reviewer": r.get("reviewer") or dict(ROLE_DEFAULTS["reviewer"]),
            "implementers": list(r.get("implementers") or [])}


def tkname(agent):
    return {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode"}.get(agent, agent)


THREAD_CONTEXT_MAX = 8000                   # characters of the task's conversation attached to a run
THREAD_LINE_SHORT = 200                     # over the cap, older lines are cut to this, oldest first


def reply_digest(e):
    """Keep an unfinished run's last words distinct from a completed answer."""
    who = tkname(e.get("agent")) + (f" ({e['model']})" if e.get("model") else "")
    status = str(e.get("status") or "unknown")
    error = " ".join(str(e.get("error") or "").split())[:200]
    line = f"{who} did not finish ({status}{': ' + error if error else ''})."
    steps = e.get("steps") or []
    files, commands = [], []
    for s in steps:
        kind = str(s.get("kind") or "").lower()
        if kind in ("files", "edit", "write", "multiedit", "patch", "apply_patch"):
            paths = s.get("paths") or ([s["path"]] if s.get("path") else
                                       (s.get("text") or "").split(", ") if kind == "files" else [])
            for path in paths:
                if path and path not in files:
                    files.append(path)
        if kind in ("command", "bash") and s.get("text"):
            command = " ".join(s["text"].split())
            command = command[4:] if command.startswith("ran ") else command
            commands.append(f"`{command}`" + (" (failed)" if s.get("status") in ("error", "failed") else ""))
    parts = []
    if files:
        parts.append("edited " + ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else ""))
    if commands:
        parts.append("ran " + ", ".join(commands[-3:]))
    if steps:
        parts.append(f"{len(steps)} steps")
    if parts:
        line += " Before it stopped it: " + "; ".join(parts) + "."
    if e.get("text"):
        line += ' Its last words: "' + " ".join(str(e["text"])[-300:].split()) + '"'
    return line


def thread_context(task_id, prompt, after=None, before=None):
    """The task's conversation so far, as text for the next run, so every agent works in one
    conversation: your messages, every agent's answers, verdicts, hand-overs and checks.
    `after` (a run id): only what came after that run's reply (its session already has the rest).
    `before` (a council id): only what preceded that council's start, so a member never reads
    another member's answer (a fast one replies before a slow one starts).
    The message being sent now is left out (it is the
    prompt). Newest kept when over the cap."""
    entries = thread_read(task_id)
    if before:                              # a council member: nothing since the council began
        i = next((n for n, e in enumerate(entries) if e.get("kind") == "council" and e.get("council") == before), None)
        if i is not None:
            entries = entries[:i]
    if after:   # from that run's start, minus its own reply: the reply can land after the next message
        i = next((n for n, e in enumerate(entries) if e.get("kind") == "run" and e.get("run") == after), None)
        rest = entries[i + 1:] if i is not None else entries
        answered = any(e.get("kind") == "reply" and e.get("run") == after and e.get("status") == "done" for e in rest)
        entries = [e for e in rest
                   if not (e.get("kind") == "reply" and e.get("run") == after)
                   and not (answered and e.get("steer") == after)]   # sent into that run and it answered: its session has it
    while entries and entries[-1].get("kind") in ("council", "loop"):
        entries = entries[:-1]              # the council/loop start
    k = next((n for n in range(len(entries) - 1, -1, -1) if entries[n].get("kind") == "message"
              and (entries[n].get("text") or "").strip() == prompt), None)
    if k is not None:                       # the message that is this prompt (not last for a later turn)
        entries = entries[:k] + entries[k + 1:]
    lines = []
    for e in entries:
        k = e.get("kind")
        if k == "message":
            lines.append(f"You (the person): {(e.get('text') or '').strip()}")
        elif k == "reply" and e.get("status") == "waiting" and e.get("wait"):
            wait = e["wait"]
            reset = time.strftime("%a %H:%M %Z", time.localtime(wait["until"] - wait_grace(wait.get("type"))))
            lines.append(f"{tkname(e.get('agent'))} is waiting for its usage limit to reset at {reset}.")
        elif k == "reply" and e.get("status") not in (None, "done"):
            lines.append(reply_digest(e))
        elif k == "reply" and (e.get("text") or e.get("error")):
            who = tkname(e.get("agent")) + (f" ({e['model']})" if e.get("model") else "")
            lines.append(f"{who}: {(e.get('text') or 'failed: ' + str(e.get('error'))).strip()[:6000]}")
        elif k == "verdict":
            lines.append(f"[review verdict on {str(e.get('revision') or e.get('rev') or '')[:10]}: {e.get('verdict')}]")
        elif k == "handoff":
            lines.append(f"[{tkname(e.get('from'))} asked {tkname(e.get('to'))} for a change: {e.get('text') or ''}]")
        elif k == "check":
            lines.append(f"[Ember ran `{e.get('command')}`: exit {e.get('exit')}]")
        elif k == "note" and e.get("text"):
            lines.append(f"[{e['text']}]")
    text = "\n\n".join(lines)
    if not text:
        return ""
    for n in range(len(lines)):             # over the cap: shorten the oldest lines first, keep the newest whole
        if len(text) <= THREAD_CONTEXT_MAX or n >= len(lines) - 1:
            break
        if len(lines[n]) > THREAD_LINE_SHORT:
            lines[n] = lines[n][:THREAD_LINE_SHORT].rstrip() + " …"
            text = "\n\n".join(lines)
    if len(text) > THREAD_CONTEXT_MAX:
        text = "…(earlier part left out)\n\n" + text[-THREAD_CONTEXT_MAX:]
    return ("This task is one conversation between the person and several agents. "
            "What was said before this message:\n\n" + text)


FRESH_HANDOFF_MAX = 15000


def handoff_note(task_id, agent, prompt=""):
    """Carry recent task state into a new session without asking a model to summarize it."""
    t = task_get(task_id)
    entries = thread_read(task_id)
    last = next((e for e in reversed(entries) if e.get("kind") == "reply" and e.get("agent") == agent), {})
    live = RUNS.get(last.get("run")) or {}
    todos = last.get("todos") or live.get("todos") or []
    where = t.get("worktree") or t["cwd"]
    try:
        diff = git_diff(where)
        if not diff.get("git"):
            diff = folder_diff(task_id, where)
    except (ValueError, OSError):
        diff = {"files": []}
    parts = ["Hand-off for a fresh session", "## Brief\n" + (t.get("brief") or t.get("title") or ""),
             "## Conversation\n" + thread_context(task_id, prompt),
             "## Changed files\n" + "\n".join("- " + f["path"] for f in diff.get("files", [])),
             "## To-dos\n" + json.dumps(todos, ensure_ascii=False)]
    if last.get("status") == "failed":
        parts.append("## Last failure\n" + reply_digest(last))
    note = "\n\n".join(parts)
    # ponytail: keep the newest material when the accumulated hand-off exceeds its budget.
    return note if len(note) <= FRESH_HANDOFF_MAX else "…(earlier hand-off omitted)\n" + note[-(FRESH_HANDOFF_MAX - 28):]


def same_model(agent, want, prev_model, prev_ran, default_ran):
    """Whether a run on `want` continues an earlier one on `prev_model` (which reported `prev_ran`).
    Claude only, aliases count: "opus" continues a run that reported claude-opus-…, and "" (the
    default) one whose reported model is what the task's default runs reported. Codex and OpenCode
    names stay exact ("gpt-6" is not "gpt-6.2-sol")."""
    if want == prev_model:
        return True
    if agent != "claude" or not prev_ran:
        return False
    if want:
        return want.lower() in prev_ran.lower()
    return bool(default_ran) and prev_ran == default_ran


def session_to_continue(task_id, agent, model, mode, cwd, by, role, from_run=None):
    """The newest earlier run whose agent session this one continues, from the task's saved thread (so
    an Ember restart keeps it): same agent and model, folder, role, and started by the person or not
    alike, or pin the search to the run that hit a limit. The mode may differ (a read-only follow-up
    to an editing run or the reverse: one conversation, and Codex gets the turn's sandbox). A Claude
    session whose transcript is gone starts fresh."""
    entries = thread_read(task_id)
    sessions = {e.get("run"): e.get("session") for e in entries if e.get("kind") == "session"}
    ran = {e.get("run"): e.get("ran_model") for e in entries if e.get("kind") == "reply"}
    default_ran = next((ran.get(e.get("run")) for e in reversed(entries) if e.get("kind") == "run"
                        and e.get("agent") == agent and not e.get("model") and ran.get(e.get("run"))), None)
    for e in reversed(entries):
        rid = e.get("run")
        if (e.get("kind") != "run" or e.get("agent") != agent or (rid != from_run if from_run else e.get("council"))
                or e.get("cwd") != cwd or (e.get("by") == "you") != (by == "you") or e.get("role") != role
                or not sessions.get(rid) or not same_model(agent, model, e.get("model") or "", ran.get(rid), default_ran)):
            continue
        live = RUNS.get(rid)
        if live and live["status"] in ("running", "asking"):
            continue                        # still answering: not a session to write into
        if agent == "claude":
            pdir = project_dir_for_cwd(CLAUDE_ROOT, cwd)
            if not pdir or not (pdir / f"{sessions[rid]}.jsonl").is_file():
                return None                 # its transcript is gone: a fresh session, with the whole chat
        return {"id": rid, "session": sessions[rid], "restored": live is None, "mode": e.get("mode"),
                "ran_model": ran.get(rid)}
    return None


def start_run(task_id, agent, prompt, model="", mode="read", by="you", council=None, role=None,
              context="", continue_run=True, cwd=None, approved=False, loop=None, revision=None, turn=None,
              replaces=None, fresh=False):
    """Start (or continue) one run on a task and return its public state. The
    agent's own session continues when the same agent and model answered in this
    task before (council members and chairs always start fresh). What it is told of
    the chat depends on its role: the person's own runs (the lead, or whoever was
    addressed) get the chat so far; a run another agent asked for (an implementer)
    gets that agent's brief only; a reviewer gets the brief and the diff; a council
    member gets the question, what was said before the council and the map of its folder (never
    another member's answer). `turn`: the queued turn this run is (send_turns)."""
    t = task_get(task_id)
    if agent not in RUN_AGENTS:
        raise ValueError("unknown agent")
    if mode not in ("read", "edit"):
        raise ValueError("mode is read or edit")
    model = str(model or "")
    if model and not AGENT_MODEL_RE.fullmatch(model):
        raise ValueError("bad model name")
    prompt = str(prompt or "").strip()
    if not prompt:
        raise ValueError("an empty prompt")
    cwd = cwd or t.get("worktree") or t["cwd"]
    if role is None and by != "you":
        role = "implementer"
    with RUNS_COND:
        if by != "you" and sum(1 for r in RUNS.values() if r["by"] != "you" and r["status"] == "running") >= AGENT_RUN_LIMIT:
            raise RuntimeError(f"at most {AGENT_RUN_LIMIT} runs started by agents at once: wait for one to finish")
    prev = (session_to_continue(task_id, agent, model, mode, cwd, by, role, replaces)
            if continue_run and (not council or replaces) else None)
    if continue_run and replaces and prev is None:
        raise ValueError("the waiting run's original session is unavailable")
    rid = uuid.uuid4().hex[:12]
    r = {"id": rid, "task": task_id, "agent": agent, "model": model, "where": run_where(agent, model, cwd),
         "mode": mode, "by": by, "council": council, "role": role, "status": "running", "started": time.time(),
         "ended": None, "result": None, "error": None, "live": "", "steps": [], "session": prev and prev["session"],
         "usage": None, "continues": prev and prev["id"], "continues_mode": prev and prev.get("mode"),
         "cwd": cwd, "prompt": prompt, "context": context,
         "base_context": context, "restored": bool(prev and prev.get("restored"))}
    if prev and replaces:
        r["wait_resume"] = True
        r["resume_model"] = prev.get("ran_model")
    if loop:                                # set before the run starts: a fast agent can end before start_run returns
        r["loop"] = loop
    if revision:
        r["revision"] = revision
    if turn:
        r["qturn"] = turn
    if role is None and not council and not fresh:  # one conversation, for the person's own runs only
        convo = thread_context(task_id, prompt, after=prev and prev["id"])
        if prev is None:                    # a fresh session knows nothing of the folder: Ember's map of it
            convo = "\n\n".join(x for x in (convo, project_map(cwd, task_id)) if x)
        r["context"] = context = "\n\n".join(x for x in (context, convo) if x)
    elif council and role == "member" and not prev:  # the exchange before the council (members' answers come after
        convo = thread_context(task_id, prompt, before=council)   # it and are left out), and the map of its folder
        r["context"] = context = "\n\n".join(x for x in (context, convo, project_map(cwd, task_id)) if x)
    note = run_prompt_note(r)
    r["sent"] = "\n\n".join(x for x in (context, note, prompt) if x)
    if by != "you" and mode == "edit" and not approved:
        r["status"] = "asking"              # an agent asked to edit: the person decides first
    r["launching"] = True                   # Stop waits for the agent's handle (run_launch)
    with RUNS_COND:
        RUNS[rid] = r
    try:
        thread_add(task_id, {"kind": "run", "run": rid, "agent": agent, "model": model, "where": r["where"],
                         "mode": mode, "by": by, "council": council, "role": role, "prompt": prompt,
                         "context": context, "sent": r["sent"], "cwd": cwd, "continues": r["continues"],
                         "status": r["status"], "turn": turn, **({"fresh": True} if fresh else {})})
    except Exception:
        with RUNS_COND:
            RUNS.pop(rid, None)
        raise
    if replaces and council in COUNCILS:    # the chair should read the continuation, even if it finishes at once
        c = COUNCILS[council]
        c["members"] = [rid if x == replaces else x for x in c["members"]]
        if c["chair_run"] == replaces:
            c["chair_run"] = rid
    if r["status"] == "asking":
        r.pop("launching", None)
        return run_public(r)
    run_launch(r)
    return run_public(r)


# The person's turns in a task go one at a time (Pierre, 2026-11-27): "@claude @codex" → Claude
# answers, then Codex having read it; a message sent while a turn runs waits for it. Councils and
# review loops keep their own pace. In memory: a restart drops what still waits (it is said so).
TURNS = {}                                  # task id → [{id, agent, model, mode, text}]
TURNS_LOCK = threading.RLock()              # re-entered when a run fails at once and run_end starts the next


def send_turns(task_id, text, targets):
    """The person's message to one or more agents: queue one turn per target, start what can start."""
    task_id = task_get(task_id)["id"]
    text = str(text or "").strip()
    if not text:
        raise ValueError("an empty message")
    new = []
    for x in targets:
        if x.get("agent") not in RUN_AGENTS:
            raise ValueError("unknown agent")
        new.append({"id": uuid.uuid4().hex[:8], "agent": x["agent"], "model": str(x.get("model") or ""),
                    "mode": x.get("mode") if x.get("mode") in ("read", "edit") else "read", "text": text,
                    "fresh": x.get("fresh") is True})
    with TURNS_LOCK:
        TURNS.setdefault(task_id, []).extend(new)
        turns_next(task_id)
        waiting = [x for x in new if x in TURNS.get(task_id, [])]
    for x in waiting:
        thread_add(task_id, {"kind": "queued", "turn": x["id"], "agent": x["agent"], "model": x["model"]})
    return {"turns": [x["id"] for x in new], "queued": [x["id"] for x in waiting]}


def person_busy(task_id):
    return any(r["task"] == task_id and r["by"] == "you" and (r["status"] in ("running", "asking") or r.get("ending"))
               and not r.get("council") and not r.get("loop") for r in list(RUNS.values()))


def turns_next(task_id):
    """Start the task's next waiting turn when none of the person's turns runs."""
    with TURNS_LOCK:
        q = TURNS.get(task_id)
        while q and not person_busy(task_id) and not task_paused(task_id):
            x = q.pop(0)
            try:
                fresh = x.get("fresh", False)
                context = handoff_note(task_id, x["agent"], x["text"]) if fresh else ""
                if fresh:
                    last = next((e for e in reversed(thread_read(task_id)) if e.get("kind") == "reply"
                                 and e.get("agent") == x["agent"]), {})
                    size = (last.get("ctx") or {}).get("context") or 0
                    name = {"claude": "Claude", "codex": "Codex", "opencode": "OpenCode"}[x["agent"]]
                start_run(task_id, x["agent"], x["text"], model=x["model"], mode=x["mode"], turn=x["id"],
                          continue_run=not fresh, context=context, fresh=fresh)
                if fresh:
                    thread_add(task_id, {"kind": "note", "text": f"Started a fresh {name} session with a hand-off note (the old one carried {round(size / 1000)}k)"})
            except (ValueError, RuntimeError, OSError) as e:
                thread_add(task_id, {"kind": "note", "turn": x["id"],
                                     "text": f"{tkname(x['agent'])} could not start: {e}"})


def turn_cancel(task_id, turn):
    if turn == "*":                         # Stop: nothing that waits starts after it
        with TURNS_LOCK:
            gone, TURNS[task_id] = TURNS.get(task_id, []), []
        for x in gone:
            thread_add(task_id, {"kind": "unqueued", "turn": x["id"]})
        return
    with TURNS_LOCK:
        q = TURNS.get(task_id) or []
        hit = next((x for x in q if x["id"] == turn), None)
        if not hit:
            raise ValueError("that message is no longer waiting")
        q.remove(hit)
    thread_add(task_id, {"kind": "unqueued", "turn": turn})


def turns_after_run(r):
    turns_next(r["task"])


def run_fresh(r, why):
    """Once: the same run in a new agent session, with the whole conversation, when the session saved
    before an Ember restart would not continue (its transcript or thread is gone)."""
    r.update(session=None, continues=None, restored=False, steps=[], live="", handle=None, launching=True)
    convo = thread_context(r["task"], r["prompt"]) if r.get("role") is None else ""
    if r.get("role") is None:               # fresh again: the map of the folder too
        convo = "\n\n".join(x for x in (convo, project_map(r["cwd"], r["task"])) if x)
    r["context"] = "\n\n".join(x for x in (r.get("base_context") or "", convo) if x)
    r["sent"] = "\n\n".join(x for x in (r["context"], run_prompt_note(r), r["prompt"]) if x)
    thread_add(r["task"], {"kind": "note", "run": r["id"],
                           "text": f"{tkname(r['agent'])} could not continue its earlier session ({str(why)[:200]}); "
                                   "it starts a new one with the conversation so far."})
    run_launch(r)


def run_launch(r):
    """Hand the run to its agent, then follow it on a thread of its own."""
    try:
        if r["agent"] == "codex":
            c = codex()
            if not c.alive():
                c.start()
            dev, cfg = codex_instructions(c)
            cfg = json.loads(json.dumps(cfg or {}))
            if r["by"] == "you":
                cfg.setdefault("mcp_servers", {})["ember"] = mcp_config_for(r["task"], r["cwd"], "codex")[1]
            r["seq0"] = c.seq
            if r["session"]:
                # the same conversation in the other mode: this turn (and the next) get the new sandbox
                other = ({"read": "read-only", "edit": "workspace-write"}[r["mode"]]
                         if r.get("continues_mode") and r["continues_mode"] != r["mode"] else None)
                try:
                    r["turn"] = c.send(r["session"], r["sent"], sandbox=other)["id"]
                except codex_client.RpcError as e:
                    if not other or r.get("wait_resume"):
                        raise
                    return run_fresh(r, f"Codex would not let the session change mode: {e}")
            else:
                runtime, mid = split_local_model(r["model"])
                out = c.start_thread(r["cwd"], r["sent"], model=mid, provider=runtime, developer=dev, config=cfg,
                                     sandbox="read-only" if r["mode"] == "read" else "workspace-write")
                r["session"], r["turn"] = out["thread"]["id"], out["turn"]["id"]
        elif r["agent"] == "opencode":
            c = opencode()
            c.refresh()
            c.start()
            if "ran_model" not in r:        # name the model, so the load check and the run are the same one
                r["ran_model"] = r.get("resume_model") or r["model"] or opencode_default(c, r["cwd"])
            if not r.get("loaded"):         # an LM Studio model not in memory: load it first, off this thread
                mid = lmstudio_unloaded(r["ran_model"])
                if mid:
                    r["live"] = f"Loading {mid} in LM Studio…"
                    threading.Thread(target=lmstudio_then_launch, args=(r, mid), daemon=True).start()
                    return
            r["seq0"] = c.seq
            if not r["session"]:
                r["session"] = c.create(r["cwd"], title=r["prompt"].split("\n")[0][:80])["id"]
            c.prompt(r["session"], r["cwd"], r["sent"], model=r["ran_model"] or None, system=agent_note(local=False),
                     agent="plan" if r["mode"] == "read" else "build")
        else:
            cr = claude_runs()
            mcp = mcp_config_for(r["task"], r["cwd"], "claude")[0] if r["by"] == "you" else None
            out = cr.start(r["cwd"], r["sent"], model=r.get("resume_model") or r["model"] or None,
                           mode=r["mode"], resume=r["session"],
                           system=agent_note(), mcp_config=str(mcp) if mcp else None)
            r["handle"], r["session"] = out["id"], out["session"]
    except Exception as e:                  # a run that could not start ends at once, with why
        r.pop("launching", None)
        if r.get("restored") and not r.get("wait_resume"):
            return run_fresh(r, f"{type(e).__name__}: {e}")
        run_end(r, "failed", error=f"{type(e).__name__}: {e}")
        return
    try:                                    # in the thread log: a later run continues it, after a restart too
        thread_add(r["task"], {"kind": "session", "run": r["id"], "agent": r["agent"], "session": str(r["session"])})
    except (OSError, ValueError) as e:
        LOG.warning("session of run %s not recorded: %s", r["id"], e)
    threading.Thread(target=run_follow, args=(r,), daemon=True).start()
    try:
        task_put({"id": r["task"], "link": {"provider": r["agent"], "id": str(r["session"]),
                                            "root": codex().info.get("codexHome") if r["agent"] == "codex" and codex().info else "",
                                            "model": r["model"] or None}})
    except (OSError, ValueError) as e:
        LOG.warning("linking run %s: %s", r["id"], e)
    r.pop("launching", None)
    if r.pop("stop_asked", None):           # Stop came while the agent was starting: now it has a handle
        stop_run(r["id"])
    runs_bump(r["task"])


STEP_DETAIL = 8_000                        # characters in one step
# ponytail: cap each run's file and scan it on demand. Tasks can only be archived;
# their details stay with the thread. Manual deletion has no orphan sweep.
RUN_DETAIL_BYTES = 4 * 1024 * 1024


def clip(text, n=STEP_DETAIL):
    """text cut to n characters, saying how much was left out."""
    text = text if isinstance(text, str) else ""
    return text if len(text) <= n else text[:n].rstrip() + f"\n… [{len(text) - n:,} more characters]"


def udiff(old, new):
    """Unified diff body of two strings, without the ---/+++ header (the step names the file)."""
    return "\n".join(list(difflib.unified_diff(str(old or "").splitlines(), str(new or "").splitlines(),
                                               lineterm="", n=2))[2:])


def stepdetail_file(run_id):
    if not re.fullmatch(r"[0-9a-f]{12}", run_id):
        raise ValueError("bad run id")
    return APP_DIR / "stepdetail" / f"{run_id}.jsonl"


def stepdetail_rows(run_id):
    with stepdetail_file(run_id).open(encoding="utf-8") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue                     # a line cut by a crash


def stepdetail_read(run_id, n):
    for row in stepdetail_rows(run_id):
        if row["n"] == n:
            return {"detail": row["detail"], "fmt": row["fmt"]}
    raise FileNotFoundError("no such step detail")


def give_detail(r, step, text, fmt=""):
    """Keep the text out of the thread and expose it only after the write succeeds."""
    d = clip(text)
    if not d:
        return
    path = stepdetail_file(r["id"])
    line = (json.dumps({"n": step["n"], "fmt": fmt, "detail": d}, ensure_ascii=False) + "\n").encode(
        "utf-8", errors="backslashreplace")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as f:
            if f.tell() + len(line) > RUN_DETAIL_BYTES:
                return
            f.write(line)
    except OSError as e:
        LOG.warning("step detail of run %s not recorded: %s", r["id"], e)
        return
    step["has"] = True


def run_step(r, step, text="", fmt=""):
    r["_step_n"] = step["n"] = r.get("_step_n", 0) + 1
    give_detail(r, step, text, fmt)
    r["steps"].append(step)


def tool_detail(tool, inp, out="", diff=""):
    """(text, fmt) of one tool call, any agent: its diff, else the command or query and its output.

    A read keeps no detail (the path is enough, and a file can be large)."""
    t, inp = str(tool or "").lower(), inp if isinstance(inp, dict) else {}
    if diff:
        return diff, "diff"
    if t in ("edit", "multiedit", "write", "patch", "apply_patch"):
        if t == "write":
            return udiff("", inp.get("content")), "diff"
        if t == "multiedit":
            return "\n".join(udiff(x.get("old_string"), x.get("new_string"))
                             for x in inp.get("edits") or [] if isinstance(x, dict)), "diff"
        old, new = inp.get("old_string", inp.get("oldString")), inp.get("new_string", inp.get("newString"))
        return (udiff(old, new), "diff") if old is not None or new is not None else ("", "")
    if t in ("read", "view", "notebookread", "ls", "list"):
        return "", ""
    head = inp.get("command") or inp.get("pattern") or inp.get("query") or inp.get("url") or ""
    if not head and not out:
        return "", ""
    head = ("$ " if head and t in ("bash", "command", "shell") else "") + str(head)
    return (head + ("\n" + out if out else "")).strip(), ""


def step_path(inp):
    """The file a tool call names, if any (Claude: file_path; OpenCode: filePath)."""
    inp = inp if isinstance(inp, dict) else {}
    v = inp.get("file_path") or inp.get("filePath") or inp.get("notebook_path")     # not "path": a search's folder
    return v if isinstance(v, str) and v else None


def tool_input(inp):
    """A claude/tool event's input as a dict: Claude Code sends one; text, should its JSON ever come unparsed."""
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except ValueError:
            return {}
    return inp if isinstance(inp, dict) else {}


def todo_list(items, key, statuses=None):
    """An agent's to-do list as the page shows it: [{"text", "status"}], each item's text under its own
    key (Claude: content, Codex: step, OpenCode: content); statuses renamed (Codex's inProgress)."""
    out = []
    for x in items if isinstance(items, list) else []:
        if isinstance(x, dict) and isinstance(x.get(key), str) and x[key]:
            s = x.get("status")
            s = (statuses or {}).get(s, s) if isinstance(s, str) else None
            if s in ("pending", "in_progress", "completed", "cancelled"):
                out.append({"text": x[key], "status": s})
    return out


def item_chars(it):
    """The text a Codex reasoning item carries, in whichever field it is (summary: text or blocks; content)."""
    def flat(x):
        if isinstance(x, str):
            return x
        if isinstance(x, list):
            return "".join(flat(v) for v in x)
        if isinstance(x, dict):               # a block: its text, or the same fields one level down
            return "".join(flat(v) for k, v in x.items() if k in ("text", "summary", "content"))
        return ""
    return flat([it.get(k) for k in ("text", "summary", "content")])


def run_follow(r):
    """Follow one run to its end: live text and steps for the page, then the reply."""
    try:
        if r["agent"] == "codex":
            c, since = codex(), r["seq0"]
            began = {}                      # item id -> when Codex started it (step times)
            while r["status"] == "running":
                d = c.events_since(since, thread=r["session"], wait=10)
                since = d["seq"]
                for e in d["events"]:
                    p = e["params"]
                    if e["method"] == "item/agentMessage/delta":
                        r["live"] += p.get("delta") or ""
                    elif e["method"] == "item/started":
                        began[(p.get("item") or {}).get("id")] = e.get("t") or time.time()
                    elif e["method"] == "item/completed":
                        it = p.get("item") or {}
                        t1 = e.get("t") or time.time()
                        times = {"ts": began.pop(it.get("id"), t1), "done": t1}
                        if it.get("type") == "commandExecution":
                            out = it.get("aggregatedOutput") or ""
                            if it.get("exitCode") not in (None, 0):
                                out += f"\n[exit {it['exitCode']}]"
                            run_step(r, {"kind": "command", "text": f"ran {it.get('command')}",
                                         "status": it.get("status"), **times}, f"$ {it.get('command')}\n{out}".strip())
                        elif it.get("type") == "fileChange":
                            ch = [x for x in it.get("changes") or [] if isinstance(x, dict)]
                            # text stays "a, b": export_runs splits it to list the files
                            st = {"kind": "files", "text": ", ".join(x.get("path", "") for x in ch),
                                  "status": it.get("status"), "paths": [x.get("path", "") for x in ch], **times}
                            run_step(r, st, "\n".join(
                                f"@@ {x.get('path')} @@\n{x.get('diff')}" for x in ch if x.get("diff")), "diff")
                        elif it.get("type") == "reasoning":     # counted, never shown: ≈ 4 characters a token
                            r["thinking"] = r.get("thinking", 0) + len(item_chars(it)) // 4
                    elif e["method"] == "turn/plan/updated" and p.get("turnId") in (r.get("turn"), None):
                        # Its plan: the latest list for this turn replaces the one before.
                        r["todos"] = todo_list(p.get("plan"), "step", {"inProgress": "in_progress"})
                    elif e["method"] == "turn/completed" and (p.get("turn") or {}).get("id") in (r.get("turn"), None):
                        turn = p.get("turn") or {}
                        failed = turn.get("status") == "failed"
                        err = turn.get("error") or {}
                        r["codex_error"] = err.get("codexErrorInfo")
                        texts = [i.get("text") or "" for i in turn.get("items") or [] if i.get("type") == "agentMessage"]
                        if not texts and not (failed and r["codex_error"] in CODEX_LIMIT_ERRORS):
                            # The notification may carry no items: read the thread.
                            turns = (c.read(r["session"])["thread"].get("turns") or [])
                            texts = [i.get("text") or "" for i in (turns[-1].get("items") if turns else []) or []
                                     if i.get("type") == "agentMessage"]
                        return run_end(r, "failed" if failed else "done", result="\n\n".join(texts) or r["live"],
                                       error=err.get("message") if failed else None)
                    elif e["method"] == "thread/tokenUsage/updated":   # live: one API request's usage
                        tu, old = p.get("tokenUsage") or {}, r.get("ctx") or {}
                        last = tu.get("last") or {}
                        r["ctx"] = {"context": last.get("inputTokens") or 0,     # cached tokens are part of it
                                    "output": old.get("output", 0) + (last.get("outputTokens") or 0)
                                              + (last.get("reasoningOutputTokens") or 0),
                                    "requests": old.get("requests", 0) + 1, "window": tu.get("modelContextWindow")}
                    elif e["method"] == "account/rateLimits/updated":   # no threadId: every Codex run hears it
                        rl = p.get("rateLimits") or {}
                        r["limit"] = codex_limit_view(rl)
                        _codex_usage.update(t=time.time(), v=codex_limits_view(rl))   # what the Usage pane reads
                    elif e["method"] == "ember/disconnected":
                        return run_end(r, "failed", error="Codex stopped")
                if d["events"]:
                    runs_bump(r["task"])
        elif r["agent"] == "opencode":
            c, since = opencode(), r["seq0"]
            while r["status"] == "running":
                d = c.events_since(since, session=r["session"], wait=10)
                since = d["seq"]
                for e in d["events"]:
                    p = e["params"]
                    if e["method"] == "message.part.delta":
                        r["live"] += p.get("delta") or ""
                    elif e["method"] == "message.updated" and (p.get("info") or {}).get("role") == "assistant":
                        # live: a message's tokens (zeros until the model answered; the same message is
                        # updated several times): one message is one request, the latest figures count
                        info = p["info"]
                        tk = info.get("tokens") or {}
                        cache = tk.get("cache") or {}
                        context = (tk.get("input") or 0) + (cache.get("read") or 0) + (cache.get("write") or 0)
                        out = (tk.get("output") or 0) + (tk.get("reasoning") or 0)
                        if context + out > 0:
                            outs = r.setdefault("_outs", {})      # message id -> its output + reasoning, the latest
                            outs[info.get("id")] = out
                            r["ctx"] = {"context": context, "output": sum(outs.values()),
                                        "requests": len(outs), "window": None}     # OpenCode's window: not known here
                    elif e["method"] == "message.part.updated" and (p.get("part") or {}).get("type") == "tool":
                        part = p["part"]
                        st = (part.get("state") or {})
                        if st.get("status") in ("completed", "error"):
                            # OpenCode times its tools (ms); else when Ember heard of it
                            tm, t1 = st.get("time") or {}, e.get("t") or time.time()
                            inp, md = st.get("input") or {}, st.get("metadata") or {}
                            step = {"kind": part.get("tool"), "status": st.get("status"),
                                    "text": f"{part.get('tool')}: {str(st.get('title') or inp.get('filePath') or '')[:160]}",
                                    "ts": tm["start"] / 1000 if isinstance(tm.get("start"), (int, float)) else t1,
                                    "done": tm["end"] / 1000 if isinstance(tm.get("end"), (int, float)) else t1}
                            if step_path(inp):
                                step["path"] = step_path(inp)
                            out = st.get("output") or st.get("error") or md.get("output") or ""
                            run_step(r, step, *tool_detail(
                                part.get("tool"), inp, out if isinstance(out, str) else "", md.get("diff") or ""))
                    elif e["method"] == "todo.updated":      # its latest list replaces the one before ("cancelled" stays)
                        r["todos"] = todo_list(p.get("todos"), "content")
                    elif e["method"] == "session.error":
                        err = p.get("error") or {}
                        if err.get("name") != "MessageAbortedError":
                            r["error"] = (err.get("data") or {}).get("message") or err.get("name")
                            if limit_reset(r, r["error"]):
                                return run_end(r, "failed", error=r["error"])
                    elif e["method"] == "session.idle":
                        msgs = opencode_messages(r["cwd"], r["session"], limit=200)
                        agent_texts = [m["text"] for m in msgs if m["role"] == "agent"]
                        last = agent_texts[-1] if agent_texts else r["live"]
                        return run_end(r, "failed" if r["error"] else "done", result=last, error=r["error"])
                    elif e["method"] == "ember/disconnected":
                        return run_end(r, "failed", error="OpenCode stopped")
                if d["events"]:
                    runs_bump(r["task"])
        else:
            cr, since = claude_runs(), 0
            inputs = {}                     # tool id -> its input, for the output that comes later
            while r["status"] == "running":
                d = cr.events_since(since, run=r["handle"], wait=10)
                since = d["seq"]
                for e in d["events"]:
                    p, m = e["params"], e["method"]
                    if m == "claude/delta":
                        r["live"] += p.get("text") or ""
                    elif m == "claude/text":
                        if not r["live"].endswith(p.get("text") or ""):
                            r["live"] += ("\n\n" if r["live"] else "") + (p.get("text") or "")
                    elif m == "claude/tool":
                        # ≈: when Ember read the stream event, not when the tool ran
                        inp = tool_input(p.get("input"))
                        step = {"kind": p.get("name"), "text": f"{p.get('name')}: {p.get('brief') or ''}",
                                "status": "started", "tool": p.get("id"), "ts": e.get("t") or time.time()}
                        if p.get("sub"):              # a sub-agent's (under Task/Agent); parent: the tool_use that launched it
                            step["sub"] = True
                            if p.get("parent"):
                                step["parent"] = p["parent"]
                        if step_path(inp):
                            step["path"] = step_path(inp)
                        inputs[p.get("id")] = inp
                        if p.get("name") == "TodoWrite" and not p.get("sub"):   # the lead's latest list replaces the one before
                            r["todos"] = todo_list(inp.get("todos"), "content")
                        detail, fmt = tool_detail(p.get("name"), inp)
                        run_step(r, step, detail if fmt == "diff" else "", fmt)   # an edit's diff is known now
                    elif m == "claude/thinking":       # counted, never shown: ≈ 4 characters a token
                        r["thinking"] = r.get("thinking", 0) + (p.get("chars") or 0) // 4
                    elif m == "claude/tool_result":
                        for s in r["steps"]:
                            if s.get("tool") == p.get("id"):
                                s["status"] = "completed" if p.get("ok") else "error"
                                s["done"] = e.get("t") or time.time()
                                if not s.get("has"):        # a command or search: now with its output
                                    detail, fmt = tool_detail(s.get("kind"), inputs.get(p.get("id")), p.get("text") or "")
                                    give_detail(r, s, detail, fmt)
                    elif m == "claude/usage":       # live: one API message; its context is the latest
                        old = r.get("ctx") or {}
                        r["ctx"] = {"context": p["context"], "output": old.get("output", 0) + p["output"],
                                    "requests": old.get("requests", 0) + 1, "window": None}    # Claude's window: not known here
                    elif m == "claude/limit":       # the latest word on the account's limits
                        lim = r["limit"] = {"status": p.get("status"), "type": p.get("type"), "resets_at": p.get("resets_at")}
                        if lim["type"]:             # the Usage pane reads it between runs: a refusal stays until it resets
                            if lim["status"] == "rejected":
                                CLAUDE_LIMIT[lim["type"]] = lim
                            else:
                                CLAUDE_LIMIT.pop(lim["type"], None)
                    elif m == "claude/done":
                        r["usage"] = p.get("usage")
                        return run_end(r, "failed" if p.get("is_error") else "done",
                                       result=p.get("result") or r["live"], error=p.get("result") if p.get("is_error") else None)
                    elif m == "claude/stopped":
                        return run_end(r, "stopped")
                    elif m == "claude/exited":
                        if r.get("restored") and not r.get("wait_resume") and not r["steps"] and not r["live"]:
                            return run_fresh(r, f"Claude Code exited ({p.get('code')})")
                        return run_end(r, "failed", error=f"Claude Code exited ({p.get('code')}): {p.get('stderr_tail') or ''}"[:400])
                if d["events"]:
                    runs_bump(r["task"])
    except Exception as e:
        run_end(r, "failed", error=f"{type(e).__name__}: {e}")


def run_ran_model(r):
    """The model the agent reported running ("claude-opus-5-5" for "opus" or ""), else the one asked for."""
    if r["agent"] == "claude" and r.get("handle") and CLAUDE_RUNS is not None:
        return (CLAUDE_RUNS.runs.get(r["handle"]) or {}).get("model") or r["model"]
    return r.get("ran_model") or r["model"]


WAIT_GRACE = 60                      # give the provider a minute to roll over
WAIT_TIMERS = {}                    # (task, run) -> daemon timer; guarded by TURNS_LOCK
CODEX_LIMIT_ERRORS = ("usageLimitExceeded", "rateLimitExceeded")


def wait_grace(kind):
    return 0 if kind == "1m" else WAIT_GRACE   # a short rate limit is already a cooldown


def limit_reset(r, error_text):
    """Return a known reset (epoch seconds, window type) for a provider's usage-limit failure."""
    agent, text = r["agent"], str(error_text or "")
    lim = r.get("limit") or {}
    reset, kind = lim.get("resets_at"), lim.get("type")
    rejected = lim.get("status") == "rejected"

    def known(ts):
        return isinstance(ts, (int, float)) and 0 < ts < 253402300000  # datetime's supported years

    if agent == "claude":
        if rejected and known(reset):
            return reset, kind or "usage"
        match = re.search(r"You've hit your (5-hour|weekly) limit\b", text, re.I)
        if match:
            window = "five_hour" if match[1].lower() == "5-hour" else "seven_day"
            if kind == window and known(reset):
                return reset, window
            official = official_limits() or {}
            for w in (CLAUDE_LIMIT.get(window), official.get(window)):
                ts = (w or {}).get("resets_at")
                if known(ts) and ts > time.time():
                    return ts, window
    elif agent == "codex" and r.get("codex_error") in CODEX_LIMIT_ERRORS:
        if r["codex_error"] == "rateLimitExceeded":
            return time.time() + 60, "1m"
        if rejected and known(reset):
            return reset, kind or "usage"
        try:
            windows = codex_usage().get("windows") or []
        except (codex_client.RpcError, OSError, RuntimeError):
            windows = []
        full = [w for w in windows if (w.get("used") or 0) >= 100
                and known(w.get("resets_at")) and w["resets_at"] > time.time()]
        w = max(full, key=lambda x: x["used"], default={})
        if w:
            return w["resets_at"], codex_window_type(w.get("mins")) or "usage"
    elif agent == "opencode" and "insufficient balance" not in text.lower():
        match = re.search(r"(?:Usage limit reached for (5 hours?|7 days?|weekly)|(?:Weekly/Monthly Limit Exhausted))\b.*?"
                          r"reset at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text, re.I | re.S)
        if match:
            try:
                dt = datetime.strptime(match[2], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC8)
                return dt.timestamp(), "five_hour" if (match[1] or "").startswith("5") else "seven_day"
            except ValueError:
                pass
    return None


def open_waits(entries):
    closed = {e.get("run") for e in entries if e.get("kind") == "wait_end"}
    return {e["run"]: e for e in entries if e.get("kind") == "wait" and e.get("run") not in closed}


def arm_wait(task_id, wait, delay=1):
    key = task_id, wait["run"]
    with TURNS_LOCK:
        if key in WAIT_TIMERS or (RUNS.get(wait["run"]) or {}).get("wait_end"):
            return
        timer = threading.Timer(min(threading.TIMEOUT_MAX, max(delay, wait["until"] - time.time())), fire_wait, key)
        timer.daemon = True
        WAIT_TIMERS[key] = timer
        timer.start()


def fire_wait(task_id, rid):
    with TURNS_LOCK:
        WAIT_TIMERS.pop((task_id, rid), None)
        try:
            finish_wait(task_id, rid, "auto")
        except Exception:
            LOG.exception("resuming wait %s", rid)


def restore_waits():
    # ponytail: read at most 200 recent task threads at startup; older waits need a manual action.
    recent = []
    for t in tasks_load():
        try:
            recent.append((thread_file(t["id"]).stat().st_mtime, t["id"]))
        except (OSError, ValueError):
            continue
    for _, task_id in sorted(recent, reverse=True)[:200]:
        try:
            for wait in open_waits(thread_read(task_id)).values():
                arm_wait(task_id, wait)
        except (OSError, ValueError):
            LOG.exception("restoring waits on task %s", task_id)


WAIT_ACTIONS = {"now": "now", "cancel": "cancelled", "handover": "handed", "auto": "resumed"}


def finish_wait(task_id, rid, action, agent=None, model=None):
    """Claim a wait once, then optionally start its next run."""
    task_get(task_id)
    with TURNS_LOCK:
        entries = thread_read(task_id)
        wait = open_waits(entries).get(rid)
        if not wait:
            return {"ok": True}           # another action or timer already claimed it
        source = next((e for e in entries if e.get("kind") == "run" and e.get("run") == rid), None)
        if not source:
            raise ValueError("the waiting run is missing from this task's thread")
        old = RUNS.get(rid)
        hand = action == "handover"
        if hand and (agent not in RUN_AGENTS or agent == wait["agent"]
                     or (model and not AGENT_MODEL_RE.fullmatch(str(model)))):
            raise ValueError("choose a different agent and a valid model")
        if action != "cancel":
            sid = next((e.get("session") for e in reversed(entries)
                        if e.get("kind") == "session" and e.get("run") == rid), None)
            busy = bool(old and old.get("ending")) or (
                source.get("by") == "you" and not source.get("council") and not source.get("loop")
                and person_busy(task_id)) or (sid and any(
                    r["status"] in ("running", "asking") and r["agent"] == wait["agent"] and r.get("session") == sid
                    for r in list(RUNS.values())))
            if action == "auto" and (busy or task_paused(task_id) or wait["until"] > time.time()):
                arm_wait(task_id, wait, delay=5)
                return {"ok": True}
            if busy:
                raise ValueError("another turn is still running in this task")
        elif old and old.get("ending"):
            raise ValueError("the run is still recording its reply")
        how = WAIT_ACTIONS[action]
        # ponytail: claim before launching to avoid duplicates after a crash; a crash between these
        # two writes can lose the continuation. Its claim remains visible in the conversation.
        thread_add(task_id, {"kind": "wait_end", "run": rid, "how": how})
        timer = WAIT_TIMERS.pop((task_id, rid), None)
        if timer:
            timer.cancel()
        if old:
            old["wait_end"] = how
            runs_bump(task_id)
        if action == "cancel":
            if old:
                council_changeset(old)
                council_progress(old)
            return {"ok": True}
        prompt = (f"Continue the work {tkname(wait['agent'])} could not finish (its usage limit was reached)."
                  if hand else "Continue where you stopped: your usage limit has reset.")
        context = ""
        if hand:
            if source.get("council") or source.get("role"):
                context = thread_context(task_id, prompt)
            brief = source.get("prompt")
            if brief and not any(e.get("kind") == "message" and e.get("text") == brief for e in entries):
                context = "\n\n".join(x for x in (context, f"Original brief:\n{brief}") if x)
        try:
            return {"ok": True, "run": start_run(
                task_id, agent if hand else wait["agent"], prompt, model=model if hand else wait["model"],
                cwd=source["cwd"], mode=source["mode"], by="you" if hand else source["by"],
                council=source.get("council"), role=source.get("role"), loop=(old or {}).get("loop"),
                context=context, approved=True, continue_run=not hand, replaces=rid)}
        except (OSError, RuntimeError, ValueError) as e:
            thread_add(task_id, {"kind": "note", "run": rid, "text": f"The continuation could not start: {e}"})
            raise


def run_end(r, status, result=None, error=None):
    reset = limit_reset(r, error) if status == "failed" else None
    wait = None
    with RUNS_COND:                         # one finalizer (a stop racing the reply)
        if r["status"] not in ("running", "asking"):
            return
        if reset:
            wait = {"until": reset[0] + wait_grace(reset[1]), "type": reset[1], "reason": "Usage limit reached"}
            try:
                thread_add(r["task"], {"kind": "wait", "run": r["id"], "agent": r["agent"], "model": r["model"],
                                       "until": wait["until"], "type": wait["type"]})
            except (OSError, ValueError):
                LOG.exception("wait of run %s not recorded", r["id"])
                wait = None
            if wait:
                status, error = "waiting", None
                r["wait"] = wait
        r.update(status=status, ended=time.time(), result=result if result is not None else (r["live"] or None),
                 error=error, ending=True)  # the queue waits for the reply to be in the thread
    try:
        thread_add(r["task"], {"kind": "reply", "run": r["id"], "agent": r["agent"], "model": r["model"],
                               "where": r["where"], "status": status, "text": r["result"], "error": error,
                               "steps": r["steps"], "usage": r.get("usage"), "ctx": r.get("ctx"),
                               "todos": r.get("todos"), "ran_model": run_ran_model(r),
                               "elapsed": round(r["ended"] - r["started"], 1), **({"wait": wait} if wait else {})})
    except Exception:                       # the queue must never stay busy because a write failed
        LOG.error("reply of run %s not written\n%s", r["id"], traceback.format_exc())
    finally:
        r.pop("ending", None)
    run_drop_asks(r)
    if wait:
        arm_wait(r["task"], {"run": r["id"], **wait})
    hooks = () if wait else (council_changeset, council_progress, loop_progress)
    for hook in (*hooks, versions_after_run, graphify_after_run, turns_after_run):
        try:
            hook(r)
        except Exception:
            LOG.error("after run %s\n%s", r["id"], traceback.format_exc())


def steer_run(task_id, text, agent=None):
    """The person's "send now" (Claude Code's Ctrl+X Ctrl+S): the message joins the turn Claude Code or
    Codex is working on for them. When no such turn runs any more (it just answered, or OpenCode, which
    cannot take one mid-turn), it is sent as the next turn instead, to the same agent: never lost.
    {"run": id} when it joined a turn, else send_turns' answer plus "why"."""
    t = task_get(task_id)
    text = str(text or "").strip()
    if not text:
        raise ValueError("an empty message")
    mine = [r for r in list(RUNS.values()) if r["task"] == t["id"] and r["by"] == "you" and not r.get("council")
            and not r.get("loop") and (not agent or r["agent"] == agent)]
    r = next((x for x in reversed(mine) if x["status"] == "running" and not x.get("launching")), None)
    why = "no agent is working on your message now"
    if r:
        try:
            if r["agent"] == "claude" and r.get("handle"):
                claude_runs().steer(r["handle"], text)
            elif r["agent"] == "codex" and r.get("turn"):
                try:
                    codex().steer(r["session"], r["turn"], text)
                except codex_client.RpcError as e:      # the turn ended, or a Codex without turn/steer
                    raise ValueError(str(e)) from e
            else:
                raise ValueError(f"{tkname(r['agent'])} takes a new message only between turns")
            thread_add(t["id"], {"kind": "message", "from": "you", "text": text, "steer": r["id"],
                                 "to": [{"agent": r["agent"], "model": r["model"]}]})
            return {"run": r["id"]}
        except ValueError as e:
            why = str(e)
    last = r or (mine[-1] if mine else None)
    target = ({"agent": last["agent"], "model": last["model"], "mode": last["mode"]} if last
              else dict(task_roles(t)["lead"], mode="edit"))
    thread_add(t["id"], {"kind": "message", "from": "you", "text": text,
                         "to": [{"agent": target["agent"], "model": target["model"]}]})
    return dict(send_turns(t["id"], text, [target]), why=why)


def stop_run(rid):
    r = RUNS.get(rid)
    if not r:
        raise ValueError("no such run (or it ended before Ember restarted)")
    if r["status"] == "asking":
        return run_end(r, "stopped", error="declined")
    if r["status"] != "running":
        return
    if r.get("launching"):                  # no handle yet: stopped as soon as run_launch has one
        r["stop_asked"] = True
        return
    if r["agent"] == "codex" and r.get("turn"):
        codex().interrupt(r["session"], r["turn"])
    elif r["agent"] == "opencode":
        opencode().abort(r["session"], r["cwd"])
    elif r["agent"] == "claude" and r.get("handle"):
        claude_runs().stop(r["handle"])
    run_end(r, "stopped")


def approve_run(rid):
    """The person lets an agent's edit run go ahead."""
    r = RUNS.get(rid)
    if not r or r["status"] != "asking":
        raise ValueError("that run is not waiting for you")
    r["status"], r["launching"] = "running", True
    thread_add(r["task"], {"kind": "approved", "run": rid})
    run_launch(r)


def pending_id(c, rid):
    """The key under which `c` keeps the request the page answered, None when none waits. Compared as
    text: a data attribute is a string and Codex's request ids are numbers, so "0" is 0 (2026-11-30:
    every Allow on a real Codex approval said "no longer waiting")."""
    return next((k for k in c.pending if str(k) == str(rid)), None)


def run_drop_asks(r):
    """A run that ended asks nothing: its agent's pending approvals of the run's session go, and the page
    hears it. Codex keeps a request it no longer waits for after an interrupt; without this the card
    stayed under the stopped run, and the status bar kept counting it."""
    sess = r.get("session")
    if not sess:
        return
    for c, field in ((CODEX, "threadId"), (OPENCODE, "sessionID")):
        if c is None:
            continue
        for rid, a in list(c.pending.items()):
            if a.get(field) == sess and c.pending.pop(rid, None) is not None:
                c._event("ember/approval/resolved", {"requestId": rid, "reason": "run ended", field: sess})


def run_asks(task_id):
    """Approvals waiting in this task's runs (Codex and OpenCode ask; headless
    Claude cannot, so its refused tools show as errors in its steps)."""
    sess = {r["session"]: r["id"] for r in list(RUNS.values()) if r["task"] == task_id and r.get("session")}
    out = []
    if CODEX:
        out += [dict(a, run=sess[a["threadId"]], agent="codex") for a in list(CODEX.pending.values())
                if a.get("threadId") in sess]
    if OPENCODE:
        out += [dict(a, run=sess[a["sessionID"]], agent="opencode") for a in list(OPENCODE.pending.values())
                if a.get("sessionID") in sess]
    return out


def thread_view(task_id, since=0, wait=0, have=None):
    """GET /api/thread: the log, the live state of this task's runs, waiting approvals."""
    thread_file(task_id)                    # validate before waiting
    if have is not None and have < 0:
        raise ValueError("bad entry count")
    task_seq = lambda: max(RUNS_TASK_SEQ.get(task_id, 0), RUNS_ALL_SEQ[0])
    with RUNS_COND:
        if wait > 0:
            RUNS_COND.wait_for(lambda: task_seq() != since, min(wait, 20))
        seq = task_seq()
    entries = thread_read(task_id)
    out = {"seq": seq, "entries": entries,
           "runs": [run_public(r) for r in list(RUNS.values()) if r["task"] == task_id],
           "asks": run_asks(task_id), "paused": task_paused(task_id),
           "queued": [dict(x, text=x["text"][:200]) for x in TURNS.get(task_id, [])]}
    if have is not None:
        if have > len(entries):
            have = 0
            out["reset"] = True
        out.update({"total": len(entries), "from": have, "entries": entries[have:]})
    return out


def task_paused(task_id):
    return bool(PAUSED.get(task_id))


PAUSED = {}                                 # task id -> True: no relay or next step starts


# ---------------------------------------------------------------- diff comments, your verdict
#
# Line comments in Review changes, kept per task in Ember's data folder:
#   diffcomments/<task>.json  {"revision": n, "comments": [...]}
# A thread is a root comment (parent null) and its replies; open/resolved lives
# on the root. Writes are serialised per task and refused against an old
# revision (Stale -> 409 with the current doc), as figure reviews are.
DIFF_COMMENT_MAX_TEXT = 20000
DIFF_COMMENT_MAX = 2000


def diffcomments_file(task_id):
    thread_file(task_id)                    # the id check: 12 hex, never a path
    return APP_DIR / "diffcomments" / f"{task_id}.json"


def diffcomments_read(task_id):
    """GET /api/task/comments: the task's stored diff comments."""
    try:
        d = json.loads(diffcomments_file(task_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    return {"revision": d.get("revision", 0), "comments": d.get("comments") or []}


def _rel_path(p):
    p = str(p or "")
    if (not p or len(p) > 1000 or "\\" in p or "\0" in p or p.startswith("/")
            or re.match(r"[A-Za-z]:", p) or ".." in p.split("/")):
        raise ValueError("path must be relative to the task's folder, without ..")
    return p


def _comment_text(t):
    t = str(t or "").strip()
    if not t:
        raise ValueError("an empty comment")
    if len(t) > DIFF_COMMENT_MAX_TEXT:
        raise ValueError(f"a comment is at most {DIFF_COMMENT_MAX_TEXT} characters")
    return t


def _commit(v):
    v = str(v or "")
    if v and not re.fullmatch(r"[0-9a-f]{7,40}", v):
        raise ValueError("a revision is a commit id")
    return v


def _author(v):
    v = v or "you"
    if v != "you" and v not in RUN_AGENTS:
        raise ValueError("by is you or an agent")
    return v


def diffcomments_op(task_id, body):
    """POST /api/task/comments: op add (path, line, side, rev, text), reply
    (parent, text) or status (id, status, rev). Returns the new doc plus the
    thread entry it added (null when nothing changed)."""
    task_get(task_id)
    f = diffcomments_file(task_id)
    op, by, now = body.get("op"), _author(body.get("by")), time.time()
    f.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(f):
        try:
            before = f.read_bytes()
        except FileNotFoundError:
            before = None
        doc = diffcomments_read(task_id)
        exp = body.get("expect_revision")
        if exp is not None and exp != doc["revision"]:
            raise Stale("comments changed — reload them and try again", doc)
        cs = doc["comments"]
        find = lambda cid: next((c for c in cs if c.get("id") == cid), None)
        if op in ("add", "reply"):
            if len(cs) >= DIFF_COMMENT_MAX:
                raise ValueError(f"at most {DIFF_COMMENT_MAX} comments per task")
            if op == "add":
                line = body.get("line")
                if not isinstance(line, int) or isinstance(line, bool) or not 1 <= line <= 10 ** 7:
                    raise ValueError("line must be a line number")
                side = body.get("side") or "new"
                if side not in ("new", "old"):
                    raise ValueError("side is new or old")
                at = {"path": _rel_path(body.get("path")), "line": line, "side": side,
                      "rev": _commit(body.get("rev")), "parent": None}
            else:
                par = find(body.get("parent"))
                if par is None:
                    raise ValueError("no such comment")
                root = find(par.get("parent")) or par           # replies stay one level deep
                at = {"path": root["path"], "line": root["line"], "side": root["side"],
                      "rev": _commit(body.get("rev")) or root.get("rev", ""), "parent": root["id"]}
            c = {"id": uuid.uuid4().hex[:12], **at, "text": _comment_text(body.get("text")), "by": by,
                 "ts": now, "status": "open", "resolved": None}
            cs.append(c)
            entry = {"kind": "comment", "comment": c["id"], **at, "text": c["text"], "by": by}
        elif op == "status":
            c = find(body.get("id"))
            if c is None:
                raise ValueError("no such comment")
            c = find(c.get("parent")) or c                      # a thread's state is on its root
            status = body.get("status")
            if status not in ("open", "resolved"):
                raise ValueError("status is open or resolved")
            if c["status"] == status:
                return dict(doc, entry=None)
            c["status"] = status
            c["resolved"] = {"by": by, "rev": _commit(body.get("rev")), "ts": now} if status == "resolved" else None
            entry = {"kind": "resolved" if status == "resolved" else "reopened", "comment": c["id"],
                     "path": c["path"], "line": c["line"], "by": by, "rev": _commit(body.get("rev"))}
        else:
            raise ValueError("op is add, reply or status")
        doc["revision"] += 1
        replace_if_unchanged(f, json.dumps(doc, indent=1, ensure_ascii=False).encode("utf-8"), before)
    entry["open"] = sum(1 for x in cs if x.get("parent") is None and x.get("status") == "open")
    return dict(doc, entry=thread_add(task_id, entry))


def task_verdict(body):
    """POST /api/task/verdict: your Approve / Request changes, in the thread as a
    verdict entry like the review loop's (agents' entries carry `revision`)."""
    task_id = task_get(str(body.get("task") or ""))["id"]
    verdict = body.get("verdict")
    if verdict not in ("approve", "changes"):
        raise ValueError("verdict is approve or changes")
    note = str(body.get("note") or "")
    if len(note) > DIFF_COMMENT_MAX_TEXT:
        raise ValueError(f"a note is at most {DIFF_COMMENT_MAX_TEXT} characters")
    return thread_add(task_id, {"kind": "verdict", "by": "you", "verdict": verdict,
                                "rev": _commit(body.get("rev")), "note": note})


# ---------------------------------------------------------------- export log
def export_runs(task_id, entries):
    """Every run of the task, rebuilt from its thread (RUNS only lives as long as
    this server): what was sent, the steps with their times, how it ended, the
    files it changed and the checks run on its revision."""
    runs = {}
    for e in entries:
        k, rid = e.get("kind"), e.get("run")
        if k == "run":
            runs[rid] = {"id": rid, "started": e.get("ts"), "ended": None, "elapsed": None,
                         **{x: e.get(x) for x in ("agent", "model", "where", "mode", "by", "council", "role",
                                                  "prompt", "context", "sent", "cwd", "continues", "status")},
                         "result": None, "error": None, "steps": [], "usage": None, "revision": None,
                         "files": [], "checks": []}
        elif rid in runs and k == "reply":
            runs[rid].update(status=e.get("status"), ended=e.get("ts"), elapsed=e.get("elapsed"),
                             result=e.get("text"), error=e.get("error"), steps=e.get("steps") or [],
                             usage=e.get("usage"))
        elif rid in runs and k == "revision":
            runs[rid]["revision"] = e.get("revision")
            runs[rid]["files"] += e.get("files") or []
    for r in list(RUNS.values()):           # still going: its live state
        if r["task"] == task_id and r["id"] in runs and runs[r["id"]]["ended"] is None:
            runs[r["id"]].update(status=r["status"], steps=list(r["steps"]), result=r.get("live") or None)
    for x in runs.values():
        for s in x["steps"]:
            if s.get("kind") == "files" and s.get("text"):
                x["files"] += [p for p in s["text"].split(", ") if p not in x["files"]]
        x["checks"] = [{k: e.get(k) for k in ("command", "exit", "elapsed", "output", "ts")} for e in entries
                       if e.get("kind") == "check" and x["revision"] and e.get("revision") == x["revision"]]
    return list(runs.values())


def _fence(text, lang=""):
    """A Markdown code block that the text itself cannot close."""
    n = max([3] + [len(m) + 1 for m in re.findall(r"`{3,}", text or "")])
    return f"{'`' * n}{lang}\n{text or ''}\n{'`' * n}"


def _when(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if isinstance(ts, (int, float)) else "?"


def _entry_line(e):
    """One thread entry as a line of the Markdown log."""
    k = e.get("kind")
    who = lambda a: tkname(a) if a in RUN_AGENTS else (a or "?")
    first = lambda t: (str(t or "").strip().splitlines() or [""])[0][:200]
    if k == "message":
        to = e.get("to")
        to = ", ".join(who(x.get("agent")) for x in to) if isinstance(to, list) else to
        text = f"you → {to}: {first(e.get('text'))}"
    elif k == "run":
        text = f"{who(e.get('agent'))} {e.get('model') or ''} started ({e.get('mode')}, by {who(e.get('by'))}), run {e.get('run')}"
    elif k == "reply":
        text = f"{who(e.get('agent'))} {e.get('status')} after {e.get('elapsed')} s, run {e.get('run')}"
    elif k == "verdict":
        rev = e.get("rev") or e.get("revision")      # yours carry rev, the review loop's revision
        text = (f"{who(e.get('by') or 'reviewer')} verdict: {e.get('verdict')}"
                + (f" on {rev[:10]}" if rev else "") + (f": {first(e.get('note'))}" if e.get("note") else ""))
    elif k == "comment":
        text = (f"{who(e.get('by'))} {'replied on' if e.get('parent') else 'commented on'} "
                f"{e.get('path')}:{e.get('line')}: {first(e.get('text'))} ({e.get('open')} unresolved)")
    elif k in ("resolved", "reopened"):
        text = f"{who(e.get('by'))} {k} the comment on {e.get('path')}:{e.get('line')} ({e.get('open')} unresolved)"
    elif k == "accepted":
        text = f"you accepted {e.get('path')} ({e.get('resolved')} comments resolved)"
    elif k == "check":
        text = f"check `{e.get('command')}` exited {e.get('exit')} after {e.get('elapsed')} s"
    elif k in ("note", "handoff"):
        text = first(e.get("text"))
    else:
        text = json.dumps({x: y for x, y in e.items() if x not in ("id", "ts", "kind")}, ensure_ascii=False)[:300]
    return f"- {_when(e.get('ts'))} · **{k}** · {text}"


def task_export(task_id, fmt):
    """GET /api/task/export: (bytes, content type) of the task's whole log."""
    t = task_get(task_id)
    entries = thread_read(task_id)
    runs = export_runs(task_id, entries)
    if fmt == "json":
        # A downloaded log still carries the detail needed to read it offline.
        replies = {e["run"]: e for e in entries if e.get("kind") == "reply"}
        for r in runs:
            if not any(s.get("has") for s in r["steps"]):
                continue
            try:
                details = {row["n"]: {"detail": row["detail"], "fmt": row["fmt"]}
                           for row in stepdetail_rows(r["id"])}
            except FileNotFoundError:
                continue
            r["steps"] = [dict(s, **details.get(s.get("n"), {})) for s in r["steps"]]
            if r["id"] in replies:
                replies[r["id"]]["steps"] = r["steps"]
        return (json.dumps({"exported": time.time(), "task": t, "entries": entries, "runs": runs},
                           indent=1, ensure_ascii=False).encode("utf-8"), "application/json")
    md = [f"# {t.get('title') or 'Task'}", "",
          f"- Task: {t['id']}", f"- Folder: {t['cwd']}"]
    md += [f"- Worktree: {t['worktree']}"] if t.get("worktree") else []
    md += [f"- Created: {_when(t.get('created'))}", f"- Exported: {_when(time.time())}", ""]
    if t.get("brief"):
        md += ["## Brief", "", t["brief"], ""]
    md += ["## Thread", ""] + [_entry_line(e) for e in entries] + [""]
    md += ["## Runs", ""]
    for r in runs:
        md += [f"### {tkname(r['agent'])} {r.get('model') or '(default model)'} · {r.get('mode')} · "
               f"{r.get('status')}" + (f" after {r['elapsed']} s" if r.get("elapsed") is not None else ""), "",
               f"Run {r['id']}, started {_when(r['started'])} by {tkname(r.get('by')) if r.get('by') in RUN_AGENTS else r.get('by')}"
               + (f", in {r['cwd']}" if r.get("cwd") else ""), "", "Prompt sent:", "", _fence(r.get("sent") or r.get("prompt")), ""]
        if r["steps"]:
            md.append("Steps (times ≈: when Ember read them):" if r["agent"] == "claude" else "Steps:")
            md.append("")
            for s in r["steps"]:
                dur = (f", {s['done'] - s['ts']:.1f} s" if isinstance(s.get("ts"), (int, float))
                       and isinstance(s.get("done"), (int, float)) else "")
                md.append(f"- {_when(s.get('ts'))} · {s.get('text') or s.get('kind')} · {s.get('status')}{dur}")
            md.append("")
        if r.get("result") or r.get("error"):
            md += ["Result:" if r.get("result") else "Error:", "", _fence(r.get("result") or r.get("error")), ""]
        if r["files"]:
            md += ["Files: " + ", ".join(r["files"]), ""]
        for c in r["checks"]:
            md += [f"Check `{c['command']}`: exit {c['exit']} after {c['elapsed']} s", "", _fence(c.get("output")), ""]
    return "\n".join(md).encode("utf-8"), "text/markdown; charset=utf-8"


# ---------------------------------------------------------------- councils
COUNCIL_NOTE = ("You are one of {n} members of a council the person asked for. The others answer the same "
                "question on their own; a chair then compares the answers. Answer independently, be specific "
                "(files, lines, numbers), and say what you are unsure of.")


PARALLEL_NOTE = ("You are one of {n} agents given the same brief at the same time, each in its own copy of the "
                 "project (a Git worktree: this folder). Make the change here; no need to commit, and do not push "
                 "or switch branches. The person compares the copies and keeps one.")


def start_council(task_id, question, members, chair=None, mode="read", by="you", base=None):
    """One question to 2-4 agents/models at once, read-only by default; the chair
    synthesizes when they have all answered. mode "edit": each member in its own
    Git worktree, started from the folder as it is now (`base`); with no chair, that
    is "agents in parallel": each member's change becomes a revision you apply or discard."""
    members = [m for m in members if isinstance(m, dict)][:4]
    if len(members) < 2:
        raise ValueError("a council needs 2 to 4 members")
    t = task_get(task_id)
    if mode == "edit":
        base = base or council_base(t)                 # refused before anything is recorded
    note = (PARALLEL_NOTE if mode == "edit" and not chair else COUNCIL_NOTE).format(n=len(members))
    cid = uuid.uuid4().hex[:10]
    COUNCILS[cid] = {"task": task_id, "question": question, "members": [], "chair": chair, "chair_run": None,
                     "mode": mode, "size": len(members), "base": base}   # size: a fast member may end before the next starts
    thread_add(task_id, {"kind": "council", "council": cid, "question": question, "mode": mode,
                         "members": [{"agent": m.get("agent"), "model": m.get("model") or ""} for m in members],
                         "chair": chair, "base": base})
    for i, m in enumerate(members, 1):
        cwd = None
        try:
            cwd = council_worktree(t, cid, i, base) if mode == "edit" else None
            r = start_run(task_id, m.get("agent"), question, model=m.get("model") or "", mode=mode, by=by,
                          council=cid, role="member", context=note, cwd=cwd)
            COUNCILS[cid]["members"].append(r["id"])
        except (ValueError, RuntimeError, OSError) as e:      # one member that cannot start: the others go on
            if cwd:                                            # a worktree no run will use
                try:
                    worktree_remove(Path(cwd).parents[2], cwd)
                except ValueError as x:
                    LOG.warning("worktree %s left behind: %s", cwd, x)
            COUNCILS[cid]["size"] -= 1
            thread_add(task_id, {"kind": "note", "council": cid,
                                 "text": f"{tkname(m.get('agent'))} could not join the council: {e}"})
    if COUNCILS[cid]["members"]:            # all may have ended before the last one was recorded
        council_progress(RUNS[COUNCILS[cid]["members"][-1]])
    return {"council": cid, "runs": COUNCILS[cid]["members"]}


def council_base(t):
    """The folder as it is now (uncommitted and new files included) as a commit: where every
    editing member's worktree starts. Refused outside a Git repository."""
    where = t.get("worktree") or t["cwd"]
    if (git_out(where, "rev-parse", "--is-inside-work-tree") or "").strip() != "true":
        raise ValueError("agents in parallel need a Git repository (each works in its own worktree): "
                         "this folder is not one")
    base = git_revision(where)
    if not base:
        raise ValueError("Ember could not record the folder as a Git revision (a repository with no commit yet?)")
    return base


def council_worktree(t, cid, i, base):
    """An editing member's own copy: a Git worktree on ember/council-<id>-<n> starting from `base`,
    with the repository's hooks and filters off (as task_worktree)."""
    top = (git_out(t.get("worktree") or t["cwd"], "rev-parse", "--show-toplevel") or "").strip()
    path = Path(top) / ".claude" / "worktrees" / f"council-{cid}-{i}"
    r = subprocess.run([shutil.which("git", path=login_path()) or "git", *GIT_SAFE_CONFIG,
                        "-c", "core.hooksPath=" + os.devnull, *git_review_filters(top), "-C", top, "worktree", "add",
                        "-q", "-b", f"ember/council-{cid}-{i}", str(path), base],
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, **NO_WINDOW)
    if r.returncode:
        raise ValueError("could not create the worktree: " + (r.stderr.strip().splitlines() or ["git failed"])[-1])
    return str(path.resolve())


def worktree_remove(top, path):
    """Remove a worktree Ember made, then its branch ember/<name> (the branch: best effort)."""
    git = [shutil.which("git", path=login_path()) or "git", *GIT_SAFE_CONFIG, "-C", str(top)]
    kw = dict(capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, **NO_WINDOW)
    r = subprocess.run(git + ["worktree", "remove", "--force", str(path)], **kw)
    if r.returncode:
        raise ValueError("could not remove the worktree: " + (r.stderr.strip().splitlines() or ["git failed"])[-1])
    subprocess.run(git + ["branch", "-D", "ember/" + Path(path).name], **kw)


def council_changeset(r):
    """An editing member ended: what it changed in its worktree, as an exact revision against the base."""
    c = COUNCILS.get(r.get("council") or "")
    if not c or c.get("mode") != "edit" or r.get("role") != "member" or not c.get("base"):
        return
    rev = git_revision(r["cwd"])
    r["revision"] = rev
    files = [x for x in (git_out(r["cwd"], "-c", "core.quotePath=false", "diff", "--no-ext-diff", "--name-only",
                                 c["base"], rev) or "").splitlines() if x] if rev else []
    thread_add(r["task"], {"kind": "revision", "council": r["council"], "run": r["id"], "agent": r["agent"],
                           "revision": rev, "base": c["base"], "cwd": r["cwd"], "files": files})


def worktree_member(task_id, rid):
    """A member's changeset entry and its worktree, which must be one Ember made for this task:
    <top>/.claude/worktrees/council-<council>-<n>, listed by `git worktree list`. Paths come from
    the thread, never from the page."""
    t = task_get(task_id)
    e = next((x for x in reversed(thread_read(t["id"])) if x.get("kind") == "revision" and x.get("council")
              and x.get("run") == rid), None)
    if not e:
        raise ValueError("no changeset for that run (still working, or it did not work in its own worktree)")
    if (RUNS.get(rid) or {}).get("status") in ("running", "asking"):
        raise ValueError("that agent is still working: wait for it or stop it first")
    if not all(re.fullmatch(r"[0-9a-f]{40}", str(e.get(k) or "")) for k in ("base", "revision")):
        raise ValueError("bad revision")
    top = Path((git_out(t.get("worktree") or t["cwd"], "rev-parse", "--show-toplevel") or "").strip() or "/").resolve()
    wt = Path(str(e.get("cwd") or "/")).resolve()
    listed = {Path(ln[9:]).resolve() for ln in (git_out(str(top), "worktree", "list", "--porcelain") or "").splitlines()
              if ln.startswith("worktree ")}
    if wt.parent != top / ".claude" / "worktrees" or wt not in listed \
            or not re.fullmatch(rf"council-{re.escape(str(e['council']))}-\d", wt.name):
        raise ValueError("that folder is not a worktree Ember made for this task")
    return t, e, wt, top


def worktree_apply(task_id, rid):
    """Bring one member's change into the task folder: the diff base..revision, applied only when
    `git apply --check` passes on the folder as it is now. Working tree only (plain `git apply`;
    --3way would write the index): the index, the stash and the person's other changes are untouched."""
    t, e, wt, top = worktree_member(task_id, rid)
    where = t.get("worktree") or t["cwd"]
    git = [shutil.which("git", path=login_path()) or "git", *GIT_SAFE_CONFIG, "-c", "core.hooksPath=" + os.devnull,
           *git_review_filters(str(top)), "-C", str(top)]
    kw = dict(capture_output=True, timeout=120, **NO_WINDOW)
    d = subprocess.run(git + ["diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-color",
                              "--src-prefix=a/", "--dst-prefix=b/", e["base"], e["revision"], "--"],   # diff.noprefix
                       stdin=subprocess.DEVNULL, **kw)
    if d.returncode or not d.stdout.strip():
        raise ValueError("git diff failed" if d.returncode else "that agent changed nothing: nothing to apply")
    # ponytail: applied at the repository's top; a task in a subfolder of a repo gets the whole change
    for check in (True, False):                # all or nothing: git apply rejects the whole patch on any failure
        r = subprocess.run(git + ["apply", *(["--check"] if check else []), "-"], input=d.stdout, **kw)
        if r.returncode:
            msg = (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["git apply failed"])[-1]
            raise ValueError(("it does not apply to the folder as it is now (nothing was changed): " if check
                              else "git apply failed: ") + msg)
    thread_add(t["id"], {"kind": "worktree", "action": "applied", "run": rid, "revision": e["revision"],
                         "files": e.get("files") or [], "cwd": where})
    graphify_refresh(where)                 # code changed in the folder: its graphify graph, when it has one
    return {"ok": True, "files": e.get("files") or []}


def worktree_discard(task_id, rid):
    """Delete one member's worktree and branch (what it changed there is gone unless applied)."""
    t, e, wt, top = worktree_member(task_id, rid)
    worktree_remove(top, wt)
    thread_add(t["id"], {"kind": "worktree", "action": "discarded", "run": rid})
    return {"ok": True}


def council_progress(r):
    """When every member has ended, the chair compares their answers."""
    c = COUNCILS.get(r.get("council") or "")
    if not c or r.get("role") != "member" or c["chair_run"] or c.get("chair_waiting") or not c.get("chair"):
        return
    runs = [RUNS[x] for x in c["members"] if x in RUNS]
    if len(runs) < c["size"] or any(x["status"] in ("running", "asking") or
                                   (x["status"] == "waiting" and not x.get("wait_end")) for x in runs):
        return
    if task_paused(c["task"]):
        thread_add(c["task"], {"kind": "note", "text": "Paused: the chair waits until you resume."})
        c["chair_waiting"] = True
        return
    council_chair(r["council"])


def council_chair(cid):
    c = COUNCILS[cid]
    runs = [RUNS[x] for x in c["members"] if x in RUNS]
    answers = "\n\n".join(
        f"[A{i}] {tkname(x['agent'])} · {x['model'] or 'default model'} · {x['where'] or 'unknown'} "
        f"({x['status']}):\n{(x['result'] or x['error'] or '(no answer)')[:12000]}"
        for i, x in enumerate(runs, 1))
    prompt = (f"The question:\n{c['question']}\n\nThe council's answers:\n\n{answers}\n\n"
              "Write a short synthesis with three headings: Agreement, Disagreement, Open questions. "
              "Cite the answers each point rests on as [A1], [A2]… Say plainly when an answer is missing or failed. "
              "Then one line: your recommendation.")
    ch = c["chair"]
    out = start_run(c["task"], ch.get("agent"), prompt, model=ch.get("model") or "", mode="read",
                    council=cid, role="chair", context="You chair this council: compare, do not re-answer.")
    c["chair_run"] = out["id"]


# ---------------------------------------------------------------- review loop (preset)
# A writes (edit) -> Ember records the exact revision -> B reviews that diff (read)
# -> VERDICT: changes relays one change to A (rounds limited) -> optional check.
LOOPS = {}                                  # loop id -> state


def git_revision(cwd):
    """The work tree (tracked and new files, .gitignore respected) as a commit object on
    HEAD, built in a temporary index: the person's own index, files and stash list are
    untouched. (`git add -N .` + `git stash create` failed in any checkout with new files,
    "not uptodate. Cannot merge", so every loop diffed HEAD against HEAD.) HEAD when the
    tree is clean; None outside a repository with a commit."""
    git = shutil.which("git", path=login_path())
    head = (git_out(cwd, "rev-parse", "HEAD") or "").strip()
    if not git or not head:
        return head or None
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}   # CREATE_NO_WINDOW
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(d) / "index"), GIT_NO_LAZY_FETCH="1")

        def g(*args):
            try:
                r = subprocess.run([git, *GIT_SAFE_CONFIG, "-C", str(cwd), *args], capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL,
                                   env=env, **kw)
            except (OSError, subprocess.SubprocessError):
                return None
            return r.stdout.strip() if r.returncode == 0 else None

        # Ember's own worktrees (.claude/worktrees/) never enter the snapshot as embedded repositories
        if g("read-tree", head) is None or g("add", "-A", "--", ":/", ":(top,exclude).claude/worktrees") is None:
            return None
        tree = g("write-tree")
        if not tree:
            return None
        if tree == g("rev-parse", head + "^{tree}"):
            return head
        return g("-c", "user.name=Ember", "-c", "user.email=ember@localhost",
                 "commit-tree", tree, "-p", head, "-m", "Ember: the work tree")


def start_loop(task_id, writer, reviewer, brief, check="", rounds=1):
    t = task_get(task_id)
    cwd = t.get("worktree") or t["cwd"]
    if (git_out(cwd, "rev-parse", "--is-inside-work-tree") or "").strip() != "true":
        raise ValueError("the review loop needs a Git repository (exact revisions are Git commits)")
    lid = uuid.uuid4().hex[:10]
    # the work tree as it is now, not HEAD: in a checkout with uncommitted work the reviewer
    # must see the writer's change only
    base = git_revision(cwd)
    if not base:
        raise ValueError("Ember could not record the work tree as a Git revision (see the server log)")
    LOOPS[lid] = {"task": task_id, "writer": writer, "reviewer": reviewer, "brief": brief, "check": check,
                  "rounds": max(0, min(int(rounds), 3)), "round": 0, "base": base, "cwd": cwd, "stage": "write"}
    thread_add(task_id, {"kind": "loop", "loop": lid, "writer": writer, "reviewer": reviewer, "check": check,
                         "rounds": LOOPS[lid]["rounds"], "base": base})
    r = start_run(task_id, writer["agent"], brief, model=writer.get("model") or "", mode="edit", continue_run=False,
                  loop=lid)
    return {"loop": lid, "run": r["id"]}


def loop_progress(r):
    lid = r.get("loop")
    L = LOOPS.get(lid or "")
    if not L or r["status"] != "done":
        return
    if task_paused(L["task"]):
        thread_add(L["task"], {"kind": "note", "text": "Paused: the next step waits until you resume."})
        L["waiting"] = r["id"]
        return
    loop_next(lid, r)


def loop_next(lid, r):
    L = LOOPS[lid]
    if r.get("role") == "reviewer":
        m = re.findall(r"VERDICT:\s*(approve|changes)\b(.*)", r["result"] or "", re.I | re.S)
        verdict = m[-1][0].lower() if m else None
        thread_add(L["task"], {"kind": "verdict", "loop": lid, "run": r["id"], "verdict": verdict or "none",
                               "revision": L.get("revision")})
        if verdict == "changes" and L["round"] < L["rounds"]:
            L["round"] += 1
            ask = m[-1][1].strip() or "Address the review above."
            text = (f"{tkname(r['agent'])} reviewed revision {L['revision'][:10]} and asks for a change:\n\n{ask}\n\n"
                    "Make that change.")
            w = start_run(L["task"], L["writer"]["agent"], text, model=L["writer"].get("model") or "", mode="edit",
                          by=r["agent"], approved=True, loop=lid)
            thread_add(L["task"], {"kind": "handoff", "loop": lid, "from": r["agent"], "to": L["writer"]["agent"],
                                   "run": w["id"], "revision": L.get("revision"), "text": ask})
            return
        return loop_check(lid)
    # a write ended: record the exact revision, then the review
    rev = git_revision(L["cwd"])
    L["revision"] = rev
    RUNS[r["id"]]["revision"] = rev
    if not rev:                             # never "nothing to review" because Git failed
        thread_add(L["task"], {"kind": "note", "loop": lid,
                               "text": "Ember could not record the writer's revision (Git failed): nothing was reviewed."})
        return loop_check(lid)
    diff = git_out(L["cwd"], "diff", "--no-ext-diff", "--no-textconv", L["base"], rev) or ""
    thread_add(L["task"], {"kind": "revision", "loop": lid, "run": r["id"], "revision": rev, "base": L["base"],
                           "files": [x for x in (git_out(L["cwd"], "diff", "--no-ext-diff", "--name-only", L["base"], rev) or "").split("\n") if x]})
    if not diff.strip():                    # nothing to review: say so, then the check (if any) still runs
        thread_add(L["task"], {"kind": "note", "loop": lid,
                               "text": f"{tkname(r['agent'])} changed no files: there is nothing to review."})
        return loop_check(lid)
    prompt = (f"Review this exact revision ({(rev or '')[:10]}) of the work on: {L['brief']}\n\n"
              f"The diff against {L['base'][:10]}:\n```diff\n{diff[:60000]}\n```\n\n"
              + (f"(The diff above is cut at 60,000 of {len(diff):,} characters; run git diff yourself for the rest.)\n\n"
                 if len(diff) > 60000 else "")
              + "Read the files you need. End with one line: VERDICT: approve, or VERDICT: changes followed by the one change you ask for.")
    v = start_run(L["task"], L["reviewer"]["agent"], prompt, model=L["reviewer"].get("model") or "", mode="read",
                  continue_run=False, context="Ember attached the exact diff of the revision to review.",
                  role="reviewer", loop=lid, revision=rev)


def loop_check(lid):
    L = LOOPS[lid]
    if not L["check"]:
        return thread_add(L["task"], {"kind": "loop_end", "loop": lid, "revision": L.get("revision")})
    t0 = time.time()
    try:
        p = subprocess.run(L["check"], shell=True, cwd=L["cwd"], capture_output=True, text=True, timeout=600,
                           env=agent_env())
        code, out = p.returncode, (p.stdout + p.stderr)[-3000:]
    except subprocess.TimeoutExpired:
        code, out = None, "timed out after 600 s"
    thread_add(L["task"], {"kind": "check", "loop": lid, "command": L["check"], "exit": code, "output": out,
                           "revision": L.get("revision"), "elapsed": round(time.time() - t0, 1),
                           "verified": "ember"})


def set_paused(task_id, paused):
    PAUSED[task_id] = bool(paused)
    thread_add(task_id, {"kind": "pause" if paused else "resume"})
    if paused:
        return
    turns_next(task_id)
    for cid, c in COUNCILS.items():         # what waited for the resume goes on
        if c["task"] == task_id and c.pop("chair_waiting", None):
            council_chair(cid)
    for lid, L in LOOPS.items():
        if L["task"] == task_id and L.get("waiting"):
            loop_next(lid, RUNS[L.pop("waiting")])


# ---------------------------------------------------------------- ember_mcp.py's side
MODEL_FAMILIES = (("google", "Gemini"), ("gemini", "Gemini"), ("zai", "z.ai"), ("zhipu", "z.ai"),
                  ("anthropic", "Claude API"), ("openai", "OpenAI API"), ("openrouter", "OpenRouter"),
                  ("deepseek", "DeepSeek"), ("mistral", "Mistral"), ("xai", "xAI"), ("opencode", "OpenCode Zen"))


def model_family(agent, model, where=None):
    """What a person calls a model: Claude, Codex, Gemini, z.ai, local…, for labels and @ aliases."""
    if agent == "claude":
        return "Claude"
    if where == "local" or model.split("/")[0] in LOCAL_RUNTIMES:
        return "local"
    if agent == "codex":
        return "Codex"
    pv = model.split("/")[0].lower()
    return next((name for key, name in MODEL_FAMILIES if pv.startswith(key)), pv or "OpenCode")


def mcp_agents(cwd=None, task=None, max_age=120):
    """What an agent may launch here: each installed agent's models (OpenCode's hosted providers,
    e.g. Gemini or z.ai, for the folder `cwd`), local ones marked, each with its family; and the
    task's roles when `task` is given. The catalogue is kept `max_age` seconds per folder."""
    hit = _AGENTS_CACHE.get(cwd or "")
    if hit and time.time() - hit[0] < max_age:
        return _agents_with_roles(hit[1], task)
    out = []
    if find_claude():
        out += [{"agent": "claude", "model": m, "label": m, "where": "hosted"} for m in ("", "opus", "sonnet", "haiku")]
    local = local_models_cached()
    if codex_bin():
        out.append({"agent": "codex", "model": "", "label": "default", "where": "hosted"})
        try:
            out += [{"agent": "codex", "model": m["id"], "label": m["label"], "where": "hosted"} for m in codex().models()]
        except Exception:
            pass                            # an older Codex without model/list: its default only
    if agent_bin("opencode", "OPENCODE_BIN"):
        out.append({"agent": "opencode", "model": "", "label": "default", "where": None})
        out += [{"agent": "opencode", "model": f"{m['runtime']}/{m['id']}", "label": m["id"], "where": "local"}
                for m in local]
        if cwd:
            try:                                 # hosted providers connected in OpenCode (opencode auth login)
                c = opencode()
                c.refresh()
                out += [{"agent": "opencode", "model": m["id"], "label": m["label"], "where": "hosted"}
                        for m in c.models(str(safe_home_path(cwd)))["models"]
                        if m["where"] == "hosted" and m["id"].split("/")[0] not in LOCAL_RUNTIMES]
            except Exception as e:               # OpenCode not started or too old: its default and local ones
                LOG.info("OpenCode models: %s", e)
    for a in out:
        a["family"] = model_family(a["agent"], a["model"], a["where"])
    _AGENTS_CACHE[cwd or ""] = (time.time(), out)
    return _agents_with_roles(out, task)


_AGENTS_CACHE = {}                          # folder → (when, catalogue): asking Codex and OpenCode takes seconds


def _agents_with_roles(out, task):
    d = {"agents": [dict(a) for a in out]}
    if task:
        t = task_get(task)
        d["roles"], d["check"] = task_roles(t), t.get("check") or ""
    return d


def mcp_check(body):
    """ember_mcp.py's run_check: the task's own test command (set by the person), nothing else."""
    t = task_get(mcp_task(body))
    caller = str(body.get("caller") or "")
    import hmac                             # the caller proves who it is: its own signature for this task
    if not hmac.compare_digest(str(body.get("sig") or ""), caller_sig(t["id"], caller)):
        raise ValueError("this agent cannot prove it is the task's lead")
    if caller != task_roles(t)["lead"]["agent"]:
        raise ValueError("only the task's lead may run its test command")
    cmd = t.get("check") or ""
    if not cmd:
        raise ValueError("no test command is set for this task: ask the person to set one in the Team panel")
    cwd, t0 = t.get("worktree") or t["cwd"], time.time()
    try:
        p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=600, env=agent_env())
        code, out = p.returncode, (p.stdout + p.stderr)[-3000:]
    except subprocess.TimeoutExpired:
        code, out = None, "timed out after 600 s"
    thread_add(t["id"], {"kind": "check", "command": cmd, "exit": code, "output": out, "by": caller,
                         "elapsed": round(time.time() - t0, 1), "verified": "ember"})
    return {"command": cmd, "exit": code, "output": out}


def mcp_graph_query(body):
    """ember_mcp.py's graph_query: graphify's bounded answer from the folder's own knowledge graph."""
    cwd = str(safe_home_path(body.get("cwd") or str(Path.home())))
    return {"answer": graphify_query(cwd, body.get("question"), body.get("budget") or 1500)}


def mcp_task(body):
    """The task an agent's run belongs to: its own, else one per folder for runs
    launched from a terminal outside any task."""
    if body.get("task"):
        return task_get(body["task"])["id"]
    cwd = str(safe_home_path(body.get("cwd") or str(Path.home())))
    caller = str(body.get("caller") or "agent")
    hit = next((t for t in tasks_load() if t.get("cwd") == cwd and t.get("from_terminal") == caller
                and not t.get("archived")), None)
    if hit:
        return hit["id"]
    return task_put({"cwd": cwd, "from_terminal": caller,
                     "brief": f"Runs {tkname(caller)} launched from its terminal in {Path(cwd).name or cwd}"})["id"]


def mcp_start(body):
    caller = str(body.get("caller") or "agent")
    if caller not in RUN_AGENTS:            # never "you": a run an agent starts is delegated, whatever it says
        caller = "claude" if caller.startswith("claude") else "agent"
    task = mcp_task(body)
    r = start_run(task, body.get("agent"), body.get("prompt"), model=body.get("model") or "",
                  mode=body.get("mode") or "read", by=caller, continue_run=False)
    note = "Waiting for the person to allow an editing run." if r["status"] == "asking" else None
    out = mcp_wait(r["id"], float(body.get("wait") or 0))
    if note:
        out["note"] = note
    return out


def mcp_wait(rid, wait):
    r = RUNS.get(str(rid))
    if not r:
        raise ValueError("no such run (runs last until Ember restarts)")
    end = time.time() + max(0.0, min(wait, 300.0))
    while r["status"] in ("running", "asking") and time.time() < end:
        with RUNS_COND:
            RUNS_COND.wait(min(5.0, max(0.1, end - time.time())))
    return {"run": r["id"], "status": r["status"], "result": r["result"], "agent": r["agent"],
            "model": r["model"] or "default", "where": r["where"], "error": r["error"]}


CHECK_RE = re.compile(r"\b(test|pytest|jest|vitest|cargo test|go test|make|lint|ruff|mypy|tsc|Rscript|quarto|latexmk|build)\b", re.I)


def review_files(top, limit=50):
    """.review/*.json under `top`, walking as the snapshot does (no dependency or
    hidden folders, which can be huge); ponytail: first `limit` found."""
    out = []
    for n, (d, dirs, names) in enumerate(os.walk(top)):
        if n >= 2000:                     # ponytail: a task in ~ would walk ~/Library otherwise
            break
        dirs[:] = sorted(x for x in dirs if x == ".review" or (x not in SNAP_SKIP_DIRS and not x.startswith(".")))
        if Path(d).name == ".review":
            out += [Path(d) / n for n in sorted(names) if n.endswith(".json")]
            if len(out) >= limit:
                break
    return out[:limit]


def handoff_draft(root, task_id, to):
    """The text a new session of agent `to` starts from, for the person to
    edit: brief, where the last session got to, plan decisions, changed files
    and the revision they are compared with, open figure/PDF comments, recent
    checks, and the source session."""
    t = next((x for x in tasks_load() if x["id"] == task_id), None)
    if t is None:
        raise ValueError("no such task")
    where = t.get("worktree") or t["cwd"]          # where the agents work
    names = {k: p.name for k, p in PROVIDERS.items()}
    src = t["sessions"][-1] if t["sessions"] else None
    out = [f"Handoff to {names.get(to, to)}: task \"{t['title']}\" in {t['cwd']}.", "", "## Brief", t.get("brief") or t["title"]]
    msgs = []
    if src:
        try:
            msgs = task_messages(root, src["provider"], where, src["id"], limit=200)
        except (ValueError, OSError, TimeoutError, codex_client.RpcError):
            msgs = []
        last = next((m["text"] for m in reversed(msgs) if m["role"] == "agent"), "")
        if last:
            out += ["", f"## Where {names[src['provider']]} got to", truncate(last.strip(), 2000)]
    try:
        pr = plan_read(where, t.get("plan"))
    except (ValueError, OSError):
        pr = {"items": []}
    done = [i["text"] for i in pr["items"] if i["kind"] == "task" and i["state"] == "done"]
    todo = [i["text"] for i in pr["items"] if i["kind"] == "task" and i["state"] != "done"]
    if done or todo:
        out += ["", f"## Decisions and progress ({pr.get('rel') or 'plan'})"]
        out += [f"- [x] {x}" for x in done[-15:]] + [f"- [ ] {x}" for x in todo[:15]]
    try:
        d = git_diff(where)
        if not d["git"]:
            d = folder_diff(t["id"], t["cwd"])
    except (ValueError, OSError):
        d = {"files": []}
    if d["files"]:
        rev = (f"against {(git_out(where, 'rev-parse', '--short', 'HEAD') or '').strip() or 'HEAD'} ({d.get('label')})"
               if d.get("git") else "against the folder as it was when the task started")
        out += ["", f"## Changed files, {rev}"]
        out += [f"- {f['path']} (+{f['added']} −{f['removed']})" for f in d["files"][:40]]
    notes = []
    for rv in review_files(where)[:50]:
        try:
            doc = json.loads(rv.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        comments = doc.get("comments") if isinstance(doc, dict) else None
        for c in comments if isinstance(comments, list) else []:
            if isinstance(c, dict) and c.get("status") == "open":
                try:
                    at = (f"page {c['page']}, " if c.get("page") else "") + f"x {float(c['x']):.2f}, y {float(c['y']):.2f}"
                except (KeyError, TypeError, ValueError):
                    at = "position unknown"          # one malformed comment never kills the handoff
                notes.append(f"- {rv.parent.parent.name}/{rv.stem} ({at}): {c.get('text', '')}")
    if notes:
        out += ["", "## Open comments on figures and PDFs (details in each .review/*.json)"] + notes[:40]
    checks = [m["text"] for m in msgs if m["role"] == "tool" and CHECK_RE.search(m["text"])]
    if checks:
        out += ["", "## Checks the last session ran"] + [f"- {c}" for c in checks[-8:]]
    if src:
        out += ["", "## Source", f"{names[src['provider']]} session {src['id']} (still there: Ember can resume it)."]
    return {"text": "\n".join(out), "from": src and src["provider"], "to": to}


# ---------------------------------------------------------------- local agent for small tasks
# When a local runtime (Ollama, LM Studio) has a model that fits this machine,
# a small brief gets a suggestion to run it locally (OpenCode). Ember only
# suggests; the person picks the agent.

def machine_specs():
    """{ram, chip, cpus, unified}: unified = GPU shares RAM (Apple Silicon)."""
    out = {"ram": None, "chip": platform_chip(), "cpus": os.cpu_count(), "unified": False}
    try:
        if sys.platform == "darwin":
            out["ram"] = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                                            text=True, timeout=5).stdout.strip())
            out["unified"] = os.uname().machine == "arm64"
        elif os.name == "nt":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                            ("avail", ctypes.c_ulonglong), ("a", ctypes.c_ulonglong), ("b", ctypes.c_ulonglong),
                            ("c", ctypes.c_ulonglong), ("d", ctypes.c_ulonglong), ("e", ctypes.c_ulonglong)]
            m = MS(); m.l = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            out["ram"] = int(m.total)
        else:
            out["ram"] = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        pass
    return out


def platform_chip():
    try:
        if sys.platform == "darwin":
            return subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True,
                                  text=True, timeout=5).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        pass
    return os.uname().machine if hasattr(os, "uname") else None


SMALL_WORDS = re.compile(r"\b(typo|rename|comment|docstring|readme|format|lint|label|spelling|wording|"
                         r"small|one[- ]line|tiny|caption|title|axis|import|unused|bump|version)\b", re.I)
BIG_WORDS = re.compile(r"\b(refactor|architecture|across|every file|all files|migrate|redesign|design|"
                       r"rewrite|new feature|integrat|security|performance|database|schema)\b", re.I)


def brief_is_small(brief):
    """A cheap guess: short, names a small kind of change, nothing that spans the project."""
    b = str(brief or "")
    if len(b) > 400 or BIG_WORDS.search(b):
        return False
    return bool(SMALL_WORDS.search(b)) or len(b) < 120


def local_suggestion(brief, models, specs):
    """Which local model to offer for this brief, if any. models: [{runtime, id,
    size_bytes}] as the runtimes report them. A model fits when it takes at most
    half the RAM (the rest for the OS, the editor and the agent).
    ponytail: a size rule, not a benchmark; LM Studio's own "fits" view is better when present."""
    if not brief_is_small(brief):
        return {"suggest": False, "why": "not a small task"}
    ram = specs.get("ram") or 0
    fits = [m for m in models if model_fit(m.get("size_bytes"), ram) == "fits"]
    if not fits:
        return {"suggest": False, "why": "no downloaded local model fits this computer" if models
                else "no local model downloaded", "ram": ram}
    coder = [m for m in fits if re.search(r"cod(e|er)|devstral|starcoder", m["id"], re.I)]
    pick = max(coder or fits, key=lambda m: m["size_bytes"])     # the most capable that fits
    return {"suggest": True, "runtime": pick["runtime"], "model": pick["id"],
            "size_bytes": pick["size_bytes"], "ram": ram,
            "why": f"a small task, and {pick['id']} fits in this computer's memory"}


_codex_usage = {"t": 0, "v": None}
CODEX_USAGE_TTL = 60


def codex_usage():
    """Codex's own limits (account/rateLimits/read): each window's used %,
    length and reset time. Read-only, no quota; never starts Codex when it
    is not installed. Cached a minute."""
    c = codex()
    if not c.binary:
        return {"found": False}
    if time.time() - _codex_usage["t"] < CODEX_USAGE_TTL and _codex_usage["v"]:
        return _codex_usage["v"]
    # installed is not used: someone with only the ChatGPT app gets no background Codex process
    if not c.alive() and not any(r["provider"] == "codex" for t in tasks_load() for r in t["sessions"]):
        return {"found": True, "idle": True}
    r = c.request("account/rateLimits/read", None) or {}
    v = codex_limits_view(r.get("rateLimits") or {})
    _codex_usage.update(t=time.time(), v=v)
    return v


def codex_limits_view(rl):
    """Codex's rateLimits object (account/rateLimits/read's, or an account/rateLimits/updated
    notification's) as the Usage pane reads it."""
    wins = [{"used": w.get("usedPercent"), "mins": w.get("windowDurationMins"), "resets_at": w.get("resetsAt")}
            for w in (rl.get("primary"), rl.get("secondary")) if w]
    return {"found": True, "plan": rl.get("planType"), "windows": wins,
            "reached": rl.get("rateLimitReachedType"), "credits": rl.get("credits")}


def codex_limit_view(rl):
    """A run's limit (run_public's limit) from the same rateLimits object: Codex's own word on
    the status, and the window that matters: a full one when rejected, else the most used."""
    wins = [w for w in (rl.get("primary"), rl.get("secondary")) if w]
    w = max([w for w in wins if (w.get("usedPercent") or 0) >= 100] or wins,
            key=lambda w: w.get("usedPercent") or 0, default={})
    return {"status": "rejected" if rl.get("rateLimitReachedType") else "allowed",
            "type": codex_window_type(w.get("windowDurationMins")),
            "resets_at": w.get("resetsAt")}


def codex_window_type(mins):
    return {300: "five_hour", 10080: "seven_day"}.get(mins, f"{mins}m") if mins else None


# ---------------------------------------------------------------- subscriptions
# The Ledger's subscriptions besides Claude Code and Codex (those keep /api/usage and
# /api/codex/usage: the P90 tick and the claim sentence need their richer payloads).
# A source returns {plan, plans, source: "official"|"estimate", windows, reason?, basis?};
# each is cached SUB_TTL seconds and a failing one blanks only its own entry.
# A later subscription = one function + one SUB_SOURCES line; the Ledger draws the list.
# z.ai GLM Coding Plan (docs.z.ai/devpack/overview.md, read 2026-11-27): credits per 10,000 tokens
ZAI_RATES = {"glm-5.4": (4.6, 1.1, 16), "glm-5.3": (6.9, 1.7, 24), "glm-5.3-flash": (1.15, 0.28, 4)}   # input, cached, output
ZAI_LIMITS = {"lite": (2000, 10000), "pro": (12000, 60000), "max": (28000, 140000)}                     # 5-hour, weekly
UTC8 = timezone(timedelta(hours=8))
SUB_TTL = 60
_subs_cache = {}


def opencode_db():
    """OpenCode's own SQLite store (messages with their tokens)."""
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "opencode" / "opencode.db"


def zai_credits(model, inp, cached, out, ts):
    """z.ai credits of one message; half outside Mon–Fri 14:00–18:00 UTC+8. None: a model with no known rate."""
    r = ZAI_RATES.get(str(model or "").lower())
    if not r:
        return None
    c = (inp * r[0] + cached * r[1] + out * r[2]) / 10000
    d = datetime.fromtimestamp(ts, UTC8)
    return c if d.weekday() < 5 and 14 <= d.hour < 18 else c / 2


def zai_messages(since):
    """[(ts, model, input, cached, output + reasoning)] of finished z.ai coding-plan messages since `since`,
    from OpenCode's store, read-only, one query over every session. None: no store here.

    ASSUMED (check against z.ai's console): tokens.input excludes cached tokens, reasoning bills as output,
    cache writes are free."""
    db = opencode_db()
    if not db.exists():
        return None
    # ponytail: LIKE scan of a week of rows; an index on providerID if it ever gets slow
    con = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        rows = con.execute("SELECT data FROM message WHERE time_created >= ? AND data LIKE ?",
                           (int(since * 1000), '%zai-coding-plan%')).fetchall()
    finally:
        con.close()
    out = []
    for (raw,) in rows:
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        t, ms = d.get("tokens") or {}, (d.get("time") or {}).get("completed")
        if d.get("role") != "assistant" or d.get("providerID") != "zai-coding-plan" or not ms:
            continue
        out.append((ms / 1000, d.get("modelID"), t.get("input") or 0, (t.get("cache") or {}).get("read") or 0,
                    (t.get("output") or 0) + (t.get("reasoning") or 0)))
    return out


def zai_windows(msgs, now, plan):
    """The 5-hour and weekly windows: credits used, and a % only when the plan is known.

    The 5-hour quota "resets 5 hours after consumption": the oldest message in the window frees
    first. The weekly reset date is not known to Ember: None. Returns (windows, unpriced messages)."""
    cr = [(ts, zai_credits(m, i, c, o, ts)) for ts, m, i, c, o in msgs]
    unpriced = sum(1 for _, v in cr if v is None)
    cr = [(ts, v) for ts, v in cr if v is not None]
    lim = ZAI_LIMITS.get(plan)
    wins = []
    for k, (label, secs) in enumerate((("5-hour", 5 * 3600), ("weekly", 7 * 86400))):
        inw = [(ts, v) for ts, v in cr if ts >= now - secs]
        used = round(sum(v for _, v in inw), 1)
        wins.append({"label": label, "used": used, "limit": lim[k] if lim else None,
                     "used_pct": round(used / lim[k] * 100, 1) if lim else None,
                     "resets_at": min(ts for ts, _ in inw) + 5 * 3600 if inw and k == 0 else None})
    return wins, unpriced


def sub_zai(now=None):
    """z.ai, estimated from OpenCode's tokens (no z.ai call: that waits for Pierre's go)."""
    now = now or time.time()
    msgs = zai_messages(now - 7 * 86400)
    plan = state_read().get("zai_plan")
    plan = plan if plan in ZAI_LIMITS else None
    base = {"plan": plan, "plans": list(ZAI_LIMITS), "source": "estimate",
            "basis": "credits Ember computed from the tokens OpenCode stored, with z.ai's published rates"}
    if msgs is None:
        return {**base, "windows": [], "reason": "OpenCode keeps no store on this computer"}
    if not msgs:
        return {**base, "windows": [], "reason": "no z.ai message through OpenCode in the last 7 days"}
    wins, unpriced = zai_windows(msgs, now, plan)
    note = [] if plan else ["Pick your plan to see a percentage."]
    if unpriced:
        note.append(f"{unpriced} message{'s' if unpriced != 1 else ''} on a model with no published rate not counted.")
    return {**base, "windows": wins, "reason": " ".join(note) or None}


SUB_SOURCES = [("zai", "z.ai", sub_zai)]


def subscriptions():
    out = []
    for sid, name, fn in SUB_SOURCES:
        hit = _subs_cache.get(sid)
        if not hit or time.time() - hit[0] >= SUB_TTL:
            try:
                v = fn()
            except Exception as e:                      # one source failing hides no other
                LOG.warning("subscription %s: %s", sid, e)
                v = {"plan": None, "source": "estimate", "windows": [], "reason": f"could not read it ({type(e).__name__})"}
            hit = _subs_cache[sid] = (time.time(), v)
        out.append({"id": sid, "name": name, **hit[1]})
    return out


def codex_status():
    c = codex()
    return {"found": bool(c.binary), "binary": c.binary if isinstance(c.binary, str) else "fake",
            "running": c.alive(), "info": c.info, "seq": c.seq,
            "pending": list(c.pending.values())}


# ---------------------------------------------------------------- opencode
# One `opencode serve` child for the whole Ember server (opencode_client.py),
# started on first use, so people without OpenCode never run it.
OPENCODE = None


def opencode():
    global OPENCODE
    if OPENCODE is None:
        OPENCODE = opencode_client.Server(binary=agent_bin("opencode", "OPENCODE_BIN"), env=agent_env())
        OPENCODE.extra_env = opencode_local_env
    return OPENCODE


# OpenCode sees LM Studio and Ollama models only when its config names them.
# Ember's own `opencode serve` gets them in OPENCODE_CONFIG_CONTENT, which
# OpenCode merges over the person's config: their opencode.json is never written.
LOCAL_BASE = {"lmstudio": ("LM Studio (local)", "http://127.0.0.1:1234/v1"),
              "ollama": ("Ollama (local)", "http://127.0.0.1:11434/v1")}


def local_models_cached(max_age=30):
    """opencode_client.local_models(), at most every `max_age` s (LM Studio's
    CLI takes a moment); [] when a runtime answers oddly."""
    if time.time() - _local_models["t"] > max_age:
        try:
            v = opencode_client.local_models()
        except Exception:
            v = []
        _local_models.update(t=time.time(), v=v)
    return _local_models["v"]


_local_models = {"t": 0, "v": []}


def own_opencode_providers():
    """Provider ids the person configured in their global OpenCode config:
    Ember then adds models to them and leaves their address alone."""
    d = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
    ids = set()
    for name in ("opencode.json", "opencode.jsonc"):
        try:
            text = (d / name).read_text(encoding="utf-8")
        except OSError:
            continue
        # ponytail: strips // line comments and trailing commas only; a stranger JSONC is ignored
        text = re.sub(r"^\s*//.*$", "", text, flags=re.M)
        try:
            ids |= set((json.loads(re.sub(r",(\s*[}\]])", r"\1", text)).get("provider") or {}))
        except (ValueError, AttributeError):
            pass
    return ids


def opencode_local_env():
    """{OPENCODE_CONFIG_CONTENT: ...} naming each downloaded local model, or {}."""
    providers, own = {}, None
    for m in local_models_cached():
        rt = m["runtime"]
        if rt not in providers:
            own = own_opencode_providers() if own is None else own
            name, base = LOCAL_BASE[rt]
            providers[rt] = {"models": {}} if rt in own else {
                "npm": "@ai-sdk/openai-compatible", "name": name, "options": {"baseURL": base}, "models": {}}
        providers[rt]["models"][m["id"]] = {"name": m["id"]}
    return {"OPENCODE_CONFIG_CONTENT": json.dumps({"provider": providers}, sort_keys=True)} if providers else {}


def lms_run(*args, timeout=60):
    lms = opencode_client.find_lms()
    if not lms:
        raise FileNotFoundError("LM Studio's lms command was not found. Open LM Studio once to install it.")
    return subprocess.run([lms, *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def opencode_default(c, cwd, have=None):
    """The model to run when none is named. OpenCode's /config/providers "default" holds one model per
    provider, and its LM Studio list is a catalogue: on 2026-11-27 OpenCode itself ran
    lmstudio/qwen/qwen3-coder-30b, which was not even downloaded ("No models loaded"). So a downloaded
    local model, the largest (a loaded 0.5B model is not worth more than loading a 12B one; the default
    map names one model per provider, so it says nothing); with no local model, OpenCode's first default."""
    have = local_models_cached() if have is None else have
    ids = {f"{m['runtime']}/{m['id']}": m for m in have}
    if ids:     # ponytail: "largest downloaded" as the quality proxy; hardware-aware choice if it picks badly
        return max(ids, key=lambda k: ids[k].get("size_bytes") or 0)
    return next(iter(c.models(cwd).get("default") or []), "")


def opencode_start_chat(c, cwd, text, model, system):
    """An OpenCode chat, started at once; its first message goes through opencode_send."""
    s = c.create(cwd, title=(text.split("\n")[0][:80] or None))
    opencode_send(c, s["id"], cwd, text, model, system)
    return s


def opencode_send(c, sid, cwd, text, model, system):
    """One message to an OpenCode chat, with its model named: given, else the one the chat last used
    (LM Studio unloads an idle model after an hour, and OpenCode's own fallback may not be downloaded).
    An LM Studio model not in memory is loaded first, off the request; a failed load comes back as
    the session's error."""
    if not model:
        for m in reversed(c.messages(sid, cwd) or []):
            i = m.get("info") or {}
            pv, mid = (i.get("providerID"), i.get("modelID")) if i.get("modelID") else \
                ((i.get("model") or {}).get("providerID"), (i.get("model") or {}).get("modelID"))
            if pv and mid:
                model = f"{pv}/{mid}"
                break
    lm = lmstudio_unloaded(model)
    if not lm:
        return c.prompt(sid, cwd, text, model, system)

    def go():
        try:
            lmstudio_load(lm)
            c.prompt(sid, cwd, text, model, system)
        except Exception as e:
            c._event("session.error", {"sessionID": sid, "directory": cwd,
                                       "error": {"name": "LMStudioLoad", "data": {"message": str(e)}}})
    c._event("session.status", {"sessionID": sid, "directory": cwd, "status": {"type": "busy"}})
    threading.Thread(target=go, daemon=True).start()


def lmstudio_unloaded(model):
    """The LM Studio model id of `model` ("lmstudio/<id>") when it is not in LM Studio's memory, else None
    (not LM Studio, no lms, or already loaded)."""
    runtime, mid = split_local_model(model)
    if runtime != "lmstudio" or not opencode_client.find_lms():
        return None
    try:
        loaded = json.loads(lms_run("ps", "--json", timeout=20).stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return mid
    keys = {str(x.get(k)) for x in loaded if isinstance(x, dict) for k in ("modelKey", "identifier", "path")}
    return None if mid in keys else mid


def lmstudio_load(mid):
    """LM Studio's server on, then `mid` loaded with LM Studio's own choice of context length and
    GPU placement for this machine (`lms load --auto`); unloaded after an idle hour (--ttl)."""
    if not lmstudio_status()["running"]:
        lms_run("server", "start")
    r = lms_run("load", mid, "--auto", "-y", "--ttl", "3600", timeout=900)
    if r.returncode != 0:                   # --auto needs LM Studio's Bionic backend; without it LM Studio
        r = lms_run("load", mid, "-y", "--ttl", "3600", timeout=900)   # still picks the GPU offload itself
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        raise RuntimeError(f"LM Studio could not load {mid}: " + (tail[-1] if tail else f"exit {r.returncode}"))


def lmstudio_then_launch(r, mid):
    try:
        lmstudio_load(mid)
    except Exception as e:
        r.pop("launching", None)
        return run_end(r, "failed", error=str(e))
    r["loaded"], r["live"] = True, ""
    run_launch(r)


# Downloads through LM Studio (`lms get -y`): LM Studio picks the staff pick matching the name and the
# variant that suits this machine. One job at a time; in memory.
LMS_GET = {}
_lms_get_lock = threading.Lock()


def lmstudio_get(name):
    name = str(name or "").strip()
    if not re.fullmatch(r"[\w.@:/ -]{2,200}", name) or name.startswith("-"):
        raise ValueError("a model name or search, e.g. qwen3.5-9b or qwen/qwen3.5-9b")
    lms = opencode_client.find_lms()
    if not lms:
        raise FileNotFoundError("LM Studio's lms command was not found. Install LM Studio, open it once.")
    with _lms_get_lock:
        if any(j["status"] == "running" for j in LMS_GET.values()):
            raise RuntimeError("a download is already running: wait for it to finish")
        for old in sorted(LMS_GET, key=lambda k: LMS_GET[k]["started"])[:-9]:
            LMS_GET.pop(old)
        jid = uuid.uuid4().hex[:8]
        job = LMS_GET[jid] = {"id": jid, "name": name, "status": "running", "output": "", "started": time.time()}

    def go():
        try:
            p = subprocess.Popen([lms, "get", name, "-y"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, text=True, errors="replace",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for line in p.stdout:          # progress lines (\r-separated bars come in pieces)
                job["output"] = (job["output"] + re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line))[-4000:]
            p.wait()
            job["status"] = "done" if p.returncode == 0 else "failed"
        except Exception as e:             # never a job stuck on "running"
            job["output"] += f"\n{e}"
            job["status"] = "failed"
        try:
            local_models_cached(0)          # the new model shows in every picker
            _AGENTS_CACHE.clear()
        except Exception:
            pass

    threading.Thread(target=go, daemon=True).start()
    return job


def lmstudio_status():
    """LM Studio: its CLI installed, and its server answering on the default port."""
    installed = bool(opencode_client.find_lms())
    running = installed and opencode_client._get_json("http://127.0.0.1:1234/v1/models", timeout=0.5) is not None
    return {"installed": installed, "running": running}


# ---------------------------------------------------------------- desk · p6c: the Local models screen
# GET /api/local/models feeds the screen: this machine, LM Studio's server, what is loaded and downloaded,
# and a short list to download, each with a fit verdict. POST /api/local/server (on/off), /api/local/load,
# /api/local/unload; downloads keep /api/local/get. Ids are checked against what `lms` lists now, and every
# call goes through lms_run (an argument list, never a shell).

# How well a model fits this machine's memory, in bytes (GB below = 1024³ bytes, as Ember shows sizes).
# The JS twin (modelFit in index.html) must match: tests/test_frontend.js reads these three lines.
# - fits: weights up to half the memory less 2 GB. The other half stays with macOS, the editor, the agents
#   and the browser; the 2 GB go to the context (KV) cache and LM Studio's runtime.
# - tight: up to 0.7 x memory less 2 GB. macOS lets the GPU wire about two-thirds of unified memory by
#   default on a 32 GB Mac (21.3 GB; three-quarters on bigger ones): weights and cache must fit under it,
#   and the rest of the machine gets squeezed (swap, slow answers).
# - too big: above that, it does not load on the GPU, or pages to disk.
# On 32 GB: fits up to 14 GB (gemma-4-12b 6.3 GB, gpt-oss-20b 11.3 GB), tight up to 20.4 GB (a 30B coder,
# 16 GB), too big above. ponytail: a size rule, not a benchmark; ignores context length and MoE speed-ups.
FIT_SHARE = 0.5
TIGHT_SHARE = 0.7
FIT_HEADROOM = 2 * 1024 ** 3


def model_fit(size_bytes, mem_bytes):
    """"fits" | "tight" | "too big" for a model of `size_bytes` on `mem_bytes` of memory; None if either is unknown."""
    if not size_bytes or not mem_bytes:
        return None
    if size_bytes <= FIT_SHARE * mem_bytes - FIT_HEADROOM:
        return "fits"
    return "tight" if size_bytes <= TIGHT_SHARE * mem_bytes - FIT_HEADROOM else "too big"


# What to download, with the size of the variant LM Studio picks on a Mac (about; `lms get -y` decides).
LOCAL_CANDIDATES = [
    ("google/gemma-4-12b", "Gemma 4 12B", 6_773_464_929, "General use, reads images, calls tools"),
    ("openai/gpt-oss-20b", "gpt-oss 20B", 12_110_000_000, "OpenAI's open model; Codex's local mode is made for it"),
    ("qwen/qwen3-coder-30b", "Qwen3 Coder 30B", 17_190_000_000, "A coding model"),
    ("openai/gpt-oss-120b", "gpt-oss 120B", 63_390_000_000, "For machines with 96 GB or more"),
]
_HARDWARE = {}


def local_hardware():
    """{chip, ram, unified, gpus: [{name, vram}], mem}: `mem` is what fit is judged against, the RAM.
    ponytail: an NVIDIA card's VRAM is shown, not used (LM Studio splits a model between VRAM and RAM);
    judge against VRAM if that advice proves too kind on such a machine."""
    if not _HARDWARE:
        s = machine_specs()
        gpus, smi = [], shutil.which("nvidia-smi")
        if smi:
            try:
                r = subprocess.run([smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                                   capture_output=True, text=True, timeout=5,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                for line in r.stdout.splitlines():
                    name, _, mib = line.rpartition(",")
                    if name.strip() and mib.strip().isdigit():
                        gpus.append({"name": name.strip(), "vram": int(mib) * 1024 ** 2})
            except (OSError, subprocess.SubprocessError):
                pass
        _HARDWARE.update(chip=s["chip"], ram=s["ram"], unified=s["unified"], gpus=gpus, mem=s["ram"])
    return dict(_HARDWARE)


def lms_list(*args):
    """`lms <args> --json` as a list of objects; [] when lms is missing or answers oddly."""
    try:
        v = json.loads(lms_run(*args, "--json", timeout=20).stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def lmstudio_server():
    """{installed, running, port} from `lms server status --json`; the HTTP probe if it does not answer."""
    if not opencode_client.find_lms():
        return {"installed": False, "running": False, "port": None}
    try:
        j = json.loads(lms_run("server", "status", "--json", timeout=10).stdout)
        return {"installed": True, "running": bool(j["running"]), "port": j.get("port")}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        st = lmstudio_status()
        return {**st, "port": 1234 if st["running"] else None}


def local_models_view():
    """Everything the Local models screen shows, each model with its fit on this machine."""
    hw = local_hardware()
    fit = lambda b: model_fit(b, hw["mem"])
    lm = lmstudio_server()
    have = local_models_cached(0)           # fresh, and every picker gets it too
    size = {m["id"]: m.get("size_bytes") for m in have if m["runtime"] == "lmstudio"}
    loaded = [{"runtime": "lmstudio", "id": x.get("modelKey") or x.get("identifier"),
               "identifier": x.get("identifier") or x.get("modelKey"),
               "size_bytes": x.get("sizeBytes") or size.get(x.get("modelKey") or x.get("identifier"))}
              for x in (lms_list("ps") if lm["installed"] else []) if x.get("modelKey") or x.get("identifier")]
    loaded += [{"runtime": "ollama", "id": m["id"], "identifier": None, "size_bytes": m.get("size_bytes")}
               for m in have if m["runtime"] == "ollama" and m.get("loaded")]
    return {"hardware": hw, "lmstudio": lm,
            "loaded": [{**m, "fit": fit(m["size_bytes"])} for m in loaded],
            "downloaded": [{**m, "fit": fit(m.get("size_bytes"))} for m in have],
            "candidates": [{"id": i, "label": label, "size_bytes": b, "note": note, "fit": fit(b),
                            "downloaded": i in size} for i, label, b, note in LOCAL_CANDIDATES],
            "download": next((j for j in LMS_GET.values() if j["status"] == "running"), None)}


def lmstudio_server_set(on):
    """LM Studio's server on (True) or off (False), on the person's click."""
    if not isinstance(on, bool):
        raise ValueError("on: true or false")
    r = lms_run("server", "start" if on else "stop", timeout=60)
    if lmstudio_server()["running"] != on:
        raise RuntimeError(f"LM Studio's server did not {'start' if on else 'stop'}: "
                           + (r.stderr or r.stdout or "").strip()[-300:])
    return local_models_view()


def lmstudio_load_listed(mid):
    """Load a model `lms ls` lists (never a name passed through unchecked)."""
    mid = str(mid or "")
    if mid.startswith("-") or mid not in {m["id"] for m in local_models_cached(0) if m["runtime"] == "lmstudio"}:
        raise ValueError("not a model LM Studio has on this computer: " + mid[:120])
    lmstudio_load(mid)
    _AGENTS_CACHE.clear()
    return local_models_view()


def lmstudio_unload_listed(ident):
    """Unload a model `lms ps` lists, by its identifier."""
    ident = str(ident or "")
    if ident.startswith("-") or ident not in {str(x.get("identifier") or x.get("modelKey")) for x in lms_list("ps")}:
        raise ValueError("not a model LM Studio has loaded: " + ident[:120])
    r = lms_run("unload", ident, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"LM Studio could not unload {ident}: " + (r.stderr or r.stdout or "").strip()[-300:])
    _AGENTS_CACHE.clear()
    return local_models_view()


def agent_bin(name, env_var):
    """An agent CLI: its *_BIN override, else the login shell's PATH (as for claude)."""
    over = os.environ.get(env_var)
    if over and os.path.exists(os.path.expanduser(over)):
        return os.path.expanduser(over)
    return shutil.which(name, path=login_path())


def agent_env():
    """Environment for an agent's server child: Ember's, with the login PATH."""
    return child_environment(extra={"PATH": login_path()})     # scrubbed of a parent session's markers


def opencode_messages(cwd, sid, limit=40):
    """task_messages for an OpenCode session. Agent messages carry the model
    OpenCode reports and whether it runs here ("local") or not ("hosted")."""
    c, out, where = opencode(), [], {}
    for m in c.messages(sid, cwd) or []:
        info = m.get("info") or {}
        model = f"{info.get('providerID')}/{info.get('modelID')}" if info.get("providerID") else None
        if model and model not in where:
            try:
                where[model] = c.where(cwd, info["providerID"], info["modelID"])
            except opencode_client.Error:
                where[model] = None
        for part in m.get("parts") or []:
            if part.get("type") == "text" and (part.get("text") or "").strip() and not part.get("synthetic"):
                msg = {"role": "user" if info.get("role") == "user" else "agent", "text": part["text"]}
                if model and msg["role"] == "agent":
                    msg.update(model=model, where=where[model])
                out.append(msg)
            elif part.get("type") == "tool":
                st = part.get("state") or {}
                what = st.get("title") or (st.get("input") or {}).get("command") or ""
                out.append({"role": "tool", "text": f"{part.get('tool')}: {what} ({st.get('status')})"})
        err = info.get("error") or {}
        if err:                                 # a failed turn may have no text at all
            out.append({"role": "tool", "text": "stopped" if err.get("name") == "MessageAbortedError" else
                        f"error: {(err.get('data') or {}).get('message') or err.get('name')}"})
    return out[-limit:]


def opencode_status():
    c = opencode()
    return {"found": bool(c.binary), "binary": c.binary if isinstance(c.binary, str) else "fake",
            "running": c.alive(), "version": c.version, "seq": c.seq,
            "pending": list(c.pending.values())}


# ---------------------------------------------------------------- config inventory
#
# What is actually installed in ~/.claude — agents, skills, commands, rules,
# hooks, plugins, MCP servers — and roughly what each costs you in context.
#
# The distinction that matters: CLAUDE.md and rules/ are pasted into EVERY
# request, and so are the one-line descriptions of every agent, skill and
# command. Their bodies are not: those load only when dispatched or invoked.
# So a 40 kB skill is nearly free until you use it, while a 40 kB rules file
# is a tax on every single turn. The pane separates the two.
#
# Metadata only — never file contents, and never MCP server args or env, which
# routinely hold API keys.

TOKENS_PER_BYTE = 0.25          # ~4 chars per token; good enough to rank by
CONFIG_MAX_ITEMS = 400


def read_frontmatter(path, limit=8192):
    """name/description out of a YAML front-matter block, without a YAML parser."""
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(limit)
    except OSError:
        return out
    if not head.startswith("---"):
        return out
    end = head.find("\n---", 3)
    if end == -1:
        return out
    key = None
    for line in head[3:end].splitlines():
        m = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if m:
            key = m.group(1).lower()
            val = m.group(2).strip().strip("'\"")
            if key in ("name", "description", "model", "argument-hint"):
                out[key] = val
            continue
        # folded/continued value (description: >- style)
        if key in out and line.startswith((" ", "\t")):
            out[key] = (out[key] + " " + line.strip()).strip()
    return out


def first_heading(path, limit=4096):
    """A markdown file's first `# heading`, used when it has no front matter."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh.read(limit).splitlines():
                if line.startswith("#"):
                    return line.lstrip("#").strip()
    except OSError:
        pass
    return ""


def est_tokens(n_bytes):
    return int(n_bytes * TOKENS_PER_BYTE)


def config_item(path, always_loaded, desc=None, extra=None):
    st = path.stat()
    d = desc if desc is not None else ""
    item = {"name": path.stem if path.name != "SKILL.md" else path.parent.name,
            "path": str(path), "bytes": st.st_size, "mtime": st.st_mtime,
            "description": truncate(d, 300),
            # always-loaded components cost their whole body every turn;
            # on-demand ones only cost their description until invoked
            "tokens": est_tokens(st.st_size),
            "resident": est_tokens(st.st_size if always_loaded else len(d)),
            "always": always_loaded}
    item.update(extra or {})
    return item


def _md_group(root, sub, always, glob="*.md", nested=None):
    d = root / sub
    items = []
    if not d.is_dir():
        return items
    paths = sorted(d.glob(nested) if nested else d.glob(glob))
    for f in paths[:CONFIG_MAX_ITEMS]:
        if not f.is_file():
            continue
        fm = read_frontmatter(f)
        # nested files keep their subfolder so pipeline/workflow ≠ workflow
        rel = f.relative_to(d).with_suffix("")
        items.append(config_item(f, always,
                                 fm.get("description") or first_heading(f),
                                 {"name": rel.as_posix()} if len(rel.parts) > 1
                                 and f.name != "SKILL.md" else None))
    return items


# A file in hooks/ is not necessarily a Claude Code hook. Some are libraries
# other hooks call, some are git hooks. Only flag the ones that read a hook
# payload on stdin or say which event they want — the rest are just files.
# Claude Code's documented events (code.claude.com/docs/en/hooks, 2026-09).
HOOK_EVENTS = (
    "SessionStart", "Setup", "UserPromptSubmit", "UserPromptExpansion",
    "PreToolUse", "PermissionRequest", "PermissionDenied", "PostToolUse",
    "PostToolUseFailure", "PostToolBatch", "Notification", "MessageDisplay",
    "SubagentStart", "SubagentStop", "TaskCreated", "TaskCompleted", "Stop",
    "StopFailure", "TeammateIdle", "InstructionsLoaded", "ConfigChange",
    "CwdChanged", "DirectoryAdded", "FileChanged", "WorktreeCreate",
    "WorktreeRemove", "PreCompact", "PostCompact", "PreModelSwitch",
    "PostModelSwitch", "Elicitation", "ElicitationResult", "SessionEnd")


def declared_hook_event(path, limit=4096):
    """`Hook Event: PreCompact` in a file's own header comment, if present."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(limit)
    except OSError:
        return None
    m = re.search(r"hook\s+event\s*:\s*([A-Za-z]+)", head, re.I)
    if m:
        for ev in HOOK_EVENTS:
            if m.group(1).lower() == ev.lower():
                return ev
    return None


def looks_like_a_hook(path, limit=4096):
    """Does this file consume a hook payload, or name its own event?"""
    if declared_hook_event(path):
        return True
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(limit)
    except OSError:
        return False
    return ("tool_input" in head or "hook_event_name" in head
            or "tool_name" in head)


HOOK_SCRIPT_SUFFIXES = (".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".rb", ".pl")


def hook_script_name(argv):
    """The script a hook command runs — `python3 /a/b/pre-compact.py` is the
    hook `pre-compact.py`, not `python3`."""
    for a in argv:
        if a.startswith("-"):
            continue
        if a.lower().endswith(HOOK_SCRIPT_SUFFIXES):
            return Path(a).name
    return Path(argv[0]).name if argv else "?"


def hook_registrations(settings):
    """event -> [command basenames], from a settings.json hooks block."""
    out = {}
    for event, entries in (settings.get("hooks") or {}).items():
        cmds = []
        for entry in entries if isinstance(entries, list) else []:
            for h in (entry.get("hooks") or []):
                c = str(h.get("command", "")).strip()
                if not c:
                    # http / prompt / agent / mcp_tool hooks run no command
                    kind = str(h.get("type") or "?")
                    detail = h.get("url") or h.get("tool") or h.get("server") or ""
                    if kind == "http" and detail:
                        detail = urllib.parse.urlparse(str(detail)).netloc or detail
                    cmds.append(f"{kind}: {detail}" if detail else kind)
                    continue
                # commands are quoted shell strings; paths contain spaces
                try:
                    argv = shlex.split(c)
                except ValueError:
                    argv = [c]
                cmds.append(hook_script_name(argv))
        out[event] = cmds
    return out


def mcp_servers(root, scope=None):
    """name -> transport, from the places Claude Code actually keeps them.

    Global servers live in ~/.claude.json's `mcpServers`; project ones under
    `projects[<cwd>].mcpServers` in the same file, or in a project .mcp.json.
    Names and transports only — the entries hold args and env, i.e. API keys."""
    out = {}

    def take(d):
        for name, spec in (d or {}).items():
            if isinstance(spec, dict):
                out[name] = str(spec.get("type") or "stdio")

    try:
        # a project's servers sit in the active profile's file, not in project/.claude
        conf = json.loads(claude_json_path(root if scope is None else None).read_text())
    except (OSError, ValueError):
        conf = {}
    if scope is None:                       # the global ~/.claude inventory
        take(conf.get("mcpServers"))
    else:                                   # a project's own .claude
        take(((conf.get("projects") or {}).get(str(scope)) or {}).get("mcpServers"))
        try:
            take(json.loads((Path(scope) / ".mcp.json").read_text()).get("mcpServers"))
        except (OSError, ValueError):
            pass
    return out


def config_inventory(root, scope=None):
    """One .claude directory's worth of installed components.

    `scope` is the project directory when this is a project-level .claude, and
    None for the global one — it decides which MCP servers apply."""
    root = Path(root)
    if not root.is_dir() and scope is None:
        return None
    # a project can have no .claude/ at all and still have MCP servers wired to
    # it in ~/.claude.json — that is worth a row, so keep going
    groups = []

    # --- always resident: the instruction files themselves
    memory = []
    for name in ("CLAUDE.md",):
        f = root / name
        if f.is_file():
            memory.append(config_item(f, True, "project/global instructions"))
    # rules/ is loaded recursively — a flat glob hid whole subfolders
    memory += _md_group(root, "rules", True, nested="**/*.md")
    if memory:
        groups.append({"key": "memory", "label": "Instructions (every turn)",
                       "always": True, "items": memory})

    # --- descriptions resident, bodies on demand
    for key, sub, label, glob, nested in (
            ("agents", "agents", "Agents", "*.md", None),
            ("skills", "skills", "Skills", None, "*/SKILL.md"),
            ("commands", "commands", "Commands", "*.md", None)):
        items = _md_group(root, sub, False, glob or "*.md", nested)
        if items:
            groups.append({"key": key, "label": label, "always": False,
                           "items": items})

    # --- hooks: files on disk, annotated with the events they are wired to
    settings = {}
    for name in ("settings.json", "settings.local.json"):
        try:
            loaded = json.loads((root / name).read_text())
        except (OSError, ValueError):
            continue
        # shallow-merge, but never let a file without a `hooks` key erase one
        for k, v in loaded.items():
            if k == "hooks" and isinstance(v, dict):
                settings.setdefault("hooks", {}).update(v)
            else:
                settings[k] = v
    regs = hook_registrations(settings)
    wired = {c: ev for ev, cmds in regs.items() for c in cmds}
    hooks = []
    hd = root / "hooks"
    if hd.is_dir():
        for f in sorted(hd.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            event = wired.get(f.name)
            if event:
                desc, orphan = event, False
            elif looks_like_a_hook(f):
                want = declared_hook_event(f)
                desc = ("expects " + want + ", not registered" if want
                        else "hook-shaped, but no settings.json event points at it")
                orphan = True
            else:
                # a helper the other hooks call, or a git hook that happens to
                # live here — not something settings.json should point at
                desc, orphan = "helper script (not a Claude Code hook)", False
            hooks.append(config_item(f, False, desc,
                                     {"event": event, "orphan": orphan}))
    # hooks registered from elsewhere on the filesystem still deserve a row
    for ev, cmds in regs.items():
        for c in cmds:
            if not any(h["name"] == Path(c).stem for h in hooks):
                hooks.append({"name": Path(c).stem, "path": None, "bytes": 0,
                              "mtime": 0, "description": ev + " · registered from "
                              "outside " + str(hd),
                              "tokens": 0, "resident": 0, "always": False,
                              "event": ev, "orphan": False})
    if hooks:
        groups.append({"key": "hooks", "label": "Hooks", "always": False,
                       "items": hooks, "events": regs})

    # --- plugins and MCP servers: names only, never args or env
    ext = []
    for name, on in (settings.get("enabledPlugins") or {}).items():
        ext.append({"name": name, "path": None, "bytes": 0, "mtime": 0,
                    "description": "plugin · " + ("enabled" if on else "disabled"),
                    "tokens": 0, "resident": 0, "always": False})
    for name, kind in sorted(mcp_servers(root, scope).items()):
        ext.append({"name": name, "path": None, "bytes": 0, "mtime": 0,
                    "description": kind + " MCP server — its tool schemas are "
                                   "resident once connected",
                    "tokens": 0, "resident": 0, "always": False})
    if ext:
        groups.append({"key": "ext", "label": "Plugins & MCP", "always": False,
                       "items": ext})

    resident = sum(i["resident"] for g in groups for i in g["items"])
    ondemand = sum(i["tokens"] - i["resident"] for g in groups for i in g["items"])
    return {"root": str(root), "groups": groups,
            "resident": resident, "ondemand": ondemand,
            "count": sum(len(g["items"]) for g in groups)}


def config_view(cwd=None):
    """Global config, plus the project's own .claude when it has one."""
    out = {"user": config_inventory(CLAUDE_ROOT), "project": None}
    if cwd:
        try:
            p = safe_home_path(cwd) / ".claude"
        except (ValueError, OSError):
            p = None
        if p and p.resolve() != Path(CLAUDE_ROOT).resolve():
            inv = config_inventory(p, scope=p.parent)
            out["project"] = inv if inv and inv["count"] else None
    return out


# ---------------------------------------------------------------- optional add-ons
#
# addons.json (next to this file) lists Claude Code add-ons the dashboard can
# offer: graphify and /improve power features here; the rest are suggestions.
# This only DETECTS what is installed. Installing happens in a visible
# terminal tab, with commands taken from that file and shown to the user
# first — never from anything a request supplies.

ADDONS_FILE = HERE / "addons.json"
ADDON_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,40}")


def installed_plugins(root=None):
    try:
        data = json.loads((Path(root or CLAUDE_ROOT) / "plugins" /
                           "installed_plugins.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    plugins = data.get("plugins", data) if isinstance(data, dict) else {}
    return set(plugins) if isinstance(plugins, dict) else set()


def addon_installed(check, root=None, plugins=None):
    root = Path(root or CLAUDE_ROOT)
    kind, name = (check or {}).get("kind"), str((check or {}).get("name") or "")
    if not name or "/" in name or "\\" in name or ".." in name:
        return False
    if kind == "skill":
        return (root / "skills" / name / "SKILL.md").is_file()
    if kind == "command":
        return (root / "commands" / (name + ".md")).is_file()
    if kind == "plugin":
        return name in (installed_plugins(root) if plugins is None else plugins)
    if kind in ("statusline", "hook"):      # our own tees, found in settings.json
        try:
            st = json.loads((root / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if kind == "statusline":
            return name in str((st.get("statusLine") or {}).get("command", ""))
        # `arg` tells our tees apart: the event tee and the guard share a file
        arg = (check or {}).get("arg")
        return any(name in cmd and (not arg or cmd.split()[-1:] == [arg])
                   for entries in (st.get("hooks") or {}).values()
                   if isinstance(entries, list)
                   for e in entries for h in (e.get("hooks") or [])
                   for cmd in [str(h.get("command", ""))])
    if kind == "program":       # an agent CLI: on the login PATH (Codex also in the ChatGPT app)
        if name == "soffice":   # LibreOffice: also where its installers put it, off PATH
            return office_bin() is not None
        return bool(agent_bin("codex", "CODEX_BIN") or codex_client.find_codex()) if name == "codex" else program_on_path(name)
    if kind == "venv":          # a converter in its own venv (document preview)
        return name == "markitdown" and markitdown_bin() is not None
    if kind == "mcp":           # `claude mcp add` writes ~/.claude.json (next to ~/.claude)
        try:
            conf = json.loads(claude_json_path(root).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        scopes = [conf.get("mcpServers")] + [p.get("mcpServers") for p in
                                             (conf.get("projects") or {}).values()
                                             if isinstance(p, dict)]
        return any(isinstance(m, dict) and name in m for m in scopes)
    return False


def program_on_path(name):
    if name == "claude":
        return bool(find_claude())
    return bool(shutil.which(name, path=login_path()))


def host_os():
    return ("windows" if os.name == "nt"
            else "mac" if sys.platform == "darwin" else "linux")


def hooks_cmd(exe=None, here=None, frozen=None, windows=None):
    """The shell words that run tools/devtools_hooks.py with the interpreter
    running Ember (a frozen Ember.exe runs it itself: `Ember.exe
    devtools_hooks.py …`), so no system Python is needed. Quoted for the
    install terminal's shell."""
    exe = exe or sys.executable
    here = str(here or HERE)       # a string: a host Path would flip the separators
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    windows = os.name == "nt" if windows is None else windows
    if "/AppTranslocation/" in here.replace("\\", "/"):
        # macOS runs a downloaded app from a random read-only copy until it
        # is moved: hooks pointing there would break on the next launch.
        # `false` stops the && chain without closing the terminal.
        return "echo Move Ember to the Applications folder, reopen it, then retry && false"
    if not frozen:
        # the target OS's path flavour, not the host's (tests build both)
        flavour = PureWindowsPath if windows else PurePosixPath
        argv = [exe, str(flavour(here, "tools", "devtools_hooks.py"))]
    elif windows:
        # Ember.exe is a windowed program: an interactive cmd would not wait
        # for it, so the && chain would run on (and lose its exit code)
        return 'start "" /wait ' + subprocess.list2cmdline([exe, "devtools_hooks.py"])
    else:
        argv = [exe, "devtools_hooks.py"]
    return (subprocess.list2cmdline(argv) if windows
            else " ".join(shlex.quote(a) for a in argv))


def addons_status(root=None, manifest=None):
    """Every add-on in addons.json with: installed?, missing prerequisites,
    and the install commands for this OS."""
    try:
        data = json.loads(Path(manifest or ADDONS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"platform": None, "addons": []}
    osname = host_os()
    plat = "windows" if osname == "windows" else "posix"
    plugins = installed_plugins(root)
    # {hooks} = how to run our own tees; {app} = this checkout (older lists)
    app = f'"{HERE}"' if " " in str(HERE) else str(HERE)
    subst = {"{hooks}": hooks_cmd(), "{app}": app,      # {appdata}: Ember's data folder
             "{appdata}": f'"{APP_DIR}"' if " " in str(APP_DIR) else str(APP_DIR)}

    def fill(c):
        for k, v in subst.items():
            c = c.replace(k, v)
        return c
    out = []
    for a in data.get("addons", []):
        if not ADDON_ID_RE.fullmatch(str(a.get("id", ""))):
            continue
        cmds = [fill(str(c)) for c in (a.get("install") or {}).get(plat) or []]
        # ticking an installed add-on reinstalls it: a clean redo for when an
        # install was interrupted (app closed mid-way) or left it half-working
        redo = [fill(str(c))
                for c in (a.get("reinstall") or {}).get(plat) or []] or cmds
        out.append({"id": a["id"], "name": a.get("name", a["id"]),
                    "used_by_app": bool(a.get("used_by_app")),
                    "agent": bool(a.get("agent")),        # an agent Ember can run tasks with
                    "default": bool(a.get("default")),
                    "badge": str(a.get("badge") or ""),
                    "unlocks": a.get("unlocks", ""), "source": a.get("source", ""),
                    "installed": addon_installed(a.get("check"), root, plugins),
                    "missing_needs": [n for n in a.get("needs", [])
                                      if not program_on_path(n)],
                    "commands": [str(c) for c in cmds],
                    "reinstall": [str(c) for c in redo]})
    # winget is missing on older Windows 10 and many managed PCs: fall back to
    # each program's official installer (install["windows-nowinget"])
    variant = osname
    if osname == "windows" and not program_on_path("winget"):
        variant = "windows-nowinget"
    prereqs = {}
    for key, pr in (data.get("prerequisites") or {}).items():
        if not ADDON_ID_RE.fullmatch(str(key)):
            continue
        prereqs[key] = {"name": pr.get("name", key), "url": pr.get("url", ""),
                        "installed": program_on_path(key),
                        "needs": [n for n in pr.get("needs", [])],
                        "commands": [str(c) for c in
                                     (pr.get("install") or {}).get(variant)
                                     or (pr.get("install") or {}).get(osname) or []],
                        "note": (pr.get("note") or {}).get(osname, "")}
    return {"platform": plat, "os": osname, "addons": out,
            "prerequisites": prereqs}


# ---------------------------------------------------------------- document preview
#
# .docx / .pptx / .xlsx as markdown text, read before it goes to an agent.
# The converter is MarkItDown (github.com/microsoft/markitdown, MIT), in its own
# venv in Ember's data folder, set up from the Add-ons pane (never at startup).
# Ember only runs its CLI, never imports it. MARKITDOWN_BIN overrides the path.

DOC_TYPES = (".docx", ".pptx", ".xlsx")
DOC_MAX_BYTES = 50 * 1024 * 1024
DOC_MAX_CHARS = 1_000_000
DOC_TIMEOUT_S = 120
_doc_cache = {}                 # (path, mtime_ns, size) -> response


def markitdown_bin():
    """The converter's executable, or None when it is not set up."""
    exe = os.environ.get("MARKITDOWN_BIN") or str(
        APP_DIR / "markitdown" / ("Scripts/markitdown.exe" if os.name == "nt"
                                  else "bin/markitdown"))
    return exe if Path(exe).is_file() else None


def doc_markdown(raw):
    """(status, body) for /api/doc/markdown: the document's text as markdown,
    with the sha256 of the exact bytes converted (the revision an agent gets)."""
    f = safe_home_path(raw)
    if f.suffix.lower() not in DOC_TYPES:
        return 415, {"error": "Preview as text works for .docx, .pptx and .xlsx files."}
    if is_sensitive(f.name):
        return 403, {"error": "refused: file looks like it contains secrets"}
    if not f.is_file():
        return 404, {"error": "no such file"}
    st = f.stat()
    if st.st_size > DOC_MAX_BYTES:
        return 413, {"error": "file too large to preview (over 50 MB)"}
    exe = markitdown_bin()
    if not exe:
        return 503, {"error": "Document preview is not set up: install MarkItDown "
                              "from Add-ons.", "setup": True}
    key = (str(f), st.st_mtime_ns, st.st_size)
    if key in _doc_cache:
        return 200, _doc_cache[key]
    data = f.read_bytes()       # hashed and converted: the same bytes
    try:
        # stdin + an extension hint: no path on the command line, and nothing
        # can change between the hash and the conversion
        r = subprocess.run([exe, "-x", f.suffix.lower()[1:]], input=data,
                           capture_output=True, timeout=DOC_TIMEOUT_S,
                           env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                           **({"creationflags": 0x08000000} if os.name == "nt" else {}))
    except subprocess.TimeoutExpired:
        return 504, {"error": f"MarkItDown took more than {DOC_TIMEOUT_S} s"}
    except OSError as e:
        return 500, {"error": f"could not run MarkItDown: {e}"}
    if r.returncode:
        why = (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["no details"])[-1]
        return 422, {"error": "MarkItDown could not convert this file: " + why[:300]}
    text = r.stdout.decode("utf-8", "replace")
    out = {"markdown": text[:DOC_MAX_CHARS], "truncated": len(text) > DOC_MAX_CHARS,
           "path": str(f), "mtime": st.st_mtime, "size": st.st_size,
           "sha256": hashlib.sha256(data).hexdigest()}
    if len(_doc_cache) >= 32:
        _doc_cache.clear()      # ponytail: drop-all bound, an LRU if people flip between many docs
    _doc_cache[key] = out
    return 200, out


# ---------------------------------------------------------------- decks as slides (LibreOffice)
#
# A .pptx (and other office files) shown as pages: LibreOffice's soffice converts
# it to PDF on this computer, PDF.js shows it. Optional: set up from the Add-ons
# pane; without it a deck is read as text (MarkItDown above). SOFFICE_BIN
# overrides where it is looked for.

# no .key: Keynote shares it with private keys, which is_sensitive refuses (referee 2026-11-27 L3)
OFFICE_TYPES = (".pptx", ".ppt", ".odp", ".docx", ".doc", ".odt")
OFFICE_MAX_BYTES = 100 * 1024 * 1024
OFFICE_TIMEOUT_S = 120
OFFICE_CACHE_MAX = 64                   # PDFs kept in office-cache/, oldest dropped
OFFICE_CACHE_BYTES = 512 * 1024 * 1024  # and at most this much in all
_office_lock = threading.Lock()         # ponytail: one conversion at a time; soffice is heavy anyway


def office_bin():
    """LibreOffice's soffice, or None: SOFFICE_BIN, the login PATH, then where
    the installers put it (the macOS app does not add itself to PATH)."""
    over = os.environ.get("SOFFICE_BIN")
    if over:
        over = os.path.expanduser(over)
        return over if os.path.isfile(over) else None
    found = shutil.which("soffice", path=login_path())
    if found:
        return found
    if sys.platform == "darwin":
        places = ["/Applications/LibreOffice.app/Contents/MacOS/soffice",
                  str(Path.home() / "Applications/LibreOffice.app/Contents/MacOS/soffice")]
    elif os.name == "nt":
        places = [str(Path(os.environ.get(v) or "C:\\Program Files") / "LibreOffice" / "program" / "soffice.exe")
                  for v in ("ProgramFiles", "ProgramFiles(x86)")]
    else:
        places = ["/usr/lib/libreoffice/program/soffice", "/opt/libreoffice/program/soffice"]
    return next((p for p in places if os.path.isfile(p)), None)


def office_pdf(raw):
    """(status, PDF bytes | error dict) for /api/office/pdf. Cached in
    office-cache/ by path + mtime + size, so a deck converts once per revision."""
    f = safe_home_path(raw)
    if f.suffix.lower() not in OFFICE_TYPES:
        return 415, {"error": "Slides preview works for " + ", ".join(OFFICE_TYPES) + " files."}
    if is_sensitive(f.name):
        return 403, {"error": "refused: file looks like it contains secrets"}
    if not f.is_file():
        return 404, {"error": "no such file"}
    st = f.stat()
    if st.st_size > OFFICE_MAX_BYTES:
        return 413, {"error": "file too large to convert (over 100 MB)"}
    exe = office_bin()
    if not exe:
        return 503, {"error": "Showing slides needs LibreOffice: install the LibreOffice add-on from Add-ons.",
                     "setup": True, "addon": "libreoffice"}
    cache = APP_DIR / "office-cache"
    out = cache / (hashlib.sha256(f"{f}\0{st.st_mtime_ns}\0{st.st_size}".encode("utf-8", "surrogatepass"))
                   .hexdigest()[:32] + ".pdf")
    try:                                    # outside the lock: an eviction can remove it meanwhile
        return 200, out.read_bytes()
    except FileNotFoundError:
        pass
    with _office_lock:
        if out.is_file():                   # converted while this request waited
            return 200, out.read_bytes()
        cache.mkdir(parents=True, exist_ok=True)
        # inside the cache folder: the result is renamed into place on the same disk
        work = Path(tempfile.mkdtemp(dir=cache, prefix=".convert-"))
        try:
            # a throwaway profile: never the person's LibreOffice settings, and no
            # clash with a LibreOffice window already open
            argv = [exe, "-env:UserInstallation=" + (work / "profile").as_uri(), "--headless",
                    "--norestore", "--nologo", "--convert-to", "pdf", "--outdir", str(work / "out"), str(f)]
            try:
                r = subprocess.run(argv, capture_output=True, timeout=OFFICE_TIMEOUT_S,
                                   stdin=subprocess.DEVNULL, **NO_WINDOW)
            except subprocess.TimeoutExpired:
                # ponytail: kills the soffice launched; a wrapper script's soffice.bin child can
                # outlive it (Linux): a process group kill if that shows up
                return 504, {"error": f"LibreOffice took more than {OFFICE_TIMEOUT_S} s"}
            except OSError as e:
                return 500, {"error": f"could not run LibreOffice: {e}"}
            pdf = work / "out" / (f.stem + ".pdf")
            data = pdf.read_bytes() if pdf.is_file() else b""
            if not data.startswith(b"%PDF"):
                why = (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["no details"])[-1]
                return 422, {"error": "LibreOffice could not convert this file: " + why[:300]}
            os.replace(pdf, out)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        kept = []
        for p in cache.glob("*.pdf"):
            try:
                kept.append((p.stat().st_mtime, p.stat().st_size, p))
            except OSError:
                pass
        kept.sort()                         # oldest first; the newest is never dropped
        total = sum(k[1] for k in kept)
        for n, (_, size, old) in enumerate(kept[:-1]):
            if len(kept) - n <= OFFICE_CACHE_MAX and total <= OFFICE_CACHE_BYTES:
                break
            try:
                old.unlink()
                total -= size
            except OSError:
                pass
    return 200, data


# ---------------------------------------------------------------- improve reports
#
# The /improve retrospective (github.com/TerenceBristol/claude-improve) runs
# from a SessionEnd hook and drops a dated markdown report per project. The
# plan pane links the newest one; previews go through /api/fs/file.

IMPROVE_DIR = Path.home() / ".claude" / "improve-reports"


def improve_reports(slug, limit=8):
    d = IMPROVE_DIR / re.sub(r"[^A-Za-z0-9._-]", "-", slug or "")
    if not d.is_dir():
        return {"dir": str(d), "reports": []}
    try:
        files = [p for p in d.glob("*.md") if p.is_file()]
    except OSError:
        files = []
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    now = time.time()
    out = []
    for f in files:
        st = f.stat()
        # a finished run that wrote nothing past the header is not a report
        if st.st_size < IMPROVE_MIN_REPORT and now - st.st_mtime > 600:
            continue
        out.append({"path": str(f), "name": f.name,
                    "mtime": st.st_mtime, "size": st.st_size})
        if len(out) >= limit:
            break
    return {"dir": str(d), "reports": out}


# The retrospective itself runs detached, so it survives the server exiting
# (that is the whole point: it fires when you quit the app).

IMPROVE_MIN_TRANSCRIPT = 20 * 1024      # don't analyse a three-message session
IMPROVE_MIN_INTERVAL = 3 * 3600         # at most one retrospective per project
IMPROVE_MIN_REPORT = 400                # a header and nothing else
IMPROVE_TIMEOUT = "1800"                # seconds; enforced by a watchdog

IMPROVE_PROMPT = """/improve

This run was started automatically by Ember when a Claude Code
session closed. There is no live conversation to review, so analyse the
transcript of the session that just ended instead:

  transcript: {transcript}
  project:    {cwd}

Skip the scope question — use "current conversation only" scope, reading that
transcript as the conversation. REPORT ONLY: do not modify CLAUDE.md, settings,
skills, rules, memory or learnings files; you have read-only tools on purpose.
Write the findings list to stdout as markdown, most important first, each with
the file it would change and the exact edit you would propose. If nothing in
this session is worth changing, say so in one line and stop.
"""


def improve_enabled():
    if os.environ.get("CDL_IMPROVE", "1") == "0":
        return False
    return bool(state_read().get("improve", True))


def project_dir_for_cwd(root, cwd):
    """Claude Code's transcript folder for `cwd`. Its naming rule (every
    non-alphanumeric → "-", long paths truncated + hashed) is undocumented
    and drifts between versions, so guess first, then look the cwd up in
    the sessions themselves — a lookup cannot drift."""
    pdir = projects_dir(root)
    for guess in (re.sub(r"[^A-Za-z0-9]", "-", str(cwd)), mangle_cwd(cwd)):
        if (pdir / guess).is_dir():
            return pdir / guess
    for p in list_projects(root):             # authoritative cwd per project
        if p["path"] == str(cwd):
            return pdir / p["slug"]
    return None


def mangle_cwd(cwd):
    """Folder name for OUR improve-reports/ (not Claude Code's rule — see
    project_dir_for_cwd for finding its transcripts)."""
    return re.sub(r"[/ .]", "-", str(cwd))


def improve_stamp_ok(slug):
    """Rate-limit: one retrospective per project per IMPROVE_MIN_INTERVAL."""
    stamp = IMPROVE_DIR / re.sub(r"[^A-Za-z0-9._-]", "-", slug) / ".last-run"
    try:
        return time.time() - stamp.stat().st_mtime >= IMPROVE_MIN_INTERVAL
    except OSError:
        return True                   # never run for this project


def improve_stamp_write(slug):
    stamp = IMPROVE_DIR / re.sub(r"[^A-Za-z0-9._-]", "-", slug) / ".last-run"
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(time.time()))
    except OSError:
        pass


def spawn_improve(cwd, transcript, root=None):
    """Kick off a /improve retrospective for a just-closed session, detached.

    Read-only by construction (Read/Grep/Glob only), rate-limited, and skipped
    entirely for short sessions. Never runs inside a retrospective's own
    session — CDL_IMPROVE_RUN stops the obvious recursion."""
    if not cwd or not improve_enabled() or os.environ.get("CDL_IMPROVE_RUN"):
        return None
    # without the command, `claude -p "/improve …"` would burn a request on
    # an unknown slash command every time a session closes
    if not (addon_installed({"kind": "command", "name": "improve"}, root)
            or (Path(cwd) / ".claude" / "commands" / "improve.md").is_file()):
        return None
    claude = find_claude()
    if not claude:
        return None
    try:
        if not transcript or transcript.stat().st_size < IMPROVE_MIN_TRANSCRIPT:
            return None
    except OSError:
        return None
    slug = mangle_cwd(cwd)
    if not improve_stamp_ok(slug):
        return None
    d = IMPROVE_DIR / re.sub(r"[^A-Za-z0-9._-]", "-", slug)
    d.mkdir(parents=True, exist_ok=True)
    out = d / (time.strftime("%Y-%m-%d_%H%M") + ".md")
    prompt = IMPROVE_PROMPT.format(transcript=transcript, cwd=cwd)
    env = child_config_env(child_environment(extra={"CDL_IMPROVE_RUN": "1", "PATH": login_path()}), root)
    header = (f"# Retrospective — {Path(cwd).name}\n\n"
              f"*{time.strftime('%Y-%m-%d %H:%M')} · session "
              f"`{transcript.stem}` · read-only run started by "
              f"Ember when the session closed.*\n\n---\n\n")
    try:
        fh = open(out, "w", encoding="utf-8")
        fh.write(header)
        fh.flush()
        run = [claude, "-p", prompt, "--allowedTools", "Read", "Grep", "Glob"]
        kw = {}
        if os.name == "nt":
            # no fork, no sh: detach so quitting the app does not take it down.
            # There is no watchdog here — `claude -p` exits on its own.
            kw["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x8)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))
            argv = run
        else:
            # a tiny sh wrapper gives us a timeout without depending on
            # `timeout`, which macOS does not ship
            kw["start_new_session"] = True
            argv = ["/bin/sh", "-c",
                    '"$0" "$@" & p=$!; '
                    '(sleep ' + IMPROVE_TIMEOUT + '; kill $p 2>/dev/null) & '
                    'w=$!; wait $p; kill $w 2>/dev/null'] + run
        subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                         stdout=fh, stderr=subprocess.STDOUT, close_fds=True, **kw)
        fh.close()
        improve_stamp_write(slug)     # only burn the rate-limit window on success
        return str(out)
    except OSError:
        try:
            fh.close()
            out.unlink()
        except OSError:
            pass
        return None


# ---------------------------------------------------------------- embedded terminal
#
# Runs a real PTY (claude CLI or your shell) and streams it to the browser
# over Server-Sent Events; input comes back via POST. Localhost only.
#
# Offsets are ABSOLUTE: every byte the child has ever produced counts, and a
# client's position only ever moves forward. `buf` holds a bounded tail of that
# stream, so a position must be translated (`pos - discarded`) before it can
# index into it. Treating a position as a plain index into `buf` breaks the
# moment the front gets trimmed.

# ---------------------------------------------------------------- session-end card
#
# When a Claude terminal ends, the page shows what the session did: files
# changed since it started (git), tokens and cost, plan items ticked, and the
# retrospective. Snapshot at start, summary at exit, kept for the last few.

SUMMARIES = {}                   # term id -> summary dict
SUMMARIES_MAX = 20
SUMMARIES_LOCK = threading.Lock()


def git_out(cwd, *args):
    """stdout of a read-only git command in cwd, or None (no git, not a repo)."""
    git = shutil.which("git", path=login_path())
    if not git:
        return None
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}   # CREATE_NO_WINDOW
    try:
        # core.fsmonitor in a repo's own .git/config would run a command on
        # every diff/status: off, since these run in any folder Claude worked in
        r = subprocess.run([git, *GIT_SAFE_CONFIG, "-C", str(cwd), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=10, stdin=subprocess.DEVNULL,
                           env=dict(os.environ, GIT_NO_LAZY_FETCH="1"), **kw)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def session_snapshot(cwd, resume=None):
    head = (git_out(cwd, "rev-parse", "HEAD") or "").strip() or None
    try:
        plan0 = plan_read(cwd)["done"]
    except Exception:
        plan0 = None
    return {"started": time.time(), "head": head, "plan_done": plan0, "resume": resume,
            "root": str(CLAUDE_ROOT)}   # a profile switch later must not move this session


def session_transcript(cwd, since, resume=None, root=None):
    """The transcript this terminal wrote. A resumed session names its own;
    a new one is the newest file CREATED since the tab opened (so another
    session running in the same project is not mistaken for it). `root`: the
    profile the terminal started in."""
    d = project_dir_for_cwd(root or CLAUDE_ROOT, cwd)
    if d is None:
        return None
    if resume:
        f = d / (resume + ".jsonl")
        return f if f.is_file() else None
    # ponytail: two NEW sessions started in one project within seconds of each
    # other can still swap; pass the session id to claude if that ever matters
    best = None
    for f in d.glob("*.jsonl"):
        try:
            st = f.stat()
        except OSError:
            continue
        born = getattr(st, "st_birthtime", None)          # macOS, Windows
        if born is None:                                   # Linux: first record's time
            born = transcript_start(f)
        if born is not None and born >= since - 5 and (best is None or st.st_mtime > best[0]):
            best = (st.st_mtime, f)
    return best[1] if best else None


def transcript_start(f):
    """Timestamp of a transcript's first timestamped record, as epoch seconds."""
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for _, line in zip(range(50), fh):
                ts = (json.loads(line) or {}).get("timestamp")
                if ts:
                    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (OSError, ValueError, AttributeError):
        pass
    return None


def session_summary(cwd, snap, ended=None):
    ended = ended or time.time()
    out = {"cwd": cwd, "project": Path(cwd).name, "started": snap["started"],
           "ended": ended, "session_id": None, "title": None, "tokens": None,
           "cost_usd": None, "tools": 0, "git": None, "plan": None}
    f = session_transcript(cwd, snap["started"], snap.get("resume"), snap.get("root"))
    if f:
        try:
            d = parse_session(f)
            out.update(session_id=f.stem, title=d["title"], tokens=d["totals"],
                       tools=sum(d["tool_counts"].values()))
        except Exception:
            pass
        try:            # the Live limits tee saves the session's own cost
            st = json.loads((APP_DIR / "status" / (f.stem + ".json")).read_text(encoding="utf-8"))
            out["cost_usd"] = (st.get("cost") or {}).get("total_cost_usd")
        except (OSError, ValueError, AttributeError):
            pass
    if snap.get("head"):
        # everything since the start: commits made in the session + uncommitted work
        files = []
        for line in (git_out(cwd, *git_review_filters(cwd), "diff", "--numstat", "--no-ext-diff",
                             "--no-textconv", snap["head"], "--") or "").splitlines()[:200]:
            parts = line.split("\t", 2)
            if len(parts) == 3:
                files.append({"path": parts[2], "added": parts[0], "removed": parts[1]})
        commits = (git_out(cwd, "log", "--format=%h %s", f"{snap['head']}..HEAD") or "").splitlines()
        out["git"] = {"files": files, "commits": commits[:50]}
    try:
        pl = plan_read(cwd)
        if pl.get("file"):
            out["plan"] = {"file": pl["file"], "done": pl["done"], "total": pl["total"],
                           "ticked": (pl["done"] - snap["plan_done"]
                                      if snap.get("plan_done") is not None else None),
                           "open": [i["text"] for i in pl["items"]
                                    if i["kind"] == "task" and i["state"] != "done"][:8]}
    except Exception:
        pass
    return out


def store_summary(tid, summary):
    with SUMMARIES_LOCK:
        SUMMARIES[tid] = summary
        while len(SUMMARIES) > SUMMARIES_MAX:
            del SUMMARIES[next(iter(SUMMARIES))]


def summary_with_improve(tid):
    with SUMMARIES_LOCK:
        s = SUMMARIES.get(tid)
    if s is None:
        return None
    reps = [r for r in improve_reports(mangle_cwd(s["cwd"]))["reports"]
            if r["mtime"] >= s["ended"] - 5]
    return dict(s, improve=reps[0] if reps else None)


def _fmt_int(n):
    return f"{n:,}" if isinstance(n, int) else "—"


def session_log_entry(s):
    """A session_logs/ entry in the project's format, from facts only."""
    day = time.strftime("%Y-%m-%d", time.localtime(s["started"]))
    mins = max(1, round((s["ended"] - s["started"]) / 60))
    tok = s.get("tokens") or {}
    lines = [f"## [{day}] Session — {s.get('title') or s['project']}",
             "Status: completed", "",
             f"Recorded by Ember from the terminal that closed at "
             f"{time.strftime('%H:%M', time.localtime(s['ended']))} ({mins} min"
             + (f", session `{s['session_id']}`" if s.get("session_id") else "") + ").", "",
             "### Changes", "| File | Added | Removed |", "|---|---|---|"]
    files = (s.get("git") or {}).get("files") or []
    lines += [f"| `{f['path']}` | {f['added']} | {f['removed']} |" for f in files] or \
             ["| (no file changes recorded) | | |"]
    commits = (s.get("git") or {}).get("commits") or []
    if commits:
        lines += ["", "### Commits"] + [f"- {c}" for c in commits]
    lines += ["", "### Usage",
              f"- Output tokens: {_fmt_int(tok.get('output_tokens'))}; "
              f"peak context: {_fmt_int(tok.get('peak_context'))}; tool calls: {s.get('tools', 0)}"]
    if s.get("cost_usd") is not None:
        lines.append(f"- Cost (Claude Code's own figure): ${s['cost_usd']:.2f}")
    pl = s.get("plan")
    if pl:
        gained = f" (+{pl['ticked']} this session)" if pl.get("ticked") else ""
        lines.append(f"- Plan: {pl['done']}/{pl['total']} done{gained}")
    lines += ["", "### Design Decisions", "| Decision | Rationale | Alternatives |",
              "|---|---|---|", "| | | |", "", "### LEARN entries", "", "### Next steps"]
    lines += [f"- {t}" for t in (pl or {}).get("open", [])] or ["- "]
    return "\n".join(lines) + "\n"


def append_session_log(tid):
    """Append the entry for terminal `tid` to <project>/session_logs/<day>.md.
    Only summaries this server made are accepted: the client names a terminal,
    never a path."""
    with SUMMARIES_LOCK:
        s = SUMMARIES.get(tid)
    if s is None:
        raise KeyError(tid)
    day = time.strftime("%Y-%m-%d", time.localtime(s["started"]))
    f = Path(s["cwd"]) / "session_logs" / f"{day}.md"
    f.parent.mkdir(exist_ok=True)
    prefix = "\n" if f.exists() and f.stat().st_size else ""
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(prefix + session_log_entry(s))
    return str(f)



# ---------------------------------------------------------------- session export
# The page renders a session into one self-contained HTML file; the server
# only saves it, always into ~/Downloads (the macOS app's WKWebView has no
# blob downloads). The page picks nothing but a file name.

# --- what a waiting session is asking -----------------------------------------
# The Live activity hook records metadata only, never tool inputs. What a
# session waits on is already in its own transcript: the last tool call with
# no result yet. Read from the tail, so a 100 MB transcript costs nothing.
PENDING_TAIL = 256 * 1024


def tool_brief(name, inp):
    """One line saying what a tool call wants to do."""
    inp = inp if isinstance(inp, dict) else {}
    known = [inp.get(k) for k in ("command", "file_path", "notebook_path", "url", "pattern",
                                  "query", "skill", "description", "prompt")]
    # then any text argument (an MCP tool's), before falling back to JSON
    for v in known + list(inp.values()):
        if isinstance(v, str) and v.strip():
            v = " ".join(v.split())
            return v if len(v) <= 300 else v[:299] + "…"
    v = json.dumps(inp, ensure_ascii=False) if inp else ""
    return v if len(v) <= 300 else v[:299] + "…"


def pending_request(root, cwd, session_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(session_id or "")):
        raise ValueError("bad session id")
    d = project_dir_for_cwd(root, cwd) if cwd else None
    f = d / f"{session_id}.jsonl" if d else None
    if f is None or not f.is_file():
        return {"pending": None}
    calls, done, order = {}, set(), []
    for line in tail_lines(f, PENDING_TAIL):
        try:
            o = json.loads(line)
        except ValueError:
            continue
        msg = o.get("message") or {}
        content = msg.get("content")
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("id"):
                # one assistant message streams as several records: its id groups them
                calls[b["id"]] = {"tool": b.get("name") or "?", "msg": msg.get("id") or o.get("uuid"),
                                  "brief": tool_brief(b.get("name"), b.get("input")),
                                  "ts": o.get("timestamp")}
                order.append(b["id"])
            elif b.get("type") == "tool_result":
                done.add(b.get("tool_use_id"))
    open_ = [calls[k] for k in order if k not in done]
    if not open_:
        return {"pending": None}
    # Claude Code asks about the calls of its newest message in order: the
    # first still open is the one on screen
    newest = [c for c in open_ if c["msg"] == open_[-1]["msg"]]
    first = dict(newest[0], open=len(newest))
    first.pop("msg", None)
    return {"pending": first}


# --- review changes: the working tree against a base ---------------------------
DIFF_MAX_BYTES = 2 * 1024 * 1024
DIFF_MAX_FILES = 300
UNTRACKED_MAX_BYTES = 200 * 1024
# research repos keep data folders untracked: past this much new-file content,
# the rest are listed without being read
UNTRACKED_TOTAL_BYTES = 2 * 1024 * 1024
GIT_REVIEW_TIMEOUT = 20
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# names exactly as on disk (no octal escapes), a/ b/ whatever the user's
# diff.noprefix / mnemonicPrefix, and blank context lines kept: the line
# numbers below count them
# protocol.allow=never + GIT_NO_LAZY_FETCH: a promisor remote in the repo's
# config cannot make a diff fetch (and run its core.sshCommand); submodules
# are summarised, not diffed (their own filters would run)
NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}   # CREATE_NO_WINDOW
GIT_SAFE_CONFIG = ("-c", "core.fsmonitor=false", "-c", "protocol.allow=never",
                   "-c", "diff.submodule=short")
GIT_REVIEW_CONFIG = GIT_SAFE_CONFIG + ("-c", "core.quotePath=false",
                                       "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
                                       "-c", "diff.suppressBlankEmpty=false")


def git_unquote(name):
    """git's C-style quoting of odd file names ("a\tb", "\303\251")."""
    if not (len(name) >= 2 and name[0] == '"' and name[-1] == '"'):
        return name
    out, i, body = bytearray(), 0, name[1:-1]
    esc = {"n": 10, "t": 9, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "r": 13, "v": 11}
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in "01234567" and re.match(r"[0-7]{3}", body[i + 1:i + 4]):
                out.append(int(body[i + 1:i + 4], 8))
                i += 4
                continue
            out.append(esc.get(nxt, ord(nxt)))
            i += 2
            continue
        out += c.encode("utf-8")
        i += 1
    return out.decode("utf-8", errors="replace")


def _header_paths(rest):
    """The two names on a `diff --git a/X b/Y` line. Unambiguous when quoted
    or when both are the same file (anything but a rename, whose `rename
    from/to` lines say the names anyway)."""
    if rest.startswith('"'):
        m = re.match(r'("(?:[^"\\]|\\.)*")\s+(.*)$', rest)
        if m:
            return git_unquote(m.group(1))[2:], git_unquote(m.group(2))[2:]
    n = (len(rest) - 5) // 2
    if rest[:2] == "a/" and rest[2 + n:5 + n] == " b/" and rest[2:2 + n] == rest[5 + n:]:
        return rest[2:2 + n], rest[5 + n:]
    return None, None


def _side_path(raw):
    """The name on a ---/+++ line: unquoted, prefix dropped, and without the
    TAB git appends after a name that contains a space."""
    name = raw[4:]
    if name.endswith("\t"):
        name = name[:-1]
    if name == "/dev/null":
        return None
    name = git_unquote(name)
    return name[2:] if name[:2] in ("a/", "b/") else name


def parse_unified(text):
    """`git diff` output → [{path, old_path, status, added, removed, lines}],
    each line {t: "@" | "+" | "-" | " ", text, old, new} with 1-based numbers.
    Lines are split on "\n" only (str.splitlines also breaks on form feeds and
    U+2028, which would shift every number after them), and a hunk is read for
    exactly the number of lines its header announces."""
    files, cur = [], None
    o = n = rem_old = rem_new = 0
    rows = text.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    for raw in rows:
        if raw.endswith("\r"):
            raw = raw[:-1]
        if cur is not None and (rem_old > 0 or rem_new > 0):
            t = raw[:1] if raw else " "          # an empty line is a blank context line
            if t == "\\":                          # "\ No newline at end of file"
                continue
            if t not in "+- ":
                rem_old = rem_new = 0              # malformed: fall through to the headers
            else:
                body = raw[1:]
                cur["lines"].append({"t": t, "text": body,
                                     "old": o if t != "+" else None,
                                     "new": n if t != "-" else None})
                if t != "+":
                    o += 1
                    rem_old -= 1
                if t != "-":
                    n += 1
                    rem_new -= 1
                if t == "+":
                    cur["added"] += 1
                elif t == "-":
                    cur["removed"] += 1
                continue
        if raw.startswith("diff --git "):
            a_, b_ = _header_paths(raw[len("diff --git "):])
            cur = {"path": b_, "old_path": a_, "status": "modified",
                   "added": 0, "removed": 0, "lines": [], "binary": False}
            files.append(cur)
            continue
        if cur is None:
            continue
        if raw.startswith("new file mode"):
            cur["status"] = "added"
        elif raw.startswith("deleted file mode"):
            cur["status"] = "deleted"
        elif raw.startswith("old mode") and cur["status"] == "modified":
            cur["status"] = "mode changed"
        elif raw.startswith("rename from "):
            cur["old_path"] = git_unquote(raw[len("rename from "):])
        elif raw.startswith("rename to "):
            cur["path"], cur["status"] = git_unquote(raw[len("rename to "):]), "renamed"
        elif raw.startswith("--- "):
            cur["old_path"] = _side_path(raw)
            if cur["old_path"] is None:
                cur["status"] = "added"
        elif raw.startswith("+++ "):
            new = _side_path(raw)
            if new is None:
                cur["status"] = "deleted"
            else:
                cur["path"] = new
                if cur["status"] == "mode changed":
                    cur["status"] = "modified"
        elif raw.startswith("Binary files "):
            cur["binary"] = True
            if raw.endswith(" and /dev/null differ"):
                cur["status"] = "deleted"
            elif raw.startswith("Binary files /dev/null and "):
                cur["status"] = "added"
        elif raw.startswith("@@"):
            m = HUNK_RE.match(raw)
            if m:
                o, n = int(m.group(1)), int(m.group(3))
                rem_old = int(m.group(2)) if m.group(2) is not None else 1
                rem_new = int(m.group(4)) if m.group(4) is not None else 1
            cur["lines"].append({"t": "@", "text": raw, "old": None, "new": None})
    for f in files:
        f["path"] = f["path"] or f["old_path"] or "?"
    return files


def git_review_filters(cwd):
    """`-c` overrides that empty every clean/smudge/process filter defined in
    the repository's OWN config (.git/config, worktree, includes from them):
    with a matching .gitattributes, `git diff` would run them. Filters from
    the user's global config (git-lfs) are the user's and keep working."""
    listing = git_out(cwd, "config", "--show-scope", "--name-only", "--get-regexp", r"^filter\.")
    if listing is None:                  # git < 2.26 has no --show-scope: empty them all
        listing = "\n".join("local\t" + x for x in
                            (git_out(cwd, "config", "--name-only", "--get-regexp", r"^filter\.") or "").splitlines())
    drivers = set()
    for line in listing.splitlines():
        scope, _, key = line.partition("\t")
        if scope in ("local", "worktree", "command") and key.count(".") >= 2:
            drivers.add(key[len("filter."):key.rindex(".")])
    out = []
    for d in sorted(drivers):
        out += ["-c", f"filter.{d}.clean=", "-c", f"filter.{d}.smudge=",
                "-c", f"filter.{d}.process=", "-c", f"filter.{d}.required=false"]
    return out


def git_review(cwd, args, extra=(), limit=None):
    """Raw stdout of a read-only git command for Review changes. Reading stops
    at `limit` bytes (then cut=True). A failure raises ValueError carrying
    git's own message, so the dialog says why instead of "no changes"."""
    git = shutil.which("git", path=login_path())
    if not git:
        raise ValueError("git is not installed")
    # its own process group on POSIX, so a timeout also ends helpers it started
    # (they would hold the pipe open and keep the read below waiting)
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
    # git's messages in English, whatever the user's locale: "not a git
    # repository" is matched below (names are raw bytes: core.quotePath=false)
    env = dict(os.environ, LC_ALL="C", LANG="C", GIT_NO_LAZY_FETCH="1")
    env.pop("LANGUAGE", None)
    try:
        proc = subprocess.Popen([git, *GIT_REVIEW_CONFIG, *extra, "-C", str(cwd), *args],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, env=env, **kw)
    except OSError as e:
        raise ValueError(f"could not run git: {e}")
    def kill():
        try:
            if os.name == "nt":
                proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    timed_out = []
    timer = threading.Timer(GIT_REVIEW_TIMEOUT, lambda: (timed_out.append(1), kill()))
    timer.start()
    err = []
    drain = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    drain.start()                        # a full stderr pipe must not stall stdout
    try:
        out = proc.stdout.read(limit + 1) if limit else proc.stdout.read()
        cut = bool(limit) and len(out) > limit
        if cut:
            kill()
        rc = proc.wait()
        drain.join(2)
    finally:
        timer.cancel()
    if cut:
        return out[:limit], True
    if timed_out:
        raise ValueError(f"git took longer than {GIT_REVIEW_TIMEOUT} s (very large changes?)")
    if rc != 0:
        msg = (err[0] if err else b"").decode("utf-8", "replace").strip().splitlines()
        fatal = [m for m in msg if m.startswith(("fatal:", "error:"))]
        raise ValueError("git: " + (fatal[0] if fatal else msg[-1] if msg else f"exit status {rc}"))
    return out, False


def untracked_file(cwd, rel, budget=UNTRACKED_MAX_BYTES):
    """A new file git does not track yet, as an all-added diff entry. Read
    only when it fits both the per-file cap and what is left of `budget`."""
    p = Path(cwd) / rel
    skip = ("symlink" if p.is_symlink() else "sensitive" if is_sensitive(p) else None)
    if skip:                    # a link can point anywhere; a key file stays unread
        return {"path": rel, "old_path": None, "status": "untracked", "added": 0, "removed": 0,
                "lines": [], "binary": False, "skipped": skip}
    try:
        size = p.stat().st_size
        if size > UNTRACKED_MAX_BYTES or size > budget:
            return {"path": rel, "old_path": None, "status": "untracked", "added": 0,
                    "removed": 0, "lines": [], "binary": False, "too_big": True,
                    "skipped": "size" if size > UNTRACKED_MAX_BYTES else "budget", "size": size}
        data = p.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return {"path": rel, "old_path": None, "status": "untracked", "added": 0,
                "removed": 0, "lines": [], "binary": True, "size": len(data)}
    rows = data.decode("utf-8", errors="replace").split("\n")
    if rows and rows[-1] == "":
        rows.pop()                       # the newline that ends the last line
    rows = [r[:-1] if r.endswith("\r") else r for r in rows]
    lines = [{"t": "@", "text": f"@@ -0,0 +1,{len(rows)} @@ new file", "old": None, "new": None}]
    lines += [{"t": "+", "text": r, "old": None, "new": i} for i, r in enumerate(rows, 1)]
    return {"path": rel, "old_path": None, "status": "untracked", "added": len(rows),
            "removed": 0, "lines": lines, "binary": False, "size": len(data)}


def review_allowed(root, cwd):
    """Review changes reads folders under the home folder, as the Files pane
    does, or the folder of a project Claude Code has worked in."""
    try:
        safe_home_path(cwd)
        return True
    except (ValueError, OSError):
        pass
    want = os.path.normcase(os.path.abspath(str(cwd)))
    return any(p.get("path") and os.path.normcase(os.path.abspath(p["path"])) == want
               for p in list_projects(root))


def git_diff(cwd, base=None, between=None):
    """The working tree (staged, unstaged and untracked) against HEAD, or
    against where it left a local branch (`git merge-base <branch> HEAD`).
    Read-only: `git rev-parse`, `branch`, `merge-base`, `config`, `diff` and
    `ls-files`, with the repository's own diff drivers, textconv, filters and
    fsmonitor switched off."""
    if not cwd or not os.path.isdir(cwd):
        raise FileNotFoundError("that folder does not exist")
    try:
        top = git_review(cwd, ["rev-parse", "--show-toplevel"])[0].decode("utf-8", "replace").strip()
    except ValueError as e:
        if "not a git repository" in str(e):
            return {"git": False, "files": []}
        raise                            # e.g. "detected dubious ownership": say so
    branches = [b for b in (git_out(top, "branch", "--format=%(refname:short)") or "").splitlines() if b]
    current = (git_out(top, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
    has_head = bool((git_out(top, "rev-parse", "--verify", "-q", "HEAD") or "").strip())
    rev, label = ("HEAD" if has_head else None), "uncommitted changes"
    if base and base != "HEAD":
        if base not in branches:
            raise ValueError("unknown branch: " + str(base)[:80])
        rev = (git_out(top, "merge-base", base, "HEAD") or "").strip()
        if not rev:
            raise ValueError(f"{base} and HEAD share no history")
        label = "since " + base
    extra = git_review_filters(top)
    if between:                          # one exact revision (a thread's chip): commit against commit
        a, b = between
        if not all(re.fullmatch(r"[0-9a-f]{7,40}", str(x or "")) for x in (a, b)):
            raise ValueError("a revision is a commit id")
        raw, truncated = git_review(top, ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M",
                                          "--src-prefix=a/", "--dst-prefix=b/", a, b, "--"], extra, DIFF_MAX_BYTES)
        files = parse_unified(raw.decode("utf-8", "replace"))
        if truncated and files:
            files.pop()
        return {"git": True, "root": top, "base": a, "label": f"revision {b[:10]} against {a[:10]}",
                "current": current, "branches": [], "revision": b, "files": files[:DIFF_MAX_FILES],
                "truncated": truncated or len(files) > DIFF_MAX_FILES}
    # --no-ext-diff / --no-textconv: no diff driver from the repo's config runs;
    # "--" after the revision: a file named HEAD must not make it ambiguous
    flags = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M",
             "--src-prefix=a/", "--dst-prefix=b/"]
    if not rev:                          # no commit yet: everything on disk is new
        rev = git_review(top, ["hash-object", "-t", "tree", "--stdin"])[0].decode().strip()
    raw, truncated = git_review(top, flags + [rev, "--"], extra, DIFF_MAX_BYTES)
    files = parse_unified(raw.decode("utf-8", "replace"))
    if truncated and files:
        files.pop()                      # the last file was cut mid-hunk
    budget = UNTRACKED_TOTAL_BYTES
    names = git_review(top, ["ls-files", "--others", "--exclude-standard", "-z"])[0].split(b"\0")
    for raw_name in (x for x in names if x):
        if len(files) >= DIFF_MAX_FILES:
            truncated = True
            break
        u = untracked_file(top, os.fsdecode(raw_name), budget)
        if u:
            u["path"] = raw_name.decode("utf-8", "replace")   # JSON-safe even for a Latin-1 name
            files.append(u)
            if not u.get("skipped"):
                budget -= u.get("size", 0)      # bytes actually read
    return {"git": True, "root": top, "base": base or "HEAD", "label": label,
            "current": current, "branches": branches,
            "files": files[:DIFF_MAX_FILES], "truncated": truncated or len(files) > DIFF_MAX_FILES}


# --- review an ordinary folder ------------------------------------------------
# No git: when a task starts in a plain folder Ember keeps a copy of its text
# files, and Review changes diffs against that copy in git_diff's shape.
SNAP_DIR = APP_DIR / "snapshots"
SNAP_MAX_FILES, SNAP_MAX_BYTES = 500, 20 * 1024 * 1024
SNAP_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".review", ".Rproj.user"}


def snap_readable(p, root):
    """A file the snapshot may read: not hidden, secret-looking, a link, too big,
    or reached through a linked folder (it must resolve inside `root`)."""
    try:
        return (not p.name.startswith(".") and not is_sensitive(p) and not p.is_symlink()
                and Path(root).resolve() in p.resolve().parents
                and p.is_file() and p.stat().st_size <= UNTRACKED_MAX_BYTES)
    except OSError:
        return False


def snap_files(cwd, info=None):
    """Text-sized files under cwd, relative POSIX paths; hidden, sensitive,
    linked and big ones are left out (ponytail: first 500 / 20 MB in walk order;
    info["capped"] says when the walk stopped early)."""
    out, total = [], 0
    info = info if info is not None else {}
    for d, dirs, names in os.walk(cwd):
        dirs[:] = sorted(x for x in dirs if x not in SNAP_SKIP_DIRS and not x.startswith("."))
        for n in sorted(names):
            p = Path(d) / n
            if n.startswith(".") or is_sensitive(p) or p.is_symlink():
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if size > UNTRACKED_MAX_BYTES:
                continue
            if total + size > SNAP_MAX_BYTES:
                info["capped"] = True
                return out
            out.append(p.relative_to(cwd).as_posix())
            total += size
            if len(out) >= SNAP_MAX_FILES:
                info["capped"] = True
                return out
    return out


def task_snapshot(task_id, cwd):
    """Copy the folder's files as the version Review changes compares against."""
    if not re.fullmatch(r"[0-9a-f]{12}", task_id or ""):
        raise ValueError("bad task id")
    dest = SNAP_DIR / task_id
    tmp = SNAP_DIR / (task_id + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    for rel in snap_files(cwd):
        f = tmp / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(Path(cwd) / rel, f)
        except OSError:
            continue                       # one unreadable file must not cost the whole snapshot
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / ".ember-snapshot").write_text(str(time.time()))
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(tmp, dest)


def graph_view(cwd, task="", scope="project"):
    """GET /api/graph: the folder's file graph (project_graph.py), with the files the
    task changed marked (git diff, or the plain-folder snapshot). scope "task" keeps the
    changed files, their neighbours and linked tests."""
    import project_graph                    # imported on first use: Ember starts without it
    project_graph.GIT_PATH = login_path()   # the same git as git_out (its hardening is in project_graph)
    if scope not in ("project", "task"):
        raise ValueError("scope is project or task")
    d = git_diff(cwd)
    if not d.get("git") and task:
        d = folder_diff(task, cwd)
    top = Path(d.get("root") or cwd).resolve()
    here = Path(cwd).resolve()
    changed = {}
    for f in d.get("files") or []:
        try:                                # git paths are relative to the repo top, the graph's to cwd
            rel = (top / f["path"]).resolve().relative_to(here).as_posix()
        except (ValueError, KeyError, OSError):
            continue
        changed[rel] = {"added": f.get("added") or 0, "removed": f.get("removed") or 0}
    g = project_graph.build_graph(str(here), changed=changed, scope=scope)
    g["git"] = bool(d.get("git"))
    g["revision"] = d.get("revision") or d.get("current") or ""
    return g


# --- Ember's map for a run that starts fresh, and graphify ----------------------
# A run that continues a session knows the folder from its earlier turns; a fresh one (a new task,
# a hand-over, a session that would not resume) would spend its first minutes locating files. Ember's
# own index already has the shape of the folder (graph_view, built without running project code), so
# the fresh run gets a bounded map of it: what changed and what each file touches, or the entry
# points when the folder is clean, and the tests.
MAP_MAX_SEEDS, MAP_MAX_LINKS, MAP_MAX_TESTS, MAP_MAX_CHARS = 20, 8, 12, 2400
MAP_REL = {"imports": "imports", "sources": "sources", "references": "references", "tests": "tested by",
           "produces": "produces"}          # "documents" (prose that mentions a file) is left out: noise


def ago_text(seconds):
    s = max(0, int(seconds))
    if s < 90:
        return f"{s} s"
    if s < 90 * 60:
        return f"{s // 60} min"
    if s < 48 * 3600:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def project_map(cwd, task_id=""):
    """A bounded map of `cwd` for a run that starts a fresh session (see above). "" when the folder
    cannot be indexed: a map is a help, never a reason for a run not to start."""
    try:
        g = graph_view(cwd, task=task_id, scope="project")
    except Exception:                       # no git, an unreadable folder, a bad task: no map
        return ""
    nodes = {n["id"]: n for n in g.get("nodes") or []}
    if not nodes:
        return ""
    out, inn = {}, {}
    for e in g.get("edges") or []:
        if e["rel"] != "documents":
            out.setdefault(e["from"], []).append(e)
            inn.setdefault(e["to"], []).append(e)
    changed = sorted((n for n in nodes.values() if n.get("changed")), key=lambda n: -n.get("added", 0) - n.get("removed", 0))
    if changed:
        head = "This folder has uncommitted changes. Ember's own index of it (live, read from the files alone) maps them:"
        seeds = changed[:MAP_MAX_SEEDS]
    else:
        head = "This folder is clean. Ember's own index of it (live, read from the files alone) maps its entry points:"
        seeds = [n for n in nodes.values() if n.get("kind") == "entry"][:8]
        if not seeds:                       # no conventional entry point: the most connected code files
            seeds = sorted((n for n in nodes.values() if n.get("kind") in ("module", "script")),
                           key=lambda n: (-n.get("degree", 0), n["id"]))[:6]
    lines = []
    for n in seeds:
        parts = [f"{MAP_REL.get(e['rel'], e['rel'])} {e['to']}" for e in (out.get(n["id"]) or [])[:MAP_MAX_LINKS]]
        users = [e["from"] for e in (inn.get(n["id"]) or []) if e["rel"] != "tests"]
        if users:
            parts.append("used by " + ", ".join(users[:MAP_MAX_LINKS]))
        tests = [e["from"] for e in (inn.get(n["id"]) or []) if e["rel"] == "tests"]
        if tests:
            parts.append("tested by " + ", ".join(tests[:4]))
        delta = f" (+{n['added']}/-{n['removed']})" if n.get("added") or n.get("removed") else ""
        lines.append(f"- {n['id']}{delta} [{n['kind']}]" + (": " + "; ".join(parts) if parts else ""))
    tests = sorted(n["id"] for n in nodes.values() if n.get("kind") == "test" and not n["id"].endswith((".txt", ".json")))
    idx = graphify_index(cwd)
    if not lines and not tests and not idx:
        return ""                           # nothing worth a line (a folder of figures, say): no map
    text = "\n".join([head] + lines)
    if tests:
        text += f"\nTest files ({len(tests)}): " + ", ".join(tests[:MAP_MAX_TESTS]) + (" …" if len(tests) > MAP_MAX_TESTS else "")
    if g.get("truncated"):
        text += "\n(The index stops at 4,000 files: this folder has more.)"
    if idx:
        text += (f"\ngraphify's knowledge graph of this folder exists (graphify-out/graph.json, "
                 f"{ago_text(time.time() - idx.stat().st_mtime)} old): a bounded query of it is cheaper than "
                 "reading files (Ember's graph_query tool, or `graphify query \"<question>\" --budget 1500`).")
    if len(text) > MAP_MAX_CHARS:
        text = text[:MAP_MAX_CHARS].rsplit("\n", 1)[0] + "\n…"
    return text


GRAPHIFY_QUERY_MAX_CHARS = 6000


def graphify_bin():
    """graphify's CLI: GRAPHIFY_BIN, else the login shell's PATH (as for claude). None when absent."""
    over = os.environ.get("GRAPHIFY_BIN")
    if over and os.path.exists(os.path.expanduser(over)):
        return os.path.expanduser(over)
    return shutil.which("graphify", path=login_path())


def graphify_index(cwd):
    """The folder's graphify graph (graphify-out/graph.json) when it exists, else None."""
    try:
        p = Path(cwd) / "graphify-out" / "graph.json"
        return p if p.is_file() else None
    except (OSError, TypeError, ValueError):
        return None


def graphify_query(cwd, question, budget=1500):
    """`graphify query` on the folder's own graph: its text, cut to GRAPHIFY_QUERY_MAX_CHARS.
    ValueError when there is nothing to ask (no graph, no CLI, no question); RuntimeError when
    graphify fails or does not answer in 30 s."""
    q = str(question or "").strip()
    if not q or len(q) > 500:
        raise ValueError("a question of 1 to 500 characters")
    if q.startswith("-"):
        raise ValueError("a question cannot start with '-' (graphify would read it as an option)")
    try:
        budget = max(200, min(4000, int(budget or 1500)))
    except (TypeError, ValueError):
        raise ValueError("budget must be a number of tokens from 200 to 4000")
    index = graphify_index(cwd)
    if not index:
        raise ValueError("this folder has no graphify graph (graphify-out/graph.json): build one from Ember's "
                         "Project graph screen (Rebuild with /graphify)")
    binary = graphify_bin()
    if not binary:
        raise ValueError("graphify is not installed")
    try:
        p = subprocess.run([binary, "query", q, "--budget", str(budget), "--graph", str(index)], cwd=str(cwd),
                           capture_output=True, text=True, timeout=30, env=agent_env(), stdin=subprocess.DEVNULL,
                           **NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise RuntimeError("graphify did not answer in 30 s")
    text = (p.stdout + p.stderr).strip()
    if p.returncode != 0 and not text:
        raise RuntimeError(f"graphify exited with {p.returncode}")
    return text[:GRAPHIFY_QUERY_MAX_CHARS]


GRAPHIFY_REFRESHING = set()                 # folders whose graphify graph Ember is refreshing now
GRAPHIFY_REFRESH_LOCK = threading.Lock()


def graphify_refresh(cwd):
    """After code edits: `graphify update` (its offline re-extraction of the changed files, no LLM)
    when the folder has a graphify graph. True when a refresh began. On a thread of its own, so it
    is never on a run's way to its reply; one at a time per folder here, and graphify's own update
    lock serializes the rest (a `graphify update` of the person's own). The semantic rebuilds stay
    on the Project graph screen's button."""
    cwd = str(cwd or "")
    if not cwd or not graphify_index(cwd) or not graphify_bin() or not graphify_ignored(cwd) or graphify_named(cwd):
        return False
    with GRAPHIFY_REFRESH_LOCK:
        if cwd in GRAPHIFY_REFRESHING:
            return False
        GRAPHIFY_REFRESHING.add(cwd)
    threading.Thread(target=graphify_refresh_now, args=(cwd,), daemon=True).start()
    return True


def graphify_named(cwd):
    """Whether a model named the graph's communities ("Panes And API Client"). graphify's own name for one
    is its hub node's label without "()" ("runInstallRounds", "Findings in detail"), or "Community N".
    `graphify update` replaces a model's names with hub names (all 37 of Ember's own, 2026-11-30), so
    Ember leaves such a graph to Rebuild with /graphify."""
    out = Path(cwd) / "graphify-out"
    try:
        labels = json.loads((out / ".graphify_labels.json").read_text(encoding="utf-8"))
        nodes = json.loads((out / "graph.json").read_text(encoding="utf-8")).get("nodes") or []
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(labels, dict):
        return False
    hubs = {str(n.get("label") or "") for n in nodes if isinstance(n, dict)}
    hubs |= {h[:-2] for h in hubs if h.endswith("()")}
    return any(str(v) not in hubs and not re.fullmatch(r"Community \d+", str(v)) for v in labels.values())


def graphify_ignored(cwd):
    """Whether Git ignores graphify-out/ here: only then may Ember rewrite it unasked. Elsewhere (not
    ignored, or a plain folder) the update would show in Changes and Review as the agent's own edits."""
    git = shutil.which("git", path=login_path())
    if not git:
        return False
    try:
        return subprocess.run([git, "-C", cwd, "check-ignore", "-q", "graphify-out/graph.json"],
                              capture_output=True, timeout=10, stdin=subprocess.DEVNULL, **NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def graphify_refresh_now(cwd):
    t0 = time.time()
    try:
        p = subprocess.run([graphify_bin(), "update", cwd], cwd=cwd, capture_output=True, text=True,
                           timeout=300, env=agent_env(), stdin=subprocess.DEVNULL, **NO_WINDOW)
        lines = (p.stdout + p.stderr).strip().splitlines()
        (LOG.info if p.returncode == 0 else LOG.warning)("graphify update of %s: exit %s in %.1f s: %s", cwd,
                                                         p.returncode, time.time() - t0, (lines or [""])[-1][:200])
    except subprocess.TimeoutExpired:
        LOG.warning("graphify update of %s: timed out after 300 s", cwd)
    except OSError as e:
        LOG.warning("graphify update of %s: %s", cwd, e)
    finally:
        with GRAPHIFY_REFRESH_LOCK:
            GRAPHIFY_REFRESHING.discard(cwd)


def graphify_after_run(r):
    """run_end hook: a run that could edit code refreshes graphify's graph of its folder."""
    if r.get("mode") == "edit":
        graphify_refresh(r.get("cwd"))


def changed_since(d, cwd, ts):
    """The paths of d's changed files written at or after `ts` (the person's last message), so the
    conversation lists what that message changed, not what earlier ones did.
    ponytail: by mtime; a deletion has none, so it is left out; +/- stay against HEAD (or the task's start)."""
    top = Path(d.get("root") or cwd)
    out = []
    for f in d.get("files") or []:
        try:
            if (top / f["path"]).stat().st_mtime >= ts:
                out.append(f["path"])
        except (OSError, KeyError):
            continue
    return out


def folder_diff(task_id, cwd):
    """The folder now against the task's snapshot, as git_diff returns it."""
    if not re.fullmatch(r"[0-9a-f]{12}", str(task_id or "")):     # from a query string: an id, never a path
        return {"git": False, "files": []}
    base = SNAP_DIR / task_id
    try:
        taken = float((base / ".ember-snapshot").read_text())
    except (OSError, ValueError):
        return {"git": False, "files": []}
    old = {p.relative_to(base).as_posix() for p in base.rglob("*")
           if p.is_file() and p.name != ".ember-snapshot"}
    # what the walk found now, plus every snapshotted file still there (the cap must not hide an edit)
    walk = {}
    new = set(snap_files(cwd, walk)) | {r for r in old if snap_readable(Path(cwd) / r, cwd)}
    text, binaries = [], []

    def rows(f):
        try:
            data = f.read_bytes()
        except OSError:
            return None
        return None if b"\0" in data[:8192] else data.decode("utf-8", "replace").splitlines()
    for rel in sorted(old | new):
        a = rows(base / rel) if rel in old else []
        b = rows(Path(cwd) / rel) if rel in new else []
        if a is None or b is None:                       # binary (a figure, a PDF): listed, no text diff
            if rel not in new or rel not in old or (base / rel).read_bytes() != (Path(cwd) / rel).read_bytes():
                binaries.append({"path": rel, "old_path": rel, "added": 0, "removed": 0, "lines": [],
                                 "binary": True, "status": "added" if rel not in old
                                 else "deleted" if rel not in new else "modified"})
            continue
        if a == b:
            continue
        hunk = list(difflib.unified_diff(a, b, "a/" + rel, "b/" + rel, lineterm="", n=3))
        text.append(f"diff --git a/{rel} b/{rel}")
        if rel not in old:
            text.append("new file mode 100644")
        elif rel not in new:
            text.append("deleted file mode 100644")
        text += hunk
    files = (parse_unified("\n".join(text) + "\n") if text else []) + binaries
    return {"git": False, "snapshot": True, "taken": taken,
            "label": "since the task started", "files": files[:DIFF_MAX_FILES],
            "truncated": len(files) > DIFF_MAX_FILES or bool(walk.get("capped"))}


EXPORT_MAX = 50 * 1024 * 1024


def save_export(name, html):
    if not isinstance(html, str) or not html or len(html) > EXPORT_MAX:
        raise ValueError("nothing to save, or the export is over 50 MB")
    # letters in any script (French titles keep their accents); never a separator
    stem = re.sub(r"[^\w .()-]+", "-", str(name or "session"))[:80].strip(" .-") or "session"
    d = Path.home() / "Downloads"
    d.mkdir(exist_ok=True)
    f = d / f"{stem}.html"
    n = 2
    while f.exists():
        f = d / f"{stem} ({n}).html"
        n += 1
    f.write_text(html, encoding="utf-8")
    return str(f)


SCROLLBACK_CAP = 512 * 1024        # bytes of terminal output kept for replay
# One output stream serves every terminal of a page: a browser allows only 6
# connections per host, so a stream per tab left none for keystrokes once 6
# tabs were open. Every pump bumps TERMS_SEQ; the stream waits on it.
TERMS_COND = threading.Condition()
TERMS_SEQ = 0


def terms_changed():
    global TERMS_SEQ
    with TERMS_COND:
        TERMS_SEQ += 1
        TERMS_COND.notify_all()


class Term:
    """Terminal session: shared scrollback + streaming; the transport
    (POSIX pty or Windows ConPTY) is supplied by a subclass."""

    def __init__(self, argv, cwd, cols=100, rows=30, extra_env=None, env=None):
        self.id = secrets.token_hex(8)
        self.label = Path(argv[0]).name + " · " + (Path(cwd).name or "/")
        self.argv, self.cwd = argv, cwd
        self.is_claude = "claude" in Path(argv[0]).name.lower()
        resume = next((argv[i + 1] for i, a in enumerate(argv[:-1])
                       if a in ("--resume", "--session-id")), None)
        if "--fork-session" in argv:
            resume = None           # a fork writes a NEW transcript: found by its birth time
        self.sid = resume if self.is_claude else None   # lets the UI tie events to this tab
        self.snap = session_snapshot(cwd, resume) if self.is_claude else None
        self.buf = bytearray()      # scrollback so re-attaching clients catch up
        self.discarded = 0          # bytes trimmed off the front of buf, ever
        self.cond = threading.Condition()
        self.alive = True
        self._finished = False      # _finish() ran: fds closed, child reaped
        self.cols, self.rows = cols, rows
        # `env` is the COMPLETE child environment (already scrubbed of the
        # parent session's markers); extra_env only adds on top of it
        full = dict(env if env is not None else os.environ)
        full.setdefault("TERM", "xterm-256color")
        full.setdefault("COLORTERM", "truecolor")
        full.update(extra_env or {})
        self._spawn(argv, cwd, full, cols, rows)
        threading.Thread(target=self._pump, daemon=True).start()

    # -- transport hooks -------------------------------------------------
    def _spawn(self, argv, cwd, env, cols, rows):
        raise NotImplementedError

    def _read(self):
        """Blocking read; b'' means the terminal closed."""
        raise NotImplementedError

    def _write(self, data):
        raise NotImplementedError

    def _set_size(self, cols, rows):
        raise NotImplementedError

    def _hangup(self):
        """Ask the child to exit cleanly so its shutdown hooks run."""
        raise NotImplementedError

    def _terminate(self):
        raise NotImplementedError

    def _cleanup(self):
        pass

    # -- shared ----------------------------------------------------------
    def _pump(self):
        while True:
            try:
                data = self._read()
            except OSError:
                break
            if data is None:            # idle tick
                continue
            if not data:
                break
            with self.cond:
                self.buf.extend(data)
                if len(self.buf) > SCROLLBACK_CAP:      # cap scrollback
                    drop = len(self.buf) - SCROLLBACK_CAP
                    del self.buf[:drop]
                    # every index into buf just shifted down by `drop`; record
                    # it so absolute positions stay translatable
                    self.discarded += drop
                self.cond.notify_all()
            terms_changed()
        with self.cond:
            self.alive = False
            self.cond.notify_all()
        terms_changed()
        # a child that exits by itself (`exit`, /quit) gets the same ending as
        # a closed tab: reaped, fds closed, retrospective considered
        self._finish()

    def _finish(self):
        """Release the transport exactly once — closing an fd twice could
        close an unrelated file that reused the number — then hand a Claude
        session to the retrospective."""
        with self.cond:
            if self._finished:
                return
            self._finished = True
        try:
            self._cleanup()
        except OSError:
            pass
        # the session has written its transcript and run its own hooks by
        # now — hand it to the retrospective (detached, so quitting the app
        # does not cut it short)
        if self.is_claude and self.snap:
            try:
                store_summary(self.id, session_summary(self.cwd, self.snap))
            except Exception:
                LOG.exception("session summary failed")
        if self.is_claude and self.snap:  # also on quit: that is the retrospective's point
            try:
                root = self.snap.get("root")
                spawn_improve(self.cwd, session_transcript(
                    self.cwd, self.snap["started"], self.snap.get("resume"), root), root)
            except Exception:
                pass

    def produced(self):
        """Absolute count of bytes the child has emitted. Call under `cond`."""
        return self.discarded + len(self.buf)

    def slice_from(self, pos):
        """Everything after absolute offset `pos`, as (chunk, new_pos).

        `pos` is clamped into the window `buf` still holds: below `discarded`
        those bytes have aged out (a client that fell that far behind skips the
        gap rather than stalling forever), above `produced` the child has not
        emitted them yet. Call under `cond`.
        """
        pos = min(max(pos, self.discarded), self.produced())
        return bytes(self.buf[pos - self.discarded:]), self.produced()

    def write(self, data: bytes):
        """Report transport failures to the caller instead of claiming success."""
        if not self.alive or self._finished:
            raise BrokenPipeError("Terminal has closed")
        self._write(data)

    def resize(self, cols, rows):
        try:
            cols, rows = max(2, int(cols)), max(2, int(rows))
            self._set_size(cols, rows)
            self.cols, self.rows = cols, rows      # what the child believes
        except (OSError, ValueError):
            pass

    def close_gracefully(self, grace=25.0):
        """Hang up first — Claude Code treats it as the terminal closing and
        runs its Stop/SessionEnd hooks — escalating only if it outlives the
        grace period. Blocks until the child is gone."""
        try:
            if self.alive:
                self._hangup()
                deadline = time.time() + grace
                while self.alive and time.time() < deadline:
                    time.sleep(0.15)
            if self.alive:
                self._terminate()
                deadline = time.time() + 3.0
                while self.alive and time.time() < deadline:
                    time.sleep(0.15)
        finally:
            self._finish()

    def kill(self):
        """Non-blocking graceful close (used by the per-tab close button)."""
        threading.Thread(target=self.close_gracefully, daemon=True).start()


class PosixTerm(Term):
    """macOS / Linux: fork a real pty."""

    WRITE_TIMEOUT = 2.0

    def _spawn(self, argv, cwd, env, cols, rows):
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.chdir(cwd)
            except OSError:
                pass
            os.environ.clear()          # env is the complete child environment
            os.environ.update(env)
            try:
                os.execvp(argv[0], argv)
            except OSError as e:
                os.write(2, f"exec failed: {e}\r\n".encode())
                os._exit(127)
        self.pid, self.fd = pid, fd
        self._write_lock = threading.Lock()
        os.set_blocking(fd, False)
        self._set_size(cols, rows)

    def _read(self):
        try:
            r, _, _ = select.select([self.fd], [], [], 1.0)
            if r:
                return os.read(self.fd, 65536)
        except (BlockingIOError, InterruptedError):
            pass
        return None                         # idle / readiness changed

    def _write(self, data):
        """Serialize complete writes; give up only after WRITE_TIMEOUT with no
        progress, so a slow-but-reading child can take a large paste."""
        deadline = time.monotonic() + self.WRITE_TIMEOUT
        if not self._write_lock.acquire(timeout=self.WRITE_TIMEOUT):
            raise TimeoutError("Terminal input is busy; queued input was not sent")
        try:
            pending = memoryview(data)
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Terminal stopped accepting input; some text may have been sent")
                try:
                    _, ready, _ = select.select([], [self.fd], [], remaining)
                    if not ready:
                        continue
                    # _finish marks the transport closed under this same lock;
                    # never write to an fd that cleanup may have closed/reused.
                    with self.cond:
                        if self._finished or not self.alive:
                            raise BrokenPipeError("Terminal has closed")
                        n = os.write(self.fd, pending)
                    if not n:
                        raise BrokenPipeError("Terminal stopped accepting input")
                    pending = pending[n:]
                    deadline = time.monotonic() + self.WRITE_TIMEOUT
                except (BlockingIOError, InterruptedError):
                    continue
        finally:
            self._write_lock.release()

    def _set_size(self, cols, rows):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))

    def _signal(self, sig):
        try:
            os.killpg(self.pid, sig)        # child is its own session leader
            return True
        except (AttributeError, OSError, ProcessLookupError):
            try:
                os.kill(self.pid, sig)
                return True
            except (OSError, ProcessLookupError):
                return False

    def _hangup(self):
        self._signal(getattr(signal, "SIGHUP", signal.SIGTERM))

    def _terminate(self):
        self._signal(signal.SIGTERM)
        time.sleep(0.3)
        if self.alive:
            self._signal(getattr(signal, "SIGKILL", signal.SIGTERM))

    def _cleanup(self):
        try:
            os.close(self.fd)
        except OSError:
            pass
        # reap, or it stays a zombie: the child may take a moment to exit
        # after its pty closes, so poll briefly rather than a single WNOHANG
        deadline = time.time() + 3.0
        while True:
            try:
                if os.waitpid(self.pid, os.WNOHANG)[0] or time.time() > deadline:
                    break
            except (ChildProcessError, OSError):
                break
            time.sleep(0.05)


class WindowsTerm(Term):
    """Windows 10 1809+: attach the child to a ConPTY pseudo-console."""

    def _spawn(self, argv, cwd, env, cols, rows):
        self.proc = winconpty.ConPtyProcess(argv, cwd, env, cols, rows)
        self.pid = self.proc.pid

    def _read(self):
        data = self.proc.read()
        if not data and not self.proc.alive():
            return b""
        return data or None

    def _write(self, data):
        self.proc.write(data)

    def _set_size(self, cols, rows):
        self.proc.set_size(cols, rows)

    def _hangup(self):
        # CTRL_CLOSE_EVENT via closing the pseudo-console: the child gets a
        # chance to run cleanup handlers, like SIGHUP on POSIX
        self.proc.request_close()

    def _terminate(self):
        self.proc.terminate()

    def _cleanup(self):
        self.proc.request_close()
        self.proc.close_handles()


TERMS = {}
TERMS_LOCK = threading.Lock()
MAX_TERMS = 6


def clamp_dim(v, fallback):
    """Terminal dimensions are packed into unsigned shorts by TIOCSWINSZ."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return fallback
    return max(2, min(2000, n))


def default_shell():
    if os.name == "nt":
        return os.environ.get("COMSPEC") or "powershell.exe"
    return os.environ.get("SHELL", "/bin/bash")


_env_cache = {}

# Where `claude` commonly lives, for hosts whose login shell we can't query
CLAUDE_CANDIDATES = (
    "~/.claude/local/claude", "~/.local/bin/claude", "~/bin/claude",
    "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
    "~/.npm-global/bin/claude", "~/.volta/bin/claude",
    "~/AppData/Roaming/npm/claude.cmd", "~/AppData/Local/claude/claude.exe",
)


def _windows_registry_path():
    """PATH as Windows will give the NEXT process: machine + user values read
    from the registry. Our own os.environ PATH is frozen at launch, so without
    this a `winget install` done from the add-ons pane stays invisible."""
    try:
        import winreg
    except ImportError:
        return []
    out = []
    for hive, key in ((winreg.HKEY_LOCAL_MACHINE,
                       r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(hive, key) as k:
                val, _ = winreg.QueryValueEx(k, "Path")
            out += os.path.expandvars(str(val)).split(os.pathsep)
        except OSError:
            continue
    return out


def login_path():
    """PATH as the user's *login shell* sees it.

    An app started from Finder/LaunchServices (or a .desktop entry) inherits a
    minimal PATH — typically /usr/bin:/bin:/usr/sbin:/sbin — which hides
    ~/.local/bin, Homebrew, nvm, volta … i.e. exactly where `claude` lives.
    Ask the shell once, cache it, and always append the usual suspects.
    """
    if "path_raw" in _env_cache:
        return _existing_dirs(_windows_registry_path() + _env_cache["path_raw"])
    parts = []
    if os.name != "nt":
        shell = default_shell()
        for flags in (["-lic"], ["-lc"]):     # -i picks up PATH set in .zshrc
            try:
                r = subprocess.run([shell, *flags, 'printf %s "$PATH"'],
                                   capture_output=True, text=True, timeout=8)
                lines = [ln.strip() for ln in (r.stdout or "").splitlines()
                         if "/" in ln]
                if lines:
                    parts = lines[-1].split(os.pathsep)
                    break
            except (OSError, subprocess.SubprocessError):
                continue
    parts += (os.environ.get("PATH") or "").split(os.pathsep)
    parts += [str(Path(p).expanduser().parent) for p in CLAUDE_CANDIDATES]
    parts += ["/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin",
              str(Path("~/.local/bin").expanduser())]   # uv / pipx tools
    # cache the (slow) shell query, but re-check which folders exist on every
    # call: `uv tool install` creates ~/.local/bin after the app started, and
    # a cached list would hide it from new terminals until a restart
    _env_cache["path_raw"] = parts
    return _existing_dirs(_windows_registry_path() + parts)


def _existing_dirs(parts):
    seen, ordered = set(), []
    for p in parts:
        if p and p not in seen and os.path.isdir(p):
            seen.add(p)
            ordered.append(p)
    return os.pathsep.join(ordered)


# --- child session hygiene -------------------------------------------------
# If this server was started from inside a Claude Code session (a terminal
# running claude, or an app launched from one), its environment carries that
# session's markers. Children would inherit them, Claude Code would consider
# itself a *nested child session*, and it would DISABLE TRANSCRIPT SAVING —
# so sessions started from this dashboard would never be recorded, i.e. never
# show up in this dashboard. Scrub them so every terminal starts clean.
SESSION_MARKER_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_")
SESSION_MARKER_EXACT = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT",
                        "CLAUDE_PLUGIN_DATA", "CLAUDE_PREVIEW_CLASSIFIER_FLOOR"}
# genuine user configuration that must survive the scrub
SESSION_MARKER_KEEP = {"CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                       "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
                       "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
                       "CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CONFIG_DIR",
                       "CLAUDE_BIN"}


def is_session_marker(name):
    if name in SESSION_MARKER_KEEP:
        return False
    return (name in SESSION_MARKER_EXACT
            or name.startswith(SESSION_MARKER_PREFIXES))


def inherited_session_markers(environ=None):
    env = os.environ if environ is None else environ
    return sorted(k for k in env if is_session_marker(k))


def child_environment(environ=None, extra=None):
    """A complete environment for a spawned terminal: the server's, minus the
    parent session's markers, plus our own additions."""
    env = dict(os.environ if environ is None else environ)
    nested = "CLAUDECODE" in env or "CLAUDE_CODE_SESSION_ID" in env
    for k in list(env):
        if is_session_marker(k):
            del env[k]
    if nested:
        # injected by the parent session rather than the user's own profile
        env.pop("ANTHROPIC_BASE_URL", None)
    env.update(extra or {})
    return env


def find_claude():
    """Locate the Claude Code CLI regardless of how this server was started."""
    if "claude" in _env_cache:
        hit = _env_cache["claude"]
        if hit is None:
            # re-check a miss (cheap PATH lookup only): the add-ons pane may
            # have just installed Claude Code
            hit = shutil.which("claude", path=login_path())
            if hit:
                _env_cache["claude"] = hit
        return hit
    found = None
    override = os.environ.get("CLAUDE_BIN")
    if override and os.path.exists(os.path.expanduser(override)):
        found = os.path.expanduser(override)
    if not found:
        found = shutil.which("claude", path=login_path())
    if not found:
        for c in CLAUDE_CANDIDATES:
            p = Path(c).expanduser()
            if p.exists():
                found = str(p)
                break
    if not found and os.name != "nt":       # last resort: ask the shell itself
        try:
            r = subprocess.run([default_shell(), "-lic", "command -v claude"],
                               capture_output=True, text=True, timeout=8)
            for ln in (r.stdout or "").splitlines():
                ln = ln.strip()
                if ln.startswith("/") and os.path.exists(ln):
                    found = ln
                    break
        except (OSError, subprocess.SubprocessError):
            pass
    _env_cache["claude"] = found
    return found


# What sessions started from Ember are told about it, so Viz, Plan and figure
# comments work without anyone editing ~/.claude/CLAUDE.md. No double quotes:
# it travels as one argument through POSIX argv and the ConPTY command line.
EMBER_PROMPT = """This session runs inside Ember, a local workspace around Claude Code \
(CLAUDE_DEVTOOLS_UI=1). To show the user a visual output (figure, chart, HTML report, \
table), also write a self-contained file into the folder in $CLAUDE_DEVTOOLS_VIZ_DIR: it \
appears in Ember's Output pane within seconds. Prefer .html with inline CSS/JS only (no \
network), .png or .svg, with descriptive file names.

Keep the working plan in .claude/plan.md (relative to the project folder) as markdown \
checkboxes (- [ ] step, - [x] done). Ember shows it as a live checklist and writes the \
user's ticks back, so read it before planning and update it as steps complete.

The user can pin comments on a figure or PDF; they are saved in .review/<file>.json next \
to it (coordinates are fractions of the image, origin top-left; PDFs add a 1-based page). \
Before regenerating that file, read its open comments; after applying one, set its \
status to resolved in that JSON."""


def ember_prompt_args():
    """--append-system-prompt for a claude launched here, unless the user's
    CLAUDE.md already carries the README's Ember block (no duplicate tax)."""
    try:
        own = (CLAUDE_ROOT / "CLAUDE.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        own = ""
    note = local_agent_note()
    if "CLAUDE_DEVTOOLS_UI" in own:
        return ["--append-system-prompt", note] if note else []
    return ["--append-system-prompt", EMBER_PROMPT + ("\n\n" + note if note else "")]


_local_note = {"t": 0, "v": ""}


def agent_note(local=True):
    """Ember's note for Codex and OpenCode, which get no --append-system-prompt:
    the same text, with the Viz folder written out (their servers do not get
    $CLAUDE_DEVTOOLS_VIZ_DIR), plus the local-agent note unless `local` is False
    (OpenCode, which may itself be the local agent)."""
    note = EMBER_PROMPT.replace("a local workspace around Claude Code", "a local workspace for coding agents") \
        .replace("the folder in $CLAUDE_DEVTOOLS_VIZ_DIR", f"the folder {VIZ_DIR}")
    extra = local_agent_note() if local else ""
    return note + ("\n\n" + extra if extra else "")


def local_agent_note():
    """One paragraph for Claude Code and Codex when a local agent is ready
    (OpenCode installed and a local model downloaded): they may suggest handing
    a small self-contained subtask to it; the person decides. Cached 5 minutes."""
    if time.time() - _local_note["t"] < 300:
        return _local_note["v"]
    v = ""
    try:
        models = opencode_client.local_models() if opencode().binary else []
    except Exception:                       # a runtime that answers oddly never blocks a launch
        models = []
    ram = machine_specs().get("ram") or 0   # only what fits this computer (the suggestion's rule)
    models = [m for m in models if m.get("size_bytes") and ram and m["size_bytes"] <= ram / 2]
    if models:
        names = ", ".join(m["id"] for m in models[:4])
        v = ("A local coding agent is available in Ember: OpenCode, with models on this computer "
             f"({names}). They are smaller than you but free and private. When a subtask is small and "
             "self-contained (a typo, a rename, a docstring, a one-file change), you may suggest that the "
             "user hand it to the local agent with Ember's Hand over (the task's More menu). Never hand "
             "over or start it yourself; the user decides.")
    _local_note.update(t=time.time(), v=v)
    return v


def claude_json_path(root=None):
    """Claude Code's own config file: ~/.claude.json for the default ~/.claude,
    but INSIDE the folder when CLAUDE_CONFIG_DIR points elsewhere (a profile)."""
    root = Path(root or CLAUDE_ROOT)
    return root.parent / ".claude.json" if is_default_root(root) else root / ".claude.json"


def logged_in(root=None):
    """True/False when we can tell, None when we can't (keychain-only setups).
    Not a blocker either way: claude itself walks a new user through login."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True
    try:
        conf = json.loads(claude_json_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return bool(conf.get("oauthAccount")) if isinstance(conf, dict) else None


# --- transcript retention ----------------------------------------------------
# Claude Code deletes transcripts older than `cleanupPeriodDays` (30 unless set)
# at startup, silently. Ember can only show what is still on disk, so it says so
# and offers to raise the setting: one key changed, a backup saved first.
RETENTION_DEFAULT = 30
RETENTION_KEEP = 3650


def retention_days(root=None):
    """cleanupPeriodDays from settings.json, or None when unset (= 30 days)."""
    try:
        v = json.loads((Path(root or CLAUDE_ROOT) / "settings.json")
                       .read_text(encoding="utf-8")).get("cleanupPeriodDays")
    except (OSError, ValueError, AttributeError):
        return None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def set_json_key(text, key, value):
    """`text` (a JSON object) with one top-level key set, everything else kept
    byte for byte: a dotfiles repo then sees a one-line diff. Falls back to a
    re-dump (non-ASCII kept) when the text is too unusual to edit safely."""
    st = json.loads(text)
    val = json.dumps(value)
    want = dict(st, **{key: value})
    m = re.search(r'("' + re.escape(key) + r'"\s*:\s*)(-?\d+(?:\.\d+)?|null|true|false|"[^"\\]*")', text)
    brace = text.index("{")
    if m:                                # the key is there: change its value only
        out = text[:m.start(2)] + val + text[m.end(2):]
    elif not st:                         # {} → {"key": value}
        out = text[:brace] + "{" + f'"{key}": {val}' + text[text.index("}", brace):]
    else:                                # first in the object, indented like the next line
        ind = re.match(r"[ \t]*(\r?\n)([ \t]+)\S", text[brace + 1:])
        out = (text[:brace + 1] + (f'{ind.group(1)}{ind.group(2)}"{key}": {val},' if ind else f'"{key}": {val}, ')
               + text[brace + 1:])
    try:
        if json.loads(out) == want:
            return out
    except ValueError:
        pass
    return json.dumps(want, indent=2, ensure_ascii=False) + "\n"


def retention_set(days, root=None):
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 36500:
        raise ValueError("days must be a whole number from 1 to 36500")
    link = Path(root or CLAUDE_ROOT) / "settings.json"
    # dotfiles: write the link's target, keep the link (and the backup beside it)
    p = link.resolve() if link.is_symlink() else link
    try:
        with open(p, encoding="utf-8", newline="") as fh:     # CRLF stays CRLF
            text = fh.read()
    except FileNotFoundError:
        text = None
    if text is not None and text.strip():
        try:
            st = json.loads(text)
        except ValueError:
            raise ValueError("settings.json is not valid JSON: Ember left it alone")
        if not isinstance(st, dict):
            raise ValueError("settings.json is not a JSON object: Ember left it alone")
        new = set_json_key(text, "cleanupPeriodDays", days)
    else:
        new = json.dumps({"cleanupPeriodDays": days}, indent=2) + "\n"
    if text is not None:                 # a byte copy, mode included
        shutil.copy2(p, link.with_name("settings.json.bak-devtools"))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("settings.json.tmp-ember")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(new)
    if text is not None:
        shutil.copymode(p, tmp)          # a chmod 600 settings.json stays 600
    os.replace(tmp, p)
    return {"ok": True, "days": days}


# --- account profiles -----------------------------------------------------------
# Claude Code keeps one account per config folder: ~/.claude by default,
# any other folder through CLAUDE_CONFIG_DIR (its own login, settings,
# transcripts). A profile is such a folder; Ember shows one at a time and
# starts its terminals with CLAUDE_CONFIG_DIR pointing at it. Only folders
# named ~/.claude or ~/.claude-<name> (or the CLAUDE_CONFIG_DIR Ember was
# started with) count, so the switch endpoint cannot point Ember anywhere else.
PROFILE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,30}")


def is_default_root(root=None):
    default = Path.home() / ".claude"
    try:
        return Path(root or CLAUDE_ROOT).resolve() == default.resolve()
    except OSError:
        return Path(root or CLAUDE_ROOT) == default


def profile_name(p):
    p = Path(p)
    if is_default_root(p):
        return "default"
    return p.name[len(".claude-"):] if p.name.startswith(".claude-") else p.name


def profile_dirs():
    found = [Path.home() / ".claude"]
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        found.append(Path(env).expanduser())
    try:
        # .claude.json (Claude Code writes it on first run) or projects/ (Ember's
        # new profile, before its sign-in): a settings.json alone is any tool's
        found += sorted(d for d in Path.home().glob(".claude-*") if d.is_dir() and (
            (d / ".claude.json").is_file() or (d / "projects").is_dir()))
    except OSError:
        pass
    out, seen = [], set()
    for d in found:
        try:
            key = d.resolve()
        except OSError:
            key = d
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def list_profiles():
    cur = Path(CLAUDE_ROOT)
    out = []
    for d in profile_dirs():
        try:
            conf = json.loads(claude_json_path(d).read_text(encoding="utf-8"))
            email = ((conf.get("oauthAccount") or {}).get("emailAddress")
                     if isinstance(conf, dict) else None)
        except (OSError, ValueError, AttributeError):
            email = None
        try:
            active = d.resolve() == cur.resolve()
        except OSError:
            active = d == cur
        out.append({"path": str(d), "name": profile_name(d), "email": email,
                    "active": active, "ready": (d / "projects").is_dir()})
    return {"profiles": out, "active": str(cur)}


def use_profile(path, startup=False):
    """Point the whole server at another profile. Every request reads the
    root fresh, so nothing else needs restarting; the usage baseline is
    recomputed because it describes one account's history."""
    global CLAUDE_ROOT
    match = next((d for d in profile_dirs() if str(d) == str(path)), None)
    if match is None:
        raise ValueError("not a profile Ember knows")
    (match / "projects").mkdir(parents=True, exist_ok=True)
    CLAUDE_ROOT = match
    Handler.root = match
    if not startup:                 # main() starts its own baseline scan
        state_write({"profile": str(match), "baseline_max": 0, "baseline_p90": 0,
                     "baseline_blocks": 0})
        threading.Thread(target=compute_baseline, args=(match,), daemon=True).start()
    return list_profiles()


def create_profile(name):
    name = str(name or "").strip().lower()
    if not PROFILE_NAME_RE.fullmatch(name) or name == "default":
        raise ValueError("a profile name is lowercase letters, digits, - or _ (up to 31)")
    d = Path.home() / (".claude-" + name)
    (d / "projects").mkdir(parents=True, exist_ok=True)
    return use_profile(d)


LAUNCH_CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR")


def child_config_env(env, root=None):
    """A terminal belongs to the profile on screen (or to `root`)."""
    root = root or CLAUDE_ROOT
    if is_default_root(root):
        # Ember started with CLAUDE_CONFIG_DIR=~/.claude spelled out: keep it as given
        if LAUNCH_CONFIG_DIR and is_default_root(Path(LAUNCH_CONFIG_DIR).expanduser()):
            env["CLAUDE_CONFIG_DIR"] = LAUNCH_CONFIG_DIR
        else:
            env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(root)
    return env


def setup_status(root):
    """The welcome checklist: what a first-time user still needs."""
    try:
        has_projects = any(projects_dir(root).iterdir())
    except OSError:
        has_projects = False
    pr = practice_dir()
    return {"claude": bool(find_claude()), "logged_in": logged_in(root),
            "projects": has_projects,
            "aware": "prompt" if ember_prompt_args() else "claude-md",
            "practice": str(pr) if (pr / PRACTICE_MARK).is_file() else None,
            "retention": retention_days(root)}


# New-chat options, checked against the CLI's own choices (claude --help) so
# nothing else reaches argv. Model: an alias or a full name, no spaces.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,80}")
# Codex, OpenCode and local runtimes name models with "/", ":" and "@" too (qwen2.5:0.5b, google/gemma-4-12b)
AGENT_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,160}")
WORKTREE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,60}")


def chat_option_args(opts, resume=False):
    """argv for a dict of new-chat options; anything unknown is dropped."""
    opts = opts if isinstance(opts, dict) else {}
    out = []
    m = opts.get("model")
    if isinstance(m, str) and MODEL_RE.fullmatch(m):
        out += ["--model", m]
    if opts.get("effort") in EFFORTS:
        out += ["--effort", opts["effort"]]
    if opts.get("permission_mode") in PERMISSION_MODES:
        out += ["--permission-mode", opts["permission_mode"]]
    w = opts.get("worktree")
    if not resume and w is True:
        out.append("--worktree")
    elif not resume and isinstance(w, str) and WORKTREE_RE.fullmatch(w):
        out += ["--worktree", w]
    if resume and opts.get("fork") is True:
        out.append("--fork-session")
    return out


def shim_safe_prompt(claude, prompt):
    """A prompt on the command line. npm installs claude on Windows as a .cmd
    shim, which cmd.exe re-parses: %VAR% expands and an unbalanced quote
    frees & | < > in the rest. There, no double quotes and no %, and cmd's
    8191-character line limit."""
    if is_cmd_shim(claude):
        flat = " ".join(prompt.replace('"', "'").replace("%", " percent ").split())
        return flat[:6000]
    return prompt[:16000]


def is_cmd_shim(claude):
    return str(claude or "").lower().endswith((".cmd", ".bat"))               # a code review can run long; Windows caps a command line at 32k


# --- optional terminal agents ------------------------------------------------
# Pi (npm @mariozechner/pi-coding-agent, binary `pi`) runs as a plain terminal
# agent: it keeps its own credentials in ~/.pi/agent, which Ember never reads.
def find_pi():
    over = os.environ.get("PI_BIN")
    if over and os.path.exists(os.path.expanduser(over)):
        return os.path.expanduser(over)
    return shutil.which("pi", path=login_path())


def pi_argv(pi, prompt=None):
    argv = [pi]
    if prompt:
        # pi has no `--`: a leading "-" is read as a flag, "@" as a file to attach.
        # Defused after shim_safe_prompt, whose Windows flattening strips the space.
        prompt = shim_safe_prompt(pi, str(prompt))
        argv.append(" " + prompt if prompt.startswith(("-", "@")) else prompt)
    return argv


def codex_argv(codex_path, prompt=None, model=None):
    """Codex's own terminal UI. model: a hosted model, or "<runtime>/<model>"
    for a local one (--oss through LM Studio or Ollama). Ember's instructions
    and the Viz folder go in as -c overrides, on top of the person's config."""
    argv = [codex_path]
    # ponytail: a Windows .cmd shim re-parses the line (cmd.exe), and these overrides
    # need double quotes: left out there; Codex chats in Ember still get them (App Server)
    developer, config = (None, None) if is_cmd_shim(codex_path) else codex_instructions(codex())
    if developer:
        argv += ["-c", "developer_instructions=" + json.dumps(developer)]  # a JSON string is a TOML string
    roots = ((config or {}).get("sandbox_workspace_write") or {}).get("writable_roots")
    if roots:
        argv += ["-c", "sandbox_workspace_write.writable_roots=" + json.dumps(roots)]
    runtime, mid = split_local_model(model)
    if runtime:
        argv += ["--oss", "--local-provider", runtime]
    if mid and AGENT_MODEL_RE.fullmatch(mid):
        argv += ["-m", mid]
    if prompt:
        prompt = shim_safe_prompt(codex_path, str(prompt))
        argv.append(" " + prompt if prompt.startswith("-") else prompt)   # never read as a flag
    return argv


def agents_status():
    """GET /api/agents: which coding agents are installed. Shape kept stable."""
    found = {"claude": find_claude(), "pi": find_pi(), "codex": codex_bin(),
             "opencode": agent_bin("opencode", "OPENCODE_BIN")}
    return {"agents": {k: {"found": bool(v), "path": v or None} for k, v in found.items()}}


def claude_argv(resume=None, prompt=None, opts=None):
    """Claude Code's command: resume a session, or a new one (its id chosen here,
    so the page can tie events to it) with an optional first prompt."""
    claude = find_claude()
    if not claude:
        # never silently open a plain shell instead — say what's wrong
        raise FileNotFoundError(
            "Claude Code CLI not found. Install it, or set CLAUDE_BIN to "
            "its full path and restart the dashboard. Looked on the login "
            "shell PATH and in " + ", ".join(CLAUDE_CANDIDATES[:4]) + " …")
    opts = opts or {}
    if resume:
        argv = [claude, "--resume", resume] + chat_option_args(opts, resume=True)
    else:
        argv = [claude, "--session-id", str(uuid.uuid4())] + chat_option_args(opts)
        if prompt:                  # e.g. "/graphify" from the viz pane
            argv.append(shim_safe_prompt(claude, str(prompt)))
    argv[1:1] = ember_prompt_args()
    if is_cmd_shim(claude):          # cmd.exe would end the command at a newline
        argv[1:] = [a if a.startswith("-") else shim_safe_prompt(claude, a) for a in argv[1:]]
    return argv


def term_task(task, kind, session_id):
    """The task a terminal agent works for: the one the page names, else (a resume)
    the task its session is linked to; "" outside any task."""
    if task:
        return task_get(task)["id"]
    if kind == "resume" and session_id:
        return next((t["id"] for t in tasks_load() if not t.get("archived")
                     and any(r.get("id") == session_id for r in t.get("sessions") or [])), "")
    return ""


def start_term(kind, cwd, session_id=None, prompt=None, cols=100, rows=30, opts=None, task=None):
    if not HAS_TERMINAL:
        raise NotImplementedError(
            "no pseudo-terminal available: " + (winconpty.unsupported_reason()
                                                or "unknown reason"))
    cwd = cwd if cwd and os.path.isdir(cwd) else str(Path.home())
    notes = []
    opts = dict(opts) if isinstance(opts, dict) else {}
    # claude --worktree needs a git repository: elsewhere, start without one
    if opts.get("worktree") is True and prompt:
        opts.pop("worktree")             # a bare --worktree would take the prompt as its name
    if (kind != "shell" and opts.get("worktree") and not (kind == "resume" and session_id)
            and (git_out(cwd, "rev-parse", "--is-inside-work-tree") or "").strip() != "true"):
        opts.pop("worktree")
        notes.append(f"{Path(cwd).name or cwd} is not a git repository: this chat runs without its own worktree")
    if kind == "shell":
        argv = [default_shell()] + ([] if os.name == "nt" else ["-l"])
    elif kind == "pi":
        pi = find_pi()
        if not pi:
            raise FileNotFoundError("Pi not found. Install it (npm i -g @mariozechner/pi-coding-agent), "
                                    "or set PI_BIN to its full path.")
        argv = pi_argv(pi, prompt)
    elif kind == "codex":
        cx = codex_bin()
        if not cx:
            raise FileNotFoundError("Codex not found. Install it (npm i -g @openai/codex) or the ChatGPT app, "
                                    "or set CODEX_BIN to its full path.")
        argv = codex_argv(cx, prompt, opts.get("model"))
    elif kind in ("claude", "resume"):
        argv = claude_argv(session_id if kind == "resume" else None, prompt, opts)
    else:
        raise ValueError(f"unknown terminal kind: {kind}")
    # Ember's tools (ember_mcp.py): an agent in a terminal can ask another agent to work;
    # its runs land in the task it works for, else in a task for this folder.
    # Not through a Windows .cmd shim (quoting).
    if TERM_TOOLS and kind in ("claude", "resume", "codex") and not is_cmd_shim(argv[0]):
        try:
            f, entry = mcp_config_for(term_task(task, kind, session_id), cwd,
                                      "codex" if kind == "codex" else "claude")
            if kind == "codex":
                toml = lambda v: json.dumps(v)                       # a JSON string or list is TOML too
                envt = "{" + ", ".join(f"{k} = {toml(v)}" for k, v in entry["env"].items()) + "}"
                argv[1:1] = ["-c", f"mcp_servers.ember.command={toml(entry['command'])}",
                             "-c", f"mcp_servers.ember.args={toml(entry['args'])}",
                             "-c", f"mcp_servers.ember.env={envt}",
                             "-c", "mcp_servers.ember.tool_timeout_sec=330"]
            else:
                argv[1:1] = ["--mcp-config", str(f)]
        except OSError:
            pass                            # no tools for this terminal; it still starts
    # complete child environment: scrubbed of the parent session's markers (so
    # transcripts get saved), with the login PATH (an app-launched server has a
    # minimal one), telling Claude Code it runs inside this dashboard
    env = child_config_env(child_environment(extra={
        "PATH": login_path(),
        "CLAUDE_DEVTOOLS_UI": "1",
        "CLAUDE_DEVTOOLS_VIZ_DIR": str(VIZ_DIR),
        "CLAUDE_DEVTOOLS_URL": f"http://127.0.0.1:{SERVER_PORT}"}))
    impl = PosixTerm if HAS_PTY else WindowsTerm
    # check the cap BEFORE spawning: refusing after the fork left the new
    # child running with no tab to close it from
    with TERMS_LOCK:
        for tid in [tid for tid, tt in TERMS.items() if not tt.alive]:
            del TERMS[tid]                   # exited ones were _finish()ed
        if len(TERMS) >= MAX_TERMS:
            raise RuntimeError("too many open terminals — close one first")
    # spawn at the client's real viewport size: a child that starts at the
    # wrong width emits wrapped output that stays wrong after the SIGWINCH
    t = impl(argv, cwd, cols=clamp_dim(cols, 100), rows=clamp_dim(rows, 30),
             env=env)
    t.notes = notes
    t.kind = kind
    with TERMS_LOCK:
        TERMS[t.id] = t     # ponytail: two racing starts can reach MAX_TERMS+1
    return t


# ---------------------------------------------------------------- HTTP

def page_csp(body):
    """CSP for the dashboard page: scripts only from /vendor and the one inline
    <script> (pinned by hash, recomputed per serve, so no build step). Inline
    styles stay allowed: KaTeX and xterm set them, and they cannot run code."""
    m = re.search(rb"<script>(.*?)</script>", body, re.S)
    # hash what the browser hashes: HTML parsing turns CRLF and lone CR into LF,
    # and a Git-for-Windows checkout (autocrlf) serves index.html with CRLF
    src = m.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n") if m else b""
    h = base64.b64encode(hashlib.sha256(src).digest()).decode() if m else ""
    return ("default-src 'self'; script-src 'self' 'sha256-%s'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "font-src 'self'; frame-src 'self'; object-src 'self'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'" % h)


class Handler(BaseHTTPRequestHandler):
    server_version = "ember/" + VERSION
    root = CLAUDE_ROOT  # overridden in main()

    def log_message(self, fmt, *args):
        # never let a token reach the log: query-string tokens would otherwise
        # persist wherever stderr is redirected
        line = fmt % args
        line = re.sub(r"([?&](?:token|k|c)=)[A-Za-z0-9]+", r"\1[redacted]", line)
        LOG.info(line)

    def parse_request(self):
        self._t0 = time.time()
        return super().parse_request()

    def log_request(self, code="-", size="-"):
        ms = (time.time() - getattr(self, "_t0", time.time())) * 1000
        try:
            ok = 200 <= int(code) < 400
        except (TypeError, ValueError):
            ok = False
        if ok and ms < SLOW_REQUEST_S * 1000:
            return                                  # quiet: a normal poll
        self.log_message('"%s" %s %s %.0fms', self.requestline, code, size, ms)
        if not ok:
            RECENT_ERRORS.append({"t": time.time(), "code": code,
                                  "req": re.sub(r"([?&](?:token|k|c)=)[A-Za-z0-9]+",
                                                r"\1[redacted]", self.requestline)})

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def _host_ok(self):
        """Reject foreign Host headers (DNS-rebinding guard)."""
        h = self.headers.get("Host")
        if not h:
            return True                      # non-browser clients may omit it
        return h.rsplit(":", 1)[0].strip("[]").lower() in ALLOWED_HOSTS

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json_bytes(self, body, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg):
        self._json({"error": msg}, code)

    def _cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "cdl":
                return v
        return ""

    def _authed(self, qs, path=""):
        run_tok = self.headers.get("X-Ember-Run-Token") or ""
        if run_tok:                         # ember_mcp.py: its own token, for /api/mcp/* only
            return path.startswith("/api/mcp/") and secrets.compare_digest(run_tok, RUN_TOKEN)
        tok = (self.headers.get("X-Devtools-Token") or qs.get("token", [""])[0]
               or self._cookie_token())
        return bool(tok) and secrets.compare_digest(tok, SERVER_TOKEN or "")

    def do_GET(self):
        try:
            if not self._host_ok():
                self._err(403, "bad Host header")
                return
            u = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(u.query)
            p = u.path

            if p.startswith("/api/") and not self._authed(qs, p):
                self._err(401, "missing or bad token — open the dashboard from a login link")
                return

            if p == "/hello":
                n = qs.get("n", [""])[0]
                if not re.fullmatch(r"[0-9a-f]{16,64}", n):
                    self._err(400, "bad nonce")
                    return
                self._json({"mac": hello_mac(SERVER_TOKEN or "", n)})
                return

            if p == "/launch":
                # the app launcher's entry point: exchange the token (query)
                # for a browser cookie, then land on the dashboard. A real
                # navigation — immune to fragment-only tab-reuse races.
                k = qs.get("k", [""])[0]
                c = qs.get("c", [""])[0]
                ok = (c and launch_code_take(c)) or (
                    k and secrets.compare_digest(k, SERVER_TOKEN or ""))
                if not ok:
                    self._err(403, "bad launch token")
                    return
                self.send_response(302)
                # the release smoke test asks the native window to draw a PDF
                self.send_header("Location", "/#selftest=pdf" if qs.get("selftest") == ["pdf"] else "/")
                self.send_header("Set-Cookie",
                                 f"cdl={SERVER_TOKEN}; Path=/; SameSite=Strict; "
                                 f"Max-Age=31536000")
                self.end_headers()
                return

            if p in ("/", "/index.html"):
                body = (HERE / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", page_csp(body))
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
                return

            # /assets/ = docs/assets (the README's pictures, shown on Home too)
            if p.startswith(("/vendor/", "/assets/")):
                pre, name = p[1:].split("/", 1)
                if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
                    self._err(404, "not found")
                    return
                f = HERE / ("vendor" if pre == "vendor" else "docs/assets") / name
                if not f.is_file():
                    self._err(404, "not found")
                    return
                if name.endswith(".svg"):
                    ctype = "image/svg+xml"
                elif name.endswith(".css"):
                    ctype = "text/css"
                elif name.endswith(".woff2"):
                    ctype = "font/woff2"
                elif name.endswith(".txt"):
                    ctype = "text/plain; charset=utf-8"
                elif name.endswith(".wasm"):
                    ctype = "application/wasm"        # pdf.js decoders; streaming compile needs it
                elif name.endswith(".pdf"):
                    ctype = "application/pdf"
                else:
                    ctype = "text/javascript"     # .js and .mjs (pdf.js modules)
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(body)
                return

            if p == "/api/term/stream":
                self.stream_term(qs)
                return

            if p == "/api/usage/history":
                try:
                    days = int(qs.get("days", ["90"])[0])
                except ValueError:
                    days = 90
                self._json(usage_history(self.root, days))
                return

            if p == "/api/subscriptions":
                self._json({"subscriptions": subscriptions()})
                return

            if p == "/api/usage":
                u = usage_summary(self.root)
                u["official"] = official_limits()
                self._json(u)
                return

            if p == "/api/events":
                try:
                    since = int(qs.get("since", ["-1"])[0])
                except ValueError:
                    since = -1
                self._json(events_since(since))
                return

            if p == "/api/guards":
                try:
                    since = int(qs.get("since", ["0"])[0])
                except ValueError:
                    since = 0
                self._json(events_since(since, limit=100, path=GUARDS_FILE))
                return

            if p == "/api/term/summary":
                s = summary_with_improve(qs.get("id", [""])[0])
                if s is None:
                    self._err(404, "no summary (yet)")
                    return
                self._json(s)
                return

            if p == "/api/state":
                self._json({"layout": state_read().get("layout"),
                            "improve": improve_enabled(),
                            "open_in": open_in(),
                            "updates": updates_enabled(),
                            "has_terminal": HAS_TERMINAL,
                            "terminal_blocked": (None if HAS_TERMINAL
                                                 else winconpty.unsupported_reason()),
                            "platform": sys.platform})
                return

            if p == "/api/viz":
                files, d = viz_list(qs.get("dir", [None])[0])
                self._json({"dir": str(d), "default_dir": str(VIZ_DIR), "files": files})
                return

            if p == "/api/update":
                self._json(update_info(force=qs.get("force", [""])[0] == "1"))
                return

            if p == "/api/addons":
                self._json(addons_status())
                return

            if p == "/api/review":
                task = qs.get("task", [""])[0] or None
                d = review_read(qs.get("path", [""])[0], task)
                if task and re.fullmatch(r"[0-9a-f]{12}", task):
                    try:                    # opened for review in a task: keep its versions from now on
                        task_get(task)
                        versions_track(Path(d["image"]), task)
                    except Exception as e:   # optional: never fails the review itself
                        LOG.warning("versions of %s: %s", d["image"], e)
                self._json(d)
                return

            if p == "/api/versions":
                self._json(versions_list(qs.get("path", [""])[0], qs.get("task", [""])[0]))
                return

            if p == "/api/versions/file":
                data, ctype = version_file(qs.get("path", [""])[0], qs.get("id", [""])[0])
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                if ctype == "image/svg+xml":
                    self.send_header("Content-Security-Policy", "sandbox")     # an SVG runs no script here
                self.end_headers()
                self.wfile.write(data)
                return

            if p == "/api/task/comments":
                self._json(diffcomments_read(qs.get("task", [""])[0]))
                return

            if p == "/api/task/export":
                task, fmt = qs.get("task", [""])[0], qs.get("format", ["md"])[0]
                if fmt not in ("md", "json"):
                    self._err(400, "format is md or json")
                    return
                data, ctype = task_export(task, fmt)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Disposition", f'attachment; filename="ember-task-{task}.{fmt}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return

            if p == "/api/office":
                self._json({"found": office_bin() is not None})
                return

            if p == "/api/office/pdf":          # a deck as pages (LibreOffice)
                code, out = office_pdf(qs.get("path", [""])[0])
                if code != 200:
                    self._json(out, code)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(out)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(out)
                return

            if p == "/api/fs":
                self._json(fs_listing(qs.get("path", [None])[0]))
                return

            if p == "/api/fs/file":
                raw = qs.get("path", [""])[0]
                f = safe_home_path(raw)
                ext = f.suffix.lower()
                if is_sensitive(f.name):
                    self._err(403, "refused: file looks like it contains secrets")
                    return
                if not f.is_file() or (ext not in VIZ_TYPES and ext not in FS_TEXT):
                    self._err(404, "not previewable")
                    return
                if f.stat().st_size > 20 * 1024 * 1024:
                    self._err(413, "file too large to preview")
                    return
                ctype = VIZ_TYPES.get(ext, "text/plain")
                body = f.read_bytes()
                if ext in (".html", ".htm"):
                    body = fit_graph_html(body)
                self.send_response(200)
                self.send_header("Content-Type", ctype + "; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if ext in (".html", ".htm"):
                    # previews render in a sandboxed iframe (opaque origin: no
                    # access to this server's API or cookies). Allow https so
                    # CDN-based pages (e.g. graphify's vis-network) render.
                    self.send_header("Content-Security-Policy",
                                     "sandbox allow-scripts; "
                                     "default-src 'unsafe-inline' data: blob: https:")
                self.end_headers()
                self.wfile.write(body)
                return

            if p == "/api/doc/markdown":     # document preview (MarkItDown)
                code, body = doc_markdown(qs.get("path", [""])[0])
                self._json(body, code)
                return

            if p == "/api/setup":
                self._json(setup_status(self.root))
                return

            if p == "/api/usage/sources":
                try:
                    days = int(qs.get("days", ["7"])[0])
                except ValueError:
                    days = 7
                self._json(usage_sources(self.root, days))
                return

            if p == "/api/pending":
                self._json(pending_request(self.root, qs.get("cwd", [""])[0],
                                           qs.get("session", [""])[0]))
                return

            if p == "/api/gitdiff":
                cwd = qs.get("cwd", [""])[0]
                if not review_allowed(self.root, cwd):
                    self._err(403, "Review changes reads folders under your home folder or a project's")
                    return
                fr, to = qs.get("from", [""])[0], qs.get("to", [""])[0]
                d = git_diff(cwd, qs.get("base", [""])[0] or None, between=(fr, to) if fr and to else None)
                task = qs.get("task", [""])[0]
                if not d["git"] and task:
                    d = folder_diff(task, cwd)
                since = qs.get("since", [""])[0]
                if since:
                    d["since"] = changed_since(d, cwd, float(since))
                self._json(d)
                return

            if p == "/api/graph":
                cwd = qs.get("cwd", [""])[0]
                if not review_allowed(self.root, cwd):
                    self._err(403, "The graph reads folders under your home folder or a project's")
                    return
                try:
                    self._json(graph_view(cwd, qs.get("task", [""])[0], qs.get("scope", ["project"])[0]))
                except ValueError as e:
                    self._err(400, str(e))
                return

            if p == "/api/profiles":
                self._json(list_profiles())
                return

            if p == "/api/tasks":
                self._json({"tasks": tasks_view()})
                return

            if p == "/api/history":
                source = qs.get("source", [""])[0]
                cursor = qs.get("cursor", [""])[0] or None
                try:
                    self._json(local_history(source, cursor))
                except (codex_client.RpcError, OSError, TimeoutError) as e:
                    LOG.info("Local history unavailable for %s: %s", source, type(e).__name__)
                    self._err(502, "Local session list unavailable")
                return

            if p == "/api/agents":
                self._json(agents_status())
                return

            if p == "/api/thread":
                have = qs.get("have", [None])[0]
                self._json(thread_view(qs.get("task", [""])[0], int(qs.get("since", ["0"])[0] or 0),
                                       float(qs.get("wait", ["0"])[0] or 0), int(have) if have is not None else None))
                return

            if p == "/api/run/step":
                self._json(stepdetail_read(qs.get("run", [""])[0], int(qs.get("n", [""])[0])))
                return

            if p == "/api/local/models":               # desk · p6c: the Local models screen
                self._json(local_models_view())
                return

            if p == "/api/local/get":                  # a download's progress (POST starts it)
                j = LMS_GET.get(qs.get("id", [""])[0])
                if not j:
                    raise ValueError("no such download (they last until Ember restarts)")
                self._json(j)
                return

            if p == "/api/mcp/agents":
                self._json(mcp_agents(qs.get("cwd", [""])[0] or None, qs.get("task", [""])[0] or None))
                return

            if p == "/api/mcp/run":
                self._json(mcp_wait(qs.get("id", [""])[0], float(qs.get("wait", ["0"])[0] or 0)))
                return

            if p == "/api/task/handoff":
                self._json(handoff_draft(self.root, qs.get("id", [""])[0], qs.get("to", ["codex"])[0]))
                return

            if p == "/api/task/messages":
                g = lambda k: qs.get(k, [""])[0]
                cwd = str(safe_home_path(g("cwd")))
                try:
                    limit = min(4000, max(1, int(g("limit") or 40)))
                    self._json({"messages": task_messages(self.root, g("provider"), cwd, g("id"), limit)})
                except (codex_client.RpcError, OSError, TimeoutError) as e:
                    self._err(502, str(e))
                return

            if p == "/api/task/subagents":
                self._json({"subagents": task_subagents(self.root, qs.get("task", [""])[0])})
                return

            if p.startswith("/api/codex/"):
                self.codex_call(p, qs, None)
                return

            if p.startswith("/api/opencode/"):
                self.opencode_call(p, qs, None)
                return

            if p == "/api/home":
                self._json(home_summary(self.root, qs.get("dir", [None])[0]))
                return

            if p == "/api/health":
                with TERMS_LOCK:
                    terms = [{"id": t.id, "label": t.label, "alive": t.alive}
                             for t in TERMS.values()]
                self._json({"version": VERSION, "pid": os.getpid(),
                            "uptime_s": round(time.time() - STARTED),
                            "python": sys.version.split()[0], "os": host_os(),
                            "terminals": terms,
                            "caches": {"meta": len(_meta_cache), "usage": len(_usage_cache),
                                       "sessions": len(_session_cache)},
                            "recent_errors": list(RECENT_ERRORS)})
                return

            if p == "/api/term/list":
                # live terminals, so a reloaded page can re-attach to them
                with TERMS_LOCK:
                    self._json([{"id": t.id, "label": t.label, "cwd": t.cwd,
                                 "alive": t.alive, "cols": t.cols, "rows": t.rows,
                                 "kind": getattr(t, "kind", "claude" if t.is_claude else "shell"),
                                 "sid": getattr(t, "sid", None)}
                                for t in TERMS.values() if t.alive])
                return

            if p == "/api/projects":
                self._json(list_projects(self.root))
                return

            if p == "/api/sessions":
                slug = qs.get("project", [""])[0]
                d = safe_project_path(self.root, slug)
                metas = [session_meta(f) for f in d.glob("*.jsonl")]
                metas.sort(key=lambda m: m["mtime"], reverse=True)
                self._json(metas)
                return

            if p == "/api/session":
                slug = qs.get("project", [""])[0]
                sid = qs.get("id", [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", sid or ""):
                    self._err(400, "bad session id")
                    return
                f = safe_project_path(self.root, slug) / f"{sid}.jsonl"
                if not f.is_file():
                    self._err(404, "session not found")
                    return
                self._send_json_bytes(session_json(f))
                return

            if p == "/api/session/tail":
                slug = qs.get("project", [""])[0]
                sid = qs.get("id", [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", sid or ""):
                    self._err(400, "bad session id")
                    return
                f = safe_project_path(self.root, slug) / f"{sid}.jsonl"
                if not f.is_file():
                    self._err(404, "session not found")
                    return
                self._send_json_bytes(session_tail(f, qs.get("key", [""])[0],
                                                   qs.get("cursor", [""])[0]))
                return

            if p == "/api/session/range":
                slug = qs.get("project", [""])[0]
                sid = qs.get("id", [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", sid or ""):
                    self._err(400, "bad session id")
                    return
                f = safe_project_path(self.root, slug) / f"{sid}.jsonl"
                if not f.is_file():
                    self._err(404, "session not found")
                    return
                try:
                    a, b = int(qs.get("from", ["0"])[0]), int(qs.get("to", ["0"])[0])
                except ValueError:
                    self._err(400, "bad range")
                    return
                self._send_json_bytes(session_range(f, qs.get("cursor", [""])[0], a, b,
                                                    qs.get("find", [None])[0]))
                return

            if p == "/api/subagent":
                slug = qs.get("project", [""])[0]
                sid = qs.get("session", [""])[0]
                agent = qs.get("agent", [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", sid or "") or \
                   not re.fullmatch(r"[A-Za-z0-9_.-]+\.jsonl", agent or ""):
                    self._err(400, "bad id")
                    return
                f = safe_project_path(self.root, slug) / sid / "subagents" / agent
                if not f.is_file():
                    self._err(404, "subagent not found")
                    return
                self._json(parse_session(f, include_sidechain=True))
                return

            if p == "/api/plan":
                slug = qs.get("project", [""])[0]
                cwd = qs.get("cwd", [None])[0] or project_cwd(self.root, slug)
                if not cwd:
                    self._json({"dir": None, "candidates": [], "items": [],
                                "done": 0, "total": 0, "file": None})
                    return
                self._json(plan_read(cwd, qs.get("file", [None])[0]))
                return

            if p == "/api/config":
                self._json(config_view(qs.get("cwd", [None])[0]))
                return

            if p == "/api/improve":
                cwd = qs.get("cwd", [None])[0]
                slug = (mangle_cwd(cwd) if cwd
                        else qs.get("project", [""])[0])
                out = improve_reports(slug)
                out["enabled"] = improve_enabled()
                self._json(out)
                return

            if p == "/api/memory":
                slug = qs.get("project", [""])[0]
                self._json(read_memory(self.root, slug))
                return

            if p == "/api/search":
                q = qs.get("q", [""])[0]
                if len(q) < 2:
                    self._err(400, "query too short")
                    return
                proj = qs.get("project", [None])[0]
                self._json(search_all(self.root, q, proj))
                return

            self._err(404, "not found")
        except (FileNotFoundError, ValueError) as e:
            self._err(404, str(e))
        except BrokenPipeError:
            pass
        except Exception as e:  # keep the server alive; report the error
            LOG.error("GET %s failed\n%s", self.path.split("?")[0], traceback.format_exc())
            self._err(500, f"{type(e).__name__}: {e}")

    def do_POST(self):
        try:
            if not self._host_ok():
                self._err(403, "bad Host header")
                return
            # CSRF guard: browsers can fire cross-origin "simple" POSTs at
            # localhost without preflight. Requiring a JSON content type forces
            # a preflight (which we never approve), and any Origin header must
            # be our own host. curl/local scripts just set the JSON header.
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
            if ctype != "application/json":
                self._err(403, "Content-Type must be application/json")
                return
            origin = self.headers.get("Origin")
            if origin:
                host = urllib.parse.urlparse(origin).netloc.split(":")[0]
                if host not in ("127.0.0.1", "localhost", "[::1]"):
                    self._err(403, "cross-origin request refused")
                    return
            u = urllib.parse.urlparse(self.path)
            if not self._authed(urllib.parse.parse_qs(u.query), u.path):
                self._err(401, "missing or bad token — open the dashboard from a login link")
                return
            n = int(self.headers.get("Content-Length") or 0)
            if u.path == "/api/upload" and n > UPLOAD_MAX * 4 // 3 + 4096:     # base64 + JSON keys
                self._err(413, "file too large (20 MB max)")
                return
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            p = u.path

            if p == "/api/upload":            # a file dropped on the chat composer
                self._json(save_upload(body.get("dir"), body.get("name"), body.get("data")))
                return

            if p == "/api/selftest":         # the page's report for tools/smoke_app.py
                (APP_DIR / "selftest.json").write_text(json.dumps(
                    {k: str(v)[:500] for k, v in body.items()} if isinstance(body, dict) else {}))
                self._json({"ok": True})
                return

            if p == "/api/launch-code":
                self._json({"code": launch_code_new()})
                return

            if p == "/api/state":
                layout = body.get("layout")
                if isinstance(layout, dict):
                    clean = {k: float(v) for k, v in layout.items()
                             if k in ("col2", "rowL", "rowR", "rowP", "sidebar", "headH")
                             and isinstance(v, (int, float))}
                    state_write({"layout": clean})
                if isinstance(body.get("improve"), bool):
                    state_write({"improve": body["improve"]})
                if isinstance(body.get("updates"), bool):
                    state_write({"updates": body["updates"]})
                if body.get("open_in") in ("window", "browser"):
                    state_write({"open_in": body["open_in"]})
                if "zai_plan" in body and (body["zai_plan"] is None or isinstance(body["zai_plan"], str) and body["zai_plan"] in ZAI_LIMITS):
                    state_write({"zai_plan": body["zai_plan"]})
                    _subs_cache.pop("zai", None)
                self._json({"ok": True, "improve": improve_enabled(),
                            "updates": updates_enabled(), "open_in": open_in()})
                return

            if p in ("/api/plan/toggle", "/api/plan/create"):
                slug = body.get("project") or ""
                cwd = body.get("cwd") or project_cwd(self.root, slug)
                if not cwd:
                    self._err(404, "project has no working directory")
                    return
                if p.endswith("create"):
                    self._json(plan_create(cwd))
                else:
                    self._json(plan_toggle(cwd, body.get("file"),
                                           body.get("line"),
                                           body.get("expect"),
                                           body.get("state", "done")))
                return

            if p == "/api/tasks":
                self._json(task_put(body))
                return

            if p == "/api/runs":                       # the composer: the targets answer in turn
                t, text = task_get(body.get("task")), str(body.get("text") or "")
                targets = [x for x in body.get("targets") or [] if isinstance(x, dict)][:4]
                if not targets:                        # no @: the lead
                    targets = [dict(task_roles(t)["lead"], mode=body.get("mode") or "edit")]
                for x in targets:                      # refused before anything is recorded
                    if x.get("agent") not in RUN_AGENTS or (x.get("model") and not AGENT_MODEL_RE.fullmatch(str(x["model"]))):
                        raise ValueError("unknown agent or bad model name")
                if not text.strip():
                    raise ValueError("an empty message")
                thread_add(t["id"], {"kind": "message", "from": "you", "text": text,
                                     "to": [{"agent": x.get("agent"), "model": x.get("model") or ""} for x in targets]})
                out = send_turns(t["id"], text, targets)
                out["runs"] = [run_public(r) for r in list(RUNS.values()) if r.get("qturn") in out["turns"]]
                self._json(out)
                return

            if p == "/api/runs/steer":                 # "send now": into the turn that runs (person's token only)
                self._json(steer_run(body.get("task"), body.get("text"), body.get("agent")))
                return

            if p == "/api/runs/wait":
                action = body.get("action")
                if action not in ("now", "cancel", "handover"):
                    raise ValueError("a wait action is now, cancel or handover")
                self._json(finish_wait(body.get("task"), str(body.get("run") or ""), action,
                                       body.get("agent"), body.get("model")))
                return

            if p == "/api/turn/cancel":
                turn_cancel(task_get(body.get("task"))["id"], str(body.get("turn") or ""))
                self._json({"ok": True})
                return

            if p == "/api/council":
                t, mode = task_get(body.get("task")), "edit" if body.get("mode") == "edit" else "read"
                base = council_base(t) if mode == "edit" else None    # a plain folder: refused, nothing recorded
                thread_add(t["id"], {"kind": "message", "from": "you", "text": str(body.get("question") or ""),
                                     "to": "parallel" if mode == "edit" and not body.get("chair") else "council"})
                self._json(start_council(t["id"], str(body.get("question") or ""), body.get("members") or [],
                                         body.get("chair"), mode=mode, base=base))
                return

            if p in ("/api/worktree/apply", "/api/worktree/discard"):
                fn = worktree_apply if p.endswith("apply") else worktree_discard
                self._json(fn(task_get(body.get("task"))["id"], str(body.get("run") or "")))
                return

            if p == "/api/loop":
                thread_add(task_get(body.get("task"))["id"], {"kind": "message", "from": "you",
                                                             "text": str(body.get("brief") or ""), "to": "loop"})
                self._json(start_loop(body.get("task"), body.get("writer") or {}, body.get("reviewer") or {},
                                      str(body.get("brief") or ""), str(body.get("check") or ""),
                                      body.get("rounds", 1)))
                return

            if p == "/api/run/stop":
                stop_run(str(body.get("run")))
                self._json({"ok": True})
                return

            if p == "/api/run/approve":
                approve_run(str(body.get("run")))
                self._json({"ok": True})
                return

            if p == "/api/task/pause":
                set_paused(task_get(body.get("task"))["id"], bool(body.get("paused")))
                self._json({"paused": task_paused(body.get("task"))})
                return

            if p == "/api/mcp/run":                    # ember_mcp.py: an agent starts a run
                self._json(mcp_start(body))
                return

            if p == "/api/mcp/check":                  # ember_mcp.py: the lead runs the task's test command
                self._json(mcp_check(body))
                return

            if p == "/api/mcp/graph_query":            # ember_mcp.py: a bounded query of the folder's graphify graph
                self._json(mcp_graph_query(body))
                return

            if p.startswith("/api/codex/"):
                self.codex_call(p, None, body)
                return

            if p.startswith("/api/opencode/"):
                self.opencode_call(p, None, body)
                return

            if p == "/api/local/get":                  # download a model through LM Studio (its own choice of variant)
                self._json(lmstudio_get(body.get("name")))
                return

            if p in ("/api/local/server", "/api/local/load", "/api/local/unload"):   # desk · p6c, on a click
                try:
                    self._json(lmstudio_server_set(body.get("on")) if p == "/api/local/server" else
                               lmstudio_load_listed(body.get("id")) if p == "/api/local/load" else
                               lmstudio_unload_listed(body.get("id")))
                except RuntimeError as e:          # LM Studio said no: not a "too many requests"
                    self._err(502, str(e))
                return

            if p == "/api/local/lmstudio-start":       # only on the person's click
                lms = opencode_client.find_lms()
                if not lms:
                    raise FileNotFoundError("LM Studio's lms command was not found. Open LM Studio once to install it.")
                r = subprocess.run([lms, "server", "start"], capture_output=True, text=True, timeout=60,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                st = lmstudio_status()
                if not st["running"]:
                    self._err(502, "LM Studio's server did not start: " + (r.stderr or r.stdout or "").strip()[-300:])
                    return
                self._json(st)
                return

            if p in ("/api/task/comments", "/api/task/verdict", "/api/review/accept"):
                try:
                    if p == "/api/task/comments":
                        out = diffcomments_op(str(body.get("task") or ""), body)
                    elif p == "/api/task/verdict":
                        out = task_verdict(body)
                    else:
                        out = review_accept(body.get("path") or "", body.get("task") or None,
                                            body.get("expect_revision"))
                except Stale as e:              # an old revision: the current doc, to merge and retry
                    self._json(dict(e.doc, error=str(e)), 409)
                    return
                except ValueError as e:         # bad input (409 stays for stale writes)
                    self._err(400, str(e))
                    return
                except FileNotFoundError as e:
                    self._err(404, str(e))
                    return
                self._json(out)
                return

            if p == "/api/review":
                self._json(review_write(body.get("path") or "",
                                        body.get("comments"),
                                        body.get("revision")))
                return

            if p == "/api/retention":
                self._json(retention_set(body.get("days"), self.root))
                return

            if p == "/api/profile":
                if body.get("create"):
                    self._json(create_profile(body["create"]))
                else:
                    self._json(use_profile(body.get("path") or ""))
                return

            if p == "/api/shutdown":
                # close every terminal session gracefully IN PARALLEL so
                # Claude Code sessions get to run their SessionEnd hooks,
                # then exit once they are all down (or after the timeout).
                with TERMS_LOCK:
                    terms = list(TERMS.values())
                    TERMS.clear()
                for t in terms:
                    t.snap = None           # no one is left to read an end card
                threads = [threading.Thread(target=t.close_gracefully, daemon=True)
                           for t in terms]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=30.0)
                if CODEX:
                    CODEX.close()           # declines any approval still waiting
                if OPENCODE:
                    OPENCODE.close()        # rejects any permission still waiting
                self._json({"ok": True, "bye": True, "closed": len(terms)})
                threading.Timer(0.4, os._exit, [0]).start()
                return

            if p == "/api/term/start":
                kind = body.get("kind", "claude")
                cwd = None
                if body.get("project"):
                    cwd = project_cwd(self.root, body["project"])
                if body.get("cwd") and os.path.isdir(body["cwd"]):
                    cwd = body["cwd"]
                sid = body.get("session")
                if sid and not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
                    self._err(400, "bad session id")
                    return
                prompt = body.get("prompt")
                if prompt is not None and not isinstance(prompt, str):
                    prompt = None
                t = start_term(kind, cwd, sid, prompt=prompt,
                               cols=body.get("cols", 100),
                               rows=body.get("rows", 30),
                               opts=body.get("options"), task=body.get("task"))
                self._json({"id": t.id, "label": t.label, "cwd": t.cwd,
                            "argv": t.argv, "sid": getattr(t, "sid", None),
                            "notes": getattr(t, "notes", [])})
                return

            if p == "/api/practice/create":
                self._json(practice_create())
                return

            if p == "/api/practice":
                self._json(practice_sync(self.root))
                return

            if p == "/api/export":
                self._json({"ok": True, "path": save_export(body.get("name"), body.get("html"))})
                return

            if p == "/api/term/sessionlog":
                try:
                    self._json({"ok": True, "path": append_session_log(str(body.get("id", "")))})
                except KeyError:
                    self._err(404, "no summary for that terminal")
                except OSError as e:
                    self._err(500, f"could not write the session log: {e}")
                return

            t = None
            tid = body.get("id", "")
            with TERMS_LOCK:
                t = TERMS.get(tid)
            if t is None:
                self._err(404, "terminal not found")
                return

            if p == "/api/term/input":
                try:
                    t.write(base64.b64decode(body.get("data", "")))
                except TimeoutError as e:
                    self._err(504, str(e))
                    return
                except OSError as e:
                    self._err(410, f"Terminal input failed: {e}")
                    return
                self._json({"ok": True})
                return
            if p == "/api/term/resize":
                t.resize(clamp_dim(body.get("cols"), 100),
                         clamp_dim(body.get("rows"), 30))
                self._json({"ok": True, "cols": t.cols, "rows": t.rows})
                return
            if p == "/api/term/kill":
                t.kill()
                with TERMS_LOCK:
                    TERMS.pop(tid, None)
                self._json({"ok": True})
                return

            self._err(404, "not found")
        except NotImplementedError as e:
            self._err(501, str(e))
        except FileNotFoundError as e:
            self._err(424, str(e))
        except RuntimeError as e:
            self._err(429, str(e))
        except ValueError as e:
            self._err(409, str(e))
        except BrokenPipeError:
            pass
        except Exception as e:
            LOG.error("POST %s failed\n%s", self.path.split("?")[0], traceback.format_exc())
            self._err(500, f"{type(e).__name__}: {e}")

    def codex_call(self, p, qs, body):
        """/api/codex/*: GET status|threads|thread|events, POST start|send|interrupt|approve."""
        q = (lambda k, d="": (qs.get(k) or [d])[0]) if qs is not None else None
        c = codex()
        try:
            if q and p == "/api/codex/status":
                out = codex_status()
            elif q and p == "/api/codex/usage":
                out = codex_usage()
            elif q and p == "/api/codex/models":
                out = {"models": c.models()}
            elif q and p == "/api/codex/threads":
                out = c.threads(cwd=q("cwd") or None, cursor=q("cursor") or None)
            elif q and p == "/api/codex/events":
                if not c.alive():
                    c.start()
                out = c.events_since(int(q("since", "0")), thread=q("thread") or None,
                                     wait=min(20.0, float(q("wait", "0"))))
            elif body is not None and p == "/api/codex/start":
                cwd = str(safe_home_path(body.get("cwd")))
                if not c.alive():
                    c.start()
                seq = c.seq                     # before the first turn: the page follows from here
                runtime, model = split_local_model(body.get("model"))
                if model and not AGENT_MODEL_RE.fullmatch(model):
                    raise ValueError("bad model name")
                developer, config = codex_instructions(c)
                out = c.start_thread(cwd, str(body.get("text") or ""), model=model, provider=runtime,
                                     developer=developer, config=config)
                out["seq"] = seq
                if body.get("task"):
                    out["task"] = task_put({"id": body["task"], "link": {
                        "provider": "codex", "id": out["thread"]["id"], "root": c.info and c.info.get("codexHome"),
                        "model": body.get("model")}})
            elif body is not None and p == "/api/codex/send":
                seq = c.seq                     # before the turn: the page follows from here, missing nothing
                out = {"turn": c.send(str(body.get("thread")), str(body.get("text") or "")), "seq": seq}
            elif body is not None and p == "/api/codex/interrupt":
                out = c.interrupt(str(body.get("thread")), str(body.get("turn")))
            elif body is not None and p == "/api/codex/approve":
                key = pending_id(c, body.get("id"))
                if key is None:
                    raise ValueError("that request is no longer waiting")
                c.answer(key, body.get("decision"))
                out = {"ok": True}
            else:
                self._err(404, "unknown codex call")
                return
        except FileNotFoundError as e:
            self._err(404, str(e))
            return
        except codex_client.Unavailable as e:
            self._err(501, "this Codex version does not support that: " + str(e))
            return
        except (codex_client.RpcError, TimeoutError, OSError) as e:
            self._err(502, "Codex: " + str(e))
            return
        self._json(out)

    def opencode_call(self, p, qs, body):
        """/api/opencode/*: GET status|sessions|local-models|events,
        POST start|send|abort|approve. Folders go through safe_home_path."""
        q = (lambda k, d="": (qs.get(k) or [d])[0]) if qs is not None else None
        c = opencode()
        try:
            if q and p == "/api/opencode/status":
                out = opencode_status()
            elif q and p == "/api/opencode/local-models":
                out = {"models": local_models_cached(0), "lmstudio": lmstudio_status(),
                       "mem": local_hardware()["mem"]}      # desk · p6c: fit advice in the pickers
            elif q and p == "/api/opencode/models":
                # a model downloaded since OpenCode started: picked up while nothing runs
                c.refresh()
                d = c.models(str(safe_home_path(q("cwd") or str(Path.home()))))
                here = {f"{m['runtime']}/{m['id']}" for m in local_models_cached()}
                # LM Studio's built-in catalog lists models never downloaded: only what is on this machine
                d["models"] = [m for m in d["models"] if m["id"].split("/")[0] not in LOCAL_RUNTIMES
                               or m["id"] in here]
                out = d
            elif q and p == "/api/opencode/suggest":       # a local model for this brief, on this machine
                out = local_suggestion(q("brief"), opencode_client.local_models(), machine_specs())
                if out.get("suggest"):
                    pv = "lmstudio" if out["runtime"] == "lmstudio" else "ollama"
                    out["model_ref"] = pv + "/" + out["model"]      # OpenCode's provider/model
            elif q and p == "/api/opencode/events":
                if not c.alive():
                    c.start()
                out = c.events_since(int(q("since", "0")), session=q("session") or None,
                                     wait=min(20.0, float(q("wait", "0"))))
            elif body is not None and p == "/api/opencode/start":
                cwd = str(safe_home_path(body.get("cwd")))
                c.refresh()
                c.start()
                seq = c.seq                     # the page follows from here: the first busy is not missed
                model = body.get("model") or None
                if model and not AGENT_MODEL_RE.fullmatch(str(model)):
                    raise ValueError("bad model name")
                model = model or opencode_default(c, cwd) or None
                out = {"session": opencode_start_chat(c, cwd, str(body.get("text") or ""), model,
                                                      agent_note(local=False)),
                       "seq": seq}
                if body.get("task"):
                    out["task"] = task_put({"id": body["task"], "link": {
                        "provider": "opencode", "id": out["session"]["id"], "model": model}})
            elif body is not None and p == "/api/opencode/send":
                opencode_send(c, str(body.get("session")), str(safe_home_path(body.get("cwd"))),
                              str(body.get("text") or ""), None, agent_note(local=False))
                out = {"ok": True}
            elif body is not None and p == "/api/opencode/abort":
                out = {"ok": c.abort(str(body.get("session")), str(safe_home_path(body.get("cwd"))))}
            elif body is not None and p == "/api/opencode/approve":
                key = pending_id(c, body.get("id"))
                if key is None:
                    raise ValueError("that request is no longer waiting")
                c.answer(key, body.get("decision"))
                out = {"ok": True}
            else:
                self._err(404, "unknown opencode call")
                return
        except FileNotFoundError as e:
            self._err(404, str(e))
            return
        except opencode_client.Unsupported as e:
            self._err(501, str(e))
            return
        except (opencode_client.Error, TimeoutError) as e:
            self._err(502, str(e))
            return
        self._json(out)

    def stream_term(self, qs):
        """SSE stream of several terminals' output: ?id=a&from=0&id=b&from=0.
        Frames: `data: <id> <offset> <base64>`, where offset is the absolute
        position just past the chunk, and `event: exit / data: <id>`."""
        ids, froms = qs.get("id", []), qs.get("from", [])
        pos = {}
        for i, tid in enumerate(ids):
            try:
                pos[tid] = max(0, int(froms[i]))
            except (IndexError, ValueError):
                pos[tid] = 0
        if not pos:
            self._err(400, "no terminal id")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while pos:
                with TERMS_COND:
                    seen = TERMS_SEQ
                wrote = False
                for tid in list(pos):
                    with TERMS_LOCK:
                        t = TERMS.get(tid)
                    if t is None:               # killed, or gone after a restart
                        chunk, alive, done = b"", False, True
                    else:
                        with t.cond:
                            # `pos` is absolute — translated, never an index
                            chunk, pos[tid] = t.slice_from(pos[tid])
                            alive = t.alive
                            done = not alive and pos[tid] >= t.produced()
                    if chunk:
                        b64 = base64.b64encode(chunk).decode()
                        self.wfile.write(f"data: {tid} {pos[tid]} {b64}\n\n".encode())
                        wrote = True
                    if done:
                        self.wfile.write(f"event: exit\ndata: {tid}\n\n".encode())
                        del pos[tid]
                        wrote = True
                if wrote:
                    self.wfile.flush()
                    continue
                with TERMS_COND:
                    changed = TERMS_COND.wait_for(lambda: TERMS_SEQ != seen, 15.0)
                if not changed:
                    self.wfile.write(b": keepalive\n\n")    # comment frame
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


class NotOurServer(Exception):
    pass


def local_opener():
    # no proxy: Windows' system proxy (ProxyOverride "<local>" skips only dotless
    # hosts) would otherwise receive 127.0.0.1 requests — and the token
    import urllib.request
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def launch_url(port):
    """Check the server on `port` holds our token, trade the token for a
    one-time code, return the /launch URL. Raises NotOurServer, OSError,
    ValueError or KeyError."""
    import hmac
    import urllib.request
    base = f"http://127.0.0.1:{port}"
    opener = local_opener()
    tok = TOKEN_FILE.read_text().strip()
    nonce = secrets.token_hex(16)
    with opener.open(f"{base}/hello?n={nonce}", timeout=3) as r:
        mac = json.loads(r.read())["mac"]
    if not hmac.compare_digest(mac, hello_mac(tok, nonce)):
        raise NotOurServer(f"the server on port {port} is not this user's "
                           f"Ember — refusing to send it the token")
    req = urllib.request.Request(
        f"{base}/api/launch-code", method="POST", data=b"{}",
        headers={"Content-Type": "application/json", "X-Devtools-Token": tok})
    with opener.open(req, timeout=3) as r:
        code = json.loads(r.read())["code"]
    return f"{base}/launch?c={code}"


def print_launch_url(port):
    """Launcher helper: print a one-time /launch URL. Returns an exit code."""
    try:
        print(launch_url(port))
    except NotOurServer as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError) as e:
        print(f"error: could not get a login code from http://127.0.0.1:{port}: {e}",
              file=sys.stderr)
        return 1
    return 0


def quick_edit_off():
    """Windows: a mouse click in the console starts a QuickEdit selection,
    which blocks every write to it — and each request logs a line, so the
    whole server hangs until Esc. Turn QuickEdit off for this console."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetStdHandle.restype = wintypes.HANDLE
    k32.GetStdHandle.argtypes = [wintypes.DWORD]
    k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    h = k32.GetStdHandle(wintypes.DWORD(-10).value)         # STD_INPUT_HANDLE
    mode = wintypes.DWORD()
    if k32.GetConsoleMode(h, ctypes.byref(mode)):           # False: no console
        # clear ENABLE_QUICK_EDIT_MODE; ENABLE_EXTENDED_FLAGS makes it stick
        k32.SetConsoleMode(h, (mode.value & ~0x0040) | 0x0080)


def kill_stale_server(port):
    """A wedged previous instance still holding the port blocks startup until
    reboot; kill it — but only if it is one of our own server runs."""
    if shutil.which("lsof") is None or shutil.which("ps") is None:   # Windows
        return
    try:
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
                             capture_output=True, text=True, timeout=5).stdout
    except subprocess.SubprocessError:
        return
    for pid_s in out.split():
        pid = int(pid_s)
        if pid == os.getpid():
            continue
        try:
            # -ww: Linux ps cuts the command at 80 columns without a tty
            cmd = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="],
                                 capture_output=True, text=True,
                                 timeout=5).stdout.strip()
        except subprocess.SubprocessError:
            continue
        # "server.py" = this file; "--server" = the frozen window build
        if "server.py" not in cmd and "--server" not in cmd:
            sys.exit(f"error: port {port} is held by another program "
                     f"(pid {pid}: {cmd[:100]}) — pass --port to pick another")
        print(f"killing stale Ember server on port {port} (pid {pid})",
              file=sys.stderr)
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind does a reverse-DNS getfqdn() between bind and
        # listen: seconds of refused connections where DNS is slow (CI Macs)
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def stop_agents():
    for c in (CODEX, OPENCODE):
        if c is not None:
            try:
                c.close()           # declines pending approvals, stops the child
            except Exception:
                pass


def main():
    atexit.register(stop_agents)
    # SIGTERM (a logout, `kill`, the native shell quitting) exits normally, so atexit runs
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))   # 143, as the shell reports it
    global CLAUDE_ROOT                   # --root becomes the profile on screen (below)
    ap = argparse.ArgumentParser(description="Ember — a workspace for Claude Code")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 3456)))
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    ap.add_argument("--root", default=str(CLAUDE_ROOT))
    ap.add_argument("--launch-url", action="store_true",
                    help="print a one-time login URL for a running server, then exit")
    args = ap.parse_args()
    if args.launch_url:
        sys.exit(print_launch_url(args.port))

    global SERVER_PORT, SERVER_TOKEN, ALLOWED_HOSTS, TERM_TOOLS
    TERM_TOOLS = True
    setup_logging()
    SERVER_PORT = args.port
    SERVER_TOKEN = load_token()
    ALLOWED_HOSTS = ALLOWED_HOSTS | {args.host.lower()}
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: binding beyond loopback exposes a shell to your "
              "network — anyone with the token gets code execution.",
              file=sys.stderr)
    Handler.root = Path(args.root).expanduser()
    CLAUDE_ROOT = Handler.root           # --root is the profile on screen, terminals included
    saved = state_read().get("profile")
    if (saved and args.root == str(CLAUDE_ROOT)
            and not os.environ.get("CLAUDE_ROOT") and not os.environ.get("CLAUDE_CONFIG_DIR")):
        try:
            use_profile(saved, startup=True)     # the profile on screen when Ember last quit
        except (ValueError, OSError):
            pass
    if not projects_dir(Handler.root).is_dir() and not is_default_root(Handler.root) \
            and Handler.root.is_dir():
        projects_dir(Handler.root).mkdir(exist_ok=True)    # a profile with no chat yet
    if not projects_dir(Handler.root).is_dir():
        sys.exit(f"error: {Handler.root}/projects not found — is this a Claude Code machine?")
    VIZ_DIR.mkdir(exist_ok=True)
    threading.Thread(target=compute_baseline, args=(Handler.root,), daemon=True).start()

    markers = inherited_session_markers()
    if markers:
        print(f"note: started from inside a Claude Code session; scrubbing "
              f"{len(markers)} session marker(s) from spawned terminals so "
              f"their transcripts are saved", file=sys.stderr)

    try:
        srv = Server((args.host, args.port), Handler)
    except OSError:
        kill_stale_server(args.port)
        srv = None
        for _ in range(20):                 # up to 10s for SIGTERM to land
            try:
                srv = Server((args.host, args.port), Handler)
                break
            except OSError:
                time.sleep(0.5)
        if srv is None:
            raise
    quick_edit_off()
    # never print the token: this output is often redirected to a log file.
    # ASCII only: a redirected Windows stdout is cp1252 and can't encode "→"
    py = "python" if os.name == "nt" else "python3"
    print(f"Ember running on http://{args.host}:{args.port}/ "
          f"- leave this window open (Ctrl+C stops it)")
    print(f"  to log in, run in another terminal and open the link it prints:\n"
          f"    {py} server.py --launch-url --port {args.port}")
    print(f"  (root: {Handler.root}; token file: {TOKEN_FILE})")
    try:
        # the local-agent note reads the model runtimes (~0.6 s): warm it now, not at the first chat
        threading.Thread(target=local_agent_note, daemon=True).start()
        restore_waits()
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
