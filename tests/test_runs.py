"""Runs: any agent from the composer, councils, the review loop, and agents
launching agents (ember_mcp.py's endpoints), against the fake Codex and OpenCode.

Run:  python3 -m pytest -q tests/test_runs.py
"""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_server import srv, fetch, http_server, plan_project, tasks_home  # noqa: F401 (fixtures)

HERE = srv.Path(__file__).resolve().parent
TOK = {"X-Devtools-Token": "a" * 48, "Content-Type": "application/json"}


@pytest.fixture
def agents(monkeypatch, tasks_home, tmp_path):
    """Fake Codex and OpenCode, threads in a temp folder, a clean run table."""
    monkeypatch.setattr(srv, "CODEX", srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")]))
    monkeypatch.setattr(srv, "OPENCODE", srv.opencode_client.Server(binary=[sys.executable, str(HERE / "fake_opencode.py")]))
    monkeypatch.setenv("CODEX_BIN", str(HERE / "fake_codex.py"))          # "installed" without a real one (CI)
    monkeypatch.setenv("OPENCODE_BIN", str(HERE / "fake_opencode.py"))
    monkeypatch.setattr(srv, "THREADS_DIR", tmp_path / "threads")
    monkeypatch.setattr(srv, "_codex_inst", {"t": 0, "v": (None, None)})
    monkeypatch.setattr(srv, "local_agent_note", lambda: "")
    monkeypatch.setattr(srv, "local_models_cached", lambda max_age=30: [])
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    monkeypatch.setattr(srv, "WAIT_TIMERS", {})
    for d in (srv.RUNS, srv.COUNCILS, srv.LOOPS, srv.PAUSED, srv.TURNS, srv._AGENTS_CACHE):
        d.clear()
    yield tasks_home
    with srv.TURNS_LOCK:
        for timer in srv.WAIT_TIMERS.values():
            timer.cancel()
        srv.WAIT_TIMERS.clear()
    srv.CODEX.close()
    srv.OPENCODE.close()


def wait_runs(task, n=None, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        runs = [r for r in srv.RUNS.values() if r["task"] == task]
        # "ending": its status is set but its reply is not in the thread yet (run_end); acting then is refused
        if (n is None or len(runs) >= n) and runs and all(r["status"] not in ("running", "asking")
                                                          and not r.get("ending") for r in runs):
            return runs
        time.sleep(0.1)
    raise AssertionError("runs did not end: " + json.dumps([srv.run_public(r) for r in srv.RUNS.values()])[:800])


def kinds(task):
    return [e["kind"] for e in srv.thread_read(task)]


def test_thread_context_distinguishes_unfinished_replies(monkeypatch):
    entries = [
        {"kind": "reply", "agent": "codex", "model": "gpt-6.2-sol", "status": "failed",
         "error": "broken", "text": "Now the MCP server function and route:", "steps": [
             {"kind": "files", "text": "a.py", "paths": ["a.py"]},
             {"kind": "edit", "path": "b.py", "text": "edit: b.py"},
             {"kind": "command", "text": "ran pytest -q", "status": "failed"}]},
        {"kind": "reply", "agent": "claude", "status": "stopped"},
        {"kind": "reply", "agent": "opencode", "model": "test", "status": "done", "text": "Finished."},
        {"kind": "reply", "agent": "codex", "text": "An old answer."},
        {"kind": "reply", "agent": "claude", "status": "waiting", "wait": {"until": 1791478260},
         "text": "You've hit your 5-hour limit"},
    ]
    monkeypatch.setattr(srv, "thread_read", lambda task: entries)
    context = srv.thread_context("task", "next")
    assert ('Codex (gpt-6.2-sol) did not finish (failed: broken). Before it stopped it: '
            'edited a.py, b.py; ran `pytest -q` (failed); 3 steps. '
            'Its last words: "Now the MCP server function and route:"') in context
    assert "Codex (gpt-6.2-sol): Now the MCP" not in context
    assert "Claude Code did not finish (stopped)." in context
    assert "OpenCode (test): Finished." in context
    assert "Codex: An old answer." in context
    assert "Claude Code is waiting for its usage limit to reset at " in context
    assert "did not finish (waiting" not in context


@pytest.mark.parametrize("kind,text", [
    ("five_hour", "You've hit your 5-hour limit · resets 6:40pm (Europe/Paris)"),
    ("seven_day", "You've hit your weekly limit · resets Nov 30 at 12pm (Europe/Paris)"),
])
def test_claude_limit_reset_prefers_exact_event(monkeypatch, kind, text):
    reset = 1791478200
    r = {"agent": "claude", "limit": {"status": "rejected", "type": kind, "resets_at": reset}}
    assert srv.limit_reset(r, text) == (reset, kind)
    monkeypatch.setattr(srv, "CLAUDE_LIMIT", {})
    monkeypatch.setattr(srv, "official_limits", lambda: {kind: {"resets_at": time.time() + 100}})
    assert srv.limit_reset({"agent": "claude"}, text)[1] == kind
    assert srv.limit_reset({"agent": "claude"}, "Authentication failed") is None


def test_codex_limit_reset_uses_the_error_enum_and_windows(monkeypatch):
    now = time.time()
    r = {"agent": "codex", "codex_error": "usageLimitExceeded"}
    windows = [{"used": 70, "mins": 300, "resets_at": now + 800},
               {"used": 100, "mins": 10080, "resets_at": now + 900}]
    monkeypatch.setattr(srv, "codex_usage", lambda: {"windows": windows})
    assert srv.limit_reset(r, "You've hit your usage limit") == (now + 900, "seven_day")
    r["limit"] = {"status": "rejected", "type": "five_hour", "resets_at": now + 800}
    assert srv.limit_reset(r, "") == (now + 800, "five_hour")
    assert srv.limit_reset(dict(r, codex_error="serverOverloaded"), "You've hit your usage limit") is None
    monkeypatch.setattr(srv, "codex_usage", lambda: {"windows": windows[:1]})
    assert srv.limit_reset(dict(r, limit=None), "") is None
    monkeypatch.setattr(srv.time, "time", lambda: now)
    assert srv.limit_reset(dict(r, codex_error="rateLimitExceeded"), "") == (now + 60, "1m")


def test_opencode_limit_reset_uses_beijing_time():
    r = {"agent": "opencode"}
    assert srv.limit_reset(r, "Usage limit reached for 5 hour. Your limit will reset at 2026-12-01 20:19:42") == (
        srv.datetime(2026, 12, 1, 12, 19, 42, tzinfo=srv.timezone.utc).timestamp(), "five_hour")
    assert srv.limit_reset(r, "Weekly/Monthly Limit Exhausted. Your limit will reset at 2026-12-05 05:45:17") == (
        srv.datetime(2026, 12, 4, 21, 45, 17, tzinfo=srv.timezone.utc).timestamp(), "seven_day")
    assert srv.limit_reset(r, "Insufficient balance or no resource package") is None
    assert srv.limit_reset(r, "Usage limit reached for 5 hour. Your limit will reset at 2026-14-01 20:19:42") is None


@pytest.fixture
def limit_agents(agents, monkeypatch):
    import claude_client
    home = agents.parent
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / "claude-root")
    monkeypatch.setattr(srv, "CLAUDE_LIMIT", {})
    monkeypatch.setattr(srv, "CLAUDE_RUNS", claude_client.Runs(binary=[sys.executable, str(HERE / "fake_claude_headless.py")],
                        env=dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / "claude-root"))))
    monkeypatch.setenv("FAKE_CODEX_STORE", str(home / "codex.json"))
    monkeypatch.setattr(srv, "SERVER_PORT", 1)
    yield agents
    srv.CLAUDE_RUNS.close()


@pytest.mark.parametrize("agent,model", [("claude", "haiku"), ("codex", "gpt-x"), ("opencode", "zai-coding-plan/glm-5.3")])
def test_limit_wait_resumes_the_exact_session_once(limit_agents, monkeypatch, agent, model):
    task = srv.task_put({"cwd": str(limit_agents), "brief": "x"})["id"]
    before = time.time()
    srv.start_run(task, agent, "wait-limit", model=model)
    (old,) = wait_runs(task, 1)
    wait = srv.open_waits(srv.thread_read(task))[old["id"]]
    assert old["status"] == "waiting" and old["error"] is None
    assert before + 3659 <= wait["until"] <= time.time() + 3660
    assert {k: wait[k] for k in ("kind", "agent", "model", "type")} == {
        "kind": "wait", "agent": agent, "model": model, "type": "five_hour"}
    assert srv.run_public(old)["wait"]["until"] == wait["until"]
    assert any(e["kind"] == "reply" and e["status"] == "waiting" for e in srv.thread_read(task))
    # A newer matching session must not become the destination of this wait.
    newer = srv.start_run(task, agent, "separate session", model=model, continue_run=False)
    wait_runs(task, 2)
    assert newer["session"] != old["session"]
    clock = time.time
    monkeypatch.setattr(srv.time, "time", lambda: clock() + 3700)
    srv.fire_wait(task, old["id"])
    srv.fire_wait(task, old["id"])
    resumed = wait_runs(task, 3)[-1]
    assert resumed["status"] == "done" and resumed["session"] == old["session"]
    assert resumed["model"] == model and resumed["continues"] == old["id"]
    assert resumed["prompt"] == "Continue where you stopped: your usage limit has reset."
    assert [e["how"] for e in srv.thread_read(task) if e["kind"] == "wait_end"] == ["resumed"]


