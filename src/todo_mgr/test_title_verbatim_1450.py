"""todo_1450 — a new todo keeps its title verbatim; only the directory slug is sanitised.

The title lives only in notes.md's first `# ` heading (extract_notes_metadata). create used to
write no heading (the template has none), so the title fell back to the directory name: every
character outside [a-z0-9_] lost, and all case. A title edit on a heading-less todo was a no-op.

Fixture trees live under pytest's tmp_path, outside $AI_ROOT/ai_general/work/todos (team Rule 1).
"""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402

# PianoMan's punctuation-and-case example, plus a backslash (regex-replacement hazard).
TITLE = "Work Mgr: it's a \"Test\" (a/b), x-y! #1 & done? 50% ok. C:\\1 snake_case"
TEMPLATE = """## Contents

### Summary

<!-- What is this todo, in one or two sentences? -->

### Approach

<!--
multi-line placeholder
-->
"""


@pytest.fixture(params=["template", "no_template"])
def root(request, tmp_path, monkeypatch):
    r = tmp_path / "todos"
    r.mkdir()
    if request.param == "template":
        (r / "_todo_item_template").mkdir()
        (r / "_todo_item_template" / "notes.md").write_text(TEMPLATE)
    monkeypatch.setattr(tm, "CURRENT_ROOT", r)
    return r


def _load(path: Path):
    return tm.load_todos()[path]


def test_create_keeps_title_verbatim(root):
    path = tm.create_todo_from_template(TITLE, root)
    assert path.name.startswith("todo_0001_work_mgr_it_s_a_test_a_b")   # slug still sanitised
    assert _load(path).title == TITLE
    assert (path / "notes.md").read_text().splitlines()[0] == f"# {TITLE}"


def test_create_via_ops_round_trips(root):
    result = tm.ops_create(name=TITLE)
    assert result["success"], result
    todos = tm.load_todos()
    (todo,) = [t for t in todos.values() if t.path.name.startswith("todo_0001_")]
    assert todo.title == TITLE


def test_title_edit_on_heading_less_todo_takes_effect(root):
    path = root / "todo_0001_old"
    path.mkdir()
    (path / "notes.md").write_text("## Contents\n\n### Summary\n")
    (path / "Ready.status").write_text("")
    tm.update_notes_field(path / "notes.md", "title", TITLE)
    assert _load(path).title == TITLE


def test_title_edit_replaces_existing_heading_only(root):
    path = tm.create_todo_from_template("first: one", root)
    tm.update_notes_field(path / "notes.md", "title", TITLE)
    text = (path / "notes.md").read_text()
    assert text.count("\n# ") + text.startswith("# ") == 1
    assert _load(path).title == TITLE


def test_lightweight_create_keeps_underscores(root):
    path = tm.create_lightweight_todo("Fix: snake_case name", root, "")
    assert (path / "summary").read_text().splitlines()[0] == "Fix: snake_case name"
