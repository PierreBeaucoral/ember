"""OpenCode through its headless HTTP server (`opencode serve`).

One child per Ember server, started on first use and restarted after it
exits, on 127.0.0.1 with a random port and a random password (Basic auth,
user "opencode") so nothing else on the machine can drive it. Routes and
shapes come from the spec the installed server publishes at /doc (OpenCode
1.19.6), not from memory:

    GET  /global/health                    {healthy, version}: the version pin
    GET  /global/event                     SSE, every directory: {directory, payload: {type, properties}}
    GET  /session?directory=               sessions of one folder
    POST /session?directory=               create one there
    GET  /session/{id}/message?directory=  [{info, parts}]
    POST /session/{id}/prompt_async        204: the reply arrives as events
    POST /session/{id}/abort
    GET  /permission?directory=            pending permission requests
    POST /permission/{id}/reply?directory= {reply: once | always | reject}
    GET  /config/providers?directory=      configured providers, each model's api.url

Requests are scoped by folder (`directory`): a permission reply without the
folder it was asked in is a 404, so each pending request keeps its folder.
Ember never answers a permission by itself: requests wait in `pending`, keyed
by OpenCode's own id, until the person decides, and are rejected when Ember
stops. Whether OpenCode asks at all (edits, bash) is OpenCode's config.
If the event stream drops while the server lives, Ember reconnects, marks
the gap so `events_since` says `reset` (the page re-reads the messages), and
re-reads the pending permissions of every folder it has seen.
"""
import atexit
import base64
import collections
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# tested against 1.19.6 only; OpenCode ships patch releases weekly, so the
# whole 1.19 line is accepted and anything else is refused, said plainly
SUPPORTED = ((1, 19), (1, 20))          # [low, high)
ROUTES = ("/global/health", "/global/event", "/session", "/session/{sessionID}/message",
          "/session/{sessionID}/prompt_async", "/session/{sessionID}/abort",
          "/permission", "/permission/{requestID}/reply", "/config/providers")
EVENTS_KEPT = 5000              # ponytail: one ring for all sessions; per-session rings if many run at once
DECISIONS = {"accept": "once", "acceptForSession": "always", "decline": "reject", "cancel": "reject",
             "once": "once", "always": "always", "reject": "reject"}
LOOPBACK = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


class Error(OSError):
    """OpenCode said no, or is not reachable (an OSError: callers already catch those)."""


class Unsupported(Error):
    """The installed OpenCode is outside the versions Ember was tested with."""


def find_opencode():
    over = os.environ.get("OPENCODE_BIN")
    if over and os.path.exists(os.path.expanduser(over)):
        return os.path.expanduser(over)
    hit = shutil.which("opencode")
    if hit:
        return hit
    p = Path("~/.opencode/bin/opencode").expanduser()     # where its install script puts it
    return str(p) if p.exists() else None


def version_ok(v):
    m = re.match(r"(\d+)\.(\d+)", str(v or ""))
    return bool(m) and SUPPORTED[0] <= (int(m[1]), int(m[2])) < SUPPORTED[1]


def is_local(url):
    """Inference on this machine: the provider's API is on a loopback address."""
    return (urllib.parse.urlsplit(url or "").hostname or "") in LOOPBACK


