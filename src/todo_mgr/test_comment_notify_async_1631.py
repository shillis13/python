#!/usr/bin/env python3
"""todo_1631: a saved comment answers at once and is never saved twice.

Measured cause: ops_comment notified every assignee in turn before replying, and
each idle recipient's nudge takes ~8 s, so a 3-member team held the reply ~22 s and
the 8-member uai_app team ~65 s. The app gives up at 20 s, reported a SAVED comment
as failed, and its retry saved it again.

Also §0 / D0: status readers counted comment lines as statuses. A Blocked todo with
a comment restored to "comment", and a comment between In_Progress and Reviewing
hid the implementer from the separation-of-duties lock.

No test here spawns a notifier against the live tree (team Rule 11): in-process
tests replace _SPAWN_NOTIFIER, and the end-to-end ones run in a hermetic AI_ROOT
with a stub notifier library (lib_notify_recipients, todo_1682).

Run: python3 test_comment_notify_async_1631.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "todo_mgr.py"
PYLIB = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(PYLIB))
import todo_mgr as tm  # noqa: E402

OTHER = "00000000_000000_dead_tst"      # never a live session
OTHER2 = "00000000_000000_beef_tst"


def write_history(d: Path, rows):
    d.mkdir(parents=True, exist_ok=True)
    (d / "history.log").write_text("".join(f"{r}\n" for r in rows))


class StatusEntriesTests(unittest.TestCase):
    """D0: drop exactly {comment, notify, move}; every other value is unchanged."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t1631_d0_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    PSEUDO = ["comment | PianoMan | [aaaaaaaa|] why?", "notify | system:todo-comment | [aaaaaaaa] {}",
              "move | someone | moved under todo_0001"]
    # Real but non-standard values found in live histories (Throughline E1), plus a
    # line that doesn't parse. Each must behave exactly as before D0.
    KEPT = ["Needs_Derivation | a |", "Hold | a |", "Working | a |", "Needs_Research | a |",
            "Design | a |"]

    def test_blocked_restore_skips_each_pseudo_line(self):
        for pseudo in self.PSEUDO:
            with self.subTest(pseudo=pseudo.split()[0]):
                d = self.tmp / ("b_" + pseudo.split()[0])
                write_history(d, ["2026-01-01T00:00:00 | Ready | a |",
                                  "2026-01-01T00:01:00 | Blocked | a |",
                                  f"2026-01-01T00:02:00 | {pseudo}"])
                self.assertEqual(tm._prior_status_before_blocked(d), "Ready")

    def test_blocked_restore_keeps_every_other_value(self):
        for kept in self.KEPT:
            with self.subTest(kept=kept.split()[0]):
                d = self.tmp / ("k_" + kept.split()[0])
                write_history(d, ["2026-01-01T00:00:00 | Ready | a |",
                                  f"2026-01-01T00:00:30 | {kept}",
                                  "2026-01-01T00:01:00 | Blocked | a |"])
                self.assertEqual(tm._prior_status_before_blocked(d), kept.split()[0])

    def test_unparseable_line_behaves_as_before(self):
        d = self.tmp / "junk"
        write_history(d, ["2026-01-01T00:00:00 | Ready | a |", "garbage without separators",
                          "2026-01-01T00:01:00 | Blocked | a |"])
        # Before D0 the padded line's status was "" and the restore skipped it
        # (measured against the pre-D0 code): D0 must not change that.
        self.assertEqual(tm._prior_status_before_blocked(d), "Ready")

    def test_implementer_found_across_each_pseudo_line(self):
        for pseudo in self.PSEUDO:
            with self.subTest(pseudo=pseudo.split()[0]):
                d = self.tmp / ("s_" + pseudo.split()[0])
                write_history(d, ["2026-01-01T00:00:00 | In_Progress | impl |",
                                  f"2026-01-01T00:01:00 | {pseudo}",
                                  "2026-01-01T00:02:00 | Reviewing | impl |"])
                self.assertEqual(tm._actors_who_moved(d, "In_Progress", "Reviewing"), {"impl"})

    def test_a_kept_value_still_breaks_the_edge_as_before(self):
        for kept in self.KEPT:
            with self.subTest(kept=kept.split()[0]):
                d = self.tmp / ("e_" + kept.split()[0])
                write_history(d, ["2026-01-01T00:00:00 | In_Progress | impl |",
                                  f"2026-01-01T00:01:00 | {kept}",
                                  "2026-01-01T00:02:00 | Reviewing | impl |"])
                self.assertEqual(tm._actors_who_moved(d, "In_Progress", "Reviewing"), set())


