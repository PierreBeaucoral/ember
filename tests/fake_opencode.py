"""A tiny stand-in for `opencode serve` (1.19.6), stdlib only: exactly the
routes opencode_client.py uses, with the shapes the real server sent.

    fake_opencode.py serve --port 0 --hostname 127.0.0.1

A prompt is echoed back ("echo: <text>") by model ollama/qwen-fake, whose API
is on 127.0.0.1 (so Ember labels it local). A prompt containing "run" first
asks permission for bash `make test` and waits for the answer. One containing
"todos" sends todo.updated (TODOS: an item may be cancelled).
An assistant message is announced (message.updated) as the real one does: created
with zero tokens, then with the figures so far, then its final ones (TOKENS).
Test hooks: POST /fake/drop closes every event stream; with ?hold=1 new ones
are refused until POST /fake/release (events in between are lost, as in a
real drop). FAKE_OPENCODE_VERSION overrides the version it reports.
"""
import base64
import copy
import itertools
import json
import os
import queue
import socketserver
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = os.environ.get("FAKE_OPENCODE_VERSION", "1.19.6")
PASSWORD = os.environ.get("OPENCODE_SERVER_PASSWORD")
ROUTES = ["/global/health", "/global/event", "/session", "/experimental/session", "/session/{sessionID}/message",
          "/session/{sessionID}/prompt_async", "/session/{sessionID}/abort",
          "/permission", "/permission/{requestID}/reply", "/config/providers"]
ids = itertools.count(1)
lock = threading.Lock()
sessions = {}           # id -> {"info": session, "messages": [{info, parts}]}
perms = {}              # id -> [request, threading.Event, reply]
subs = []               # queues of the open event streams
hold = threading.Event()
last_update = 0
NO_TOKENS = {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}   # every message is created with these
TOKENS = {"input": 5314, "output": 2555, "reasoning": 0, "cache": {"read": 132672, "write": 0},
          "total": 140541}               # an assistant message's final info.tokens, as the real one reports them
TODOS = [{"id": "1", "content": "Read the code", "status": "completed", "priority": "medium"},    # todo.updated's list
         {"id": "2", "content": "Edit server.py", "status": "in_progress", "priority": "high"},
         {"id": "3", "content": "Run the tests", "status": "pending", "priority": "medium"},
         {"id": "4", "content": "Refactor the tests", "status": "cancelled", "priority": "low"}]


def nid(prefix):
    return f"{prefix}_{next(ids):04d}"


