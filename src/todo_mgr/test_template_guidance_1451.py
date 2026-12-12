"""todo_1451 option (b): the notes template is create-time GUIDANCE, never copied into a new todo.

Hamilton's ruling (msg_20261211_190930), under PianoMan's Nov 15 "one template" rule. Keystone's
review conditions:
  C1  the CLI's "✓ Created: …" and "✓ Verified: all fields match" lines stay first and unchanged;
      the guidance line comes after them, and in JSON `guidance` is an added key only.
  C2  one source: guidance is read from _todo_item_template/notes.md only, and a new todo's
      notes.md must give 0 removals under the todo_1451 template-strip scrub (scrub.py, plan_text),
      so the scrub and the create path cannot drift apart.
  C3  the todo_1680 lock and todo_1693 id allocation are untouched, and any non-notes files the
      template folder holds are still copied as before.

Fixture trees live under pytest's tmp_path, outside $AI_ROOT/ai_general/work/todos (team Rule 1).
"""
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402

_AI_GENERAL = Path(os.environ.get("AI_ROOT_MAIN") or os.environ.get("AI_ROOT")
                   or Path.home() / "AI" / "ai_root") / "ai_general"
LIVE_TEMPLATE = _AI_GENERAL / "work" / "todos" / "_todo_item_template" / "notes.md"
SCRUB = next(iter(sorted((_AI_GENERAL / "work" / "todos").glob(
    "todo_0587_uai_app/todo_0560_work_mgr/todo_1451_*/data/template_strip_r4/scrub.py"))), None)

SMALL_TEMPLATE = """## Contents

### Summary

<!-- What is this todo, in one or two sentences? -->

### Approach

<!--
multi-line placeholder
-->
"""
SMALL_SECTIONS = [
    {"heading": "Summary", "hint": "What is this todo, in one or two sentences?"},
    {"heading": "Approach", "hint": "multi-line placeholder"},
]
TITLE = "Work Mgr: guidance, not placeholders (todo_1451)"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _template_text(kind):
    if kind == "small":
        return SMALL_TEMPLATE
    if not LIVE_TEMPLATE.is_file():
        pytest.skip("live template not present")
    return LIVE_TEMPLATE.read_text()


@pytest.fixture(params=["small", "live"])
def root(request, tmp_path, monkeypatch):
    r = tmp_path / "todos"
    r.mkdir()
    tpl = r / "_todo_item_template"
    tpl.mkdir()
    (tpl / "notes.md").write_text(_template_text(request.param))
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    return r


@pytest.fixture
def bare_root(tmp_path, monkeypatch):
    r = tmp_path / "todos"
    r.mkdir()
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    return r


def _template_headings(root):
    text = (root / "_todo_item_template" / "notes.md").read_text()
    return re.findall(r"^#{2,3} (.+)$", text, flags=re.M)


