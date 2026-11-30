#!/usr/bin/env python3
"""todo_1666: every owner and reviewer change writes one history.log line.

Cause: ops_assign, ops_unassign and ops_reviewer_add/set/remove wrote assigned.yml or
reviewer.yml with no history line (reviewer only on an override), and ops_duplicate
reset the new todo to Triaging without one. todo_1444's reviewer changed on
2026-11-30 with no record. New kinds 'assign' and 'reviewer' are pseudo entries, so
status readers skip them (the todo_1631 shape).

Fixture todos live in a temp root, never under work/todos (team Rule 1); no session
is touched (Rule 11).
Run: python3 test_history_owner_reviewer_1666.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "todo_mgr.py"
PYLIB = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(PYLIB))
import todo_mgr as tm  # noqa: E402

A = "uai://session/00000000_000000_aaaa_tst"
B = "uai://session/00000000_000000_bbbb_tst"
C = "uai://session/00000000_000000_cccc_tst"


class _Root(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="t1666_"))
        self._prev = tm.CURRENT_ROOT
        self._prev_actor = os.environ.get("TODO_ACTOR")
        os.environ["TODO_ACTOR"] = "tester"
        env = {"PYTHONPATH": str(PYLIB), "PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
               "TODO_ACTOR": "tester",
               "AI_ROOT": os.environ.get("AI_ROOT", str(Path.home() / "AI/ai_root"))}
        subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "create", "Work"],
                       capture_output=True, text=True, env=env, check=True)
        tm.set_current_root(self.root)
        self.dir = next(p.parent for p in self.root.rglob("history.log"))

    def tearDown(self):
        tm.set_current_root(self._prev)
        if self._prev_actor is None:
            os.environ.pop("TODO_ACTOR", None)
        else:
            os.environ["TODO_ACTOR"] = self._prev_actor
        shutil.rmtree(self.root, ignore_errors=True)

    def lines(self, kind, d=None):
        return [e for e in tm.read_history(d or self.dir) if e["status"] == kind]


class OwnerTests(_Root):
    def test_assign_writes_one_line(self):
        r = tm.ops_assign("todo_0001", A)
        self.assertTrue(r["success"] and r.get("history"))
        got = self.lines("assign")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["note"], f"+ {A}")
        self.assertEqual(got[0]["session"], "tester")

    def test_reassign_same_uri_writes_nothing(self):
        tm.ops_assign("todo_0001", A)
        tm.ops_assign("todo_0001", A)
        self.assertEqual(len(self.lines("assign")), 1)

    def test_unassign_writes_one_line_and_noop_none(self):
        tm.ops_assign("todo_0001", A)
        r = tm.ops_unassign("todo_0001", A)
        self.assertTrue(r.get("history"))
        tm.ops_unassign("todo_0001", A)
        self.assertEqual([e["note"] for e in self.lines("assign")], [f"+ {A}", f"- {A}"])


class ReviewerTests(_Root):
    def test_add_writes_one_line_and_readd_none(self):
        r = tm.ops_reviewer_add("todo_0001", A)
        self.assertTrue(r["success"] and r.get("history"))
        tm.ops_reviewer_add("todo_0001", A)
        self.assertEqual([e["note"] for e in self.lines("reviewer")], [f"+ {A}"])

    def test_set_records_new_and_old_lists_and_unchanged_set_none(self):
        tm.ops_reviewer_add("todo_0001", A)
        tm.ops_reviewer_set("todo_0001", [B, C])
        tm.ops_reviewer_set("todo_0001", [B, C])
        notes = [e["note"] for e in self.lines("reviewer")]
        self.assertEqual(notes, [f"+ {A}", f"= {B},{C} (was {A})"])

    def test_set_to_empty_records_the_clear(self):
        tm.ops_reviewer_add("todo_0001", A)
        tm.ops_reviewer_set("todo_0001", [])
        self.assertEqual(self.lines("reviewer")[-1]["note"], f"= (none) (was {A})")

    def test_remove_writes_one_line_and_noop_none(self):
        tm.ops_reviewer_add("todo_0001", A)
        r = tm.ops_reviewer_remove("todo_0001", A)
        self.assertTrue(r.get("history"))
        tm.ops_reviewer_remove("todo_0001", A)
        self.assertEqual([e["note"] for e in self.lines("reviewer")], [f"+ {A}", f"- {A}"])


class PseudoTests(_Root):
    def test_new_kinds_are_pseudo(self):
        self.assertIn("assign", tm._PSEUDO_STATUSES)
        self.assertIn("reviewer", tm._PSEUDO_STATUSES)

    def test_blocked_restore_and_sod_skip_the_new_kinds(self):
        d = self.root / "h"
        d.mkdir()
        (d / "history.log").write_text(
            "2026-01-01T00:00:00 | Ready | a |\n"
            "2026-01-01T00:01:00 | Blocked | a |\n"
            f"2026-01-01T00:02:00 | assign | b | + {A}\n"
            f"2026-01-01T00:03:00 | reviewer | b | + {B}\n")
        self.assertEqual(tm._prior_status_before_blocked(d), "Ready")
        (d / "history.log").write_text(
            "2026-01-01T00:00:00 | In_Progress | impl |\n"
            f"2026-01-01T00:01:00 | assign | other | + {A}\n"
            "2026-01-01T00:02:00 | Reviewing | impl |\n")
        self.assertEqual(tm._actors_who_moved(d, "In_Progress", "Reviewing"), {"impl"})


class FailureTests(_Root):
    def test_unwritable_history_still_changes_and_says_so(self):
        h = self.dir / "history.log"
        h.chmod(0o444)
        try:
            r = tm.ops_assign("todo_0001", A)
        finally:
            h.chmod(0o644)
        self.assertTrue(r["success"])
        self.assertIs(r.get("history"), False)
        self.assertIn(A, tm.ops_assigned("todo_0001").get("assigned", []) or
                      (self.dir / "assigned.yml").read_text())


class CliWarningTests(_Root):
    def test_cli_warns_when_history_unwritable(self):
        h = self.dir / "history.log"
        h.chmod(0o444)
        try:
            out = tm.cmd_assign(["todo_0001", A], {}, {})
        finally:
            h.chmod(0o644)
        self.assertIn("history.log could not be written", out)

    def test_cli_silent_when_history_written(self):
        out = tm.cmd_assign(["todo_0001", A], {}, {})
        self.assertNotIn("history.log could not be written", out)


class DuplicateTests(_Root):
    def test_duplicate_logs_its_triaging(self):
        r = tm.ops_duplicate("todo_0001", "0002_copy")
        self.assertTrue(r["success"], r)
        new = self.root / "todo_0002_copy"
        last = tm.read_history(new)[-1]
        self.assertEqual(last["status"], "Triaging")
        self.assertIn("duplicated from todo_0001", last["note"])


if __name__ == "__main__":
    unittest.main()
