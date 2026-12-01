"""Browser tests: the live thread is patched in place (morph, index.html), so an update while an agent
streams keeps what the person is doing: the words they selected in an earlier answer, a Details they
opened, the Stop button of the running card, and where they scrolled.

Run:  EMBER_BROWSERS=chromium,webkit python3 -m pytest -q -s tests/test_browser_live_morph.py
Same harness as tests/test_browser.py (throwaway home; the fake Codex). The live follow is stopped
(TK.gen++) and the streamed updates are played by hand into THR.th, as tkFollowThread hands them to
renderThread().
"""
import json

from test_browser import ember, page, thread_task  # noqa: F401 (fixtures)

CARD = '#tkconv .run[data-run="%s"]'
STEP = {"kind": "bash", "text": "ran ls", "status": "completed"}

SAME_DOM = """() => {                      // the conversation is what innerHTML would have made of the same html
  const box = $("#tkconv"), ref = document.createElement("div"); ref.innerHTML = box._h;
  const a = [...box.childNodes], b = [...ref.childNodes];
  return a.length === b.length && a.every((c, i) => c.isEqualNode(b[i])) || [a.map(x => x.outerHTML), b.map(x => x.outerHTML)];
}"""


def bare_task(page, ember):
    """A task whose first run answered, its live follow stopped: THR.th is the test's to change."""
    thread_task(page, ember["home"] / "Alpha", stay_in_panes=True)
    page.evaluate("TK.gen++")                               # the live follow would put the server's thread back
    page.set_viewport_size({"width": 1000, "height": 600})
    return page.evaluate("() => { const th = THR.th; return {run: th.runs[0].id, entry: th.entries.find(e => e.kind === 'run')}; }")


def live_task(page, ember, live="", steps=()):
    """The same, with a second run of the same agent on: `live` words and `steps` tool calls so far."""
    base = bare_task(page, ember)
    return page.evaluate("""([base, live, steps]) => {
        const th = THR.th, now = Date.now() / 1000, rid = base.run + "-live";
        th.entries.push({kind: "message", text: "and now, in detail?", to: [{agent: "codex", model: ""}], ts: now});
        th.entries.push({...base.entry, run: rid, ts: now, sent: "second prompt", prompt: "second prompt"});
        th.runs.push({...th.runs[0], id: rid, status: "running", started: now - 20, ended: null, result: null, live, steps});
        renderThread();
        return rid;
    }""", [base, live, list(steps)])


def stream(page, rid, words="", step=None, asks=None):
    """The next poll's thread: the live text grew, one more tool step; `asks`: the approval requests the
    server lists."""
    page.evaluate("""([rid, words, step, asks]) => {
        const r = THR.th.runs.find(x => x.id === rid);
        r.live += words;
        if(step) r.steps.push(step);
        if(asks) THR.th.asks = asks;
        renderThread();
    }""", [rid, words, step, asks])


def test_a_streamed_update_keeps_the_selection_the_open_details_the_stop_button_and_the_scroll(page, ember):
    rid = live_task(page, ember, live="The first paragraph of the answer.\n\nAnd a second one, ",
                    steps=[{"kind": "read", "text": "read: notes.md", "status": "completed"}])
    page.evaluate("THR.th.entries.find(e => e.kind === 'reply').text = 'First answer.\\n\\n' + 'A line of the earlier answer.\\n\\n'.repeat(30);"
                  "renderThread()")
    before = page.evaluate("""rid => {
        const tn = document.querySelector("#tkconv .run .rbody p").firstChild, r = document.createRange();
        r.setStart(tn, 0); r.setEnd(tn, 12);                               // words selected in the earlier answer
        const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
        const d = document.querySelector("#tkconv .run details.cvused"); d.open = true;   // its Details opened
        const sc = $("#tkscroll"); sc.scrollTop = 120;                       // reading it: the running card is below the view
        document.querySelector('#tkconv [data-runstop="' + rid + '"]')._probe = 1;
        return {sel: sel.toString(), open: d.open, top: sc.scrollTop, scrolled: sc.scrollHeight > sc.clientHeight + 120};
    }""", rid)
    assert before["sel"] and before["open"] and before["scrolled"], before

    stream(page, rid, "still going, ", step=dict(STEP, text="ran pytest -q"))
    after = page.evaluate("""rid => ({sel: getSelection().toString(), open: document.querySelector("#tkconv .run details.cvused").open,
        stop: document.querySelector('#tkconv [data-runstop="' + rid + '"]')._probe, top: $("#tkscroll").scrollTop})""", rid)
    assert after["sel"] == before["sel"], (before, after)                 # a. the selection: the same words
    assert after["open"] is True, after                                   # b. the Details stays open
    assert after["stop"] == 1, after                                      # c. the Stop button is the same node
    assert abs(after["top"] - before["top"]) <= 2, (before, after)        # d. scrolled up: the scroll did not move

    page.evaluate("$('#tkscroll').scrollTop = $('#tkscroll').scrollHeight")   # following the run: at the bottom
    stream(page, rid, "and more. ")
    at_end = page.evaluate("$('#tkscroll').scrollHeight - $('#tkscroll').scrollTop - $('#tkscroll').clientHeight")
    assert at_end <= 2, at_end                                            # d. still at the bottom after the update
    assert page.evaluate("""rid => getSelection().toString() === %s && document.querySelector('#tkconv [data-runstop="' + rid + '"]')._probe === 1
        && document.querySelector("#tkconv .run details.cvused").open""" % json.dumps(before["sel"]), rid) is True


