"""todo_1680 Part A: todo numbers are allocated atomically.

Two creates that overlap must get two different numbers, and a number already used by any
todo_NNNN_* folder is never reused. Every root here is a temporary folder (team Rule 1/11).
"""
import multiprocessing as mp
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402


def _slow_create(root: str, name: str, light: bool, barrier, out):
    """Child process: a create whose number scan is slowed, so two creates overlap."""
    sys.path.insert(0, str(HERE))
    import todo_mgr as m
    m.CURRENT_ROOT = Path(root)
    real = m.get_next_todo_number

    def slow():
        n = real()
        time.sleep(0.4)          # the window a second create would race into
        return n
    m.get_next_todo_number = slow
    barrier.wait()
    if light:
        p = m.create_lightweight_todo(name, Path(root), "")
    else:
        p = m.create_todo_from_template(name, Path(root))
    out.put(p.name)


def _race(root: Path, light: bool):
    ctx = mp.get_context("spawn")
    barrier, out = ctx.Barrier(2), ctx.Queue()
    ps = [ctx.Process(target=_slow_create, args=(str(root), n, light, barrier, out))
          for n in ("alpha task", "beta task")]
    for p in ps:
        p.start()
    for p in ps:
        p.join(30)
    names = [out.get(timeout=5) for _ in ps]
    return sorted(n[:9] for n in names)


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "todos"
    r.mkdir()
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    return r


@pytest.mark.parametrize("light", [True, False])
def test_two_overlapping_creates_get_two_numbers(root, light):
    assert _race(root, light) == ["todo_0001", "todo_0002"]


def test_a_used_number_is_skipped_whatever_its_slug(root):
    (root / "todo_0001_one").mkdir()
    (root / "todo_0001_one" / "summary").write_text("one\n")
    (root / "todo_0001_one" / "Triaging.status").touch()
    p = tm.create_lightweight_todo("next", root, "")
    assert p.name.startswith("todo_0002_")


def test_the_lock_is_free_again_after_a_create(root):
    a = tm.create_lightweight_todo("first", root, "")
    b = tm.create_lightweight_todo("second", root, "")
    assert (a.name[:9], b.name[:9]) == ("todo_0001", "todo_0002")


def test_a_held_lock_fails_with_a_plain_error(root, monkeypatch):
    import fcntl
    monkeypatch.setattr(tm, "_TODO_ID_LOCK_TIMEOUT_S", 0.3)
    lock = root / ".todo_id.lock"
    fh = open(lock, "a+")
    fcntl.flock(fh, fcntl.LOCK_EX)
    try:
        with pytest.raises(RuntimeError, match="todo number lock"):
            tm.create_lightweight_todo("blocked", root, "")
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
    assert not any(p.name.startswith("todo_") for p in root.iterdir())


def _slow_move(root: str, src: str, dst: str, barrier, out):
    """Child: move the highest todo from a later parent into an earlier one, slowly, under the lock."""
    sys.path.insert(0, str(HERE))
    import todo_mgr as m
    import shutil
    m.CURRENT_ROOT = Path(root)

    real_move = shutil.move

    def slow_move(a, b):
        time.sleep(0.4)
        real_move(a, b)
    m.shutil.move = slow_move
    barrier.wait()
    m._locked_move(Path(src), Path(dst))
    out.put("moved")


def test_a_create_overlapping_a_move_never_reuses_the_moved_number(root):
    a = root / "todo_0001_a"; z = root / "todo_0002_z"
    for d in (a, z):
        d.mkdir(); (d / "summary").write_text("x\n"); (d / "Triaging.status").touch()
    top = z / "todo_0009_top"
    top.mkdir(); (top / "summary").write_text("top\n"); (top / "Triaging.status").touch()
    ctx = mp.get_context("spawn")
    barrier, out = ctx.Barrier(2), ctx.Queue()
    mover = ctx.Process(target=_slow_move, args=(str(root), str(top), str(a / top.name), barrier, out))
    maker = ctx.Process(target=_slow_create, args=(str(root), "new one", True, barrier, out))
    mover.start(); maker.start(); mover.join(30); maker.join(30)
    got = sorted(out.get(timeout=5) for _ in range(2))
    made = [g for g in got if g.startswith("todo_")]
    assert made and made[0].startswith("todo_0010_")


def test_mixed_light_and_template_creates_get_two_numbers(root):
    ctx = mp.get_context("spawn")
    barrier, out = ctx.Barrier(2), ctx.Queue()
    ps = [ctx.Process(target=_slow_create, args=(str(root), "light one", True, barrier, out)),
          ctx.Process(target=_slow_create, args=(str(root), "rich one", False, barrier, out))]
    for p in ps: p.start()
    for p in ps: p.join(30)
    assert sorted(out.get(timeout=5)[:9] for _ in ps) == ["todo_0001", "todo_0002"]


def test_a_failure_mid_template_copy_leaves_no_folder(root, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(tm, "_set_title_heading", boom)
    with pytest.raises(OSError):
        tm.create_todo_from_template("doomed", root)
    assert not any(p.name.startswith("todo_") for p in root.iterdir())