def updated_ms():
    """Keep the fake's timestamp cursor unambiguous, even for simultaneous sessions."""
    global last_update
    with lock:
        last_update = max(last_update + 1, time.time_ns() // 1_000_000)
        return last_update


def emit(directory, type_, props):
    # a snapshot, as a published event is: the caller may change its object afterwards
    ev = {"directory": directory, "project": "global",
          "payload": {"id": nid("evt"), "type": type_, "properties": copy.deepcopy(props)}}
    with lock:
        for q in subs:
            q.put(ev)


def turn(sid, directory, text, system=None):
    with sessions[sid]["busy"]:             # one turn at a time per session, as OpenCode queues them
        _turn(sid, directory, text, system)


def _turn(sid, directory, text, system=None):
    s = sessions[sid]
    model = s["info"].get("model", {})
    # The existing fixtures report the fake Ollama model for non-z.ai turns.
    if model.get("providerID") != "zai-coding-plan":
        model = {"providerID": "ollama", "id": "qwen-fake"}
    emit(directory, "session.status", {"sessionID": sid, "status": {"type": "busy"}})
    # "system": what the prompt carried, kept on the message for the tests to read back
    user = {"info": {"id": nid("msg"), "sessionID": sid, "role": "user", "time": {"created": 1},
                     "agent": "build", "model": {"providerID": model["providerID"], "modelID": model["id"]}, "system": system},
            "parts": [{"id": nid("prt"), "type": "text", "text": text}]}
    s["messages"].append(user)
    emit(directory, "message.updated", {"sessionID": sid, "info": user["info"]})
    emit(directory, "message.part.updated", {"sessionID": sid, "part": user["parts"][0], "time": 1})
    msg = {"info": {"id": nid("msg"), "sessionID": sid, "role": "assistant", "time": {"created": 2},
                    "providerID": model["providerID"], "modelID": model["id"], "mode": "build", "agent": "build",
                    "cost": 0, "tokens": NO_TOKENS},
           "parts": []}
    s["messages"].append(msg)
    emit(directory, "message.updated", {"sessionID": sid, "info": msg["info"]})
    if text.rstrip().endswith(("wait-limit", "no-credit")):
        reset = datetime.now(timezone(timedelta(hours=8))) + timedelta(hours=1)
        message = ("Insufficient balance or no resource package" if text.rstrip().endswith("no-credit") else
                   f"Usage limit reached for 5 hour. Your limit will reset at {reset:%Y-%m-%d %H:%M:%S}")
        msg["info"]["error"] = {"name": "APIError", "data": {"message": message, "statusCode": 429}}
        emit(directory, "session.error", {"sessionID": sid, "error": msg["info"]["error"]})
        emit(directory, "session.idle", {"sessionID": sid})
        return
    reply = "echo: " + text
    if "run" in text:
        pid = nid("per")
        req = {"id": pid, "sessionID": sid, "permission": "bash", "patterns": ["make test"],
               "metadata": {"command": "make test"}, "always": ["make *"],
               "tool": {"messageID": msg["info"]["id"], "callID": "call_1"}}
        perms[pid] = p = [req, threading.Event(), None]
        emit(directory, "permission.asked", req)
        while not p[1].wait(0.1):
            if s.get("aborted"):
                perms.pop(pid, None)
                return
        perms.pop(pid, None)
        if p[2]:
            emit(directory, "permission.replied", {"sessionID": sid, "requestID": pid, "reply": p[2]})
        ok = p[2] in ("once", "always")
        msg["parts"].append({"id": nid("prt"), "type": "tool", "tool": "bash", "callID": "call_1",
                             "state": {"status": "completed" if ok else "error",
                                       "input": {"command": "make test"}, "title": "make test"}})
        reply = reply if ok else "declined"
    if "todos" in text:
        emit(directory, "todo.updated", {"sessionID": sid, "todos": TODOS})
    reasoning = {"id": nid("prt"), "type": "reasoning", "text": ""}
    emit(directory, "message.part.updated", {"sessionID": sid, "part": reasoning, "time": 3})
    emit(directory, "message.part.delta", {"sessionID": sid, "messageID": msg["info"]["id"],
                                           "partID": reasoning["id"], "field": "text", "delta": "thinking…"})
    part = {"id": nid("prt"), "type": "text", "text": "", "time": {"start": 3}}
    emit(directory, "message.part.updated", {"sessionID": sid, "part": dict(part), "time": 3})
    for n, chunk in enumerate((reply[:6], reply[6:])):
        emit(directory, "message.part.delta", {"sessionID": sid, "messageID": msg["info"]["id"],
                                                "partID": part["id"], "field": "text", "delta": chunk})
        time.sleep(0.05)
        if n == 0:                  # the figures so far: the same message, updated again at the end
            msg["info"]["tokens"] = dict(TOKENS, output=1200)
            emit(directory, "message.updated", {"sessionID": sid, "info": msg["info"]})
    part.update(text=reply, time={"start": 3, "end": 4})
    msg["parts"].append(part)
    msg["info"].update(time={"created": 2, "completed": 4}, finish="stop", tokens=dict(TOKENS))
    emit(directory, "message.part.updated", {"sessionID": sid, "part": part, "time": 4})
    emit(directory, "message.updated", {"sessionID": sid, "info": msg["info"]})
    emit(directory, "session.status", {"sessionID": sid, "status": {"type": "idle"}})
    emit(directory, "session.idle", {"sessionID": sid})


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, obj=None, *, cursor=None):
        data = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if cursor is not None:
            self.send_header("x-next-cursor", str(cursor))
        self.end_headers()
        self.wfile.write(data)

    def route(self, method):
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        want = "Basic " + base64.b64encode(f"opencode:{PASSWORD}".encode()).decode()
        if PASSWORD and self.headers.get("Authorization") != want:
            return self.reply(401, {"error": "unauthorized"})
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        parts = u.path.strip("/").split("/")
        d = q.get("directory")
        if method == "GET" and u.path == "/global/health":
            return self.reply(200, {"healthy": True, "version": VERSION})
        if method == "GET" and u.path == "/doc":
            return self.reply(200, {"openapi": "3.1.0", "paths": {r: {} for r in ROUTES}})
        if method == "GET" and u.path == "/global/event":
            return self.stream()
        if method == "POST" and u.path == "/fake/drop":
            if q.get("hold"):
                hold.set()
            with lock:
                for s in subs:
                    s.put(None)
            return self.reply(200, True)
        if method == "POST" and u.path == "/fake/release":
            hold.clear()
            return self.reply(200, True)
        if method == "GET" and u.path == "/experimental/session":
            cursor = int(q["cursor"]) if "cursor" in q else None
            limit = int(q.get("limit", 100))
            records = [s["info"] for s in list(sessions.values())]
            records = [s for s in records if cursor is None or s["time"]["updated"] < cursor]
            records.sort(key=lambda s: s["time"]["updated"], reverse=True)
            nxt = records[limit - 1]["time"]["updated"] if len(records) > limit else None
            return self.reply(200, records[:limit], cursor=nxt)
        if u.path == "/session":
            if method == "GET":
                return self.reply(200, [s["info"] for s in sessions.values() if s["info"]["directory"] == d])
            sid = nid("ses")
            now = updated_ms()
            sessions[sid] = {"info": {"id": sid, "slug": "fake", "projectID": "global", "directory": d,
                                      "title": body.get("title") or "New session", "version": VERSION,
                                      "time": {"created": now, "updated": now}}, "messages": [],
                            "busy": threading.Lock()}
            emit(d, "session.created", {"sessionID": sid, "info": sessions[sid]["info"]})
            return self.reply(200, sessions[sid]["info"])
        if parts[0] == "session" and len(parts) == 3 and parts[1] in sessions:
            sid, s = parts[1], sessions[parts[1]]
            if s["info"]["directory"] != d:
                return self.reply(404, {"name": "NotFoundError"})
            if method == "GET" and parts[2] == "message":
                return self.reply(200, s["messages"])
            if method == "POST" and parts[2] == "prompt_async":
                s["aborted"] = False
                text = " ".join(p.get("text", "") for p in body.get("parts") or [])
                if body.get("model"):
                    s["info"]["model"] = {"providerID": body["model"]["providerID"], "id": body["model"]["modelID"]}
                s["info"]["time"]["updated"] = updated_ms()
                s["agent"] = body.get("agent")          # "plan" (read-only) or "build", read back by tests
                threading.Thread(target=turn, args=(sid, d, text, body.get("system")), daemon=True).start()
                return self.reply(204)
            if method == "POST" and parts[2] == "abort":
                s["aborted"] = True
                s["messages"][-1]["info"]["error"] = {"name": "MessageAbortedError", "data": {"message": "Aborted"}}
                emit(d, "session.error", {"sessionID": sid, "error": s["messages"][-1]["info"]["error"]})
                emit(d, "session.idle", {"sessionID": sid})
                return self.reply(200, True)
        if method == "GET" and u.path == "/permission":
            return self.reply(200, [p[0] for p in perms.values()
                                    if sessions[p[0]["sessionID"]]["info"]["directory"] == d])
        if method == "POST" and parts[0] == "permission" and len(parts) == 3 and parts[2] == "reply":
            p = perms.get(parts[1])
            if not p or sessions[p[0]["sessionID"]]["info"]["directory"] != d:
                return self.reply(404, {"name": "PermissionNotFoundError"})
            p[2] = body["reply"]
            p[1].set()
            return self.reply(200, True)
        if method == "GET" and u.path == "/config/providers":
            provs = [{"id": "ollama", "name": "Ollama", "options": {"baseURL": "http://127.0.0.1:11434/v1"},
                      "models": {"qwen-fake": {"id": "qwen-fake", "api": {"url": "http://127.0.0.1:11434/v1"}}}},
                     {"id": "opencode", "name": "OpenCode", "options": {},
                      "models": {"big-pickle": {"id": "big-pickle", "api": {"url": "https://opencode.ai/zen/v1"}}}}]
            # like OpenCode: providers from OPENCODE_CONFIG_CONTENT merged over the rest
            extra = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT") or "{}").get("provider") or {}
            for pid, pv in extra.items():
                hit = next((x for x in provs if x["id"] == pid), None)
                if not hit:
                    hit = {"id": pid, "name": pv.get("name", pid), "options": pv.get("options") or {}, "models": {}}
                    provs.append(hit)
                for mid, m in (pv.get("models") or {}).items():
                    hit["models"][mid] = {"id": mid, "name": m.get("name")}
            return self.reply(200, {"default": {"ollama": "qwen-fake"}, "providers": provs})
        return self.reply(404, {"name": "NotFound", "path": u.path})

    def stream(self):
        if hold.is_set():
            return self.reply(503, {"error": "held"})
        q = queue.Queue()
        with lock:
            subs.append(q)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(b'data: {"payload":{"type":"server.connected","properties":{}}}\n\n')
            self.wfile.flush()
            while True:
                ev = q.get()
                if ev is None:
                    break
                self.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
                self.wfile.flush()
        except OSError:
            pass
        finally:
            with lock:
                subs.remove(q)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")


if __name__ == "__main__":
    if sys.argv[1:2] != ["serve"]:
        sys.exit("usage: fake_opencode.py serve --port 0 --hostname 127.0.0.1")
    # no reverse-DNS getfqdn() at bind: it stalls past the 30 s wait on CI Macs (as server.Server)
    srv = type("Srv", (ThreadingHTTPServer,), {"server_bind": socketserver.TCPServer.server_bind})(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    parent = os.getppid()                       # die with whoever started us, however it ended

    def orphaned():
        while os.getppid() == parent:
            time.sleep(0.5)
        os._exit(0)
    threading.Thread(target=orphaned, daemon=True).start()
    print(f"opencode server listening on http://127.0.0.1:{srv.server_address[1]}", flush=True)
    srv.serve_forever()