@pytest.mark.parametrize("action,how", [("cancel", "cancelled"), ("handover", "handed"), ("now", "now")])
def test_wait_actions_and_token_scope(limit_agents, http_server, action, how):
    task = srv.task_put({"cwd": str(limit_agents), "brief": "x"})["id"]
    old = srv.start_run(task, "codex", "wait-limit", model="gpt-x")
    wait_runs(task, 1)
    body = json.dumps({"task": task, "run": old["id"], "action": action,
                       "agent": "opencode", "model": "opencode/big-pickle"}).encode()
    url = http_server + "/api/runs/wait"
    assert fetch(url, "POST", {"X-Ember-Run-Token": srv.RUN_TOKEN, "Content-Type": "application/json"}, body)[0] == 401
    assert fetch(url, "POST", TOK, body)[0] == 200
    srv.fire_wait(task, old["id"])
    runs = wait_runs(task, 1 if action == "cancel" else 2)
    assert len(runs) == (1 if action == "cancel" else 2)
    if action == "handover":
        assert runs[-1]["agent"] == "opencode" and runs[-1]["model"] == "opencode/big-pickle"
        assert runs[-1]["prompt"] == "Continue the work Codex could not finish (its usage limit was reached)."
        assert "Codex is waiting for its usage limit" in runs[-1]["context"]
        assert "Original brief:\nwait-limit" in runs[-1]["context"]
    elif action == "now":
        assert runs[-1]["continues"] == old["id"] and runs[-1]["session"] == old["session"]
    assert not srv.open_waits(srv.thread_read(task))
    assert [e["how"] for e in srv.thread_read(task) if e["kind"] == "wait_end"] == [how]


def test_wait_restored_after_restart_and_closed_wait_ignored(limit_agents, monkeypatch):
    opened, closed = [srv.task_put({"cwd": str(limit_agents), "brief": x})["id"] for x in ("open", "closed")]
    for task in (opened, closed):
        srv.start_run(task, "codex", "wait-limit", model="gpt-x")
        wait_runs(task, 1)
    old = wait_runs(opened, 1)[0]
    srv.finish_wait(closed, wait_runs(closed, 1)[0]["id"], "cancel")
    with srv.TURNS_LOCK:
        srv.WAIT_TIMERS.pop((opened, old["id"])).cancel()
    srv.CODEX.close()
    monkeypatch.setattr(srv, "CODEX", srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")]))
    restart_ember()
    clock = time.time
    monkeypatch.setattr(srv.time, "time", lambda: clock() + 3700)
    srv.restore_waits()
    assert list(srv.WAIT_TIMERS) == [(opened, old["id"])]
    srv.restore_waits()
    (resumed,) = wait_runs(opened, 1)
    assert resumed["status"] == "done" and resumed["restored"] and resumed["session"] == old["session"]
    assert [e["how"] for e in srv.thread_read(opened) if e["kind"] == "wait_end"] == ["resumed"]
    assert [e["how"] for e in srv.thread_read(closed) if e["kind"] == "wait_end"] == ["cancelled"]


def test_wait_can_rearm_if_continue_now_hits_the_limit(limit_agents, monkeypatch):
    task = srv.task_put({"cwd": str(limit_agents), "brief": "x"})["id"]
    srv.start_run(task, "codex", "wait-limit", model="gpt-x")
    (first,) = wait_runs(task, 1)
    send = srv.CODEX.send
    with monkeypatch.context() as m:
        # Simulate the provider rejecting the early turn while keeping the real resume path.
        m.setattr(srv.CODEX, "send", lambda sid, text, sandbox=None: send(sid, text + "\nwait-limit", sandbox))
        srv.finish_wait(task, first["id"], "now")
        _, second = wait_runs(task, 2)
    assert second["status"] == "waiting" and second["session"] == first["session"]
    assert list(srv.open_waits(srv.thread_read(task))) == [second["id"]]
    srv.finish_wait(task, first["id"], "now")
    srv.finish_wait(task, second["id"], "now")
    _, _, third = wait_runs(task, 3)
    assert third["status"] == "done" and third["session"] == first["session"]
    assert [e["run"] for e in srv.thread_read(task) if e["kind"] == "wait_end"] == [first["id"], second["id"]]


def test_opencode_without_credit_fails_instead_of_waiting(agents):
    task = srv.task_put({"cwd": str(agents), "brief": "x"})["id"]
    srv.start_run(task, "opencode", "no-credit", model="zai-coding-plan/glm-5.3")
    (r,) = wait_runs(task, 1)
    assert r["status"] == "failed" and r["error"] == "Insufficient balance or no resource package"
    assert "wait" not in kinds(task)


def test_reply_digest_limits_files_commands_and_text():
    steps = [{"kind": "write", "path": f"{i}.py"} for i in range(10)]
    steps += [{"kind": "bash", "text": f"ran command-{i}"} for i in range(4)]
    digest = srv.reply_digest({"agent": "codex", "status": "failed", "error": "x" * 250,
                               "text": "a" * 350, "steps": steps})
    assert "x" * 200 in digest and "x" * 201 not in digest
    assert "7.py and 2 more" in digest and "8.py" not in digest
    assert "command-0" not in digest and "`command-1`" in digest and "`command-3`" in digest
    assert 'Its last words: "' + "a" * 300 + '"' in digest


@pytest.mark.parametrize("size", [60000, 60001])
def test_review_prompt_reports_a_cut_diff(monkeypatch, size):
    loop = {"task": "task", "cwd": ".", "base": "a" * 40, "brief": "work",
            "reviewer": {"agent": "codex"}}
    monkeypatch.setitem(srv.LOOPS, "digest-test", loop)
    monkeypatch.setitem(srv.RUNS, "writer", {})
    monkeypatch.setattr(srv, "git_revision", lambda cwd: "b" * 40)
    monkeypatch.setattr(srv, "git_out", lambda cwd, *args: "a.py" if "--name-only" in args else "x" * size)
    monkeypatch.setattr(srv, "thread_add", lambda *args: None)
    prompts = []
    monkeypatch.setattr(srv, "start_run", lambda task, agent, prompt, **kw: prompts.append(prompt))
    srv.loop_next("digest-test", {"id": "writer", "agent": "codex"})
    assert "x" * 60000 in prompts[0] and "x" * 60001 not in prompts[0]
    note = "(The diff above is cut at 60,000 of 60,001 characters; run git diff yourself for the rest.)"
    assert (note in prompts[0]) == (size > 60000)


def git_repo(path):
    for a in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git"] + a, cwd=path, check=True)
    (path / "app.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=path, check=True)


def test_one_message_to_two_agents_is_two_runs_in_one_thread(agents, http_server):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    code, body = fetch(http_server + "/api/runs", "POST", TOK, json.dumps({"task": t["id"], "text": "hello both",
        "targets": [{"agent": "codex", "model": "gpt-x"}, {"agent": "opencode", "model": "opencode/big-pickle"}]}).encode())
    assert code == 200, body
    runs = wait_runs(t["id"], 2)
    by = {r["agent"]: r for r in runs}
    assert by["codex"]["result"].endswith("hello both") and by["codex"]["where"] == "hosted"
    assert "hello both" in by["opencode"]["result"]
    th = srv.thread_read(t["id"])
    assert th[0]["kind"] == "message" and [x["agent"] for x in th[0]["to"]] == ["codex", "opencode"]
    assert kinds(t["id"]).count("run") == 2 and kinds(t["id"]).count("reply") == 2
    run_e = next(e for e in th if e["kind"] == "run" and e["agent"] == "codex")
    assert "Read-only" in run_e["sent"] and run_e["sent"].endswith("hello both")       # what was sent, exactly
    th_codex = srv.CODEX.read(by["codex"]["session"], turns=False)["thread"]
    assert th_codex["ember"]["sandbox"] == "read-only"                                  # read mode is enforced by Codex
    assert srv.OPENCODE.call("GET", "/session") is not None
    links = {s["provider"] for s in srv.task_get(t["id"])["sessions"]}
    assert links == {"codex", "opencode"}                                               # Activity reads them back
    code, body = fetch(http_server + f"/api/thread?task={t['id']}", headers=TOK)
    assert code == 200 and len(json.loads(body)["runs"]) == 2


def test_thread_wait_ignores_another_tasks_stream_but_hears_a_global_bump(agents):
    a, b = [srv.task_put({"cwd": str(agents), "title": title})["id"] for title in ("A", "B")]
    run = srv.start_run(a, "codex", "please run the checks", model="gpt-x")
    session = run["session"]
    a_seq, b_seq = (srv.thread_view(task)["seq"] for task in (a, b))

    def stream():
        with srv.RUNS_COND:    # the poll has entered its wait before the event is sent
            srv.CODEX._event("item/agentMessage/delta", {"threadId": session, "delta": "Streaming"})
        return srv.thread_view(a, a_seq, wait=1)

    try:
        with ThreadPoolExecutor(max_workers=1) as work:
            with srv.RUNS_COND:
                updated = work.submit(stream)
                start = time.monotonic()
                polled = srv.thread_view(b, b_seq, wait=0.5)
                elapsed = time.monotonic() - start
            assert elapsed >= 0.48 and polled["seq"] == b_seq
            assert updated.result()["runs"][0]["live"] == "Streaming"
            with srv.RUNS_COND:
                bumped = work.submit(srv.runs_bump)
                polled = srv.thread_view(b, b_seq, wait=1)
            bumped.result()
            assert polled["seq"] > b_seq
    finally:
        srv.stop_run(run["id"])


def test_thread_delta_and_reset(agents, http_server):
    task = srv.task_put({"cwd": str(agents)})["id"]
    path = http_server + f"/api/thread?task={task}"

    def get(suffix=""):
        code, body = fetch(path + suffix, headers=TOK)
        assert code == 200
        return json.loads(body)

    first = srv.thread_add(task, {"kind": "message", "text": "first"})
    seq = get()["seq"]
    second = srv.thread_add(task, {"kind": "message", "text": "second"})
    delta = get(f"&since={seq}&have=1")
    assert delta["seq"] > seq
    assert (delta["from"], delta["total"], delta["entries"]) == (1, 2, [second])
    assert get("&have=2")["entries"] == []
    assert get()["entries"] == [first, second]
    assert "total" not in get()
    srv.thread_file(task).write_text(json.dumps(first) + "\n", encoding="utf-8")
    reset = get("&have=2")
    assert (reset["reset"], reset["from"], reset["total"], reset["entries"]) == (True, 0, 1, [first])


def test_step_detail_is_saved_with_the_reply_and_served_by_number(agents, http_server):
    task = srv.task_put({"cwd": str(agents)})["id"]
    run = srv.start_run(task, "codex", "please run the checks", model="gpt-x")
    for _ in range(100):
        asks = srv.run_asks(task)
        if asks:
            break
        time.sleep(0.1)
    assert asks
    srv.CODEX.answer(asks[0]["id"], "accept")
    r = wait_runs(task)[0]
    for _ in range(100):
        reply = next((e for e in srv.thread_read(task) if e["kind"] == "reply"), None)
        if reply:
            break
        time.sleep(0.1)
    assert reply
    step = reply["steps"][0]
    assert step["n"] == 1 and step["has"] is True and "detail" not in step
    assert r["steps"][0] == step
    row = {"n": 1, "detail": "$ make test", "fmt": ""}
    detail_file = srv.APP_DIR / "stepdetail" / f"{run['id']}.jsonl"
    assert json.loads(detail_file.read_text(encoding="utf-8")) == row
    path = http_server + f"/api/run/step?run={run['id']}"
    assert fetch(path + "&n=1")[0] == 401
    code, body = fetch(path + "&n=1", headers=TOK)
    assert code == 200 and json.loads(body) == {"detail": row["detail"], "fmt": ""}
    assert fetch(path + "&n=2", headers=TOK)[0] == 404
    code, body = fetch(http_server + f"/api/task/export?task={task}&format=json", headers=TOK)
    assert code == 200
    export = json.loads(body)
    assert export["runs"][0]["steps"][0]["detail"] == row["detail"]
    exported_reply = next(e for e in export["entries"] if e["kind"] == "reply")
    assert exported_reply["steps"] == export["runs"][0]["steps"]


def test_run_keeps_details_for_300_steps(agents):
    run = {"id": "a" * 12, "steps": []}
    for i in range(300):
        srv.run_step(run, {"kind": "command"}, f"{i:03d}" + "x" * 4_997)
    assert all(s["has"] and "detail" not in s for s in run["steps"])
    assert [s["n"] for s in run["steps"]] == list(range(1, 301))
    rows = [json.loads(line) for line in srv.stepdetail_file(run["id"]).read_text(encoding="utf-8").splitlines()]
    assert rows == [{"n": i + 1, "fmt": "", "detail": f"{i:03d}" + "x" * 4_997} for i in range(300)]
    assert srv.stepdetail_read(run["id"], 300)["detail"] == rows[-1]["detail"]


def test_step_detail_refuses_an_invalid_run_id_before_opening_a_file(monkeypatch, http_server):
    def unexpected_open(*args, **kwargs):
        pytest.fail("an invalid run id reached file I/O")

    monkeypatch.setattr(srv.Path, "open", unexpected_open)
    for run in ("%2e%2e%2fother", "abc", "0123456789ag"):
        code, _ = fetch(http_server + f"/api/run/step?run={run}&n=1", headers=TOK)
        assert code in (400, 404)


def test_a_follow_up_continues_the_same_agents_session(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "codex", "first", model="gpt-x")
    wait_runs(t["id"], 1)
    b = srv.start_run(t["id"], "codex", "second", model="gpt-x")
    wait_runs(t["id"], 2)
    assert srv.RUNS[b["id"]]["session"] == srv.RUNS[a["id"]]["session"] and b["continues"] == a["id"]
    assert srv.RUNS[b["id"]]["result"] == "echo: " + srv.RUNS[b["id"]]["sent"]



def test_fresh_target_starts_new_session_with_bounded_handoff(agents, http_server):
    subprocess.run(["git", "init", "-q", str(agents)], check=True)
    (agents / "changed.py").write_text("changed\n")
    t = srv.task_put({"cwd": str(agents), "brief": "Important brief"})
    old = srv.start_run(t["id"], "codex", "first", model="gpt-x")
    wait_runs(t["id"], 1)
    srv.RUNS[old["id"]]["todos"] = [{"content": "Finish task", "status": "pending"}]
    body = {"task": t["id"], "text": "next", "targets": [{"agent": "codex", "model": "gpt-x", "fresh": True}]}
    assert fetch(http_server + "/api/runs", "POST", TOK, json.dumps(body).encode())[0] == 200
    new = wait_runs(t["id"], 2)[-1]
    assert new["session"] != srv.RUNS[old["id"]]["session"] and new["continues"] is None
    assert all(x in new["context"] for x in ("Important brief", "echo:", "changed.py", "Finish task"))
    assert len(new["context"]) <= 15000
    entries = srv.thread_read(t["id"])
    assert next(e for e in entries if e.get("run") == new["id"] and e["kind"] == "run")["fresh"] is True
    assert any(e["kind"] == "note" and "Started a fresh Codex session" in e["text"] for e in entries)
    assert next(e for e in entries if e.get("run") == old["id"] and e["kind"] == "reply")["ctx"] == srv.RUNS[old["id"]]["ctx"]
    srv.thread_add(t["id"], {"kind": "reply", "agent": "codex", "text": "z" * 20000, "status": "done"})
    assert len(srv.handoff_note(t["id"], "codex")) <= 15000


def test_fresh_handoff_keeps_saved_todos_and_last_failure(agents, monkeypatch):
    t = srv.task_put({"cwd": str(agents), "brief": "Investigate"})
    srv.thread_add(t["id"], {"kind": "reply", "run": "gone", "agent": "codex", "status": "failed",
                             "error": "broken", "text": "last words", "todos": [{"content": "Try again"}]})
    monkeypatch.setattr(srv, "git_diff", lambda where: {"git": True, "files": []})
    note = srv.handoff_note(t["id"], "codex")
    assert all(x in note for x in ("Investigate", "Try again", "## Last failure", "broken", "last words"))

def restart_ember():
    """What an Ember restart forgets: every run in memory (the thread log stays)."""
    srv.RUNS.clear()


def test_after_an_ember_restart_a_follow_up_continues_the_same_session(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "first", "to": []})
    a = srv.start_run(t["id"], "codex", "first", model="gpt-x")
    (ra,) = wait_runs(t["id"], 1)
    restart_ember()
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "second", "to": []})
    b = srv.start_run(t["id"], "codex", "second", model="gpt-x")
    (rb,) = wait_runs(t["id"], 1)
    assert rb["session"] == ra["session"] and b["continues"] == a["id"] and srv.RUNS[b["id"]]["restored"]
    assert "first" not in srv.RUNS[b["id"]]["context"]               # the session has it: not sent again
    c = srv.start_run(t["id"], "codex", "third", model="gpt")         # Codex names stay exact
    assert c["continues"] is None
    wait_runs(t["id"], 2)


