"""A stand-in for `codex app-server` (stdio JSON-RPC, one JSON object per line).

Just enough of the v2 protocol for Ember's contract tests: threads live in
memory; turn/start echoes the text back as an agent message, and when the text
contains "run" it first asks for a command approval (id: a number, as the real one) and waits for the answer.
Text with "steer-me" waits up to 10 s for a turn/steer and answers it in the same turn.
turn/start with sandboxPolicy (a turn in the other mode) records it as the thread's sandbox, unless
--no-sandbox-policy refuses it (a Codex without the field).
A line "@write <path>: <text>" writes <text> (\\n = newline) to <path> under
the thread's cwd first, as a fileChange item: real edits for workflow tests.
Text with "todos" sends turn/plan/updated (PLAN) and a reasoning item (item/started, then
item/completed with REASONING as its summary: counted by Ember, never shown).
During a turn it sends thread/tokenUsage/updated (the turn's one request; inputTokens includes
cachedInputTokens) and account/rateLimits/updated (RATE_LIMITS, no threadId: every listener hears it).
FAKE_CODEX_STORE=<file> keeps the threads there like Codex's rollouts: a process that
starts again (Ember restarted) finds them unloaded, and thread/resume loads one.
"""
import itertools
import os
import re
import json
import sys
import threading
import time
import uuid

threads, out_lock = {}, threading.Lock()
STORE = os.environ.get("FAKE_CODEX_STORE")      # the on-disk store, when the test wants one
store_lock = threading.Lock()
state = {"initialized": False}                  # like the real one: nothing before initialize
SLOW_INIT = "--slow-init" in sys.argv           # answer initialize late: calls racing it must wait
FAIL_ONCE = sys.argv[sys.argv.index("--fail-init-once") + 1] if "--fail-init-once" in sys.argv else None
waiting = {}                                    # our approval request id -> Event + answer
APPROVAL_IDS = itertools.count()                 # like the real one: a server request's id is a number (0, 1, …)
active = {}                                     # thread id -> (its running turn id, messages steered into it)
LAST = {"inputTokens": 77463, "cachedInputTokens": 72960, "outputTokens": 512, "reasoningOutputTokens": 192,
        "totalTokens": 77975}                   # one request, as Codex reports it (totalTokens = input + output)
TOKEN_USAGE = {"last": LAST, "total": dict(LAST), "modelContextWindow": 258400}    # the turn made one request
RATE_LIMITS = {"planType": "plus", "rateLimitReachedType": None, "credits": None,
               "primary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": 4102444800},
               "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": 4102444800}}
PLAN = [{"step": "Read the code", "status": "completed"},        # turn/plan/updated's plan, as Codex words the statuses
        {"step": "Edit server.py", "status": "inProgress"}, {"step": "Run the tests", "status": "pending"}]
REASONING = "The plan looks clear. " * 16                            # a reasoning item's summary (352 characters: ≈ 88 tokens)


def send(msg):
    with out_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def note(method, **params):
    send({"method": method, "params": params})


def thread_obj(t, turns=False):
    # "ember": what thread/start and the last thread/resume were given, for the tests to read back
    return {"id": t["id"], "cwd": t["cwd"], "preview": t["preview"], "modelProvider": t.get("provider") or "openai",
            "model": t.get("model"), "ember": t.get("ember", {}),
            "createdAt": 1, "updatedAt": 2, "ephemeral": False, "cliVersion": "fake",
            "projectId": "p", "sessionId": t["id"], "source": "appServer",
            "status": {"type": "idle"}, "turns": t["turns"] if turns else []}


def save():
    """Write the threads to the store (none: nothing to keep across a restart)."""
    if not STORE:
        return
    with store_lock:
        tmp = STORE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(threads, f)
        os.replace(tmp, STORE)


def load():
    """What a Codex that started again has: every thread of the store, none loaded."""
    if STORE and os.path.exists(STORE):
        with open(STORE) as f:
            threads.update(json.load(f))
        for t in threads.values():
            t["loaded"] = False


def demo_reply(text):
    """FAKE_DEMO's scripted reply (tools/readme_shots.py; fake_claude_headless.py has the format), or None."""
    if not os.environ.get("FAKE_DEMO"):
        return None
    with open(os.environ["FAKE_DEMO"]) as f:
        return next((r for r in json.load(f)["replies"] if r["match"] in text and r.get("agent", "codex") == "codex"), None)


