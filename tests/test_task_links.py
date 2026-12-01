"""Task links stay distinct across agents, profiles, folders and restarts.

Run:  python3 -m pytest -q tests/test_task_links.py
A task keeps each session as (provider, profile root, id). These tests pin
that identity: the same id under another provider or another profile is
another session, linking is idempotent, the task's folder never moves, and
tasks.json survives a restart, corruption and concurrent writes.
Every test goes through `tasks_home`, so nothing touches the real tasks.json.
"""
import json
import re
import threading
import urllib.parse

import pytest

from test_server import (srv, fetch, http_server, plan_project, tasks_home,  # noqa: F401 (fixtures)
                         rec_user, rec_assistant, write_session)

TOK = {"X-Devtools-Token": "a" * 48}          # the token http_server sets


def links(t):
    return [(s["provider"], s["root"], s["id"]) for s in t["sessions"]]


def claude_session(root, cwd, sid, said):
    """A Claude Code transcript for `cwd` under profile `root`, ending on `said`."""
    write_session(root / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{sid}.jsonl", [
        {**rec_user("go on"), "cwd": str(cwd)},
        rec_assistant([{"type": "text", "text": said}])])


def test_the_same_session_id_under_two_providers_is_two_links(tasks_home):
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    srv.task_put({"id": t["id"], "link": {"provider": "codex", "id": "same-id", "root": ""}})
    t = srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "same-id"}})
    assert [(p, i) for p, _, i in links(t)] == [("codex", "same-id"), ("claude", "same-id")]
    assert links(t)[1][1] == str(srv.CLAUDE_ROOT)        # Claude's link carries its profile


def test_the_same_claude_id_under_two_profiles_is_two_links(tasks_home, monkeypatch, tmp_path):
    default, work = tmp_path / ".claude", tmp_path / ".claude-work"
    for r in (default, work):
        (r / "projects").mkdir(parents=True)                         # real profiles have one
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    # explicit roots, as an API caller sends them
    srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "s1", "root": str(default)}})
    t = srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "s1", "root": str(work)}})
    assert links(t) == [("claude", str(default), "s1"), ("claude", str(work), "s1")]
    # implicit roots, as the page sends them: the profile on screen when linked
    monkeypatch.setattr(srv, "CLAUDE_ROOT", default)
    t2 = srv.task_put({"cwd": str(tasks_home), "brief": "y"})
    srv.task_put({"id": t2["id"], "link": {"provider": "claude", "id": "s2"}})
    monkeypatch.setattr(srv, "CLAUDE_ROOT", work)                    # the person switches profile
    t2 = srv.task_put({"id": t2["id"], "link": {"provider": "claude", "id": "s2"}})
    assert links(t2) == [("claude", str(default), "s2"), ("claude", str(work), "s2")]
    assert links(next(x for x in srv.tasks_load() if x["id"] == t["id"])) == links(t)   # untouched


def test_linking_is_idempotent_and_keeps_the_first_link_time(tasks_home):
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    first = srv.task_put({"id": t["id"], "link": {"provider": "codex", "id": "th-1", "root": "/c"}})
    for link in ({"provider": "codex", "id": "th-1", "root": "/c"},
                 {"provider": "claude", "id": "cl-1"},
                 {"provider": "claude", "id": "cl-1", "root": str(srv.CLAUDE_ROOT)}):   # same as implicit
        srv.task_put({"id": t["id"], "link": link})
        srv.task_put({"id": t["id"], "link": link})
    t = next(x for x in srv.tasks_load() if x["id"] == t["id"])
    assert links(t) == [("codex", "/c", "th-1"), ("claude", str(srv.CLAUDE_ROOT), "cl-1")]
    assert t["sessions"][0]["linked"] == first["sessions"][0]["linked"]


def test_linking_sessions_from_another_folder_never_moves_the_task(tasks_home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    root = tmp_path / ".claude"
    claude_session(root, other, "from-other", "I worked in the other folder")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "from-other", "root": str(root)}})
    srv.task_put({"id": t["id"], "link": {"provider": "codex", "id": "th-other", "root": ""}})
    srv.task_put({"id": t["id"], "title": "renamed", "archived": False})
    t = next(x for x in srv.tasks_load() if x["id"] == t["id"])
    assert t["cwd"] == str(tasks_home) and "worktree" not in t
    # its conversation is read in the task's folder, never borrowed from the other one
    assert srv.task_messages(root, "claude", t["cwd"], "from-other") == []


