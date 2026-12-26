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
def _isolated(tmp_path, monkeypatch):
    """Warn-only (the default), with the warn log in a temp root. Without the second line the warn test
    wrote its rows into the REAL todos folder's log (48 of its first 51 lines)."""
    monkeypatch.delenv("TODO_1398_ENFORCE", raising=False)
    monkeypatch.setattr(tm, "CURRENT_ROOT", tmp_path)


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
    log = tmp_path / ".todo_1398_would_refuse.log"
    assert not log.exists()
    # (warn-only is default; the destructive replace is ALLOWED but recorded)
    tm.update_notes_section(p, "Notes", "oops just my one note")   # must NOT raise
    assert "oops just my one note" in p.read_text()       # replace happened (warn-only)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and "WOULD-REFUSE-REPLACE" in lines[0]  # would-refuse recorded, here only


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


# ───────────────────────── sizes are bytes; overrides are recorded; modes are checked ─────────────────

def test_sizes_are_counted_in_bytes():
    # 150 characters, 450 bytes: the rule is written in bytes, so this is over the 200-byte floor.
    assert tm._destructive_replace_reason("\u2014" * 150, "") is not None
    assert "450 bytes" in tm._destructive_replace_reason("\u2014" * 150, "")


@pytest.mark.parametrize("enforce", ["1", ""])
def test_override_is_recorded_in_history(tmp_path, monkeypatch, enforce):
    monkeypatch.setenv("TODO_1398_ENFORCE", enforce)
    p = _notes(tmp_path)
    tm.update_notes_section(p, "Notes", "deliberate wipe", override="superseded\nsee archive")
    hist = tm.read_history(tmp_path)
    assert [(e["status"], e["note"].split(":")[0]) for e in hist] == [("section", "OVERRIDE"), ("section", "TEXT")]   # TEXT: todo_2149
    assert "OVERRIDE: superseded" in hist[0]["note"] and "'Notes'" in hist[0]["note"]
    assert not (tmp_path / ".todo_1398_would_refuse.log").exists()   # an override is not a would-refuse


def test_override_event_is_not_a_status(tmp_path, monkeypatch):
    """A 'section' line must not look like a status change to the 0718 readers."""
    p = _notes(tmp_path)
    tm.append_history(tmp_path, "In_Progress")
    tm.update_notes_section(p, "Notes", "wipe", override="why")
    tm.append_history(tmp_path, "Blocked")
    assert [e["status"] for e in tm._status_entries(tm.read_history(tmp_path))] == ["In_Progress", "Blocked"]
    assert tm._prior_status_before_blocked(tmp_path) == "In_Progress"


def test_override_not_needed_is_not_recorded(tmp_path):
    p = _notes(tmp_path, body="small")
    tm.update_notes_section(p, "Notes", "also small", override="just in case")
    assert "OVERRIDE" not in (tmp_path / "history.log").read_text()


def test_override_that_cannot_be_recorded_changes_nothing(tmp_path, monkeypatch):
    p = _notes(tmp_path)
    before = p.read_bytes()
    monkeypatch.setattr(tm, "append_history", lambda *a, **k: False)
    with pytest.raises(ValueError, match="could not be recorded"):
        tm.update_notes_section(p, "Notes", "wipe", override="why")
    assert p.read_bytes() == before


@pytest.mark.parametrize("mode", ["apend", "", "APPEND", None])
def test_unknown_mode_is_refused_not_treated_as_replace(tmp_path, mode):
    p = _notes(tmp_path)
    before = p.read_bytes()
    with pytest.raises(ValueError, match="mode"):
        tm.update_notes_section(p, "Notes", "added", mode=mode)
    with pytest.raises(ValueError, match="mode"):
        tm.update_notes_section(p, "NoSuchSection", "added", mode=mode)
    assert p.read_bytes() == before


