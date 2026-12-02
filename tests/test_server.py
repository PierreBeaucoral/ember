"""Regression tests for Ember's server.

Run:  python3 -m pytest tests/ -q
Covers the JSONL parsing invariants (usage dedup, tool pairing, sidechains,
compaction), the 5h-block reconstruction, path-safety guards, and the HTTP
auth/CSRF layer against a live server on an ephemeral port.
"""
import base64
import importlib.util
import json
import re
import os
import socket
import sqlite3
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("cdl_server", HERE.parent / "server.py")
srv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(srv)


# ---------------------------------------------------------------- fixtures

def rec_user(text, ts="2026-07-28T10:00:00.000Z", sidechain=False, uuid="u1"):
    return {"type": "user", "isSidechain": sidechain, "uuid": uuid, "timestamp": ts,
            "message": {"role": "user", "content": text}, "cwd": "/Users/x/proj",
            "version": "2.1.219", "gitBranch": "main"}


def rec_assistant(blocks, rid="req_1", ts="2026-07-28T10:00:05.000Z",
                  usage=None, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "requestId": rid,
            "timestamp": ts,
            "message": {"role": "assistant", "model": "claude-fable-5",
                        "content": blocks,
                        "usage": usage or {"input_tokens": 10, "output_tokens": 100,
                                           "cache_read_input_tokens": 1000,
                                           "cache_creation_input_tokens": 200}}}


def rec_tool_result(tool_use_id, content, tur=None, ts="2026-07-28T10:00:10.000Z"):
    r = {"type": "user", "isSidechain": False, "timestamp": ts,
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}]}}
    if tur is not None:
        r["toolUseResult"] = tur
    return r


def write_session(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for r in records:
            f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")


@pytest.fixture()
def session_file(tmp_path):
    f = tmp_path / "proj" / "abc123.jsonl"
    write_session(f, [
        {"type": "queue-operation", "operation": "enqueue"},
        rec_user("hello world"),
        rec_assistant([{"type": "thinking", "thinking": "let me think"}], rid="req_1"),
        # same requestId again (multi-block response) — usage must count ONCE
        rec_assistant([{"type": "text", "text": "the answer"}], rid="req_1"),
        rec_assistant([{"type": "tool_use", "id": "tu_1", "name": "Bash",
                        "input": {"command": "echo hi"}}], rid="req_2",
                      ts="2026-07-28T10:01:00.000Z"),
        rec_tool_result("tu_1", "ignored",
                        tur={"stdout": "hi", "stderr": "warn!", "interrupted": False}),
        rec_assistant([{"type": "tool_use", "id": "tu_2", "name": "Edit",
                        "input": {"file_path": "/a.py", "old_string": "x",
                                  "new_string": "y"}}], rid="req_3",
                      ts="2026-07-28T10:02:00.000Z"),
        rec_tool_result("tu_2", "ok",
                        tur={"filePath": "/a.py", "oldString": "x", "newString": "y",
                             "structuredPatch": [{"oldStart": 1, "oldLines": 1,
                                                  "newStart": 1, "newLines": 1,
                                                  "lines": ["-x", "+y"]}]}),
        rec_user("sidechain msg", sidechain=True),
        "{not valid json",
        {"type": "custom-title", "customTitle": "My Test Session", "leafUuid": "u1"},
    ])
    return f


# ---------------------------------------------------------------- parsing

def test_usage_deduped_by_request(session_file):
    s = srv.parse_session(session_file)
    assert s["totals"]["requests"] == 3          # req_1 counted once, not twice
    assert s["totals"]["output_tokens"] == 300
    assert s["totals"]["peak_context"] == 1210


def test_timeline_kinds_and_title(session_file):
    s = srv.parse_session(session_file)
    kinds = [e["kind"] for e in s["entries"]]
    assert kinds == ["user", "thinking", "assistant", "tool", "tool"]
    assert s["title"] == "My Test Session"       # custom-title wins over first prompt
    assert s["model"] == "claude-fable-5"
    assert s["sidechain_msgs"] == 1              # skipped from the main timeline


def test_context_window_from_the_sessions_statusline(session_file, tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path / "app")
    assert all("context_window" not in p for p in srv.parse_session(session_file)["context_series"])
    st = tmp_path / "app" / "status" / "abc123.json"
    st.parent.mkdir(parents=True)
    st.write_text(json.dumps({"model": {"id": "claude-fable-5[1m]"},
                              "context_window": {"context_window_size": 1000000}}))
    s = srv.parse_session(session_file)
    assert [p.get("context_window") for p in s["context_series"]] == [1000000] * 3
    st.write_text(json.dumps({"model": {"id": "claude-other-5"},
                              "context_window": {"context_window_size": 200000}}))
    assert all("context_window" not in p for p in srv.parse_session(session_file)["context_series"])


def test_tool_result_pairing(session_file):
    s = srv.parse_session(session_file)
    bash = next(e for e in s["entries"] if e["kind"] == "tool" and e["name"] == "Bash")
    assert "hi" in bash["result"] and "[stderr]" in bash["result"]
    edit = next(e for e in s["entries"] if e["kind"] == "tool" and e["name"] == "Edit")
    assert edit["patch"][0]["lines"] == ["-x", "+y"]
    assert edit["file_path"] == "/a.py"


def test_sidechain_included_for_subagents(tmp_path):
    f = tmp_path / "agent.jsonl"
    write_session(f, [rec_user("agent prompt", sidechain=True),
                      rec_assistant([{"type": "text", "text": "done"}], sidechain=True)])
    assert len(srv.parse_session(f)["entries"]) == 0            # main view: skipped
    s = srv.parse_session(f, include_sidechain=True)            # subagent view: kept
    assert [e["kind"] for e in s["entries"]] == ["user", "assistant"]
    assert s["title"] == "agent prompt"


def test_title_falls_back_to_first_prompt(tmp_path):
    f = tmp_path / "s.jsonl"
    write_session(f, [rec_user("first prompt here"),
                      rec_assistant([{"type": "text", "text": "hi"}])])
    assert srv.parse_session(f)["title"] == "first prompt here"


def test_compaction_detected_on_context_drop(tmp_path):
    big = {"input_tokens": 10, "output_tokens": 5,
           "cache_read_input_tokens": 200_000, "cache_creation_input_tokens": 0}
    small = {"input_tokens": 10, "output_tokens": 5,
             "cache_read_input_tokens": 40_000, "cache_creation_input_tokens": 0}
    f = tmp_path / "s.jsonl"
    write_session(f, [
        rec_assistant([{"type": "text", "text": "a"}], rid="r1", usage=big),
        rec_assistant([{"type": "text", "text": "b"}], rid="r2", usage=small,
                      ts="2026-07-28T11:00:00.000Z"),
    ])
    series = srv.parse_session(f)["context_series"]
    assert not series[0].get("compaction") and series[1].get("compaction")


def test_series_points_at_first_entry_of_request(session_file):
    # the context chart jumps to entries[point["entry"]] on click
    s = srv.parse_session(session_file)
    kinds = [(s["entries"][p["entry"]]["kind"]) for p in s["context_series"]]
    assert kinds == ["thinking", "tool", "tool"]
    assert s["entries"][s["context_series"][2]["entry"]]["name"] == "Edit"


def test_malformed_lines_skipped(session_file):
    # the "{not valid json" line must not break anything (implicitly covered
    # above, asserted explicitly here)
    assert srv.parse_session(session_file)["entries"]


# ---------------------------------------------------------------- usage blocks

def rec_attach(att, ts="2026-07-28T10:00:00.500Z"):
    return {"type": "attachment", "isSidechain": False, "timestamp": ts, "attachment": att}


def test_injected_messages_are_not_prompts(tmp_path):
    """Skill bodies, agent reports, commands, hooks, queued prompts and API
    errors each get their own kind; only real prompts stay `user`."""
    f = tmp_path / "p" / "s.jsonl"
    write_session(f, [
        rec_attach({"type": "hook_non_blocking_error", "hookName": "SessionStart:startup",
                    "exitCode": 127, "stderr": "node: command not found", "command": "node x.js"}),
        rec_attach({"type": "instructions", "files": [
            {"path": "/u/.claude/CLAUDE.md", "type": "User", "content": "x" * 400},
            {"path": "/p/CLAUDE.md", "type": "Project", "content": "y" * 80}]}),
        rec_user("<command-message>improve</command-message>\n<command-name>/improve</command-name>\n"
                 "<command-args>config audit</command-args>"),
        dict(rec_user("# Retrospective\n\nReview the conversation"), isMeta=True),
        dict(rec_user("<local-command-caveat>Caveat</local-command-caveat>"), isMeta=True),
        dict(rec_user('Another Claude session sent a message:\n<agent-message from="a1">report'),
             isMeta=True, origin={"kind": "peer", "name": "Explore"}),
        rec_attach({"type": "queued_command", "prompt": "also check X", "origin": {"kind": "human"}}),
        rec_attach({"type": "queued_command", "origin": {"kind": "task-notification"},
                    "prompt": "<task-notification><summary>Agent \"x\" finished</summary></task-notification>"}),
        rec_user("<task-notification><summary>Agent \"y\" finished</summary></task-notification>"),
        rec_attach({"type": "file", "displayPath": "a.py",
                    "content": {"type": "text", "file": {"content": "z" * 40}}}),
        rec_attach({"type": "total_tokens_reminder", "text": "ignored"}),
        {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
         "timestamp": "2026-07-28T10:00:06.000Z",
         "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "Rate limited"}]}},
    ])
    d = srv.parse_session(f)
    E = d["entries"]
    kinds = [(e["kind"], e.get("sub") or e.get("cmd") or e.get("name")) for e in E]
    assert kinds == [("hook", "SessionStart:startup"), ("command", "/improve"), ("meta", "skill"),
                     ("meta", "agent"), ("user", None), ("meta", "agent"), ("meta", "agent"),
                     ("assistant", None)]
    assert E[1]["args"] == "config audit"
    assert E[2]["title"] == "Skill /improve"
    assert E[3]["title"] == "Report from Explore"
    assert E[4]["queued"] is True
    assert E[5]["title"] == 'Agent "x" finished'
    assert E[6]["title"] == 'Agent "y" finished'
    assert E[7]["api_error"] == "rate_limit"
    assert d["model"] is None                     # <synthetic> is not a model
    ctx = [(c["cat"], c["label"], c["tok"], c["entry"]) for c in d["context"]]
    assert ctx == [("claude-md", "/u/.claude/CLAUDE.md", 100, 1), ("claude-md", "/p/CLAUDE.md", 20, 1),
                   ("mentions", "a.py", 10, 7)]


def test_tool_duration_and_token_estimates(tmp_path):
    f = tmp_path / "p" / "s.jsonl"
    write_session(f, [
        rec_user("go"),
        rec_assistant([{"type": "text", "text": "a" * 40},
                       {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}],
                      ts="2026-07-28T10:00:05.000Z",
                      usage={"input_tokens": 1, "output_tokens": 2, "cache_read_input_tokens": 3,
                             "cache_creation_input_tokens": 4,
                             "cache_creation": {"ephemeral_1h_input_tokens": 4}}),
        rec_tool_result("t1", "x", tur={"stdout": "b" * 400}, ts="2026-07-28T10:00:07.500Z"),
    ])
    d = srv.parse_session(f)
    tool = d["entries"][2]
    assert tool["dur"] == 2.5
    assert tool["tok"] == len(json.dumps({"command": "ls"})) // 4 + 100
    assert d["entries"][1]["tok"] == 10
    assert d["totals"]["cache_ttl"] == 3600
    assert d["totals"]["last_request_ts"] == "2026-07-28T10:00:05.000Z"
    assert d["context_series"][0]["model"] == "claude-fable-5"


def test_subagent_stats_before_expanding(tmp_path):
    f = tmp_path / "p" / "s.jsonl"
    write_session(f, [rec_user("go")])
    a = tmp_path / "p" / "s" / "subagents" / "agent-a1.jsonl"
    write_session(a, [
        rec_user("task", sidechain=True, ts="2026-07-28T10:00:00.000Z"),
        rec_assistant([{"type": "tool_use", "id": "x", "name": "Read", "input": {}}], rid="r1",
                      sidechain=True, ts="2026-07-28T10:00:30.000Z"),
        rec_assistant([{"type": "text", "text": "done"}], rid="r2", sidechain=True,
                      ts="2026-07-28T10:01:00.000Z"),
    ])
    a.with_name("agent-a1.meta.json").write_text(json.dumps({"agentType": "Explore"}))
    st = srv.parse_session(f)["subagents"][0]["stats"]
    assert (st["type"], st["model"], st["tools"], st["output"], st["peak"], st["duration"]) == \
           ("Explore", "claude-fable-5", 1, 200, 1210, 60.0)


def test_session_meta_flags_a_trailing_api_error(tmp_path):
    f = tmp_path / "p" / "s.jsonl"
    err = {"type": "assistant", "isApiErrorMessage": True, "error": "authentication_failed",
           "message": {"model": "<synthetic>", "content": []}}
    write_session(f, [rec_user("hi"), rec_assistant([{"type": "text", "text": "x"}]), err])
    assert srv.session_meta(f)["api_error"] == "authentication_failed"
    assert srv.session_meta(f)["model"] == "claude-fable-5"
    write_session(f, [rec_user("hi"), err, rec_assistant([{"type": "text", "text": "x"}], rid="r9")])
    os.utime(f, (time.time() + 5, time.time() + 5))      # bust the meta cache
    assert srv.session_meta(f)["api_error"] is None


def test_usage_history_by_day_project_and_model(tmp_path):
    from datetime import datetime, timedelta
    now = datetime.now()
    iso = lambda d: d.astimezone().isoformat()
    proj = tmp_path / "projects"
    write_session(proj / "-a" / "s1.jsonl", [
        rec_assistant([], rid="r1", ts=iso(now - timedelta(days=1))),
        rec_assistant([], rid="r2", ts=iso(now - timedelta(days=1))),
        rec_assistant([], rid="r3", ts=iso(now - timedelta(days=200)))])     # outside the window
    write_session(proj / "-a" / "s1" / "subagents" / "agent-x.jsonl",
                  [rec_assistant([], rid="r4", ts=iso(now), sidechain=True)])
    write_session(proj / "-b" / "s2.jsonl", [rec_assistant([], rid="r5", ts=iso(now))])
    h = srv.usage_history(tmp_path, days=30)
    assert sum(d["output"] for d in h["days"].values()) == 400
    assert h["days"][(now - timedelta(days=1)).strftime("%Y-%m-%d")] == {"output": 200, "requests": 2}
    assert h["projects"] == [{"slug": "-a", "output": 300}, {"slug": "-b", "output": 100}]
    assert h["by_model"] == {"claude-fable-5": 400}
    assert srv.usage_history(tmp_path, days=9999)["span"] == 366


def test_blocks_split_on_5h_gap():
    h = 3600
    recs = [(1000 * h, 50, "m"), (1000 * h + 2 * h, 30, "m"),   # block 1
            (1000 * h + 9 * h, 20, "m")]                        # >5h later: block 2
    blocks = srv.blocks_from_records(recs)
    assert len(blocks) == 2
    assert blocks[0][2] == 80 and blocks[1][2] == 20
    assert blocks[0][1] - blocks[0][0] == 5 * h


# ---------------------------------------------------------------- path safety

def test_safe_home_path_blocks_escape():
    with pytest.raises(ValueError):
        srv.safe_home_path("/etc")
    with pytest.raises(ValueError):
        srv.safe_home_path(str(Path.home()) + "/../../etc")
    assert srv.safe_home_path(str(Path.home())) == Path.home().resolve()


def test_safe_project_path_blocks_traversal(tmp_path):
    with pytest.raises(ValueError):
        srv.safe_project_path(tmp_path, "../evil")
    with pytest.raises(ValueError):
        srv.safe_project_path(tmp_path, ".hidden")


def test_fs_listing_hides_dotfiles_except_dot_claude(tmp_path, monkeypatch):
    home = Path.home()
    d = home / ".cdl-test-tmp"
    d.mkdir(exist_ok=True)
    try:
        (d / ".secret").write_text("x")
        (d / "visible.txt").write_text("x")
        names = [e["name"] for e in srv.fs_listing(str(d))["entries"]]
        assert "visible.txt" in names and ".secret" not in names
    finally:
        for f in d.iterdir():
            f.unlink()
        d.rmdir()


# ---------------------------------------------------------------- HTTP layer

@pytest.fixture(scope="module")
def http_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("claude-root")
    (root / "projects" / "-Users-x-proj").mkdir(parents=True)
    write_session(root / "projects" / "-Users-x-proj" / "s1.jsonl",
                  [rec_user("hello"), rec_assistant([{"type": "text", "text": "hi"}])])
    srv.Handler.root = root
    srv.SERVER_TOKEN = "a" * 48
    server = srv.Server(("127.0.0.1", 0), srv.Handler)     # no reverse DNS at bind (slow on CI Macs)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def fetch(url, method="GET", headers=None, body=None):
    req = urllib.request.Request(url, method=method, data=body,
                                 headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_api_requires_token(http_server):
    code, _ = fetch(http_server + "/api/projects")
    assert code == 401
    code, body = fetch(http_server + "/api/projects",
                       headers={"X-Devtools-Token": "a" * 48})
    assert code == 200 and b"-Users-x-proj" in body


def test_post_requires_json_content_type(http_server):
    # text/plain would be a CSRF-able "simple request" — must be refused even
    # with a valid token
    code, _ = fetch(http_server + "/api/term/start", method="POST",
                    headers={"X-Devtools-Token": "a" * 48,
                             "Content-Type": "text/plain"},
                    body=b'{"kind":"shell"}')
    assert code == 403


def test_post_rejects_foreign_origin(http_server):
    code, _ = fetch(http_server + "/api/term/start", method="POST",
                    headers={"X-Devtools-Token": "a" * 48,
                             "Content-Type": "application/json",
                             "Origin": "https://evil.example"},
                    body=b'{"kind":"shell"}')
    assert code == 403


def test_launch_exchanges_token_for_cookie(http_server):
    req = urllib.request.Request(http_server + "/launch?k=" + "a" * 48)
    # don't follow the redirect: inspect it
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(req, timeout=5)
        assert False, "expected 302"
    except urllib.error.HTTPError as e:
        assert e.code == 302
        assert e.headers["Location"] == "/"
        assert "cdl=" + "a" * 48 in e.headers["Set-Cookie"]
        assert "SameSite=Strict" in e.headers["Set-Cookie"]
    code, _ = fetch(http_server + "/launch?k=wrong")
    assert code == 403


def test_launch_code_is_single_use(http_server):
    H = {"X-Devtools-Token": "a" * 48, "Content-Type": "application/json"}
    code, body = fetch(http_server + "/api/launch-code", "POST", H, b"{}")
    assert code == 200
    c = json.loads(body)["code"]

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(http_server + "/launch?c=" + c, timeout=5)
    assert e.value.code == 302 and "cdl=" + "a" * 48 in e.value.headers["Set-Cookie"]
    code, _ = fetch(http_server + "/launch?c=" + c)      # replay refused
    assert code == 403
    code, _ = fetch(http_server + "/api/launch-code", "POST",
                    {"Content-Type": "application/json"}, b"{}")
    assert code == 401                                   # minting needs the token


def test_hello_proves_token_without_revealing_it(http_server):
    code, body = fetch(http_server + "/hello?n=" + "ab" * 16)
    assert code == 200
    mac = json.loads(body)["mac"]
    assert mac == srv.hello_mac("a" * 48, "ab" * 16) and "a" * 48 not in body.decode()
    assert fetch(http_server + "/hello?n=zz")[0] == 400


def test_cookie_authenticates(http_server):
    code, body = fetch(http_server + "/api/projects",
                       headers={"Cookie": "cdl=" + "a" * 48})
    assert code == 200 and b"-Users-x-proj" in body
    code, _ = fetch(http_server + "/api/projects",
                    headers={"Cookie": "cdl=wrong"})
    assert code == 401


def test_sensitive_filenames_blocked():
    for name in (".env", ".env.local", "credentials", "aws-credentials.json",
                 "hosts.yml", "id_rsa", "server.pem", "my_secret.yaml",
                 ".netrc", "API_TOKEN.txt", "key.p12"):
        assert srv.is_sensitive(name), name
    for name in ("notes.md", "analysis.R", "graph.html", "settings.json",
                 "data.csv", "main.tex"):
        assert not srv.is_sensitive(name), name


def test_page_csp_pins_the_inline_script(http_server):
    # the CSP hash must match the served inline <script>, or the page is blank;
    # and no other inline script may run (an XSS payload would be one)
    import base64, hashlib, re
    with urllib.request.urlopen(http_server + "/", timeout=5) as r:
        body, csp = r.read(), r.headers["Content-Security-Policy"]
        assert r.headers["X-Content-Type-Options"] == "nosniff"
    inline = re.search(rb"<script>(.*?)</script>", body, re.S).group(1)
    inline = inline.replace(b"\r\n", b"\n")      # as the browser sees it
    want = base64.b64encode(hashlib.sha256(inline).digest()).decode()
    assert f"'sha256-{want}'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";")[0]
    assert "frame-ancestors 'none'" in csp


def test_assets_serves_the_tour_picture(http_server):
    # Home's tour card shows docs/assets/layout.svg; nothing outside that folder
    with urllib.request.urlopen(http_server + "/assets/layout.svg", timeout=5) as r:
        assert r.headers["Content-Type"] == "image/svg+xml" and b"<svg" in r.read()
    for bad in ("/assets/..", "/assets/../server.py", "/assets/nope.svg"):
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(http_server + bad, timeout=5)
        assert e.value.code == 404, bad


def test_page_csp_hash_ignores_crlf():
    # a Git-for-Windows checkout serves index.html with CRLF; the browser hashes
    # the script after turning CRLF into LF, so a raw-bytes hash blocks the page
    lf = b"<html><script>let a = 1;\nlet b = 2;\r</script></html>"
    assert srv.page_csp(lf.replace(b"\n", b"\r\n")) == srv.page_csp(lf.replace(b"\r", b"\n"))


def test_html_preview_is_sandboxed_even_top_level(http_server):
    home = Path.home()
    f = home / ".cdl-test-preview.html"
    f.write_text("<script>1</script>")
    try:
        req = urllib.request.Request(
            http_server + "/api/fs/file?path=" + urllib.parse.quote(str(f)),
            headers={"X-Devtools-Token": "a" * 48})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.headers["Content-Security-Policy"].startswith("sandbox allow-scripts")
    finally:
        f.unlink()


def test_sensitive_file_refused_over_http(http_server, tmp_path):
    home = Path.home()
    f = home / ".cdl-test-credentials.json"
    f.write_text('{"api_key":"do-not-serve"}')
    try:
        code, body = fetch(http_server + "/api/fs/file?path=" +
                           urllib.parse.quote(str(f)),
                           headers={"X-Devtools-Token": "a" * 48})
        assert code == 403 and b"secrets" in body
        assert b"do-not-serve" not in body
    finally:
        f.unlink()


def test_sensitive_marked_unviewable_in_listing():
    home = Path.home()
    d = home / ".cdl-test-listing"
    d.mkdir(exist_ok=True)
    try:
        (d / "secret_keys.json").write_text("{}")
        (d / "report.md").write_text("hi")
        entries = {e["name"]: e for e in srv.fs_listing(str(d))["entries"]}
        assert entries["secret_keys.json"]["viewable"] is False
        assert entries["secret_keys.json"]["sensitive"] is True
        assert entries["report.md"]["viewable"] is True
    finally:
        for f in d.iterdir():
            f.unlink()
        d.rmdir()


def test_foreign_host_header_refused(http_server):
    # DNS-rebinding guard: a rebound page presents its own hostname
    code, _ = fetch(http_server + "/api/projects",
                    headers={"X-Devtools-Token": "a" * 48, "Host": "evil.example"})
    assert code == 403
    port = http_server.rsplit(":", 1)[1]
    code, _ = fetch(http_server + "/api/projects",
                    headers={"X-Devtools-Token": "a" * 48,
                             "Host": "127.0.0.1:" + port})
    assert code == 200


@pytest.fixture
def log_lines():
    import logging
    lines = []
    h = logging.Handler()
    h.emit = lambda r: lines.append(r.getMessage())
    srv.LOG.addHandler(h)
    yield lines
    srv.LOG.removeHandler(h)


def test_log_redacts_tokens(log_lines):
    h = srv.Handler.__new__(srv.Handler)
    srv.Handler.log_message(h, '"GET /api/viz?token=%s HTTP/1.1"', "a" * 48)
    assert "a" * 48 not in log_lines[-1] and "[redacted]" in log_lines[-1]
    srv.Handler.log_message(h, '"GET /launch?k=%s HTTP/1.1"', "b" * 48)
    srv.Handler.log_message(h, '"GET /launch?c=%s HTTP/1.1"', "c" * 32)
    assert not any("b" * 48 in l or "c" * 32 in l for l in log_lines)


def test_only_errors_and_slow_requests_are_logged(http_server, log_lines):
    fetch(http_server + "/api/projects", headers={"X-Devtools-Token": "a" * 48})
    assert not any("/api/projects" in l for l in log_lines)       # a normal poll
    fetch(http_server + "/api/nope", headers={"X-Devtools-Token": "a" * 48})
    assert any("/api/nope" in l and " 404 " in l for l in log_lines)
    code, body = fetch(http_server + "/api/health", headers={"X-Devtools-Token": "a" * 48})
    h = json.loads(body)
    assert code == 200 and h["version"] == srv.VERSION and "a" * 48 not in body.decode()
    assert any("/api/nope" in e["req"] for e in h["recent_errors"])


def test_token_and_state_live_outside_repo():
    repo = Path(srv.__file__).resolve().parent
    assert repo not in srv.TOKEN_FILE.parents, "token must not sit in the git repo"
    assert repo not in srv.STATE_FILE.parents, "state must not sit in the git repo"
    assert "claude-devtools" in str(srv.APP_DIR)


# ---------------------------------------------------------------- CLI discovery

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX login shell / PATH semantics")


@posix_only
def test_login_path_includes_user_bin_dirs(monkeypatch):
    """An app launched from Finder/.desktop inherits a minimal PATH; the login
    PATH must still surface the usual install dirs."""
    srv._env_cache.clear()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    p = srv.login_path().split(os.pathsep)
    assert "/usr/bin" in p
    for d in p:
        assert os.path.isdir(d)          # no phantom entries
    assert len(p) == len(set(p))         # deduplicated
    srv._env_cache.clear()


def test_find_claude_prefers_explicit_override(monkeypatch, tmp_path):
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    srv._env_cache.clear()
    monkeypatch.setenv("CLAUDE_BIN", str(fake))
    assert srv.find_claude() == str(fake)
    srv._env_cache.clear()


def test_claude_kind_never_falls_back_to_a_shell(monkeypatch):
    """Regression: `+ claude` used to open a plain shell when the binary was
    off-PATH, instead of reporting that it wasn't found."""
    srv._env_cache["claude"] = None
    srv._env_cache["path_raw"] = ["/usr/bin", "/bin"]
    try:
        with pytest.raises(FileNotFoundError) as e:
            srv.start_term("claude", None)
        assert "CLAUDE_BIN" in str(e.value)
    finally:
        srv._env_cache.clear()


def test_pi_kind_runs_pi_with_the_brief_or_refuses(monkeypatch, tmp_path):
    """Pi is an optional terminal agent: PI_BIN (then the login PATH) finds it,
    a brief is its first message (a leading "-" or "@" defused: pi has no `--`),
    and without it the kind refuses instead of opening something else."""
    fake = tmp_path / "pi"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    seen = {}

    class FakeTerm:
        def __init__(self, argv, cwd, **kw):
            seen["argv"], seen["cwd"] = argv, cwd
            self.id, self.alive = "t", True
    monkeypatch.setattr(srv, "PosixTerm", FakeTerm)
    monkeypatch.setattr(srv, "WindowsTerm", FakeTerm)
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setenv("PI_BIN", str(fake))
    monkeypatch.setattr(srv, "find_claude", lambda: None)
    monkeypatch.setattr(srv.codex_client, "find_codex", lambda: None)
    monkeypatch.delenv("OPENCODE_BIN", raising=False)
    assert srv.pi_argv(r"C:\npm\pi.cmd", "@x  -y") == [r"C:\npm\pi.cmd", " @x -y"]   # shim flattening keeps the guard
    srv.TERMS.clear()
    try:
        srv.start_term("pi", str(tmp_path), prompt="- fix the tests")
        assert seen["argv"] == [str(fake), " - fix the tests"]
        assert seen["cwd"] == str(tmp_path)
        assert srv.agents_status()["agents"]["pi"] == {"found": True, "path": str(fake)}
        monkeypatch.delenv("PI_BIN")
        monkeypatch.setattr(srv, "login_path", lambda: str(tmp_path / "empty"))
        assert srv.find_pi() is None
        with pytest.raises(FileNotFoundError, match="PI_BIN"):
            srv.start_term("pi", str(tmp_path))
        a = srv.agents_status()["agents"]
        assert set(a) == {"claude", "codex", "opencode", "pi"}
        assert a["pi"] == {"found": False, "path": None}
    finally:
        srv.TERMS.clear()


@posix_only
def test_terminal_env_carries_login_path(monkeypatch):
    srv._env_cache["claude"] = "/nonexistent/claude"
    srv._env_cache["path_raw"] = ["/usr/bin", "/bin"]
    try:
        captured = {}

        class FakeTerm:
            def __init__(self, argv, cwd, env=None, **kw):
                captured["argv"] = argv
                captured["env"] = env
                self.id, self.alive = "x", True

        monkeypatch.setattr(srv, "PosixTerm", FakeTerm)
        monkeypatch.setattr(srv, "WindowsTerm", FakeTerm)
        srv.TERMS.clear()
        srv.start_term("claude", None)
        assert captured["argv"][0] == "/nonexistent/claude"
        assert captured["env"]["PATH"] == "/usr/bin:/bin"
        assert captured["env"]["CLAUDE_DEVTOOLS_UI"] == "1"
    finally:
        srv.TERMS.clear()
        srv._env_cache.clear()


@posix_only
def test_claude_gets_ember_prompt_unless_claude_md_has_it(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "local_agent_note", lambda: "")     # no local agent on this machine
    """Sessions started from Ember learn about Viz/Plan/comments without the
    user editing CLAUDE.md, and nobody pays for the block twice."""
    srv._env_cache["claude"] = "/nonexistent/claude"
    srv._env_cache["path_raw"] = ["/usr/bin", "/bin"]
    monkeypatch.setattr(srv, "CLAUDE_ROOT", tmp_path)
    captured = []

    class FakeTerm:
        def __init__(self, argv, cwd, env=None, **kw):
            captured.append(argv)
            self.id, self.alive = str(len(captured)), True

    monkeypatch.setattr(srv, "PosixTerm", FakeTerm)
    try:
        srv.TERMS.clear()
        srv.start_term("claude", None, prompt="/graphify")
        srv.start_term("resume", None, session_id="abc")
        srv.start_term("shell", None)
        new, resume, shell = captured
        assert new[1:3] == ["--append-system-prompt", srv.EMBER_PROMPT]
        assert new[-1] == "/graphify"                 # positional prompt stays last
        assert resume[1:3] == ["--append-system-prompt", srv.EMBER_PROMPT]
        assert resume[-2:] == ["--resume", "abc"]
        assert "--append-system-prompt" not in shell
        assert '"' not in srv.EMBER_PROMPT            # survives ConPTY quoting
        (tmp_path / "CLAUDE.md").write_text("When `CLAUDE_DEVTOOLS_UI=1` is set ...")
        srv.TERMS.clear()
        srv.start_term("claude", None)
        assert "--append-system-prompt" not in captured[-1]
    finally:
        srv.TERMS.clear()
        srv._env_cache.clear()


def test_setup_status_reports_first_run_needs(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    # Windows: Path.home() reads USERPROFILE, not HOME
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(srv, "CLAUDE_ROOT", home / ".claude")
    srv._env_cache["claude"] = None
    srv._env_cache["path_raw"] = ["/nonexistent"]
    try:
        st = srv.setup_status(home / ".claude")
        assert st == {"claude": False, "logged_in": None, "projects": False,
                      "aware": "prompt", "practice": None, "retention": None}
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"x": 1}}))
        (home / ".claude" / "projects" / "-Users-x-proj").mkdir()
        st = srv.setup_status(home / ".claude")
        assert st["logged_in"] is True and st["projects"] is True
    finally:
        srv._env_cache.clear()


