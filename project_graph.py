"""Build Ember's file dependency graph without running project code."""

import argparse
import ast
import json
import os
import posixpath
import re
import stat
import shutil
import subprocess
import time
from collections import Counter, OrderedDict, defaultdict
from itertools import islice
from threading import Lock, Timer
from urllib.parse import unquote, urlsplit


_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", "dist", "build", ".next", "graphify-out",
}
_IMAGES = {".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp", ".eps", ".ico", ".tif", ".tiff"}
_OUTPUTS = _IMAGES | {".pdf", ".pptx", ".xlsx"}
_DATA = {".csv", ".parquet", ".rds", ".dta"}
_BINARY = _OUTPUTS | _DATA | {".docx"}
_JS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_PROSE = {".md", ".markdown", ".qmd", ".rmd", ".html", ".htm", ".rst", ".txt"}
_LANG = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript",
    ".mjs": "javascript", ".cjs": "javascript", ".ts": "typescript",
    ".tsx": "typescript", ".r": "r", ".qmd": "quarto", ".rmd": "quarto",
    ".md": "markdown", ".markdown": "markdown", ".tex": "latex",
    ".do": "stata", ".ado": "stata", ".dta": "stata", ".css": "css",
    ".scss": "css", ".html": "html", ".htm": "html", ".json": "json",
}
_PARSE_SUFFIXES = set(_JS) | _PROSE | {".py", ".r", ".do", ".ado", ".tex", ".css", ".scss"}
# folders whose documents mention every file (logs, reports): no "documents" edges from them
_NOISY_DOCS = {"session_logs", "quality_reports", ".claude", "logs"}
_PARSE_CACHE = OrderedDict()
_CACHE_LOCK = Lock()
_CACHE_SIZE = 12_000


def _suffix(path):
    """Return the lowercase suffix of a project path."""
    return posixpath.splitext(path)[1].lower()


def _relative(path):
    """Normalize a path without accepting absolute paths or escapes above root."""
    path = os.fspath(path).replace(os.sep, "/")
    if not path or "\x00" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return None
    path = posixpath.normpath(path)
    if path in {".", ".."} or path.startswith("../"):
        return None
    return path


def _walk(root):
    """List candidates in a plain folder, pruning generated directories."""
    for directory, children, files in os.walk(root):
        parent = os.path.relpath(directory, root).replace(os.sep, "/")
        children[:] = [
            name for name in children
            if name not in _SKIP_DIRS and (parent, name) != (".claude", "worktrees")
        ]
        prefix = "" if parent == "." else parent + "/"
        for name in files:
            if name != ".git" and ".bak" not in name:
                yield prefix + name


# The same hardening as server.py's git_out (GIT_SAFE_CONFIG): a repository's own .git/config
# must not run anything (core.fsmonitor) or fetch (protocol, lazy fetch) when Ember indexes it.
GIT_SAFE_CONFIG = ("-c", "core.fsmonitor=false", "-c", "protocol.allow=never")
GIT_PATH = None             # server.py sets its login-shell PATH here; None = this process's PATH


def _listed_files(root, cap=None):
    """Use Git's tracked and unignored files, with a plain-folder fallback; at most `cap` of them,
    read as they come (a home folder can hold millions: never list them all to keep 4,000)."""
    git = shutil.which("git", path=GIT_PATH)
    walk = lambda: set(islice(_walk(root), cap))
    if not git:
        return walk()
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}   # CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(
            [git, *GIT_SAFE_CONFIG, "-C", root, "ls-files", "-z", "-co", "--exclude-standard"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            env=dict(os.environ, GIT_NO_LAZY_FETCH="1"), **kw,
        )
    except OSError:
        return walk()
    timer = Timer(10, proc.kill)            # as the old timeout=10
    timer.start()
    out, rest, full = set(), b"", False
    try:
        for chunk in iter(lambda: proc.stdout.read(65536), b""):
            *paths, rest = (rest + chunk).split(b"\0")
            out.update(os.fsdecode(p) for p in paths if p)
            if cap is not None and len(out) >= cap:
                full = True
                break
    finally:
        timer.cancel()
        if full:
            proc.kill()
        proc.stdout.close()
        proc.wait()
    if not full and proc.returncode != 0:   # not a repository (or killed): the plain walk
        return walk()
    if rest and not full:
        out.add(os.fsdecode(rest))
    return out


