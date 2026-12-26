#!/usr/bin/env python3
"""todo_0771: who was told about a todo with "Send Updates", and when, in a file of its own.

Fixture todos live in a temp root, never under work/todos; nobody is notified and no session is touched.
Run: python3 test_updates_sent_0771.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import todo_mgr as tm  # noqa: E402

A = "00000000_000000_aaaaaaaa_tst"
B = "uai://session/00000000_000000_bbbbbbbb_tst"
FILE = "updates_sent.log"
T0 = "2026-01-02T03:04:05.678-05:00"
FROM = "2026-01-01T03:04:05.678-05:00"
REST = {"from": FROM, "through": T0, "kinds": ["status", "comment"]}


class UpdatesSent(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="t0771_"))
        self.env = {"PYTHONPATH": os.pathsep.join([str(HERE.parent), os.environ.get("TODO_MGR_LIBS", "")]), "PATH": "/usr/bin:/bin",
                    "HOME": str(Path.home()), "TODO_ACTOR": "tester", "AI_ROOT": os.environ.get("AI_ROOT", str(Path.home() / "AI/ai_root"))}
        for n, name in ((1, "one"), (2, "two"), (3, "done")):
            d = self.root / ("completed" if n == 3 else "") / f"todo_000{n}_{name}"
            if n == 3:
                d.parent.mkdir()
            d.mkdir()
            (d / "notes.md").write_text(f"# {name}\n")
            (d / ("Done.status" if n == 3 else "Blocked.status")).touch()
            (d / "history.log").write_text("2026-01-01T00:00:00-05:00 | Ready | tester | \n2026-01-01T01:00:00-05:00 | Blocked | tester | \n")
        self.one, self.two, self.done = (next(self.root.rglob(f"todo_000{n}_*")) for n in (1, 2, 3))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_json(self, *args, stdin=""):
        r = subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), "--root", str(self.root), "--json", *args],
                           input=stdin, capture_output=True, text=True, env=self.env, timeout=60)
        self.assertNotIn("Traceback", r.stderr)
        return r.returncode, json.loads(r.stdout)

    def send(self, *items, **more):
        return self.run_json("update-sent", stdin=json.dumps({**REST, **more, "sent": [{"todo": t, "to": to} for t, to in items]}))

    def last(self):
        code, out = self.run_json("last-updates-sent")
        self.assertEqual((code, out["success"]), (0, True))
        return {**out, "all": out["sent"], "sent": {k: v[-1] for k, v in out["sent"].items()}}

    def test_one_round_for_several_todos_and_the_last_one_is_read_back(self):
        code, out = self.send(("todo_0001", [A, B]), ("todo_0002_two", [B]), ("todo_0003", [A]))
        self.assertEqual((code, out["success"]), (0, True))
        self.assertEqual(out["results"], [{"todo": t, "success": True} for t in ("todo_0001", "todo_0002_two", "todo_0003")])
        self.send(("todo_0001", [A]), through="2026-01-03T00:00:00+00:00")
        out = self.last()
        self.assertEqual(sorted(out["sent"]), ["todo_0001_one", "todo_0002_two", "todo_0003_done"])
        self.assertEqual((out["sent"]["todo_0001_one"]["to"], out["sent"]["todo_0002_two"]["to"], out["unreadable"]), ([A], [B], []))
        self.assertEqual(out["sent"]["todo_0001_one"]["by"], "tester")
        self.assertEqual(datetime.fromisoformat(out["sent"]["todo_0001_one"]["through"]), datetime.fromisoformat("2026-01-03T00:00:00+00:00"))
        self.assertEqual(datetime.fromisoformat(out["sent"]["todo_0002_two"]["through"]), datetime.fromisoformat(T0))   # to the millisecond
        self.assertEqual(len((self.one / FILE).read_text().splitlines()), 2)

    def test_nothing_else_in_the_todo_changes(self):
        before = {p.name: p.read_bytes() for p in self.one.iterdir()}
        updated = tm.last_activity_ts(self.one)
        self.send(("todo_0001", [A]))
        after = {p.name: p.read_bytes() for p in self.one.iterdir() if p.name not in (FILE, ".notes.lock")}
        self.assertEqual(after, before)
        self.assertEqual(tm.last_activity_ts(self.one), updated)
        self.assertEqual(tm._prior_status_before_blocked(self.one), "Ready")

    def test_a_time_ahead_of_the_clock_is_taken_back_to_now(self):
        self.send(("todo_0001", [A]), through=(datetime.now().astimezone() + timedelta(hours=3)).isoformat())
        got = datetime.fromisoformat(self.last()["sent"]["todo_0001_one"]["through"])
        self.assertLess(abs((datetime.now().astimezone() - got).total_seconds()), 30)

    def test_a_malformed_payload_records_nothing_and_is_not_repeated(self):
        good = {"todo": "todo_0001", "to": [A]}
        ok = {**REST, "sent": [good]}
        for bad in ("", "not json SECRET", "[]", "null", {**ok, "text": "SECRET"}, {"sent": [good]}, {**ok, "through": "2026-01-02T03:04:05"},
                    {**ok, "through": "SECRET"}, {**ok, "through": 5}, {**ok, "from": T0, "through": FROM}, {**ok, "from": "2026-01-01"}, {**ok, "kinds": []}, {**ok, "kinds": "status"}, {**ok, "kinds": ["SECRET"]}, {**ok, "kinds": ["a|b"]}, {**ok, "kinds": ["a, b"]}, {**ok, "kinds": [1]}, {k: v for k, v in ok.items() if k != "from"}, {k: v for k, v in ok.items() if k != "kinds"}, {**ok, "through": "0001-01-01T00:00:00+14:00"}, {**ok, "sent": []}, {**ok, "sent": {}}, {**ok, "sent": [good, "SECRET"]},
                    *({**ok, "sent": [good, {**good, **x}]} for x in ({"to": []}, {"to": "SECRET"}, {"to": ["a b"]}, {"to": ["a|b"]}, {"to": ["a\nb"]},
                      {"to": [A, 5]}, {"todo": "/SECRET"}, {"todo": str(self.two)}, {"todo": "../x"}, {"todo": "todo_0002\n"}, {"todo": 2}, {"note": "SECRET"}))):
            with self.subTest(bad=bad):
                code, out = self.run_json("update-sent", stdin=bad if isinstance(bad, str) else json.dumps(bad))
                self.assertEqual((code, out["success"]), (2, False))
                self.assertIn("nothing was recorded", out["error"])
                self.assertNotIn("SECRET", json.dumps(out))
        self.assertEqual(list(self.root.rglob(FILE)), [])

    def test_arguments_are_refused(self):
        for cmd in ("update-sent", "last-updates-sent"):
            self.assertEqual(self.run_json(cmd, "todo_0001", stdin=json.dumps({**REST, "sent": [{"todo": "todo_0001", "to": [A]}]}))[0], 2)
        self.assertEqual(list(self.root.rglob(FILE)), [])

    def test_one_that_cannot_be_written_does_not_stop_the_others(self):
        (self.one / FILE).mkdir()
        code, out = self.send(("todo_0001", [A]), ("todo_0009", [A]), ("todo_0002", [A]))
        self.assertEqual((code, out["success"]), (1, False))
        self.assertEqual([r["success"] for r in out["results"]], [False, False, True])
        self.assertNotIn(str(self.root), out["results"][0]["error"])
        out = self.last()
        self.assertEqual((sorted(out["sent"]), out["unreadable"]), (["todo_0002_two"], ["todo_0001_one"]))

    def test_a_damaged_last_line_is_named_and_the_next_send_mends_it(self):
        self.send(("todo_0001", [A]))
        whole = (self.one / FILE).read_bytes()
        for bad in (whole + whole[:-1], whole + whole[:30], whole + b"\xff\xfe\n", whole + b"\n", b"", whole + b"x | y | z | w | v | u\n",
                    whole + whole.replace(b"tester", b""), whole + whole.replace(A.encode(), b""), whole + whole.replace(b"status", b"STATUS"), whole + whole.replace(FROM[:10].encode(), b"soon"),
                    whole + whole.rsplit(b"|", 1)[0] + b"\n"):
            with self.subTest(bad=bad[-40:]):
                (self.one / FILE).write_bytes(bad)
                out = self.last()
                self.assertEqual((out["sent"], out["unreadable"]), ({}, ["todo_0001_one"]))
        (self.one / FILE).write_bytes(whole + whole[:30])
        self.send(("todo_0001", [B]))
        self.assertEqual((self.last()["sent"]["todo_0001_one"]["to"], self.last()["unreadable"]), ([B], []))

    def test_two_at_once_lose_nothing(self):
        cmd = [sys.executable, str(HERE / "todo_mgr.py"), "--root", str(self.root), "--json", "update-sent"]
        ps = [subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=self.env) for _ in range(5)]
        for i, p in enumerate(ps):
            p.stdin.write(json.dumps({**REST, "sent": [{"todo": "todo_0001", "to": [f"r{i}"]}]}))
            p.stdin.close()
        for p in ps:
            self.assertEqual(p.wait(timeout=60), 0)
            p.stdout.close()
        self.assertEqual(sorted(l.split(" | ")[2] for l in (self.one / FILE).read_text().splitlines()), [f"r{i}" for i in range(5)])

    def test_it_waits_for_the_todos_own_lock(self):
        with tm.notes_lock(self.one):
            p = subprocess.Popen([sys.executable, str(HERE / "todo_mgr.py"), "--root", str(self.root), "--json", "update-sent"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=self.env)
            p.stdin.write(json.dumps({**REST, "sent": [{"todo": "todo_0001", "to": [A]}]}))
            p.stdin.close()
            with self.assertRaises(subprocess.TimeoutExpired):
                p.wait(timeout=3)
            self.assertFalse((self.one / FILE).exists())
        self.assertEqual(p.wait(timeout=30), 0)
        p.stdout.close()

    def test_a_duplicated_todo_and_its_children_have_told_nobody(self):
        shutil.copytree(self.two, self.one / "todo_0008_child")
        self.send(("todo_0001", [A]), ("todo_0008", [A]))
        r = subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), "--root", str(self.root), "duplicate", "todo_0001", "0007_copy"],
                           capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "todo_0007_copy/notes.md").exists())
        self.assertTrue((self.root / "todo_0007_copy/todo_0008_child/notes.md").exists())
        self.assertEqual(sorted(self.last()["sent"]), ["todo_0001_one", "todo_0008_child"])
        self.assertEqual(sorted(str(p.parent.relative_to(self.root)) for p in self.root.rglob(FILE)), ["todo_0001_one", "todo_0001_one/todo_0008_child"])

    def test_a_number_that_two_todos_share(self):
        """Seven are shared in the real store. The one nobody was told about must not count as told."""
        shutil.copytree(self.one, self.root / "completed/todo_0001_older")
        code, out = self.send(("todo_0001", [A]))
        self.assertEqual((code, out["success"]), (1, False))
        self.assertEqual(self.send(("todo_0001_older", [A]))[0], 0)
        self.assertEqual((list(self.last()["sent"]), self.last()["unreadable"]), (["todo_0001_older"], []))

    def test_a_todo_whose_folder_has_no_number(self):
        """Three are like that in the real store."""
        d = self.root / "task_made_up"
        shutil.copytree(self.two, d)
        self.assertEqual(self.send(("task_made_up", [A]), ("todo_0001_one", [B]))[0], 0)
        self.assertEqual(sorted(self.last()["sent"]), ["task_made_up", "todo_0001_one"])
        code, out = self.send(("todo_not_there", [A]), ("todo_0001_one", [B]))
        self.assertEqual((code, [r["success"] for r in out["results"]]), (1, [False, True]))

    def test_what_each_message_covered_is_given_back_newest_last(self):
        self.send(("todo_0001", [A]))
        self.send(("todo_0001", [B]), **{"from": "2026-01-02T00:00:00Z", "through": "2026-01-03T00:00:00Z", "kinds": ["new"]})
        got = self.last()["all"]["todo_0001_one"]
        self.assertEqual([(g["to"], g["kinds"]) for g in got], [([A], ["status", "comment"]), ([B], ["new"])])
        same = datetime.fromisoformat
        self.assertEqual([(same(g["from"]), same(g["through"])) for g in got], [(same(FROM), same(T0)), (same("2026-01-02T00:00:00+00:00"), same("2026-01-03T00:00:00+00:00"))])

    def test_a_long_file_gives_the_last_fifty_and_leaves_out_damaged_older_lines(self):
        self.send(("todo_0001", [A]))
        line = (self.one / FILE).read_bytes()
        many = [line.replace(A.encode(), b"r%d" % i) for i in range(60)]
        many[55] = b"broken \xff\n"
        (self.one / FILE).write_bytes(b"".join(many))
        self.assertEqual([g["to"][0] for g in self.last()["all"]["todo_0001_one"]], ["r%d" % i for i in range(10, 60) if i != 55])

    def test_damage_in_an_older_line_ends_with_the_next_send(self):
        (self.one / FILE).write_bytes(b"\xff\xfe broken\n")
        self.send(("todo_0001", [A]))
        self.assertEqual((list(self.last()["sent"]), self.last()["unreadable"]), (["todo_0001_one"], []))


if __name__ == "__main__":
    unittest.main()
