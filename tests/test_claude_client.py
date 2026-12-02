"""Contract tests for claude_client.Runs against tests/fake_claude_headless.py.

Run:  python3 -m pytest -q tests/test_claude_client.py
The real binary is never run here: it would use the person's Claude account.
"""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("claude_client", HERE.parent / "claude_client.py")
cc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cc)


@pytest.fixture
def runs(tmp_path):
    r = cc.Runs([sys.executable, str(HERE / "fake_claude_headless.py")],
                env=dict(os.environ, HOME=str(tmp_path)))
    yield r
    r.close()


def wait_for(r, method, run=None, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        for e in r.events_since(0, run=run, wait=0.2)["events"]:
            if e["method"] == method:
                return e
    raise AssertionError("no " + method)


def ran(tmp_path):
    return [json.loads(line) for line in (tmp_path / "claude-headless-ran.json").read_text().splitlines()]


def methods(r, run):
    return [e["method"] for e in r.events_since(0, run=run)["events"]]


def test_a_run_streams_and_finishes(runs, tmp_path):
    r = runs.start(str(tmp_path), "hello there", model="haiku")
    assert len(r["id"]) == 8 and len(r["session"]) == 36
    done = wait_for(runs, "claude/done", r["id"])
    assert done["params"]["result"] == "echo: hello there" and done["params"]["is_error"] is False
    assert methods(runs, r["id"]) == ["claude/started", "claude/delta", "claude/usage", "claude/text", "claude/limit",
                                      "claude/done"]
    st = runs.state(r["id"])
    assert st["status"] == "done" and st["result"] == "echo: hello there"
    assert st["usage"]["output_tokens"] == 5 and st["duration_ms"] == 1234 and st["error"] is None
    assert st["model"] == "claude-haiku-5-5"              # the real model, from system/init
    assert (st["session"], st["cwd"], st["mode"]) == (r["session"], str(tmp_path), "read")
    call = ran(tmp_path)[0]
    assert call["stdin"] == "hello there"                 # the prompt goes on stdin, not argv
    assert call["flags"]["--session-id"] == r["session"] and call["flags"]["--model"] == "haiku"
    assert call["flags"]["--output-format"] == "stream-json" and call["flags"]["--verbose"]
    assert "hello there" not in call["argv"]
    assert call["no_background"] == "1"                   # a sub-agent must answer before the run ends


def test_read_and_edit_modes_pass_their_tools(runs, tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "SANDBOX", False)             # Windows, or Linux without bubblewrap: no shell to read
    a = runs.start(str(tmp_path), "one")
    wait_for(runs, "claude/done", a["id"])
    b = runs.start(str(tmp_path), "two", mode="edit")
    wait_for(runs, "claude/done", b["id"])
    read, edit = (c["flags"] for c in ran(tmp_path))
    # skills and sub-agents in both, as in the terminal
    assert read["--allowedTools"] == ["Read", "Grep", "Glob", "LS", "Skill", "Task", "Agent"]
    assert read["--tools"] == ["Read,Grep,Glob,LS,Skill,Task,Agent"]    # no Bash: no allow rule, sub-agent or skill widens it
    assert edit["--allowedTools"] == ["Read", "Grep", "Glob", "LS", "Skill", "Task", "Agent",
                                      "Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "WebSearch", "WebFetch"]
    assert "--tools" not in edit                          # every built-in visible; the person's rules allow the rest
    assert "Bash(git push:*)" in edit["--disallowedTools"] and "--disallowedTools" not in read
    for f in (read, edit):                                # never a prompt nobody can answer
        assert f["--permission-mode"] == "dontAsk" and f["--permission-prompts"] == "none"
        assert f["--strict-mcp-config"]                   # none of the person's connectors
    with pytest.raises(ValueError):
        runs.start(str(tmp_path), "x", mode="yolo")


def test_a_read_run_gets_a_shell_only_inside_the_sandbox(runs, tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "SANDBOX", True)              # macOS, or Linux with bubblewrap
    a = runs.start(str(tmp_path), "one")
    wait_for(runs, "claude/done", a["id"])
    b = runs.start(str(tmp_path), "two", mode="edit")
    wait_for(runs, "claude/done", b["id"])
    read, edit = (c["flags"] for c in ran(tmp_path))
    assert read["--tools"] == ["Read,Grep,Glob,LS,Skill,Task,Agent,Bash"]
    assert "Bash(sudo:*)" in read["--disallowedTools"]    # Ember's denials hold there too
    box = json.loads(read["--settings"])["sandbox"]
    assert box["enabled"] and box["failIfUnavailable"] and not box["allowUnsandboxedCommands"]
    assert box["filesystem"]["denyWrite"] == [str(tmp_path), "~"]    # read-only: its folder and home
    assert "--settings" not in edit and "Bash" in edit["--allowedTools"]   # an edit run's shell is not boxed


def test_system_and_mcp_config_are_passed(runs, tmp_path):
    cfg = tmp_path / "mcp.json"
    cfg.write_text("{}")
    r = runs.start(str(tmp_path), "hi", system="Be Ember's reviewer.\nTwo lines.", mcp_config=str(cfg))
    wait_for(runs, "claude/done", r["id"])
    f = ran(tmp_path)[0]["flags"]
    assert f["--append-system-prompt"] == "Be Ember's reviewer.\nTwo lines."
    assert f["--mcp-config"] == [str(cfg)]                # the variadic flag took only the path


def test_resume_passes_the_session(runs, tmp_path):
    sid = "11111111-2222-4333-8444-555555555555"
    r = runs.start(str(tmp_path), "continue", resume=sid)
    assert r["session"] == sid
    wait_for(runs, "claude/done", r["id"])
    f = ran(tmp_path)[0]["flags"]
    assert f["--resume"] == sid and "--session-id" not in f


def test_tools_and_a_refusal_surface_as_events(runs, tmp_path):
    r = runs.start(str(tmp_path), "please read note.txt")
    wait_for(runs, "claude/done", r["id"])
    ev = runs.events_since(0, run=r["id"])["events"]
    tools = [e["params"] for e in ev if e["method"] == "claude/tool"]
    results = [e["params"] for e in ev if e["method"] == "claude/tool_result"]
    assert [(t["id"], t["name"]) for t in tools] == [("toolu_1", "Read"), ("toolu_2", "Bash")]
    assert tools[0]["brief"].endswith("note.txt") and tools[1]["brief"] == "touch made.txt"
    assert {k: v for k, v in results[0].items() if k != "text"} == {"run": r["id"], "id": "toolu_1", "ok": True,
                                                                   "brief": "1 hello file contents"}
    assert " ".join(results[0]["text"].split()) == "1 hello file contents"   # the output, for the step's detail
    assert tools[1]["input"]["command"] == "touch made.txt"
    assert results[1]["ok"] is False and "denied" in results[1]["brief"]
    texts = [e for e in ev if e["method"] == "claude/text"]
    assert len(texts) == 1                                # thinking blocks are not text


def test_a_sub_agent_shows_its_tools_but_not_its_text(runs, tmp_path):
    r = runs.start(str(tmp_path), "call a subagent")
    wait_for(runs, "claude/done", r["id"])
    ev = [e["params"] for e in runs.events_since(0, run=r["id"])["events"]]
    tools = [(p["name"], p["sub"]) for p in ev if "sub" in p]
    assert tools == [("Agent", False), ("Read", True)]    # the dispatch is the lead's; the Read the critic's
    said = "".join(p.get("text") or "" for p in ev if p is not None and "text" in p and "id" not in p)
    assert "SUBTEXT" not in said                          # neither its deltas nor its text join the reply
    assert runs.state(r["id"])["result"] == "echo: call a subagent"


def test_line_reports_a_messages_usage_once_and_never_a_sub_agents(runs):
    """_line, directly: one API message over two lines (same message.id) is one claude/usage; a
    sub-agent's line (parent_tool_use_id) none; usage keys missing count as 0; a rate_limit_event
    line is claude/limit."""
    usage = {"input_tokens": 3, "cache_creation_input_tokens": 1200, "cache_read_input_tokens": 45000, "output_tokens": 210}

    def line(mid, content, u=usage, **kw):
        return {"type": "assistant", "message": {"id": mid, "usage": u, "content": content}, **kw}
    st = {}
    runs._line("r1", st, line("msg_1", [{"type": "text", "text": "a"}]))
    runs._line("r1", st, line("msg_1", [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]))   # same message
    runs._line("r1", st, line("msg_2", [{"type": "text", "text": "b"}], u={"output_tokens": 7}))
    runs._line("r1", st, line("msg_s", [{"type": "text", "text": "the critic's"}], parent_tool_use_id="t1"))
    runs._line("r1", st, {"type": "rate_limit_event", "session_id": "s", "rate_limit_info": {
        "status": "rejected", "resetsAt": 1791478200, "rateLimitType": "five_hour", "isUsingOverage": False}})
    got = [(e["method"], e["params"]) for e in runs.events_since(0)["events"]]
    assert [m for m, _ in got] == ["claude/usage", "claude/text", "claude/tool", "claude/usage", "claude/text", "claude/limit"]
    assert [p for m, p in got if m == "claude/usage"] == [{"run": "r1", "context": 46203, "output": 210},
                                                          {"run": "r1", "context": 0, "output": 7}]
    assert got[-1][1] == {"run": "r1", "status": "rejected", "type": "five_hour", "resets_at": 1791478200}


def test_line_counts_the_leads_thinking_and_names_a_sub_agents_parent(runs):
    """_line: each thinking block of the lead's is claude/thinking (its length in characters, never its
    text; a system/thinking_tokens line nothing); a sub-agent's none. claude/tool carries parent: the
    tool_use id that launched a sub-agent's tool, None for the lead's own."""
    st = {}
    runs._line("r1", st, {"type": "system", "subtype": "thinking_tokens", "session_id": "s", "thinking_tokens": 9})
    runs._line("r1", st, {"type": "assistant", "message": {"id": "m1", "usage": {}, "content": [
        {"type": "thinking", "thinking": "Let me see. " * 10, "signature": "x"}, {"type": "thinking", "thinking": ""}]}})
    runs._line("r1", st, {"type": "assistant", "message": {"id": "m2", "usage": {}, "content": [
        {"type": "tool_use", "id": "t1", "name": "Agent", "input": {}}]}})
    runs._line("r1", st, {"type": "assistant", "parent_tool_use_id": "t1", "message": {"id": "m3", "usage": {}, "content": [
        {"type": "thinking", "thinking": "the critic's own"},
        {"type": "tool_use", "id": "t2", "name": "Read", "input": {}}]}})
    got = [(e["method"], e["params"]) for e in runs.events_since(0)["events"]]
    assert [m for m, _ in got] == ["claude/usage", "claude/thinking", "claude/thinking", "claude/usage", "claude/tool", "claude/tool"]
    assert [p for m, p in got if m == "claude/thinking"] == [{"run": "r1", "chars": 120}, {"run": "r1", "chars": 0}]
    lead, sub = [p for m, p in got if m == "claude/tool"]
    assert (lead["sub"], lead["parent"], sub["sub"], sub["parent"]) == (False, None, True, "t1")
    assert all("Let me see" not in json.dumps(p) and "critic" not in json.dumps(p) for _, p in got)   # the length, not the words


def test_verdict_text_reaches_the_result(runs, tmp_path):
    r = runs.start(str(tmp_path), "review: VERDICT please")
    wait_for(runs, "claude/done", r["id"])
    assert runs.state(r["id"])["result"].endswith("VERDICT: changes\nPlease rename x to count.")


def test_stop_ends_a_slow_run(runs, tmp_path):
    r = runs.start(str(tmp_path), "slow one")
    time.sleep(0.5)
    assert runs.state(r["id"])["status"] == "running"
    t0 = time.time()
    assert runs.stop(r["id"]) is True and time.time() - t0 < 6
    assert runs.state(r["id"])["status"] == "stopped"
    wait_for(runs, "claude/stopped", r["id"])
    time.sleep(0.5)                                       # the reader's EOF must not override it
    assert "claude/exited" not in methods(runs, r["id"])
    assert runs.state(r["id"])["status"] == "stopped"
    assert runs.stop(r["id"]) is False


def test_malformed_lines_are_skipped(runs, tmp_path):
    r = runs.start(str(tmp_path), "malformed stuff")
    done = wait_for(runs, "claude/done", r["id"])
    assert done["params"]["result"] == "echo: malformed stuff"


def test_an_exit_without_result_fails_the_run(runs, tmp_path):
    r = runs.start(str(tmp_path), "crash now")
    ex = wait_for(runs, "claude/exited", r["id"])
    assert ex["params"]["code"] == 3 and "something broke" in ex["params"]["stderr_tail"]
    st = runs.state(r["id"])
    assert st["status"] == "failed" and "3" in st["error"]


def test_events_since_filters_by_run_and_resets(runs, tmp_path):
    a = runs.start(str(tmp_path), "first")
    b = runs.start(str(tmp_path), "second")
    wait_for(runs, "claude/done", a["id"])
    wait_for(runs, "claude/done", b["id"])
    assert {e["params"]["run"] for e in runs.events_since(0, run=a["id"])["events"]} == {a["id"]}
    allev = runs.events_since(0)
    assert {e["params"]["run"] for e in allev["events"]} == {a["id"], b["id"]} and not allev["reset"]
    seq = allev["seq"]
    assert runs.events_since(seq) == {"seq": seq, "reset": False, "events": []}
    t0 = time.time()
    runs.events_since(seq, wait=0.3)                      # waits when nothing is new
    assert time.time() - t0 >= 0.25
    small = cc.Runs(runs.binary)
    small.events = type(runs.events)(maxlen=2)
    for i in range(5):
        small._event("claude/text", {"run": "r", "text": str(i)})
    got = small.events_since(1)
    assert got["reset"] is True and [e["seq"] for e in got["events"]] == [4, 5]
    assert small.events_since(3)["reset"] is False


def test_a_message_sent_now_joins_the_turn_and_a_late_one_is_refused(runs, tmp_path):
    out = runs.start(str(tmp_path), "steer-me please", mode="edit")
    wait_for(runs, "claude/tool", out["id"])
    runs.steer(out["id"], "and BANANA")
    done = wait_for(runs, "claude/done", out["id"])
    assert done["params"]["result"] == "echo: steer-me please + and BANANA"
    st = runs.runs[out["id"]]
    assert (st["_sent"], st["_taken"], st["_closed"]) == (2, 2, True)
    with pytest.raises(ValueError, match="already answered"):
        runs.steer(out["id"], "too late")


def test_a_message_never_taken_in_cannot_keep_the_run_open(runs, monkeypatch, tmp_path):
    """Claude Code that never echoes a message sent now: after PENDING_WAIT s of silence the run
    ends with the answer it gave, instead of running forever."""
    monkeypatch.setattr(cc, "PENDING_WAIT", 1)
    out = runs.start(str(tmp_path), "steer-me deaf", mode="edit")
    wait_for(runs, "claude/tool", out["id"])
    runs.steer(out["id"], "unheard")
    done = wait_for(runs, "claude/done", out["id"], timeout=15)
    assert done["params"]["result"] == "echo: steer-me deaf" and runs.state(out["id"])["status"] == "done"