def _index_files(root, changed, limit):
    """Collect regular files and deleted changes, reserving room for changed paths."""
    listed = _listed_files(root, limit + len(changed) + 1)   # one more: "truncated" is seen
    files = {}
    directories = {"": True}

    def local_directory(path):
        """Check each ancestor once, including Git paths through replaced directories."""
        pending = []
        while path not in directories:
            pending.append(path)
            path = posixpath.dirname(path)
        local = directories[path]
        for directory in reversed(pending):
            if local:
                try:
                    local = stat.S_ISDIR(os.lstat(os.path.join(root, directory)).st_mode)
                except FileNotFoundError:
                    # A deleted change may have lost its parent directory as well.
                    pass
                except OSError:
                    local = False
            directories[directory] = local
        return local

    for path in sorted(changed) + sorted(listed.difference(changed)):
        if not local_directory(posixpath.dirname(path)):
            continue
        try:
            info = os.lstat(os.path.join(root, path))
        except FileNotFoundError:
            if path not in changed:
                continue
            info = None
        except OSError:
            continue
        if info is not None and (path not in listed or not stat.S_ISREG(info.st_mode)):
            continue
        if len(files) >= limit:
            return files, True
        files[path] = info
    return files, False


_QUOTED = r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*')"""
_PY_CALLS = {
    "savefig": ("fname", "filename"), "to_csv": ("path_or_buf",),
    "to_parquet": ("path",), "to_excel": ("excel_writer",),
}
_PY_HINTS = ("savefig(", "to_csv(", "to_parquet(", "to_excel(", "open(")
_PY_LINE_MAX = 500          # a longer line is not an import or an output call worth parsing


def _python_snippets(source):
    """Statements worth parsing from a file ast cannot read (a partial read, a syntax error):
    imports (with a parenthesised name list over several lines) and lines that call an output
    function. Line by line with string tests, so hostile content stays linear."""
    lines = source.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if len(line) > _PY_LINE_MAX:
            continue
        if line.startswith(("from ", "import ")):
            if line.startswith("from ") and line.rstrip().endswith("("):
                block = [line]
                while i < len(lines) and len(block) < 50:
                    block.append(lines[i].strip())
                    i += 1
                    if ")" in block[-1]:
                        break
                yield "\n".join(block)
            else:
                yield line.split(";", 1)[0]
        elif any(hint in line for hint in _PY_HINTS):
            yield line
_PY_SCRIPT = re.compile(r"""(?m)^\s*if\s+__name__\s*==\s*['"]__main__['"]\s*:""")


