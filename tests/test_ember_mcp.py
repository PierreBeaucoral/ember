"""Contract tests for ember_mcp.py, driven over stdio against a fake Ember HTTP API.

Run:  python3 -m pytest -q tests/test_ember_mcp.py
"""
import json
import os
import queue
import socketserver
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

HERE = Path(__file__).resolve().parent
SERVER = HERE.parent / "ember_mcp.py"
TOKEN = "tok-123"
AGENTS = {"agents": [
    {"agent": "opencode", "model": "lmstudio/google/gemma-4-12b", "label": "Gemma", "where": "local"},
    {"agent": "claude", "model": "", "label": "Claude", "where": "hosted"},
]}


class FakeEmber:
    """Ember's /api/mcp routes; records every request. `fail` = (status, message) for the next run POST."""

    def __init__(self):
        self.requests, self.fail = [], None
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def handle_one(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                fake.requests.append({"method": method, "path": u.path, "query": q, "body": body,
                                      "token": self.headers.get("X-Ember-Run-Token")})
                if self.headers.get("X-Ember-Run-Token") != TOKEN:
                    return self.reply(403, {"error": "bad run token"})
                if method == "GET" and u.path == "/api/mcp/agents":
                    return self.reply(200, AGENTS)
                if method == "POST" and u.path == "/api/mcp/run":
                    if fake.fail:
                        code, msg = fake.fail
                        fake.fail = None
                        return self.reply(code, {"error": msg})
                    done = body["wait"] > 0
                    return self.reply(200, {"run": "r1", "status": "done" if done else "running",
                                            "result": "42" if done else None, "note": "seen in Ember"})
                if method == "GET" and u.path == "/api/mcp/run":
                    if q["id"] == "empty":
                        return self.reply(200, {"run": "empty", "status": "stopped", "result": None, "error": None})
                    if q["id"] == "junk":
                        return self.reply(200, ["not", "an", "object"])
                    return self.reply(200, {"run": q["id"], "status": "done", "result": "all good",
                                            "agent": "opencode", "model": "gemma", "where": "local", "error": None})
                if method == "POST" and u.path == "/api/mcp/graph_query":
                    if body["question"] == "nowhere":
                        return self.reply(400, {"error": "this folder has no graphify graph (graphify-out/graph.json)"})
                    return self.reply(200, {"answer": "NODE steer_run() [src=server.py loc=L3708]"})
                self.reply(404, {"error": "no route"})

            def do_GET(self):
                self.handle_one("GET")

            def do_POST(self):
                self.handle_one("POST")

        self.httpd = type("Srv", (ThreadingHTTPServer,), {"server_bind": socketserver.TCPServer.server_bind})(  # no reverse DNS
            ("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Client:
    def __init__(self, env):
        self.p = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=dict(os.environ, **env))
        self.q, self.n = queue.Queue(), 0
        threading.Thread(target=lambda: [self.q.put(l) for l in iter(self.p.stdout.readline, b"")], daemon=True).start()

    def send(self, obj):
        self.p.stdin.write(json.dumps(obj).encode() + b"\n")
        self.p.stdin.flush()

    def request(self, method, params=None):
        self.n += 1
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}})
        reply = json.loads(self.q.get(timeout=10))
        assert reply["id"] == self.n and reply["jsonrpc"] == "2.0"
        return reply

    def call(self, name, args=None):
        r = self.request("tools/call", {"name": name, "arguments": args or {}})["result"]
        assert r["content"][0]["type"] == "text"
        return r["content"][0]["text"], r["isError"]


@pytest.fixture
def ember():
    f = FakeEmber()
    yield f
    f.close()


@pytest.fixture
def client(ember):
    c = Client({"EMBER_URL": ember.url, "EMBER_RUN_TOKEN": TOKEN, "EMBER_TASK": "t7",
                "EMBER_CWD": "/work/here", "EMBER_CALLER": "claude"})
    yield c
    if c.p.poll() is None:
        c.p.kill()
    c.p.wait()


