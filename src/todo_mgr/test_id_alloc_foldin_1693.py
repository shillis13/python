"""todo_1693 step 1: todo_mgr's number lock and scan come from lib_id_alloc (todo_1680 Part A folded in).

Every root here is a temporary folder (team Rule 1/11). The library is loaded from AI_ROOT, so these
tests need the AI_ROOT install to carry lib_id_alloc.py, except the one that proves a missing library
refuses.
"""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "todos"
    r.mkdir()
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    return r


def test_the_lock_comes_from_lib_id_alloc(root):
    with tm._todo_id_lock():
        ida = tm._id_alloc()
        assert Path(ida.__file__).name == "lib_id_alloc.py"
        assert str((root / ".todo_id.lock").resolve()) in ida._holds()


def test_a_foreign_lib_id_alloc_module_is_not_used(root, monkeypatch):
    import types
    fake = types.ModuleType("lib_id_alloc")
    monkeypatch.setitem(sys.modules, "lib_id_alloc", fake)
    monkeypatch.setattr(tm, "_ID_ALLOC", None)
    assert tm._id_alloc() is not fake
    assert tm.create_lightweight_todo("real", root, "").name.startswith("todo_0001_")


def test_a_failed_load_is_not_kept(root, monkeypatch, tmp_path):
    bad_root = tmp_path / "bad_ai_root"
    lib = bad_root / "ai_general" / "scripts" / "utils" / "lib_id_alloc.py"
    lib.parent.mkdir(parents=True)
    lib.write_text("raise ImportError('half loaded')\n")
    monkeypatch.setattr(tm, "_AI_ROOT", bad_root)
    monkeypatch.setattr(tm, "_ID_ALLOC", None)
    for _ in range(2):
        with pytest.raises(ImportError, match="half loaded"):
            tm._id_alloc()
    assert tm._ID_ALLOC is None
    left = [k for k, m in list(sys.modules.items()) if getattr(m, "__file__", None) == str(lib)]
    assert left == [], left


def test_same_lock_file_as_part_a(root):
    tm.create_lightweight_todo("one", root, "")
    assert (root / ".todo_id.lock").is_file()


def test_numbers_past_9999_still_count(root):
    (root / "todo_9999_a").mkdir()
    (root / "todo_10000_b").mkdir()
    (root / "todo_10000_b" / "notes.md").write_text("# b\n")
    (root / "todo_9999_a" / "notes.md").write_text("# a\n")
    assert tm.get_next_todo_number() == 10001


def test_nested_lock_does_not_stall(root):
    import time
    t0 = time.monotonic()
    with tm._todo_id_lock():
        p = tm.create_lightweight_todo("inside", root, "")
    assert p.name.startswith("todo_0001_")
    assert time.monotonic() - t0 < 2


def test_missing_library_refuses_and_creates_nothing(root, monkeypatch, tmp_path):
    monkeypatch.setattr(tm, "_AI_ROOT", tmp_path / "no_ai_root")
    monkeypatch.setattr(tm, "_ID_ALLOC", None)
    with pytest.raises(RuntimeError, match="ID allocator library is missing"):
        tm.create_lightweight_todo("nope", root, "")
    assert [p for p in root.iterdir() if p.name.startswith("todo_")] == []
