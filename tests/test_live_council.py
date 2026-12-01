"""Live: a real council through Ember — Claude Code, Codex, GLM (Z.AI Coding Plan, via OpenCode) and a
local LM Studio model answer one read-only question independently, then Claude chairs. Costs one short
answer on each plan. Off by default.

Run:  EMBER_LIVE=1 python3 -m pytest -q -s tests/test_live_council.py
"""
import json
import os
import time

import pytest

from test_server import srv, plan_project, tasks_home  # noqa: F401 (fixtures)

pytestmark = pytest.mark.skipif(os.environ.get("EMBER_LIVE") != "1", reason="live: set EMBER_LIVE=1")

QUESTION = "In one sentence, no tools: what does `git merge-file -p current base other` print?"
# a real review instead: EMBER_COUNCIL_QUESTION_FILE=<prompt.md> EMBER_COUNCIL_CWD=<repo>


@pytest.fixture
def live(monkeypatch, tasks_home, tmp_path):
    monkeypatch.setattr(srv, "OPENCODE", None)
    monkeypatch.setattr(srv, "CODEX", None)
    monkeypatch.setattr(srv, "THREADS_DIR", tmp_path / "threads")
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    for d in (srv.RUNS, srv.TURNS, srv.COUNCILS):
        d.clear()
    repo = os.environ.get("EMBER_COUNCIL_CWD")
    if repo:                                          # the fixture's temporary home: allow this one folder too
        orig = srv.safe_home_path
        monkeypatch.setattr(srv, "safe_home_path",
                            lambda p, *a, **k: srv.Path(p).resolve() if str(srv.Path(p).resolve()).startswith(repo) else orig(p, *a, **k))
    yield tasks_home
    for c in (srv.OPENCODE, srv.CODEX):
        if c:
            c.close()


def test_a_four_agent_council_answers_and_the_chair_compares(live):
    local = next(m["modelKey"] for m in json.loads(srv.lms_run("ls", "--json").stdout) if m.get("type") == "llm")
    members = [{"agent": "claude", "model": "sonnet"}, {"agent": "codex", "model": ""},
               {"agent": "opencode", "model": "zai-coding-plan/glm-5.3-flash"},
               {"agent": "opencode", "model": "lmstudio/" + local}]
    q = open(os.environ["EMBER_COUNCIL_QUESTION_FILE"]).read() if os.environ.get("EMBER_COUNCIL_QUESTION_FILE") else QUESTION
    t = srv.task_put({"cwd": os.environ.get("EMBER_COUNCIL_CWD") or str(live), "brief": "live council"})
    out = srv.start_council(t["id"], q, members, chair={"agent": "claude", "model": "sonnet"})
    end = time.time() + 2400
    while time.time() < end:
        runs = [r for r in srv.RUNS.values() if r.get("council") == out["council"]]
        if len(runs) == 5 and all(r["status"] not in ("running", "asking") for r in runs):
            break
        time.sleep(2)
    runs = [r for r in srv.RUNS.values() if r.get("council") == out["council"]]
    report = [(r["role"], r["agent"], r["model"] or "default", r["status"], round((r["ended"] or 0) - r["started"], 1),
               (r["result"] or r["error"] or "")[:160].replace("\n", " ")) for r in runs]
    if os.environ.get("EMBER_COUNCIL_OUT"):           # every answer in full, the chair last
        with open(os.environ["EMBER_COUNCIL_OUT"], "w") as f:
            for r in sorted(runs, key=lambda r: r["role"] == "chair"):
                f.write(f"## {r['role']} · {r['agent']} · {r['model'] or 'default'} · {r['status']}\n\n{r['result'] or r['error']}\n\n")
    print("\n" + "\n".join(" | ".join(map(str, x)) for x in report))
    assert len(runs) == 5, report
    assert all(r["status"] == "done" for r in runs), report
    assert all(r["context"] == srv.COUNCIL_NOTE.format(n=4) or "echo" not in r["context"]
               for r in runs if r["role"] == "member")              # members never see each other