def _python_tree(source):
    """Yield AST nodes, recovering complete statements from a partial read."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, RecursionError):
        for snippet in _python_snippets(source):
            try:
                tree = ast.parse(snippet)
            except (SyntaxError, RecursionError):
                continue
            yield from ast.walk(tree)
    else:
        yield from ast.walk(tree)


def _python_argument(call, position, names):
    """Read a literal string supplied as a positional or keyword argument."""
    value = next((item.value for item in call.keywords if item.arg in names), None)
    if value is None and position < len(call.args):
        value = call.args[position]
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    return None


def _python_refs(source):
    """Extract Python imports and common literal output arguments."""
    for node in _python_tree(source):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield "imports", "python", (0, alias.name, ())
        elif isinstance(node, ast.ImportFrom):
            yield "imports", "python", (
                node.level, node.module, tuple(item.name for item in node.names),
            )
        elif isinstance(node, ast.Call):
            function = node.func
            name = getattr(function, "id", getattr(function, "attr", None))
            if name in _PY_CALLS:
                target = _python_argument(node, 0, _PY_CALLS[name])
            elif name == "open" and (_python_argument(node, 1, ("mode",)) or "").startswith("w"):
                target = _python_argument(node, 0, ("file",))
            else:
                continue
            if target:
                yield "produces", "literal", target


_JS_BINDING = r"[\w$]+"
_JS_CLAUSE = (
    r"(?:\{[^{}]*\}|\*\s+as\s+" + _JS_BINDING + r"|"
    + _JS_BINDING + r"(?:\s*,\s*(?:\{[^{}]*\}|\*\s+as\s+" + _JS_BINDING + r"))?)"
)
_JS_IMPORT = re.compile(
    rf"\b(?:import\b\s*(?:(?P<bindings>(?:type\s+)?{_JS_CLAUSE})\s*\bfrom\s*)?"
    rf"|export\b\s*(?:type\s+)?(?:\{{[^{{}}]*\}}|\*(?:\s+as\s+{_JS_BINDING})?)\s*\bfrom\s*"
    rf"|(?:import|require)\s*\(\s*)(?P<target>{_QUOTED})"
)
_JS_TAG = re.compile(r"<([A-Z][\w$]*)(?=[\s./>])")


def _jsx_bindings(clause):
    """Yield local JSX binding names from default, named and namespace imports."""
    if not clause or re.match(r"type\s", clause):
        return
    for binding in clause.replace("{", "").replace("}", "").split(","):
        words = binding.split()
        if words and words[0] != "type":
            yield words[-1]


def _js_refs(source, jsx):
    """Extract JS and TS imports and JSX component references."""
    tags = set(_JS_TAG.findall(source)) if jsx else set()
    for match in _JS_IMPORT.finditer(source):
        target = match["target"][1:-1]
        yield "imports", "js", target
        if tags.intersection(_jsx_bindings(match["bindings"])):
            yield "renders", "js", target


# R calls that write or read a file: name -> (path position, path argument names, names that
# may come before the path). (object, path) writers take the path second.
_R_OUTPUTS = {
    "ggsave": (0, ("filename",), ()), "save_kable": (1, ("file",), ("x",)),
    "fwrite": (1, ("file",), ("x",)), "write_csv": (1, ("file", "path"), ("x",)),
    "write.csv": (1, ("file",), ("x",)), "write_rds": (1, ("file", "path"), ("x",)),
    "saveRDS": (1, ("file",), ("object",)), "write_dta": (1, ("path",), ("data",)),
    "write.xlsx": (1, ("file",), ("x",)), "write_xlsx": (1, ("path",), ("x",)),
    "gtsave": (1, ("filename",), ("data",)), "writeLines": (1, ("con",), ("text",)),
    "sink": (0, ("file",), ()), "pdf": (0, ("file",), ()), "png": (0, ("filename",), ()),
    "svg": (0, ("filename",), ()), "cairo_pdf": (0, ("filename",), ()), "jpeg": (0, ("filename",), ()),
    "tiff": (0, ("filename",), ()), "tikz": (0, ("file",), ()),
    "etable": (None, ("file",), ()), "modelsummary": (None, ("output",), ()),
}
_R_INPUTS = {
    "readRDS": (0, ("file",), ()), "read_rds": (0, ("file",), ()), "read_csv": (0, ("file",), ()),
    "read.csv": (0, ("file",), ()), "fread": (0, ("file", "input"), ()), "read_dta": (0, ("file",), ()),
    "read_excel": (0, ("path",), ()), "load": (0, ("file",), ()), "st_read": (0, ("dsn",), ()),
    "read_parquet": (0, ("file",), ()),
}
_R_CALLS = "|".join(map(re.escape, sorted((*_R_OUTPUTS, *_R_INPUTS, "source", "here", "file.path"),
                                          key=len, reverse=True)))
_R_SCAN = re.compile(
    rf"(?P<comment>\#[^\r\n]*)|(?P<string>{_QUOTED})|"
    rf"(?<![\w.:])(?:[\w.]+::)?(?P<call>{_R_CALLS})\s*\("
)
_R_TOKENS = re.compile(rf"{_QUOTED}|\#[^\r\n]*|[][{{}}(),]")
_R_NAMED = re.compile(r"\s*([\w.]+)\s*=(?!=)\s*")
_R_STRING = re.compile(_QUOTED)
_R_CALL = re.compile(r"(?:[\w.]+::)?([\w.]+)\s*\(")
_R_NAME = re.compile(r"[A-Za-z.][\w.]*")
_R_ASSIGN = re.compile(r"(?m)^[ \t]*([A-Za-z.][\w.]*)[ \t]*(?:<<?-|=(?!=))[ \t]*")
_R_GLUE = re.compile(r"\{([^{}]+)\}")


_R_CALL_SPAN = 20_000       # an R call longer than this is given up (an unclosed call must not scan to the end)
_R_FILE_TOKENS = 400_000    # tokens one file may cost in all: thousands of unclosed calls stay linear


def _r_arguments(source, start, budget=None):
    """Find argument ranges inside an R call, accounting for nested expressions.
    budget: a one-item list of tokens left for this file, shared by every call."""
    depth = 0
    arguments = []
    limit = start + _R_CALL_SPAN
    for token in _R_TOKENS.finditer(source, start, min(len(source), limit)):
        if budget is not None:
            budget[0] -= 1
            if budget[0] < 0:
                return []
        value = token[0]
        if value in ("(", "[", "{"):
            depth += 1
        elif depth and value in (")", "]", "}"):
            depth -= 1
        elif not depth and value in (")", ","):
            arguments.append((start, token.start()))
            if value == ")":
                return arguments
            start = token.end()
    return []


def _r_argument(source, arguments, position, names, preceding=()):
    """Locate a named or positional R argument."""
    positional = []
    for start, end in arguments:
        match = _R_NAMED.match(source, start, end)
        if not match:
            positional.append((start, end))
        elif match[1] in names:
            return match.end(), end
        elif position is not None and match[1] in preceding:
            position -= 1
    if position is not None and 0 <= position < len(positional):
        return positional[position]
    return None


def _r_assignments(source, budget=None):
    """Variables assigned in an R file: name -> its expression (the last assignment wins).
    ponytail: not flow-sensitive; a variable reassigned in branches keeps its last text."""
    env = {}
    for match in _R_ASSIGN.finditer(source):
        start = match.end()
        call = _R_CALL.match(source, start)
        if call:                                # the whole call, over several lines if need be
            arguments = _r_arguments(source, call.end(), budget)
            end = arguments[-1][1] + 1 if arguments else source.find("\n", start)
        else:
            end = source.find("\n", start)
        env[match[1]] = source[start:end if end >= 0 else len(source)].strip()
    return env


def _r_value(text, env, depth=0):
    """The path an R expression builds, as ("full", path) or ("suffix", known end), or None.
    Literals, here()/file.path() (parts joined with "/"), paste0()/paste(sep="")/glue(), and
    variables from the same file (up to 4 levels)."""
    text = text.strip()
    if not text or depth > 4:
        return None
    if _R_STRING.fullmatch(text):
        return "full", text[1:-1]
    if _R_NAME.fullmatch(text):
        return _r_value(env[text], env, depth + 1) if text in env else None
    call = _R_CALL.match(text)
    if not call or not text.endswith(")"):
        return None
    name = call[1]
    arguments = _r_arguments(text, call.end())
    if not arguments or arguments[-1][1] != len(text) - 1:
        return None
    named = {}
    parts = []
    for start, end in arguments:
        m = _R_NAMED.match(text, start, end)
        if m:
            named[m[1]] = text[m.end():end]
        else:
            parts.append(text[start:end])
    if name in ("here", "file.path", "i_am"):
        sep = "/"
    elif name == "paste0":
        sep = ""
    elif name == "paste":
        s = named.get("sep")
        if s is None or not _R_STRING.fullmatch(s.strip()):
            return None
        sep = s.strip()[1:-1]
    elif name == "glue" and len(parts) == 1 and _R_STRING.fullmatch(parts[0].strip()):
        return _r_glue(parts[0].strip()[1:-1], env, depth)
    else:
        return None
    return _r_join([_r_value(part, env, depth + 1) for part in parts], sep)


def _r_glue(template, env, depth):
    pieces = []
    last = 0
    for m in _R_GLUE.finditer(template):
        pieces.append(("full", template[last:m.start()]))
        pieces.append(_r_value(m[1], env, depth + 1))
        last = m.end()
    pieces.append(("full", template[last:]))
    return _r_join(pieces, "")


def _r_join(values, sep):
    """Join part values; an unknown part keeps only what follows it (a suffix)."""
    known, partial = [], False
    for value in values:
        if value is None:
            known, partial = [], True
            continue
        kind, text = value
        if kind == "suffix":
            known, partial = [text], True
        else:
            known.append(text)
    if not known:
        return None
    joined = sep.join(known)
    if sep == "/":
        joined = posixpath.normpath(joined) if not partial else joined.strip("/")
    return ("suffix", joined.lstrip("/")) if partial else ("full", joined)


def _r_path(source, bounds, env=None):
    """The path an R argument builds (see _r_value), or None."""
    if bounds is None:
        return None
    return _r_value(source[bounds[0]:bounds[1]], env or {})


def _r_refs(source):
    """Recognize R sources, file writes and reads, and literal file dependencies."""
    budget = [_R_FILE_TOKENS]
    env = _r_assignments(source, budget)
    covered = set()
    for match in _R_SCAN.finditer(source):
        if match.start() in covered or match["comment"]:
            continue
        if match["string"]:
            yield "uses", "literal", match[0][1:-1]
            continue
        name = match["call"]
        arguments = _r_arguments(source, match.end(), budget)
        if name in {"here", "file.path"}:
            bounds = (match.start(), arguments[-1][1] + 1) if arguments else None
            rel = "uses"
        else:
            if name == "source":
                position, names, preceding, rel = 0, ("file",), (), "sources"
            elif name in _R_OUTPUTS:
                (position, names, preceding), rel = _R_OUTPUTS[name], "produces"
            else:
                (position, names, preceding), rel = _R_INPUTS[name], "uses"
            bounds = _r_argument(source, arguments, position, names, preceding)
        value = _r_path(source, bounds, env)
        if not value:
            continue
        covered.update(token.start() for token in _R_SCAN.finditer(source, *bounds))
        kind, target = value
        if name == "ggsave" and kind == "full":
            directory = _r_argument(source, arguments, None, ("path",))
            parent = _r_path(source, directory, env)
            if parent and parent[0] == "full":
                target = posixpath.join(parent[1], target)
                covered.update(token.start() for token in _R_SCAN.finditer(source, *directory))
        if kind == "full":
            yield rel, "literal", target
        elif "." in posixpath.basename(target):           # a known end with an extension
            yield rel, "suffix", target


_STATA_CALL = re.compile(
    r"^\s*(?:(?:capture|cap|quietly|qui|noisily|noi)\s+)*"
    r"(?:(do|run|include|use|save|graph\s+export)\s+|"
    r"esttab\s+[^\r\n]*?\busing\s+)"
    rf"({_QUOTED}|[^\s,]+)", re.MULTILINE | re.IGNORECASE,
)
_TEX_COMMAND = re.compile(
    r"\\(input|include|includegraphics|addbibresource|bibliography)\*?"
    r"\s*(?:\[[^\]]*\]\s*)?\{([^{}]+)\}"
)
_MD_TARGET = r"""(?:<([^>\n]+)>|((?:[^\s()]|\([^()\n]*\))+))"""
_MD_LINK = re.compile(
    rf"!?\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]\(\s*{_MD_TARGET}(?:[ \t]+{_QUOTED})?\s*\)"
    rf"|^[ \t]{{0,3}}\[[^\[\]\n]+\]:[ \t]*{_MD_TARGET}", re.MULTILINE,
)
_HTML_LINK = re.compile(rf"(?<![\w:-])(?:src|href)\s*=\s*({_QUOTED}|[^\s>]+)", re.IGNORECASE)
_DOC_WORD = re.compile(r"`([^`\n]+)`|(?<![\w./:@%+-])([\w./@%+-]+)")
_CSS_TARGET = rf"({_QUOTED}|[^\s)]{{1,1000}})"     # bounded: a run of unclosed url( stays linear
_CSS_LINK = re.compile(
    rf"@import\s+(?:url\(\s*{_CSS_TARGET}\s*\)|({_QUOTED}))|url\(\s*{_CSS_TARGET}\s*\)",
    re.IGNORECASE,
)


def _strip_quote(value):
    """Remove matching quote delimiters from a literal."""
    if value[:1] in {"'", '"'} and value[:1] == value[-1:]:
        return value[1:-1]
    return value


def _stata_refs(source):
    """Extract Stata command paths and their conventional extensions."""
    for command, path in _STATA_CALL.findall(source):
        command = command.lower()
        path = _strip_quote(path)
        if command in {"do", "run", "include"}:
            yield "includes", "literal", (path, ".do")
        elif command == "use":
            yield "uses", "literal", (path, ".dta")
        elif command == "save":
            yield "produces", "literal", (path, ".dta")
        else:
            yield "produces", "literal", path


def _latex_refs(source):
    """Extract TeX inputs, graphics and bibliography references."""
    source = re.sub(r"(?<!\\)%[^\n]*", "", source)
    for command, paths in _TEX_COMMAND.findall(source):
        if command in {"input", "include"}:
            yield "includes", "literal", (paths.strip(), ".tex")
        elif command == "includegraphics":
            yield "uses", "literal", (paths.strip(), ".png", ".pdf", ".jpg", ".eps")
        else:
            for path in paths.split(","):
                yield "uses", "literal", (path.strip(), ".bib")


def _doc_refs(source, markdown):
    """Extract links and file mentions from document text."""
    if markdown:
        for match in _MD_LINK.finditer(source):
            yield "references", "url", next(value for value in match.groups() if value)
        source = _MD_LINK.sub("", source)
    for target in _HTML_LINK.findall(source):
        yield "references", "url", _strip_quote(target)
    source = _HTML_LINK.sub("", source)
    for code, word in _DOC_WORD.findall(source):
        if code:
            yield "documents", "mention", code.strip()
        elif word:
            yield "documents", "path", word


def _css_refs(source):
    """Extract CSS imports and URL dependencies."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    for imported_url, imported_path, url in _CSS_LINK.findall(source):
        if url:
            yield "uses", "url", _strip_quote(url)
        else:
            yield "imports", "url", _strip_quote(imported_url or imported_path)


