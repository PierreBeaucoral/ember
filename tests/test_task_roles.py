"""A task as one chat with roles (2026-11-27): the lead, the reviewer and implementers, any agent and
model each; what each run is told of the chat depends on its role; the person's turns answer one at a
time; the lead's own test command. Against the fake Codex and OpenCode.

Run:  python3 -m pytest -q tests/test_task_roles.py
"""
import json

import pytest

from test_server import srv, fetch, http_server, plan_project, tasks_home  # noqa: F401 (fixtures)
from test_runs import agents, wait_runs, kinds, TOK  # noqa: F401 (fixtures)
from test_local_models import fake_lms_bin


def test_roles_default_to_claude_lead_and_codex_reviewer_and_take_any_model(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    assert srv.task_roles(t) == {"lead": {"agent": "claude", "model": ""},
                                 "reviewer": {"agent": "codex", "model": ""}, "implementers": []}
    t = srv.task_put({"id": t["id"], "roles": {"lead": {"agent": "opencode", "model": "zai/glm-4.6"},
                                               "reviewer": {"agent": "claude", "model": "opus"},
                                               "implementers": [{"agent": "opencode", "model": "google/gemini-2.5-pro"},
                                                                {"agent": "codex", "model": "gpt-x"}]},
                      "check": "  pytest -q  "})
    assert t["roles"]["lead"] == {"agent": "opencode", "model": "zai/glm-4.6"}
    assert [x["model"] for x in t["roles"]["implementers"]] == ["google/gemini-2.5-pro", "gpt-x"]
    assert t["check"] == "pytest -q"
    assert next(v for v in srv.tasks_view() if v["id"] == t["id"])["roles"] == t["roles"]
    for bad in ({"lead": {"agent": "gpt"}}, {"lead": {"agent": "codex", "model": "a b"}}, {"implementers": "x"}):
        with pytest.raises(ValueError):
            srv.task_put({"id": t["id"], "roles": bad})


def test_context_depends_on_the_role(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "secret plan", "to": []})
    lead = srv.start_run(t["id"], "codex", "secret plan", model="gpt-x")
    wait_runs(t["id"], 1)
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "next", "to": []})
    you = srv.start_run(t["id"], "opencode", "next")                                # addressed by the person
    impl = srv.start_run(t["id"], "codex", "write f.py", model="other", by="claude")  # asked by the lead
    rev = srv.start_run(t["id"], "codex", "review this diff", model="r", role="reviewer")
    wait_runs(t["id"], 4)
    R = srv.RUNS
    assert "Codex (gpt-x): echo:" in R[you["id"]]["context"]                          # the chat so far
    assert R[impl["id"]]["role"] == "implementer" and R[impl["id"]]["context"] == ""   # the brief only
    assert "summary of at most 10 lines" in R[impl["id"]]["sent"]
    assert R[rev["id"]]["context"] == ""                                               # brief + diff only
    out = srv.start_council(t["id"], "which?", [{"agent": "codex", "model": "c1"}, {"agent": "opencode"}],
                            chair={"agent": "codex", "model": "c1"})
    runs = wait_runs(t["id"], 7)
    members = [r for r in runs if r.get("council") == out["council"] and r["role"] == "member"]
    # 2026-12-01: a member gets the chat before the council (it answered the wrong question without it),
    # never another member's answer: independent answers, the chair compares them
    assert members and all("secret plan" in r["context"] for r in members)
    assert all(o["result"][:60] not in r["context"] for r in members for o in members if o is not r)