def test_a_session_codex_lost_starts_fresh_once_with_the_whole_chat(agents, monkeypatch):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "first", "to": []})
    srv.start_run(t["id"], "codex", "first", model="gpt-x")
    (ra,) = wait_runs(t["id"], 1)
    restart_ember()
    srv.CODEX.close()                                                   # a new Codex that never saw the thread
    monkeypatch.setattr(srv, "CODEX", srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")]))
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "second", "to": []})
    b = srv.start_run(t["id"], "codex", "second", model="gpt-x")
    (rb,) = wait_runs(t["id"], 1)
    assert rb["status"] == "done" and rb["session"] != ra["session"]
    assert "You (the person): first" in srv.RUNS[b["id"]]["context"]  # fresh: the conversation so far
    assert any(e["kind"] == "note" and "could not continue" in e["text"] for e in srv.thread_read(t["id"]))


def test_claude_aliases_continue_and_a_gone_transcript_starts_fresh(agents, monkeypatch):
    import claude_client
    home = agents.parent
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / "claude-root")
    monkeypatch.setattr(srv, "CLAUDE_RUNS", claude_client.Runs(binary=[sys.executable, str(HERE / "fake_claude_headless.py")],
                        env=dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / "claude-root"))))
    monkeypatch.setattr(srv, "SERVER_PORT", 1)
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.start_run(t["id"], "claude", "hello", mode="edit")             # the default model: reports claude-fake-1
    (ra,) = wait_runs(t["id"], 1)
    restart_ember()
    b = srv.start_run(t["id"], "claude", "again", model="fake", mode="edit")   # an alias of what it ran
    wait_runs(t["id"], 1)
    assert srv.RUNS[b["id"]]["session"] == ra["session"] and b["continues"] == ra["id"]
    for f in (home / "claude-root" / "projects").rglob(ra["session"] + ".jsonl"):
        f.unlink()                                                      # Claude Code's transcript is gone
    restart_ember()
    c = srv.start_run(t["id"], "claude", "third", model="fake", mode="edit")
    wait_runs(t["id"], 1)
    assert c["continues"] is None and srv.RUNS[c["id"]]["session"] != ra["session"]
    srv.CLAUDE_RUNS.close()


def started(task, agent):
    """The person's running run of `agent`, once it has its agent's handle."""
    for _ in range(100):
        r = next((x for x in srv.RUNS.values() if x["task"] == task and x["agent"] == agent
                  and x["status"] == "running" and not x.get("launching")), None)
        if r and (r.get("turn") or r.get("handle")):
            return r
        time.sleep(0.1)
    raise AssertionError("no running " + agent)


