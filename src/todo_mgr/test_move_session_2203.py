"""todo_2203: `move-session` hands over all of a session's open todos and reviews in one pass.

It must leave the same entries and history lines as assign + unassign and reviewer add + remove, one call each; never a
list with neither session, whoever else writes; and never call a handover complete that isn't. Made-up todos only.
"""
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import todo_mgr as tm  # noqa: E402

OLD, NEW, THIRD = ("2099010%d_000000_aaaa000%d_cla" % (n, n) for n in (1, 2, 3))
U_OLD, U_NEW, U_THIRD = (f"uai://session/{s}" for s in (OLD, NEW, THIRD))


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path.resolve() / "todos"
    r.mkdir()
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    monkeypatch.setenv("TODO_ACTOR", "tester")
    monkeypatch.setattr(tm, "load_todos", lambda *a, **k: pytest.fail("the one pass must not load all todos"))
    return r


def make(parent, name, status="Reviewing", assigned=None, reviewer=None, floor="summary", history=None):
    d = parent / name
    d.mkdir()
    if floor:
        (d / floor).write_text("made up\n")
    if status:
        (d / f"{status}.status").touch()
    for f, v in (("assigned.yml", assigned), ("reviewer.yml", reviewer), ("history.log", history)):
        if v is not None:
            (d / f).write_text(v if isinstance(v, str) else "".join(f"- {u}\n" for u in v))
    return d


def entries(d, f="assigned.yml"):
    return tm._read_uri_list(d / f)


def log(d):
    p = d / "history.log"
    return [line.split(" | ", 1)[1] for line in p.read_text().splitlines()] if p.exists() else []


def test_an_assignment_and_a_review_move_with_one_line_per_change(root):
    a = make(root, "todo_0001_a", assigned=[U_OLD, U_THIRD])
    b = make(root, "todo_0002_b", reviewer=[U_THIRD, U_OLD])
    out = tm.ops_move_session(OLD, NEW)
    assert out["success"] and out["assignments"]["moved"] == out["reviewers"]["moved"] == 1
    assert entries(a) == [U_THIRD, U_NEW] and entries(b, "reviewer.yml") == [U_THIRD, U_NEW]
    assert log(a) == [f"assign | tester | + {U_NEW}", f"assign | tester | - {U_OLD}"]
    assert log(b) == [f"reviewer | tester | + {U_NEW}", f"reviewer | tester | - {U_OLD}"]
    assert out["assignments"]["todos"] == ["todo_0001_a"] and out["reviewers"]["todos"] == ["todo_0002_b"]


def test_the_caller_can_name_the_actor(root):
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    tm.ops_move_session(OLD, NEW, actor="system:fork-takeover")
    assert [x.split(" | ")[1] for x in log(a)] == ["system:fork-takeover"] * 2


def test_one_write_swaps_the_entries_so_no_list_ever_has_neither(root, monkeypatch):
    make(root, "todo_0001_a", assigned=[U_OLD])
    make(root, "todo_0002_b", reviewer=[U_THIRD, U_OLD])
    seen, real = [], tm._write_uri_list
    monkeypatch.setattr(tm, "_write_uri_list", lambda p, u: seen.append(list(u)) or real(p, u))
    tm.ops_move_session(OLD, NEW)
    assert seen == [[U_NEW], [U_THIRD, U_NEW]]


def test_every_spelling_of_the_old_session_goes_and_the_new_one_is_named_once(root):
    a = make(root, "todo_0001_a", assigned=[OLD])
    b = make(root, "todo_0002_b", assigned=[OLD, U_THIRD, U_OLD])
    c = make(root, "todo_0003_c", assigned=[NEW, U_OLD])
    d = make(root, "todo_0004_d", assigned='- "' + OLD.replace("_", "\\x5f") + '"\n')      # valid YAML, not the ID's own bytes
    out = tm.ops_move_session(U_OLD, U_NEW)                    # the IDs may carry the prefix too
    assert [entries(x) for x in (a, b, c, d)] == [[U_NEW], [U_THIRD, U_NEW], [U_NEW], [U_NEW]]
    assert out["assignments"]["found"] == 4 == out["assignments"]["moved"]
    assert log(b) == [f"assign | tester | {x}" for x in (f"+ {U_NEW}", f"- {OLD}", f"- {U_OLD}")]
    assert log(c) == [f"assign | tester | - {U_OLD}"]


