"""Live: a model downloaded in LM Studio answers through Ember's OpenCode, with Ember loading it first
(LM Studio's server started if needed; `lms load --auto`). Off by default.

Run:  EMBER_LIVE=1 python3 -m pytest -q tests/test_live_local.py      (EMBER_LOCAL_MODEL to pick one)
"""
import json
import os
import time

import pytest

from test_server import srv, plan_project, tasks_home  # noqa: F401 (fixtures)

pytestmark = pytest.mark.skipif(os.environ.get("EMBER_LIVE") != "1" or not srv.opencode_client.find_lms(),
                                reason="live: set EMBER_LIVE=1, with LM Studio and one downloaded model")


@pytest.fixture
def live(monkeypatch, tasks_home, tmp_path):
    monkeypatch.setattr(srv, "OPENCODE", None)
    monkeypatch.setattr(srv, "THREADS_DIR", tmp_path / "threads")
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    for d in (srv.RUNS, srv.TURNS):
        d.clear()
    yield tasks_home
    if srv.OPENCODE:
        srv.OPENCODE.close()


def test_a_local_model_loads_and_answers(live):
    mid = os.environ.get("EMBER_LOCAL_MODEL") or next(
        m["modelKey"] for m in json.loads(srv.lms_run("ls", "--json").stdout) if m.get("type") == "llm")
    t = srv.task_put({"cwd": str(live), "brief": "live local check"})
    r = srv.start_run(t["id"], "opencode", "Reply with exactly one word: pong", model="lmstudio/" + mid)
    end = time.time() + 600
    while srv.RUNS[r["id"]]["status"] == "running" and time.time() < end:
        time.sleep(1)
    run = srv.RUNS[r["id"]]
    assert run["status"] == "done", (run["status"], run["error"])
    assert "pong" in (run["result"] or "").lower(), run["result"]
    assert srv.lmstudio_unloaded("lmstudio/" + mid) is None          # it stays loaded (TTL one hour)