def _parse(source, suffix):
    """Select the relevant parsers for a file extension."""
    if suffix == ".py":
        yield from _python_refs(source)
    elif suffix in _JS:
        yield from _js_refs(source, suffix in {".jsx", ".tsx"})
    elif suffix in {".do", ".ado"}:
        yield from _stata_refs(source)
    elif suffix == ".tex":
        yield from _latex_refs(source)
    elif suffix in {".css", ".scss"}:
        yield from _css_refs(source)
    if suffix in {".r", ".rmd", ".qmd"}:
        yield from _r_refs(source)
    if suffix in _PROSE:
        yield from _doc_refs(source, suffix not in {".html", ".htm"})


def _parsed_file(path, suffix, info, max_bytes):
    """Read and memoize bounded parses by absolute path, mtime and size."""
    if info is None or suffix in _BINARY or suffix not in _PARSE_SUFFIXES or max_bytes == 0:
        return (), False
    key = (path, info.st_mtime_ns, info.st_size)
    limit = min(info.st_size, max_bytes)
    with _CACHE_LOCK:
        cached = _PARSE_CACHE.get(key)
        if cached is not None and cached[0] == limit:
            _PARSE_CACHE.move_to_end(key)
            return cached[1:]
    try:
        with open(path, "rb") as file:
            source = file.read(limit).decode("utf-8-sig", errors="replace")
    except OSError:
        return (), False
    script = suffix == ".py" and (source.startswith("#!") or bool(_PY_SCRIPT.search(source)))
    references = tuple(dict.fromkeys(_parse(source, suffix)))
    with _CACHE_LOCK:
        _PARSE_CACHE[key] = (limit, references, script)
        _PARSE_CACHE.move_to_end(key)
        if len(_PARSE_CACHE) > _CACHE_SIZE:
            _PARSE_CACHE.popitem(last=False)
    return references, script