def demo_turn(tid, turn, text, demo):
    """Its tools as finished commands, then its text a few words at a time; no test trigger applies."""
    for i, t in enumerate(demo.get("tools", [])):
        cmd = {"type": "commandExecution", "id": f"cmd-d{i}", "status": "completed",
               "command": t["input"].get("command") or f'{t["name"]} {json.dumps(t["input"])}',
               "aggregatedOutput": t.get("result", ""), "exitCode": 0}
        note("item/started", threadId=tid, turnId=turn["id"], item=dict(cmd, status="inProgress"))
        time.sleep(demo.get("pause", 0.6))
        note("item/completed", threadId=tid, turnId=turn["id"], item=cmd)
        turn["items"].append(cmd)
    words = demo["text"].split(" ")
    for i in range(0, len(words), 3):
        note("item/agentMessage/delta", threadId=tid, turnId=turn["id"], itemId="m1",
             delta=" ".join(words[i:i + 3]) + (" " if i + 3 < len(words) else ""))
        time.sleep(demo.get("delay", 0.05))
    note("thread/tokenUsage/updated", threadId=tid, turnId=turn["id"], tokenUsage=TOKEN_USAGE)
    note("account/rateLimits/updated", rateLimits=RATE_LIMITS)
    item = {"type": "agentMessage", "id": "m1", "text": demo["text"]}
    turn["items"] += [{"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": text}]}, item]
    turn["status"] = "completed"
    note("item/completed", threadId=tid, turnId=turn["id"], item=item)
    save()
    note("turn/completed", threadId=tid, turn=turn)


def run_turn(tid, turn, text):
    note("turn/started", threadId=tid, turn={"id": turn["id"], "items": [], "status": "inProgress"})
    demo = demo_reply(text)
    if demo and not demo.get("limit"):
        return demo_turn(tid, turn, text, demo)
    if text.rstrip().endswith("wait-limit") or demo:          # a demo reply with "limit": this path too
        limits = dict(RATE_LIMITS, rateLimitReachedType="primary",
                      primary=dict(RATE_LIMITS["primary"], usedPercent=100, resetsAt=int(time.time()) + 3600))
        note("account/rateLimits/updated", rateLimits=limits)
        turn.update(status="failed", error={"message": "You've hit your usage limit",
                                            "codexErrorInfo": "usageLimitExceeded"})
        save()
        note("turn/completed", threadId=tid, turn=turn)
        return
    active[tid] = (turn["id"], [])
    if "steer-me" in text:
        for _ in range(100):
            if active[tid][1]:
                break
            time.sleep(0.1)
        text = " + ".join([text] + active[tid][1])
    if "run" in text:
        rid = next(APPROVAL_IDS)
        ev = waiting[rid] = [threading.Event(), None]
        send({"id": rid, "method": "item/commandExecution/requestApproval",
              "params": {"threadId": tid, "turnId": turn["id"], "itemId": "cmd1",
                         "startedAtMs": 0, "command": "make test", "cwd": threads[tid]["cwd"]}})
        ev[0].wait(30)
        cmd = {"type": "commandExecution", "id": "cmd1", "command": "make test",
               "status": "completed" if ev[1] == "accept" else "declined"}
        turn["items"].append(cmd)                      # in the thread's history too
        note("item/completed", threadId=tid, turnId=turn["id"], item=cmd)
    writes = re.findall(r"^@write ([^:\n]+): (.*)$", text, re.M)
    if threads[tid].get("ember", {}).get("sandbox") == "read-only":
        writes = []                             # the sandbox refuses edits
    for path, body in writes:
        f = os.path.join(threads[tid]["cwd"], path.strip())
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f, "w") as h:
            h.write(body.replace("\\n", "\n"))
        note("item/completed", threadId=tid, turnId=turn["id"],
             item={"type": "fileChange", "id": "f-" + path, "status": "completed",
                   "changes": [{"path": path.strip(), "kind": "update"}]})
        turn["items"].append({"type": "fileChange", "id": "f-" + path, "status": "completed",
                              "changes": [{"path": path.strip(), "kind": "update"}]})
    if "todos" in text:                         # its plan, and a reasoning item (the summary is all Codex shows)
        note("turn/plan/updated", threadId=tid, turnId=turn["id"], explanation=None, plan=PLAN)
        note("item/started", threadId=tid, turnId=turn["id"], item={"type": "reasoning", "id": "r1", "summary": None})
        note("item/completed", threadId=tid, turnId=turn["id"],
             item={"type": "reasoning", "id": "r1", "summary": [{"type": "summary_text", "text": REASONING}], "status": "completed"})
    reply = "echo: " + text
    note("item/agentMessage/delta", threadId=tid, turnId=turn["id"], itemId="m1", delta=reply)
    note("thread/tokenUsage/updated", threadId=tid, turnId=turn["id"], tokenUsage=TOKEN_USAGE)
    note("account/rateLimits/updated", rateLimits=RATE_LIMITS)
    item = {"type": "agentMessage", "id": "m1", "text": reply}
    turn["items"] += [{"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": text}]}, item]
    turn["status"] = "completed"
    note("item/completed", threadId=tid, turnId=turn["id"], item=item)
    active.pop(tid, None)
    save()
    note("turn/completed", threadId=tid, turn=turn)


