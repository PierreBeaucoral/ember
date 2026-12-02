"""A stand-in for `claude -p --output-format stream-json --verbose` (Claude Code 2.1.332 shapes).

Reads the prompt from stdin (all of it, or with --input-format stream-json one user message per
line, each next one a new turn after the result, until stdin closes; --replay-user-messages echoes
each as it is taken in), appends {"argv", "flags", "stdin", "cwd"} as one JSON
line to ~/claude-headless-ran.json, then prints stream-json lines: hook noise,
system/init, a streamed text delta, the assistant text and a result with usage.
Each assistant line is one API message: message.id (one message over several lines
keeps its id) and message.usage (USAGE); a rate_limit_event line (allowed) comes
before the result. The prompt steers it:
    "limit-hit"  that line says rejected: the 5-hour window is full for an hour yet
    "steer-me"  a Bash tool_use, then waits up to 10 s for the next message and takes it into this turn
                ("deaf" too: takes it but never echoes nor answers it)
    "read"      a Read tool_use + ok tool_result, then a refused Bash (is_error, block list)
    "subagent"  an Agent tool_use whose sub-agent streams text and a Read (parent_tool_use_id set)
    "todos"     a system/thinking_tokens line, a thinking block, a TodoWrite tool_use (TODOS) + ok
                tool_result, then an Agent tool_use and one tool line of its sub-agent (parent_tool_use_id)
    "slow"      sleeps 30 s between lines (for Stop)
    "VERDICT"   the text ends with "VERDICT: changes\\nPlease rename x to count."
    "malformed" garbage, a JSON list and an unknown type among the lines
    "crash"     writes to stderr and exits 3 without a result line
FAKE_DEMO=<json file> (tools/readme_shots.py): a prompt containing a reply's "match" gets that reply instead:
its "tools" ({name, input, result}) then its "text" streamed (an "agent" key: claude or codex only) a few words at a time; no trigger above applies.
"""
import json
import os
import queue
import sys
import threading
import time
import uuid

VARIADIC = {"--allowedTools", "--disallowedTools", "--mcp-config", "--tools"}
BOOLEAN = {"-p", "--print", "--verbose", "--include-partial-messages", "--strict-mcp-config", "--replay-user-messages"}
USAGE = {"input_tokens": 3, "cache_creation_input_tokens": 1200, "cache_read_input_tokens": 45000,
         "output_tokens": 210, "service_tier": "standard"}     # message.usage, as Claude Code 2.1.332 reports it
RESETS_AT = 1791478200                                          # a rate_limit_event's resetsAt (epoch seconds)
THINKING = "First, I should list the steps. " * 16              # the lead's thinking block (512 characters: ≈ 128 tokens)
TODOS = [{"content": "Read the code", "status": "completed", "activeForm": "Reading the code"},     # TodoWrite's input
         {"content": "Edit server.py", "status": "in_progress", "activeForm": "Editing server.py"},
         {"content": "Run the tests", "status": "pending", "activeForm": "Running the tests"}]


def parse(args):
    """Flags as the real CLI reads them: variadic ones take values up to the next flag."""
    flags, i = {}, 0
    while i < len(args):
        a = args[i]
        if a in BOOLEAN:
            flags[a] = True
            i += 1
        elif a in VARIADIC:
            j = i + 1
            while j < len(args) and not args[j].startswith("-"):
                j += 1
            flags[a] = args[i + 1:j]
            i = j
        elif a.startswith("-"):
            flags[a] = args[i + 1]
            i += 2
        else:
            sys.exit(f"fake claude: unexpected positional {a!r}")
    return flags


def demo_reply(prompt):
    """FAKE_DEMO's scripted reply for this prompt, or None."""
    if not os.environ.get("FAKE_DEMO"):
        return None
    with open(os.environ["FAKE_DEMO"]) as f:
        return next((r for r in json.load(f)["replies"] if r["match"] in prompt and r.get("agent", "claude") == "claude"), None)