def test_the_stop_button_is_the_same_node_from_the_first_tool_row_to_an_approval(page, ember):
    """A card starts bare (no words, no tool row). Its first tool row, its first words and an approval
    request each arrive above the Stop button: the button, the Compare box and the ⋯ menu stay the same nodes."""
    rid = live_task(page, ember)
    page.evaluate("s => { for(const b of document.querySelectorAll(s + ' button, ' + s + ' input')) b._probe = 1; }", CARD % rid)
    updates = [
        ("the first tool row", dict(step=STEP)),
        ("the first words", dict(words="The answer")),
        ("a tool row with its output", dict(words=" begins", step=dict(STEP, text="ran cat a.py", detail="a\nb"))),
        ("Codex asks to run a command", dict(asks=[{"id": "q1", "run": rid, "agent": "codex", "kind": "command",
                                                    "params": {"command": "rm -rf build"}}])),
        ("answered: the request goes", dict(asks=[])),
        ("the run ends", dict(end=True)),
    ]
    for name, change in updates:
        if change.get("end"):
            page.evaluate("rid => { const r = THR.th.runs.find(x => x.id === rid); r.status = 'done'; renderThread(); }", rid)
            assert page.locator(CARD % rid + " [data-runstop]").count() == 0     # no Stop once it has ended
            assert page.locator(CARD % rid + " [data-runfwd]").count() == 1      # Send on… instead
        else:
            stream(page, rid, **change)
            assert page.evaluate("s => document.querySelector(s + ' [data-runstop]')._probe", CARD % rid) == 1, name
        kept = page.evaluate("s => [...document.querySelectorAll(s + ' .ract button, ' + s + ' .ract input, ' + s + ' .cvmore')].every(b => b._probe === 1)", CARD % rid)
        assert kept, name
        assert page.evaluate(SAME_DOM) is True, name
    assert "rm -rf build" not in page.locator(CARD % rid).inner_text()      # the request is gone again
    assert page.locator(CARD % rid + " .tkask").count() == 0


def test_morph_makes_the_dom_the_new_html_describes(page, ember):
    """morph on its own: after any update the element is what innerHTML would have made; a node that is
    still there is the same node, and a Details the person opened, a box they ticked, stay as they left them."""
    same = """([a, b]) => {
        const el = document.createElement("div"); el.innerHTML = a; document.body.appendChild(el); morph(el, b);
        const ref = document.createElement("div"); ref.innerHTML = b;
        return el.isEqualNode(ref) || [el.innerHTML, ref.innerHTML];
    }"""
    pairs = [
        ("", "<p>a</p>"), ("<p>a</p>", ""), ("<p>a</p>", "<span>a</span>"),
        ('<article class="run">a</article>', '<article class="run on" id="r1" data-run="r1">a</article>'),
        ('<a href="x" title="t">a</a>', "<a>a</a>"), ("a<!-- c -->b", "a<!-- d -->b"), ("a<!-- c -->b", "ab"),
        ("<ul><li>1</li><li>2</li><li>3</li></ul>", "<ul><li>1</li><li>3</li></ul>"),
        ("<ul><li>1</li><li>2</li><li>3</li></ul>", "<ul><li>0</li><li>1</li><li>2</li><li>3</li></ul>"),
        ("<p>1</p><p>2</p><p>3</p>", "<p>0</p><p>1</p><p>2</p><p>3</p>"),
        # a card's children: the whitespace between its parts is one text node until a part arrives
        ("<div>\n  <a>x</a>\n    \n  <b>y</b>\n</div>", "<div>\n  <a>x</a>\n  <i>m</i>\n  <b>y</b>\n</div>"),
        ("<div>\n  <a>x</a>\n  <i>m</i>\n  <b>y</b>\n</div>", "<div>\n  <a>x</a>\n    \n  <b>y</b>\n</div>"),
        ("<div>\n  <a>x</a>\n  <i>m</i>\n  <b>y</b>\n</div>", "<div>\n  <a>x</a>\n  <b>y</b>\n  <i>m</i>\n</div>"),
        # a space between inline elements is content
        ("<p>some <em>em</em></p>", "<p>some <em>em</em> <strong>strong</strong> text</p>"),
        ("<p>some <em>em</em> <strong>strong</strong> text</p>", "<p>some <em>em</em><strong>strong</strong> text</p>"),
        ("<pre> </pre>", "<pre>x</pre>"), ("<table><tr><td> </td></tr></table>", "<table><tr><td>\n</td></tr></table>"),
        ("<b>Used 3 tools</b>", "<b>Used 4 tools</b>"),
        ('<label><input type="checkbox"> Compare</label>', '<label><input type="checkbox" checked> Compare</label>'),
        ('<label><input type="checkbox" checked> Compare</label>', '<label><input type="checkbox"> Compare</label>'),
        ("<table><tr><td>a</td></tr><tr><td>b</td></tr></table>", "<table><tr><td>a</td><td>c</td></tr></table>"),
    ]
    for a, b in pairs:
        assert page.evaluate(same, [a, b]) is True, (a, b, page.evaluate(same, [a, b]))
    kept = page.evaluate("""() => {
        const el = document.createElement("div");
        el.innerHTML = '<p id="p">a</p><details><summary>s</summary><pre>x</pre></details><input type="checkbox">';
        document.body.appendChild(el);
        const p = el.firstChild, d = el.querySelector("details"), c = el.querySelector("input");
        d.open = true; c.checked = true;                                    // as a click leaves them (the attribute does not follow)
        morph(el, '<p id="p">b</p><details><summary>s</summary><pre>y</pre></details><input type="checkbox" checked>');
        return {p: el.firstChild === p && p.textContent === "b", open: el.querySelector("details").open,
                same: el.querySelector("details") === d && el.querySelector("input") === c, checked: c.checked};
    }""")
    assert kept == {"p": True, "open": True, "same": True, "checked": True}, kept
    # a run card as index.html writes it, through the states a live run goes through
    rid = live_task(page, ember)
    for change in (dict(step=STEP), dict(words="Here is the answer."),
                   dict(words=" It goes on.", step={"kind": "files", "text": "edit: a.py", "paths": ["a.py"], "status": "completed"})):
        stream(page, rid, **change)
        assert page.evaluate(SAME_DOM) is True, change


