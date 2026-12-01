"""The task sidebar's Claude Code row lists the subagents Claude started in the task's
Claude sessions, with the task each was given (task_subagents, GET /api/task/subagents).

Run:  python3 -m pytest -q tests/test_task_subagents.py
"""
import json
import os
import re
import time

from test_server import (srv, fetch, http_server, plan_project, tasks_home,  # noqa: F401 (fixtures)
                         write_session, rec_user, rec_assistant)

TOK = {"X-Devtools-Token": "a" * 48}


def claude_session_with_subagents(root, cwd, sid):
    d = root / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    write_session(d / f"{sid}.jsonl", [rec_user("go"), rec_assistant([{"type": "text", "text": "ok"}])])
    sub = d / sid / "subagents"
    tool = {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a"}}
    write_session(sub / "agent-old.jsonl", [rec_user("map it", sidechain=True),
                                            rec_assistant([tool], sidechain=True, ts="2026-07-28T10:01:05.000Z")])
    (sub / "agent-old.meta.json").write_text(json.dumps({"agentType": "librarian", "description": "Map the literature",
                                                         "toolUseId": "toolu_1"}))
    write_session(sub / "agent-stop.jsonl", [rec_user("x", sidechain=True)])
    (sub / "agent-stop.meta.json").write_text(json.dumps({"agentType": "Explore", "description": "Find the bug",
                                                          "stoppedByUser": True}))
    write_session(sub / "agent-new.jsonl", [rec_user("y", sidechain=True)])  # no meta: still listed
    old = time.time() - 3600
    for f in ("agent-old.jsonl", "agent-stop.jsonl"):
        os.utime(sub / f, (old, old))
    return d


def test_a_tasks_claude_sessions_list_their_subagents_newest_first(tasks_home, tmp_path, monkeypatch):
    root = tmp_path / "claude-root"
    monkeypatch.setattr(srv, "CLAUDE_ROOT", root)                           # a Claude link records this profile
    d = claude_session_with_subagents(root, tasks_home, "s1")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    assert srv.task_subagents(root, t["id"]) == []                          # no Claude session linked yet
    srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "s1"}})
    subs = srv.task_subagents(root, t["id"])
    assert [s["file"] for s in subs][0] == "agent-new.jsonl"                 # newest first
    by = {s["file"]: s for s in subs}
    assert by["agent-new.jsonl"]["status"] == "running"                      # written in the last 90 s
    assert by["agent-old.jsonl"]["status"] == "done" and by["agent-old.jsonl"]["type"] == "librarian"
    assert by["agent-old.jsonl"]["description"] == "Map the literature" and by["agent-old.jsonl"]["tools"] == 1
    assert by["agent-stop.jsonl"]["status"] == "stopped"
    assert {s["slug"] for s in subs} == {d.name} and {s["session"] for s in subs} == {"s1"}


def test_the_subagents_route_opens_each_one_with_the_existing_subagent_route(tasks_home, http_server, monkeypatch):
    root = srv.Handler.root                                                  # the test server's Claude folder
    monkeypatch.setattr(srv, "CLAUDE_ROOT", root)
    claude_session_with_subagents(root, tasks_home, "s2")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "s2"}})
    code, body = fetch(http_server + f"/api/task/subagents?task={t['id']}", headers=TOK)
    assert code == 200, body
    s = next(x for x in json.loads(body)["subagents"] if x["file"] == "agent-old.jsonl")
    code, body = fetch(http_server + f"/api/subagent?project={s['slug']}&session={s['session']}&agent={s['file']}",
                       headers=TOK)
    assert code == 200, body
    code, _ = fetch(http_server + "/api/task/subagents?task=nope", headers=TOK)
    assert code == 404                                                       # GET routes: ValueError is 404