def test_initialize_negotiates_version_and_ignores_initialized(client):
    r = client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "0"}})["result"]
    assert r == {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                 "serverInfo": {"name": "ember", "version": "1"}}
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})  # no reply expected
    assert client.request("ping")["result"] == {}  # next line on stdout is the ping reply
    assert client.request("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"


def test_tools_list_has_five_tools_with_schemas(client):
    tools = {t["name"]: t for t in client.request("tools/list")["result"]["tools"]}
    assert set(tools) == {"list_agents", "start_run", "run_result", "run_check", "graph_query"}
    s = tools["start_run"]["inputSchema"]
    assert s["required"] == ["agent", "prompt"]
    assert s["properties"]["agent"]["enum"] == ["claude", "codex", "opencode"]
    assert s["properties"]["mode"]["enum"] == ["read", "edit"] and s["properties"]["mode"]["default"] == "read"
    assert s["properties"]["wait_seconds"]["maximum"] == 300
    assert tools["run_result"]["inputSchema"]["properties"]["wait_seconds"]["default"] == 30
    g = tools["graph_query"]["inputSchema"]
    assert g["required"] == ["question"] and g["properties"]["budget"]["default"] == 1500
    assert g["properties"]["budget"]["minimum"] == 200 and g["properties"]["budget"]["maximum"] == 4000
    assert all(t["inputSchema"]["type"] == "object" and t["description"] for t in tools.values())


def test_graph_query_asks_the_folders_graph_through_ember(client, ember):
    text, err = client.call("graph_query", {"question": " who calls steer_run ", "budget": 900})
    assert not err and text == "NODE steer_run() [src=server.py loc=L3708]"
    assert ember.requests[-1]["body"] == {"question": "who calls steer_run", "budget": 900, "task": "t7", "cwd": "/work/here"}
    client.call("graph_query", {"question": "q"})
    assert ember.requests[-1]["body"]["budget"] == 1500
    text, err = client.call("graph_query", {"question": "nowhere"})      # no graph there: said so, not an error
    assert err and "no graphify graph" in text
    for args in ({"question": "  "}, {"question": 5}, {"budget": 100}, {"budget": "many"}, {"budget": True}):
        text, err = client.call("graph_query", dict({"question": "q"}, **args))
        assert err and ("required" in text or "budget" in text), args
    assert len(ember.requests) == 3                                          # none of those reached Ember


def test_list_agents(client, ember):
    text, err = client.call("list_agents")
    assert not err
    assert "opencode · lmstudio/google/gemma-4-12b · ? · local" in text   # the fake Ember gives no family
    assert "claude · (default) · ? · hosted" in text and '"agents"' not in text   # once, not again as JSON
    assert ember.requests[-1]["token"] == TOKEN


def test_start_run_sends_context_and_defaults(client, ember):
    text, err = client.call("start_run", {"agent": "opencode", "prompt": "count files"})
    assert not err and "run r1 · running" in text and "run_result" in text
    assert ember.requests[-1]["body"] == {"agent": "opencode", "model": "", "prompt": "count files", "mode": "read",
                                          "task": "t7", "cwd": "/work/here", "caller": "claude", "wait": 0}
    text, err = client.call("start_run", {"agent": "codex", "prompt": "x", "model": "m", "mode": "edit",
                                          "wait_seconds": 999})
    assert not err and "result:\n42" in text and "note: seen in Ember" in text
    b = ember.requests[-1]["body"]
    assert (b["model"], b["mode"], b["wait"]) == ("m", "edit", 300)


def test_start_run_rejects_bad_args_without_calling_ember(client, ember):
    for args in ({"agent": "gpt", "prompt": "x"}, {"agent": "claude"}, {"agent": "claude", "prompt": "x", "mode": "rm"}):
        text, err = client.call("start_run", args)
        assert err, args
    assert ember.requests == []


def test_run_result_waits(client, ember):
    text, err = client.call("run_result", {"run": "r1", "wait_seconds": 5})
    assert not err and "run r1 · done · opencode gemma (local)" in text and "all good" in text
    assert ember.requests[-1]["query"] == {"id": "r1", "wait": "5"}
    client.call("run_result", {"run": "r1"})
    assert ember.requests[-1]["query"]["wait"] == "30"
    text, err = client.call("run_result", {"run": "empty"})
    assert not err and "stopped" in text and "if the run is still going" in text
    text, err = client.call("run_result", {"run": "junk"})
    assert err and "not a JSON object" in text


@pytest.mark.parametrize("code,msg", [(429, "at most 3 runs at once"),
                                      (409, "agents launched by an agent cannot launch more")])
def test_http_error_is_tool_error(client, ember, code, msg):
    ember.fail = (code, msg)
    text, err = client.call("start_run", {"agent": "claude", "prompt": "x"})
    assert err and msg in text and str(code) in text


def test_wrong_token_is_tool_error(ember):
    c = Client({"EMBER_URL": ember.url, "EMBER_RUN_TOKEN": "nope"})
    try:
        text, err = c.call("list_agents")
        assert err and "bad run token" in text
    finally:
        c.p.kill()
        c.p.wait()


def test_unreachable_ember_is_tool_error():
    c = Client({"EMBER_URL": "http://127.0.0.1:9", "EMBER_RUN_TOKEN": TOKEN})
    try:
        text, err = c.call("list_agents")
        assert err and "not reachable" in text
    finally:
        c.p.kill()
        c.p.wait()


def test_unknown_method_and_tool(client):
    assert client.request("resources/list")["error"]["code"] == -32601
    assert client.request("tools/call", {"name": "nope"})["error"]["code"] == -32602


def test_eof_exits_zero_with_clean_stdout(client):
    client.request("ping")
    client.p.stdin.close()
    assert client.p.wait(timeout=10) == 0
    assert client.q.empty()
    assert client.p.stderr.read() == b""