def test_send_now_joins_the_turn_codex_and_claude_are_working_on(agents, monkeypatch):
    """Claude Code's Ctrl+X Ctrl+S in the chat: the message joins the running turn, not the queue."""
    import claude_client
    home = agents.parent
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / "claude-root")
    monkeypatch.setattr(srv, "CLAUDE_RUNS", claude_client.Runs(binary=[sys.executable, str(HERE / "fake_claude_headless.py")],
                        env=dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / "claude-root"))))
    monkeypatch.setattr(srv, "SERVER_PORT", 1)
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    for agent, model in (("codex", "gpt-x"), ("claude", "")):
        srv.send_turns(t["id"], "steer-me please", [{"agent": agent, "model": model, "mode": "edit"}])
        r = started(t["id"], agent)
        assert srv.steer_run(t["id"], "and BANANA") == {"run": r["id"]}
        wait_runs(t["id"])
        assert r["status"] == "done" and "steer-me please + and BANANA" in r["result"], r["result"]
        assert len([x for x in srv.RUNS.values() if x["task"] == t["id"] and x["agent"] == agent]) == 1   # no new turn
        if agent == "codex":
            out = srv.steer_run(t["id"], "too late", agent="codex")    # nothing runs: the next turn instead
            assert out["turns"] and "no agent" in out["why"]
            (late,) = [x for x in wait_runs(t["id"]) if x["prompt"] == "too late"]
            assert late["continues"] == r["id"] and "and BANANA" not in late["context"]   # its session has it
    e = [x for x in srv.thread_read(t["id"]) if x.get("steer")]
    assert [x["text"] for x in e] == ["and BANANA", "and BANANA"] and all(x["kind"] == "message" for x in e)
    srv.CLAUDE_RUNS.close()


def test_an_approval_is_answered_from_its_id_as_text_and_a_stopped_run_asks_no_more(agents, http_server):
    """2026-11-30: Allow on a real Codex approval said "that request is no longer waiting" every time (Codex
    numbers its requests, a data attribute is text); and a run stopped mid-ask kept its card."""
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.start_run(t["id"], "codex", "please run the tests", model="gpt-x")
    r = started(t["id"], "codex")
    asks = []
    for _ in range(100):
        asks = srv.run_asks(t["id"])
        if asks:
            break
        time.sleep(0.1)
    assert asks and isinstance(asks[0]["id"], int) and asks[0]["run"] == r["id"]
    assert srv.pending_id(srv.CODEX, str(asks[0]["id"])) == asks[0]["id"] and srv.pending_id(srv.CODEX, 99) is None
    assert srv.tasks_view()[0]["attention"] == [{"provider": "codex", "id": r["session"], "why": "approval"}]
    code, body = fetch(http_server + "/api/codex/approve", "POST", TOK,
                       json.dumps({"id": str(asks[0]["id"]), "decision": "accept"}).encode())
    assert code == 200, body
    (done,) = [x for x in wait_runs(t["id"]) if x["id"] == r["id"]]
    assert done["status"] == "done" and done["result"].endswith("please run the tests")   # allowed: it ran
    # stopped mid-ask: the card and the attention go with the run
    srv.start_run(t["id"], "codex", "please run the tests again", model="gpt-x")
    r2 = started(t["id"], "codex")
    for _ in range(100):
        if srv.run_asks(t["id"]):
            break
        time.sleep(0.1)
    assert srv.run_asks(t["id"]) and srv.tasks_view()[0]["attention"]
    srv.stop_run(r2["id"])
    wait_runs(t["id"])
    assert srv.run_asks(t["id"]) == [] and srv.tasks_view()[0]["attention"] == []
    code, _ = fetch(http_server + "/api/codex/approve", "POST", TOK,
                    json.dumps({"id": str(asks[0]["id"]), "decision": "accept"}).encode())
    assert code == 409                                               # answered once only, or gone with its run