def test_practice_project_creates_and_ticks(monkeypatch, tmp_path):
    home = tmp_path / "home"
    root = home / ".claude"
    (root / "projects").mkdir(parents=True)
    viz = tmp_path / "viz"
    viz.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))   # Path.home() on Windows
    monkeypatch.setattr(srv, "VIZ_DIR", viz)
    st = srv.practice_create()
    d = home / "Ember-practice"
    assert st == {"cwd": str(d), "done": []}
    assert (d / "coffee.csv").read_text().startswith("month,")
    plan = srv.plan_read(str(d))
    assert plan["total"] == len(srv.PRACTICE_STEPS) and plan["done"] == 0

    # a user edit survives a second create
    (d / "coffee.csv").write_text("mine")
    srv.practice_create()
    assert (d / "coffee.csv").read_text() == "mine"

    # a transcript for that folder, a figure, a saved comment: all three tick
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(d))
    (root / "projects" / slug).mkdir()
    (root / "projects" / slug / "s.jsonl").write_text("{}\n")
    (viz / "cups-per-month.png").write_bytes(b"png")
    (viz / ".review").mkdir()
    (viz / ".review" / "cups-per-month.png.json").write_text("{}")
    st = srv.practice_sync(root)
    assert st["done"] == ["asked", "chart", "comment"]
    plan = srv.plan_read(str(d))
    assert plan["done"] == 3
    assert srv.practice_sync(root)["done"] == st["done"]     # idempotent


def test_child_env_scrubs_parent_session_markers():
    """Regression: a dashboard started from inside a Claude Code session leaked
    CLAUDE_CODE_CHILD_SESSION into terminals, which turns transcript saving OFF
    — the sessions this tool exists to display would never be recorded."""
    parent = {
        "HOME": "/Users/x", "PATH": "/usr/bin",
        "CLAUDECODE": "1", "CLAUDE_CODE_CHILD_SESSION": "1",
        "CLAUDE_CODE_SESSION_ID": "abc", "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_AGENT_SDK_VERSION": "1.2", "CLAUDE_PID": "42",
        "CLAUDE_EFFORT": "high", "ANTHROPIC_BASE_URL": "http://internal",
        # genuine user config that must survive
        "CLAUDE_CONFIG_DIR": "/Users/x/.claude",
        "CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_API_KEY": "sk-user",
    }
    env = srv.child_environment(parent, extra={"CLAUDE_DEVTOOLS_UI": "1"})
    for gone in ("CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION",
                 "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT",
                 "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_PID", "CLAUDE_EFFORT",
                 "ANTHROPIC_BASE_URL"):
        assert gone not in env, gone
    assert env["CLAUDE_CONFIG_DIR"] == "/Users/x/.claude"
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["ANTHROPIC_API_KEY"] == "sk-user"
    assert env["HOME"] == "/Users/x"
    assert env["CLAUDE_DEVTOOLS_UI"] == "1"


def test_child_env_keeps_user_base_url_when_not_nested():
    """Outside a Claude session, ANTHROPIC_BASE_URL is the user's own setting."""
    env = srv.child_environment({"HOME": "/h", "ANTHROPIC_BASE_URL": "https://proxy"})
    assert env["ANTHROPIC_BASE_URL"] == "https://proxy"


def test_inherited_session_markers_detection():
    assert srv.inherited_session_markers({"CLAUDECODE": "1", "HOME": "/h"}) \
        == ["CLAUDECODE"]
    assert srv.inherited_session_markers({"HOME": "/h"}) == []


# ---------------------------------------------------------------- windows backend

def test_conpty_command_line_quoting():
    import winconpty
    assert winconpty.build_command_line(["claude"]) == "claude"
    line = winconpty.build_command_line(["C:\\Program Files\\claude.exe", "/graphify"])
    assert '"C:\\Program Files\\claude.exe"' in line and "/graphify" in line
    # an argument with quotes must stay one argument
    assert winconpty.build_command_line(["x", 'a "b" c']).count('"') >= 2


def test_conpty_environment_block():
    import winconpty
    blk = winconpty.build_environment_block({"A": "1", "B": "two",
                                             "BAD=KEY": "x", "": "y"})
    text = blk.decode("utf-16-le")
    assert text.endswith("\0\0")
    entries = [e for e in text.rstrip("\0").split("\0") if e]
    assert entries == ["A=1", "B=two"]        # malformed keys dropped, sorted


def test_conpty_reports_unavailable_off_windows():
    import winconpty
    if sys.platform == "win32":               # pragma: no cover
        pytest.skip("this assertion is for non-Windows hosts")
    assert winconpty.AVAILABLE is False
    assert winconpty.unsupported_reason() == "not running on Windows"
    with pytest.raises(NotImplementedError):
        winconpty.ConPtyProcess(["cmd.exe"], None)


def test_terminal_backend_selection():
    # POSIX hosts must keep using the pty implementation
    if srv.HAS_PTY:
        assert issubclass(srv.PosixTerm, srv.Term)
        assert srv.HAS_TERMINAL is True
    assert issubclass(srv.WindowsTerm, srv.Term)
    for hook in ("_spawn", "_read", "_write", "_set_size", "_hangup",
                 "_terminate"):
        assert hasattr(srv.PosixTerm, hook) and hasattr(srv.WindowsTerm, hook)


def test_session_endpoint_roundtrip(http_server):
    code, body = fetch(http_server + "/api/session?project=-Users-x-proj&id=s1",
                       headers={"X-Devtools-Token": "a" * 48})
    assert code == 200
    data = json.loads(body)
    assert data["title"] == "hello"
    assert [e["kind"] for e in data["entries"]] == ["user", "assistant"]


# ------------------------------------------------- terminal scrollback offsets
#
# The stream hands clients an ABSOLUTE byte offset while `buf` keeps only a
# bounded tail. Conflating the two froze the terminal at exactly SCROLLBACK_CAP:
# once a caught-up client's position equalled len(buf), trimming the front kept
# len(buf) pinned at the cap, so `buf[pos:]` stayed empty forever and no further
# output ever reached the browser.

CAP = srv.SCROLLBACK_CAP


def _detached_term(buf, discarded=0):
    """A Term with its buffer state set directly — no PTY, no pump thread."""
    t = srv.Term.__new__(srv.Term)
    t.buf = bytearray(buf)
    t.discarded = discarded
    return t


class _ScriptedTerm(srv.Term):
    """Real Term with the PTY transport replaced by a scripted byte stream."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        super().__init__(["/bin/false"], str(HERE), cols=80, rows=24, env={})

    def _spawn(self, argv, cwd, env, cols, rows):
        pass

    def _read(self):
        return self._chunks.pop(0) if self._chunks else b""   # b'' == EOF

    def _write(self, data):
        pass

    def _set_size(self, cols, rows):
        pass

    def _hangup(self):
        pass

    def _terminate(self):
        pass


def test_pump_trims_scrollback_and_accounts_for_it():
    chunks = 8                               # 800 KB, comfortably past the cap
    total = chunks * 100_000
    t = _ScriptedTerm([b"A" * 100_000] * chunks)
    for _ in range(100):
        if not t.alive:
            break
        time.sleep(0.02)
    assert not t.alive, "pump never reached EOF"
    assert len(t.buf) == CAP                 # tail is bounded
    assert t.discarded == total - CAP        # ...and the loss is recorded
    assert t.produced() == total             # absolute count survives trimming


def test_slice_from_delivers_output_produced_after_a_trim():
    """The exact freeze: client caught up at the cap, then the front trims."""
    t = _detached_term(b"B" * CAP, discarded=100)   # 100 bytes aged out
    chunk, pos = t.slice_from(CAP)                  # client had consumed CAP
    assert chunk == b"B" * 100, "post-trim output was not delivered"
    assert pos == CAP + 100
    # and it does not re-deliver on the next poll
    assert t.slice_from(pos) == (b"", CAP + 100)


def test_slice_from_clamps_a_client_that_fell_behind():
    t = _detached_term(b"C" * 1000, discarded=5000)
    chunk, pos = t.slice_from(0)          # asking for bytes that aged out
    assert chunk == b"C" * 1000           # skip the gap, do not stall
    assert pos == 6000


def test_slice_from_tolerates_a_position_past_the_end():
    t = _detached_term(b"D" * 10, discarded=0)
    assert t.slice_from(999) == (b"", 10)          # no negative index, no crash


def test_slice_from_reassembles_the_stream_without_loss():
    t = _detached_term(b"", 0)
    pos, seen = 0, bytearray()
    for i in range(20):
        t.buf.extend(bytes([65 + i]) * 50)
        chunk, pos = t.slice_from(pos)
        seen.extend(chunk)
    assert bytes(seen) == bytes(t.buf)


# ---------------------------------------------------------------- plan pane

@pytest.fixture
def plan_project(tmp_path, monkeypatch):
    """A project directory that looks like $HOME so safe_home_path accepts it."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    return proj


def test_plan_parses_checkboxes_and_skips_comments_and_fences():
    items, done, total = srv.parse_plan_text(
        "# Plan\n"
        "<!-- a note\n     spanning two lines -->\n"
        "Status: DRAFT\n"
        "## Steps\n"
        "- [x] first\n"
        "- [ ] second\n"
        "  - [~] nested\n"
        "1. [ ] numbered\n"
        "```\n- [ ] inside a fence\n```\n")
    kinds = [(i["kind"], i.get("state"), i["text"]) for i in items]
    assert ("task", "done", "first") in kinds
    assert ("task", "doing", "nested") in kinds
    assert ("head", None, "Plan") in kinds
    assert ("text", None, "Status: DRAFT") in kinds
    assert not any("fence" in i["text"] for i in items)     # code blocks ignored
    assert not any("spanning" in i["text"] for i in items)  # comments ignored
    assert (done, total) == (1, 4)


def test_plan_discovery_prefers_the_live_plan_then_dated_plans(plan_project):
    root = plan_project
    (root / "PLAN.md").write_text("- [ ] root\n")
    plans = root / "quality_reports" / "plans"
    plans.mkdir(parents=True)
    (plans / "2026-01-01_old.md").write_text("- [ ] old\n")
    # no .claude/plan.md yet: the dated plan wins over PLAN.md
    assert srv.plan_candidates(root)[0].name == "2026-01-01_old.md"
    (root / ".claude" / "plan.md").write_text("- [ ] live\n")
    cands = srv.plan_candidates(root)
    assert cands[0].name == "plan.md"
    assert [c.name for c in cands[1:]] == ["2026-01-01_old.md", "PLAN.md"]


def test_plan_toggle_rewrites_only_the_marker(plan_project):
    f = plan_project / ".claude" / "plan.md"
    f.write_text("# Plan\n- [ ] alpha\n- [ ] beta\n")
    out = srv.plan_toggle(plan_project, str(f), 1, srv.line_rev("- [ ] alpha"), "done")
    assert f.read_text() == "# Plan\n- [x] alpha\n- [ ] beta\n"
    assert (out["done"], out["total"]) == (1, 2)
    srv.plan_toggle(plan_project, str(f), 1, srv.line_rev("- [x] alpha"), "open")
    assert f.read_text() == "# Plan\n- [ ] alpha\n- [ ] beta\n"


def test_plan_toggle_refuses_files_outside_the_project(plan_project):
    victim = Path.home() / "secrets.md"
    victim.write_text("- [ ] do not touch\n")
    with pytest.raises(ValueError):
        srv.plan_toggle(plan_project, str(victim), 0, None, "done")
    assert victim.read_text() == "- [ ] do not touch\n"


def test_plan_toggle_refuses_when_the_line_moved(plan_project):
    f = plan_project / ".claude" / "plan.md"
    f.write_text("- [ ] alpha\n- [ ] beta\n")
    with pytest.raises(ValueError):                 # stale text from the client
        srv.plan_toggle(plan_project, str(f), 0, srv.line_rev("- [ ] beta"), "done")
    with pytest.raises(ValueError):                 # not a checkbox line
        f.write_text("plain prose\n")
        srv.plan_toggle(plan_project, str(f), 0, None, "done")
    with pytest.raises(ValueError):                 # out of range
        srv.plan_toggle(plan_project, str(f), 99, None, "done")


def test_plan_toggle_preserves_crlf_and_indentation(plan_project):
    f = plan_project / ".claude" / "plan.md"
    f.write_bytes(b"# Plan\r\n  - [ ] indented\r\n")
    srv.plan_toggle(plan_project, str(f), 1, srv.line_rev("  - [ ] indented"), "done")
    assert f.read_bytes() == b"# Plan\r\n  - [x] indented\r\n"


def test_plan_toggle_ticks_a_long_item_and_keeps_spacing_and_mode(plan_project):
    f = plan_project / ".claude" / "plan.md"
    long = "-   [ ]   " + "word " * 100 + "\t"
    f.write_text("# Plan\n" + long + "\n")
    f.chmod(0o640)
    item = [i for i in srv.plan_read(plan_project)["items"] if i["kind"] == "task"][0]
    assert "truncated" in item["text"]                       # label truncated, rev is not
    srv.plan_toggle(plan_project, str(f), item["line"], item["rev"], "done")
    assert f.read_text() == "# Plan\n" + long.replace("[ ]", "[x]", 1) + "\n"
    if os.name != "nt":                                      # Windows chmod only sets read-only
        assert f.stat().st_mode & 0o777 == 0o640
    assert not list(f.parent.glob("*.cdl-tmp"))


def test_plan_toggle_refuses_an_outside_edit_during_the_write(plan_project, monkeypatch):
    f = plan_project / ".claude" / "plan.md"
    f.write_text("- [ ] alpha\n")
    real = srv.tempfile.mkstemp

    def edit_then_mkstemp(*a, **k):                         # Claude edits mid-write
        f.write_text("- [ ] alpha\n- [ ] added by Claude\n")
        return real(*a, **k)
    monkeypatch.setattr(srv.tempfile, "mkstemp", edit_then_mkstemp)
    with pytest.raises(ValueError, match="changed on disk"):
        srv.plan_toggle(plan_project, str(f), 0, srv.line_rev("- [ ] alpha"), "done")
    assert f.read_text() == "- [ ] alpha\n- [ ] added by Claude\n"
    assert not list(f.parent.glob("*.cdl-tmp"))


# ------------------------------------------------------- end-of-session improve

def test_mangle_cwd_names_report_folders():
    assert srv.mangle_cwd("/Users/x/Docs/Cours MACRO 1/app") == \
        "-Users-x-Docs-Cours-MACRO-1-app"
    assert srv.mangle_cwd("/a/b.c") == "-a-b-c"


@pytest.mark.parametrize("cwd, slug", [
    ("/Users/x/data/session_logs", "-Users-x-data-session-logs"),          # underscore
    ("/Users/x/Thèse", "-Users-x-Th-se"),                                  # non-ASCII
    ("C:\\Users\\x\\proj", "C--Users-x-proj"),                            # Windows
    ("/Users/x/" + "d" * 240, "-Users-x-" + "d" * 190 + "-fi4zme"),          # truncated+hash
])
def test_project_dir_found_whatever_claude_code_named_it(tmp_path, cwd, slug):
    d = tmp_path / "projects" / slug
    d.mkdir(parents=True)
    write_session(d / "s.jsonl", [dict(rec_user("hi"), cwd=cwd)])
    assert srv.project_dir_for_cwd(tmp_path, cwd) == d
    assert srv.project_dir_for_cwd(tmp_path, "/nowhere") is None


def test_improve_never_runs_inside_its_own_retrospective(monkeypatch, tmp_path):
    monkeypatch.setenv("CDL_IMPROVE_RUN", "1")
    monkeypatch.setattr(srv, "find_claude", lambda: "/bin/false")
    assert srv.spawn_improve(str(tmp_path), None) is None


def test_improve_respects_the_kill_switch(monkeypatch, tmp_path):
    monkeypatch.delenv("CDL_IMPROVE_RUN", raising=False)
    monkeypatch.setenv("CDL_IMPROVE", "0")
    assert srv.improve_enabled() is False
    assert srv.spawn_improve(str(tmp_path), None) is None


