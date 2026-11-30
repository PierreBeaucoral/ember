"""The Desk's docket facts in GET /api/tasks (2026-11-27): a review loop's verdict the person has not
answered, figures redrawn since their pinned comments, and editing runs waiting for Allow.

Run:  python3 -m pytest -q tests/test_desk_docket.py
"""
import json
import os
import time

from test_server import srv  # noqa: F401 (the server module, with its test home)


def test_a_loop_verdict_waits_until_the_person_answers(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "THREADS_DIR", tmp_path / "threads")
    tid = "a1b2c3d4e5f6"
    assert srv.review_ready(tid) is None                                   # no thread yet
    srv.thread_add(tid, {"kind": "verdict", "loop": "L1", "run": "r1", "verdict": "changes", "revision": 2})
    ready = srv.review_ready(tid)
    assert ready["verdict"] == "changes" and ready["run"] == "r1" and ready["revision"] == 2
    srv.thread_add(tid, {"kind": "message", "by": "you", "text": "looking"})   # other entries do not settle it
    assert srv.review_ready(tid)["verdict"] == "changes"
    srv.thread_add(tid, {"kind": "verdict", "by": "you", "verdict": "approve"})
    assert srv.review_ready(tid) is None                                   # answered


def test_a_figure_redrawn_after_its_pins_is_listed_once_hashed():
    import shutil
    top = srv.Path.home() / ".cdl-test-docket"           # reviews live under $HOME (safe_home_path), as in test_server
    shutil.rmtree(top, ignore_errors=True)
    top.mkdir()
    try:
        _redrawn(top)
    finally:
        shutil.rmtree(top, ignore_errors=True)


def _redrawn(tmp_path):
    srv.REDRAWN_CACHE.clear()
    fig = tmp_path / "fig.png"
    fig.write_bytes(b"v1")
    rv = tmp_path / ".review"
    rv.mkdir()
    doc = {"revision": 1, "figure": {"file": "fig.png", "content_hash": srv._sha256(fig)},
           "comments": [{"id": "c1", "text": "label the axis", "status": "open"}]}
    (rv / "fig.png.json").write_text(json.dumps(doc))
    old = time.time() - 60
    os.utime(fig, (old, old))
    os.utime(rv / "fig.png.json", (old + 30, old + 30))   # pinned before the redraw below, on coarse clocks too (Windows)
    assert srv.redrawn_outputs(str(tmp_path), ttl=0) == []                 # unchanged since the pins
    fig.write_bytes(b"v2")                                                 # the agent redraws it
    assert srv.redrawn_outputs(str(tmp_path), ttl=0) == [str(fig)]
    os.utime(fig, (old, old))                                              # touched long ago: not even hashed
    assert srv.redrawn_outputs(str(tmp_path), ttl=0) == []


def test_tasks_view_carries_the_docket_facts_and_asking_runs(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "THREADS_DIR", tmp_path / "threads")
    task = {"id": "0123456789ab", "title": "T", "cwd": str(tmp_path), "sessions": [], "brief": ""}
    monkeypatch.setattr(srv, "tasks_load", lambda: [task])
    monkeypatch.setattr(srv, "RUNS", {"r9": {"id": "r9", "task": "0123456789ab", "agent": "codex", "status": "asking"},
                                      "r8": {"id": "r8", "task": "0123456789ab", "agent": "claude", "status": "done"}})
    srv.REDRAWN_CACHE.clear()
    v = srv.tasks_view()[0]
    assert v["attention"] == [{"provider": "codex", "id": "r9", "why": "allow"}]
    assert v["review_ready"] is None and v["redrawn"] == []
