#!/usr/bin/env python3
"""set-notes exit codes (todo_1777).

The UAI app keeps a user's draft and asks them to reload when notes.md moved
under them, so it has to tell that refusal apart from every other failure. It
used to do that by reading free stderr text. The conflict now has its own
documented exit code:

    0  written
    1  any other failure (e.g. the todo does not exist)
    2  bad arguments (unchanged)
    3  --expect-sha256 did not match; nothing was written

Every test runs the real CLI in a fresh interpreter against a temp root.
"""
import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PY_SRC = str(Path(__file__).resolve().parents[1])
SCRIPT = Path(__file__).resolve().parent / "todo_mgr.py"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SetNotesExitCodes(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="notes_rc_1777_"))
        r = self.todo("create", "A Todo")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.notes = next(self.root.glob("todo_0001_*")) / "notes.md"
        self.notes.write_text("BASE\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def todo(self, *args):
        env = {"PYTHONPATH": PY_SRC, "PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
               "NO_COLOR": "1"}
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.root), *args],
            capture_output=True, text=True, env=env)

    def todo_with_unreadable_notes(self, *args):
        """The real CLI, with every Path.read_bytes() of a notes.md raising PermissionError.
        read_bytes is only the under-lock read; resolution reads notes.md another way."""
        shim = (
            "import pathlib, sys\n"
            "_orig = pathlib.Path.read_bytes\n"
            "def _rb(self):\n"
            "    if self.name == 'notes.md':\n"
            "        raise PermissionError(13, 'Permission denied (injected)', str(self))\n"
            "    return _orig(self)\n"
            "pathlib.Path.read_bytes = _rb\n"
            "sys.path.insert(0, %r)\n"
            "sys.argv = ['todo_mgr.py'] + sys.argv[1:]\n"
            "import todo_mgr\n"
            "todo_mgr.main()\n" % str(SCRIPT.parent))
        env = {"PYTHONPATH": PY_SRC, "PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
               "NO_COLOR": "1"}
        return subprocess.run(
            [sys.executable, "-c", shim, "--root", str(self.root), *args],
            capture_output=True, text=True, env=env)

    def test_a_stale_hash_exits_3_and_writes_nothing(self):
        rev = sha(self.notes)
        self.notes.write_text("SOMEONE ELSE\n")
        r = self.todo("set-notes", "todo_0001", "--content", "MINE", "--expect-sha256", rev)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.notes.read_text(), "SOMEONE ELSE\n")
        self.assertIn("conflict", r.stderr, "the message still says what happened")
        self.assertEqual(r.stdout, "", "a failure goes to stderr")

    def test_a_read_error_under_the_lock_exits_1_not_3(self):
        # The file is there and unchanged, but reading it fails. That is not a
        # conflict: telling the user "someone else changed it, reload" would be wrong.
        rev = sha(self.notes)
        r = self.todo_with_unreadable_notes("set-notes", "todo_0001", "--content", "MINE",
                                            "--expect-sha256", rev)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("conflict", r.stderr)
        self.assertIn("could not be read", r.stderr)
        self.assertEqual(self.notes.read_text(), "BASE\n", "nothing was written")

    def test_no_notes_file_with_an_expected_hash_is_a_conflict_exit_3(self):
        # A summary-only todo resolves without notes.md. The caller expected a revision
        # that is no longer there, so this is the conflict, the same as a changed file.
        todo_dir = self.notes.parent
        self.notes.unlink()
        (todo_dir / "summary").write_text("A Todo\n")
        r = self.todo("set-notes", "todo_0001", "--content", "MINE",
                      "--expect-sha256", "0" * 64)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("conflict", r.stderr)
        self.assertFalse(self.notes.exists(), "nothing was written")

    def test_an_unknown_todo_with_a_valid_hash_still_exits_1(self):
        # Not a conflict: the app must not tell the user to reload a todo that is gone.
        r = self.todo("set-notes", "todo_0999", "--content", "MINE",
                      "--expect-sha256", "0" * 64)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.notes.read_text(), "BASE\n")

    def test_a_malformed_hash_still_exits_2(self):
        r = self.todo("set-notes", "todo_0001", "--content", "MINE", "--expect-sha256", "abc")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.notes.read_text(), "BASE\n")

    def test_a_matching_hash_exits_0_and_writes(self):
        r = self.todo("set-notes", "todo_0001", "--content", "MINE",
                      "--expect-sha256", sha(self.notes))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.notes.read_text(), "MINE\n")

    def test_help_documents_the_exit_codes(self):
        r = self.todo("help", "set-notes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = r.stdout
        self.assertIn("--expect-sha256", text)
        for line in ("0  ", "1  ", "2  ", "3  "):
            self.assertIn(line, text, "help lists exit code %r" % line.strip())
        self.assertRegex(text, r"3\s+.*expect-sha256", "help says what 3 means")

    def test_the_readme_documents_the_exit_codes(self):
        readme = (SCRIPT.parent / "README.md").read_text()
        self.assertRegex(readme, r"\| 3 \| `set-notes --expect-sha256` refused")
        self.assertIn("can't be read", readme, "README says an unreadable file is 1")


if __name__ == "__main__":
    unittest.main()