def test_improve_skips_short_or_missing_transcripts(monkeypatch, tmp_path):
    monkeypatch.delenv("CDL_IMPROVE_RUN", raising=False)
    monkeypatch.delenv("CDL_IMPROVE", raising=False)
    monkeypatch.setattr(srv, "find_claude", lambda: "/bin/false")
    monkeypatch.setattr(srv, "addon_installed", lambda a, root=None: True)
    spawned = []
    monkeypatch.setattr(srv.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    short = tmp_path / "s.jsonl"
    short.write_text("{}\n")                              # far under the threshold
    assert srv.spawn_improve(str(tmp_path), short) is None
    assert srv.spawn_improve(str(tmp_path), tmp_path / "gone.jsonl") is None
    assert spawned == []


def test_new_claude_terminal_pins_its_session_id(monkeypatch, tmp_path):
    """The retrospective once analysed a distill hook's transcript instead of
    the session that closed: "newest file in the project" loses to any hook
    that runs its own claude at SessionEnd. The id is now chosen up front."""
    monkeypatch.setattr(srv, "find_claude", lambda: "/usr/bin/claude")
    seen = {}

    class FakeTerm:
        def __init__(self, argv, cwd, **kw):
            seen["argv"] = argv
            self.id, self.alive = "t", True
    monkeypatch.setattr(srv, "PosixTerm", FakeTerm)
    monkeypatch.setattr(srv, "WindowsTerm", FakeTerm)
    monkeypatch.setattr(srv, "TERMS", {})
    srv.start_term("claude", str(tmp_path))
    argv = seen["argv"]
    sid = argv[argv.index("--session-id") + 1]
    assert re.fullmatch(r"[0-9a-f-]{36}", sid)


# ---------------------------------------------------------------- config pane

def test_front_matter_reads_name_and_description(tmp_path):
    f = tmp_path / "a.md"
    f.write_text("---\nname: coder\ndescription: Writes code.\n"
                 "tools: Read, Grep\n---\n\n# body\n")
    fm = srv.read_frontmatter(f)
    assert fm["name"] == "coder" and fm["description"] == "Writes code."
    f.write_text("no front matter\n# Heading\n")
    assert srv.read_frontmatter(f) == {}
    assert srv.first_heading(f) == "Heading"


def test_config_inventory_separates_resident_from_on_demand(tmp_path):
    root = tmp_path / ".claude"
    (root / "rules").mkdir(parents=True)
    (root / "agents").mkdir()
    (root / "skills" / "graphify").mkdir(parents=True)
    (root / "CLAUDE.md").write_text("x" * 4000)
    (root / "rules" / "workflow.md").write_text("# Workflow\n" + "y" * 2000)
    (root / "agents" / "coder.md").write_text(
        "---\nname: coder\ndescription: Writes code.\n---\n" + "z" * 8000)
    (root / "skills" / "graphify" / "SKILL.md").write_text(
        "---\nname: graphify\ndescription: Graphs things.\n---\n" + "w" * 8000)

    inv = srv.config_inventory(root)
    by = {g["key"]: g for g in inv["groups"]}
    assert [i["name"] for i in by["skills"]["items"]] == ["graphify"]
    assert by["memory"]["items"][1]["description"] == "Workflow"   # heading fallback

    # instruction files cost their whole body every turn ...
    claude_md = by["memory"]["items"][0]
    assert claude_md["resident"] == claude_md["tokens"] > 900
    # ... an agent costs only its description until it is dispatched
    coder = by["agents"]["items"][0]
    assert coder["resident"] < 10 < coder["tokens"]
    assert inv["ondemand"] > inv["resident"]


def test_config_inventory_flags_hooks_nothing_points_at(tmp_path):
    root = tmp_path / ".claude"
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "orphan.sh").write_text("#!/bin/sh\n")
    (root / "hooks" / "live.sh").write_text("#!/bin/sh\n")
    (root / "settings.json").write_text(json.dumps({"hooks": {"SessionEnd": [
        {"hooks": [{"type": "command",
                    "command": '"' + str(root / "hooks" / "live.sh") + '"'}]}]}}))
    # a settings.local.json without hooks must not erase the registration
    (root / "settings.local.json").write_text(json.dumps({"permissions": {}}))

    hooks = {i["name"]: i for g in srv.config_inventory(root)["groups"]
             if g["key"] == "hooks" for i in g["items"]}
    assert hooks["live"]["event"] == "SessionEnd"
    assert hooks["orphan"]["event"] is None


def test_config_view_skips_a_project_claude_dir_with_nothing_in_it(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(srv, "CLAUDE_ROOT", tmp_path / ".claude")
    (tmp_path / ".claude").mkdir()
    proj = tmp_path / "proj" / ".claude"
    proj.mkdir(parents=True)
    (proj / "plan.md").write_text("- [ ] a\n")        # not a config component
    assert srv.config_view(str(tmp_path / "proj"))["project"] is None
    (proj / "agents").mkdir()
    (proj / "agents" / "x.md").write_text("---\nname: x\ndescription: d\n---\n")
    assert srv.config_view(str(tmp_path / "proj"))["project"]["count"] == 1


def test_mcp_servers_come_from_claude_json_not_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(srv, "CLAUDE_ROOT", tmp_path / ".claude")
    (tmp_path / ".claude.json").write_text(json.dumps({
        "mcpServers": {"garmin": {"type": "stdio", "command": "x",
                                  "env": {"TOKEN": "sekrit"}}},
        "projects": {str(tmp_path / "proj"): {
            "mcpServers": {"datagouv": {"type": "http", "url": "https://x"}}}}}))
    assert srv.mcp_servers(tmp_path / ".claude") == {"garmin": "stdio"}
    assert srv.mcp_servers(None, scope=tmp_path / "proj") == {"datagouv": "http"}


def test_config_reports_project_mcp_even_without_a_project_claude_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(srv, "CLAUDE_ROOT", tmp_path / ".claude")
    (tmp_path / ".claude").mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    (tmp_path / ".claude.json").write_text(json.dumps({"projects": {
        str(proj): {"mcpServers": {"datagouv": {"type": "http"}}}}}))
    inv = srv.config_view(str(proj))["project"]
    assert [i["name"] for g in inv["groups"] for i in g["items"]] == ["datagouv"]


def test_mcp_inventory_never_leaks_args_or_env(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(srv, "CLAUDE_ROOT", tmp_path / ".claude")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {
        "s": {"type": "stdio", "command": "/bin/x",
              "args": ["--key", "AKIA-DO-NOT-LEAK"],
              "env": {"API_KEY": "sk-do-not-leak"}}}}))
    blob = json.dumps(srv.config_view())
    assert "DO-NOT-LEAK" not in blob and "sk-do-not-leak" not in blob
    assert "/bin/x" not in blob


def test_empty_retrospectives_are_not_offered_as_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "IMPROVE_DIR", tmp_path)
    d = tmp_path / "proj"
    d.mkdir()
    stale = d / "2026-01-01_0900.md"
    stale.write_text("# Retrospective\n")                 # header only
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    real = d / "2026-01-02_0900.md"
    real.write_text("# Retrospective\n\n" + "finding. " * 60)
    names = [r["name"] for r in srv.improve_reports("proj")["reports"]]
    assert names == [real.name]

    fresh = d / "2026-01-03_0900.md"                      # still being written
    fresh.write_text("# Retrospective\n")
    assert fresh.name in [r["name"] for r in srv.improve_reports("proj")["reports"]]


def test_hook_name_resolves_through_an_interpreter(tmp_path):
    assert srv.hook_script_name(["python3", "/a/pre-compact.py"]) == "pre-compact.py"
    assert srv.hook_script_name(["/a/protect-files.sh"]) == "protect-files.sh"
    assert srv.hook_script_name(["node", "--enable-source-maps", "/a/x.mjs"]) == "x.mjs"
    assert srv.hook_script_name(["some-binary"]) == "some-binary"


def test_helper_scripts_in_hooks_are_not_flagged_as_orphans(tmp_path):
    root = tmp_path / ".claude"
    (root / "hooks").mkdir(parents=True)
    (root / "hooks" / "lib.sh").write_text("#!/bin/sh\n# a linter other hooks call\n")
    (root / "hooks" / "guard.sh").write_text(
        "#!/bin/sh\n# reads the payload\ncat | grep tool_input\n")
    (root / "hooks" / "declared.py").write_text('"""Hook Event: PreCompact"""\n')
    (root / "settings.json").write_text("{}")

    got = {i["name"]: i for g in srv.config_inventory(root)["groups"]
           if g["key"] == "hooks" for i in g["items"]}
    assert got["lib"]["orphan"] is False          # helper, not a hook
    assert got["guard"]["orphan"] is True         # consumes a hook payload
    assert got["declared"]["orphan"] is True
    assert "PreCompact" in got["declared"]["description"]


def test_config_inventory_counts_nested_rules(tmp_path):
    """Claude Code loads rules/ recursively, so a subfolder is resident too."""
    root = tmp_path / ".claude"
    (root / "rules" / "pipeline").mkdir(parents=True)
    (root / "rules" / "top.md").write_text("# Top\n" + "x" * 400)
    (root / "rules" / "pipeline" / "workflow.md").write_text("# Flow\n" + "y" * 4000)
    mem = [g for g in srv.config_inventory(root)["groups"] if g["key"] == "memory"][0]
    names = {i["name"]: i for i in mem["items"]}
    assert set(names) == {"top", "pipeline/workflow"}
    assert names["pipeline/workflow"]["always"] is True
    assert names["pipeline/workflow"]["resident"] > names["top"]["resident"]


# ---------------------------------------------------------------- figure review

@pytest.fixture
def figure(plan_project):
    img = plan_project / "fig.png"
    img.write_bytes(b"\x89PNG fake v1")
    return img


def test_review_roundtrip_clamps_and_numbers(figure):
    d = srv.review_write(str(figure), [
        {"type": "point", "x": 0.25, "y": 1.7, "text": "bigger label"},
        {"type": "region", "x": -1, "y": 0.1, "w": 0.5, "h": 0.2,
         "status": "bogus", "text": "drop this band"}], 0)
    assert d["revision"] == 1 and not d["stale"]
    a, b = d["comments"]
    assert (a["n"], a["y"], a["status"]) == (1, 1.0, "open")
    assert (b["n"], b["x"], b["w"], b["status"]) == (2, 0.0, 0.5, "open")
    saved = json.loads((figure.parent / ".review" / "fig.png.json").read_text())
    assert saved["figure"]["content_hash"] == d["content_hash"]
    assert figure.read_bytes() == b"\x89PNG fake v1"          # never rewritten


def test_review_flags_a_regenerated_figure(figure):
    srv.review_write(str(figure), [{"type": "point", "x": .5, "y": .5}], 0)
    figure.write_bytes(b"\x89PNG fake v2")
    assert srv.review_read(str(figure))["stale"] is True


def test_review_refuses_a_stale_revision(figure):
    srv.review_write(str(figure), [], 0)
    with pytest.raises(ValueError, match="changed on disk"):
        srv.review_write(str(figure), [], 0)


def test_review_concurrent_writes_at_one_revision_admit_exactly_one(figure):
    import concurrent.futures as cf
    def save(i):
        try:
            srv.review_write(str(figure), [{"type": "point", "x": .1, "y": .1, "text": str(i)}], 0)
            return True
        except ValueError:
            return False
    with cf.ThreadPoolExecutor(8) as ex:
        wins = list(ex.map(save, range(16)))
    assert wins.count(True) == 1
    assert srv.review_read(str(figure))["revision"] == 1


def test_pdf_review_keeps_page_numbers(plan_project):
    pdf = plan_project / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    d = srv.review_write(str(pdf), [
        {"type": "region", "x": .1, "y": .2, "w": .3, "h": .1, "page": 4, "text": "table 2 notes"},
        {"type": "point", "x": .5, "y": .5, "text": "no page given"}], 0)
    assert [c.get("page") for c in d["comments"]] == [4, None]
    saved = json.loads((plan_project / ".review" / "paper.pdf.json").read_text())
    assert "page" in saved["coordinates"]
    for bad in (0, -1, "3", 2.5, True):
        with pytest.raises(ValueError):
            srv.review_write(str(pdf), [{"type": "point", "x": 0, "y": 0, "page": bad}], None)


def test_review_rejects_bad_input(figure, plan_project):
    with pytest.raises(ValueError):
        srv.review_write(str(figure), [{"type": "arrow", "x": 0, "y": 0}], 0)
    with pytest.raises(ValueError):
        srv.review_write(str(figure), [{"type": "point", "x": "a", "y": 0}], 0)
    notes = plan_project / "notes.md"
    notes.write_text("x")
    with pytest.raises(ValueError):
        srv.review_read(str(notes))                           # not an image or PDF
    with pytest.raises(ValueError):
        srv.review_read("/etc/hosts.png")                     # outside $HOME


def test_every_kernel32_call_has_a_ctypes_signature():
    """An undeclared kernel32 function gets its arguments as 32-bit C ints, so
    a 64-bit HANDLE or pointer raises "argument 1: OverflowError: int too long
    to convert" on Windows. This runs anywhere: it reads the source."""
    import re
    src = (HERE.parent / "winconpty.py").read_text()
    called = set(re.findall(r"k32\.(\w+)\(", src))
    declared = set(re.findall(r'\(\s*"(\w+)",', src))
    assert called, "no kernel32 calls found — pattern out of date"
    assert called <= declared, f"missing argtypes: {sorted(called - declared)}"


# ---------------------------------------------------------------- add-ons

def test_shipped_addons_manifest_is_complete():
    data = json.loads((HERE.parent / "addons.json").read_text())
    ids = [a["id"] for a in data["addons"]]
    assert len(ids) == len(set(ids))
    for a in data["addons"]:
        assert srv.ADDON_ID_RE.fullmatch(a["id"]), a["id"]
        assert a["check"]["kind"] in ("skill", "command", "plugin", "statusline", "hook", "mcp", "program", "venv"), a["id"]
        for plat in ("posix", "windows"):
            assert a["install"][plat], f"{a['id']} has no {plat} commands"
        assert a["source"].startswith("https://"), a["id"]
    used = {a["id"] for a in data["addons"] if a.get("used_by_app")}
    assert used == {"graphify", "improve"}   # the tees edit settings.json: opt-in only
    pre = {a["id"] for a in data["addons"] if a.get("default")}
    assert pre == {"taste-skill", "hallmark", "obsidian"}   # caveman changes every reply: opt-in
    assert {a["id"]: a.get("badge") for a in data["addons"]}["caveman"] == "recommended only for coding"


def test_addon_detection_by_kind(tmp_path):
    root = tmp_path / ".claude"
    (root / "skills" / "graphify").mkdir(parents=True)
    (root / "skills" / "graphify" / "SKILL.md").write_text("x")
    (root / "skills" / "empty").mkdir()                     # no SKILL.md
    (root / "commands").mkdir()
    (root / "commands" / "improve.md").write_text("x")
    (root / "plugins").mkdir()
    (root / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"ponytail@ponytail": []}}))
    ok = lambda kind, name: srv.addon_installed({"kind": kind, "name": name}, root)
    assert ok("skill", "graphify") and not ok("skill", "empty")
    assert ok("command", "improve") and not ok("command", "nope")
    assert ok("plugin", "ponytail@ponytail") and not ok("plugin", "codex@openai-codex")
    assert not ok("skill", "../skills/graphify")             # no path games
    assert not ok("weird", "graphify")


def test_addons_status_reports_missing_prerequisites(tmp_path, monkeypatch):
    manifest = tmp_path / "addons.json"
    manifest.write_text(json.dumps({"addons": [
        {"id": "x", "check": {"kind": "skill", "name": "x"},
         "needs": ["definitely-not-a-real-program-cdl"],
         "install": {"posix": ["echo hi"], "windows": ["echo hi"]}},
        {"id": "Bad Id!", "check": {"kind": "skill", "name": "y"}}]}))
    st = srv.addons_status(root=tmp_path / ".claude", manifest=manifest)
    assert [a["id"] for a in st["addons"]] == ["x"]           # invalid id dropped
    a = st["addons"][0]
    assert a["installed"] is False and a["commands"] == ["echo hi"]
    assert a["missing_needs"] == ["definitely-not-a-real-program-cdl"]


def test_improve_is_skipped_when_the_command_is_not_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "CLAUDE_ROOT", tmp_path / ".claude")
    monkeypatch.setattr(srv, "improve_enabled", lambda: True)
    monkeypatch.delenv("CDL_IMPROVE_RUN", raising=False)
    called = []
    monkeypatch.setattr(srv, "find_claude", lambda: called.append(1) or "/bin/true")
    assert srv.spawn_improve(str(tmp_path), None) is None
    assert called == []                   # bailed out before looking for claude


def _joined_install_lines(plat):
    """Every line the pane can send: install, reinstall, and prerequisites."""
    data = json.loads((HERE.parent / "addons.json").read_text())
    out = {}
    oses = ("windows", "windows-nowinget") if plat == "windows" else ("mac", "linux")
    for key, pr in data.get("prerequisites", {}).items():
        for o in oses:
            if pr["install"].get(o):
                out[f"prereq {key}:{o}"] = " && ".join(pr["install"][o])
    # {hooks} as the server fills it, with a path that needs quoting
    hooks = srv.hooks_cmd(exe="/Apps/My Python/python3", here="/Users/Jean Dupont/ember",
                          frozen=False, windows=plat == "windows")
    for a in data["addons"]:
        for key in ("install", "reinstall"):
            if a.get(key):
                out[f"{a['id']}:{key}"] = " && ".join(a[key][plat]).replace("{hooks}", hooks) \
                    .replace("{appdata}", '"/Users/Jean Dupont/Library/Application Support/claude-devtools"')
    return out


@posix_only
@pytest.mark.parametrize("shell", ["sh", "bash", "zsh"])
def test_posix_install_lines_parse_in_real_shells(shell):
    """The pane chains an add-on's commands into one line. `echo (x)` once
    broke ponytail/codex/frontend-design with a syntax error: parse them all."""
    import shutil
    import subprocess
    if not shutil.which(shell):
        pytest.skip(f"{shell} not installed")
    for aid, line in _joined_install_lines("posix").items():
        r = subprocess.run([shell, "-n", "-c", line], capture_output=True, text=True)
        assert r.returncode == 0, f"{aid}: {r.stderr.strip()}"


def test_windows_install_lines_are_safe_to_chain_in_cmd():
    """cmd.exe can't be run here, so lint the two traps that bit us: an `if`
    swallows every `&& …` after it (so /improve never downloaded), and an
    npm-installed `claude` is a .cmd that must be CALLed or it ends the line."""
    import re
    for aid, line in _joined_install_lines("windows").items():
        assert not re.search(r"(^|&&|\(|\|\|)\s*if\s", line), f"{aid}: bare if"
        for m in re.finditer(r"(^|&&|\(|\|\|)\s*(\S+)", line):
            # npm-installed CLIs are .cmd wrappers too
            assert m.group(2) not in ("claude", "npm", "npx", "codex"), \
                f"{aid}: `{m.group(2)}` without `call`"
        assert line.count("(") == line.count(")"), aid


def test_reinstall_falls_back_to_install_and_node_hooks_need_node(tmp_path):
    manifest = tmp_path / "addons.json"
    manifest.write_text(json.dumps({"addons": [
        {"id": "a", "check": {"kind": "skill", "name": "a"},
         "install": {"posix": ["i"], "windows": ["i"]}},
        {"id": "b", "check": {"kind": "skill", "name": "b"},
         "install": {"posix": ["i"], "windows": ["i"]},
         "reinstall": {"posix": ["r"], "windows": ["r"]}}]}))
    st = {a["id"]: a for a in srv.addons_status(root=tmp_path, manifest=manifest)["addons"]}
    assert st["a"]["reinstall"] == ["i"] and st["b"]["reinstall"] == ["r"]
    shipped = {a["id"]: a for a in json.loads((HERE.parent / "addons.json").read_text())["addons"]}
    for aid in ("ponytail", "codex"):          # their hooks are `node …`
        assert "node" in shipped[aid]["needs"], aid


def test_every_need_has_a_prerequisite_recipe():
    data = json.loads((HERE.parent / "addons.json").read_text())
    pre = data["prerequisites"]
    for a in data["addons"]:
        for n in a.get("needs", []):
            assert n in pre, f"{a['id']} needs {n}, but addons.json has no recipe"
    for key, pr in pre.items():
        for n in pr.get("needs", []):
            assert n in pre, f"prerequisite {key} needs unknown {n}"
        for o in ("mac", "linux", "windows"):
            assert pr["install"].get(o) or pr.get("note", {}).get(o), \
                f"{key}: no command and no note for {o}"


def test_addons_status_lists_prerequisites_for_this_os(tmp_path):
    manifest = tmp_path / "addons.json"
    manifest.write_text(json.dumps({"addons": [], "prerequisites": {
        "definitely-not-a-real-program-cdl": {
            "name": "X", "install": {"mac": ["m"], "linux": ["l"], "windows": ["w"]},
            "needs": ["node"]}}}))
    st = srv.addons_status(root=tmp_path, manifest=manifest)
    x = st["prerequisites"]["definitely-not-a-real-program-cdl"]
    want = {"windows": "w", "mac": "m", "linux": "l"}[st["os"]]
    assert x["installed"] is False and x["commands"] == [want]
    assert x["needs"] == ["node"]


def test_every_winget_recipe_has_a_no_winget_fallback():
    """winget isn't on every Windows PC ("winget n'est pas reconnu")."""
    pre = json.loads((HERE.parent / "addons.json").read_text())["prerequisites"]
    for key, pr in pre.items():
        win = " ".join(pr["install"].get("windows", []))
        if "winget" in win:
            fb = " ".join(pr["install"].get("windows-nowinget", []))
            assert fb and "winget" not in fb, f"{key}: no fallback without winget"


def test_windows_without_winget_gets_the_fallback(tmp_path, monkeypatch):
    manifest = tmp_path / "addons.json"
    manifest.write_text(json.dumps({"addons": [], "prerequisites": {"zz": {
        "install": {"windows": ["winget install zz"],
                    "windows-nowinget": ["powershell zz"]}}}}))
    monkeypatch.setattr(srv, "host_os", lambda: "windows")
    monkeypatch.setattr(srv, "program_on_path", lambda n: False)
    st = srv.addons_status(root=tmp_path, manifest=manifest)
    assert st["prerequisites"]["zz"]["commands"] == ["powershell zz"]
    monkeypatch.setattr(srv, "program_on_path", lambda n: n == "winget")
    st = srv.addons_status(root=tmp_path, manifest=manifest)
    assert st["prerequisites"]["zz"]["commands"] == ["winget install zz"]


# ---------------------------------------------------------------- term lifecycle

def test_term_cap_refuses_before_spawning(monkeypatch):
    spawned = []

    class Fake:
        def __init__(self, *a, **k):
            spawned.append(1)
            self.id, self.alive = str(len(spawned)), True
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setattr(srv, "HAS_PTY", True)
    monkeypatch.setattr(srv, "PosixTerm", Fake)
    monkeypatch.setattr(srv, "TERMS", {})
    for _ in range(srv.MAX_TERMS):
        srv.start_term("shell", None)
    with pytest.raises(RuntimeError):
        srv.start_term("shell", None)
    assert len(spawned) == srv.MAX_TERMS       # the refused one never forked


@pytest.mark.skipif(not getattr(srv, "HAS_PTY", False), reason="POSIX pty only")
def test_child_that_exits_by_itself_is_reaped():
    t = srv.PosixTerm(["/bin/sh", "-c", "echo bye"], "/tmp")
    deadline = time.time() + 5
    while not t._finished and time.time() < deadline:
        time.sleep(0.05)
    assert t._finished and not t.alive
    with pytest.raises(ChildProcessError):     # already reaped: no zombie
        os.waitpid(t.pid, os.WNOHANG)


def test_viz_missing_override_dir_returns_empty():
    d = Path.home() / ".cdl-test-gone-viz"
    files, where = srv.viz_list(str(d))
    assert files == [] and where == d


def test_viz_retries_interrupted_scan_without_duplicates(tmp_path, monkeypatch):
    """An interruption after one result restarts with an empty accumulator."""
    f = tmp_path / "figure.png"
    f.write_bytes(b"image")
    monkeypatch.setattr(srv, "VIZ_DIR", tmp_path)
    calls = []

    def interrupted(path):
        calls.append(path)
        yield f
        if len(calls) == 1:
            raise InterruptedError(4, "Interrupted system call")

    monkeypatch.setattr(Path, "iterdir", interrupted)
    files, where = srv.viz_list()
    assert where == tmp_path and len(calls) == 2
    assert [x["name"] for x in files] == ["figure.png"]


def test_viz_persistent_interruption_stops_retrying(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "VIZ_DIR", tmp_path)
    calls = []

    def interrupted(path):
        calls.append(path)
        raise InterruptedError(4, "Interrupted system call")

    monkeypatch.setattr(Path, "iterdir", interrupted)
    with pytest.raises(InterruptedError):
        srv.viz_list()
    assert len(calls) == 2


@posix_only
def test_terminal_backpressure_has_deadline(monkeypatch):
    """A real PTY with nobody draining input must not hold an HTTP thread."""
    import tty
    master, slave = srv.pty.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    t = srv.PosixTerm.__new__(srv.PosixTerm)
    t.fd, t.alive, t._finished = master, True, False
    t.cond, t._write_lock = threading.Condition(), threading.Lock()
    t.WRITE_TIMEOUT = 0.1
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            t.write(b"x" * 2_000_000)
        assert time.monotonic() - start < 1.0
        assert not t._write_lock.locked()
    finally:
        os.close(master)
        os.close(slave)


@posix_only
def test_terminal_slow_reader_gets_whole_paste():
    """The deadline counts time without progress, not total time: a child
    draining slowly must receive a paste that takes longer than the timeout."""
    import tty
    master, slave = srv.pty.openpty()
    tty.setraw(slave)
    os.set_blocking(master, False)
    t = srv.PosixTerm.__new__(srv.PosixTerm)
    t.fd, t.alive, t._finished = master, True, False
    t.cond, t._write_lock = threading.Condition(), threading.Lock()
    t.WRITE_TIMEOUT = 0.3
    # bigger than any kernel pty buffer (Linux takes ~68 KB at once)
    paste, got = b"y" * 262_144, bytearray()

    def drain():                    # ~160 KB/s whatever the chunk size: ~1.6 s
        while len(got) < len(paste):
            chunk = os.read(slave, 4096)
            got.extend(chunk)
            time.sleep(0.025 * len(chunk) / 4096)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    start = time.monotonic()
    try:
        t.write(paste)
        assert time.monotonic() - start > t.WRITE_TIMEOUT
        reader.join(10)
        assert bytes(got) == paste
    finally:
        os.close(master)
        os.close(slave)


@posix_only
def test_terminal_partial_writes_and_transient_readiness(monkeypatch):
    t = srv.PosixTerm.__new__(srv.PosixTerm)
    t.fd, t.alive, t._finished = 123, True, False
    t.cond, t._write_lock = threading.Condition(), threading.Lock()
    got, calls = bytearray(), []
    monkeypatch.setattr(srv.select, "select", lambda *args: ([], [123], []))

    def partial(fd, data):
        calls.append(1)
        if len(calls) == 2:
            raise BlockingIOError()
        if len(calls) == 3:
            raise InterruptedError()
        got.extend(data[:2])
        return min(2, len(data))

    monkeypatch.setattr(srv.os, "write", partial)
    t.write(b"abcdefg")
    assert got == b"abcdefg"
    t._finished = True
    with pytest.raises(BrokenPipeError):
        t.write(b"must not reach a recycled fd")
    assert got == b"abcdefg"


