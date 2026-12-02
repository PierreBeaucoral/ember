"""The workspace design's server side: step times, stored diff comments, your
verdict, Accept output, the export log, decks as slides (LibreOffice) and the
versions of a reviewed output.

Run:  python3 -m pytest -q tests/test_design_api.py
"""
import json
import os
import sys
import time
import types
import urllib.parse

import pytest

from test_server import srv, fetch, http_server, plan_project, tasks_home  # noqa: F401 (fixtures)
from test_runs import agents, wait_runs  # noqa: F401 (fixture)

HERE = srv.Path(__file__).resolve().parent
TOK = {"X-Devtools-Token": "a" * 48, "Content-Type": "application/json"}


@pytest.fixture
def ws(tasks_home, monkeypatch, tmp_path):
    """A task in a plain folder, with threads and Ember's data folder in tmp."""
    monkeypatch.setattr(srv, "THREADS_DIR", tmp_path / "threads")
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "Fix the axis labels"})
    return types.SimpleNamespace(dir=tasks_home, task=t["id"], app=tmp_path / "app")


def post(base, path, body):
    code, out = fetch(base + path, "POST", TOK, json.dumps(body).encode())
    return code, json.loads(out)


def get(base, path):
    return fetch(base + path, headers=TOK)


def until(fn, timeout=10):
    """fn()'s first truthy value: a run's end hooks (thread reply, versions) run
    just after its status changes, so wait_runs alone can return before them."""
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


# ---------------------------------------------------------------- 1. step times

class _Stream:
    """Deliver one event per wake so tool and result can land in different polls."""

    def __init__(self, events):
        self.events = [dict(e, seq=i + 1) for i, e in enumerate(events)]

    def events_since(self, since, **_):
        return {"seq": min(since + 1, len(self.events)), "events": self.events[since:since + 1]}


def _run(agent):
    return {"id": "1" * 12, "task": "0" * 12, "agent": agent, "model": "", "where": None, "mode": "read",
            "by": "you", "status": "running", "started": 100.0, "live": "", "steps": [], "handle": "h",
            "session": "s", "seq0": 0, "cwd": "/x", "result": None, "error": None}


def test_claude_steps_get_a_start_and_a_done_time(monkeypatch):
    monkeypatch.setattr(srv, "thread_add", lambda *a, **k: None)
    monkeypatch.setattr(srv, "CLAUDE_RUNS", _Stream([
        {"method": "claude/tool", "params": {"id": "t1", "name": "Bash", "brief": "ls"}, "t": 101.0},
        {"method": "claude/tool_result", "params": {"id": "t1", "ok": True}, "t": 103.5},
        {"method": "claude/done", "params": {"result": "ok"}, "t": 104.0}]))
    r = _run("claude")
    srv.run_follow(r)
    assert r["steps"] == [{"kind": "Bash", "text": "Bash: ls", "status": "completed", "tool": "t1",
                           "ts": 101.0, "done": 103.5, "n": 1}]


def test_opencode_steps_use_its_own_tool_times(monkeypatch):
    monkeypatch.setattr(srv, "thread_add", lambda *a, **k: None)
    monkeypatch.setattr(srv, "opencode_messages", lambda *a, **k: [])
    part = {"type": "tool", "tool": "bash", "state": {"status": "completed", "title": "make test",
                                                       "time": {"start": 200000, "end": 202500}}}
    stream = _Stream([{"method": "message.part.updated", "params": {"part": part}, "t": 300.0},
                      {"method": "session.idle", "params": {}, "t": 301.0}])
    monkeypatch.setattr(srv, "opencode", lambda: stream)
    r = _run("opencode")
    srv.run_follow(r)
    assert (r["steps"][0]["ts"], r["steps"][0]["done"]) == (200.0, 202.5)