def _test_path(path):
    """Identify tests by directory, filename or test/spec suffix."""
    parts = path.split("/")
    name = parts[-1].lower()
    return (
        any(part.lower() in {"tests", "test", "__tests__"} for part in parts[:-1])
        or bool(re.search(r"^(?:test_.*\.py|test-.*\.r)$|_test\.py$|\.(?:test|spec)\.", name))
    )


def _named_tests(path, modules):
    """Find a conventional implementation filename when the match is unique."""
    name, suffix = posixpath.splitext(posixpath.basename(path))
    suffix = suffix.lower()
    if suffix == ".py" and name.startswith("test_"):
        candidates = modules.get((name[5:], ".py"), ())
    elif suffix == ".py" and name.endswith("_test"):
        candidates = modules.get((name[:-5], ".py"), ())
    elif suffix == ".r" and name.startswith("test-"):
        candidates = modules.get((name[5:], ".r"), ())
    elif suffix in _JS and name.endswith((".test", ".spec")):
        stem = name.rsplit(".", 1)[0]
        extensions = {
            ".js": (".js", ".jsx"), ".jsx": (".js", ".jsx"),
            ".ts": (".ts", ".tsx"), ".tsx": (".ts", ".tsx"),
        }.get(suffix, (suffix,))
        candidates = [item for ext in extensions for item in modules.get((stem, ext), ())]
    else:
        return ()
    return candidates if len(candidates) == 1 else ()