@posix_only
def test_nonblocking_terminal_still_exchanges_input_and_output():
    """Exercise the real reader pump after making the PTY nonblocking."""
    t = srv.PosixTerm(["/bin/sh", "-c", 'read line; printf "received:%s\\n" "$line"'], "/tmp")
    try:
        t.write(b"hello\n")
        deadline = time.monotonic() + 3
        with t.cond:
            while b"received:hello" not in t.buf and time.monotonic() < deadline:
                t.cond.wait(0.05)
            assert b"received:hello" in t.buf
    finally:
        t.close_gracefully(grace=0.1)


@pytest.mark.parametrize("error, status", [(TimeoutError("blocked"), 504),
                                          (BrokenPipeError("closed"), 410)])
def test_terminal_input_http_reports_failure(http_server, monkeypatch, error, status):
    class FailedTerm:
        def write(self, data):
            raise error

    monkeypatch.setattr(srv, "TERMS", {"failed": FailedTerm()})
    code, body = fetch(http_server + "/api/term/input", method="POST",
                       headers={"X-Devtools-Token": "a" * 48,
                                "Content-Type": "application/json"},
                       body=json.dumps({"id": "failed", "data": "eA=="}).encode())
    assert code == status and str(error) in json.loads(body)["error"]


def test_non_command_hooks_are_named_by_type():
    reg = srv.hook_registrations({"hooks": {
        "PermissionRequest": [{"hooks": [{"type": "http", "url": "https://hooks.example/x"}]}],
        "Stop": [{"hooks": [{"type": "prompt", "prompt": "check"}]}]}})
    assert reg == {"PermissionRequest": ["http: hooks.example"], "Stop": ["prompt"]}
    assert "PermissionRequest" in srv.HOOK_EVENTS and len(srv.HOOK_EVENTS) == 33


def test_one_version_everywhere():
    import re
    cff = (HERE.parent / "CITATION.cff").read_text()
    assert re.search(r'^version: "([^"]+)"', cff, re.M).group(1) == srv.VERSION
    assert srv.Handler.server_version.endswith("/" + srv.VERSION)


# ---------------------------------------------------------------- search

@pytest.fixture
def search_root(tmp_path):
    d = tmp_path / "projects" / "-Users-x-proj"
    write_session(d / "s1.jsonl", [rec_user('say "normal mode" please'),
                                   rec_assistant([{"type": "text", "text": "Thèse chapter done"}])])
    write_session(d / "s1" / "subagents" / "agent-a1.jsonl",
                  [rec_assistant([{"type": "text", "text": "subagent found the needle"}])])
    write_session(tmp_path / "projects" / "-Users-x-other" / "s2.jsonl", [rec_user("needle elsewhere")])
    return tmp_path


def test_search_finds_quoted_text_accents_and_subagents(search_root):
    assert [r["session"] for r in srv.search_all(search_root, '"normal mode"')] == ["s1"]
    assert srv.search_all(search_root, "THÈSE")[0]["type"] == "assistant"      # non-ASCII path
    hits = srv.search_all(search_root, "needle")
    assert {(r["session"], r.get("agent")) for r in hits} == {("s1", "agent-a1.jsonl"), ("s2", None)}
    scoped = srv.search_all(search_root, "needle", project="-Users-x-proj")
    assert [r.get("agent") for r in scoped] == ["agent-a1.jsonl"]


def test_search_precheck_spans_chunk_boundaries(search_root, monkeypatch):
    monkeypatch.setattr(srv, "SEARCH_CHUNK", 7)      # "needle" straddles every chunk
    assert len(srv.search_all(search_root, "needle")) == 2
    assert srv.search_all(search_root, "absent-word") == []


def test_session_json_is_cached_until_the_file_changes(tmp_path, monkeypatch):
    f = tmp_path / "s.jsonl"
    write_session(f, [rec_user("hello")])
    calls = []
    real = srv.live_state
    monkeypatch.setattr(srv, "live_state", lambda p: calls.append(p) or real(p))
    monkeypatch.setattr(srv, "_session_cache", {})
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    a = srv.session_json(f)
    assert srv.session_json(f) is a and len(calls) == 1          # hit
    with open(f, "a") as fh:                                      # live session grows
        fh.write(json.dumps(rec_user("more", uuid="u2")) + "\n")
    assert b"more" in srv.session_json(f) and len(calls) == 2
    assert json.loads(a)["entries"] == srv.parse_session(f)["entries"][:1]
    assert json.loads(a)["cursor"]                                # the first poll can patch


# ---------------------------------------------------------------- tees (tools/devtools_hooks.py)

def _hooks_mod(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("cdl_hooks", HERE.parent / "tools" / "devtools_hooks.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for k, v in {"APP_DIR": tmp_path, "STATUS_DIR": tmp_path / "status",
                 "EVENTS": tmp_path / "events.jsonl", "INNER": tmp_path / "inner.json",
                 "GUARDS": tmp_path / "guards.jsonl",
                 "SETTINGS": tmp_path / "settings.json"}.items():
        monkeypatch.setattr(m, k, v)
    return m


def test_event_tee_keeps_metadata_never_inputs(tmp_path, monkeypatch):
    m = _hooks_mod(tmp_path, monkeypatch)
    m.event(json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash",
                        "tool_input": {"command": "export API_KEY=sk-secret"}}))
    line = (tmp_path / "events.jsonl").read_text()
    assert "Bash" in line and "sk-secret" not in line and "tool_input" not in line


def test_statusline_tee_saves_status_and_runs_the_wrapped_line(tmp_path, monkeypatch, capsys):
    m = _hooks_mod(tmp_path, monkeypatch)
    (tmp_path / "inner.json").write_text(json.dumps({"command": "cat"}))
    payload = json.dumps({"session_id": "abc", "rate_limits": {"five_hour": {"used_percentage": 42}}})
    assert m.statusline(payload) == 0
    assert capsys.readouterr().out == payload                    # passed through unchanged
    assert json.loads((tmp_path / "status" / "abc.json").read_text())["rate_limits"]


def test_tee_install_wraps_and_uninstall_restores(tmp_path, monkeypatch):
    m = _hooks_mod(tmp_path, monkeypatch)
    (tmp_path / "settings.json").write_text(json.dumps(
        {"statusLine": {"type": "command", "command": "my-line"}, "hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "mine.sh"}]}]}}))
    m.install_statusline(); m.install_events(); m.install_events()      # idempotent
    st = json.loads((tmp_path / "settings.json").read_text())
    assert "devtools_hooks.py" in st["statusLine"]["command"]
    assert srv.addon_installed({"kind": "statusline", "name": "devtools_hooks.py"}, tmp_path)
    assert srv.addon_installed({"kind": "hook", "name": "devtools_hooks.py"}, tmp_path)
    assert sum("devtools_hooks.py" in json.dumps(e) for e in st["hooks"]["Stop"]) == 1
    m.uninstall_statusline(); m.uninstall_events()
    st = json.loads((tmp_path / "settings.json").read_text())
    assert st == {"statusLine": {"type": "command", "command": "my-line"},
                  "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine.sh"}]}]}}
    assert (tmp_path / "settings.json.bak-devtools").exists()


def test_official_limits_and_events_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)
    monkeypatch.setattr(srv, "EVENTS_FILE", tmp_path / "events.jsonl")
    assert srv.official_limits() is None
    (tmp_path / "status").mkdir()
    f = tmp_path / "status" / "s.json"
    f.write_text(json.dumps({"session_id": "s", "rate_limits": {"five_hour": {"used_percentage": 42}}}))
    assert srv.official_limits()["five_hour"]["used_percentage"] == 42
    old = time.time() - srv.STATUS_TTL - 5
    os.utime(f, (old, old))
    assert srv.official_limits() is None                          # stale, and no reset time to vouch for it
    assert srv.events_since(0)["enabled"] is False
    (tmp_path / "events.jsonl").write_text('{"a":1}\n{"a":2}\n{"a":')   # last line incomplete
    first = srv.events_since(-1)
    assert first["events"] == [] and first["offset"] > 0          # fresh page starts live
    r = srv.events_since(0)
    assert [e["a"] for e in r["events"]] == [1, 2]
    assert srv.events_since(10**9)["events"] == r["events"]      # rotated: restart at 0


def test_official_limits_stay_until_they_reset(tmp_path, monkeypatch):
    """Only an interactive Claude terminal writes snapshots: during Ember's own runs the last
    reading is kept, with its age, as long as its window has not reset."""
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)
    (tmp_path / "status").mkdir()
    f = tmp_path / "status" / "s.json"
    now = time.time()
    snap = lambda five, seven: f.write_text(json.dumps({"session_id": "s", "rate_limits": {
        "five_hour": {"used_percentage": 42, "resets_at": five}, "seven_day": {"used_percentage": 24, "resets_at": seven}}}))
    snap(now + 3 * 3600, now + 4 * 86400)
    o = srv.official_limits()
    assert o["stale"] is False and o["age"] < 5 and o["five_hour"]["used_percentage"] == 42
    os.utime(f, (now - 1800,) * 2)                                   # written 30 min ago
    o = srv.official_limits()
    assert o["stale"] is True and abs(o["age"] - 1800) <= 2 and o["five_hour"]["used_percentage"] == 42
    assert o["seven_day"]["used_percentage"] == 24 and o["reached"] is None
    snap(now - 60, now + 4 * 86400)
    os.utime(f, (now - 2 * 86400,) * 2)                              # two days old: the 5-hour window has reset
    o = srv.official_limits()
    assert o["five_hour"] is None and o["seven_day"]["used_percentage"] == 24      # the week's still runs
    snap(now - 60, now - 3600)
    assert srv.official_limits() is None                            # both reset: the estimate stands
    snap(now + 3 * 3600, now + 4 * 86400)
    os.utime(f, (now - 9 * 86400,) * 2)
    assert srv.official_limits() is None                            # past 8 days a snapshot is not even read


def test_official_limits_report_a_limit_one_of_our_runs_hit(tmp_path, monkeypatch):
    """run_follow keeps every claude/limit event that says rejected (CLAUDE_LIMIT): the Usage pane
    shows it in red until that window resets, snapshot or not; several → the one that resets last."""
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)                  # no snapshot at all
    now = time.time()
    monkeypatch.setattr(srv, "CLAUDE_LIMIT", {
        "five_hour": {"status": "rejected", "type": "five_hour", "resets_at": now + 3600},
        "seven_day": {"status": "rejected", "type": "seven_day", "resets_at": now + 2 * 86400}})
    o = srv.official_limits()
    assert o["at"] is None and o["age"] is None and o["stale"] is False
    assert o["five_hour"] is None and o["seven_day"] is None
    assert o["reached"] == {"type": "seven_day", "resets_at": now + 2 * 86400}      # the one that resets last
    del srv.CLAUDE_LIMIT["seven_day"]
    assert srv.official_limits()["reached"] == {"type": "five_hour", "resets_at": now + 3600}
    srv.CLAUDE_LIMIT["five_hour"]["resets_at"] = now - 1          # reset since: over
    assert srv.official_limits() is None


LIVE_KEYS = ("entries", "context_series", "context", "totals", "tool_counts", "title", "model")


def _apply(client, r):
    """What the live view does with a tail reply, on plain dicts."""
    if r.get("unchanged"):
        return client
    if r.get("snapshot"):
        return {k: r[k] for k in LIVE_KEYS}
    assert (r["base"], r["series_base"], r["context_base"]) == (
        len(client["entries"]), len(client["context_series"]), len(client["context"]))
    for u in r["updates"]:
        assert client["entries"][u["i"]]["id"] == u["id"]
        client["entries"][u["i"]] = u["e"]
    client["entries"] += r["entries"]
    client["context_series"] += r["context_series"]
    client["context"] += r["context"]
    client.update(totals=r["totals"], tool_counts=r["tool_counts"], title=r["title"], model=r["model"])
    return client


def _full(f):
    d = json.loads(json.dumps(srv.parse_session(f), ensure_ascii=False))
    return {k: d[k] for k in LIVE_KEYS}


def _tail(f, L):
    r = json.loads(srv.session_tail(f, L["key"], L["cursor"]))
    L["key"], L["cursor"] = r["key"], r.get("cursor", L["cursor"])
    return r


def test_live_patches_replay_to_a_full_parse(session_file, tmp_path, monkeypatch):
    """Append a transcript a piece at a time (every line boundary, plus one
    split inside a line); after each poll the patched copy equals a full parse.
    Straddles a poll: a repeated requestId, tool use → result, a compaction
    drop, attachments, a sidechain record and a late custom title."""
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    big = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 200_000,
           "cache_creation_input_tokens": 0}
    small = dict(big, cache_read_input_tokens=40_000)
    extra = [
        rec_attach({"type": "instructions", "files": [{"path": "/p/CLAUDE.md", "content": "y" * 80}]}),
        rec_user("next", uuid="u5"),
        rec_assistant([{"type": "tool_use", "id": "t9", "name": "Read", "input": {"file_path": "/a"}}],
                      rid="r9", usage=big),
        rec_assistant([{"type": "text", "text": "same request"}], rid="r9", usage=big),
        rec_tool_result("t9", "body"),
        {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"},
        rec_assistant([{"type": "text", "text": "after"}], rid="r10", usage=small),
        rec_user("<command-name>/improve</command-name>", uuid="u6"),
        dict(rec_user("# Retrospective"), isMeta=True),             # titled from the row before it
        rec_attach({"type": "queued_command", "prompt": "also X", "origin": {"kind": "human"}}),
        {"type": "custom-title", "customTitle": "Renamed late"},
    ]
    lines = session_file.read_bytes().splitlines(keepends=True) + [
        (json.dumps(r) + "\n").encode() for r in extra]
    f = tmp_path / "live" / "s.jsonl"
    f.parent.mkdir()
    f.write_bytes(b"")
    first = json.loads(srv.session_json(f))
    L = {"key": first["key"], "cursor": first["cursor"]}
    client = {k: first[k] for k in LIVE_KEYS}
    for n, line in enumerate(lines):
        parts = [line[:len(line) // 2], line[len(line) // 2:]] if n == 4 else [line]
        for part in parts:
            with open(f, "ab") as fh:
                fh.write(part)
            r = _tail(f, L)
            assert not r.get("snapshot"), "an append must patch, never resend"
            client = _apply(client, r)
            assert client == _full(f)
    assert client["title"] == "Renamed late" and client["context_series"][-1].get("compaction")
    assert json.loads(srv.session_tail(f, L["key"], L["cursor"])) == {"key": L["key"], "unchanged": True}


def test_late_tool_result_patches_the_earlier_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    f = tmp_path / "s.jsonl"
    use = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}
    write_session(f, [rec_user("go"), rec_assistant([use]), rec_user("and then", uuid="u2")])
    first = json.loads(srv.session_json(f))
    L = {"key": first["key"], "cursor": first["cursor"]}
    with open(f, "a") as fh:                                     # the result lands after the next prompt
        fh.write(json.dumps(rec_tool_result("t1", "a.txt", tur={"stdout": "a.txt"})) + "\n")
    r = _tail(f, L)
    assert r["entries"] == [] and r["base"] == 3
    assert [(u["i"], u["id"], u["e"]["result"]) for u in r["updates"]] == [(1, "t1", "a.txt")]


def test_live_cursor_window_is_bounded(tmp_path, monkeypatch):
    """Only the last LIVE_MARKS cursors patch; older ones get a snapshot, and
    pruning the late-update log never loses a result a current cursor needs."""
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    monkeypatch.setattr(srv, "LIVE_MARKS", 2)
    f = tmp_path / "s.jsonl"
    use = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}
    write_session(f, [rec_user("go")])
    first = json.loads(srv.session_json(f))
    L, cursors = {"key": first["key"], "cursor": first["cursor"]}, []
    client = {k: first[k] for k in LIVE_KEYS}
    for rec in [rec_assistant([use], rid="r1"), rec_assistant([use | {"id": "t2"}], rid="r2"),
                rec_user("more", uuid="u3"), rec_tool_result("t1", "x", tur={"stdout": "late"}),
                rec_tool_result("t2", "y", tur={"stdout": "later"})]:
        cursors.append(L["cursor"])
        with open(f, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        r = _tail(f, L)
        assert not r.get("snapshot")
        client = _apply(client, r)
        assert client == _full(f)
    assert [e.get("result") for e in client["entries"] if e["kind"] == "tool"] == ["late", "later"]
    lv = srv._live[f]
    assert len(lv.marks) == 2 and all(o > next(iter(lv.marks)) for o, _ in lv.upd)    # log pruned too
    old = json.loads(srv.session_tail(f, "", cursors[-3]))
    assert old.get("snapshot") and {k: old[k] for k in LIVE_KEYS} == _full(f)


@pytest.mark.parametrize("how", ["truncate", "rewrite-in-place", "replace"])
def test_live_falls_back_to_a_snapshot_when_the_file_is_rewritten(tmp_path, monkeypatch, how):
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    f = tmp_path / "s.jsonl"
    write_session(f, [rec_user("one"), rec_user("two", uuid="u2"), rec_user("three", uuid="u3")])
    first = json.loads(srv.session_json(f))
    L = {"key": first["key"], "cursor": first["cursor"]}
    if how == "truncate":
        write_session(f, [rec_user("one")])
    elif how == "rewrite-in-place":                              # same inode, longer, other early bytes
        ino = f.stat().st_ino
        body = "".join(json.dumps(rec_user(f"other {i}", uuid=f"x{i}")) + "\n" for i in range(5)).encode()
        with open(f, "r+b") as fh:
            fh.write(body)
        assert f.stat().st_ino == ino
    else:
        g = tmp_path / "new.jsonl"
        write_session(g, [rec_user("replaced"), rec_user("two", uuid="u2"), rec_user("three", uuid="u3"),
                          rec_user("four", uuid="u4")])
        os.replace(g, f)
    r = _tail(f, L)
    assert r.get("snapshot") is True
    assert {k: r[k] for k in LIVE_KEYS} == _full(f)
    assert json.loads(srv.session_tail(f, "", "stale:0")).get("snapshot")    # unknown cursor too


def _paged_session(f, turns=12):
    """Turns of a prompt, a reminder, a queued message, a tool call with its
    result and an answer, with a slash command and an error along the way."""
    recs = []
    for t in range(turns):
        use = {"type": "tool_use", "id": f"t{t}", "name": "Skill" if t == 3 else "Bash", "input": {"n": t}}
        recs += [rec_user(f"prompt {t}", uuid=f"u{t}"),
                 rec_user(" <system-reminder>r</system-reminder>", uuid=f"r{t}"),
                 rec_attach({"type": "queued_command", "prompt": f"also {t}", "origin": {"kind": "human"}}),
                 rec_assistant([use], rid=f"q{t}"),
                 rec_tool_result(f"t{t}", f"out {t}"),
                 rec_assistant([{"type": "text", "text": f"answer {t}"}], rid=f"q{t}")]
        if t == 5:
            recs.append(rec_user("<command-name>/clear</command-name>", uuid="c5"))
    write_session(f, recs)


def test_the_initial_load_sends_the_last_turns_and_stubs_before_them(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    monkeypatch.setattr(srv, "_session_cache", {})
    monkeypatch.setattr(srv, "WINDOW_ENTRIES", 14)
    f = tmp_path / "s.jsonl"
    _paged_session(f)
    full = json.loads(json.dumps(srv.parse_session(f), ensure_ascii=False))["entries"]
    d = json.loads(srv.session_json(f))
    a = d["from"]
    assert 0 < a and len(d["entries"]) == len(full) and d["entries"][a:] == full[a:]
    assert full[a]["kind"] == "user" and full[a]["text"].startswith("prompt")       # a turn start
    assert len(full) - a <= 14 and len(full) - full.index(next(
        e for e in reversed(full[:a]) if e.get("text", "").startswith("prompt"))) > 14
    for e, s in zip(full[:a], d["entries"][:a]):
        assert s.pop("stub") == 1
        assert s == {k: e[k] for k in srv.STUB_FIELDS if e.get(k)} | (
            {"text": "<system-reminder>"} if "<system-reminder>" in e.get("text", "") else {})
    # the stubs keep what turn starts and the jump chips read
    assert [e.get("cmd") for e in d["entries"][:a] if e["kind"] == "command"] == ["/clear"]
    assert any(e.get("queued") for e in d["entries"][:a])
    # ranges fill the stubs back to the full parse, clamped at both ends
    cur = d["cursor"]
    got = json.loads(srv.session_range(f, cur, -5, 3))
    assert got["from"] == 0 and got["entries"] == full[:3]
    assert json.loads(srv.session_range(f, cur, a - 2, 10 ** 6))["entries"] == full[a - 2:]
    assert json.loads(srv.session_range(f, cur, 4, 4))["entries"] == []
    assert json.loads(srv.session_range(f, cur, 0, 0, find="ANSWER 2"))["index"] == next(
        i for i, e in enumerate(full) if e.get("text") == "answer 2")
    assert json.loads(srv.session_range(f, cur, 0, 0, find='"n":7'))["index"] == next(
        i for i, e in enumerate(full) if e.get("id") == "t7")                    # tool input, JSON.stringify spacing
    assert json.loads(srv.session_range(f, cur, 0, 0, find="absent"))["index"] == -1


def test_the_window_keeps_a_whole_last_turn_and_small_sessions_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "WINDOW_ENTRIES", 3)
    E = [{"kind": "user", "text": "p"}] + [{"kind": "assistant", "text": "x"}] * 6
    assert srv.window_start(E) == 0                          # one turn: all of it
    E2 = E + [{"kind": "user", "text": "q"}] + [{"kind": "tool"}] * 5
    assert srv.window_start(E2) == 7                         # longer than the cap, still whole
    assert srv.window_start(E2[:3]) == 0                     # fits
    assert srv.window_start([{"kind": "user", "text": "\ufeff<system-reminder>"}] * 9) == 0   # no prompt
    assert srv.window_start([{"kind": "assistant"}] * 2 + [{"kind": "command", "cmd": "/x"}]
                            + [{"kind": "user", "queued": True, "text": "q"}] * 4) == 2


def test_a_range_for_a_replaced_file_or_an_old_epoch_is_a_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    monkeypatch.setattr(srv, "_session_cache", {})
    monkeypatch.setattr(srv, "WINDOW_ENTRIES", 14)
    f = tmp_path / "s.jsonl"
    _paged_session(f)
    cur = json.loads(srv.session_json(f))["cursor"]
    g = tmp_path / "new.jsonl"
    _paged_session(g, turns=9)
    os.replace(g, f)
    r = json.loads(srv.session_range(f, cur, 0, 5))
    assert r["snapshot"] and r["cursor"] != cur and r["from"] > 0
    full = json.loads(json.dumps(srv.parse_session(f), ensure_ascii=False))["entries"]
    assert len(r["entries"]) == len(full) and r["entries"][r["from"]:] == full[r["from"]:]
    assert json.loads(srv.session_range(f, r["cursor"], 0, 2))["entries"] == full[:2]
    srv._live.clear()                                        # evicted: a new epoch, same bytes
    assert json.loads(srv.session_range(f, r["cursor"], 0, 2)).get("snapshot")
    assert json.loads(srv.session_range(f, "", 0, 0, find="x")).get("snapshot")


def test_a_live_patch_after_a_paged_open_still_appends(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_live", srv.collections.OrderedDict())
    monkeypatch.setattr(srv, "_session_cache", {})
    monkeypatch.setattr(srv, "WINDOW_ENTRIES", 14)
    f = tmp_path / "s.jsonl"
    _paged_session(f)
    d = json.loads(srv.session_json(f))
    with open(f, "a") as fh:
        fh.write(json.dumps(rec_user("prompt new", uuid="un")) + "\n")
    r = json.loads(srv.session_tail(f, d["key"], d["cursor"]))
    assert not r.get("snapshot") and r["base"] == len(d["entries"]) and r["entries"][0]["text"] == "prompt new"


@pytest.mark.skipif(not getattr(srv, "HAS_PTY", False), reason="POSIX pty only")
def test_one_stream_carries_every_terminal(http_server, monkeypatch):
    """A browser allows 6 connections per host: one stream per tab starved
    keystrokes. One stream must carry all terminals, output and exits."""
    import base64
    a = srv.PosixTerm(["/bin/sh", "-c", "echo AAA"], "/tmp")
    b = srv.PosixTerm(["/bin/sh", "-c", "sleep 0.3; echo BBB"], "/tmp")
    monkeypatch.setattr(srv, "TERMS", {a.id: a, b.id: b})
    code, body = fetch(f"{http_server}/api/term/stream?id={a.id}&from=0"
                       f"&id={b.id}&from=0&id=gone&from=0",
                       headers={"X-Devtools-Token": "a" * 48})
    assert code == 200
    out, exits = {a.id: b"", b.id: b""}, set()
    for frame in body.decode().split("\n\n"):
        if frame.startswith("event: exit"):
            exits.add(frame.split("data: ")[1])
        elif frame.startswith("data: "):
            tid, _, b64 = frame[6:].split(" ")
            out[tid] += base64.b64decode(b64)
    assert b"AAA" in out[a.id] and b"BBB" in out[b.id]
    assert exits == {a.id, b.id, "gone"}


def test_quick_edit_off_is_safe_without_a_console():
    # a no-op off Windows; on the Windows CI runner stdin is not a console,
    # so this exercises the ctypes signatures without touching a real window
    srv.quick_edit_off()


# ---------------------------------------------------------------- session guards

def _guarded_project(tmp_path, guards):
    proj = tmp_path / "proj"
    (proj / ".claude" / "state").mkdir(parents=True)
    (proj / ".claude" / "state" / "session-guards.json").write_text(json.dumps(guards))
    return proj


def test_careful_blocks_destructive_commands_only(tmp_path, monkeypatch):
    m = _hooks_mod(tmp_path, monkeypatch)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    proj = _guarded_project(tmp_path, {"careful": {"active": True}})
    bash = lambda c: {"cwd": str(proj), "tool_name": "Bash", "tool_input": {"command": c}}
    for bad in ("rm -rf build", "rm -Rf x", "git push --force", "git push origin main -f",
                "git reset --hard HEAD~1", "git clean -fd", "chmod -R 777 ."):
        assert m.guard_verdict(bash(bad)), bad
    for ok in ("rm notes.txt", "git status", "git push origin main", "ls -rf"):
        assert m.guard_verdict(bash(ok)) is None, ok
    (proj / ".claude" / "state" / "session-guards.json").write_text('{"careful": {"active": false}}')
    assert m.guard_verdict(bash("rm -rf /")) is None


def test_freeze_allows_only_named_folders(tmp_path, monkeypatch):
    m = _hooks_mod(tmp_path, monkeypatch)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    proj = _guarded_project(tmp_path, {"freeze": {"active": True, "allowed_paths": ["paper/"]}})
    edit = lambda f: {"cwd": str(proj), "tool_name": "Edit", "tool_input": {"file_path": f}}
    assert m.guard_verdict(edit(str(proj / "paper" / "main.tex"))) is None
    assert m.guard_verdict(edit("paper/sub/x.tex")) is None                 # relative
    assert m.guard_verdict(edit(str(proj / ".claude" / "plan.md"))) is None  # never frozen out
    assert m.guard_verdict(edit(str(proj / "code" / "a.R")))[0] == "freeze"
    assert m.guard_verdict(edit(str(proj / "paper2" / "x.tex")))             # not a prefix match
    assert m.guard_verdict(edit(str(proj / "paper" / ".." / "code.R")))      # no escaping
    assert m.guard_verdict({"cwd": str(proj), "tool_name": "Read",
                            "tool_input": {"file_path": "/etc/hosts"}}) is None


def test_guard_denies_and_logs_metadata_never_the_command(tmp_path, monkeypatch, capsys):
    m = _hooks_mod(tmp_path, monkeypatch)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    proj = _guarded_project(tmp_path, {"careful": {"active": True}})
    m.guard(json.dumps({"cwd": str(proj), "session_id": "s1", "tool_name": "Bash",
                        "tool_input": {"command": "rm -rf secret-dir-name"}}))
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "/careful off" in out["permissionDecisionReason"]
    line = (tmp_path / "guards.jsonl").read_text()
    assert json.loads(line)["guard"] == "careful" and "secret-dir-name" not in line
    m.guard(json.dumps({"cwd": str(proj), "tool_name": "Bash", "tool_input": {"command": "ls"}}))
    assert capsys.readouterr().out == ""                                     # allowed: silent
    monkeypatch.setattr(srv, "GUARDS_FILE", tmp_path / "guards.jsonl")
    assert srv.events_since(0, path=srv.GUARDS_FILE)["events"][0]["rule"]


def test_event_tee_and_guard_install_independently(tmp_path, monkeypatch):
    m = _hooks_mod(tmp_path, monkeypatch)
    m.install_guard(); m.install_guard()                                    # idempotent
    assert not srv.addon_installed({"kind": "hook", "name": "devtools_hooks.py", "arg": "event"}, tmp_path)
    m.install_events()                  # the guard on PreToolUse must not hide a missing tee
    st = json.loads((tmp_path / "settings.json").read_text())
    pre = json.dumps(st["hooks"]["PreToolUse"])
    assert pre.count("devtools_hooks.py") == 2 and "Bash|Edit" in pre
    assert srv.addon_installed({"kind": "hook", "name": "devtools_hooks.py", "arg": "guard"}, tmp_path)
    m.uninstall_events()
    assert srv.addon_installed({"kind": "hook", "name": "devtools_hooks.py", "arg": "guard"}, tmp_path)
    assert not srv.addon_installed({"kind": "hook", "name": "devtools_hooks.py", "arg": "event"}, tmp_path)
    m.uninstall_guard()
    assert "hooks" not in json.loads((tmp_path / "settings.json").read_text()) or \
        not json.loads((tmp_path / "settings.json").read_text())["hooks"]


def test_event_tee_skips_embers_own_retrospective(tmp_path, monkeypatch):
    m = _hooks_mod(tmp_path, monkeypatch)
    monkeypatch.setenv("CDL_IMPROVE_RUN", "1")
    m.event(json.dumps({"hook_event_name": "Stop", "cwd": "/p"}))
    assert not (tmp_path / "events.jsonl").exists()


def test_mcp_addon_detection(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    root = tmp_path / ".claude"
    root.mkdir()
    check = {"kind": "mcp", "name": "context7"}
    assert not srv.addon_installed(check, root)
    (tmp_path / ".claude.json").write_text(json.dumps(
        {"projects": {"/p": {"mcpServers": {"playwright": {}}}}}))
    assert srv.addon_installed({"kind": "mcp", "name": "playwright"}, root)  # project scope
    assert not srv.addon_installed(check, root)
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"context7": {}}}))
    assert srv.addon_installed(check, root)
    # a profile (CLAUDE_CONFIG_DIR) keeps its .claude.json inside the folder
    prof = tmp_path / ".claude-work"
    prof.mkdir()
    assert not srv.addon_installed(check, prof)
    (prof / ".claude.json").write_text(json.dumps({"mcpServers": {"context7": {}}}))
    assert srv.addon_installed(check, prof)