class _FixtureRoot(unittest.TestCase):
    """A non-canonical todo root: the fixture guard forbids sending from it."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="t1631_root_"))
        self._prev_root = tm.CURRENT_ROOT
        self._prev_spawn = tm._SPAWN_NOTIFIER
        self.spawned = []
        tm._SPAWN_NOTIFIER = lambda name, cid: self.spawned.append((name, cid))
        env = {"PYTHONPATH": str(PYLIB), "PATH": "/usr/bin:/bin", "HOME": str(Path.home()),
               "TODO_ACTOR": "PianoMan",
               "AI_ROOT": os.environ.get("AI_ROOT", str(Path.home() / "AI/ai_root"))}
        subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "create", "Work"],
                       capture_output=True, text=True, env=env, check=True)
        subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "assign", "todo_0001",
                        f"uai://session/{OTHER}"], capture_output=True, text=True, env=env, check=True)
        tm.set_current_root(self.root)
        self.dir = next(p.parent for p in self.root.rglob("history.log"))

    def tearDown(self):
        tm._SPAWN_NOTIFIER = self._prev_spawn
        tm.set_current_root(self._prev_root)
        shutil.rmtree(self.root, ignore_errors=True)

    def comments(self):
        return [e for e in tm.read_history(self.dir) if e["status"] == "comment"]


class CommentIdTests(_FixtureRoot):
    def test_same_id_same_comment_is_a_duplicate_and_appends_nothing(self):
        a = tm.ops_comment("todo_0001", "A: b", session="PianoMan", comment_id="0123abcd")
        b = tm.ops_comment("todo_0001", "A: b", session="PianoMan", comment_id="0123abcd")
        self.assertTrue(a["success"] and b["success"])
        self.assertTrue(b.get("duplicate"))
        self.assertEqual(len(self.comments()), 1)

    def test_same_id_for_a_different_comment_is_refused(self):
        tm.ops_comment("todo_0001", "first", session="PianoMan", comment_id="0123abcd")
        for kw in ({"text": "second"}, {"text": "first", "reply_to": "deadbeef"},
                   {"text": "first", "session": "Someone"}):
            with self.subTest(**kw):
                r = tm.ops_comment("todo_0001", kw["text"], session=kw.get("session", "PianoMan"),
                                   reply_to=kw.get("reply_to", ""), comment_id="0123abcd")
                self.assertFalse(r["success"])
                self.assertIn("already used", r["error"])
        self.assertEqual(len(self.comments()), 1)

    def test_malformed_id_is_refused_before_anything_is_written(self):
        for bad in ("0123ABCD", "0123abc", "0123abcde", "zzzzzzzz", "01|3abcd", "] x"):
            with self.subTest(bad=bad):
                r = tm.ops_comment("todo_0001", "t", session="PianoMan", comment_id=bad)
                self.assertFalse(r["success"])
        self.assertEqual(self.comments(), [])

    def test_two_processes_racing_one_id_append_one_line(self):
        code = ("import sys; sys.path[:0]=[%r,%r]; import todo_mgr as tm; from pathlib import Path;"
                "tm.set_current_root(Path(%r)); tm._SPAWN_NOTIFIER=lambda *a: None;"
                "print(tm.ops_comment('todo_0001','race: x',session='PianoMan',comment_id='feedface'))"
                ) % (str(HERE), str(PYLIB), str(self.root))
        env = {**os.environ, "PYTHONPATH": str(PYLIB)}
        procs = [subprocess.Popen([sys.executable, "-c", code], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(6)]
        for p in procs:
            p.communicate(timeout=60)
        self.assertEqual(len([c for c in self.comments() if "race: x" in c["note"]]), 1)


    def test_the_lookup_and_the_append_hold_one_lock(self):
        """Deterministic race: every history read sleeps, so two posts of one id
        are both inside the lookup at once unless the lock serialises them. The
        process race above passes without the lock on a fast machine; this does not."""
        import threading
        real = tm.read_history

        def slow(d):
            time.sleep(0.3)
            return real(d)
        tm.read_history = slow
        try:
            results = []
            ts = [threading.Thread(target=lambda: results.append(
                tm.ops_comment("todo_0001", "lock: y", session="PianoMan", comment_id="c0ffee00")))
                for _ in range(3)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(30)
        finally:
            tm.read_history = real
        self.assertEqual(len([c for c in self.comments() if "lock: y" in c["note"]]), 1)
        self.assertEqual(sum(1 for r in results if r.get("duplicate")), 2)


class FixtureGuardTests(_FixtureRoot):
    def test_a_fixture_root_never_spawns_a_notifier(self):
        r = tm.ops_comment("todo_0001", "hello", session="PianoMan")
        self.assertTrue(r["success"])
        self.assertEqual(self.spawned, [], "the guard must run before any spawn")
        self.assertTrue(r["notify"]["failed"], "and the refusal is reported, as before")


class NotifyStateTests(unittest.TestCase):
    def test_pending_past_its_bound_reads_unconfirmed(self):
        rec = {"state": "pending", "recipients": ["x"], "started_epoch": 1000.0, "bound_s": 40}
        hist = [{"status": "notify", "note": tm._notify_note("0123abcd", rec)}]
        self.assertEqual(tm.comment_notify_state(hist, "0123abcd", now=1030)["state"], "pending")
        st = tm.comment_notify_state(hist, "0123abcd", now=1041)
        self.assertEqual(st["state"], "unconfirmed")
        self.assertIn("40 s", st["detail"])

    def test_done_wins_over_pending(self):
        hist = [{"status": "notify", "note": tm._notify_note("0123abcd", {"state": "pending", "started_epoch": 1, "bound_s": 1})},
                {"status": "notify", "note": tm._notify_note("0123abcd", {"state": "done", "sent": ["x"]})}]
        self.assertEqual(tm.comment_notify_state(hist, "0123abcd", now=10**9)["state"], "done")

    def test_a_notify_record_is_one_line_even_with_newlines_in_errors(self):
        note = tm._notify_note("0123abcd", {"state": "done", "failed": [{"to": "x", "error": "a\nb\r\nc"}]})
        self.assertNotIn("\n", note)
        self.assertEqual(tm._notify_records([{"status": "notify", "note": note}], "0123abcd")[0]["failed"][0]["error"],
                         "a\nb\r\nc")

    def test_bound_cuts_remaining_recipients_to_unconfirmed(self):
        prev = tm._notify_root_ok
        tm._notify_root_ok = lambda: (True, "")
        try:
            out = tm._notify_comment("todo_0001", ["a", "b"], "t", "PianoMan", "0123abcd",
                                     deadline=time.monotonic() - 1)
        finally:
            tm._notify_root_ok = prev
        self.assertEqual(out["sent"], [])
        self.assertEqual([u["to"] for u in out["unconfirmed"]], ["a", "b"])


_SLOW_NOTIFIER = """
import json, os, time
from pathlib import Path
def notify_recipients(recipients, subject, body, ref, sender, deadline=None):
    rows = []
    for to in recipients:
        time.sleep(float(os.environ.get("T1631_DELAY", "0")))
        Path(os.environ["T1631_SENTINEL"]).open("a").write(json.dumps(
            {"to": to, "subject": subject, "sender": sender}) + "\\n")
        rows.append({"recipient": to, "outcome": "delivered", "reason": ""})
    return rows
