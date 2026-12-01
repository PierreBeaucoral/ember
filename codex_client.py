"""Codex through its local App Server (`codex app-server`, JSON-RPC over stdio).

One child process per Ember server, started on first use and restarted after
it exits. Method names and shapes come from the protocol schema the binary
generates (`codex app-server generate-json-schema`), v2 — not from memory:

    client -> server   initialize, thread/list, thread/read, thread/start,
                       thread/resume, turn/start, turn/interrupt
    server -> client   notifications (item/*, turn/*, thread/*) and requests
                       (item/commandExecution/requestApproval,
                        item/fileChange/requestApproval, …)

Ember never answers an approval by itself: requests wait in `pending` until
the person decides, keyed by the provider's own request id, and are declined
when Ember stops. Credentials stay with Codex (~/.codex); Ember never reads them.
"""
import collections
import itertools
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

CLIENT_INFO = {"name": "ember", "title": "Ember", "version": "1"}
# where the ChatGPT / Codex desktop apps keep the CLI; PATH and CODEX_BIN win
BUNDLED = ("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
           "/Applications/Codex.app/Contents/Resources/codex",
           "~/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
EVENTS_KEPT = 5000              # ponytail: one ring for all threads; per-thread rings if many run at once
# server requests Ember can show and answer; anything else is declined as unsupported
APPROVALS = {"item/commandExecution/requestApproval": "command",
             "item/fileChange/requestApproval": "files",
             "execCommandApproval": "command", "applyPatchApproval": "files"}
DECLINE = {"item/commandExecution/requestApproval": {"decision": "decline"},
           "item/fileChange/requestApproval": {"decision": "decline"},
           "execCommandApproval": {"decision": "denied"},
           "applyPatchApproval": {"decision": "denied"}}


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Unavailable(RpcError):
    """This Codex build does not have the method (it is an alpha protocol)."""


def find_codex():
    over = os.environ.get("CODEX_BIN")
    if over and os.path.exists(os.path.expanduser(over)):
        return os.path.expanduser(over)
    hit = shutil.which("codex")
    if hit:
        return hit
    for c in BUNDLED:
        p = Path(c).expanduser()
        if p.exists():
            return str(p)
    return None


class AppServer:
    def __init__(self, binary=None, env=None):
        self.binary = binary or find_codex()
        self.env = env
        self.proc = None
        self.lock = threading.Lock()            # spawn and stdin writes
        self.ids = itertools.count(1)
        self.waiting = {}                       # our request id -> [Event, reply]
        self.pending = {}                       # provider request id -> approval
        self.events = collections.deque(maxlen=EVENTS_KEPT)
        self.seq = 0
        self.cond = threading.Condition()
        self.info = None                        # initialize's result
        self.ready = threading.Event()          # set once initialize has answered
        self.stderr = collections.deque(maxlen=50)
        self.instructions = None                # () -> (developer instructions, config): Ember's, for every thread

    # ---------------------------------------------------------------- process
    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        with self.lock:
            if self.alive():
                return
            self.ready.clear()
            if not self.binary:
                raise FileNotFoundError("Codex not found. Install it, or set CODEX_BIN to its path.")
            cmd = self.binary if isinstance(self.binary, list) else [self.binary]   # list: tests' fake
            self.proc = subprocess.Popen(
                cmd + ["app-server", "--listen", "stdio://"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=self.env,     # buffered: unbuffered pipes read a line one byte per syscall (slow on Windows)
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            proc = self.proc
            threading.Thread(target=self._read, args=(proc,), daemon=True).start()
            threading.Thread(target=self._drain, args=(proc,), daemon=True).start()
        try:
            self.info = self.request("initialize", {"clientInfo": CLIENT_INFO})
            self.notify("initialized")
        except BaseException:
            # a child that never initialized would wedge every later call: stop it, the next call restarts
            with self.lock:
                if self.proc is not None and self.proc.poll() is None:
                    self.proc.kill()
            raise
        self.ready.set()

    def close(self):
        """Decline what is still waiting for a decision, then stop the child."""
        for rid in list(self.pending):
            try:
                self.answer(rid, None)
            except (OSError, KeyError):
                pass
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def _drain(self, proc):
        for line in proc.stderr:
            self.stderr.append(line.decode("utf-8", "replace").rstrip())

    def _read(self, proc):
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "method" in msg and "id" in msg:           # a request from Codex
                self._server_request(msg)
            elif "method" in msg:                         # a notification
                self._event(msg["method"], msg.get("params") or {})
            elif "id" in msg:                             # a reply to us
                w = self.waiting.get(msg["id"])
                if w:
                    w[1] = msg
                    w[0].set()
        # EOF: the child exited. Fail every call still waiting, forget its approvals.
        for w in list(self.waiting.values()):
            w[1] = {"error": {"code": -32000, "message": "Codex stopped"}}
            w[0].set()
        for rid in list(self.pending):
            self.pending.pop(rid, None)
            self._event("ember/approval/resolved", {"requestId": rid, "reason": "disconnected"})
        self._event("ember/disconnected", {"code": proc.poll()})

    def _send(self, msg):
        data = (json.dumps(msg) + "\n").encode("utf-8")
        with self.lock:
            if not self.alive():
                raise OSError("Codex is not running")
            self.proc.stdin.write(data)
            self.proc.stdin.flush()

    # ---------------------------------------------------------------- rpc
    def request(self, method, params=None, timeout=60):
        if method != "initialize":
            if not self.alive():
                self.start()
            # a call racing a (re)start waits for initialize: Codex refuses anything before it
            if not self.ready.wait(timeout):
                raise TimeoutError("Codex did not finish starting")
        rid = next(self.ids)
        w = self.waiting[rid] = [threading.Event(), None]
        try:
            self._send({"id": rid, "method": method, "params": params or {}})
            if not w[0].wait(timeout):
                raise TimeoutError(f"Codex did not answer {method} in {timeout} s")
        finally:
            self.waiting.pop(rid, None)
        if "error" in w[1]:
            e = w[1]["error"] or {}
            cls = Unavailable if e.get("code") == -32601 else RpcError
            raise cls(e.get("code"), e.get("message") or "Codex error")
        return w[1].get("result")

    def notify(self, method, params=None):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    # ---------------------------------------------------------------- events
    def _event(self, method, params):
        with self.cond:
            self.seq += 1
            self.events.append({"seq": self.seq, "method": method, "params": params,
                                "t": time.time()})
            self.cond.notify_all()

    def events_since(self, since, thread=None, wait=0):
        """Events after `since` (for one thread, or all), waiting up to `wait` s
        for one. `reset` is true when `since` fell out of the ring: reload."""
        with self.cond:
            if wait and self.seq <= since:
                self.cond.wait(wait)
            first = self.events[0]["seq"] if self.events else self.seq + 1
            out = [e for e in self.events if e["seq"] > since
                   and (thread is None or e["params"].get("threadId") in (None, thread))]
            return {"seq": self.seq, "reset": since + 1 < first and since < self.seq,
                    "events": out}

    # ---------------------------------------------------------------- approvals
    def _server_request(self, msg):
        method, rid, params = msg["method"], msg["id"], msg.get("params") or {}
        if method not in APPROVALS:
            # e.g. item/tool/requestUserInput: not shown yet, so say so instead of hanging the turn
            self._send({"id": rid, "error": {"code": -32601,
                                             "message": f"Ember does not support {method} yet"}})
            self._event("ember/unsupported", {"method": method, "threadId": params.get("threadId")})
            return
        self.pending[rid] = {"id": rid, "method": method, "kind": APPROVALS[method],
                             "params": params, "threadId": params.get("threadId")}
        self._event("ember/approval", self.pending[rid])

    def answer(self, rid, decision):
        """Answer one approval by Codex's request id. decision None = decline."""
        req = self.pending[rid]
        if decision is not None and decision not in ("accept", "acceptForSession", "decline", "cancel"):
            raise ValueError("unknown decision")           # the request stays: it can still be answered
        self.pending.pop(rid)
        if decision is None:
            result = DECLINE[req["method"]]
        elif req["method"] in ("execCommandApproval", "applyPatchApproval"):
            result = {"decision": {"accept": "approved", "acceptForSession": "approved_for_session",
                                   "decline": "denied", "cancel": "abort"}[decision]}
        else:
            result = {"decision": decision}
        self._send({"id": rid, "result": result})
        self._event("ember/approval/resolved", {"requestId": rid, "decision": decision,
                                                "threadId": req["threadId"]})

    # ---------------------------------------------------------------- the calls Ember makes
    def threads(self, cwd=None, limit=50, cursor=None, *, history=False, archived=False):
        p = {"limit": limit, "cursor": cursor}
        if cwd:
            p["cwd"] = cwd
        if history:
            p.update(sortKey="updated_at", archived=archived, modelProviders=[],
                     sourceKinds=["cli", "vscode", "appServer", "exec", "unknown"])
        return self.request("thread/list", p)

    def read(self, thread_id, turns=True):
        return self.request("thread/read", {"threadId": thread_id, "includeTurns": turns})

    def start_thread(self, cwd, text, model=None, developer=None, provider=None, config=None, sandbox=None):
        """A new thread in cwd with `text` as its first turn. developer: extra
        developer instructions (Ember's); provider: a model provider such as
        "ollama" or "lmstudio" (None: Codex's default); config: per-thread
        config overrides; sandbox: "read-only" | "workspace-write" (None: the
        person's setting)."""
        t = self.request("thread/start", {"cwd": cwd, "model": model, "modelProvider": provider,
                                          "developerInstructions": developer or None,
                                          "config": config or None, "sandbox": sandbox})["thread"]
        turn = self.send(t["id"], text)
        return {"thread": t, "turn": turn}

    def resume(self, thread_id, sandbox=None):
        # a thread loaded again (Codex or Ember restarted) keeps Ember's instructions; sandbox: the mode
        # the next turn needs when it differs from the thread's ("read-only" | "workspace-write")
        developer, config = self.instructions() if self.instructions else (None, None)
        return self.request("thread/resume", {"threadId": thread_id, "excludeTurns": True,
                                              "developerInstructions": developer, "config": config,
                                              "sandbox": sandbox})

    def models(self):
        """The hosted models this account can use: [{id, label, default}]."""
        data = (self.request("model/list", {"limit": 100}) or {}).get("data") or []
        return [{"id": m.get("model") or m["id"], "label": m.get("displayName") or m["id"],
                 "default": bool(m.get("isDefault"))} for m in data if not m.get("hidden")]

    def config(self, cwd=None):
        """The person's effective config (config.toml and profiles), as Codex reads it."""
        return (self.request("config/read", {"cwd": cwd}, timeout=10) or {}).get("config") or {}

    def send(self, thread_id, text, sandbox=None):
        """One turn in a thread. sandbox: the mode this turn needs ("read-only" | "workspace-write") when
        it differs from the thread's (a read-only follow-up to an editing run, or the reverse): Codex then
        overrides the policy for this turn and the following ones (TurnStartParams.sandboxPolicy)."""
        params = {"threadId": thread_id, "input": [{"type": "text", "text": text}]}
        if sandbox:
            params["sandboxPolicy"] = {"type": {"read-only": "readOnly", "workspace-write": "workspaceWrite"}[sandbox]}
        try:
            return self.request("turn/start", params)["turn"]
        except RpcError as e:
            if isinstance(e, Unavailable):
                raise
            # not loaded in this app-server (Ember or Codex restarted): resume, then retry once
            self.resume(thread_id, sandbox)
            return self.request("turn/start", params)["turn"]

    def steer(self, thread_id, turn_id, text):
        """Add a message to the turn Codex is working on ("send now"). RpcError when that turn is over."""
        return self.request("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id,
                                           "input": [{"type": "text", "text": text}]})

    def interrupt(self, thread_id, turn_id):
        return self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})


if __name__ == "__main__":                  # python codex_client.py: is Codex reachable?
    s = AppServer()
    print("codex:", s.binary)
    if s.binary:
        s.start()
        print("initialize:", json.dumps(s.info)[:300])
        print("threads:", len((s.threads(limit=5) or {}).get("data", [])))
        s.close()
    sys.exit(0 if s.binary else 1)