def test_new_addons_have_commands_for_both_platforms():
    by_id = {a["id"]: a for a in json.loads((HERE.parent / "addons.json").read_text())["addons"]}
    for aid in ("session-guards", "anthropic-skills", "playwright", "context7"):
        assert by_id[aid]["install"]["posix"] and by_id[aid]["install"]["windows"], aid


# ---------------------------------------------------------------- session-end card

def _git(cwd, *args):
    import subprocess
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


@pytest.mark.skipif(not __import__("shutil").which("git"), reason="needs git")
def test_session_summary_counts_changes_since_the_tab_opened(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    _git(proj, "init", "-q")
    (proj / "a.R").write_text("x <- 1\n")
    (proj / ".claude" / "plan.md").write_text("- [x] one\n- [ ] two\n- [ ] three\n")
    _git(proj, "add", "-A"); _git(proj, "commit", "-qm", "start")
    monkeypatch.setattr(srv, "login_path", lambda: os.environ.get("PATH", ""))
    monkeypatch.setattr(srv.Path, "home", classmethod(lambda cls: tmp_path))  # plans live under $HOME
    snap = srv.session_snapshot(str(proj))
    assert snap["head"] and snap["plan_done"] == 1
    (proj / "a.R").write_text("x <- 1\ny <- 2\n")
    _git(proj, "commit", "-qam", "add y")
    (proj / "b.R").write_text("z <- 3\n"); _git(proj, "add", "b.R")     # staged, not committed
    (proj / ".claude" / "plan.md").write_text("- [x] one\n- [x] two\n- [ ] three\n")
    s = srv.session_summary(str(proj), snap)
    paths = {f["path"] for f in s["git"]["files"]}
    assert {"a.R", "b.R"} <= paths and len(s["git"]["commits"]) == 1
    assert s["plan"]["done"] == 2 and s["plan"]["ticked"] == 1 and s["plan"]["open"] == ["three"]
    entry = srv.session_log_entry(s)
    assert "| `a.R` | 1 | 0 |" in entry and "- three" in entry and "Plan: 2/3 done (+1" in entry

    srv.store_summary("t1", s)
    f = Path(srv.append_session_log("t1"))
    srv.append_session_log("t1")
    assert f.parent == proj / "session_logs" and f.read_text().count("## [") == 2
    with pytest.raises(KeyError):
        srv.append_session_log("../../etc")          # only known terminals, never a path


def test_session_summary_without_git_or_transcript(tmp_path):
    s = srv.session_summary(str(tmp_path), {"started": time.time(), "head": None, "plan_done": None})
    assert s["git"] is None and s["tokens"] is None and "(no file changes recorded)" in srv.session_log_entry(s)


# ---------------------------------------------------------------- export

def test_export_saves_into_downloads_with_a_safe_name(tmp_path, monkeypatch):
    monkeypatch.setattr(srv.Path, "home", classmethod(lambda cls: tmp_path))
    a = Path(srv.save_export("../../evil/<name>", "<html>1</html>"))
    b = Path(srv.save_export("../../evil/<name>", "<html>2</html>"))
    assert a.parent == b.parent == tmp_path / "Downloads" and a != b
    assert ".." not in a.name and "/" not in a.name and a.read_text() == "<html>1</html>"
    assert Path(srv.save_export("Tu reçois le digest", "x")).name == "Tu reçois le digest.html"
    with pytest.raises(ValueError):
        srv.save_export("x", "")


def test_session_transcript_ignores_older_sessions_in_the_same_project(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "project_dir_for_cwd", lambda root, cwd: tmp_path)
    old = tmp_path / "old.jsonl"
    write_session(old, [rec_user("earlier")])            # created before the tab opened
    t0 = time.time() + 30
    os.utime(old, (t0 + 5, t0 + 5))                      # ...but written to since
    monkeypatch.setattr(srv, "transcript_start", lambda f: 0.0)
    if not hasattr(os.stat_result, "st_birthtime"):
        assert srv.session_transcript("/p", t0) is None
    new = tmp_path / "new.jsonl"
    write_session(new, [rec_user("mine")])
    monkeypatch.setattr(srv, "transcript_start", lambda f: t0 + 1 if f == new else 0.0)
    if not hasattr(os.stat_result, "st_birthtime"):
        assert srv.session_transcript("/p", t0) == new
    assert srv.session_transcript("/p", t0, resume="old") == old      # resume names its own
    assert srv.transcript_start(new) is not None


# ---------------------------------------------------------------- desktop apps

def test_hooks_cmd_uses_the_running_interpreter_and_quotes_it():
    posix = srv.hooks_cmd(exe="/Apps/My Py/python3", here="/Users/Jean Dupont/ember",
                          frozen=False, windows=False)
    assert posix == "'/Apps/My Py/python3' '/Users/Jean Dupont/ember/tools/devtools_hooks.py'"
    win = srv.hooks_cmd(exe=r"C:\Program Files\Py\python.exe", here=r"C:\Users\Jean\ember",
                        frozen=False, windows=True)
    assert win.startswith(r'"C:\Program Files\Py\python.exe" ') and win.endswith("devtools_hooks.py")


def test_hooks_cmd_frozen_runs_the_app_itself():
    # the literal name keeps addon_installed()/devtools_hooks._ours() working
    # start /wait: an interactive cmd does not wait for a windowed exe
    assert srv.hooks_cmd(exe=r"C:\Users\Jean Dupont\Ember\Ember.exe", here="x",
                         frozen=True, windows=True) == \
        r'start "" /wait "C:\Users\Jean Dupont\Ember\Ember.exe" devtools_hooks.py'
    assert srv.hooks_cmd(exe="/opt/Ember/Ember", here="x", frozen=True,
                         windows=False) == "/opt/Ember/Ember devtools_hooks.py"


def test_hooks_cmd_refuses_a_translocated_app():
    line = srv.hooks_cmd(exe="/p/python3", frozen=False, windows=False,
                         here="/private/var/folders/x/AppTranslocation/ABC/d/Ember.app/Contents/Resources")
    assert "Applications" in line and line.endswith("&& false") and "devtools_hooks" not in line


def test_frozen_tee_command_names_the_exe(tmp_path, monkeypatch):
    m = _hooks_mod(tmp_path, monkeypatch)
    monkeypatch.setattr(m.sys, "frozen", True, raising=False)
    monkeypatch.setattr(m.sys, "executable", r"C:\Apps\Ember\Ember.exe")
    cmd = m._cmd("guard")
    assert cmd == r"C:\Apps\Ember\Ember.exe devtools_hooks.py guard" and m._ours(cmd, "guard")


def test_update_info_compares_versions(monkeypatch):
    monkeypatch.setattr(srv, "updates_enabled", lambda: True)
    monkeypatch.setattr(srv, "VERSION", "1.2.0")
    tag = "https://github.com/PierreBeaucoral/ember/releases/tag/"
    info = srv.update_info(force=True, fetch=lambda: tag + "v1.10.0")
    assert info["newer"] and info["latest"] == "1.10.0" and info["url"] == tag + "v1.10.0"
    assert not srv.update_info(force=True, fetch=lambda: tag + "v1.2.0")["newer"]


def test_update_info_ignores_foreign_urls_and_failures(monkeypatch):
    monkeypatch.setattr(srv, "updates_enabled", lambda: True)
    monkeypatch.setattr(srv, "_update", {"at": 0.0, "info": None})
    assert srv.update_info(force=True, fetch=lambda: "https://evil.example/tag/v9.0.0")["url"] is None

    def offline():
        raise OSError("no network")
    assert srv.update_info(force=True, fetch=offline)["latest"] is None
    # and a failed check is not retried on every call
    assert srv.update_info(fetch=lambda: 1 / 0)["latest"] is None


def test_update_info_off_makes_no_request(monkeypatch):
    monkeypatch.setenv("CDL_UPDATES", "0")
    info = srv.update_info(force=True, fetch=lambda: 1 / 0)
    assert info["enabled"] is False and info["newer"] is False


def test_open_in_and_updates_are_validated(http_server, monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "STATE_FILE", tmp_path / "state.json")
    hdr = {"X-Devtools-Token": "a" * 48, "Content-Type": "application/json"}
    post = lambda b: json.loads(fetch(http_server + "/api/state", "POST", hdr,
                                      json.dumps(b).encode())[1])
    assert post({"open_in": "browser", "updates": False}) == \
        {"ok": True, "improve": True, "updates": False, "open_in": "browser"}
    assert post({"open_in": "javascript:alert(1)"})["open_in"] == "browser"   # ignored
    assert post({"open_in": "window"})["open_in"] == "window"
    # the native apps read the file directly: keep its shape
    assert json.loads((tmp_path / "state.json").read_text())["open_in"] == "window"


def test_usage_survives_a_record_written_after_the_scan_started(tmp_path):
    """A live session appends while usage_summary() runs: a record stamped a
    moment after `now` once raised IndexError (HTTP 500 in the Usage pane)."""
    future = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 30))
    write_session(tmp_path / "projects" / "-Users-x-proj" / "s.jsonl",
                  [rec_assistant([{"type": "text", "text": "hi"}], ts=future)])
    u = srv.usage_summary(tmp_path)
    assert sum(u["hourly"]) == 100


# ---------------------------------------------------------------- native/window.py

def _window_module():
    spec = importlib.util.spec_from_file_location("ember_window", HERE.parent / "native" / "window.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    return w


def test_window_failure_opens_the_browser_and_keeps_the_reason(tmp_path, monkeypatch):
    """A windowed Ember.exe has no stderr: the reason the window failed must
    land in window.log (and a message box on Windows), not vanish."""
    import types
    import webbrowser
    w = _window_module()
    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    if os.name == "nt":
        import ctypes
        monkeypatch.setattr(ctypes.windll.user32, "MessageBoxW", lambda *a: 1)
    w.server = types.SimpleNamespace(APP_DIR=tmp_path)
    try:
        raise OSError("Could not load file or assembly 'Python.Runtime' (0x80131515)")
    except OSError as e:
        assert w.browser_instead("http://127.0.0.1:1/launch?c=x", e) == 0
    assert opened == ["http://127.0.0.1:1/launch?c=x"]
    assert "0x80131515" in (tmp_path / "window.log").read_text(encoding="utf-8")


# ---------------------------------------------------------------- port guard

def _wait_listening(port, proc, timeout=20):
    """Alive is not listening: a cold interpreter on a CI runner can take
    seconds to bind."""
    end = time.time() + timeout
    while time.time() < end:
        assert proc.poll() is None, f"exited with {proc.returncode}"
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.1)
    pytest.fail(f"nothing listening on {port} after {timeout}s")


@pytest.mark.skipif(sys.platform == "win32", reason="no lsof/ps: the guard is a no-op on Windows")
def test_port_guard_kills_stale_server_and_refuses_foreign(tmp_path):
    """Startup kills a previous server.py still holding the port, but
    refuses to kill (and exits on) a foreign process."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    (tmp_path / "projects").mkdir()   # CI runners have no ~/.claude/projects

    # foreign holder: refused, never killed
    holder = subprocess.Popen(
        [sys.executable, "-c", "import socket, time; s = socket.socket(); "
         f"s.bind(('127.0.0.1', {port})); s.listen(); time.sleep(60)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_listening(port, holder)
        with pytest.raises(SystemExit, match="held by another program"):
            srv.kill_stale_server(port)
        assert holder.poll() is None
    finally:
        holder.terminate()
        holder.wait()

    # stale Ember server: killed so the next start can bind
    stale = subprocess.Popen(
        [sys.executable, str(HERE.parent / "server.py"), "--port", str(port),
         "--root", str(tmp_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_listening(port, stale)
        srv.kill_stale_server(port)
        stale.wait(timeout=10)
        assert stale.returncode != 0
    finally:
        if stale.poll() is None:
            stale.terminate()
            stale.wait()


# ---------------------------------------------------------------- home screen

@pytest.fixture
def home_root(tmp_path, monkeypatch):
    """An empty ~/.claude under a fake $HOME, with an empty preview folder."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(srv, "VIZ_DIR", tmp_path / "viz")
    (tmp_path / "viz").mkdir()
    return tmp_path / ".claude"


def _aged(f, age):
    t = time.time() - age
    os.utime(f, (t, t))


def test_home_on_an_empty_install(home_root):
    out = srv.home_summary(home_root)
    assert (out["continue"], out["recent"], out["viz"]) == (None, [], [])
    (home_root / "projects").mkdir(parents=True)
    assert srv.home_summary(home_root)["recent"] == []


def test_home_lists_newest_sessions_across_projects(home_root):
    pd = srv.projects_dir(home_root)
    for i in range(7):                       # alternate two projects, oldest first
        f = pd / ("-a" if i % 2 else "-b") / f"s{i}.jsonl"
        write_session(f, [rec_user(f"prompt {i}")])
        _aged(f, 10_000 - i * 100)
    out = srv.home_summary(home_root)
    assert [m["id"] for m in out["recent"]] == ["s6", "s5", "s4", "s3", "s2"]
    assert [m["slug"] for m in out["recent"][:2]] == ["-b", "-a"]
    assert out["recent"][0]["path"] == "/Users/x/proj"    # cwd, not the slug
    assert out["continue"]["id"] == "s6" and out["continue"]["live"] is False


def test_home_lists_headless_runs_apart(home_root):
    """`claude -p` runs (digests, retrospectives) get their own list and are never 'continue'."""
    pd = srv.projects_dir(home_root)
    for i, ep in enumerate(["cli", "sdk-cli", "cli", "sdk-cli"]):    # oldest first
        u = rec_user(f"prompt {i}")
        u["entrypoint"] = ep
        f = pd / "-a" / f"s{i}.jsonl"
        write_session(f, [u])
        _aged(f, 10_000 - i * 100)
    out = srv.home_summary(home_root)
    assert [m["id"] for m in out["recent"]] == ["s2", "s0"]
    assert [m["id"] for m in out["automated"]] == ["s3", "s1"]
    assert out["continue"]["id"] == "s2"
    assert srv.session_meta(pd / "-a" / "s1.jsonl")["headless"] is True