def test_two_agents_answer_in_turn_and_the_second_reads_the_first(agents, http_server):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    code, body = fetch(http_server + "/api/runs", "POST", TOK, json.dumps({"task": t["id"], "text": "compare",
        "targets": [{"agent": "codex", "model": "gpt-x"}, {"agent": "opencode"}]}).encode())
    assert code == 200, body
    d = json.loads(body)
    assert len(d["turns"]) == 2 and len(d["runs"]) >= 1      # the fake Codex can end before the reply: both started
    runs = wait_runs(t["id"], 2)
    first, second = sorted(runs, key=lambda r: r["started"])
    assert first["agent"] == "codex" and second["agent"] == "opencode"
    assert second["started"] >= first["ended"]                                         # one after the other
    assert "Codex (gpt-x): echo:" in second["context"] and "You (the person): compare" not in second["context"]
    assert second["sent"].endswith("compare")


def test_a_message_while_a_turn_runs_waits_and_can_be_cancelled(agents, monkeypatch):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    real = srv.run_launch
    monkeypatch.setattr(srv, "run_launch", lambda r: None)                            # the first turn never ends
    srv.send_turns(t["id"], "one", [{"agent": "codex", "model": "gpt-x"}])
    out = srv.send_turns(t["id"], "two", [{"agent": "opencode"}])
    assert out["queued"] == out["turns"] and len(srv.TURNS[t["id"]]) == 1
    srv.turn_cancel(t["id"], out["turns"][0])
    assert srv.TURNS[t["id"]] == [] and kinds(t["id"])[-1] == "unqueued"
    with pytest.raises(ValueError):
        srv.turn_cancel(t["id"], out["turns"][0])
    three = srv.send_turns(t["id"], "three", [{"agent": "opencode"}])
    monkeypatch.setattr(srv, "run_launch", real)
    first = next(r for r in srv.RUNS.values() if r["task"] == t["id"])
    srv.run_end(first, "done", "ok")                                                  # its end starts the next
    runs = wait_runs(t["id"], 2)
    assert {r.get("qturn") for r in runs} >= {three["turns"][0]}


def test_no_target_goes_to_the_lead(agents, http_server):
    t = srv.task_put({"cwd": str(agents), "brief": "x", "roles": {"lead": {"agent": "codex", "model": "gpt-x"}}})
    code, body = fetch(http_server + "/api/runs", "POST", TOK, json.dumps({"task": t["id"], "text": "hi"}).encode())
    assert code == 200, body
    (r,) = wait_runs(t["id"], 1)
    assert (r["agent"], r["model"], r["mode"]) == ("codex", "gpt-x", "edit")


def test_the_catalogue_names_families_and_gives_the_roles(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    assert srv.model_family("opencode", "google/gemini-2.5-pro") == "Gemini"
    assert srv.model_family("opencode", "zai-coding-plan/glm-4.6") == "z.ai"
    assert srv.model_family("opencode", "ollama/qwen", "local") == "local"
    assert srv.model_family("claude", "opus") == "Claude" and srv.model_family("codex", "gpt-x") == "Codex"
    d = srv.mcp_agents(str(agents), t["id"])
    assert d["roles"]["lead"]["agent"] == "claude" and d["check"] == ""
    assert all("family" in a for a in d["agents"])


def test_run_check_runs_only_the_tasks_command(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    with pytest.raises(ValueError):
        srv.mcp_check({"task": t["id"]})
    srv.task_put({"id": t["id"], "check": "echo checked && exit 3"})
    sig = srv.caller_sig(t["id"], "claude")
    out = srv.mcp_check({"task": t["id"], "caller": "claude", "sig": sig, "command": "rm -rf /"})   # its own command only
    assert out["exit"] == 3 and "checked" in out["output"] and out["command"] == "echo checked && exit 3"
    e = srv.thread_read(t["id"])[-1]
    assert e["kind"] == "check" and e["by"] == "claude"


def test_the_zai_coding_plan_is_offered_as_zai_and_runs(agents, monkeypatch):
    """Pierre's Z.AI Coding Plan, connected in OpenCode (`opencode auth login` → Z.AI Coding Plan),
    shows up as z.ai in every role's picker and the @ list, and a run on it goes through OpenCode."""
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"provider": {"zai-coding-plan": {
        "name": "Z.AI Coding Plan", "options": {"baseURL": "https://api.z.ai/api/coding/paas/v4"},
        "models": {"glm-5.3": {"name": "GLM-5.3"}, "glm-5.3-flash": {"name": "GLM-5.3-Flash"}}}}}))
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    zai = [a for a in srv.mcp_agents(str(agents), t["id"])["agents"] if a["family"] == "z.ai"]
    assert {a["model"] for a in zai} == {"zai-coding-plan/glm-5.3", "zai-coding-plan/glm-5.3-flash"}
    assert all(a["agent"] == "opencode" and a["where"] == "hosted" for a in zai)
    srv.task_put({"id": t["id"], "roles": {"implementers": [{"agent": "opencode", "model": "zai-coding-plan/glm-5.3"}]}})
    r = srv.start_run(t["id"], "opencode", "write the summary", model="zai-coding-plan/glm-5.3", by="claude")
    (done,) = wait_runs(t["id"], 1)
    assert done["id"] == r["id"] and done["status"] == "done" and done["where"] == "hosted"
    assert done["role"] == "implementer" and "write the summary" in done["result"]


