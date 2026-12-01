#!/usr/bin/env python3
"""Ember's MCP server: lets an agent Ember launched start another agent through Ember.

A stdio MCP server (JSON-RPC 2.0, one JSON object per line, stdlib only,
Python 3.9+). Ember attaches it to every agent it launches. It is a thin
client of Ember's HTTP API: limits, approval and spawning all stay in Ember.

Configuration, from the environment only (Ember sets it per launch):
    EMBER_URL        e.g. http://127.0.0.1:3456
    EMBER_RUN_TOKEN  limited token, sent as the X-Ember-Run-Token header
    EMBER_TASK       task id (may be empty)
    EMBER_CWD        working folder
    EMBER_CALLER     who is calling: claude | codex | opencode

Ember routes used:
    GET  /api/mcp/agents               {agents: [{agent, model, label, where}]}
    POST /api/mcp/run                  {run, status, result, note?}
    GET  /api/mcp/run?id=&wait=        {run, status, result, agent, model, where, error}
    POST /api/mcp/graph_query          {answer}
An HTTP error carries {error: "..."}; it becomes a tool result with isError.

stdout carries protocol messages only; anything else goes to stderr.
"""
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
AGENTS = ("claude", "codex", "opencode")
SEEN = " The person sees every run in Ember."
WAIT = {"type": "integer", "minimum": 0, "maximum": 300}

TOOLS = [
    {
        "name": "list_agents",
        "description": "List the agents and models Ember can launch for you (Claude, Codex, and through "
                       "OpenCode: Gemini, z.ai, local models…), and this task's roles: the lead, the "
                       "reviewer and the implementers the person chose. Call this before start_run." + SEEN,
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "start_run",
        "description": "Launch another agent through Ember on a self-contained sub-task, in the "
                       "same working folder. mode 'read' (default) cannot change files; 'edit' "
                       "needs the person's approval. With wait_seconds > 0 Ember waits that long "
                       "for the result; otherwise poll it with run_result." + SEEN,
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": list(AGENTS), "description": "Which agent to launch."},
                "prompt": {"type": "string", "description": "The full instructions for the agent: it gets only this, not the "
                                                             "conversation, so include everything it needs. It ends with a short summary."},
                "model": {"type": "string", "description": "A model from list_agents; empty for the agent's default."},
                "mode": {"type": "string", "enum": ["read", "edit"], "default": "read",
                         "description": "read: no file changes. edit: may change files, after the person approves."},
                "wait_seconds": dict(WAIT, default=0, description="Seconds to wait for the result (0 to 300)."),
            },
            "required": ["agent", "prompt"],
        },
    },
    {
        "name": "run_result",
        "description": "Get the status and result of a run started with start_run, waiting up to "
                       "wait_seconds for it to finish." + SEEN,
        "inputSchema": {
            "type": "object",
            "properties": {
                "run": {"type": "string", "description": "The run id start_run returned."},
                "wait_seconds": dict(WAIT, default=30, description="Seconds to wait for the run to finish (0 to 300)."),
            },
            "required": ["run"],
        },
    },
    {
        "name": "run_check",
        "description": "Run this task's test command, the one the person set in Ember (no other command), "
                       "in the task's folder, and get its exit code and the end of its output." + SEEN,
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "graph_query",
        "description": "Ask this folder's graphify knowledge graph (graphify-out/graph.json: its functions, "
                       "classes, files and concepts, and how they connect). Answers in a bounded list of the "
                       "nodes nearest the question, each with its file and line: cheaper than searching or "
                       "reading files for \"how does X reach Y\" or \"what does Z touch\". Use it before "
                       "Read/Grep on a folder that has a graph; it says so when there is none.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "What to find in the graph: names of symbols, files or concepts, or a question."},
                "budget": {"type": "integer", "minimum": 200, "maximum": 4000, "default": 1500,
                           "description": "The most tokens of graph the answer may hold (default 1500)."},
            },
            "required": ["question"],
        },
    },
]


# Ember is on loopback: never route it through a system or HTTP_PROXY proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ToolError(Exception):
    pass


def ember(method, path, body=None, wait=0):
    """One request to Ember; returns the decoded JSON or raises ToolError."""
    base = os.environ.get("EMBER_URL", "").rstrip("/")
    if not base:
        raise ToolError("EMBER_URL is not set: this server only works inside an agent Ember launched.")
    req = urllib.request.Request(
        base + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Ember-Run-Token": os.environ.get("EMBER_RUN_TOKEN", ""),
                 "Content-Type": "application/json"})
    try:
        with OPENER.open(req, timeout=wait + 15) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            msg = json.loads(raw).get("error")
        except (ValueError, AttributeError):
            msg = None
        raise ToolError("Ember refused (HTTP %d): %s" % (e.code, msg or raw.decode("utf-8", "replace").strip() or e.reason))
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise ToolError("Ember is not reachable at %s: %s" % (base, getattr(e, "reason", e)))
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ToolError("Ember answered something that is not a JSON object.")
    return data