def test_send_now_to_opencode_waits_for_its_turn(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.send_turns(t["id"], "hello", [{"agent": "opencode"}])
    wait_runs(t["id"], 1)
    out = srv.steer_run(t["id"], "next", agent="opencode")
    assert out["turns"] and "run" not in out
    runs = wait_runs(t["id"], 2)
    assert runs[-1]["agent"] == "opencode" and runs[-1]["prompt"] == "next"
    with pytest.raises(ValueError):
        srv.steer_run(t["id"], "  ")


def fake_graphify(home, monkeypatch):
    """A stand-in for graphify's CLI: each call's folder and argv go to <home>/graphify-ran.txt; a query
    answers one node, an update says it rebuilt. GRAPHIFY_BIN points at it."""
    (home / "bin").mkdir(exist_ok=True)
    ran = home / "graphify-ran.txt"
    py = home / "bin" / "graphify.py"           # Python, run through a .cmd on Windows (no /bin/sh there)
    py.write_text(f"#!{sys.executable}\nimport os, sys\n"
                  f"open({str(ran)!r}, 'a').write(os.getcwd() + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                  "print({'query': 'NODE steer_run() [src=server.py loc=L3708]',\n"
                  "       'update': 'Rebuilt: 10 nodes, 2 edges'}.get(sys.argv[1], ''))\n")
    py.chmod(0o755)
    binary = py
    if os.name == "nt":
        binary = home / "bin" / "graphify.cmd"
        binary.write_text(f'@"{sys.executable}" "{py}" %*\n')
    monkeypatch.setenv("GRAPHIFY_BIN", str(binary))
    return ran


def test_a_fresh_run_gets_embers_map_of_the_folder_and_a_continued_one_does_not(agents):
    """2026-11-30: a run that starts a fresh session gets Ember's own map of the folder (changed files
    and what they touch, or the entry points when clean, and the tests); a run that continues a
    session knows the folder already and gets none."""
    repo = agents / "repo"
    repo.mkdir()
    git_repo(repo)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("from app import x\n")
    for a in (["add", "."], ["commit", "-qm", "tests"]):
        subprocess.run(["git", *a], cwd=repo, check=True)
    clean = srv.task_put({"cwd": str(repo), "brief": "clean"})
    a = srv.start_run(clean["id"], "codex", "first", model="gpt-x")
    wait_runs(clean["id"], 1)
    ctx = srv.RUNS[a["id"]]["context"]
    assert "This folder is clean" in ctx and "- app.py [entry]: tested by tests/test_app.py" in ctx
    assert "Test files (1): tests/test_app.py" in ctx and "graphify" not in ctx
    (repo / "app.py").write_text("x = 2\n")
    dirty = srv.task_put({"cwd": str(repo), "brief": "dirty"})
    b = srv.start_run(dirty["id"], "codex", "first", model="gpt-x")
    wait_runs(dirty["id"], 1)
    ctx = srv.RUNS[b["id"]]["context"]
    assert "This folder has uncommitted changes" in ctx and "- app.py (+1/-1) [entry]: tested by tests/test_app.py" in ctx
    c = srv.start_run(dirty["id"], "codex", "second", model="gpt-x")
    wait_runs(dirty["id"], 2)
    assert srv.RUNS[c["id"]]["continues"] == b["id"] and "Ember's own index" not in srv.RUNS[c["id"]]["context"]
    assert srv.project_map(str(agents / "nowhere")) == ""                 # never a reason not to start


def test_graph_query_asks_the_folders_graph_and_an_edit_run_refreshes_it(agents, monkeypatch):
    """graphify, through Ember (2026-11-30): a bounded query of a folder that has a graph; after a run
    that could edit code, the graph is refreshed off the run's way (`graphify update`, no LLM)."""
    repo = agents / "repo"
    repo.mkdir()
    git_repo(repo)
    (repo / "graphify-out").mkdir()
    (repo / "graphify-out" / "graph.json").write_text("{}")
    ran = fake_graphify(agents.parent, monkeypatch)
    here = str(repo.resolve())                                            # what Ember resolves the folder to
    out = srv.mcp_graph_query({"cwd": str(repo), "question": " who calls steer_run ", "budget": 900})
    assert "NODE steer_run()" in out["answer"]
    assert f"{here} query who calls steer_run --budget 900" in ran.read_text()
    srv.mcp_graph_query({"cwd": str(repo), "question": "x"})
    assert "--budget 1500" in ran.read_text().splitlines()[-1]
    plain = agents / "plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="no graphify graph"):
        srv.mcp_graph_query({"cwd": str(plain), "question": "x"})
    with pytest.raises(ValueError):
        srv.mcp_graph_query({"cwd": str(repo), "question": "  "})
    with pytest.raises(ValueError, match="option"):
        srv.mcp_graph_query({"cwd": str(repo), "question": "--graph /etc/x"})
    monkeypatch.setattr(srv, "graphify_bin", lambda: None)
    with pytest.raises(ValueError, match="not installed"):
        srv.mcp_graph_query({"cwd": str(repo), "question": "x"})
    calls = ran.read_text().count("\n")
    assert calls == 2                                                     # the refusals ran nothing

    binary = os.environ["GRAPHIFY_BIN"]
    monkeypatch.setattr(srv, "graphify_bin", lambda: binary)
    assert srv.graphify_refresh(str(repo)) is False                       # not git-ignored: it would show as edits
    (repo / ".gitignore").write_text("graphify-out/\n")
    (repo / "graphify-out" / "graph.json").write_text(json.dumps({"nodes": [{"label": "runInstallRounds()"}, {"label": "server.py"}]}))
    labels = repo / "graphify-out" / ".graphify_labels.json"
    labels.write_text(json.dumps({"0": "Panes And API Client", "1": "server.py"}))
    assert srv.graphify_refresh(str(repo)) is False                       # a model named it: update would undo that
    labels.write_text(json.dumps({"0": "runInstallRounds", "1": "server.py"}))   # graphify's own hub names
    t = srv.task_put({"cwd": str(repo), "brief": "x"})
    srv.start_run(t["id"], "codex", "change app.py", model="gpt-x", mode="edit")
    wait_runs(t["id"], 1)
    for _ in range(100):                                                  # the refresh is on a thread of its own
        if f"{here} update {here}" in (ran.read_text() if ran.exists() else "") and not srv.GRAPHIFY_REFRESHING:
            break                                                         # the flag clears after the process exits
        time.sleep(0.1)
    assert f"{here} update {here}" in ran.read_text() and not srv.GRAPHIFY_REFRESHING
    srv.start_run(t["id"], "codex", "only read", model="gpt-x", mode="read")    # a read run edits nothing
    wait_runs(t["id"], 2)
    srv.start_run(srv.task_put({"cwd": str(plain), "brief": "no graph"})["id"], "codex", "edit", model="gpt-x", mode="edit")
    time.sleep(0.5)
    assert ran.read_text().count("update") == 1                            # nor does a folder without a graph
    assert srv.graphify_refresh(str(plain)) is False


def test_a_council_answers_independently_then_the_chair_synthesizes(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    out = srv.start_council(t["id"], "which is faster?", [{"agent": "codex", "model": "gpt-x"},
                                                          {"agent": "opencode", "model": ""}],
                            chair={"agent": "codex", "model": "gpt-x"})
    runs = wait_runs(t["id"], 3)
    chair = next(r for r in runs if r["role"] == "chair")
    assert "[A1] Codex · gpt-x" in chair["sent"] and "[A2] OpenCode · default model" in chair["sent"]
    assert all(r["mode"] == "read" for r in runs) and len(out["runs"]) == 2
    members = [r for r in runs if r["role"] == "member"]
    assert all("council" in r["sent"] and r["session"] != chair["session"] for r in members)
    assert {r["agent"] for r in members} == {"codex", "opencode"}
    with pytest.raises(ValueError, match="2 to 4"):
        srv.start_council(t["id"], "q", [{"agent": "codex"}])


def test_pause_holds_the_chair_until_resume(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.set_paused(t["id"], True)
    srv.start_council(t["id"], "q", [{"agent": "codex"}, {"agent": "codex", "model": "gpt-x"}],
                      chair={"agent": "codex"})
    wait_runs(t["id"], 2)
    time.sleep(0.3)
    assert not any(r["role"] == "chair" for r in srv.RUNS.values())
    srv.set_paused(t["id"], False)
    runs = wait_runs(t["id"], 3)
    assert any(r["role"] == "chair" for r in runs)


def test_the_review_loop_reviews_the_exact_revision_relays_once_and_checks(agents, monkeypatch):
    repo = agents / "repo"
    repo.mkdir()
    git_repo(repo)
    t = srv.task_put({"cwd": str(repo), "brief": "x"})
    # the reviewer (fake OpenCode echoes its prompt) asks for a change in its first review only
    seen = []
    real_start = srv.start_run

    def start(task, agent, prompt, **kw):
        seen.append((agent, kw.get("mode"), prompt[:60]))
        return real_start(task, agent, prompt, **kw)
    monkeypatch.setattr(srv, "start_run", start)
    orig_end = srv.run_end

    def end(r, status, result=None, error=None):
        if r.get("role") == "reviewer":
            n = sum(1 for e in srv.thread_read(r["task"]) if e["kind"] == "verdict")
            result = "Looks off.\nVERDICT: changes rename x to count" if n == 0 else "VERDICT: approve"
        return orig_end(r, status, result, error)
    monkeypatch.setattr(srv, "run_end", end)
    srv.start_loop(t["id"], {"agent": "codex", "model": "gpt-x"}, {"agent": "opencode"},
                   "@write app.py: x = 2", check="grep -q 2 app.py", rounds=1)
    end_t = time.time() + 30
    while time.time() < end_t and "check" not in kinds(t["id"]):
        time.sleep(0.2)
    th = srv.thread_read(t["id"])
    k = [e["kind"] for e in th]
    assert k.count("revision") == 2 and k.count("verdict") == 2 and k.count("handoff") == 1, k
    rev1 = next(e for e in th if e["kind"] == "revision")
    assert rev1["files"] == ["app.py"] and rev1["revision"]
    review = next(r for r in srv.RUNS.values() if r.get("role") == "reviewer")
    assert rev1["revision"][:10] in review["sent"] and "-x = 1" in review["sent"]     # that exact diff
    hand = next(e for e in th if e["kind"] == "handoff")
    assert hand["from"] == "opencode" and hand["to"] == "codex" and "rename x to count" in hand["text"]
    check = next(e for e in th if e["kind"] == "check")
    assert check["exit"] == 0 and check["verified"] == "ember"
    assert subprocess.run(["git", "stash", "list"], cwd=repo, capture_output=True, text=True).stdout == ""


def test_every_run_gets_the_tasks_conversation_so_one_thread_is_shared(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "first question", "to": []})
    a = srv.start_run(t["id"], "codex", "first question", model="gpt-x")
    wait_runs(t["id"], 1)
    first = srv.RUNS[a["id"]]
    assert "first question" not in first["context"]                     # the message being sent is the prompt
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "second question", "to": []})
    b = srv.start_run(t["id"], "opencode", "second question")           # a fresh agent: the whole conversation
    wait_runs(t["id"], 2)
    ob = srv.RUNS[b["id"]]
    assert "You (the person): first question" in ob["context"] and "Codex (gpt-x): echo:" in ob["context"]
    assert ob["sent"].startswith(ob["context"]) and ob["sent"].endswith("second question")
    run_e = next(e for e in srv.thread_read(t["id"]) if e.get("run") == b["id"] and e["kind"] == "run")
    assert run_e["context"] == ob["context"]                             # Activity shows what was attached
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "third", "to": []})
    c = srv.start_run(t["id"], "codex", "third", model="gpt-x")         # its own session continues: only what is new
    wait_runs(t["id"], 3)
    oc = srv.RUNS[c["id"]]
    said = oc["context"].split("before this message:\n\n", 1)[1]
    assert oc["continues"] == a["id"] and said.startswith("You (the person): second question\n\nOpenCode: echo:")


def test_a_council_member_sees_what_came_before_the_council_and_the_map_never_another_members_answer(agents):
    """2026-12-01: members used to get the question only. Now each gets the exchange before the council
    and the map of its folder, and never another member's answer (a fast one replies before a slow one
    starts)."""
    repo = agents / "repo"
    repo.mkdir()
    git_repo(repo)
    t = srv.task_put({"cwd": str(repo), "brief": "x"})
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "the first exchange", "to": []})
    srv.send_turns(t["id"], "the first exchange", [{"agent": "codex", "model": "gpt-x"}])
    wait_runs(t["id"], 1)
    srv.start_council(t["id"], "which is faster?", [{"agent": "codex", "model": "gpt-x"}, {"agent": "opencode"}],
                      chair={"agent": "codex", "model": "gpt-x"})
    runs = wait_runs(t["id"], 4)
    members = [r for r in runs if r["role"] == "member"]
    assert len(members) == 2
    for m in members:
        assert "You (the person): the first exchange" in m["context"] and "Codex (gpt-x): echo:" in m["context"]
        assert "This folder is clean" in m["context"] and "- app.py [entry]" in m["context"]
        assert "which is faster?" not in m["context"].split("council the person asked for")[0]   # no member's answer
    chair = next(r for r in runs if r["role"] == "chair")
    assert "[A1]" in chair["sent"] and "[A2]" in chair["sent"]                 # the chair still compares the answers


def test_the_review_loop_skips_the_review_when_the_writer_changed_nothing(agents):
    repo = agents / "repo"
    repo.mkdir()
    git_repo(repo)
    t = srv.task_put({"cwd": str(repo), "brief": "x"})
    srv.start_loop(t["id"], {"agent": "codex", "model": "gpt-x"}, {"agent": "opencode"}, "look only",
                   check="true", rounds=1)
    end_t = time.time() + 20
    while time.time() < end_t and "check" not in kinds(t["id"]):
        time.sleep(0.2)
    th = srv.thread_read(t["id"])
    assert any(e["kind"] == "note" and "changed no files" in e["text"] for e in th)
    assert "verdict" not in kinds(t["id"]) and not any(r.get("role") == "reviewer" for r in srv.RUNS.values())
    assert next(e for e in th if e["kind"] == "check")["exit"] == 0


def test_the_review_loop_reviews_only_the_writers_change_in_a_dirty_checkout(agents, monkeypatch):
    repo = agents / "repo"
    repo.mkdir()
    git_repo(repo)
    (repo / "mine.py").write_text("uncommitted = True\n")               # the person's own work, not committed
    (repo / "app.py").write_text("x = 1  # edited, not committed\n")
    t = srv.task_put({"cwd": str(repo), "brief": "x"})
    orig_end = srv.run_end
    monkeypatch.setattr(srv, "run_end", lambda r, status, result=None, error=None: orig_end(
        r, status, "VERDICT: approve" if r.get("role") == "reviewer" else result, error))
    srv.start_loop(t["id"], {"agent": "codex", "model": "gpt-x"}, {"agent": "opencode"},
                   "@write new.py: y = 2", rounds=1)
    end_t = time.time() + 20
    while time.time() < end_t and "loop_end" not in kinds(t["id"]):
        time.sleep(0.2)
    rev = next(e for e in srv.thread_read(t["id"]) if e["kind"] == "revision")
    assert rev["files"] == ["new.py"], rev
    review = next(r for r in srv.RUNS.values() if r.get("role") == "reviewer")
    assert "+y = 2" in review["sent"] and "uncommitted" not in review["sent"].split("```diff")[1]
    assert (repo / "mine.py").read_text() == "uncommitted = True\n"