class Server:
    def __init__(self, binary=None, env=None):
        self.binary = binary or find_opencode()
        self.env = env
        self.proc = None
        self.base = None
        self.version = None
        self.lock = threading.Lock()
        self.pending = {}                       # OpenCode permission id -> request
        self.dirs = set()                       # folders seen: re-read their permissions after a gap
        self.kinds = {}                         # part id -> part type (deltas are shown for text only)
        self.providers = {}                     # folder -> {provider/model: api url}
        self.events = collections.deque(maxlen=EVENTS_KEPT)
        self.seq = 0
        self.gap = 0                            # seq of the last reconnect: older readers reset
        self.cond = threading.Condition()
        self.stderr = collections.deque(maxlen=50)
        self.closing = False
        self.auth = None
        self.connected = threading.Event()      # the event stream is open
        self.extra_env = None                   # () -> {name: value} added at each start (Ember's local models)
        self.started_env = {}                   # what the running child got from extra_env
        self.busy = set()                       # sessions working on a turn now

    # ---------------------------------------------------------------- process
    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        with self.lock:
            if self.alive() and self.base:
                return
            if not self.binary:
                raise FileNotFoundError("OpenCode not found. Install it (npm i -g opencode-ai), or set OPENCODE_BIN to its path.")
            password = secrets.token_urlsafe(24)
            self.auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
            cmd = self.binary if isinstance(self.binary, list) else [self.binary]   # list: tests' fake
            self.closing, self.base = False, None
            self.started_env = self.extra_env() if self.extra_env else {}
            self.busy.clear()
            self.proc = proc = subprocess.Popen(
                cmd + ["serve", "--port", "0", "--hostname", "127.0.0.1"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=dict(self.env or os.environ, **self.started_env, OPENCODE_SERVER_PASSWORD=password),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            ready = threading.Event()
            threading.Thread(target=self._drain, args=(proc, ready), daemon=True).start()
            if not ready.wait(30) or not self.base:
                self._stop()
                raise Error("OpenCode did not start: " + " | ".join(list(self.stderr)[-3:]))
            try:
                h = self.call("GET", "/global/health")
                if not version_ok(h.get("version")):
                    raise Unsupported(f"unsupported OpenCode version {h.get('version')}: Ember works with "
                                      f"{SUPPORTED[0][0]}.{SUPPORTED[0][1]}.x (tested 1.19.6)")
                missing = [r for r in ROUTES if r not in (self.call("GET", "/doc").get("paths") or {})]
                if missing:
                    raise Unsupported("unsupported OpenCode version: its API has no " + ", ".join(missing))
            except Error:
                self._stop()
                raise
            self.version = h["version"]
            # ponytail: a clean exit (Quit, Ctrl+C) stops the child; SIGTERM/SIGKILL of
            # Ember orphans it (password-protected, idle). Parent-death watchdog if that bites.
            if not getattr(self, "_atexit", False):     # once, not on every restart
                atexit.register(self.close)
                self._atexit = True
            self.connected.clear()
            threading.Thread(target=self._listen, args=(proc,), daemon=True).start()
            self.connected.wait(10)             # so a first prompt's events are not missed

    def _drain(self, proc, ready):
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            m = not self.base and re.search(r"listening on (http://127\.0\.0\.1:\d+)", line)
            if m:
                self.base = m[1]
                ready.set()
            else:
                self.stderr.append(line)
        ready.set()

    def _stop(self):
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def refresh(self):
        """Restart the child when what extra_env gives has changed (a local model
        was downloaded or removed), but only while no session works or waits:
        a running turn is never cut. The next call starts it again."""
        if (self.alive() and self.extra_env and not self.pending and not self.busy
                and self.extra_env() != self.started_env):
            with self.lock:
                self._stop()
            return True
        return False

    def close(self):
        """Reject what is still waiting for a decision, then stop the child."""
        self.closing = True
        for rid in list(self.pending):
            try:
                self.answer(rid, None)
            except (OSError, KeyError):
                pass
        self._stop()

    # ---------------------------------------------------------------- http
    def call(self, method, path, body=None, directory=None, query=None, timeout=30, *, header=None):
        if not self.base:
            raise Error("OpenCode is not running")
        q = dict(query or {})
        if directory:
            q["directory"] = directory
        url = self.base + path + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, method=method, headers={"Authorization": self.auth,
                                                                  "Content-Type": "application/json"},
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                next_value = r.headers.get(header) if header else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise Error(f"OpenCode {method} {path}: {e.code} {detail}") from None
        except (urllib.error.URLError, OSError) as e:
            raise Error(f"OpenCode {method} {path}: {e}") from None
        result = json.loads(raw) if raw else None
        return (result, next_value) if header else result

    def api(self, method, path, body=None, directory=None, query=None):
        """call(), starting (or restarting) the child first."""
        self.start()                            # at once when it is up; waits while another thread starts it
        return self.call(method, path, body, directory, query)

    # ---------------------------------------------------------------- events
    def _listen(self, proc):
        """Follow /global/event while this child lives; reconnect when it drops."""
        first = True
        while proc.poll() is None and not self.closing:
            try:
                host, port = urllib.parse.urlsplit(self.base)[1].split(":")
                conn = http.client.HTTPConnection(host, int(port), timeout=5)
                conn.request("GET", "/global/event", headers={"Authorization": self.auth,
                                                              "Accept": "text/event-stream"})
                sock = conn.sock                # getresponse() lets go of it on Connection: close
                resp = conn.getresponse()
                if resp.status != 200:
                    raise OSError(f"event stream: {resp.status}")
                sock.settimeout(None)      # a quiet stream is not a dropped one
                self.connected.set()
                if not first:
                    self._reconcile()
                first = False
                data = []
                for raw in resp:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip())
                    elif not line and data:
                        try:
                            self._handle(json.loads("\n".join(data)))
                        except (ValueError, KeyError, TypeError, AttributeError):
                            pass
                        data = []
                conn.close()
            except OSError:
                pass
            if first and proc.poll() is None:
                first = False                   # never connected: what follows is still a gap
            time.sleep(0.3)
        # the child exited: what it asked can no longer be answered
        for rid in list(self.pending):
            req = self.pending.pop(rid, None)
            if req:
                self._event("ember/approval/resolved", {"requestId": rid, "reason": "disconnected",
                                                        "sessionID": req["sessionID"]})
        self._event("ember/disconnected", {"code": proc.poll()})

    def _reconcile(self):
        """After a gap: readers from before it reload, and permissions are re-read."""
        self.gap = self._event("ember/reconnected", {})
        for d in list(self.dirs):
            try:
                now = {p["id"]: p for p in self.call("GET", "/permission", directory=d) or []}
            except Error:
                continue
            for rid, req in list(self.pending.items()):
                if req["directory"] == d and rid not in now:
                    self.pending.pop(rid, None)
                    self._event("ember/approval/resolved", {"requestId": rid, "reason": "gone",
                                                            "sessionID": req["sessionID"]})
            for p in now.values():
                if p["id"] not in self.pending:
                    self._asked(p, d)

    def _handle(self, ev):
        payload, d = ev.get("payload") or {}, ev.get("directory")
        t, props = payload.get("type"), payload.get("properties") or {}
        if not isinstance(props, dict) or not props.get("sessionID"):
            return                              # sync, plugin.added, catalog…: not about a session
        if d and d.startswith("/"):
            self.dirs.add(d)
        if t == "permission.asked":
            return self._asked(props, d)
        if t == "permission.replied":
            req = self.pending.pop(props.get("requestID"), None)
            if req:
                self._event("ember/approval/resolved", {"requestId": props["requestID"],
                                                        "decision": props.get("reply"),
                                                        "sessionID": props["sessionID"]})
            return
        if t == "message.part.updated":
            part = props.get("part") or {}
            if len(self.kinds) > 20000:
                self.kinds.clear()
            self.kinds[part.get("id")] = part.get("type")
        elif t == "message.part.delta" and self.kinds.get(props.get("partID")) != "text":
            return                              # reasoning, tool input: not the reply
        elif t == "session.status":
            if ((props.get("status") or {}).get("type") or "idle") == "idle":
                self.busy.discard(props["sessionID"])
            else:
                self.busy.add(props["sessionID"])
        elif t == "session.idle":               # an idle session asks nothing (e.g. stopped mid-ask)
            self.busy.discard(props["sessionID"])
            for rid, req in list(self.pending.items()):
                if req["sessionID"] == props["sessionID"] and self.pending.pop(rid, None):
                    self._event("ember/approval/resolved", {"requestId": rid, "reason": "idle",
                                                            "sessionID": req["sessionID"]})
        self._event(t, dict(props, directory=d))

    def _asked(self, p, directory):
        kind = {"edit": "files", "bash": "command"}.get(p.get("permission"), p.get("permission"))
        meta = p.get("metadata") or {}
        req = {"id": p["id"], "kind": kind, "permission": p.get("permission"),
               "sessionID": p["sessionID"], "directory": directory,
               "params": {"command": meta.get("command") or "\n".join(p.get("patterns") or []),
                          "patterns": p.get("patterns") or [], "always": p.get("always") or []}}
        self.pending[p["id"]] = req
        self._event("ember/approval", req)

    def _event(self, method, params):
        with self.cond:
            self.seq += 1
            self.events.append({"seq": self.seq, "method": method, "params": params, "t": time.time()})
            self.cond.notify_all()
            return self.seq

    def events_since(self, since, session=None, wait=0):
        """Events after `since` (for one session, or all), waiting up to `wait` s
        for one. `reset` is true when `since` fell out of the ring or predates a
        reconnect (events were missed): the reader re-reads the session."""
        with self.cond:
            if wait and self.seq <= since:
                self.cond.wait(wait)
            first = self.events[0]["seq"] if self.events else self.seq + 1
            out = [e for e in self.events if e["seq"] > since
                   and (session is None or e["params"].get("sessionID") in (None, session))]
            return {"seq": self.seq, "events": out,
                    "reset": (since + 1 < first and since < self.seq) or since < self.gap}

    # ---------------------------------------------------------------- permissions
    def answer(self, rid, decision):
        """Answer one permission by OpenCode's id. decision None = reject."""
        req = self.pending[rid]
        reply = DECISIONS.get(decision or "reject")
        if not reply:
            raise ValueError("unknown decision")
        self.call("POST", f"/permission/{rid}/reply", {"reply": reply}, directory=req["directory"])
        if self.pending.pop(rid, None):         # permission.replied may have beaten us here
            self._event("ember/approval/resolved", {"requestId": rid, "decision": decision,
                                                    "sessionID": req["sessionID"]})

    # ---------------------------------------------------------------- the calls Ember makes
    def sessions(self, directory, limit=50):
        self.dirs.add(directory)
        return self.api("GET", "/session", directory=directory, query={"roots": "true", "limit": limit})

    def history(self, cursor=None, limit=100):
        self.start()
        query = {"roots": "true", "archived": "true", "limit": limit}
        if cursor is not None:
            query["cursor"] = int(cursor)
        return self.call("GET", "/experimental/session", query=query, header="x-next-cursor")

    def messages(self, session_id, directory):
        self.dirs.add(directory)
        return self.api("GET", f"/session/{urllib.parse.quote(session_id, safe='')}/message", directory=directory)

    def create(self, directory, title=None):
        self.dirs.add(directory)
        return self.api("POST", "/session", {"title": title} if title else {}, directory=directory)

    def prompt(self, session_id, directory, text, model=None, system=None, agent=None):
        """Send a message; 204, the reply comes as events. model: "provider/model";
        system: extra system text for this turn (Ember's note); agent: OpenCode's
        agent, e.g. "plan" (read-only) or "build" (None: its default)."""
        body = {"parts": [{"type": "text", "text": text}]}
        if system:
            body["system"] = system
        if agent:
            body["agent"] = agent
        if model:
            pv, _, mid = model.partition("/")
            body["model"] = {"providerID": pv, "modelID": mid}
        self.dirs.add(directory)
        self.api("POST", f"/session/{urllib.parse.quote(session_id, safe='')}/prompt_async", body, directory=directory)

    def start_session(self, directory, text, model=None, system=None):
        s = self.create(directory, title=(text.split("\n")[0][:80] or None))
        self.prompt(s["id"], directory, text, model, system)
        return s

    def models(self, directory):
        """Every model this folder's config offers: [{id: "provider/model", label,
        provider, where: "local" | "hosted"}], local ones first; and the default."""
        d = self.api("GET", "/config/providers", directory=directory) or {}
        out = []
        for p in d.get("providers") or []:
            for mid, m in (p.get("models") or {}).items():
                url = (m.get("api") or {}).get("url") or (p.get("options") or {}).get("baseURL")
                out.append({"id": f"{p['id']}/{mid}", "label": m.get("name") or mid,
                            "provider": p.get("name") or p["id"],
                            "where": "local" if is_local(url) else "hosted"})
        out.sort(key=lambda m: (m["where"] != "local", m["provider"].lower(), m["label"].lower()))
        default = d.get("default") or {}
        return {"models": out, "default": [f"{k}/{v}" for k, v in default.items()]}

    def abort(self, session_id, directory):
        return self.api("POST", f"/session/{urllib.parse.quote(session_id, safe='')}/abort", directory=directory)

    def where(self, directory, provider_id, model_id):
        """"local" | "hosted" | None: where a model of this folder's config runs."""
        key = f"{provider_id}/{model_id}"
        if key not in self.providers.get(directory, {}):
            urls = {}
            for p in (self.api("GET", "/config/providers", directory=directory) or {}).get("providers") or []:
                for mid, m in (p.get("models") or {}).items():
                    urls[f"{p['id']}/{mid}"] = ((m.get("api") or {}).get("url")
                                                or (p.get("options") or {}).get("baseURL"))
            self.providers[directory] = urls
        url = self.providers[directory].get(key)
        return None if url is None else "local" if is_local(url) else "hosted"


# ---------------------------------------------------------------- local models
def _get_json(url, timeout=1.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def find_lms():
    if os.environ.get("LMS_BIN"):           # like OPENCODE_BIN: another lms, or tests' fake
        return os.environ["LMS_BIN"]
    hit = shutil.which("lms")
    p = Path("~/.lmstudio/bin/lms").expanduser()
    return hit or (str(p) if p.exists() else None)


def local_models():
    """Models already on this machine, from what each runtime reports (never a
    download): [{runtime: "ollama" | "lmstudio", id, size_bytes, loaded}].
    Ollama through its API (127.0.0.1:11434, when it runs); LM Studio through
    its `lms` CLI, which answers whether or not its server is started."""
    out = []
    tags = _get_json("http://127.0.0.1:11434/api/tags")      # ponytail: default port; OLLAMA_HOST not read
    if tags:
        loaded = {m.get("name") for m in (_get_json("http://127.0.0.1:11434/api/ps") or {}).get("models") or []}
        out += [{"runtime": "ollama", "id": m["name"], "size_bytes": m.get("size"),
                 "loaded": m["name"] in loaded} for m in tags.get("models") or []]
    lms = find_lms()
    if lms:
        def lms_json(*args):
            try:
                r = subprocess.run([lms, *args, "--json"], capture_output=True, timeout=10,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                return json.loads(r.stdout or b"[]")
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return []
        loaded = {m.get("modelKey") or m.get("identifier") for m in lms_json("ps")}
        out += [{"runtime": "lmstudio", "id": m["modelKey"], "size_bytes": m.get("sizeBytes"),
                 "loaded": m["modelKey"] in loaded}
                for m in lms_json("ls") if m.get("type") == "llm" and m.get("modelKey")]
    return out


if __name__ == "__main__":                  # python opencode_client.py: is OpenCode reachable?
    s = Server()
    print("opencode:", s.binary)
    print("local models:", json.dumps(local_models()))
    if s.binary:
        s.start()
        print("version:", s.version, "at", s.base)
        print("sessions here:", len(s.sessions(os.getcwd()) or []))
        s.close()
    sys.exit(0 if s.binary else 1)
