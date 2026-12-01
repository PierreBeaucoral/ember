"""Live: a GLM model from Pierre's Z.AI Coding Plan answers through Ember's own OpenCode, end to end
(the catalogue labels it z.ai; a run asked for by the lead comes back). One short message on the plan.

Off by default. Run:  EMBER_LIVE=1 python3 -m pytest -q tests/test_live_zai.py
Needs: OpenCode with `opencode auth login` → Z.AI Coding Plan.
"""
import os
import shutil
import subprocess
import time

import pytest

from test_server import srv, plan_project, tasks_home  # noqa: F401 (fixtures)

pytestmark = pytest.mark.skipif(os.environ.get("EMBER_LIVE") != "1" or not shutil.which("opencode"),
                                reason="live: set EMBER_LIVE=1, with OpenCode and the Z.AI Coding Plan connected")


def zai_models():
    out = subprocess.run(["opencode", "models", "zai-coding-plan"], capture_output=True, text=True, timeout=90).stdout
    return [x.strip() for x in out.splitlines() if x.strip().startswith("zai-coding-plan/")]


@pytest.fixture
def live(monkeypatch, tasks_home, tmp_path):
    monkeypatch.setattr(srv, "OPENCODE", None)            # Ember starts its own `opencode serve`
    monkeypatch.setattr(srv, "THREADS_DIR", tmp_path / "threads")
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    for d in (srv.RUNS, srv.TURNS):
        d.clear()
    yield tasks_home
    if srv.OPENCODE:
        srv.OPENCODE.close()


def test_glm_answers_through_ember(live):
    models = zai_models()
    assert models, "no zai-coding-plan model: run `opencode auth login` and pick Z.AI Coding Plan"
    model = next((m for m in models if "flash" in m), models[0])
    t = srv.task_put({"cwd": str(live), "brief": "live z.ai check"})
    cat = srv.mcp_agents(str(live), t["id"])["agents"]
    assert any(a["model"] == model and a["family"] == "z.ai" and a["where"] == "hosted" for a in cat), cat
    r = srv.start_run(t["id"], "opencode", "Reply with exactly one word: pong", model=model, by="claude")
    end = time.time() + 180
    while srv.RUNS[r["id"]]["status"] == "running" and time.time() < end:
        time.sleep(1)
    run = srv.RUNS[r["id"]]
    assert run["status"] == "done", (run["status"], run["error"])
    assert "pong" in (run["result"] or "").lower(), run["result"]
