#!/usr/bin/env python3
"""todo_2149: a change to a todo's text or title leaves one history line, tied to the text it's about and never showing it."""
import contextlib
import hashlib
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
import todo_mgr  # noqa: E402

OLD = "# Beans\n\n## Contents\n\n### Description\n\nWater them.\n\n### Plan\n\nLater.\n"


class TextHistory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.todo = Path(tmp.name) / "todo_0001_beans"
        self.todo.mkdir()
        (self.todo / "Ready.status").touch()
        self.notes = self.todo / "notes.md"
        self.notes.write_text(OLD)
        self.log = self.todo / "history.log"
        self.log.write_text("2026-01-01T10:00:00-05:00 | Ready | someone | created via cli\n")
        for name, to in (("resolve_target", lambda *_a: self.todo), ("load_todos", lambda *_a, **_k: {}),
                         ("build_reference_map", lambda *_a: {}), ("current_session", lambda: "me_cla")):
            patch = mock.patch.object(todo_mgr, name, to)
            patch.start()
            self.addCleanup(patch.stop)

    def lines(self):
        return [(e["session"], e["note"]) for e in todo_mgr.read_history(self.todo) if e["status"] == "section"]

    def sha(self):
        return hashlib.sha256(self.notes.read_bytes()).hexdigest()[:12]

    def one(self, what):
        self.assertEqual(self.lines(), [("me_cla", f"TEXT: {what} | sha256 {self.sha()}")])

    def test_every_way_to_change_the_text(self):
        whole = OLD.replace("Later.", "Now: wässern \U0001f331")
        ways = {
            "whole notes": lambda: todo_mgr.write_notes_cas(self.todo, whole, None),
            "replaced 'Plan'": lambda: todo_mgr.ops_update("todo_0001", "Plan", "Now."),
            "appended to 'Plan'": lambda: todo_mgr.ops_update("todo_0001", "Plan", "And more.", mode="append"),
            "added 'Risks'": lambda: todo_mgr.ops_update("todo_0001", "Risks", "Slugs."),
            "title": lambda: todo_mgr.update_notes_field(self.notes, "title", "Peas"),
            "note added": lambda: todo_mgr.append_note(self.notes, "seen a slug"),
        }
        start = self.log.read_text()
        for what, do in ways.items():
            with self.subTest(what=what):
                self.notes.write_text(OLD)
                self.log.write_text(start)
                do()
                self.assertNotEqual(self.notes.read_text(), OLD)
                self.one(what)

    def test_the_line_never_shows_the_text_or_the_title(self):
        todo_mgr.ops_update("todo_0001", "Plan", "SECRET plan")
        todo_mgr.update_notes_field(self.notes, "title", "SECRET title")
        todo_mgr.append_note(self.notes, "SECRET note")
        todo_mgr.write_notes_cas(self.todo, "# SECRET all\n", None)
        self.assertEqual(len(self.lines()), 4)
        self.assertNotIn("SECRET", self.log.read_text())

    def test_nothing_changed_nothing_noted(self):
        todo_mgr.write_notes_cas(self.todo, OLD, None)
        todo_mgr.write_notes_cas(self.todo, OLD.rstrip("\n"), None)      # only the end of the file
        todo_mgr.ops_update("todo_0001", "Description", "Water them.")
        todo_mgr.ops_update("todo_0001", "Plan", "Later.")
        todo_mgr.update_notes_field(self.notes, "title", "Beans")
        self.assertEqual(self.lines(), [])

    def test_a_refused_change_isnt_noted(self):
        self.assertEqual(todo_mgr.write_notes_cas(self.todo, "# New\n", "0" * 64)["code"], todo_mgr.NOTES_CONFLICT)
        self.assertFalse(todo_mgr.ops_update("todo_0001", "Plan", OLD)["success"])            # a whole document in a section
        self.assertFalse(todo_mgr.ops_update("todo_0001", "Plan", "## Up", mode="append")["success"])
        self.assertEqual(self.notes.read_text(), OLD)
        self.assertEqual(self.lines(), [])

    def test_a_write_that_fails_isnt_noted(self):
        with mock.patch.object(todo_mgr.os, "replace", side_effect=OSError("full")), self.assertRaises(OSError):
            todo_mgr.write_notes_cas(self.todo, "# New\n", None)
        with mock.patch.object(Path, "write_text", side_effect=OSError("full")):
            self.assertFalse(todo_mgr.ops_update("todo_0001", "Plan", "Now.")["success"])
        self.assertEqual(self.lines(), [])

    def test_no_line_possible_the_save_counts_and_the_caller_hears_it(self):
        for do in (lambda: todo_mgr.write_notes_cas(self.todo, "# New\n", None), lambda: todo_mgr.ops_update("todo_0001", "Plan", "Now.")):
            said = io.StringIO()
            with mock.patch.object(todo_mgr, "append_history", lambda *_a, **_k: False), contextlib.redirect_stderr(said):
                got = do()
            self.assertTrue(got["success"])
            self.assertIn("history.log", got["warning"])
            self.assertIn("history.log", said.getvalue())
        self.assertIn("Now.", self.notes.read_text())
        self.assertNotIn("warning", todo_mgr.ops_update("todo_0001", "Plan", "Later on."))

    def test_the_line_is_about_the_text_written_here_not_about_a_later_one(self):
        """Somebody edits the file directly right after the write, without the lock: the line mustn't vouch for their text."""
        ours = OLD.replace("Later.", "Now.")
        replace = os.replace

        def then_another(a, b):
            replace(a, b)
            self.notes.write_text("# theirs\n")
        with mock.patch.object(todo_mgr.os, "replace", then_another):
            todo_mgr.write_notes_cas(self.todo, ours, None)
        self.assertEqual(self.lines()[0][1], f"TEXT: whole notes | sha256 {hashlib.sha256(ours.encode()).hexdigest()[:12]}")
        self.assertNotIn(self.sha(), self.log.read_text())

    def test_it_is_written_inside_the_lock(self):
        """Two changes in a row have their lines in the same order as the texts."""
        held = []
        real, inside = todo_mgr.append_history, []

        @contextlib.contextmanager
        def lock(_p):
            held.append(1)
            yield
            held.pop()
        with mock.patch.object(todo_mgr, "notes_lock", lock), \
                mock.patch.object(todo_mgr, "append_history", lambda *a, **k: (inside.append(bool(held)), real(*a, **k))[1]):
            todo_mgr.write_notes_cas(self.todo, "# A\n", None)
            todo_mgr.ops_update("todo_0001", "Plan", "x")
            todo_mgr.update_notes_field(self.notes, "title", "B")
            todo_mgr.append_note(self.notes, "c")
        self.assertEqual(inside, [True] * 4)

    def test_it_counts_as_activity_and_not_as_a_status(self):
        self.log.write_text(self.log.read_text() + "2026-01-02T10:00:00-05:00 | Blocked | someone | waits\n")
        before = todo_mgr.last_activity_ts(self.todo)
        todo_mgr.ops_update("todo_0001", "Plan", "Now.")
        self.assertGreater(todo_mgr.last_activity_ts(self.todo), before)
        self.assertEqual([e["status"] for e in todo_mgr._status_entries(todo_mgr.read_history(self.todo))], ["Ready", "Blocked"])

    def test_open_in_an_editor(self):
        """`edit <todo>`, "open": the editor writes the file itself, under our lock."""
        editor = self.todo.parent / "editor.sh"
        cases = (("changes it", 'printf "SECRET slugs\\n" >> "$1"', 1), ("changes nothing", "exit 0", 0), ("deletes it", 'rm "$1"', 0))
        for name, does, lines in cases:
            with self.subTest(name):
                self.notes.write_text(OLD)
                self.log.write_text("")
                editor.write_text(f"#!/bin/sh\n{does}\n")
                editor.chmod(0o755)
                held, real = [], todo_mgr.append_history
                todo = types.SimpleNamespace(path=self.todo, name=self.todo.name, title="Beans", status="Ready", flags=[], tags=[], children=[])
                with mock.patch.dict(os.environ, EDITOR=str(editor)), mock.patch("builtins.input", side_effect=["o", "q"]), \
                        mock.patch.object(todo_mgr, "append_history", lambda *a, **k: (held.append(str(self.todo.resolve()) in todo_mgr._notes_locks), real(*a, **k))[1]), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.suppress(*([FileNotFoundError] if name == "deletes it" else [])):      # the menu can't show it any more
                    todo_mgr.edit_menu(todo, self.notes, {}, {})
                self.assertEqual(len(self.lines()), lines)
                self.assertEqual(held, [True] * lines)
                if lines:
                    self.one("whole notes")
                    self.assertNotIn("SECRET", self.log.read_text())

    def test_an_override_keeps_its_own_line_before_it(self):
        self.notes.write_text(OLD.replace("Later.", "\n".join(f"step {i} of the plan, in some detail" for i in range(60))))
        with mock.patch.object(todo_mgr, "_replace_guard_enabled", lambda: True):
            self.assertTrue(todo_mgr.ops_update("todo_0001", "Plan", "x", override="agreed")["success"])
        self.assertEqual([n.split(":")[0] for _s, n in self.lines()], ["OVERRIDE", "TEXT"])