def test_home_continue_carries_last_reply_live_flag_and_plan(home_root):
    proj = home_root.parent / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / ".claude" / "plan.md").write_text("- [x] a\n- [ ] b\n- [~] c\n")
    u = rec_user("go")
    u["cwd"] = str(proj)
    err = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
           "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "limit"}]}}
    write_session(srv.projects_dir(home_root) / "-p" / "s.jsonl", [
        u,
        rec_assistant([{"type": "text", "text": "  first\n\nline  " + "x" * 300}]),
        rec_assistant([{"type": "text", "text": "side"}], sidechain=True),
        rec_assistant([{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]),
        err,
    ])
    c = srv.home_summary(home_root)["continue"]
    assert c["last_assistant"] == ("first line " + "x" * 300)[:200]
    assert c["live"] is True and c["api_error"] == "rate_limit"
    assert c["plan"] == {"done": 1, "total": 3, "file": str(proj / ".claude" / "plan.md")}
    assert c["path"] == str(proj) and c["user_msgs"] == 1


def test_home_endpoint_answers_over_http(http_server):
    code, body = fetch(http_server + "/api/home", headers={"X-Devtools-Token": "a" * 48})
    data = json.loads(body)
    assert code == 200 and set(data) == {"now", "continue", "recent", "automated", "viz", "viz_dir"}
    assert data["continue"]["last_assistant"] == "hi"


def test_session_meta_counts_real_prompts_only(tmp_path):
    f = tmp_path / "p" / "s.jsonl"
    meta = rec_user("injected")
    meta["isMeta"] = True
    summary = rec_user("This session is being continued from a previous conversation…")
    summary["isCompactSummary"] = True
    write_session(f, [
        rec_user("plain string prompt"),
        rec_user([{"type": "text", "text": "block prompt"}]),
        rec_user("<command-name>/clear</command-name>"),          # slash command: counts
        rec_tool_result("tu_1", "out"),                           # tool result: no
        rec_user([{"type": "text", "text": "<system-reminder>x</system-reminder>"}]),
        rec_user("<local-command-stdout>cleared</local-command-stdout>"),  # its output: no
        rec_user([{"type": "text", "text": "<system-reminder>r</system-reminder>"},
                  {"type": "text", "text": "the real ask after a reminder"}]),    # counts
        summary,
        rec_user("side", sidechain=True),
        meta,
    ])
    m = srv.session_meta(f)
    assert m["prompts"] == 4 and m["user_msgs"] == 9


# ---------------------------------------------------------------- 1.5.0: replica fixes

def test_retention_reads_and_raises_cleanup_period(tmp_path):
    root = tmp_path / ".claude"
    root.mkdir()
    assert srv.retention_days(root) is None                    # unset = Claude Code's 30
    (root / "settings.json").write_text(json.dumps({"model": "opus", "cleanupPeriodDays": 30}))
    assert srv.retention_days(root) == 30
    assert srv.retention_set(3650, root) == {"ok": True, "days": 3650}
    st = json.loads((root / "settings.json").read_text())
    assert st == {"model": "opus", "cleanupPeriodDays": 3650}  # other keys kept
    assert json.loads((root / "settings.json.bak-devtools").read_text())["cleanupPeriodDays"] == 30
    for bad in (0, -1, 36501, "3650", True, 1.5, None):
        with pytest.raises(ValueError):
            srv.retention_set(bad, root)
    (root / "settings.json").write_text("{not json")
    with pytest.raises(ValueError):
        srv.retention_set(3650, root)
    assert (root / "settings.json").read_text() == "{not json"  # left alone
    fresh = tmp_path / "fresh"
    srv.retention_set(365, fresh)                               # no settings.json yet
    assert json.loads((fresh / "settings.json").read_text()) == {"cleanupPeriodDays": 365}


def test_chat_option_args_only_pass_known_values():
    a = srv.chat_option_args({"model": "opus", "effort": "high",
                              "permission_mode": "plan", "worktree": True})
    assert a == ["--model", "opus", "--effort", "high", "--permission-mode", "plan", "--worktree"]
    assert srv.chat_option_args({"worktree": "feat-x"}) == ["--worktree", "feat-x"]
    assert srv.chat_option_args({"model": "claude-opus-5-5[1m]"}) == ["--model", "claude-opus-5-5[1m]"]
    # nothing that could become another flag or a shell word gets through
    assert srv.chat_option_args({"model": "--dangerously-skip-permissions", "effort": "ultra",
                                 "permission_mode": "yolo", "worktree": "../x",
                                 "fork": True}) == []
    assert srv.chat_option_args({"model": "a b"}) == []
    assert srv.chat_option_args("nope") == []
    # a resume: fork applies, worktree does not
    assert srv.chat_option_args({"fork": True, "worktree": True}, resume=True) == ["--fork-session"]


def test_start_term_puts_options_and_fork_on_argv(monkeypatch, tmp_path):
    captured = []

    class Fake:
        def __init__(self, argv, cwd, cols=100, rows=30, env=None):
            captured.append((argv, env))
            self.id, self.alive = "t1", True

    monkeypatch.setattr(srv, "PosixTerm", Fake)
    monkeypatch.setattr(srv, "WindowsTerm", Fake)
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setattr(srv, "find_claude", lambda: "/bin/claude")
    monkeypatch.setattr(srv, "ember_prompt_args", lambda: [])
    srv.TERMS.clear()
    try:
        srv.start_term("claude", str(tmp_path), opts={"model": "sonnet", "permission_mode": "acceptEdits"})
        argv = captured[-1][0]
        assert argv[0] == "/bin/claude" and argv[1] == "--session-id"
        assert argv[3:] == ["--model", "sonnet", "--permission-mode", "acceptEdits"]
        srv.TERMS.clear()
        srv.start_term("resume", str(tmp_path), "abc", opts={"fork": True})
        assert captured[-1][0] == ["/bin/claude", "--resume", "abc", "--fork-session"]
    finally:
        srv.TERMS.clear()


def test_usage_sources_split_writers_and_context(tmp_path, monkeypatch):
    now = srv.time.time()
    iso = lambda dt: datetime.fromtimestamp(now - dt, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    proj = tmp_path / "projects" / "-p"
    write_session(proj / "s1.jsonl", [
        rec_user("hi", ts=iso(3600)),
        rec_assistant([{"type": "tool_use", "id": "t1", "name": "mcp__garmin__get_stats", "input": {}},
                       {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "/a"}},
                       {"type": "tool_use", "id": "t3", "name": "Skill", "input": {"skill": "ponytail"}}],
                      rid="r1", ts=iso(3500)),
        rec_tool_result("t1", "x" * 4000, ts=iso(3400)),
        rec_tool_result("t2", "y" * 400, ts=iso(3400)),
        rec_tool_result("t3", "Launching skill: ponytail", ts=iso(3400)),
        {"type": "user", "isMeta": True, "timestamp": iso(3300),
         "message": {"role": "user", "content": [{"type": "text",
                     "text": "Base directory for this skill: /h/.claude/skills/ponytail\n" + "z" * 8000}]}},
        rec_assistant([{"type": "text", "text": "ok"}], rid="r2", ts=iso(3200)),
        rec_assistant([{"type": "text", "text": "old"}], rid="r0", ts=iso(30 * 86400)),  # outside the window
    ])
    sub = proj / "s1" / "subagents" / "agent-a1.jsonl"
    write_session(sub, [rec_assistant([{"type": "text", "text": "x"}], rid="r9", ts=iso(3000),
                                      usage={"output_tokens": 250}, sidechain=True)])
    (sub.parent / "agent-a1.meta.json").write_text(json.dumps({"agentType": "Explore"}))
    u = srv.usage_sources(tmp_path, 7)
    assert u["writers"] == [{"name": "Subagent: Explore", "output": 250},
                            {"name": "Your chats", "output": 200}]
    assert u["output"] == 450
    ctx = {(c["kind"], c["name"]): c for c in u["context"]}
    assert ctx[("mcp", "garmin")]["tok"] == 1000 and ctx[("mcp", "garmin")]["calls"] == 1
    assert ctx[("tool", "Read")]["tok"] == 100
    assert ctx[("skill", "ponytail")]["tok"] > 2000
    assert ctx[("skill", "ponytail")]["calls"] == 1
    assert u["context"][0]["name"] == "ponytail"                 # heaviest first


def test_pending_request_is_the_last_unanswered_tool_call(tmp_path):
    proj = tmp_path / "projects" / "-Users-x-proj"
    write_session(proj / "s1.jsonl", [
        rec_user("go"),
        rec_assistant([{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/a"}}], rid="r1"),
        rec_tool_result("t1", "ok"),
        rec_assistant([{"type": "tool_use", "id": "t2", "name": "Bash",
                        "input": {"command": "rm -rf build\n  && make", "description": "clean"}}], rid="r2"),
    ])
    p = srv.pending_request(tmp_path, "/Users/x/proj", "s1")["pending"]
    assert p["tool"] == "Bash" and p["brief"] == "rm -rf build && make"
    assert srv.tool_brief("mcp__x__run", {"code": "a\n  b", "n": 1}) == "a b"   # any text argument
    assert srv.tool_brief("X", {"n": 1}) == '{"n": 1}'
    assert len(srv.tool_brief("Bash", {"command": "y" * 999})) == 300
    write_session(proj / "s2.jsonl", [rec_user("go")])
    assert srv.pending_request(tmp_path, "/Users/x/proj", "s2") == {"pending": None}
    assert srv.pending_request(tmp_path, "/nowhere", "s1") == {"pending": None}
    with pytest.raises(ValueError):
        srv.pending_request(tmp_path, "/Users/x/proj", "../etc/passwd")


def test_parse_unified_numbers_lines_and_reads_statuses():
    text = """diff --git a/a.py b/a.py
index 1..2 100644
--- a/a.py
+++ b/a.py
@@ -10,3 +10,4 @@ def f():
 keep
-old
+new
+more
 tail
diff --git a/gone.txt b/gone.txt
deleted file mode 100644
--- a/gone.txt
+++ /dev/null
@@ -1 +0,0 @@
-bye
diff --git a/n.md b/n.md
new file mode 100644
--- /dev/null
+++ b/n.md
@@ -0,0 +1 @@
+--- a front-matter line, not a header
diff --git a/x.png b/x.png
Binary files a/x.png and b/x.png differ
"""
    f = srv.parse_unified(text)
    assert [x["path"] for x in f] == ["a.py", "gone.txt", "n.md", "x.png"]
    a = f[0]
    assert (a["added"], a["removed"], a["status"]) == (2, 1, "modified")
    rows = [(l["t"], l["old"], l["new"], l["text"]) for l in a["lines"][1:]]
    assert rows == [(" ", 10, 10, "keep"), ("-", 11, None, "old"), ("+", None, 11, "new"),
                    ("+", None, 12, "more"), (" ", 12, 13, "tail")]
    assert f[1]["status"] == "deleted" and f[1]["removed"] == 1
    assert f[2]["status"] == "added" and f[2]["lines"][1]["text"] == "--- a front-matter line, not a header"
    assert f[3]["binary"]


def test_git_diff_against_head_and_a_branch(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    run = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], check=True,
                                    capture_output=True, text=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("one\ntwo\n")
    run("add", ".")
    run("commit", "-qm", "base")
    run("checkout", "-qb", "feat")
    (tmp_path / "a.txt").write_text("one\nTWO\n")
    run("commit", "-qam", "change")
    (tmp_path / "new.txt").write_text("fresh\n")              # untracked
    d = srv.git_diff(str(tmp_path))
    assert d["git"] and d["current"] == "feat" and set(d["branches"]) == {"main", "feat"}
    assert [(f["path"], f["status"]) for f in d["files"]] == [("new.txt", "untracked")]
    d = srv.git_diff(str(tmp_path), "main")
    assert d["label"] == "since main"
    assert [f["path"] for f in d["files"]] == ["a.txt", "new.txt"]
    assert d["files"][0]["added"] == 1 and d["files"][0]["removed"] == 1
    with pytest.raises(ValueError):
        srv.git_diff(str(tmp_path), "--output=/tmp/x")          # never reaches git
    with pytest.raises(FileNotFoundError):
        srv.git_diff(str(tmp_path / "missing"))


def test_profiles_list_switch_and_terminal_env(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(srv, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(srv, "compute_baseline", lambda root: None)
    default = tmp_path / ".claude"
    (default / "projects").mkdir(parents=True)
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@a"}}))
    work = tmp_path / ".claude-work"
    work.mkdir()
    (work / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@b"}}))
    (tmp_path / ".claude-empty").mkdir()                        # nothing in it: not a profile
    monkeypatch.setattr(srv, "CLAUDE_ROOT", default)
    monkeypatch.setattr(srv.Handler, "root", default)
    ps = srv.list_profiles()["profiles"]
    assert [(p["name"], p["email"], p["active"]) for p in ps] == [
        ("default", "me@a", True), ("work", "me@b", False)]
    assert "CLAUDE_CONFIG_DIR" not in srv.child_config_env({"CLAUDE_CONFIG_DIR": "/elsewhere"})
    srv.use_profile(str(work))
    assert srv.CLAUDE_ROOT == work and srv.Handler.root == work and (work / "projects").is_dir()
    assert srv.child_config_env({})["CLAUDE_CONFIG_DIR"] == str(work)
    assert srv.state_read()["profile"] == str(work)
    with pytest.raises(ValueError):
        srv.use_profile(str(tmp_path / "anywhere"))
    with pytest.raises(ValueError):
        srv.create_profile("../evil")
    with pytest.raises(ValueError):
        srv.create_profile("default")
    srv.create_profile("Client2")
    assert srv.CLAUDE_ROOT == tmp_path / ".claude-client2"
    srv.use_profile(str(default))


def symlink_or_skip(link, target):
    """Windows needs Developer Mode or admin rights to create a symlink."""
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not let tests create symlinks")


def test_retention_writes_through_a_symlinked_settings_file(tmp_path):
    dot = tmp_path / "dotfiles"
    dot.mkdir()
    (dot / "settings.json").write_text(json.dumps({"theme": "dark"}))
    root = tmp_path / ".claude"
    root.mkdir()
    symlink_or_skip(root / "settings.json", dot / "settings.json")
    srv.retention_set(3650, root)
    assert (root / "settings.json").is_symlink()                # the link survives
    assert json.loads((dot / "settings.json").read_text()) == {"theme": "dark", "cleanupPeriodDays": 3650}


def test_untracked_symlinks_and_secrets_are_listed_not_read(tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("private")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text("TOKEN=x")
    (repo / "ok.txt").write_text("hello\n")
    assert srv.untracked_file(repo, ".env")["skipped"] == "sensitive"
    symlink_or_skip(repo / "link.txt", secret)
    assert srv.untracked_file(repo, "link.txt")["skipped"] == "symlink"
    assert srv.untracked_file(repo, ".env")["skipped"] == "sensitive"
    assert srv.untracked_file(repo, "link.txt")["lines"] == []
    ok = srv.untracked_file(repo, "ok.txt")
    assert "skipped" not in ok and ok["added"] == 1


def test_untracked_content_has_a_total_budget(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True, capture_output=True)
    for name in ("a.csv", "b.csv", "c.csv"):
        (tmp_path / name).write_bytes(b"x,y\n" * 10)        # 40 bytes each, on Windows too
    monkeypatch.setattr(srv, "UNTRACKED_TOTAL_BYTES", 90)
    files = {f["path"]: f for f in srv.git_diff(str(tmp_path))["files"]}
    assert files["a.csv"]["added"] == 10 and files["b.csv"]["added"] == 10
    assert files["c.csv"]["skipped"] == "budget" and files["c.csv"]["lines"] == []
    big = tmp_path / "big.csv"
    big.write_text("z" * (srv.UNTRACKED_MAX_BYTES + 1))
    assert srv.untracked_file(tmp_path, "big.csv")["skipped"] == "size"


def test_worktree_is_dropped_outside_a_git_repository(monkeypatch, tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    captured = []

    class Fake:
        def __init__(self, argv, cwd, cols=100, rows=30, env=None):
            captured.append(argv)
            self.id, self.alive = "t%d" % len(captured), True

    monkeypatch.setattr(srv, "PosixTerm", Fake)
    monkeypatch.setattr(srv, "WindowsTerm", Fake)
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setattr(srv, "find_claude", lambda: "/bin/claude")
    monkeypatch.setattr(srv, "ember_prompt_args", lambda: [])
    plain = tmp_path / "plain"
    plain.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    srv.TERMS.clear()
    try:
        t = srv.start_term("claude", str(plain), opts={"worktree": True, "model": "opus"})
        assert "--worktree" not in captured[-1] and "--model" in captured[-1]
        assert t.notes and "not a git repository" in t.notes[0]
        t = srv.start_term("claude", str(repo), opts={"worktree": True})
        assert "--worktree" in captured[-1] and t.notes == []
    finally:
        srv.TERMS.clear()


# ---------------------------------------------------------------- 1.5.0: referee round 1

def test_parse_unified_odd_names_and_line_breaks():
    text = (
        'diff --git "a/caf\\303\\251.txt" "b/caf\\303\\251.txt"\n'
        '--- "a/caf\\303\\251.txt"\n+++ "b/caf\\303\\251.txt"\n'
        "@@ -1,3 +1,3 @@\n t\x0c wo\n-three\n+THREE\n \n"
        "diff --git a/with space.txt b/with space.txt\n"
        "--- a/with space.txt\t\n+++ b/with space.txt\t\n@@ -1 +1 @@\n-a\r\n+b\r\n"
        "diff --git a/img.png b/img.png\ndeleted file mode 100644\n"
        "Binary files a/img.png and /dev/null differ\n"
        "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
        "diff --git a/x.js b/x.js\n--- a/x.js\n+++ b/x.js\n@@ -1,2 +1,2 @@\n-a\u2028b\n+a\u2028c\n tail\n"
    )
    f = {x["path"]: x for x in srv.parse_unified(text)}
    assert set(f) == {"café.txt", "with space.txt", "img.png", "run.sh", "x.js"}
    rows = [(l["t"], l["old"], l["new"]) for l in f["café.txt"]["lines"][1:]]
    # the form feed stays inside its line, the blank context line keeps its number
    assert rows == [(" ", 1, 1), ("-", 2, None), ("+", None, 2), (" ", 3, 3)]
    assert f["with space.txt"]["lines"][2]["text"] == "b"          # \r stripped, no TAB in the name
    assert f["img.png"]["status"] == "deleted" and f["img.png"]["binary"]
    assert f["run.sh"]["status"] == "mode changed"
    assert [(l["t"], l["new"]) for l in f["x.js"]["lines"][1:]] == [("-", None), ("+", 1), (" ", 2)]


def _repo(tmp_path):
    run = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], check=True,
                                    capture_output=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    return run


def test_git_diff_real_repo_names_numbers_and_user_config(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    run = _repo(tmp_path)
    (tmp_path / "café.txt").write_bytes(b"one\n\ntwo\nthree\n")
    (tmp_path / "with space.txt").write_bytes(b"a\n")
    (tmp_path / "HEAD").write_bytes(b"a file named HEAD\n")
    run("add", ".")
    run("commit", "-qm", "base")
    # the user's own diff settings must not change names or numbers
    run("config", "diff.mnemonicPrefix", "true")
    run("config", "diff.suppressBlankEmpty", "true")
    (tmp_path / "café.txt").write_bytes(b"one\n\ntwo\nTHREE\n")
    (tmp_path / "with space.txt").write_bytes(b"b\n")
    (tmp_path / "naïve-new.txt").write_bytes(b"x\xe2\x80\xa8y\nz\n")   # U+2028 inside line 1
    d = srv.git_diff(str(tmp_path))
    f = {x["path"]: x for x in d["files"]}
    assert set(f) == {"café.txt", "with space.txt", "naïve-new.txt"}   # a file named HEAD is no obstacle
    plus = [l for l in f["café.txt"]["lines"] if l["t"] == "+"]
    assert plus[0]["new"] == 4 and plus[0]["text"] == "THREE"
    assert [l["new"] for l in f["naïve-new.txt"]["lines"] if l["t"] == "+"] == [1, 2]


def test_git_diff_does_not_run_repository_filters(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    run = _repo(tmp_path)
    marker = tmp_path / "MARKER"
    (tmp_path / "f.txt").write_bytes(b"a\n")
    run("add", ".")
    run("commit", "-qm", "base")
    run("config", "filter.probe.clean", f"{sys.executable} -c \"open(r'{marker}','w')\"")
    run("config", "filter.probe.required", "true")
    (tmp_path / ".gitattributes").write_bytes(b"*.txt filter=probe\n")
    (tmp_path / "f.txt").write_bytes(b"b\n")
    srv.git_diff(str(tmp_path))
    assert not marker.exists()


def test_git_failures_are_reported_not_shown_as_no_changes(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    _repo(repo)
    outside = tmp_path / "plain"
    outside.mkdir()
    if subprocess.run(["git", "-C", str(outside), "rev-parse"], capture_output=True).returncode == 0:
        pytest.skip("the temp folder sits inside a git repository")
    # any locale (git speaks French on some machines): still "not a repository"
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    assert srv.git_diff(str(outside)) == {"git": False, "files": []}
    with pytest.raises(ValueError, match="git"):
        srv.git_review(repo, ["diff", "no-such-revision", "--"])
    if os.name != "nt":                  # a git that hangs: the timeout says so
        slow = tmp_path / "slowgit"
        slow.write_text("#!/bin/sh\nsleep 5\n")
        slow.chmod(0o755)
        monkeypatch.setattr(srv.shutil, "which", lambda *a, **k: str(slow))
        monkeypatch.setattr(srv, "GIT_REVIEW_TIMEOUT", 0.3)
        with pytest.raises(ValueError, match="longer than"):
            srv.git_review(repo, ["log"])


def test_review_allowed_home_or_known_project(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path / "home"))
    (tmp_path / "home" / "repo").mkdir(parents=True)
    (tmp_path / "data" / "proj").mkdir(parents=True)
    monkeypatch.setattr(srv, "list_projects", lambda root: [{"path": str(tmp_path / "data" / "proj")}])
    assert srv.review_allowed(tmp_path, str(tmp_path / "home" / "repo"))
    assert srv.review_allowed(tmp_path, str(tmp_path / "data" / "proj"))
    assert not srv.review_allowed(tmp_path, str(tmp_path / "data"))


def test_pending_request_is_the_first_open_call_of_the_newest_message(tmp_path):
    proj = tmp_path / "projects" / "-Users-x-proj"
    msg = lambda blocks, mid: dict(rec_assistant(blocks, rid=mid), message=dict(
        rec_assistant(blocks)["message"], id=mid))
    write_session(proj / "s1.jsonl", [
        rec_user("go"),
        msg([{"type": "tool_use", "id": "old", "name": "Agent", "input": {"description": "explore"}}], "m1"),
        msg([{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "rm -rf dist"}}], "m2"),
        msg([{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "npm test"}}], "m2"),
    ])
    p = srv.pending_request(tmp_path, "/Users/x/proj", "s1")["pending"]
    assert p["brief"] == "rm -rf dist" and p["open"] == 2 and "msg" not in p


def test_terminals_keep_their_profile_after_a_switch(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        (root / "projects" / "-w").mkdir(parents=True)
    write_session(a / "projects" / "-w" / "s1.jsonl", [rec_user("x")])
    monkeypatch.setattr(srv, "CLAUDE_ROOT", b)                  # the profile on screen now
    assert srv.session_transcript("/w", 0, "s1") is None
    assert srv.session_transcript("/w", 0, "s1", root=str(a)).name == "s1.jsonl"
    assert srv.child_config_env({}, root=b)["CLAUDE_CONFIG_DIR"] == str(b)


def test_baseline_is_per_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "STATE_FILE", tmp_path / "state.json")
    a, b = tmp_path / "a", tmp_path / "b"
    for root, out in ((a, 900), (b, 100)):
        write_session(root / "projects" / "-p" / "s.jsonl", [rec_assistant(
            [{"type": "text", "text": "x"}], usage={"output_tokens": out})])
    monkeypatch.setattr(srv, "CLAUDE_ROOT", b)
    srv.compute_baseline(a)                      # a scan of the old profile ends after the switch
    assert "baseline_max" not in srv.state_read()
    srv.state_write({"baseline_max": 900, "baseline_p90": 900, "baseline_root": str(a)})
    srv.compute_baseline(b)
    st = srv.state_read()
    assert st["baseline_max"] == 100 and st["baseline_root"] == str(b)


def test_official_limits_only_from_the_profile_on_screen(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "APP_DIR", tmp_path)
    (tmp_path / "status").mkdir()
    a, b = tmp_path / ".claude", tmp_path / ".claude-work"
    (tmp_path / "status" / "x.json").write_text(json.dumps({
        "session_id": "x", "transcript_path": str(b / "projects" / "p" / "x.jsonl"),
        "rate_limits": {"five_hour": {"used_percentage": 50}}}))
    monkeypatch.setattr(srv, "CLAUDE_ROOT", a)
    assert srv.official_limits() is None                      # .claude-work is not .claude
    monkeypatch.setattr(srv, "CLAUDE_ROOT", b)
    assert srv.official_limits()["five_hour"]["used_percentage"] == 50


def test_retention_keeps_formatting_mode_and_zero(tmp_path):
    root = tmp_path / ".claude"
    root.mkdir()
    text = '{\n  "env": {"NOTE": "é"},\n  "model": "opus"\n}\n'
    (root / "settings.json").write_text(text, encoding="utf-8")
    if os.name != "nt":
        os.chmod(root / "settings.json", 0o600)
    srv.retention_set(3650, root)
    out = (root / "settings.json").read_text(encoding="utf-8")
    assert out == '{\n  "cleanupPeriodDays": 3650,\n  "env": {"NOTE": "é"},\n  "model": "opus"\n}\n'
    if os.name != "nt":
        assert (root / "settings.json").stat().st_mode & 0o777 == 0o600
        assert (root / "settings.json.bak-devtools").stat().st_mode & 0o777 == 0o600
    srv.retention_set(30, root)
    assert '"cleanupPeriodDays": 30,' in (root / "settings.json").read_text(encoding="utf-8")
    (root / "settings.json").write_text('{"cleanupPeriodDays": 0}')
    assert srv.retention_days(root) == 0                       # not reported as unset


def test_backup_sits_beside_a_symlinked_settings_file(tmp_path):
    dot = tmp_path / "dotfiles"
    dot.mkdir()
    (dot / "settings.json").write_text("{}")
    root = tmp_path / ".claude"
    root.mkdir()
    symlink_or_skip(root / "settings.json", dot / "settings.json")
    srv.retention_set(365, root)
    assert (root / "settings.json.bak-devtools").is_file()
    assert not (dot / "settings.json.bak-devtools").exists()


def test_prompts_for_cmd_shims_and_bare_worktree(monkeypatch, tmp_path):
    p = srv.shim_safe_prompt(r"C:\Users\x\AppData\Roaming\npm\claude.cmd", 'fix "a" & 50% of %PATH%')
    assert '"' not in p and "%" not in p
    assert len(srv.shim_safe_prompt("claude.cmd", "x" * 9000)) <= 8000
    assert srv.shim_safe_prompt("/usr/bin/claude", 'say "hi" 50%') == 'say "hi" 50%'
    captured = []

    class Fake:
        def __init__(self, argv, cwd, cols=100, rows=30, env=None):
            captured.append(argv)
            self.id, self.alive = "t%d" % len(captured), True

    monkeypatch.setattr(srv, "PosixTerm", Fake)
    monkeypatch.setattr(srv, "WindowsTerm", Fake)
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setattr(srv, "find_claude", lambda: "/bin/claude")
    monkeypatch.setattr(srv, "ember_prompt_args", lambda: [])
    srv.TERMS.clear()
    try:
        srv.start_term("claude", str(tmp_path), prompt="review this", opts={"worktree": True})
        assert "--worktree" not in captured[-1] and captured[-1][-1] == "review this"
    finally:
        srv.TERMS.clear()


def test_profiles_need_a_claude_code_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / ".claude").mkdir()
    other = tmp_path / ".claude-science"
    other.mkdir()
    (other / "settings.json").write_text("{}")               # another tool's folder
    used = tmp_path / ".claude-local"
    used.mkdir()
    (used / ".claude.json").write_text("{}")
    names = [d.name for d in srv.profile_dirs()]
    assert ".claude-local" in names and ".claude-science" not in names


def test_new_routes_over_http(http_server):
    H = {"X-Devtools-Token": "a" * 48}
    code, body = fetch(http_server + "/api/profiles", headers=H)
    assert code == 200 and "profiles" in json.loads(body)
    code, _ = fetch(http_server + "/api/usage/sources?days=7", headers=H)
    assert code == 200
    code, _ = fetch(http_server + "/api/pending?cwd=/x&session=../../etc", headers=H)
    assert code == 404
    code, body = fetch(http_server + "/api/gitdiff?cwd=" + urllib.parse.quote("/"), headers=H)
    assert code == 403
    code, _ = fetch(http_server + "/api/retention", method="POST",
                    headers=dict(H, **{"Content-Type": "application/json"}), body=b'{"days": "forever"}')
    assert code == 409


# ---------------------------------------------------------------- 1.5.0: referee round 2

def test_unborn_repository_reviews_the_working_tree(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    run = _repo(tmp_path)
    (tmp_path / "f.txt").write_bytes(b"a\nb\n")
    run("add", "f.txt")
    (tmp_path / "f.txt").write_bytes(b"x\na\nb\n")             # staged copy differs from disk
    f = {x["path"]: x for x in srv.git_diff(str(tmp_path))["files"]}
    assert [(l["new"], l["text"]) for l in f["f.txt"]["lines"] if l["t"] == "+"] == [(1, "x"), (2, "a"), (3, "b")]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="macOS and Windows refuse non-UTF-8 names")
def test_latin1_untracked_name_keeps_the_review_working(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git not installed")
    _repo(tmp_path)
    with open(os.path.join(os.fsencode(str(tmp_path)), b"donn\xe9es.csv"), "wb") as fh:
        fh.write(b"a,b\n")
    d = srv.git_diff(str(tmp_path))
    json.dumps(d, ensure_ascii=False).encode("utf-8")       # what _json does: must not raise
    assert any(x["path"].startswith("donn") and x["added"] == 1 for x in d["files"])


def test_retention_keeps_crlf_and_a_byte_exact_backup(tmp_path):
    root = tmp_path / ".claude"
    root.mkdir()
    raw = b'{\r\n  "model": "opus"\r\n}\r\n'
    (root / "settings.json").write_bytes(raw)
    srv.retention_set(3650, root)
    assert (root / "settings.json").read_bytes() == b'{\r\n  "cleanupPeriodDays": 3650,\r\n  "model": "opus"\r\n}\r\n'
    assert (root / "settings.json.bak-devtools").read_bytes() == raw


def test_usage_shows_only_this_profiles_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "STATE_FILE", tmp_path / "state.json")
    (tmp_path / "projects").mkdir()
    srv.state_write({"baseline_max": 9, "baseline_p90": 9, "baseline_blocks": 3, "baseline_root": "/elsewhere"})
    assert srv.usage_summary(tmp_path)["baseline"] is None
    srv.state_write({"baseline_root": str(tmp_path)})
    assert srv.usage_summary(tmp_path)["baseline"]["p90"] == 9


def test_every_git_call_is_offline_and_skips_submodule_diffs(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw.get("env") or {}
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)
    srv.git_out(tmp_path, "status")
    cmd = " ".join(seen["cmd"])
    assert "protocol.allow=never" in cmd and "diff.submodule=short" in cmd and "core.fsmonitor=false" in cmd
    assert seen["env"].get("GIT_NO_LAZY_FETCH") == "1"
    assert "protocol.allow=never" in " ".join(srv.GIT_REVIEW_CONFIG)


def test_git_errors_name_the_fatal_line(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX shell stand-in")
    fake = tmp_path / "fakegit"
    fake.write_text("#!/bin/sh\necho 'fatal: detected dubious ownership in repository' >&2\n"
                    "echo 'To add an exception, run: git config --global --add safe.directory x' >&2\nexit 128\n")
    fake.chmod(0o755)
    monkeypatch.setattr(srv.shutil, "which", lambda *a, **k: str(fake))
    with pytest.raises(ValueError, match="dubious ownership"):
        srv.git_review(tmp_path, ["diff"])


def test_cmd_shim_command_line_has_no_newlines(monkeypatch, tmp_path):
    captured = []

    class Fake:
        def __init__(self, argv, cwd, cols=100, rows=30, env=None):
            captured.append(argv)
            self.id, self.alive = "t1", True

    monkeypatch.setattr(srv, "PosixTerm", Fake)
    monkeypatch.setattr(srv, "WindowsTerm", Fake)
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setattr(srv, "find_claude", lambda: r"C:\npm\claude.cmd")
    monkeypatch.setattr(srv, "ember_prompt_args", lambda: ["--append-system-prompt", 'line one\n\nsay "x" 5%'])
    srv.TERMS.clear()
    try:
        srv.start_term("claude", str(tmp_path), prompt="fix\nit")
        argv = captured[-1]
        assert not any("\n" in a or '"' in a or "%" in a for a in argv[1:])
        assert argv[-1] == "fix it" and "--append-system-prompt" in argv
    finally:
        srv.TERMS.clear()


def test_explicit_claude_config_dir_for_the_default_passes_through(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    (tmp_path / ".claude").mkdir()
    monkeypatch.setattr(srv, "LAUNCH_CONFIG_DIR", str(tmp_path / ".claude"))
    assert srv.child_config_env({}, root=tmp_path / ".claude")["CLAUDE_CONFIG_DIR"] == str(tmp_path / ".claude")
    monkeypatch.setattr(srv, "LAUNCH_CONFIG_DIR", None)
    assert "CLAUDE_CONFIG_DIR" not in srv.child_config_env({"CLAUDE_CONFIG_DIR": "x"}, root=tmp_path / ".claude")


# ---------------------------------------------------------------- tasks and codex

@pytest.fixture
def tasks_home(plan_project, monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "TASKS_FILE", tmp_path / "app" / "tasks.json")
    monkeypatch.setattr(srv, "SNAP_DIR", tmp_path / "app" / "snapshots")
    monkeypatch.setattr(srv, "BASES_DIR", tmp_path / "app" / "bases")
    monkeypatch.setattr(srv, "CODEX", None)
    return plan_project


def test_a_task_starts_from_a_plain_folder_and_links_sessions_once(tasks_home):
    (tasks_home / ".claude" / "plan.md").write_text("- [x] one\n- [ ] two\n")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "Fix the figure labels\nmore detail"})
    assert t["title"] == "Fix the figure labels" and t["sessions"] == []
    for _ in range(2):
        srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "abc-123"}})
    t = srv.task_put({"id": t["id"], "link": {"provider": "codex", "id": "abc-123", "root": "/c"}})
    # the same id from two providers stays two sessions
    assert [(s["provider"], s["id"]) for s in t["sessions"]] == [("claude", "abc-123"), ("codex", "abc-123")]
    v = srv.tasks_view()[0]
    assert v["plan_progress"]["done"] == 1 and v["plan_progress"]["total"] == 2
    assert v["attention"] == []


def test_task_put_refuses_bad_input(tasks_home):
    with pytest.raises(ValueError):
        srv.task_put({"brief": "no folder"})
    with pytest.raises(ValueError):
        srv.task_put({"cwd": "/etc"})                               # outside $HOME
    t = srv.task_put({"cwd": str(tasks_home)})
    with pytest.raises(ValueError):
        srv.task_put({"id": t["id"], "link": {"provider": "other", "id": "x"}})
    with pytest.raises(ValueError):
        srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "../x"}})
    with pytest.raises(ValueError):
        srv.task_put({"id": "nope", "brief": "x"})


def test_codex_endpoints_start_link_and_approve(tasks_home, http_server):
    srv.CODEX = srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")])
    try:
        tok = {"X-Devtools-Token": "a" * 48, "Content-Type": "application/json"}
        t = srv.task_put({"cwd": str(tasks_home), "brief": "run the tests"})
        code, body = fetch(http_server + "/api/codex/start", "POST", tok, json.dumps(
            {"cwd": str(tasks_home), "text": "please run the tests", "task": t["id"]}).encode())
        assert code == 200, body
        tid = json.loads(body)["thread"]["id"]
        assert json.loads(body)["task"]["sessions"][0] == {**json.loads(body)["task"]["sessions"][0],
                                                           "provider": "codex", "id": tid}
        ask = None
        for _ in range(50):
            _, body = fetch(http_server + f"/api/codex/events?since=0&thread={tid}&wait=0.2", headers=tok)
            ask = next((e for e in json.loads(body)["events"] if e["method"] == "ember/approval"), None)
            if ask:
                break
        assert ask and srv.tasks_view()[0]["attention"] == [{"provider": "codex", "id": tid, "why": "approval"}]
        assert isinstance(ask["params"]["id"], int)                     # as the real Codex numbers its requests
        code, _ = fetch(http_server + "/api/codex/approve", "POST", tok,      # as the page sends it: text
                        json.dumps({"id": str(ask["params"]["id"]), "decision": "accept"}).encode())
        assert code == 200 and srv.tasks_view()[0]["attention"] == []
        code, _ = fetch(http_server + "/api/codex/approve", "POST", tok,
                        json.dumps({"id": ask["params"]["id"], "decision": "accept"}).encode())
        assert code == 409                                         # answered once only
    finally:
        srv.CODEX.close()


def test_opencode_endpoints_start_link_approve_and_label_the_model(tasks_home, http_server, monkeypatch):
    monkeypatch.setattr(srv, "OPENCODE", srv.opencode_client.Server(
        binary=[sys.executable, str(HERE / "fake_opencode.py")]))
    try:
        tok = {"X-Devtools-Token": "a" * 48, "Content-Type": "application/json"}
        t = srv.task_put({"cwd": str(tasks_home), "brief": "run the tests"})
        code, body = fetch(http_server + "/api/opencode/start", "POST", tok, json.dumps(
            {"cwd": str(tasks_home), "text": "please run the tests", "task": t["id"]}).encode())
        assert code == 200, body
        sid = json.loads(body)["session"]["id"]
        assert json.loads(body)["task"]["sessions"][0]["provider"] == "opencode"
        ask, end = None, time.monotonic() + 30     # a deadline, not a count: a poll with events returns at once
        while not ask and time.monotonic() < end:
            _, body = fetch(http_server + f"/api/opencode/events?since=0&session={sid}&wait=0.2", headers=tok)
            ask = next((e for e in json.loads(body)["events"] if e["method"] == "ember/approval"), None)
            if not ask:
                time.sleep(0.1)
        assert ask and srv.tasks_view()[0]["attention"] == [{"provider": "opencode", "id": sid, "why": "approval"}]
        code, _ = fetch(http_server + "/api/opencode/approve", "POST", tok,
                        json.dumps({"id": ask["params"]["id"], "decision": "accept"}).encode())
        assert code == 200 and srv.tasks_view()[0]["attention"] == []
        end = time.monotonic() + 30
        while True:
            msgs = srv.task_messages(None, "opencode", str(tasks_home), sid)
            if (msgs and msgs[-1]["role"] == "agent") or time.monotonic() > end:
                break
            time.sleep(0.1)
        assert msgs[-1] == {"role": "agent", "text": "echo: please run the tests",
                            "model": "ollama/qwen-fake", "where": "local"}
        assert any(m["role"] == "tool" and "make test" in m["text"] for m in msgs)
        d = srv.handoff_draft(None, t["id"], "claude")
        assert "Where OpenCode got to" in d["text"] and "OpenCode session " + sid in d["text"]
    finally:
        srv.OPENCODE.close()


def test_a_plain_folder_task_reviews_against_its_snapshot(tasks_home):
    (tasks_home / "notes.md").write_text("one\ntwo\nthree\n")
    (tasks_home / "gone.txt").write_text("bye\n")
    (tasks_home / ".env").write_text("SECRET=1\n")                  # never copied
    t = srv.task_put({"cwd": str(tasks_home), "brief": "edit notes"})
    assert not (srv.SNAP_DIR / t["id"] / ".env").exists()
    (tasks_home / "notes.md").write_text("one\n2\nthree\n")
    (tasks_home / "gone.txt").unlink()
    (tasks_home / "new.txt").write_text("hello\n")
    d = srv.folder_diff(t["id"], str(tasks_home))
    by = {f["path"]: f for f in d["files"]}
    assert d["snapshot"] and set(by) == {"notes.md", "gone.txt", "new.txt"}
    assert (by["notes.md"]["added"], by["notes.md"]["removed"]) == (1, 1)
    assert by["new.txt"]["status"] == "added" and by["gone.txt"]["status"] == "deleted"
    assert [l["text"] for l in by["notes.md"]["lines"] if l["t"] == "+"] == ["2"]
    srv.task_put({"id": t["id"], "snapshot": True})                  # "mark as reviewed"
    assert srv.folder_diff(t["id"], str(tasks_home))["files"] == []


def test_review_keeps_the_reviewed_figure_for_compare(figure):
    srv.review_write(str(figure), [{"type": "point", "x": .5, "y": .5, "text": "bigger"}], 0)
    keep = figure.parent / ".review" / "fig.png.reviewed.png"
    assert keep.read_bytes() == b"\x89PNG fake v1"
    assert srv.review_read(str(figure))["before"] is None          # not regenerated yet
    figure.write_bytes(b"\x89PNG fake v2")                          # the agent re-renders it
    d = srv.review_read(str(figure))
    assert d["stale"] and d["before"] == str(keep)
    assert keep.read_bytes() == b"\x89PNG fake v1"                  # both versions on disk
    d = srv.review_write(str(figure), d["comments"], d["revision"])   # an edit while comments are open
    assert keep.read_bytes() == b"\x89PNG fake v1" and d["stale"] and d["before"] == str(keep)
    done = [dict(c, status="resolved") for c in d["comments"]]
    srv.review_write(str(figure), done, d["revision"])             # all resolved: the comments are on v2
    assert keep.read_bytes() == b"\x89PNG fake v2" and srv.review_read(str(figure))["before"] is None


def test_a_handoff_draft_carries_brief_progress_files_comments_checks_and_source(tasks_home, tmp_path):
    root = tmp_path / "claude-root"
    (tasks_home / ".claude" / "plan.md").write_text("- [x] chose log scale\n- [ ] relabel axes\n")
    (tasks_home / "fig.R").write_text("plot(x)\n")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "Fix the figure axes"})
    (tasks_home / "fig.R").write_text("plot(log(x))\n")
    (tasks_home / ".review").mkdir()
    (tasks_home / ".review" / "fig.png.json").write_text(json.dumps({"comments": [
        {"x": .5, "y": .25, "text": "axis label too small", "status": "open"},
        {"x": .1, "y": .1, "text": "done already", "status": "resolved"}]}))
    sid = "sess-1"
    write_session(root / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(tasks_home)) / f"{sid}.jsonl", [
        {**rec_user("fix the axes"), "cwd": str(tasks_home)},
        rec_assistant([{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "Rscript -e 'testthat::test_dir(\"tests\")'"}}], rid="r1"),
        rec_tool_result("t1", "ok"),
        rec_assistant([{"type": "text", "text": "Switched to a log scale; labels still to do."}], rid="r2")])
    srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": sid, "root": str(root)}})
    d = srv.handoff_draft(root, t["id"], "codex")
    txt = d["text"]
    assert (d["from"], d["to"]) == ("claude", "codex")
    for want in ("Handoff to Codex", "Fix the figure axes", "Switched to a log scale",
                 "- [x] chose log scale", "- [ ] relabel axes", "fig.R (+1 −1)",
                 "against the folder as it was when the task started", "axis label too small",
                 "testthat", "Claude Code session sess-1"):
        assert want in txt, want
    assert "done already" not in txt