def _resolve_path(path, parents, files, suffixes=(), indexes=(), exact=True):
    """Resolve a path against candidate directories using indexed paths only."""
    if not path or path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return None
    for parent in parents:
        base = _relative(posixpath.join(parent, path))
        if base is None:
            continue
        if exact and base in files:
            return base
        for suffix in suffixes:
            if base + suffix in files:
                return base + suffix
        for index in indexes:
            child = base + "/" + index
            if child in files:
                return child
    return None


def _python_targets(value, parent, files):
    """Resolve absolute and explicit relative Python module names."""
    level, module, names = value
    if level:
        parts = parent.split("/") if parent else []
        if level > len(parts) + 1:
            return
        parents = ("/".join(parts[:len(parts) - level + 1]),)
    else:
        parents = (parent, "", "src")
    if module:
        root = module.replace(".", "/")
        target = _resolve_path(root, parents, files, (".py",), ("__init__.py",), exact=False)
        if target:
            yield target
            return
    else:
        root = ""
    for name in names:
        if name != "*":
            target = _resolve_path(posixpath.join(root, name), parents, files,
                                   (".py",), ("__init__.py",), exact=False)
            if target:
                yield target


def _targets(mode, value, parent, files, basenames):
    """Resolve a parser's reference to zero or more graph nodes."""
    if mode == "python":
        yield from _python_targets(value, parent, files)
        return
    if mode == "path":
        if value.startswith("./"):
            value = value[2:]
        if value in files:
            yield value
        elif value.endswith(".") and value.rstrip(".") in files:
            yield value.rstrip(".")
        return
    if mode == "suffix":                        # an R path whose start is unknown: its unique ending
        name = posixpath.basename(value)
        hits = [p for p in basenames.get(name, ()) if ("/" + p).endswith("/" + value)]
        if len(hits) == 1:
            yield hits[0]
        return
    if mode == "mention":
        exact = _relative(value)
        if exact in files:
            yield exact
        elif "/" not in value and len(basenames.get(value, ())) == 1:
            yield basenames[value][0]
        return
    parents = (parent, "") if parent else ("",)
    if mode == "js":
        if value.startswith("@/"):
            value, parents = "src/" + value[2:], ("",)
        elif value.startswith("node:"):
            return
        target = _resolve_path(value, parents, files, _JS, tuple("index" + ext for ext in _JS))
    elif mode == "url":
        if value.startswith(("#", "/", "\\")):
            return
        try:
            url = urlsplit(value)
        except ValueError:
            return
        if url.scheme or url.netloc:
            return
        target = _resolve_path(unquote(url.path), parents, files)
    else:
        if isinstance(value, tuple):
            path, *suffixes = value
        else:
            path, suffixes = value, ()
        target = _resolve_path(path, parents, files, suffixes)
    if target:
        yield target