def test_tasks_json_reads_back_identically_after_a_restart(tasks_home, tmp_path):
    work = tmp_path / ".claude-work"
    (work / "projects").mkdir(parents=True)
    a = srv.task_put({"cwd": str(tasks_home), "brief": "first\nwith detail"})
    srv.task_put({"id": a["id"], "link": {"provider": "codex", "id": "th-a", "root": "/codex"}})
    srv.task_put({"id": a["id"], "link": {"provider": "claude", "id": "cl-a", "root": str(work)}})
    b = srv.task_put({"cwd": str(tasks_home), "brief": "second"})
    srv.task_put({"id": b["id"], "link": {"provider": "codex", "id": "th-b", "root": "/codex"}})
    raw = srv.TASKS_FILE.read_bytes()
    before = srv.tasks_load()
    # a restart: nothing about tasks is held in memory, so it is a fresh read of the file
    view = srv.tasks_view()
    assert srv.TASKS_FILE.read_bytes() == raw                        # reading never rewrites
    assert srv.tasks_load() == before == json.loads(raw)["tasks"]
    assert [v["id"] for v in view] == [b["id"], a["id"]]             # newest first, as saved
    assert {v["id"]: links(v) for v in view} == {
        a["id"]: [("codex", "/codex", "th-a"), ("claude", str(work), "cl-a")],
        b["id"]: [("codex", "/codex", "th-b")]}
    assert all(v["cwd"] == str(tasks_home) for v in view)


@pytest.mark.parametrize("bad", [b"{not json", b"", b'{"tasks": null}'])
def test_a_corrupted_tasks_json_reads_as_empty_and_stays_until_the_next_write(tasks_home, bad):
    srv.TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    srv.TASKS_FILE.write_bytes(bad)
    assert srv.tasks_load() == [] and srv.tasks_view() == []
    assert srv.TASKS_FILE.read_bytes() == bad                        # left for the person to inspect
    t = srv.task_put({"cwd": str(tasks_home), "brief": "after"})
    assert [x["id"] for x in srv.tasks_load()] == [t["id"]]


@pytest.mark.parametrize("bad", [b"[]", b"null"])
def test_a_tasks_json_of_the_wrong_shape_reads_as_empty(tasks_home, bad):
    srv.TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    srv.TASKS_FILE.write_bytes(bad)
    assert srv.tasks_load() == []


def test_concurrent_task_puts_all_land(tasks_home):
    t = srv.task_put({"cwd": str(tasks_home), "brief": "shared"})
    n = 8
    gate, errors, made = threading.Barrier(n * 2), [], []

    def run(fn):
        try:
            gate.wait(5)
            fn()
        except Exception as e:                                       # a thread's error is silent otherwise
            errors.append(e)
    jobs = ([lambda i=i: srv.task_put({"id": t["id"], "link": {"provider": "codex", "id": f"th-{i}", "root": ""}})
             for i in range(n)]
            + [lambda i=i: made.append(srv.task_put({"cwd": str(tasks_home), "brief": f"new {i}"})["id"])
               for i in range(n)])
    threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert errors == []
    tasks = {x["id"]: x for x in srv.tasks_load()}
    assert sorted(s["id"] for s in tasks[t["id"]]["sessions"]) == sorted(f"th-{i}" for i in range(n))
    assert set(made) <= set(tasks) and len(tasks) == n + 1


def test_a_handoff_reads_the_claude_session_under_the_profile_it_was_linked_with(
        tasks_home, http_server, monkeypatch, tmp_path):
    default, work = tmp_path / ".claude", tmp_path / ".claude-work"
    (default / "projects").mkdir(parents=True)
    claude_session(work, tasks_home, "work-sess", "Finished the work-profile part.")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "a task begun under the work profile"})
    srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "work-sess", "root": str(work)}})
    monkeypatch.setattr(srv.Handler, "root", work)                   # still on the work profile: fine
    code, body = fetch(http_server + "/api/task/handoff?" + urllib.parse.urlencode({"id": t["id"], "to": "codex"}),
                       headers=TOK)
    assert code == 200 and "Finished the work-profile part." in json.loads(body)["text"]
    monkeypatch.setattr(srv.Handler, "root", default)                # the person switches to default
    monkeypatch.setattr(srv, "CLAUDE_ROOT", default)
    code, body = fetch(http_server + "/api/task/handoff?" + urllib.parse.urlencode({"id": t["id"], "to": "codex"}),
                       headers=TOK)
    assert code == 200 and "Finished the work-profile part." in json.loads(body)["text"]
