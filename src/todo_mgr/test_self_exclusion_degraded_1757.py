#!/usr/bin/env python3
"""Regression tests for todo_1757: a commenter who can't be resolved is reported, not silently notified.

Self-exclusion (todo_0738, todo_1111) leaves the commenter out of their own comment notification by
matching every name they go by. Cases that slipped through without a word: a commenter with no
identity ("" or "unknown"); an identity lookup that failed for any reason other than the store
file being missing (a non-zero exit, a timeout, a reply that isn't a list of rows); and a failed
lookup of a remaining RECIPIENT's names, so that comparison was never made (Quire, r1 review).
All used to look like "no other names". Every recipient is still notified (a lost notice is the
worse failure), but every result lane and the text output now say self-exclusion was degraded.

No message is sent: the lookup subprocess is faked, and the one ops_comment case uses a temp root,
which _notify_root_ok refuses to notify from (todo_0798).

Run: python3 test_self_exclusion_degraded_1757.py
"""
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import todo_mgr as tm  # noqa: E402

OTHER = "00000000_000000_dead_tst"          # never a live session (see test_comment_notify.py)


class _Todo:
    def __init__(self, assigned):
        self.assigned = assigned


def _lookup_exits(code):
    def fake(cmd, *a, **k):
        if "search" in cmd:
            fake.calls += 1
            return subprocess.CompletedProcess(cmd, code, stdout="", stderr="boom")
        return _REAL_RUN(cmd, *a, **k)
    fake.calls = 0
    return fake


def _lookup_replies(stdout, fail_for=None):
    """A lookup that exits 0 with `stdout`; only for names containing `fail_for` when given
    (healthy [] for every other name)."""
    def fake(cmd, *a, **k):
        if "search" in cmd:
            name = cmd[cmd.index("search") + 1]
            fake.calls.append(name)
            out = stdout if (fail_for is None or fail_for in name) else "[]"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return _REAL_RUN(cmd, *a, **k)
    fake.calls = []
    return fake


def _lookup_times_out(cmd, *a, **k):
    if "search" in cmd:
        _lookup_times_out.calls += 1
        raise subprocess.TimeoutExpired(cmd, 15)
    return _REAL_RUN(cmd, *a, **k)


_REAL_RUN = subprocess.run