def _kind(path, test, produced, script):
    """Classify a project file, using its location and resolved output edges."""
    parts = path.split("/")
    name = parts[-1]
    suffix = _suffix(name)
    stem = posixpath.splitext(name)[0]
    directories = {part.lower() for part in parts[:-1]}
    if test:
        return "test"
    if (name in {"main.py", "__main__.py", "server.py", "app.py", "main.R", "master.do", "main.tex"}
            or stem == "App" or (stem == "index" and parts[:-1] in ([], ["src"]))):
        return "entry"
    if suffix in {".jsx", ".tsx"} and (stem[:1].isupper() or "components" in directories):
        return "component"
    if directories & {"lib", "utils", "helpers"}:
        return "utility"
    if suffix in {".md", ".markdown", ".rst", ".txt", ".tex", ".docx", ".qmd", ".rmd"}:
        return "document"
    if suffix in _OUTPUTS and (
        produced or directories & {"figures", "tables"}
        or any(part.startswith("output") for part in directories)
    ):
        return "output"
    if suffix in _DATA or (suffix == ".json" and "data" in directories):
        return "data"
    if suffix in {".css", ".scss"}:
        return "style"
    if suffix in {".toml", ".yaml", ".yml", ".ini", ".cfg", ".json"}:
        return "config"
    if suffix in {".r", ".do", ".ado", ".sh"} or (suffix == ".py" and (script or not stem.isidentifier())):
        return "script"
    if suffix == ".py" or suffix in _JS:
        return "module"
    return "other"


