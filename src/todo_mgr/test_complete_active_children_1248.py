#!/usr/bin/env python3
"""Regression tests for todo_1248: completing a parent must not strand its active children.

`complete` moves the whole todo folder into completed/, child todos included. On 2026-09-11
completing todo_1229 carried its Ready child todo_1246 into completed/, where get and move could
no longer resolve it, and it had to be moved back by hand. `complete` now refuses, before changing
anything, while any descendant is still active, and names those children.

Run: python3 test_complete_active_children_1248.py
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "todo_mgr.py"
PYLIB = HERE.parent


class CompleteWithChildrenTests(unittest.TestCase):

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="t1248_root_"))
        self.parent = self.create("Parent Work")
        self.child = self.create("Child Work")
        self.grandchild = self.create("Grandchild Work")
        self.ok(self.run_json("move", "--id", self.child, "--parent", self.parent))
        self.ok(self.run_json("move", "--id", self.grandchild, "--parent", self.child))
        for ident in (self.parent, self.child, self.grandchild):
            self.ok(self.run_json("status", "--id", ident, "--status", "Ready",
                                  "--override", "test setup"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_todo(self, *args):
        env = {"PYTHONPATH": str(PYLIB), "PATH": "/usr/bin:/bin", "HOME": str(Path.home())}
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.root), "--no-color", *args],
            capture_output=True, text=True, env=env)

    def run_json(self, *args):
        return self.run_todo("--json", *args)

    def ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def create(self, name):
        return self.ok(self.run_json("create", "--name", name))["todo"]["id"]

    def complete(self, ident):
        return self.run_json("complete", ident, "--override", "test")

    def status_files(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*.status"))

    def test_refused_while_a_child_is_active_and_nothing_changes(self):
        before = self.status_files()
        result = self.complete(self.parent)
        self.assertEqual(result.returncode, 1, result.stdout)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["code"], "ACTIVE_CHILDREN")
        self.assertEqual(len(payload["active_children"]), 2)   # child AND grandchild
        self.assertEqual(self.status_files(), before)
        self.assertFalse((self.root / "completed").exists())

    def test_the_children_stay_resolvable_after_a_refusal(self):
        self.complete(self.parent)
        self.ok(self.run_json("get", self.child))
        listed = self.ok(self.run_json("list", "--status", "Ready"))
        self.assertEqual(len(listed["todos"]), 3)
        self.ok(self.run_json("move", "--id", self.grandchild, "--parent", "root"))

    def test_text_mode_refuses_too(self):
        result = self.run_todo("complete", self.parent, "--override", "test")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("active child", result.stdout + result.stderr)
        self.assertFalse((self.root / "completed").exists())

    def test_an_active_grandchild_alone_still_refuses(self):
        self.ok(self.run_json("status", "--id", self.child, "--status", "Cancelled",
                              "--override", "test"))
        payload = json.loads(self.complete(self.parent).stdout)
        self.assertEqual(payload.get("code"), "ACTIVE_CHILDREN")
        self.assertEqual(len(payload["active_children"]), 1)

    def test_completes_once_every_child_is_terminal(self):
        self.ok(self.complete(self.grandchild))
        self.ok(self.run_json("status", "--id", self.child, "--status", "Cancelled",
                              "--override", "test"))
        done = self.ok(self.complete(self.parent))
        self.assertIn("completed", done["moved_to"])
        self.assertEqual(self.ok(self.run_json("list"))["count"], 0)

    def test_a_child_with_no_status_file_still_refuses(self):
        # Since todo_0187 a folder with no status file loads as Triaging, so the status check
        # refuses it. The backstop for a folder load_todos() skips is pinned in-process below.
        self.ok(self.complete(self.grandchild))
        self.ok(self.run_json("status", "--id", self.child, "--status", "Cancelled",
                              "--override", "test"))
        parent_dir = next(self.root.glob(self.parent + "_*"))
        damaged = parent_dir / "todo_0999_damaged_child"
        damaged.mkdir()
        (damaged / "summary").write_text("Damaged child\n")      # a todo with no status file
        payload = json.loads(self.complete(self.parent).stdout)
        self.assertEqual(payload.get("code"), "ACTIVE_CHILDREN")
        self.assertEqual(payload["active_children"], ["todo_0999_damaged_child"])
        self.assertTrue(damaged.exists())

    def test_a_done_child_left_in_place_lets_the_parent_complete(self):
        # Done is finished even when the child stays inside the parent (status, not `complete`).
        # Without this, nothing failed if Done stopped counting as finished (Throughline, testing).
        for ident in (self.grandchild, self.child):
            self.ok(self.run_json("status", "--id", ident, "--status", "Done", "--override", "test"))
        done = self.ok(self.complete(self.parent))
        self.assertIn("completed", done["moved_to"])

    def test_a_child_folder_load_todos_skips_still_refuses(self):
        # The backstop itself (Throughline, testing review): a todo folder inside the parent that
        # load_todos() doesn't return. Run in-process so load_todos can drop exactly that folder.
        for ident in (self.grandchild, self.child):
            self.ok(self.run_json("status", "--id", ident, "--status", "Done", "--override", "test"))
        sys.path.insert(0, str(HERE))
        sys.path.insert(0, str(PYLIB))
        import todo_mgr as tm
        old_root = tm.CURRENT_ROOT
        real_load = tm.load_todos
        try:
            tm.set_current_root(self.root)
            child_dir = next(self.root.rglob(self.child + "_*"))

            def load_without_child(*a, **k):
                # by folder name: the store holds resolved paths (/private/var/... on macOS)
                return {p: t for p, t in real_load(*a, **k).items() if p.name != child_dir.name}

            with mock.patch.object(tm, "load_todos", load_without_child):
                result = tm.ops_complete(self.parent, override="test")
            self.assertFalse(result["success"], result)
            self.assertEqual(result.get("code"), "ACTIVE_CHILDREN")
            self.assertEqual(result["active_children"], [child_dir.name])
            self.assertTrue(child_dir.exists())
        finally:
            tm.set_current_root(old_root)

    def test_a_todo_without_children_completes_as_before(self):
        self.ok(self.complete(self.grandchild))


if __name__ == "__main__":
    unittest.main()
