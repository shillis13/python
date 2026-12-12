#!/usr/bin/env python3
"""Regression tests for todo_0891 (and its duplicate todo_1095): `list` filters in --json mode.

`todo_mgr --json list Reviewing uai_app --flat` returned every active todo: JSON mode read only
--status/--tag/--flag/--assigned and dropped the positional status, the name pattern and every
other argument, so an agent asking "what is Ready" got the whole board, shaped like success.
`--json list --status Done` returned nothing, because Done/Cancelled were hidden after the status
filter had asked for them. Text mode silently skipped unknown flags.

Both modes now use one parser (`_parse_list_args`): the same filters give the same todos, and an
argument either mode can't honour is refused with exit 2 instead of being dropped.

Run: python3 test_list_filters_0891.py
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "todo_mgr.py"
PYLIB = HERE.parent


class ListFilterParityTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="t0891_root_"))
        cls.ids = {}
        for name, status, tags in [
            ("Alpha Widget", None, "red"),
            ("Beta Gadget", "Ready", "blue"),
            ("Gamma Widget", "Ready", "red"),
            ("Delta Gadget", "Done", None),
            ("Zeta Item", "Ready", None),
            ("Eta Item", "Accepting", None),
            ("Theta Item", "Cancelled", None),
        ]:
            args = ["create", "--name", name]
            if tags:
                args += ["--tags", tags]
            created = cls.run_json(*args)
            assert created.returncode == 0, created.stdout + created.stderr
            ident = json.loads(created.stdout)["todo"]["id"]
            cls.ids[name] = ident
            if status:
                moved = cls.run_json("status", "--id", ident, "--status", status,
                                     "--override", "test setup")
                assert moved.returncode == 0, moved.stdout + moved.stderr
        flagged = cls.run_json("flag", "--action", "add", "--id", cls.ids["Zeta Item"], "--flag", "urgent")
        assert flagged.returncode == 0, flagged.stdout + flagged.stderr
        # An archived Cancelled todo: Cancelled todos stay where they are unless someone moves them.
        archived = next(cls.root.glob(cls.ids["Theta Item"] + "_*"))
        (cls.root / "completed").mkdir(exist_ok=True)
        archived.rename(cls.root / "completed" / archived.name)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    @classmethod
    def run_todo(cls, *args):
        env = {"PYTHONPATH": str(PYLIB), "PATH": "/usr/bin:/bin", "HOME": str(Path.home())}
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(cls.root), "--no-color", *args],
            capture_output=True, text=True, env=env)

    @classmethod
    def run_json(cls, *args):
        return cls.run_todo("--json", *args)

    def json_ids(self, *args):
        result = self.run_json("list", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return sorted(t["id"] for t in json.loads(result.stdout)["todos"])

    def text_ids(self, *args):
        result = self.run_todo("list", "--flat", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return sorted(set(re.findall(r"todo_\d{4}", result.stdout)))

    def json_order(self, *args):
        result = self.run_json("list", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [t["id"] for t in json.loads(result.stdout)["todos"]]

    def text_order(self, *args):
        result = self.run_todo("list", "--flat", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return list(dict.fromkeys(re.findall(r"todo_\d{4}", result.stdout)))

    def ids_of(self, *names):
        return sorted(self.ids[n] for n in names)

    # ── the reported defect ────────────────────────────────────────────────
    def test_json_positional_status_is_applied(self):
        self.assertEqual(self.json_ids("Ready"), self.ids_of("Beta Gadget", "Gamma Widget", "Zeta Item"))

    def test_json_status_code_is_applied(self):
        self.assertEqual(self.json_ids("RD"), self.ids_of("Beta Gadget", "Gamma Widget", "Zeta Item"))

    def test_json_positional_pattern_is_applied(self):
        self.assertEqual(self.json_ids("*widget*"), self.ids_of("Alpha Widget", "Gamma Widget"))

    def test_json_status_and_pattern_together(self):
        self.assertEqual(self.json_ids("Ready", "*widget*"), self.ids_of("Gamma Widget"))

    def test_json_explicit_done_is_not_hidden(self):
        self.assertEqual(self.json_ids("--status", "Done"), self.ids_of("Delta Gadget"))
        self.assertEqual(self.json_ids("Done"), self.ids_of("Delta Gadget"))

    def test_default_hides_done(self):
        self.assertEqual(self.json_ids(), self.ids_of(
            "Alpha Widget", "Beta Gadget", "Gamma Widget", "Zeta Item", "Eta Item"))

    def test_cancelled_includes_an_archived_cancelled_todo(self):
        theta = self.ids_of("Theta Item")
        self.assertEqual(self.json_ids("Cancelled"), theta)
        self.assertTrue(set(theta) <= set(self.json_ids("--cancelled")))
        self.assertEqual(self.text_ids("--cancelled"), self.json_ids("--cancelled"))
        self.assertNotIn(theta[0], self.json_ids("--done"))

    # ── parity: same arguments, same todos, in both modes ──────────────────
    def test_text_and_json_agree(self):
        for args in [(), ("Ready",), ("RD",), ("*widget*",), ("Ready", "*widget*"),
                     ("--status", "Ready"), ("--tag", "red"), ("Done",), ("--all",),
                     ("--done",), ("Blocked",)]:
            with self.subTest(args=args):
                self.assertEqual(self.text_ids(*args), self.json_ids(*args))

    def test_an_explicit_sort_orders_the_same_in_both_modes(self):
        # Order, not a sorted set (Rook, r1 review): `ref` and `flags` fell through to status order.
        for key in ("name", "id", "status", "created", "updated", "ref", "flags"):
            for extra in ((), ("Ready",), ("*item*",)):
                with self.subTest(sort=key, filters=extra):
                    args = ("--sort", key, *extra)
                    self.assertEqual(self.text_order(*args), self.json_order(*args))

    def test_flags_sort_puts_the_flagged_todo_first(self):
        order = self.json_order("--sort", "flags", "*item*")
        self.assertEqual(order[0], self.ids["Zeta Item"])

    def test_existing_mcp_flag_form_still_works(self):
        # workflow_todo_list passes --status / --tag / --flag.
        self.assertEqual(self.json_ids("--status", "Ready", "--tag", "red"), self.ids_of("Gamma Widget"))

    # ── refused, never dropped (exit 2 in both modes) ──────────────────────
    def test_refusals(self):
        for args in [("--assignee", "x"), ("--completely-invented-flag", "X"),
                     ("Reviewing", "uai_app"), ("NotAStatus",), ("--sort", "bogus"),
                     ("Ready", "--status", "Done"), ("*a*", "*b*"), ("--tag",),
                     # Rook, r1 review: empty values, a flag taken as a value, repeats.
                     ("--tag=",), ("--flag=",), ("--assigned=",), ("--sort=",), ("--tag", "  "),
                     ("--tag", "--all"), ("--assigned", "--made-up"),
                     ("--status", "Ready", "--status", "Accepting"),
                     ("--status", "NoSuchStatus", "--status", "Ready"),
                     ("--sort", "bogus", "--sort", "name")]:
            with self.subTest(args=args):
                as_json = self.run_json("list", *args)
                self.assertEqual(as_json.returncode, 2, as_json.stdout)
                payload = json.loads(as_json.stdout)
                self.assertFalse(payload["success"])
                self.assertEqual(payload["todos"], [])
                as_text = self.run_todo("list", *args)
                self.assertEqual(as_text.returncode, 2, as_text.stdout + as_text.stderr)

    def test_agreeing_positional_and_flag_status_is_accepted(self):
        self.assertEqual(self.json_ids("RD", "--status", "Ready"), self.json_ids("Ready"))


if __name__ == "__main__":
    unittest.main()
