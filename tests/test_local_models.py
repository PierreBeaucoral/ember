"""The Local models screen (desk · p6c, 2026-11-27): the fit advice, and the routes that read and drive
LM Studio through its `lms` CLI (the fake one, tests/fake_lms.py). Nothing is ever downloaded.

Run:  python3 -m pytest -q tests/test_local_models.py
"""
import json
import os
import sys

import pytest

from test_server import srv, fetch, http_server  # noqa: F401 (fixtures)
from test_runs import TOK

GB = 1024 ** 3


def fake_lms_bin(tmp_path):
    """tests/fake_lms.py as a command `lms`: on Windows a .cmd that runs it, as a .py is no program there."""
    py = srv.Path(__file__).resolve().parent / "fake_lms.py"
    if os.name != "nt":
        return str(py)
    cmd = tmp_path / "lms.cmd"
    cmd.write_text(f'@"{sys.executable}" "{py}" %*\n')
    return str(cmd)


def test_fit_thresholds_match_the_approved_advice_on_32_gb():
    mem = 32 * GB
    assert srv.model_fit(6_773_464_929, mem) == "fits"             # gemma-4-12b
    assert srv.model_fit(12_110_000_000, mem) == "fits"            # gpt-oss-20b
    assert srv.model_fit(17_190_000_000, mem) == "tight"           # a 30B coder (MLX 4-bit)
    assert srv.model_fit(18_630_000_000, mem) == "tight"           # the same as GGUF Q4_K_M
    assert srv.model_fit(63_390_000_000, mem) == "too big"         # gpt-oss-120b
    assert srv.model_fit(14 * GB, mem) == "fits" and srv.model_fit(14 * GB + 1, mem) == "tight"
    assert srv.model_fit(20.4 * GB, mem) == "tight" and srv.model_fit(20.5 * GB, mem) == "too big"
    assert srv.model_fit(None, mem) is None and srv.model_fit(GB, None) is None and srv.model_fit(0, mem) is None
    assert srv.model_fit(6 * GB, 16 * GB) == "fits" and srv.model_fit(6.8 * GB, 16 * GB) == "tight"
    assert srv.model_fit(17_190_000_000, 64 * GB) == "fits"


