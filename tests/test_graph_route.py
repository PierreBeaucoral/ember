"""/api/graph's server side: graph_view marks the files a task changed (plain-folder snapshot or git)."""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


def test_graph_view_marks_git_changes_relative_to_a_subfolder(tmp_path):
    if subprocess.run(["git", "--version"], capture_output=True).returncode:
        pytest.skip("git missing")
    repo = tmp_path / "repo"
    app = repo / "app"
    app.mkdir(parents=True)
    (app / "main.py").write_text("import util\n")
    (app / "util.py").write_text("X = 1\n")
    (repo / "other.py").write_text("Y = 2\n")
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("init", "-q"); git("add", "."); git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x")
    (app / "util.py").write_text("X = 1\nZ = 3\n")
    g = server.graph_view(str(app), "", "project")
    nodes = {n["path"]: n for n in g["nodes"]}
    assert set(nodes) == {"main.py", "util.py"}                    # the graph is the folder, not the repo
    assert nodes["util.py"]["changed"] and nodes["util.py"]["added"] == 1
    assert {"from": "main.py", "to": "util.py", "rel": "imports"} in g["edges"]
    task = server.graph_view(str(app), "", "task")
    assert {n["path"] for n in task["nodes"]} == {"main.py", "util.py"}   # changed + its neighbour


def test_graph_view_rejects_an_unknown_scope(tmp_path):
    with pytest.raises(ValueError):
        server.graph_view(str(tmp_path), "", "everything")


def test_indexing_a_repo_never_runs_its_fsmonitor(tmp_path):
    """A repository's own .git/config (core.fsmonitor) must not run a command when Ember indexes it."""
    if subprocess.run(["git", "--version"], capture_output=True).returncode:
        pytest.skip("git missing")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("import b\n")
    (repo / "b.py").write_text("")
    marker = tmp_path / "FSMONITOR_RAN"
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("init", "-q"); git("add", ".")
    git("config", "core.fsmonitor", f"touch {marker}; false")
    g = server.graph_view(str(repo), "", "project")
    assert {n["path"] for n in g["nodes"]} == {"a.py", "b.py"}        # git's list still used
    assert not marker.exists()