def test_codex_usage_never_starts_codex_for_someone_who_does_not_use_it(tasks_home):
    srv.CODEX = srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")])
    srv._codex_usage.update(t=0, v=None)
    try:
        assert srv.codex_usage() == {"found": True, "idle": True} and not srv.CODEX.alive()
        srv.CODEX.start()                                       # used in Ember: now it is read
        u = srv.codex_usage()
        assert u["plan"] == "plus" and [w["mins"] for w in u["windows"]] == [300, 10080]
    finally:
        srv.CODEX.close()
    srv.CODEX = srv.codex_client.AppServer()
    srv.CODEX.binary = None                                     # not installed at all
    assert srv.codex_usage() == {"found": False}


def test_a_small_brief_gets_the_biggest_fitting_coding_model_and_a_big_one_none():
    gb = 1024 ** 3
    models = [{"runtime": "ollama", "id": "qwen2.5:0.5b", "size_bytes": int(0.4 * gb)},
              {"runtime": "ollama", "id": "qwen2.5-coder:7b", "size_bytes": int(4.7 * gb)},
              {"runtime": "lmstudio", "id": "qwen2.5-coder-32b", "size_bytes": 20 * gb}]
    s = srv.local_suggestion("Fix the typo in the README title", models, {"ram": 32 * gb})
    assert s["suggest"] and s["model"] == "qwen2.5-coder:7b"            # 20 GB > half of 32 GB
    s = srv.local_suggestion("Fix the typo", models, {"ram": 64 * gb})
    assert s["model"] == "qwen2.5-coder-32b" and s["runtime"] == "lmstudio"
    assert not srv.local_suggestion("Refactor the database schema across modules", models, {"ram": 64 * gb})["suggest"]
    assert not srv.local_suggestion("Fix the typo", models, {"ram": 0.5 * gb})["suggest"]
    assert srv.local_suggestion("rename x", [], {"ram": 32 * gb})["why"] == "no local model downloaded"
    spec = srv.machine_specs()
    assert spec["cpus"] and (spec["ram"] is None or spec["ram"] > gb)


# ---------------------------------------------------------------- document preview (MarkItDown)

def make_docx(path, paragraphs, table):
    """A minimal real .docx (stdlib zip): paragraphs, then one table."""
    import zipfile
    from xml.sax.saxutils import escape
    W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    par = lambda t: f"<w:p><w:r><w:t>{escape(t)}</w:t></w:r></w:p>"
    rows = "".join("<w:tr>" + "".join(f"<w:tc>{par(c)}</w:tc>" for c in r) + "</w:tr>" for r in table)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml",
                   f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>'
                   + "".join(par(p) for p in paragraphs) + f"<w:tbl>{rows}</w:tbl></w:body></w:document>")


@pytest.fixture
def doc_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))   # a throwaway home, not the real one
    d = tmp_path / "docs"
    d.mkdir()
    srv._doc_cache.clear()
    yield d
    srv._doc_cache.clear()
    shutil.rmtree(d)


@pytest.fixture
def fake_markitdown(tmp_path, monkeypatch):
    """MARKITDOWN_BIN -> tests/fake_markitdown.py; returns a run counter."""
    if os.name == "nt":
        pytest.skip("the stub converter is a shebang script")
    exe = tmp_path / "markitdown"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE / "fake_markitdown.py"}" "$@"\n')
    exe.chmod(0o755)
    calls = tmp_path / "calls"
    monkeypatch.setenv("MARKITDOWN_BIN", str(exe))
    monkeypatch.setenv("FAKE_MARKITDOWN_LOG", str(calls))
    return lambda: len(calls.read_text()) if calls.exists() else 0


def test_doc_markdown_converts_hashes_and_caches_by_revision(doc_home, fake_markitdown):
    import hashlib
    f = doc_home / "plan.docx"
    f.write_bytes(b"revision one")
    code, r = srv.doc_markdown(str(f))
    assert code == 200 and "| Coffee | 3 |" in r["markdown"] and "Café" in r["markdown"]
    assert "# Report docx" in r["markdown"]                 # extension hint, bytes on stdin
    assert r["sha256"] == hashlib.sha256(b"revision one").hexdigest()
    assert r["path"] == str(f.resolve()) and r["truncated"] is False
    assert srv.doc_markdown(str(f))[1] is r and fake_markitdown() == 1   # cache hit
    f.write_bytes(b"revision two!")                         # new size and mtime: converted again
    code, r2 = srv.doc_markdown(str(f))
    assert fake_markitdown() == 2 and r2["sha256"] == hashlib.sha256(b"revision two!").hexdigest()


def test_doc_markdown_refuses_and_explains(doc_home, fake_markitdown, monkeypatch):
    (doc_home / "notes.txt").write_text("x")
    assert srv.doc_markdown(str(doc_home / "notes.txt"))[0] == 415
    (doc_home / "passwords.xlsx").write_bytes(b"x")
    assert srv.doc_markdown(str(doc_home / "passwords.xlsx"))[0] == 403
    assert srv.doc_markdown(str(doc_home / "missing.pptx"))[0] == 404
    with pytest.raises(ValueError):                         # outside home: the handler's 404
        srv.doc_markdown("/etc/hosts.docx")
    (doc_home / "bad.pptx").write_bytes(b"BROKEN")
    code, r = srv.doc_markdown(str(doc_home / "bad.pptx"))
    assert code == 422 and r["error"].endswith("ValueError: not a zip file")
    (doc_home / "long.xlsx").write_bytes(b"x")
    monkeypatch.setattr(srv, "DOC_MAX_CHARS", 10)
    code, r = srv.doc_markdown(str(doc_home / "long.xlsx"))
    assert code == 200 and r["truncated"] and len(r["markdown"]) == 10
    monkeypatch.setenv("MARKITDOWN_BIN", str(doc_home / "no-such-converter"))
    srv._doc_cache.clear()
    code, r = srv.doc_markdown(str(doc_home / "long.xlsx"))
    assert code == 503 and r["setup"] and "Add-ons" in r["error"]
    assert not srv.addon_installed({"kind": "venv", "name": "markitdown"})


def test_doc_markdown_over_http_and_the_addon_check(http_server, doc_home, fake_markitdown):
    f = doc_home / "deck.pptx"
    f.write_bytes(b"slides")
    url = http_server + "/api/doc/markdown?path=" + urllib.parse.quote(str(f))
    code, body = fetch(url, headers={"X-Devtools-Token": "a" * 48})
    assert code == 200 and json.loads(body)["markdown"].startswith("# Report pptx")
    assert fetch(url)[0] == 401
    assert srv.addon_installed({"kind": "venv", "name": "markitdown"})
    assert not srv.addon_installed({"kind": "venv", "name": "other"})
    shipped = {a["id"]: a for a in json.loads((HERE.parent / "addons.json").read_text())["addons"]}
    assert shipped["markitdown"]["check"] == {"kind": "venv", "name": "markitdown"}


REAL_MARKITDOWN = srv.APP_DIR / "markitdown" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


@pytest.mark.skipif(not REAL_MARKITDOWN.is_file(), reason="MarkItDown add-on not installed")
def test_real_markitdown_reads_docx_pptx_and_xlsx(doc_home, monkeypatch):
    monkeypatch.delenv("MARKITDOWN_BIN", raising=False)
    make_docx(doc_home / "memo.docx", ["Résumé of the plan"], [["Step", "Owner"], ["Draft", "Ana"]])
    # the add-on's own python has openpyxl and python-pptx (the xlsx/pptx extras)
    subprocess.run([str(REAL_MARKITDOWN), "-c", """
import sys
from openpyxl import Workbook
from pptx import Presentation
wb = Workbook(); ws = wb.active; ws.title = "Budget"
for r in (["Item", "Cost"], ["Coffee", 3]): ws.append(r)
wb.save(sys.argv[1])
p = Presentation(); s = p.slides.add_slide(p.slide_layouts[1])
s.shapes.title.text = "Quarterly plan"; s.placeholders[1].text = "Ship the connector"
p.save(sys.argv[2])
""", str(doc_home / "budget.xlsx"), str(doc_home / "deck.pptx")], check=True, timeout=120)
    want = {"memo.docx": ["Résumé of the plan", "| Step | Owner |", "| Draft | Ana |"],
            "budget.xlsx": ["## Budget", "| Item | Cost |", "| Coffee | 3 |"],
            "deck.pptx": ["# Quarterly plan", "Ship the connector"]}
    for name, needles in want.items():
        code, r = srv.doc_markdown(str(doc_home / name))
        assert code == 200, (name, r)
        for n in needles:
            assert n in r["markdown"], (name, n, r["markdown"])


def test_a_task_figure_compares_with_its_start_in_plain_folders_and_git(tasks_home):
    plain = tasks_home / "plain"
    plain.mkdir()
    (plain / "fig.png").write_bytes(b"\x89PNG v1")
    t = srv.task_put({"cwd": str(plain), "brief": "fix the figure"})
    assert srv.review_read(str(plain / "fig.png"), t["id"])["before"] is None      # unchanged yet
    (plain / "fig.png").write_bytes(b"\x89PNG v2")
    before = srv.review_read(str(plain / "fig.png"), t["id"])["before"]
    assert Path(before).read_bytes() == b"\x89PNG v1"
    repo = tasks_home / "repo"
    (repo / "out").mkdir(parents=True)
    (repo / "out" / "fig.png").write_bytes(b"\x89PNG head")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q"); run("add", "-A"); run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    t2 = srv.task_put({"cwd": str(repo), "brief": "fix it"})
    (repo / "out" / "fig.png").write_bytes(b"\x89PNG work")
    before = srv.review_read(str(repo / "out" / "fig.png"), t2["id"])["before"]
    assert Path(before).read_bytes() == b"\x89PNG head"
    assert srv.review_read(str(repo / "out" / "fig.png"))["before"] is None           # outside a task: as before


def test_a_plain_folder_review_lists_a_changed_figure(tasks_home):
    (tasks_home / "fig.png").write_bytes(b"\x89PNG\x00 v1")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "redo the figure"})
    (tasks_home / "fig.png").write_bytes(b"\x89PNG\x00 v2")
    (tasks_home / "new.png").write_bytes(b"\x89PNG\x00 new")
    by = {f["path"]: f for f in srv.folder_diff(t["id"], str(tasks_home))["files"]}
    assert by["fig.png"]["binary"] and by["fig.png"]["status"] == "modified"
    assert by["new.png"]["status"] == "added"


def test_claude_and_codex_hear_about_a_local_agent_only_when_one_is_ready(monkeypatch):
    monkeypatch.setattr(srv, "_local_note", {"t": 0, "v": ""})
    monkeypatch.setattr(srv.opencode_client, "local_models", lambda: [{"runtime": "ollama", "id": "qwen2.5-coder:7b", "size_bytes": 1}])
    monkeypatch.setattr(srv, "opencode", lambda: type("O", (), {"binary": "/x/opencode"})())
    note = srv.local_agent_note()
    assert "qwen2.5-coder:7b" in note and "Never hand over" in note
    args = srv.ember_prompt_args()
    assert args and note in args[-1]
    monkeypatch.setattr(srv, "_local_note", {"t": 0, "v": ""})
    monkeypatch.setattr(srv.opencode_client, "local_models", lambda: [])
    assert srv.local_agent_note() == ""                          # no local model: nothing added


# ---------------------------------------------------------------- provider adapter contract