def demo_turn(sid, demo, out, api, partial):
    """A scripted turn for README screenshots: tool calls, then the text in small streamed pieces."""
    for i, t in enumerate(demo.get("tools", [])):
        api(f"msg_d{i}", [{"type": "tool_use", "id": f"toolu_d{i}", "name": t["name"], "input": t["input"]}])
        time.sleep(demo.get("pause", 0.6))
        out({"type": "user", "session_id": sid, "message": {"content": [
            {"tool_use_id": f"toolu_d{i}", "type": "tool_result", "content": t.get("result", "")}]}})
    words = demo["text"].split(" ")
    for i in range(0, len(words), 3):
        if partial:
            out({"type": "stream_event", "session_id": sid, "event": {"type": "content_block_delta", "index": 0,
                 "delta": {"type": "text_delta", "text": " ".join(words[i:i + 3]) + " "}}})
        time.sleep(demo.get("delay", 0.05))
    api("msg_z", [{"type": "text", "text": demo["text"]}])
    out({"type": "rate_limit_event", "session_id": sid, "rate_limit_info": {
        "status": "allowed", "resetsAt": RESETS_AT, "rateLimitType": "five_hour", "isUsingOverage": False}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": demo["text"], "duration_ms": 41230,
         "num_turns": 1, "session_id": sid, "permission_denials": [], "total_cost_usd": 0.18,
         "usage": {"input_tokens": 3, "output_tokens": 640, "cache_read_input_tokens": 45000}})


def user_text(line):
    content = json.loads(line)["message"]["content"]
    return content if isinstance(content, str) else "".join(b.get("text", "") for b in content)


def main():
    flags = parse(sys.argv[1:])
    stream = flags.get("--input-format") == "stream-json"
    inbox = queue.Queue()                       # stream-json: each user message as it comes; None at EOF
    if stream:
        def pump():
            for line in sys.stdin:
                if line.strip():
                    inbox.put(user_text(line))
            inbox.put(None)
        threading.Thread(target=pump, daemon=True).start()
        prompt = inbox.get()
    else:
        prompt = sys.stdin.read()
    while prompt is not None:
        turn(flags, prompt, inbox)
        prompt = inbox.get() if stream else None