def test_claude_steps_keep_an_edits_diff_and_a_commands_output(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)
    monkeypatch.setattr(srv, "thread_add", lambda *a, **k: None)
    monkeypatch.setattr(srv, "CLAUDE_RUNS", _Stream([
        {"method": "claude/tool", "params": {"id": "e1", "name": "Edit", "brief": "a.py",
         "input": {"file_path": "/x/a.py", "old_string": "old", "new_string": "new"}}, "t": 1.0},
        {"method": "claude/tool_result", "params": {"id": "e1", "ok": True, "text": "edited"}, "t": 2.0},
        {"method": "claude/tool", "params": {"id": "b1", "name": "Bash", "brief": "ls", "input": {"command": "ls"}}, "t": 3.0},
        {"method": "claude/tool_result", "params": {"id": "b1", "ok": True, "text": "a.py"}, "t": 4.0},
        {"method": "claude/tool", "params": {"id": "r1", "name": "Read", "brief": "/x/b.py",
         "input": {"file_path": "/x/b.py"}}, "t": 5.0},
        {"method": "claude/tool_result", "params": {"id": "r1", "ok": True, "text": "x" * 50_000}, "t": 6.0},
        {"method": "claude/done", "params": {"result": "ok"}, "t": 7.0}]))
    r = _run("claude")
    srv.run_follow(r)
    e, b, rd = r["steps"]
    assert e["path"] == "/x/a.py" and e["has"] and "detail" not in e
    detail = srv.stepdetail_read(r["id"], e["n"])
    assert detail["fmt"] == "diff" and "-old" in detail["detail"] and "+new" in detail["detail"]
    assert b["has"] and "detail" not in b
    assert srv.stepdetail_read(r["id"], b["n"]) == {"detail": "$ ls\na.py", "fmt": ""}
    assert rd["path"] == "/x/b.py" and "has" not in rd and "detail" not in rd


def test_codex_and_opencode_steps_keep_output_and_diff(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)
    monkeypatch.setattr(srv, "thread_add", lambda *a, **k: None)
    monkeypatch.setattr(srv, "opencode_messages", lambda *a, **k: [])
    part = {"type": "tool", "tool": "edit", "state": {"status": "completed", "title": "a.py",
            "input": {"filePath": "/x/a.py", "oldString": "a", "newString": "b"},
            "metadata": {"diff": "Index: /x/a.py\n@@ -1 +1 @@\n-a\n+b"}, "time": {"start": 1000, "end": 2000}}}
    stream = _Stream([{"method": "message.part.updated", "params": {"part": part}, "t": 3.0},
                      {"method": "session.idle", "params": {}, "t": 4.0}])
    monkeypatch.setattr(srv, "opencode", lambda: stream)
    r = _run("opencode")
    srv.run_follow(r)
    s = r["steps"][0]
    assert s["path"] == "/x/a.py" and s["has"] and "detail" not in s
    detail = srv.stepdetail_read(r["id"], s["n"])
    assert detail["fmt"] == "diff" and detail["detail"].endswith("-a\n+b")

    monkeypatch.setattr(srv, "codex", lambda: _Stream([
        {"method": "item/completed", "params": {"item": {"id": "c1", "type": "commandExecution", "command": "make test",
         "aggregatedOutput": "3 passed", "exitCode": 1, "status": "failed"}}, "t": 1.0},
        {"method": "item/completed", "params": {"item": {"id": "f1", "type": "fileChange", "status": "completed",
         "changes": [{"path": "a.py", "kind": "update", "diff": "@@ -1 +1 @@\n-a\n+b"}]}}, "t": 2.0},
        {"method": "turn/completed", "params": {"turn": {"items": [{"type": "agentMessage", "text": "done"}]}}, "t": 3.0}]))
    r = _run("codex")
    r["id"] = "2" * 12
    srv.run_follow(r)
    c, f = r["steps"]
    assert c["has"] and "detail" not in c
    assert srv.stepdetail_read(r["id"], c["n"]) == {"detail": "$ make test\n3 passed\n[exit 1]", "fmt": ""}
    assert f["text"] == "a.py" and f["paths"] == ["a.py"] and f["has"] and "detail" not in f
    detail = srv.stepdetail_read(r["id"], f["n"])
    assert detail["fmt"] == "diff" and "+b" in detail["detail"]