class SelfExclusionDegradedTests(unittest.TestCase):

    def setUp(self):
        tm._IDENTITY_ALIAS_CACHE.clear()
        tm._IDENTITY_LOOKUP_FAILED.clear()
        _lookup_times_out.calls = 0

    tearDown = setUp

    def test_a_failed_lookup_is_reported_and_still_delivers(self):
        fake = _lookup_exits(3)
        err = io.StringIO()
        with mock.patch.object(tm.subprocess, "run", fake), redirect_stderr(err):
            recipients = tm._comment_recipients(_Todo([f"uai://session/{OTHER}"]), "SomeDisplayName")
            problem = tm._self_exclusion_problem("SomeDisplayName", recipients)
        self.assertEqual(recipients, [f"uai://session/{OTHER}"])     # fail open: still delivered
        self.assertIn("exited 3", problem)
        self.assertIn("DEGRADED", err.getvalue())

    def test_a_timeout_is_reported_and_a_name_is_never_looked_up_twice(self):
        # One lookup per distinct name per run, not one per call: a hung store costs one timeout
        # per name, never a repeat of the same name (Quire, r1 review, on the wording).
        err = io.StringIO()
        recips = [f"uai://session/{OTHER}", "uai://user/x"]
        with mock.patch.object(tm.subprocess, "run", _lookup_times_out), redirect_stderr(err):
            kept = tm._comment_recipients(_Todo(recips), "Commenter")
            first = _lookup_times_out.calls
            problem = tm._self_exclusion_problem("Commenter", kept)
            tm._comment_recipients(_Todo(recips), "Commenter")
        self.assertIn("TimeoutExpired", problem)
        self.assertEqual(_lookup_times_out.calls, first, "a failed name must not be looked up again")
        self.assertEqual(err.getvalue().count("DEGRADED"), len(tm._IDENTITY_LOOKUP_FAILED))

    def test_a_reply_that_is_not_a_list_of_rows_is_a_failure_not_an_empty_answer(self):
        for reply in ("", "   ", "null", "{}", '{"error": "x"}', '"text"', "[null]", "[1]",
                      "not json",
                      # rows that aren't session rows (Quire, r2 review)
                      "[{}]", '[{"error": "synthetic"}]', '[{"tracking_id": ""}]',
                      '[{"tracking_id": 7}]', '[{"tracking_id": ["a"]}]',
                      '[{"tracking_id": "t1", "display_name": 5}]',
                      '[{"tracking_id": "t1", "name": {"x": 1}}]',
                      '[{"tracking_id": "t1"}, {}]'):
            with self.subTest(reply=reply):
                self.setUp()
                with mock.patch.object(tm.subprocess, "run", _lookup_replies(reply)), \
                        redirect_stderr(io.StringIO()):
                    problem = tm._self_exclusion_problem("Commenter", [f"uai://session/{OTHER}"])
                self.assertIn("unreadable reply", problem)
                self.assertNotIn(reply.strip() or "<blank>", problem.replace("unreadable reply", ""))

    def test_a_genuine_empty_list_is_a_healthy_answer(self):
        with mock.patch.object(tm.subprocess, "run", _lookup_replies("[]")):
            self.assertEqual(tm._self_exclusion_problem("Commenter", [f"uai://session/{OTHER}"]), "")

    def test_a_valid_row_that_doesnt_match_is_a_healthy_answer(self):
        reply = '[{"tracking_id": "20990101_000000_aaaaaaaa_cla", "display_name": null, "name": "Zed"}]'
        with mock.patch.object(tm.subprocess, "run", _lookup_replies(reply)):
            self.assertEqual(tm._self_exclusion_problem("Commenter", [f"uai://session/{OTHER}"]), "")

    def test_a_valid_matching_row_still_excludes_the_commenter(self):
        reply = f'[{{"tracking_id": "{OTHER}", "display_name": "Commenter"}}]'
        with mock.patch.object(tm.subprocess, "run", _lookup_replies(reply)):
            self.assertEqual(tm._comment_recipients(_Todo([f"uai://session/{OTHER}"]), "Commenter"), [])

    def test_a_failed_lookup_of_a_remaining_recipient_is_reported_and_still_delivered(self):
        # The commenter's own lookup is healthy; the recipient's fails, so "is this recipient the
        # commenter?" was never answered. Report it, keep the recipient (Quire, r1 review).
        fake = _lookup_replies("null", fail_for=OTHER)
        with mock.patch.object(tm.subprocess, "run", fake), redirect_stderr(io.StringIO()):
            kept = tm._comment_recipients(_Todo([f"uai://session/{OTHER}"]), "Commenter")
            problem = tm._self_exclusion_problem("Commenter", kept)
        self.assertEqual(kept, [f"uai://session/{OTHER}"])
        self.assertIn(f"uai://session/{OTHER}", problem)
        self.assertNotIn("commenter's other names", problem)

    def test_an_unidentified_commenter_is_reported(self):
        for actor in ("", "unknown", "  "):
            with self.subTest(actor=actor):
                self.assertIn("unidentified", tm._self_exclusion_problem(actor, ["uai://user/x"]))

    def test_a_good_lookup_reports_nothing(self):
        def ok(cmd, *a, **k):
            if "search" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
            return _REAL_RUN(cmd, *a, **k)
        with mock.patch.object(tm.subprocess, "run", ok):
            self.assertEqual(tm._self_exclusion_problem("Commenter", ["uai://user/x"]), "")

    def test_every_result_lane_says_so(self):
        """The synchronous result, the background ('pending') result, the notifier-failed-to-start
        result, and the text output. No notification is sent: the temp root refuses to notify
        (todo_0798), and the background lanes replace the spawner."""
        root = Path(tempfile.mkdtemp(prefix="t1757_lanes_"))
        old_root = tm.CURRENT_ROOT
        try:
            tm.set_current_root(root)
            ident = tm.ops_create(name="Lane Case")["todo"]["id"]
            tm.ops_assign(ident, f"uai://session/{OTHER}")
            fail = _lookup_exits(2)
            with mock.patch.object(tm.subprocess, "run", fail), redirect_stderr(io.StringIO()):
                sync = tm.ops_comment(ident, "sync", session="SomeDisplayName", wait=True)
                with mock.patch.object(tm, "_notify_root_ok", lambda: (True, "")), \
                        mock.patch.object(tm, "_SPAWN_NOTIFIER", lambda *a: None):
                    pending = tm.ops_comment(ident, "bg", session="SomeDisplayName")

                def no_start(*a):
                    raise OSError("cannot fork")
                with mock.patch.object(tm, "_notify_root_ok", lambda: (True, "")), \
                        mock.patch.object(tm, "_SPAWN_NOTIFIER", no_start):
                    unstarted = tm.ops_comment(ident, "nostart", session="SomeDisplayName")
            for name, res in (("sync", sync), ("pending", pending), ("unstarted", unstarted)):
                with self.subTest(lane=name):
                    self.assertTrue(res["success"], res)
                    self.assertIn("exited 2", res.get("self_exclusion_degraded", ""))
            self.assertEqual(pending["notify"].get("state"), "pending")
            self.assertTrue(unstarted["notify"].get("failed"))
        finally:
            tm.set_current_root(old_root)
            shutil.rmtree(root, ignore_errors=True)

    def test_ops_comment_and_the_text_output_say_so(self):
        root = Path(tempfile.mkdtemp(prefix="t1757_root_"))
        old_root = tm.CURRENT_ROOT
        try:
            tm.set_current_root(root)
            created = tm.ops_create(name="Degraded Case")
            ident = created["todo"]["id"]
            tm.ops_assign(ident, f"uai://session/{OTHER}")
            with mock.patch.object(tm.subprocess, "run", _lookup_exits(2)), \
                    redirect_stderr(io.StringIO()):
                result = tm.ops_comment(ident, "hello", session="SomeDisplayName", wait=True)
                self.assertTrue(result["success"], result)
                self.assertIn("exited 2", result.get("self_exclusion_degraded", ""))
                todos = tm.load_todos()
                out = tm.cmd_comment([ident, "--text", "again", "--session", "SomeDisplayName",
                                      "--wait"], todos, tm.build_reference_map(todos))
            self.assertIn("may be notified of your own comment", out)
        finally:
            tm.set_current_root(old_root)
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
