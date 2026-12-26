#!/usr/bin/env python3
"""todo_1665: a todo's commits, by commit ID, and the rule that keeps event lines from being read as statuses.

Temporary todo folders and temporary git repos only.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import todo_mgr as tm  # noqa: E402

GIT_ENV = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
FOLDERS = {"ai_root": ".", "ai_general": "ai_general", "ai_comms": "ai_comms", "ai_memories": "ai_memories",
           "transcript-adapters": "transcript-adapters"}
ALL = [*FOLDERS, "bin_python"]


class World:
    """A made-up AI_ROOT with its repos, and a todo root."""

    def __init__(self, tmp):
        self.ai, self.home, self.clock = tmp / "ai", tmp / "home", 0
        self.home.mkdir()
        for name in ALL:
            p = self.repo(name)
            p.mkdir(parents=True, exist_ok=True)
            self.git(name, "init", "-q", "-b", "main")
            self.commit("start", name)
        self.root = tmp / "todos"
        for n in ("todo_0019_low", "todo_0190_low_too", "todo_1436_one", "todo_1437_two", "todo_1440_three"):
            (self.root / n).mkdir(parents=True)
            (self.root / n / "Ready.status").touch()
            (self.root / n / "notes.md").write_text("# x\n")

    def repo(self, name):
        return self.home / "bin/all_languages/python" if name == "bin_python" else self.ai / FOLDERS[name]

    def git(self, name, *args):
        self.clock += 1
        when = f"2026-01-01T00:{self.clock // 60:02d}:{self.clock % 60:02d}+00:00"
        return subprocess.run(["git", "-C", str(self.repo(name)), *args], check=True, capture_output=True, text=True,
                              env={**GIT_ENV, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}).stdout.strip()

    def publish(self, name="ai_general"):
        self.git(name, "update-ref", "refs/remotes/origin/main", "HEAD")

    def commit(self, message, name="ai_general", publish=True):
        self.git(name, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-m", message)
        if publish:
            self.publish(name)
        return self.git(name, "rev-parse", "HEAD")

    def todo(self, number):
        return next(self.root.glob(f"todo_{number}_*"))

    def history(self, number):
        f = self.todo(number) / "history.log"
        return f.read_text() if f.exists() else ""


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = World(tmp_path)
    monkeypatch.setattr(tm, "_AI_ROOT", world.ai)
    monkeypatch.setenv("HOME", str(world.home))
    monkeypatch.setenv("TODO_ACTOR", "tester")
    monkeypatch.setattr(tm, "CURRENT_ROOT", tm.CURRENT_ROOT)            # put back afterwards
    tm.set_current_root(world.root)
    return world


def shas(result):
    assert result["success"], result
    return [c["sha"] for c in result["commits"]]


# ---- event lines are never statuses, wherever they stand

@pytest.mark.parametrize("kind", ["commit", "note", "comment", "assign", "some_later_kind"])
def test_an_event_line_never_becomes_the_status_a_blocked_todo_returns_to(tmp_path, kind):
    for status, who in [("In_Progress", "ann"), (kind, "gg"), ("Blocked", "ann"), (kind, "gg")]:
        tm.append_history(tmp_path, status, session=who, note="ai_general " + "a" * 40)
    assert tm._prior_status_before_blocked(tmp_path) == "In_Progress"


@pytest.mark.parametrize("kind", ["commit", "note", "some_later_kind"])
def test_an_event_line_never_hides_who_built_it(tmp_path, kind):
    """The separation-of-duties check asks who moved In_Progress to Reviewing."""
    for status, who in [("Ready", "ann"), (kind, "gg"), ("In_Progress", "ann"), (kind, "gg"), (kind, "gg"), ("Reviewing", "ann"), (kind, "gg")]:
        tm.append_history(tmp_path, status, session=who)
    assert tm._actors_who_moved(tmp_path, "In_Progress", "Reviewing") == {"ann"}


def test_older_real_statuses_and_unreadable_lines_still_count_as_before(tmp_path):
    kinds = ["Needs_Derivation", "Hold", "Working", "Design", "Testing", ""]
    assert [e["status"] for e in tm._status_entries([{"status": k} for k in kinds])] == kinds


def test_a_commit_line_does_not_date_an_old_todo(tmp_path):
    (tmp_path / "history.log").write_text(f"2026-12-24T09:00:00-05:00 | commit | gg | ai_general {'a' * 40}\n")
    tm._migrate_backfill_origin(tmp_path, dry_run=False, fallback_ts="2026-03-01")
    assert str(tm.read_origin(tmp_path)["created_at"]).startswith("2026-03-01")


# ---- finding commits

def test_commits_are_found_by_their_label_oldest_first_across_repos(w):
    a = w.commit("one\n\nTodo: todo_1436\n")
    b = w.commit("two\n\nTodo: todo_1436\n", "ai_comms")
    c = w.commit("three\n\nTodo: todo_1436\n", "bin_python")
    r = tm.ops_commits("todo_1436")
    assert shas(r) == [a, b, c] and r["complete"] and not r["unread"] and r["searched"] == ALL
    assert [x["repo"] for x in r["commits"]] == ["ai_general", "ai_comms", "bin_python"]
    assert {(x["source"], x["published"]) for x in r["commits"]} == {("label", True)} and r["commits"][0]["subject"] == "one"


@pytest.mark.parametrize("message", [
    "x\n\nTodo: todo_1436\n\nRequested-By: someone\n\nmore words\n",       # git's own parser misses this one
    "x\n\nTodo: todo_1437, todo_1436\n", "x\n\nTodo: todo_1437 todo_1436\n", "x\n\nTodo: todo_1437\nTodo: todo_1436\n",
    "x\n\nTodos: todo_1437, todo_1436\n", "x\n\nTodo:todo_1436\n", "x\n\nTodo: todo_1436 (second half)\n",
    "x\n\nTodo: todo_1436_memorex_tell_clicks-from-drags\n", "x\n\nTodo: todo_1437_two, todo_1436_one\n"])
def test_label_forms_that_count(w, message):
    a = w.commit(message)
    assert shas(tm.ops_commits("todo_1436")) == [a]


@pytest.mark.parametrize("message", [
    "todo_1436: only in the title\n", "x\n\nsee todo_1436\n", "x\n\n    Todo: todo_1436\n", "x\n\nTodo: todo_14361\n",
    "x\n\nTodo: todo_1437 (split from todo_1436)\n", "x\n\nNot-Todo: todo_1436\n", "x\n\nTodo: todo_1437 and todo_1436\n",
    "x\n\nTodo: 1436\n",                                                  # a bare number: no commit uses it, so it isn't guessed at
    "x\n\nTodo: todo_1437_after_todo_1436\n", "x\n\nTodo: none found, near todo_1436\n"])
def test_mentions_that_do_not_count(w, message):
    w.commit(message)
    assert shas(tm.ops_commits("todo_1436")) == []


def test_numbers_match_exactly(w):
    a, b = w.commit("x\n\nTodo: todo_0019\n"), w.commit("x\n\nTodo: todo_0190\n")
    assert shas(tm.ops_commits("todo_0019")) == [a] and shas(tm.ops_commits("todo_0190")) == [b]


def test_a_commit_held_back_on_this_machine_is_not_listed(w):
    a = w.commit("x\n\nTodo: todo_1436\n")
    held = w.commit("held\n\nTodo: todo_1436\n", publish=False)
    assert shas(tm.ops_commits("todo_1436")) == [a]
    w.publish()
    assert shas(tm.ops_commits("todo_1436")) == [a, held]


def test_a_recorded_commit_says_whether_it_is_published(w):
    held = w.commit("held\n\nTodo: todo_1436\n", publish=False)
    tm.append_history(w.todo(1436), "commit", note=f"ai_general {held}")
    (c,) = tm.ops_commits("todo_1436")["commits"]
    assert (c["sha"], c["source"], c["published"], c["subject"]) == (held, "recorded", False, "held")
    assert "NOT PUBLISHED" in tm.cmd_commits(["todo_1436"], {}, {})
    w.publish()
    (c,) = tm.ops_commits("todo_1436")["commits"]
    assert (c["sha"], c["source"], c["published"]) == (held, "recorded", True)


def test_a_recorded_commit_git_no_longer_has_is_still_listed(w):
    tm.append_history(w.todo(1436), "commit", note=f"ai_general {'a' * 40}")
    (c,) = tm.ops_commits("todo_1436")["commits"]
    assert c["sha"] == "a" * 40 and c["published"] is None and c["ts"] is None      # git can't say


def test_a_recorded_commit_labelled_for_another_number_is_still_published(w):
    """A renumbered todo keeps its history, so its recorded commits carry the old number (Keystone, r1)."""
    a, b = w.commit("x\n\nTodo: todo_1436\n"), w.commit("no label at all\n")
    for sha in (a, b):
        tm.append_history(w.todo(1440), "commit", note=f"ai_general {sha}")
    assert [(c["sha"], c["source"], c["published"]) for c in tm.ops_commits("todo_1440")["commits"]] == [
        (a, "recorded", True), (b, "recorded", True)]


def test_a_git_failure_is_not_an_unpublished_commit(w, monkeypatch):
    a = w.commit("x\n\nTodo: todo_1437\n")
    tm.append_history(w.todo(1436), "commit", note=f"ai_general {a}")
    real = tm._git_read

    def broken(repo, *args):
        if args[0] == "merge-base":
            raise tm.CommitReadError("git did not run: TimeoutExpired")
        return real(repo, *args)
    monkeypatch.setattr(tm, "_git_read", broken)
    assert [c["published"] for c in tm.ops_commits("todo_1436")["commits"]] == [None]


def test_two_todos_with_one_number_are_named(w):
    twin = w.root / "todo_1436_twin"
    twin.mkdir()
    (twin / "Ready.status").touch()
    (twin / "notes.md").write_text("# x\n")
    a = w.commit("x\n\nTodo: todo_1436\n")
    r = tm.ops_commits("todo_1436_one")
    assert shas(r) == [a] and r["same_number"] == ["todo_1436_twin"]
    assert "todo_1436_twin has the same number" in tm.cmd_commits(["todo_1436_one"], {}, {})
    assert tm.ops_commits("todo_1437")["same_number"] == []


def test_a_commit_that_only_moves_a_submodule_pointer_is_left_out(w):
    top, inner = "ai_root", w.git("ai_general", "rev-parse", "HEAD")

    def staged(message, *entries):
        for mode, sha, path in entries:
            w.git(top, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}")
        w.git(top, "commit", "-q", "-m", message)
        w.publish(top)
        return w.git(top, "rev-parse", "HEAD")
    (w.ai / "f.txt").write_text("words")
    blob = w.git(top, "hash-object", "-w", str(w.ai / "f.txt"))
    staged("chore: advance\n\nTodo: todo_1436\n", ("160000", inner, "ai_general"))
    both = staged("work and pointer\n\nTodo: todo_1436\n", ("160000", w.commit("x"), "ai_general"), ("100644", blob, "f.txt"))
    assert shas(tm.ops_commits("todo_1436")) == [both]


def test_a_commit_names_the_other_todos_it_is_labelled_for(w):
    w.commit("x\n\nTodo: todo_1437, todo_1436\nTodo: todo_0019\n\nand todo_1440, only in the text\n")
    w.commit("y\n\nTodo: todo_1436\n")
    tm.append_history(w.todo(1436), "commit", note=f"ai_general {'a' * 40}")
    assert [c["also"] for c in tm.ops_commits("todo_1436")["commits"]] == [[1437, 19], [], []]


def test_the_answer_says_where_each_repo_it_read_is(w):
    assert tm.ops_commits("todo_1436")["folders"] == {name: str(w.repo(name)) for name in ALL}
    (w.ai / "ai_comms/.git").rename(w.ai / "ai_comms/not_git")
    r = tm.ops_commits("todo_1436")
    assert list(r["folders"]) == r["searched"] and "ai_comms" not in r["folders"]


# ---- never a short list that looks whole

def test_a_repo_that_cannot_be_read_is_named_and_the_rest_still_come(w):
    a = w.commit("x\n\nTodo: todo_1436\n")
    (w.ai / "ai_comms/.git").rename(w.ai / "ai_comms/not_git")        # git alone would climb to the repo above
    b = w.commit("y\n\nTodo: todo_1436\n", "ai_root")
    r = tm.ops_commits("todo_1436")
    assert shas(r) == [a, b] and r["complete"] is False
    assert [u["repo"] for u in r["unread"]] == ["ai_comms"] and "ai_comms" not in r["searched"]
    assert "NOT READ: ai_comms" in tm.cmd_commits(["todo_1436"], {}, {})


def test_with_a_damaged_history_the_list_is_not_called_complete(w):
    """todo_1677: recorded commits may be missing then. The labelled ones still come."""
    a = w.commit("x\n\nTodo: todo_1436\n")
    before = tm.ops_commits("todo_1436")
    with open(w.todo(1436) / "history.log", "ab") as f:
        f.write(b"\xff\n")
    after = tm.ops_commits("todo_1436")
    assert shas(before) == shas(after) == [a]
    assert (before["complete"], after["complete"]) == (True, False)


def test_a_commit_line_that_cannot_be_used_is_named(w):
    a = w.commit("x\n")
    for note in (f"ai_general {a[:9]}", f"ai_general {a}"):
        tm.append_history(w.todo(1436), "commit", note=note)
    r = tm.ops_commits("todo_1436")
    assert shas(r) == [a] and r["complete"] is False and [u["repo"] for u in r["unread"]] == ["history.log"]
    assert "NOT READ: history.log: 1 commit line" in tm.cmd_commits(["todo_1436"], {}, {})


def test_a_repo_with_no_published_branch_is_named(w):
    w.git("ai_memories", "update-ref", "-d", "refs/remotes/origin/main")
    r = tm.ops_commits("todo_1436")
    assert r["complete"] is False and r["unread"] == [{"repo": "ai_memories", "error": "it has no published branch (origin/main)"}]


def test_recorded_commits_in_unreadable_or_unknown_repos_are_still_listed(w):
    for name in ("ai_general", "gone_repo"):
        tm.append_history(w.todo(1436), "commit", note=f"{name} {'a' * 40}")
    (w.ai / "ai_general/.git").rename(w.ai / "ai_general/not_git")
    r = tm.ops_commits("todo_1436")
    assert [(c["repo"], c["published"]) for c in r["commits"]] == [("ai_general", None), ("gone_repo", None)]
    assert [u["repo"] for u in r["unread"]] == ["ai_general", "gone_repo"]


def test_an_inherited_git_dir_does_not_redirect_the_search(w, monkeypatch):
    a = w.commit("x\n\nTodo: todo_1436\n")
    monkeypatch.setenv("GIT_DIR", str(w.ai / "ai_comms/.git"))
    assert shas(tm.ops_commits("todo_1436")) == [a]


# ---- the command line, as the app runs it

def cli(w, *args):
    lib = next(p for p in map(Path, sys.path) if (p / "common_utils").is_dir())
    env = {"PATH": GIT_ENV["PATH"], "HOME": str(w.home), "AI_ROOT": str(w.ai), "TODO_ROOT": str(w.root), "TODO_ACTOR": "tester",
           "PYTHONPATH": os.pathsep.join([str(HERE.parent), str(lib)]), "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), *args], capture_output=True, text=True, env=env, timeout=60)
    return r.returncode, r.stdout, r.stderr


def test_the_command_line(w):
    a = w.commit("x\n\nTodo: todo_1436\n")
    code, out, err = cli(w, "--json", "commits", "todo_1436")
    assert code == 0 and [c["sha"] for c in json.loads(out)["commits"]] == [a], err
    code, out, _ = cli(w, "commits", "todo_1436")
    assert code == 0 and a[:9] in out and "Searched: ai_root, ai_general" in out
    assert cli(w, "--json", "commits")[0] == 2 and cli(w, "--json", "commits", "todo_1436", "extra")[0] == 2
    assert cli(w, "--json", "commits", "todo_9999")[0] == 1
    assert w.history(1436) == ""                                         # reading writes nothing


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