def test_step_details_are_bounded_per_step_and_per_run(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)
    monkeypatch.setattr(srv, "RUN_DETAIL_BYTES", 16_200)
    r = _run("codex")
    for _ in range(20):
        srv.run_step(r, {}, "x" * 20_000)
    assert [s["n"] for s in r["steps"] if s.get("has")] == [1, 2]
    path = srv.stepdetail_file(r["id"])
    assert path.stat().st_size <= srv.RUN_DETAIL_BYTES
    kept = [json.loads(line)["detail"] for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(kept) == 2 and all(d.startswith("x" * srv.STEP_DETAIL) and d.endswith("[12,000 more characters]") for d in kept)


def test_codex_steps_are_timed_end_to_end(agents, http_server):
    t = srv.task_put({"cwd": str(agents), "brief": "x"})
    srv.start_run(t["id"], "codex", "@write notes.txt: hello", model="gpt-x", mode="edit")
    r = wait_runs(t["id"], 1)[0]
    step = next(s for s in r["steps"] if s["kind"] == "files")
    assert isinstance(step["ts"], float) and step["done"] >= step["ts"]
    reply = until(lambda: next((e for e in srv.thread_read(t["id"]) if e["kind"] == "reply"), None))
    assert reply["steps"][0]["ts"] == step["ts"]          # the thread keeps the times too


# ---------------------------------------------------------------- 2. diff comments

def test_diff_comment_threads_are_stored_and_conflicts_refused(ws, http_server):
    q = f"/api/task/comments?task={ws.task}"
    code, body = get(http_server, q)
    assert code == 200 and json.loads(body) == {"revision": 0, "comments": []}
    code, d = post(http_server, "/api/task/comments", {
        "task": ws.task, "op": "add", "path": "src/plot.py", "line": 12, "side": "new",
        "rev": "abc1234", "text": "label the y axis", "expect_revision": 0})
    assert code == 200 and d["revision"] == 1
    root = d["comments"][0]
    assert {k: root[k] for k in ("path", "line", "side", "rev", "by", "parent", "status", "resolved")} == {
        "path": "src/plot.py", "line": 12, "side": "new", "rev": "abc1234", "by": "you",
        "parent": None, "status": "open", "resolved": None}
    assert d["entry"]["kind"] == "comment" and d["entry"]["open"] == 1
    # a stale write: 409 with the current doc
    code, d2 = post(http_server, "/api/task/comments", {"task": ws.task, "op": "add", "path": "a.py",
                                                         "line": 1, "text": "x", "expect_revision": 0})
    assert code == 409 and d2["revision"] == 1 and len(d2["comments"]) == 1 and d2["error"]
    code, d = post(http_server, "/api/task/comments", {"task": ws.task, "op": "reply", "parent": root["id"],
                                                        "text": "done in e8f31c2", "by": "codex",
                                                        "expect_revision": 1})
    assert code == 200 and d["comments"][1]["parent"] == root["id"] and d["comments"][1]["by"] == "codex"
    # resolving through a reply's id resolves its thread
    code, d = post(http_server, "/api/task/comments", {"task": ws.task, "op": "status",
                                                        "id": d["comments"][1]["id"], "status": "resolved",
                                                        "rev": "e8f31c2"})
    assert code == 200 and d["comments"][0]["status"] == "resolved"
    assert d["comments"][0]["resolved"]["rev"] == "e8f31c2" and d["entry"]["open"] == 0
    kinds = [e["kind"] for e in srv.thread_read(ws.task)]
    assert kinds == ["comment", "comment", "resolved"]
    on_disk = json.loads((ws.app / "diffcomments" / f"{ws.task}.json").read_text())
    assert on_disk["revision"] == 3 and len(on_disk["comments"]) == 2
    code, d = post(http_server, "/api/task/comments", {"task": ws.task, "op": "status",
                                                        "id": root["id"], "status": "resolved"})
    assert code == 200 and d["entry"] is None and d["revision"] == 3     # no change: nothing written


@pytest.mark.parametrize("bad", [
    {"path": "../etc/passwd"}, {"path": "/etc/passwd"}, {"path": "C:/x.py"}, {"path": "a\\b.py"},
    {"path": ""}, {"line": 0}, {"line": "3"}, {"side": "left"}, {"rev": "HEAD; rm"},
    {"text": ""}, {"text": "x" * 20001}, {"by": "mallory"}, {"op": "delete"}, {"task": "../../x"},
    {"task": "0123456789ab"}])
def test_diff_comments_refuse_bad_input(ws, http_server, bad):
    body = dict({"task": ws.task, "op": "add", "path": "a.py", "line": 3, "text": "ok"}, **bad)
    code, d = post(http_server, "/api/task/comments", body)
    assert code == 400, d
    assert srv.thread_read(ws.task) == []


def test_comment_writes_are_serialised_per_task(ws):
    import threading
    errs = []

    def add(i):
        try:
            srv.diffcomments_op(ws.task, {"op": "add", "path": "a.py", "line": i + 1, "text": str(i)})
        except Exception as e:          # noqa: BLE001 (collected for the assert)
            errs.append(e)
    ts = [threading.Thread(target=add, args=(i,)) for i in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    d = srv.diffcomments_read(ws.task)
    assert errs == [] and d["revision"] == 12 and sorted(c["line"] for c in d["comments"]) == list(range(1, 13))


# ---------------------------------------------------------------- 3. your verdict

def test_your_verdict_goes_into_the_thread(ws, http_server):
    code, e = post(http_server, "/api/task/verdict", {"task": ws.task, "verdict": "changes",
                                                      "rev": "e8f31c2", "note": "see comments"})
    assert code == 200 and e["kind"] == "verdict" and e["by"] == "you"
    assert (e["verdict"], e["rev"], e["note"]) == ("changes", "e8f31c2", "see comments")
    assert srv.thread_read(ws.task)[-1]["id"] == e["id"]
    assert post(http_server, "/api/task/verdict", {"task": ws.task, "verdict": "maybe"})[0] == 400
    assert post(http_server, "/api/task/verdict", {"task": "nope", "verdict": "approve"})[0] == 400


# ---------------------------------------------------------------- 4. accept output

def test_accept_output_resolves_every_open_comment(ws, http_server):
    fig = ws.dir / "fig.png"
    fig.write_bytes(b"\x89PNG v1")
    d = srv.review_write(str(fig), [{"type": "point", "x": .1, "y": .1, "text": "a"},
                                    {"type": "point", "x": .2, "y": .2, "text": "b", "status": "wontfix"},
                                    {"type": "point", "x": .3, "y": .3, "text": "c"}], 0)
    code, d2 = post(http_server, "/api/review/accept", {"path": str(fig), "task": ws.task, "expect_revision": 0})
    assert code == 409 and d2["revision"] == 1 and d2["comments"]        # stale: the current review
    code, d2 = post(http_server, "/api/review/accept", {"path": str(fig), "task": ws.task,
                                                        "expect_revision": d["revision"]})
    assert code == 200 and d2["revision"] == 2
    assert [c["status"] for c in d2["comments"]] == ["resolved", "wontfix", "resolved"]
    e = srv.thread_read(ws.task)[-1]
    assert e["kind"] == "accepted" and e["path"] == str(fig) and e["resolved"] == 2
    assert e["review_revision"] == 2 and "revision" not in e      # `revision` means a commit elsewhere
    assert post(http_server, "/api/review/accept", {"path": str(ws.dir / "gone.png")})[0] == 404
    assert post(http_server, "/api/review/accept", {"path": "/etc/hosts"})[0] == 400


# ---------------------------------------------------------------- 5. export log

def test_export_log_as_markdown_and_json(agents, http_server, monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    t = srv.task_put({"cwd": str(agents), "brief": "Fix the axis labels\nand the legend"})
    srv.thread_add(t["id"], {"kind": "message", "from": "you", "text": "go", "to": [{"agent": "codex"}]})
    srv.start_run(t["id"], "codex", "@write notes.txt: hello ```fence```", model="gpt-x", mode="edit")
    wait_runs(t["id"], 1)
    until(lambda: any(e["kind"] == "reply" for e in srv.thread_read(t["id"])))
    srv.task_verdict({"task": t["id"], "verdict": "approve"})
    code, body = get(http_server, f"/api/task/export?task={t['id']}&format=json")
    assert code == 200
    d = json.loads(body)
    assert d["task"]["id"] == t["id"] and [e["kind"] for e in d["entries"]][-1] == "verdict"
    run = d["runs"][0]
    assert run["agent"] == "codex" and run["status"] == "done" and run["sent"].endswith("```fence```")
    assert run["files"] == ["notes.txt"] and run["steps"][0]["ts"]
    req = srv.urllib.request.Request(http_server + f"/api/task/export?task={t['id']}", headers=TOK)
    with srv.urllib.request.urlopen(req, timeout=5) as r:
        md = r.read().decode()
        assert r.headers["Content-Disposition"] == f'attachment; filename="ember-task-{t["id"]}.md"'
        assert r.headers["Content-Type"].startswith("text/markdown")
    assert md.startswith("# Fix the axis labels") and "## Brief" in md and "and the legend" in md
    assert "**verdict**" in md and "Files: notes.txt" in md
    assert "````\n" in md                                  # the prompt's ``` cannot close its block
    assert get(http_server, f"/api/task/export?task={t['id']}&format=pdf")[0] == 400
    assert get(http_server, "/api/task/export?task=0123456789ab")[0] == 404


def test_export_joins_files_and_checks_to_the_run_by_revision(monkeypatch):
    monkeypatch.setattr(srv, "RUNS", {})
    entries = [
        {"kind": "run", "run": "w1", "ts": 10.0, "agent": "codex", "model": "m", "mode": "edit", "by": "you",
         "prompt": "p", "sent": "p", "status": "running"},
        {"kind": "reply", "run": "w1", "ts": 20.0, "status": "done", "text": "ok", "elapsed": 10.0,
         "steps": [{"kind": "files", "text": "a.py, b.py", "ts": 12.0, "done": 13.0}]},
        {"kind": "revision", "run": "w1", "revision": "abc1234", "files": ["a.py", "c.py"]},
        {"kind": "check", "revision": "abc1234", "command": "make test", "exit": 0, "elapsed": 1.5, "output": "ok"},
        {"kind": "check", "revision": "fff0000", "command": "other", "exit": 1},
        {"kind": "run", "run": "r2", "ts": 30.0, "agent": "claude", "status": "running"}]
    w1, r2 = srv.export_runs("0" * 12, entries)
    assert (w1["status"], w1["ended"], w1["result"], w1["revision"]) == ("done", 20.0, "ok", "abc1234")
    assert w1["files"] == ["a.py", "c.py", "b.py"]
    assert [c["command"] for c in w1["checks"]] == ["make test"]
    assert (r2["status"], r2["ended"], r2["checks"]) == ("running", None, [])


# ---------------------------------------------------------------- 6. decks as slides

@pytest.fixture
def soffice(tmp_path, monkeypatch):
    """SOFFICE_BIN -> tests/fake_soffice.py; returns the argv of each run."""
    if os.name == "nt":
        pytest.skip("the stub converter is a shebang script")
    exe = tmp_path / "soffice"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE / "fake_soffice.py"}" "$@"\n')
    exe.chmod(0o755)
    calls = tmp_path / "soffice-calls"
    monkeypatch.setenv("SOFFICE_BIN", str(exe))
    monkeypatch.setenv("FAKE_SOFFICE_LOG", str(calls))
    return lambda: [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else []


def test_a_deck_converts_to_pdf_once_per_revision(plan_project, soffice, monkeypatch, tmp_path, http_server):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    deck = plan_project / "talk.pptx"
    deck.write_bytes(b"slides v1")
    url = http_server + "/api/office/pdf?path=" + urllib.parse.quote(str(deck))
    req = srv.urllib.request.Request(url, headers=TOK)
    with srv.urllib.request.urlopen(req, timeout=10) as r:
        code, pdf = r.status, r.read()
        assert r.headers["Content-Type"] == "application/pdf"
    assert code == 200 and pdf.startswith(b"%PDF-1.4") and pdf.rstrip().endswith(b"%%EOF")
    argv = soffice()[0]
    assert argv[0].startswith("-env:UserInstallation=file://") and "--headless" in argv
    assert argv[argv.index("--convert-to") + 1] == "pdf" and argv[-1] == str(deck)
    assert not srv.Path(argv[argv.index("--outdir") + 1]).exists()         # the work folder is gone
    assert fetch(url, headers=TOK) == (200, pdf) and len(soffice()) == 1     # cached
    assert len(list((tmp_path / "app" / "office-cache").glob("*.pdf"))) == 1
    deck.write_bytes(b"slides v2, longer")                                  # a new revision converts again
    assert fetch(url, headers=TOK)[0] == 200 and len(soffice()) == 2
    assert fetch(url)[0] == 401
    code, body = get(http_server, "/api/office")
    assert code == 200 and json.loads(body) == {"found": True}


def test_deck_conversion_errors(plan_project, soffice, monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    (plan_project / "notes.txt").write_text("x")
    assert srv.office_pdf(str(plan_project / "notes.txt"))[0] == 415
    (plan_project / "secrets.pptx").write_bytes(b"x")
    assert srv.office_pdf(str(plan_project / "secrets.pptx"))[0] == 403
    assert srv.office_pdf(str(plan_project / "missing.pptx"))[0] == 404
    with pytest.raises(ValueError):                         # outside home: the handler's 404
        srv.office_pdf("/etc/deck.pptx")
    (plan_project / "bad.odp").write_bytes(b"BROKEN")
    code, r = srv.office_pdf(str(plan_project / "bad.odp"))
    assert code == 422 and "could not be loaded" in r["error"]
    monkeypatch.setattr(srv, "OFFICE_MAX_BYTES", 3)
    (plan_project / "big.docx").write_bytes(b"0123")
    assert srv.office_pdf(str(plan_project / "big.docx"))[0] == 413


def test_without_libreoffice_the_endpoint_names_the_addon(plan_project, monkeypatch, tmp_path, http_server):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    monkeypatch.setattr(srv, "office_bin", lambda: None)
    deck = plan_project / "talk.pptx"
    deck.write_bytes(b"slides")
    code, body = get(http_server, "/api/office/pdf?path=" + urllib.parse.quote(str(deck)))
    assert code == 503 and json.loads(body)["addon"] == "libreoffice" and "Add-ons" in json.loads(body)["error"]
    assert json.loads(get(http_server, "/api/office")[1]) == {"found": False}
    assert not srv.addon_installed({"kind": "program", "name": "soffice"})


def test_office_bin_order_and_the_shipped_addon(tmp_path, monkeypatch):
    monkeypatch.setenv("SOFFICE_BIN", str(tmp_path / "nope"))
    assert srv.office_bin() is None                         # an override that is not there: not found
    exe = tmp_path / "soffice"
    exe.write_text("")
    monkeypatch.setenv("SOFFICE_BIN", str(exe))
    assert srv.office_bin() == str(exe) and srv.addon_installed({"kind": "program", "name": "soffice"})
    shipped = {a["id"]: a for a in json.loads((HERE.parent / "addons.json").read_text())["addons"]}
    lo = shipped["libreoffice"]
    assert lo["check"] == {"kind": "program", "name": "soffice"}
    assert "brew install --cask libreoffice" in lo["install"]["posix"][0]
    assert lo["install"]["windows"] == ["winget install -e --id TheDocumentFoundation.LibreOffice"]


# ---------------------------------------------------------------- 7. versions

def test_versions_of_a_reviewed_output(agents, http_server, monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    fig = agents / "fig.png"
    fig.write_bytes(b"\x89PNG start")
    t = srv.task_put({"cwd": str(agents), "brief": "x"})             # plain folder: snapshot = start
    fig.write_bytes(b"\x89PNG edited by hand")
    q = f"/api/versions?task={t['id']}&path=" + urllib.parse.quote(str(fig))
    code, body = get(http_server, q)
    vs = json.loads(body)["versions"]
    assert code == 200 and [v["by"] for v in vs] == ["task start"] and vs[0]["size"] == len(b"\x89PNG start")
    srv.start_run(t["id"], "codex", "hello", model="gpt-x", mode="read")    # leaves the figure alone
    wait_runs(t["id"], 1)
    until(lambda: any(e["kind"] == "reply" for e in srv.thread_read(t["id"])))
    time.sleep(0.2)                                                         # its end hooks too
    assert len(json.loads(get(http_server, q)[1])["versions"]) == 1         # the hand edit is not a run's
    srv.start_run(t["id"], "codex", "@write fig.png: v3", model="gpt-x", mode="edit")
    wait_runs(t["id"], 2)
    vs = until(lambda: (lambda v: v if len(v) == 2 else None)(json.loads(get(http_server, q)[1])["versions"]))
    assert [v["by"] for v in vs] == ["task start", "codex"] and vs[1]["run"]
    code, data = get(http_server, f"/api/versions/file?id={vs[1]['id']}&path=" + urllib.parse.quote(str(fig)))
    assert code == 200 and data == b"v3"
    code, data = get(http_server, f"/api/versions/file?id={vs[0]['id']}&path=" + urllib.parse.quote(str(fig)))
    assert data == b"\x89PNG start"
    assert get(http_server, "/api/versions/file?id=../x&path=" + urllib.parse.quote(str(fig)))[0] == 404
    assert get(http_server, "/api/versions/file?id=0123456789ab&path=" + urllib.parse.quote(str(fig)))[0] == 404


def test_versions_are_capped(ws, monkeypatch):
    fig = ws.dir / "plot.svg"
    fig.write_text("<svg/>")
    monkeypatch.setattr(srv, "VERSIONS_MAX", 3)
    srv.versions_track(fig, ws.task)
    for i in range(5):
        fig.write_text(f"<svg>{i}</svg>")
        srv.versions_after_run({"id": f"run{i}", "task": ws.task, "agent": "claude"})
    vs = srv.versions_index(srv.versions_dir(fig))["versions"]
    assert [v["run"] for v in vs] == ["run2", "run3", "run4"]
    assert len(list(srv.versions_dir(fig).glob("*.svg"))) == 3              # dropped copies deleted
    srv.versions_after_run({"id": "other", "task": "f" * 12, "agent": "codex"})   # another task: untouched
    assert len(srv.versions_index(srv.versions_dir(fig))["versions"]) == 3


def test_opening_a_review_in_a_task_starts_its_versions(ws, http_server):
    fig = ws.dir / "chart.png"
    fig.write_bytes(b"\x89PNG")
    code, _ = get(http_server, f"/api/review?task={ws.task}&path=" + urllib.parse.quote(str(fig)))
    assert code == 200 and ws.task in srv.versions_index(srv.versions_dir(fig.resolve()))["tasks"]


def test_a_tracked_output_swapped_for_a_link_or_a_fifo_is_not_copied(ws, tmp_path):
    """Referee 2026-11-27 M2: the run-end hook must not copy through a link (out of $HOME)
    nor block on a FIFO; it skips anything that is not a plain file under $HOME."""
    import tempfile
    import threading
    fig = ws.dir / "plot.svg"
    fig.write_text("<svg/>")
    srv.versions_track(fig, ws.task)
    before = len(srv.versions_index(srv.versions_dir(fig))["versions"])
    outside = srv.Path(tempfile.mkdtemp()) / "secret.txt"                 # not under the test's $HOME
    outside.write_text("SECRET OUTSIDE HOME\n")
    fig.unlink()
    fig.symlink_to(outside)
    srv.versions_after_run({"id": "run-link", "task": ws.task, "agent": "claude"})
    assert len(srv.versions_index(srv.versions_dir(fig))["versions"]) == before
    if hasattr(os, "mkfifo"):
        fig.unlink()
        os.mkfifo(fig)
        t = threading.Thread(target=srv.versions_after_run,
                             args=({"id": "run-fifo", "task": ws.task, "agent": "claude"},), daemon=True)
        t.start()
        t.join(5)
        assert not t.is_alive()                                           # returned, did not block
        assert len(srv.versions_index(srv.versions_dir(fig))["versions"]) == before
