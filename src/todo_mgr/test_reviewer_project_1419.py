"""todo_1419 — a project may be a todo's reviewer; teams are projects.

Design (todo_1419, "Addresses"): todo_mgr accepts uai://project/<id> as a reviewer alongside uai://session/
and uai://team/, and uai://team/<id> and uai://project/<id> name the same entity, so the separation-of-duties
rule treats them as one. Every test runs against a temporary TODO_ROOT.
"""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import todo_mgr as tm  # noqa: E402
from test_reviewer_field_1421 import tree, _dir  # noqa: E402,F401  (fixture + helper)

PROJ = "uai://project/scaffolding"
TEAM = "uai://team/scaffolding"


def test_a_project_may_be_the_reviewer(tree):
    out = tm.ops_reviewer_add("0001", PROJ)
    assert out["success"], out
    assert tm.ops_reviewer_show("0001")["reviewer"] == [PROJ]


@pytest.mark.parametrize(("assigned", "reviewer"), [(TEAM, PROJ), (PROJ, TEAM), (PROJ, PROJ)])
def test_either_form_of_an_assigned_entity_may_not_review_it(tree, assigned, reviewer):
    tm.ops_assign("0001", assigned)
    out = tm.ops_reviewer_add("0001", reviewer)
    assert not out["success"] and out["refused"] == "separation_of_duties"
    assert not (_dir(tree) / "reviewer.yml").exists()


def test_a_different_project_is_not_a_conflict(tree):
    tm.ops_assign("0001", TEAM)
    assert tm.ops_reviewer_add("0001", "uai://project/uai_app")["success"]
