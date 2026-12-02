/* Front-end tests — run with:  node tests/test_frontend.js
 *
 * index.html has no build step and no module system, so these lift the
 * functions straight out of the file by source markers and evaluate them
 * against stubs. Three things are worth locking down:
 *
 *   1. the LaTeX guards — "$5 to $10" and "$HOME/src" must never typeset;
 *   2. pipe tables, including the ragged ones Claude actually emits;
 *   3. the file explorer's follow/remember rule across terminal tabs.
 *
 * Node is only needed for the tests. The dashboard itself stays dependency-free.
 */
"use strict";
const fs = require("fs");
const path = require("path");

const ROOT = path.join(__dirname, "..");
const html = fs.readFileSync(path.join(ROOT, "index.html"), "utf8");

function slice(from, to) {
  const a = html.indexOf(from), b = html.indexOf(to);
  if (a < 0 || b < 0 || b < a) throw new Error(`source marker moved: ${from}`);
  return html.slice(a, b);
}

let fails = 0;
function report(name, ok, detail) {
  if (ok) { console.log("ok   " + name); return; }
  fails++;
  console.log("FAIL " + name + (detail ? "\n     " + detail : ""));
}

/* ---------------- the whole inline script parses ---------------- */
// the other tests lift slices; a syntax error anywhere else would ship
// unnoticed (and the page would be blank). Parse only: nothing runs.
{
  const m = html.match(/<script>([\s\S]*?)<\/script>/);
  let err = null;
  try { new Function(m[1]); } catch (e) { err = e; }
  report("index.html inline script parses", m && !err, err && err.message);
}

/* ---------------- markdown + KaTeX ---------------- */

global.katex = require(path.join(ROOT, "vendor", "katex.min.js"));
const { md, esc, isAbsPath, baseName, joinPath, shQuote, cleanTitle } = (0, eval)(
  slice("const esc = s =>", "/* ---------- keyboard ----") +
  "\n({md, esc, isAbsPath, baseName, joinPath, shQuote, mathify, inlineDollarOk, cleanTitle});");

const check = (name, input, pred) => {
  const out = md(input);
  report(name, pred(out), "out: " + out.slice(0, 200));
};
const isMath = o => o.includes('class="katex');
const noMath = o => !o.includes("katex");

// renders
check("display $$", "$$\\hat\\beta = (X'X)^{-1}X'y$$", isMath);
check("display \\[ \\]", "\\[ \\sum_{i=1}^N w_i \\]", isMath);
check("inline \\( \\)", "where \\(\\alpha > 0\\) holds", isMath);
check("inline $ with a command", "assume $\\varepsilon_i \\sim N(0,\\sigma^2)$", isMath);
check("inline $ with a subscript", "the term $x_{it}$ enters", isMath);
check("multiline display", "$$\n\\begin{pmatrix} a & b \\\\ c & d \\end{pmatrix}\n$$", isMath);
check("two display blocks", "$$a=1$$ and $$b=2$$",
      o => (o.match(/katex-display/g) || []).length === 2);
check("< inside math is not an entity", "$a < b$", isMath);