def test_review_fixes_identity_stop_and_finalizing(agents, monkeypatch):
    """Codex's review (2026-11-27): an MCP caller is never the person; Stop during startup waits for the
    handle; the queue stays busy until the reply is in the thread; only the lead runs the check."""
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    r = srv.mcp_start({"task": t["id"], "agent": "codex", "prompt": "edit it", "mode": "edit", "caller": "you"})
    run = srv.RUNS[r["run"]]
    assert run["by"] == "agent" and run["status"] == "asking" and run["role"] == "implementer"
    srv.stop_run(run["id"])
    # Stop while launching: recorded, applied once run_launch has a handle
    monkeypatch.setattr(srv, "run_launch", lambda r: None)
    s = srv.start_run(t["id"], "codex", "slow start", model="gpt-x")
    srv.stop_run(s["id"])
    assert srv.RUNS[s["id"]]["status"] == "running" and srv.RUNS[s["id"]]["stop_asked"]
    assert srv.person_busy(t["id"])
    # finalizing: busy until the reply is written
    seen = []
    real_add = srv.thread_add
    monkeypatch.setattr(srv, "thread_add", lambda task, e: (seen.append(srv.person_busy(task)), real_add(task, e))[1])
    srv.RUNS[s["id"]].pop("launching", None)
    srv.run_end(srv.RUNS[s["id"]], "stopped")
    assert seen and seen[0] is True and not srv.person_busy(t["id"])
    monkeypatch.setattr(srv, "thread_add", real_add)
    srv.task_put({"id": t["id"], "check": "echo ok"})
    with pytest.raises(ValueError, match="lead"):
        srv.mcp_check({"task": t["id"], "caller": "codex", "sig": srv.caller_sig(t["id"], "codex")})
    with pytest.raises(ValueError, match="prove"):                     # another agent claiming to be the lead
        srv.mcp_check({"task": t["id"], "caller": "claude", "sig": srv.caller_sig(t["id"], "codex")})
    with pytest.raises(ValueError):
        srv.task_put({"id": t["id"], "check": "x" * 501})
    with pytest.raises(ValueError):
        srv.task_put({"id": t["id"], "check": "echo a\nrm -rf ~"})


def test_the_persons_turn_never_continues_a_delegated_session(agents):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    a = srv.start_run(t["id"], "codex", "sub-task", model="gpt-x", by="claude")
    wait_runs(t["id"], 1)
    b = srv.start_run(t["id"], "codex", "my own question", model="gpt-x")
    wait_runs(t["id"], 2)
    assert srv.RUNS[b["id"]]["continues"] is None and srv.RUNS[b["id"]]["session"] != srv.RUNS[a["id"]]["session"]