def handle(msg):
    m, p, rid = msg.get("method"), msg.get("params") or {}, msg.get("id")
    if m is None:                               # a reply to one of our approval requests
        w = waiting.pop(rid, None)
        if w:
            w[1] = (msg.get("result") or {}).get("decision")
            w[0].set()
        return
    if rid is None:                             # a notification (initialized)
        return
    if m == "initialize":
        if SLOW_INIT:                           # answered later, while calls racing it are read (and refused)
            def finish():
                state["initialized"] = True
                send({"id": rid, "result": {"userAgent": "fake-codex/0"}})
            threading.Timer(0.5, finish).start()
            return
        if FAIL_ONCE and not os.path.exists(FAIL_ONCE):
            open(FAIL_ONCE, "w").close()
            return send({"id": rid, "error": {"code": -32000, "message": "initialize failed"}})
        state["initialized"] = True
        res = {"userAgent": "fake-codex/0"}
    elif not state["initialized"]:
        return send({"id": rid, "error": {"code": -32002, "message": "not initialized"}})
    elif m == "thread/list":
        ts = [t for t in threads.values() if not p.get("cwd") or t["cwd"] == p["cwd"]]
        res = {"data": [thread_obj(t) for t in ts], "nextCursor": None}
    elif m == "thread/read":
        if p["threadId"] not in threads:
            return send({"id": rid, "error": {"code": -32602, "message": "no such thread"}})
        res = {"thread": thread_obj(threads[p["threadId"]], p.get("includeTurns"))}
    elif m == "thread/start":
        if p.get("modelProvider") not in (None, "openai", "ollama", "lmstudio"):
            return send({"id": rid, "error": {"code": -32600, "message": "failed to load configuration: Model provider "
                                                                        f"`{p['modelProvider']}` not found"}})
        t = {"id": str(uuid.uuid4()), "cwd": p.get("cwd"), "preview": "", "turns": [], "loaded": True,
             "model": p.get("model"), "provider": p.get("modelProvider"),
             "ember": {k: p.get(k) for k in ("developerInstructions", "config", "sandbox")}}
        threads[t["id"]] = t
        save()
        res = {"thread": thread_obj(t)}
        note("thread/started", thread=thread_obj(t))
    elif m == "thread/resume":
        if p["threadId"] not in threads:        # this Codex never had it (its store was wiped)
            return send({"id": rid, "error": {"code": -32600, "message": "no rollout found for thread"}})
        threads[p["threadId"]]["loaded"] = True
        threads[p["threadId"]]["ember"] = {k: p.get(k) for k in ("developerInstructions", "config", "sandbox")}
        save()
        res = {"thread": thread_obj(threads[p["threadId"]])}
    elif m == "turn/start":
        t = threads.get(p["threadId"])
        if not t or not t.get("loaded"):
            return send({"id": rid, "error": {"code": -32600, "message": "thread not loaded"}})
        if p.get("sandboxPolicy"):                # a turn in the other mode: the policy of this turn and the next
            if "--no-sandbox-policy" in sys.argv:
                return send({"id": rid, "error": {"code": -32602, "message": "unknown field sandboxPolicy"}})
            t.setdefault("ember", {})["sandbox"] = p["sandboxPolicy"].get("type")
        text = p["input"][0]["text"]
        t["preview"] = t["preview"] or text
        turn = {"id": str(uuid.uuid4()), "items": [], "status": "inProgress"}
        t["turns"].append(turn)
        save()
        res = {"turn": dict(turn)}
        threading.Thread(target=run_turn, args=(t["id"], turn, text), daemon=True).start()
    elif m == "turn/steer":
        a = active.get(p["threadId"])
        if not a or a[0] != p.get("expectedTurnId"):
            return send({"id": rid, "error": {"code": -32600, "message": "no active turn to steer"}})
        a[1].append(p["input"][0]["text"])
        res = {"turnId": a[0]}
    elif m == "turn/interrupt":
        res = {}
    elif m == "model/list":
        res = {"data": [{"id": "gpt-x", "model": "gpt-x", "displayName": "GPT-X", "isDefault": True, "hidden": False},
                        {"id": "gpt-old", "model": "gpt-old", "displayName": "Old", "isDefault": False, "hidden": True}],
               "nextCursor": None}
    elif m == "config/read":
        # --own-config: the person already has developer instructions and a writable root of their own
        own = "--own-config" in sys.argv
        res = {"config": {"developer_instructions": "Answer in French." if own else None,
                          "sandbox_workspace_write": {"writable_roots": ["/mine"]} if own else None}}
    elif m == "account/rateLimits/read":
        res = {"rateLimits": RATE_LIMITS}
    else:
        return send({"id": rid, "error": {"code": -32601, "message": "method not found: " + m}})
    send({"id": rid, "result": res})


if __name__ == "__main__":
    if "app-server" not in sys.argv:            # AppServer always runs `<codex> app-server --listen stdio://`
        # Codex's own terminal UI (+ codex): record where and with what it ran, then wait like a TUI
        with open(os.path.join(os.environ.get("HOME", "."), "codex-ran.txt"), "w") as f:
            f.write("\n".join([os.getcwd()] + sys.argv[1:]) + "\n")
        print("FAKE-CODEX", flush=True)
        import time
        time.sleep(60)
        sys.exit(0)
    if "--unloaded" in sys.argv:                # pretend this process was restarted
        threads["old"] = {"id": "old", "cwd": "/w", "preview": "earlier", "turns": [], "loaded": False}
    load()
    for line in sys.stdin:
        if line.strip():
            handle(json.loads(line))
