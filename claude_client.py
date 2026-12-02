"""Claude Code run headless (`claude -p --output-format stream-json`), one child per run.

Each run is one non-interactive Claude Code process in a folder: the prompt goes
in on stdin as a stream-json user message (so long prompts and the variadic --allowedTools /
--mcp-config flags never swallow it), and its stream-json lines on stdout become
events in one ring, read with `events_since` like codex_client.AppServer's.

"Send now" (Claude Code's Ctrl+X Ctrl+S): stdin stays open while the run works, and steer()
writes another user message. Probed live on 2026-11-30 (2.1.332, Ember's argv): one sent while
a tool runs joins the turn (one result); one sent while the final text streams becomes a second
turn (a second result). --replay-user-messages echoes each message when Claude takes it in, so a
run ends at a result only once every message sent is taken in, and the results are joined; stdin
closes then (the process itself may take ~20 s more to exit: the person's session-end hooks).

Print mode cannot ask the person anything, so every run uses
--permission-mode dontAsk --permission-prompts none: what is not pre-approved is
refused and comes back to the model as an error tool_result. Every run has the
person's skills and sub-agents (Skill, Task/Agent), as in the terminal. "read" runs
get Read, Grep and Glob besides: --tools limits the built-in tools Claude, its
sub-agents and its skills can see, so allow rules in the person's or project's
settings cannot widen a read run. Where Claude Code's OS sandbox exists (macOS,
Linux with bubblewrap), a read run also has Bash, inside the sandbox with writes
denied in its folder and home (read_sandbox). "edit" runs see every built-in tool and are
allowed Edit, Write, MultiEdit, NotebookEdit, Bash (a shell, so the agent can
run tests and builds; Pierre asked for it on 2026-11-27), minus DENIED_BASH, and
WebSearch/WebFetch; the person's own allow rules add the rest. Read runs have no web.
--strict-mcp-config loads Ember's MCP server only (none of the person's
connectors). (acceptEdits was tried live and let `touch` through Bash, so it is
not used.) Checked live on 2026-11-26: a read run that tried Write was refused
and created nothing; on 2026-11-27, nor did a `coder` sub-agent or a Bash skill.
A sub-agent's lines carry parent_tool_use_id: its tools are shown (sub: true, and parent:
the tool_use id that launched the agent), its text is not taken as the reply. The lead's
thinking blocks are counted, never sent as text (claude/thinking: their length in characters).

Shapes observed from Claude Code 2.1.332 (`--verbose --include-partial-messages`),
keys only, one line each; the reader uses the ones marked *:

    system/hook_started   {type, subtype, hook_event, hook_id, hook_name, session_id, uuid}
    system/hook_response  {... exit_code, outcome, output, stdout, stderr}
  * system/init           {type, subtype, session_id, model, cwd, tools[], permissionMode,
                           mcp_servers, skills, slash_commands, claude_code_version, ...}
    system/status | thinking_tokens | commands_changed   {type, subtype, session_id, ...}
    system/permission_denied  {tool_name, tool_use_id, decision_reason_type, message}
  * stream_event          {type, event: {type: content_block_delta, index,
                           delta: {type: text_delta, text}}, session_id, parent_tool_use_id}
                          (also message_start, content_block_start/stop, message_delta, message_stop)
  * assistant             {type, message: {id, usage: {input_tokens, cache_creation_input_tokens,
                           cache_read_input_tokens, output_tokens, service_tier},
                           content: [{type: text, text} | {type: tool_use, id, name, input}
                           | {type: thinking, ...}]},
                           session_id, parent_tool_use_id}
  * user                  {type, message: {content: [{type: tool_result, tool_use_id,
                           content: str | [{type: text, text}], is_error?}]},
                           tool_use_result, tool_result_meta}
  * rate_limit_event      {type, rate_limit_info: {status: allowed | rejected, resetsAt,
                           rateLimitType: five_hour | seven_day, ...}, session_id}
  * result/success        {type, subtype, is_error, result, duration_ms, num_turns, usage,
                           total_cost_usd, permission_denials[], stop_reason, session_id, ...}

A refused tool arrives as a tool_result with is_error true (and a
system/permission_denied line, and an entry in result.permission_denials).
One API message arrives over several assistant lines with the same message.id
and usage: its usage is reported once per id (claude/usage), the lead's only.
"""
import collections
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid

PENDING_WAIT = 60               # s of silence after a result, a message sent now still unanswered: the run ends
EVENTS_KEPT = 5000              # ponytail: one ring for all runs; per-run rings if many run at once
PERMISSION_MODE = "dontAsk"     # refuse whatever is not pre-approved: print mode cannot ask
# Skills and sub-agents in every run, as in the terminal (Pierre, 2026-11-27). The sub-agent tool is
# "Task" in system/init and "Agent" in tool_use and in agent files' `tools:`: both are named.
AGENT_TOOLS = ["Skill", "Task", "Agent"]
# Read runs (council, chair, reviewer) get Bash only inside the sandbox (SANDBOX, below): a shell can
# write. Unsandboxed, they have no shell, and --tools limits the
# built-in tools Claude can even see, sub-agents and skills included (probed live 2026-11-27: a
# `coder` sub-agent and the Bash-granting `checkpoint` skill created nothing), so the person's own
# allow rules cannot widen them.
# Edit runs see every built-in tool, as in the terminal; what is neither allowed here nor by the
# person's settings is refused. Agent-started edit runs still need the person's approval (server.start_run).
READ_TOOLS = ["Read", "Grep", "Glob", "LS"]          # LS is gone in 2.1.332; unknown names are ignored
# The web too (the librarian's tools): the person's own allow rules may not apply in the task's folder
# (~/.claude/settings.local.json is the home folder's), and a shell can reach the network anyway.
EDIT_TOOLS = ["Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "WebSearch", "WebFetch"]
# ponytail: prefix rules, not a sandbox (a determined `sh -c` gets past them); OS sandbox if that bites
DENIED_BASH = ["Bash(git push:*)", "Bash(git reset --hard:*)", "Bash(rm -rf:*)", "Bash(sudo:*)"]

# Read runs get a shell inside Claude Code's OS sandbox (Pierre, 2026-11-27: "need bash tool" for graphify
# and the like): Seatbelt on macOS, bubblewrap (+ socat) on Linux, none on Windows (no shell there).
# Writes are denied in the task's folder and home; Claude Code's own temp folders stay writable; escaping
# the sandbox is off. Probed live on 2026-11-27: touch, a redirect and Python's open() all failed with
# "Operation not permitted" in the folder, in ~ and in /tmp, while cat and ls worked.
SANDBOX = sys.platform == "darwin" or (sys.platform.startswith("linux")
                                       and bool(shutil.which("bwrap") and shutil.which("socat")))


def read_sandbox(cwd):
    """--settings for a read run's shell: sandboxed, read-only for the folder and home, no way out."""
    return json.dumps({"sandbox": {"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
                                   "allowUnsandboxedCommands": False, "filesystem": {"denyWrite": [cwd, "~"]}}})


EMBER_TOOLS = ["mcp__ember__list_agents", "mcp__ember__start_run", "mcp__ember__run_result",
               "mcp__ember__run_check", "mcp__ember__graph_query"]
BRIEF = 200


def brief(value):
    """A short one-line human summary of a tool's input or result."""
    if isinstance(value, dict):
        for k in ("file_path", "path", "command", "pattern", "url", "query", "description"):
            if isinstance(value.get(k), str) and value[k]:
                value = value[k]
                break
        else:
            value = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, list):           # tool_result content as blocks
        value = " ".join(b.get("text", "") for b in value if isinstance(b, dict))
    text = " ".join(str(value or "").split())
    return text if len(text) <= BRIEF else text[:BRIEF - 1] + "…"