def test_another_session_whose_id_contains_this_one_is_left_alone(root):
    longer = U_OLD + "_2"
    a = make(root, "todo_0001_a", assigned=[longer])
    out = tm.ops_move_session(OLD, NEW)
    assert entries(a) == [longer] and out["assignments"]["found"] == 0 and out["success"]


def test_which_todos_count(root):
    top = make(root, "todo_0001_done", status="Done", assigned=[U_OLD])
    deep = make(top, "todo_0002_open_below_done", assigned=[U_OLD], floor="notes.md")
    no_status = make(root, "todo_0003_no_status", status=None, assigned=[U_OLD])
    template = make(root, "template_todo_item", assigned=[U_OLD])
    data = top / "data"
    data.mkdir()
    evidence = make(data, "todo_0001_copy", assigned=[U_OLD])
    kept = [top, evidence]
    for c in ("completed", "trash"):
        (root / c).mkdir()
        (root / c / "notes.md").write_text("a container, even with notes in it\n")
        kept.append(make(root / c, "todo_0009_x", status="Triaging", assigned=[U_OLD]))
    out = tm.ops_move_session(OLD, NEW)
    assert all(entries(d) == [U_NEW] for d in (deep, no_status, template))
    assert all(entries(d) == [U_OLD] for d in kept) and out["assignments"]["found"] == 3


def test_two_todos_of_one_name_both_move(root):
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    b = make(make(root, "todo_0002_b"), "todo_0001_a", assigned=[U_OLD])
    assert tm.ops_move_session(OLD, NEW)["assignments"]["moved"] == 2
    assert entries(a) == entries(b) == [U_NEW]


@pytest.mark.parametrize("how", ["assignee", "assignee by its bare ID", "implementer"])
def test_a_review_it_may_not_take_stays_and_is_named(root, how):
    hist = f"2099-01-01T00:00:00 | In_Progress | x |\n2099-01-01T00:00:01 | Reviewing | {NEW} |\n"
    a = make(root, "todo_0001_a", reviewer=[U_OLD], assigned={"assignee": [U_NEW], "assignee by its bare ID": [NEW]}.get(how), history=hist if how == "implementer" else None)
    b = make(root, "todo_0002_b", reviewer=[U_OLD])
    before = log(a)
    out = tm.ops_move_session(OLD, NEW)
    r = out["reviewers"]
    assert not out["success"] and r["failed"] == ["todo_0001_a"] and how.split()[0] in r["errors"]["todo_0001_a"]
    assert (r["found"], r["moved"]) == (2, 1) and entries(b, "reviewer.yml") == [U_NEW]
    assert entries(a, "reviewer.yml") == [U_OLD] and log(a) == before


def test_whoever_held_both_keeps_the_review_as_today(root):
    a = make(root, "todo_0001_a", assigned=[U_OLD], reviewer=[U_OLD])
    out = tm.ops_move_session(OLD, NEW)
    assert entries(a) == [U_NEW] and entries(a, "reviewer.yml") == [U_OLD] and out["reviewers"]["failed"] == ["todo_0001_a"]


def test_a_review_the_new_session_has_already_only_loses_the_old_entry(root):
    a = make(root, "todo_0001_a", assigned=[U_NEW], reviewer=[U_NEW, U_OLD])
    assert tm.ops_move_session(OLD, NEW)["success"]
    assert entries(a, "reviewer.yml") == [U_NEW] and log(a) == [f"reviewer | tester | - {U_OLD}"]


@pytest.mark.parametrize("name,text,kind", [
    ("assigned.yml", f"{{broken {U_OLD}", "assignments"), ("assigned.yml", f"{U_OLD}\n", "assignments"),
    ("reviewer.yml", f"{{broken {U_OLD}", "reviewers")])