def test_rendering_a_long_thread_while_a_run_streams_stays_quick(page, ember):
    """About 300 entries and a running run with 200 tool steps: each streamed update re-renders the whole
    thread, so that has to stay quick."""
    base = bare_task(page, ember)
    rid = page.evaluate("""([base, steps]) => {
        const th = THR.th, now = Date.now() / 1000, text = "The estimate is robust to alternative specifications. ", rid = base.run + "-live";
        th.entries.find(e => e.kind === "reply").text = text.repeat(3);
        for(let i = 0; i < 100; i++){
            const r = "r" + i;
            th.entries.push({kind: "message", text: "question " + i, "to": [{agent: "codex", "model": ""}], "ts": now + i});
            th.entries.push({...base.entry, run: r, ts: now + i, sent: "prompt " + i, prompt: "prompt " + i});
            th.entries.push({kind: "reply", run: r, agent: "codex", model: "", status: "done", text: text.repeat(2) + " Answer " + i + ".", steps: [
                {"kind": "read", "text": "read: notes.md", "status": "completed"},
                {"kind": "bash", "text": "ran pytest -q", "status": "completed", "detail": "ok"},
                {"kind": "edit", "text": "edit: app.py", "status": "completed", "paths": ["app.py"], "fmt": "diff", "detail": "@@ a @@\\n-old\\n+new"}], "elapsed": 2});
        }
        th.entries.push({kind: "message", text: "and now, in detail?", to: [{agent: "codex", "model": ""}], ts: now + 1000});
        th.entries.push({...base.entry, run: rid, ts: now + 1000, sent: "second prompt", prompt: "second prompt"});
        th.runs.push({...th.runs[0], id: rid, status: "running", started: now - 20, ended: null, result: null,
                      live: "Streaming ".repeat(20), steps});
        renderThread();
        return rid;
    }""", [base, [{"kind": "bash" if i % 3 else "read", "text": ("ran pytest -q -k test_" if i % 3 else "read: file") + str(i),
                   "status": "completed", "detail": "line\n" * 4} for i in range(200)]])
    size = page.evaluate("() => [THR.th.entries.length, THR.th.runs.find(r => r.status === 'running').steps.length, document.querySelectorAll('#tkconv *').length]")
    assert size[0] >= 300 and size[1] == 200 and size[2] > 5000, size
    ms = page.evaluate("""rid => {
        const run = THR.th.runs.find(x => x.id === rid), out = [], once = () => { const t0 = performance.now(); renderThread(); return performance.now() - t0; };
        run.live += " a first update, not timed: styles and layout are cold\\n\\n"; once();
        for(let i = 0; i < 5; i++){ run.live += " more text flows in here, line after line.\\n\\n"; out.push(once()); }
        return out;
    }""", rid)
    mean = sum(ms) / len(ms)
    print("\nrenderThread, %d entries, %d elements: mean %.1f ms (%s)" % (size[0], size[2], mean, ", ".join("%.1f" % x for x in ms)))
    assert mean < 500, ms
    assert page.evaluate(SAME_DOM) is True
