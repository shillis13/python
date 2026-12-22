"""todo_1921: a --root below the todo tree must never reuse a number from elsewhere in the tree.

`--root work/todos/todo_0587_uai_app` made todo_mgr scan and lock only that folder, so a create there
was numbered from its children (it reused todo_1896, already a top-level todo). Inside the default
tree, a todo or completed/ or trash/ as --root numbers and locks against the whole tree; any other
folder there (data/) is refused before any lock or write. A root outside the default tree is its own
store, exactly as given: nothing above it is scanned or locked (Rook, r1 review).

Every root here is a temporary folder (team Rule 1/11); the library comes from the AI_ROOT install.
The JSON cases run the real CLI entry point in-process.
"""
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402


def _todo(parent: Path, name: str) -> Path:
    d = parent / name
    d.mkdir(parents=True)
    (d / "notes.md").write_text("# {}\n".format(name))
    return d


def _numbers(root: Path) -> list:
    return sorted(int(p.name[5:9]) for p in root.rglob("todo_[0-9][0-9][0-9][0-9]_*") if p.is_dir())


def _locks(base: Path) -> list:
    return sorted(str(p) for p in base.rglob(".todo_id.lock"))


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A default tree: a container todo 0001 holding 0005, a top-level 0007, completed 0003."""
    root = (tmp_path / "todos").resolve()
    root.mkdir()
    box = _todo(root, "todo_0001_uai_app")
    _todo(box, "todo_0005_child")
    _todo(root, "todo_0007_top")
    _todo(root / "completed", "todo_0003_done")
    monkeypatch.setattr(tm, "DEFAULT_ROOT", root)
    monkeypatch.setattr(tm, "CURRENT_ROOT", root)
    return root, box


def _json(capsys, *argv) -> dict:
    try:
        tm.run_json_command(list(argv))
    except SystemExit as done:
        assert done.code not in (0, None)
    return json.loads(capsys.readouterr().out)


# --- inside the default tree -------------------------------------------------------------------

def test_subfolder_root_numbers_from_the_whole_tree(tree, monkeypatch):
    root, box = tree
    monkeypatch.setattr(tm, "CURRENT_ROOT", box)
    assert tm.get_next_todo_number() == 8


def test_subfolder_root_json_creates_both_shapes_with_fresh_numbers(tree, monkeypatch, capsys):
    root, box = tree
    monkeypatch.setattr(tm, "CURRENT_ROOT", box)
    rich = _json(capsys, "create", "--name", "rich")
    light = _json(capsys, "create-light", "--name", "light")
    assert rich["success"] and light["success"], (rich, light)
    made = sorted(p.name[:9] for p in box.iterdir() if p.name.startswith("todo_") and p.name[5:9] > "0005")
    assert made == ["todo_0008", "todo_0009"]
    assert _locks(root) == [str(root / ".todo_id.lock")]


def test_subfolder_root_takes_the_tree_lock(tree, monkeypatch):
    root, box = tree
    monkeypatch.setattr(tm, "CURRENT_ROOT", box)
    with tm._todo_id_lock():
        held = tm._id_alloc()._holds()
        assert str((root / ".todo_id.lock").resolve()) in held
        assert str((box / ".todo_id.lock").resolve()) not in held
    assert not (box / ".todo_id.lock").exists()


def test_container_root_numbers_from_the_whole_tree(tree, monkeypatch):
    root, _ = tree
    monkeypatch.setattr(tm, "CURRENT_ROOT", root / "completed")
    assert tm.get_next_todo_number() == 8


def test_default_root_unchanged(tree):
    assert tm.get_next_todo_number() == 8


@pytest.mark.parametrize("shape", ["create", "create-light"])
def test_non_todo_folder_in_the_tree_is_refused_before_any_write(tree, monkeypatch, capsys, shape):
    root, box = tree
    data = box / "data"
    data.mkdir()
    before = sorted(p.relative_to(root) for p in root.rglob("*"))
    monkeypatch.setattr(tm, "CURRENT_ROOT", data)
    out = _json(capsys, shape, "--name", "stray")
    assert not out.get("success") and "todo_1921" in out["error"]
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before
    with pytest.raises(tm.TodoRootRefused):
        tm.get_next_todo_number()


def test_write_into_a_non_member_parent_is_refused(tree):
    root, box = tree
    data = box / "data"
    data.mkdir()
    with pytest.raises(tm.TodoRootRefused):
        tm.create_lightweight_todo("stray", data, "")
    assert list(data.iterdir()) == []


# --- outside the default tree: the root as given, nothing inferred above it ---------------------

def test_unrelated_root_with_notes_md_does_not_climb(tree, tmp_path, monkeypatch):
    outside = (tmp_path / "outside").resolve()
    work = outside / "work"
    work.mkdir(parents=True)
    (work / "notes.md").write_text("# not a todo store\n")
    _todo(outside, "todo_0050_unrelated")
    monkeypatch.setattr(tm, "CURRENT_ROOT", work)
    a = tm.create_lightweight_todo("one", work, "")
    b = tm.create_lightweight_todo("two", work, "")
    assert (a.name[:9], b.name[:9]) == ("todo_0001", "todo_0002")
    assert _locks(outside) == [str(work / ".todo_id.lock")]


def test_standalone_folder_named_completed_is_its_own_store(tree, tmp_path, monkeypatch):
    outside = (tmp_path / "outside").resolve()
    done = outside / "completed"
    done.mkdir(parents=True)
    _todo(outside, "todo_0040_sibling")
    monkeypatch.setattr(tm, "CURRENT_ROOT", done)
    assert tm.get_next_todo_number() == 1
    assert tm.create_lightweight_todo("one", done, "").name.startswith("todo_0001_")
    assert _locks(outside) == [str(done / ".todo_id.lock")]


def test_separate_tree_root_is_its_own_scope(tree, tmp_path, monkeypatch):
    other = (tmp_path / "other").resolve()
    other.mkdir()
    _todo(other, "todo_0002_only")
    monkeypatch.setattr(tm, "CURRENT_ROOT", other)
    assert tm.get_next_todo_number() == 3


def test_title_rename_under_a_refused_root_is_skipped_not_raised(tree, monkeypatch):
    """Throughline r2 N1: the title is saved, the folder rename is refused, the editor keeps going."""
    root, box = tree
    data = box / "data"
    stray = _todo(data, "todo_0010_old_name")
    monkeypatch.setattr(tm, "CURRENT_ROOT", data)
    todo = next(t for p, t in tm.load_todos().items() if p == stray)
    out = tm.edit_field(todo, "title", stray / "notes.md", inline_value="new name")
    assert "rename skipped" in out and "todo_1921" in out
    assert stray.is_dir() and not (data / "todo_0010_new_name").exists()
