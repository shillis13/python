"""todo_1398 — guard a DESTRUCTIVE section replace + add a non-breaking append mode (Hazard-2 of todo_1074).

`update(section=...)` REPLACES a section. On a long-lived section that silently erases accumulated content
(Hardy's hazard). Hamilton's decision (2026-11-02, option ii): refuse a replace that discards MORE THAN HALF
of the existing section's bytes AND MORE THAN 200 bytes, unless `--override "<reason>"`; enforcement behind
its OWN env flag `TODO_1398_ENFORCE`, WARN-ONLY + would-refuse-logged by default (PianoMan flips it on later).
Plus a non-breaking `--append` / `mode="append"` so "add my findings" has a correct verb; default stays
replace, so no live caller breaks. NO required-mode argument (option i is off the table).
"""
import os
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402

# A notes.md whose "Notes" section has a big accumulated body (>400 bytes) — the thing worth protecting.
BIG = "History:\n" + "\n".join(f"- finding {i}: " + "x" * 20 for i in range(20))   # ~ 600+ bytes


def _notes(tmp_path, body=BIG):
    p = tmp_path / "notes.md"
    p.write_text(f"## Contents\n\n### Notes\n\n{body}\n\n### Approach\n\nkeep\n")
    return p


@pytest.fixture(autouse=True)
def _default_flag_off(monkeypatch):
    monkeypatch.delenv("TODO_1398_ENFORCE", raising=False)   # warn-only is the default


# ───────────────────────── the reason function (unit) ─────────────────────────

def test_reason_fires_on_large_shrink():
    # old 600, new 10 → discarded 590 > 200 AND > 300 (half) → reason.
    assert tm._destructive_replace_reason("x" * 600, "tiny") is not None


def test_reason_silent_on_small_edit():
    # old 600, new 560 → discarded 40 → allowed.
    assert tm._destructive_replace_reason("x" * 600, "y" * 560) is None


def test_reason_silent_under_200_bytes_even_if_over_half():
    # old 150, new 5 → discarded 145 > half(75) but NOT > 200 → allowed (both conditions required).
    assert tm._destructive_replace_reason("x" * 150, "z" * 5) is None


def test_reason_silent_on_growth():
    assert tm._destructive_replace_reason("x" * 300, "y" * 900) is None


# ───────────────────────── replace guard (via the chokepoint) ─────────────────────────

def test_large_replace_refused_when_flag_on(tmp_path, monkeypatch):
    monkeypatch.setenv("TODO_1398_ENFORCE", "1")
    p = _notes(tmp_path)
    before = p.read_text()
    with pytest.raises(tm.DestructiveReplaceError):
        tm.update_notes_section(p, "Notes", "oops just my one note")
    assert p.read_text() == before                       # file preserved on refusal


def test_large_replace_warn_only_by_default_logs_and_proceeds(tmp_path):
    p = _notes(tmp_path)
    log = Path(tm.CURRENT_ROOT) / ".todo_1398_would_refuse.log"
    # (warn-only is default; the destructive replace is ALLOWED but recorded)
    existed = log.exists()
    before_sz = log.stat().st_size if existed else 0
    tm.update_notes_section(p, "Notes", "oops just my one note")   # must NOT raise
    assert "oops just my one note" in p.read_text()       # replace happened (warn-only)
    assert log.exists() and log.stat().st_size > before_sz  # would-refuse recorded


def test_override_bypasses_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("TODO_1398_ENFORCE", "1")
    p = _notes(tmp_path)
    tm.update_notes_section(p, "Notes", "deliberate wipe", override="superseded; archived elsewhere")
    assert "deliberate wipe" in p.read_text()             # override forces the replace
    assert "finding 0" not in p.read_text()


def test_small_edit_passes_through_even_when_flag_on(tmp_path, monkeypatch):
    monkeypatch.setenv("TODO_1398_ENFORCE", "1")
    p = _notes(tmp_path)
    # replace with a similar-size body (small net shrink) → not refused.
    tm.update_notes_section(p, "Notes", "History:\n" + "\n".join(f"- finding {i}: " + "y" * 20
                                                                 for i in range(19)))
    assert "finding 18" in p.read_text()


def test_new_section_not_subject_to_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("TODO_1398_ENFORCE", "1")
    p = _notes(tmp_path)
    tm.update_notes_section(p, "BrandNew", "tiny")        # no old body → no guard, no raise
    assert "BrandNew" in p.read_text()


# ───────────────────────── append mode (non-breaking) ─────────────────────────

def test_append_mode_keeps_old_and_adds_new(tmp_path, monkeypatch):
    monkeypatch.setenv("TODO_1398_ENFORCE", "1")          # append is never the destructive case
    p = _notes(tmp_path)
    tm.update_notes_section(p, "Notes", "- finding NEW: appended", mode="append")
    body = tm.extract_section_body(p, "Notes")
    assert "finding 0" in body and "finding NEW: appended" in body   # old preserved + new added


def test_append_to_empty_section_just_writes(tmp_path):
    p = tmp_path / "notes.md"
    p.write_text("## Contents\n\n### Notes\n\n### Approach\n\nx\n")
    tm.update_notes_section(p, "Notes", "first content", mode="append")
    assert "first content" in tm.extract_section_body(p, "Notes")


def test_default_mode_is_replace(tmp_path):
    p = _notes(tmp_path, body="small")
    tm.update_notes_section(p, "Notes", "replaced")       # no mode arg → replace
    assert tm.extract_section_body(p, "Notes") == "replaced"


# ───────────────────────── public seam: ops_update ─────────────────────────

def test_ops_update_refuses_destructive_replace_when_flag_on(tmp_path, monkeypatch):
    root = tmp_path / "todos"
    root.mkdir()
    env = dict(os.environ, TODO_ROOT=str(root), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    import subprocess
    r = subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), "create", "thing", "--root", str(root)],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    monkeypatch.setattr(tm, "CURRENT_ROOT", root)
    monkeypatch.setenv("TODO_1398_ENFORCE", "1")
    tm.ops_update(identifier="todo_0001", section="Notes", content="x" * 600)   # seed a big section
    res = tm.ops_update(identifier="todo_0001", section="Notes", content="tiny")
    assert res["success"] is False and "error" in res
    # append mode via the seam succeeds and keeps the old body
    res2 = tm.ops_update(identifier="todo_0001", section="Notes", content="added", mode="append")
    assert res2["success"] is True
    assert "added" in tm.ops_get_section("todo_0001", "Notes")["content"]