def turn(flags, prompt, inbox):
    with open(os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), "claude-headless-ran.json"), "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "flags": flags, "stdin": prompt, "cwd": os.getcwd(),
                            "no_background": os.environ.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS")}) + "\n")
    sid = flags.get("--resume") or flags.get("--session-id") or str(uuid.uuid4())
    model = {"haiku": "claude-haiku-5-5"}.get(flags.get("--model"), flags.get("--model") or "claude-fake-1")
    slow = "slow" in prompt
    if os.environ.get("CLAUDE_CONFIG_DIR"):     # a transcript where Claude Code keeps it (tests' own folder only)
        import re
        d = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", re.sub(r"[^A-Za-z0-9]", "-", os.getcwd()))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + ".jsonl"), "a") as f:
            f.write(json.dumps({"type": "user", "sessionId": sid, "cwd": os.getcwd(),
                                "message": {"role": "user", "content": prompt}}) + "\n")

    def out(msg):
        sys.stdout.write((msg if isinstance(msg, str) else json.dumps(msg)) + "\n")
        sys.stdout.flush()
        if slow:
            time.sleep(30)

    def api(mid, content, **kw):      # an assistant line: one API message, its id and its usage
        out({"type": "assistant", "session_id": sid, "message": {"id": mid, "usage": USAGE, "content": content}, **kw})

    out({"type": "system", "subtype": "hook_started", "hook_event": "SessionStart", "hook_id": "h1",
         "hook_name": "SessionStart:startup", "session_id": sid, "uuid": "u0"})
    out({"type": "system", "subtype": "init", "session_id": sid, "model": model, "cwd": os.getcwd(),
         "tools": (flags.get("--tools") or ["Read"])[0].split(","),
         "permissionMode": flags.get("--permission-mode", "default"), "uuid": "u1"})
    if "--replay-user-messages" in flags:
        out({"type": "user", "isReplay": True, "session_id": sid, "message": {"role": "user", "content": prompt}})
    demo = demo_reply(prompt)
    if demo:
        return demo_turn(sid, demo, out, api, "--include-partial-messages" in flags)
    if "crash" in prompt:
        sys.stderr.write("fake claude: something broke\n")
        sys.exit(3)
    if "malformed" in prompt:
        out("not json {")
        out("[1, 2]")
        out({"type": "mystery", "x": 1})
        out({"type": "assistant", "message": {"content": "not a list"}})
    if "read" in prompt:
        api("msg_1", [
            {"type": "thinking", "thinking": "", "signature": "x"},
            {"type": "tool_use", "id": "toolu_1", "name": "Read",
             "input": {"file_path": os.path.join(os.getcwd(), "note.txt")}}], parent_tool_use_id=None)
        out({"type": "user", "session_id": sid, "message": {"content": [
            {"tool_use_id": "toolu_1", "type": "tool_result", "content": "1\thello file contents\n"}]}})
        api("msg_2", [
            {"type": "tool_use", "id": "toolu_2", "name": "Bash",
             "input": {"command": "touch made.txt", "description": "Create made.txt"}}])
        out({"type": "system", "subtype": "permission_denied", "tool_name": "Bash", "tool_use_id": "toolu_2"})
        out({"type": "user", "session_id": sid, "message": {"content": [
            {"tool_use_id": "toolu_2", "type": "tool_result", "is_error": True,
             "content": [{"type": "text", "text": "Permission to use Bash has been denied."}]}]}})
    if "subagent" in prompt:                # an Agent tool_use; the sub-agent's lines carry parent_tool_use_id
        api("msg_a", [
            {"type": "tool_use", "id": "toolu_a", "name": "Agent",
             "input": {"subagent_type": "writer-critic", "description": "Critique the draft", "prompt": "x"}}],
            parent_tool_use_id=None)
        out({"type": "stream_event", "session_id": sid, "parent_tool_use_id": "toolu_a", "event": {
            "type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "SUBTEXT "}}})
        api("msg_s", [
            {"type": "text", "text": "SUBTEXT the critic's own words"},
            {"type": "tool_use", "id": "toolu_s", "name": "Read", "input": {"file_path": "draft.qmd"}}],
            parent_tool_use_id="toolu_a")
        out({"type": "user", "session_id": sid, "parent_tool_use_id": None, "message": {"content": [
            {"tool_use_id": "toolu_a", "type": "tool_result", "content": "score 91"}]}})
    if "todos" in prompt:                  # thinking (counted by Ember), a to-do list, a sub-agent's tool (parent_tool_use_id)
        out({"type": "system", "subtype": "thinking_tokens", "session_id": sid, "thinking_tokens": 9})
        api("msg_t", [{"type": "thinking", "thinking": THINKING, "signature": "x"},
                      {"type": "tool_use", "id": "toolu_t", "name": "TodoWrite", "input": {"todos": TODOS}}])
        out({"type": "user", "session_id": sid, "message": {"content": [
            {"tool_use_id": "toolu_t", "type": "tool_result", "content": "Todos have been modified successfully."}]}})
        api("msg_b", [{"type": "tool_use", "id": "toolu_b", "name": "Agent",
                       "input": {"subagent_type": "explorer", "description": "Map the folder", "prompt": "x"}}])
        api("msg_s2", [{"type": "tool_use", "id": "toolu_s2", "name": "Grep", "input": {"pattern": "def run_"}}],
            parent_tool_use_id="toolu_b")
    if "steer-me" in prompt:                # mid-turn: a tool runs, a message sent now joins this turn
        api("msg_w", [{"type": "tool_use", "id": "toolu_w", "name": "Bash", "input": {"command": "sleep 1"}}])
        try:
            more = inbox.get(timeout=10)
        except queue.Empty:
            more = ""
        if more is None:                        # stdin closed: no more turns either
            inbox.put(None)
        if more and "deaf" in prompt:         # takes it, never says so, never answers it
            more = ""
        if more:
            out({"type": "user", "isReplay": True, "session_id": sid, "message": {"role": "user", "content": more}})
            prompt += " + " + more
        out({"type": "user", "session_id": sid, "message": {"content": [
            {"tool_use_id": "toolu_w", "type": "tool_result", "content": ""}]}})
    text = "echo: " + prompt.strip()
    if "VERDICT" in prompt:
        text += "\nVERDICT: changes\nPlease rename x to count."
    if "--include-partial-messages" in flags:
        out({"type": "stream_event", "session_id": sid, "event": {
            "type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text[:6]}}})
    api("msg_z", [{"type": "text", "text": text}])
    # "limit-hit": the 5-hour window is full for an hour yet, else allowed
    fail = prompt.rstrip().endswith("wait-limit")
    hit = "limit-hit" in prompt or fail
    out({"type": "rate_limit_event", "session_id": sid, "rate_limit_info": {
        "status": "rejected" if hit else "allowed", "resetsAt": int(time.time()) + 3600 if hit else RESETS_AT,
        "rateLimitType": "five_hour", "isUsingOverage": False}})
    result = "You've hit your 5-hour limit · resets 6:40pm (Europe/Paris)" if fail else text
    out({"type": "result", "subtype": "success", "is_error": fail, "result": result, "duration_ms": 1234,
         "num_turns": 1, "session_id": sid, "permission_denials": [], "total_cost_usd": 0.01,
         "usage": {"input_tokens": 2, "output_tokens": 5, "cache_read_input_tokens": 0}})


if __name__ == "__main__":
    main()
