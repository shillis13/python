"""todo_0187: a todo with no status file must not vanish from list/kanban.

It is loaded as Triaging with the `missing_status` flag and named on stderr. Reading writes nothing;
`status` creates the file, and `validate` still reports it.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
TODO_MGR = HERE / "todo_mgr.py"


def _todo(root: Path, rel: str, status: str | None) -> Path:
    d = root / rel
    d.mkdir(parents=True)
    (d / "notes.md").write_text(f"# {d.name}\n")
    if status:
        (d / f"{status}.status").touch()
    return d


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, TODO_ROOT=str(root), TODO_ACTOR="actor_main",
               PYTHONPATH=str(HERE.parent))
    return subprocess.run([sys.executable, str(TODO_MGR), "--json", "--no-color", "--root", str(root), *args],
                          capture_output=True, text=True, env=env, timeout=60)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "todos"
    r.mkdir()
    _todo(r, "todo_0001_has_status", "Ready")
    _todo(r, "todo_0002_no_status", None)
    return r


def _listed(root: Path) -> dict[str, dict]:
    out = _run(root, "list")
    assert out.returncode == 0, out.stdout + out.stderr
    return {t["rel_path"]: t for t in json.loads(out.stdout)["todos"]}


def test_list_shows_status_less_todo_as_triaging_with_flag(root):
    todos = _listed(root)
    assert todos["todo_0002_no_status"]["status"] == "Triaging"
    assert "missing_status" in todos["todo_0002_no_status"]["flags"]
    assert todos["todo_0001_has_status"]["status"] == "Ready"
    assert "missing_status" not in todos["todo_0001_has_status"]["flags"]


def test_kanban_shows_it_in_triaging(root):
    out = _run(root, "kanban")
    assert out.returncode == 0, out.stderr
    triaging = json.loads(out.stdout)["columns"]["TR"]["todos"]
    assert [t["id"] for t in triaging] == ["todo_0002_no_status"]


def test_stderr_names_it_and_reading_writes_nothing(root):
    before = sorted(p.name for p in (root / "todo_0002_no_status").iterdir())
    out = _run(root, "list")
    assert "1 todo(s) have no status file" in out.stderr
    assert "todo_0002_no_status" in out.stderr
    assert sorted(p.name for p in (root / "todo_0002_no_status").iterdir()) == before


def test_no_warning_when_every_todo_has_status(tmp_path):
    r = tmp_path / "todos"
    r.mkdir()
    _todo(r, "todo_0001_has_status", "Ready")
    out = _run(r, "list")
    assert out.returncode == 0 and "no status file" not in out.stderr


def test_set_status_heals_it(root):
    out = _run(root, "status", "todo_0002", "Ready")
    assert out.returncode == 0, out.stdout + out.stderr
    assert (root / "todo_0002_no_status" / "Ready.status").exists()
    todo = _listed(root)["todo_0002_no_status"]
    assert todo["status"] == "Ready" and "missing_status" not in todo["flags"]
    assert "no status file" not in _run(root, "list").stderr


def test_validate_still_reports_it(root):
    out = _run(root, "validate")
    issues = json.loads(out.stdout)["issues"]
    assert [i["path"] for i in issues if i["type"] == "missing_status"] == ["todo_0002_no_status"]


def test_child_of_status_less_todo_is_visible(root):
    _todo(root, "todo_0002_no_status/todo_0003_child", "Ready")
    todos = _listed(root)
    assert todos["todo_0002_no_status/todo_0003_child"]["parent"] == "todo_0002_no_status"


def test_status_less_dirs_under_excluded_or_non_todo_parents_stay_hidden(root):
    _todo(root, "trash/todo_0004_trashed", None)
    _todo(root, "todo_0001_has_status/data/not_a_todo", None)
    todos = _listed(root)
    assert set(todos) == {"todo_0001_has_status", "todo_0002_no_status"}


def _run_text(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, TODO_ROOT=str(root), TODO_ACTOR="actor_main", NO_COLOR="1",
               PYTHONPATH=str(HERE.parent))
    return subprocess.run([sys.executable, str(TODO_MGR), "--root", str(root), *args],
                          capture_output=True, text=True, env=env, timeout=60)


def test_stale_set_notes_keeps_conflict_as_first_stderr_line(root):
    # UAI todo_1707 reads set-notes' first stderr line; a status-less todo elsewhere must not displace it.
    notes = root / "todo_0001_has_status" / "notes.md"
    stale = hashlib.sha256(notes.read_bytes()).hexdigest()
    notes.write_text("SOMEONE ELSE\n")
    r = _run_text(root, "set-notes", "todo_0001", "--content", "MINE", "--expect-sha256", stale)
    assert r.returncode == 3, r.stdout + r.stderr
    assert r.stderr.splitlines()[0].startswith("conflict: ")
    assert "no status file" not in r.stderr
    assert notes.read_text() == "SOMEONE ELSE\n"


@pytest.mark.parametrize("args", [("view", "todo_0001"), ("get", "todo_0001"), ("validate",)])
def test_only_list_and_kanban_print_the_notice(root, args):
    assert "no status file" not in _run(root, *args).stderr
    assert "no status file" not in _run_text(root, *args).stderr


@pytest.mark.parametrize("view", ["list", "kanban"])
def test_text_views_print_the_notice(root, view):
    r = _run_text(root, view)
    assert r.returncode == 0, r.stderr
    assert "1 todo(s) have no status file" in r.stderr


@pytest.mark.parametrize("name", ["_todo_item_template", "template_todo_item"])
def test_template_dirs_are_not_todos(root, name):
    (root / name).mkdir()
    (root / name / "notes.md").write_text("# __TODO_NAME__\n")
    out = _run(root, "list")
    assert name not in {t["rel_path"] for t in json.loads(out.stdout)["todos"]}
    assert name not in out.stderr
    issues = json.loads(_run(root, "validate").stdout)["issues"]
    assert name not in [i["path"] for i in issues]