"""


def _install_id_alloc(ai_root: Path) -> None:
    """todo_1693: todo_mgr refuses to create without lib_id_alloc under AI_ROOT. Copy the
    real one from the AI_ROOT this test runs against into the fake root."""
    src = Path(os.environ.get("AI_ROOT") or (Path.home() / "AI" / "ai_root")) \
        / "ai_general" / "scripts" / "utils" / "lib_id_alloc.py"
    dst = ai_root / "ai_general" / "scripts" / "utils"
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dst / "lib_id_alloc.py")


class HermeticEndToEndTests(unittest.TestCase):
    """The real CLI and a real detached child, in a fake AI_ROOT with a stub sender."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t1631_e2e_"))
        self.ai_root = self.tmp / "ai_root"
        self.canonical = self.ai_root / "ai_general" / "work" / "todos"
        self.canonical.mkdir(parents=True)
        cli = self.ai_root / "ai_general" / "scripts" / "messages"
        cli.mkdir(parents=True)
        (cli / "lib_notify_recipients.py").write_text(_SLOW_NOTIFIER)
        _install_id_alloc(self.ai_root)
        (self.ai_root / "ai_general" / "logs").mkdir()
        self.sentinel = self.tmp / "sent.jsonl"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *a, delay="0", tracking=""):
        env = {"PYTHONPATH": str(PYLIB), "PATH": "/usr/bin:/bin", "HOME": str(self.tmp),
               "TODO_ACTOR": "PianoMan", "AI_ROOT": str(self.ai_root),
               "T1631_SENTINEL": str(self.sentinel), "T1631_DELAY": delay}
        if tracking:
            env["AI_TRACKING_ID"] = tracking
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.canonical), *a],
                              capture_output=True, text=True, env=env, timeout=120)

    def hist(self):
        return tm.read_history(next(self.canonical.rglob("history.log")).parent)

    def wait_done(self, cid, limit=60):
        end = time.time() + limit
        while time.time() < end:
            if tm.comment_notify_state(self.hist(), cid)["state"] == "done":
                return True
            time.sleep(0.2)
        return False

    def sends(self):
        return [json.loads(x) for x in self.sentinel.read_text().splitlines()] if self.sentinel.exists() else []

    def test_reply_returns_before_a_slow_send_and_the_child_records_the_outcome(self):
        self.run_cli("create", "Work")
        self.run_cli("assign", "todo_0001", f"uai://session/{OTHER}")
        self.run_cli("assign", "todo_0001", f"uai://session/{OTHER2}")
        t0 = time.monotonic()
        r = self.run_cli("comment", "todo_0001", "--text", "A: b", "--comment-id", "0123abcd",
                         delay="5", tracking="20991231_000000_cafe0001_cla")
        took = time.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("notifying 2 recipient(s) in the background", r.stdout)
        self.assertLess(took, 4, "two 5 s sends must not hold the reply")
        self.assertTrue(self.wait_done("0123abcd"), "the child must record an outcome")
        st = tm.comment_notify_state(self.hist(), "0123abcd")
        self.assertEqual(sorted(st["sent"]), sorted([f"uai://session/{OTHER}", f"uai://session/{OTHER2}"]))
        self.assertEqual({s["sender"] for s in self.sends()}, {"20991231_000000_cafe0001_cla"},
                         "the child keeps the caller's own sender identity")

    def test_rerunning_the_child_never_notifies_twice(self):
        self.run_cli("create", "Work")
        self.run_cli("assign", "todo_0001", f"uai://session/{OTHER}")
        self.run_cli("comment", "todo_0001", "--text", "once", "--comment-id", "0badcafe")
        self.assertTrue(self.wait_done("0badcafe"))
        r = self.run_cli("notify-comment", "todo_0001", "0badcafe")
        self.assertIn("already notified", r.stdout)
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(len([e for e in self.hist() if e["status"] == "notify"]), 2,
                         "one pending and one done record, nothing more")

    def test_a_retry_with_the_same_id_appends_and_notifies_nothing(self):
        self.run_cli("create", "Work")
        self.run_cli("assign", "todo_0001", f"uai://session/{OTHER}")
        self.run_cli("comment", "todo_0001", "--text", "same", "--comment-id", "abcdef01")
        self.assertTrue(self.wait_done("abcdef01"))
        r = self.run_cli("comment", "todo_0001", "--text", "same", "--comment-id", "abcdef01")
        self.assertIn("not added again", r.stdout)
        self.assertEqual(len([e for e in self.hist() if e["status"] == "comment"]), 1)
        self.assertEqual(len(self.sends()), 1)

    def test_wait_keeps_the_synchronous_contract(self):
        self.run_cli("create", "Work")
        self.run_cli("assign", "todo_0001", f"uai://session/{OTHER}")
        r = self.run_cli("comment", "todo_0001", "--text", "w", "--wait")
        self.assertIn("→ notified:", r.stdout)
        self.assertNotIn("background", r.stdout)

    def test_an_unknown_flag_is_refused_and_nothing_is_added(self):
        self.run_cli("create", "Work")
        r = self.run_cli("comment", "todo_0001", "--text", "t", "--comment-idd", "x")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nothing was added", r.stdout + r.stderr)
        self.assertEqual([e for e in self.hist() if e["status"] == "comment"], [])

    def test_history_shows_an_expired_pending_as_unconfirmed(self):
        self.run_cli("create", "Work")
        d = next(self.canonical.rglob("history.log")).parent
        tm.append_history(d, "comment", session="PianoMan", note="[0123abcd|] hi")
        tm.append_history(d, "notify", session=tm.NOTIFY_SENDER, note=tm._notify_note(
            "0123abcd", {"state": "pending", "recipients": ["x"], "started_epoch": 1.0, "bound_s": 40}))
        r = self.run_cli("history", "todo_0001")
        self.assertIn("unconfirmed (no result after 40 s)", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
