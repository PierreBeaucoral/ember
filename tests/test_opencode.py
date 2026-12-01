"""Contract tests for opencode_client.Server against tests/fake_opencode.py.

Run:  python3 -m pytest -q tests/test_opencode.py
The real binary is exercised only by `python opencode_client.py` (manual),
never in CI: it would use the person's providers.
"""
import importlib.util
import json
import sys
import time
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("opencode_client", HERE.parent / "opencode_client.py")
oc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(oc)
FAKE = [sys.executable, str(HERE / "fake_opencode.py")]


@pytest.fixture
def server():
    s = oc.Server(binary=FAKE)
    s.start()
    yield s
    s.close()


def wait_for(s, method, since=0, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        for e in s.events_since(since, wait=0.2)["events"]:
            if e["method"] == method:
                return e
    raise AssertionError("no " + method)


def texts(s, sid, d):
    return [(m["info"]["role"], p.get("text")) for m in s.messages(sid, d) for p in m["parts"] if p["type"] == "text"]


def test_start_streams_a_reply_lists_the_session_and_says_where_it_runs(server, tmp_path):
    d = str(tmp_path)
    sid = server.start_session(d, "hello")["id"]
    wait_for(server, "session.idle")
    ev = server.events_since(0, session=sid)["events"]
    deltas = "".join(e["params"]["delta"] for e in ev if e["method"] == "message.part.delta")
    assert deltas == "echo: hello"                                   # the reasoning delta is not shown
    assert [x["id"] for x in server.sessions(d)] == [sid]
    assert texts(server, sid, d) == [("user", "hello"), ("assistant", "echo: hello")]
    assert server.where(d, "ollama", "qwen-fake") == "local"
    assert server.where(d, "opencode", "big-pickle") == "hosted"
    assert server.where(d, "nope", "x") is None


def test_the_server_is_password_protected(server):
    with pytest.raises(OSError):
        urllib.request.urlopen(server.base + "/global/health", timeout=2)


def test_history_pages_across_folders(server, tmp_path):
    alpha, beta = (tmp_path / "Alpha", tmp_path / "Beta")
    alpha.mkdir()
    beta.mkdir()
    first = server.create(str(alpha), title="Older conversation")
    second = server.create(str(beta), title="Newer conversation")
    page, cursor = server.history(limit=1)
    assert [s["id"] for s in page] == [second["id"]]
    assert cursor is not None
    page, cursor = server.history(cursor=cursor, limit=1)
    assert [s["id"] for s in page] == [first["id"]]
    assert cursor is None


def test_a_permission_waits_for_the_person_and_is_answered_by_id(server, tmp_path):
    d = str(tmp_path)
    sid = server.start_session(d, "please run the tests")["id"]
    ask = wait_for(server, "ember/approval")["params"]
    assert ask["kind"] == "command" and ask["sessionID"] == sid and ask["params"]["command"] == "make test"
    time.sleep(0.3)
    assert ask["id"] in server.pending                               # never auto-approved
    server.answer(ask["id"], "accept")
    wait_for(server, "session.idle")
    assert ask["id"] not in server.pending
    assert ("assistant", "echo: please run the tests") in texts(server, sid, d)
    resolved = [e for e in server.events_since(0)["events"] if e["method"] == "ember/approval/resolved"]
    assert len(resolved) == 1                                         # ours, not again for permission.replied


def test_close_rejects_what_is_still_pending(server, tmp_path):
    server.start_session(str(tmp_path), "run it")
    rid = wait_for(server, "ember/approval")["params"]["id"]
    sent = []
    real = server.call
    server.call = lambda *a, **k: (sent.append((a, k)), real(*a, **k))[1]
    server.close()
    assert sent[0][0][:3] == ("POST", f"/permission/{rid}/reply", {"reply": "reject"})
    assert sent[0][1]["directory"] == str(tmp_path)
    assert not server.alive()


def test_a_dropped_stream_reconnects_resets_and_reconciles(server, tmp_path):
    d = str(tmp_path)
    sid = server.start_session(d, "first")["id"]
    wait_for(server, "session.idle")
    seen = server.events_since(0)["seq"]
    drop = lambda q="": urllib.request.urlopen(urllib.request.Request(
        server.base + "/fake/" + q, method="POST", headers={"Authorization": server.auth}), timeout=2)
    drop("drop?hold=1")
    time.sleep(0.3)
    server.prompt(sid, d, "run while you were away")                 # its events, the ask too, are lost
    time.sleep(0.5)
    assert not server.pending
    drop("release")
    wait_for(server, "ember/reconnected", since=seen)
    wait_for(server, "ember/approval", since=seen)
    r = server.events_since(seen, session=sid)
    assert r["reset"]                                                 # the reader re-reads the session
    ask = [e for e in r["events"] if e["method"] == "ember/approval"]
    assert ask and ask[0]["params"]["id"] in server.pending          # re-read from GET /permission
    assert not server.events_since(r["seq"])["reset"]
    server.answer(ask[0]["params"]["id"], "decline")
    wait_for(server, "session.idle", since=r["seq"])
    assert texts(server, sid, d)[-1] == ("assistant", "declined")


def test_stop_mid_ask_ends_the_turn_and_forgets_the_ask(server, tmp_path):
    d = str(tmp_path)
    sid = server.start_session(d, "run it")["id"]
    rid = wait_for(server, "ember/approval")["params"]["id"]
    assert server.abort(sid, d) is True
    err = wait_for(server, "session.error")["params"]["error"]
    assert err["name"] == "MessageAbortedError"
    wait_for(server, "session.idle")
    assert rid not in server.pending                                 # nothing left to answer
    assert server.messages(sid, d)[-1]["info"]["error"]["name"] == "MessageAbortedError"


def test_an_unsupported_version_is_refused_plainly(monkeypatch):
    s = oc.Server(binary=FAKE, env=dict(__import__("os").environ, FAKE_OPENCODE_VERSION="2.0.1"))
    with pytest.raises(oc.Unsupported, match="unsupported OpenCode version 2.0.1"):
        s.start()
    assert not s.alive()


def test_the_child_dying_clears_its_asks_and_restarts_on_next_use(server, tmp_path):
    server.start_session(str(tmp_path), "run it")
    wait_for(server, "ember/approval")
    server.proc.kill()
    server.proc.wait()
    wait_for(server, "ember/disconnected")
    assert not server.pending
    assert server.start_session(str(tmp_path), "again")["id"] and server.alive()


def test_version_pin_and_local_label():
    assert oc.version_ok("1.19.6") and oc.version_ok("1.19.0")
    assert not oc.version_ok("1.20.0") and not oc.version_ok("1.18.9") and not oc.version_ok(None)
    assert oc.is_local("http://127.0.0.1:1234/v1") and oc.is_local("http://localhost:11434/v1")
    assert not oc.is_local("https://opencode.ai/zen/v1") and not oc.is_local(None)


def test_local_models_read_what_each_runtime_reports(monkeypatch):
    replies = {"http://127.0.0.1:11434/api/tags": {"models": [{"name": "qwen2.5:0.5b", "size": 397821319}]},
               "http://127.0.0.1:11434/api/ps": {"models": [{"name": "qwen2.5:0.5b"}]}}
    monkeypatch.setattr(oc, "_get_json", lambda url, timeout=1.0: replies.get(url))
    monkeypatch.setattr(oc, "find_lms", lambda: "lms")
    lms = {"ls": [{"type": "llm", "modelKey": "google/gemma-4-12b", "sizeBytes": 6773464929},
                  {"type": "embedding", "modelKey": "nomic", "sizeBytes": 1}], "ps": []}
    monkeypatch.setattr(oc.subprocess, "run", lambda cmd, **k: type("R", (), {
        "stdout": json.dumps(lms[cmd[1]]).encode()}))
    assert oc.local_models() == [
        {"runtime": "ollama", "id": "qwen2.5:0.5b", "size_bytes": 397821319, "loaded": True},
        {"runtime": "lmstudio", "id": "google/gemma-4-12b", "size_bytes": 6773464929, "loaded": False}]


def test_embers_note_rides_each_prompt_as_system(server, tmp_path):
    d = str(tmp_path)
    s = server.start_session(d, "hello", system="ember note")
    wait_for(server, "session.idle")
    server.prompt(s["id"], d, "again", system="ember note")
    end = time.time() + 5
    while time.time() < end and len([m for m in server.messages(s["id"], d) if m["info"]["role"] == "user"]) < 2:
        time.sleep(0.1)
    users = [m["info"] for m in server.messages(s["id"], d) if m["info"]["role"] == "user"]
    assert [u.get("system") for u in users] == ["ember note", "ember note"]


def test_models_lists_local_ones_first_with_where_they_run(tmp_path):
    s = oc.Server(binary=FAKE)
    s.extra_env = lambda: {"OPENCODE_CONFIG_CONTENT": json.dumps({"provider": {"lmstudio": {
        "name": "LM Studio (local)", "options": {"baseURL": "http://127.0.0.1:1234/v1"},
        "models": {"google/gemma-4-12b": {"name": "google/gemma-4-12b"}}}}})}
    try:
        d = s.models(str(tmp_path))
        ids = [(m["id"], m["where"]) for m in d["models"]]
        assert ("lmstudio/google/gemma-4-12b", "local") in ids and ("opencode/big-pickle", "hosted") in ids
        assert ids[-1] == ("opencode/big-pickle", "hosted")                  # hosted after local
        assert d["default"] == ["ollama/qwen-fake"]
    finally:
        s.close()


def test_refresh_restarts_only_when_the_models_changed_and_nothing_runs(tmp_path):
    env = {"OPENCODE_CONFIG_CONTENT": "{}"}
    s = oc.Server(binary=FAKE)
    s.extra_env = lambda: dict(env)
    try:
        s.start()
        assert s.refresh() is False and s.alive()                   # unchanged
        env["OPENCODE_CONFIG_CONTENT"] = '{"provider": {}}'
        s.busy.add("ses_x")
        assert s.refresh() is False and s.alive()                   # a turn runs: never cut
        s.busy.clear()
        s.pending["per_x"] = {"sessionID": "ses_x"}
        assert s.refresh() is False and s.alive()                   # a question waits
        s.pending.clear()
        assert s.refresh() is True and not s.alive()
        s.start()
        assert s.started_env == env                                 # the new models
    finally:
        s.close()


def test_busy_follows_session_status_events(server, tmp_path):
    d = str(tmp_path)
    s = server.start_session(d, "hello")
    wait_for(server, "session.idle")
    assert s["id"] not in server.busy