class CommandLine(unittest.TestCase):
    """The real commands on a made-up tree."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "todos"
        self.root.mkdir()

    def run_it(self, *args, text=None):
        r = subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), "--root", str(self.root), *args], input=text,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return next(self.root.glob("todo_*"))

    def kinds(self, todo):
        return [(e["status"], e["note"].split(" | ")[0]) for e in todo_mgr.read_history(todo)]

    def test_a_new_todo_has_only_the_line_that_says_it_was_created(self):
        todo = self.run_it("--json", "create", "Beans", "--description", "Water them.")
        self.assertIn("Water them.", (todo / "notes.md").read_text())
        self.assertEqual([k for k, _n in self.kinds(todo)], ["Triaging"])

    def test_set_notes_and_migrate(self):
        todo = self.run_it("--json", "create", "Beans")
        self.run_it("set-notes", todo.name, text="# Beans\n\n## Description\n\nWater them.\n")
        self.run_it("migrate", todo.name)
        self.assertIn("## Contents", (todo / "notes.md").read_text())
        self.assertEqual(self.kinds(todo)[1:], [("section", "TEXT: whole notes"), ("section", "TEXT: migrated")])
        sha = hashlib.sha256((todo / "notes.md").read_bytes()).hexdigest()[:12]
        self.assertTrue(todo_mgr.read_history(todo)[-1]["note"].endswith(f"sha256 {sha}"))


if __name__ == "__main__":
    unittest.main()
