"""Regression tests for Ember's project file dependency graph."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import project_graph
from project_graph import build_graph, graph_for_files


def write_files(root, files):
    """Create a fixture project from a map of relative paths to contents."""
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")


def nodes(graph):
    """Index visible nodes by their project-relative IDs."""
    return {node["id"]: node for node in graph["nodes"]}


def edges(graph):
    """Represent visible edges as comparable triples and check uniqueness."""
    triples = {(edge["from"], edge["to"], edge["rel"]) for edge in graph["edges"]}
    assert len(triples) == len(graph["edges"]) == graph["counts"]["edges"]
    ids = nodes(graph)
    assert len(ids) == len(graph["nodes"]) == graph["counts"]["files"]
    assert all(source in ids and target in ids and source != target
               for source, target, _ in triples)
    assert all(node["degree"] == sum(path == source or path == target
                                     for source, target, _ in triples)
               for path, node in ids.items())
    return triples


def test_python_absolute_relative_and_package_imports(tmp_path):
    write_files(tmp_path, {
        "main.py": "import pkg.one as one, pkg\nfrom pkg.one import value\nimport missing\n",
        "pkg/__init__.py": "",
        "pkg/one": "",
        "pkg/one.py": "from . import two\nfrom .nested import three\n",
        "pkg/two.py": "",
        "pkg/nested/__init__.py": "",
        "pkg/nested/three.py": "from .. import one\nfrom ..two import value\n",
    })
    graph = build_graph(tmp_path)
    assert graph["root"] == str(tmp_path.resolve())
    assert isinstance(graph["indexed"], (int, float))
    assert graph["scope"] == "project"
    assert edges(graph) == {
        ("main.py", "pkg/one.py", "imports"),
        ("main.py", "pkg/__init__.py", "imports"),
        ("pkg/one.py", "pkg/two.py", "imports"),
        ("pkg/one.py", "pkg/nested/__init__.py", "imports"),
        ("pkg/nested/three.py", "pkg/one.py", "imports"),
        ("pkg/nested/three.py", "pkg/two.py", "imports"),
    }
    assert nodes(graph)["main.py"]["kind"] == "entry"
    assert nodes(graph)["pkg/one.py"]["kind"] == "module"


def test_typescript_jsx_imports_resolve_extensions_index_and_alias(tmp_path):
    write_files(tmp_path, {
        "src/App.tsx": (
            'import Card, { Button as Primary } from "@/components";\n'
            'import * as Dialogs from "./Dialogs.jsx";\n'
            'import { format } from "./utils/format";\n'
            'export{labels}from"./labels";\n'
            'const load = () => import("./code.mjs");\n'
            'const helper = require("./legacy");\n'
            'export default () => <><Primary /><Dialogs.Prompt /></>;\n'
        ),
        "src/components/index.ts": "export { default } from './Card';",
        "src/components/Card.tsx": "export default () => <section />;",
        "src/Dialogs.jsx": "export const Prompt = () => <p />;",
        "src/utils/format.ts": "",
        "src/labels.ts": "",
        "src/code.mjs": "",
        "src/legacy/index.cjs": "",
    })
    graph = build_graph(tmp_path)
    assert edges(graph) == {
        ("src/App.tsx", "src/components/index.ts", "imports"),
        ("src/App.tsx", "src/components/index.ts", "renders"),
        ("src/App.tsx", "src/Dialogs.jsx", "imports"),
        ("src/App.tsx", "src/Dialogs.jsx", "renders"),
        ("src/App.tsx", "src/utils/format.ts", "imports"),
        ("src/App.tsx", "src/labels.ts", "imports"),
        ("src/App.tsx", "src/code.mjs", "imports"),
        ("src/App.tsx", "src/legacy/index.cjs", "imports"),
        ("src/components/index.ts", "src/components/Card.tsx", "imports"),
    }
    assert nodes(graph)["src/App.tsx"]["kind"] == "entry"
    assert nodes(graph)["src/Dialogs.jsx"]["kind"] == "component"
    assert nodes(graph)["src/utils/format.ts"]["kind"] == "utility"
    assert nodes(graph)["src/App.tsx"]["lang"] == "typescript"


def test_r_source_literal_paths_and_outputs(tmp_path):
    write_files(tmp_path, {
        "main.R": (
            'source("scripts/prep.R")\n'
            'd <- read_csv(here("data", "in.csv"))\n'
            'ggsave(plot = plot(d), filename = "plot.png", path = "artifacts")\n'
            'write.csv(d, file.path("data", "out.csv"))\n'
            'write_csv(d, file = "data/converted.csv")\n'
            'saveRDS(object = d, "data/cache.rds")\n'
            'pdf("artifacts/paper.pdf")\n'
            'png(filename = "artifacts/raw.png")\n'
            'etable(fit, file = "artifacts/table.tex")\n'
            'modelsummary(fit, output = "artifacts/table.xlsx")\n'
            '# source("ignored.R")\n'
        ),
        "scripts/prep.R": 'input <- "data/in.csv"\n',
        "data/in.csv": "",
        "data/out.csv": "",
        "data/converted.csv": "",
        "data/cache.rds": b"\0",
        "artifacts/plot.png": b"source('ignored.R')",
        "artifacts/paper.pdf": b"\0",
        "artifacts/raw.png": b"\0",
        "artifacts/table.tex": "",
        "artifacts/table.xlsx": b"\0",
        "ignored.R": "",
    })
    graph = build_graph(tmp_path)
    assert edges(graph) == {
        ("main.R", "scripts/prep.R", "sources"),
        ("main.R", "data/in.csv", "uses"),
        ("scripts/prep.R", "data/in.csv", "uses"),
        *{("main.R", path, "produces") for path in (
            "artifacts/plot.png", "artifacts/paper.pdf", "artifacts/raw.png",
            "artifacts/table.tex", "artifacts/table.xlsx", "data/out.csv",
            "data/converted.csv", "data/cache.rds",
        )},
    }
    assert nodes(graph)["artifacts/plot.png"]["kind"] == "output"
    assert nodes(graph)["data/in.csv"]["kind"] == "data"
    assert nodes(graph)["scripts/prep.R"]["kind"] == "script"


def test_python_output_calls_use_literal_destinations(tmp_path):
    write_files(tmp_path, {
        "analysis.py": (
            'plt.savefig("rendered/plot.png")\n'
            'df.to_csv(path_or_buf="table.csv")\n'
            'df.to_parquet("table.parquet")\n'
            'df.to_excel("table.xlsx")\n'
            'with open("result.txt", mode="wb") as f:\n    pass\n'
            'open("input.txt", "r")\n'
            'if __name__ == "__main__":\n    pass\n'
        ),
        "rendered/plot.png": b"\0",
        "table.csv": "",
        "table.parquet": b"\0",
        "table.xlsx": b"\0",
        "result.txt": "",
        "input.txt": "",
    })
    graph = build_graph(tmp_path)
    assert edges(graph) == {
        ("analysis.py", path, "produces")
        for path in ("rendered/plot.png", "table.csv", "table.parquet",
                     "table.xlsx", "result.txt")
    }
    assert nodes(graph)["analysis.py"]["kind"] == "script"


def test_stata_and_latex_implicit_extensions(tmp_path):
    write_files(tmp_path, {
        "master.do": (
            'quietly do "stata/prep"\nrun stata/prep.do\ninclude "stata/prep.do"\n'
            'use "data/sample", clear\nsave "data/result", replace\n'
            'graph export "figures/estimate.pdf", replace\n'
            'esttab model using "tables/regression.tex", replace\n'
        ),
        "stata/prep.do": "",
        "main.tex": (
            r"\input{sections/methods}" "\n"
            r"\include{sections/results}" "\n"
            r"\includegraphics[width=0.5\linewidth]{figures/estimate}" "\n"
            r"\addbibresource{refs.bib}" "\n"
            r"\bibliography{refs,extra}" "\n"
            r"% \includegraphics{figures/unused}" "\n"
        ),
        "data/sample.dta": b"\0",
        "data/result.dta": b"\0",
        "sections/methods.tex": "",
        "sections/results.tex": "",
        "figures/estimate.pdf": b"%PDF",
        "figures/unused.png": b"\0",
        "tables/regression.tex": "",
        "refs.bib": "",
        "extra.bib": "",
    })
    assert edges(build_graph(tmp_path)) == {
        ("master.do", "stata/prep.do", "includes"),
        ("master.do", "data/sample.dta", "uses"),
        ("master.do", "data/result.dta", "produces"),
        ("master.do", "figures/estimate.pdf", "produces"),
        ("master.do", "tables/regression.tex", "produces"),
        ("main.tex", "sections/methods.tex", "includes"),
        ("main.tex", "sections/results.tex", "includes"),
        ("main.tex", "figures/estimate.pdf", "uses"),
        ("main.tex", "refs.bib", "uses"),
        ("main.tex", "extra.bib", "uses"),
    }


def test_markdown_quarto_html_and_css(tmp_path):
    write_files(tmp_path, {
        "docs/README.md": (
            '[Guide](guide.qmd#start) ![A plot](<../figures/my plot.svg>)\n'
            '[Remote](https://example.com/guide.qmd) [Invalid](broken.md)\n'
            'The pipeline runs scripts/prep.R and `unique.py`. See LICENSE. Ignore `shared.py`.\n'
            '[asset]: ../web/theme.css\n'
        ),
        "docs/guide.qmd": 'See [instructions](README.md).\n```{r}\nsource("scripts/prep.R")\n```\n',
        "figures/my plot.svg": b"<svg/>",
        "scripts/prep.R": "",
        "LICENSE": "",
        "src/unique.py": "",
        "src/shared.py": "",
        "other/shared.py": "",
        "web/theme.css": '@import url("base.css"); main { background: url(../figures/my%20plot.svg); }',
        "web/base.css": "",
        "web/page.html": '<link href=theme.css><img src="../figures/my%20plot.svg" data-src="base.css">',
    })
    assert edges(build_graph(tmp_path)) == {
        ("docs/README.md", "docs/guide.qmd", "references"),
        ("docs/README.md", "figures/my plot.svg", "references"),
        ("docs/README.md", "web/theme.css", "references"),
        ("docs/README.md", "scripts/prep.R", "documents"),
        ("docs/README.md", "LICENSE", "documents"),
        ("docs/README.md", "src/unique.py", "documents"),
        ("docs/guide.qmd", "docs/README.md", "references"),
        ("docs/guide.qmd", "scripts/prep.R", "sources"),
        ("docs/guide.qmd", "scripts/prep.R", "documents"),
        ("web/theme.css", "web/base.css", "imports"),
        ("web/theme.css", "figures/my plot.svg", "uses"),
        ("web/page.html", "web/theme.css", "references"),
        ("web/page.html", "figures/my plot.svg", "references"),
    }


def test_tests_link_by_import_source_and_unambiguous_name(tmp_path):
    write_files(tmp_path, {
        "src/widget.py": "from . import utility\n",
        "src/utility.py": "",
        "src/Button.tsx": "",
        "src/ambiguous.tsx": "",
        "src/ambiguous.ts": "",
        "tests/test_widget.py": "",
        "test/indirect.py": "from src import utility\n",
        "__tests__/Button.spec.ts": "",
        "__tests__/ambiguous.spec.ts": "",
        "widget_test.py": "from src import widget\n",
        "r/model.R": "",
        "test-model.R": 'source("r/model.R")',
    })
    graph = build_graph(tmp_path)
    assert edges(graph) == {
        ("src/widget.py", "src/utility.py", "imports"),
        ("tests/test_widget.py", "src/widget.py", "tests"),
        ("test/indirect.py", "src/utility.py", "tests"),
        ("__tests__/Button.spec.ts", "src/Button.tsx", "tests"),
        ("widget_test.py", "src/widget.py", "tests"),
        ("test-model.R", "r/model.R", "tests"),
    }
    assert nodes(graph)["__tests__/ambiguous.spec.ts"]["kind"] == "test"


def test_task_scope_includes_neighbours_and_their_test_links(tmp_path):
    write_files(tmp_path, {
        "main.py": "import service\n",
        "service.py": "import storage\n",
        "storage.py": "import codec\n",
        "codec.py": "",
        "tests/test_storage.py": "import unrelated\n",
        "tests/test_codec.py": "",
        "unrelated.py": "",
    })
    graph = build_graph(tmp_path, {"service.py": {"added": 8, "removed": 3}}, scope="task")
    assert graph["scope"] == "task"
    assert set(nodes(graph)) == {"main.py", "service.py", "storage.py", "tests/test_storage.py"}
    assert nodes(graph)["service.py"] == {
        "id": "service.py", "name": "service.py", "path": "service.py", "kind": "module",
        "lang": "python", "degree": 2, "changed": True, "added": 8, "removed": 3,
        "deleted": False,
    }
    assert edges(graph) == {
        ("main.py", "service.py", "imports"),
        ("service.py", "storage.py", "imports"),
        ("tests/test_storage.py", "storage.py", "tests"),
    }
    subgraph = graph_for_files(tmp_path, ["./service.py"])
    assert set(nodes(subgraph)) == {"main.py", "service.py", "storage.py"}
    assert len(edges(subgraph)) == 2
    assert all(not node["changed"] for node in subgraph["nodes"])


@pytest.mark.parametrize("changed", [None, {}])
def test_empty_task_short_circuits_indexing(tmp_path, monkeypatch, changed):
    def unexpected_listing(*args):
        pytest.fail("An empty task does not need a project index")

    monkeypatch.setattr(project_graph, "_listed_files", unexpected_listing)
    graph = build_graph(tmp_path, changed, "task")
    assert graph["note"] == "no changed files"
    assert not graph["nodes"]
    assert not edges(graph)
    assert not graph["truncated"]


def test_max_files_counts_indexed_files_and_prioritizes_changes(tmp_path):
    write_files(tmp_path, {"a.py": "", "b.py": "import a\n", "z.py": "import a\n"})
    graph = build_graph(tmp_path, max_files=2)
    assert graph["truncated"]
    assert set(nodes(graph)) == {"a.py", "b.py"}
    assert edges(graph) == {("b.py", "a.py", "imports")}
    assert not build_graph(tmp_path, max_files=3)["truncated"]
    task = build_graph(tmp_path, {"z.py": {}}, "task", max_files=2)
    assert task["truncated"]
    assert edges(task) == {("z.py", "a.py", "imports")}


def test_plain_folder_skips_generated_directories_and_backups(tmp_path):
    write_files(tmp_path, {
        "main.py": "",
        "main.py.bak-2026": "",
        ".claude/plan.md": "",
        ".claude/worktrees/agent/file.py": "",
        "src/node_modules/dependency/index.js": "",
        "build/distribution.py": "",
        "graphify-out/generated.md": "",
        "output/report.pdf": b"%PDF",
    })
    graph = build_graph(tmp_path)
    assert set(nodes(graph)) == {"main.py", ".claude/plan.md", "output/report.pdf"}
    assert nodes(graph)["output/report.pdf"]["kind"] == "output"


@pytest.mark.skipif(shutil.which("git") is None, reason="Git executable unavailable")
def test_git_index_honors_gitignore(tmp_path):
    # Minimal repository metadata keeps all Git invocations read-only.
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "refs").mkdir()
    special_name = "with a space.py" if os.name == "nt" else "with\na newline.py"
    write_files(tmp_path, {
        ".git/HEAD": "ref: refs/heads/main\n",
        ".gitignore": "*.ignored.py\nignored/\n",
        "main.py": "import regular\n",
        "regular.py": "",
        "ignored/untracked.py": "",
        "hidden.ignored.py": "",
        special_name: "",
    })
    graph = build_graph(tmp_path)
    assert set(nodes(graph)) == {".gitignore", "main.py", "regular.py", special_name}
    assert edges(graph) == {("main.py", "regular.py", "imports")}


def test_deleted_changed_file_has_a_node_and_keeps_incoming_edges(tmp_path):
    write_files(tmp_path, {"main.py": "from feature import old\n"})
    graph = build_graph(tmp_path, {"feature/old.py": {"added": 0, "removed": 13}}, scope="task")
    deleted = nodes(graph)["feature/old.py"]
    assert deleted["deleted"] and deleted["changed"]
    assert deleted["removed"] == 13
    assert edges(graph) == {("main.py", "feature/old.py", "imports")}
    assert "feature/old.py" not in nodes(build_graph(tmp_path))


def test_cache_reuses_parses_and_invalidates_for_file_metadata_changes(tmp_path, monkeypatch):
    write_files(tmp_path, {"main.py": "import alpha\n", "alpha.py": "", "bravo.py": ""})
    first = build_graph(tmp_path)
    assert edges(first) == {("main.py", "alpha.py", "imports")}
    reads = []

    def record_open(path, *args, **kwargs):
        reads.append(Path(path).name)
        return open(path, *args, **kwargs)

    monkeypatch.setattr(project_graph, "open", record_open, raising=False)
    assert edges(build_graph(tmp_path)) == edges(first)
    assert not reads

    main = tmp_path / "main.py"
    old_info = main.stat()
    main.write_text("import bravo\n", encoding="utf-8")
    os.utime(main, ns=(old_info.st_atime_ns, old_info.st_mtime_ns + 2_000_000_000))
    assert edges(build_graph(tmp_path)) == {("main.py", "bravo.py", "imports")}
    assert reads == ["main.py"]


def test_max_bytes_limits_parsing_even_when_full_file_was_cached(tmp_path, monkeypatch):
    prefix = "import alpha\n"
    write_files(tmp_path, {
        "main.py": prefix + "import bravo\n",
        "alpha.py": "",
        "bravo.py": "",
        "figure.pdf": b"\x00import bravo",
    })
    assert len(edges(build_graph(tmp_path))) == 2
    reads = []

    class RecordReads:
        """Record both the opened path and the requested read limit."""

        def __init__(self, path):
            self.file = open(path, "rb")

        def __enter__(self):
            return self

        def __exit__(self, *exception):
            self.file.close()

        def read(self, length):
            reads.append((Path(self.file.name).name, length))
            return self.file.read(length)

    monkeypatch.setattr(project_graph, "open", lambda path, mode: RecordReads(path), raising=False)
    graph = build_graph(tmp_path, max_bytes=len(prefix))
    assert edges(graph) == {("main.py", "alpha.py", "imports")}
    assert reads == [("main.py", len(prefix))]


def test_cli_prints_task_graph_json(tmp_path):
    write_files(tmp_path, {"main.py": "import model\n", "model.py": "", "other.py": ""})
    completed = subprocess.run(
        [sys.executable, project_graph.__file__, str(tmp_path), "--task", "main.py"],
        capture_output=True, text=True, check=True,
    )
    graph = json.loads(completed.stdout)
    assert graph["scope"] == "task"
    assert set(nodes(graph)) == {"main.py", "model.py"}
    assert edges(graph) == {("main.py", "model.py", "imports")}


def test_r_paths_built_from_variables_here_file_path_paste0_and_glue(tmp_path):
    """Research scripts rarely write literal paths: OUT <- here("tables", "t.tex"); fwrite(x, OUT)."""
    write_files(tmp_path, {
        "scripts/run.R": (
            'tab_dir <- here::here("output", "tables")\n'
            'OUT_CSV <- file.path(tab_dir, "results.csv")\n'
            'fwrite(res, OUT_CSV)\n'
            'out <- here("Figures", "event_study")\n'
            'ggsave(paste0(out, ".pdf"), p, width = 6)\n'
            'save_kable(kbl_obj, file = file.path("tables", "t2.tex"))\n'
            'saveRDS(m, glue::glue("{tab_dir}/model.rds"))\n'
            'd <- readRDS(here("data", "clean.rds"))\n'
            'writeLines(txt, paste(unknown_dir, "notes.txt", sep = "/"))\n'
        ),
        "output/tables/results.csv": "a\n", "Figures/event_study.pdf": b"%PDF",
        "tables/t2.tex": "x", "output/tables/model.rds": b"x", "data/clean.rds": b"x",
        "logs/notes.txt": "x",
    })
    got = edges(build_graph(tmp_path))
    for target in ("output/tables/results.csv", "Figures/event_study.pdf", "tables/t2.tex",
                   "output/tables/model.rds", "logs/notes.txt"):     # the last: by its unique ending
        assert ("scripts/run.R", target, "produces") in got, target
    assert ("scripts/run.R", "data/clean.rds", "uses") in got


def test_an_ambiguous_partial_r_path_links_nothing(tmp_path):
    write_files(tmp_path, {
        "a.R": 'ggsave(paste0(somewhere, "/fig.png"), p)\n',
        "x/fig.png": b"x", "y/fig.png": b"x",
    })
    assert not [e for e in edges(build_graph(tmp_path)) if e[2] == "produces"]


def test_logs_and_reports_do_not_document_every_file(tmp_path):
    write_files(tmp_path, {
        "session_logs/2026-11-27.md": "Changed `a.py` and src/b.py today.\n",
        "quality_reports/audit.md": "See `a.py`.\n",
        "README.md": "Start with `a.py`.\n",
        "a.py": "X = 1\n", "src/b.py": "Y = 2\n",
    })
    got = edges(build_graph(tmp_path))
    assert ("README.md", "a.py", "documents") in got
    assert not [e for e in got if e[0].startswith(("session_logs/", "quality_reports/"))]


@pytest.mark.parametrize("suffix, source", [
    (".py", "(\n" + " " * 200_000 + "x"),                      # ast fails; the fallback scans lines
    (".py", "(\n" + "\n" * 200_000 + "x"),
    (".r", "here(" * 40_000),                                 # thousands of unclosed calls
    (".r", "file.path(" * 10_000 + '"a"' + ")" * 10_000),
    (".r", "x <- here(" * 20_000),
    (".css", "url(" * 50_000),
])
def test_hostile_files_parse_in_linear_time(suffix, source):
    """A 200 KB file written to stall the indexer parses in well under a second (referee 2026-11-27 M1)."""
    import time
    t = time.time()
    list(project_graph._parse(source, suffix))
    assert time.time() - t < 1.5
