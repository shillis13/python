"""todo_1682: _notify_comment sends through the shared notifier, lib_notify_recipients.

The library is loaded by path from AI_ROOT (like lib_id_alloc, todo_1693). Every AI_ROOT here is a
temporary folder holding a RECORDING stub of the library, so nothing is sent (team Rule 1/11). The
subject and body wording and the recorded sent / failed / unconfirmed format must not change.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
for _d in (str(HERE.parent), str(HERE)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import todo_mgr as tm  # noqa: E402

A = "uai://session/00000000_000000_dead_tst"
B = "uai://session/00000000_000000_dead_ts2"

# Records each call as one JSON line; answers with the outcome T1682_ROWS names per recipient.
STUB_LIB = '''
import json, os
from pathlib import Path
def notify_recipients(recipients, subject, body, ref, sender, deadline=None):
    Path(os.environ["T1682_LOG"]).open("a").write(json.dumps({
        "module": __name__, "recipients": list(recipients), "subject": subject, "body": body,
        "ref": ref, "sender": sender, "deadline": deadline}) + "\\n")
    rows = json.loads(os.environ.get("T1682_ROWS") or "{}")
    return [{"recipient": r, "outcome": rows.get(r, ["delivered", ""])[0],
             "reason": rows.get(r, ["delivered", ""])[1]} for r in recipients]
'''


@pytest.fixture
def ai_root(tmp_path, monkeypatch):
    root = tmp_path / "ai_root"
    lib_dir = root / "ai_general" / "scripts" / "messages"
    lib_dir.mkdir(parents=True)
    (lib_dir / "lib_notify_recipients.py").write_text(STUB_LIB)
    monkeypatch.setattr(tm, "_AI_ROOT", root)
    monkeypatch.setattr(tm, "_NOTIFIER", {}, raising=False)
    monkeypatch.setattr(tm, "_notify_root_ok", lambda: (True, ""))
    monkeypatch.setenv("T1682_LOG", str(tmp_path / "calls.jsonl"))
    monkeypatch.delenv("AI_TRACKING_ID", raising=False)
    monkeypatch.delenv("T1682_ROWS", raising=False)

    def _no_subprocess(*a, **k):
        raise AssertionError("_notify_comment must not shell out to the messaging CLI")
    monkeypatch.setattr(tm.subprocess, "run", _no_subprocess)
    log = tmp_path / "calls.jsonl"
    return SimpleNamespace(
        root=root,
        calls=lambda: [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else [])


def test_one_call_to_notify_recipients_with_unchanged_wording(ai_root):
    text = "Sending this back.\n\nSee step 3."
    out = tm._notify_comment("todo_0001_work", [A, B], text, "PianoMan", "0123abcd",
                             deadline=123.0)
    calls = ai_root.calls()
    assert len(calls) == 1
    c = calls[0]
    assert c["recipients"] == [A, B]
    assert c["subject"] == "Comment on todo_0001_work from PianoMan"
    assert c["body"] == ("New comment on todo_0001_work from PianoMan:\n\n"
                         "Sending this back.\n\nSee step 3.\n\n"
                         "(comment 0123abcd — read the full thread with: "
                         "todos-mgr history todo_0001_work)")
    assert c["ref"] == "todo_0001_work"
    assert c["deadline"] == 123.0
    assert out == {"recipients": [A, B], "sent": [A, B], "failed": [], "unconfirmed": []}


def test_no_commenter_reads_someone(ai_root):
    tm._notify_comment("todo_0001", [A], "t", "", "0123abcd")
    c = ai_root.calls()[0]
    assert c["subject"] == "Comment on todo_0001 from someone"
    assert c["body"].startswith("New comment on todo_0001 from someone:\n\nt\n\n")


def test_sender_is_the_service_identity_not_the_commenter(ai_root):
    tm._notify_comment("todo_0001", [A], "t", "PianoMan", "0123abcd")
    assert ai_root.calls()[0]["sender"] == tm.NOTIFY_SENDER == "system:todo-comment"


def test_a_real_session_keeps_its_own_identity_as_sender(ai_root, monkeypatch):
    monkeypatch.setenv("AI_TRACKING_ID", "20991231_000000_cafe0001_cla")
    tm._notify_comment("todo_0001", [A], "t", "PianoMan", "0123abcd")
    assert ai_root.calls()[0]["sender"] == "20991231_000000_cafe0001_cla"


def test_outcomes_map_onto_the_recorded_format(ai_root, monkeypatch):
    rs = [f"uai://session/00000000_000000_dead_t{i}" for i in range(5)]
    monkeypatch.setenv("T1682_ROWS", json.dumps({
        rs[0]: ["delivered", ""],
        rs[1]: ["stored_not_nudged", "mail stored; the nudge reached nobody"],
        rs[2]: ["recipient_stopped", "mail stored; the recipient is a stopped session"],
        rs[3]: ["failed", "SenderUnresolved: no sender"],
        rs[4]: ["not_attempted", "not attempted: the notifier's overall time bound ran out"]}))
    out = tm._notify_comment("todo_0001", rs, "t", "PianoMan", "0123abcd")
    assert set(out) == {"recipients", "sent", "failed", "unconfirmed"}
    assert out["sent"] == [rs[0]]
    assert out["failed"] == [
        {"to": rs[1], "error": "stored_not_nudged: mail stored; the nudge reached nobody"},
        {"to": rs[2], "error": "recipient_stopped: mail stored; the recipient is a stopped session"},
        {"to": rs[3], "error": "SenderUnresolved: no sender"}]
    assert out["unconfirmed"] == [
        {"to": rs[4], "error": "not attempted: the notifier's overall time bound ran out"}]


def test_a_missing_library_is_reported_against_every_recipient(ai_root, capsys):
    (ai_root.root / "ai_general" / "scripts" / "messages" / "lib_notify_recipients.py").unlink()
    out = tm._notify_comment("todo_0001", [A, B], "t", "PianoMan", "0123abcd")
    assert out["sent"] == [] and [f["to"] for f in out["failed"]] == [A, B]
    assert all("not found" in f["error"] for f in out["failed"])
    assert "nobody was notified" in capsys.readouterr().err


def test_loaded_by_path_under_a_private_module_name(ai_root, monkeypatch):
    import types
    foreign = types.ModuleType("lib_notify_recipients")
    foreign.notify_recipients = lambda *a, **k: pytest.fail("a foreign module was used")
    monkeypatch.setitem(sys.modules, "lib_notify_recipients", foreign)
    tm._notify_comment("todo_0001", [A], "t", "PianoMan", "0123abcd")
    assert ai_root.calls()[0]["module"] == "_todo_mgr_lib_notify_recipients"
    assert "_todo_mgr_lib_notify_recipients" not in sys.modules


def test_the_fixture_guard_still_runs_first(ai_root, monkeypatch):
    monkeypatch.setattr(tm, "_notify_root_ok", lambda: (False, "outside the canonical store"))
    out = tm._notify_comment("todo_0001", [A], "t", "PianoMan", "0123abcd")
    assert ai_root.calls() == []
    assert out["failed"] == [{"to": A, "error": "not notified: outside the canonical store"}]