def test_a_damaged_list_with_the_id_in_it_is_refused_and_the_rest_moves(root, name, text, kind):
    a = make(root, "todo_0001_a")
    (a / name).write_text(text)
    b = make(root, "todo_0002_b", assigned=[U_OLD])
    out = tm.ops_move_session(OLD, NEW)
    assert not out["success"] and out[kind]["failed"] == ["todo_0001_a"] and name in out[kind]["errors"]["todo_0001_a"]
    assert (a / name).read_text() == text and entries(b) == [U_NEW] and not (a / "history.log").exists()


def test_damage_that_does_not_name_the_session_is_none_of_its_business(root):
    a = make(root, "todo_0001_a")
    (a / "assigned.yml").write_bytes(b"- \xff\xfe\n")
    assert tm.ops_move_session(OLD, NEW)["success"] and (a / "assigned.yml").read_bytes() == b"- \xff\xfe\n"


def test_a_damaged_neighbour_file_refuses_as_the_single_commands_do(root):
    a = make(root, "todo_0001_a", assigned=[U_OLD], reviewer="{broken")
    b = make(root, "todo_0002_b", reviewer=[U_OLD])
    (b / "history.log").write_bytes(b"\xff\n")
    out = tm.ops_move_session(OLD, NEW)
    assert out["assignments"]["failed"] == ["todo_0001_a"] and out["reviewers"]["failed"] == ["todo_0002_b"]
    assert entries(a) == [U_OLD] and entries(b, "reviewer.yml") == [U_OLD]


# ---- other sessions write and move meanwhile
def after_the_walk(monkeypatch, change):
    real, done = tm._hand_over, []

    def first(*a):
        if not done:
            done.append(change())
        return real(*a)
    monkeypatch.setattr(tm, "_hand_over", first)


@pytest.mark.parametrize("name,kind", [("assigned.yml", "assignments"), ("reviewer.yml", "reviewers")])
def test_what_another_session_added_since_the_walk_survives(root, monkeypatch, name, kind):
    a = make(root, "todo_0001_a")
    (a / name).write_text(f"- {U_OLD}\n")
    after_the_walk(monkeypatch, lambda: (a / name).write_text(f"- {U_OLD}\n- {U_THIRD}\n"))
    assert tm.ops_move_session(OLD, NEW)[kind]["moved"] == 1
    assert entries(a, name) == [U_THIRD, U_NEW]


OTHER_WRITERS = {
    "assign": lambda d: tm._assign_todo(d, U_THIRD), "unassign": lambda d: tm._unassign_todo(d, U_THIRD),
    "add": lambda d: tm.ops_reviewer_add("x", U_THIRD), "remove": lambda d: tm.ops_reviewer_remove("x", U_THIRD),
    "set": lambda d: tm.ops_reviewer_set("x", [U_NEW, U_THIRD])}


@pytest.mark.parametrize("verb", OTHER_WRITERS)
def test_every_other_writer_waits_for_the_swap_and_reads_its_result(root, monkeypatch, verb):
    """Two at once: the other one starts while the swap is between reading and writing."""
    name = "assigned.yml" if "assign" in verb else "reviewer.yml"
    had = [U_OLD, U_THIRD] if verb in ("unassign", "remove") else [U_OLD]
    a = make(root, "todo_0001_a", assigned=had if name == "assigned.yml" else None, reviewer=had if name == "reviewer.yml" else None)
    loaded = tm.Todo(path=a, status="Reviewing", assigned=[], reviewer=list(had))
    monkeypatch.setattr(tm, "_resolve_todo", lambda *x, **k: (loaded, None))      # as loaded before the swap
    real, other, waited = tm._write_uri_list, threading.Thread(target=OTHER_WRITERS[verb], args=(a,)), []

    def write(path, uris):
        if threading.current_thread() is not other and not waited:
            other.start()
            other.join(0.3)
            waited.append(other.is_alive())
        real(path, uris)
    monkeypatch.setattr(tm, "_write_uri_list", write)
    assert tm.ops_move_session(OLD, NEW)["success"]
    other.join(10)
    assert waited == [True] and not other.is_alive()
    assert entries(a, name) == ([U_NEW] if verb in ("unassign", "remove") else [U_NEW, U_THIRD])