def _edges(root, files, tests, max_bytes):
    """Build the project edges before applying any view filter."""
    basenames = defaultdict(list)
    modules = defaultdict(list)
    for path in files:
        name = posixpath.basename(path)
        basenames[name].append(path)
        if path not in tests:
            stem, suffix = posixpath.splitext(name)
            modules[stem, suffix.lower()].append(path)

    edges = set()
    scripts = set()
    for path, info in files.items():
        parent = posixpath.dirname(path)
        references, script = _parsed_file(os.path.join(root, path), _suffix(path), info, max_bytes)
        if script:
            scripts.add(path)
        noisy = path.split("/", 1)[0] in _NOISY_DOCS or "/logs/" in "/" + path
        for rel, mode, reference in references:
            if rel == "documents" and noisy:
                continue
            if path in tests and rel in {"imports", "sources"}:
                rel = "tests"
            for target in _targets(mode, reference, parent, files, basenames):
                if path != target:
                    edges.add((path, target, rel))
        if path in tests:
            for target in _named_tests(path, modules):
                edges.add((path, target, "tests"))
    return edges, scripts


def _neighbourhood(paths, edges):
    """Return the seed paths and their immediate neighbours in either direction."""
    neighbours = set(paths)
    for source, target, _ in edges:
        if source in paths or target in paths:
            neighbours.update((source, target))
    return neighbours


def _populate(graph, nodes, edges):
    """Populate an induced graph and count its visible degrees and edges."""
    degree = Counter()
    for source, target, rel in edges:
        if source in nodes and target in nodes:
            graph["edges"].append({"from": source, "to": target, "rel": rel})
            degree.update((source, target))
    graph["nodes"] = [dict(nodes[path], degree=degree[path]) for path in sorted(nodes)]
    graph["counts"] = {"files": len(nodes), "edges": len(graph["edges"])}
    return graph


def build_graph(root, changed=None, scope="project", max_files=4000, max_bytes=400_000) -> dict:
    """Index a project folder or show its changed files, neighbours and linked tests."""
    if scope not in {"project", "task"}:
        raise ValueError("scope must be 'project' or 'task'")
    root = os.path.realpath(root)
    changes = {}
    for path, counts in (changed or {}).items():
        relative = _relative(path)
        if relative:
            changes[relative] = counts
    graph = {
        "root": root, "scope": scope, "indexed": time.time(), "nodes": [], "edges": [],
        "truncated": False, "counts": {"files": 0, "edges": 0},
    }
    if scope == "task" and not changes:
        return dict(graph, note="no changed files")

    files, graph["truncated"] = _index_files(root, changes, max(0, max_files))
    tests = {path for path in files if _test_path(path)}
    edges, scripts = _edges(root, files, tests, max(0, max_bytes))
    outputs = {target for _, target, rel in edges if rel == "produces"}
    visible = set(files)
    if scope == "task":
        immediate = _neighbourhood(changes, edges)
        linked_tests = {source for source, target, rel in edges
                        if rel == "tests" and target in immediate}
        visible &= immediate | linked_tests

    nodes = {}
    for path in visible:
        counts = changes.get(path, {})
        nodes[path] = {
            "id": path, "name": posixpath.basename(path), "path": path,
            "kind": _kind(path, path in tests, path in outputs, path in scripts),
            "lang": _LANG.get(_suffix(path), "other"), "changed": path in changes,
            "added": counts.get("added", 0), "removed": counts.get("removed", 0),
            "deleted": files[path] is None,
        }
    return _populate(graph, nodes, sorted(edges))


def graph_for_files(root, paths) -> dict:
    """Return the induced project graph for paths and their immediate neighbours."""
    graph = build_graph(root)
    edges = [(edge["from"], edge["to"], edge["rel"]) for edge in graph["edges"]]
    seeds = {_relative(path) for path in paths}
    visible = _neighbourhood(seeds, edges)
    nodes = {node["id"]: node for node in graph["nodes"] if node["id"] in visible}
    graph["edges"] = []
    return _populate(graph, nodes, edges)


def _main():
    """Print a project or task graph as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--task", metavar="FILE,FILE")
    args = parser.parse_args()
    changed = dict.fromkeys(filter(None, (args.task or "").split(",")), {})
    scope = "task" if args.task is not None else "project"
    print(json.dumps(build_graph(args.root, changed, scope)))


if __name__ == "__main__":
    _main()