@pytest.mark.parametrize("pid", ["claude", "codex", "opencode"])
def test_every_provider_meets_the_same_contract(pid, tasks_home, tmp_path, monkeypatch):
    """One session per provider, each from its fake, read through PROVIDERS alone:
    a name, found(), plain messages of the same shape, and a waiting() set."""
    import importlib.util as iu
    p = srv.PROVIDERS[pid]
    cwd = str(tasks_home)
    if pid == "claude":
        root = tmp_path / "claude-root"
        monkeypatch.setattr(srv, "find_claude", lambda: "/fake/claude")
        write_session(root / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd) / "s1.jsonl",
                      [{**rec_user("hello"), "cwd": cwd},
                       rec_assistant([{"type": "text", "text": "echo: hello"}], rid="r1")])
        sid = "s1"
    elif pid == "codex":
        root = None
        monkeypatch.setattr(srv, "CODEX", srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")]))
        monkeypatch.setenv("CODEX_BIN", str(HERE / "fake_codex.py"))      # found() without a real Codex (CI)
        sid = srv.CODEX.start_thread(cwd, "hello")["thread"]["id"]
    else:
        root = None
        monkeypatch.setattr(srv, "OPENCODE", srv.opencode_client.Server(binary=[sys.executable, str(HERE / "fake_opencode.py")]))
        srv.OPENCODE.start()
        sid = srv.OPENCODE.start_session(cwd, "hello")["id"]
    try:
        assert p.name and p.found() is True
        for _ in range(50):                                      # the reply may still be streaming
            msgs = srv.task_messages(root, pid, cwd, sid)
            if any(m["role"] == "agent" for m in msgs):
                break
            time.sleep(0.1)
        assert {m["role"] for m in msgs} <= {"user", "agent", "tool"}
        assert all(isinstance(m["text"], str) for m in msgs)
        assert ("user", "hello") in [(m["role"], m["text"]) for m in msgs]
        assert any(m["role"] == "agent" and "hello" in m["text"] for m in msgs)
        assert isinstance(p.waiting(), set)
        assert pid in srv.TASK_PROVIDERS
    finally:
        for c in (srv.CODEX, srv.OPENCODE):
            if c is not None and pid != "claude":
                c.close()
    with pytest.raises(ValueError):
        srv.task_messages(root, "nope", cwd, sid)


def test_claude_launch_and_resume_go_through_claude_argv(monkeypatch):
    monkeypatch.setattr(srv, "find_claude", lambda: "/fake/claude")
    monkeypatch.setattr(srv, "ember_prompt_args", lambda: [])
    new = srv.claude_argv(None, "hi", {})
    assert new[0] == "/fake/claude" and new[1] == "--session-id" and new[-1] == "hi"
    assert srv.claude_argv("abc", "ignored", {})[:3] == ["/fake/claude", "--resume", "abc"]


def test_a_task_can_work_in_its_own_worktree(tasks_home):
    repo = tasks_home / "wt-repo"
    repo.mkdir()
    (repo / "a.txt").write_text("one\n")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q"); run("add", "-A"); run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    t = srv.task_put({"cwd": str(repo), "brief": "edit a", "worktree": True})
    wt = Path(t["worktree"])
    assert wt.is_dir() and (wt / "a.txt").read_text() == "one\n" and t["cwd"] == str(repo.resolve())
    (wt / "a.txt").write_text("two\n")                               # the agent works here
    assert (repo / "a.txt").read_text() == "one\n"                   # the folder itself is untouched
    assert [f["path"] for f in srv.git_diff(str(wt))["files"]] == ["a.txt"]
    assert "a.txt (+1 −1)" in srv.handoff_draft(None, t["id"], "codex")["text"]
    plain = tasks_home / "wt-plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="Git repository"):
        srv.task_put({"cwd": str(plain), "brief": "x", "worktree": True})


def test_untrusted_task_ids_and_link_roots_are_refused(tasks_home, tmp_path):
    assert srv.folder_diff("../../etc", str(tasks_home)) == {"git": False, "files": []}
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    with pytest.raises(ValueError):                                  # outside $HOME
        srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "s1", "root": "/etc"}})
    with pytest.raises(ValueError, match="profile"):                 # under $HOME but not a profile
        srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "s1", "root": str(tasks_home)}})


def test_a_link_in_review_never_redirects_a_write(figure, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    rv = figure.parent / ".review"
    rv.mkdir()
    (rv / "fig.png.reviewed.png").symlink_to(outside)               # planted by a repo or an agent
    with pytest.raises(ValueError, match="link"):
        srv.review_write(str(figure), [{"type": "point", "x": .5, "y": .5, "text": "t"}], 0)
    assert outside.read_text() == "keep me"
    (rv / "fig.png.reviewed.png").unlink()
    rv.rmdir()
    (figure.parent / ".review").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="link"):
        srv.review_read(str(figure))


def test_a_task_figures_start_version_lives_in_embers_folder(tasks_home):
    (tasks_home / "fig.png").write_bytes(b"\x89PNG v1")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "fig"})
    (tasks_home / "fig.png").write_bytes(b"\x89PNG v2")
    before = Path(srv.review_read(str(tasks_home / "fig.png"), t["id"])["before"])
    assert srv.BASES_DIR in before.parents and before.read_bytes() == b"\x89PNG v1"
    assert not (tasks_home / ".review").exists()                     # a GET wrote nothing in the project


def test_the_walk_cap_never_hides_an_edit(tasks_home, monkeypatch):
    for i in range(5):
        (tasks_home / f"f{i}.txt").write_text(f"{i}\n")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    monkeypatch.setattr(srv, "SNAP_MAX_FILES", 2)                    # later walks see fewer files
    (tasks_home / "f4.txt").write_text("edited\n")
    by = {f["path"]: f for f in srv.folder_diff(t["id"], str(tasks_home))["files"]}
    assert "f4.txt" in by and by["f4.txt"]["status"] != "deleted"


def test_creating_a_worktree_runs_no_repository_hook(tasks_home):
    repo = tasks_home / "hooked"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q"); run("add", "-A"); run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    marker = tasks_home / "hook-ran"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    srv.task_put({"cwd": str(repo), "brief": "x", "worktree": True})
    assert not marker.exists()


def test_a_plain_folder_diff_never_reads_through_a_link_or_a_huge_file(tasks_home, tmp_path):
    (tasks_home / "a.txt").write_text("a\n")
    (tasks_home / "b.txt").write_text("b\n")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET\n")
    (tasks_home / "a.txt").unlink()
    (tasks_home / "a.txt").symlink_to(secret)                        # swapped for a link by an agent
    (tasks_home / "b.txt").write_text("x" * (srv.UNTRACKED_MAX_BYTES + 10))
    d = srv.folder_diff(t["id"], str(tasks_home))
    text = json.dumps(d)
    assert "TOP SECRET" not in text and len(text) < 100_000


def test_a_worktree_task_hands_over_from_where_it_works(tasks_home, tmp_path):
    repo = tasks_home / "hw-repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "plan.md").write_text("- [ ] one\n- [ ] two\n")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    run("init", "-q"); run("add", "-A"); run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    t = srv.task_put({"cwd": str(repo), "brief": "two things", "worktree": True})
    wt = Path(t["worktree"])
    (wt / ".claude" / "plan.md").write_text("- [x] one\n- [ ] two\n")   # ticked in the worktree
    root = tmp_path / "claude-root"
    write_session(root / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(wt)) / "w1.jsonl",
                  [{**rec_user("go"), "cwd": str(wt)}, rec_assistant([{"type": "text", "text": "did one"}], rid="r1")])
    (root / "projects").mkdir(exist_ok=True)
    srv.task_put({"id": t["id"], "link": {"provider": "claude", "id": "w1", "root": str(root)}})
    txt = srv.handoff_draft(root, t["id"], "codex")["text"]
    assert "did one" in txt and "- [x] one" in txt
    assert srv.tasks_view()[0]["plan_progress"]["done"] == 1


def test_odd_review_files_and_task_entries_never_break_tasks(tasks_home):
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    (tasks_home / ".review").mkdir()
    (tasks_home / ".review" / "a.png.json").write_text('{"comments": ["x", {"status": "open", "x": "?"}]}')
    (tasks_home / ".review" / "b.png.json").write_text("[]")
    assert "Handoff to" in srv.handoff_draft(None, t["id"], "codex")["text"]
    data = json.loads(srv.TASKS_FILE.read_text())
    data["tasks"].append({"id": "nocwd"})                             # an entry without a folder
    srv.TASKS_FILE.write_text(json.dumps(data))
    assert [x["id"] for x in srv.tasks_view()] == [t["id"]]


def test_a_corrupt_tasks_file_is_kept_aside_before_it_is_replaced(tasks_home):
    srv.TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    srv.TASKS_FILE.write_text("{not json")
    srv.task_put({"cwd": str(tasks_home), "brief": "after"})
    kept = list(srv.TASKS_FILE.parent.glob("tasks.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text() == "{not json"


def test_a_plain_folder_diff_never_reads_through_a_linked_folder(tasks_home, tmp_path):
    (tasks_home / "sub").mkdir()
    (tasks_home / "sub" / "f.txt").write_text("mine\n")
    t = srv.task_put({"cwd": str(tasks_home), "brief": "x"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f.txt").write_text("TOP SECRET\n")
    shutil.rmtree(tasks_home / "sub")
    (tasks_home / "sub").symlink_to(outside, target_is_directory=True)   # the folder became a link
    assert "TOP SECRET" not in json.dumps(srv.folder_diff(t["id"], str(tasks_home)))


# ---------------------------------------------------------------- every agent from All panes
def test_local_models_are_named_runtime_slash_id_split_once():
    assert srv.split_local_model("lmstudio/google/gemma-4-12b") == ("lmstudio", "google/gemma-4-12b")
    assert srv.split_local_model("ollama/qwen2.5:0.5b") == ("ollama", "qwen2.5:0.5b")
    assert srv.split_local_model("gpt-x") == (None, "gpt-x")
    assert srv.split_local_model("openai/gpt-x") == (None, "openai/gpt-x")     # not a runtime: as given
    assert srv.split_local_model("") == (None, None) and srv.split_local_model("ollama/") == (None, "ollama/")


def test_codex_terminal_takes_the_model_and_embers_instructions(monkeypatch, tmp_path):
    """+ codex: Codex's own UI with the chosen model (a local one through --oss),
    Ember's note and the Viz folder as -c overrides, a prompt never read as a flag."""
    seen = {}

    class FakeTerm:
        def __init__(self, argv, cwd, **kw):
            seen["argv"], seen["cwd"] = argv, cwd
            self.id, self.alive = "t", True
    monkeypatch.setattr(srv, "PosixTerm", FakeTerm)
    monkeypatch.setattr(srv, "WindowsTerm", FakeTerm)
    monkeypatch.setattr(srv, "HAS_TERMINAL", True)
    monkeypatch.setattr(srv, "codex_bin", lambda: "/bin/codex")
    monkeypatch.setattr(srv, "codex_instructions", lambda c: ('say "hi"\nthen go', {
        "sandbox_workspace_write": {"writable_roots": ["/mine", "/viz"]}}))
    srv.TERMS.clear()
    try:
        t = srv.start_term("codex", str(tmp_path), prompt="-x fix", opts={"model": "lmstudio/google/gemma-4-12b"})
        a = seen["argv"]
        assert a[0] == "/bin/codex" and a[-1] == " -x fix" and t.kind == "codex"
        assert a[a.index("--local-provider") + 1] == "lmstudio" and "--oss" in a
        assert a[a.index("-m") + 1] == "google/gemma-4-12b"
        assert 'developer_instructions="say \\"hi\\"\\nthen go"' in a              # one TOML string
        assert 'sandbox_workspace_write.writable_roots=["/mine", "/viz"]' in a
        srv.start_term("codex", str(tmp_path), opts={"model": "gpt-x"})
        assert "--oss" not in seen["argv"] and seen["argv"][seen["argv"].index("-m") + 1] == "gpt-x"
        srv.start_term("codex", str(tmp_path), opts={"model": "x; rm -rf ~"})
        assert "-m" not in seen["argv"]                                          # a bad name is dropped
        assert "-c" not in srv.codex_argv(r"C:\npm\codex.cmd", "hi")            # no quoted overrides through cmd.exe
        monkeypatch.setattr(srv, "codex_bin", lambda: None)
        with pytest.raises(FileNotFoundError, match="CODEX_BIN"):
            srv.start_term("codex", str(tmp_path))
        with pytest.raises(ValueError, match="unknown terminal kind"):
            srv.start_term("nope", str(tmp_path))                                # never Claude by default
    finally:
        srv.TERMS.clear()


def test_codex_instructions_extend_the_persons_own(monkeypatch):
    """Ember's note goes after the person's developer_instructions and the Viz
    folder after their writable roots: added, never replacing."""
    monkeypatch.setattr(srv, "local_agent_note", lambda: "")
    for own, dev0, roots in ((True, "Answer in French.", ["/mine"]), (False, None, [])):
        monkeypatch.setattr(srv, "_codex_inst", {"t": 0, "v": (None, None)})
        c = srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")]
                                       + (["--own-config"] if own else []))
        try:
            dev, cfg = srv.codex_instructions(c)
        finally:
            c.close()
        assert (dev.split("\n\n")[0] == dev0) if dev0 else dev.startswith("This session runs inside Ember")
        assert str(srv.VIZ_DIR) in dev and "$CLAUDE_DEVTOOLS_VIZ_DIR" not in dev
        assert cfg == {"sandbox_workspace_write": {"writable_roots": roots + [str(srv.VIZ_DIR)]}}


def test_agent_note_names_the_viz_folder_and_leaves_out_the_local_hint_for_opencode(monkeypatch):
    monkeypatch.setattr(srv, "local_agent_note", lambda: "LOCAL HINT")
    assert str(srv.VIZ_DIR) in srv.agent_note() and srv.agent_note().endswith("LOCAL HINT")
    assert "LOCAL HINT" not in srv.agent_note(local=False)
    assert "Claude Code (CLAUDE_DEVTOOLS_UI" not in srv.agent_note()


def test_codex_start_endpoint_uses_the_chosen_model(tasks_home, http_server, monkeypatch):
    monkeypatch.setattr(srv, "CODEX", srv.codex_client.AppServer(binary=[sys.executable, str(HERE / "fake_codex.py")]))
    monkeypatch.setattr(srv, "_codex_inst", {"t": 0, "v": (None, None)})
    monkeypatch.setattr(srv, "local_agent_note", lambda: "")
    try:
        tok = {"X-Devtools-Token": "a" * 48, "Content-Type": "application/json"}
        t = srv.task_put({"cwd": str(tasks_home), "brief": "hi"})
        code, body = fetch(http_server + "/api/codex/start", "POST", tok, json.dumps(
            {"cwd": str(tasks_home), "text": "hi", "task": t["id"], "model": "ollama/qwen2.5:0.5b"}).encode())
        assert code == 200, body
        r = json.loads(body)
        th = srv.CODEX.read(r["thread"]["id"], turns=False)["thread"]
        assert (th["modelProvider"], th["model"]) == ("ollama", "qwen2.5:0.5b")
        assert str(srv.VIZ_DIR) in th["ember"]["developerInstructions"]
        assert r["task"]["sessions"][0]["model"] == "ollama/qwen2.5:0.5b"          # shown on the task
        code, body = fetch(http_server + "/api/codex/start", "POST", tok, json.dumps(
            {"cwd": str(tasks_home), "text": "hi", "model": "a b"}).encode())
        assert code == 409, body
        code, body = fetch(http_server + "/api/codex/models", headers=tok)
        assert code == 200 and json.loads(body)["models"] == [{"id": "gpt-x", "label": "GPT-X", "default": True}]
    finally:
        srv.CODEX.close()


def test_opencode_gets_local_models_without_touching_the_persons_config(monkeypatch, tmp_path):
    """Ember's `opencode serve` learns each downloaded model through
    OPENCODE_CONFIG_CONTENT; a provider the person configured keeps its address."""
    monkeypatch.setattr(srv, "local_models_cached", lambda max_age=30: [
        {"runtime": "lmstudio", "id": "google/gemma-4-12b"}, {"runtime": "ollama", "id": "qwen2.5:0.5b"}])
    cfg = tmp_path / "opencode"
    cfg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    c = json.loads(srv.opencode_local_env()["OPENCODE_CONFIG_CONTENT"])["provider"]
    assert c["lmstudio"]["options"]["baseURL"] == "http://127.0.0.1:1234/v1"
    assert c["ollama"]["models"] == {"qwen2.5:0.5b": {"name": "qwen2.5:0.5b"}}
    (cfg / "opencode.jsonc").write_text('{\n  // mine\n  "provider": {"ollama": {"options": {"baseURL": "http://box:11434/v1"}},},\n}\n')
    assert srv.own_opencode_providers() == {"ollama"}
    c = json.loads(srv.opencode_local_env()["OPENCODE_CONFIG_CONTENT"])["provider"]
    assert c["ollama"] == {"models": {"qwen2.5:0.5b": {"name": "qwen2.5:0.5b"}}}      # their address stays
    assert "npm" in c["lmstudio"]
    assert not (cfg / "opencode.json").exists()                                     # never written
    monkeypatch.setattr(srv, "local_models_cached", lambda max_age=30: [])
    assert srv.opencode_local_env() == {}


def test_opencode_models_endpoint_shows_only_downloaded_local_models(tasks_home, http_server, monkeypatch):
    monkeypatch.setattr(srv, "OPENCODE", srv.opencode_client.Server(
        binary=[sys.executable, str(HERE / "fake_opencode.py")]))
    monkeypatch.setattr(srv, "local_models_cached", lambda max_age=30: [{"runtime": "ollama", "id": "qwen2.5:0.5b"}])
    monkeypatch.setattr(srv, "own_opencode_providers", lambda: set())
    srv.OPENCODE.extra_env = srv.opencode_local_env
    try:
        tok = {"X-Devtools-Token": "a" * 48}
        code, body = fetch(http_server + "/api/opencode/models?cwd=" + urllib.parse.quote(str(tasks_home)), headers=tok)
        assert code == 200, body
        ids = [m["id"] for m in json.loads(body)["models"]]
        # qwen-fake is in the runtime's catalog but not downloaded here: left out
        assert "ollama/qwen2.5:0.5b" in ids and "ollama/qwen-fake" not in ids and "opencode/big-pickle" in ids
    finally:
        srv.OPENCODE.close()


# ---------------------------------------------------------------- dropped files

def test_save_upload_copies_into_attachments_safely(monkeypatch, tmp_path):
    home = tmp_path / "home"
    proj = home / "proj"
    proj.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    b64 = base64.b64encode(b"hello").decode()
    p = Path(srv.save_upload(str(proj), "a.txt", b64)["path"])
    assert p == proj / ".ember-attachments" / "a.txt" and p.read_bytes() == b"hello"
    # never overwrites; a path in the name stays inside the attachments folder
    assert Path(srv.save_upload(str(proj), "a.txt", b64)["path"]).name == "a-1.txt"
    assert Path(srv.save_upload(str(proj), "../../evil.txt", b64)["path"]).parent == proj / ".ember-attachments"
    assert p.read_bytes() == b"hello"
    # git status stays clean, and the line is written once
    assert (proj / ".git" / "info" / "exclude").read_text().count(".ember-attachments/") == 1
    if os.name != "nt":                                         # Windows: links need a privilege
        # a link planted in the attachments folder is never followed
        (proj / ".ember-attachments" / "c.txt").symlink_to(tmp_path / "victim.txt")
        assert Path(srv.save_upload(str(proj), "c.txt", b64)["path"]).name == "c-1.txt"
        assert not (tmp_path / "victim.txt").exists()
    for bad in [(str(tmp_path / "outside"), "a.txt", b64),     # outside home
                (str(proj), "id_rsa", b64),                    # looks like a secret
                (str(proj), ".env", b64),                      # a dotfile secret, before its dot goes
                (str(proj), "b.txt", "not base64!"),
                (str(proj), "b.txt", ["not", "text"])]:
        (tmp_path / "outside").mkdir(exist_ok=True)
        with pytest.raises(ValueError):
            srv.save_upload(*bad)


def test_upload_route_refuses_oversize_before_reading(http_server):
    code, body = fetch(http_server + "/api/upload", method="POST",
                       headers={"X-Devtools-Token": "a" * 48, "Content-Type": "application/json",
                                "Content-Length": str(srv.UPLOAD_MAX * 2)}, body=b"{}")
    assert code == 413, body


# ---------------------------------------------------------------- subscriptions (z.ai estimate)

def _utc8(y, m, d, h):
    return srv.datetime(y, m, d, h, tzinfo=srv.UTC8).timestamp()


def test_zai_credits_by_model_and_peak_hours():
    peak, off, sat = _utc8(2026, 11, 25, 15), _utc8(2026, 11, 25, 9), _utc8(2026, 11, 28, 15)
    full = 4.6 + 1.1 + 16
    assert srv.zai_credits("glm-5.4", 10000, 10000, 10000, peak) == pytest.approx(full)
    assert srv.zai_credits("GLM-5.4", 10000, 10000, 10000, off) == pytest.approx(full / 2)
    assert srv.zai_credits("glm-5.4", 10000, 10000, 10000, sat) == pytest.approx(full / 2)   # weekend: off-peak
    assert srv.zai_credits("glm-5.3", 10000, 0, 10000, peak) == pytest.approx(6.9 + 24)
    assert srv.zai_credits("glm-5.3-flash", 10000, 10000, 10000, peak) == pytest.approx(1.15 + 0.28 + 4)
    assert srv.zai_credits("glm-9", 1, 1, 1, peak) is None


def test_zai_windows_and_plan():
    now = _utc8(2026, 11, 25, 16)
    msgs = [(now - 3600, "glm-5.4", 10000, 0, 0),           # 15:00: peak
            (now - 6 * 3600, "glm-5.4", 10000, 0, 0),       # 10:00: off-peak, out of the 5 hours
            (now - 8 * 86400, "glm-5.4", 10000, 0, 0),      # out of the week
            (now - 60, "glm-x", 10000, 0, 0)]               # no published rate
    w, unpriced = srv.zai_windows(msgs, now, "lite")
    assert [x["used"] for x in w] == [4.6, 6.9] and unpriced == 1
    assert w[0]["used_pct"] == pytest.approx(4.6 / 2000 * 100, abs=0.1) and w[0]["resets_at"] == now - 3600 + 5 * 3600
    assert w[1]["resets_at"] is None
    assert srv.zai_windows(msgs, now, None)[0][0]["used_pct"] is None        # no plan, no %


def test_zai_messages_reads_only_finished_zai_answers(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert srv.zai_messages(0) is None                                         # no store
    db = tmp_path / "opencode" / "opencode.db"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE message (id text, session_id text, time_created integer, time_updated integer, data text)")
    rows = [{"role": "assistant", "providerID": "zai-coding-plan", "modelID": "glm-5.4", "time": {"completed": 2000},
             "tokens": {"input": 5, "output": 6, "reasoning": 1, "cache": {"read": 7}}},
            {"role": "assistant", "providerID": "zai-coding-plan", "modelID": "glm-5.4", "time": {}},     # running
            {"role": "assistant", "providerID": "anthropic", "modelID": "x", "time": {"completed": 2000}},
            {"role": "user", "providerID": "zai-coding-plan", "time": {"completed": 2000}}]
    for i, d in enumerate(rows):
        con.execute("INSERT INTO message VALUES (?, 's', 1000, 1000, ?)", (str(i), json.dumps(d)))
    con.commit()
    con.close()
    assert srv.zai_messages(0) == [(2.0, "glm-5.4", 5, 7, 7)]


def test_subscriptions_isolate_a_failing_source_and_cache(monkeypatch):
    calls = []

    def ok():
        calls.append(1)
        return {"plan": None, "source": "official", "windows": []}

    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(srv, "SUB_SOURCES", [("a", "A", ok), ("b", "B", boom)])
    monkeypatch.setattr(srv, "_subs_cache", {})
    r = srv.subscriptions()
    srv.subscriptions()
    assert [x["id"] for x in r] == ["a", "b"] and r[1]["reason"].startswith("could not read") and calls == [1]


def test_save_upload_excludes_the_folder_in_a_git_worktree(monkeypatch, tmp_path):
    home = tmp_path / "home"
    repo = home / "repo"
    repo.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    for a in (["init", "-q"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x"],
              ["worktree", "add", "-q", str(repo / "wt")]):
        subprocess.run(["git", *a], cwd=repo, check=True)
    srv.save_upload(str(repo / "wt"), "a.txt", base64.b64encode(b"x").decode())
    status = subprocess.run(["git", "status", "--porcelain"], cwd=repo / "wt", capture_output=True, text=True).stdout
    assert ".ember-attachments" not in status


def test_a_finished_runs_live_record_leaves_the_details_to_its_reply():
    r = {"status": "done", "steps": [{"kind": "Bash", "text": "Bash: ls", "detail": "$ ls\na"}]}
    assert srv.run_public(r)["steps"] == [{"kind": "Bash", "text": "Bash: ls"}]
    r["status"] = "running"
    assert srv.run_public(r)["steps"][0]["detail"] == "$ ls\na"


def test_the_task_you_last_wrote_in_comes_first(tasks_home):
    old = srv.task_put({"cwd": str(tasks_home), "brief": "old"})
    new = srv.task_put({"cwd": str(tasks_home), "brief": "new"})
    assert [x["id"] for x in srv.tasks_view()] == [new["id"], old["id"]]       # no message yet: newest created
    srv.thread_add(old["id"], {"kind": "message", "from": "you", "text": "hi"})
    assert [x["id"] for x in srv.tasks_view()] == [old["id"], new["id"]]
    srv.thread_add(new["id"], {"kind": "message", "from": "codex", "text": "an agent's reply"})
    assert srv.tasks_view()[0]["id"] == old["id"]                               # only your own word moves it
    srv.task_put({"id": new["id"], "touched": True})                          # a message straight to its session
    assert srv.tasks_view()[0]["id"] == new["id"]