@pytest.mark.parametrize("where", ["while writing", "before the swap"])
def test_a_stop_halfway_leaves_the_old_list_whole(root, monkeypatch, where):
    a = make(root, "todo_0001_a", assigned=[U_OLD, U_THIRD])
    (a / "assigned.yml").chmod(0o640)
    a.joinpath(".assigned.yml.0.tmp").write_text("somebody else's\n")
    real_open, modes = os.fdopen, []

    class Full:
        def __init__(self, fd, *x):
            self.fh = real_open(fd, *x)

        def __enter__(self):
            return self

        def __exit__(self, *x):
            self.fh.close()

        def write(self, text):
            modes.append(os.fstat(self.fh.fileno()).st_mode & 0o777)
            self.fh.write(text[:9])
            raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        def stop(*x, **k):
            raise OSError(28, "No space left on device")
        m.setattr(tm.os, *(("fdopen", Full) if where == "while writing" else ("replace", stop)))
        assert tm.ops_move_session(OLD, NEW)["assignments"]["failed"] == ["todo_0001_a"]
    assert entries(a) == [U_OLD, U_THIRD] and modes in ([], [0o600])
    assert [p.read_text() for p in a.iterdir() if p.suffix == ".tmp"] == ["somebody else's\n"]
    assert tm.ops_move_session(OLD, NEW)["success"] and entries(a) == [U_THIRD, U_NEW]
    assert (a / "assigned.yml").stat().st_mode & 0o777 == 0o640
    assert tm.ops_move_session(OLD, NEW)["assignments"]["found"] == 0


def test_the_temporary_file_is_never_somebody_elses(root, monkeypatch):
    """Even if its name is taken already: neither written to, followed, nor removed."""
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    monkeypatch.setattr(tm.secrets, "token_hex", lambda n: "taken")
    other = root / "other"
    other.write_text("keep\n")
    taken = a / ".assigned.yml.taken.tmp"
    taken.symlink_to(other)
    assert not tm.ops_move_session(OLD, NEW)["success"]
    assert other.read_text() == "keep\n" and taken.is_symlink() and entries(a) == [U_OLD]


@pytest.mark.parametrize("args", [["add", U_THIRD], ["remove", U_OLD], ["set", U_THIRD]])
def test_a_linked_reviewer_list_is_refused_by_name_in_every_form(root, monkeypatch, args, capsys):
    b = make(root, "todo_0002_b", reviewer=[U_OLD], assigned=[U_THIRD])
    a = make(root, "todo_0001_a", assigned=[U_THIRD])          # so `add` and `set` would need an override
    (a / "reviewer.yml").symlink_to(b / "reviewer.yml")
    monkeypatch.undo()
    monkeypatch.setattr(tm, "CURRENT_ROOT", root)
    verb, uri = args
    more = [] if verb == "remove" else ["--override", "made up"]
    said = tm.run_command(f"reviewer {verb} --id todo_0001_a --uri {uri} " + (more and "--override 'made up'" or ""))
    assert "is a link" in said and tm.current_exit_code() == 1
    code, out = run(["reviewer", verb, "--id", "todo_0001_a", "--uri", uri, *more], capsys)
    assert code == 1 and not out["success"] and "is a link" in out["error"]
    assert entries(b, "reviewer.yml") == [U_OLD] and log(a) == []


def test_one_being_edited_is_named_and_does_not_hold_up_the_others(root, monkeypatch):
    a, b = make(root, "todo_0001_a", assigned=[U_OLD]), make(root, "todo_0002_b", assigned=[U_OLD])
    monkeypatch.setattr(tm, "_MOVE_WAIT_S", 0.2)
    holding, let_go = threading.Event(), threading.Event()

    def edit():
        with tm.notes_lock(a):
            holding.set()
            let_go.wait(10)
    t = threading.Thread(target=edit)
    t.start()
    holding.wait(10)
    t0 = time.monotonic()
    out = tm.ops_move_session(OLD, NEW)
    took = time.monotonic() - t0
    let_go.set()
    t.join(10)
    assert took < 3 and "being edited" in out["assignments"]["errors"]["todo_0001_a"] and entries(b) == [U_NEW]
    assert tm.ops_move_session(OLD, NEW)["success"] and entries(a) == [U_NEW]