def wait_arg(args, default):
    try:
        n = int(args.get("wait_seconds", default))
    except (TypeError, ValueError):
        raise ToolError("wait_seconds must be an integer from 0 to 300.")
    return max(0, min(300, n))


def list_agents(args):
    env = os.environ.get
    data = ember("GET", "/api/mcp/agents?" + urllib.parse.urlencode({"cwd": env("EMBER_CWD", ""),
                                                                    "task": env("EMBER_TASK", "")}))
    lines = ["%s · %s · %s · %s" % (a.get("agent"), a.get("model") or "(default)", a.get("family") or "?",
                                    a.get("where") or "?") for a in data.get("agents") or []]
    roles = data.get("roles")
    if roles:
        who = lambda x: "%s %s" % (x.get("agent"), x.get("model") or "(default)")
        lines = ["Roles: lead %s · reviewer %s · implementers: %s" % (
            who(roles["lead"]), who(roles["reviewer"]),
            ", ".join(who(x) for x in roles.get("implementers") or []) or "none chosen"),
            "Test command (run_check): %s" % (data.get("check") or "none set"), ""] + lines
    return "\n".join(lines or ["No agents available."])   # once: the model ids are in the lines


def run_check(args):
    env = os.environ.get
    d = ember("POST", "/api/mcp/check", {"task": env("EMBER_TASK", ""), "cwd": env("EMBER_CWD", ""),
                                         "caller": env("EMBER_CALLER", ""), "sig": env("EMBER_CALLER_SIG", "")}, 610)
    return "`%s` → exit %s\n\n%s" % (d.get("command"), d.get("exit"), d.get("output") or "")


def graph_query(args):
    q = args.get("question")
    if not isinstance(q, str) or not q.strip():
        raise ToolError("question is required.")
    budget = args.get("budget", 1500)
    if not isinstance(budget, int) or isinstance(budget, bool) or not 200 <= budget <= 4000:
        raise ToolError("budget must be an integer from 200 to 4000.")
    env = os.environ.get
    d = ember("POST", "/api/mcp/graph_query", {"question": q.strip(), "budget": budget,
                                               "task": env("EMBER_TASK", ""), "cwd": env("EMBER_CWD", "")}, 45)
    return d.get("answer") or ""


def start_run(args):
    agent, prompt, mode = args.get("agent"), args.get("prompt"), args.get("mode") or "read"
    if agent not in AGENTS:
        raise ToolError("agent must be one of: " + ", ".join(AGENTS))
    if not isinstance(prompt, str) or not prompt.strip():
        raise ToolError("prompt is required.")
    if mode not in ("read", "edit"):
        raise ToolError("mode must be read or edit.")
    wait = wait_arg(args, 0)
    env = os.environ.get
    d = ember("POST", "/api/mcp/run", {
        "agent": agent, "model": args.get("model") or "", "prompt": prompt, "mode": mode,
        "task": env("EMBER_TASK", ""), "cwd": env("EMBER_CWD", ""), "caller": env("EMBER_CALLER", ""),
        "wait": wait}, wait)
    out = ["run %s · %s" % (d.get("run"), d.get("status"))]
    if d.get("note"):
        out.append("note: %s" % d["note"])
    if d.get("result") is not None:
        out.append("result:\n%s" % d["result"])
    else:
        out.append('No result yet: call run_result with run="%s".' % d.get("run"))
    return "\n".join(out)


def run_result(args):
    run = args.get("run")
    if not isinstance(run, str) or not run:
        raise ToolError("run is required.")
    wait = wait_arg(args, 30)
    d = ember("GET", "/api/mcp/run?" + urllib.parse.urlencode({"id": run, "wait": wait}), wait=wait)
    out = ["run %s · %s · %s %s (%s)" % (d.get("run", run), d.get("status"), d.get("agent"),
                                          d.get("model") or "(default)", d.get("where") or "?")]
    if d.get("error"):
        out.append("error: %s" % d["error"])
    if d.get("result") is not None:
        out.append("result:\n%s" % d["result"])
    elif not d.get("error"):
        out.append("No result yet: if the run is still going, call run_result again.")
    return "\n".join(out)


HANDLERS = {"list_agents": list_agents, "start_run": start_run, "run_result": run_result, "run_check": run_check,
            "graph_query": graph_query}


def handle(msg):
    """Return the reply for one message, or None for a notification."""
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if "id" not in msg:  # notification (notifications/initialized, cancelled, ...): never answered
        return None
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "ember", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        fn = HANDLERS.get(params.get("name"))
        if fn is None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Unknown tool: %s" % params.get("name")}}
        try:
            result = {"content": [{"type": "text", "text": fn(params.get("arguments") or {})}], "isError": False}
        except ToolError as e:
            result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found: %s" % method}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    # ponytail: one request at a time; a long run_result wait delays a ping. Thread per call if a client minds.
    for line in iter(sys.stdin.buffer.readline, b""):
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
            reply = handle(msg) if isinstance(msg, dict) else \
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        except Exception as e:  # a bug here must not kill the agent's tool channel
            print("ember_mcp: %r" % e, file=sys.stderr)
            reply = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": "Internal error"}}
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply).encode() + b"\n")
            sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