def capped(value, n=16000):
    """A tool's input with every string cut to n characters (the event ring keeps it)."""
    if isinstance(value, str):
        return value[:n]
    if isinstance(value, list):
        return [capped(x, n) for x in value[:50]]
    if isinstance(value, dict):
        return {k: capped(x, n) for k, x in value.items()}
    return value


def block_text(content):
    """The text of a tool_result's content: a string or a list of text blocks."""
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def user_message(text):
    """One stream-json input line: a user message."""
    return (json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n").encode("utf-8")


class Runs:
    def __init__(self, binary, env=None):
        self.binary = binary                    # a path, or a list (tests' fake: [python, fake.py])
        self.env = env
        self.runs = {}                          # run id -> state (and its process under "_proc")
        self.lock = threading.Lock()            # status changes: each run ends exactly once
        self.events = collections.deque(maxlen=EVENTS_KEPT)
        self.seq = 0
        self.cond = threading.Condition()

    # ---------------------------------------------------------------- runs
    def argv(self, model=None, mode="read", session=None, resume=None, system=None, mcp_config=None, cwd=None):
        if mode not in ("read", "edit"):
            raise ValueError("mode is read or edit")
        shell = mode == "read" and bool(cwd) and SANDBOX          # a read run's shell: sandboxed, read-only
        tools = READ_TOOLS + AGENT_TOOLS + (EDIT_TOOLS if mode == "edit" else ["Bash"] if shell else [])
        cmd = list(self.binary) if isinstance(self.binary, list) else [self.binary]
        cmd += ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--input-format", "stream-json", "--replay-user-messages",                # send now
                *(["--tools", ",".join(tools)] if mode == "read" else []),        # edit: every built-in, as in the terminal
                "--allowedTools", *tools, *(EMBER_TOOLS if mcp_config else []),   # variadic: a flag must follow it
                *(["--disallowedTools", *DENIED_BASH] if "Bash" in tools else []),
                "--permission-mode", PERMISSION_MODE, "--permission-prompts", "none",
                "--strict-mcp-config"]          # only Ember's server: none of the person's connectors
        if shell:
            cmd += ["--settings", read_sandbox(cwd)]
        if mcp_config:                          # variadic too: the session flag follows it
            cmd += ["--mcp-config", mcp_config]
        cmd +=["--resume", resume] if resume else ["--session-id", session]
        if model:
            cmd += ["--model", model]
        if system:
            cmd += ["--append-system-prompt", system]
        return cmd

    def start(self, cwd, prompt, model=None, mode="read", resume=None, system=None, mcp_config=None):
        """Start one run in cwd. Returns {"id", "session"}: the session is the
        one resumed, or a new uuid given to Claude Code with --session-id."""
        session = resume or str(uuid.uuid4())
        cmd = self.argv(model, mode, session, resume, system, mcp_config, cwd)
        rid = secrets.token_hex(4)
        # a run ends with its reply: a sub-agent or command left in the background would be cut off
        # unanswered (seen live 2026-11-27). This setting removes run_in_background from the tools.
        env = dict(os.environ if self.env is None else self.env, CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1")
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        st = self.runs[rid] = {"status": "running", "session": session, "result": None, "usage": None,
                               "duration_ms": None, "error": None, "cwd": cwd, "model": model,
                               "mode": mode, "_proc": proc, "_t0": time.time(),
                               "_stderr": collections.deque(maxlen=50),
                               # send now: messages written and taken in, results so far, stdin state
                               "_io": threading.Lock(), "_fed": threading.Event(), "_sent": 1, "_taken": 0,
                               "_results": [], "_closed": False, "_seen": time.time()}
        self._event("claude/started", {"run": rid, "session": session, "model": model,
                                       "mode": mode, "cwd": cwd})
        threading.Thread(target=self._feed, args=(st, prompt), daemon=True).start()
        err = threading.Thread(target=self._drain, args=(proc, st["_stderr"]), daemon=True)
        err.start()
        threading.Thread(target=self._read, args=(rid, proc, err), daemon=True).start()
        return {"id": rid, "session": session}

    def steer(self, run_id, text):
        """Send another message to a running run (Claude Code's "send now"). ValueError when the run
        has already answered: the caller sends it as a new turn instead."""
        st = self.runs.get(run_id)
        if not st:
            raise ValueError("no such run")
        st["_fed"].wait(10)                     # after the prompt, never before it
        with st["_io"]:
            if st["status"] != "running" or st["_closed"]:
                raise ValueError("Claude Code has already answered")
            try:
                st["_proc"].stdin.write(user_message(text))
                st["_proc"].stdin.flush()
            except OSError as e:
                raise ValueError("Claude Code has already answered") from e
            st["_sent"] += 1

    def stop(self, run_id):
        """Terminate a running run. False if it is unknown or already over."""
        st = self.runs.get(run_id)
        if not st or not self._end(st, "stopped"):
            return False
        proc = st["_proc"]
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        self._event("claude/stopped", {"run": run_id})
        return True

    def state(self, run_id):
        st = self.runs[run_id]
        out = {k: v for k, v in st.items() if not k.startswith("_")}
        if out["duration_ms"] is None:
            out["duration_ms"] = int((time.time() - st["_t0"]) * 1000)
        return out

    def close(self):
        for rid in list(self.runs):
            self.stop(rid)

    def _end(self, st, status, **fields):
        """Set a run's final status once; False when it had already ended."""
        with self.lock:
            if st["status"] != "running":
                return False
            st["status"] = status
            st.update(fields)
            return True

    # ---------------------------------------------------------------- the child
    @staticmethod
    def _feed(st, prompt):
        try:
            with st["_io"]:
                st["_proc"].stdin.write(user_message(prompt))
                st["_proc"].stdin.flush()
        except OSError:                         # it exited before reading: the reader reports that
            pass
        finally:
            st["_fed"].set()

    def _give_up(self, st, n):
        """No reply to a message sent now since the result before it: close stdin, so the
        exit ends the run with the answers given (_read's fallback)."""
        with st["_io"]:
            if st["status"] == "running" and not st["_closed"] and len(st["_results"]) == n and \
                    time.time() - st["_seen"] >= PENDING_WAIT - 1:
                self._close(st)

    @staticmethod
    def _close(st):
        """No more messages: Claude Code ends once it has answered (callers hold st["_io"])."""
        st["_closed"] = True
        try:
            st["_proc"].stdin.close()
        except OSError:
            pass

    @staticmethod
    def _drain(proc, tail):
        for line in proc.stderr:
            tail.append(line.decode("utf-8", "replace").rstrip())

    def _read(self, rid, proc, err):
        st = self.runs[rid]
        for line in proc.stdout:
            try:
                self._line(rid, st, json.loads(line))
            except Exception:                   # malformed or unexpected: never kill the reader
                continue
        code = proc.wait()
        err.join(2)
        tail = "\n".join(list(st["_stderr"])[-10:])
        if st["_results"] and self._end(st, "done", result="\n\n".join(st["_results"]),
                                        duration_ms=int((time.time() - st["_t0"]) * 1000)):
            # answered, but a message counted as sent never came back as taken in: the exit ends it
            self._event("claude/done", {"run": rid, "result": st["result"], "usage": st["usage"], "is_error": False})
        elif self._end(st, "failed", error=f"Claude Code exited ({code}) without a result",
                     duration_ms=int((time.time() - st["_t0"]) * 1000)):
            self._event("claude/exited", {"run": rid, "code": code, "stderr_tail": tail})

    def _line(self, rid, st, msg):
        st["_seen"] = time.time()               # Claude Code still says something (see _give_up)
        kind = msg.get("type")
        sub = msg.get("parent_tool_use_id")     # a sub-agent's line: its tools show, its text is not the reply
        if kind == "system" and msg.get("subtype") == "init":
            st["session"] = msg.get("session_id") or st["session"]
            st["model"] = msg.get("model") or st["model"]
        elif kind == "stream_event" and not sub:
            ev = msg.get("event") or {}
            d = ev.get("delta") or {}
            if ev.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                self._event("claude/delta", {"run": rid, "text": d.get("text", "")})
        elif kind == "assistant":
            m = msg.get("message") or {}
            mid = m.get("id")
            seen = st.setdefault("_msgs", set())  # message ids already reported: one API message, several lines
            if mid and not sub and mid not in seen:
                seen.add(mid)
                u = m.get("usage") or {}
                self._event("claude/usage", {"run": rid, "context": sum(u.get(k) or 0 for k in (
                    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
                    "output": u.get("output_tokens") or 0})
            for b in m.get("content") or []:
                if b.get("type") == "thinking":
                    if not sub:                 # the lead's thinking is counted (its length), never shown
                        th = b.get("thinking")
                        self._event("claude/thinking", {"run": rid, "chars": len(th) if isinstance(th, str) else 0})
                elif b.get("type") == "text" and b.get("text") and not sub:
                    self._event("claude/text", {"run": rid, "text": b["text"]})
                elif b.get("type") == "tool_use":
                    self._event("claude/tool", {"run": rid, "id": b.get("id"), "name": b.get("name"), "sub": bool(sub),
                                                "parent": sub,     # a sub-agent's tool: the tool_use id that launched it
                                                "brief": brief(b.get("input")), "input": capped(b.get("input"))})
        elif kind == "user" and msg.get("isReplay") and not sub:
            with st["_io"]:                     # a message of ours, taken in
                st["_taken"] += 1
        elif kind == "user":
            content = (msg.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if b.get("type") == "tool_result":
                    self._event("claude/tool_result", {"run": rid, "id": b.get("tool_use_id"),
                                                       "ok": not b.get("is_error"),
                                                       "brief": brief(b.get("content")),
                                                       "text": block_text(b.get("content"))[:16000]})
        elif kind == "rate_limit_event":
            info = msg.get("rate_limit_info") or {}
            self._event("claude/limit", {"run": rid, "status": info.get("status"), "type": info.get("rateLimitType"),
                                         "resets_at": info.get("resetsAt")})
        elif kind == "result":
            failed = bool(msg.get("is_error"))
            with st["_io"]:
                if msg.get("result"):
                    st["_results"].append(msg["result"])
                st["usage"] = msg.get("usage")
                if not failed and st["_taken"] < st["_sent"]:
                    # a message sent now is still to come: its turn follows. Never forever: when Claude
                    # Code says nothing more for PENDING_WAIT s, the run ends with the answers it gave
                    n = len(st["_results"])
                    threading.Timer(PENDING_WAIT, self._give_up, args=(st, n)).start()
                    return
                self._close(st)
            fields = {"result": "\n\n".join(st["_results"]) or msg.get("result"), "usage": msg.get("usage"),
                      "duration_ms": msg.get("duration_ms")}
            if self._end(st, "failed" if failed else "done",
                         error=(msg.get("result") or msg.get("subtype") or "error") if failed else None,
                         **fields):
                self._event("claude/done", {"run": rid, **fields, "is_error": failed})

    # ---------------------------------------------------------------- events
    def _event(self, method, params):
        with self.cond:
            self.seq += 1
            self.events.append({"seq": self.seq, "method": method, "params": params, "t": time.time()})
            self.cond.notify_all()

    def events_since(self, since, run=None, wait=0):
        """Events after `since` (for one run, or all), waiting up to `wait` s
        for one. `reset` is true when `since` fell out of the ring: reload."""
        with self.cond:
            if wait and self.seq <= since:
                self.cond.wait(wait)
            first = self.events[0]["seq"] if self.events else self.seq + 1
            out = [e for e in self.events if e["seq"] > since
                   and (run is None or e["params"].get("run") == run)]
            return {"seq": self.seq, "reset": since + 1 < first and since < self.seq, "events": out}