def _scrub():
    if SCRUB is None or not SCRUB.is_file():
        pytest.skip("todo_1451 scrub.py not present")
    spec = importlib.util.spec_from_file_location("scrub_1451", SCRUB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- the new notes.md

def test_new_todo_copies_no_template_sections_or_hints(root):
    path = tm.create_todo_from_template(TITLE, root)
    notes = (path / "notes.md").read_text()
    assert notes == f"# {TITLE}\n"
    for h in _template_headings(root):
        assert h not in notes
    assert "<!--" not in notes


def test_no_template_fallback_is_the_same_minimal_file(bare_root):
    path = tm.create_todo_from_template(TITLE, bare_root)
    assert (path / "notes.md").read_text() == f"# {TITLE}\n"


def test_description_still_lands_under_contents(root):
    res = tm.ops_create(name=TITLE, description="Why this todo exists.")
    assert res["success"], res
    path = next(root.glob("todo_0001_*"))
    text = (path / "notes.md").read_text()
    assert text.splitlines()[0] == f"# {TITLE}"
    assert "\n## Contents\n" in text
    assert text.index("## Contents") < text.index("### Description")
    assert "Why this todo exists." in text
    assert "### Summary" not in text


def test_first_section_on_a_title_only_file_adds_contents(root):
    path = tm.create_todo_from_template(TITLE, root)
    tm.update_notes_section(path / "notes.md", "Summary", "Real text.")
    text = (path / "notes.md").read_text()
    assert "## Contents" in text and "### Summary" in text
    assert text.index("## Contents") < text.index("### Summary")


def test_legacy_flat_file_still_gets_a_flat_section(tmp_path):
    notes = tmp_path / "notes.md"
    notes.write_text("# T\n\n## Overview\n\nold text\n")
    tm.update_notes_section(notes, "Status Notes", "x")
    text = notes.read_text()
    assert "## Status Notes" in text and "## Contents" not in text


# ---------------------------------------------------------------- C3: same structure, same copy

def test_non_notes_template_files_are_still_copied(root):
    (root / "_todo_item_template" / "extra.txt").write_text("kept")
    path = tm.create_todo_from_template(TITLE, root)
    assert (path / "extra.txt").read_text() == "kept"
    assert (path / "data").is_dir()
    assert (path / "Triaging.status").exists()


# ---------------------------------------------------------------- guidance: one source

def test_guidance_reads_the_template_file(root, monkeypatch):
    g = tm.template_guidance()
    assert g["template"] == str(root / "_todo_item_template" / "notes.md")
    assert [s["heading"] for s in g["sections"]] == [
        h for h in _template_headings(root) if h != "Contents"]
    if (root / "_todo_item_template" / "notes.md").read_text() == SMALL_TEMPLATE:
        assert g["sections"] == SMALL_SECTIONS


def test_no_template_means_no_guidance(bare_root):
    assert tm.template_guidance() is None
    res = tm.ops_create(name=TITLE)
    assert res["success"], res
    assert "guidance" not in res


def test_ops_create_adds_guidance_key_only(root):
    res = tm.ops_create(name=TITLE)
    assert res["success"], res
    assert {"success", "todo", "message", "verification"} <= set(res)
    assert res["guidance"] == tm.template_guidance()


def test_cli_lines_keep_their_order(root):
    out = ANSI.sub("", tm.cmd_create([TITLE], {}, {}, interactive=False)).splitlines()
    assert out[0].startswith("✓ Created: todo_0001_")
    assert out[1] == "  ✓ Verified: all fields match"
    heads = [s["heading"] for s in tm.template_guidance()["sections"]]
    assert out[2] == ("  Suggested sections (from %s): %s"
                      % (root / "_todo_item_template" / "notes.md", ", ".join(heads)))


def test_template_command_json(root, capsys):
    try:
        tm.run_json_command(["template"])
    except SystemExit as e:
        assert not e.code
    assert json.loads(capsys.readouterr().out) == tm.template_guidance()


# ---------------------------------------------------------------- C2: the scrub finds nothing

@pytest.mark.parametrize("desc", ["", "Why this todo exists."])
def test_scrub_dry_run_removes_nothing_from_a_new_todo(root, desc):
    scrub = _scrub()
    res = tm.ops_create(name=TITLE, description=desc)
    assert res["success"], res
    path = next(root.glob("todo_0001_*"))
    text = (path / "notes.md").read_text()
    tmpl = (root / "_todo_item_template" / "notes.md").read_text().splitlines(keepends=True)
    new_text, removed, _kept = scrub.plan_text(text, scrub.template_comments(tmpl))
    assert removed == [] and new_text == text


# ---------------------------------------------------------------- Git Guardian r2 hold (both cases)

def test_unreadable_template_does_not_fail_a_completed_create(root):
    # Guidance is optional. A broken template must not turn a create that already happened into
    # success:false, or a retry makes a duplicate todo.
    (root / "_todo_item_template" / "notes.md").write_bytes(b"## Contents\n\n### Summary\n\xff\xfe bad\n")
    res = tm.ops_create(name=TITLE)
    assert res["success"] is True, res
    assert "guidance" not in res
    assert res.get("guidance_warning")
    assert len(list(root.glob("todo_0001_*"))) == 1


def test_guidance_reads_only_the_canonical_template(bare_root):
    # A legacy template folder may still be copied by create, but it is never the guidance source.
    legacy = bare_root / "template_todo_item"
    legacy.mkdir()
    (legacy / "notes.md").write_text("## Contents\n\n### Old Placeholder\n\n<!-- legacy -->\n")
    assert tm.template_guidance() is None
    res = tm.ops_create(name=TITLE)
    assert res["success"], res
    assert "guidance" not in res


def test_json_template_reports_an_unreadable_template(root, capsys):
    (root / "_todo_item_template" / "notes.md").write_bytes(b"\xff\xfe\n")
    try:
        tm.run_json_command(["template"])
    except SystemExit:
        pass
    assert "notes template unreadable" in json.loads(capsys.readouterr().out)["error"]


# ---------------------------------------------------------------- Git Guardian r4 hold: template notes.md as a symlink

@pytest.mark.parametrize("existing", [False, True])
def test_a_symlinked_template_notes_is_never_followed(bare_root, tmp_path, existing):
    tpl = bare_root / "_todo_item_template"
    tpl.mkdir()
    (tpl / "extra.txt").write_text("kept")
    outside = tmp_path / "outside.md"
    if existing:
        outside.write_text("untouched\n")
    (tpl / "notes.md").symlink_to(outside)
    path = tm.create_todo_from_template(TITLE, bare_root)
    notes = path / "notes.md"
    assert not notes.is_symlink()
    assert notes.read_text() == f"# {TITLE}\n"
    assert (path / "extra.txt").read_text() == "kept"          # other template files still copied
    if existing:
        assert outside.read_text() == "untouched\n"
    else:
        assert not outside.exists()