// injection: transcript text must never break out of an attribute
// an href value must hold no raw quote and no restored code/math placeholder
const hrefs = o => [...o.matchAll(/<a href="([^"]*)"/g)].map(m => m[1]);
const attrsOk = o => !/<a [^>]*\son\w+=/.test(o) && hrefs(o).every(h => !/[<>'"]/.test(h));
check("link cannot break out of href", '[x](https://a/"onmouseover="alert`1`)', attrsOk);
check("single-quote link payload stays inert", "[x](https://a/'onmouseover='y)", attrsOk);
check("code/math never restored inside an href", "[x](https://a/`q\"z`) [y](https://b/$\\alpha$)",
      o => attrsOk(o) && hrefs(o).length === 0);
check("plain link still renders", "see [docs](https://example.com/a?b=1&c=2)",
      o => o.includes('<a href="https://example.com/a?b=1&amp;c=2"'));
report("esc() is attribute-safe", esc(`a"b'c<d>&`) === "a&quot;b&#39;c&lt;d&gt;&amp;", esc(`a"b'c<d>&`));

// paths from a Windows server must work like POSIX ones
report("Windows drive path is absolute", isAbsPath("C:\\Users\\x\\proj") && isAbsPath("/Users/x") && !isAbsPath("proj"));
report("baseName handles both separators", baseName("C:\\Users\\x\\proj") === "proj" && baseName("/a/b/") === "b");
report("joinPath keeps the path's own separator",
       joinPath("C:\\Users\\x", "f.png") === "C:\\Users\\x\\f.png" && joinPath("/a/b", "f") === "/a/b/f" && joinPath("/", "f") === "/f");

report("shQuote leaves plain paths alone", shQuote("/a/b-c_d.txt") === "/a/b-c_d.txt");
report("shQuote quotes spaces, $ and quotes for POSIX", shQuote("/a/My $HOME/it's") === "'/a/My $HOME/it'\\''s'", shQuote("/a/My $HOME/it's"));
report("shQuote double-quotes Windows paths", shQuote("C:\\My Docs\\f.txt") === '"C:\\My Docs\\f.txt"', shQuote("C:\\My Docs\\f.txt"));

// fenced code is coloured by language, escaped piece by piece; unnamed languages stay plain
check("syntax: python comment, string, number, keyword", "```py\nif x == 'a#b': y = 2  # note <b>\n```",
  o => o.includes('<span class="sx-k">if</span>') && o.includes('<span class="sx-s">&#39;a#b&#39;</span>') ||
       o.includes('<span class="sx-s">\'a#b\'</span>'));
check("syntax: comment escaped and coloured", "```python\nx = 1  # a <b>\n```",
  o => o.includes('<span class="sx-n">1</span>') && o.includes('sx-c') && !o.includes("<b>"));
check("syntax: no language, no colour", "```\nif x: 1\n```", o => !o.includes("sx-"));
check("syntax: js template string", "```js\nconst s = `a ${b}`\n```", o => o.includes('<span class="sx-k">const</span>') && o.includes("sx-s"));

// must NOT render — transcripts are full of these
check("price range", "costs $5 to $10 per unit", noMath);
check("env vars", "export $PATH and $HOME are set", noMath);
check("var followed by a path", "check $HOME/src and $PATH now", noMath);
check("escaped dollar", "it costs \\$9.99 total", noMath);
check("bare identifier", "the $foo$ variable", noMath);
check("inside inline code", "run `echo $HOME$USER` now", noMath);
check("inside a fenced block", "```sh\nawk '{print $1}' f\necho $$x^2$$\n```", noMath);

// escaping and markdown must survive the math pass
check("no raw script tag", "$$\\text{a}$$ <script>alert(1)</script>",
      o => !o.includes("<script>"));
check("unparseable tex does not throw", "$$\\frobnicate{x}$$",
      o => o.length > 0 && !o.includes("<script>"));
check("code is still escaped", "`a < b`", o => o.includes("&lt;") && o.includes("<code>"));
check("bold/italic/code intact", "**b** and *i* and `c`",
      o => o.includes("<b>b</b>") && o.includes("<i>i</i>") && o.includes("<code>c</code>"));
check("bullets intact", "- one\n- two", o => o.includes("•"));
check("fences intact", "```py\nx=1\n```", o => o.includes("<pre><code>"));
check("links intact", "[x](https://a.b)", o => o.includes('href="https://a.b"'));

/* ---------------- pipe tables ---------------- */

const T3 =
  "| Reading | What moves | Source of the extra adaptation $ |\n" +
  "|---|---|\n" +
  "| Pure within-country composition (strict H1) | $O\\downarrow$, $S$ flat | $i$ converts its own other-aid |\n" +
  "| Reallocation into $i$ / scale (H2-flavored) | $S\\uparrow$, $O$ flat | money drawn from the global pool |\n";

check("table renders as a table", T3, o => o.includes("<table>") && o.includes("<tbody>"));
check("no raw pipes leak into the text", T3, o => !/\|/.test(o.replace(/<[^>]*>/g, "")));
check("short separator still yields 3 columns", T3,
      o => (o.match(/<th\b/g) || []).length === 3 &&
           (o.match(/<\/tr>/g) || []).length === 3);
check("math inside cells is typeset", T3, o => o.includes('class="katex'));
check("no leftover placeholders", T3, o => !o.includes("\x00"));
check("cell text survives", T3, o => o.includes("Pure within-country composition"));
check("separator row is not a body row", T3, o => !o.includes("<td>---"));

check("alignment from the separator",
      "| a | b | c |\n|:--|:-:|--:|\n| 1 | 2 | 3 |\n",
      o => o.includes('text-align:center') && o.includes('text-align:right'));
check("ragged rows are padded, not dropped",
      "| a | b | c |\n|---|---|---|\n| 1 |\n",
      o => (o.match(/<td\b/g) || []).length === 3);
check("escaped pipe stays a pipe",
      "| a | b |\n|---|---|\n| x \\| y | z |\n",
      o => o.includes("x | y"));
check("bold inside a cell", "| a |\n|---|\n| **hi** |\n", o => o.includes("<b>hi</b>"));
check("table inside a fence is left alone",
      "```\n| a |\n|---|\n| 1 |\n```", o => !o.includes("<table>"));
check("prose after a table resumes",
      "| a |\n|---|\n| 1 |\n\nAfter the table.",
      o => o.includes("<table>") && o.includes("After the table."));
check("a lone pipe line is not a table", "a | b\nnot a table", o => !o.includes("<table>"));
check("a horizontal rule is not a separator", "text\n---\nmore", o => !o.includes("<table>"));

/* ---------------- session titles ---------------- */

eq("slash-command wrapper becomes the command",
    cleanTitle("<command-message>graphify</command-message> <command-name>/graphify</command-name> <command-args>--update src</command-args>"),
    "/graphify --update src");
eq("truncated wrapper (no closing tag) still cleans",
    cleanTitle("<command-message>improve</command-message>\n<command-name>/improve</command-name>\n<command-args>look at the hooks and"),
    "/improve look at the hooks and");
eq("message-only wrapper gets a slash",
    cleanTitle("<command-message>review</command-message>"), "/review");
eq("other hyphenated tags are stripped",
    cleanTitle("<system-reminder>x</system-reminder> fix the chart"), "x fix the chart");
eq("a pasted block's wrapper tag goes", cleanTitle('<pasted_content id="60bf"> # Plan'), "# Plan");
eq("ordinary titles are untouched, even with <b>", cleanTitle("fix <b> in the  table"), "fix <b> in the table");
eq("empty title stays empty", cleanTitle(undefined), "");
report("cleaned title is still escaped where it lands",
       esc(cleanTitle('<command-name>/x"><img src=x onerror=1></command-name>')).indexOf("<img") < 0);

function eq(name, got, want) { report(name, got === want, `got ${JSON.stringify(got)}, want ${JSON.stringify(want)}`); }

/* ---------------- theme contrast (WCAG 2.x) ---------------- */
// text tokens must clear 4.5:1 on every surface they are drawn on; control
// outlines (--border-strong) and chart bars 3:1 (1.4.11 non-text contrast)
{
  const THEMES = (0, eval)(slice("const THEMES = {", "const DEFAULT_THEME") + ";THEMES");
  const lum = h => {
    const c = [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16) / 255)
      .map(v => v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const ratio = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
  const bad = [];
  for (const [n, t] of Object.entries(THEMES)) {
    for (const k of ["fg", "dim", "accent", "user", "think", "tool", "ok", "err"])
      for (const s of ["bg", "panel", "panel2"])
        if (ratio(t[k], t[s]) < 4.5) bad.push(`${n} ${k}/${s} ${ratio(t[k], t[s]).toFixed(2)}`);
    for (const s of ["bg", "panel"])
      if (!t.borderStrong || ratio(t.borderStrong, t[s]) < 3) bad.push(`${n} borderStrong/${s}`);
    if (!t.onErr || ratio(t.onErr, t.err) < 4.5) bad.push(`${n} onErr/err`);
    // --on-accent (text on primary buttons) is the theme's bg unless it sets onAccent
    if (ratio(t.onAccent || t.bg, t.accent) < 4.5) bad.push(`${n} onAccent/accent`);
    if (ratio(t.bar, t.bg) < 3) bad.push(`${n} bar/bg ${ratio(t.bar, t.bg).toFixed(2)}`);   // bars sit on --bg
    if (ratio(t.focus || t.accent, t.bg) < 3) bad.push(`${n} focus/bg`);
  }
  // diff lines: addfg/delfg on their fill (--ok/--err at 14% over --bg)
  const mix = (a, b, t) => "#" + [1, 3, 5].map(i => Math.round(parseInt(a.slice(i, i + 2), 16) * (1 - t)
    + parseInt(b.slice(i, i + 2), 16) * t).toString(16).padStart(2, "0")).join("");
  const dbad = [];
  for (const [n, t] of Object.entries(THEMES))
    for (const [fg, base] of [["addfg", "ok"], ["delfg", "err"]]) {
      const fill = mix(t.bg, t[base], 0.14);
      if (ratio(t[fg], fill) < 4.5) dbad.push(`${n} ${fg} on fill ${ratio(t[fg], fill).toFixed(2)}`);
    }
  report("diff lines: added/deleted text >= 4.5:1 on its tinted fill", !dbad.length, dbad.join("; "));
  // 1.5: text on the selected-row tint (--soft: accent 14%, over --bg in the sidebar and
  // --panel in dialogs) and on the review's +/− line tints (ok/err 12% over --panel)
  const tbad = [];
  for (const [n, t] of Object.entries(THEMES)) {
    for (const s of ["bg", "panel"]) {
      const soft = t.soft || mix(t[s], t.accent, 0.14);
      if (ratio(t.fg, soft) < 4.5) tbad.push(`${n} fg on soft/${s} ${ratio(t.fg, soft).toFixed(2)}`);
    }
    for (const base of ["ok", "err"]) {
      const tint = mix(t.panel, t[base], 0.12);
      if (ratio(t.fg, tint) < 4.5) tbad.push(`${n} fg on ${base} tint ${ratio(t.fg, tint).toFixed(2)}`);
    }
  }
  report("1.5 tints: selected rows and review lines keep text >= 4.5:1", !tbad.length, tbad.join("; "));
  // conversation step chips (2026-11-27): kind colour on 10% of itself over --bg; teal and violet
  // (kRead, kAgent) are theme keys and must read on every surface too
  const kbad = [];
  for (const [n, t] of Object.entries(THEMES)) {
    for (const k of ["kRead", "kAgent"]) {
      if (!t[k]) { kbad.push(`${n} has no ${k}`); continue; }
      for (const s of ["bg", "panel", "panel2"]) if (ratio(t[k], t[s]) < 4.5) kbad.push(`${n} ${k}/${s} ${ratio(t[k], t[s]).toFixed(2)}`);
    }
    for (const k of ["kRead", "kAgent", "ok", "tool", "user", "err", "think"])
      if (t[k] && ratio(t[k], mix(t.bg, t[k], 0.10)) < 4.5) kbad.push(`${n} ${k} chip ${ratio(t[k], mix(t.bg, t[k], 0.10)).toFixed(2)}`);
  }
  report("step-kind chips and teal/violet >= 4.5:1 in every theme", !kbad.length, kbad.join("; "));
  // desk · p3, Tasks › Conversation: text on its new washes (your messages: --accent 18% over --panel;
  // the needs-you card: --wait 9% over --panel) clears WCAG AA in every theme
  const wbad = [];
  for (const [n, t] of Object.entries(THEMES)) {
    const you = mix(t.panel, t.accent, 0.18), ask = mix(t.panel, t.wait || t.tool, 0.09);
    if (ratio(t.fg, you) < 4.5) wbad.push(`${n} fg/your-message wash ${ratio(t.fg, you).toFixed(2)}`);
    if (ratio(t.fg, ask) < 4.5) wbad.push(`${n} fg/needs-you card ${ratio(t.fg, ask).toFixed(2)}`);
  }
  report("the conversation's washes keep AA text contrast in every theme", !wbad.length, wbad.join("; "));
  report("the washes in the stylesheet are the ones checked",
         html.includes("color-mix(in srgb, var(--accent) 18%, var(--panel))") && html.includes("color-mix(in srgb, var(--wait) 9%, var(--panel))"));
  // dim line numbers on those tints fall to ~4.1:1 in three themes: the gutter must keep --panel
  report("review gutter keeps --panel under the line tints",
         /\.gdl \.ln \{[^}]*background:var\(--panel\)/.test(html));
  // titles and metadata stay apart: --fg and --dim at least 12 OKLab lightness points apart
  const okL = h => { const [r, g, b] = [1, 3, 5].map(i => { let c = parseInt(h.slice(i, i + 2), 16) / 255;
      return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; });
    const l = Math.cbrt(.4122214708*r + .5363325363*g + .0514459929*b), m = Math.cbrt(.2119034982*r + .6806995451*g + .1073969566*b),
          q = Math.cbrt(.0883024619*r + .2817188376*g + .6299787005*b);
    return .2104542553*l + .793617785*m - .0040720468*q; };
  const gap = Object.entries(THEMES).filter(([, t]) => Math.abs(okL(t.fg) - okL(t.dim)) < 0.12)
    .map(([n, t]) => `${n} ${(Math.abs(okL(t.fg) - okL(t.dim)) * 100).toFixed(0)}`);
  report("--fg and --dim stay >= 12 OKLab L apart (hierarchy)", !gap.length, gap.join("; "));
  // sizes and radii come from the tokens; the exceptions are SVG text (drawing
  // units), the Export page title, and the 1px corner of the error diamond
  const rawSize = (html.match(/font-size:\s*\d+(\.\d+)?px|font:\s*(\d{3}\s+)?\d+(\.\d+)?px/g) || [])
    .filter(x => !/^font-size:(9|22)px$/.test(x));
  report("font sizes use the --fs-* tokens", !rawSize.length, rawSize.join(", "));
  const rawRad = (html.match(/border-radius:\s*[^;}"'`]*\d+px/g) || [])
    .filter(x => !/^border-radius:1px$/.test(x));
  report("radii use the --r-* tokens", !rawRad.length, rawRad.join(", "));
  report("every theme passes WCAG AA contrast (" + Object.keys(THEMES).length + " themes)", !bad.length, bad.join("; "));
  // the stylesheet defaults are the default theme (Natural History): keep them in step with the table
  const gd = THEMES["Natural History"], root = slice(":root {", "color-scheme: dark;");
  const drift = ["bg", "panel", "panel2", "border", "fg", "dim", "accent", "user", "think", "tool",
                 "ok", "err", "termbg", "bar", "addfg", "delfg"].filter(k => !root.includes(`--${k}: ${gd[k]};`))
    .concat(root.includes(`--border-strong: ${gd.borderStrong};`) ? [] : ["border-strong"])
    .concat(root.includes(`--on-err: ${gd.onErr};`) ? [] : ["on-err"]);
  report(":root defaults match the Natural History theme", !drift.length, drift.join(", "));
}

/* Colours come from the theme tokens: a raw #hex is allowed only in the
   :root defaults (Natural History, kept in step above) and the theme tables. */
{
  const rest = html.replace(slice(":root {", "color-scheme: dark;"), "")
                   .replace(slice("const LIGHT_ANSI = {", "const DEFAULT_THEME"), "");
  const hits = [...rest.matchAll(/#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b(?![\w-])/g)].map(m => m[0]);
  report("no hard-coded colours outside the theme tables", !hits.length, hits.join(", "));
}

/* The stylesheet styles each selector once per context. The 2026-11-27 merge folded 59 later
   copies into their first rule; 87 remain where folding could change which rule wins (an equal-
   specificity rule in between). The count may only go down. */
{
  const css = slice("<style>", "</style>").replace(/\/\*[\s\S]*?\*\//g, "");
  const seen = new Map();
  let dup = 0;
  (function walk(s, ctx){
    let i = 0;
    while (i < s.length) {
      const j = s.indexOf("{", i); if (j < 0) break;
      const head = s.slice(i, j).trim().replace(/\s+/g, " ");
      let d = 1, k = j + 1;
      while (d && k < s.length) { if (s[k] === "{") d++; else if (s[k] === "}") d--; k++; }
      if (/^@(media|container|supports)/.test(head)) walk(s.slice(j + 1, k - 1), ctx + head);
      else if (!head.startsWith("@") && !/^(from|to|\d+%)/.test(head)) {
        const key = ctx + "|" + head.replace(/^.*;/, "").trim();
        if (seen.has(key)) dup++; else seen.set(key, 1);
      }
      i = k;
    }
  })(css.slice(css.indexOf(">") + 1), "");
  report("duplicate CSS selectors do not grow (<= 66, now " + dup + ")", dup <= 66, dup + " later copies");
}

/* Rebranding must not replace an existing user's chosen theme. */
{
  const getTheme = new Function("localStorage",
    slice("const THEMES = {", "/* Claude Code draws its diffs") + ";return themeName();");
  report("new users get Natural History", getTheme({getItem: () => null}) === "Natural History");
  report("unknown saved theme falls back to Natural History", getTheme({getItem: () => "missing"}) === "Natural History");
  for (const name of ["GitHub Dark", "GitHub Light", "Solarized Dark", "Solarized Light",
                      "Dracula", "Monokai", "Tomorrow Night", "Cobalt", "Ember Dark", "Ember Light"])
    report("saved theme preserved: " + name, getTheme({getItem: () => name}) === name);
}

/* ---------------- CSP-safe markup ---------------- */
// script-src is 'self' + the hash of ONE inline script: inline handlers,
// javascript: URLs and eval would all be blocked at runtime
{
  const inline = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  report("exactly one inline <script>", inline.length === 1, inline.length + " found");
  report("no inline on*= handler attributes", !/<[a-z][^>]*\son[a-z]+\s*=/i.test(html.replace(/<script>[\s\S]*?<\/script>/g, "")));
  const js = inline[0][1];
  report("no javascript: URLs", !/javascript:/i.test(html));
  report("no eval / new Function in the page", !/\beval\(|new Function\(/.test(js));
  report("no native confirm()/alert() dialogs", !/\b(confirm|alert)\(/.test(js.replace(/\/\/.*$/gm, "")));
  report("markup builders put no on*= attributes into strings", !/`[^`]*\son(click|load|error|mouse\w+|key\w+)=/.test(js));
}

/* ---------------- file explorer follows the active terminal ---------------- */

const TM = { terms: new Map(), active: null };
const app = (0, eval)("(TM)=>{" +
  "let fsPath = null; const loaded = [];" +
  "function loadFs(p){ loaded.push(p); fsPath = p; }" +
  "function renderTabs(){} function fitActive(){} function setPlanProject(){}" +
  "function $(s){ return {style:{display:'flex'}}; }" +   // Files tab visible
  slice("/* Switching terminal tabs moves the file explorer",
        "function fitActive(force)") +
  "\nreturn {activateTerm, loadFs, loaded, get fsPath(){return fsPath;}};}")(TM);

const mkTab = (id, cwd) => TM.terms.set(id,
  { id, cwd, fsPath: cwd, container: { style: {} }, term: { focus() {} } });

const A = "/Users/x/proj-a", B = "/Users/x/proj-b";
mkTab("a", A); mkTab("b", B);

app.activateTerm("a");
eq("opening a session points the explorer at its root", app.fsPath, A);
app.activateTerm("b");
eq("switching sessions jumps to the other root", app.fsPath, B);
app.activateTerm("a");
eq("switching back returns to the first root", app.fsPath, A);

app.loadFs(A + "/scripts/estimation");     // browse deeper, then leave and return
app.activateTerm("b");
eq("leaving goes to the other root, not the subdir", app.fsPath, B);
app.activateTerm("a");
eq("returning remembers where you had browsed", app.fsPath, A + "/scripts/estimation");

mkTab("c", null);
app.activateTerm("c");
eq("a tab with no cwd leaves the explorer alone", app.fsPath, A + "/scripts/estimation");

const before = app.loaded.length;
app.activateTerm("c");
eq("re-activating the same tab does not reload", app.loaded.length, before);

/* ---------------- command palette: fuzzy match + ranking ---------------- */
{
  const { fuzzy, rankItems } = (0, eval)("(esc)=>{" +
    slice("function fuzzy(q, s){", "/* ---------- palette UI") + "\nreturn {fuzzy, rankItems};}")(esc);
  report("fuzzy: subsequence matches", !!fuzzy("rsm", "Resume current session") && !fuzzy("xyz", "Resume"));
  report("fuzzy: case-insensitive, marks the hits",
         fuzzy("RES", "resume").html === "<mark>r</mark><mark>e</mark><mark>s</mark>ume", fuzzy("RES", "resume").html);
  report("fuzzy: escapes before marking", (() => {
    const h = fuzzy("<b", "a <b> tag").html;
    return h === "a <mark>&lt;</mark><mark>b</mark>&gt; tag";
  })(), fuzzy("<b", "a <b> tag").html);
  report("fuzzy: no query = escaped label, score 0",
         fuzzy("", "<i>x</i>").html === "&lt;i&gt;x&lt;/i&gt;" && fuzzy("", "a").score === 0);
  report("fuzzy: a contiguous hit beats a scattered one",
         fuzzy("sess", "Focus Session pane").score > fuzzy("sess", "show settings search").score);
  report("fuzzy: a prefix hit beats a mid-word hit",
         fuzzy("the", "Theme: Dracula").score > fuzzy("the", "Toggle the header").score);
  const items = [
    {label: "Toggle right column"},
    {label: "Theme: Dracula"},
    {label: "old session", mtime: 1},
    {label: "new session", mtime: 9},
  ];
  const r1 = rankItems(items, "the").map(x => x.label);
  eq("rank: prefix hit first", r1[0], "Theme: Dracula");
  const r2 = rankItems(items, "session").map(x => x.label);
  eq("rank: equal scores fall back to recency", r2.join("|"), "new session|old session");
  eq("rank: empty query keeps everything, newest first", rankItems(items, "").map(x => x.label)[0], "new session");
  eq("rank: caps the list", rankItems(Array.from({length: 80}, (_, i) => ({label: "a" + i})), "a").length, 50);
}

/* ---------------- turns, context attribution, cache timer ---------------- */
{
  const T = (0, eval)(slice("/* ---------- turns ----", "/* ---------- end of the pure turn helpers") +
    ";({isPrompt, groupTurns, turnOf, shortModel, turnInfo, turnSummary, contextIn, visibleContext, patchLive})");
  const E = [
    {kind: "hook", ts: "2026-10-01T10:00:00Z", text: "x"},                                   // 0 preamble
    {kind: "user", ts: "2026-10-01T10:00:01Z", text: "do it", tok: 2},                       // 1 prompt
    {kind: "thinking", ts: "2026-10-01T10:00:02Z", text: "hm", tok: 5},
    {kind: "tool", ts: "2026-10-01T10:00:03Z", name: "Bash", tok: 40, result: "ok"},
    {kind: "user", queued: true, ts: "2026-10-01T10:00:04Z", text: "also this", tok: 3},     // typed mid-turn
    {kind: "user", ts: "2026-10-01T10:00:05Z", text: "<system-reminder>r</system-reminder>"},
    {kind: "assistant", ts: "2026-10-01T10:00:09Z", text: "done", tok: 1},                   // 6 final
    {kind: "command", cmd: "/improve", ts: "2026-10-01T10:01:00Z", text: "<command-name>", tok: 9}, // 7 prompt
    {kind: "meta", sub: "skill", ts: "2026-10-01T10:01:00Z", text: "# Skill", tok: 100},
    {kind: "tool", ts: "2026-10-01T10:01:02Z", name: "Task", agent_id: "a1", is_error: true, tok: 10},
    {kind: "assistant", ts: "2026-10-01T10:01:03Z", text: "partial", tok: 1},
    {kind: "tool", ts: "2026-10-01T10:01:04Z", name: "Read", tok: 30},
    {kind: "command", ts: "2026-10-01T10:02:00Z", out: "stdout"},                            // output: not a prompt
  ];
  const turns = T.groupTurns(E);
  eq("turns: preamble + one per prompt", JSON.stringify(turns.map(t => [t.start, t.end, t.prompt])),
     "[[0,1,null],[1,7,1],[7,13,7]]");
  report("queued messages, reminders and command output never open a turn",
         !T.isPrompt(E[4]) && !T.isPrompt(E[5]) && !T.isPrompt(E[12]) && T.isPrompt(E[7]));
  eq("turnOf finds the holding turn", [0, 1, 6, 7, 12].map(i => T.turnOf(turns, i)).join(","), "0,1,1,2,2");
  eq("short model names", T.shortModel("claude-opus-5-5") + " " + T.shortModel("claude-haiku-4-5-20251001"), "opus-5.5 haiku-4.5");
  const s = {entries: E, context_series: [
    {entry: 2, context: 1000, output: 50, model: "claude-opus-5-5"},
    {entry: 6, context: 1300, output: 20, model: "claude-opus-5-5"},
    {entry: 8, context: 2000, output: 10, model: "claude-sonnet-5-5"}],
    context: [{entry: 0, cat: "claude-md", label: "/u/.claude/CLAUDE.md", tok: 500},
              {entry: 8, cat: "mentions", label: "a.py", tok: 70},
              {entry: 0, cat: "system", label: "System prompt", tok: 4000},
              {entry: 7, cat: "system", label: "System prompt", tok: 4100}]};
  const i1 = T.turnInfo(s, turns[1]), i2 = T.turnInfo(s, turns[2]);
  eq("turn summary in words", T.turnSummary(s, turns[1]), "Ran 1 command");
  eq("turn summary: unnamed read + agent", T.turnSummary(s, turns[2]), "Read 1 file, started 1 agent");
  eq("turn summary names the one file", T.turnSummary({entries: [
    {kind: "tool", name: "Edit", input: {file_path: "/a/b/server.py"}},
    {kind: "tool", name: "Read", input: {file_path: "/a/x.py"}}, {kind: "tool", name: "Read", input: {file_path: "/a/y.py"}}]},
    {start: 0, end: 3}), "Read 2 files, edited server.py");
  eq("turn summary without tools", T.turnSummary({entries: [{kind: "assistant"}]}, {start: 0, end: 1}), "Answered");
  eq("turn counts", [i1.thinking, i1.tools, i1.messages, i1.errors].join(","), "1,1,1,0");
  eq("the last text is the final answer", i1.final, 6);
  eq("a text followed by tools is not an answer", i2.final, -1);
  eq("agents and their errors are counted", [i2.agents, i2.errors].join(","), "1,1");
  eq("turn tokens come from its requests", [i1.out, i1.ctx, i1.models.join()].join(" "), "70 1300 opus-5.5");
  eq("turn wall time", i1.secs, 8);
  const c2 = T.contextIn(s, turns[2].start, turns[2].end);
  eq("context in a turn: attachments one by one", c2.items.map(x => x.label).join(), "a.py,System prompt");
  eq("context in a turn: entries grouped", c2.groups.map(g => g.cat + ":" + g.tok + "/" + g.n).join(), "user:9/1,skills:100/1,tools:40/2,text:1/1");
  const vc = T.visibleContext(s, turns);
  const sys = vc.cats.find(c => c.cat === "system");
  eq("a re-sent attachment counts once (the latest)", sys.rows.length + ":" + sys.tok, "1:4100");
  eq("visible total vs the last request", vc.real, 2000);
  const cut = {...s, entries: [...E.slice(0, 9), {kind: "compact", text: "x"}, ...E.slice(9)]};
  eq("only what follows the last compaction is visible",
     T.visibleContext(cut, T.groupTurns(cut.entries)).cats.map(c => c.cat).join(), "tools,text");
  eq("groupTurns from an index regroups only the tail", JSON.stringify(T.groupTurns(E, 7).map(t => [t.start, t.end, t.prompt])),
     "[[7,13,7]]");

  // live patch: a late tool result redraws its own turn; an append extends the last turn or opens one
  const P = {entries: [{kind: "user", text: "a"}, {kind: "tool", id: "t1", result: null}, {kind: "user", text: "b"}],
             context_series: [{entry: 1, context: 5}], context: []};
  let pt = T.groupTurns(P.entries);
  const patch = {base: 3, series_base: 1, context_base: 0, totals: {requests: 2}, tool_counts: {Bash: 1},
    updates: [{i: 1, id: "t1", e: {kind: "tool", id: "t1", result: "ok"}}],
    entries: [{kind: "assistant", text: "done"}, {kind: "user", text: "c"}],
    context_series: [{entry: 3, context: 9}], context: [{entry: 3, cat: "mentions", label: "x", tok: 1}]};
  const got = T.patchLive(P, pt, patch);
  eq("live patch: the late result lands on its row", P.entries[1].result, "ok");
  eq("live patch: entries, points and context appended", [P.entries.length, P.context_series.length, P.context.length].join(), "5,2,1");
  eq("live patch: turns regrouped from the last one", JSON.stringify(got.turns.map(t => [t.start, t.end])), "[[0,2],[2,4],[4,5]]");
  eq("live patch: redraws the touched turns only", [...got.dirty].sort().join(), "0,1,2");
  report("live patch: a base mismatch asks for a snapshot",
         T.patchLive(P, got.turns, {...patch, updates: []}) === null
         && T.patchLive(P, got.turns, {...patch, base: 5, series_base: 2, context_base: 1,
                                       updates: [{i: 0, id: "t1", e: {}}], entries: []}) === null);

  // a late result for a row the paged view holds only as a stub replaces the stub
  const Q = {entries: [{kind: "user", stub: 1}, {kind: "tool", id: "t7", name: "Bash", stub: 1}, {kind: "user", text: "z"}],
             context_series: [], context: []};
  const q = T.patchLive(Q, T.groupTurns(Q.entries), {base: 3, series_base: 0, context_base: 0, totals: {}, tool_counts: {},
    updates: [{i: 1, id: "t7", e: {kind: "tool", id: "t7", name: "Bash", result: "ok"}}], entries: [], context_series: [], context: []});
  report("live patch: a late result fills a stub row", !!q && Q.entries[1].result === "ok" && !Q.entries[1].stub && q.dirty.has(0));
  report("live patch: a stub with another id asks for a snapshot", T.patchLive(Q, q.turns, {base: 3, series_base: 0, context_base: 0,
    updates: [{i: 0, id: "t7", e: {}}], entries: [], context_series: [], context: []}) === null);

  const { cacheState } = (0, eval)(slice("function cacheState(t, now){", "function tickCache(){") + ";({cacheState})");
  const t0 = Date.parse("2026-10-01T10:00:00Z");
  eq("cache: warm within the TTL", cacheState({last_request_ts: "2026-10-01T10:00:00Z", cache_ttl: 300}, t0 + 60e3).left, 240);
  report("cache: cold after it", cacheState({last_request_ts: "2026-10-01T10:00:00Z", cache_ttl: 300}, t0 + 400e3).left < 0);
  report("cache: unknown without a TTL", cacheState({last_request_ts: "2026-10-01T10:00:00Z"}, t0) === null);
}

/* ---------------- usage heatmap levels ---------------- */
{
  const { heatLevel } = (0, eval)(slice("function heatLevel(values){", "function historyHtml(h){") + ";({heatLevel})");
  const lv = heatLevel([0, 10, 20, 30, 40, 0]);
  eq("heat: idle day is level 0", lv(0), 0);
  eq("heat: quartiles of active days", [10, 20, 30, 40].map(lv).join(), "1,2,3,4");
  eq("heat: all idle", heatLevel([0, 0])(0), 0);
}

/* ---------------- a running card: its clock and its context figure ---------------- */
{
  const fmtTok = (0, eval)(slice("const fmtTok = n =>", "const fmtDate = ts =>") + ";fmtTok");
  const { fmtSince, fmtCtx } = (0, eval)("(function(fmtTok){" +
    slice("const fmtSince = s => {", "// what a running agent does now") + "; return {fmtSince, fmtCtx};})")(fmtTok);
  eq("since: m:ss", fmtSince(20), "0:20");
  eq("since: starts at zero", fmtSince(0), "0:00");
  eq("since: the last second of the minute", fmtSince(59), "0:59");
  eq("since: 59:59", fmtSince(3599), "59:59");
  eq("since: h:mm:ss over an hour", fmtSince(3600), "1:00:00");
  eq("since: h:mm:ss", fmtSince(3725), "1:02:05");
  eq("since: fractions of a second floor", fmtSince(65.9), "1:05");
  eq("since: a start ahead of the clock never shows negative", fmtSince(-5), "0:00");
  eq("since: nothing to show", fmtSince(undefined) + fmtSince(NaN), "0:000:00");
  eq("ctx: fmtTok without its trailing .0", fmtCtx(182000), "182k");
  eq("ctx: a fraction stays", fmtCtx(182500), "182.5k");
  eq("ctx: a round million", fmtCtx(1e6), "1M");
  eq("ctx: below a thousand, as is", fmtCtx(950), "950");
  eq("ctx: nothing", fmtCtx(0), "0");
}

/* ---------------- a running card: sub-agent rows by parent id, the pinned to-do list ---------------- */
{
  // cvStep builds the rows; what cvRows decides is which row nests under which
  const { CV_IC } = (0, eval)(slice("const cvSvg = d =>", "// a run's status as the shared .stat") + ";({CV_IC})");
  const { esc, baseName, joinPath } = (0, eval)(slice("const esc = s =>", "/* ---------- keyboard ----") + "\n({esc, baseName, joinPath})");
  const { cvStep, cvRows, cvTodo } = (0, eval)("(function(esc, baseName, joinPath, CV_IC, cvAbs){" +
    slice("const CV_VERB = {", "// a running card's elapsed time") + "; return {cvStep, cvRows, cvTodo};})")(
      esc, baseName, joinPath, CV_IC, f => f);
  const row = (s, ...inner) => cvStep(s, false, "/w", inner.length ? `<ul class="cvsteps sub">${inner.join("")}</ul>` : "");
  const list = (...rows) => `<ul class="cvsteps">${rows.join("")}</ul>`;
  const ls = {kind: "bash", text: "ran ls", status: "completed"},
        A = {kind: "Task", text: "Task: review the server", tool: "ta", status: "completed"},
        B = {kind: "Agent", text: "Agent: map the page", tool: "tb", status: "started"},
        sub = (parent, text) => ({kind: "read", text, status: "completed", sub: true, parent});
  eq("rows: each sub-agent's steps under its own Task by parent id, interleaved or not, wherever the Task is",
     cvRows([ls, A, B, sub("tb", "read: index.html"), sub("ta", "read: server.py"), sub("ta", "read: tests"), sub("tb", "read: a.js")], false, "/w"),
     list(row(ls), row(A, row(sub("ta", "read: server.py")), row(sub("ta", "read: tests"))),
          row(B, row(sub("tb", "read: index.html")), row(sub("tb", "read: a.js")))));
  eq("rows: a Task that comes after its sub-agent's steps still gets them",
     cvRows([sub("tb", "read: index.html"), B], false, "/w"), list(row(B, row(sub("tb", "read: index.html")))));
  eq("rows: a step whose parent is not in the list stays flat",
     cvRows([B, sub("gone", "read: a.md")], false, "/w"), list(row(B), row(sub("gone", "read: a.md"))));
  const old = text => ({kind: "read", text, status: "completed", sub: true});      // a run from before parent ids
  eq("rows: without a parent id, the sub steps right after their Task nest by order",
     cvRows([ls, A, old("read: x"), old("read: y"), ls], false, "/w"), list(row(ls), row(A, row(old("read: x")), row(old("read: y"))), row(ls)));
  eq("rows: a list cut mid-group stays flat", cvRows([old("read: x"), old("read: y")], false, "/w"), list(row(old("read: x")), row(old("read: y"))));

  const t = (text, status) => ({text, status});
  const item = (cls, mark, text) => `<li class="${cls}"><i aria-hidden="true">${mark}</i><span>${text}</span></li>`;
  const todo = (head, ...items) => `<ul class="cvtodo"><li class="cvth">${head}</li>${items.join("")}</ul>`;
  eq("todo: nothing to pin", cvTodo({}) + cvTodo({todos: []}), "");
  eq("todo: done count and a mark per item; the one in progress marked",
     cvTodo({todos: [t("Read the code", "completed"), t("Edit <server.py>", "in_progress"), t("Run the tests", "pending")]}),
     todo("To-do · 1 of 3 done", item("done", "✓", "Read the code"), item("now", "•", "Edit &lt;server.py&gt;"), item("", "", "Run the tests")));
  const twelve = Array.from({length: 12}, (_, i) => t("Step " + (i + 1), i < 11 ? "completed" : "in_progress"));
  const long = cvTodo({todos: twelve});
  report("todo: at most 8 items, then +n more, around the one in progress",
         long.split("<i ").length - 1 === 8 && long.includes("+4 more") && long.includes("<span>Step 12</span>")
         && long.includes("<span>Step 5</span>") && !long.includes("<span>Step 4</span>"), long);
  report("todo: all done: the first 8", cvTodo({todos: twelve.map(x => t(x.text, "completed"))}).includes("<span>Step 1</span>"));
  eq("todo: a cancelled item is done and says so", cvTodo({todos: [t("Old plan", "cancelled"), t("Run the tests", "pending")]}),
     todo("To-do · 1 of 2 done", item("done", "✓", "Old plan<em>cancelled</em>"), item("", "", "Run the tests")));
}

/* ---------------- hook events: "now doing" per project ---------------- */
{
  const { applyEvents, nowMap, projectForCwd } = (0, eval)(
    slice('/* ---------- "now doing" per project', "/* The tree is one tab stop") + ";({applyEvents, nowMap, projectForCwd})");
  const P = [{slug: "a", path: "/u/x/proj"}, {slug: "b", path: "/u/x/proj/sub"}, {slug: "w", path: "C:\\u\\win"}];
  eq("cwd maps to its project", (projectForCwd(P, "/u/x/proj") || {}).slug, "a");
  eq("deepest project wins", (projectForCwd(P, "/u/x/proj/sub/deep") || {}).slug, "b");
  eq("sibling with a shared prefix does not match", projectForCwd(P, "/u/x/project2"), null);
  eq("Windows cwd maps", (projectForCwd(P, "C:\\u\\win\\src") || {}).slug, "w");
  let st = applyEvents({}, [{hook_event_name: "PreToolUse", cwd: "/u/x/proj", tool_name: "Bash"}]);
  eq("PreToolUse sets the tool", JSON.stringify(nowMap(P, st.now)), '{"a":"Bash"}');
  for (const end of ["PostToolUse", "Stop", "SessionEnd"]) {
    const s2 = applyEvents(st.now, [{hook_event_name: end, cwd: "/u/x/proj"}]);
    eq(end + " clears it", JSON.stringify(s2.now), "{}");
  }
  eq("applyEvents does not mutate the previous state", JSON.stringify(st.now), '{"/u/x/proj":"Bash"}');
  const al = applyEvents({}, [
    {hook_event_name: "PermissionRequest", cwd: "/u/x/proj"},
    {hook_event_name: "Notification", cwd: "/u/x/proj", notification_type: "idle_prompt"},
    {hook_event_name: "Notification", cwd: "/u/x/proj", notification_type: "auth_success"},
    {hook_event_name: "SubagentStart", cwd: "/u/x/proj"}]).alerts;
  eq("permission and idle notifications alert, others do not", al.length, 2);
  eq("an event from an unknown folder shows no chip",
     JSON.stringify(nowMap(P, applyEvents({}, [{hook_event_name: "PreToolUse", cwd: "/elsewhere", tool_name: "Read"}]).now)), "{}");
}

/* ---------------- OS notifications: which events, how often ---------------- */
{
  const { osNotices } = (0, eval)(
    slice('/* ---------- "now doing" per project', "/* The tree is one tab stop") + ";({osNotices})");
  const last = {};
  const ev = [{hook_event_name: "PermissionRequest", cwd: "/p", session_id: "s"},
              {hook_event_name: "Stop", cwd: "/p", session_id: "s"},
              {hook_event_name: "PreToolUse", cwd: "/p", session_id: "s"},
              {hook_event_name: "Stop", cwd: "/p", session_id: "s"}];
  eq("waiting and finished notify, once each", JSON.stringify(osNotices(ev, last, 1e6).map(n => n.kind)),
     '["waiting","finished"]');
  eq("the same session within 15 s stays quiet", osNotices(ev, last, 1e6 + 5000).length, 0);
  eq("after 15 s it notifies again", osNotices(ev, last, 1e6 + 16000).length, 2);
  eq("another session is not rate-limited by the first",
     osNotices([{hook_event_name: "Stop", cwd: "/q", session_id: "t"}], last, 1e6 + 16500).length, 1);
}

/* ---------------- session-end card + export redaction ---------------- */
{
  const fmtTok = n => String(n || 0);
  const { endCardHtml } = (0, eval)("(function(esc, fmtTok){" +
    slice("function endCardHtml(s){", "async function showEndCard(id){") + "; return {endCardHtml};})")(esc, fmtTok);
  const base = {project: "paper", started: 0, ended: 600, tokens: {output_tokens: 5}, tools: 3,
                title: "fix <b>tables</b>", cost_usd: null, session_id: "s1", improve: null};
  const h = endCardHtml(Object.assign({}, base, {
    git: {files: [{path: "a.R", added: "3", removed: "1"}, {path: "img.png", added: "-", removed: "-"}],
          commits: ["abc1234 add y"]},
    plan: {done: 2, total: 3, ticked: 1}}));
  report("card sums the diff (binary files count as 0)", h.includes("+3") && h.includes("−1"), h);
  report("card shows ticks and minutes", h.includes("+1</b> ticked") && h.includes("10 min"), h);
  report("card escapes the session title", h.includes("fix &lt;b&gt;") && !h.includes("<b>tables"), h);
  report("no cost line without Claude Code's figure", !h.includes("cost"), h);
  report("no git: said plainly", endCardHtml(Object.assign({}, base, {git: null, plan: null}))
         .includes("Not a git repository"));
  report("no transcript: no fake zeros", !endCardHtml(Object.assign({}, base, {git: null, tokens: null}))
         .includes("output"));
  const { redactHome } = (0, eval)(slice("function redactHome(html){", "const EXPORT_DLG") + ";({redactHome})");
  eq("home paths are redacted (mac, linux, windows)",
     redactHome('/Users/pierre/x /home/ann/y C:\\Users\\Bob\\z'), "~/x ~/y ~\\z");
  eq("other paths are left alone", redactHome("/opt/Users/x and /usr/lib"), "/opt/Users/x and /usr/lib");
  eq("the user name goes too (ls -l owner column)",
     redactHome("/Users/pierre/x\n-rw-r--r-- 1 pierre staff"), "~/x\n-rw-r--r-- 1 user staff");
}

/* ---------------- 💬 Comment follows the preview in front ---------------- */
{
  const btn = {style: {display: "none"}}, files = {style: {display: "none"}};
  const fake = {style: {}, removeAttribute(){}, classList: {toggle(){}, remove(){}, add(){}}};
  const fxb = {hidden: true}, viz = {style: {display: "none"}};
  const $ = s => s === "#vizReview" ? btn : s === "#filesview" ? files : s === "#fxReview" ? fxb : s === "#vizview" ? viz : fake;
  const IMG_URL = /\.(png|jpe?g|gif|webp|svg)(&|$)/i;
  const previewWrap = () => null, previewImg = () => fake;
  const api = (0, eval)("(function($, IMG_URL, previewWrap, previewImg){"
    + slice("const REVIEWABLE = {};", "const isPdfName =")
    + "; return {setPreview, clearPreview, REVIEWABLE, syncReviewBtn};})")($, IMG_URL, previewWrap, previewImg);
  const url = p => "/api/fs/file?path=" + encodeURIComponent(p) + "&t=1";
  api.setPreview("#fsframe", "#fspdf", url("/u/p/paper.pdf"), true, false);
  eq("a PDF in Files is commentable", api.REVIEWABLE["#fsframe"], "/u/p/paper.pdf");
  eq("…but the button follows the tab in front (Viz)", btn.style.display, "none");
  files.style.display = "flex"; api.syncReviewBtn();
  eq("Files in front: the button shows", btn.style.display, "");
  eq("…and so does the Files screen's own button", fxb.hidden, false);
  files.style.display = "none"; api.syncReviewBtn();
  eq("neither pane in front (Knowledge graph): the screen button hides", fxb.hidden, true);
  viz.style.display = "flex"; api.setPreview("#vizframe", "#vizpdf", url("/u/p/o.pdf"), true, false);
  eq("Output folder in front: the screen button shows", fxb.hidden, false);
  files.style.display = "flex"; viz.style.display = "none";
  api.setPreview("#fsframe", "#fspdf", url("/u/p/fig one.png"), false, false);
  eq("an image path survives the URL round trip", api.REVIEWABLE["#fsframe"], "/u/p/fig one.png");
  api.setPreview("#fsframe", "#fspdf", url("/u/p/notes.md"), false, false);
  eq("a markdown file is not commentable", api.REVIEWABLE["#fsframe"], null);
  eq("…and hides the button", btn.style.display, "none");
  api.setPreview("#fsframe", "#fspdf", url("/u/p/a.png"), false, false);
  api.clearPreview("#fsframe", "#fspdf");
  eq("clearing the preview hides it again", btn.style.display, "none");
}

/* ---------------- polling: unchanged data -> no repaint ---------------- */
{
  const dataStamp = (0, eval)(slice("const dataStamp =", "poll(async () => {   // badges") + ";dataStamp");
  const a = [{slug: "p", mtime: 1, sessions: 2}], ss = [{id: "s", mtime: 5}];
  report("same data gives the same stamp (skip renderTree)", dataStamp(a, ss) === dataStamp(JSON.parse(JSON.stringify(a)), [...ss]));
  report("a moved mtime changes the stamp (repaint)", dataStamp(a, ss) !== dataStamp([{slug: "p", mtime: 2, sessions: 2}], ss));
  report("a new session in the open project changes the stamp", dataStamp(a, ss) !== dataStamp(a, [...ss, {id: "t", mtime: 6}]));
  const js = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  report("every timer goes through poll() (paused while hidden)",
         [...js.matchAll(/setInterval\(/g)].every(m => js.slice(m.index, m.index + 90).includes("document.hidden"))
         && /pollAway\(pollEvents, 3000\)/.test(js) && /poll\(liveTick, 3000\)/.test(js));
  // the one exception: with notifications on, events and guard blocks keep
  // being read while hidden, since that is when a notification matters
  report("only opted-in notification polls run while hidden",
         /if\(!document\.hidden \|\| NOTIFY\.on\) fn\(\)/.test(js)
         && [...js.matchAll(/\npollAway\((\w+)/g)].map(m => m[1]).sort().join() === "pollEvents,pollGuards");
}

/* ---------------- memory: front matter + cross-file links ---------------- */
{
  const { memFront, memLinks, memLint } = (0, eval)("esc => {" +
    slice("/* ---------- memory ---------- */", "async function showMemory") + "\nreturn {memFront, memLinks, memLint};}")(esc);
  {
    const P = [["MEMORY.md", "- [A](a.md)\n- [[b-slug]]"],
               ["a.md", "---\nname: a\ndescription: d\nmetadata:\n  type: user\n---\nsee [[c]] and `[[code]]`"],
               ["b.md", "---\nname: b-slug\ndescription: d\ntype: project\n---\nx"],
               ["orphan.md", "no front matter, links [[a]]"]]
      .map(([name, content]) => ({f: {name, content}, ...memFront(content)}));
    const L = memLint(P);
    eq("lint: a file outside the index", L.unindexed.join(), "orphan.md");
    eq("lint: missing front matter", L.nofront.join(), "orphan.md");
    eq("lint: an unwritten link is listed, code is skipped", JSON.stringify(L.unwritten), '[{"from":"a.md","to":"c"}]');
  }
  const f = memFront("---\nname: no-trailer\ndescription: \"omit it\"\nmetadata:\n  type: feedback\n---\n\nbody [[x]]\n");
  eq("front matter: quoted value", f.meta.description, "omit it");
  eq("front matter: nested key lifted", f.meta.type, "feedback");
  eq("front matter: YAML escapes decoded", memFront('---\ndescription: "no \\"X\\" here"\n---\n').meta.description, 'no "X" here');
  eq("front matter: empty parent key dropped", "metadata" in f.meta, false);
  eq("front matter: body keeps the rest", f.body.trim(), "body [[x]]");
  eq("no front matter: body untouched", memFront("# hi\n---\n").body, "# hi\n---\n");
  const files = { "no-trailer": "no-trailer.md", "no-trailer.md": "no-trailer.md" };
  const out = memLinks(md("see [[no-trailer]], [the rule](no-trailer.md), [[ghost]] and `[[no-trailer]]`"), files);
  eq("wikilink resolves", (out.match(/data-mem="no-trailer.md"/g) || []).length, 2);
  eq("unknown wikilink is marked missing", out.includes('class="memref missing"'), true);
  eq("code span left alone", out.includes("<code>[[no-trailer]]</code>"), true);
}

/* ---------------- context chart: per-request limits, bounded points, one Tab stop ---------------- */
{
  const { renderChart, ctxLimits, chartBuckets } = (0, eval)(
    "const el = () => { const q = {}; return {dataset: {}, setAttribute(){}, addEventListener(){}, classList: {add(){}, remove(){}}, style: {},"
    + " getBoundingClientRect: () => ({left: 0, width: 100}),"
    + " querySelector: s => q[s] = q[s] || el()}; };"
    + "const document = {createElement: el, getElementById: () => null}, fmtTok = String, shortModel = String, announce = () => {};"
    + "const esc = s => String(s).replace(/&/g, '&amp;').replace(/\"/g, '&quot;').replace(/</g, '&lt;');" +
    slice("function ctxLimits(series){", "/* ---------- memory ---------- */") + "\n({renderChart, ctxLimits, chartBuckets});");
  const series = [{context: 100, cache_read: 60, cache_creation: 30, input: 10, output: 5, entry: 7},
                  {context: 50, cache_read: 50, cache_creation: 0, input: 0, output: 1, entry: 9, compaction: true}];
  let jumped = null;
  const w = renderChart(series, i => { jumped = i; });
  const plot = w.querySelector(".cplot");
  eq("one hit target per request below the cap", (w.innerHTML.match(/class="cbar/g) || []).length, 2);
  eq("the chart is one Tab stop", (w.innerHTML.match(/tabindex=/g) || []).length, 1);
  eq("one area, drawn once", (w.innerHTML.match(/class="carea"/g) || []).length, 1);
  eq("a tick per compaction", (w.innerHTML.match(/class="ccomp"/g) || []).length, 1);
  eq("an estimated limit says so", w.innerHTML.includes("≈200k limit (estimated from a default)"), true);
  eq("text summary: peak, compactions, now", /Peak 100 of ≈200k \(0%\) at request 1 of 2 · 1 compaction, at request 2 · now 50/.test(w.innerHTML), true);
  plot.onclick({ target: { closest: () => ({ dataset: { k: "1" } }) }, preventDefault() {} });
  eq("click jumps to the request's first timeline row", jumped, 9);
  jumped = null;
  plot.onkeydown({ key: "Home", preventDefault() {} });
  plot.onkeydown({ key: "Enter", preventDefault() {} });
  eq("Home then Enter jumps to the first point", jumped, 7);

  // limits: per request, from its own model
  const L = s => ctxLimits(s).map(l => l.lim + "/" + l.est);
  eq("limit: 200k from the model name", L([{context: 150000, model: "m"}]).join(), "200000/the model name");
  eq("limit: 1M past 200k, from the peak", L([{context: 250000, model: "m"}]).join(), "1000000/the peak");
  eq("limit: 1M for a [1m] model", L([{context: 10, model: "claude-opus-5-5[1m]"}]).join(), "1000000/the model name");
  eq("limit: reported size wins, not estimated", L([{context: 10, model: "m", context_window: 1000000}]).join(), "1000000/");
  eq("limit: each model its own", L([{context: 150000, model: "a"}, {context: 250000, model: "b"}, {context: 100, model: "a"}]).join(),
     "200000/the model name,1000000/the peak,200000/the model name");
  eq("limit: <synthetic> and missing inherit the model before",
     ctxLimits([{context: 1, model: "a"}, {context: 1, model: "<synthetic>"}, {context: 1}]).map(l => l.model).join(), "a,a,a");

  // bucketing: the cap holds, peaks and compactions survive
  const big = Array.from({length: 5000}, (_, i) => ({context: 1000 + (i * 7919) % 50000, model: i < 3000 ? "a" : "b"}));
  big[1234].context = 900000;                                   // the global peak
  for(const i of [100, 2001, 2002, 4999]) big[i].compaction = true;
  const lims = ctxLimits(big), Bk = chartBuckets(big, lims, 400);
  eq("buckets: at most the cap", Bk.length <= 400, true);
  eq("buckets: cover every request once", Bk.every((b, j) => b.from === (j ? Bk[j - 1].to + 1 : 0)) && Bk[Bk.length - 1].to === 4999, true);
  eq("buckets: the global peak is drawn", Bk.some(b => b.i === 1234), true);
  eq("buckets: each one draws its own peak", Bk.every(b => big.slice(b.from, b.to + 1).every(p => p.context <= big[b.i].context)), true);
  eq("buckets: every compaction starts one", Bk.filter(b => b.compaction).map(b => b.from).join(), "100,2001,2002,4999");
  eq("buckets: a model change starts one", Bk.some(b => b.from === 3000), true);
  eq("buckets: one per request under the cap", chartBuckets(series, ctxLimits(series)).length, 2);
  const wb = renderChart(big, () => {});
  eq("a long session draws at most 400 points", (wb.innerHTML.match(/class="cbar/g) || []).length <= 400, true);
  eq("a bucket says how many requests it covers", /requests \d+–\d+ \(\d+ requests\), peak at/.test(wb.innerHTML), true);
  eq("two models: a step limit line, both limits labelled", wb.innerHTML.includes("≈1M / ≈200k limit (estimated from the peak and the model name)"), true);
  // the drawn area is --bar at full opacity, so the bar/bg contrast check above covers what is on screen
  report("chart area: --bar fill, no opacity", /\.carea \{ fill:var\(--bar\); \}/.test(html)
         && !/\.carea[^}]*opacity/.test(html));
}

/* ---------------- step rows: short Bash targets, one row per skill ---------------- */
{
  const { shortCmd, isSkillPair } = (0, eval)("const firstLine = t => String(t).split('\\n')[0];" +
    slice("// the session's folder is noise", "function rowPreview(e, cwd){") + "\n({shortCmd, isSkillPair});");
  const cwd = "/Users/ann/Documents/These CERDI/EDGAR";
  eq("cd into the session folder is dropped", shortCmd('cd "/Users/ann/Documents/These CERDI/EDGAR" && Rscript a.R', cwd), "Rscript a.R");
  eq("unquoted, trailing slash", shortCmd("cd /tmp/x/ && ls", "/tmp/x"), "ls");
  eq("cd elsewhere stays, home shortened", shortCmd("cd /Users/ann/other && ls", cwd), "cd ~/other && ls");
  eq("no cwd: home still shortened", shortCmd("cat /Users/ann/a.txt", null), "cat ~/a.txt");
  const call = n => ({kind: "tool", name: "Skill", input: {skill: n}}), text = n => ({kind: "meta", sub: "skill", title: "Skill " + n});
  const s = {entries: [call("hallmark"), text("hallmark"), {kind: "tool", name: "Bash"},
                       call("plug:design"), text("design"), call("a"), call("b"), text("a"), text("b")]};
  eq("Skill call + its loaded text pair", isSkillPair(s, 0), true);
  eq("plugin-prefixed skill pairs with its short name", isSkillPair(s, 3), true);
  eq("parallel calls: a call is not paired with another skill's text", isSkillPair(s, 6), false);
  eq("no pair otherwise", isSkillPair(s, 1) || isSkillPair(s, 2), false);
}

/* ---------------- terminal input ordering ---------------- */
// fetch that resolves after a random delay: without the queue, bodies land
// out of order (that was the scrambled key-repeat bug)
(async () => {
  const got = [];
  const io = (0, eval)(`(function(fetch, authHeaders, strToB64){` +
    slice("function sendInput(t, s){", "/* Keep the PTY's size") +
    `; return {sendInput}; })`)(
      (url, o) => new Promise(r => setTimeout(() => {
        got.push(JSON.parse(o.body).data); r({ok: true});
      }, Math.random() * 8)),
      h => h, s => s);
  const t = {id: "t1"};
  const typed = "the quick brown fox jumps over the lazy dog 0123456789";
  let last;
  for (const ch of typed) { last = io.sendInput(t, ch); await new Promise(r => setTimeout(r, Math.random() * 3)); }
  await last; while (t.inFlight) await t.inFlight;
  eq("terminal input arrives in order", got.join(""), typed);
  report("fast typing is coalesced into fewer requests", got.length < typed.length, `${got.length} requests`);

  // Failed requests must stop the queue, report failure to callers (including
  // the add-on installer), and never replay text after an explicit resume.
  const notices = [], sent = [];
  let respond;
  const failedIO = (0, eval)(`(function(fetch, authHeaders, strToB64, toast){` +
    slice("function sendInput(t, s){", "/* Keep the PTY's size") +
    `; return {sendInput}; })`)(
      (url, o) => { sent.push(JSON.parse(o.body).data); return new Promise(r => { respond = r; }); },
      h => h, s => s, (message, opts) => { notices.push({message, opts}); return {isConnected: true}; });
  const failedTerm = {id: "t2", term: {focus(){}}};
  const failedWrite = failedIO.sendInput(failedTerm, "first");
  failedIO.sendInput(failedTerm, "queued");
  respond({ok: false, status: 504, json: async () => ({error: "blocked"})});
  eq("failed input returns false", await failedWrite, false);
  eq("failure discards queued typing", failedTerm.inbuf, "");
  eq("typing stays paused after failure", await failedIO.sendInput(failedTerm, "more"), false);
  eq("queued input never sent", sent.join(""), "first");
  report("input failure is visible", notices.length === 1 && notices[0].message.includes("blocked"));
  failedTerm.inputNotice.isConnected = false;
  await failedIO.sendInput(failedTerm, "discard this too");
  eq("dismissed pause warning can be recovered by typing", notices.length, 2);
  notices[0].opts.action.run();
  const resumed = failedIO.sendInput(failedTerm, "fresh");
  respond({ok: true});
  eq("explicit resume accepts fresh input", await resumed, true);
  eq("resume does not replay discarded typing", sent.join(""), "firstfresh");

  const timedIO = (0, eval)(`(function(fetch, authHeaders, strToB64, toast, setTimeout){` +
    slice("function sendInput(t, s){", "/* Keep the PTY's size") +
    `; return {sendInput}; })`)(
      (url, o) => new Promise((resolve, reject) => o.signal.addEventListener("abort", () => {
        const e = new Error("aborted"); e.name = "AbortError"; reject(e);
      })), h => h, s => s, (message, opts) => notices.push({message, opts}),
      fn => setTimeout(fn, 1));
  const timedTerm = {id: "t3"};
  eq("unresponsive request is aborted", await timedIO.sendInput(timedTerm, "x"), false);
  report("timeout pauses typing and releases queue", timedTerm.inputPaused && !timedTerm.inFlight);

  // A slow filesystem gets at most one scan; warnings preserve the preview
  // and disappear after recovery even when the file list has not changed.
  const warning = {hidden: true, textContent: ""};
  let scans = 0, complete;
  const viz = (0, eval)(`(function(api, $, vizOverride, dataStamp, renderStatus){
    let vizRefreshing = false, vizStamp = "same", vizDir = "", vizPinned = null,
        vizActive = null, vizGraphOffer = null;
    const addonInstalled = () => false;` +
    slice("async function refreshViz(){", "/* a project without graphify-out") +
    `; return refreshViz; })`)(
      () => { scans++; return new Promise((resolve, reject) => { complete = {resolve, reject}; }); },
      () => warning, () => "", () => "same", () => {});
  const pendingScan = viz();
  await viz();
  eq("viz scans do not overlap", scans, 1);
  complete.reject(new Error("Interrupted system call"));
  await pendingScan;
  report("viz failure shows persistent warning", !warning.hidden && warning.textContent.includes("Interrupted"));
  const recovered = viz();
  complete.resolve({dir: "/viz", files: []});
  await recovered;
  report("unchanged successful scan clears warning", warning.hidden);

  // Beginners' help: every ? button names a glossary entry, and every tour
  // step points at an element that exists (a renamed id would skip a step)
  const GLOSS = (0, eval)("(" + slice("const GLOSS = {", "document.addEventListener(\"click\", e => {")
    .replace("const GLOSS = ", "").trim().replace(/;$/, "") + ")");
  const glUsed = [...html.matchAll(/data-gl="([a-z]+)"/g)].map(m => m[1]);
  const glMissing = glUsed.filter(k => !GLOSS[k]);
  report("every ? button has a glossary entry", glUsed.length > 5 && !glMissing.length, glMissing.join(", "));
  const tourIds = [...slice("const TOUR = [", "let tourAt").matchAll(/\["#([\w-]+)"/g)].map(m => m[1]);
  const tourMissing = tourIds.filter(id => !html.includes(`id="${id}"`));
  report("every tour step targets an existing element", tourIds.length === 8 && !tourMissing.length, tourMissing.join(", "));

  // 1.5: needs-you states from Live activity events
  {
    const { applySessEvents } = (0, eval)(
      slice('/* ---------- "now doing" per project', "/* The tree is one tab stop") + ";({applySessEvents})");
    const ev = (n, extra) => Object.assign({hook_event_name: n, session_id: "s1", cwd: "/u/p"}, extra || {});
    let S = applySessEvents({}, [ev("UserPromptSubmit"), ev("PermissionRequest", {tool_name: "Bash"})], 1);
    eq("a permission request makes the session wait", S.s1.state + "/" + S.s1.perm + "/" + S.s1.tool, "waiting/true/Bash");
    const S2 = applySessEvents(S, [ev("Notification", {notification_type: "idle_prompt"})], 2);
    eq("an idle reminder does not hide a permission prompt", S2.s1.state, "waiting");
    eq("applySessEvents does not mutate the previous state", S.s1.t, 1);
    const S3 = applySessEvents(S, [ev("PostToolUse", {tool_name: "Read"})], 3);
    eq("a parallel Read finishing does not answer the Bash prompt", S3.s1.state, "waiting");
    S = applySessEvents(S, [ev("PostToolUse", {tool_name: "Bash"})], 3);
    eq("its own tool finishing: working again", S.s1.state, "working");
    S = applySessEvents(S, [ev("Stop")], 4);
    eq("Stop: your turn", S.s1.state + "/" + S.s1.t, "done/4");
    eq("idle while working: your turn", applySessEvents({}, [ev("PreToolUse"), ev("Notification", {notification_type: "idle_prompt"})], 5).s1.state, "done");
    eq("SessionEnd forgets it", JSON.stringify(applySessEvents(S, [ev("SessionEnd")], 6)), "{}");
    const Den = applySessEvents(applySessEvents({}, [ev("PermissionRequest", {tool_name: "Bash"})], 1), [ev("PermissionDenied", {tool_name: "Bash"})], 2);
    eq("a denied prompt ends the wait", Den.s1.state, "working");
    eq("events without a session id are ignored", JSON.stringify(applySessEvents({}, [{hook_event_name: "Stop", cwd: "/u"}], 7)), "{}");
    // real logs: background subagents keep reporting under the parent's id after Stop
    const D = applySessEvents(S, [ev("PreToolUse", {agent_id: "a1", tool_name: "Read"}), ev("SubagentStop", {agent_id: "a1"}),
                                  ev("StopFailure", {agent_id: "a1"})], 8);
    eq("subagent activity after the turn leaves it your turn", D.s1.state, "done");
    const A = applySessEvents({}, [ev("PermissionRequest", {agent_id: "a1", tool_name: "Bash"})], 9);
    eq("a subagent's prompt still needs you, marked as the subagent's", A.s1.state + "/" + A.s1.agent, "waiting/true");
    const W = applySessEvents(A, [ev("Notification", {notification_type: "permission_prompt"})], 10);
    eq("the repeated permission Notification keeps who asked", W.s1.agent + "/" + W.s1.tool, "true/Bash");
  }

  // 1.5: review prompt, retention step, compactions, chat options, MCP names
  {
    const { reviewPrompt } = (0, eval)(slice("const GD = {cwd: null", "async function openChanges") + ";({reviewPrompt})");
    const p = reviewPrompt([{path: "a.py", line: 12, side: "new", code: "  x = 1  ", text: "rename x\nplease"},
                            {path: "b.py", line: 3, side: "old", code: "y".repeat(200), text: "why removed?"}],
                           "uncommitted changes", "/r");
    report("review prompt is one line", !/\n/.test(p), p);
    report("review prompt numbers each comment with file:line", p.includes("(1) a.py:12 [x = 1] rename x please")
           && p.includes("(2) b.py:3 (removed line) [" + "y".repeat(80) + "] why removed?"), p);
    report("review prompt says how many and where", p.startsWith("Code review: 2 comments on the uncommitted changes in /r."), p);

    const { retentionStep } = (0, eval)(slice("const KEEP_DAYS", "async function keepChats") + ";({retentionStep})");
    eq("unset retention is Claude Code's 30 days, not done", [retentionStep(null).ok, /30 days/.test(retentionStep(null).text)].join(), "false,true");
    eq("90 days is still a todo", retentionStep(90).ok, false);
    eq("10 years reads as years", retentionStep(3650).text, "Chats are kept for 10 years");
    eq("400 days reads as days", retentionStep(400).text, "Chats are kept for 400 days");
    report("0 days is said as 0, not as the 30-day default", /after 0 days/.test(retentionStep(0).text));

    const { NAV, isCompaction } = (0, eval)(slice("// a compaction boundary, or the summary", "const isPrompt")
      + slice("const NAV = {", "let VIEW = null;") + ";({NAV, isCompaction})");
    const E = [{kind: "compact"}, {kind: "meta", sub: "summary"}, {kind: "user", text: "go"},
               {kind: "meta", sub: "summary"}, {kind: "assistant"}, {kind: "compact"}];
    eq("a boundary and its summary count as one compaction", E.filter(NAV.compact).length, 3);

    // CHAT_OPTS lifted with lsGet answering `saved` (the stored new-chat options, a JSON string or null)
    const chatOptsWith = saved => (0, eval)("(() => { const lsGet = () => " + JSON.stringify(saved) + ";"
      + slice("const CHAT_OPTS = {", "function chatOptsHtml") + "; return {chatOptsLabel, chatOptsFor}; })()");
    const { chatOptsLabel } = chatOptsWith(null);
    eq("chat options label", chatOptsLabel({model: "sonnet", effort: "high", permission_mode: "plan", worktree: true}),
       "Sonnet · high effort · plan first · worktree");
    eq("no options, no label", chatOptsLabel({}), "");

    const { chatOptsFor } = chatOptsWith(JSON.stringify({model: "opus", worktree: true}));
    eq("a new chat gets the worktree option", JSON.stringify(chatOptsFor({})), '{"model":"opus","worktree":true}');
    eq("a task Ember starts with a prompt never gets a worktree", JSON.stringify(chatOptsFor({prompt: "fix it"})), '{"model":"opus"}');

    const { canAllow } = (0, eval)(slice('// "1" answers Yes only on a permission prompt', "// mcp__playwright__browser_click") + ";({canAllow})");
    const { chatOptsFor: cof2 } = chatOptsWith(JSON.stringify({permission_mode: "bypassPermissions", model: "opus"}));
    eq("a task Ember starts never bypasses permissions", JSON.stringify(cof2({prompt: "review"})), '{"model":"opus"}');
    const { chatOptsFor: cof3 } = chatOptsWith(JSON.stringify({permission_mode: "auto"}));
    eq("nor runs in auto or accept-edits mode", JSON.stringify(cof3({prompt: "review"})), "{}");
    eq("a new chat keeps the chosen mode", JSON.stringify(cof2({})), '{"permission_mode":"bypassPermissions","model":"opus"}');
    report("review prompt drops control characters (no ESC typed into the terminal)",
           !/[\x00-\x1f]/.test(reviewPrompt([{path: "new\ttab\n.txt", line: 1, side: "new", code: "\x1b[31mred\x1b[0m", text: "ok\ttab"}], "x", "/r\n")));
    report("review prompt: the instruction comes before the comments (a cut prompt keeps it)",
           /^Code review: 1 comment on the x in \/r\. Address each one/.test(reviewPrompt([{path: "a", line: 1, side: "new", code: "", text: "t"}], "x", "/r")));
    const bash = {tool: "Bash", brief: "make", open: 1};
    eq("Allow once when the hook and the transcript name the same call", canAllow({perm: true, tool: "Bash", pending: bash}), true);
    eq("never before the request is known", canAllow({perm: true, tool: "Bash"}), false);
    eq("never when they disagree (the transcript's call is not what is asked)", canAllow({perm: true, tool: "Bash", pending: {tool: "Agent"}}), false);
    eq("never on a question, whatever the transcript says", canAllow({perm: true, tool: "AskUserQuestion", pending: {tool: "Agent"}}), false);
    eq("never on a plan approval", canAllow({perm: true, tool: "ExitPlanMode", pending: {tool: "ExitPlanMode"}}), false);
    eq("never on a subagent's prompt", canAllow({perm: true, agent: true, tool: "Bash", pending: bash}), false);
    eq("never while two calls of that tool are open", canAllow({perm: true, tool: "Bash", pending: Object.assign({}, bash, {open: 2})}), false);
    eq("never without a permission event", canAllow({perm: false, tool: "Bash", pending: bash}), false);

    // Allow once only reaches the tab that runs that very session
    const TFS = (0, eval)("(() => { const normPath = p => String(p || ''); let TM = {terms: new Map()};"
      + slice("// a terminal running Claude Code: the only kind", "function tabWaiting")
      + slice("/* The Ember tab running a session.", "function sessTitle")
      + "; return {termForSession, setTabs: l => { TM = {terms: new Map(l.map(t => [t.id, t]))}; }}; })()");
    const tab = (id, sid, extra) => Object.assign({id, sid, cwd: "/p", kind: "claude", dead: false}, extra || {});
    TFS.setTabs([tab("a", "S1"), tab("b", null, {kind: "resume"})]);
    const ex = TFS.termForSession("S1", "/p");
    eq("the tab started with that session id: exact", ex && ex.term.id + "/" + ex.exact, "a/true");
    const fk = TFS.termForSession("S2", "/p");
    eq("an unknown session can be the one fork tab in its folder, never exact", fk && fk.term.id + "/" + fk.exact, "b/false");
    TFS.setTabs([tab("a", "S1")]);
    eq("a tab known to run another session is never it (no Allow into the wrong chat)", TFS.termForSession("S2", "/p"), null);
    TFS.setTabs([tab("b", null), tab("c", null)]);
    eq("two unknown tabs in that folder: no guess", TFS.termForSession("S2", "/p"), null);
    TFS.setTabs([tab("a", "S1", {dead: true}), tab("s", null, {kind: "shell"})]);
    eq("dead tabs and shells never count", TFS.termForSession("S1", "/p"), null);
    TFS.setTabs([tab("x", null, {kind: "codex"}), tab("y", null, {kind: "pi"})]);
    eq("Codex and Pi terminals are never a Claude session's tab (no digit typed into them)", TFS.termForSession("S2", "/p"), null);

    const { gdStep } = (0, eval)(slice("// the next commentable line (hunk headers skipped)", "const gdFirstLine") + ";({gdStep})");
    const L = [{t: "@"}, {t: " "}, {t: "+"}, {t: "@"}, {t: "-"}, {t: " "}];
    eq("first commentable line skips the hunk header", gdStep(L, null, 1), 1);
    eq("last line", gdStep(L, null, -1), 5);
    eq("down skips the next hunk header", gdStep(L, 2, 1), 4);
    eq("up skips it too", gdStep(L, 4, -1), 2);
    eq("stops at the end", gdStep(L, 5, 1), 5);
    eq("page down moves n lines", gdStep(L, 1, 1, 3), 5);
    eq("no lines: no cursor", gdStep([{t: "@"}], null, 1), null);

    const { toolName } = (0, eval)(slice("// mcp__playwright__browser_click", "async function fetchPending") + ";({toolName})");
    eq("MCP tool names read as server · tool", toolName("mcp__playwright__browser_click"), "playwright · browser_click");
    eq("built-in tool names stay", toolName("Bash"), "Bash");
  }

  /* ---------------- 1.5: never type into a terminal showing a prompt ---------------- */
  {
    const TW = (0, eval)("(() => { const normPath = p => String(p || ''); let EV = {sess: {}};"
      + slice("/* A Claude tab showing a permission prompt", "const WAITING_MSG")
      + "; return {tabWaiting, set: s => { EV = {sess: s}; }}; })()");
    TW.set({S1: {state: "waiting", cwd: "/p"}, S2: {state: "working", cwd: "/q"}});
    eq("a tab whose session waits", TW.tabWaiting({kind: "claude", sid: "S1", cwd: "/p"}), true);
    eq("a tab whose session works", TW.tabWaiting({kind: "claude", sid: "S2", cwd: "/q"}), false);
    eq("a fork tab in a folder where a session waits", TW.tabWaiting({kind: "resume", sid: null, cwd: "/p"}), true);
    eq("a shell never", TW.tabWaiting({kind: "shell", cwd: "/p"}), false);
  }

  /* desk · p6c */
  {
    const F = (0, eval)("(() => {" + slice("// modelFit: the twin of server.py", "const LMX = {")
      + "; return {modelFit, fitText, fitBadge, lmSizes, lmGB, FIT_SHARE, TIGHT_SHARE, FIT_HEADROOM}; })()");
    const G = 1024 ** 3, mem = 32 * G;
    eq("gemma-4-12b fits well on 32 GB", F.modelFit(6773464929, mem), "fits");
    eq("gpt-oss-20b fits well on 32 GB", F.modelFit(12110000000, mem), "fits");
    eq("a 30B coder is tight on 32 GB", F.modelFit(17190000000, mem), "tight");
    eq("gpt-oss-120b is too big on 32 GB", F.modelFit(63390000000, mem), "too big");
    eq("the fits edge: 14 GB", F.modelFit(14 * G, mem) + "|" + F.modelFit(14 * G + 1, mem), "fits|tight");
    eq("unknown size or memory: no verdict", F.modelFit(null, mem) === null && F.modelFit(G, null) === null, true);
    // the twin keeps server.py's thresholds
    const py = fs.readFileSync(path.join(ROOT, "server.py"), "utf8");
    const pyv = k => { const m = new RegExp("^" + k + " = (.+)$", "m").exec(py); return m ? (0, eval)(m[1]) : NaN; };
    eq("model_fit thresholds match server.py", [F.FIT_SHARE, F.TIGHT_SHARE, F.FIT_HEADROOM].join(),
       [pyv("FIT_SHARE"), pyv("TIGHT_SHARE"), pyv("FIT_HEADROOM")].join());
    F.lmSizes([{runtime: "lmstudio", id: "qwen/qwen3-coder-30b", size_bytes: 17190000000},
               {runtime: "ollama", id: "qwen2.5:0.5b", size_bytes: 397821319}], mem);
    eq("a picker label gets shape and word", F.fitText("lmstudio/qwen/qwen3-coder-30b"), " · ◆ tight");
    eq("Ollama models too", F.fitText("ollama/qwen2.5:0.5b"), " · ✓ fits well");
    eq("a hosted model gets nothing", F.fitText("openai/gpt-5"), "");
    eq("the badge has a class for its glyph", F.fitBadge(63390000000, mem), '<span class="lmfit big">too big</span>');
    eq("sizes read in GB", F.lmGB(6773464929) + "|" + F.lmGB(32 * G), "6.3 GB|32 GB");
  }

  /* desk · p5 */
  {
    // Tasks › Files re-parents the Workspace pane's explorer and Output folder instead of copying them
    report("p5: Files is a task screen holding the pane's own #filesview and #vizview",
           html.includes('<section id="scr-files"') && html.includes('SCREENS.push("files")')
           && (html.match(/id="filesview"/g) || []).length === 1 && (html.match(/id="vizview"/g) || []).length === 1);
    report("p5: Runs draws its lanes and keeps the ids its tests use",
           ["acLanes", "acList", "acDetail", "acExport", "acCompare", "acClaim"].every(id => html.includes(`id="${id}"`)));
  }

  /* desk · merge: the stylesheet's braces balance (a lost "}" after a merge put every later rule
     inside a media query, 2026-11-27) */
  {
    const css = html.slice(html.indexOf("<style>") + 7, html.indexOf("\n</style>")).replace(/\/\*[\s\S]*?\*\//g, "");
    report("the stylesheet's braces balance", (css.match(/{/g) || []).length === (css.match(/}/g) || []).length);
  }

  /* desk · p4 */
  {
    // Tasks › Changes: which group of the file list a changed path goes in
    const { chgKind } = (0, eval)(slice("// pure (tests/test_frontend.js lifts it): which group", "// an output in the centre of Changes")
      .replace(/^[^\n]*\n/, "") + ";({chgKind})");
    eq("a script is code", chgKind("R/02_build_panel.R"), "code");
    eq("a figure is an output", chgKind("figures/event_study.png"), "output");
    eq("a PDF is an output; a deck stays a file (its diff offers Preview as text and Output review)", chgKind("paper/main.pdf") + chgKind("talk.PPTX"), "outputcode");
    eq("the live plan is the plan", chgKind(".claude/plan.md"), "plan");
    eq("Ember's own review copies are not outputs", chgKind(".review/fig.png.reviewed.png"), "code");
    eq("a plan-like name elsewhere is code", chgKind("docs/planning.md"), "code");
  }

  /* desk · p3: the conversation's washes are checked with the other theme contrasts, above */

  console.log(fails ? `\n${fails} failed` : `\nall passed`);
  process.exit(fails ? 1 : 0);
})();