@pytest.fixture
def lms(agents, monkeypatch, tmp_path):
    """The fake `lms` (tests/fake_lms.py) in place of LM Studio's CLI; its state file."""
    state = tmp_path / "lms.json"
    monkeypatch.setenv("FAKE_LMS_STATE", str(state))
    lms_bin = fake_lms_bin(tmp_path)
    monkeypatch.setattr(srv.opencode_client, "find_lms", lambda: lms_bin)
    monkeypatch.setattr(srv, "lmstudio_status", lambda: {"installed": True, "running": True})
    srv.LMS_GET.clear()
    return state


def test_an_lm_studio_model_is_loaded_before_its_run(agents, lms):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.start_run(t["id"], "opencode", "hello", model="lmstudio/google/gemma-4-12b")
    (r,) = wait_runs(t["id"], 1)
    calls = json.loads(lms.read_text())["calls"]
    assert ["load", "google/gemma-4-12b", "--auto", "-y", "--ttl", "3600"] in calls     # LM Studio's own placement
    assert r["status"] == "done" and "hello" in r["result"] and "Loading" not in r["result"]
    srv.start_run(t["id"], "opencode", "again", model="lmstudio/google/gemma-4-12b")    # loaded now: no second load
    wait_runs(t["id"], 2)
    assert sum(c[0] == "load" for c in json.loads(lms.read_text())["calls"]) == 1


def test_a_model_lm_studio_cannot_load_fails_the_run_with_why(agents, lms):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.start_run(t["id"], "opencode", "hello", model="lmstudio/missing/model")
    (r,) = wait_runs(t["id"], 1)
    assert r["status"] == "failed" and "could not load missing/model" in r["error"]


def test_a_download_goes_through_lm_studio_and_reports_progress(agents, lms, http_server):
    with pytest.raises(ValueError):
        srv.lmstudio_get("--force")
    code, body = fetch(http_server + "/api/local/get", "POST", TOK, json.dumps({"name": "qwen3.5-9b"}).encode())
    assert code == 200, body
    jid = json.loads(body)["id"]
    for _ in range(50):
        j = json.loads(fetch(http_server + f"/api/local/get?id={jid}", headers=TOK)[1])
        if j["status"] != "running":
            break
        srv.time.sleep(0.1)
    assert j["status"] == "done" and "Download completed" in j["output"]
    assert ["get", "qwen3.5-9b", "-y"] in json.loads(lms.read_text())["calls"]   # LM Studio picks the variant


def test_without_bionic_the_load_falls_back_to_lm_studios_own_offload(agents, lms, monkeypatch):
    monkeypatch.setenv("FAKE_LMS_NO_AUTO", "1")
    srv.lmstudio_load("google/gemma-4-12b")
    loads = [c for c in json.loads(lms.read_text())["calls"] if c[0] == "load"]
    assert loads == [["load", "google/gemma-4-12b", "--auto", "-y", "--ttl", "3600"],
                     ["load", "google/gemma-4-12b", "-y", "--ttl", "3600"]]


def test_council_review_fixes_stop_cancels_waiting_turns_and_a_failed_write_never_blocks(agents, monkeypatch):
    """The council's review (2026-11-27): Stop cancels what waits; run_end always releases the queue."""
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    monkeypatch.setattr(srv, "run_launch", lambda r: None)
    srv.send_turns(t["id"], "one", [{"agent": "codex", "model": "gpt-x"}, {"agent": "opencode"}, {"agent": "codex"}])
    assert len(srv.TURNS[t["id"]]) == 2
    srv.turn_cancel(t["id"], "*")
    assert srv.TURNS[t["id"]] == [] and kinds(t["id"]).count("unqueued") == 2
    first = next(r for r in srv.RUNS.values() if r["task"] == t["id"])
    first.pop("launching", None)
    monkeypatch.setattr(srv, "thread_add", lambda task, e: (_ for _ in ()).throw(KeyError("boom")))
    srv.run_end(first, "stopped")
    assert first["status"] == "stopped" and "ending" not in first and not srv.person_busy(t["id"])
