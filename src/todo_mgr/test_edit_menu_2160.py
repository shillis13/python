#!/usr/bin/env python3
"""todo_2160: the menu of `edit <todo>` works for a todo with children, and its "child" step works as the first choice."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


class EditMenu(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "todos"
        self.garden = self.make("todo_0001_garden")
        self.beans = self.make("todo_0001_garden/todo_0002_beans")
        self.fence = self.make("todo_0003_fence")

    def make(self, rel):
        d = self.root / rel
        for p in (*reversed(Path(rel).parents), Path(rel)):
            (self.root / p).mkdir(exist_ok=True)
        (d / "notes.md").write_text(f"# {d.name}\n\n## Contents\n\n### Description\n\nabout it\n")
        (d / "Ready.status").touch()
        return d

    def menu(self, ref, *typed):
        r = subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), "--root", str(self.root), "edit", ref],
                           input="".join(f"{t}\n" for t in typed), capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("Done editing", r.stdout)
        return r.stdout

    def child_line(self, out):
        return [line for line in out.splitlines() if "child " in line and "[c]" in line.replace("\x1b[36m", "").replace("\x1b[0m", "")]

    def test_a_todo_with_a_child_opens_and_names_it(self):
        self.assertIn("todo_0002_beans", self.child_line(self.menu("todo_0001", "q"))[0])

    def test_a_todo_without_children(self):
        self.assertIn("(none)", self.child_line(self.menu("todo_0003", "q"))[0])

    def test_child_as_the_first_choice_moves_a_todo_and_shows_it(self):
        out = self.menu("todo_0001", "c todo_0003", "q")
        self.assertTrue((self.garden / "todo_0003_fence" / "notes.md").exists())
        self.assertFalse(self.fence.exists())
        first, second = self.child_line(out)
        self.assertNotIn("todo_0003_fence", first)
        self.assertIn("todo_0003_fence", second)

    def test_a_field_then_a_child(self):
        self.menu("todo_0001", "d new words", "c todo_0003", "q")
        self.assertIn("new words", (self.garden / "notes.md").read_text())
        self.assertTrue((self.garden / "todo_0003_fence").exists())


if __name__ == "__main__":
    unittest.main()
