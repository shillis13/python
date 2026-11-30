#!/usr/bin/env python3
"""todo_1663: a comment keeps its line breaks and blank lines.

ops_comment used to join every line with a space ("Newlines are collapsed to keep
the one-line-per-entry log parseable"). Since todo_0821, history.log escapes line
breaks itself, so the collapse only threw text away: a pasted multi-paragraph
comment came back as one run-on line. Now only the ends are trimmed and line
breaks are normalised to "\\n", before todo_1631's duplicate-id comparison.

Uses the hermetic root from test_comment_notify_async_1631 (no notifier spawns).

Run: python3 test_comment_multiline_1663.py
"""
import unittest

from test_comment_notify_async_1631 import _FixtureRoot, tm

PASTED = ("## Plan\n\nFirst paragraph with **bold**.\n\n- one\n- two\n\n"
          "| a | b |\n|---|---|\n| 1 | 2 |\n\n```\ncode\n  indented\n```")


class MultilineCommentTests(_FixtureRoot):
    def text0(self) -> str:
        parsed = tm._parse_comment_note(self.comments()[0]["note"])
        assert parsed is not None
        return parsed[2]

    def test_blank_lines_and_structure_round_trip(self):
        r = tm.ops_comment("todo_0001", PASTED, session="PianoMan", comment_id="0123abcd")
        self.assertTrue(r["success"], r)
        self.assertEqual(self.text0(), PASTED)

    def test_only_the_ends_are_trimmed(self):
        tm.ops_comment("todo_0001", "\n\n  a\n\n   b  \n\n", session="PianoMan", comment_id="0123abcd")
        self.assertEqual(self.text0(), "a\n\n   b")

    def test_crlf_and_cr_normalise_to_lf(self):
        tm.ops_comment("todo_0001", "a\r\n\r\nb\rc", session="PianoMan", comment_id="0123abcd")
        self.assertEqual(self.text0(), "a\n\nb\nc")

    def test_history_line_stays_one_physical_line(self):
        tm.ops_comment("todo_0001", PASTED, session="PianoMan", comment_id="0123abcd")
        lines = (self.dir / "history.log").read_text().splitlines()
        self.assertEqual(sum(1 for ln in lines if "| comment |" in ln), 1)

    def test_whitespace_only_is_still_empty(self):
        r = tm.ops_comment("todo_0001", " \n\n \t\n", session="PianoMan")
        self.assertFalse(r["success"])
        self.assertEqual(r["error"], "empty comment")

    # R3 (Mortise): the normalisation must run before todo_1631's duplicate check.
    def test_same_multiline_comment_same_id_is_a_duplicate(self):
        a = tm.ops_comment("todo_0001", PASTED, session="PianoMan", comment_id="0123abcd")
        b = tm.ops_comment("todo_0001", PASTED.replace("\n", "\r\n") + "\n", session="PianoMan",
                           comment_id="0123abcd")
        self.assertTrue(a["success"] and b["success"])
        self.assertTrue(b.get("duplicate"))
        self.assertEqual(len(self.comments()), 1)

    def test_differs_by_one_blank_line_is_refused(self):
        tm.ops_comment("todo_0001", "a\n\nb", session="PianoMan", comment_id="0123abcd")
        r = tm.ops_comment("todo_0001", "a\n\n\nb", session="PianoMan", comment_id="0123abcd")
        self.assertFalse(r["success"])
        self.assertIn("already used", r["error"])
        self.assertEqual(len(self.comments()), 1)


if __name__ == "__main__":
    unittest.main()