def test_mcp_endpoints_use_their_own_token_and_limits(agents, http_server):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    run_tok = {"X-Ember-Run-Token": srv.RUN_TOKEN, "Content-Type": "application/json"}
    code, _ = fetch(http_server + "/api/tasks", headers=run_tok)
    assert code == 401                                                  # nothing else opens with it
    code, body = fetch(http_server + "/api/mcp/run", "POST", run_tok, json.dumps(
        {"agent": "codex", "prompt": "hi from claude", "task": t["id"], "caller": "claude", "wait": 10}).encode())
    assert code == 200, body
    r = json.loads(body)
    assert r["status"] == "done" and r["result"].endswith("hi from claude")
    assert srv.RUNS[r["run"]]["by"] == "claude"
    assert "comes from Claude Code" in srv.RUNS[r["run"]]["sent"]
    # an agent's editing run waits for the person
    code, body = fetch(http_server + "/api/mcp/run", "POST", run_tok, json.dumps(
        {"agent": "codex", "prompt": "edit it", "mode": "edit", "task": t["id"], "caller": "claude"}).encode())
    asked = json.loads(body)
    assert asked["status"] == "asking" and "allow" in asked["note"]
    srv.approve_run(asked["run"])
    wait_runs(t["id"])
    assert srv.RUNS[asked["run"]]["status"] == "done"
    # at most 3 agent runs at once
    for x in list(srv.RUNS.values()):
        x["status"] = "running"
        x["by"] = "claude"
    srv.RUNS["z"] = dict(x, id="z")
    code, body = fetch(http_server + "/api/mcp/run", "POST", run_tok, json.dumps(
        {"agent": "codex", "prompt": "one more", "task": t["id"], "caller": "claude"}).encode())
    assert code == 429 and "at most 3" in body.decode()
    for x in srv.RUNS.values():
        x["status"] = "done"
    # a run from a terminal outside any task gets a task of its own, reused
    code, body = fetch(http_server + "/api/mcp/run", "POST", run_tok, json.dumps(
        {"agent": "codex", "prompt": "from the terminal", "cwd": str(agents), "caller": "claude", "wait": 10}).encode())
    first = srv.RUNS[json.loads(body)["run"]]["task"]
    fetch(http_server + "/api/mcp/run", "POST", run_tok, json.dumps(
        {"agent": "codex", "prompt": "again", "cwd": str(agents), "caller": "claude", "wait": 10}).encode())
    assert sum(1 for x in srv.tasks_load() if x.get("from_terminal") == "claude") == 1 and first != t["id"]


def test_stop_and_bad_requests(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    with pytest.raises(ValueError):
        srv.start_run(t["id"], "nope", "x")
    with pytest.raises(ValueError):
        srv.start_run(t["id"], "codex", "x", mode="write")
    with pytest.raises(ValueError):
        srv.start_run(t["id"], "codex", "  ")
    with pytest.raises(ValueError):
        srv.start_run(t["id"], "codex", "x", model="a b")
    r = srv.start_run(t["id"], "codex", "please run the tests")          # waits on an approval
    time.sleep(0.5)
    assert srv.run_asks(t["id"]) and srv.run_asks(t["id"])[0]["run"] == r["id"]
    srv.stop_run(r["id"])
    assert srv.RUNS[r["id"]]["status"] == "stopped"
    assert kinds(t["id"])[-1] == "reply"


def test_claude_runs_headless_read_only_and_resumes(agents, monkeypatch):
    import claude_client
    home = agents.parent                   # the fake's own home and Claude config: never the person's
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / "claude-root")
    monkeypatch.setattr(srv, "CLAUDE_RUNS", claude_client.Runs(binary=[sys.executable, str(HERE / "fake_claude_headless.py")],
                        env=dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / "claude-root"))))
    monkeypatch.setattr(srv, "SERVER_PORT", 1)
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "claude", "say hi", model="haiku")
    wait_runs(t["id"], 1)
    ra = srv.RUNS[a["id"]]
    assert ra["status"] == "done" and ra["result"] and ra["where"] == "hosted", ra.get("error")
    ran = [json.loads(x) for x in (home / "claude-headless-ran.json").read_text().splitlines()]
    b = srv.start_run(t["id"], "claude", "and again", model="haiku")
    wait_runs(t["id"], 2)
    assert srv.RUNS[b["id"]]["session"] == ra["session"]                  # --resume: the same Claude session
    srv.start_council(t["id"], "VERDICT please", [{"agent": "claude", "model": "haiku"}, {"agent": "codex"}],
                      chair={"agent": "codex"})
    runs = wait_runs(t["id"], 5)
    assert any(r["agent"] == "claude" and r["role"] == "member" and "VERDICT" in (r["result"] or "") for r in runs)
    assert ran and ran[0]["flags"].get("--model") == "haiku"
    srv.CLAUDE_RUNS.close()


def test_a_claude_run_reports_live_usage_and_limits(agents, monkeypatch):
    """Each assistant line carries message.id and usage, and a rate_limit_event line comes before
    the result: the run's context, output and request count are known while it works (run_public's
    ctx), and the account's limits too (limit)."""
    import claude_client
    import fake_claude_headless as fake
    home = agents.parent                   # the fake's own home and Claude config: never the person's
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / "claude-root")
    monkeypatch.setattr(srv, "CLAUDE_RUNS", claude_client.Runs(binary=[sys.executable, str(HERE / "fake_claude_headless.py")],
                        env=dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / "claude-root"))))
    monkeypatch.setattr(srv, "SERVER_PORT", 1)
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "claude", "please read note.txt", model="haiku")
    wait_runs(t["id"], 1)
    pub = srv.run_public(srv.RUNS[a["id"]])
    assert pub["status"] == "done", pub.get("error")
    u = fake.USAGE                         # on every line of a message; the message is counted once
    # the Read, the refused Bash, the reply: three API messages, so three requests
    assert pub["ctx"] == {"context": u["input_tokens"] + u["cache_creation_input_tokens"] + u["cache_read_input_tokens"],
                          "output": 3 * u["output_tokens"], "requests": 3, "window": None}
    assert pub["ctx"]["context"] > 0
    assert pub["limit"] == {"status": "allowed", "type": "five_hour", "resets_at": fake.RESETS_AT}
    srv.CLAUDE_RUNS.close()


def test_a_claude_run_that_hits_the_limit_tells_the_usage_pane(agents, monkeypatch):
    """A claude/limit event that says rejected outlives the run (CLAUDE_LIMIT): official_limits'
    reached, red in the Usage pane with no snapshot of the statusline, until the window resets.
    A later event that says allowed clears it."""
    import claude_client
    home = agents.parent                   # the fake's own home and Claude config: never the person's
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / "claude-root")
    monkeypatch.setattr(srv, "CLAUDE_RUNS", claude_client.Runs(binary=[sys.executable, str(HERE / "fake_claude_headless.py")],
                        env=dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / "claude-root"))))
    monkeypatch.setattr(srv, "SERVER_PORT", 1)
    monkeypatch.setattr(srv, "CLAUDE_LIMIT", {})
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "claude", "limit-hit: the window is full", model="haiku")
    wait_runs(t["id"], 1)
    assert srv.run_public(srv.RUNS[a["id"]])["limit"]["status"] == "rejected"
    o = srv.official_limits()                                  # APP_DIR has no statusline snapshot
    assert o["at"] is None and o["five_hour"] is None and o["seven_day"] is None
    assert o["reached"]["type"] == "five_hour" and o["reached"]["resets_at"] > time.time()
    srv.start_run(t["id"], "claude", "and again, allowed", model="haiku")
    wait_runs(t["id"], 2)
    assert srv.CLAUDE_LIMIT == {} and srv.official_limits() is None
    srv.CLAUDE_RUNS.close()


def test_a_codex_run_reports_live_usage_and_limits(agents):
    """During a turn Codex sends thread/tokenUsage/updated (one per request; inputTokens includes
    the cached ones) and account/rateLimits/updated (no threadId: every run hears it): the run's ctx
    and limit are known while it works, and the same notification refreshes the Usage pane's cache."""
    import fake_codex as fake
    srv._codex_usage.update(t=0, v=None)
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "codex", "hello", model="gpt-x")
    wait_runs(t["id"], 1)
    pub = srv.run_public(srv.RUNS[a["id"]])
    assert pub["status"] == "done", pub.get("error")
    last, rl = fake.TOKEN_USAGE["last"], fake.RATE_LIMITS
    assert pub["ctx"] == {"context": last["inputTokens"],
                          "output": last["outputTokens"] + last["reasoningOutputTokens"],
                          "requests": 1, "window": fake.TOKEN_USAGE["modelContextWindow"]}
    assert pub["limit"] == {"status": "allowed", "type": "five_hour", "resets_at": rl["primary"]["resetsAt"]}
    assert srv._codex_usage["v"]["windows"] == [{"used": 60, "mins": 300, "resets_at": rl["primary"]["resetsAt"]},
                                                 {"used": 20, "mins": 10080, "resets_at": rl["secondary"]["resetsAt"]}]


