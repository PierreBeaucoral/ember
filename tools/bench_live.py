"""Live-session cost benchmark (stdlib only).

    python3 tools/bench_live.py [--legacy OLD_SERVER_PY] [500 5000 20000]

For each size, writes a synthetic transcript (one user message and one
assistant reply with usage per turn) in a throwaway directory and reports,
as the median of 3 trials, Python time for:
  initial   – /api/session: parse + serialize the whole transcript
  new turn  – /api/session/tail after one appended turn
  unchanged – /api/session/tail when nothing moved (a stat)
  fallback  – /api/session/tail for an unknown cursor (a full snapshot)
and the size of the changed response. `legacy` is the pre-patch tail (full
re-parse, last 30 entries + the whole context series): the session_tail and
session_json of OLD_SERVER_PY (e.g. `git show dde9ab4:server.py > old.py`,
next to a copy of winconpty.py), or, without it, that response rebuilt from
this server's parse_session.
Browser time, disk cold start and transfer are outside it.
"""
import importlib.util
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

TRIALS = 3


def turn(i):
    ts = f"2026-11-26T{(i // 3600) % 24:02d}:{(i // 60) % 60:02d}:{i % 60:02d}.000Z"
    user = {"type": "user", "uuid": f"u{i}", "timestamp": ts, "sessionId": "bench", "cwd": "/w",
            "message": {"role": "user", "content": f"Prompt {i}: " + "please look at this " * 15}}
    asst = {"type": "assistant", "uuid": f"a{i}", "requestId": f"req_{i}", "timestamp": ts,
            "sessionId": "bench", "cwd": "/w",
            "message": {"role": "assistant", "model": "claude-opus-5-5",
                        "content": [{"type": "text", "text": f"Answer {i}: " + "here is the reply " * 25}],
                        "usage": {"input_tokens": 12, "output_tokens": 300,
                                  "cache_read_input_tokens": 20_000 + 7 * (i % 20_000),
                                  "cache_creation_input_tokens": 500}}}
    return "".join(json.dumps(r) + "\n" for r in (user, asst))


def legacy_tail(path, since):
    if old:
        return json.dumps(old.session_tail(path, "", since), ensure_ascii=False).encode("utf-8")
    d = srv.parse_session(path)
    start = max(0, min(since, len(d["entries"])) - 30)
    return json.dumps({"key": "k", "start": start, "entries": d["entries"][start:],
                       "total": len(d["entries"]), "totals": d["totals"],
                       "tool_counts": d["tool_counts"], "context_series": d["context_series"],
                       "subagents": d["subagents"], "title": d["title"], "context": d["context"]},
                      ensure_ascii=False).encode("utf-8")


def clock(fn):
    t = time.perf_counter()
    out = fn()
    return (time.perf_counter() - t) * 1000, out


def reset():
    srv._session_cache.clear()
    srv._live.clear()


def bench(n):
    f = TMP / f"s{n}.jsonl"
    f.write_text("".join(turn(i) for i in range(n)))
    mb = f.stat().st_size / 1e6
    nxt = n
    res = {k: [] for k in ("init", "init_kb", "new", "new_kb", "unch", "fall", "fall_kb", "leg", "leg_kb", "leg_init")}
    for _ in range(TRIALS):
        reset()
        ms, body = clock(lambda: srv.session_json(f))
        res["init"].append(ms); res["init_kb"].append(len(body) / 1e3)
        d = json.loads(body)
        key, cursor, n_entries = d["key"], d["cursor"], len(d["entries"])
        with open(f, "a") as fh:
            fh.write(turn(nxt)); nxt += 1
        ms, body = clock(lambda: srv.session_tail(f, key, cursor))
        r = json.loads(body)
        assert not r.get("snapshot") and len(r["entries"]) == 2, "one new turn must be a 2-entry patch"
        res["new"].append(ms); res["new_kb"].append(len(body) / 1e3)
        ms, body = clock(lambda: srv.session_tail(f, r["key"], r["cursor"]))
        assert json.loads(body).get("unchanged")
        res["unch"].append(ms)
        reset()
        ms, body = clock(lambda: srv.session_tail(f, "", "unknown:0"))
        res["fall"].append(ms); res["fall_kb"].append(len(body) / 1e3)
        ms, body = clock(lambda: legacy_tail(f, n_entries))
        res["leg"].append(ms); res["leg_kb"].append(len(body) / 1e3)
        if old:
            old._session_cache.clear()
            res["leg_init"].append(clock(lambda: old.session_json(f))[0])
    return mb, {k: statistics.median(v) if v else float("nan") for k, v in res.items()}


def main(sizes):
    print(f"Python {sys.version.split()[0]} · {sys.platform} · median of {TRIALS} trials\n")
    print(f"legacy = {'the --legacy server.py' if old else 'rebuilt from this parse_session'}\n")
    print("| Turns | Input | Initial: legacy | Initial parse+serialize | Initial body | New turn: legacy | New turn: patch "
          "| Changed body: legacy | Changed body: patch | Unchanged | Snapshot fallback |")
    print("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for n in sizes:
        mb, m = bench(n)
        print(f"| {n:,} | {mb:.2f} MB | {m['leg_init']:.1f} ms | {m['init']:.1f} ms | {m['init_kb'] / 1e3:.2f} MB "
              f"| {m['leg']:.1f} ms | {m['new']:.2f} ms | {m['leg_kb']:.0f} KB | {m['new_kb']:.1f} KB "
              f"| {m['unch']:.3f} ms | {m['fall']:.1f} ms / {m['fall_kb'] / 1e3:.2f} MB |")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


if __name__ == "__main__":                  # importable for turn() (tools/bench_live_browser.py)
    TMP = Path(tempfile.mkdtemp(prefix="ember-bench-"))
    os.environ["HOME"] = str(TMP)           # server.py makes its data dir under HOME
    srv = load(Path(__file__).resolve().parent.parent / "server.py", "ember_server")
    old = None
    if sys.argv[1:2] == ["--legacy"]:
        old = load(sys.argv[2], "ember_old")
        del sys.argv[1:3]
    main([int(a) for a in sys.argv[1:]] or [500, 5000, 20000])
