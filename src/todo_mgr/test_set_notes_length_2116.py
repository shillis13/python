#!/usr/bin/env python3
"""todo_2116: `set-notes --content-bytes` keeps a text that was cut off on the way from replacing a todo's notes.

Without it, a sender that dies while writing looks like one that sent a shorter text, and the whole file is replaced.
"""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
import todo_mgr  # noqa: E402

TEXT = "# Beans\r\nWässern: 3 € \U0001f331\r\n\nlast line".encode()
OLD = "# Beans\nthe notes as they were\n"


class Length(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "todos"
        self.todo = self.root / "todo_0001_beans"
        self.root.mkdir()
        self.todo.mkdir()
        (self.todo / "Ready.status").touch()
        self.notes = self.todo / "notes.md"
        self.notes.write_text(OLD)

    def call(self, args, sent):
        """cmd_set_notes with `sent` on standard input; returns the exit code it asked for (0: none)."""
        codes = []
        stdin = io.TextIOWrapper(io.BytesIO(sent), encoding="utf-8", errors="surrogateescape")
        with mock.patch.object(sys, "stdin", stdin), mock.patch.object(todo_mgr, "resolve_target", lambda ref, *_a: self.seen(ref)), \
                mock.patch.object(todo_mgr, "mark_failed", lambda code=1: codes.append(code)):
            self.said = todo_mgr.cmd_set_notes(args, {}, {})
        return codes[-1] if codes else 0

    def seen(self, ref):
        self.assertEqual(ref, "todo_0001")
        return self.todo

    def test_every_cut_is_refused_and_the_notes_stay(self):
        n = str(len(TEXT))
        for cut in range(len(TEXT)):
            with self.subTest(cut=cut):
                self.assertEqual(self.call(["todo_0001", "--content-bytes", n], TEXT[:cut]), 1)
                self.assertIn(f"incomplete: {cut} of {n} bytes", self.said)
                self.assertEqual(self.notes.read_text(), OLD)

    def test_the_whole_text_is_written_as_without_the_flag(self):
        self.assertEqual(self.call(["todo_0001"], TEXT), 0)
        plain = self.notes.read_bytes()
        self.notes.write_text(OLD)
        self.assertEqual(self.call(["todo_0001", "--content-bytes", str(len(TEXT))], TEXT), 0)
        self.assertEqual(self.notes.read_bytes(), plain)

    def test_too_much_is_refused_too(self):
        self.assertEqual(self.call(["todo_0001", "--content-bytes", "3"], TEXT), 1)
        self.assertEqual(self.notes.read_text(), OLD)

    def test_an_empty_text_that_was_meant(self):
        self.assertEqual(self.call(["todo_0001", "--content-bytes", "0"], b""), 0)
        self.assertEqual(self.notes.read_text().strip(), "")

    def test_a_malformed_number_never_writes(self):
        for bad in (["--content-bytes"], ["--content-bytes", "-1"], ["--content-bytes", "x"], ["--content-bytes", ""],
                    ["--content-bytes", "1.0"], ["--content-bytes", "\u0663"], ["--content-bytes", "--expect-sha256", "a" * 64]):
            with self.subTest(bad=bad):
                self.assertEqual(self.call(["todo_0001", *bad], TEXT), 2)
                self.assertEqual(self.notes.read_text(), OLD)

    def test_the_number_is_never_taken_for_the_todo(self):
        self.assertEqual(self.call(["--content-bytes", str(len(TEXT)), "todo_0001"], TEXT), 0)

    def test_with_content_as_an_argument(self):
        self.assertEqual(self.call(["todo_0001", "--content", "ä", "--content-bytes", "1"], b""), 1)
        self.assertEqual(self.call(["todo_0001", "--content", "ä", "--content-bytes", "2"], b""), 0)

    def test_a_conflict_is_still_3(self):
        self.assertEqual(self.call(["todo_0001", "--expect-sha256", "a" * 64, "--content-bytes", str(len(TEXT))], TEXT), 3)
        self.assertEqual(self.notes.read_text(), OLD)

    def test_the_program_itself(self):
        def run(sent, *more):
            return subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), "set-notes", "todo_0001", *more], input=sent, capture_output=True,
                                  env={**os.environ, "TODO_ROOT": str(self.root), "PYTHONPATH": str(HERE.parent), "TODO_ACTOR": "test"}, timeout=60)
        n = str(len(TEXT))
        cut = run(TEXT[:-5], "--content-bytes", n)
        self.assertEqual((cut.returncode, self.notes.read_text()), (1, OLD), cut.stderr)
        whole = run(TEXT, "--content-bytes", n)
        self.assertEqual(whole.returncode, 0, whole.stderr)
        self.assertIn("last line", self.notes.read_text())


if __name__ == "__main__":
    unittest.main()