def test_codex_limit_view_names_the_window_that_matters():
    """Allowed: the most used window; rejected: the full one, whichever it is; other lengths keep their minutes."""
    rl = {"primary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": 1},
          "secondary": {"usedPercent": 80, "windowDurationMins": 10080, "resetsAt": 2}}
    assert srv.codex_limit_view(rl) == {"status": "allowed", "type": "seven_day", "resets_at": 2}
    rl.update(rateLimitReachedType="primary", primary={"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 3})
    assert srv.codex_limit_view(rl) == {"status": "rejected", "type": "five_hour", "resets_at": 3}
    short = srv.codex_limit_view({"primary": {"usedPercent": 10, "windowDurationMins": 120, "resetsAt": 4}})
    assert short["type"] == "120m" and short["status"] == "allowed"


def test_an_opencode_run_reports_live_usage(agents):
    """message.updated carries an assistant message's tokens, and the same message is announced three
    times (zeros at creation, the figures so far, the final ones): one request, the latest figures."""
    import fake_opencode as fake
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "opencode", "hello", model="opencode/big-pickle")
    wait_runs(t["id"], 1)
    pub = srv.run_public(srv.RUNS[a["id"]])
    assert pub["status"] == "done", pub.get("error")
    tk = fake.TOKENS
    assert pub["ctx"] == {"context": tk["input"] + tk["cache"]["read"] + tk["cache"]["write"],
                          "output": tk["output"] + tk["reasoning"], "requests": 1, "window": None}
    assert pub["ctx"]["context"] > 0 and pub["limit"] is None


def fake_claude(agents, monkeypatch):
    """The stream-json stand-in for Claude Code, in the tests' own home and config: never the person's."""
    import claude_client
    home = agents.parent
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / "claude-root")
    monkeypatch.setattr(srv, "CLAUDE_RUNS", claude_client.Runs(binary=[sys.executable, str(HERE / "fake_claude_headless.py")],
                        env=dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / "claude-root"))))
    monkeypatch.setattr(srv, "SERVER_PORT", 1)


def test_a_claude_run_keeps_its_to_do_list_counts_its_thinking_and_knows_a_sub_agents_parent(agents, monkeypatch):
    """Claude Code's TodoWrite tool_use (input.todos) is the run's latest to-do list (run_public's todos); each
    thinking block of the lead's is ≈ 4 characters a token, and never its text (thinking); a sub-agent's
    tool_use carries parent_tool_use_id, kept on its step (parent) so the page nests it under its Task."""
    import fake_claude_headless as fake
    fake_claude(agents, monkeypatch)
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "claude", "todos: plan the work", model="haiku", mode="edit")
    wait_runs(t["id"], 1)
    pub = srv.run_public(srv.RUNS[a["id"]])
    assert pub["status"] == "done", pub.get("error")
    assert pub["todos"] == [{"text": x["content"], "status": x["status"]} for x in fake.TODOS]
    assert pub["thinking"] == len(fake.THINKING) // 4 and fake.THINKING[:20] not in json.dumps(pub)
    todo = next(s for s in pub["steps"] if s["kind"] == "TodoWrite")
    spawn = next(s for s in pub["steps"] if s["kind"] == "Agent")
    (sub,) = [s for s in pub["steps"] if s.get("sub")]
    assert todo["status"] == "completed" and todo["tool"] == "toolu_t"      # a step like any tool call
    assert spawn["tool"] == "toolu_b" and "sub" not in spawn and "parent" not in spawn
    assert {k: v for k, v in sub.items() if k not in ("ts", "n")} == {"kind": "Grep", "text": "Grep: def run_", "status": "started",
                                                           "sub": True, "parent": "toolu_b", "tool": "toolu_s2"}
    reply = next(e for e in srv.thread_read(t["id"]) if e["kind"] == "reply")
    assert next(s for s in reply["steps"] if s.get("sub"))["parent"] == "toolu_b"    # the thread keeps it too
    srv.CLAUDE_RUNS.close()


def test_a_codex_run_keeps_its_plan_and_counts_its_reasoning(agents):
    """Codex's turn/plan/updated (plan[].step; inProgress) is the run's latest to-do list; each completed
    reasoning item is ≈ 4 characters a token of whatever text it carries, never shown, and not a step."""
    import fake_codex as fake
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "codex", "todos: plan the work", model="gpt-x")
    wait_runs(t["id"], 1)
    pub = srv.run_public(srv.RUNS[a["id"]])
    assert pub["status"] == "done", pub.get("error")
    assert pub["todos"] == [{"text": "Read the code", "status": "completed"},
                            {"text": "Edit server.py", "status": "in_progress"}, {"text": "Run the tests", "status": "pending"}]
    assert pub["thinking"] == len(fake.REASONING) // 4 and fake.REASONING[:20] not in pub["result"]
    assert pub["steps"] == []


def test_an_opencode_run_keeps_its_to_do_list(agents):
    """OpenCode's todo.updated (todos[].content) is the run's latest to-do list; a cancelled item stays, said so."""
    import fake_opencode as fake
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "opencode", "todos: plan the work", model="opencode/big-pickle")
    wait_runs(t["id"], 1)
    pub = srv.run_public(srv.RUNS[a["id"]])
    assert pub["status"] == "done", pub.get("error")
    assert pub["todos"] == [{"text": x["content"], "status": x["status"]} for x in fake.TODOS]
    assert pub["todos"][-1]["status"] == "cancelled" and pub["thinking"] is None


def test_to_do_lists_and_reasoning_survive_the_shapes_an_agent_may_send(monkeypatch):
    """run_follow on fixed streams: a TodoWrite input that comes as JSON text is read, and one that is not
    JSON leaves no list; a sub-agent's list is not the agent's; a Codex reasoning item is counted from a text
    summary, from blocks, from its content, as zero tokens with no text at all, and not before it completes."""
    monkeypatch.setattr(srv, "thread_add", lambda *a, **k: None)

    def follow(agent, events):
        events = [dict(e, seq=i + 1) for i, e in enumerate(events)]
        stream = type("Stream", (), {"events_since": lambda self, since, **_: {
            "seq": len(events), "events": [e for e in events if e["seq"] > since]}})()
        monkeypatch.setattr(srv, "codex" if agent == "codex" else "claude_runs", lambda: stream)
        r = {"id": "r1", "task": "0" * 12, "agent": agent, "model": "", "where": None, "mode": "read", "by": "you",
             "status": "running", "started": 100.0, "live": "", "steps": [], "handle": "h", "session": "s",
             "seq0": 0, "cwd": "/x", "result": None, "error": None}
        srv.run_follow(r)
        return r

    def todo(tid, inp, **more):
        return {"method": "claude/tool", "params": dict({"id": tid, "name": "TodoWrite", "brief": "todos", "input": inp}, **more), "t": 1.0}
    done = {"method": "claude/done", "params": {"result": "ok"}, "t": 2.0}
    r = follow("claude", [todo("t1", '{"todos": [{"content": "Read", "status": "completed"}, 7]}'),
                          todo("t9", {"todos": [{"content": "The critic's own plan", "status": "pending"}]}, sub=True),
                          {"method": "claude/thinking", "params": {"chars": 99}, "t": 1.5},
                          {"method": "claude/thinking", "params": {"chars": 2}, "t": 1.6}, done])
    assert r["todos"] == [{"text": "Read", "status": "completed"}]     # JSON text as the input; an item that is no object;
    assert [s["kind"] for s in r["steps"]] == ["TodoWrite", "TodoWrite"]   # a sub-agent's list is not the agent's
    assert r["thinking"] == 24                                           # 99 // 4 + 2 // 4: per block
    assert follow("claude", [todo("t1", "not json"), done])["todos"] == []
    assert follow("claude", [todo("t1", None), done])["todos"] == []

    def reasoning(**item):
        return {"method": "item/completed", "params": {"item": dict({"type": "reasoning", "id": "r"}, **item)}, "t": 1.0}
    r = follow("codex", [
        {"method": "turn/plan/updated", "params": {"plan": [{"step": "right", "status": "pending"}]}, "t": 0.4},
        {"method": "turn/plan/updated", "params": {"turnId": "other", "plan": [{"step": "wrong", "status": "pending"}]}, "t": 0.4},
        {"method": "item/started", "params": {"item": {"type": "reasoning", "id": "r0", "summary": "x" * 400}}, "t": 0.5},
        reasoning(summary="a" * 400),                                      # a text summary: 100 tokens
        reasoning(summary=[{"type": "summary_text", "text": "b" * 200}]),  # blocks: 50
        reasoning(content=[{"type": "reasoning_text", "text": "c" * 40}]), # its content: 10
        reasoning(summary=None),                                           # nothing to read: zero tokens
        {"method": "turn/completed", "params": {"turn": {"items": [{"type": "agentMessage", "text": "done"}]}}, "t": 2.0}])
    assert r["thinking"] == 160 and r["steps"] == []          # the one that never completed counts for nothing
    assert r["todos"] == [{"text": "right", "status": "pending"}]


def test_terminals_get_embers_tools_when_ember_serves(monkeypatch, tmp_path):
    seen = {}

    class FakeTerm:
        def __init__(self, argv, cwd, **kw):
            seen["argv"] = argv
            self.id, self.alive = "t", True
    monkeypatch.setattr(srv, "PosixTerm", FakeTerm)
    monkeypatch.setattr(srv, "WindowsTerm", FakeTerm)
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)
    monkeypatch.setattr(srv, "codex_bin", lambda: "/bin/codex")
    monkeypatch.setattr(srv, "codex_instructions", lambda c: (None, None))
    monkeypatch.setattr(srv, "find_claude", lambda: "/bin/claude")
    monkeypatch.setattr(srv, "ember_prompt_args", lambda: [])
    srv.TERMS.clear()
    try:
        monkeypatch.setattr(srv, "TERM_TOOLS", False)
        srv.start_term("claude", str(tmp_path))
        assert "--mcp-config" not in seen["argv"]                     # tests and imports: nothing written
        monkeypatch.setattr(srv, "TERM_TOOLS", True)
        srv.start_term("claude", str(tmp_path))
        a = seen["argv"]
        cfg = json.loads(srv.Path(a[a.index("--mcp-config") + 1]).read_text())["mcpServers"]["ember"]
        assert cfg["env"]["EMBER_RUN_TOKEN"] == srv.RUN_TOKEN and cfg["env"]["EMBER_CALLER"] == "claude"
        assert cfg["env"]["EMBER_CWD"] == str(tmp_path) and cfg["args"][0].endswith("ember_mcp.py")
        if os.name != "nt":                                              # Windows: ACLs, no mode bits
            assert oct(srv.Path(a[a.index("--mcp-config") + 1]).stat().st_mode & 0o777) == "0o600"   # it holds a token
        srv.start_term("codex", str(tmp_path))
        c = [x for x in seen["argv"] if x.startswith("mcp_servers.ember.")]
        assert any(x.startswith("mcp_servers.ember.env={EMBER_URL = ") for x in c)
        assert "mcp_servers.ember.tool_timeout_sec=330" in c
    finally:
        srv.TERMS.clear()


