"""Contract tests for codex_client.AppServer against tests/fake_codex.py.

Run:  python3 -m pytest -q tests/test_codex.py
The real binary is exercised only by `python codex_client.py` (manual), never
in CI: it would use the person's Codex account.
"""
import importlib.util
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("codex_client", HERE.parent / "codex_client.py")
cc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cc)


@pytest.fixture
def codex():
    s = cc.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")])
    s.start()
    yield s
    s.close()


def wait_for(s, method, since=0, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        r = s.events_since(since, wait=0.2)
        for e in r["events"]:
            if e["method"] == method:
                return e
        since = r["seq"]                                  # then wait for new ones, not spin on the old
    raise AssertionError("no " + method)


def test_start_streams_a_reply_and_lists_the_thread(codex, tmp_path):
    r = codex.start_thread(str(tmp_path), "hello")
    tid = r["thread"]["id"]
    done = wait_for(codex, "turn/completed")
    assert done["params"]["threadId"] == tid
    deltas = [e for e in codex.events_since(0, thread=tid)["events"]
              if e["method"] == "item/agentMessage/delta"]
    assert deltas[0]["params"]["delta"] == "echo: hello"
    assert [t["id"] for t in codex.threads(cwd=str(tmp_path))["data"]] == [tid]
    turns = codex.read(tid)["thread"]["turns"]
    assert turns[0]["items"][-1]["text"] == "echo: hello"


def test_an_approval_waits_for_the_person_and_is_answered_by_request_id(codex, tmp_path):
    tid = codex.start_thread(str(tmp_path), "please run the tests")["thread"]["id"]
    ask = wait_for(codex, "ember/approval")
    rid = ask["params"]["id"]
    assert ask["params"]["kind"] == "command" and ask["params"]["threadId"] == tid
    time.sleep(0.3)
    assert rid in codex.pending                                  # never auto-approved
    codex.answer(rid, "accept")
    done = wait_for(codex, "turn/completed")
    cmd = [e for e in codex.events_since(0)["events"] if e["method"] == "item/completed"
           and e["params"]["item"]["type"] == "commandExecution"][0]
    assert cmd["params"]["item"]["status"] == "completed" and done
    assert rid not in codex.pending


def test_close_declines_what_is_still_pending(codex, tmp_path):
    codex.start_thread(str(tmp_path), "run it")
    rid = wait_for(codex, "ember/approval")["params"]["id"]
    sent = []
    real = codex._send
    codex._send = lambda m: (sent.append(m), real(m))
    codex.close()
    assert {"id": rid, "result": {"decision": "decline"}} in sent


def test_missing_methods_surface_as_unavailable(codex):
    with pytest.raises(cc.Unavailable):
        codex.request("thread/goal/set", {})


def test_a_thread_from_before_a_restart_is_resumed_before_its_turn():
    s = cc.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py"), "--unloaded"])
    try:
        s.start()
        turn = s.send("old", "continue")
        assert turn["id"]
        assert wait_for(s, "turn/completed")["params"]["threadId"] == "old"
    finally:
        s.close()


def test_the_child_dying_fails_waiting_calls_and_restarts_on_next_use(codex, tmp_path):
    codex.proc.kill()
    codex.proc.wait()
    wait_for(codex, "ember/disconnected")
    r = codex.start_thread(str(tmp_path), "again")                # restarts the child
    assert r["thread"]["id"] and codex.alive()


def test_a_bad_decision_keeps_the_approval_waiting(codex, tmp_path):
    codex.start_thread(str(tmp_path), "please run it")
    rid = wait_for(codex, "ember/approval")["params"]["id"]
    with pytest.raises(ValueError):
        codex.answer(rid, "yes please")
    assert rid in codex.pending                                   # still answerable
    codex.answer(rid, "decline")
    wait_for(codex, "turn/completed")


def test_calls_racing_a_start_wait_for_initialize():
    import threading
    # the fake refuses anything before initialize, and answers initialize late
    s = cc.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py"), "--slow-init"])
    out = []
    try:
        ts = [threading.Thread(target=lambda: out.append(s.threads())) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(15)
        assert len(out) == 4 and all("data" in r for r in out)
    finally:
        s.close()


def test_a_failed_initialize_never_wedges_codex(tmp_path):
    s = cc.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py"), "--fail-init-once", str(tmp_path / "failed")])
    try:
        with pytest.raises(cc.RpcError):
            s.start()
        for _ in range(50):                                           # the child that never initialized is stopped
            if not s.alive():
                break
            time.sleep(0.1)
        assert not s.alive()
        t0 = time.time()
        assert "data" in s.threads()                                  # the next call restarts it, promptly
        assert time.time() - t0 < 10
    finally:
        s.close()


def test_a_thread_starts_with_the_chosen_model_provider_and_instructions(codex, tmp_path):
    """New chat's Model: a local one goes in as modelProvider (ollama, lmstudio),
    and Ember's instructions and config overrides reach thread/start."""
    tid = codex.start_thread(str(tmp_path), "hi", model="qwen2.5:0.5b", provider="ollama",
                             developer="ember note", config={"a": 1})["thread"]["id"]
    t = codex.read(tid, turns=False)["thread"]
    assert (t["model"], t["modelProvider"]) == ("qwen2.5:0.5b", "ollama")
    assert t["ember"] == {"developerInstructions": "ember note", "config": {"a": 1}, "sandbox": None}
    with pytest.raises(cc.RpcError, match="not found"):
        codex.start_thread(str(tmp_path), "hi", provider="nowhere")


def test_a_resumed_thread_gets_embers_instructions_again(codex, tmp_path):
    """After a restart (Codex's or Ember's) a thread is resumed before its turn:
    the instructions come from the server's hook, not from memory of the start."""
    tid = codex.start_thread(str(tmp_path), "hi")["thread"]["id"]
    codex.instructions = lambda: ("again", {"b": 2})
    codex.resume(tid)
    assert codex.read(tid, turns=False)["thread"]["ember"] == {"developerInstructions": "again", "config": {"b": 2},
                                                             "sandbox": None}      # kept: no other mode asked


def test_models_lists_what_the_account_offers_without_hidden_ones(codex):
    assert codex.models() == [{"id": "gpt-x", "label": "GPT-X", "default": True}]
