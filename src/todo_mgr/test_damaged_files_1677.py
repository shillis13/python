"""todo_1677: one todo file that can't be read must not break every command.

The damaged todo still loads under its folder name, every command names the damage, and a command that writes the
damaged file or whose check reads it refuses and changes nothing. Temporary todo root only.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402

BAD_BYTES = b"# A title\n\ncut \x80\xa6 here\n"          # the real case: half of a three-byte character
BAD_AT = BAD_BYTES.index(b"\x80")
ALICE, BOB = "uai://session/alice", "uai://session/bob"
DAMAGED, HEALTHY = "todo_0001_damaged", "todo_0002_healthy"
DAMAGE = {
    "notes.md": BAD_BYTES,
    "summary": b"one \xff line\n",
    "assigned.yml": b"- 'uai://session/alice\n",          # quote never closed
    "reviewer.yml": b"\xff\xfe",
    "origin.yml": b"created_by: [\n",
    "history.log": b"2026-12-01 | In_Progress | \x80 | \n",
}


def _todo(root: Path, name: str, status: str = "Ready") -> Path:
    d = root / name
    d.mkdir()
    (d / "notes.md").write_text(f"# Title of {name}\n\n## Contents\n\n### Notes\n\nbody\n")
    (d / f"{status}.status").touch()
    (d / "assigned.yml").write_text(f"- {ALICE}\n")
    (d / "origin.yml").write_text("created_by: someone\ncreated_at: '2026-12-01T10:00:00-05:00'\n")
    (d / "history.log").write_text("2026-12-01T10:00:00-05:00 | Ready | someone | \n")
    return d


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "todos"
    r.mkdir()
    _todo(r, DAMAGED)
    _todo(r, HEALTHY)
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    monkeypatch.setenv("TODO_ACTOR", "tester")
    monkeypatch.setattr(tm, "_SPAWN_NOTIFIER", lambda *a: pytest.fail("a test must not notify anyone"))
    return r


def _damage(root: Path, name: str, todo: str = DAMAGED) -> Path:
    d = root / todo
    if name == "summary":                                 # only read when the notes give no summary
        (d / "notes.md").unlink()
    (d / name).write_bytes(DAMAGE[name])
    return d


def _digest(d: Path) -> dict:
    return {str(p.relative_to(d)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(d.rglob("*")) if p.is_file() and p.name != ".notes.lock"}


def _run(root: Path, *args: str, as_json: bool = True, stdin: str = "") -> subprocess.CompletedProcess:
    env = dict(os.environ, TODO_ROOT=str(root), TODO_ACTOR="tester", PYTHONPATH=str(HERE.parent))
    cmd = [sys.executable, str(HERE / "todo_mgr.py"), "--no-color", "--root", str(root)]
    return subprocess.run([*cmd, *(["--json"] if as_json else []), *args], capture_output=True, text=True, env=env,
                          timeout=60, input=stdin)


# --- it loads, and says so ---

@pytest.mark.parametrize("name", sorted(DAMAGE))
def test_every_listing_still_works_and_names_the_damaged_file(root, name):
    _damage(root, name)
    for args in (["list"], ["kanban"], ["find", "*"], ["assigned", "0002"], ["get", "0002"], ["history", "0002"]):
        out = _run(root, *args)
        assert out.returncode == 0, (args, out.stdout, out.stderr)
        errors = json.loads(out.stdout)["load_errors"]
        assert [(e["todo"], e["path"], e["file"]) for e in errors] == [(DAMAGED, DAMAGED, name)]
        assert out.stderr.splitlines() == [
            f"todo_mgr: {DAMAGED} {name} unreadable: {errors[0]['error']}; {errors[0]['effect']}"]


@pytest.mark.parametrize("name", sorted(DAMAGE))
@pytest.mark.parametrize("args", [["list"], ["kanban"], ["tree"], ["view", "0001"], ["json"], ["assigned", "0001"]])
def test_text_commands_work_and_name_it_on_stderr_only(root, name, args):
    _damage(root, name)
    out = _run(root, *args, as_json=False)
    assert out.returncode == 0, out.stdout + out.stderr
    assert out.stderr.startswith(f"todo_mgr: {DAMAGED} {name} unreadable: ") and out.stderr.count("\n") == 1


def test_a_healthy_tree_is_reported_exactly_as_before(root):
    out = _run(root, "list")
    data = json.loads(out.stdout)
    assert set(data) == {"todos", "count"} and out.stderr == ""
    assert not any("load_error" in t for t in data["todos"])


def test_damaged_notes_show_the_folder_name_and_the_byte(root):
    _damage(root, "notes.md")
    data = json.loads(_run(root, "list").stdout)
    shown = {t["path"].split("/")[-1]: t for t in data["todos"]}
    assert shown[DAMAGED]["title"] == DAMAGED
    assert shown[DAMAGED]["load_error"] == f"notes.md: invalid UTF-8 at byte {BAD_AT}"
    assert shown[DAMAGED]["assigned"] == [ALICE]          # the rest of it is still read
    assert shown[HEALTHY]["title"] == f"Title of {HEALTHY}" and "load_error" not in shown[HEALTHY]
    assert data["load_errors"][0]["offset"] == BAD_AT


def test_the_byte_is_its_place_in_the_file_even_past_the_read_buffer(root):
    d = root / DAMAGED
    (d / "notes.md").write_bytes(b"# T\n" + b"x\n" * 50_000 + b"\x80")
    tm.load_todos()
    assert tm._LAST_LOAD_ERRORS[0]["offset"] == 100_004


def test_several_damaged_files_are_all_named(root):
    for name in ("notes.md", "assigned.yml", "history.log"):
        _damage(root, name)
    _damage(root, "reviewer.yml", HEALTHY)
    tm.load_todos()
    assert [(e["todo"], e["file"]) for e in tm._LAST_LOAD_ERRORS] == [
        (DAMAGED, "assigned.yml"), (DAMAGED, "history.log"), (DAMAGED, "notes.md"), (HEALTHY, "reviewer.yml")]


@pytest.mark.parametrize("name, text", [
    ("assigned.yml", "uai://session/alice"),              # a bare string used to load as a list of letters
    ("assigned.yml", "owner: alice"),
    ("reviewer.yml", "- 12"),
    ("origin.yml", "- a list"),
])
def test_yaml_of_the_wrong_shape_is_damage(root, name, text):
    (root / DAMAGED / name).write_text(text)
    tm.load_todos()
    assert [e["file"] for e in tm._LAST_LOAD_ERRORS] == [name] and "expected" in tm._LAST_LOAD_ERRORS[0]["error"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
def test_a_file_without_read_permission_is_damage(root):
    f = root / DAMAGED / "assigned.yml"
    f.chmod(0)
    try:
        assert len(tm.load_todos()) == 2
        assert tm._LAST_LOAD_ERRORS[0]["error"] == "Permission denied"
    finally:
        f.chmod(0o644)


@pytest.mark.parametrize("name", ["assigned.yml", "history.log"])
def test_a_file_that_goes_away_while_it_is_read_is_absent_not_damaged(root, monkeypatch, name):
    # Another session moves or completes the todo between the check that the file is there and the read.
    real = Path.read_text

    def read_text(self, *a, **k):
        if self.name == name and self.parent.name == DAMAGED:
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", read_text)
    todo = tm.load_todos()[root / DAMAGED]
    assert todo.load_errors == [] and tm._LAST_LOAD_ERRORS == []
    assert tm._file_error(root / DAMAGED, name) is None


@pytest.mark.parametrize("name", ["assigned.yml", "reviewer.yml", "origin.yml"])
def test_very_deeply_nested_yaml_is_damage_not_a_crash(root, name):
    d = root / DAMAGED
    (d / name).write_text("[" * 20_000)
    out = _run(root, "list")
    assert out.returncode == 0, out.stdout[-300:] + out.stderr[-300:]
    assert [(e["file"], e["error"]) for e in json.loads(out.stdout)["load_errors"]] == [(name, "invalid YAML: nested too deeply")]
    if name == "origin.yml":
        assert tm.read_origin(d) == {}
    assert _run(root, "status", "--id", "0001", "--status", "In_Progress").returncode == (0 if name == "origin.yml" else 1)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read anything")
def test_a_duplicate_that_fails_leaves_no_half_copied_todo(root):
    f = root / DAMAGED / "assigned.yml"
    f.chmod(0)
    try:
        assert tm.ops_duplicate("0001", "0009_copy")["success"] is False
        assert sorted(p.name for p in root.iterdir() if p.name.startswith("todo_")) == [DAMAGED, HEALTHY]
    finally:
        f.chmod(0o644)


def test_a_failed_duplicate_never_removes_a_todo_another_session_made(root, monkeypatch):
    # Tenon's case: they create a todo of that name after our "already exists" check, before we hold the lock.
    theirs, real = root / "todo_0009_copy", tm._todo_id_lock

    def lock():
        theirs.mkdir()
        (theirs / "notes.md").write_text("# Theirs\nhours of work\n")
        (theirs / "Ready.status").touch()
        return real()
    monkeypatch.setattr(tm, "_todo_id_lock", lock)
    out = tm.ops_duplicate("0002", "0009_copy")
    assert out == {"success": False, "error": "Already exists: todo_0009_copy"}
    assert (theirs / "notes.md").read_text() == "# Theirs\nhours of work\n"
    assert sorted(p.name for p in theirs.iterdir()) == ["Ready.status", "notes.md"]


def test_a_duplicate_that_works_is_a_whole_copy(root):
    (root / HEALTHY / "data").mkdir(exist_ok=True)
    (root / HEALTHY / "data" / "f.txt").write_text("x")
    assert tm.ops_duplicate("0002", "0009_copy")["success"] is True
    was, now = ({p.relative_to(root / n).as_posix() for p in (root / n).rglob("*") if p.suffix != ".status"}
                for n in (HEALTHY, "todo_0009_copy"))
    assert was <= now and (root / "todo_0009_copy" / "data" / "f.txt").read_text() == "x"


def test_the_notice_goes_once_the_file_is_fixed(root):
    d = _damage(root, "notes.md")
    tm.load_todos()
    (d / "notes.md").write_text("# Fixed\n")
    assert tm.load_todos()[d].title == "Fixed" and tm._LAST_LOAD_ERRORS == []


# --- owner and reviewer listings don't lose the todo ---

def test_a_list_by_owner_reports_the_todo_whose_owners_are_unreadable(root):
    _damage(root, "assigned.yml")
    data = json.loads(_run(root, "list", "--assigned", ALICE).stdout)
    assert [t["id"] for t in data["todos"]] == ["todo_0002"]
    assert [(e["todo"], e["effect"]) for e in data["load_errors"]] == [(DAMAGED, "owners unreadable")]


def test_owner_and_reviewer_listings_never_say_nobody(root):
    _damage(root, "assigned.yml")
    _damage(root, "reviewer.yml")
    owners = _run(root, "assigned", "0001", as_json=False).stdout
    reviewers = _run(root, "reviewer", "show", "0001", as_json=False).stdout
    assert "Owners unreadable" in owners and "No assignments" not in owners
    assert "Reviewers unreadable" in reviewers and "No reviewer" not in reviewers
    assert json.loads(_run(root, "assigned", "0001").stdout)["load_error"].startswith("assigned.yml: ")
    assert json.loads(_run(root, "reviewer", "show", "0001").stdout)["load_error"].startswith("reviewer.yml: ")
    view = _run(root, "view", "0001", as_json=False).stdout
    assert "owners unreadable" in view and "reviewers unreadable" in view


# --- refusals: nothing changes ---

STATUS = [["status", "--id", "0001", "--status", "In_Progress"],
          ["status", "--id", "0001", "--status", "Cancelled", "--override", "because"],
          ["complete", "0001", "--override", "because"]]
OWNERS = [["assign", "0001", BOB], ["unassign", "0001", ALICE], ["reviewer", "remove", "0001", BOB]]
REVIEWERS = [["reviewer", "add", "0001", BOB], ["reviewer", "set", "0001", BOB],
             ["reviewer", "add", "0001", BOB, "--override", "because"]]
NOTES = [["update", "--id", "0001", "--section", "Notes", "--content", "new"],
         ["update", "--id", "0001", "--section", "Notes", "--content", "new", "--append"],
         ["get-section", "0001", "Notes"]]
REFUSED = [(name, args) for name, cmds in {
    "assigned.yml": STATUS + OWNERS + REVIEWERS,
    "reviewer.yml": STATUS + OWNERS + REVIEWERS,
    "history.log": REVIEWERS,
    "notes.md": NOTES,
}.items() for args in cmds]


@pytest.mark.parametrize("name, args", REFUSED)
def test_a_command_that_needs_the_damaged_file_refuses(root, name, args):
    d = _damage(root, name)
    before = _digest(root)
    out = _run(root, *args)
    result = json.loads(out.stdout)
    error = result.get("error") or result["results"][0]["error"]
    assert out.returncode == 1 and result["success"] is False
    assert f"{d.name}: {name}" in error and "can't be read" in error
    assert _digest(root) == before


@pytest.mark.parametrize("args", [
    ["set-notes", "0001", "--content", "new"], ["edit", "0001", "title", "New"], ["edit", "0001", "description", "New"],
    ["edit", "0001", "notes", "New"], ["edit", "0001"], ["link", "0001", "0002"], ["duplicate", "0001", "copy"],
    ["migrate", "0001"],
])
def test_text_commands_that_write_damaged_notes_refuse(root, args):
    _damage(root, "notes.md")
    before = _digest(root)
    out = _run(root, *args, as_json=False)
    assert f"invalid UTF-8 at byte {BAD_AT}" in out.stdout + out.stderr.split("todo_mgr: ")[0]
    assert _digest(root) == before and not (root / DAMAGED / "data").exists() and not (root / "todo_copy").exists()
    assert out.returncode == 1


def test_the_text_status_command_refuses_too(root):
    _damage(root, "assigned.yml")
    out = _run(root, "status", "in_progress", "0001", as_json=False)
    assert out.returncode == 1 and "assigned.yml" in out.stderr.splitlines()[0]
    assert (root / DAMAGED / "Ready.status").exists()


def test_a_stale_hash_is_still_the_first_line_of_stderr(root):
    # UAI todo_1707 reads the FIRST stderr line. The damage notice must never come before it.
    _damage(root, "assigned.yml", HEALTHY)
    out = _run(root, "set-notes", "0001", "--content", "x", "--expect-sha256", "0" * 64, as_json=False)
    assert out.returncode == 3 and out.stderr.startswith("conflict: notes.md changed on disk")
    assert out.stderr.splitlines()[-1].startswith(f"todo_mgr: {HEALTHY} assigned.yml unreadable")


def test_set_notes_refuses_damaged_notes_even_with_the_right_hash(root):
    d = _damage(root, "notes.md")
    sha = hashlib.sha256((d / "notes.md").read_bytes()).hexdigest()
    out = _run(root, "set-notes", "0001", "--content", "x", "--expect-sha256", sha, as_json=False)
    assert out.returncode == 1 and out.stderr.startswith("read_error: ")
    assert (d / "notes.md").read_bytes() == BAD_BYTES


@pytest.mark.parametrize("name", ["origin.yml", "history.log"])
def test_migrate_all_skips_the_damaged_todo_and_does_the_rest(root, name):
    d = _damage(root, name)
    for t in (DAMAGED, HEALTHY):
        (root / t / "notes.md").write_text("# T\n\n## Description\n\nwords\n")
    before = _digest(d)
    out = _run(root, "migrate", "--all", as_json=False)
    assert name in out.stderr.split("todo_mgr: ")[0] and out.returncode == 1 and _digest(d) == before
    assert "## Contents" in (root / HEALTHY / "notes.md").read_text()


def test_a_refused_status_gives_its_own_reason_not_another_todos_damage(root):
    # The workflow tools show the top-level error, or stderr when there is none.
    _damage(root, "notes.md", HEALTHY)
    _damage(root, "assigned.yml")
    result = json.loads(_run(root, "status", "--id", "0001", "--status", "In_Progress").stdout)
    assert result["error"] == result["results"][0]["error"] and DAMAGED in result["error"]


# --- previews say what the real command would do ---

def test_previews_say_it_would_be_refused_and_no_override_helps(root):
    _damage(root, "assigned.yml")
    for args in (["check-transition", "0001", "In_Progress"], ["reviewer", "check", "0001", BOB]):
        r = json.loads(_run(root, *args).stdout)
        assert r["success"] and r["allowed"] is False and r["override_would_be_required"] is False
        assert "assigned.yml" in r["would_refuse_reason"]


def test_reviewer_check_agrees_with_reviewer_add_on_a_damaged_history(root):
    _damage(root, "history.log")
    assert tm.ops_reviewer_check("0001", BOB)["allowed"] is tm.ops_reviewer_add("0001", BOB)["success"] is False


# --- what still works ---

@pytest.mark.parametrize("name", ["notes.md", "summary", "origin.yml"])
def test_a_status_change_works_when_no_check_reads_the_damaged_file(root, name):
    d = _damage(root, name)
    result = tm.ops_status(["0001"], "In_Progress")
    assert result["success"] and (d / "In_Progress.status").exists() and "warning" not in result["results"][0]
    assert (d / name).read_bytes() == DAMAGE[name]


@pytest.mark.parametrize("args", [["tag", "add", "0001", "x"], ["flag", "add", "0001", "x"], ["move", "0001", "to", "0002"],
                                  ["trash", "0001"]])
@pytest.mark.parametrize("name", sorted(DAMAGE))
def test_other_commands_on_the_damaged_todo_work(root, name, args):
    _damage(root, name)
    out = _run(root, *args)
    assert out.returncode == 0, out.stdout + out.stderr


@pytest.mark.parametrize("name", sorted(DAMAGE))
def test_the_other_todos_are_unaffected(root, name):
    _damage(root, name)
    for args in (["status", "--id", "0002", "--status", "In_Progress"], ["assign", "0002", BOB],
                 ["update", "--id", "0002", "--section", "Notes", "--content", "new"]):
        out = _run(root, *args)
        assert out.returncode == 0, out.stdout + out.stderr


# --- a damaged history never blocks a status change, but the skipped check is said (todo_0718) ---

@pytest.mark.parametrize("damage, how", [("bytes", "only covered the readable part"), ("folder", "was skipped")])
@pytest.mark.parametrize("enforce", ["", "1"])
def test_a_damaged_history_lets_the_move_through_and_says_the_check_was_missed(root, monkeypatch, damage, how, enforce):
    monkeypatch.setenv("TODO_0718_ENFORCE", enforce)
    d = root / DAMAGED
    (d / "Ready.status").rename(d / "Reviewing.status")
    if damage == "bytes":
        _damage(root, "history.log")
    else:
        (d / "history.log").unlink()
        (d / "history.log").mkdir()
    preview = tm.ops_check_transition("0001", "Testing")
    assert preview["allowed"] and how in preview["warning"]
    row = tm.ops_status(["0001"], "Testing")["results"][0]
    assert row["success"] and "approving your own work" in row["warning"] and row["warning"].endswith(how)
    (d / "Testing.status").rename(d / "Reviewing.status")
    text = _run(root, "status", "testing", "0001", as_json=False)
    assert text.returncode == 0 and how in text.stdout


def test_the_missed_check_is_said_only_where_that_check_applies(root):
    d = _damage(root, "history.log")
    assert "warning" not in tm.ops_status(["0001"], "In_Progress")["results"][0]
    assert "warning" not in tm.ops_status(["0001"], "Reviewing")["results"][0]
    assert "warning" not in tm.ops_status(["0001"], "Blocked")["results"][0]
    assert (d / "Blocked.status").exists()


def test_completing_with_a_damaged_history_says_so(root):
    d = _damage(root, "history.log")
    (d / "Ready.status").rename(d / "Testing.status")
    assert "readable part" in tm.ops_complete("0001")["warning"]


# --- comments live in history.log ---

def test_a_comment_works_on_damaged_notes_and_refuses_on_a_damaged_history(root):
    d = _damage(root, "notes.md")
    (d / "assigned.yml").unlink()
    assert tm.ops_comment("0001", "hello")["success"]
    _damage(root, "history.log")
    result = tm.ops_comment("0001", "again")
    assert result["success"] is False and "history.log" in result["error"]
    assert (d / "history.log").read_bytes() == DAMAGE["history.log"]


def test_a_comment_says_when_the_owners_could_not_be_read(root):
    d = _damage(root, "assigned.yml")
    result = tm.ops_comment("0001", "hello")
    assert result["success"] and "assigned.yml" in result["owners_unreadable"]
    text = _run(root, "comment", "0001", "--text", "hi", as_json=False).stdout
    assert "Nobody was notified: assigned.yml can't be read" in text and "has no assignee" not in text
    assert (d / "history.log").read_text().count("| comment |") == 2


# --- validate ---

def test_validate_reports_each_unreadable_file(root):
    _damage(root, "notes.md")
    _damage(root, "reviewer.yml", HEALTHY)
    out = _run(root, "validate")
    data = json.loads(out.stdout)
    assert out.returncode == 1 and data["valid"] is False
    assert [(i["id"], i["file"], i["offset"]) for i in data["issues"] if i["type"] == "unreadable_file"] == [
        (DAMAGED, "notes.md", BAD_AT), (HEALTHY, "reviewer.yml", 0)]
    assert "[UNREADABLE]" in _run(root, "validate", as_json=False).stderr