def test_a_task_terminal_routes_its_runs_to_that_task(monkeypatch, tasks_home, tmp_path):
    """A Claude terminal opened from a task's chat (new, or resuming a linked session)
    carries that task in EMBER_TASK: its runs land in the task's thread, not in the
    folder's "launched from its terminal" task (2026-12-01)."""
    seen = {}

    class FakeTerm:
        def __init__(self, argv, cwd, **kw):
            seen["argv"] = argv
            self.id, self.alive = "t", True
    for k, v in {"PosixTerm": FakeTerm, "WindowsTerm": FakeTerm, "HAS_TERMINAL": True, "APP_DIR": tmp_path,
                 "find_claude": lambda: "/bin/claude", "ember_prompt_args": lambda: [], "TERM_TOOLS": True}.items():
        monkeypatch.setattr(srv, k, v)
    t = srv.task_put({"cwd": str(tasks_home), "brief": "annotate",
                      "link": {"provider": "claude", "id": "sess-1"}})

    def task_env(**kw):
        srv.TERMS.clear()
        srv.start_term(kw.pop("kind", "claude"), str(tasks_home), **kw)
        a = seen["argv"]
        return json.loads(srv.Path(a[a.index("--mcp-config") + 1]).read_text())["mcpServers"]["ember"]["env"]["EMBER_TASK"]
    try:
        assert task_env(task=t["id"]) == t["id"]                           # new chat from the task
        assert task_env(kind="resume", session_id="sess-1") == t["id"]     # resume finds its task
        assert task_env(kind="resume", session_id="other") == ""            # unlinked: folder fallback
        assert task_env() == ""                                             # plain terminal
        with pytest.raises(ValueError):
            task_env(task="000000000000")                                   # no such task
    finally:
        srv.TERMS.clear()


def test_opencode_default_is_a_downloaded_local_model():
    """OpenCode's own default can be a catalogue model that is not downloaded (2026-11-27:
    lmstudio/qwen/qwen3-coder-30b): the run must name a model that is on disk, loaded first."""
    import server

    class Fake:
        def models(self, cwd):
            return {"default": ["zai-coding-plan/glm-5.4", "lmstudio/qwen/qwen3-coder-30b"]}
    have = [{"runtime": "ollama", "id": "qwen2.5:0.5b", "size_bytes": 4e8, "loaded": False},
            {"runtime": "lmstudio", "id": "google/gemma-4-12b", "size_bytes": 7e9, "loaded": False}]
    assert server.opencode_default(Fake(), "/x", have) == "lmstudio/google/gemma-4-12b"     # largest on disk
    have[0]["loaded"] = True
    assert server.opencode_default(Fake(), "/x", have) == "lmstudio/google/gemma-4-12b"     # a loaded 0.5B loses
    assert server.opencode_default(Fake(), "/x", []) == "zai-coding-plan/glm-5.4"           # nothing local


def test_changed_since_keeps_files_written_after_the_last_message(tmp_path):
    """The conversation's change card lists what the last message changed, not earlier work."""
    import os
    import server
    (tmp_path / "old.py").write_text("a")
    (tmp_path / "new.py").write_text("b")
    os.utime(tmp_path / "old.py", (1000, 1000))
    d = {"root": str(tmp_path), "files": [{"path": "old.py"}, {"path": "new.py"}, {"path": "gone.py"}]}
    assert server.changed_since(d, str(tmp_path), 2000) == ["new.py"]


def test_a_follow_up_opencode_message_names_the_chats_last_model(monkeypatch):
    """With no model, OpenCode may fall back to a model that is not downloaded: send the chat's own."""
    import server
    monkeypatch.setattr(server, "lmstudio_unloaded", lambda m: None)
    sent = []

    class Fake:
        def messages(self, sid, cwd):
            return [{"info": {"role": "user", "model": {"providerID": "lmstudio", "modelID": "google/gemma-4-12b"}}},
                    {"info": {"role": "assistant", "providerID": "lmstudio", "modelID": "google/gemma-4-12b"}}]

        def prompt(self, sid, cwd, text, model, system):
            sent.append(model)
    server.opencode_send(Fake(), "s1", "/x", "again", None, None)
    assert sent == ["lmstudio/google/gemma-4-12b"]


def test_agents_in_parallel_each_edit_their_own_copy_and_one_is_applied(agents, http_server):
    repo = agents / "repo"
    repo.mkdir()
    git_repo(repo)
    (repo / "app.py").write_text("x = 2\n")                      # the person's uncommitted change
    (repo / "notes.txt").write_text("mine\n")                    # and a new, untracked file
    t = srv.task_put({"cwd": str(repo), "brief": "x"})
    code, body = fetch(http_server + "/api/council", "POST", TOK, json.dumps({
        "task": t["id"], "mode": "edit", "chair": None, "question": "@write new.py: y = 1",
        "members": [{"agent": "codex", "model": "gpt-x"}, {"agent": "codex", "model": "gpt-y"}]}).encode())
    assert code == 200, body
    runs = wait_runs(t["id"], 2)
    cwds = {r["cwd"] for r in runs}
    assert len(cwds) == 2 and all(srv.Path(c).parent.parts[-2:] == (".claude", "worktrees")
                                  and srv.Path(c).name.startswith("council-") for c in cwds)
    for c in cwds:                                               # each started from the folder as it was
        assert (srv.Path(c) / "app.py").read_text() == "x = 2\n" and (srv.Path(c) / "notes.txt").exists()

    def revs():
        return [e for e in srv.thread_read(t["id"]) if e["kind"] == "revision"]
    end = time.time() + 10
    while len(revs()) < 2 and time.time() < end:                 # the hook runs just after the status
        time.sleep(0.1)
    a, b = revs()
    assert a["files"] == b["files"] == ["new.py"] and not (repo / "new.py").exists()
    msg = next(e for e in srv.thread_read(t["id"]) if e["kind"] == "message")
    assert msg["to"] == "parallel"
    rev = srv.git_revision(str(repo))                            # worktrees never enter the snapshot
    tree = subprocess.run(["git", "ls-tree", "-r", "--name-only", rev], cwd=repo, capture_output=True, text=True).stdout
    assert ".claude/worktrees" not in tree and "notes.txt" in tree
    code, body = fetch(http_server + "/api/worktree/apply", "POST", TOK,
                       json.dumps({"task": t["id"], "run": a["run"]}).encode())
    assert code == 200, body
    assert (repo / "new.py").read_text() == "y = 1" and (repo / "app.py").read_text() == "x = 2\n"
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=repo, capture_output=True, text=True).stdout
    assert staged == ""                                          # the index is untouched
    with pytest.raises(ValueError, match="does not apply"):
        srv.worktree_apply(t["id"], b["run"])                    # new.py exists now: refused, nothing changed
    assert (repo / "new.py").read_text() == "y = 1"
    srv.worktree_discard(t["id"], b["run"])
    assert not srv.Path(b["cwd"]).exists()
    branches = subprocess.run(["git", "branch", "--list", "ember/*"], cwd=repo, capture_output=True, text=True).stdout
    assert srv.Path(b["cwd"]).name not in branches and srv.Path(a["cwd"]).name in branches
    actions = [(e["action"], e["run"]) for e in srv.thread_read(t["id"]) if e["kind"] == "worktree"]
    assert actions == [("applied", a["run"]), ("discarded", b["run"])]
    with pytest.raises(ValueError):
        srv.worktree_apply(t["id"], "nope")


def test_agents_in_parallel_refuse_a_plain_folder_before_recording_anything(agents, http_server):
    plain = agents / "plain"
    plain.mkdir()
    t = srv.task_put({"cwd": str(plain), "brief": "x"})
    code, body = fetch(http_server + "/api/council", "POST", TOK, json.dumps({
        "task": t["id"], "mode": "edit", "question": "q", "members": [{"agent": "codex"}, {"agent": "opencode"}]}).encode())
    assert code == 409 and b"Git repository" in body and not srv.thread_read(t["id"])


def test_apply_refuses_a_folder_that_is_not_an_ember_worktree(agents):
    repo = agents / "repo2"
    repo.mkdir()
    git_repo(repo)
    t = srv.task_put({"cwd": str(repo), "brief": "x"})
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    srv.thread_add(t["id"], {"kind": "revision", "council": "abc", "run": "r9", "revision": head, "base": head,
                             "cwd": str(repo), "files": []})          # a forged entry pointing at the main folder
    with pytest.raises(ValueError, match="not a worktree Ember made"):
        srv.worktree_discard(t["id"], "r9")
    assert repo.exists()


def test_todo_list_preserves_text_and_only_accepts_known_statuses():
    text = "long plan " * 30
    assert srv.todo_list([{"step": text, "status": "inProgress"},
                          {"step": "invalid", "status": "unknown"},
                          {"step": "missing"}], "step", {"inProgress": "in_progress"}) == [
                              {"text": text, "status": "in_progress"}]
