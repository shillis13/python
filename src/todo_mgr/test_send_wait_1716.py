#!/usr/bin/env python3
"""todo_1716 part 2: messaging.py send returns once stored (delivery runs in a detached child,
`delivery: {"state": "pending"}`). todo_mgr's comment notifier reads the SYNCHRONOUS result
(_parse_send_result wants a delivery list with a delivered entry), and already runs detached
(todo_1631), so it asks for today's behaviour with --wait.

Nothing here sends: subprocess.run is replaced and the CLI path is a stub file in a temp root.

Run: python3 test_send_wait_1716.py
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import todo_mgr as tm  # noqa: E402

FAKE = "00000000_000000_dead_tst"


class _Proc:
    def __init__(self, stdout, returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, "", returncode


class SendWaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t1716_tm_"))
        cli = self.tmp / "ai_general" / "scripts" / "messages"
        cli.mkdir(parents=True)
        (cli / "messaging.py").write_text("# stub; never run\n")
        self.saved = (tm._AI_ROOT, tm._notify_root_ok, tm.subprocess.run)
        tm._AI_ROOT = self.tmp
        tm._notify_root_ok = lambda: (True, "")
        self.calls = []

        def fake_run(argv, **kw):
            self.calls.append(argv)
            return _Proc(json.dumps({"success": True,
                                     "delivery": [{"to": FAKE, "delivered": True}]}))

        tm.subprocess.run = fake_run

    def tearDown(self):
        tm._AI_ROOT, tm._notify_root_ok, tm.subprocess.run = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_comment_notify_goes_through_the_shared_notifier_not_the_cli(self):
        """todo_1682 rebase: comment notifications call lib_notify_recipients, whose
        send_message library call is synchronous (b4a01b98: library calls are unchanged unless
        passed deliver="background"), so no `send` subprocess and no --wait is needed."""
        seen = []

        class _Lib:
            def notify_recipients(self, recipients, subject, body, ref, sender, deadline=None):
                seen.append((list(recipients), ref))
                return [{"recipient": r, "outcome": "delivered", "reason": ""}
                        for r in recipients]

        saved = tm._notifier
        tm._notifier = lambda: _Lib()
        try:
            out = tm._notify_comment("todo_0001", [f"uai://session/{FAKE}"], "t",
                                     "PianoMan", "0123abcd")
        finally:
            tm._notifier = saved
        self.assertEqual(out["sent"], [f"uai://session/{FAKE}"])
        self.assertEqual(seen, [([f"uai://session/{FAKE}"], "todo_0001")])
        self.assertFalse([a for a in self.calls if len(a) > 2 and a[2] == "send"])

    def test_stored_but_not_nudged_is_not_reported_as_sent(self):
        class _Lib:
            def notify_recipients(self, recipients, *a, **k):
                return [{"recipient": r, "outcome": "stored_not_nudged", "reason": "queued"}
                        for r in recipients]

        saved = tm._notifier
        tm._notifier = lambda: _Lib()
        try:
            out = tm._notify_comment("todo_0001", [f"uai://session/{FAKE}"], "t",
                                     "PianoMan", "0123abcd")
        finally:
            tm._notifier = saved
        self.assertEqual(out["sent"], [])
        self.assertTrue(out["failed"][0]["error"].startswith("stored_not_nudged"))

    def test_pending_shape_alone_is_not_reported_as_delivered(self):
        """Without --wait the CLI would answer `delivery: {"state": "pending"}`; the parser must
        not upgrade that to "sent" (it is why --wait is passed)."""
        ok, _ = tm._parse_send_result(_Proc(json.dumps(
            {"success": True, "delivery": {"state": "pending", "recipients": [FAKE]}})))
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
