"""todo_1447 — a child todo must sit directly in its parent's folder.

Reviewed design: todo_mgr_spec.md, "What counts as a todo (todo_1447)". A todo directory (notes.md or summary)
is in the hierarchy only if its parent is the todos root, a container (completed/, trash/), or another
in-hierarchy todo directory. Anything else (data/, review_*/, testDir/, pytest temp trees) is a boundary.
One boundary, three uses: normal discovery, validation candidates, id allocation.

Fixture trees live under pytest's tmp_path, outside $AI_ROOT/ai_general/work/todos (team Rule 1).
"""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402


def _todo(path: Path, status: str | None = "In_Progress") -> Path:
    path.mkdir(parents=True)
    (path / "notes.md").write_text(f"# {path.name}\n")
    if status:
        (path / f"{status}.status").write_text("")
    return path


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "todos"
    r.mkdir()
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    return r


def _names(todos) -> set[str]:
    return {p.name for p in todos}


def test_nested_todo_chain_is_discovered(root):
    gp = _todo(root / "todo_0001_gp")
    p = _todo(gp / "todo_0002_p")
    c = _todo(p / "todo_0003_c")
    todos = tm.load_todos()
    assert {"todo_0001_gp", "todo_0002_p", "todo_0003_c"} <= _names(todos)
    assert todos[c].parent == c.parent


def test_folder_past_a_boundary_is_not_a_todo(root):
    p = _todo(root / "todo_0001_p")
    _todo(p / "testDir" / "todo_0099_x")
    todos = tm.load_todos()
    assert "todo_0001_p" in _names(todos)          # the parent still counts
    assert "todo_0099_x" not in _names(todos)      # testDir/todo_x does not
    assert todos[p].children == []


def test_preserved_review_trees_are_boundaries(root):
    p = _todo(root / "todo_0001_p")
    _todo(p / "data" / "todo_0098_a")
    _todo(p / "review_rg" / "pytest_live" / "tmp0" / "todos" / "todo_0097_b")
    assert _names(tm.load_todos()) == {"todo_0001_p"}


def test_container_todos_follow_the_include_switch(root):
    done = _todo(root / "completed" / "todo_0004_done")
    _todo(done / "todo_0005_child")
    assert "todo_0004_done" not in _names(tm.load_todos())
    included = _names(tm.load_todos(include_completed=True))
    assert {"todo_0004_done", "todo_0005_child"} <= included


def test_statusless_todo_dir_still_passes_the_boundary(root):
    p = _todo(root / "todo_0001_p")
    mid = _todo(p / "todo_0008_nostatus", status=None)
    _todo(mid / "todo_0009_c")
    assert "todo_0009_c" in _names(tm.load_todos())


def test_validate_reports_missing_status_only_inside_the_hierarchy(root):
    p = _todo(root / "todo_0001_p")
    _todo(p / "todo_0006_nostatus", status=None)
    _todo(p / "testDir" / "todo_0007_nostatus", status=None)
    missing = {i["id"] for i in tm.ops_validate()["issues"] if i["type"] == "missing_status"}
    assert "todo_0006_nostatus" in missing
    assert "todo_0007_nostatus" not in missing


def test_next_number_counts_containers_but_not_folders_past_a_boundary(root):
    a = _todo(root / "todo_0003_a")
    _todo(root / "completed" / "todo_0010_z")
    _todo(root / "trash" / "todo_0012_t")
    _todo(a / "testDir" / "todo_0500_fixture")
    assert tm.get_next_todo_number() == 13