def test_another_process_that_edits_it_is_waited_for_only_so_long(root, monkeypatch):
    """flock belongs to the open file, so a second opening stands for another process."""
    import fcntl
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    monkeypatch.setattr(tm, "_MOVE_WAIT_S", 0.2)
    with open(a / ".notes.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        t0 = time.monotonic()
        out = tm.ops_move_session(OLD, NEW)
        assert time.monotonic() - t0 < 3 and "being edited" in out["assignments"]["errors"]["todo_0001_a"] and entries(a) == [U_OLD]
    assert tm.ops_move_session(OLD, NEW)["success"]


def test_a_failed_assignment_keeps_the_review_back_so_nobody_gets_both(root, monkeypatch):
    a = make(root, "todo_0001_a", assigned=[U_OLD], reviewer=[U_OLD])
    real = tm._write_uri_list

    def write(path, uris):
        if path.name == "assigned.yml":
            raise OSError(28, "No space left on device")
        real(path, uris)
    with monkeypatch.context() as m:
        m.setattr(tm, "_write_uri_list", write)
        out = tm.ops_move_session(OLD, NEW)
    assert entries(a, "reviewer.yml") == [U_OLD] and "has to move first" in out["reviewers"]["errors"]["todo_0001_a"]
    again = tm.ops_move_session(OLD, NEW)
    assert entries(a) == [U_NEW] and entries(a, "reviewer.yml") == [U_OLD] and "assignee" in again["reviewers"]["errors"]["todo_0001_a"]


def test_a_list_that_is_a_link_is_refused(root):
    done = make(root, "todo_0001_done", status="Done", assigned=[U_OLD])
    a = make(root, "todo_0002_a")
    (a / "assigned.yml").symlink_to(done / "assigned.yml")
    out = tm.ops_move_session(OLD, NEW)
    assert "link" in out["assignments"]["errors"]["todo_0002_a"] and entries(done) == [U_OLD] and not out["success"]


@pytest.mark.parametrize("dry", [False, True])
def test_the_tool_moves_no_todo_meanwhile(root, monkeypatch, dry):
    make(root, "todo_0001_a", assigned=[U_OLD])
    real, held = tm._names_session, []

    def look(*a):
        held.append(str(tm._id_alloc().lock_path(tm._todo_id_type(), root)) in tm._id_alloc()._holds())
        return real(*a)
    monkeypatch.setattr(tm, "_names_session", look)
    tm.ops_move_session(OLD, NEW, dry_run=dry)
    assert held and all(held)


def test_a_busy_lock_moves_nothing_and_says_so(root, monkeypatch):
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    monkeypatch.setattr(tm, "_TODO_ID_LOCK_TIMEOUT_S", 0.1)
    holding, let_go = threading.Event(), threading.Event()

    def hold():
        with tm._todo_id_lock(root):
            holding.set()
            let_go.wait(10)
    t = threading.Thread(target=hold)
    t.start()
    holding.wait(10)
    out = tm.ops_move_session(OLD, NEW)
    let_go.set()
    t.join(10)
    assert not out["success"] and "nothing was moved" in out["error"] and entries(a) == [U_OLD]


def test_a_todo_moved_by_hand_under_one_already_looked_at_is_found_there(root, monkeypatch):
    early, z = make(root, "todo_0001_early"), make(root, "todo_0009_z", assigned=[U_OLD])
    after_the_walk(monkeypatch, lambda: z.rename(early / z.name))
    out = tm.ops_move_session(OLD, NEW)
    assert out["success"] and out["assignments"]["moved"] == 1 and entries(early / z.name) == [U_NEW]


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("what", ["the folder", "the list"])
def test_what_vanishes_during_the_look_is_looked_for_again(root, monkeypatch, what, dry):
    early, z = make(root, "todo_0001_early", assigned=[U_THIRD]), make(root, "todo_0009_z", assigned=[U_OLD])
    real, done = tm._names_session, []

    def look(path, sid):
        if not done and (what == "the folder" or path.parent == z):
            done.append(z.rename(early / z.name))
        return real(path, sid)
    monkeypatch.setattr(tm, "_names_session", look)
    out = tm.ops_move_session(OLD, NEW, dry_run=dry)
    assert out["success"] and out["assignments"]["found"] == 1 and entries(early / z.name) == [U_OLD if dry else U_NEW]


@pytest.mark.parametrize("dry", [False, True])
def test_a_todo_moved_while_its_list_is_being_read_is_not_taken_for_empty(root, monkeypatch, dry):
    early, z = make(root, "todo_0001_early"), make(root, "todo_0009_z", assigned=[U_OLD])
    real, done = Path.read_bytes, []

    def read(p):
        data = real(p)
        if p == z / "assigned.yml" and not done:
            done.append(z.rename(early / z.name))
        return data
    monkeypatch.setattr(Path, "read_bytes", read)
    out = tm.ops_move_session(OLD, NEW, dry_run=dry)
    assert done and out["assignments"]["found"] and entries(early / z.name) == [U_OLD if dry else U_NEW]


@pytest.mark.parametrize("dry", [False, True])
def test_something_that_vanishes_every_time_is_never_taken_for_nothing(root, monkeypatch, dry):
    make(root, "todo_0001_a", assigned=[U_OLD])
    monkeypatch.setattr(tm, "_names_session", lambda *a: (_ for _ in ()).throw(FileNotFoundError()))
    out = tm.ops_move_session(OLD, NEW, dry_run=dry)
    assert not out["success"] and "todo_0001_a" in out["unread"][0]


def test_many_that_fail_do_not_use_up_the_looks_for_the_rest(root, monkeypatch):
    bad = [make(root, f"todo_000{n}_x", assigned=[U_OLD]) for n in range(1, 6)]
    last = make(root, "todo_0009_z", assigned=[U_OLD])
    real = tm._write_uri_list

    def write(path, uris):
        if path.parent in bad:
            raise PermissionError(13, "Permission denied")
        real(path, uris)
    monkeypatch.setattr(tm, "_write_uri_list", write)
    out = tm.ops_move_session(OLD, NEW)
    assert entries(last) == [U_NEW] and len(out["assignments"]["failed"]) == 5


def test_an_entry_that_keeps_coming_back_is_named(root, monkeypatch):
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    real = tm._hand_over

    def back(*x):
        done = real(*x)
        (a / "assigned.yml").write_text(f"- {OLD}\n")
        return done
    monkeypatch.setattr(tm, "_hand_over", back)
    out = tm.ops_move_session(OLD, NEW)
    assert not out["success"] and out["assignments"]["failed"] == ["todo_0001_a"]


@pytest.mark.parametrize("what", ["given up", "finished"])
def test_what_changed_hands_or_finished_since_the_walk_is_left(root, monkeypatch, what):
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    change = (lambda: (a / "assigned.yml").write_text(f"- {U_THIRD}\n")) if what == "given up" else (lambda: (a / "Done.status").touch())
    after_the_walk(monkeypatch, change)
    out = tm.ops_move_session(OLD, NEW)
    assert out["success"] and out["assignments"]["gone"] == ["todo_0001_a"] and out["assignments"]["moved"] == 0
    assert entries(a) == ([U_THIRD] if what == "given up" else [U_OLD]) and log(a) == []


def test_an_assignment_made_since_the_walk_still_bars_the_review(root, monkeypatch):
    a = make(root, "todo_0001_a", reviewer=[U_OLD])
    after_the_walk(monkeypatch, lambda: (a / "assigned.yml").write_text(f"- {U_NEW}\n"))
    assert tm.ops_move_session(OLD, NEW)["reviewers"]["failed"] == ["todo_0001_a"]


def test_one_that_cannot_be_written_does_not_stop_the_others(root, monkeypatch):
    a, b = (make(root, f"todo_000{n}_x", assigned=[U_OLD]) for n in (1, 2))
    real = tm._write_uri_list

    def write(path, uris):
        if path.parent == a:
            raise PermissionError(13, "Permission denied")
        real(path, uris)
    monkeypatch.setattr(tm, "_write_uri_list", write)
    out = tm.ops_move_session(OLD, NEW)
    assert out["assignments"]["failed"] == ["todo_0001_x"] and entries(a) == [U_OLD] and entries(b) == [U_NEW]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may list everything")
def test_a_folder_that_cannot_be_listed_is_not_taken_for_empty(root):
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    a.chmod(0)
    try:
        out = tm.ops_move_session(OLD, NEW)
    finally:
        a.chmod(0o755)
    assert not out["success"] and "todo_0001_a" in out["unread"][0]


def test_a_history_that_cannot_be_written_is_said(root, monkeypatch):
    make(root, "todo_0001_a", assigned=[U_OLD])
    answers = [False, True]                                     # the first of the two lines is lost
    monkeypatch.setattr(tm, "append_history", lambda *a, **k: answers.pop(0))
    out = tm.ops_move_session(OLD, NEW)
    assert out["success"] and out["not_logged"] == ["todo_0001_a"]


def test_the_dry_run_finds_and_changes_nothing(root):
    make(root, "todo_0001_a", assigned=[U_OLD], reviewer=[U_OLD])
    def files():
        return {p: p.read_text() for p in root.rglob("*") if p.is_file() and p.name != ".todo_id.lock"}
    before = files()
    out = tm.ops_move_session(OLD, NEW, dry_run=True)
    assert out["dry_run"] and [out[k]["found"] for k in ("assignments", "reviewers")] == [1, 1] and out["assignments"]["moved"] == 0
    assert files() == before


def test_another_root_can_be_named(root, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    a, b = make(root, "todo_0001_a", assigned=[U_OLD]), make(other, "todo_0001_a", assigned=[U_OLD])
    assert tm.ops_move_session(OLD, NEW, root=other)["success"] and entries(a) == [U_OLD] and entries(b) == [U_NEW]
    assert "not found" in tm.ops_move_session(OLD, NEW, root=tmp_path / "none")["error"]


@pytest.mark.parametrize("ids", [("", NEW), (OLD, ""), (OLD, OLD), (OLD, U_OLD), (OLD, f"uai://project/{NEW}"), (OLD, "two words"), (None, NEW), (OLD, "Keystone"), (OLD, NEW + "x9")])
def test_ids_that_make_no_sense_are_refused(root, ids):
    a = make(root, "todo_0001_a", assigned=[U_OLD])
    out = tm.ops_move_session(*ids)
    assert out["argument_error"] and not out["success"] and entries(a) == [U_OLD]


# ---- the command, in both modes
def run(args, capsys):
    try:
        tm.run_json_command(args)
        code = 0
    except SystemExit as e:
        code = e.code
    return code, json.loads(capsys.readouterr().out)


def test_the_json_command_and_its_exit_codes(root, capsys):
    make(root, "todo_0001_a", assigned=[U_OLD])
    code, out = run(["move-session", OLD, NEW, "--dry-run"], capsys)
    assert code == 0 and out["dry_run"] and out["assignments"]["found"] == 1
    assert run(["move-session", OLD, NEW], capsys)[1]["assignments"]["moved"] == 1
    make(root, "todo_0002_b", assigned=[U_NEW], reviewer=[U_OLD])
    code, out = run(["move-session", OLD, NEW], capsys)
    assert code == 1 and out["reviewers"]["failed"] == ["todo_0002_b"]
    for bad in ([OLD], [OLD, NEW, THIRD], [OLD, NEW, "--dryrun"], [OLD, "--dryrun"], ["--dryrun", NEW], []):
        assert run(["move-session", *bad], capsys)[0] == 2


def test_the_text_command(root, monkeypatch):
    tm.Colors.disable()                                        # `root` fails the test if it loads all todos
    make(root, "todo_0001_a", assigned=[U_OLD])
    make(root, "todo_0002_b", assigned=[U_NEW], reviewer=[U_OLD])
    text = tm.run_command(f"move-session {OLD} {NEW}")
    assert "assigned: 1 found, 1 moved, 0 failed" in text and re.search(r"NOT MOVED todo_0002_b: .*assignee", text)
    assert tm.current_exit_code() == 1
    (root / "todo_0002_b" / "reviewer.yml").unlink()
    assert "0 found" in tm.run_command(f"move-session claude_cli_auto_9ab3 {NEW}") and tm.current_exit_code() == 0
    assert "Usage" in tm.run_command("move-session one") and tm.current_exit_code() == 2