def _cli(root, *args):
    import json
    import subprocess
    env = dict(os.environ, TODO_ROOT=str(root), PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    r = subprocess.run([sys.executable, str(HERE / "todo_mgr.py"), "--json", *args, "--root", str(root)],
                       capture_output=True, text=True, env=env, timeout=60)
    return r.returncode, json.loads(r.stdout)


def test_command_line_append_mode_and_override(tmp_path):
    root = tmp_path / "todos"
    root.mkdir()
    rc, made = _cli(root, "create", "thing")
    assert rc == 0, made
    notes = next(root.glob("todo_0001*")) / "notes.md"

    def up(content, *more):
        return _cli(root, "update", "--id", "todo_0001", "--section", "Notes", "--content", content, *more)

    assert up("first")[0] == 0
    assert up("second", "--append")[0] == 0
    assert up("third", "--mode", "append")[0] == 0
    assert tm.extract_section_body(notes, "Notes") == "first\n\nsecond\n\nthird"
    before = notes.read_bytes()
    rc, res = up("fourth", "--mode", "apend")
    assert rc == 1 and "mode" in json_error(res) and notes.read_bytes() == before
    assert up("x" * 600)[0] == 0
    assert up("tiny", "--override", "archived elsewhere")[0] == 0
    assert tm.extract_section_body(notes, "Notes") == "tiny"
    assert "OVERRIDE: archived elsewhere" in (notes.parent / "history.log").read_text()


def json_error(res):
    return str(res.get("error", ""))


# ───────────────────────── r2: Rook's review ─────────────────────────

def _json_update(capsys, monkeypatch, root, *args):
    """The real --json dispatch, in process. Returns the parsed result."""
    import json
    monkeypatch.setattr(tm, "CURRENT_ROOT", root)
    try:
        tm.run_json_command(["update", *args])
    except SystemExit:
        pass
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def todo_dir(tmp_path):
    """One todo with a big Notes section, made by hand (no child process)."""
    root = tmp_path / "todos"
    root.mkdir()
    d = root / "todo_0001_thing"
    d.mkdir()
    (d / "In_Progress.status").write_text("")
    _notes(d)
    return d


_BASE = ["--id", "todo_0001", "--section", "Notes", "--content", "short"]


@pytest.mark.parametrize("extra", [
    ["--mode"], ["--override"], ["--override", ""], ["--mode", ""], ["--mode", "apend"],
    ["--mode", "--override", "why"], ["--override", "--append"], ["--append", "--mode", "replace"],
    ["--append", "--append"], ["--mode", "append", "--mode", "replace"],
    ["--override", "a", "--override", "b"],
    # anything left over is refused: --opt=value isn't supported, and a typo must not become a replace
    ["--mode=append"], ["--apend"], ["--override=archived elsewhere"], ["--append=1"], ["-append"],
    ["--override", "--apend"],                      # an option where the reason belongs is no reason
    ["append"], ["todo_0001"], ["--override", "archived", "elsewhere"], [""],
], ids=" ".join)
def test_malformed_new_options_never_write(todo_dir, capsys, monkeypatch, extra):
    before = (todo_dir / "notes.md").read_bytes()
    res = _json_update(capsys, monkeypatch, todo_dir.parent, *_BASE, *extra)
    assert res.get("error") and not res.get("success")
    assert (todo_dir / "notes.md").read_bytes() == before
    assert not (todo_dir / "history.log").exists()


@pytest.mark.parametrize("flag", ["--append", "--mode", "--override", "--mode=append", "--override=why"])
def test_a_new_option_is_not_taken_as_the_content(todo_dir, capsys, monkeypatch, flag):
    before = (todo_dir / "notes.md").read_bytes()
    res = _json_update(capsys, monkeypatch, todo_dir.parent,
                       "--id", "todo_0001", "--section", "Notes", "--content", flag)
    assert res.get("error") and (todo_dir / "notes.md").read_bytes() == before


@pytest.mark.parametrize("extra,body", [
    ([], "short"), (["--append"], "old\n\nshort"), (["--mode", "append"], "old\n\nshort"),
    (["--append", "--mode", "append"], "old\n\nshort"), (["--mode", "replace"], "short"),
])
@pytest.mark.parametrize("ref", [["--id", "todo_0001"], ["todo_0001"]], ids=["--id", "positional"])
def test_well_formed_options_work_with_either_kind_of_ref(todo_dir, capsys, monkeypatch, ref, extra, body):
    _notes(todo_dir, body="old")
    res = _json_update(capsys, monkeypatch, todo_dir.parent, *ref, *_BASE[2:], *extra)
    assert res["success"] is True
    assert tm.extract_section_body(todo_dir / "notes.md", "Notes") == body


def test_options_left_out_still_mean_replace(todo_dir, capsys, monkeypatch):
    res = _json_update(capsys, monkeypatch, todo_dir.parent, *_BASE)
    assert res["success"] is True and res["mode"] == "replace"
    assert tm.extract_section_body(todo_dir / "notes.md", "Notes") == "short"


@pytest.mark.parametrize("text", [
    "### Findings\n\nordinary text", "intro\n\n## Findings\n\ntext",      # a heading that ends the section
    "   ### Findings\ntext", "page\x0c### Findings\ntext",
    "```\ncode with no closing fence", "~~~~\n```\nstill open",           # would swallow the next sections
])
@pytest.mark.parametrize("section", ["Notes", "BrandNew"])
def test_append_that_would_leave_the_section_is_refused(tmp_path, text, section):
    p = _notes(tmp_path)
    before = p.read_bytes()
    with pytest.raises(ValueError, match="heading|fence"):
        tm.update_notes_section(p, section, text, mode="append")
    assert p.read_bytes() == before


@pytest.mark.parametrize("text", [
    "#### Nested\n\ntext", "```\n### in a fence\n```", "    ### indented code", "#hashtag, not a heading",
])
def test_append_keeps_nested_and_fenced_headings(tmp_path, text):
    p = _notes(tmp_path)
    tm.update_notes_section(p, "Notes", text, mode="append")
    body = tm.extract_section_body(p, "Notes")
    assert body.startswith("History:") and body.endswith(text.strip())
    assert tm.extract_section_body(p, "Approach") == "keep"


def test_append_allows_a_subheading_in_a_flat_notes_file(tmp_path):
    p = tmp_path / "notes.md"
    p.write_text("# T\n\n## Notes\n\nold\n\n## Approach\n\nkeep\n")
    tm.update_notes_section(p, "Notes", "### Findings\n\ntext", mode="append")   # below a ## section
    assert tm.extract_section_body(p, "Notes") == "old\n\n### Findings\n\ntext"
    assert tm.extract_section_body(p, "Approach") == "keep"
    with pytest.raises(ValueError, match="heading"):
        tm.update_notes_section(p, "Notes", "## Findings", mode="append")


def test_replace_keeps_its_old_behaviour_with_headings(tmp_path):
    p = _notes(tmp_path, body="small")
    tm.update_notes_section(p, "Notes", "### Findings\n\ntext")          # replace is not this todo's change
    assert "### Findings" in p.read_text()


@pytest.mark.parametrize("later,expected", [(None, "2026-06-01T00:00:00-05:00"), ("real", "real")])
def test_an_override_line_is_not_creation_evidence(tmp_path, later, expected):
    """A legacy todo with no history: the override's line must not become its creation date."""
    p = _notes(tmp_path)
    tm.update_notes_section(p, "Notes", "wipe", override="why")
    if later:
        tm.append_history(tmp_path, "In_Progress")
        expected = tm.read_history(tmp_path)[1]["ts"]                   # as if the section line weren't there
    tm._migrate_backfill_origin(tmp_path, dry_run=False, fallback_ts="2026-06-01T00:00:00-05:00")
    assert str(tm.read_origin(tmp_path)["created_at"]) == expected


def test_append_after_a_fence_already_left_open_is_refused(tmp_path):
    """The damage is already there: every later section is inside the fence, so nothing new is readable."""
    p = _notes(tmp_path, body="```\nnever closed")
    before = p.read_bytes()
    for section in ("Notes", "BrandNew"):
        with pytest.raises(ValueError, match="fence"):
            tm.update_notes_section(p, section, "text", mode="append")
    assert p.read_bytes() == before
    tm.update_notes_section(p, "Notes", "```\nmore", mode="append")       # text that closes it is fine


def test_append_to_a_title_only_todo(tmp_path):
    p = tmp_path / "notes.md"
    p.write_text("# A new todo\n")
    tm.update_notes_section(p, "Notes", "first", mode="append")
    tm.update_notes_section(p, "Notes", "second", mode="append")
    assert tm.extract_section_body(p, "Notes") == "first\n\nsecond"