@pytest.fixture
def lms(monkeypatch, tmp_path):
    """The fake `lms` with two downloaded models, one loaded; no Ollama, no real LM Studio port."""
    state = tmp_path / "lms.json"
    state.write_text(json.dumps({"server": True, "loaded": ["google/gemma-4-12b"], "calls": [], "downloaded": [
        {"modelKey": "google/gemma-4-12b", "sizeBytes": 6_773_464_929},
        {"modelKey": "qwen/qwen3-coder-30b", "sizeBytes": 17_190_000_000}]}))
    monkeypatch.setenv("FAKE_LMS_STATE", str(state))
    lms_bin = fake_lms_bin(tmp_path)
    monkeypatch.setattr(srv.opencode_client, "find_lms", lambda: lms_bin)
    monkeypatch.setattr(srv.opencode_client, "_get_json", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_HARDWARE", {"chip": "Apple M2 Pro", "ram": 32 * GB, "unified": True, "gpus": [], "mem": 32 * GB})
    srv.LMS_GET.clear()
    # the 30 s cache of local models: these fake ones must not outlive the test (a later OpenCode
    # start would pick one as its default model and try to load it through a `lms` that is gone)
    monkeypatch.setattr(srv, "_local_models", {"t": 0, "v": []})
    return state


def calls(state):
    return json.loads(state.read_text())["calls"]


def post(url, path, body):
    code, out = fetch(url + path, "POST", TOK, json.dumps(body).encode())
    return code, json.loads(out)


def test_the_screen_lists_hardware_server_loaded_downloaded_and_candidates(lms, http_server):
    code, body = fetch(http_server + "/api/local/models", headers=TOK)
    v = json.loads(body)
    assert code == 200
    assert v["hardware"]["chip"] == "Apple M2 Pro" and v["hardware"]["mem"] == 32 * GB and v["hardware"]["unified"]
    assert v["lmstudio"] == {"installed": True, "running": True, "port": 1234}
    assert [(m["id"], m["identifier"], m["size_bytes"], m["fit"]) for m in v["loaded"]] == \
        [("google/gemma-4-12b", "google/gemma-4-12b", 6_773_464_929, "fits")]          # size joined from ls
    assert {m["id"]: (m["loaded"], m["fit"]) for m in v["downloaded"]} == \
        {"google/gemma-4-12b": (True, "fits"), "qwen/qwen3-coder-30b": (False, "tight")}
    cand = {c["id"]: c for c in v["candidates"]}
    assert cand["openai/gpt-oss-20b"]["fit"] == "fits" and not cand["openai/gpt-oss-20b"]["downloaded"]
    assert cand["openai/gpt-oss-120b"]["fit"] == "too big" and cand["google/gemma-4-12b"]["downloaded"]
    assert v["download"] is None
    assert not any(c[0] == "get" for c in calls(lms))                                  # reading never downloads


def test_server_off_and_on_load_and_unload_go_through_lms(lms, http_server):
    code, v = post(http_server, "/api/local/server", {"on": False})
    assert code == 200 and v["lmstudio"]["running"] is False and ["server", "stop"] in calls(lms)
    code, v = post(http_server, "/api/local/server", {"on": True})
    assert code == 200 and v["lmstudio"] == {"installed": True, "running": True, "port": 1234}
    code, v = post(http_server, "/api/local/load", {"id": "qwen/qwen3-coder-30b"})
    assert code == 200 and {m["id"] for m in v["loaded"]} == {"google/gemma-4-12b", "qwen/qwen3-coder-30b"}
    assert ["load", "qwen/qwen3-coder-30b", "--auto", "-y", "--ttl", "3600"] in calls(lms)
    code, v = post(http_server, "/api/local/unload", {"id": "google/gemma-4-12b"})
    assert code == 200 and [m["id"] for m in v["loaded"]] == ["qwen/qwen3-coder-30b"]
    assert ["unload", "google/gemma-4-12b"] in calls(lms)


def test_ids_are_checked_against_what_lms_lists_never_passed_raw(lms, http_server):
    before = len(calls(lms))
    for path, body in (("/api/local/load", {"id": "--help"}), ("/api/local/load", {"id": "openai/gpt-oss-20b"}),
                       ("/api/local/load", {"id": "google/gemma-4-12b; rm -rf ~"}), ("/api/local/load", {}),
                       ("/api/local/unload", {"id": "qwen/qwen3-coder-30b"}), ("/api/local/unload", {"id": "-a"}),
                       ("/api/local/server", {"on": "yes"})):
        code, v = post(http_server, path, body)
        assert code == 409, (path, body, v)
    done = calls(lms)[before:]
    assert not any(c[0] in ("load", "unload") or c[:2] in (["server", "start"], ["server", "stop"]) for c in done)


def test_lm_studio_refusing_comes_back_as_502_with_why(lms, http_server, monkeypatch):
    monkeypatch.setenv("FAKE_LMS_NO_AUTO", "1")
    st = json.loads(lms.read_text())
    st["downloaded"].append({"modelKey": "missing/model", "sizeBytes": GB})
    lms.write_text(json.dumps(st))
    code, v = post(http_server, "/api/local/load", {"id": "missing/model"})
    assert code == 502 and "could not load missing/model" in v["error"]


def test_without_lms_the_screen_says_not_installed(monkeypatch, http_server):
    monkeypatch.setattr(srv.opencode_client, "find_lms", lambda: None)
    monkeypatch.setattr(srv.opencode_client, "_get_json", lambda *a, **k: None)
    v = json.loads(fetch(http_server + "/api/local/models", headers=TOK)[1])
    assert v["lmstudio"] == {"installed": False, "running": False, "port": None}
    assert v["loaded"] == [] and v["downloaded"] == [] and len(v["candidates"]) == 4
    code, _ = post(http_server, "/api/local/server", {"on": True})
    assert code == 424                                                    # lms not found


def test_the_pickers_get_this_machines_memory(lms, http_server):
    v = json.loads(fetch(http_server + "/api/opencode/local-models", headers=TOK)[1])
    assert v["mem"] == 32 * GB and {m["id"] for m in v["models"]} == {"google/gemma-4-12b", "qwen/qwen3-coder-30b"}
