#!/usr/bin/env python3
"""
todo_mgr - Interactive and CLI todo management.

Provides both an interactive REPL and one-shot CLI commands for
managing the filesystem-based todo system.

Usage:
    todo_mgr                      # Interactive REPL
    todo_mgr <command> [args...]  # One-shot CLI mode
    todo_mgr --help               # Show help

Examples:
    todo_mgr kanban
    todo_mgr list ready
    todo_mgr view IP2
    todo_mgr status IP2 reviewing
    todo_mgr priority High IP2
"""

from __future__ import annotations

import atexit
import contextlib
import fcntl
import fnmatch
import hashlib
import io
import json
import os
import re
import readline
import shlex
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from textwrap import indent, dedent
from typing import Callable, Optional

from common_utils.lib_outputColors import Colors

# === Configuration ===

SCRIPT_PATH = Path(__file__).resolve()
SCRIPTS_DIR = SCRIPT_PATH.parent
APPLE_SCRIPT_DIR = SCRIPTS_DIR / "applescripts"
DEFAULT_APPLESCRIPT = APPLE_SCRIPT_DIR / "todo_mgr_demo.applescript"
# Derive the todos root from the single canonical AI_ROOT (default ~/AI/ai_root),
# NOT a hardcoded path. TODO_ROOT stays an optional override for non-standard
# layouts; when it's unset (e.g. MCP servers don't inherit it) we fall back to
# the AI_ROOT-derived location.
_AI_ROOT = Path(os.environ.get("AI_ROOT") or (Path.home() / "AI" / "ai_root"))
def _canonical_todo_root(ai_root: "Path | None" = None) -> "Path":
    """The canonical todo store for an AI_ROOT.

    ONE definition, called both at import (below) and at notification time
    (_notify_root_ok), so a caller that patches _AI_ROOT moves the boundary with
    it instead of leaving the guard comparing against a stale import-time value.
    """
    return (ai_root or _AI_ROOT) / "ai_general" / "work" / "todos"


_FALLBACK_ROOT = _canonical_todo_root()
DEFAULT_ROOT = Path(os.environ.get("TODO_ROOT") or _FALLBACK_ROOT).resolve()
CURRENT_ROOT = DEFAULT_ROOT

VERSION = "2.5.0"
HISTORY_FILE = Path.home() / ".todo_mgr_history"

# Ref cache: keeps refs stable between display commands in REPL mode.
# Mutation commands use cached refs for resolution but ops layer loads fresh state.
_ref_cache: dict = {"todos": None, "refs": None}

def get_template_dirs() -> list[Path]:
    """Return list of possible template directories in priority order."""
    return [
        CURRENT_ROOT / "_todo_item_template",
        CURRENT_ROOT / "todo_item",  # legacy
        # todo_0187: an older template (placeholder notes.md, no status). Registered so discovery and
        # validate skip it; whether to keep or delete it is todo_1092's question.
        CURRENT_ROOT / "template_todo_item",
    ]


def template_guidance() -> dict | None:
    """The notes template as create-time guidance (todo_1451, Hamilton's option b).

    The one template (_todo_item_template/notes.md) is the single source: its section headings and
    their one-line hints are returned to whoever creates a todo, and are never copied into the new
    notes.md. Returns None when that file is absent; legacy template folders are never a source
    (create may still copy their non-notes files). A read error (unreadable, not UTF-8) raises, and
    callers that only want optional guidance treat it as a warning.
    """
    notes = CURRENT_ROOT / "_todo_item_template" / "notes.md"
    if not notes.is_file():
        return None
    sections = []
    for m in re.finditer(r"^(#{2,3}) (.+?)[ \t]*$((?:\n(?!#{1,3} ).*)*)", notes.read_text(), flags=re.M):
        heading = m.group(2)
        if m.group(1) == "##" and heading.lower() == "contents":
            continue
        hint = re.search(r"<!--(.*?)-->", m.group(3), flags=re.S)
        sections.append({"heading": heading, "hint": " ".join(hint.group(1).split()) if hint else ""})
    return {"template": str(notes), "sections": sections}

STATUS_ORDER = [
    ("Triaging", "TR"),
    ("Needs_Research", "NR"),
    ("Needs_Derivation", "ND"),
    ("Ready", "RD"),
    ("In_Progress", "IP"),
    ("Reviewing", "RV"),
    ("Testing", "TS"),
    ("Accepting", "AC"),
    ("Blocked", "BL"),
    ("Done", "DN"),
    ("Cancelled", "CN"),
]
STATUS_CODES = {code: status for status, code in STATUS_ORDER}
STATUS_TO_CODE = {status: code for status, code in STATUS_ORDER}
ACTIVE_STATUSES = {"Triaging", "Needs_Research", "Needs_Derivation", "Ready",
                   "In_Progress", "Reviewing", "Testing", "Accepting", "Blocked"}


def resolve_status(status_input: str) -> str:
    """Resolve status code, name, or abbreviation to canonical name.

    Accepts: 'RD', 'rd', 'Ready', 'ready', 'READY', etc.
    Returns: 'Ready' (canonical capitalized form)
    Raises: ValueError if unrecognized.
    """
    s = status_input.strip()

    # Check 2-letter codes (case-insensitive)
    if s.upper() in STATUS_CODES:
        return STATUS_CODES[s.upper()]

    # Check full status names (case-insensitive)
    for status_name, _ in STATUS_ORDER:
        if status_name.lower() == s.lower():
            return status_name

    raise ValueError(
        f"Invalid status: '{status_input}'. "
        f"Valid: {', '.join(f'{s} ({c})' for s, c in STATUS_ORDER)}"
    )


# === todo_0718 transition policy (Hamilton design table, notes.md §"The states" / §Enforcement) ===
# Allowed OUT-moves per state. to-Blocked / to-Cancelled are ALWAYS allowed (handled in
# check_transition) and so are not listed here; Blocked's only non-global target is its prior state
# (restore). Done/Cancelled are terminal. Any BACKWARD move (earlier on the ladder) additionally needs
# a non-empty note. `--override "<reason>"` bypasses all of this (the callers log it loudly to history).
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "Triaging":         {"Ready", "Needs_Research", "Needs_Derivation"},
    "Needs_Research":   {"Ready"},
    "Needs_Derivation": {"Ready"},
    "Ready":            {"In_Progress"},
    "In_Progress":      {"Reviewing"},
    "Reviewing":        {"Testing", "In_Progress", "Accepting"},  # Testing=pass, In_Progress=findings, Accepting=small-work skip
    "Testing":          {"Accepting", "In_Progress"},             # Accepting=pass, In_Progress=fail
    "Accepting":        {"Done", "In_Progress"},                  # Done=accepted, In_Progress=sent back with a reason
    "Blocked":          set(),   # leaving Blocked = restore to prior_status (special-cased below)
    "Done":             set(),   # terminal
    "Cancelled":        set(),   # terminal
}
_ALWAYS_ALLOWED_TO = {"Blocked", "Cancelled"}
# Terminal states (Hamilton 2026-10-30): the table WINS over the global ->Blocked/Cancelled allow — a
# Done/Cancelled todo has NO out-moves; reopening (even to Blocked/Cancelled) needs --override.
_TERMINAL = {"Done", "Cancelled"}
# Forward vs backward is judged on this linear ladder; the off-ladder specials
# (Blocked / to-Blocked / to-Cancelled) are decided before _is_backward is consulted.
_LADDER = ["Triaging", "Needs_Research", "Needs_Derivation", "Ready", "In_Progress",
           "Reviewing", "Testing", "Accepting", "Done"]
_LADDER_INDEX = {name: i for i, name in enumerate(_LADDER)}


def _is_backward(from_status: str, to_status: str) -> bool:
    """True if to_status is earlier on the ladder than from_status (a demotion / reopen)."""
    if from_status in _LADDER_INDEX and to_status in _LADDER_INDEX:
        return _LADDER_INDEX[to_status] < _LADDER_INDEX[from_status]
    return False


def check_transition(from_status, to_status, *, note: str = "",
                     override: bool = False, prior_status=None) -> tuple[bool, str]:
    """Pure todo_0718 transition policy. Returns (ok, reason). No I/O.

    from_status: current canonical status, or None/unknown (legacy or uninitialized → NOT enforced:
        an origin that isn't on the ladder can't be judged).
    to_status:   resolved canonical target status.
    note:        --note text; a backward move needs a non-empty one.
    override:    --override given → bypass every rule (callers record it loudly).
    prior_status: for from_status == "Blocked", the state to restore to (callers read it from history).
    """
    if override:
        return True, ""
    if from_status is None or from_status not in ALLOWED_TRANSITIONS:
        return True, ""                                  # unplaceable origin — not enforced
    if to_status == from_status:
        return True, ""                                  # no-op
    # Terminal origin wins over the global allow (Hamilton): reopening Done/Cancelled needs --override.
    if from_status in _TERMINAL:
        return False, (f"{from_status} is terminal; reopening to {to_status} needs "
                       f"--override \"<reason>\"")
    if to_status in _ALWAYS_ALLOWED_TO:
        return True, ""                                  # ->Blocked / ->Cancelled from a non-terminal state
    if from_status == "Blocked":
        if prior_status is not None and to_status == prior_status:
            return True, ""                              # restore to prior
        hint = f" ({prior_status})" if prior_status else ""
        return False, (f"Blocked can only return to its prior state{hint}; "
                       f"use --override \"<reason>\" to force")
    allowed = ALLOWED_TRANSITIONS.get(from_status, set())
    if to_status not in allowed:
        pretty = ", ".join(sorted(allowed)) if allowed else "none (terminal)"
        return False, (f"{from_status} → {to_status} is not an allowed transition "
                       f"(allowed: {pretty}; or Blocked/Cancelled); use --override \"<reason>\" to force")
    # Small-work skip Reviewing->Accepting (skips the Testing/verify gate) needs an explicit testing
    # waiver note (Hamilton 2026-10-30 spec answer 2). Checked here so both set-paths get it.
    if from_status == "Reviewing" and to_status == "Accepting" and not (note and note.strip()):
        return False, ('Reviewing → Accepting skips Testing and needs '
                       '--note "testing: n/a — <why>" (or go Reviewing → Testing → Accepting)')
    if _is_backward(from_status, to_status) and not (note and note.strip()):
        return False, (f"{from_status} → {to_status} is a backward move and needs "
                       f"--note \"<why>\" (or --override)")
    return True, ""


# === Colors (imported from common_utils) ===


def c(text: str, *codes: str) -> str:
    """Apply color codes to text if colors enabled."""
    if not Colors.enabled():
        return text
    code_str = "".join(codes)
    return f"{code_str}{text}{Colors.RESET}"


# ── Failure signalling (todo_0740) ────────────────────────────────────────────
# Every command used to return its error as a red string and main() exited 0
# regardless, so a failure read as SUCCESS to every caller — the exact shape
# scripts/DESIGN.md calls out ("a script that logs an error but exits 0"). We
# cannot infer failure from the text (the shapes vary: "Error:", "Usage:",
# "Todo not found:", ...) nor from the color (RED is also a Blocked status and
# the 🔥/🚫 flag icons), so commands RECORD failure here as they return it.
#
# Exit codes:
#   0  success — including a filtered listing that legitimately matches nothing
#   1  the operation failed, or a target named explicitly does not exist
#   2  usage error — missing or malformed arguments
#   3  set-notes --expect-sha256 refused: notes.md changed on disk or is gone, and
#      nothing was written (todo_1777), so a caller can keep its draft without
#      parsing stderr. An unreadable notes.md is 1, not 3. See README.md.
_EXIT_CODE = 0


def ops_failed(result: dict) -> str:
    """Turn a failed ops_* result into the right failure, preserving its class.

    The ops layer decides whether something was a bad ARGUMENT or a failed
    OPERATION; every cmd_* used to flatten that back to fail() (exit 1), so JSON
    mode honoured the classification and text mode silently discarded it. Routing
    every ops result through one helper means a call site cannot forget.
    (todo_0740 review 5)
    """
    text = f"Error: {result['error']}"
    return bad_args(text) if result.get("argument_error") else fail(text)


def mark_failed(code: int = 1) -> None:
    """Record that the current command failed, without formatting anything."""
    global _EXIT_CODE
    _EXIT_CODE = code


def fail(text: str, code: int = 1) -> str:
    """Return a red error message AND record that this command FAILED (exit 1).

    Use `bad_args()` instead when the caller's ARGUMENTS were wrong (exit 2).
    """
    mark_failed(code)
    return c(text, Colors.RED)


def bad_args(text: str) -> str:
    """The caller's arguments were wrong — missing, malformed, or unrecognised.

    Split from fail() because the classification must be a DECISION at each call
    site, not a guess from the message text. Deriving it from a "Usage:" prefix
    silently misfiled every argument error phrased differently — 'create --title'
    says "Error: the first argument must be…", so the policy said 2 and the code
    returned 1. (todo_0740 review)
    """
    return fail(text, 2)


def reset_exit_code() -> None:
    """Clear the failure flag before running a command (REPL runs many)."""
    global _EXIT_CODE
    _EXIT_CODE = 0


def current_exit_code() -> int:
    return _EXIT_CODE


# Status colors
STATUS_COLORS = {
    "Triaging": Colors.BRIGHT_BLACK,
    "Needs_Research": Colors.YELLOW,
    "Needs_Derivation": Colors.YELLOW,
    "Ready": Colors.GREEN,
    "In_Progress": Colors.CYAN,
    "Reviewing": Colors.MAGENTA,
    "Testing": Colors.BLUE,
    "Accepting": Colors.MAGENTA,
    "Blocked": Colors.RED,
    "Done": Colors.BRIGHT_BLACK,
    "Cancelled": Colors.BRIGHT_BLACK,
}


def colored_status(status: str) -> str:
    """Return status with appropriate color."""
    color = STATUS_COLORS.get(status, "")
    return c(status, color)


def colored_ref(ref: str) -> str:
    """Return reference code with color based on status prefix."""
    if len(ref) >= 2:
        code = ref[:2]
        if code in STATUS_CODES:
            status = STATUS_CODES[code]
            color = STATUS_COLORS.get(status, "")
            return c(ref, Colors.BOLD, color)
    return c(ref, Colors.BOLD)


# === Data Structures ===

def get_groups_dir() -> Path:
    path = CURRENT_ROOT / "groups"
    path.mkdir(exist_ok=True)
    return path


def set_current_root(path: Path) -> None:
    global CURRENT_ROOT
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"TODO root not found: {resolved}")
    CURRENT_ROOT = resolved


@dataclass
class Todo:
    path: Path
    status: str
    flags: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    assigned: list[str] = field(default_factory=list)
    reviewer: list[str] = field(default_factory=list)     # todo_1421: reviewer.yml, distinct from assigned
    parent: Path | None = None
    children: list[Path] = field(default_factory=list)
    summary: str = ""
    title: str = ""
    created: str = ""
    updated: str = ""
    priority: str = "Normal"  # High | Normal | Low (todo_0652). Normal = no marker file.
    origin: dict = field(default_factory=dict)  # full origin.yml contents (provenance)
    load_errors: list[dict] = field(default_factory=list)  # todo_1677: this todo's files that couldn't be read

    @property
    def load_error(self) -> str:
        """todo_1677: "<file>: <error>" for each of this todo's unreadable files, or ""."""
        return "; ".join(f"{e['file']}: {e['error']}" for e in self.load_errors)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def rel_path(self) -> Path:
        return self.path.relative_to(CURRENT_ROOT)
    
    @property
    def depth(self) -> int:
        """Return nesting depth (0 = root level)."""
        return len(self.rel_path.parts) - 1


def canonical_id(dir_name: str) -> str:
    """The canonical todo id is the bare number handle: todo_NNNN / task_NNNN.

    The directory name carries a human-readable slug (todo_0333_short_title), but
    that slug is a LABEL, not identity — editing a title or renaming a directory
    must never change a todo's id. So the id is just the numbered prefix. Falls
    back to the full name if the prefix isn't found (shouldn't happen).
    """
    m = re.match(r"((?:todo|task)_\d{4})", dir_name)
    return m.group(1) if m else dir_name


# A project is just another assignee: a todo is "in" a project when it carries a
# ``uai://project/<id>`` URI in assigned.yml — exactly like a session
# (``uai://session/…``) or team (``uai://team/…``) assignee. It is assigned via
# the generic ``assign`` verb; there is no separate project field or verb.


def todo_to_dict(todo: Todo, ref: str = "") -> dict:
    """Convert Todo dataclass to dict for JSON serialization."""
    return {
        "id": canonical_id(todo.name),
        "ref": ref,
        "path": str(todo.path),
        "rel_path": str(todo.rel_path),
        "status": todo.status,
        "priority": todo.priority,
        "flags": todo.flags,
        "tags": todo.tags,
        "assigned": todo.assigned,
        "reviewer": todo.reviewer,
        "title": todo.title,
        "summary": todo.summary,
        "created": todo.created,
        "updated": todo.updated,
        # `parent` is DERIVED from physical directory nesting (the single source
        # of truth for parent/child grouping) — never an editable origin.yml field.
        "parent": str(todo.parent.relative_to(CURRENT_ROOT)) if todo.parent else None,
        "children": [str(c.relative_to(CURRENT_ROOT)) for c in todo.children],
        "created_by": todo.origin.get("created_by"),
        "source": todo.origin.get("source"),
        "origin": todo.origin or None,
        # todo_1677: only on a damaged todo, so a healthy one's record is unchanged.
        **({"load_error": todo.load_error} if todo.load_errors else {}),
    }


# todo_1447: top-level directories that hold todos without being todos themselves.
_TODO_CONTAINERS = ("completed", "trash")


def _is_todo_dir(path: Path) -> bool:
    """A todo directory meets the Unified Work Tracking floor: notes.md OR a one-line summary."""
    return (path / "notes.md").exists() or (path / "summary").exists()


def _in_todo_hierarchy(path: Path, root: Optional[Path] = None) -> bool:
    """todo_1447: True when `path` sits directly under the todos root, a container, or a todo directory.

    Every ancestor between `path` and the root (default CURRENT_ROOT) must itself be a todo directory,
    except a container (completed/, trash/) directly under the root. Any other directory (data/, review_*/,
    testDir/, a pytest temp tree) is a boundary, and nothing beneath it is a todo. Only ancestors are checked
    here; callers apply their own test to `path` itself. See todo_mgr_spec.md, "What counts as a todo
    (todo_1447)". The number scan passes its own root (todo_1921).
    """
    base = CURRENT_ROOT if root is None else Path(root)
    try:
        ancestors = path.relative_to(base).parts[:-1]
    except ValueError:
        return False
    cur = base
    for depth, part in enumerate(ancestors):
        cur = cur / part
        if depth == 0 and part in _TODO_CONTAINERS:
            continue
        if not _is_todo_dir(cur):
            return False
    return True


MISSING_STATUS_DEFAULT = "Triaging"
MISSING_STATUS_FLAG = "missing_status"
# Status-less todos found by the last load_todos() call. Only the list/kanban views print the notice:
# other commands' first stderr line is a contract (e.g. set-notes' "conflict: ..." read by UAI todo_1707).
_LAST_MISSING_STATUS: list[str] = []


def _warn_missing_status() -> None:
    """todo_0187: name status-less todos on stderr, for the list and kanban views only."""
    if _LAST_MISSING_STATUS:
        print(f"todo_mgr: {len(_LAST_MISSING_STATUS)} todo(s) have no status file; shown as "
              f"{MISSING_STATUS_DEFAULT} with flag {MISSING_STATUS_FLAG} (todo_0187): "
              f"{', '.join(_LAST_MISSING_STATUS)}", file=sys.stderr)


def _dirs_without_status() -> list[Path]:
    """todo_0187: directories that meet the todo floor (notes.md or summary) but hold no `*.status` file.

    Membership (templates, excluded dirs, hierarchy) is left to load_todos' own filters. One os.walk
    keeps this cheaper than a second rglob.
    """
    found: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(CURRENT_ROOT):
        if ("notes.md" in filenames or "summary" in filenames) and not any(
                f.endswith(".status") for f in filenames):
            found.append(Path(dirpath))
    return sorted(found)


# === Damaged todo files (todo_1677) ===
#
# One file that can't be read must not break every command. The todo still loads, under its folder name with that
# file's fields empty; every command names the damage (stderr, and `load_errors` in --json); and a command that would
# write the damaged file, or whose check reads it, refuses. Nothing here repairs a file: a person does that.
#
# history.log is the exception for STATUS CHANGES only: it never blocks one (Hamilton 2026-10-30, todo_0718). The
# result says that the separation-of-duties check was skipped or incomplete (_skipped_check_note).

#: What a person sees instead of the damaged file's content.
_DAMAGE_EFFECT = {
    "notes.md": "shown by folder name",
    "summary": "summary left out",
    "assigned.yml": "owners unreadable",
    "reviewer.yml": "reviewers unreadable",
    "origin.yml": "creator and date unreadable",
    "history.log": "history may be incomplete",
}

# The unreadable files found by the last load_todos() call: [{todo, path, file, error, offset, effect}].
_LAST_LOAD_ERRORS: list[dict] = []


class TodoFileDamagedError(ValueError):
    """A command was refused because it writes, or its check reads, a file that can't be read (todo_1677)."""


def _describe_read_error(e: Exception) -> tuple[str, "int | None"]:
    """(one-line reason, byte offset or None) for a failed read."""
    if isinstance(e, UnicodeDecodeError):
        return f"invalid UTF-8 at byte {e.start}", e.start
    mark = getattr(e, "problem_mark", None)
    if mark is not None:
        return f"invalid YAML at line {mark.line + 1}", None
    if isinstance(e, OSError):
        return e.strerror or type(e).__name__, None
    if isinstance(e, RecursionError):
        return "invalid YAML: nested too deeply", None
    return " ".join(str(e).split())[:200] or type(e).__name__, None


def _load_origin(todo_dir: Path) -> dict:
    """origin.yml's contents; {} when absent or empty. Raises when it can't be read (read_origin doesn't)."""
    origin_file = Path(todo_dir) / "origin.yml"
    if not origin_file.exists():
        return {}
    import yaml
    origin = yaml.safe_load(origin_file.read_text()) or {}
    if not isinstance(origin, dict):
        raise ValueError(f"expected named fields, found a {type(origin).__name__}")
    return origin


def _check_history(todo_dir: Path) -> None:
    """Raise when history.log can't be read whole. Readers of its content use read_history, which never raises."""
    hist = Path(todo_dir) / "history.log"
    if hist.exists():
        hist.read_text()


def _file_error(todo_dir: Path, name: str) -> "dict | None":
    """The load error for one of a todo's files, read now; None when the file is fine or absent."""
    import yaml
    path = Path(todo_dir) / name
    try:
        if name in ("assigned.yml", REVIEWER_FILE):
            _read_uri_list(path)
        elif name == "origin.yml":
            _load_origin(todo_dir)
        elif path.exists():
            path.read_text()
    except FileNotFoundError:                                 # moved away between the two steps: absent, not damaged
        return None
    except (yaml.YAMLError, OSError, ValueError, RecursionError) as e:        # UnicodeDecodeError is a ValueError
        return _load_error(todo_dir, name, e)
    return None


def _load_error(todo_dir: Path, name: str, e: Exception) -> dict:
    reason, offset = _describe_read_error(e)
    try:
        rel = str(Path(todo_dir).relative_to(CURRENT_ROOT))
    except ValueError:
        rel = str(todo_dir)
    return {"todo": Path(todo_dir).name, "path": rel, "file": name, "error": reason, "offset": offset,
            "effect": _DAMAGE_EFFECT[name]}


def _damage_refusal(todo_dir: Path, *names: str) -> str:
    """Why a command that needs these files must not run, or "" when all of them can be read."""
    bad = [e for n in names if (e := _file_error(todo_dir, n))]
    if not bad:
        return ""
    what = " and ".join(f"{e['file']} ({e['error']})" for e in bad)
    return (f"{Path(todo_dir).name}: {what} can't be read, so nothing was changed. "
            f"Fix the file by hand, then try again")


def _require_readable(todo_dir: Path, *names: str) -> None:
    """Raise TodoFileDamagedError if any of these files can't be read. Reads them now, not from the last load."""
    problem = _damage_refusal(todo_dir, *names)
    if problem:
        raise TodoFileDamagedError(problem)


def _skipped_check_note(todo_dir: Path, from_status: "str | None", to_status: str, override: str = "") -> str:
    """What to say when a damaged history.log let a move past the separation-of-duties check, or "".

    Only for a move that check covers: out of Reviewing or Testing, without --override, not to Blocked/Cancelled.
    """
    if (from_status not in ("Reviewing", "Testing") or to_status == from_status
            or to_status in _ALWAYS_ALLOWED_TO or (override and str(override).strip())):
        return ""
    bad = _file_error(todo_dir, "history.log")
    if not bad:
        return ""
    how = "only covered the readable part" if bad["offset"] is not None else "was skipped"
    return f"history.log is damaged ({bad['error']}), so the check that you aren't approving your own work {how}"


def _warn_load_errors() -> None:
    """One stderr line per unreadable file. Called AFTER a command's own output: the first stderr line of a failed
    command is a contract (set-notes' "conflict: ..." read by UAI todo_1707)."""
    for e in _LAST_LOAD_ERRORS:
        print(f"todo_mgr: {e['todo']} {e['file']} unreadable: {e['error']}; {e['effect']}", file=sys.stderr)


def load_todos(include_completed: bool = False, include_trash: bool = False) -> dict[Path, Todo]:
    """Load all todos from filesystem.

    Args:
        include_completed: If True, also load todos from completed/ directory.
        include_trash: If True, also load todos from trash/ directory.
    """
    todos: dict[Path, Todo] = {}
    template_names = {tpl.name for tpl in get_template_dirs() if tpl.exists()}
    excluded_dirs = {"incoming", "groups", "__pycache__"}
    if not include_completed:
        excluded_dirs.add("completed")
    if not include_trash:
        excluded_dirs.add("trash")

    # todo_0187: a todo with no status file used to be skipped here, so it vanished from every view.
    # It is now loaded as Triaging, carries the MISSING_STATUS_FLAG flag, and is named on stderr.
    # Nothing is written: `status` creates the file, and `validate` still reports it as missing_status.
    discovered = [(p.parent, p.stem) for p in CURRENT_ROOT.rglob("*.status")]
    discovered += [(d, MISSING_STATUS_DEFAULT) for d in _dirs_without_status()]
    missing_status: list[Path] = []
    load_errors: list[dict] = []
    import yaml

    for todo_dir, status in discovered:
        # Skip if in template directory
        if todo_dir.name in template_names:
            continue
        
        # Skip if any parent directory is excluded (handles nested paths)
        rel_parts = todo_dir.relative_to(CURRENT_ROOT).parts
        if any(part in excluded_dirs for part in rel_parts):
            continue
        
        # Lightweight floor (Unified Work Tracking): a todo is valid if it has
        # EITHER a rich notes.md OR a one-line `summary` file. This keeps the
        # ~300 existing rich todos parsing exactly as before while allowing the
        # new minimal form (summary + <Status>.status + origin.yml).
        has_notes = (todo_dir / "notes.md").exists()
        has_summary = (todo_dir / "summary").exists()
        if not has_notes and not has_summary:
            continue
        # todo_1447: a todo must sit directly under the root, a container, or another todo.
        if not _in_todo_hierarchy(todo_dir):
            continue

        flags = sorted(f.stem for f in todo_dir.glob("*.flag"))
        if not any(todo_dir.glob("*.status")):
            flags = sorted({*flags, MISSING_STATUS_FLAG})
            missing_status.append(todo_dir)
        tags = sorted(t.stem for t in todo_dir.glob("*.tag"))
        # Priority (todo_0652): one High/Low marker; absent = Normal. Preserve
        # legacy high_priority.flag todos until their first explicit mutation.
        priority_markers = sorted(p.stem for p in todo_dir.glob("*.priority"))
        valid_priorities = [p for p in priority_markers if p in ("High", "Low")]
        if len(priority_markers) == 1 and len(valid_priorities) == 1:
            priority = valid_priorities[0]
        elif "high_priority" in flags:
            priority = "High"
        else:
            priority = "Normal"

        errors: list[dict] = []

        def attempt(name, read, default):
            """todo_1677: read one of this todo's files; on failure record it and use the default."""
            try:
                return read()
            except FileNotFoundError:      # gone since it was listed: another session moved the todo; not damage
                return default
            except (yaml.YAMLError, OSError, ValueError, RecursionError) as e:     # UnicodeDecodeError is a ValueError
                errors.append(_load_error(todo_dir, name, e))
                return default

        # Load assigned URIs
        assigned = attempt("assigned.yml", lambda: _read_uri_list(todo_dir / "assigned.yml"), [])

        # todo_1421: reviewer URIs. No file = no reviewer (no migration of existing todos).
        reviewer = attempt(REVIEWER_FILE, lambda: _read_uri_list(todo_dir / REVIEWER_FILE), [])

        # Determine parent
        parent = todo_dir.parent
        if parent == CURRENT_ROOT or parent.name in ("completed", "trash"):
            parent = None
        
        # Extract metadata from notes (rich) or the summary file (lightweight)
        notes_path = todo_dir / "notes.md"
        if has_notes:
            title, summary, created, updated = attempt(
                "notes.md", lambda: extract_notes_metadata(notes_path), ("", "", "", ""))
        else:
            title, summary, created, updated = "", "", "", ""
        if not summary and has_summary:
            summary = attempt("summary", lambda: next(
                (ln.strip() for ln in (todo_dir / "summary").read_text().splitlines()
                 if ln.strip()),
                "",
            ), "")

        # Provenance (origin.yml) — absent on legacy todos.
        origin = attempt("origin.yml", lambda: _load_origin(todo_dir), {})
        attempt("history.log", lambda: _check_history(todo_dir), None)
        if not created and origin.get("created_at"):
            created = str(origin["created_at"])

        # todo_0607: `updated` was parsed only from a rare **Updated:** notes line, so
        # it was almost always empty and "sort by last update" was a no-op. Fall back
        # to history.log's last entry — the true last-activity timestamp.
        if not updated:
            updated = last_activity_ts(todo_dir)

        todos[todo_dir] = Todo(
            path=todo_dir,
            status=status,
            flags=flags,
            tags=tags,
            assigned=assigned,
            reviewer=reviewer,
            parent=parent,
            summary=summary,
            title=title or todo_dir.name,
            created=created,
            updated=updated,
            priority=priority,
            origin=origin,
            load_errors=errors,
        )
        load_errors += errors

    _LAST_LOAD_ERRORS[:] = sorted(load_errors, key=lambda e: (e["path"], e["file"]))
    _LAST_MISSING_STATUS[:] = sorted(str(d.relative_to(CURRENT_ROOT)) for d in missing_status)

    # Populate children (guard against self-listing)
    for todo in todos.values():
        if todo.parent and todo.parent in todos and todo.parent != todo.path:
            todos[todo.parent].children.append(todo.path)
    
    return todos


def extract_notes_metadata(notes_path: Path) -> tuple[str, str, str, str]:
    """Extract title, summary, created, updated from notes.md."""
    title = ""
    summary_lines = []
    created = ""
    updated = ""
    
    try:
        # Read whole, not line by line: a decode error then gives the byte's place in the FILE (todo_1677).
        lines = notes_path.read_text().split("\n")
    except FileNotFoundError:
        return title, "", created, updated
    
    capture_summary = False
    for line in lines:
        stripped = line.strip()
        
        # Title from first heading
        if not title and stripped.startswith("# "):
            title = stripped[2:]
            continue
        
        # Created/Updated dates
        if stripped.startswith("**Created:**"):
            created = stripped.replace("**Created:**", "").strip()
        elif stripped.startswith("**Updated:**"):
            updated = stripped.replace("**Updated:**", "").strip()
        
        # Summary from the Description section (legacy) or the subtab-convention
        # `### Summary` section (new convention).
        if stripped in ("## Description", "### Summary"):
            capture_summary = True
            continue
        if capture_summary and (stripped.startswith("## ")
                                or stripped.startswith("### ")):
            break
        if capture_summary and stripped:
            summary_lines.append(stripped)
            if len(summary_lines) >= 3:
                break
    
    summary = " ".join(summary_lines[:3])
    return title, summary, created, updated


def last_activity_ts(todo_dir: Path) -> str:
    """Most-recent activity timestamp for a todo, read from history.log's last line.

    History lines look like: ``2026-07-23T01:49:04-04:00 | Status | actor | note``.
    Returns the leading ISO timestamp of the final non-blank line, or '' when there's
    no history (todo_0607 — the true "last updated" signal, since the notes
    ``**Updated:**`` line is almost never present)."""
    hist = todo_dir / "history.log"
    try:
        # errors="replace" + broad except: a non-UTF-8 / unreadable history.log must not crash load_todos
        # (todo_0718 fail-open — every todo op calls this).
        # split("\n") NOT splitlines() (todo_0821): the writer only emits \n as the physical record
        # boundary; splitlines() would also break on VT/FF/NEL/U+2028/U+2029 etc. (unencoded, so inline
        # in a note) and re-introduce the phantom-split bug. The app's JS parsers also split on \n.
        lines = [ln for ln in hist.read_text(errors="replace").split("\n") if ln.strip()]
    except Exception:
        return ""
    if not lines:
        return ""
    return lines[-1].split("|", 1)[0].strip()


def build_reference_map(todos: dict[Path, Todo]) -> dict[str, Path]:
    """Build map of reference codes (IP1, RD2, etc.) to paths."""
    grouped: dict[str, list[Path]] = defaultdict(list)
    for path, todo in todos.items():
        grouped[todo.status].append(path)
    
    reference_map: dict[str, Path] = {}
    for status, code in STATUS_ORDER:
        entries = sorted(grouped.get(status, []), key=lambda p: p.name)
        for idx, path in enumerate(entries, 1):
            reference_map[f"{code}{idx}"] = path
    
    return reference_map


# === Display Functions ===

def render_kanban(todos: dict[Path, Todo], include_done: bool = False, include_cancelled: bool = False) -> str:
    """Render kanban board view."""
    ref_map = build_reference_map(todos)
    inverse_ref = {path: ref for ref, path in ref_map.items()}
    
    grouped: dict[str, list[Todo]] = defaultdict(list)
    for todo in todos.values():
        grouped[todo.status].append(todo)
    
    lines: list[str] = []
    for status, code in STATUS_ORDER:
        # Skip Done/Cancelled unless requested
        if status == "Done" and not include_done:
            continue
        if status == "Cancelled" and not include_cancelled:
            continue
        
        items = sorted(grouped.get(status, []), key=lambda t: t.rel_path.as_posix())
        
        # Header with color
        header_text = f"{code} ({len(items)}) - {status.replace('_', ' ')}"
        header = c(header_text, Colors.BOLD, STATUS_COLORS.get(status, ""))
        lines.append(header)
        lines.append(c("-" * len(header_text), Colors.DIM))
        
        if not items:
            lines.append(c("  (none)", Colors.DIM))
        else:
            for todo in items:
                ref = inverse_ref.get(todo.path, "??")
                
                # Priority + flags with icons
                flag_icons = []
                if todo.priority == "High":
                    flag_icons.append(c("🔥", Colors.RED))
                elif todo.priority == "Low":
                    flag_icons.append(c("↓", Colors.BLUE))
                if "needs_testing" in todo.flags:
                    flag_icons.append(c("⚠️", Colors.YELLOW))
                if "blocked_by_other" in todo.flags:
                    flag_icons.append(c("🚫", Colors.RED))
                flags_str = "".join(flag_icons)
                
                # Tags
                tags_str = " ".join(c(f"#{tag}", Colors.BLUE) for tag in todo.tags[:3])
                
                # Build line
                ref_colored = colored_ref(ref)
                name = todo.rel_path.as_posix()
                line = f"  {ref_colored}. {name} {flags_str} {tags_str}".rstrip()
                lines.append(line)
                
                if todo.summary:
                    lines.append(c(f"       {todo.summary[:80]}", Colors.DIM))
        
        lines.append("")
    
    return "\n".join(lines).rstrip()


def render_tree(todos: dict[Path, Todo], include_done: bool = False) -> str:
    """Render tree view showing parent/child hierarchy."""
    import re
    
    ref_map = build_reference_map(todos)
    inverse_ref = {path: ref for ref, path in ref_map.items()}
    
    def extract_id(path) -> str:
        """Extract todo_NNNN from path name."""
        match = re.match(r"(todo_\d{4})", path.name)
        return match.group(1) if match else ""
    
    # Find root-level todos (no parent or parent not in todos)
    roots = []
    for path, todo in todos.items():
        if not include_done and todo.status in ("Done", "Cancelled"):
            continue
        if todo.parent is None or todo.parent not in todos:
            roots.append(todo)
    
    roots.sort(key=lambda t: (STATUS_TO_CODE.get(t.status, "ZZ"), t.name))
    
    lines = []
    
    def render_todo(todo: Todo, prefix: str = "", is_last: bool = True):
        ref = inverse_ref.get(todo.path, "??")
        connector = "└── " if is_last else "├── "
        
        # Status indicator
        status_short = STATUS_TO_CODE.get(todo.status, "??")
        status_colored = c(f"[{status_short}]", STATUS_COLORS.get(todo.status, ""))
        
        # Todo ID
        todo_id = extract_id(todo.path)
        todo_id_colored = c(todo_id, Colors.DIM) if todo_id else ""
        
        # Priority + flags
        flag_str = ""
        if todo.priority == "High":
            flag_str += c("🔥", Colors.RED)
        elif todo.priority == "Low":
            flag_str += c("↓", Colors.BLUE)
        if "blocked_by_other" in todo.flags:
            flag_str += c("🚫", Colors.RED)
        
        ref_colored = colored_ref(ref)
        name = todo.title or todo.name
        
        # Format: connector REF [STATUS] todo_NNNN name flags
        line = f"{prefix}{connector}{ref_colored} {status_colored} {todo_id_colored} {name} {flag_str}".rstrip()
        lines.append(line)
        
        # Render children
        children = [todos[cp] for cp in todo.children if cp in todos]
        if not include_done:
            children = [ch for ch in children if ch.status not in ("Done", "Cancelled")]
        children.sort(key=lambda t: t.name)
        
        child_prefix = prefix + ("    " if is_last else "│   ")
        for i, child in enumerate(children):
            render_todo(child, child_prefix, i == len(children) - 1)
    
    lines.append(c("TODO Tree", Colors.BOLD, Colors.UNDERLINE))
    lines.append("")
    
    for i, root in enumerate(roots):
        render_todo(root, "", i == len(roots) - 1)
    
    return "\n".join(lines)


def _todo_sort_fn(sort_key: str | None, inverse_ref: dict[Path, str]):
    """The sort for an explicit --sort key: one definition for the table and for --json list
    (todo_0891), so both modes order the same todos the same way. `ref` sorts by the reference
    codes the caller shows. An unknown or missing key sorts by status code."""
    sort_funcs = {
        "name": lambda t: (t.name.lower(),),
        "status": lambda t: (STATUS_TO_CODE.get(t.status, "ZZ"), t.name),
        "created": lambda t: (t.created or "9999", t.name),
        "updated": lambda t: (t.updated or "9999", t.name),
        "ref": lambda t: (inverse_ref.get(t.path, "ZZZ"),),
        "flags": lambda t: (",".join(t.flags) if t.flags else "zzz", t.name),
    }
    return sort_funcs.get(sort_key, sort_funcs["status"])


def format_table(todos: list[Todo], sort_key: str = "status",
                  indent_children: bool = True,
                  show_dates: bool = False) -> str:
    """Format todos as a table with aligned columns.

    Args:
        todos: List of Todo objects to display.
        sort_key: Sort field - name, status, created, updated, ref, flags.
        indent_children: If True, group children under parents with indentation.
        show_dates: If True, include Created and Updated columns.

    Returns:
        Formatted table string.
    """
    if not todos:
        return c("(no todos)", Colors.DIM)

    import re
    ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*m')

    def visible_len(s: str) -> int:
        """Get visible length of string (excluding ANSI codes)."""
        return len(ANSI_ESCAPE.sub('', s))

    def pad(s: str, width: int) -> str:
        """Pad string to width, accounting for ANSI codes."""
        padding = width - visible_len(s)
        return s + (" " * max(0, padding))

    def truncate(s: str, w: int) -> str:
        """Truncate to width with ellipsis."""
        if len(s) <= w:
            return s
        return s[:w-2] + ".."

    def extract_id(path) -> str:
        """Extract todo_NNNN_name from path."""
        return path.name

    ref_map = build_reference_map({todo.path: todo for todo in todos})
    inverse_ref = {path: ref for ref, path in ref_map.items()}

    sort_fn = _todo_sort_fn(sort_key, inverse_ref)

    # Build display order with optional hierarchy
    todo_paths = {t.path for t in todos}
    todo_by_path = {t.path: t for t in todos}

    if indent_children:
        # Separate roots from children within the filtered list
        children_map: dict[Path, list[Path]] = defaultdict(list)
        roots = []
        for t in todos:
            if t.parent and t.parent in todo_paths:
                children_map[t.parent].append(t.path)
            else:
                roots.append(t)

        roots.sort(key=sort_fn)

        # Recursively collect parent then children
        def collect_hierarchy(todo: Todo, depth: int) -> list[tuple[Todo, int]]:
            """Collect todo and its children recursively with depth."""
            result = [(todo, depth)]
            kids = children_map.get(todo.path, [])
            kid_todos = [todo_by_path[p] for p in kids]
            kid_todos.sort(key=sort_fn)
            for child in kid_todos:
                result.extend(collect_hierarchy(child, depth + 1))
            return result

        ordered: list[tuple[Todo, int]] = []
        for root in roots:
            ordered.extend(collect_hierarchy(root, 0))
    else:
        ordered = [(t, 0) for t in sorted(todos, key=sort_fn)]

    # Column widths — use terminal width for dynamic ID column
    term_w = shutil.get_terminal_size((120, 24)).columns
    REF_W = 5
    STATUS_W = 17
    FLAGS_W = 18
    TAGS_W = 25
    DATE_W = 12
    fixed_w = REF_W + STATUS_W + FLAGS_W + TAGS_W + 10  # 10 for separators
    if show_dates:
        fixed_w += (DATE_W + 2) * 2
    ID_W = max(35, min(80, term_w - fixed_w))

    rows = []

    # Header
    hdr_parts = [
        pad("Ref", REF_W), pad("ID", ID_W), pad("Status", STATUS_W),
    ]
    if show_dates:
        hdr_parts.extend([pad("Created", DATE_W), pad("Updated", DATE_W)])
    hdr_parts.extend([pad("Flags", FLAGS_W), "Tags"])
    hdr = "  ".join(hdr_parts)
    rows.append(c(hdr, Colors.DIM))

    total_w = REF_W + ID_W + STATUS_W + FLAGS_W + TAGS_W + 8
    if show_dates:
        total_w += (DATE_W + 2) * 2
    rows.append(c("─" * total_w, Colors.DIM))

    for todo, indent_level in ordered:
        ref = inverse_ref.get(todo.path, "")
        todo_id = extract_id(todo.path)

        # Apply indent prefix for child todos
        indent_prefix = "  " * indent_level
        display_id = truncate(indent_prefix + todo_id, ID_W)

        flags_str = truncate(",".join(todo.flags), FLAGS_W) if todo.flags else "-"
        tags_str = truncate(",".join(todo.tags), TAGS_W) if todo.tags else "-"

        ref_colored = colored_ref(ref)
        status_colored = colored_status(todo.status)
        flags_display = c(flags_str, Colors.YELLOW) if todo.flags else c("-", Colors.DIM)
        tags_display = c(tags_str, Colors.BLUE) if todo.tags else c("-", Colors.DIM)

        row_parts = [
            pad(ref_colored, REF_W),
            pad(display_id, ID_W),
            pad(status_colored, STATUS_W),
        ]
        if show_dates:
            created_str = truncate(todo.created or "-", DATE_W)
            updated_str = truncate(todo.updated or "-", DATE_W)
            row_parts.append(pad(c(created_str, Colors.DIM), DATE_W))
            row_parts.append(pad(c(updated_str, Colors.DIM), DATE_W))
        row_parts.extend([pad(flags_display, FLAGS_W), tags_display])
        rows.append("  ".join(row_parts))

    return "\n".join(rows)


def view_todo_detail(todo: Todo, refs: dict[str, Path],
                     todos: dict[Path, "Todo"] | None = None) -> str:
    """Render detailed view of a single todo."""
    inverse_ref = {path: ref for ref, path in refs.items()}
    ref = inverse_ref.get(todo.path, "")
    
    lines = []
    
    # Header
    title = todo.title or todo.name
    lines.append(c(f"{title}", Colors.BOLD, Colors.UNDERLINE))
    lines.append("")
    
    # Metadata table
    lines.append(f"  {c('Reference:', Colors.DIM)}  {colored_ref(ref)}")
    lines.append(f"  {c('Status:', Colors.DIM)}     {colored_status(todo.status)}")
    priority_color = {"High": Colors.RED, "Low": Colors.BLUE}.get(todo.priority, Colors.DIM)
    lines.append(f"  {c('Priority:', Colors.DIM)}   {c(todo.priority, priority_color)}")
    lines.append(f"  {c('Path:', Colors.DIM)}       {c(str(todo.rel_path), Colors.BRIGHT_BLACK)}")

    if todo.created:
        lines.append(f"  {c('Created:', Colors.DIM)}    {c(todo.created, Colors.GREEN)}")
    if todo.updated:
        lines.append(f"  {c('Updated:', Colors.DIM)}    {c(todo.updated, Colors.GREEN)}")
    
    # Flags
    if todo.flags:
        flags_colored = ", ".join(c(f, Colors.YELLOW) for f in todo.flags)
        lines.append(f"  {c('Flags:', Colors.DIM)}      {flags_colored}")
    else:
        lines.append(f"  {c('Flags:', Colors.DIM)}      {c('(none)', Colors.DIM)}")
    
    # Tags
    if todo.tags:
        tags_colored = ", ".join(c(f"#{t}", Colors.BLUE) for t in todo.tags)
        lines.append(f"  {c('Tags:', Colors.DIM)}       {tags_colored}")
    else:
        lines.append(f"  {c('Tags:', Colors.DIM)}       {c('(none)', Colors.DIM)}")

    # Assigned
    if todo.assigned:
        assigned_colored = ", ".join(c(a, Colors.CYAN) for a in todo.assigned)
        lines.append(f"  {c('Assigned:', Colors.DIM)}   {assigned_colored}")
    damaged = {e["file"]: e["error"] for e in todo.load_errors}   # todo_1677
    if "assigned.yml" in damaged:
        lines.append(f"  {c('Assigned:', Colors.DIM)}   {c('owners unreadable', Colors.RED)}")

    # Reviewer (todo_1421)
    if todo.reviewer:
        reviewer_colored = ", ".join(c(r, Colors.CYAN) for r in todo.reviewer)
        lines.append(f"  {c('Reviewer:', Colors.DIM)}   {reviewer_colored}")
    if REVIEWER_FILE in damaged:
        lines.append(f"  {c('Reviewer:', Colors.DIM)}   {c('reviewers unreadable', Colors.RED)}")

    # Parent — DERIVED from physical directory nesting (single source of truth).
    if todo.parent:
        parent_rel = todo.parent.relative_to(CURRENT_ROOT)
        lines.append(f"  {c('Parent:', Colors.DIM)}     {c(str(parent_rel), Colors.CYAN)}")
    
    # Children
    if todo.children:
        lines.append(f"  {c('Children:', Colors.DIM)}")
        for child_path in sorted(todo.children):
            child_todo = todos.get(child_path) if todos else None
            if child_todo and child_todo.status:
                status_str = f"  [{colored_status(child_todo.status)}]"
            else:
                status_str = ""
            lines.append(f"    - {c(child_path.name, Colors.CYAN)}{status_str}")
    
    lines.append("")
    
    # Sections from notes.md
    notes_path = todo.path / "notes.md"
    if "notes.md" in damaged:
        lines.append(c(f"notes.md can't be read: {damaged['notes.md']}", Colors.RED))
    elif notes_path.exists():
        sections = extract_populated_sections(notes_path)
        for heading, content in sections.items():
            lines.append(c(f"{heading}:", Colors.BOLD, Colors.YELLOW))
            lines.append(indent(content, "  "))
            lines.append("")

    return "\n".join(lines)


def extract_section(notes_path: Path, heading: str) -> str:
    """Extract a section from notes.md by heading."""
    lines = notes_path.read_text().splitlines()
    capture = False
    collected: list[str] = []
    for line in lines:
        if line.strip() == f"## {heading}":
            capture = True
            continue
        if capture and line.startswith("## "):
            break
        if capture:
            collected.append(line)
    return "\n".join(collected) if collected else ""


def extract_section_body(notes_path: Path, section: str) -> str | None:
    """Return the body of ONE section (without its heading), or None if the section is absent.

    Subtab-aware: matches a `## Section` (legacy) or `### Section` (subtab) heading and collects the
    lines until the next heading of the same-or-higher level — the SAME boundary rule as
    update_notes_section, so a `get-section` -> edit -> `update` round-trip is faithful and, because
    one section body is not a full document, is accepted by the recursive-injection guard (todo_1074).
    Lower-level (`####`…) subheadings inside the body are kept.
    """
    if not notes_path.exists():
        return None
    lines = notes_path.read_text().splitlines()
    headings = list(_structural_heading_lines(lines))

    start = level = None
    for idx, lvl, title in headings:
        if title == section:
            start, level = idx, lvl
            break
    if start is None:
        return None

    # Boundary = the next STRUCTURAL heading at the same-or-higher level (a fenced/indented heading in
    # the body is not a boundary — todo_1074 F1). Lower-level (`####`…) subheadings stay in the body.
    end = len(lines)
    for idx, lvl, _title in headings:
        if idx > start and lvl <= level:
            end = idx
            break

    body = lines[start + 1:end]
    # F2 (RuntimeGate): trim only the surrounding blank SEPARATOR lines, never body whitespace — so a
    # code block's leading indentation survives a get-section → update round-trip.
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    return "\n".join(body)


def _has_real_content(lines: list[str]) -> bool:
    """Check if lines have content beyond just HTML comments and whitespace."""
    text = "\n".join(lines)
    text = re.sub(r'<!--.*?-->', '', text, flags=re.DOTALL)
    return bool(text.strip())


def extract_populated_sections(notes_path: Path) -> dict[str, str]:
    """Extract all ## sections from notes.md that have actual content.

    Args:
        notes_path: Path to notes.md file.

    Returns:
        Dict mapping section heading to its content string.
    """
    sections: dict[str, str] = {}
    current_section = None
    current_content: list[str] = []

    file_lines = notes_path.read_text().splitlines()
    for line in file_lines:
        if line.startswith("## "):
            if current_section and _has_real_content(current_content):
                sections[current_section] = "\n".join(current_content).strip()
            current_section = line[3:].strip()
            current_content = []
        elif current_section is not None:
            current_content.append(line)

    # Handle last section
    if current_section and _has_real_content(current_content):
        sections[current_section] = "\n".join(current_content).strip()

    return sections


def tail_notes(notes_path: Path, num_lines: int = 8) -> str:
    """Get last N lines of notes.md."""
    content = notes_path.read_text().splitlines()
    return "\n".join(content[-num_lines:]) if content else ""


# === Resolution & Scripts ===

# Max candidate names a strict (destructive-op) refusal lists before summarising "… and N more" — keeps a
# broad-token refusal from dumping ~1k names into an MCP caller's context (todo_1347, Prism 2026-10-30).
_STRICT_CANDIDATE_CAP = 10


def resolve_target(token: str, todos: dict[Path, Todo], refs: dict[str, Path], *, strict: bool = False) -> Path:
    """Resolve a token (ref, path, name, or number) to a todo path.

    Resolution order:
    1. Reference code (IP2, RD1, TR3, etc.)
    2. Absolute path
    3. Relative path from TODO_ROOT
    4. Exact directory name match
    5. With todo_/task_ prefix added
    6. By todo number (0038 -> todo_0038_*)
    7. Partial match on directory name

    `strict=True` (todo_1347) DISABLES step 7 (the substring fallback): only an exact ref/path/dir-name/
    number resolves, and anything else RAISES. Destructive operations (move) pass strict=True so a fuzzy
    token like "to" — a substring of every todo_* name — cannot silently reparent an unrelated todo. Every
    other caller keeps the default (strict=False) substring convenience unchanged.
    """
    if not token:
        raise ValueError("Empty reference/path")
    
    # 1. Try as reference code (IP2, RD1, etc.)
    upper = token.upper()
    if upper in refs:
        return refs[upper]
    
    # 2. Try as absolute path
    candidate = Path(token)
    if candidate.is_absolute() and candidate.exists():
        return candidate
    
    # 3. Try as relative path from root
    rel_candidate = CURRENT_ROOT / token
    if rel_candidate.exists():
        return rel_candidate
    
    # 4 & 5. Try as directory name match (exact or with prefix)
    for path in todos:
        if path.name == token:
            return path
        if path.name == f"todo_{token}" or path.name == f"task_{token}":
            return path
    
    # 6. Try as a todo number or bare canonical id.
    #    "0038" / "38"  → todo_0038_*
    #    "todo_0038" / "task_0038" (the canonical id, no slug) → same dir.
    num_str = None
    if token.isdigit():
        num_str = token.zfill(4)
    else:
        m = re.match(r"(?:todo|task)_(\d{1,4})$", token)
        if m:
            num_str = m.group(1).zfill(4)
    if num_str is not None:
        # COLLECT, then decide. This used to `return path` on the first hit in dict
        # iteration order, which is a SILENT PICK when an id is duplicated — and ids DO
        # duplicate: 12 of 950 in the live store, because a hand-created todo directory
        # never consults the allocator. Noctis was assigned "todo_0937", resolved it, and
        # got a DIFFERENT session's active work; accepting it the obvious way would have
        # silently taken that work over, with nothing warning either of them.
        #
        # A bare canonical id is a claim of uniqueness. When the store cannot honour that
        # claim the honest answer is to refuse and name the candidates, not to pick one and
        # look confident. A silent wrong answer is worse than an error because the caller
        # has no way to notice it.
        id_matches = []
        for path in todos:
            name = path.name
            # Exact bare-number dir (todo_0038) or slugged dir (todo_0038_*).
            if (name == f"todo_{num_str}" or name == f"task_{num_str}"
                    or name.startswith(f"todo_{num_str}_") or name.startswith(f"task_{num_str}_")):
                id_matches.append(path)
        if len(id_matches) == 1:
            return id_matches[0]
        if len(id_matches) > 1:
            try:
                shown = sorted(str(p.relative_to(CURRENT_ROOT)) for p in id_matches)
            except ValueError:
                shown = sorted(str(p) for p in id_matches)
            raise ValueError(
                "ambiguous: %r matches %d todos. Pass a full directory name or path:\n  %s"
                % (token, len(id_matches), "\n  ".join(shown))
            )
    
    # 7. Try partial/substring match on directory name.
    #    Refused under strict (destructive ops): a fuzzy/substring token must not resolve, so a bare word
    #    like "to" (a substring of every todo_* name) cannot silently select a todo (todo_1347 defect #2).
    if strict:
        # A destructive op refuses a fuzzy/substring match — but NAME the candidates so the caller can pick
        # the exact one (Hamilton 2026-10-30), rather than a bare "could not resolve". CAP the list: a broad
        # token (e.g. "to" matches every todo_*) would otherwise dump ~1k names / ~80KB into an MCP caller's
        # context (Prism verify 2026-10-30), so show at most _STRICT_CANDIDATE_CAP and summarise the rest.
        token_lower = token.lower()
        candidates = sorted(p.name for p in todos if token_lower in p.name.lower())
        if candidates:
            shown = candidates[:_STRICT_CANDIDATE_CAP]
            extra = len(candidates) - len(shown)
            tail = ("\n  … and %d more; narrow the token" % extra) if extra else ""
            raise ValueError(
                "%r is not an exact reference — a destructive operation refuses fuzzy/substring matches. "
                "Did you mean one of:\n  %s%s\nPass an exact reference code, id/number, or full directory name."
                % (token, "\n  ".join(shown), tail)
            )
        raise ValueError(
            "Could not resolve %r — no todo matches. A destructive operation requires an exact reference "
            "code, id/number, or full directory name." % token
        )
    token_lower = token.lower()
    matches = []
    for path in todos:
        name_lower = path.name.lower()
        # Check if token appears in the name (after the number prefix)
        # e.g., "tool_arch" matches "todo_0038_tool_architecture"
        if token_lower in name_lower:
            matches.append(path)
    
    if len(matches) == 1:
        return matches[0]
    elif len(matches) > 1:
        # Return the best match (shortest name that contains the token)
        matches.sort(key=lambda p: len(p.name))
        return matches[0]
    
    raise ValueError(f"Could not resolve: {token}")


def run_script(script_name: str, *args: str, quiet: bool = False) -> str:
    """Inline implementation of todo marker-file operations.

    Replaces the former shell-script helpers (set_status, add_flag,
    remove_flag, add_tag, remove_tag) with pure Python equivalents.
    """
    if script_name == "set_status":
        _inline_set_status(*args)
    elif script_name == "add_flag":
        _inline_add_marker(*args, suffix=".flag")
    elif script_name == "remove_flag":
        _inline_remove_marker(*args, suffix=".flag")
    elif script_name == "add_tag":
        _inline_add_marker(*args, suffix=".tag")
    elif script_name == "remove_tag":
        _inline_remove_marker(*args, suffix=".tag")
    else:
        raise FileNotFoundError(f"Unknown script: {script_name}")
    return ""


_STATUS_ALIASES: dict[str, str] = {
    "incoming": "Triaging", "triaging": "Triaging", "triage": "Triaging",
    "needs_research": "Needs_Research", "needsresearch": "Needs_Research", "research": "Needs_Research",
    "needs_derivation": "Needs_Derivation", "needsderivation": "Needs_Derivation", "needs-derivation": "Needs_Derivation",
    "pending": "Ready", "ready": "Ready",
    "in_progress": "In_Progress", "inprogress": "In_Progress", "in-progress": "In_Progress",
    "blocked": "Blocked",
    "reviewing": "Reviewing", "review": "Reviewing",
    "testing": "Testing", "test": "Testing",
    "accepting": "Accepting", "acceptance": "Accepting",
    "done": "Done", "completed": "Done",
    "cancelled": "Cancelled", "canceled": "Cancelled",
}


def _inline_set_status(status: str, todo_dir: str = ".") -> None:
    """Set todo status by replacing the .status marker file."""
    normalized = _STATUS_ALIASES.get(status.lower().replace(" ", "_"))
    if not normalized:
        raise ValueError(f"Invalid status: {status}")
    d = Path(todo_dir)
    if not d.is_dir():
        raise FileNotFoundError(f"Todo directory not found: {todo_dir}")
    for f in d.glob("*.status"):
        f.unlink()
    (d / f"{normalized}.status").touch()


def _inline_add_marker(name: str, todo_dir: str = ".", *, suffix: str) -> None:
    """Create a marker file (.flag or .tag) in a todo directory."""
    d = Path(todo_dir)
    if not d.is_dir():
        raise FileNotFoundError(f"Todo directory not found: {todo_dir}")
    (d / f"{name}{suffix}").touch()


def _inline_remove_marker(name: str, todo_dir: str = ".", *, suffix: str) -> None:
    """Remove a marker file (.flag or .tag) from a todo directory."""
    d = Path(todo_dir)
    if not d.is_dir():
        raise FileNotFoundError(f"Todo directory not found: {todo_dir}")
    target = d / f"{name}{suffix}"
    if target.exists():
        target.unlink()


def _assign_todo(todo_dir: Path, uri: str) -> str:
    """Assign a URI to a todo. Creates/updates assigned.yml."""
    assigned_file = todo_dir / "assigned.yml"
    with notes_lock(todo_dir):                                # read and write as one: another writer waits (todo_2203)
        assigned = _read_uri_list(assigned_file)
        if uri in assigned:
            return "Already assigned to {}".format(uri)
        _write_uri_list(assigned_file, assigned + [uri])
    return "Assigned to {}".format(uri)


def _unassign_todo(todo_dir: Path, uri: str) -> str:
    """Remove a URI assignment from a todo."""
    assigned_file = todo_dir / "assigned.yml"
    if not assigned_file.exists():
        return "Not assigned to {}".format(uri)
    with notes_lock(todo_dir):
        assigned = _read_uri_list(assigned_file)
        if uri not in assigned:
            return "Not assigned to {}".format(uri)
        assigned.remove(uri)
        _write_uri_list(assigned_file, assigned)
    return "Unassigned from {}".format(uri)


# === Reviewer (todo_1421) ===
# PianoMan, 2026-11-06: "an explicit reviewer field ... so we can assign a reviewer without over-using
# assignee." Stored like assigned.yml, in its own file, so a reviewer is never mistaken for an assignee.
REVIEWER_FILE = "reviewer.yml"
# todo_1419: teams are projects, so a project may review too; uai://team/<id> and uai://project/<id>
# name the same entity.
_REVIEWER_PREFIXES = ("uai://session/", "uai://team/", "uai://project/")


def _entity_key(uri: str) -> str:
    """One spelling per entity: uai://team/<id> and uai://project/<id> compare equal (todo_1419), and so do a session's
    ID with and without uai://session/ (todo_2203)."""
    if uri.startswith("uai://team/"):
        return "uai://project/" + uri[len("uai://team/"):]
    return uri if "://" in uri else f"uai://session/{uri}"


def _read_uri_list(path: Path) -> list[str]:
    """A YAML list of URIs, or [] when the file is absent or empty. Raises when it can't be read as one."""
    return _uri_list_from(path.read_text()) if path.exists() else []


def _uri_list_from(text: str) -> list[str]:
    import yaml
    uris = yaml.safe_load(text) or []
    # Anything else used to load as nonsense: a bare string became a list of its letters (todo_1677).
    if not isinstance(uris, list) or not all(isinstance(u, str) for u in uris):
        raise ValueError("expected a list of URIs")
    return uris


def _write_uri_list(path: Path, uris: list[str]) -> None:
    """Write the list, or remove the file when it is empty (no leftover files, as assigned.yml). The new file replaces
    the old one whole, so a stop halfway leaves the old list and never an empty one. Hold the todo's notes_lock from
    reading the list until here (todo_2203)."""
    import yaml
    if path.is_symlink():
        raise ValueError(f"{path.name} is a link; what it points to isn't this todo's own list, so it was not changed")
    if not uris:
        path.unlink(missing_ok=True)
        return
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    # Made here and nowhere else: O_EXCL takes neither a file nor a link that is there already. Private until it's complete.
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666 if mode is None else 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(yaml.dump(uris, default_flow_style=False))
        if mode is not None:
            tmp.chmod(mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_owners(todo) -> "dict | None":
    """Both owner lists as they are now, into `todo`; the refusal if a reviewer command may not go on. Under the todo's
    notes_lock: what was loaded earlier may be old."""
    import yaml
    try:
        if (todo.path / REVIEWER_FILE).is_symlink():
            raise ValueError(f"{REVIEWER_FILE} is a link; what it points to isn't this todo's own list")
        todo.assigned = _read_uri_list(todo.path / "assigned.yml")
        todo.reviewer = _read_uri_list(todo.path / REVIEWER_FILE)
    except (yaml.YAMLError, OSError, ValueError, RecursionError) as e:
        return {"success": False, "todo_id": todo.name, "error": f"nothing was changed: {e}"}
    return None


def _valid_reviewer_uri(uri: str) -> bool:
    return any(uri.startswith(p) and len(uri) > len(p) for p in _REVIEWER_PREFIXES)


def _reviewer_conflicts(todo_dir: Path, uri: str, assigned: list[str]) -> list[str]:
    """Why `uri` may not review this todo: [] when it may.

    "assignee": the URI is assigned (uai://team/<id> and uai://project/<id> count as the same entity,
    todo_1419). Exact otherwise, so a session that is a member of an assigned
    team is not disqualified (there is no membership lookup, and resolving it would bar every member).
    "implementer": a session that moved this todo In_Progress->Reviewing, the same implementer set the
    transition gate's separation-of-duties rule uses (_actors_who_moved).
    """
    reasons = []
    if _entity_key(uri) in {_entity_key(a) for a in assigned}:
        reasons.append("assignee")
    if uri.startswith("uai://session/"):
        if uri[len("uai://session/"):] in _actors_who_moved(todo_dir, "In_Progress", "Reviewing"):
            reasons.append("implementer")
    return reasons


# === Unified Work Tracking helpers (origin.yml / history.log) ===
# Backward-compatible additions. Legacy todos simply lack these files; they are
# created on demand when a todo is created via the lightweight path or when a
# parent/status mutation touches a todo for the first time.

def now_local_iso() -> str:
    """Local timestamp with timezone offset, e.g. 2026-06-16T16:00:00-04:00."""
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def current_session() -> str:
    """The actor to record in history — an explicit TODO_ACTOR override, else this
    session's tracking id from the environment, else 'unknown'.

    TODO_ACTOR lets a non-session caller attribute its edits to a real person
    (todo_0638: the UAI app is not a CLI session, so without this its user's edits
    recorded as 'unknown'; the app sets TODO_ACTOR=PianoMan). Attribution is
    display metadata, not an authorization boundary.

    Keep the actor one-line and pipe-free so an inherited/custom environment
    cannot corrupt the append-only ``ts | status | actor | note`` format.
    """
    for key in ("TODO_ACTOR", "AI_TRACKING_ID", "AI_CLI_SESSION_ID"):
        value = os.environ.get(key, "")
        value = " ".join(value.replace("|", " ").split())
        if value:
            return value
    return "unknown"


# Preferred key order for origin.yml readability.
# NOTE: `parent` is intentionally NOT here — parent/child grouping is physical
# directory nesting (the single source of truth), never an editable origin field.
_ORIGIN_KEY_ORDER = ["created_by", "created_at", "source"]


def read_origin(todo_dir: Path) -> dict:
    """Read origin.yml for a todo. Returns {} if absent/unreadable."""
    import yaml
    try:
        return _load_origin(todo_dir)
    except (yaml.YAMLError, OSError, ValueError, RecursionError):
        return {}


def _ordered_origin(origin: dict) -> dict:
    """Reorder origin keys for stable, readable output; drop empties."""
    out: dict = {}
    for k in _ORIGIN_KEY_ORDER:
        if origin.get(k) not in (None, "", []):
            out[k] = origin[k]
    for k, v in origin.items():
        if k not in out and v not in (None, "", []):
            out[k] = v
    return out


def write_origin(todo_dir: Path, origin: dict) -> None:
    """Write origin.yml (key-ordered, empties dropped)."""
    import yaml
    origin_file = Path(todo_dir) / "origin.yml"
    origin_file.write_text(
        yaml.dump(_ordered_origin(origin), default_flow_style=False, sort_keys=False)
    )


def init_origin(todo_dir: Path, *, created_by: str = "", source: str = "agent") -> dict:
    """Create origin.yml (provenance only) for a fresh todo. No-op if present.

    origin.yml records ONLY provenance (created_by/created_at/source). Project
    membership is an assignment (``uai://project/<id>`` in assigned.yml), not an
    origin field; parent/child grouping is physical directory nesting.
    """
    todo_dir = Path(todo_dir)
    if (todo_dir / "origin.yml").exists():
        return read_origin(todo_dir)
    origin = {
        "created_by": created_by or current_session(),
        "created_at": now_local_iso(),
        "source": source,
    }
    write_origin(todo_dir, origin)
    return origin


# A visible, rare marker that stands in for a line break inside one history.log field (todo_0821 option c,
# Hamilton 2026-10-30). U+23CE ⏎ RETURN SYMBOL is printable and — crucially — is NOT a str.splitlines()
# boundary (unlike U+2028/U+2029), so a record carrying it stays one physical line. Chosen over escaping
# so that backslashes and Windows paths (C:\Users\name, C:\new) round-trip EXACTLY.
_HIST_NL = "\u23ce"


def _hist_escape(s: str) -> str:
    """Make one history.log field safe to write on a single physical line (todo_0821, option c).

    history.log is line-oriented (one record per line); a newline in a --note used to split one logical record
    across several physical lines → read_history returned phantom entries, the note was truncated at the first
    newline, and last_activity_ts read a fragment. We replace any line break (``\\r\\n``/``\\n``/``\\r``) with
    the RETURN SYMBOL marker ``_HIST_NL`` (U+23CE), which splitlines() does not treat as a boundary.

    BACKSLASH IS UNTOUCHED, so backslashes and Windows paths (``C:\\Users\\name``, ``C:\\new``) round-trip
    EXACTLY and the UAI app's naive (non-unescaping) reader shows them correctly (no doubling). The ONLY
    collision is a note that literally contains the U+23CE symbol — on read that one char becomes a newline
    (astronomically rare in todo notes). Line breaks normalize to ``\\n`` on the round-trip.
    """
    return str(s).replace("\r\n", _HIST_NL).replace("\n", _HIST_NL).replace("\r", _HIST_NL)


def _hist_unescape(s: str) -> str:
    """Reverse _hist_escape: turn the RETURN SYMBOL marker (U+23CE) back into a newline.

    Backslash is NOT an escape char here (option c, Hamilton 2026-10-30), so backslashes / Windows paths /
    literal ``\\n`` text round-trip exactly. The only lossy case is a field that literally contained the
    U+23CE symbol, which becomes a newline (see _hist_escape).
    """
    return s.replace(_HIST_NL, "\n")


def append_history(todo_dir: Path, status: str, *,
                   session: str = "", note: str = "") -> bool:
    """Append one line to the append-only history.log:
        <local-ts> | <status> | <session> | <note>

    Best-effort (todo_0718 fail-open, Hamilton 2026-10-30): a history-write failure (unwritable dir,
    current_session() raising, etc.) returns False rather than crashing a status change that already
    happened. Callers may ignore the result. Fields are escaped (todo_0821) so a newline in the note can't
    split the record across lines.
    """
    try:
        line = "{} | {} | {} | {}".format(
            now_local_iso(), _hist_escape(status), _hist_escape(session or current_session()),
            _hist_escape(note)
        ).rstrip()
        with (Path(todo_dir) / "history.log").open("a") as fh:
            fh.write(line + "\n")
        return True
    except Exception:
        return False


def read_history(todo_dir: Path) -> list[dict]:
    """Parse history.log into [{ts, status, session, note}, ...].

    Never raises (todo_0718 fail-open): an unreadable, non-UTF-8, permission-denied, or directory
    history.log degrades to [] so the transition gate fails open instead of blocking on a corrupt file.
    Degrading is LOGGED (HISTORY-ERROR) so fail-open never hides corruption (Prism 2026-10-30) — the
    gate would otherwise see nothing to log and a corrupt log would be invisible to the evidence review.

    Fields are unescaped via _hist_unescape (todo_0821, option c): the RETURN SYMBOL marker U+23CE decodes
    back to a newline. Backslashes and Windows paths (``C:\\Users\\name``, ``C:\\new``) round-trip EXACTLY —
    they are not escaped. The ONLY lossy case (accepted, Hamilton 2026-10-30) is a field that literally
    contains the U+23CE symbol, which becomes a newline. Pre-0821 raw multiline records (already split on disk)
    still read as phantom lines — no worse than before 0821.
    """
    try:
        hist = Path(todo_dir) / "history.log"
        if not hist.exists():
            return []
        text = hist.read_text(errors="replace")   # tolerate non-UTF-8 bytes rather than raise
    except Exception as e:
        _log_history_error(todo_dir, f"unreadable ({type(e).__name__})")
        return []
    if "�" in text:                          # errors="replace" substituted non-UTF-8 bytes
        _log_history_error(todo_dir, "non-UTF-8 bytes replaced")
    entries = []
    # split("\n") NOT splitlines() (todo_0821): the writer emits only \n as the physical boundary and
    # encodes real line breaks as U+23CE; splitlines() would additionally break on VT/FF/FS/GS/RS/NEL/
    # U+2028/U+2029 (which appear in pasted web/JS text, are left inline, and would re-split the record).
    for raw in text.split("\n"):
        if not raw.strip():
            continue
        parts = [p.strip() for p in raw.split("|", 3)]
        while len(parts) < 4:
            parts.append("")
        # Unescape the fields written by _hist_escape (todo_0821) so multiline notes round-trip.
        # ts has no escapes; status/session carry none in practice but unescape is a safe no-op there.
        entries.append({"ts": parts[0], "status": _hist_unescape(parts[1]),
                        "session": _hist_unescape(parts[2]), "note": _hist_unescape(parts[3])})
    return entries


def _note_text_change(todo_dir: Path, what: str, before: "bytes | None", after: bytes) -> str:
    """One history line for a change to notes.md (todo_2149): `section`, "TEXT: <what> | sha256 <first 12 of the new file>".

    Call it after the write, with notes_lock held. `after` is what was written, not the file read again: a direct edit
    in between must not get this caller's name (only `edit ... open` has to read it again: the editor wrote it). A reader names somebody only if the hash is still the file's. The line
    never holds any of the text. Nothing is noted when only the end of the file differs.

    Returns "" or a warning. The save counts either way.
    """
    if before is not None and before.rstrip() == after.rstrip():
        return ""
    if append_history(todo_dir, "section", note=f"TEXT: {what} | sha256 {hashlib.sha256(after).hexdigest()[:12]}"):
        return ""
    warning = f"{Path(todo_dir).name}: the text was saved, but the change couldn't be noted in history.log"
    print(f"todo_mgr: {warning}", file=sys.stderr)
    return warning


# history.log also holds lines that are NOT status changes: comments, notify
# outcomes, and move records. Status readers counted them as statuses, so a Blocked
# todo that received a comment restored to "comment", and a comment between
# In_Progress and Reviewing hid the implementer from the separation-of-duties lock
# (todo_1631 §0, reproduced on a scratch folder). Not an allow-list of STATUS_ORDER:
# live histories also hold older real statuses (Needs_Derivation, Hold, Working,
# Needs_Research, Design) and unparseable lines, and those must keep behaving exactly
# as before (Throughline E1).
# The rule, for every kind now and later (todo_1665): an event kind starts with a lowercase
# letter, a real status with a capital. The app's history reader (todo-updates.ts) uses the same
# rule. A fixed list was used before, so an engine older than a new kind read it as a status; so
# did "note" lines, which it never listed. Measured on every live history on 2026-12-24: no real
# status is written in lowercase.
# Kinds in use: comment, notify, move, assign, reviewer (todo_1666), section (todo_1398: an
# --override let a section replace discard most of its content; todo_2149: a text or title change), note, commit (todo_1665).
def _is_event_kind(kind: "str | None") -> bool:
    """True for a history line that isn't a status change."""
    return bool(kind) and kind[0].islower()


def _status_entries(hist: list[dict]) -> list[dict]:
    """history entries that are status changes: everything except events."""
    return [e for e in hist if not _is_event_kind(e.get("status"))]


def _prior_status_before_blocked(todo_dir) -> "str | None":
    """The most recent non-Blocked status in history.log — the state a Blocked todo restores to (todo_0718)."""
    for entry in reversed(_status_entries(read_history(todo_dir))):
        st = entry.get("status")
        if st and st != "Blocked":
            return st
    return None


def _actors_who_moved(todo_dir, from_status: str, to_status: str) -> set:
    """ALL sessions that performed the `from_status`→`to_status` transition (per history.log).

    A transition is an entry whose status is to_status and whose IMMEDIATELY PRECEDING entry's status is
    from_status. Using the SPECIFIC edge (not just "moved into to_status") is what distinguishes the
    IMPLEMENTER (In_Progress→Reviewing) from someone who merely RESTORED a Blocked todo (Blocked→Reviewing),
    so a Blocked round-trip neither drops the original implementer's lock (Prism false-allow) nor wrongly
    locks the restorer (over-lock). A SET so multiple cycles all count. Empty/'unknown' sessions are
    excluded — not attributable identities (Prism unknown-collision).
    """
    hist = _status_entries(read_history(todo_dir))
    actors = set()
    for i in range(1, len(hist)):
        if hist[i].get("status") == to_status and hist[i - 1].get("status") == from_status:
            s = (hist[i].get("session") or "").strip()
            if s and s.lower() != "unknown":
                actors.add(s)
    return actors


def _check_separation_of_duties(todo_dir, from_status, to_status, actor) -> tuple[bool, str]:
    """todo_0718 req 4 — a mover can't advance their own work past the review/verify gates.

    Implementer = any session that did In_Progress→Reviewing (the implementation handoff); reviewer = any
    that did Reviewing→Testing (the peer-review pass). The implementer may not leave Reviewing OR Testing;
    the reviewer may not leave Testing. An unattributable actor (empty / 'unknown') is NOT enforced (no
    false refusal). Caller reaches this only for enforced, non-Blocked/Cancelled, non-override transitions.
    """
    actor = (actor or "").strip()
    if not actor or actor.lower() == "unknown":
        return True, ""                                  # can't attribute → don't enforce (no false refusal)
    implementers = _actors_who_moved(todo_dir, "In_Progress", "Reviewing")
    if from_status == "Reviewing" and to_status != "Reviewing":
        if actor in implementers:
            return False, ("separation of duties: the implementer who moved this INTO Reviewing may not "
                           "move it out — a different session must review (or use --override)")
    if from_status == "Testing" and to_status != "Testing":
        reviewers = _actors_who_moved(todo_dir, "Reviewing", "Testing")
        if actor in implementers:
            return False, ("separation of duties: the implementer may not move this out of Testing — "
                           "a different session must verify (or use --override)")
        if actor in reviewers:
            return False, ("separation of duties: the reviewer who moved this out of Reviewing may not "
                           "move it out of Testing — a different session must verify (or use --override)")
    return True, ""


def _enforcement_enabled() -> bool:
    """Whether todo_0718 transition enforcement ACTUALLY REFUSES (enforce mode) vs WARN-ONLY (default).

    todo_mgr is LIVE-ON-SAVE and fleet-shared, so enforcement must NOT refuse anyone before a planned
    rollout (it would e.g. block the common In_Progress→Done shortcut and PianoMan's app "Mark Done").
    Default (flag unset/off) = WARN-ONLY: a would-be refusal is LOGGED and ALLOWED. Set TODO_0718_ENFORCE=1
    (or true/yes/on) to switch to ENFORCE mode. Read per-call so it can be toggled without reimport.
    Activation is Hamilton/PianoMan's call after the rollout conditions are met (todo_0718).
    """
    return os.environ.get("TODO_0718_ENFORCE", "").strip().lower() in ("1", "true", "yes", "on")


def _would_refuse_log_path() -> Path:
    """Central log of warn-mode would-be refusals (co-located with the todos root, never a todo dir)."""
    return Path(CURRENT_ROOT) / ".todo_0718_would_refuse.log"


# todo_1392 read-only preview: a READ-ONLY query (check-transition) must NOT write the warn log, even when
# a degraded history.log would normally be recorded. When this is a list, the _log_* helpers CAPTURE the
# diagnostic into it instead of writing the file, so the preview can surface it in its result while enforcement
# keeps its on-disk diagnostics. Module-global + try/finally (matching _EXIT_CODE's style); each CLI call is
# its own process, and in-process callers set/clear it synchronously around one evaluation.
_LOG_CAPTURE = None


def _log_would_refuse(todo_dir, from_status, to_status, reason: str) -> None:
    """Append one WOULD-REFUSE line for the warn-mode evidence window (Hamilton 2026-10-30).

    Goes to a log FILE, never stdout/stderr, and must NEVER raise — warn-mode logging may not affect a
    transition. Format: <ts> | WOULD-REFUSE | <from>→<to> | <todo> | <actor> | <rule/reason>.
    """
    if _LOG_CAPTURE is not None:                     # read-only preview: capture, do not write (todo_1392)
        _LOG_CAPTURE.append(("WOULD-REFUSE", Path(todo_dir).name, reason))
        return
    try:
        name = Path(todo_dir).name
        line = (f"{now_local_iso()} | WOULD-REFUSE | {from_status}→{to_status} | "
                f"{name} | {current_session()} | {reason}")
        with _would_refuse_log_path().open("a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _log_history_error(todo_dir, what: str) -> None:
    """Record a DEGRADED history.log read so fail-open never silently hides corruption (Prism 2026-10-30).

    read_history absorbs damage (replaced bytes / [] on error) before the gate sees it, so without this a
    corrupt history.log would be invisible. Goes to the never-raise log; never raises itself.
    Format: <ts> | HISTORY-ERROR | <todo> | <what>.
    """
    if _LOG_CAPTURE is not None:                     # read-only preview: capture, do not write (todo_1392)
        _LOG_CAPTURE.append(("HISTORY-ERROR", Path(todo_dir).name, what))
        return
    try:
        name = Path(todo_dir).name
        line = f"{now_local_iso()} | HISTORY-ERROR | {name} | {what}"
        with _would_refuse_log_path().open("a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def _log_gate_error(todo_dir, what: str, exc: Exception) -> None:
    """Record a gate-internal error (unreadable history, actor resolution, etc.). Never raises.

    todo_0718 fail-open (Hamilton 2026-10-30): the gate must never block a transition because of its own
    read/compute failure. Such failures are logged as GATE-ERROR and the move is allowed (warn) / the
    table still applies with SoD skipped (enforce).
    """
    if _LOG_CAPTURE is not None:                     # read-only preview: capture, do not write (todo_1392)
        _LOG_CAPTURE.append(("GATE-ERROR", Path(todo_dir).name, f"{what}: {type(exc).__name__}: {exc}"))
        return
    try:
        name = Path(todo_dir).name
        line = f"{now_local_iso()} | GATE-ERROR | {name} | {what}: {type(exc).__name__}: {exc}"
        with _would_refuse_log_path().open("a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def enforce_transition(todo_dir, from_status, to_status, *,
                       note: str = "", override: str = "") -> tuple[bool, str, str]:
    """todo_0718 transition gate shared by BOTH status set-paths (cmd_status + ops_status).

    Keeping the policy in ONE place is the todo_1347 dual-path lesson: the plain CLI and the --json/MCP
    path must decide identically. Returns (ok, reason, history_note). When ok, history_note is what the
    caller passes to append_history — the plain note, or a loud OVERRIDE-tagged note when --override was
    given, so a bypass is always visible in the trail.

    Two modes (see _enforcement_enabled): ENFORCE (flag on) returns a refusal; WARN-ONLY (default) LOGS the
    would-be refusal to a file and ALLOWS the move, so the live-on-save CLI never blocks the fleet before a
    planned rollout. --override bypasses the policy in both modes (and is never a would-refuse).

    A damaged assigned.yml or reviewer.yml refuses the move (todo_1677).

    FAIL-OPEN (Hamilton 2026-10-30): the gate must never raise into the caller. The pure table check always
    applies (it does no I/O); the separation-of-duties check and the Blocked-prior lookup do read history,
    so any failure there is logged as GATE-ERROR and SKIPPED (SoD) / treated as no-prior — enforce mode
    still applies the table, warn mode still allows. history read/write are themselves hardened to not raise.
    """
    # todo_1677: refused in both modes, override or not: these moves rest on who owns and reviews the todo, and a
    # damaged file would read as "nobody". history.log is deliberately not here (see "Damaged todo files").
    damage = _damage_refusal(todo_dir, "assigned.yml", REVIEWER_FILE)
    if damage:
        return False, damage, note

    enforce = _enforcement_enabled()
    ovr = bool(override and str(override).strip())

    # Blocked-restore prior (reads history): robust — a read failure just means "no prior known".
    prior = None
    if from_status == "Blocked":
        try:
            prior = _prior_status_before_blocked(todo_dir)
        except Exception as e:   # pragma: no cover - read_history is already hardened; belt-and-suspenders
            _log_gate_error(todo_dir, "prior-status read failed", e)

    # Pure table check — NO I/O, so it always applies (even when history is unreadable).
    ok, reason = check_transition(from_status, to_status, note=note, override=ovr, prior_status=prior)

    # Separation of duties (reads history + the actor): skipped by --override and the global
    # ->Blocked/->Cancelled allows; and skipped WITH A LOUD LOG if history or the actor can't be read.
    if ok and not ovr and to_status not in _ALWAYS_ALLOWED_TO:
        try:
            sod_ok, sod_reason = _check_separation_of_duties(
                todo_dir, from_status, to_status, current_session())
            if not sod_ok:
                ok, reason = False, sod_reason
        except Exception as e:
            _log_gate_error(todo_dir, "separation-of-duties skipped (history/actor unreadable)", e)

    if not ok:
        if enforce:
            return False, reason, note                    # enforce: refuse
        _log_would_refuse(todo_dir, from_status, to_status, reason)   # warn-only: record (best-effort), then allow
    if ovr:
        hist = f"OVERRIDE: {str(override).strip()}" + (f" | {note}" if note else "")
        return True, "", hist
    return True, "", note


def ops_check_transition(identifier: str, to_status: str, note: str = "") -> dict:
    """READ-ONLY preview of the todo_0718 transition policy (todo_1392 — Tiller's UAI app pre-flight).

    Reports what `enforce_transition` WOULD decide for `identifier`'s current status → `to_status`, WITHOUT
    performing the move, appending history, or logging. Reuses the SAME check_transition + history-derived
    Blocked-prior + separation-of-duties rules, so the app's dialog cannot drift from the live gate (one
    policy source). It is a preview of the POLICY verdict and is INDEPENDENT of TODO_0718_ENFORCE, so the UI
    shows consistent guidance before enforcement is switched on. Fail-open like the gate: an unreadable
    history/actor never turns into a hard refuse.

    Returns {success, todo_id, from_status, to_status, allowed, needs_note, would_refuse_reason,
    override_would_be_required}. `allowed` = passes with the given note; `needs_note` = the EDGE requires a
    note (fails empty, passes with one); `override_would_be_required` = not allowed and no note can fix it
    (terminal / not-allowed / Blocked-target / separation-of-duties).
    """
    try:
        resolved = resolve_status(to_status)
    except ValueError as e:
        return {"success": False, "error": str(e), "argument_error": True}
    global _LOG_CAPTURE
    try:
        todos = load_todos()
        refs = build_reference_map(todos)
        target = resolve_target(identifier, todos, refs)
        todo = todos.get(target)
        if not todo:
            return {"success": False, "error": f"Not found: {identifier}"}
        from_status = todo.status

        damage = _damage_refusal(todo.path, "assigned.yml", REVIEWER_FILE)   # todo_1677: the gate refuses this too
        if damage:
            return {"success": True, "todo_id": target.name, "from_status": from_status, "to_status": resolved,
                    "allowed": False, "needs_note": False, "would_refuse_reason": damage,
                    "override_would_be_required": False}

        # todo_1392: a READ-ONLY preview must write NOTHING, even when a degraded history.log would normally
        # be recorded. The history reads below (_prior_status_before_blocked, the SoD actor lookup) go through
        # read_history, which logs HISTORY-ERROR on a corrupt/unreadable file. Capture those diagnostics into
        # a list instead of writing the warn log, and surface them in the result — enforcement keeps its own
        # on-disk diagnostics (the flag is only set here). Restored in finally so nothing leaks to other calls.
        captured: list = []
        _LOG_CAPTURE = captured
        try:
            # Blocked-prior + separation-of-duties read history; fail-open (same as enforce_transition) — a
            # read failure must not turn into a refusal in this PREVIEW.
            prior = None
            if from_status == "Blocked":
                try:
                    prior = _prior_status_before_blocked(todo.path)
                except Exception:
                    prior = None

            ok_given, reason_given = check_transition(from_status, resolved, note=note, prior_status=prior)
            ok_empty, _ = check_transition(from_status, resolved, note="", prior_status=prior)
            ok_noted, _ = check_transition(from_status, resolved, note="preview", prior_status=prior)

            # Separation of duties is note-independent; skipped for the always-allowed targets (as the gate
            # does). Actor = the calling session — the identity that would actually perform the move.
            sod_ok, sod_reason = True, ""
            if resolved not in _ALWAYS_ALLOWED_TO:
                try:
                    sod_ok, sod_reason = _check_separation_of_duties(
                        todo.path, from_status, resolved, current_session())
                except Exception:
                    sod_ok, sod_reason = True, ""      # fail-open: unreadable history/actor ⇒ don't refuse
        finally:
            _LOG_CAPTURE = None

        allowed = bool(ok_given and sod_ok)
        would_refuse_reason = None
        if not allowed:
            would_refuse_reason = reason_given if not ok_given else sod_reason
        needs_note = bool((not ok_empty) and ok_noted and sod_ok)
        override_would_be_required = bool((not allowed) and ((not sod_ok) or (not ok_noted)))

        result = {
            "success": True,
            "todo_id": target.name,
            "from_status": from_status,
            "to_status": resolved,
            "allowed": allowed,
            "needs_note": needs_note,
            "would_refuse_reason": would_refuse_reason,
            "override_would_be_required": override_would_be_required,
        }
        # Report (not log) any degraded-history/gate diagnostic the preview hit, so a corrupt history.log is
        # visible in the result without the read-only verb writing to disk (todo_1392).
        hist_errs = [f"{kind}: {what}" for kind, _name, what in captured if kind != "WOULD-REFUSE"]
        if hist_errs:
            result["history_error"] = "; ".join(hist_errs)
        skipped = _skipped_check_note(todo.path, from_status, resolved)
        if skipped:
            result["warning"] = skipped
        return result
    except (ValueError, OSError) as e:
        return {"success": False, "error": str(e)}


# A todo title is a short one-line handle, not a place to dump a paragraph.
# Some agents pass multi-sentence "names"; cap the title (and the derived
# directory slug + display heading) to a sane length. The full original text is
# never lost — it is preserved in the Description (rich) / below the summary
# line (lightweight) by the create ops.
MAX_TITLE_LEN = 80


def _cap_title(name: str) -> tuple[str, bool]:
    """Normalize whitespace and cap a todo title to MAX_TITLE_LEN characters.

    Returns (capped_title, was_truncated). Collapses any internal newlines/runs
    of whitespace to single spaces (a title is one line) and, when over the
    limit, backs off to the last word/underscore boundary so a token isn't split
    mid-way (unless that would gut the title to less than half the budget).
    """
    t = " ".join(str(name).split())
    if len(t) <= MAX_TITLE_LEN:
        return t, False
    cut = t[:MAX_TITLE_LEN]
    boundary = max(cut.rfind(" "), cut.rfind("_"))
    if boundary >= MAX_TITLE_LEN // 2:
        cut = cut[:boundary]
    return cut.rstrip(" _"), True


def _set_title_heading(content: str, title: str) -> str:
    """Return notes content whose first `# ` heading is `title`, verbatim.

    The title lives ONLY in that heading (extract_notes_metadata); without one the
    reader falls back to the directory name, i.e. the slug, which has lost every
    character outside [a-z0-9_] and all case (todo_1450). So the heading is
    inserted at the top when absent rather than silently skipped. The replacement
    is a function so backslashes in the title are not read as regex escapes.
    """
    if re.search(r'^# .+$', content, flags=re.MULTILINE):
        return re.sub(r'^# .+$', lambda _m: f'# {title}', content, count=1, flags=re.MULTILINE)
    return f"# {title}\n\n{content.lstrip(chr(10))}"



# ── todo_1680 Part A, now on lib_id_alloc (todo_1693) ─────────────────────────────────────
# The todo number lock and scan live in ai_general/scripts/utils/lib_id_alloc.py, the one
# allocator for sequential IDs. It uses the same lock file as Part A (<todos root>/.todo_id.lock),
# so an older todo_mgr and this one still exclude each other. The lock is re-entrant per thread.
# A missing library refuses to create or move: there is no unlocked fallback. Approved under
# PianoMan's file-lock approval (todo_1676); design reviewed by Throughline (todo_1693).
_TODO_ID_LOCK_TIMEOUT_S = 10.0
_ID_ALLOC = None


def _id_alloc():
    """lib_id_alloc, loaded by path from the AI_ROOT install (todo_mgr lives in another repo)."""
    global _ID_ALLOC
    if _ID_ALLOC is None:
        import importlib.util
        path = _AI_ROOT / "ai_general" / "scripts" / "utils" / "lib_id_alloc.py"
        if not path.is_file():
            raise RuntimeError(f"the ID allocator library is missing at {path}; "
                               "nothing was created or moved (todo_1693)")
        # A private module name, so another module called lib_id_alloc can never stand in for it.
        # Registered only while it loads (dataclasses look the module up) and kept only if it
        # loaded completely (Throughline F1).
        name = "_todo_mgr_lib_id_alloc"
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        _ID_ALLOC = mod
    return _ID_ALLOC


def _todo_id_type():
    """todo_NNNN_*: folders only, the whole tree (completed/ and trash/ included), todo_1447 boundaries."""
    return _id_alloc().IdType(name="todo", prefix="todo_",
                              include=lambda item, root: _in_todo_hierarchy(item, root))


class TodoRootRefused(ValueError):
    """A write was asked for in a folder that isn't part of a todo tree's numbering (todo_1921)."""


def _tree_member(folder: Path, root: Path) -> bool:
    """True when `folder` may hold new todos numbered in `root`: the root itself, a container
    (completed/, trash/) directly under it, or a todo directory inside its todo_1447 hierarchy."""
    folder = Path(folder).resolve()
    if folder == root:
        return True
    try:
        rel = folder.relative_to(root)
    except ValueError:
        return False
    if len(rel.parts) == 1 and rel.parts[0] in _TODO_CONTAINERS:
        return True
    return _is_todo_dir(folder) and _in_todo_hierarchy(folder, root)


def _numbering_root(cur: "Path | None" = None) -> Path:
    """The tree whose numbers a write must not reuse, and whose lock it takes (todo_1921).

    Todo numbers are unique across a whole tree. --root may name a folder inside the default tree:
    a todo (such as todo_0587_uai_app) or completed/ or trash/ numbers and locks against the default
    tree, so it can't reuse a number from elsewhere (it reused todo_1896). Any other folder inside the
    default tree (data/, review_*/) is outside the todo_1447 hierarchy and is refused before any lock
    or write. A root outside the default tree is its own store, exactly as given: nothing is inferred
    from folder names or notes.md above it. To work in a separate tree, set TODO_ROOT to that tree
    and use --root for a todo inside it."""
    cur = cur or CURRENT_ROOT
    if cur == DEFAULT_ROOT or DEFAULT_ROOT not in cur.parents:
        return cur
    if _tree_member(cur, DEFAULT_ROOT):
        return DEFAULT_ROOT
    raise TodoRootRefused(
        f"--root {cur} is inside the todo tree {DEFAULT_ROOT} but is not a todo, completed/ or "
        f"trash/; nothing was created or moved (todo_1921)")


@contextlib.contextmanager
def _todo_id_lock(root: "Path | None" = None):
    """Exclusive todo-number lock; raises a RuntimeError (IdLockBusy) after the timeout."""
    with _id_alloc().id_lock(_todo_id_type(), _numbering_root(root), timeout=_TODO_ID_LOCK_TIMEOUT_S):
        yield


def _locked_move(src, dst) -> None:
    with _todo_id_lock():
        shutil.move(str(src), str(dst))


def _locked_create(impl, name: str, parent_dir: Path, *args):
    """Run a create path under the lock; remove only what it made for its number if it fails."""
    root = _numbering_root()
    if not _tree_member(parent_dir, root):
        raise TodoRootRefused(f"{parent_dir} is not a todo folder in {root}; nothing was created (todo_1921)")
    return _id_alloc().allocate(_todo_id_type(), root,
                                lambda _n: impl(name, parent_dir, *args),
                                where=parent_dir, timeout=_TODO_ID_LOCK_TIMEOUT_S)

def create_lightweight_todo(name: str, parent_dir: Path, summary: str) -> Path:
    """Locked wrapper (todo_1680): number scan through the folder's creation, one lock."""
    return _locked_create(_create_lightweight_todo_unlocked, name, parent_dir, summary)


def _create_lightweight_todo_unlocked(name: str, parent_dir: Path, summary: str) -> Path:
    """Create a minimal todo dir: summary + Triaging.status. No notes.md/data/.

    Mirrors create_todo_from_template's numbering/slug rules so lightweight and
    rich todos share one numbering space.
    """
    num = get_next_todo_number()
    capped_title, truncated = _cap_title(name)
    slug = re.sub(r'_+', '_', re.sub(r'[^a-z0-9_]+', '_', capped_title.lower())).strip('_')
    if not slug:
        raise ValueError("Invalid todo name - no valid characters")
    prefix = f"todo_{num:04d}_"
    max_slug_len = 255 - len(prefix)
    if len(slug) > max_slug_len:
        slug = slug[:max_slug_len].rstrip('_')
    target_dir = parent_dir / f"{prefix}{slug}"
    if target_dir.exists():
        raise ValueError(f"Directory already exists: {target_dir}")
    target_dir.mkdir(parents=True)
    # The summary's FIRST line is the todo's title, so it must be the capped
    # form. When no explicit summary is given and the name was too long, keep the
    # full original text on a following line so nothing is lost.
    if summary:
        body = summary.strip()
    elif truncated:
        body = capped_title + "\n\n" + " ".join(name.split())
    else:
        body = capped_title  # verbatim — underscores are part of the title (todo_1450)
    (target_dir / "summary").write_text(body + "\n")
    (target_dir / "Triaging.status").touch()
    return target_dir


def ops_create_light(
    name: str,
    summary: str = "",
    status: str = "triaging",
    source: str = "agent",
    created_by: str = "",
) -> dict:
    """Create a lightweight todo (summary + status + origin.yml). Returns dict."""
    if not name or not name.strip():
        return {"success": False, "error": "Name required", "argument_error": True}
    # Validate the status BEFORE the filesystem mutation below, and classify it,
    # so both modes agree and a rejected create leaves nothing behind.
    # (todo_0740 review 4)
    try:
        resolve_status(status)
    except ValueError as e:
        return {"success": False, "error": str(e), "argument_error": True}
    try:
        resolved = resolve_status(status)
        new_path = create_lightweight_todo(name, CURRENT_ROOT, summary)
        if resolved != "Triaging":
            run_script("set_status", resolved.lower(), str(new_path), quiet=True)
        init_origin(new_path, created_by=created_by, source=source)
        append_history(new_path, resolved,
                       session=created_by or current_session(),
                       note=f"created via {source}")

        todos = load_todos()
        refs = build_reference_map(todos)
        inverse_ref = {p: r for r, p in refs.items()}
        todo = todos.get(new_path)
        return {
            "success": True,
            "todo": todo_to_dict(todo, inverse_ref.get(new_path, "")) if todo else {},
            "message": f"Created (lightweight): {new_path.name}",
            "origin": read_origin(new_path),
        }
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        return {"success": False, "error": str(e)}


def ops_history(identifier: str) -> dict:
    """Return the parsed history.log for a todo."""
    todos = load_todos(include_completed=True)
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    return {"success": True, "todo_id": path.name, "history": read_history(path)}


# === A todo's commits, by commit ID (todo_1665) ===
#
# Two sources, both exact:
#   label     a commit on the published branch whose message has a "Todo: todo_NNNN" line naming this todo
#   recorded  a "commit" line in history.log: "<repo name> <full commit ID>"
# Nothing is inferred from dates or files. Old commits show through their label, so no history needed editing.
#
# Published means: on this machine's copy of origin/main, as of its last fetch or push. Git Guardian also makes local
# commits that are held back and never pushed; they name their todo too, so labels are read from there only.

_PUBLISHED = "refs/remotes/origin/main"


def _commit_repos() -> dict[str, Path]:
    """The repos searched. The name goes into history lines and never changes; the folder may."""
    return {"ai_root": _AI_ROOT, **{n: _AI_ROOT / n for n in ("ai_general", "ai_comms", "ai_memories", "transcript-adapters")},
            "bin_python": Path.home() / "bin" / "all_languages" / "python"}


# One label line: only todo ids after "Todo:" or "Todos:", with or without the folder's words, separated by commas or spaces. Git's own
# trailer parser isn't used: it misses the line when a blank line follows it (162 commits in ai_general on 2026-12-24).
_TODO_ID = r"todo_\d+(?:_[A-Za-z0-9_-]*)?(?![A-Za-z0-9])"
_TODO_LABEL_RE = re.compile(rf"^Todos?:[ \t]*((?:{_TODO_ID}[ \t]*[,;]?[ \t]*)+)", re.MULTILINE)
_COMMIT_NOTE_RE = re.compile(r"(\S+) ([0-9a-f]{40})")


class CommitReadError(Exception):
    """A repo could not be read. Never the same thing as "no commits". `code` is git's exit code, if it ran."""
    code: "int | None" = None


def _git_read(repo: Path, *args: str) -> str:
    """Run one read-only git command in exactly this repo."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}   # an inherited GIT_DIR would redirect it
    if not (repo / ".git").exists():                                         # git would climb to a parent repo
        raise CommitReadError("not a git repo here")
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], capture_output=True, env=env, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CommitReadError(f"git did not run: {type(e).__name__}") from None
    if r.returncode:
        error = CommitReadError((r.stderr.decode("utf-8", "replace").strip() or f"git exit {r.returncode}")[:200])
        error.code = r.returncode
        raise error
    return r.stdout.decode("utf-8", "replace")


def _is_published(repo: Path, sha: str) -> "bool | None":
    """Ask git whether the commit is on the published branch. None if git can't say, for example because it lacks the commit."""
    try:
        _git_read(repo, "merge-base", "--is-ancestor", sha, _PUBLISHED)
        return True
    except CommitReadError as e:
        return False if e.code == 1 else None


def _todo_labels(message: str) -> list[int]:
    """The todo numbers a commit message names in its Todo: lines, in order, once each."""
    found = [int(n) for line in _TODO_LABEL_RE.findall(message) for n in re.findall(r"(?:^|[\s,;])todo_(\d+)", line)]
    return list(dict.fromkeys(found))


# Each commit: ID, date, subject, whole message, then git's list of changed entries (--raw), which starts with ":<modes>".
_COMMIT_FORMAT = ("--raw", "--no-renames", "--format=%x1e%H%x1f%cI%x1f%s%x1f%B%x1f")
_POINTER_CHANGE_RE = re.compile(r":(?:160000 160000|000000 160000|160000 000000) ")


def _parse_commits(text: str) -> list[dict]:
    out = []
    for raw in text.split("\x1e"):
        parts = raw.split("\x1f")
        if len(parts) == 5:
            changes = [x for x in parts[4].splitlines() if x.startswith(":")]
            # A commit that only moves submodule pointers follows the todo's work and isn't part of it (design r2).
            pointer = bool(changes) and all(_POINTER_CHANGE_RE.match(x) for x in changes)
            out.append({"sha": parts[0], "ts": parts[1], "subject": parts[2], "message": parts[3], "pointer": pointer})
    return out


def _todo_number(todo_dir: Path) -> "int | None":
    m = re.match(r"todo_(\d+)(?:_|$)", todo_dir.name)
    return int(m.group(1)) if m else None


def _recorded_commits(todo_dir: Path) -> set[tuple[str, str]]:
    """{(repo name, commit ID)} from this todo's commit lines."""
    notes = (_COMMIT_NOTE_RE.fullmatch(e["note"]) for e in read_history(todo_dir) if e["status"] == "commit")
    return {(m.group(1), m.group(2)) for m in notes if m}


def ops_commits(identifier: str) -> dict:
    """The todo's commits, oldest first: {repo, sha, ts, subject, source, published, also}.

    source is "recorded" or "label" (see above). published is True or False, or None if it couldn't be checked. ts and
    subject are None if git doesn't have the commit. `searched` names the repos that were read and `unread` the others,
    with the reason; `complete` is False if there are any, or if history.log is damaged (todo_1677), so a short list is
    never mistaken for the whole one. `also` holds the other todo numbers a commit is labelled for. `folders` says where each
    repo in `searched` is on this machine, so that a caller who asks git for more needs no list of its own (todo_1444).
    `same_number` names other todos with this number: a label can't tell them apart, so its commits show on each.
    """
    todos = load_todos(include_completed=True)
    try:
        path = resolve_target(identifier, todos, build_reference_map(todos))
    except ValueError as e:
        return {"success": False, "error": str(e)}
    number, recorded, repos = _todo_number(path), _recorded_commits(path), _commit_repos()
    commits, searched, unread = [], [], []
    unusable = sum(e["status"] == "commit" and not _COMMIT_NOTE_RE.fullmatch(e["note"]) for e in read_history(path))
    if unusable:
        unread.append({"repo": "history.log", "error": f"{unusable} commit line(s) without a repo name and full commit ID"})
    for name in [*repos, *sorted({r for r, _ in recorded} - set(repos))]:
        mine = {sha for r, sha in recorded if r == name}
        found: dict[str, dict] = {}
        try:
            if name not in repos:
                raise CommitReadError("not a repo this command knows")
            if not _git_read(repos[name], "for-each-ref", _PUBLISHED):
                raise CommitReadError("it has no published branch (origin/main)")
            if number is not None:
                text = _git_read(repos[name], "log", _PUBLISHED, "--basic-regexp", f"--grep=^Todos*:.*todo_0*{number}", *_COMMIT_FORMAT)
                found = {x["sha"]: {**x, "published": True} for x in _parse_commits(text)
                         if number in _todo_labels(x["message"]) and not x["pointer"]}
            for sha in mine - set(found):
                try:
                    kept = _parse_commits(_git_read(repos[name], "show", *_COMMIT_FORMAT, sha))[0]
                except (CommitReadError, IndexError):
                    kept = {}                                                         # git no longer has it
                found[sha] = {**kept, "published": _is_published(repos[name], sha)}
            searched.append(name)
        except CommitReadError as e:
            unread.append({"repo": name, "error": str(e)})
            found = {sha: {} for sha in mine}
        commits += [{"repo": name, "sha": sha, "ts": x.get("ts"), "subject": x.get("subject"),
                     "source": "recorded" if sha in mine else "label", "published": x.get("published"),
                     "also": [n for n in _todo_labels(x.get("message") or "") if n != number]} for sha, x in found.items()]
    commits.sort(key=lambda x: (datetime.fromisoformat(x["ts"]).timestamp() if x["ts"] else float("inf"), x["repo"], x["sha"]))
    same = sorted(p.name for p in todos if p != path and number is not None and _todo_number(p) == number)
    return {"success": True, "todo_id": path.name, "complete": not unread and _file_error(path, "history.log") is None,
            "commits": commits, "searched": searched, "unread": unread, "same_number": same,
            "folders": {name: str(repos[name]) for name in searched}}


def _comment_recipients(todo, commenter: str) -> list[str]:
    """Assignee URIs that should hear about a new comment, minus the commenter.

    Someone does not need to be told about their own comment, and the actor may
    be either a tracking id or a display name (the UAI app sets TODO_ACTOR, e.g.
    PianoMan), so compare against both forms.
    """
    actor_ids = _identity_aliases(commenter)
    out: list[str] = []
    for raw in (getattr(todo, "assigned", None) or []):
        uri = str(raw).strip()
        if not uri:
            continue
        if actor_ids & _identity_aliases(uri):
            continue        # the commenter — do not notify someone of their own comment
        out.append(uri)
    return out


def _identity_aliases(value: str) -> set[str]:
    """Every form one identity is written in, lowercased, for comparison.

    Self-exclusion must bind to CANONICAL identity, not a raw URI tail. Real
    assigned.yml holds `uai://session/<tracking_id>`, so comparing the tail to a
    display name never matched: commenting as Fathom on a todo assigned to
    Fathom's own tracking id notified Fathom. Equally `PianoMan` never matched
    `uai://user/piano_man`. So resolve a session id to its display name (and the
    reverse) and compare the whole alias set. (todo_0738, review 4)
    """
    v = str(value or "").strip()
    if not v:
        return set()
    aliases = {v.lower()}
    tail = v.rsplit("/", 1)[-1].strip() if v.startswith("uai://") else v
    if tail:
        aliases.add(tail.lower())
        # A display name may be written PianoMan / piano_man / Piano Man.
        aliases.add(tail.lower().replace(" ", "_"))
        # CamelCase -> snake_case. Registered user ids are snake ('piano_man')
        # while the actor arrives as a display name ('PianoMan'), and lowercasing
        # alone gives 'pianoman', which matches neither. Without this, commenting
        # on a todo assigned to uai://user/piano_man notified the commenter about
        # their own comment.
        #
        # This mapping was originally added for SENDER minting, and I deleted it
        # along with that vulnerability — but comparison and authentication are
        # different concerns and only one of them was unsafe. It is used here for
        # read-only comparison and is NEVER fed into AI_TRACKING_ID: _notify_env
        # takes a fixed service identity and ignores the actor entirely.
        # (todo_0799, review 3)
        aliases.add(_snake(tail))
    for a in list(aliases):
        for other in _session_identity_aliases(a):
            aliases.add(other.lower())
    return aliases


# The sanctioned service identity these notifications are sent as. A system
# identity is accepted by comms without a live session (lib_identity_resolve:
# _is_system_identity) and — crucially — it can never be mistaken for a person.
NOTIFY_SENDER = "system:todo-comment"


def _notify_env(actor: str) -> dict:
    """Environment for the notify subprocess. NEVER derived from the actor.

    An earlier version resolved the actor label into the child's trusted
    AI_TRACKING_ID so the app could authenticate as PianoMan. That was an
    IMPERSONATION VECTOR, not authentication: `session`/TODO_ACTOR is a string the
    caller asserts, so anyone able to run todo_mgr could set TODO_ACTOR=PianoMan
    and have comms accept the message as the registered user. Looking a name up
    in the registry proves the name EXISTS; it proves nothing about whether this
    caller is allowed to speak as it. My own "app-shaped verification" was the
    reproduction of the exploit. (todo_0738, review 2 — caught by Git Guardian.)

    So the sender is a fixed service identity that cannot be steered by any
    caller-supplied value, and the commenter is carried as ATTRIBUTION only, in
    the subject and body. A real session that already owns this process keeps its
    own authenticated identity — that one was never self-asserted.
    """
    env = dict(os.environ)
    if env.get("AI_TRACKING_ID", "").strip():
        return env          # a genuine session credential, not a caller's claim
    env["AI_TRACKING_ID"] = NOTIFY_SENDER
    return env


def _snake(name: str) -> str:
    """PianoMan -> piano_man. COMPARISON ONLY — never a credential.

    Registered user ids are snake_case; display names are CamelCase. Used solely
    by _identity_aliases to decide whether two labels are the same person. It
    must never reach _notify_env: deriving a trusted sender from a caller-supplied
    label is the impersonation vector that was removed. (todo_0799)
    """
    out = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(name or "").strip())
    return out.lower().replace(" ", "_").replace("-", "_")


_IDENTITY_ALIAS_CACHE: dict[str, list[str]] = {}
# todo_1757: identities whose lookup FAILED (not "found no other names"), with the reason, so a
# failure is reported where the comment's outcome is instead of passing for an empty answer.
_IDENTITY_LOOKUP_FAILED: dict[str, str] = {}


_IDENTITY_STORE_WARNED = False


def _warn_once_identity_store_missing(candidates) -> None:
    """Say so ONCE when the identity store cannot be found.

    Returning [] was indistinguishable from "this identity genuinely has no other
    names". A guard that CANNOT RESOLVE must not look like a guard that found
    nothing to exclude. (todo_1111)
    """
    global _IDENTITY_STORE_WARNED
    if _IDENTITY_STORE_WARNED:
        return
    _IDENTITY_STORE_WARNED = True
    print("todo_mgr: identity store not found at any of {} — self-notification "
          "exclusion is DEGRADED".format([str(c) for c in candidates]), file=sys.stderr)


def _session_identity_aliases(ident: str) -> list[str]:
    """A session's other names: tracking id <-> display name. Never raises.

    Asks the AUTHORITATIVE store (session_registry.py, the same seam the comms
    identity resolver uses) rather than reading a file directly. Re-deriving
    identity here would be a second copy of that boundary, and a second copy
    reproduces the original's blind spots instead of testing them. Cached per
    process because a comment resolves the same actor for every assignee.
    """
    key = (ident or "").strip().lower()
    if not key:
        return []
    if key in _IDENTITY_ALIAS_CACHE:
        return _IDENTITY_ALIAS_CACHE[key]
    out: list[str] = []
    # session_store.py was RENAMED to session_registry.py in 85ce11973. This path
    # stopped existing, store.exists() went False, and resolution silently returned []
    # — so self-exclusion compared a display name against a raw tracking id, never
    # matched, and a session was notified of its OWN comments at prompt urgency.
    # MEASURED: 4 self-notifications in one afternoon, 1:1 with comments written.
    #
    # THE SAME RENAME BROKE getSession IN THE APP (todo_0928), where a swallowed ENOENT
    # reported as "Session not found" and cost a morning of debugging. One rename, two
    # subsystems, both failing SILENTLY because both treated "file absent" as "nothing
    # to say" rather than "I cannot answer".
    #
    # Both names are tried, and a total miss is now LOUD. (todo_1111)
    _candidates = [
        _AI_ROOT / "ai_general" / "scripts" / "session_mgmt" / "session_registry.py",
        _AI_ROOT / "ai_general" / "scripts" / "session_mgmt" / "session_store.py",
    ]
    store = next((c for c in _candidates if c.exists()), _candidates[0])
    if not store.exists():
        _warn_once_identity_store_missing(_candidates)
    # todo_1757: every way the lookup can fail is now said out loud and kept apart from "no
    # other names". A non-zero exit, a timeout or unreadable output used to return [] silently,
    # and a display-name commenter then failed to match their own tracking id.
    failure = ""
    try:
        if not store.exists():
            failure = "identity store not found"
        else:
            proc = subprocess.run(
                [sys.executable, str(store), "search", ident, "--json"],
                capture_output=True, text=True, timeout=15,
            )
            if proc.returncode != 0:
                failure = f"identity lookup exited {proc.returncode}"
            else:
                # `search --json` answers with a list of session rows; [] is a real "none". A
                # blank reply, null, an object, a string or a non-row item is not an answer,
                # and used to pass for [] (Quire, r1 review). The reply text is not quoted.
                try:
                    rows = json.loads(proc.stdout) if proc.stdout.strip() else None
                except ValueError:
                    rows = None
                if not isinstance(rows, list) or not all(_is_session_row(r) for r in rows):
                    failure = "identity lookup gave an unreadable reply"
                    rows = []
                for rec in rows:
                    tid = rec["tracking_id"].strip()
                    name = (rec.get("display_name") or rec.get("name") or "").strip()
                    if key in (tid.lower(), name.lower()):
                        out.extend([x for x in (tid, name) if x])
    except Exception as e:  # noqa: BLE001 - identity lookup must never break commenting
        out = []
        failure = f"identity lookup failed: {type(e).__name__}: {e}"[:200]
    if failure:
        if key not in _IDENTITY_LOOKUP_FAILED:
            print(f"todo_mgr: {failure} for {ident!r} - self-notification exclusion is DEGRADED",
                  file=sys.stderr)
        _IDENTITY_LOOKUP_FAILED[key] = failure
    # A failure is cached for this run too, so one name is looked up at most once per run
    # (a hung store costs one timeout per distinct name, never a repeat of the same name);
    # _IDENTITY_LOOKUP_FAILED keeps it from reading as an answer.
    _IDENTITY_ALIAS_CACHE[key] = out
    return out


def _is_session_row(row) -> bool:
    """A registry `search --json` row this code can use: a non-empty string tracking_id, and
    display_name / name, when present, a string or null. Anything else (an empty object, an error
    object, a number where a name belongs) is not a session row, and the whole reply is rejected
    rather than coerced with str() (Quire, r2 review)."""
    if not isinstance(row, dict):
        return False
    tid = row.get("tracking_id")
    if not isinstance(tid, str) or not tid.strip():
        return False
    return all(row.get(k) is None or isinstance(row.get(k), str) for k in ("display_name", "name"))


def _self_exclusion_problem(commenter: str, recipients: list[str]) -> str:
    """Why the commenter could not be reliably told apart from these recipients, or "".

    todo_1757 (Quire's caveats on todo_1108). Any of these means a recipient who IS the commenter
    may be notified of their own comment: the commenter is unidentified, a lookup of the
    commenter's names failed, or a lookup of a remaining recipient's names failed, so that
    comparison was never really made. Every recipient is still notified rather than dropped: a
    lost notification is the worse failure (todo_0738). This only makes the gap visible.
    """
    actor = (commenter or "").strip()
    if not actor or actor.lower() == "unknown":
        return "the commenter is unidentified, so they cannot be told apart from an assignee"

    def failures(value):
        return sorted({why for a in _identity_aliases(value)
                       for why in [_IDENTITY_LOOKUP_FAILED.get(a, "")] if why})

    parts = []
    mine = failures(actor)
    if mine:
        parts.append(f"looking up the commenter's other names failed ({'; '.join(mine)})")
    for uri in recipients:
        theirs = failures(uri)
        if theirs:
            parts.append(f"looking up {uri}'s other names failed ({'; '.join(theirs)})")
    return "; ".join(parts)


def _notify_root_ok() -> tuple[bool, str]:
    """Whether this run's todo store is the canonical one, so notifications may leave.

    todo_0798: a test fixture root sent 20 real prompt-urgency messages into a live
    session's inbox in 26 minutes. The DATA isolation was correct — TODO_ROOT and
    --root both redirected every read and write into the fixture. Nothing isolated
    the SIDE EFFECT: _notify_comment resolves the messaging CLI from _AI_ROOT, which
    is independent of the todo root, so a comment written into /tmp notified a real
    person. The recipient could not filter it: the sender identity varied and the
    body was indistinguishable from real traffic, so their only defence was muting
    the entire fleet.

    Keyed on CURRENT_ROOT — the root this run is ACTUALLY using, after both the
    import-time environment selection and any --root / REPL override. Keying on the
    TODO_ROOT environment variable alone would have missed the observed harness
    path, which used --root.

    Compared against _canonical_todo_root(), the single definition that also
    produces _FALLBACK_ROOT at import, rather than
    a second spelling of the same path that could drift from it. NOT against
    DEFAULT_ROOT: an environment override makes DEFAULT_ROOT the fixture itself, so
    the fixture would become its own authority and the defect would reopen.

    This is an accidental-side-effect policy, not an authentication boundary — code
    that can run arbitrary Python can invoke comms directly. It stops a test from
    waking a colleague, which is what actually happened.
    """
    try:
        root = Path(CURRENT_ROOT).resolve()
        real = _canonical_todo_root().resolve()
    except OSError as e:
        return False, f"could not resolve the todo root: {e}"
    if root == real or real in root.parents:
        return True, ""
    return False, f"todo root {root} is outside the canonical store {real}"


# ── todo_1682: the shared notifier ─────────────────────────────────────────────────────────
# Comment notifications go through ai_general/scripts/messages/lib_notify_recipients.py, the one
# notifier that sends stored mail with a prompt nudge and reports one outcome per recipient. It
# is loaded by path, like lib_id_alloc (todo_1693), because todo_mgr lives in another repo.
_NOTIFIER: dict = {}


def _notifier():
    """lib_notify_recipients, loaded by path from the AI_ROOT install (todo_1682).

    Cached per path, so a caller that moves _AI_ROOT loads from the new place. A missing
    library raises; _notify_comment reports that against every recipient."""
    path = _AI_ROOT / "ai_general" / "scripts" / "messages" / "lib_notify_recipients.py"
    key = str(path)
    if key not in _NOTIFIER:
        import importlib.util
        if not path.is_file():
            raise RuntimeError(f"the notifier library was not found at {path}; "
                               "nobody was notified (todo_1682)")
        # A private module name, so another module called lib_notify_recipients can never
        # stand in for it. Registered only while it loads, kept only if it loaded completely.
        name = "_todo_mgr_lib_notify_recipients"
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.modules.pop(name, None)
        _NOTIFIER[key] = mod
    return _NOTIFIER[key]


def _notify_comment(todo_id: str, recipients: list[str], text: str,
                    commenter: str, comment_id: str, deadline: "float | None" = None) -> dict:
    """Tell each assignee a comment landed on their todo. Never raises.

    todo_0738: comments notified nobody, so PianoMan used them to REJECT work and
    the assignee never learned — items sat at In_Progress looking healthy for
    eight days. Sent at `prompt` urgency because a rejection the owner does not
    see is the whole defect.

    Sent through the shared notifier, lib_notify_recipients (todo_1682): stored mail
    with a prompt nudge, one outcome per recipient. A missing library degrades to
    "not notified" — REPORTED, never silent, because a notification that quietly
    fails is the bug we are fixing.
    """
    # `unconfirmed`: the send was still running when it was cut off, or never
    # started because the overall bound ran out. Its message may well have been
    # written, so it is neither "sent" nor "failed" (todo_1631 D1.4).
    outcome: dict = {"recipients": list(recipients), "sent": [], "failed": [],
                     "unconfirmed": []}
    if not recipients:
        return outcome
    # A fixture store must not be able to message live sessions (todo_0798).
    # REPORTED per recipient, never silent: the comment is already written, and
    # "saved but nobody told" is exactly the contract todo_0738 established.
    root_ok, why = _notify_root_ok()
    if not root_ok:
        outcome["failed"] = [{"to": r, "error": f"not notified: {why}"}
                             for r in recipients]
        return outcome
    who = commenter or "someone"
    body = (f"New comment on {todo_id} from {who}:\n\n{text}\n\n"
            f"(comment {comment_id} — read the full thread with: "
            f"todos-mgr history {todo_id})")
    try:
        notifier = _notifier()
        # The commenter is named in the SUBJECT and BODY, never as the sender: the
        # sender is the fixed service identity, or a real session's own id (_notify_env).
        rows = notifier.notify_recipients(
            recipients, f"Comment on {todo_id} from {who}", body, todo_id,
            _notify_env(who)["AI_TRACKING_ID"], deadline=deadline)
    except Exception as e:  # noqa: BLE001 - a failed notify must not lose the comment
        print(f"todo_mgr: comment {comment_id} on {todo_id}: nobody was notified: {e}",
              file=sys.stderr)
        outcome["failed"] = [{"to": r, "error": str(e)[:200]} for r in recipients]
        return outcome
    # The recorded format is unchanged: sent / failed / unconfirmed. Only `delivered`
    # (a nudge reached the recipient) counts as sent; mail that was stored but reached
    # nobody is still "not notified", with the shared notifier's outcome word in front.
    for row in rows:
        to, word, reason = row.get("recipient"), row.get("outcome"), row.get("reason") or ""
        if word == "delivered":
            outcome["sent"].append(to)
        elif word == "not_attempted":
            outcome["unconfirmed"].append({"to": to, "error": reason[:200]})
        elif word == "failed":
            outcome["failed"].append({"to": to, "error": reason[:200]})
        else:
            outcome["failed"].append({"to": to, "error": f"{word}: {reason}"[:200]})
    return outcome


def _parse_send_result(proc) -> tuple[bool, str]:
    """Did comms actually deliver to somebody? (ok, detail)

    Only CONCRETE delivery counts. A send to a team/project endpoint with zero
    live holders succeeds and delivers to no one, so claiming "notified" from a
    success flag tells the commenter a person was told when nobody was. Require
    at least one delivery entry that reports delivered. (todo_0738, review 3)
    """
    raw = (proc.stdout or "").strip()
    payload = None
    if raw:
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            payload = None
    if not isinstance(payload, dict):
        # No parseable answer — say what we saw rather than assume either way.
        detail = (raw or (proc.stderr or "").strip() or
                  f"no output (exit {proc.returncode})")
        return False, detail[:200]
    if payload.get("success") is False or payload.get("error"):
        err = str(payload.get("error") or "send reported failure")
        etype = payload.get("error_type")
        return False, (f"{etype}: {err}" if etype else err)[:200]
    deliveries = payload.get("delivery")
    if isinstance(deliveries, list):
        landed = [d for d in deliveries
                  if isinstance(d, dict) and d.get("delivered")]
        if not landed:
            return False, ("accepted but delivered to nobody "
                           "(no live recipient behind that endpoint)")
        return True, ""
    # Delivered-to-whom not reported: do not upgrade silence into a claim.
    return False, "send gave no delivery detail, so nobody can be confirmed notified"


_COMMENT_ID_RE = re.compile(r"^[0-9a-f]{8}$")
_COMMENT_PREFIX_RE = re.compile(r"^\[([0-9a-f]+)\|([^\]]*)\] ?(.*)$", re.S)
_NOTIFY_PREFIX_RE = re.compile(r"^\[([0-9a-f]+)\] (\{.*\})$", re.S)
# Per recipient, 30 s for the send, plus slack for start-up. Also the point after
# which a pending notification with no outcome reads "unconfirmed" (C2).
NOTIFY_SEND_TIMEOUT_S = 30
NOTIFY_BOUND_SLACK_S = 10


def _notify_bound_s(n_recipients: int) -> int:
    return n_recipients * NOTIFY_SEND_TIMEOUT_S + NOTIFY_BOUND_SLACK_S


def _parse_comment_note(note: str) -> "tuple[str, str, str] | None":
    """(comment_id, parent_id, text) from a comment line's note, or None."""
    m = _COMMENT_PREFIX_RE.match(note or "")
    return (m.group(1), m.group(2), m.group(3)) if m else None


def _notify_note(cid: str, record: dict) -> str:
    """One history line for a notify record: `[cid] {json}`.

    json.dumps escapes newlines, and an error string from stderr can contain them;
    collapse any that survive anyway so the record can never split (Relay, r2)."""
    return "[{}] {}".format(cid, " ".join(json.dumps(record, ensure_ascii=False).splitlines()))


def _notify_records(hist: list[dict], cid: str) -> list[dict]:
    """Every notify record for one comment, oldest first."""
    out = []
    for e in hist:
        if e.get("status") != "notify":
            continue
        m = _NOTIFY_PREFIX_RE.match(e.get("note") or "")
        if not m or m.group(1) != cid:
            continue
        try:
            rec = json.loads(m.group(2))
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def comment_notify_state(hist: list[dict], cid: str, now: "float | None" = None) -> dict:
    """Where one comment's notification stands: none | pending | done | unconfirmed.

    `unconfirmed` is a pending record whose bound has passed with no outcome: the
    notifier was killed or never ran. Without it, a dead child would leave
    "notifying..." showing for ever (Throughline C2, Relay M4)."""
    recs = _notify_records(hist, cid)
    done = [r for r in recs if r.get("state") == "done"]
    if done:
        return done[-1]
    pending = [r for r in recs if r.get("state") == "pending"]
    if not pending:
        return {"state": "none"}
    p = pending[-1]
    now = time.time() if now is None else now
    started = float(p.get("started_epoch") or 0)
    bound = int(p.get("bound_s") or 0)
    if started and now >= started + bound:
        return {**p, "state": "unconfirmed",
                "detail": f"no result after {bound} s"}
    return p


def _spawn_notify_child(todo_name: str, cid: str) -> None:
    """Start the detached notifier for one comment (todo_1631 D1.3).

    Its own session, stdin from /dev/null, every other fd closed, output to a log.
    The ENVIRONMENT is inherited on purpose: _notify_env keeps a real session's own
    AI_TRACKING_ID as the sender, and a cleared environment would change the sender
    or fail SenderUnresolved. --root is explicit because the fixture guard keys on
    CURRENT_ROOT, which --root sets without TODO_ROOT."""
    log_dir = _AI_ROOT / "ai_general" / "logs"
    out = (log_dir / "todo_mgr_notify.log").open("a") if log_dir.is_dir() else subprocess.DEVNULL
    env = dict(os.environ)
    pylib = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(x for x in (pylib, env.get("PYTHONPATH", "")) if x)
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--root", str(CURRENT_ROOT),
             "notify-comment", todo_name, cid],
            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            close_fds=True, start_new_session=True, env=env,
        )
    finally:
        if out is not subprocess.DEVNULL:
            out.close()


# Tests replace this; nothing in a test may spawn a real notifier (team Rule 11).
_SPAWN_NOTIFIER: Callable[[str, str], None] = _spawn_notify_child


def ops_comment(identifier: str, text: str, session: str = "",
                reply_to: str = "", comment_id: str = "", wait: bool = False) -> dict:
    """Append a free-text comment to a todo (optionally as a reply).

    Comments live in the append-only history.log under the pseudo-status
    'comment' (they never change the todo's real status), so read_history /
    ops_history surface them alongside the status trail. To support NESTED,
    repliable comment threads without breaking the 4-field log format, the note
    is prefixed with `[<comment_id>|<parent_id>] ` — parent_id empty for a
    top-level comment. Old comments with no prefix read as top-level. Line breaks
    and blank lines are kept (todo_1663): append_history escapes them so the entry
    stays one physical line (todo_0821). Only the ends are trimmed, and CRLF/CR
    become LF, BEFORE the duplicate-id comparison below, so a retry of the same
    multi-line comment still matches.

    `comment_id` (todo_1631) makes a retry safe: the same id with the same text,
    parent and author is a duplicate and appends nothing; the same id for a
    different comment is refused. The reply comes back once the comment is saved;
    the assignees are notified by a detached child, whose outcome is recorded as a
    `notify` history line. `wait=True` notifies before returning, as before.
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return {"success": False, "error": "empty comment"}
    comment_id = (comment_id or "").strip()
    if comment_id and not _COMMENT_ID_RE.match(comment_id):
        return {"success": False,
                "error": f"invalid comment id {comment_id!r}: expected 8 lowercase hex characters"}
    todos = load_todos(include_completed=True)
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    cid = comment_id or uuid.uuid4().hex[:8]
    parent = " ".join((reply_to or "").split())
    note = "[{}|{}] {}".format(cid, parent, text)
    actor = session or current_session()
    try:
        _require_readable(path, "history.log")     # the duplicate check below reads it (todo_1677)
    except TodoFileDamagedError as e:
        return {"success": False, "error": str(e)}
    # The duplicate lookup and the append hold the todo's existing notes lock
    # (todo_1631 C1, Keystone: no new lock), so two retries racing with the same
    # id cannot both append. This widens that lock's use to comment appends.
    with notes_lock(path):
        for e in read_history(path):
            if e.get("status") != "comment":
                continue
            parsed = _parse_comment_note(e.get("note", ""))
            if not parsed or parsed[0] != cid:
                continue
            if parsed[1] == parent and parsed[2] == text and e.get("session") == actor:
                return {"success": True, "todo_id": path.name, "comment_id": cid,
                        "duplicate": True,
                        "notify": comment_notify_state(read_history(path), cid)}
            return {"success": False,
                    "error": f"comment id {cid} is already used for a different comment on {path.name}"}
        append_history(path, "comment", session=actor, note=note)
    # Notify the assignee(s). Done HERE, in the single authoritative writer, so
    # the CLI, the workflow MCP and the UAI app all inherit it — a per-caller
    # hook is how half the callers end up silently not notifying (todo_0740's
    # lesson). The comment is already recorded above: a notification failure must
    # never lose the comment, only be reported. (todo_0738)
    recipients = _comment_recipients(todos.get(path), actor)
    degraded = _self_exclusion_problem(actor, recipients) if recipients else ""
    extra = {"self_exclusion_degraded": degraded} if degraded else {}
    if _file_error(path, "assigned.yml"):   # todo_1677: "no owners" would be untrue
        extra["owners_unreadable"] = "assigned.yml can't be read, so the owners are not known and nobody was told"
    root_ok, _why = _notify_root_ok()
    if wait or not recipients or not root_ok:
        notify = _notify_comment(path.name, recipients, text, actor, cid)
        if recipients:
            _record_notify(path, cid, {"state": "done", **notify})
        return {"success": True, "todo_id": path.name, "comment_id": cid, "notify": notify, **extra}
    # Answer now; the nudges take ~8 s per idle recipient, one after another
    # (todo_1631), which held this reply for 22-65 s and made the app kill a
    # comment it had already saved.
    pending = {"state": "pending", "recipients": recipients, "started_at": now_local_iso(),
               "started_epoch": time.time(), "bound_s": _notify_bound_s(len(recipients))}
    _record_notify(path, cid, pending)
    try:
        _SPAWN_NOTIFIER(path.name, cid)
    except Exception as e:  # noqa: BLE001 - a notifier that cannot start is reported, not raised
        notify = {"recipients": recipients, "sent": [], "unconfirmed": [],
                  "failed": [{"to": r, "error": f"notifier could not start: {e}"[:200]}
                             for r in recipients]}
        _record_notify(path, cid, {"state": "done", **notify})
        return {"success": True, "todo_id": path.name, "comment_id": cid, "notify": notify, **extra}
    return {"success": True, "todo_id": path.name, "comment_id": cid, "notify": pending, **extra}


def _record_notify(path: Path, cid: str, record: dict) -> None:
    """Append one notify record under the todo's notes lock."""
    with notes_lock(path):
        append_history(path, "notify", session=NOTIFY_SENDER, note=_notify_note(cid, record))


def ops_notify_comment(identifier: str, cid: str) -> dict:
    """The detached notifier's work for one comment (todo_1631 D1.3).

    Idempotent: a comment that already has a `done` record is left alone, so a
    duplicate comment or a re-spawn never notifies twice. The fixture guard is
    checked again here (by _notify_comment), not only by the parent."""
    if not _COMMENT_ID_RE.match(cid or ""):
        return {"success": False, "error": f"invalid comment id {cid!r}"}
    todos = load_todos(include_completed=True)
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    hist = read_history(path)
    if comment_notify_state(hist, cid).get("state") == "done":
        return {"success": True, "todo_id": path.name, "skipped": "already notified"}
    comment = next((e for e in hist if e.get("status") == "comment"
                    and (_parse_comment_note(e.get("note", "")) or ("",))[0] == cid), None)
    if comment is None:
        return {"success": False, "error": f"no comment {cid} on {path.name}"}
    text = _parse_comment_note(comment["note"])[2]
    pend = [r for r in _notify_records(hist, cid) if r.get("state") == "pending"]
    recipients = (pend[-1].get("recipients") if pend else None) or \
        _comment_recipients(todos.get(path), comment.get("session", ""))
    deadline = time.monotonic() + _notify_bound_s(len(recipients))
    notify = _notify_comment(path.name, recipients, text, comment.get("session", ""), cid,
                             deadline=deadline)
    with notes_lock(path):
        if comment_notify_state(read_history(path), cid).get("state") == "done":
            return {"success": True, "todo_id": path.name, "skipped": "already notified"}
        append_history(path, "notify", session=NOTIFY_SENDER,
                       note=_notify_note(cid, {"state": "done", **notify}))
    return {"success": True, "todo_id": path.name, "notify": notify}


# === Operations Layer ===
# Pure operations returning structured dicts. Used by cmd_*() and MCP server.


def ops_list(
    status: str | None = None,
    tag: str | None = None,
    flag: str | None = None,
    assigned: str | None = None,
    name_pattern: str | None = None,
    sort_key: str | None = None,
    include_all: bool = False,
    include_done: bool = False,
    include_cancelled: bool = False,
) -> dict:
    """List todos with filtering. Returns {"todos": [dict], "count": int}."""
    needs_completed = include_all or include_done or include_cancelled
    if status and not needs_completed:
        try:
            needs_completed = resolve_status(status) in ("Done", "Cancelled")
        except ValueError:
            pass
    todos = load_todos(include_completed=needs_completed)
    refs = build_reference_map(todos)
    inverse_ref = {path: ref for ref, path in refs.items()}

    # Resolve status filter once
    resolved_status = None
    if status:
        try:
            resolved_status = resolve_status(status)
        except ValueError:
            return {"todos": [], "count": 0, "error": f"Unknown status: {status}"}

    matched: list[Todo] = []
    for path, todo in todos.items():
        # An explicit status filter wins over the default hiding of Done/Cancelled: `--status Done`
        # used to load completed todos and then hide every one of them (todo_0891).
        if resolved_status:
            if todo.status != resolved_status:
                continue
        elif not include_all:
            if todo.status == "Done" and not include_done:
                continue
            if todo.status == "Cancelled" and not include_cancelled:
                continue

        if tag and tag not in todo.tags:
            continue
        if flag and flag not in todo.flags:
            continue
        if assigned and assigned not in todo.assigned:
            continue
        if name_pattern and not fnmatch.fnmatch(todo.name.lower(), name_pattern.lower()):
            continue

        matched.append(todo)

    # An explicit key sorts exactly as the table does (todo_0891: `ref` and `flags` used to fall
    # through to status order while reporting success). No key keeps the JSON default: ladder order.
    if sort_key:
        matched.sort(key=_todo_sort_fn(sort_key, inverse_ref))
    results = [todo_to_dict(todo, inverse_ref.get(todo.path, "")) for todo in matched]
    if not sort_key:
        status_order = {s: i for i, (s, _) in enumerate(STATUS_ORDER)}
        results.sort(key=lambda t: (status_order.get(t["status"], 99), t["id"]))

    return {"todos": results, "count": len(results)}


def ops_get(identifier: str) -> dict:
    """Get a single todo by identifier. Returns todo dict or error."""
    todos = load_todos()
    refs = build_reference_map(todos)
    inverse_ref = {path: ref for ref, path in refs.items()}

    try:
        path = resolve_target(identifier, todos, refs)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}

        notes_path = todo.path / "notes.md"
        notes_content = ""
        if notes_path.exists() and not any(e["file"] == "notes.md" for e in todo.load_errors):
            notes_content = notes_path.read_text()

        result = todo_to_dict(todo, inverse_ref.get(path, ""))
        result["notes"] = notes_content
        result["history"] = read_history(path)
        # todo_1421 F3: the reverse conflict (a reviewer who is also an assignee/implementer) is visible
        # on get as well as `reviewer show`, from the same projection.
        result["reviewer_conflicts"] = _reviewer_conflict_rows(todo)[0]
        result["success"] = True
        return result
    except ValueError as e:
        return {"success": False, "error": str(e)}


def ops_status(identifiers: list[str], new_status: str, note: str = "", override: str = "") -> dict:
    """Change status for one or more todos. Appends to each todo's history.log.

    Enforces the todo_0718 transition policy via the shared `enforce_transition` gate — the SAME gate the
    plain-CLI `cmd_status` uses (todo_1347 dual-path lesson). A refused transition is an operational
    failure (success:false, no argument_error → exit 1), and the stored status is left unchanged.
    """
    try:
        resolved = resolve_status(new_status)
    except ValueError as e:
        # Classified in the SHARED ops layer, not in cmd_*: text mode validated
        # this itself and JSON mode did not, so the same mistake exited 2 in one
        # and 1 in the other. (todo_0740 review 4)
        return {"success": False, "error": str(e), "argument_error": True}

    todos = load_todos()
    refs = build_reference_map(todos)
    results = []

    for identifier in identifiers:
        try:
            path = resolve_target(identifier, todos, refs)
            todo = todos.get(path)
            if not todo:
                results.append({"id": identifier, "success": False, "error": "Not found"})
                continue
            old_status = todo.status

            # todo_0718: gate the transition BEFORE touching the marker (same gate as cmd_status).
            ok, reason, hist_note = enforce_transition(
                todo.path, old_status, resolved, note=note, override=override)
            if not ok:
                results.append({"id": todo.name, "success": False, "error": reason,
                                "old_status": old_status, "new_status": resolved})
                continue

            run_script("set_status", resolved.lower(), str(todo.path), quiet=True)

            # Clear flags when completing or cancelling
            if resolved in ("Done", "Cancelled"):
                for flag_file in path.glob("*.flag"):
                    flag_file.unlink()

            # Append-only status trail (only when the status actually changed)
            if old_status != resolved:
                append_history(path, resolved, note=hist_note)

            skipped = _skipped_check_note(path, old_status, resolved, override)   # todo_1677
            results.append({
                "id": todo.name, "success": True,
                "old_status": old_status, "new_status": resolved,
                **({"warning": skipped} if skipped else {}),
            })
        except (ValueError, subprocess.CalledProcessError) as e:
            results.append({"id": identifier, "success": False, "error": str(e)})

    if not all(r["success"] for r in results):
        # The reason at the top level too (as a multi-todo move has it): the workflow tools otherwise fall back to
        # stderr, where a notice about some OTHER todo's damaged file would read as this refusal (todo_1677).
        return {"success": False, "results": results,
                    "error": next(r["error"] for r in results if not r["success"])}
    return {"success": True, "results": results}


def ops_flag(action: str, identifier: str, flag_name: str) -> dict:
    """Add or remove a flag. action: 'add' or 'remove'."""
    # Enumerated argument, validated in the SHARED ops layer so text mode, JSON
    # mode and the workflow MCP all classify it identically. (todo_0740 review 4)
    if str(action).lower() not in ("add", "remove"):
        return {"success": False, "argument_error": True,
                "error": f"Unknown action: {action}. Valid: add, remove"}
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}

        flag_slug = re.sub(r'[^a-z0-9_]+', '_', flag_name.lower()).strip('_')
        if not flag_slug:
            return {"success": False, "error": "Invalid flag name"}

        if action == "add":
            if flag_slug in todo.flags:
                return {"success": True, "todo_id": todo.name, "flag": flag_slug, "already_exists": True}
            run_script("add_flag", flag_slug, str(todo.path), quiet=True)
        elif action == "remove":
            if flag_slug not in todo.flags:
                return {"success": True, "todo_id": todo.name, "flag": flag_slug, "not_found": True}
            run_script("remove_flag", flag_slug, str(todo.path), quiet=True)
        else:
            return {"success": False, "error": f"Invalid action: {action}. Use 'add' or 'remove'."}

        return {"success": True, "todo_id": todo.name, "action": action, "flag": flag_slug}
    except (ValueError, subprocess.CalledProcessError) as e:
        return {"success": False, "error": str(e)}


def ops_priority(level: str, identifier: str) -> dict:
    """Set a todo's priority (todo_0652). level: High | Normal | Low.

    Stored as a single <Level>.priority marker file (like <Status>.status);
    Normal is the default and carries NO marker, so setting Normal just clears any
    existing priority marker."""
    norm = {"high": "High", "normal": "Normal", "low": "Low"}.get(level.strip().lower())
    if not norm:
        return {"success": False, "error": f"Invalid priority: {level}. Use High, Normal, or Low."}
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}
        for p in todo.path.glob("*.priority"):
            p.unlink()
        # The named priority field supersedes the legacy high_priority flag.
        (todo.path / "high_priority.flag").unlink(missing_ok=True)
        if norm != "Normal":
            (todo.path / f"{norm}.priority").touch()
        return {"success": True, "todo_id": todo.name, "priority": norm}
    except (ValueError, subprocess.CalledProcessError) as e:
        return {"success": False, "error": str(e)}


def ops_tag(action: str, identifier: str, tag_name: str) -> dict:
    """Add or remove a tag. action: 'add' or 'remove'."""
    # Enumerated argument, validated in the SHARED ops layer so text mode, JSON
    # mode and the workflow MCP all classify it identically. (todo_0740 review 4)
    if str(action).lower() not in ("add", "remove"):
        return {"success": False, "argument_error": True,
                "error": f"Unknown action: {action}. Valid: add, remove"}
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}

        tag_slug = re.sub(r'[^a-z0-9_]+', '_', tag_name.lower()).strip('_')
        if not tag_slug:
            return {"success": False, "error": "Invalid tag name"}

        if action == "add":
            if tag_slug in todo.tags:
                return {"success": True, "todo_id": todo.name, "tag": tag_slug, "already_exists": True}
            run_script("add_tag", tag_slug, str(todo.path), quiet=True)
        elif action == "remove":
            if tag_slug not in todo.tags:
                return {"success": True, "todo_id": todo.name, "tag": tag_slug, "not_found": True}
            run_script("remove_tag", tag_slug, str(todo.path), quiet=True)
        else:
            return {"success": False, "error": f"Invalid action: {action}. Use 'add' or 'remove'."}

        return {"success": True, "todo_id": todo.name, "action": action, "tag": tag_slug}
    except (ValueError, subprocess.CalledProcessError) as e:
        return {"success": False, "error": str(e)}


def ops_assign(identifier: str, uri: str) -> dict:
    """Assign a URI to a todo."""
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}
        _require_readable(path, "assigned.yml", REVIEWER_FILE)   # todo_1677
        msg = _assign_todo(path, uri)
        already = "Already assigned" in msg
        result = {"success": True, "todo_id": todo.name, "uri": uri, "message": msg, "already_assigned": already}
        if not already:   # todo_1666: an owner change is recorded like a status change
            result["history"] = append_history(path, "assign", note=f"+ {uri}")
        if uri in todo.reviewer:   # todo_1421: allowed (existing verb), but the conflict is made visible
            result["warning"] = (f"{uri} is also a reviewer of this todo; a reviewer should not be an "
                                 f"assignee (separation of duties)")
        return result
    except ValueError as e:
        return {"success": False, "error": str(e)}


def ops_unassign(identifier: str, uri: str) -> dict:
    """Remove a URI assignment from a todo."""
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}
        _require_readable(path, "assigned.yml", REVIEWER_FILE)   # todo_1677
        msg = _unassign_todo(path, uri)
        not_assigned = "Not assigned" in msg
        result = {"success": True, "todo_id": todo.name, "uri": uri, "message": msg, "not_assigned": not_assigned}
        if not not_assigned:   # todo_1666
            result["history"] = append_history(path, "assign", note=f"- {uri}")
        return result
    except ValueError as e:
        return {"success": False, "error": str(e)}


def _list_damage(todo, name: str) -> dict:
    """{"load_error": ...} when `name` is the file this listing shows and it can't be read (todo_1677)."""
    return next(({"load_error": f"{e['file']}: {e['error']}"} for e in todo.load_errors if e["file"] == name), {})


def ops_assigned(identifier: str) -> dict:
    """List current assignments for a todo."""
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}
        return {"success": True, "todo_id": todo.name, "assigned": todo.assigned,
                **_list_damage(todo, "assigned.yml")}
    except ValueError as e:
        return {"success": False, "error": str(e)}


def _resolve_todo(identifier: str, *needs: str):
    """(todo, error_result): the Todo for identifier, or a failed result to return as is.

    `needs` are the files this command writes or whose content its check reads: if one can't be read, that is the
    failed result (todo_1677).
    """
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        todo = todos.get(resolve_target(identifier, todos, refs))
    except ValueError as e:
        return None, {"success": False, "error": str(e)}
    if not todo:
        return None, {"success": False, "error": f"Todo not found: {identifier}"}
    damage = _damage_refusal(todo.path, *needs)
    if damage:
        return None, {"success": False, "todo_id": todo.name, "error": damage}
    return todo, None


#: Stable refusal code; the UAI app keys on this, not on the message text (todo_1421).
REVIEWER_SOD = "REVIEWER_SOD"


class ReviewerSeparationOfDutiesError(ValueError):
    """Naming an assignee or implementer of the work as its reviewer (todo_1421).

    Raised by _reviewer_gate and turned into {success: False, code: REVIEWER_SOD, error} by the ops_*
    callers. A hard refusal, not behind the warn-only TODO_0718_ENFORCE flag: reviewer add/set are new
    verbs, so refusing breaks no existing caller. `--override <reason>` bypasses it, logged to history.log.
    """

    def __init__(self, conflicts: dict):
        self.conflicts = conflicts          # {uri: ["assignee", "implementer"], ...}
        super().__init__(_reviewer_sod_message(conflicts))


#: An override was requested but its required history.log audit could not be written (todo_1421 F4).
OVERRIDE_AUDIT_FAILED = "OVERRIDE_AUDIT_FAILED"


class ReviewerOverrideAuditError(OSError):
    """An SoD override whose audit line could not be written. Nothing is applied (fail-closed)."""


def _reviewer_sod_message(conflicts: dict) -> str:
    parts = [f"{uri} is an {' and '.join(why)} of this todo" for uri, why in conflicts.items()]
    return ("separation of duties: " + "; ".join(parts)
            + ", so may not review it; name someone else (or use --override <reason>)")


def _bad_reviewer_uri(uris: list[str]) -> dict | None:
    bad = [u for u in uris if not _valid_reviewer_uri(u or "")]
    if not bad:
        return None
    return {"success": False, "argument_error": True,
            "error": f"reviewer must be a uai://session/<id>, uai://project/<id> or uai://team/<id> URI, "
                     f"got {bad[0]!r}"}


def _reviewer_gate(todo, uris: list[str], override: str, verb: str) -> bool:
    """Raise ReviewerSeparationOfDutiesError if any of `uris` may not review `todo`, unless overridden.

    Returns True when an override was needed (and logs it to history.log), False when nothing conflicted.
    """
    conflicts = {u: why for u in uris if (why := _reviewer_conflicts(todo.path, u, todo.assigned))}
    if not conflicts:
        return False
    override = (override or "").strip()
    if not override:
        raise ReviewerSeparationOfDutiesError(conflicts)
    detail = ", ".join(f"{u} ({' and '.join(why)})" for u, why in conflicts.items())
    # FAIL-CLOSED (RuntimeGate F4, Keystone 2026-11-06): the override's whole point is its audit trail, so
    # the change is applied only after the OVERRIDE line is recorded. append_history is best-effort and
    # returns False rather than raising; a False here refuses the change instead of claiming it was logged.
    if not append_history(todo.path, todo.status, note=f"OVERRIDE: {override} | reviewer {verb} {detail}"):
        raise ReviewerOverrideAuditError(f"the override could not be recorded in {todo.path / 'history.log'}, "
                                         f"so it was not applied; the reviewer list is unchanged")
    return True


def _audit_refusal(todo, e: ReviewerOverrideAuditError) -> dict:
    return {"success": False, "todo_id": todo.name, "error": str(e), "code": OVERRIDE_AUDIT_FAILED}


def _sod_refusal(todo, e: ReviewerSeparationOfDutiesError) -> dict:
    return {"success": False, "todo_id": todo.name, "error": str(e), "code": REVIEWER_SOD,
            "refused": "separation_of_duties", "conflicts": e.conflicts}


def ops_reviewer_add(identifier: str, uri: str, override: str = "") -> dict:
    """Name `uri` as a reviewer of a todo (todo_1421). One URI, idempotent.

    Separation of duties: an assignee or an implementer of the work may not review it. That is REFUSED
    (code REVIEWER_SOD) and nothing is written, unless `override` gives a reason, which is logged to
    history.log as OVERRIDE (as transition overrides are).
    """
    bad = _bad_reviewer_uri([uri])
    if bad:
        return bad
    todo, err = _resolve_todo(identifier, "assigned.yml", REVIEWER_FILE, "history.log")
    if err:
        return err
    with notes_lock(todo.path):
        if refusal := _read_owners(todo):
            return {**refusal, "uri": uri}
        if uri in todo.reviewer:
            return {"success": True, "todo_id": todo.name, "uri": uri, "reviewer": todo.reviewer,
                    "already_reviewer": True, "message": f"Already a reviewer: {uri}"}
        try:
            overridden = _reviewer_gate(todo, [uri], override, "add")
        except ReviewerSeparationOfDutiesError as e:
            return {**_sod_refusal(todo, e), "uri": uri}
        except ReviewerOverrideAuditError as e:
            return {**_audit_refusal(todo, e), "uri": uri}
        reviewers = todo.reviewer + [uri]
        _write_uri_list(todo.path / REVIEWER_FILE, reviewers)
    logged = append_history(todo.path, "reviewer", note=f"+ {uri}")   # todo_1666
    return {"success": True, "todo_id": todo.name, "uri": uri, "reviewer": reviewers,
            "already_reviewer": False, "overridden": overridden, "history": logged,
            "message": f"Reviewer added: {uri}"}


def ops_reviewer_set(identifier: str, uris: list[str], override: str = "") -> dict:
    """Replace a todo's whole reviewer list (todo_1421): the UI's edit-control verb.

    Atomic: every URI is validated and SoD-checked first, and one bad or conflicting URI writes nothing.
    Duplicates collapse, first occurrence kept. An empty list clears the reviewers (deletes reviewer.yml).
    """
    uris = list(dict.fromkeys(uris or []))
    bad = _bad_reviewer_uri(uris)
    if bad:
        return bad
    todo, err = _resolve_todo(identifier, "assigned.yml", REVIEWER_FILE, "history.log")
    if err:
        return err
    with notes_lock(todo.path):
        if refusal := _read_owners(todo):
            return refusal
        try:
            overridden = _reviewer_gate(todo, uris, override, "set")
        except ReviewerSeparationOfDutiesError as e:
            return _sod_refusal(todo, e)
        except ReviewerOverrideAuditError as e:
            return _audit_refusal(todo, e)
        _write_uri_list(todo.path / REVIEWER_FILE, uris)
    result = {"success": True, "todo_id": todo.name, "reviewer": uris, "overridden": overridden,
              "message": f"Reviewers set: {', '.join(uris) or '(none)'}"}
    if uris != list(todo.reviewer):   # todo_1666: record a real change only
        result["history"] = append_history(
            todo.path, "reviewer",
            note=f"= {','.join(uris) or '(none)'} (was {','.join(todo.reviewer) or '(none)'})")
    return result


def _conflicts_read_only(todo, uris: list[str]) -> tuple[dict, str]:
    """SoD conflicts for `uris`, computed WITHOUT writing anything (todo_1392's read-only rule).

    _actors_who_moved reads history.log, and read_history logs HISTORY-ERROR to disk on a degraded file.
    A preview must not write, so diagnostics are captured via _LOG_CAPTURE and returned instead.
    """
    global _LOG_CAPTURE
    captured: list = []
    _LOG_CAPTURE = captured
    try:
        conflicts = {u: why for u in uris if (why := _reviewer_conflicts(todo.path, u, todo.assigned))}
    finally:
        _LOG_CAPTURE = None
    return conflicts, "; ".join(f"{kind}: {what}" for kind, _name, what in captured)


def _reviewer_conflict_rows(todo) -> tuple[list, str]:
    """[{uri, reason}] for each current reviewer who is also an assignee or implementer, read-only.

    The ONE projection `reviewer show` and `get` both report (RuntimeGate F3), so a consumer never
    re-derives the implementer/team policy. Returns (rows, history_error).
    """
    found, hist_err = _conflicts_read_only(todo, todo.reviewer)
    return [{"uri": r, "reason": why} for r in todo.reviewer for why in found.get(r, [])], hist_err


def ops_reviewer_check(identifier: str, uri: str) -> dict:
    """READ-ONLY preview: would `reviewer add <uri>` be allowed? Writes nothing (todo_1421).

    Mirrors check-transition (todo_1392): {allowed, would_refuse_reason, override_would_be_required,
    conflict}. A degraded history.log is reported as history_error, never logged.
    """
    bad = _bad_reviewer_uri([uri])
    if bad:
        return bad
    todo, err = _resolve_todo(identifier)
    if err:
        return err
    conflicts, hist_err = _conflicts_read_only(todo, [uri])
    damage = _damage_refusal(todo.path, "assigned.yml", REVIEWER_FILE, "history.log")   # todo_1677: as add refuses
    allowed = not conflicts and not damage
    result = {"success": True, "todo_id": todo.name, "uri": uri, "allowed": allowed,
              "would_refuse_reason": damage or (None if allowed else _reviewer_sod_message(conflicts)),
              "override_would_be_required": not allowed and not damage, "conflict": conflicts.get(uri, [])}
    if hist_err:
        result["history_error"] = hist_err
    return result


def ops_reviewer_remove(identifier: str, uri: str) -> dict:
    """Remove `uri` from a todo's reviewers; the last removal deletes reviewer.yml (todo_1421)."""
    todo, err = _resolve_todo(identifier, "assigned.yml", REVIEWER_FILE)
    if err:
        return err
    with notes_lock(todo.path):
        if refusal := _read_owners(todo):
            return {**refusal, "uri": uri}
        if uri not in todo.reviewer:
            return {"success": True, "todo_id": todo.name, "uri": uri, "reviewer": todo.reviewer,
                    "not_reviewer": True, "message": f"Not a reviewer: {uri}"}
        reviewers = [r for r in todo.reviewer if r != uri]
        _write_uri_list(todo.path / REVIEWER_FILE, reviewers)
    logged = append_history(todo.path, "reviewer", note=f"- {uri}")   # todo_1666
    return {"success": True, "todo_id": todo.name, "uri": uri, "reviewer": reviewers,
            "not_reviewer": False, "history": logged, "message": f"Reviewer removed: {uri}"}


# === One session's todos to another, in one pass (todo_2203) ===

_MOVE_SESSION_USAGE = "Usage: move-session <old tracking id> <new tracking id> [--dry-run]"
_MOVED_LISTS = {"assignments": "assigned.yml", "reviewers": REVIEWER_FILE}
#: A new session's ID. The old one may have any form: 353 of 946 sessions have an older one.
_SESSION_ID = re.compile(r"\d{8}_\d{6}_[A-Za-z0-9]+_[a-z]+")
_MOVE_ROUNDS = 4
#: How long a handover waits for one todo that is being edited. Nobody can create or move a todo meanwhile.
_MOVE_WAIT_S = 1.0


def _open_todo_dirs(root: Path, unread: list[str], vanished: list[str]):
    """Every todo folder under `root` that isn't Done, at any depth, with its file names. The root's completed/ and trash/
    are left out; what counts as a todo is todo_1447's rule. Wider than load_todos: it also yields the templates.
    What can't be listed goes into `unread`, what was gone when its turn came into `vanished`: unknown, not nothing."""
    def note(e: OSError) -> None:
        (vanished if isinstance(e, FileNotFoundError) else unread).append(f"{e.filename}: {e.strerror}")
    for dirpath, dirnames, filenames in os.walk(root, onerror=note):
        here = Path(dirpath)
        if here == root:
            dirnames[:] = sorted(d for d in dirnames if d not in _TODO_CONTAINERS)
        elif "notes.md" not in filenames and "summary" not in filenames:
            dirnames[:] = []                                  # not a todo, so nothing beneath it is one
        else:
            dirnames.sort()
            if "Done.status" not in filenames:
                yield here, filenames


def _names_session(path: Path, session_id: str) -> bool:
    """Whether a list file names this session, however it is spelled. Raises when it may and can't be read as a list."""
    raw = path.read_bytes()
    if session_id.encode() not in raw and b"\\" not in raw:   # nearly every file: no YAML parsing needed
        return False
    return any(_entity_key(u) == f"uai://session/{session_id}" for u in _uri_list_from(raw.decode()))


def _hand_over(todo_dir: Path, kind: str, old: str, new: str, actor: str) -> "tuple[bool, bool]":
    """(moved, logged): `new` takes the place of `old` in one write, under the lock every writer of these lists takes, so
    there is never a list with neither. Both files are read here, not taken from the walk. Raises when it may not be done."""
    needs = ("assigned.yml", REVIEWER_FILE) + (("history.log",) if kind == "reviewers" else ())
    path, new_uri, is_old = todo_dir / _MOVED_LISTS[kind], f"uai://session/{new}", f"uai://session/{old}"
    if not todo_dir.is_dir():
        return False, True                                    # moved away: the next look finds it at its new place
    with notes_lock(todo_dir, timeout=_MOVE_WAIT_S):
        _require_readable(todo_dir, *needs)
        uris = _read_uri_list(path)
        gone = [u for u in uris if _entity_key(u) == is_old]
        if not gone or (todo_dir / "Done.status").exists():
            return False, True                                # given up or finished since the walk: nothing to move
        had_it = any(_entity_key(u) == new_uri for u in uris)
        if kind == "reviewers" and not had_it:
            assigned = _read_uri_list(todo_dir / "assigned.yml")
            if any(_entity_key(u) == is_old for u in assigned):    # it goes to `new` too, who then may not review
                raise ValueError("the old session is still assigned to this todo; that has to move first")
            why = _reviewer_conflicts(todo_dir, new_uri, assigned)
            if why:                                           # never overridden here: somebody has to pick a reviewer
                raise ReviewerSeparationOfDutiesError({new_uri: why})
        kept = [new_uri if _entity_key(u) == new_uri else u for u in uris if u not in gone]
        _write_uri_list(path, list(dict.fromkeys(kept if had_it else kept + [new_uri])))
    status = {"assignments": "assign", "reviewers": "reviewer"}[kind]
    notes = ([] if had_it else [f"+ {new_uri}"]) + [f"- {u}" for u in dict.fromkeys(gone)]
    return True, all([append_history(todo_dir, status, session=actor, note=n) for n in notes])


def ops_move_session(old: str, new: str, *, root: "Path | None" = None, dry_run: bool = False, actor: str = "") -> dict:
    """Move every open assignment and review of session `old` to session `new`, reading the tree and not each todo by
    its own program start (todo_2203).

    For "assignments" and "reviewers" the answer has: found, moved, todos (all names), failed (names), gone (names: given
    up, finished or moved away when it was their turn) and errors ({folder: reason}). `success` is False if anything
    failed or may have been missed. Running it again finishes the rest. `actor` is who the history names; default
    current_session().

    Nothing is taken for done unseen: no todo is moved by this tool meanwhile (its lock is held), and it looks again until
    one whole look finds nothing left and nothing that vanished on the way, such as a folder moved by hand.
    """
    old, new = (str(s or "").strip().removeprefix("uai://session/") for s in (old, new))
    if not old or old == new or "/" in old or len(old.split()) != 1 or not _SESSION_ID.fullmatch(new):
        return {"success": False, "argument_error": True, "error": _MOVE_SESSION_USAGE}
    base = Path(root or CURRENT_ROOT).expanduser().resolve()
    if not base.is_dir():
        return {"success": False, "error": f"TODO root not found: {base}"}
    try:
        with _todo_id_lock(base):
            return _move_session_locked(base, old, new, dry_run, actor)
    except (RuntimeError, TodoRootRefused) as e:              # busy, no lock library, or not a todo tree
        return {"success": False, "error": f"nothing was moved: {e}"}


def _move_session_locked(base: Path, old: str, new: str, dry_run: bool, actor: str) -> dict:
    import yaml
    unreadable = (yaml.YAMLError, OSError, ValueError, RecursionError)      # as load_todos
    out = {kind: {"found": 0, "moved": 0, "todos": [], "failed": [], "gone": [], "errors": {}} for kind in _MOVED_LISTS}
    seen, failed, not_logged = set(), set(), []

    def fail_it(kind: str, todo_dir: Path, why: str) -> None:
        failed.add((kind, todo_dir))
        out[kind]["failed"].append(todo_dir.name)
        out[kind]["errors"][str(todo_dir.relative_to(base))] = why

    for look in range(_MOVE_ROUNDS):
        unread, vanished, hits = [], [], []
        for todo_dir, names in _open_todo_dirs(base, unread, vanished):
            for kind, name in _MOVED_LISTS.items():
                if name not in names or (kind, todo_dir) in failed:
                    continue
                why = ""
                try:
                    if not _names_session(todo_dir / name, old):
                        continue
                except FileNotFoundError:
                    vanished.append(f"{todo_dir / name}: gone")
                    continue
                except unreadable as e:
                    why = f"{name} can't be read: {_describe_read_error(e)[0]}"
                if (kind, todo_dir) not in seen:
                    seen.add((kind, todo_dir))
                    out[kind]["found"] += 1
                    out[kind]["todos"].append(todo_dir.name)
                if why:
                    fail_it(kind, todo_dir, why)
                else:
                    hits.append((kind, todo_dir))
        for kind, todo_dir in [] if dry_run else hits:
            try:
                moved, logged = _hand_over(todo_dir, kind, old, new, actor)
            except unreadable as e:
                fail_it(kind, todo_dir, str(e) or type(e).__name__)
                continue
            out[kind]["moved"] += moved
            if not moved:
                out[kind]["gone"].append(todo_dir.name)
            if not logged:
                not_logged.append(str(todo_dir.relative_to(base)))
        if not vanished and (dry_run or not hits):
            break                                             # one whole look with nothing left to do
    else:
        for kind, todo_dir in [] if dry_run else hits:
            if (kind, todo_dir) not in failed:
                fail_it(kind, todo_dir, "still changing, looked at it several times")
    n_failed = sum(len(out[kind]["failed"]) for kind in out)
    unread += [f"{v} (moved or removed while looking)" for v in vanished]
    result = {"success": not n_failed and not unread, "from": old, "to": new, "dry_run": dry_run, **out}
    if unread:
        result["unread"] = unread
    if not_logged:
        result["not_logged"] = sorted(set(not_logged))
    if not result["success"]:
        result["error"] = "; ".join(filter(None, (n_failed and f"{n_failed} not moved", unread and f"{len(unread)} place(s) can't be looked at")))
    return result


def ops_reviewer_show(identifier: str) -> dict:
    """A todo's reviewers, plus any separation-of-duties conflict that arose after one was named.

    Assigning a reviewer, or a reviewer implementing the work, is not refused (that would change existing
    verbs), so it is reported here instead (todo_1421).
    """
    todo, err = _resolve_todo(identifier)
    if err:
        return err
    conflicts, hist_err = _reviewer_conflict_rows(todo)              # show is read-only too
    result = {"success": True, "todo_id": todo.name, "reviewer": todo.reviewer, "conflicts": conflicts,
              **_list_damage(todo, REVIEWER_FILE)}
    if hist_err:
        result["history_error"] = hist_err
    return result


def verify_todo(todo_path: Path, expected: dict) -> dict:
    """Read-back verification of a todo against expected state.

    Args:
        todo_path: Path to the todo directory.
        expected: Dict with expected values. Keys: status, tags, flags, parent_name.

    Returns:
        Dict with verified (bool) and mismatches (list of strings).
    """
    mismatches = []

    if not todo_path.is_dir():
        return {"verified": False, "mismatches": ["directory does not exist"]}

    notes_path = todo_path / "notes.md"
    if not notes_path.exists():
        mismatches.append("notes.md missing")
    elif notes_path.stat().st_size == 0:
        mismatches.append("notes.md is empty")
    else:
        content = notes_path.read_text()
        for placeholder in ("__DATE__", "__TODO_NAME__", "__TASK_NAME__"):
            if placeholder in content:
                mismatches.append(f"unresolved template placeholder: {placeholder}")

    # Check status file
    status_files = list(todo_path.glob("*.status"))
    if not status_files:
        mismatches.append("no .status file")
    elif len(status_files) > 1:
        mismatches.append(f"multiple .status files: {[f.name for f in status_files]}")
    elif "status" in expected:
        actual_status = status_files[0].stem
        expected_status = expected["status"]
        if actual_status.lower() != expected_status.lower():
            mismatches.append(f"status: expected '{expected_status}', got '{actual_status}'")

    # Check tags
    if "tags" in expected:
        actual_tags = sorted(f.stem for f in todo_path.glob("*.tag"))
        expected_tags = sorted(expected["tags"])
        if actual_tags != expected_tags:
            mismatches.append(f"tags: expected {expected_tags}, got {actual_tags}")

    # Check flags
    if "flags" in expected:
        actual_flags = sorted(f.stem for f in todo_path.glob("*.flag"))
        expected_flags = sorted(expected["flags"])
        if actual_flags != expected_flags:
            mismatches.append(f"flags: expected {expected_flags}, got {actual_flags}")

    return {"verified": len(mismatches) == 0, "mismatches": mismatches}


def ops_create(
    name: str,
    parent: str = ".",
    status: str = "triaging",
    tags: list[str] | None = None,
    flags: list[str] | None = None,
    description: str = "",
    source: str = "agent",
    created_by: str = "",
) -> dict:
    """Create a new (rich) todo. Returns created todo dict with verification.

    `parent` keeps its existing meaning (physical directory nesting — the single
    source of truth for grouping).
    """
    if not name or not name.strip():
        return {"success": False, "error": "Name required"}

    # VALIDATE BEFORE MUTATING. create_todo_from_template() below writes a real
    # directory, and status was only resolved afterwards — so an unusable status
    # left a newly created todo behind and then reported failure. Validating in
    # the AUTHORITATIVE ops path (rather than in cmd_create) keeps text mode, JSON
    # mode, and the workflow MCP all safe from one place. (todo_0740 review 3)
    try:
        resolve_status(status)
    except ValueError as e:
        return {"success": False, "error": str(e), "argument_error": True}

    try:
        todos = load_todos()
        refs = build_reference_map(todos)

        # Resolve parent
        if parent in (".", "/", "root"):
            parent_dir = CURRENT_ROOT
        else:
            parent_dir = resolve_target(parent, todos, refs)

        new_path = create_todo_from_template(name, parent_dir)

        # If the title had to be capped, preserve the full original text in the
        # Description so no content is lost (only when the caller didn't supply
        # its own description).
        _, _title_truncated = _cap_title(name)
        if _title_truncated and not description:
            description = " ".join(name.split())

        # Set status (uses resolve_status to handle codes like 'RD')
        resolved = resolve_status(status)
        if resolved != "Triaging":
            run_script("set_status", resolved.lower(), str(new_path), quiet=True)

        # Add tags
        for tag in (tags or []):
            tag_slug = re.sub(r'[^a-z0-9_]+', '_', tag.lower()).strip('_')
            if tag_slug:
                run_script("add_tag", tag_slug, str(new_path), quiet=True)

        # Add flags
        for flag in (flags or []):
            flag_slug = re.sub(r'[^a-z0-9_]+', '_', flag.lower()).strip('_')
            if flag_slug:
                run_script("add_flag", flag_slug, str(new_path), quiet=True)

        # Set description
        if description:
            notes_path = new_path / "notes.md"
            if notes_path.exists():
                update_notes_section(notes_path, "Description", description, noted=False)

        # Provenance (origin.yml) + initial history trail.
        init_origin(new_path, created_by=created_by, source=source)
        append_history(new_path, resolved,
                       session=created_by or current_session(),
                       note=f"created via {source}")

        # Build expected state for verification
        resolved_status = resolve_status(status)
        expected_tags = sorted(
            re.sub(r'[^a-z0-9_]+', '_', t.lower()).strip('_')
            for t in (tags or []) if re.sub(r'[^a-z0-9_]+', '_', t.lower()).strip('_')
        )
        expected_flags = sorted(
            re.sub(r'[^a-z0-9_]+', '_', f.lower()).strip('_')
            for f in (flags or []) if re.sub(r'[^a-z0-9_]+', '_', f.lower()).strip('_')
        )
        expected = {"status": resolved_status, "tags": expected_tags, "flags": expected_flags}

        verification = verify_todo(new_path, expected)

        # Reload and return
        todos = load_todos()
        refs = build_reference_map(todos)
        inverse_ref = {p: r for r, p in refs.items()}
        todo = todos.get(new_path)

        out = {
            "success": True,
            "todo": todo_to_dict(todo, inverse_ref.get(new_path, "")) if todo else {},
            "message": f"Created: {new_path.name}",
            "verification": verification,
        }
        # todo_1451: an added key only. Guidance is optional and the todo already exists, so a
        # broken template never turns this create into a failure (a retry would duplicate it).
        try:
            guidance = template_guidance()
        except (OSError, UnicodeError) as e:
            out["guidance_warning"] = f"notes template unreadable, no guidance: {e}"
        else:
            if guidance is not None:
                out["guidance"] = guidance
        return out
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        return {"success": False, "error": str(e)}


def ops_update(
    identifier: str,
    section: str,
    content: str,
    mode: str = "replace",
    override: str = "",
) -> dict:
    """Update a section in a todo's notes.md.

    Args:
        identifier: Todo ID, number, or reference code
        section: Section heading (without ##), e.g. 'Description', 'Notes'
        content: New content for the section (replaces existing content)
        mode: "replace" (default) or "append" (add to the section — todo_1398).
        override: reason to bypass the todo_1398 destructive-replace guard (logged).

    Returns:
        Result dict with success status
    """
    try:
        todos = load_todos()
        refs = build_reference_map(todos)
        target = resolve_target(identifier, todos, refs)
        notes_path = target / "notes.md"

        if not notes_path.exists():
            return {"success": False, "error": f"No notes.md found at {target}"}

        # update_notes_section takes the lock itself — the rule lives at the
        # primitive so no caller can route around it.
        warning = update_notes_section(notes_path, section, content, mode=mode, override=override)

        return {
            **({"warning": warning} if warning else {}),
            "success": True,
            "todo_id": target.name,
            "section": section,
            "mode": mode,
            "message": f"{'Appended to' if mode == 'append' else 'Updated'} section '{section}' in {target.name}",
        }
    except (ValueError, OSError) as e:
        return {"success": False, "error": str(e)}


def ops_get_section(identifier: str, section: str) -> dict:
    """Return ONE section's body from a todo's notes.md (todo_1074 — scoped read).

    The section-scoped complement to ops_get (which returns the whole rendered document). It lets a
    caller fetch exactly the body it means to edit instead of round-tripping the full document back
    into update — the ergonomic root-cause fix for the recursive-injection incident.

    Args:
        identifier: Todo ID, number, or reference code.
        section: Section heading (without ##), e.g. 'Summary', 'Notes'.

    Returns:
        Result dict: {"success": True, "todo_id", "section", "content"} or {"success": False, "error"}.
    """
    try:
        todos = load_todos()
        refs = build_reference_map(todos)
        target = resolve_target(identifier, todos, refs)
        notes_path = target / "notes.md"
        if not notes_path.exists():
            return {"success": False, "error": f"No notes.md found at {target}"}
        damage = _file_error(target, "notes.md")   # todo_1677
        if damage:
            return {"success": False, "error": f"{target.name}: notes.md can't be read ({damage['error']})"}
        body = extract_section_body(notes_path, section)
        if body is None:
            return {"success": False, "error": f"Section '{section}' not found in {target.name}"}
        return {"success": True, "todo_id": target.name, "section": section, "content": body}
    except (ValueError, OSError) as e:
        return {"success": False, "error": str(e)}


def ops_complete(identifier: str, override: str = "") -> dict:
    """Mark todo Done and move to completed/."""
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        # complete is destructive (moves to completed/): refuse a fuzzy target (todo_1347), names candidates.
        path = resolve_target(identifier, todos, refs, strict=True)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}

        # todo_1248: completing moves the WHOLE folder into completed/, child todos included. An
        # active child moved with it drops out of get/move/list (they don't look in completed/),
        # so refuse before changing anything and name the children to finish or move out first.
        active_children = sorted(
            t.name for p, t in todos.items()
            if p != path and path in p.parents and t.status not in ("Done", "Cancelled"))
        # A todo folder inside this one that load_todos() did not return is invisible to the status
        # check above, and moving it is just as stranding: refuse for it too (Throughline, r1 review).
        # Since todo_0187 a folder with no status file loads as Triaging and is caught above, so this
        # is the backstop for any folder load_todos() still skips.
        active_children += sorted(
            d.name for d in _candidate_todo_dirs(under=path) if d != path and d not in todos)
        if active_children:
            return {"success": False, "code": "ACTIVE_CHILDREN",
                    "active_children": active_children,
                    "error": (f"Not completed: {todo.name} has {len(active_children)} active child "
                              f"todo(s): {', '.join(active_children)}. Completing it would move them "
                              f"into completed/ with it. Complete or cancel them, or move them out "
                              f"('move <child> to root'), first.")}

        # todo_0718: `complete` is an X→Done move, so it must pass the SAME transition gate as set_status —
        # otherwise it's a trivial ladder bypass (any state straight to Done). Warn-only by default; refuses
        # only in enforce mode; --override forces (Prism inc-2 (A), Hamilton rollout cond. 1).
        ok, reason, hist_note = enforce_transition(todo.path, todo.status, "Done",
                                                   note="completed", override=override)
        if not ok:
            return {"success": False, "error": reason, "old_status": todo.status, "new_status": "Done"}

        skipped = _skipped_check_note(todo.path, todo.status, "Done", override)   # todo_1677; before the move
        run_script("set_status", "done", str(todo.path), quiet=True)

        # Append history before moving so the trail travels with the dir.
        if todo.status != "Done":
            append_history(path, "Done", note=hist_note)

        # Clear flags
        for flag_file in path.glob("*.flag"):
            flag_file.unlink()

        completed_dir = CURRENT_ROOT / "completed"
        completed_dir.mkdir(exist_ok=True)
        dest = completed_dir / todo.path.name
        if dest.exists():
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = completed_dir / f"{todo.path.name}_{ts}"

        _locked_move(str(todo.path), str(dest))

        return {"success": True, "todo_id": todo.name, "moved_to": str(dest),
                **({"warning": skipped} if skipped else {})}
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        return {"success": False, "error": str(e)}


def ops_trash(identifier: str) -> dict:
    """Move todo to trash/ (soft delete)."""
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        # trash is destructive (soft delete): refuse a fuzzy target (todo_1347), names candidates.
        path = resolve_target(identifier, todos, refs, strict=True)
        todo = todos.get(path)
        if not todo:
            return {"success": False, "error": f"Todo not found: {identifier}"}

        trash_dir = CURRENT_ROOT / "trash"
        trash_dir.mkdir(exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = trash_dir / f"{todo.path.name}_{ts}"

        _locked_move(str(todo.path), str(dest))

        return {"success": True, "todo_id": todo.name, "moved_to": str(dest)}
    except (ValueError, OSError) as e:
        return {"success": False, "error": str(e)}


def ops_kanban(include_done: bool = False, include_cancelled: bool = False) -> dict:
    """Get kanban board as structured data."""
    todos = load_todos(include_completed=include_done or include_cancelled)
    refs = build_reference_map(todos)
    inverse_ref = {path: ref for ref, path in refs.items()}

    columns = {}
    for status_name, code in STATUS_ORDER:
        if status_name == "Done" and not include_done:
            continue
        if status_name == "Cancelled" and not include_cancelled:
            continue
        if status_name not in ACTIVE_STATUSES and not include_done and not include_cancelled:
            continue
        columns[code] = {"status": status_name, "todos": []}

    for path, todo in todos.items():
        code = STATUS_TO_CODE.get(todo.status)
        if code and code in columns:
            ref = inverse_ref.get(path, "")
            columns[code]["todos"].append({
                "ref": ref,
                "id": todo.name,
                "title": todo.title or todo.name,
                "flags": todo.flags,
                "tags": todo.tags[:3],
                "summary": todo.summary[:80] if todo.summary else "",
                **({"load_error": todo.load_error} if todo.load_errors else {}),
            })

    for col in columns.values():
        col["todos"].sort(key=lambda t: t["ref"])

    summary = {code: len(col["todos"]) for code, col in columns.items()}
    return {"columns": columns, "summary": summary, "total_active": sum(summary.values())}


def _candidate_todo_dirs(under: Path | None = None) -> list[Path]:
    """Every directory that IS a todo, decided without consulting `*.status`.

    todo_1056. This exists so a missing-status check has a domain that can contain
    the thing it looks for. `load_todos()` cannot supply one: it enumerates status
    files and returns their parents, so "todo" and "has a status file" are the same
    proposition there, and no caller of it can ever observe a todo lacking one.

    The membership rules are load_todos' rules with the status glob removed, and are
    deliberately a copy of that logic rather than a fresh judgement about what counts
    as a todo — a second definition would drift, and the two would disagree about the
    same directory. If load_todos' floor changes, this must change with it.

    Scope note: trash/ and completed/ are NOT excluded, matching ops_validate's own
    `load_todos(include_completed=True, include_trash=True)`. A trashed todo with no
    status is still reported; suppressing it here would be this function inventing a
    policy its only caller did not ask for.

    `under` limits the walk to one subtree (todo_1248: the folders inside a todo being completed).
    """
    template_names = {tpl.name for tpl in get_template_dirs() if tpl.exists()}
    excluded_dirs = {"incoming", "groups", "__pycache__"}

    found: list[Path] = []
    for candidate in (under or CURRENT_ROOT).rglob("*"):
        if not candidate.is_dir():
            continue
        if candidate.name in template_names:
            continue
        rel_parts = candidate.relative_to(CURRENT_ROOT).parts
        if any(part in excluded_dirs for part in rel_parts):
            continue
        # Unified Work Tracking floor: rich notes.md OR one-line summary.
        if not ((candidate / "notes.md").exists() or (candidate / "summary").exists()):
            continue
        # todo_1447: same hierarchy boundary as load_todos.
        if not _in_todo_hierarchy(candidate):
            continue
        found.append(candidate)
    return found


def ops_validate() -> dict:
    """Validate the todo tree. Returns issues found.

    Checks:
    - Duplicate todo IDs (same directory name under different parents)
    - Missing .status files
    - Multiple .status files
    - Multiple or invalid .priority files
    - Completed todos still in the active directory tree
    - Orphaned children (parent dir doesn't exist or isn't a todo)
    - Files that can't be read (todo_1677)
    """
    todos = load_todos(include_completed=True, include_trash=True)
    issues: list[dict] = []

    # Build name -> paths map for duplicate detection
    name_to_paths: dict[str, list[Path]] = {}
    for path in todos:
        name = path.name
        name_to_paths.setdefault(name, []).append(path)

    # Check duplicates
    for name, paths in name_to_paths.items():
        if len(paths) > 1:
            locations = [str(p.relative_to(CURRENT_ROOT)) for p in paths]
            issues.append({
                "type": "duplicate_id",
                "id": name,
                "locations": locations,
                "message": f"Duplicate todo ID '{name}' found in {len(paths)} locations",
            })

    # Missing status — DIRECTORY-DOMAIN, deliberately NOT driven by `todos`.
    #
    # todo_1056. `load_todos()` discovers todos by `rglob("*.status")` and takes the
    # status file's PARENT, so every key it returns is by construction a directory
    # that HAS a status file. A missing-status check that iterates `todos` therefore
    # tests a condition its own domain has already excluded: the branch is not merely
    # unexercised, it is unreachable. Measured 2026-09-02 against a scratch TODO_ROOT
    # holding one two-status dir and one zero-status dir side by side — MULTI_STATUS
    # fired, NO_STATUS did not. That pairing is the evidence; a bare "0 reported" is
    # equally consistent with there being nothing to report.
    #
    # Seven live todos (eight including trash) were invisible to it. The prior filing,
    # todo_0382 "add status markers to 7 orphan todos invisible to todo_mgr", is marked
    # Done — the same count is back, which is what an unfirable check buys you: the
    # data gets repaired and the detector that should catch the next one still cannot.
    #
    # The domain below is the project's OWN definition of a todo, taken from
    # load_todos: not a template, no excluded ancestor, and satisfying the Unified
    # Work Tracking floor of `notes.md` OR `summary`. Everything except the status
    # glob. A name-pattern scan would have been a second, competing definition.
    #
    # todo_0187: load_todos() now also returns status-less todos (as Triaging, flagged
    # missing_status), so the reasoning above is history. The directory domain stays,
    # because it is the definition this check was reviewed against.
    for todo_dir in _candidate_todo_dirs():
        if list(todo_dir.glob("*.status")):
            continue
        rel = str(todo_dir.relative_to(CURRENT_ROOT))
        issues.append({
            "type": "missing_status",
            "id": todo_dir.name,
            "path": rel,
            "message": f"No .status file in {rel}",
        })

    # Files that can't be read (todo_1677)
    for e in _LAST_LOAD_ERRORS:
        issues.append({
            "type": "unreadable_file", "id": e["todo"], "path": e["path"], "file": e["file"], "offset": e["offset"],
            "message": f"{e['file']} can't be read in {e['path']}: {e['error']}; {e['effect']}",
        })

    # Per-todo checks
    for path, todo in todos.items():
        rel = str(path.relative_to(CURRENT_ROOT))

        status_files = list(path.glob("*.status"))
        if len(status_files) > 1:
            issues.append({
                "type": "multiple_status",
                "id": todo.name,
                "path": rel,
                "statuses": [f.stem for f in status_files],
                "message": f"Multiple .status files in {rel}: {[f.stem for f in status_files]}",
            })

        # Priority is canonical as zero markers (Normal) or exactly one High/Low
        # marker. Legacy high_priority.flag remains readable but new writes retire it.
        priority_files = sorted(path.glob("*.priority"))
        if len(priority_files) > 1:
            issues.append({
                "type": "multiple_priority",
                "id": todo.name,
                "path": rel,
                "priorities": [f.stem for f in priority_files],
                "message": f"Multiple .priority files in {rel}: {[f.stem for f in priority_files]}",
            })
        elif priority_files and priority_files[0].stem not in ("High", "Low"):
            issues.append({
                "type": "invalid_priority",
                "id": todo.name,
                "path": rel,
                "priority": priority_files[0].stem,
                "message": f"Invalid .priority file in {rel}: {priority_files[0].name}",
            })

        # Completed todo in active tree (not under completed/ or trash/)
        if todo.status in ("Done", "Cancelled"):
            parts = path.relative_to(CURRENT_ROOT).parts
            if "completed" not in parts and "trash" not in parts:
                issues.append({
                    "type": "completed_in_active",
                    "id": todo.name,
                    "path": rel,
                    "status": todo.status,
                    "message": f"{todo.status} todo '{todo.name}' is still in the active tree at {rel}",
                })

    return {
        "valid": len(issues) == 0,
        "issue_count": len(issues),
        "issues": issues,
    }


def ops_move(identifier: str, new_parent: str) -> dict:
    """Move todo to new parent."""
    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        # Move is destructive: resolve BOTH ends strictly so a fuzzy/substring token (e.g. "to") cannot
        # silently select a todo to move or a parent to move it under (todo_1347 defect #2).
        source = resolve_target(identifier, todos, refs, strict=True)

        if new_parent.lower() in ("root", ".", "/"):
            new_parent_path = CURRENT_ROOT
        else:
            new_parent_path = resolve_target(new_parent, todos, refs, strict=True)

        dest = new_parent_path / source.name

        # Re-parenting an item onto the parent it ALREADY has is a no-op, not a failure.
        # It reported "Destination already exists", which reads like a name collision with
        # a DIFFERENT todo, so the message named the item's own home as an obstacle
        # (todo_0785, reported by PianoMan). Compare resolved paths: `source` and `dest`
        # are both built from CURRENT_ROOT, and samefile() would raise on a missing dest.
        if dest.resolve() == source.resolve():
            return {
                "success": True,
                "todo_id": source.name,
                "new_location": str(source.relative_to(CURRENT_ROOT)),
                "unchanged": True,
            }

        if dest.exists():
            return {"success": False, "error": f"Destination already exists: {dest.relative_to(CURRENT_ROOT)}"}

        # Record the ORIGIN before the move so a mis-move is recoverable (todo_1347 defect #3): moves
        # previously wrote nothing, leaving the original parent discoverable only by forensics.
        def _rel(p: Path) -> str:
            try:
                return str(p.relative_to(CURRENT_ROOT))
            except ValueError:
                return str(p)
        old_parent = _rel(source.parent) if source.parent != CURRENT_ROOT else "root"
        new_parent = _rel(new_parent_path) if new_parent_path != CURRENT_ROOT else "root"

        _locked_move(str(source), str(dest))
        # history.log moved with the dir; append the move event at the NEW location (append-only).
        append_history(dest, "move", note=f"from {old_parent} to {new_parent}")
        return {
            "success": True,
            "todo_id": source.name,
            "new_location": str(dest.relative_to(CURRENT_ROOT)),
        }
    except (ValueError, OSError) as e:
        return {"success": False, "error": str(e)}


# === Updates sent (todo_0771): who was told about a todo with Work Mgr's "Send Updates", and when ===
# A file of its own, NOT a history.log kind (Keystone, 2026-12-25): an engine that doesn't know a kind takes it
# for a status, and history.log's last line is the todo's "updated" time, so sending would count as a change.
# One line per send:  <sent at> | <sender> | <recipient>, <recipient> | <changes from> | <changes up to> | <kind>, <kind>
# The last three say what the message covered: changes of these kinds, from the first time to the second. Anything else was in no
# message, so whoever hides "nothing new" has to look at them (Tiller, 2026-12-26).
UPDATES_SENT_FILE = "updates_sent.log"
_SENT_TODO_RE = re.compile(r"(?:todo|task)_[A-Za-z0-9_-]+")
_SENT_TO_RE = re.compile(r"[A-Za-z0-9_.:/@-]{1,200}")
_SENT_KIND_RE = re.compile(r"[a-z][a-z_]{0,29}")
UPDATES_SENT_KEPT = 50          # how many of a todo's last sends are given back


def _aware_time(value: object) -> "datetime | None":
    """An ISO time with its offset, as local time, or None."""
    try:
        t = datetime.fromisoformat(value) if isinstance(value, str) else None
        return t.astimezone() if t is not None and t.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):               # not a time, or beyond what the calendar holds
        return None


def ops_update_sent(payload: object) -> dict:
    """Record one round of updates: {"from": <ISO time>, "through": <ISO time>, "kinds": [kind, ...],
    "sent": [{"todo": id, "to": [recipient, ...]}, ...]}.

    The whole payload is checked before anything is written. After that each todo stands alone: `results` says
    for each one whether its line was written, and `success` is true only if all were. Tells nobody and
    changes neither history.log nor the todo's status.
    """
    def bad(why: str) -> dict:
        return {"success": False, "argument_error": True, "error": f"{why}; nothing was recorded"}

    if not isinstance(payload, dict) or set(payload) != {"from", "through", "kinds", "sent"}:
        return bad('expected {"from": ..., "through": ..., "kinds": [...], "sent": [...]}')
    since, through = _aware_time(payload["from"]), _aware_time(payload["through"])
    if since is None or through is None or since > through:
        return bad('"from" and "through" must be ISO times with their offset, the earlier one first')
    kinds = payload["kinds"]
    if not isinstance(kinds, list) or not kinds or not all(isinstance(x, str) and _SENT_KIND_RE.fullmatch(x) for x in kinds):
        return bad('"kinds" must be a list of kinds of change')
    items = payload["sent"]
    if not isinstance(items, list) or not items:
        return bad('"sent" must be a list with at least one todo')
    for item in items:
        if not isinstance(item, dict) or set(item) != {"todo", "to"}:
            return bad('each entry of "sent" needs "todo" and "to", and nothing else')
        if not isinstance(item["todo"], str) or not _SENT_TODO_RE.fullmatch(item["todo"]):
            return bad('"todo" must be a todo id')
        to = item["to"]
        if not isinstance(to, list) or not to or not all(isinstance(x, str) and _SENT_TO_RE.fullmatch(x) for x in to):
            return bad('"to" must be a list of session ids or endpoints')

    now = datetime.now().astimezone()
    upto = min(through, now).isoformat()          # a clock ahead of ours must not hide later changes
    sender = current_session()
    todos = load_todos(include_completed=True)
    refs = build_reference_map(todos)
    results = []
    for item in items:
        try:
            path = resolve_target(item["todo"], todos, refs, strict=True)
            line = " | ".join([now.replace(microsecond=0).isoformat(), _hist_escape(sender).replace("|", "/"),
                               ", ".join(item["to"]), since.isoformat(), upto, ", ".join(kinds)])
            with notes_lock(path), (path / UPDATES_SENT_FILE).open("ab+") as fh:
                if fh.tell():                                  # a line that was cut off must not swallow this one
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) != b"\n":
                        line = "\n" + line
                fh.write((line + "\n").encode("utf-8"))
            results.append({"todo": item["todo"], "success": True})
        except (ValueError, OSError) as e:
            why = str(e) if isinstance(e, ValueError) else f"couldn't write {UPDATES_SENT_FILE} ({e.strerror})"
            results.append({"todo": item["todo"], "success": False, "error": why})
    failed = [r["todo"] for r in results if not r["success"]]
    return {"success": not failed, "results": results,
            **({"error": f"not recorded for {', '.join(failed)}"} if failed else {})}


def _sent_line(line: str) -> "dict | None":
    """One line of updates_sent.log, or None when it isn't whole."""
    fields = [f.strip() for f in line.split("|")]
    if len(fields) != 6 or not fields[1] or not all(_aware_time(fields[i]) for i in (0, 3, 4)):
        return None
    to, kinds = fields[2].split(", "), fields[5].split(", ")
    if not all(_SENT_TO_RE.fullmatch(x) for x in to) or not all(_SENT_KIND_RE.fullmatch(x) for x in kinds):
        return None
    return {"at": fields[0], "by": fields[1], "to": to, "from": fields[3], "through": fields[4], "kinds": kinds}


def ops_last_updates_sent() -> dict:
    """The last sends of every todo that has any, newest last, by the todo's FOLDER name: a few numbers belong to two todos,
    and one of them must not count as told because the other was. A file whose last line can't be read whole is
    named in `unreadable`, never skipped: the caller must then show the todo, not take it for "nothing new"."""
    sent, unreadable = {}, []
    for path in load_todos(include_completed=True):
        try:
            data = (path / UPDATES_SENT_FILE).read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            data = b""
        # An older damaged line is left out: it only means that less counts as told. The last one has to be whole.
        lines = data[:-1].split(b"\n")[-UPDATES_SENT_KEPT:] if data.endswith(b"\n") else [b""]
        got = [_sent_line(x.decode("utf-8", "replace")) for x in lines]
        if got[-1] is None:
            unreadable.append(path.name)
        else:
            sent[path.name] = [x for x in got if x is not None]
    return {"success": True, "sent": sent, "unreadable": unreadable}


def ops_duplicate(identifier: str, new_name: str) -> dict:
    """Duplicate a todo with a new name."""
    if not new_name or not new_name.strip():
        return {"success": False, "error": "New name required"}

    todos = load_todos()
    refs = build_reference_map(todos)
    try:
        path = resolve_target(identifier, todos, refs)
        _require_readable(path, "notes.md")   # todo_1677: before the copy, which rewrites its title and dates

        new_dir = path.parent / f"todo_{new_name}"
        if new_dir.exists():
            return {"success": False, "error": f"Already exists: {new_dir.name}"}

        with _todo_id_lock():
            # mkdir decides whose folder this is: another session may have made it since the check above.
            # Only a folder this call made may be removed again (todo_1677 r1b deleted the other session's todo).
            try:
                new_dir.mkdir()
            except FileExistsError:
                return {"success": False, "error": f"Already exists: {new_dir.name}"}
            try:
                shutil.copytree(path, new_dir, symlinks=True, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns(UPDATES_SENT_FILE))   # nobody was told about the copy (todo_0771)
            except BaseException:           # e.g. a file it may not read: no half-copied todo that looks real
                shutil.rmtree(new_dir, ignore_errors=True)
                raise

        # Update notes.md
        notes_path = new_dir / "notes.md"
        if notes_path.exists():
            # Whole read-modify-write under the lock. This one writes into a dir
            # that was just created, so nothing else can hold it — but locking
            # only the write is the shape that caused the migrate bug, and it is
            # not worth leaving around to be copied.
            with notes_lock(notes_path.parent):
                text = notes_path.read_text()
                today = datetime.now().strftime("%Y-%m-%d")
                text = text.replace(path.name, new_name, 1)
                text = re.sub(r'\*\*Created:\*\* .+', f'**Created:** {today}', text)
                text = re.sub(r'\*\*Updated:\*\* .+', f'**Updated:** {today}', text)
                notes_path.write_text(text)

        run_script("set_status", "triaging", str(new_dir), quiet=True)
        # todo_1666: the bash helper writes no history; the copy's first own line is its Triaging.
        logged = append_history(new_dir, "Triaging", note=f"duplicated from {path.name}")

        # Reload and return
        todos = load_todos()
        refs = build_reference_map(todos)
        inverse_ref = {p: r for r, p in refs.items()}
        todo = todos.get(new_dir)

        return {
            "success": True,
            "todo": todo_to_dict(todo, inverse_ref.get(new_dir, "")) if todo else {},
            "message": f"Duplicated: {new_dir.relative_to(CURRENT_ROOT)}",
            "history": logged,
        }
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        return {"success": False, "error": str(e)}


# === Commands ===

def cmd_kanban(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Show kanban board. Use --all to include Done/Cancelled."""
    include_done = "--all" in args or "--done" in args
    include_cancelled = "--all" in args or "--cancelled" in args
    if include_done or include_cancelled:
        todos = load_todos(include_completed=True)
    return render_kanban(todos, include_done=include_done, include_cancelled=include_cancelled)


def cmd_tree(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Show tree view of todo hierarchy. Use --all to include Done/Cancelled."""
    include_done = "--all" in args or "--done" in args
    return render_tree(todos, include_done=include_done)


# todo_0891: ONE argument parser for `list`, used by text mode AND --json mode. JSON mode used to
# read only --status/--tag/--flag/--assigned and drop everything else, so `--json list Reviewing`
# returned the whole board, shaped like success. Text mode silently skipped unknown flags and a
# second status-like word. Both modes now take the same arguments and refuse what they don't know.
_LIST_VALUE_FLAGS = {"--sort": "sort_key", "--status": "status", "--tag": "tag",
                     "--flag": "flag", "--assigned": "assigned"}
_LIST_BOOL_FLAGS = {"--flat": "flat", "--show-dates": "show_dates", "--dates": "show_dates",
                    "--all": "include_all", "--done": "include_done", "--cancelled": "include_cancelled"}
_LIST_SORTS = ("name", "id", "status", "created", "updated", "ref", "flags")
LIST_USAGE = ("Usage: list [status] [pattern] [--status S] [--tag T] [--flag F] [--assigned URI] "
              "[--sort KEY] [--flat] [--show-dates] [--all | --done | --cancelled]  "
              "(each option at most once, with a non-empty value)")


def _parse_list_args(args: list[str]) -> tuple[dict, str | None]:
    """Parse `list` arguments for both modes. Returns (options, error); error is None when valid.

    A word without a wildcard is the status (code or name); a word with * or ? is the name pattern.
    `status` comes back canonical (resolve_status); `sort_key` is None when not given, so each mode
    keeps its own default order.
    """
    opts = {"status": None, "tag": None, "flag": None, "assigned": None, "name_pattern": None,
            "sort_key": None, "flat": False, "show_dates": False,
            "include_all": False, "include_done": False, "include_cancelled": False}
    positional_status = None
    seen: set[str] = set()
    i = 0
    while i < len(args):
        arg = args[i]
        name, eq, value = arg.partition("=")
        if name in _LIST_VALUE_FLAGS:
            if not eq:
                # A following option is never taken as this one's value (`--tag --all`).
                if i + 1 >= len(args) or args[i + 1].startswith("--"):
                    return opts, f"{name} needs a value"
                i += 1
                value = args[i]
            if not value.strip():
                return opts, f"{name} needs a non-empty value"
            if name in seen:
                # A repeat would silently replace the first value, unvalidated.
                return opts, f"{name} given more than once"
            seen.add(name)
            opts[_LIST_VALUE_FLAGS[name]] = value
        elif arg in _LIST_BOOL_FLAGS:
            opts[_LIST_BOOL_FLAGS[arg]] = True
        elif arg.startswith("--"):
            return opts, f"unrecognised flag: {arg}"
        elif "*" in arg or "?" in arg:
            if opts["name_pattern"] is not None:
                return opts, f"only one name pattern is allowed, got {opts['name_pattern']!r} and {arg!r}"
            opts["name_pattern"] = arg
        elif positional_status is None:
            positional_status = arg
        else:
            return opts, (f"unexpected extra argument {arg!r}: list takes one status and one name "
                          f"pattern, and a name pattern needs a wildcard (e.g. '*{arg}*')")
        i += 1

    try:
        given = opts["status"]
        if given is not None:
            opts["status"] = resolve_status(given)
        if positional_status is not None:
            positional = resolve_status(positional_status)
            if opts["status"] is not None and opts["status"] != positional:
                return opts, f"two different statuses given: {positional_status!r} and --status {given!r}"
            opts["status"] = positional
    except ValueError as error:
        return opts, str(error)

    sort_key = opts["sort_key"]
    if sort_key is not None:
        if sort_key not in _LIST_SORTS:
            return opts, f"Unknown sort key: {sort_key}. Valid: {', '.join(_LIST_SORTS)}"
        if sort_key == "id":
            opts["sort_key"] = "name"  # "id" and "name" both sort by todo directory name
    return opts, None


def cmd_list(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """List todos, optionally filtered by status.

    Args:
        args: Command arguments, parsed by _parse_list_args (the same parser --json list uses).
        todos: Dict of path to Todo objects.
        refs: Reference map.

    Returns:
        Formatted table string.
    """
    opts, error = _parse_list_args(args)
    if error:
        return bad_args(f"Error: {error}. {LIST_USAGE}")
    status_filter = opts["status"]
    sort_key = opts["sort_key"] or "name"
    show_all = opts["include_all"]
    show_done = opts["include_done"]
    show_cancelled = opts["include_cancelled"]

    # Auto-show dates when sorting by date fields
    show_dates = opts["show_dates"] or sort_key in ("created", "updated")

    # Reload with completed/ if needed
    if show_all or show_done or show_cancelled or status_filter in ("Done", "Cancelled"):
        todos = load_todos(include_completed=True)

    # Apply status filter
    if status_filter:
        filtered = [t for t in todos.values() if t.status == status_filter]
    elif show_all:
        filtered = list(todos.values())
    else:
        excluded = set()
        if not show_done:
            excluded.add("Done")
        if not show_cancelled:
            excluded.add("Cancelled")
        filtered = [t for t in todos.values() if t.status not in excluded]

    # Apply name pattern filter
    if opts["name_pattern"]:
        filtered = [t for t in filtered
                    if fnmatch.fnmatch(t.name.lower(), opts["name_pattern"].lower())]

    # Apply assigned URI, tag and flag filters
    if opts["assigned"]:
        filtered = [t for t in filtered if opts["assigned"] in t.assigned]
    if opts["tag"]:
        filtered = [t for t in filtered if opts["tag"] in t.tags]
    if opts["flag"]:
        filtered = [t for t in filtered if opts["flag"] in t.flags]

    return format_table(filtered, sort_key=sort_key, indent_children=not opts["flat"],
                        show_dates=show_dates)


def _find_all_matches(token: str, todos: dict[Path, Todo], refs: dict[str, Path]) -> list[Path]:
    """Find ALL todos matching a token, not just the first.

    Used by cmd_view to surface duplicate IDs.
    """
    matches = []
    # Reference code — unique by definition
    upper = token.upper()
    if upper in refs:
        return [refs[upper]]

    # Name / number matching — collect all
    for path in todos:
        name = path.name
        if name == token:
            matches.append(path)
        elif name == f"todo_{token}" or name == f"task_{token}":
            matches.append(path)
        elif token.isdigit():
            num_str = token.zfill(4)
            if name.startswith(f"todo_{num_str}_") or name.startswith(f"task_{num_str}_"):
                matches.append(path)

    if matches:
        return matches

    # Partial / substring match
    lower = token.lower()
    for path in todos:
        if lower in path.name.lower():
            matches.append(path)
    return matches


def cmd_view(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """View detailed info about a todo. Searches completed/trash if not found in active."""
    if not args:
        return bad_args("Usage: view <ref|path>")

    # Check for duplicates by finding all matches
    all_todos = load_todos(include_completed=True, include_trash=True)
    all_refs = build_reference_map(all_todos)
    matches = _find_all_matches(args[0], all_todos, all_refs)

    if not matches:
        return fail(f"Todo not found: {args[0]}")

    if len(matches) == 1:
        todo = all_todos.get(matches[0])
        if not todo:
            return fail(f"Todo not in cache: {args[0]}")
        return view_todo_detail(todo, all_refs, all_todos)

    # Multiple matches — show all with duplicate warning
    parts = [c(f"Found {len(matches)} todos matching '{args[0]}':", Colors.YELLOW), ""]
    for i, path in enumerate(matches, 1):
        todo = all_todos.get(path)
        if todo:
            rel = str(path.relative_to(CURRENT_ROOT))
            parts.append(c(f"--- Match {i}: {rel} ---", Colors.CYAN))
            parts.append(view_todo_detail(todo, all_refs, all_todos))
            parts.append("")
    return "\n".join(parts)


def cmd_status(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Change todo status. Usage: status <new_status> <ref> [ref2 ...] [--note <text>]"""
    # Extract optional --note <text> (so transitions can be annotated in history.log)
    note = ""
    if "--note" in args:
        i = args.index("--note")
        note = args[i + 1] if i + 1 < len(args) else ""
        args = args[:i] + args[i + 2:]

    # todo_0718: --override "<reason>" bypasses the transition policy (logged loudly to history).
    override = ""
    if "--override" in args:
        i = args.index("--override")
        override = args[i + 1] if i + 1 < len(args) else ""
        args = args[:i] + args[i + 2:]

    if len(args) < 2:
        return bad_args("Usage: status <new_status> <ref> [ref2 ...] [--note <text>] [--override <reason>]")

    # First arg is the status, remaining are identifiers
    new_status_input = args[0]
    identifiers = args[1:]

    try:
        resolved = resolve_status(new_status_input)
    except ValueError as e:
        # An unusable status VALUE is a bad argument (2), not a failed operation.
        # It is validated up front, before any todo is touched, and is distinct
        # from a per-ref resolution failure inside the loop below (1).
        # (todo_0740 review)
        return bad_args(str(e))

    results = []
    for identifier in identifiers:
        try:
            path = resolve_target(identifier, todos, refs)
            # Capture the prior status so we only record a history entry on a real change
            existing_status = next((p.stem for p in path.glob("*.status")), None)

            # todo_0718: gate the transition BEFORE touching the marker (same gate as ops_status).
            ok, reason, hist_note = enforce_transition(
                path, existing_status, resolved, note=note, override=override)
            if not ok:
                results.append(fail(f"  ✗ {path.name}: {reason}"))
                continue

            run_script("set_status", resolved.lower(), str(path))

            # Append-only history on an actual transition
            if existing_status != resolved:
                append_history(path, resolved, note=hist_note)

            # Clear flags when completing or cancelling
            if resolved in ("Done", "Cancelled"):
                for flag_file in path.glob("*.flag"):
                    flag_file.unlink()

            results.append(c(f"  ✓ {path.name} → {resolved}", Colors.GREEN))
            skipped = _skipped_check_note(path, existing_status, resolved, override)   # todo_1677
            if skipped:
                results.append(c(f"    Warning: {skipped}", Colors.YELLOW))
        except (ValueError, subprocess.CalledProcessError) as e:
            # A per-item failure in a BATCH still has to move the exit code —
            # these are appended rather than returned, so the fail() conversion
            # of `return` sites did not cover them. If any item fails the command
            # failed, even when other items succeeded. (todo_0740)
            results.append(fail(f"  ✗ {identifier}: {e}"))

    if len(results) == 1:
        return results[0].strip()
    return "\n".join(results)


def cmd_flag(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Add or remove flags. Usage: flag add|remove <ref> <flag_name>"""
    if len(args) < 3:
        return bad_args("Usage: flag add|remove <ref> <flag_name>")

    action, ref, flag_name = args[0], args[1], args[2]
    # Enumerated argument, validated where the caller's input is known — otherwise
    # a bad action returns a generic failure (1) for an argument error (2).
    # (todo_0740 review 2)
    if action.lower() not in ("add", "remove"):
        return bad_args(f"Unknown action: {action}. Valid: add, remove")
    result = ops_flag(action, ref, flag_name)
    if not result["success"]:
        return ops_failed(result)
    if result.get("already_exists"):
        return c(f"Flag already exists: {result['flag']} on {result['todo_id']}", Colors.YELLOW)
    if result.get("not_found"):
        return c(f"Flag not present: {result['flag']} on {result['todo_id']}", Colors.YELLOW)
    return c(f"Flag {action}ed: {result['flag']} on {result['todo_id']}", Colors.GREEN)


def cmd_priority(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Set a todo's priority. Usage: priority <High|Normal|Low> <ref>"""
    if len(args) < 2:
        return bad_args("Usage: priority <High|Normal|Low> <ref>")
    level, ref = args[0], args[1]
    # An enumerated argument is validated HERE, where the caller's input is known.
    # Leaving it to ops_* returns a generic failure (1) for what is really a bad
    # argument (2). (todo_0740 review 2)
    if level.capitalize() not in ("High", "Normal", "Low"):
        return bad_args(f"Unknown priority: {level}. Valid: High, Normal, Low")
    result = ops_priority(level, ref)
    if not result["success"]:
        return ops_failed(result)
    return c(f"Priority set: {result['priority']} on {result['todo_id']}", Colors.GREEN)


def cmd_tag(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Add or remove tags. Usage: tag add|remove <ref> <tag_name>"""
    if len(args) < 3:
        return bad_args("Usage: tag add|remove <ref> <tag_name>")

    action, ref, tag_name = args[0], args[1], args[2]
    # Enumerated argument, validated where the caller's input is known — otherwise
    # a bad action returns a generic failure (1) for an argument error (2).
    # (todo_0740 review 2)
    if action.lower() not in ("add", "remove"):
        return bad_args(f"Unknown action: {action}. Valid: add, remove")
    result = ops_tag(action, ref, tag_name)
    if not result["success"]:
        return ops_failed(result)
    if result.get("already_exists"):
        return c(f"Tag already exists: {result['tag']} on {result['todo_id']}", Colors.YELLOW)
    if result.get("not_found"):
        return c(f"Tag not present: {result['tag']} on {result['todo_id']}", Colors.YELLOW)
    return c(f"Tag {action}ed: {result['tag']} on {result['todo_id']}", Colors.GREEN)


def _hist_warn(result: dict) -> str:
    """todo_1666: say so when the change happened but its history line couldn't be written."""
    if result.get("history") is False:
        return "\n" + c(f"Warning: the change was made but history.log could not be written for "
                        f"{result.get('todo_id', 'this todo')}", Colors.YELLOW)
    return ""


def cmd_assign(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Assign a URI to a todo. Usage: assign <ref> <uri>"""
    if len(args) < 2:
        return bad_args("Usage: assign <ref> <uri>")
    result = ops_assign(args[0], args[1])
    if not result["success"]:
        return ops_failed(result)
    if result.get("already_assigned"):
        return c(f"Already assigned: {result['uri']} on {result['todo_id']}", Colors.YELLOW)
    line = c(f"Assigned: {result['uri']} to {result['todo_id']}", Colors.GREEN)
    if result.get("warning"):
        line += "\n" + c(f"Warning: {result['warning']}", Colors.YELLOW)
    return line + _hist_warn(result)


def cmd_unassign(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Remove a URI assignment from a todo. Usage: unassign <ref> <uri>"""
    if len(args) < 2:
        return bad_args("Usage: unassign <ref> <uri>")
    result = ops_unassign(args[0], args[1])
    if not result["success"]:
        return ops_failed(result)
    if result.get("not_assigned"):
        return c(f"Not assigned: {result['uri']} on {result['todo_id']}", Colors.YELLOW)
    return c(f"Unassigned: {result['uri']} from {result['todo_id']}", Colors.GREEN) + _hist_warn(result)


def _parse_move_session(args: list[str]) -> dict:
    """The answer of move-session for these arguments, for both modes."""
    ids = [a for a in args if a != "--dry-run"]
    if len(ids) != 2 or any(a.startswith("-") for a in ids):
        return {"success": False, "argument_error": True, "error": _MOVE_SESSION_USAGE}
    return ops_move_session(*ids, dry_run="--dry-run" in args)


def cmd_move_session(args: list[str]) -> str:
    """Move all open assignments and reviews of one session to another (todo_2203)."""
    r = _parse_move_session(args)
    if "assignments" not in r:
        return ops_failed(r)
    lines = [f"{r['from']} -> {r['to']}" + ("  (dry run: nothing changed)" if r["dry_run"] else "")]
    for kind, label in (("assignments", "assigned"), ("reviewers", "reviewer of")):
        k = r[kind]
        lines.append(f"{label}: {k['found']} found, {k['moved']} moved, {len(k['failed'])} failed"
                     + (f", {len(k['gone'])} no longer there" if k["gone"] else ""))
        lines += [f"  {name}" for name in k["todos"]]
        lines += [f"  NOT MOVED {where}: {why}" for where, why in k["errors"].items()]
    lines += [f"NOT LISTED {what}" for what in r.get("unread", [])]
    lines += [f"moved, but not written to history.log: {name}" for name in r.get("not_logged", [])]
    text = "\n".join(lines)
    return text if r["success"] else fail(text)


def cmd_reviewer(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Name, replace, remove, preview or list reviewers (todo_1421)."""
    # Contract §2 / DESIGN rule 5: named flags, order-independent, --uri repeatable for `set`
    # (RuntimeGate F1). The positional form `reviewer <verb> <ref> <uri...>` is kept as an addition.
    args = list(args)
    override = _pop_flag(args, "--override") or ""
    ident = _pop_flag(args, "--id")
    flag_uris = []
    while (u := _pop_flag(args, "--uri")) is not None:
        flag_uris.append(u)
    usage = ("Usage: reviewer add|remove|check --id <ref> --uri <uri> | reviewer set --id <ref> [--uri <uri> ...] "
             "| reviewer show --id <ref>   [--override <reason>] on add/set; positional <ref> <uri> also accepted")
    if not args or args[0] not in ("add", "set", "remove", "check", "show"):
        return bad_args(usage)
    action, rest = args[0], args[1:]
    if ident is None and rest:
        ident, rest = rest[0], rest[1:]
    uris = flag_uris + rest
    arity_ok = ident is not None and {"show": not uris, "set": True}.get(action, len(uris) == 1)
    if not arity_ok:
        return bad_args(usage)
    args = [action, ident, *uris]                                   # normalised for the branches below
    if action == "set":
        result = ops_reviewer_set(args[1], args[2:], override=override)
        if not result["success"]:
            return ops_failed(result)
        suffix = " (OVERRIDE logged)" if result.get("overridden") else ""
        return c(f"Reviewers for {result['todo_id']}: {', '.join(result['reviewer']) or '(none)'}{suffix}",
                 Colors.GREEN) + _hist_warn(result)
    if action == "check":
        result = ops_reviewer_check(args[1], args[2])
        if not result["success"]:
            return ops_failed(result)
        if result["allowed"]:
            return c(f"Allowed: {result['uri']} may review {result['todo_id']}", Colors.GREEN)
        how = " (needs --override)" if result["override_would_be_required"] else ""
        return c(f"WOULD REFUSE{how}: {result['would_refuse_reason']}", Colors.YELLOW)
    if action == "show":
        result = ops_reviewer_show(args[1])
        if not result["success"]:
            return ops_failed(result)
        if result.get("load_error"):
            return c(f"Reviewers unreadable for {result['todo_id']}: {result['load_error']}", Colors.YELLOW)
        if not result["reviewer"]:
            return c(f"No reviewer for {result['todo_id']}", Colors.DIM)
        lines = [c(f"Reviewers for {result['todo_id']}:", Colors.BOLD)]
        lines += [f"  {c(r, Colors.CYAN)}" for r in result["reviewer"]]
        lines += [c(f"  Conflict: {x['uri']} is also an {x['reason']}", Colors.YELLOW) for x in result["conflicts"]]
        return "\n".join(lines)
    if action == "add":
        result = ops_reviewer_add(args[1], args[2], override=override)
        if not result["success"]:
            return ops_failed(result)
        if result.get("already_reviewer"):
            return c(f"Already a reviewer: {result['uri']} on {result['todo_id']}", Colors.YELLOW)
        suffix = " (OVERRIDE logged)" if result.get("overridden") else ""
        return c(f"Reviewer added: {result['uri']} on {result['todo_id']}{suffix}", Colors.GREEN) + _hist_warn(result)
    result = ops_reviewer_remove(args[1], args[2])
    if not result["success"]:
        return ops_failed(result)
    if result.get("not_reviewer"):
        return c(f"Not a reviewer: {result['uri']} on {result['todo_id']}", Colors.YELLOW)
    return c(f"Reviewer removed: {result['uri']} from {result['todo_id']}", Colors.GREEN) + _hist_warn(result)


def cmd_assigned(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """List current assignments for a todo. Usage: assigned <ref>"""
    if not args:
        return bad_args("Usage: assigned <ref>")
    result = ops_assigned(args[0])
    if not result["success"]:
        return ops_failed(result)
    assigned = result["assigned"]
    if result.get("load_error"):
        return c(f"Owners unreadable for {result['todo_id']}: {result['load_error']}", Colors.YELLOW)
    if not assigned:
        return c(f"No assignments for {result['todo_id']}", Colors.DIM)
    lines = [c(f"Assignments for {result['todo_id']}:", Colors.BOLD)]
    for uri in assigned:
        lines.append(f"  {c(uri, Colors.CYAN)}")
    return "\n".join(lines)


def cmd_create_light(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """create-light <name> [--summary s] [--status s] [--source src]"""
    if not args:
        return bad_args("Usage: create-light <name> [--summary <s>] [--status <s>] "
                 "[--source agent|backfill|manual]")
    name = args[0]
    # Same positional-name guard as `create`: a flag is never a name. Without it
    # `create-light --title "Real Title"` silently makes a todo called "--title".
    # (todo_0739)
    if name.startswith("--"):
        return bad_args(f"Error: the first argument must be the todo NAME, but got the "
                 f"flag '{name}'. The name is positional and there is no --title "
                 f"option:\n  create-light \"My Todo Title\" [--summary <s>]")
    rest = list(args[1:])
    summary = _pop_flag(rest, "--summary") or ""
    status = _pop_flag(rest, "--status") or "triaging"
    source = _pop_flag(rest, "--source") or "agent"
    created_by = _pop_flag(rest, "--by") or ""
    # Refuse before mutating, same reasoning as `create`. (todo_0740 review 2)
    if rest:
        dropped = " ".join(repr(a) for a in rest)
        return bad_args(f"Error: unexpected extra argument(s): {dropped} — the name "
                        f"is a SINGLE argument, so quote it if it contains spaces. "
                        f"Nothing was created.")
    result = ops_create_light(name=name, summary=summary, status=status,
                              source=source, created_by=created_by)
    if result["success"]:
        return c(f"✓ {result['message']}", Colors.GREEN)
    return ops_failed(result)


def cmd_history(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """history <ref>  — show the append-only status trail."""
    if not args:
        return bad_args("Usage: history <ref>")
    result = ops_history(args[0])
    if not result["success"]:
        return ops_failed(result)
    entries = result["history"]
    if not entries:
        return c(f"No history for {result['todo_id']}", Colors.DIM)
    lines = [c(f"History — {result['todo_id']}", Colors.BOLD)]
    for e in entries:
        status = colored_status(e["status"]) if e["status"] in STATUS_COLORS else e["status"]
        note = e["note"]
        if e["status"] == "notify":
            note = _describe_notify(entries, note)
        lines.append(f"  {c(e['ts'], Colors.DIM)}  {status}  "
                     f"{c(e['session'], Colors.CYAN)}  {note}")
    return "\n".join(lines)


_COMMITS_USAGE = "Usage: commits <ref>"


def cmd_commits(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """commits <ref>  — the todo's commits, by commit ID."""
    if len(args) != 1:
        return bad_args(_COMMITS_USAGE)
    result = ops_commits(args[0])
    if not result["success"]:
        return ops_failed(result)
    state = {True: "", False: "  (NOT PUBLISHED)", None: "  (could not be checked)"}
    lines = [c(f"Commits — {result['todo_id']}", Colors.BOLD)]
    lines += [f"  {c(x['ts'] or '(no date)', Colors.DIM)}  {x['repo']} {x['sha'][:9]}  {x['subject'] or ''}{state[x['published']]}"
              for x in result["commits"]] or ["  none found"]
    lines.append(c(f"  Searched: {', '.join(result['searched']) or 'nothing'}", Colors.DIM))
    lines += [c(f"  NOT READ: {u['repo']}: {u['error']}", Colors.RED) for u in result["unread"]]
    if result["same_number"]:
        lines.append(f"  Note: {', '.join(result['same_number'])} has the same number, so some of these commits may be for that one")
    return "\n".join(lines)


_COMMENT_USAGE = ("Usage: comment <ref> --text <comment> [--session <who>] "
                  "[--reply-to <comment_id>] [--comment-id <8 hex>] [--wait]")


def _describe_notify(entries: list[dict], note: str) -> str:
    """A notify line in words, with a pending one past its bound shown as
    "unconfirmed (no result after N s)" (todo_1631 C2)."""
    m = _NOTIFY_PREFIX_RE.match(note or "")
    if not m:
        return note
    cid = m.group(1)
    try:
        rec = json.loads(m.group(2))
    except ValueError:
        return note
    if rec.get("state") == "pending":
        st = comment_notify_state(entries, cid)
        if st.get("state") == "unconfirmed":
            return f"[{cid}] unconfirmed ({st.get('detail')})"
        if st.get("state") == "done":
            return f"[{cid}] notifying {len(rec.get('recipients') or [])} (finished below)"
        return f"[{cid}] notifying {len(rec.get('recipients') or [])}: {', '.join(rec.get('recipients') or [])}"
    parts = []
    if rec.get("sent"):
        parts.append("notified " + ", ".join(rec["sent"]))
    for f in rec.get("failed") or []:
        parts.append(f"NOT notified {f.get('to')} ({f.get('error')})")
    for f in rec.get("unconfirmed") or []:
        parts.append(f"unconfirmed {f.get('to')} ({f.get('error')})")
    return f"[{cid}] " + ("; ".join(parts) or "nobody to notify")


def cmd_notify_comment(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """notify-comment <ref> <comment_id>  — the detached notifier (internal; todo_1631)."""
    if len(args) != 2:
        return bad_args("Usage: notify-comment <ref> <comment_id>")
    result = ops_notify_comment(args[0], args[1])
    if not result["success"]:
        return ops_failed(result)
    return result.get("skipped") or "notified"


def cmd_comment(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """comment <ref> --text <comment> [--session <who>] [--reply-to <comment_id>] [--comment-id <id>] [--wait]

    Add a comment to a todo. Appended to history.log (status 'comment'); does NOT
    change the todo's status. --reply-to nests it under an existing comment.
    Reads the comment from stdin when --text is omitted. --comment-id makes a
    retry safe (todo_1631). The assignees are notified in the background unless
    --wait is given.
    """
    if not args:
        return bad_args(_COMMENT_USAGE)
    ref = args[0]
    text = ""
    session = ""
    reply_to = ""
    comment_id = ""
    wait = False
    i = 1
    while i < len(args):
        if args[i] == "--text" and i + 1 < len(args):
            text = args[i + 1]; i += 2
        elif args[i] == "--session" and i + 1 < len(args):
            session = args[i + 1]; i += 2
        elif args[i] == "--reply-to" and i + 1 < len(args):
            reply_to = args[i + 1]; i += 2
        elif args[i] == "--comment-id" and i + 1 < len(args):
            comment_id = args[i + 1]; i += 2
        elif args[i] == "--wait":
            wait = True; i += 1
        else:
            # Refuse rather than skip: a mistyped flag used to vanish silently,
            # the same class of defect create refuses for (todo_0740, todo_1631).
            return bad_args(f"Error: unexpected argument {args[i]!r} — nothing was added. "
                            + _COMMENT_USAGE)
    if not text and not sys.stdin.isatty():
        text = sys.stdin.read()
    result = ops_comment(ref, text, session, reply_to, comment_id=comment_id, wait=wait)
    if not result["success"]:
        return ops_failed(result)
    if result.get("duplicate"):
        return c(f"Comment {result['comment_id']} is already on {result['todo_id']}; "
                 "not added again.", Colors.GREEN)
    lines = [c(f"Comment added to {result['todo_id']} ({result['comment_id']})", Colors.GREEN)]
    if result.get("self_exclusion_degraded"):   # todo_1757
        lines.append(c(f"  ⚠ You may be notified of your own comment: "
                       f"{result['self_exclusion_degraded']}.", Colors.YELLOW))
    n = result.get("notify") or {}
    if n.get("state") == "pending":
        who = ", ".join(n.get("recipients") or [])
        lines.append(c(f"  → notifying {len(n.get('recipients') or [])} recipient(s) in the "
                       f"background: {who} (todos-mgr history {result['todo_id']} shows the outcome)",
                       Colors.DIM))
        return "\n".join(lines)
    if n.get("unconfirmed"):
        for f in n["unconfirmed"]:
            lines.append(c(f"  ? unconfirmed: {f['to']} — {f['error']}", Colors.DIM))
    # Say WHO was told, every time. The defect this fixes is a comment that looks
    # delivered and reaches nobody, so "added" on its own is exactly the reassuring
    # half-truth to avoid: a rejection nobody was told about must not read as done.
    # (todo_0738)
    n = result.get("notify") or {}
    if n.get("sent"):
        lines.append(c(f"  → notified: {', '.join(n['sent'])}", Colors.DIM))
    if n.get("failed"):
        for f in n["failed"]:
            lines.append(c(f"  ⚠ NOT notified: {f['to']} — {f['error']}", Colors.YELLOW))
        lines.append(c("  The comment was saved, but the assignee was not told. "
                       "Tell them directly.", Colors.YELLOW))
    if result.get("owners_unreadable"):
        lines.append(c(f"  ⚠ Nobody was notified: {result['owners_unreadable']}. Tell them directly.",
                       Colors.YELLOW))
    elif not n.get("recipients"):
        lines.append(c("  ⚠ Nobody was notified — this todo has no assignee "
                       "(or you are its only assignee). If this was a rejection, "
                       "assign it or tell them directly.", Colors.YELLOW))
    return "\n".join(lines)


# === notes.md convention migration (todo_0381) ===
# Retro-fits legacy flat-`##` notes.md into the subtab/section convention:
#   `## Contents` (subtab) + `### <Section>` (section). Fields (title, created,
#   status, tags, owner) are engine-owned and stripped from notes bodies — they
#   live in origin.yml / <Status>.status / *.tag / assigned.yml / history.log.

# Metadata lines to strip from the preamble: any heading (the `# Title`) plus the
# `**Created:**/**Updated:**/**Status:**/**Owner:**`-style key lines.
_MIGRATE_META_LINE = re.compile(
    r'^\s*(?:#{1,6}\s.*|[*_]{0,2}\s*'
    r'(?:created|updated|last[ _]updated|status|owner|assigned|id|ref|priority)'
    r'\s*[:*_].*)$', re.I)
# System/provenance sections that are NOT user content (data lives in origin.yml
# / <Status>.status) → dropped during migration.
_MIGRATE_DROP_SECTION = re.compile(r'^\s*(origin|status)\s*$', re.I)
# Detect an already-structured file (idempotency guard).
_MIGRATE_CANON_TAB = re.compile(r'^##\s+(contents|activities|links|files)\b',
                                re.I | re.M)
_MIGRATE_HTML_COMMENT = re.compile(r'<!--.*?-->', re.DOTALL)


def _migrate_strip_comments(text: str) -> str:
    """Remove HTML-comment template guides."""
    return _MIGRATE_HTML_COMMENT.sub('', text)


def _migrate_parse_flat(md: str) -> tuple[str, list[tuple[str, str]]]:
    """Split notes into (preamble, [(section_name, body), ...]) on flat `##`."""
    lines = md.split('\n')
    first = next((i for i, l in enumerate(lines) if re.match(r'^##\s+', l)), -1)
    if first == -1:
        return md.strip(), []
    preamble = '\n'.join(lines[:first]).strip()
    secs: list[tuple[str, str]] = []
    cur: tuple[str, list[str]] | None = None
    for l in lines[first:]:
        h = re.match(r'^##\s+(.*)$', l)
        if h:
            if cur:
                secs.append((cur[0], '\n'.join(cur[1]).strip()))
            cur = (h.group(1).strip(), [])
        elif cur is not None:
            cur[1].append(l)
    if cur:
        secs.append((cur[0], '\n'.join(cur[1]).strip()))
    return preamble, secs


def _migrate_strip_meta(text: str) -> str:
    """Drop metadata lines (title heading + Created/Status/Owner keys)."""
    return '\n'.join(l for l in text.split('\n')
                     if not _MIGRATE_META_LINE.match(l)).strip()


def migrate_notes_content(md: str) -> tuple[str, bool]:
    """Transform legacy notes.md into the subtab convention.

    Returns (new_md, changed). Idempotent: a file already carrying a canonical
    `## Contents/Activities/Links/Files` heading is returned unchanged.
    All non-empty section bodies are preserved verbatim; only the `# Title` +
    metadata block, HTML-comment guides, and system `## Origin`/`## Status`
    sections are removed.
    """
    if _MIGRATE_CANON_TAB.search(md):
        return md, False
    preamble, secs = _migrate_parse_flat(md)
    intro = _migrate_strip_meta(_migrate_strip_comments(preamble)).strip()
    out: list[str] = ['## Contents']
    if intro:
        out += ['', '### Summary', '', intro]
    for name, body in secs:
        if _MIGRATE_DROP_SECTION.match(name):
            continue
        body = _migrate_strip_comments(body).strip()
        out += ['', f'### {name}']
        if body:
            out += ['', body]
    new = '\n'.join(out).rstrip() + '\n'
    return new, True


def _migrate_real_bodies(md: str) -> list[str]:
    """Real (non-comment, non-system) content blocks that MUST survive migration.

    Used as a data-loss safety net: every returned string must appear in the
    migrated output or the todo is skipped for manual review.
    """
    preamble, secs = _migrate_parse_flat(md)
    bodies: list[str] = []
    intro = _migrate_strip_meta(_migrate_strip_comments(preamble)).strip()
    if intro:
        bodies.append(intro)
    for name, body in secs:
        if _MIGRATE_DROP_SECTION.match(name):
            continue
        b = _migrate_strip_comments(body).strip()
        if b:
            bodies.append(b)
    return bodies


def _migrate_notes_created(notes_text: str) -> str:
    """Extract a `**Created:** <date>` value from a notes.md body, or ''.

    Used as a created_at fallback when a todo has no history.log — the notes
    metadata block is the only creation-date record, and migration strips it, so
    the date must be captured into origin.yml first.
    """
    m = re.search(r'^\s*\*{0,2}\s*Created\s*:?\s*\*{0,2}\s*(\S.*?)\s*$',
                  notes_text, re.I | re.M)
    return m.group(1).strip() if m else ''


def _migrate_backfill_origin(todo_dir: Path, dry_run: bool,
                             fallback_ts: str = '') -> str:
    """Backfill origin.yml created_at. Returns a note describing the action.

    created_at source order: the first history.log line's timestamp, then `fallback_ts`
    (typically the notes `**Created:**` date). origin.yml is created if absent
    (source: unknown). Existing origin fields are never overwritten.

    A "section" line (todo_1398 override) or a "commit" line (todo_1665) is skipped: on a legacy todo
    with no history it can be the log's first line, and it says nothing about when the todo was created.
    """
    origin = read_origin(todo_dir)
    hist = [e for e in read_history(todo_dir) if e.get("status") not in ("section", "commit")]
    created = (hist[0]['ts'] if hist else '') or fallback_ts
    src = 'history' if hist else ('notes' if fallback_ts else 'n/a')
    origin_file = todo_dir / 'origin.yml'
    if not origin_file.exists():
        if not dry_run:
            new: dict = {}
            if created:
                new['created_at'] = created
            new['source'] = 'unknown'
            write_origin(todo_dir, new)
        return (f"origin.yml created (created_at={created or 'n/a'} [{src}], "
                f"source=unknown)")
    if not origin.get('created_at'):
        if created:
            if not dry_run:
                origin['created_at'] = created
                write_origin(todo_dir, origin)
            return f"origin.yml created_at backfilled ({created} [{src}])"
        return "origin.yml lacks created_at, no ts available (skipped)"
    return ""


def cmd_migrate(args: list[str], todos: dict[Path, Todo],
                refs: dict[str, Path]) -> str:
    """Migrate notes.md to the subtab convention + backfill origin.yml.

    Usage: migrate <ref> | migrate --all  [--dry-run]
    """
    dry_run = '--dry-run' in args
    do_all = '--all' in args
    positional = [a for a in args if not a.startswith('--')]

    if do_all:
        targets = sorted(todos.keys(), key=lambda p: p.as_posix())
    elif positional:
        try:
            targets = [resolve_target(positional[0], todos, refs)]
        except ValueError as e:
            return fail(str(e))
    else:
        return bad_args("Usage: migrate <ref> | migrate --all  [--dry-run]")

    migrated = skipped = errors = origin_actions = 0
    flagged: list[str] = []
    lines: list[str] = []
    header = "DRY-RUN migrate" if dry_run else "migrate"
    lines.append(c(f"=== {header} ({len(targets)} todo(s)) ===", Colors.BOLD))

    for path in targets:
        name = path.name
        notes_path = path / 'notes.md'
        damage = _damage_refusal(path, "notes.md", "origin.yml", "history.log")   # todo_1677: skip it, not the run
        if damage:
            errors += 1
            flagged.append(damage)
            lines.append(c(f"  ERROR {damage}", Colors.RED))
            continue
        # Read notes first so the `**Created:**` date can seed origin.yml before
        # migration strips it (the only creation record for history-less todos).
        old = notes_path.read_text() if notes_path.exists() else ''
        fallback_created = _migrate_notes_created(old)

        # --- origin.yml backfill (independent of notes structure) ---
        try:
            origin_note = _migrate_backfill_origin(path, dry_run, fallback_created)
        except Exception as e:  # noqa: BLE001 — never let one todo abort the run
            origin_note = f"origin error: {e}"
        if origin_note and 'skipped' not in origin_note and 'error' not in origin_note:
            origin_actions += 1

        # --- notes.md structure migration ---
        if not notes_path.exists():
            skipped += 1
            lines.append(c(f"  SKIP {name}: no notes.md", Colors.DIM)
                         + (f"  [{origin_note}]" if origin_note else ""))
            continue
        if not old.strip():
            skipped += 1
            lines.append(c(f"  SKIP {name}: empty notes.md", Colors.DIM)
                         + (f"  [{origin_note}]" if origin_note else ""))
            continue
        try:
            new, changed = migrate_notes_content(old)
        except Exception as e:  # noqa: BLE001
            errors += 1
            flagged.append(f"{name}: transform error: {e}")
            lines.append(c(f"  ERROR {name}: {e}", Colors.RED))
            continue

        if not changed:
            skipped += 1
            lines.append(c(f"  skip {name}: already structured", Colors.DIM)
                         + (f"  [{origin_note}]" if origin_note else ""))
            continue

        # Data-loss safety net: every real body block must survive.
        missing = [b for b in _migrate_real_bodies(old) if b not in new]
        if missing:
            errors += 1
            flagged.append(f"{name}: content-preservation check failed "
                           f"({len(missing)} block(s) missing) — manual review")
            lines.append(c(f"  FLAG {name}: preservation check failed, skipped",
                           Colors.RED))
            continue

        if dry_run:
            migrated += 1
            lines.append(c(f"  would migrate {name}", Colors.GREEN)
                         + (f"  [{origin_note}]" if origin_note else ""))
            lines.append(c("    --- BEFORE ---", Colors.DIM))
            lines.append(indent(old.strip(), "    "))
            lines.append(c("    --- AFTER ---", Colors.DIM))
            lines.append(indent(new.strip(), "    "))
        else:
            # Re-read and re-derive INSIDE the lock. `old` was read before the
            # origin backfill ran, so a sibling writer (append_note, set-notes,
            # an interactive edit) can land in between — and writing a transform
            # of stale text erases them. Review reproduced exactly that: a
            # concurrent append vanished under a migrate that had already read.
            with notes_lock(notes_path.parent):
                current = notes_path.read_text()
                fresh, fresh_changed = migrate_notes_content(current)
                if not fresh_changed:
                    skipped += 1
                    lines.append(c(f"  skip {name}: changed under us, already "
                                   f"structured", Colors.DIM))
                    continue
                still_missing = [b for b in _migrate_real_bodies(current)
                                 if b not in fresh]
                if still_missing:
                    errors += 1
                    flagged.append(f"{name}: content-preservation check failed on "
                                   f"re-read ({len(still_missing)} block(s) missing) "
                                   f"— manual review")
                    lines.append(c(f"  FLAG {name}: preservation check failed on "
                                   f"re-read, skipped", Colors.RED))
                    continue
                notes_path.write_text(fresh)
                _note_text_change(notes_path.parent, "migrated", current.encode("utf-8"), fresh.encode("utf-8"))
            migrated += 1
            lines.append(c(f"  migrated {name}", Colors.GREEN)
                         + (f"  [{origin_note}]" if origin_note else ""))

    lines.append("")
    verb = "would migrate" if dry_run else "migrated"
    lines.append(c(f"Totals: {verb}={migrated}  skipped={skipped}  "
                   f"errors={errors}  origin_backfilled={origin_actions}",
                   Colors.BOLD))
    if flagged:
        lines.append(c("Flagged for manual review:", Colors.YELLOW))
        for f in flagged:
            lines.append(c(f"  - {f}", Colors.YELLOW))
    # Aggregate failures: migrate counts errors and defers flagged items instead of
    # returning them, so converting return-sites never touched this path — a run
    # that failed on every todo still exited 0. A transform error or a failed
    # content-preservation check means this command did not do what was asked.
    # (todo_0740 review)
    if errors or flagged:
        mark_failed(1)
    return "\n".join(lines)


# === notes.md compare-and-swap (todo_0768) ===
#
# set-notes replaces the WHOLE file. Without a condition, a writer that read the
# file, thought about it, and wrote it back erases anything that landed in
# between — and that is not hypothetical: the UAI todo editor reads notes.md,
# splices one section in the renderer, and writes the whole file back in a
# separate call, so a concurrent edit was silently lost with no error.
#
# The guard is a compare-and-swap, and it has to live HERE rather than in a
# caller: a caller can only check-then-write, which leaves a window between the
# check and the write. Holding the lock across read-hash / compare / replace is
# what makes it a decision no other todo_mgr process can slip past.

# EVERY authority-owned writer of notes.md takes this lock. That is not a style
# preference: a compare-and-swap only means something if the writes it is racing
# against are serialised by the same rule. An earlier version of this comment
# claimed the other writers could not collide, and that was simply false —
# append_note (used by `link` and `edit`), update_notes_field, update_notes_section
# and the migration rewrite all mutate EXISTING todos, and review reproduced real
# data loss by appending while a CAS held the lock.
#
# The one bypass that remains, stated rather than hidden: the interactive
# `edit … open` path hands notes.md to $EDITOR. The lock is held for the duration
# of that edit, so a concurrent agent write blocks until the human is done — which
# is the correct trade, but it CAN block for a long time.
NOTES_CONFLICT = "conflict"
# set-notes' exit code for NOTES_CONFLICT, distinct from 1 (other failures) and 2
# (bad arguments). The UAI app keys on it (todo_1777, for todo_1707/todo_1730).
NOTES_CONFLICT_EXIT = 3
# notes.md is there but could not be read under the lock: a failure (exit 1), not a conflict.
NOTES_READ_ERROR = "read_error"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# flock is per open-file-description, so a second os.open in the SAME process
# would deadlock against itself. Nested acquisition is real (a caller locks, then
# calls a primitive that locks), so recursion has to be allowed — but ONLY for the
# holder. Keying the recursion on the path alone was not reentrancy, it was a
# bypass: review measured a second THREAD entering in 0.00004s while another held
# it. A per-path RLock serialises threads; the depth counter under it owns the flock.
_notes_rlocks: dict[str, threading.RLock] = {}
_notes_rlocks_guard = threading.Lock()
_notes_locks: dict[str, list] = {}
# Bumped by the at-fork handler. A context entered before a fork carries the
# generation it was entered in; in the child that no longer matches, and the
# context must NOT try to release a lock the parent still owns.
_fork_generation = 0


def _notes_rlock(key: str) -> threading.RLock:
    with _notes_rlocks_guard:
        rl = _notes_rlocks.get(key)
        if rl is None:
            rl = _notes_rlocks[key] = threading.RLock()
        return rl


def notes_sha256(notes_path: Path) -> str:
    """sha256 of notes.md BYTES, or '' if it does not exist.

    Bytes, not decoded text: a caller that hashed a decoded string would disagree
    with this over encoding or line endings and reject writes that are fine.
    """
    try:
        return hashlib.sha256(notes_path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _reset_notes_locks_after_fork():
    """A fork inherits our lock fds AND the registry that says we hold them.

    The child would then see depth 1, skip the flock entirely, and enter — a
    second PROCESS inside a boundary that claims to be exclusive. Closing the
    inherited fds drops the child's reference (the parent's still holds the lock),
    and clearing the registry makes the child's next acquire open its own fd and
    block properly. The RLocks are replaced because an inherited RLock looks
    recursively owned by a thread that does not exist in the child.
    """
    global _fork_generation
    for entry in list(_notes_locks.values()):
        try:
            os.close(entry[0])
        except OSError:
            pass
    _notes_locks.clear()
    _notes_rlocks.clear()
    globals()["_notes_rlocks_guard"] = threading.Lock()
    _fork_generation += 1


os.register_at_fork(after_in_child=_reset_notes_locks_after_fork)


class NotesLockBusy(TimeoutError):
    """Somebody else kept a todo's notes_lock longer than the caller wanted to wait."""


@contextlib.contextmanager
def notes_lock(todo_path: Path, timeout: "float | None" = None):
    """Exclusive lock on one todo's notes.md — across PROCESSES and THREADS.

    flock gives cross-process exclusion; the per-path RLock gives cross-thread
    exclusion and makes recursion belong to the holder rather than to anyone who
    happens to share the process. The lock file lives beside notes.md and is never
    deleted — unlinking it would let another process create a fresh inode and lock
    something nobody else is holding.

    It waits as long as it takes: an editor holds the lock until its user is done. With `timeout` (seconds) it raises
    NotesLockBusy instead, for a caller that holds up others meanwhile (todo_2203).
    """
    key = str(todo_path.resolve())
    rl = _notes_rlock(key)
    until = None if timeout is None else time.monotonic() + timeout
    busy = f"{todo_path.name} is being edited (its lock was busy for {timeout:g} s)" if timeout is not None else ""
    if not rl.acquire(timeout=-1 if timeout is None else timeout):     # same thread recurses; other threads BLOCK
        raise NotesLockBusy(busy)
    gen = _fork_generation
    try:
        entry = _notes_locks.get(key)
        if entry is None:
            lock_path = todo_path / ".notes.lock"
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | (0 if until is None else fcntl.LOCK_NB))
                        break
                    except BlockingIOError:
                        if until is None:
                            raise
                        if time.monotonic() >= until:
                            raise NotesLockBusy(busy) from None
                        time.sleep(0.05)
            except OSError:
                os.close(fd)
                raise
            _notes_locks[key] = [fd, 1]
        else:
            entry[1] += 1
        try:
            yield
        finally:
            # In a forked CHILD leaving a context its PARENT entered, there is
            # nothing of ours to release: the registry was cleared at fork and the
            # parent still holds the flock. Unwinding it here raised KeyError, and
            # releasing it would release someone else's lock.
            if _fork_generation == gen:
                e = _notes_locks.get(key)
                if e is not None:
                    e[1] -= 1
                    if e[1] == 0:
                        _notes_locks.pop(key, None)
                        try:
                            fcntl.flock(e[0], fcntl.LOCK_UN)
                        finally:
                            os.close(e[0])
    finally:
        if _fork_generation == gen:
            rl.release()


def write_notes_cas(todo_path: Path, content: str, expect: str | None) -> dict:
    """Replace notes.md, refusing if it no longer hashes to `expect`.

    `expect` is optional so existing callers keep working; when it is None this
    is the old unconditional replace and the caller owns the race. When it is
    given, the read-compare-write happens under the lock and the replacement is
    atomic (tmp + os.replace), so a reader never sees a half-written file.
    """
    notes_path = todo_path / "notes.md"
    if not content.endswith("\n"):
        content += "\n"
    with notes_lock(todo_path):
        if expect is not None:
            # Not notes_sha256(): it maps EVERY OSError to "" (missing), and an unreadable
            # file is not a moved one. Only a missing file counts as ""; with an expected
            # hash that is the conflict, since the revision the caller read is gone (todo_1777).
            try:
                current = hashlib.sha256(notes_path.read_bytes()).hexdigest()
            except FileNotFoundError:
                current = ""
            except OSError as e:
                return {
                    "success": False,
                    "code": NOTES_READ_ERROR,
                    "error": ("notes.md could not be read (%s: %s) - nothing was written"
                              % (type(e).__name__, e)),
                }
            if current != expect:
                return {
                    "success": False,
                    "code": NOTES_CONFLICT,
                    "error": ("notes.md changed on disk since it was read "
                              "(expected %s, found %s) - nothing was written"
                              % (expect[:12] or "<missing>", current[:12] or "<missing>")),
                    "expected": expect,
                    "actual": current,
                }
        damage = _file_error(todo_path, "notes.md")   # todo_1677: after the conflict check, which app code reads
        if damage:
            return {"success": False, "code": NOTES_READ_ERROR,
                    "error": f"notes.md could not be read ({damage['error']}) - nothing was written"}
        before = notes_path.read_bytes() if notes_path.exists() else None
        tmp = notes_path.with_suffix(".md.tmp")
        tmp.write_text(content)
        os.replace(str(tmp), str(notes_path))
        # Derive the reported revision from the bytes we INSTALLED, not by
        # re-reading: a re-read after unlock could hash somebody else's write and
        # report it as the revision this command produced.
        revision = hashlib.sha256(content.encode("utf-8")).hexdigest()
        warning = _note_text_change(todo_path, "whole notes", before, content.encode("utf-8"))
    return {"success": True, "todo_id": todo_path.name, "bytes": len(content),
            "revision": revision, **({"warning": warning} if warning else {})}


def cmd_set_notes(args: list[str], todos: dict[Path, Todo],
                  refs: dict[str, Path]) -> str:
    """Replace a todo's whole notes.md.

    Usage: set-notes <ref> [--content <text>] [--expect-sha256 <hex>]
                     [--content-bytes <n>]

    Exits 0 written, 1 other failure (an unreadable notes.md included), 2 bad
    arguments, 3 (NOTES_CONFLICT_EXIT) when --expect-sha256 no longer matches,
    a missing notes.md included, and nothing was written. See README.md.

    Without --content, the new body is read from stdin. This routes ALL notes
    writes through todo_mgr (the data authority) so the UI/scripts never write
    notes.md directly.
    """
    # The length of the text as the caller sent it, in bytes (todo_2116). On stdin a text that was
    # cut off, because its sender died while writing, looks just like a shorter one, and the
    # whole file is replaced by it. A malformed flag never degrades to writing without the check.
    sent: int | None = None
    if '--content-bytes' in args:
        i = args.index('--content-bytes')
        value = args[i + 1] if i + 1 < len(args) else ''
        if not re.fullmatch(r'[0-9]+', value):
            return bad_args("set-notes: --content-bytes requires a whole number of bytes, "
                            "got %r; refusing to write without the check" % (value[:80],))
        sent = int(value)
        args = args[:i] + args[i + 2:]
    positional = [a for a in args if not a.startswith('--')]
    if not positional:
        return bad_args("Usage: set-notes <ref> [--content <text>] [--expect-sha256 <hex>] "
                        "[--content-bytes <n>]  (content else read from stdin)")
    content: str | None = None
    if '--content' in args:
        i = args.index('--content')
        if i + 1 < len(args):
            content = args[i + 1]
    got: int | None = None
    if content is None and sent is None:
        content = sys.stdin.read()
    elif content is None:
        # Counted before decoding: reading as text turns \r\n into \n. Then decoded as sys.stdin does.
        raw = sys.stdin.buffer.read()
        got = len(raw)
        if got == sent:
            content = io.TextIOWrapper(io.BytesIO(raw), encoding=sys.stdin.encoding,
                                       errors=sys.stdin.errors).read()
    elif sent is not None:
        got = len(content.encode('utf-8', 'surrogateescape'))
    if got != sent:
        return fail(f"incomplete: {got} of {sent} bytes of the new notes arrived - nothing was written")
    # The caller's expected revision. When given, the write is a compare-and-swap
    # under a lock; when absent, behaviour is unchanged for existing callers.
    #
    # A MALFORMED flag must never degrade to the unconditional write. `--expect-sha256`
    # with no value left this None, which silently turned the safety flag into a
    # destructive whole-file replace — the caller asked for a conditional write and
    # got the opposite. Same for a value that is not a hash (e.g. the next flag
    # slurped as the argument).
    expect: str | None = None
    if '--expect-sha256' in args:
        i = args.index('--expect-sha256')
        if i + 1 >= len(args):
            return bad_args("set-notes: --expect-sha256 requires a 64-character "
                            "hex value; refusing to write unconditionally")
        expect = args[i + 1].strip().lower()
        if not _SHA256_RE.match(expect):
            return bad_args("set-notes: --expect-sha256 must be 64 hex characters, "
                            "got %r; refusing to write unconditionally"
                            % (args[i + 1][:80],))
    try:
        path = resolve_target(positional[0], todos, refs)
    except ValueError as e:
        return fail(str(e))
    result = write_notes_cas(path, content, expect)
    if not result["success"]:
        # A conflict is a DISTINCT failure, not a generic error: the app keeps the
        # user's draft on screen and tells them to reload, which it cannot do if
        # this is indistinguishable from "todo not found".
        code = result.get("code", "error")
        return fail("%s: %s" % (code, result["error"]),
                    NOTES_CONFLICT_EXIT if code == NOTES_CONFLICT else 1)
    return c(f"notes.md replaced ({result['bytes']} bytes) for {path.name} "
             f"[{result['revision'][:12]}]", Colors.GREEN)


def get_next_todo_number() -> int:
    """The next free todo number: lib_id_alloc's scan, under the todo lock (todo_1693)."""
    root = _numbering_root()
    if not root.is_dir():
        return 1
    ida = _id_alloc()
    t = _todo_id_type()
    with ida.id_lock(t, root, timeout=_TODO_ID_LOCK_TIMEOUT_S):
        return ida.next_number(t, root)


def create_todo_from_template(name: str, parent_dir: Path) -> Path:
    """Locked wrapper (todo_1680): number scan through copytree and the notes/status writes."""
    return _locked_create(_create_todo_from_template_unlocked, name, parent_dir)


def _create_todo_from_template_unlocked(name: str, parent_dir: Path) -> Path:
    """Create a new todo directory from template with auto-numbering.
    
    Returns the path to the created todo directory.
    """
    # Get next number
    num = get_next_todo_number()

    # Cap the title first: the slug AND the display heading derive from it, so a
    # paragraph-long name can't produce a paragraph-long title. (The full text is
    # preserved in the Description by ops_create when truncation occurs.)
    capped_title, _ = _cap_title(name)

    # Slugify the capped title
    slug = capped_title.lower()
    slug = re.sub(r'[^a-z0-9_]+', '_', slug)
    slug = re.sub(r'_+', '_', slug).strip('_')

    if not slug:
        raise ValueError("Invalid todo name - no valid characters")

    # Truncate slug to stay within filesystem NAME_MAX (255)
    prefix = f"todo_{num:04d}_"
    max_slug_len = 255 - len(prefix)
    if len(slug) > max_slug_len:
        slug = slug[:max_slug_len].rstrip('_')

    # Build directory name
    dir_name = f"{prefix}{slug}"
    target_dir = parent_dir / dir_name
    
    if target_dir.exists():
        raise ValueError(f"Directory already exists: {target_dir}")
    
    # Find template
    template_dir = None
    for tpl in get_template_dirs():
        if tpl.exists():
            template_dir = tpl
            break
    
    if not template_dir:
        # Create minimal structure if no template
        target_dir.mkdir(parents=True)
        (target_dir / "data").mkdir()
        (target_dir / "Triaging.status").touch()
        
    else:
        # Copy from template: any non-notes files it holds arrive as before (todo_1680/1693 lock
        # unchanged). The root notes.md is NOT copied (guidance only, todo_1451): it is created
        # fresh below, so a symlinked template notes.md can never be cloned and then followed.
        _tpl_root = template_dir
        shutil.copytree(template_dir, target_dir, symlinks=True,
                        ignore=lambda d, names: ["notes.md"] if Path(d) == _tpl_root else [])

        # Remove stale scripts symlink if copied from template
        scripts_link = target_dir / "scripts"
        if scripts_link.is_symlink() or scripts_link.exists():
            scripts_link.unlink()

    # The new notes.md holds only the title heading, verbatim (todo_1450). The template's sections
    # and hints are guidance (template_guidance), never copied: placeholder sections are what
    # todo_1451 removes (fields are engine-owned and never repeated in notes bodies either).
    # Exclusive create ("x" = O_CREAT|O_EXCL): refuses any existing path, including a symlink, and
    # never follows one.
    with open(target_dir / "notes.md", "x") as fh:
        fh.write(_set_title_heading("", capped_title).rstrip("\n") + "\n")

    # Ensure data directory and status file exist (required for loading)
    (target_dir / "data").mkdir(exist_ok=True)
    if not any(target_dir.glob("*.status")):
        (target_dir / "Triaging.status").touch()
    
    return target_dir


def cmd_create(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path], interactive: bool = True) -> str:
    """Create a new todo. Usage: create <name> [--parent <ref>] [--status <status>] [--tags t1,t2] [--flags f1,f2]"""
    if not args:
        if not interactive:
            return bad_args("Usage: create <name> [--parent <ref>] [--status <status>] [--tags t1,t2] [--flags f1,f2]")
        return create_todo_interactive()
    
    name = args[0]
    # The name is POSITIONAL and there is no --title option. A caller writing
    # `create --title "Real Title"` used to get a todo literally named "--title"
    # (slug "title") while the real title landed in a trailing positional that the
    # loop below dropped through a bare `else` — silently, even though unknown
    # --flags were reported. The title was never stored anywhere and create still
    # reported success; todo_0604 and todo_0674 lost their titles that way.
    # Refuse rather than invent a name out of a flag. (todo_0739)
    if name.startswith("--"):
        return bad_args(f"Error: the first argument must be the todo NAME, but got the "
                 f"flag '{name}'. The name is positional and there is no --title "
                 f"option:\n  create \"My Todo Title\" [--status <s>] [--tags a,b]")
    parent = "."
    status = "triaging"
    tags = []
    flags = []
    description = ""
    unknown = []
    extra_positionals = []

    # Parse optional args
    i = 1
    while i < len(args):
        if args[i] == "--parent" and i + 1 < len(args):
            parent = args[i + 1]
            i += 2
        elif args[i] == "--status" and i + 1 < len(args):
            status = args[i + 1]
            i += 2
        elif args[i] == "--tags" and i + 1 < len(args):
            tags = [t.strip() for t in args[i + 1].split(",")]
            i += 2
        elif args[i] == "--flags" and i + 1 < len(args):
            flags = [f.strip() for f in args[i + 1].split(",")]
            i += 2
        elif args[i] in ("--description", "-d") and i + 1 < len(args):
            description = args[i + 1]
            i += 2
        elif args[i].startswith("--"):
            unknown.append(args[i])
            i += 1
        else:
            # A leftover positional is dropped, so say so. Staying silent here is
            # what turned a mistyped title into data loss: unknown --flags were
            # reported but stray text was not, and that asymmetry hid it. (todo_0739)
            extra_positionals.append(args[i])
            i += 1

    # REFUSE BEFORE MUTATING. Warning about ignored arguments *after* creating the
    # todo still leaves the caller a wrongly-named todo to clean up, and a typo'd
    # flag (--stat Done) silently not applying is the same class of bug todo_0739
    # was about: acting on a partial reading of what was asked. Rejecting costs one
    # retry and loses nothing. (todo_0740 review 2)
    if unknown or extra_positionals:
        problems = []
        if unknown:
            problems.append(f"unrecognised flag(s): {' '.join(unknown)}")
        if extra_positionals:
            dropped = " ".join(repr(a) for a in extra_positionals)
            problems.append(f"unexpected extra text: {dropped} — the name is a "
                            f"SINGLE argument, so quote it if it contains spaces")
        return bad_args("Error: " + "; ".join(problems) + ". Nothing was created.")

    result = ops_create(name=name, parent=parent, status=status,
                        tags=tags, flags=flags, description=description)
    if result["success"]:
        lines = [c(f"✓ {result['message']}", Colors.GREEN)]
        v = result.get("verification", {})
        if v.get("verified"):
            lines.append(c("  ✓ Verified: all fields match", Colors.DIM))
        elif v.get("mismatches"):
            lines.append(c("  ⚠ Verification mismatches:", Colors.YELLOW))
            for m in v["mismatches"]:
                lines.append(c(f"    - {m}", Colors.YELLOW))
        g = result.get("guidance")
        if g and g.get("sections"):          # todo_1451: after the lines callers parse
            lines.append(c("  Suggested sections (from %s): %s"
                           % (g["template"], ", ".join(s["heading"] for s in g["sections"])),
                           Colors.DIM))
        return "\n".join(lines)
    return ops_failed(result)


def create_todo_interactive() -> str:
    """Interactive todo creation wizard."""
    print(c("\n=== Create New Todo ===", Colors.BOLD))

    name = input(f"  {c('Name:', Colors.CYAN)} ").strip()
    if not name:
        return c("Cancelled - name required", Colors.YELLOW)

    parent = input(f"  {c('Parent (blank for root):', Colors.CYAN)} ").strip() or "."

    # Show available statuses
    print(c("  Available statuses:", Colors.DIM))
    for status_name, code in STATUS_ORDER:
        print(f"    {c(code, Colors.CYAN)}: {status_name}")
    status = input(f"  {c('Status [triaging]:', Colors.CYAN)} ").strip() or "triaging"

    # Show existing tags in use
    todos = load_todos()
    all_tags = set()
    for t in todos.values():
        all_tags.update(t.tags)
    if all_tags:
        print(c(f"  Existing tags: {', '.join(sorted(all_tags))}", Colors.DIM))
    tags = input(f"  {c('Tags (comma separated):', Colors.CYAN)} ").strip()
    flags = input(f"  {c('Flags (comma separated):', Colors.CYAN)} ").strip()
    description = input(f"  {c('Description (optional):', Colors.CYAN)} ").strip()

    args = [name]
    if parent and parent != ".":
        args.extend(["--parent", parent])
    if status:
        args.extend(["--status", status])
    if tags:
        args.extend(["--tags", tags])
    if flags:
        args.extend(["--flags", flags])
    if description:
        args.extend(["--description", description])
    
    refs = build_reference_map(todos)
    return cmd_create(args, todos, refs, interactive=False)


def _parse_move_args(args: list[str]) -> tuple[list[str], str]:
    """Parse `move` arguments into (sources, target) — todo_1347 #1.

    Three accepted forms (shared by the plain CLI and the --json path so both behave identically):
      - named:       move --id <ref> [--id <ref>...] --parent <target|root>   (also the MCP dispatcher form)
      - positional:  move <ref> [ref2...] to <target|root>                    (preferred, explicit)
      - legacy bare: move <target|root> <ref1> [ref2...]                      (target-FIRST; app back-compat)
    The legacy bare form is kept because the UAI app (runTodoMgr) and existing scripts use it; refusing it
    broke every app move (Prism, 2026-10-30). The fuzzy-match hazard it once enabled is handled by strict
    resolution (#2). Raises ValueError (→ bad_args, exit 2) only when NO form matches (e.g. a single arg);
    the message begins "move:". (Longer term, once the app moves to --id/--parent, the bare form can refuse
    loudly on both paths — Hamilton 2026-10-30.)
    """
    if "--id" in args or "--parent" in args:
        sources: list[str] = []
        target: str | None = None
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--id" and i + 1 < len(args):
                sources.append(args[i + 1]); i += 2
            elif a == "--parent" and i + 1 < len(args):
                if target is not None:
                    raise ValueError("move: --parent given more than once")
                target = args[i + 1]; i += 2
            else:
                raise ValueError("move: named form is `move --id <ref> [--id <ref>...] --parent <target|root>`")
        if not sources or target is None:
            raise ValueError("move: named form requires --id <ref> and --parent <target|root>")
        return sources, target
    if "to" in args:
        idx = args.index("to")
        sources = args[:idx]
        rest = args[idx + 1:]
        if not sources or len(rest) != 1:
            raise ValueError("move: positional form is `move <ref> [ref2...] to <target|root>`")
        return sources, rest[0]
    # Legacy bare positional `move <target> <ref1> [ref2...]` (target-FIRST) — kept for BACK-COMPAT: the UAI
    # app (runTodoMgr → `move <target> <id>`, no --json) and existing scripts call move this way, so refusing
    # it breaks every app move (Prism, todo_1347 #1). The `to`/named forms above are the clearer, preferred
    # spellings; #2's strict resolution already stops a fuzzy token here from silently grabbing the wrong todo.
    # Fully removing this bare form (the "one unambiguous order" goal) needs a coordinated UAI change — deferred.
    if len(args) >= 2:
        return args[1:], args[0]
    raise ValueError(
        "move: `move <ref> [ref2...] to <target|root>`  or  `move <target> <ref...>`  or  "
        "`move --id <ref> --parent <target|root>`"
    )


def cmd_move(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Move todo(s) under a target parent (or to root). Preferred, unambiguous forms (todo_1347 #1):
        move <ref> [ref2...] to <target|root>
        move --id <ref> [--id <ref>...] --parent <target|root>     (the MCP dispatcher form)

    Use 'root', '.', or '/' as target to move to root level (unparent). The legacy bare `move <target>
    <ref...>` form (target-first) is still accepted for back-compat (the UAI app uses it); the fuzzy-match
    hazard it once enabled is handled by strict resolution (#2).
    """
    try:
        sources, target = _parse_move_args(args)
    except ValueError as e:
        return bad_args(str(e))

    lines = []
    for src in sources:
        result = ops_move(src, target)
        if result["success"]:
            lines.append(c(f"Moved: {result['todo_id']} → {result['new_location']}", Colors.GREEN))
        else:
            # Appended, not returned — the return-site conversion missed it.
            # One failed source means the command failed. (todo_0740 review)
            mark_failed(1)
            lines.append(c(f"Error ({src}): {result['error']}", Colors.RED))
    return "\n".join(lines)


def cmd_link(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Create symlink relationship between todos. Usage: link <source> <target> [label]
    
    Creates a symlink in source's data/ directory pointing to target.
    Unlike move, this creates a relationship without changing hierarchy.
    """
    if len(args) < 2:
        return bad_args("Usage: link <source> <target> [label]")
    
    try:
        source = resolve_target(args[0], todos, refs)
        target = resolve_target(args[1], todos, refs)
        _require_readable(source, "notes.md")   # todo_1677: the link is recorded there
        label = args[2] if len(args) > 2 else target.name
        
        data_dir = source / "data"
        data_dir.mkdir(exist_ok=True)
        
        link_path = data_dir / label
        if link_path.exists():
            return c(f"Link already exists: {link_path.relative_to(CURRENT_ROOT)}", Colors.YELLOW)
        
        relative_target = os.path.relpath(target, data_dir)
        link_path.symlink_to(relative_target)
        
        # Add note
        notes_path = source / "notes.md"
        if notes_path.exists():
            append_note(notes_path, f"Linked to {target.relative_to(CURRENT_ROOT)} via data/{label}")
        
        return c(f"Linked: {source.name} → {target.name}", Colors.GREEN)
    
    except (ValueError, OSError) as e:
        return fail(f"Error: {e}")


def append_note(notes_path: Path, note: str) -> None:
    """Append a timestamped note to notes.md, under the per-todo lock.

    An append is a mutation like any other. Review reproduced the loss: append
    while a compare-and-swap held the lock, and the CAS replace erased it.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = f"{timestamp}: {note}\n"
    with notes_lock(notes_path.parent):
        _require_readable(notes_path.parent, "notes.md")   # todo_1677
        before = notes_path.read_bytes() if notes_path.exists() else b""
        with notes_path.open("a") as fh:
            fh.write(entry)
        _note_text_change(notes_path.parent, "note added", before, before + entry.encode("utf-8"))


def cmd_edit(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Edit todo fields interactively. Usage: edit <ref> [field]
    
    Fields: title, description, status, tags, flags, requirements, done_when, notes
    """
    if not args:
        return bad_args("Usage: edit <ref> [field]")
    
    try:
        path = resolve_target(args[0], todos, refs)
        todo = todos.get(path)
        if not todo:
            return fail(f"Todo not found: {args[0]}")

        notes_path = path / "notes.md"

        # If specific field given, edit just that
        if len(args) > 1:
            field = args[1].lower()
            inline = " ".join(args[2:]) if len(args) > 2 else None
            if field in ("child", "c"):
                return edit_child(todo, todos, refs, inline)
            return edit_field(todo, field, notes_path, inline)

        # Otherwise show menu
        _require_readable(path, "notes.md")   # todo_1677: the menu shows its sections
        return edit_menu(todo, notes_path, todos, refs)
    
    except ValueError as e:
        return fail(str(e))


def edit_menu(todo: Todo, notes_path: Path, todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Show interactive edit menu.

    Supports inline parameters: type 'g api' to add tag directly,
    's ready' to set status directly, etc.
    """
    while True:
        print(c(f"\n=== Edit: {todo.name} ===", Colors.BOLD))
        print()

        # Current values - strip HTML comments for display
        def _clean_section(name: str) -> str:
            raw = extract_section(notes_path, name).strip()
            cleaned = re.sub(r'<!--.*?-->', '', raw, flags=re.DOTALL).strip()
            result = cleaned[:80] or "(empty)"
            return result

        desc = _clean_section("Description")
        reqs = _clean_section("Requirements")
        done_when = _clean_section("Done When")

        # Field order matches view: title, status, flags, tags, then sections
        children_str = ", ".join(ch.name for ch in sorted(
            (todos[cp] for cp in todo.children if cp in todos),
            key=lambda t: t.name)) or "(none)"
        fields = [
            ("t", "title", todo.title),
            ("s", "status", todo.status),
            ("f", "flags", ", ".join(todo.flags) or "(none)"),
            ("g", "tags", ", ".join(todo.tags) or "(none)"),
            ("c", "child", children_str),
            ("d", "description", desc),
            ("r", "requirements", reqs),
            ("w", "done_when", done_when),
            ("n", "notes", "Add timestamped note"),
            ("o", "open", "Open notes.md in $EDITOR"),
        ]

        edit_val_w = max(60, shutil.get_terminal_size((120, 24)).columns - 30)
        edit_val_w = min(edit_val_w, 200)
        for key, name, value in fields:
            print(f"  {c(f'[{key}]', Colors.CYAN)} {name:<16} "
                  f"{c(str(value)[:edit_val_w], Colors.DIM)}")

        print()
        print(f"  {c('[q]', Colors.YELLOW)} quit editing")
        print()

        choice_raw = input("Edit field: ").strip()

        if not choice_raw or choice_raw.lower() in ("q", "quit"):
            break

        # Parse inline value (e.g., "g api" or "s ready")
        parts = choice_raw.split(None, 1)
        choice = parts[0].lower()
        inline_value = parts[1] if len(parts) > 1 else None

        for key, name, _ in fields:
            if choice == key or choice == name:
                if name == "open":
                    editor = os.environ.get("EDITOR", "nano")
                    # Hold the per-todo lock for the whole edit: $EDITOR writes
                    # notes.md directly, so this is the only way that write
                    # participates in the same serialisation as everything else.
                    # It CAN block another writer for as long as the human takes.
                    with notes_lock(todo.path):
                        before = notes_path.read_bytes() if notes_path.exists() else None
                        subprocess.run([editor, str(notes_path)])
                        if notes_path.exists():
                            _note_text_change(todo.path, "whole notes", before, notes_path.read_bytes())
                    print(c("Opened in editor", Colors.GREEN))
                    # Reload todo after editor closes
                    todos = load_todos()
                    if todo.path in todos:
                        todo = todos[todo.path]
                    break
                elif name == "child":
                    result = edit_child(todo, todos, refs, inline_value)
                    print(result)
                    # Reload todo
                    todos = load_todos()
                    refs = build_reference_map(todos)
                    if todo.path in todos:
                        todo = todos[todo.path]
                        notes_path = todo.path / "notes.md"
                    break
                else:
                    result = edit_field(todo, name, notes_path, inline_value)
                    print(result)
                    # Reload todo
                    todos = load_todos()
                    if todo.path in todos:
                        todo = todos[todo.path]
                        notes_path = todo.path / "notes.md"
                    else:
                        # Directory was renamed (title edit), paths are stale
                        return c("Done editing (directory renamed)", Colors.GREEN)
                break

    return c("Done editing", Colors.GREEN)


def input_with_prefill(prompt: str, prefill: str = "") -> str:
    """Prompt for input with a pre-filled editable default value.

    Args:
        prompt: The prompt string to display.
        prefill: Text to pre-populate in the input buffer.

    Returns:
        The user's input string.
    """
    def hook():
        readline.insert_text(prefill)
        readline.redisplay()
    readline.set_pre_input_hook(hook)
    try:
        result = input(prompt)
    finally:
        readline.set_pre_input_hook()
    return result


def edit_field(todo: Todo, field: str, notes_path: Path,
               inline_value: str = None) -> str:
    """Edit a specific field.

    Args:
        todo: The todo to edit.
        field: Field name to edit.
        notes_path: Path to notes.md.
        inline_value: Optional pre-provided value (from inline edit command).
    """
    if field == "title":
        print(f"  Current: {c(todo.title, Colors.DIM)}")
        new_val = inline_value or input_with_prefill("  New title: ", todo.title).strip()
        if new_val:
            update_notes_field(notes_path, "title", new_val)

            # Convert to slug and rename directory
            new_slug = new_val.lower()
            new_slug = re.sub(r'[^a-z0-9_]+', '_', new_slug)
            new_slug = re.sub(r'_+', '_', new_slug).strip('_')

            if new_slug:
                match = re.match(r'^((?:todo|task)_\d{4}_)', todo.path.name)
                if match:
                    prefix = match.group(1)
                    new_name = f"{prefix}{new_slug}"
                    new_path = todo.path.parent / new_name

                    if new_name != todo.path.name:
                        if new_path.exists():
                            return c(f"Title updated but rename skipped: "
                                     f"{new_name} already exists", Colors.YELLOW)
                        try:
                            _locked_move(str(todo.path), str(new_path))
                        except TodoRootRefused as e:  # todo_1921 (Throughline N1): title kept
                            return c(f"Title updated but rename skipped: {e}", Colors.YELLOW)
                        return c(f"Title updated and renamed: "
                                 f"{todo.path.name} -> {new_name}", Colors.GREEN)

            return c("Title updated", Colors.GREEN)

    elif field == "status":
        print(f"  Current: {colored_status(todo.status)}")
        if not inline_value:
            print(f"  Valid: {', '.join(s for s, _ in STATUS_ORDER)}")
        new_val = inline_value or input("  New status: ").strip()
        if new_val:
            if new_val.upper() in STATUS_CODES:
                new_val = STATUS_CODES[new_val.upper()]
            valid_statuses = {s.lower() for s, _ in STATUS_ORDER}
            if new_val.lower() not in valid_statuses:
                valid_list = ", ".join(s for s, _ in STATUS_ORDER)
                return bad_args(f"Unknown status: {new_val}. Valid: {valid_list}")
            resolved = resolve_status(new_val)
            # todo_0718: the interactive edit is a 4th status set-path — it must pass the SAME gate as
            # cmd_status / ops_status / complete (Sparks). No --note/--override here (use the `status`
            # command for those); a refused move reports the rule. Warn-only unless TODO_0718_ENFORCE.
            ok, reason, hist_note = enforce_transition(todo.path, todo.status, resolved)
            if not ok:
                return fail(f"  ✗ {reason}")
            run_script("set_status", resolved.lower(), str(todo.path))
            if todo.status != resolved:            # record the transition so the trail/SoD see interactive moves
                append_history(todo.path, resolved, note=hist_note)
            skipped = _skipped_check_note(todo.path, todo.status, resolved)   # todo_1677
            return c(f"Status updated to {resolved}", Colors.GREEN) + (
                "\n" + c(f"Warning: {skipped}", Colors.YELLOW) if skipped else "")

    elif field == "tags":
        print(f"  Current: {', '.join(todo.tags) or '(none)'}")
        if not inline_value:
            print("  Enter tags (comma separated, prefix with - to remove):")
        new_val = inline_value or input("  Tags: ").strip()
        if new_val:
            for tag in new_val.split(","):
                tag = tag.strip()
                if tag.startswith("-"):
                    run_script("remove_tag", tag[1:], str(todo.path))
                elif tag:
                    run_script("add_tag", tag, str(todo.path))
            return c("Tags updated", Colors.GREEN)

    elif field == "flags":
        print(f"  Current: {', '.join(todo.flags) or '(none)'}")
        if not inline_value:
            print("  Enter flags (comma separated, prefix with - to remove):")
        new_val = inline_value or input("  Flags: ").strip()
        if new_val:
            for flag in new_val.split(","):
                flag = flag.strip()
                if flag.startswith("-"):
                    run_script("remove_flag", flag[1:], str(todo.path))
                elif flag:
                    run_script("add_flag", flag, str(todo.path))
            return c("Flags updated", Colors.GREEN)

    elif field in ("description", "requirements", "done_when"):
        section_name = {"description": "Description", "requirements": "Requirements",
                       "done_when": "Done When"}[field]
        # Non-interactive path: an inline value writes the section directly so
        # the UI/scripts can edit through todo_mgr without a prompt.
        if inline_value is not None:
            update_notes_section(notes_path, section_name, inline_value)
            return c(f"{section_name} updated", Colors.GREEN)
        current = extract_section(notes_path, section_name).strip()
        display = re.sub(r'<!--.*?-->', '', current, flags=re.DOTALL).strip()
        print(f"  Current {section_name}:")
        print(indent(display or "(empty)", "    "))
        print("  Enter new content (blank line to finish, 'keep' to cancel):")

        lines = []
        while True:
            line = input("  > ")
            if line.strip().lower() == "keep":
                return c("Cancelled", Colors.YELLOW)
            if line == "":
                break
            lines.append(line)

        if lines:
            update_notes_section(notes_path, section_name, "\n".join(lines))
            return c(f"{section_name} updated", Colors.GREEN)

    elif field == "notes":
        print("  Add a timestamped note:")
        new_val = inline_value or input("  Note: ").strip()
        if new_val:
            append_note(notes_path, new_val)
            return c("Note added", Colors.GREEN)

    return c("No changes made", Colors.YELLOW)


def edit_child(todo: Todo, todos: dict[Path, Todo],
               refs: dict[str, Path], inline_value: str = None) -> str:
    """Add a child to the current todo.

    With a value (ref or name of existing todo): moves that todo as a child.
    Without a value: creates a new child todo interactively.

    Args:
        todo: The parent todo.
        todos: All loaded todos.
        refs: Reference map.
        inline_value: Optional ref/name of existing todo to move as child.

    Returns:
        Status message string.
    """
    if inline_value:
        # Move existing todo as child of current
        try:
            child_path = resolve_target(inline_value, todos, refs)
            if child_path == todo.path:
                return fail("Cannot make a todo its own child")
            dest = todo.path / child_path.name
            if dest.exists():
                return fail(f"Already exists: {child_path.name}")
            _locked_move(str(child_path), str(dest))
            return c(f"Moved {child_path.name} as child of {todo.name}", Colors.GREEN)
        except ValueError as e:
            return fail(str(e))

    # No inline value — prompt for action
    print(f"  {c('[m]', Colors.CYAN)} Move existing todo as child")
    print(f"  {c('[n]', Colors.CYAN)} Create new child todo")
    action = input("  Action: ").strip().lower()

    if action in ("m", "move"):
        ref_input = input("  Todo ref to move: ").strip()
        if not ref_input:
            return c("Cancelled", Colors.YELLOW)
        try:
            child_path = resolve_target(ref_input, todos, refs)
            if child_path == todo.path:
                return fail("Cannot make a todo its own child")
            dest = todo.path / child_path.name
            if dest.exists():
                return fail(f"Already exists: {child_path.name}")
            _locked_move(str(child_path), str(dest))
            return c(f"Moved {child_path.name} as child of {todo.name}", Colors.GREEN)
        except ValueError as e:
            return fail(str(e))

    elif action in ("n", "new", "create"):
        child_name = input("  New child name: ").strip()
        if not child_name:
            return c("Cancelled", Colors.YELLOW)
        try:
            new_path = create_todo_from_template(child_name, todo.path)
            return c(f"Created child: {new_path.name}", Colors.GREEN)
        except (ValueError, OSError) as e:
            return fail(f"Error: {e}")

    return c("Cancelled", Colors.YELLOW)


def update_notes_field(notes_path: Path, field: str, value: str) -> None:
    """Update a field in notes.md. Read-modify-write, so it takes the lock."""
    with notes_lock(notes_path.parent):
        _require_readable(notes_path.parent, "notes.md")   # todo_1677
        content = before = notes_path.read_text()

        if field == "title":
            # Replace the first # heading, or insert one if the todo has none
            # (todo_1450: a heading-less todo's title edit used to be a no-op).
            content = _set_title_heading(content, value)

        notes_path.write_text(content)
        _note_text_change(notes_path.parent, field, before.encode("utf-8"), content.encode("utf-8"))


class RecursiveNotesInjectionError(ValueError):
    """Raised when `update` is handed a whole rendered notes document as a section body.

    `workflow_todo_get` returns the ENTIRE rendered document in its `notes` field; feeding that
    straight back into `update(section=...)` nests the whole document inside one section, and
    repeated get->update cycles grow it exponentially (todo_1074 — a real incident reached
    1.7 MB / 256 copies of the base headings). Detected and refused BEFORE any write, so the file
    is preserved byte-for-byte. A ValueError subclass so the existing ops_update except-clause
    turns it into a clean {"success": False} refusal.
    """


def _fence_run(stripped: str):
    """If `stripped` begins with a code-fence run (>=3 of the same ``` ` ``` or ``~``), return
    (char, run_length, suffix_after_the_run); else (None, 0, "")."""
    if not stripped:
        return None, 0, ""
    ch = stripped[0]
    if ch not in ("`", "~"):
        return None, 0, ""
    n = len(stripped) - len(stripped.lstrip(ch))
    if n < 3:
        return None, 0, ""
    return ch, n, stripped[n:]


def _structural_heading_lines(lines: list[str]):
    """Yield (index, level, title) for each STRUCTURAL Markdown heading in `lines`.

    A structural heading is a `##` or `###` ATX heading that is NOT inside a fenced code block
    (``` or ~~~) and NOT itself indented as code (ATX headings allow at most 3 leading spaces; 4+ is
    a code line). This is what distinguishes real document structure from a literal `## Contents`
    written INSIDE a documented code example (todo_1074 F1, RuntimeGate 2026-11-02) — the guard, the
    section getter and the section updater all iterate headings through here so they agree.

    Fence tracking follows CommonMark closely enough for nested examples (RuntimeGate round-2 F1
    residual): remember the opener's CHARACTER and RUN LENGTH; a fence closes ONLY on a line that is the
    same character, a run at least as long as the opener, and has a whitespace-only suffix. So an outer
    ```` ```` block can contain an inner ``` ``` ``` snippet without the inner one closing the outer, and
    a ``` line with trailing text is not a close. An opener may carry an info string (text after the run).
    """
    in_fence = False
    fence_char = ""
    fence_len = 0
    for i, raw in enumerate(lines):
        stripped = raw.lstrip(" ")
        indent = len(raw) - len(stripped)
        ch, n, suffix = _fence_run(stripped) if indent <= 3 else (None, 0, "")
        if ch is not None:
            if not in_fence:
                in_fence, fence_char, fence_len = True, ch, n          # open (info string allowed)
            elif ch == fence_char and n >= fence_len and suffix.strip() == "":
                in_fence, fence_char, fence_len = False, "", 0         # valid close
            # else: a fence-looking line that is NOT a valid close (shorter run / different char /
            # trailing text) is just content inside the current fence — stay in_fence.
            continue
        if in_fence:
            continue
        if indent >= 4 or raw.startswith("\t"):
            continue                                     # indented code line — not an ATX heading
        m = re.match(r'^(#{2,3})\s+(.*)$', stripped)
        if m:
            yield i, len(m.group(1)), m.group(2).strip()


def _detect_full_document_injection(section: str, new_content: str) -> str | None:
    """Return a reason string if `new_content` is a whole rendered notes document (which would
    recursively nest inside one section), else None.

    A section body is ONE section's content. The signatures of a full document are: a `## Contents`
    subtab marker, the target section's own heading repeated inside its body (the get-one-section
    round-trip), or two-or-more sibling level-two (`##`) headings (a legacy flat document). Only
    STRUCTURAL headings count (via _structural_heading_lines) — a `## Contents` or sibling `##` written
    inside a fenced/indented code EXAMPLE is literal content, not structure, and is NOT refused
    (todo_1074 F1). Valid LOWER-level (`###`/`####`…) subheadings stay allowed; a single stray `##` is
    tolerated — only the three document-shaped signatures refuse.
    """
    headings = list(_structural_heading_lines(new_content.splitlines()))

    # (a) the subtab marker — a section body never legitimately contains a real `## Contents`.
    if any(level == 2 and title.lower() == "contents" for _, level, title in headings):
        return (f"content is a whole rendered notes document (it contains a '## Contents' subtab "
                f"marker); pass only the body of the '{section}' section, not the document")

    # (b) the target section's own heading repeated inside its body (get-one-section round-trip).
    if any(title == section for _, _, title in headings):
        return (f"content repeats the target heading '{section}' inside its own body; pass only the "
                f"section body, not a heading-plus-body copy of the section")

    # (c) two-or-more sibling level-two (`##`) headings — a legacy flat full document.
    level_two = [title for _, level, title in headings if level == 2]
    if len(level_two) >= 2:
        names = ", ".join(level_two[:4])
        return (f"content has multiple top-level section headings ({names}); pass only the body of "
                f"the '{section}' section, not the whole document")

    return None


class DestructiveReplaceError(ValueError):
    """Raised when a REPLACE would erase most of an existing section's accumulated content (todo_1398).

    `update(section=...)` replaces a section; on a long-lived section a replace that looks like "add my
    findings" silently destroys prior content (Hardy's hazard). A ValueError subclass so ops_update's
    existing except-clause turns it into a clean {"success": False}. Only raised in ENFORCE mode
    (TODO_1398_ENFORCE); warn-only (default) logs and proceeds. `--append` / `--override` avoid it.
    """


def _replace_guard_enabled() -> bool:
    """Whether todo_1398's destructive-replace guard actually REFUSES (enforce) vs WARN-ONLY (default).

    Its OWN flag, separate from TODO_0718_ENFORCE: todo_mgr is live-on-save, so the guard must not refuse
    anyone before PianoMan flips it on. Default (unset) = warn-only: log the would-be refusal, allow the
    replace. Set TODO_1398_ENFORCE=1 (or true/yes/on) to enforce. Read per-call.
    """
    return os.environ.get("TODO_1398_ENFORCE", "").strip().lower() in ("1", "true", "yes", "on")


def _replace_refuse_log_path() -> Path:
    """Central warn-log for todo_1398 would-be destructive-replace refusals (beside the todos root)."""
    return Path(CURRENT_ROOT) / ".todo_1398_would_refuse.log"


def _log_would_refuse_replace(todo_dir, section: str, reason: str) -> None:
    """Append one WOULD-REFUSE-REPLACE line for the warn-mode evidence window. Never raises."""
    try:
        line = (f"{now_local_iso()} | WOULD-REFUSE-REPLACE | {Path(todo_dir).name} | "
                f"{section} | {current_session()} | {reason}")
        with _replace_refuse_log_path().open("a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


# todo_1398 thresholds (Hamilton 2026-11-02): refuse a replace that discards MORE THAN HALF of the existing
# section AND MORE THAN 200 bytes. BOTH required, so small sections and small edits are never blocked.
_REPLACE_MIN_DISCARD_BYTES = 200
_REPLACE_MAX_DISCARD_FRACTION = 0.5


def _destructive_replace_reason(old_body: str, new_content: str) -> str | None:
    """Return a reason if replacing `old_body` with `new_content` is destructive (todo_1398), else None.

    Destructive = the net shrinkage (old bytes − new bytes, in UTF-8) is BOTH > 200 bytes AND > half of the
    old section. Growth or a similar-size edit is never destructive; a small section (discard <= 200) is exempt.
    """
    old_n, new_n = (len((t or "").encode("utf-8")) for t in (old_body, new_content))
    discarded = old_n - new_n
    if discarded > _REPLACE_MIN_DISCARD_BYTES and discarded > old_n * _REPLACE_MAX_DISCARD_FRACTION:
        pct = (discarded * 100 // old_n) if old_n else 0
        return (f"replace would discard {discarded} bytes ({pct}% of the {old_n}-byte '{{section}}' section); "
                f"use --append to add to it, or --override \"<reason>\" to replace anyway")
    return None


def _append_problem(front: str, start: int, level: int) -> str | None:
    """Why appended text would not stay inside its section, or None (todo_1398).

    `front` is the document up to and including the section after the append; its heading is line `start`,
    at `level`. Two things would put text where the section's readers can't see it: a heading at or above
    that level, which ends the section early, and a code fence left open, which swallows every heading
    after it. Checked on the result, through the same scan the getter uses, so the two always agree.
    """
    probe = front.splitlines() + ["## probe"]
    heads = [(i, lvl, title) for i, lvl, title in _structural_heading_lines(probe) if i >= start]
    if not heads or heads[0][0] != start or heads[-1][0] != len(probe) - 1:
        return "a code fence would be left open, hiding the sections after it; close the fence"
    for _i, lvl, title in heads[1:-1]:
        if lvl <= level:
            return (f"the heading '{'#' * lvl} {title}' would end the section, so the text would not be in it; "
                    f"use a deeper heading ({'#' * (level + 1)}) or update that section by name")
    return None


def update_notes_section(notes_path: Path, section: str, new_content: str, *,
                         mode: str = "replace", override: str = "", noted: bool = True) -> str:
    """Update a section in notes.md. Returns "" or a warning: saved, but not noted in history.log (todo_2149).

    Handles both legacy flat `## Section` headings and the subtab-convention
    `### Section` headings (a section within `## Contents`). A section body runs
    until the next heading of the same-or-higher level. If the section is
    missing, it is appended as `### Section` under an existing `## Contents`
    subtab, else as a legacy `## Section`.

    Args:
        notes_path: Path to the notes.md file.
        section: Section heading (without leading #'s) to update.
        new_content: New content for the section.
        mode: "replace" (default) overwrites the section body; "append" adds new_content after the existing
            body (todo_1398 — the non-breaking verb for "add my findings"). Default stays replace.
        override: a reason that bypasses the todo_1398 destructive-replace guard. When the guard would have
            fired, the reason is recorded in history.log BEFORE the write; if it can't be, nothing is written.
        noted: False for a todo that is just being created, whose first history line says so.

    Raises:
        ValueError: if mode is neither "replace" nor "append" (a misspelled append must not replace), an
            override's history line could not be written, or appended text would not stay in the section
            (_append_problem). Raised before the write.
        RecursiveNotesInjectionError: if new_content is a whole rendered notes document (todo_1074).
            Raised BEFORE the lock/read/write, so the file is preserved byte-for-byte. This is the
            single write chokepoint every update path funnels through, so the guard cannot be routed
            around.
        DestructiveReplaceError: in ENFORCE mode, if a replace would erase most of the section (todo_1398).
            Raised before the write, so the file is preserved.
    """
    if mode not in ("replace", "append"):
        raise ValueError(f"unknown section mode {mode!r}: use 'replace' or 'append'")
    reason = _detect_full_document_injection(section, new_content)
    if reason is not None:
        raise RecursiveNotesInjectionError(reason)

    # Read-modify-write, so it serialises with the CAS (todo_0768).
    with notes_lock(notes_path.parent):
        _require_readable(notes_path.parent, "notes.md")   # todo_1677
        before = notes_path.read_text()
        lines = before.splitlines()

        # Find the section + its boundary through the SAME fence/indent-aware structural scan the guard
        # and getter use (todo_1074 F1), so a `## Section` written inside a code example is never mistaken
        # for the real section heading to splice at.
        headings = list(_structural_heading_lines(lines))
        has_contents = any(lvl == 2 and title.lower() == "contents" for _, lvl, title in headings)

        start = level = None
        for idx, lvl, title in headings:
            if title == section:
                start, level = idx, lvl
                break

        what = ("added" if start is None else "appended to" if mode == "append" else "replaced") + f" '{section}'"
        if start is not None:
            end = len(lines)
            for idx, lvl, _title in headings:
                if idx > start and lvl <= level:
                    end = idx
                    break
            # Existing body (todo_1398): trim surrounding blank lines, like extract_section_body.
            body_lines = lines[start + 1:end]
            while body_lines and not body_lines[0].strip():
                body_lines.pop(0)
            while body_lines and not body_lines[-1].strip():
                body_lines.pop()
            old_body = "\n".join(body_lines)

            if mode == "append":
                effective = (old_body + "\n\n" + new_content) if old_body.strip() else new_content
            else:
                effective = new_content
                ovr = str(override or "").strip()
                dr = _destructive_replace_reason(old_body, new_content)
                if dr:
                    dr = dr.replace("{section}", section)
                    if ovr:
                        # The override's whole point is its audit trail, so no line means no write (as for
                        # the reviewer override, todo_1421 F4).
                        if not append_history(notes_path.parent, "section",
                                              note=f"OVERRIDE: {ovr} | replace of '{section}', discarding "
                                                   f"most of it"):
                            raise ValueError("the override could not be recorded in history.log, so nothing "
                                             "was changed")
                    elif _replace_guard_enabled():
                        raise DestructiveReplaceError(dr)              # enforce: refuse (file preserved)
                    else:
                        _log_would_refuse_replace(notes_path.parent, section, dr)   # warn-only: record, allow

            new_lines = (lines[:start + 1] + ["", effective, ""] + lines[end:])
            front_len = start + 4
        else:
            # Section didn't exist — no old body to protect; append/replace are equivalent. Create it.
            # A file with no `##` heading at all (a new todo is just its title, todo_1451) starts its
            # Contents subtab here, so sections never fall back to the legacy flat layout.
            if not has_contents and not any(lvl == 2 for _, lvl, _t in headings):
                new_lines = lines + ["", "## Contents", "", f"### {section}", "", new_content, ""]
            else:
                new_lines = lines + ["", f"### {section}" if has_contents else f"## {section}",
                                     "", new_content, ""]
            front_len = len(new_lines)
            start = front_len - 4
            level = new_lines[start].index(" ")

        if mode == "append":
            problem = _append_problem("\n".join(new_lines[:front_len]), start, level)
            if problem:
                raise ValueError(f"not appended to '{section}': {problem}")

        after = "\n".join(new_lines)
        notes_path.write_text(after)
        return _note_text_change(notes_path.parent, what, before.encode("utf-8"), after.encode("utf-8")) if noted else ""


def cmd_template(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Show the notes template as guidance (todo_1451). Usage: template"""
    try:
        g = template_guidance()
    except (OSError, UnicodeError) as e:
        return fail(f"notes template unreadable: {e}")
    if g is None:
        return c("No notes template found.", Colors.YELLOW)
    lines = [c(f"Suggested sections (from {g['template']}):", Colors.BOLD)]
    for sec in g["sections"]:
        lines.append(f"  {sec['heading']}" + (c(f" — {sec['hint']}", Colors.DIM) if sec["hint"] else ""))
    return "\n".join(lines)


def cmd_get_section(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Show one section's body. Usage: get-section <ref> <section>

    The section-scoped read (todo_1074): fetch just the body you mean to edit, rather than the whole
    rendered document that `view`/`get --json` return.
    """
    if len(args) < 2:
        return bad_args("Usage: get-section <ref> <section>")
    result = ops_get_section(args[0], args[1])
    if result["success"]:
        return result["content"]
    return ops_failed(result)


def cmd_check_transition(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Preview whether a status move is allowed, without performing it (todo_1392).

    Usage: check-transition <ref> <to> [--note <text>]
    Read-only pre-flight over the todo_0718 policy (the single source) — reports allowed / needs-note /
    would-refuse. A refusal-preview is still a SUCCESSFUL query (exit 0); only bad args/targets fail.
    """
    note = _pop_flag(args, "--note") or ""
    pos = [a for a in args if not a.startswith("-")]
    if len(pos) < 2:
        return bad_args("Usage: check-transition <ref> <to> [--note <text>]")
    result = ops_check_transition(pos[0], pos[1], note=note)
    if not result.get("success"):
        return ops_failed(result)
    edge = f"{result['from_status']} → {result['to_status']}"
    if result["allowed"]:
        tag = "ALLOWED" + (" (note recorded)" if result["needs_note"] else "")
        return c(f"{tag}: {edge}", Colors.GREEN)
    if result["override_would_be_required"]:
        return c(f"WOULD REFUSE (needs --override): {edge} — {result['would_refuse_reason']}", Colors.YELLOW)
    return c(f"NEEDS NOTE: {edge} — {result['would_refuse_reason']}", Colors.YELLOW)


def cmd_validate(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Validate the todo tree and report issues."""
    result = ops_validate()
    if result["valid"]:
        return c("No issues found.", Colors.GREEN)
    lines = [c(f"Found {result['issue_count']} issue(s):", Colors.YELLOW), ""]
    for issue in result["issues"]:
        icon = {"duplicate_id": "DUP", "missing_status": "NO_STATUS",
                "multiple_status": "MULTI_STATUS", "completed_in_active": "MISPLACED",
                "unreadable_file": "UNREADABLE"
                }.get(issue["type"], issue["type"])
        lines.append(f"  [{c(icon, Colors.RED)}] {issue['message']}")
    # DECIDED (todo_0740 review asked): findings make validate exit nonzero, like a
    # linter. Its whole purpose is to answer "is the tree healthy?", and a caller
    # gating on that — a hook, a scheduled check, a pre-commit — needs the answer in
    # the exit code, not only in text it would have to parse. "No issues found."
    # stays 0. Nothing can regress from this: every path exited 0 before today.
    mark_failed(1)
    return "\n".join(lines)


def cmd_complete(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Mark todo as Done and move to completed/. Usage: complete <ref> [--override <reason>]"""
    override = ""
    if "--override" in args:   # todo_0718: complete goes through the X->Done transition gate
        i = args.index("--override")
        override = args[i + 1] if i + 1 < len(args) else ""
        args = args[:i] + args[i + 2:]
    if not args:
        return bad_args("Usage: complete <ref> [--override <reason>]")

    result = ops_complete(args[0], override=override)
    if result["success"]:
        warning = "\n" + c(f"Warning: {result['warning']}", Colors.YELLOW) if result.get("warning") else ""
        return c(f"Completed: {result['todo_id']} → completed/", Colors.GREEN) + warning
    return ops_failed(result)


def cmd_delete(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path], interactive: bool = True) -> str:
    """Move todo to trash/. Usage: delete <ref> [--force]

    Soft delete - moves to trash/ for potential recovery.
    Use 'purge' for permanent deletion.
    """
    if not args:
        return bad_args("Usage: delete <ref> [--force]")

    force = "--force" in args or "-f" in args
    ref_arg = [a for a in args if not a.startswith("-")][0]

    # Confirm unless forced (need to resolve name for prompt)
    if interactive and not force:
        try:
            path = resolve_target(ref_arg, todos, refs)
            confirm = input(f"  {c('Delete', Colors.YELLOW)} {path.name}? [y/N] ").strip().lower()
            if confirm not in ("y", "yes"):
                return c("Cancelled", Colors.DIM)
        except ValueError as e:
            return fail(f"Error: {e}")

    result = ops_trash(ref_arg)
    if result["success"]:
        return c(f"Deleted: {result['todo_id']} → trash/", Colors.YELLOW)
    return ops_failed(result)


def cmd_purge(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path], interactive: bool = True) -> str:
    """Permanently delete todo. Usage: purge <ref> [--force]
    
    WARNING: This cannot be undone. Use 'delete' for soft delete to trash/.
    """
    if not args:
        return bad_args("Usage: purge <ref> [--force]")
    
    force = "--force" in args or "-f" in args
    ref_arg = [a for a in args if not a.startswith("-")][0]
    
    try:
        path = resolve_target(ref_arg, todos, refs)
        todo_name = path.name
        
        # Always confirm for purge unless forced
        if interactive and not force:
            print(c(f"  WARNING: Permanent deletion of {todo_name}", Colors.RED))
            confirm = input(f"  {c('Type the todo number to confirm:', Colors.YELLOW)} ").strip()
            # Extract number from name for confirmation
            import re
            match = re.search(r"todo_(\d+)_", todo_name)
            expected = match.group(1) if match else todo_name
            if confirm != expected:
                return c("Cancelled - confirmation did not match", Colors.DIM)
        
        shutil.rmtree(str(path))
        # Red here means DANGER, not failure — the purge SUCCEEDED. Marking it as
        # a failure made a completed permanent delete exit 1, inviting a
        # destructive retry of something already done. Semantics, not syntax.
        # (todo_0740 review)
        return c(f"Purged: {todo_name} (permanently deleted)", Colors.RED)


    except (ValueError, OSError) as e:
        return fail(f"Error: {e}")


def cmd_duplicate(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path], interactive: bool = True) -> str:
    """Duplicate a todo. Usage: duplicate <ref> [new_name]"""
    if not args:
        return bad_args("Usage: duplicate <ref> [new_name]")

    if len(args) > 1:
        new_name = args[1]
    elif interactive:
        new_name = input("New name (without prefix): ").strip()
    else:
        return bad_args("New name required in non-interactive mode")

    if not new_name:
        return bad_args("Name required")

    result = ops_duplicate(args[0], new_name)
    if result["success"]:
        return c(f"Duplicated: {result['message']}", Colors.GREEN)
    return ops_failed(result)


def cmd_json(args: list[str], todos: dict[Path, Todo], refs: dict[str, Path]) -> str:
    """Output todos as JSON."""
    # --all / --include-finalized also surface Done/Cancelled todos (todo_0404) so the
    # UI's done/cancelled/all filters have data; default still excludes finalized.
    finalized = "--all" in args or "--include-finalized" in args
    result = ops_list(include_all=finalized, include_done=finalized, include_cancelled=finalized)
    # default=str so datetime values (e.g. origin.created_at) serialize instead
    # of raising TypeError — keeps the JSON contract crash-free for IPC callers.
    return json.dumps(result["todos"], indent=2, default=str)


# === Help System ===

HELP_OVERVIEW = """
{bold}todo_mgr{reset} - Interactive and CLI todo management (v{version})

{bold}USAGE:{reset}
    todo_mgr                      Interactive REPL mode
    todo_mgr <command> [args...]  One-shot CLI mode
    todo_mgr help [command]       Show help

{bold}COMMON COMMANDS:{reset}
    {cyan}kanban{reset}          Show kanban board (default view)
    {cyan}tree{reset}            Show hierarchical tree view
    {cyan}list{reset} [status] [pattern] [options]  List todos (--sort, --flat, --show-dates)
    {cyan}view{reset} <ref>      Show todo details
    {cyan}create{reset} <name>   Create new todo
    {cyan}status{reset} <r> <s>  Change todo status
    {cyan}priority{reset} <level> <ref>  Set High, Normal, or Low priority
    {cyan}edit{reset} <ref>      Interactive editor
    {cyan}move{reset} <target> <ref...>  Move todo(s) to target (or 'root')
    {cyan}assign{reset} <ref> <uri>  Assign a URI to a todo
    {cyan}unassign{reset} <ref> <uri>  Remove a URI assignment
    {cyan}assigned{reset} <ref>  List current assignments
    {cyan}reviewer{reset} add|set|remove|check|show --id <ref> [--uri <uri>]  Name the todo's reviewer(s)
    {cyan}move-session{reset} <old id> <new id> [--dry-run]  Move all of a session's open todos and reviews to another
    {cyan}complete{reset} <ref>  Mark done and archive
    {cyan}delete{reset} <ref>    Move to trash (alias: rm)
    {cyan}purge{reset} <ref>     Permanently delete (no recovery)

{bold}REFERENCE RESOLUTION:{reset}
    Todos can be referenced multiple ways (tried in order):
    1. Status code: IP1, RD2, TR3 (status prefix + number)
    2. Full path: todo_0038_tool_architecture
    3. Todo number: 0038 or 38 (matches todo_0038_*)
    4. Partial name: tool_arch (substring match)
    
    {dim}Status codes: TR=Triaging, NR=Needs_Research, ND=Needs_Derivation, RD=Ready
    IP=In_Progress, RV=Reviewing, AC=Accepting, BL=Blocked, DN=Done, CN=Cancelled{reset}

{bold}QUICK START:{reset}
    todo_mgr kanban              # See what's on your plate
    todo_mgr view IP1            # Details on first In_Progress
    todo_mgr status IP1 reviewing  # Move to reviewing
    todo_mgr help examples       # More examples
    todo_mgr help verbose        # Full command reference
"""

HELP_EXAMPLES = """
{bold}EXAMPLES{reset}

{bold}Viewing:{reset}
    kanban                   # Board view (excludes Done/Cancelled)
    kanban --all             # Board view with all statuses
    tree                     # Hierarchical tree view
    list                     # All active todos (children indented)
    list ready               # Only Ready todos
    list IP                  # Only In_Progress (by code)
    list --sort name         # Sort alphabetically by name
    list --sort created      # Sort by creation date
    list --flat              # Flat list (no child indentation)
    list --show-dates        # Show created/updated date columns
    list ready --sort name   # Filter + sort combined
    list '*memory*'          # Filter by name pattern (glob)
    list '*api*' --sort name # Pattern + sort combined
    view IP2                 # By reference code
    view 0038                # By todo number
    view tool_arch           # By partial name match
    json                     # Export all as JSON

{bold}Creating:{reset}
    create fix_login_bug                    # Interactive creation
    create fix_login_bug --status ready     # Skip to Ready
    create subtask --parent IP2             # Create as child of IP2
    create feature --tags api,backend

{bold}Modifying:{reset}
    status IP2 reviewing           # Change status
    status IP2 RV                  # Same, using code
    priority High IP2              # Set named priority (High/Normal/Low)
    flag remove IP2 needs_testing  # Remove flag
    tag add IP2 api                # Add tag
    edit IP2                       # Interactive editor
    edit IP2 description           # Edit specific field

{bold}Work tracking (lightweight / origin):{reset}
    create-light fix_typo --summary "Fix typo in header" --source manual
    create-light quick_idea --status ready --source manual
    parent TR5 todo_0307           # Set logical work-group pointer
    parent TR5 --clear             # Clear group pointer
    history TR5                    # Show append-only status trail
    status TR5 in_progress         # Transition (auto-appends to history.log)

{bold}Assigning:{reset}
    assign IP2 uai://project/abc   # Assign URI to todo
    assigned IP2                   # List assignments
    unassign IP2 uai://project/abc # Remove assignment
    list --assigned uai://project/abc  # Filter by assignment

{bold}Organizing:{reset}
    move IP2 to todo_0050_parent   # Make IP2 a child of another todo
    move IP2 to root               # Move IP2 back to root level
    move IP2 IP3 to .              # Unparent multiple todos at once
    link IP2 RD1 related_work      # Create symlink relationship
    duplicate IP2 ip2_copy         # Copy todo

{bold}Completing:{reset}
    complete IP2                   # Mark done, move to completed/
    delete IP2                     # Move to trash/ (with confirmation)
    delete IP2 --force             # Move to trash/ (no confirmation)
    rm 0038                        # Alias for delete
    purge TR5                      # Permanent delete (requires confirmation)
    purge TR5 --force              # Permanent delete (skip confirmation)
"""

HELP_VERBOSE = """
{bold}COMMAND REFERENCE{reset}

{bold}DISPLAY COMMANDS{reset}

  {cyan}kanban{reset} [--all] [--done] [--cancelled]
      Show kanban board organized by status columns.
      By default, excludes Done and Cancelled statuses.
      --all        Include Done and Cancelled
      --done       Include only Done
      --cancelled  Include only Cancelled

  {cyan}tree{reset} [--all]
      Show hierarchical tree view of todos with parent/child relationships.
      --all        Include Done and Cancelled

  {cyan}list{reset} [status] [pattern] [--sort key] [--flat] [--show-dates]
      List todos as a table. Children are indented under parents.
      Optional status filter, name pattern (glob), sort key, --flat, --show-dates.
      Patterns use * and ? wildcards (e.g., *memory*, todo_00?? ).
      Dates shown automatically when sorting by created/updated.
      Examples: list, list ready, list --sort name, list '*memory*'

  {cyan}view{reset} <ref|path>
      Show detailed information about a specific todo including
      description, requirements, done criteria, and recent notes.

  {cyan}json{reset}
      Export all todos as JSON for programmatic access.

{bold}MODIFICATION COMMANDS{reset}

  {cyan}create{reset} <name> [--parent <ref>] [--status <s>] [--tags t1,t2] [--flags f1,f2]
      Create a new todo. In REPL mode without args, launches wizard.
      --parent     Create as child of another todo
      --status     Initial status (default: triaging)
      --tags       Comma-separated tags
      --flags      Comma-separated flags

  {cyan}status{reset} <ref> <new_status>
      Change todo status. Accepts full names or codes.
      Valid: Triaging, Needs_Research, Needs_Derivation, Ready,
             In_Progress, Reviewing, Accepting, Blocked, Done, Cancelled
      Codes: TR, NR, ND, RD, IP, RV, AC, BL, DN, CN

  {cyan}priority{reset} <High|Normal|Low> <ref>
      Set the todo priority. Normal is the default and stores no marker.

  {cyan}flag{reset} add|remove <ref> <flag_name>
      Add or remove a flag from a todo.
      Common flags: needs_testing, blocked_by_other, quick_win

  {cyan}tag{reset} add|remove <ref> <tag_name>
      Add or remove a tag from a todo.
      Common tags: infrastructure, automation, bugfix, api, memory_system

  {cyan}edit{reset} <ref> [field]
      Interactive editor for todo fields.
      Fields: title, description, status, tags, flags, child, requirements, done_when, notes
      Without field arg, shows menu of all editable fields.
      Child: move existing todo as child, or create new child.

{bold}ASSIGNMENT COMMANDS{reset}

  {cyan}assign{reset} <ref> <uri>
      Assign a URI to a todo. Stored in assigned.yml.
      Multiple URIs can be assigned to one todo. A project is just an
      assignee — assign uai://project/<id> to put a todo in a project.
      Example: assign IP2 uai://project/abc

  {cyan}unassign{reset} <ref> <uri>
      Remove a URI assignment from a todo.
      Removes assigned.yml when empty (no leftover files).
      Example: unassign IP2 uai://project/abc

  {cyan}assigned{reset} <ref>
      List all current URI assignments for a todo.

  {cyan}reviewer{reset} add --id <ref> --uri <uri> [--override <reason>]
  {cyan}reviewer{reset} set --id <ref> [--uri <uri> ...] [--override <reason>]
  {cyan}reviewer{reset} remove --id <ref> --uri <uri>
  {cyan}reviewer{reset} check --id <ref> --uri <uri>
  {cyan}reviewer{reset} show --id <ref>
      Name, replace, remove, preview or list a todo's reviewers (reviewer.yml;
      distinct from assigned). URIs: uai://session/<id>, uai://project/<id> or uai://team/<id>.
      An assignee or implementer of the work may not review it (separation of
      duties, code REVIEWER_SOD) unless --override gives a reason, which is
      logged to history.log. `check` is a read-only preview; it writes nothing.
      Example: assigned IP2

  {cyan}list{reset} --assigned <uri>
      Filter the list command to show only todos assigned to a URI.
      Example: list --assigned uai://project/abc

{bold}ORGANIZATION COMMANDS{reset}

  {cyan}move{reset} <target|root> <ref1> [ref2...]
      Move one or more todos to become children of target, or back to root level.
      Use 'root', '.', or '/' as target to move to root (unparent).

      {dim}move vs link:{reset}
      - move: Physically relocates the todo directory (changes hierarchy)
      - link: Creates a symlink relationship (todos stay in place)

  {cyan}link{reset} <source_ref> <target_ref> [label]
      Create a symlink in source's data/ directory pointing to target.
      Useful for cross-references without changing hierarchy.

  {cyan}duplicate{reset} <ref> [new_name]
      Create a copy of a todo with a new name.
      Resets status to Triaging and updates dates.

{bold}COMPLETION COMMANDS{reset}

  {cyan}complete{reset} <ref>
      Mark todo as Done and move to completed/ directory.

  {cyan}delete{reset} <ref> [--force]
      Move todo to trash/ directory (soft delete).
      --force    Skip confirmation prompt

{bold}SYSTEM COMMANDS{reset}

  {cyan}root{reset} [path]
      Show or change the TODO root directory.

  {cyan}reload{reset}
      Reload todo state from filesystem.

  {cyan}home{reset}
      Show kanban board and help summary (REPL default).

  {cyan}help{reset} [command|examples|verbose]
      Show help. 'help examples' for usage examples.
      'help verbose' for full command reference.
      'help <command>' for specific command help.

{bold}ENVIRONMENT{reset}

  TODO_ROOT    Override default todo directory
  NO_COLOR     Disable colored output
  EDITOR       Editor for 'edit ... open' command (default: nano)
"""

COMMAND_HELP = {
    "kanban": """
{bold}kanban{reset} [--all] [--done] [--cancelled]

Show kanban board organized by status columns.

By default, excludes Done and Cancelled to focus on active work.

{bold}Options:{reset}
    --all        Include Done and Cancelled columns
    --done       Include only Done column
    --cancelled  Include only Cancelled column

{bold}Examples:{reset}
    kanban           # Active todos only
    kanban --all     # Everything including archived
""",
    "list": """
{bold}list{reset} [status] [pattern] [--status s] [--tag t] [--flag f] [--assigned uri] [--sort key] [--flat] [--show-dates] [--all|--done|--cancelled]

List todos as a table with children indented under parents.

By default, excludes Done and Cancelled. Children of visible parents
are indented with a 2-space prefix to show hierarchy.

Supports glob patterns with * and ? wildcards to filter by name. A word
without a wildcard is the status; a second such word is refused, so write
a name filter as a pattern ('*uai_app*'). Unknown flags, empty values and
repeated options are refused. --json list takes exactly the same arguments,
and an explicit --sort orders the same way in both modes.

{bold}Options:{reset}
    --status <s>    Same as the positional status (code or name)
    --tag <t>       Only todos with this tag
    --flag <f>      Only todos with this flag
    --assigned <uri>  Only todos assigned to this URI
    --all / --done / --cancelled  Include completed todos
    --sort <key>    Sort by: name, status, created, updated, ref, flags
                    Default: status (then name within status)
    --flat          Disable child indentation (flat list)
    --show-dates    Show Created and Updated date columns
                    (automatic when --sort is created or updated)

{bold}Examples:{reset}
    list                     # Active todos, children indented
    list ready               # Only Ready status
    list IP                  # Only In_Progress (by code)
    list --sort name         # Sort alphabetically
    list --sort created      # Sort by creation date (dates shown)
    list --show-dates        # Show date columns
    list ready --sort name   # Filter and sort combined
    list '*memory*'          # Filter by name pattern
    list '*api*' --sort name # Pattern + sort
    list --flat              # No indentation
""",
    "ls": """
{bold}ls{reset} - Alias for {cyan}list{reset}. See: help list
""",
    "tree": """
{bold}tree{reset} [--all]

Show hierarchical tree view of todos.

Displays parent/child relationships visually. Useful for seeing
how subtasks relate to their parent todos.

{bold}Options:{reset}
    --all    Include Done and Cancelled todos

{bold}Example output:{reset}
    └── IP1 [IP] Parent Todo 🔥
        ├── IP2 [IP] Child One
        └── TR1 [TR] Child Two
""",
    "move": """
{bold}move{reset} <ref> [ref2...] to <target|root>
{bold}move{reset} --id <ref> [--id <ref>...] --parent <target|root>

Move one or more todos to become children of target, or back to root.
Prefer the `to` keyword (or --id/--parent) — the direction is explicit. The legacy bare `move <target>
<ref...>` form (target-first) still works for back-compat (todo_1347).

This physically relocates the directory. The todo's path changes.

{bold}To move under a parent:{reset}
    move IP2 to todo_0050_epic        # IP2 becomes child of todo_0050_epic
    move IP2 IP3 to todo_0050_epic    # Move multiple at once
    move --id IP2 --parent todo_0050_epic   # named form (used by the MCP tool)

{bold}To move back to root (unparent):{reset}
    move IP2 to root    # Move to root level
    move IP2 to .       # Same
    move IP2 IP3 to /   # Unparent multiple

{bold}Multiple sources are not atomic:{reset} each is moved independently; if one fails (e.g. a missing ref)
the others still move and the command reports failure. Move them one at a time if you need all-or-nothing.

{bold}move vs link:{reset}
    move  - Changes directory location (hierarchy)
    link  - Creates symlink reference (no hierarchy change)
""",
    "link": """
{bold}link{reset} <source> <target> [label]

Create a symlink relationship between todos.

Creates a symlink in source's data/ directory pointing to target.
Unlike move, neither todo changes location.

{bold}Use cases:{reset}
    - Cross-reference related work
    - Track dependencies without hierarchy
    - Link to external todos

{bold}Example:{reset}
    link IP2 RD1 depends_on      # IP2/data/depends_on -> RD1
    link IP2 RD1                 # Uses target name as label
""",
    "edit": """
{bold}edit{reset} <ref> [field]

Interactive editor for todo fields.

Without a field argument, shows a menu of all editable fields
with current values and keyboard shortcuts.

{bold}Fields:{reset}
    [t] title         Title and directory slug (auto-renames directory)
    [s] status        Current status
    [f] flags         Workflow flags (comma separated)
    [g] tags          Domain tags (comma separated)
    [c] child         Add/move child todo
    [d] description   Main description text
    [r] requirements  Requirements section
    [w] done_when     Completion criteria
    [n] notes         Add a timestamped note
    [o] open          Open notes.md in $EDITOR

Supports inline values: type 's ready' to set status directly,
'g api,backend' to add tags, 'c IP3' to move IP3 as child, etc.

{bold}Examples:{reset}
    edit IP2              # Interactive menu
    edit IP2 status       # Edit just status
    edit IP2 s ready      # Set status directly
    edit IP2 g api        # Add tag directly
    edit IP2 c IP3        # Move IP3 as child of IP2
    edit IP2 tags         # Edit tags (prefix with - to remove)
""",
    "status": """
{bold}status{reset} <new_status> <ref> [ref2 ...]

Change the status of one or more todos.

Status comes first, then one or more todo references.
Accepts full status names or two-letter codes (case-insensitive).

{bold}Valid statuses:{reset}
    TR  Triaging          NR  Needs_Research
    ND  Needs_Derivation  RD  Ready
    IP  In_Progress       RV  Reviewing
    AC  Accepting         BL  Blocked
    DN  Done              CN  Cancelled

When status is set to Done or Cancelled, all flags are automatically cleared.

{bold}Examples:{reset}
    status reviewing IP2     # By full name
    status RV IP2            # By code
    status ready 0038        # By todo number
    status IP RD1 RD2 RD3    # Multiple todos at once
""",
    "view": """
{bold}view{reset} <ref|path>

Show detailed information about a specific todo.

Displays metadata (status, flags, tags, dates, parent, children)
and all populated sections from notes.md.

{bold}Examples:{reset}
    view IP2            # By reference code
    view 0038           # By todo number
    view tool_arch      # By partial name match
""",
    "complete": """
{bold}complete{reset} <ref>

Mark a todo as Done and move it to the completed/ directory.
All flags are automatically cleared on completion.

{bold}Examples:{reset}
    complete IP2        # By reference code
    complete 0038       # By todo number
""",
    "delete": """
{bold}delete{reset} <ref> [--force]

Move a todo to the trash/ directory (soft delete).
Can be recovered from trash/ if needed.

{bold}Options:{reset}
    --force, -f    Skip confirmation prompt

{bold}Examples:{reset}
    delete TR5            # With confirmation
    delete TR5 --force    # Skip confirmation
    rm 0038               # Alias for delete
""",
    "priority": """
{bold}priority{reset} <High|Normal|Low> <ref>

Set a todo's named priority. Normal is the default and removes any stored
priority marker. Setting any level also retires the legacy high_priority flag.

{bold}Examples:{reset}
    priority High IP2
    priority Normal 0038
    priority Low todo_0652
""",
    "flag": """
{bold}flag{reset} add|remove <ref> <flag_name>

Add or remove a flag from a todo.

{bold}Common flags:{reset}
    needs_testing, blocked_by_other, quick_win

{bold}Examples:{reset}
    flag add IP2 quick_win
    flag remove IP2 needs_testing
""",
    "tag": """
{bold}tag{reset} add|remove <ref> <tag_name>

Add or remove a tag from a todo.

{bold}Examples:{reset}
    tag add IP2 api
    tag remove IP2 legacy
""",
    "assign": """
{bold}assign{reset} <ref> <uri>

Assign a URI to a todo. Stored in assigned.yml in the todo directory.
Multiple URIs can be assigned to the same todo.

{bold}Examples:{reset}
    assign IP2 uai://project/abc
    assign 0038 uai://session/20260521_043029_6784ebe3_cla
""",
    "unassign": """
{bold}unassign{reset} <ref> <uri>

Remove a URI assignment from a todo.
When the last assignment is removed, the assigned.yml file is deleted.

{bold}Examples:{reset}
    unassign IP2 uai://project/abc
""",
    "reviewer": """
{bold}reviewer{reset} add --id <ref> --uri <uri> [--override <reason>]
{bold}reviewer{reset} set --id <ref> [--uri <uri> ...] [--override <reason>]
{bold}reviewer{reset} remove --id <ref> --uri <uri>
{bold}reviewer{reset} check --id <ref> --uri <uri>
{bold}reviewer{reset} show --id <ref>

Flags may come in any order; the positional form `reviewer <verb> <ref> [<uri> ...]`
is also accepted.

Name a todo's reviewer(s), stored in reviewer.yml beside assigned.yml and
distinct from assignment. A todo without the file has no reviewer.
URIs: uai://session/<tracking_id>, uai://project/<id> or uai://team/<id> (the last two name the
same entity; teams are projects, todo_1419).

  add     one URI; adding an existing reviewer is reported, not duplicated
  set     replace the whole list atomically (no URIs clears it); one bad or
          conflicting URI writes nothing
  remove  one URI; removing the last deletes reviewer.yml
  check   READ-ONLY preview of `add`: allowed / would_refuse_reason /
          override_would_be_required / conflict. Writes nothing.
  show    the reviewers, plus conflicts that arose after one was named

Separation of duties: an assignee (exact URI) or a session that implemented the
work (moved it In_Progress->Reviewing) may not review it. add/set refuse that
with code REVIEWER_SOD (exit 1) unless --override gives a reason, which is
logged to history.log. If that audit line cannot be written, the override is
NOT applied: code OVERRIDE_AUDIT_FAILED, exit 1, list unchanged. JSON form: --json reviewer --action <verb> --id <ref>
[--uri <uri> ...] [--override <reason>].

{bold}Examples:{reset}
    reviewer add --id IP2 --uri uai://session/20260908_134523_181c42ed_cod
    reviewer set --id IP2 --uri uai://team/scaffolding --uri uai://session/20260908_134523_181c42ed_cod
    reviewer show --id IP2
    reviewer remove --id IP2 --uri uai://team/scaffolding
""",
    "move-session": """
{bold}move-session{reset} <old tracking id> <new tracking id> [--dry-run]

Move every open assignment and review of one session to another, in one pass. Takes tracking IDs, not names.
Done todos, completed/ and trash/ stay as they are; the templates are included.

In each todo one write swaps the old session for the new one, with a history line for each
(TODO_ACTOR names who did it). If the new session is the todo's assignee or implementer it may not
review it: that review stays where it is and is named. The same goes for a damaged file.
Exit code 1 if anything wasn't moved; running it again finishes the rest. --dry-run lists what it finds
and doesn't foretell refusals. JSON form: --json move-session <old> <new> [--dry-run].

{bold}Examples:{reset}
    move-session 20260908_134523_181c42ed_cla 20260909_090112_77ab01cd_cla --dry-run
""",
    "assigned": """
{bold}assigned{reset} <ref>

List all current URI assignments for a todo.

{bold}Examples:{reset}
    assigned IP2
    assigned 0038
""",
    "template": """
{bold}template{reset}

Show the notes template's suggested sections and hints (todo_1451). New todos get only their title;
the template is guidance, not copied into notes.md. Also: --json template.
""",
    "create": """
{bold}create{reset} <name> [--parent <ref>] [--status <s>] [--tags t1,t2] [--flags f1,f2]

Create a new todo.

In REPL mode without arguments, launches an interactive wizard.

{bold}Options:{reset}
    --parent <ref>     Create as child of another todo
    --status <status>  Initial status (default: triaging)
    --tags t1,t2       Comma-separated tags to add
    --flags f1,f2      Comma-separated flags to add

To put a todo in a project, assign it: assign <ref> uai://project/<id>

{bold}Examples:{reset}
    create fix_login_bug
    create api_refactor --status ready --tags api,backend
    create subtask --parent IP2 --flags needs_testing
""",
    "set-notes": """
{bold}set-notes{reset} <ref> [--content <text>] [--expect-sha256 <hex>] [--content-bytes <n>]

Replace a todo's whole notes.md. Without --content the new text is read from stdin.
With --expect-sha256 the write happens only if notes.md still has that sha256.
With --content-bytes it happens only if the new text has that many bytes, so that a text
that was cut off on the way can't replace the notes.

{bold}Exit codes:{reset}
    0  written
    1  any other failure, e.g. the todo does not exist, notes.md can't be read, or the new
       text doesn't have --content-bytes bytes
    2  bad arguments, including a malformed --expect-sha256 or --content-bytes
    3  --expect-sha256 did not match: notes.md changed on disk or is gone,
       nothing was written

{bold}Examples:{reset}
    set-notes 1777 --content "$TEXT" --expect-sha256 $REV
    cat notes.md | set-notes 1777
""",
}


def format_help(text: str) -> str:
    """Format help text with colors."""
    return text.format(
        bold=Colors.BOLD if Colors.enabled() else "",
        reset=Colors.RESET if Colors.enabled() else "",
        cyan=Colors.CYAN if Colors.enabled() else "",
        dim=Colors.DIM if Colors.enabled() else "",
        yellow=Colors.YELLOW if Colors.enabled() else "",
        version=VERSION,
    )


def cmd_help(args: list[str]) -> str:
    """Show help."""
    if not args:
        return format_help(HELP_OVERVIEW)
    
    topic = args[0].lower()
    
    if topic == "examples":
        return format_help(HELP_EXAMPLES)
    elif topic == "verbose":
        return format_help(HELP_VERBOSE)
    elif topic in COMMAND_HELP:
        return format_help(COMMAND_HELP[topic])
    else:
        # Try to find partial match
        for cmd, help_text in COMMAND_HELP.items():
            if cmd.startswith(topic):
                return format_help(help_text)
        # An unrecognised help topic is a caller argument error, not a
        # silent success. (todo_0740 review 2)
        mark_failed(2)
        return c(f"No help for: {topic}. Try 'help verbose' for all commands.", Colors.YELLOW)


# === REPL ===


def run_command(line: str, interactive: bool = True) -> str | None:
    """Parse and run a command, returning output string."""
    # Reset HERE rather than in main(), so the flag is per-command for every
    # caller. main() runs one command, but the REPL runs many in one process and
    # never reset — one failed command would have made every later command in
    # that session report failure too. (todo_0740 review)
    reset_exit_code()
    try:
        parts = shlex.split(line)
    except ValueError as e:
        return bad_args(f"Parse error: {e}")
    
    if not parts:
        return None
    
    cmd = parts[0].lower()
    args = parts[1:]

    # Resolve aliases
    COMMAND_ALIASES = {
        "ls": "list", "show": "view", "new": "create", "rm": "delete",
        "done": "complete", "dup": "duplicate", "?": "help",
        "mv": "move",
    }
    cmd = COMMAND_ALIASES.get(cmd, cmd)

    if cmd == "move-session":
        return cmd_move_session(args)                         # it reads the todos itself, once (todo_2203)

    # Commands that refresh the display cache (refs become current)
    DISPLAY_COMMANDS = {"kanban", "list", "tree", "view", "json", "home", "reload"}

    # In interactive mode, use cached refs for stability (todo_0081 item 9).
    # Display commands and CLI mode always load fresh state.
    if interactive and cmd not in DISPLAY_COMMANDS and _ref_cache["todos"] is not None:
        todos = _ref_cache["todos"]
        refs = _ref_cache["refs"]
    else:
        todos = load_todos()
        refs = build_reference_map(todos)
        _ref_cache["todos"] = todos
        _ref_cache["refs"] = refs

    # Command dispatch
    commands: dict[str, Callable] = {
        "kanban": lambda: cmd_kanban(args, todos, refs),
        "tree": lambda: cmd_tree(args, todos, refs),
        "list": lambda: cmd_list(args, todos, refs),
        "view": lambda: cmd_view(args, todos, refs),
        "get-section": lambda: cmd_get_section(args, todos, refs),
        "check-transition": lambda: cmd_check_transition(args, todos, refs),
        "status": lambda: cmd_status(args, todos, refs),
        "priority": lambda: cmd_priority(args, todos, refs),
        "flag": lambda: cmd_flag(args, todos, refs),
        "tag": lambda: cmd_tag(args, todos, refs),
        "create": lambda: cmd_create(args, todos, refs, interactive),
        "template": lambda: cmd_template(args, todos, refs),
        "move": lambda: cmd_move(args, todos, refs),
        "link": lambda: cmd_link(args, todos, refs),
        "edit": lambda: cmd_edit(args, todos, refs),
        "delete": lambda: cmd_delete(args, todos, refs, interactive),
        "purge": lambda: cmd_purge(args, todos, refs, interactive),
        "complete": lambda: cmd_complete(args, todos, refs),
        "duplicate": lambda: cmd_duplicate(args, todos, refs, interactive),
        "json": lambda: cmd_json(args, todos, refs),
        "validate": lambda: cmd_validate(args, todos, refs),
        "assign": lambda: cmd_assign(args, todos, refs),
        "unassign": lambda: cmd_unassign(args, todos, refs),
        "assigned": lambda: cmd_assigned(args, todos, refs),
        "reviewer": lambda: cmd_reviewer(args, todos, refs),
        "create-light": lambda: cmd_create_light(args, todos, refs),
        "history": lambda: cmd_history(args, todos, refs),
        "commits": lambda: cmd_commits(args, todos, refs),
        "comment": lambda: cmd_comment(args, todos, refs),
        "notify-comment": lambda: cmd_notify_comment(args, todos, refs),
        "migrate": lambda: cmd_migrate(args, todos, refs),
        "set-notes": lambda: cmd_set_notes(args, todos, refs),
        "help": lambda: cmd_help(args),
    }

    if cmd in commands:
        if cmd in ("list", "kanban"):
            _warn_missing_status()
        return commands[cmd]()

    # REPL-only commands
    if interactive:
        if cmd == "home":
            return cmd_kanban([], todos, refs) + "\n\n" + format_help(HELP_OVERVIEW)
        elif cmd == "root":
            if args:
                try:
                    set_current_root(Path(args[0]))
                    _ref_cache["todos"] = None  # Invalidate cache on root change
                    _ref_cache["refs"] = None
                    return c(f"Switched to: {CURRENT_ROOT}", Colors.GREEN)
                except Exception as e:
                    return fail(f"Error: {e}")
            else:
                return f"Current root: {CURRENT_ROOT}"
        elif cmd == "reload":
            _ref_cache["todos"] = None
            _ref_cache["refs"] = None
            return c("State reloaded", Colors.GREEN)
        elif cmd in ("quit", "exit", "q"):
            return None  # Signal to exit
    
    # An unrecognised command is a caller error (exit 2), not a no-op. It stays
    # yellow rather than red because the REPL treats it as a hint, so mark the
    # failure without recolouring — the CLI must not report it as success.
    # (todo_0740)
    mark_failed(2)
    return c(f"Unknown command: {cmd}. Try 'help' for options.", Colors.YELLOW)


def repl() -> None:
    """Interactive REPL mode."""
    from common_utils.lib_readline import setup_readline
    setup_readline(history_file=HISTORY_FILE, history_length=500)

    print(c(f"todo_mgr v{VERSION}", Colors.BOLD), f"- TODO_ROOT={CURRENT_ROOT}")
    print(run_command("kanban"))
    _warn_load_errors()
    print()
    print(c("Type 'help' for commands, 'quit' to exit.", Colors.DIM))

    while True:
        try:
            # Wrap ANSI codes in \001..\002 so readline knows they're
            # non-printing — fixes cursor offset on arrow-key history navigation
            if Colors.enabled():
                prompt = f"\001{Colors.CYAN}\002todo> \001{Colors.RESET}\002"
            else:
                prompt = "todo> "
            line = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break
        
        if not line:
            continue
        
        if line.lower() in ("quit", "exit", "q"):
            break
        
        result = run_command(line, interactive=True)
        if result:
            print(result)
        _warn_load_errors()


def _json_leftovers(cmd_args: list[str], positional_name: str | None) -> dict | None:
    """Reject anything the JSON parser did not consume, BEFORE any mutation.

    JSON mode pops the flags it knows and silently ignored the rest, so
    `--json create Name extra` and `--json create N --bogus x` both CREATED a todo
    and exited 0 — the exact partial-read the text path refuses. Same rule, same
    classification, enforced for both. (todo_0740 review 4)
    """
    left = list(cmd_args)
    if positional_name is not None and left and left[0] == positional_name:
        left = left[1:]                      # the name was taken positionally
    if not left:
        return None
    unknown = [a for a in left if a.startswith("--")]
    extra = [a for a in left if not a.startswith("--")]
    parts = []
    if unknown:
        parts.append(f"unrecognised flag(s): {' '.join(unknown)}")
    if extra:
        parts.append("unexpected extra argument(s): "
                     + " ".join(repr(a) for a in extra))
    return {"success": False, "argument_error": True,
            "error": "Error: " + "; ".join(parts) + ". Nothing was created."}


def run_json_command(args: list[str]) -> None:
    """Run a command in JSON mode — calls ops_* functions and prints JSON to stdout."""
    if not args:
        print(json.dumps({"error": "No command provided"}))
        sys.exit(2)   # missing argument (todo_0740 review)

    cmd = args[0].lower()
    cmd_args = args[1:]
    _LAST_LOAD_ERRORS.clear()

    try:
        if cmd == "list":
            # todo_0891: the same parser as text mode, so positional filters are applied here too
            # and an argument JSON mode can't honour is refused rather than dropped.
            opts, error = _parse_list_args(cmd_args)
            if error:
                result = {"success": False, "argument_error": True, "todos": [], "count": 0,
                          "error": f"Error: {error}. {LIST_USAGE}"}
            else:
                result = ops_list(
                    status=opts["status"], tag=opts["tag"], flag=opts["flag"],
                    assigned=opts["assigned"], name_pattern=opts["name_pattern"],
                    sort_key=opts["sort_key"], include_all=opts["include_all"],
                    include_done=opts["include_done"], include_cancelled=opts["include_cancelled"],
                )
                _warn_missing_status()
        elif cmd == "get":
            if not cmd_args:
                result = {"error": "Usage: get <identifier>"}
            else:
                result = ops_get(cmd_args[0])
        elif cmd == "get-section":
            # todo_1074 dual-path: the section-scoped read on the --json/MCP path too. Accepts the
            # section as the second positional OR via --section (mirrors update's --section flag).
            sect = _pop_flag(cmd_args, "--section") or (cmd_args[1] if len(cmd_args) > 1 else None)
            ident = cmd_args[0] if cmd_args else None
            if not ident or not sect:
                result = {"error": "Usage: get-section <identifier> <section>"}
            else:
                result = ops_get_section(ident, sect)
        elif cmd == "update-sent":
            # todo_0771: JSON mode only. The payload comes on stdin, so there are no values among the arguments.
            if cmd_args:
                result = {"success": False, "argument_error": True,
                          "error": "Usage: --json update-sent, with the JSON on stdin; nothing was recorded"}
            else:
                try:
                    payload = json.loads(sys.stdin.read())
                except ValueError:                             # its message would quote the input
                    payload = None
                result = ops_update_sent(payload)
        elif cmd == "last-updates-sent":
            result = ({"success": False, "argument_error": True, "error": "Usage: --json last-updates-sent"}
                      if cmd_args else ops_last_updates_sent())
        elif cmd == "check-transition":
            # todo_1392 dual-path: read-only transition preview on the --json/MCP path. Target status is the
            # second positional OR --to; optional --note.
            note_txt = _pop_flag(cmd_args, "--note") or ""
            to_st = _pop_flag(cmd_args, "--to")
            pos = [a for a in cmd_args if not a.startswith("-")]
            ident = pos[0] if pos else None
            to_st = to_st or (pos[1] if len(pos) > 1 else None)
            if not ident or not to_st:
                result = {"error": "Usage: check-transition <identifier> <to_status> [--note <text>]"}
            else:
                result = ops_check_transition(ident, to_st, note=note_txt)
        elif cmd == "template":
            try:
                result = template_guidance() or {"error": "No notes template found"}
            except (OSError, UnicodeError) as e:
                result = {"error": f"notes template unreadable: {e}"}
        elif cmd == "create":
            name = _pop_flag(cmd_args, "--name") or (cmd_args[0] if cmd_args else None)
            if not name:
                result = {"error": "Usage: create --name <name>", "argument_error": True}
            else:
                # Pop every flag we understand FIRST, then refuse anything left
                # over — before ops_create touches the filesystem.
                _desc = _pop_flag(cmd_args, "--description") or ""
                _tags = _pop_flag_list(cmd_args, "--tags")
                _status = _pop_flag(cmd_args, "--status") or "triaging"
                _source = _pop_flag(cmd_args, "--source") or "agent"
                _by = _pop_flag(cmd_args, "--by") or ""
                result = _json_leftovers(cmd_args, name) or ops_create(
                    name=name,
                    description=_desc,
                    tags=_tags,
                    status=_status,
                    source=_source,
                    created_by=_by,
                )
        elif cmd == "update":
            identifier = _pop_flag(cmd_args, "--id")
            if not identifier and cmd_args and not cmd_args[0].startswith("-"):
                identifier = cmd_args.pop(0)                     # update <ref> --section ...
            section = _pop_flag(cmd_args, "--section")
            content = _pop_flag(cmd_args, "--content")
            # todo_1398: --append / --mode append add to the section instead of replacing; --override bypasses
            # the destructive-replace guard. Default stays replace, so existing callers are unchanged.
            # One given badly (no value, empty, twice, --append against --mode replace) is an error, never
            # quietly a plain replace. So is ANY word left over: a typo (--apend) or the unsupported
            # --mode=append form would otherwise be ignored and the section replaced (Rook, r2 review).
            _append = "--append" in cmd_args
            if _append:
                cmd_args.remove("--append")
            _mode = _pop_flag(cmd_args, "--mode")
            _override = _pop_flag(cmd_args, "--override")
            _bad = (bool(cmd_args)
                    or any(re.match(r"--(append|mode|override)(=|$)", v or "") for v in (section, content))
                    or _mode == ""
                    or (_override is not None and (not _override.strip() or _override.startswith("--")))
                    or (_append and _mode not in (None, "append")))
            if _bad or not all([identifier, section, content]):
                result = {"error": "Usage: update --id <id> --section <section> --content <content> "
                                   "[--append | --mode append] [--override <reason>]"}
            else:
                result = ops_update(identifier=identifier, section=section, content=content,
                                    mode="append" if _append else (_mode or "replace"),
                                    override=_override or "")
        elif cmd == "create-light":
            note_text = _pop_flag(cmd_args, "--summary") or ""
            name = _pop_flag(cmd_args, "--name") or (cmd_args[0] if cmd_args else None)
            if not name:
                result = {"error": "Usage: create-light --name <name> [--summary <s>] "
                                   "[--status <s>] "
                                   "[--source agent|backfill|manual] [--by <session>]"}
            else:
                _status = _pop_flag(cmd_args, "--status") or "triaging"
                _source = _pop_flag(cmd_args, "--source") or "agent"
                _by = _pop_flag(cmd_args, "--by") or ""
                result = _json_leftovers(cmd_args, name) or ops_create_light(
                    name=name,
                    summary=note_text,
                    status=_status,
                    source=_source,
                    created_by=_by,
                )
        elif cmd == "history":
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args[0] if cmd_args else None)
            if not identifier:
                result = {"error": "Usage: history <id>"}
            else:
                result = ops_history(identifier)
        elif cmd == "commits":
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args.pop(0) if cmd_args else None)
            result = {"error": _COMMITS_USAGE} if not identifier or cmd_args else ops_commits(identifier)
        elif cmd == "status":
            note_text = _pop_flag(cmd_args, "--note") or ""
            # todo_0718: carry --override through the --json/MCP path too (dual-path parity with cmd_status).
            override_text = _pop_flag(cmd_args, "--override") or ""
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args[0] if len(cmd_args) >= 2 else None)
            new_status = _pop_flag(cmd_args, "--status") or (cmd_args[1] if len(cmd_args) >= 2 else None)
            if not identifier or not new_status:
                result = {"error": "Usage: status --id <id> --status <status> [--note <note>] [--override <reason>]"}
            else:
                result = ops_status([identifier], new_status, note=note_text, override=override_text)
        elif cmd == "flag":
            action = _pop_flag(cmd_args, "--action") or (cmd_args[0] if len(cmd_args) >= 3 else None)
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args[1] if len(cmd_args) >= 3 else None)
            flag_name = _pop_flag(cmd_args, "--flag") or (cmd_args[2] if len(cmd_args) >= 3 else None)
            if not all([action, identifier, flag_name]):
                result = {"error": "Usage: flag --action add|remove --id <id> --flag <flag>"}
            else:
                result = ops_flag(action, identifier, flag_name)
        elif cmd == "tag":
            action = _pop_flag(cmd_args, "--action") or (cmd_args[0] if len(cmd_args) >= 3 else None)
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args[1] if len(cmd_args) >= 3 else None)
            tag_name = _pop_flag(cmd_args, "--tag") or (cmd_args[2] if len(cmd_args) >= 3 else None)
            if not all([action, identifier, tag_name]):
                result = {"error": "Usage: tag --action add|remove --id <id> --tag <tag>"}
            else:
                result = ops_tag(action, identifier, tag_name)
        elif cmd == "complete":
            override_text = _pop_flag(cmd_args, "--override") or ""   # todo_0718: complete goes through the gate
            if not cmd_args:
                result = {"error": "Usage: complete <identifier> [--override <reason>]"}
            else:
                result = ops_complete(cmd_args[0], override=override_text)
        elif cmd == "trash":
            if not cmd_args:
                result = {"error": "Usage: trash <identifier>"}
            else:
                result = ops_trash(cmd_args[0])
        elif cmd == "move":
            # Share cmd_move's parser so the --json path accepts the SAME forms, in the SAME order, as the
            # plain CLI (todo_1347 #1, Hamilton 2026-10-30): named --id/--parent, `<ref> to <target>`, and the
            # legacy bare `<target> <ref...>` (target-FIRST). Previously this path read the bare pair
            # SOURCE-first, so `move A B` meant opposite things with vs without --json.
            try:
                sources, target = _parse_move_args(cmd_args)
            except ValueError as e:
                # Always carry success:false so a caller checking `success is False` sees the failure
                # (Prism nit); argument_error:True makes a malformed move exit 2, matching plain bad_args and
                # the other JSON handlers (Sparks nit, todo_1347) — not exit 1 (an operational failure).
                result = {"success": False, "error": str(e), "argument_error": True}
            else:
                results = [ops_move(s, target) for s in sources]
                if len(results) == 1:
                    result = results[0]
                else:
                    # Multi-source: lift the first per-item error to the top level so the reason isn't buried
                    # in results[] (Prism nit). Not atomic — exact sources still move; see `move` help.
                    first_error = next((r.get("error") for r in results if not r.get("success")), "")
                    result = {
                        "success": all(r.get("success") for r in results),
                        "error": first_error,
                        "results": results,
                    }
        elif cmd == "kanban":
            result = ops_kanban()
            _warn_missing_status()
        elif cmd == "validate":
            result = ops_validate()
        elif cmd == "assign":
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args[0] if len(cmd_args) >= 2 else None)
            uri = _pop_flag(cmd_args, "--uri") or (cmd_args[1] if len(cmd_args) >= 2 else None)
            if not identifier or not uri:
                result = {"error": "Usage: assign --id <id> --uri <uri>"}
            else:
                result = ops_assign(identifier, uri)
        elif cmd == "unassign":
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args[0] if len(cmd_args) >= 2 else None)
            uri = _pop_flag(cmd_args, "--uri") or (cmd_args[1] if len(cmd_args) >= 2 else None)
            if not identifier or not uri:
                result = {"error": "Usage: unassign --id <id> --uri <uri>"}
            else:
                result = ops_unassign(identifier, uri)
        elif cmd == "assigned":
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args[0] if cmd_args else None)
            if not identifier:
                result = {"error": "Usage: assigned <identifier>"}
            else:
                result = ops_assigned(identifier)
        elif cmd == "move-session":   # todo_2203
            result = _parse_move_session(cmd_args)
        elif cmd == "reviewer":   # todo_1421
            override_text = _pop_flag(cmd_args, "--override") or ""
            action = _pop_flag(cmd_args, "--action") or (cmd_args.pop(0) if cmd_args else None)
            identifier = _pop_flag(cmd_args, "--id") or (cmd_args.pop(0) if cmd_args else None)
            uris = []
            while (u := _pop_flag(cmd_args, "--uri")) is not None:   # repeatable, for `set`
                uris.append(u)
            uris += cmd_args                                         # positional form
            usage = ("Usage: reviewer --action add|set|remove|check|show --id <id> [--uri <uri> ...] "
                     "[--override <reason>]")
            one_uri = action in ("add", "remove", "check")
            if (action not in ("add", "set", "remove", "check", "show") or not identifier
                    or (one_uri and len(uris) != 1)):
                result = {"success": False, "error": usage, "argument_error": True}
            elif action == "add":
                result = ops_reviewer_add(identifier, uris[0], override=override_text)
            elif action == "set":
                result = ops_reviewer_set(identifier, uris, override=override_text)
            elif action == "remove":
                result = ops_reviewer_remove(identifier, uris[0])
            elif action == "check":
                result = ops_reviewer_check(identifier, uris[0])
            else:
                result = ops_reviewer_show(identifier)
        elif cmd == "find":
            pattern = _pop_flag(cmd_args, "--pattern") or (cmd_args[0] if cmd_args else None)
            if not pattern:
                result = {"error": "Usage: find --pattern <glob>"}
            else:
                result = ops_list(name_pattern=pattern, include_all=True)
        else:
            result = {"error": f"Unknown JSON command: {cmd}"}

        if isinstance(result, dict) and _LAST_LOAD_ERRORS:   # todo_1677: absent when every file was read
            result["load_errors"] = list(_LAST_LOAD_ERRORS)
        print(json.dumps(result, indent=2, default=str))
        _warn_load_errors()
        # JSON mode had the same defect as the text path: an {"error": ...} or
        # success=False payload printed fine and the process still exited 0, so
        # every caller (the workflow MCP server included) read a failure as a
        # success. The payload is the evidence; this is the indicator. (todo_0740)
        if isinstance(result, dict):
            failed = (bool(result.get("error"))
                      or result.get("success") is False
                      or result.get("valid") is False)
            if failed:
                # Same classification as text mode, and stated the same way rather
                # than sniffed: an argument problem is 2 wherever it happens. An
                # unknown command was exiting 1 here and 2 in text mode for the
                # identical mistake. (todo_0740 review 2)
                err = str(result.get("error", ""))
                argument_error = (result.get("argument_error") is True
                                  or err.lstrip().startswith("Usage:")
                                  or err.startswith("Unknown JSON command:")
                                  or err.startswith("No command provided"))
                sys.exit(2 if argument_error else 1)
    except Exception as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(1)


def _pop_flag(args: list[str], flag: str) -> str | None:
    """Extract a --flag value from args list, removing both flag and value."""
    try:
        idx = args.index(flag)
        if idx + 1 < len(args):
            value = args[idx + 1]
            del args[idx:idx + 2]
            return value
    except ValueError:
        pass
    return None


def _pop_flag_list(args: list[str], flag: str) -> list[str] | None:
    """Extract a --flag value as comma-separated list."""
    value = _pop_flag(args, flag)
    if value:
        return [t.strip() for t in value.split(",") if t.strip()]
    return None


def main() -> None:
    """Main entry point."""
    args = sys.argv[1:]

    # Handle flags
    json_mode = False
    i = 0
    while i < len(args):
        if args[i] in ("--root", "-r"):
            if i + 1 < len(args):
                try:
                    set_current_root(Path(args[i + 1]))
                except Exception as e:
                    print(c(f"Error setting root: {e}", Colors.RED), file=sys.stderr)
                    sys.exit(2)   # bad argument value (todo_0740 review)
                args = args[:i] + args[i+2:]
            else:
                print(c("Missing value for --root", Colors.RED), file=sys.stderr)
                sys.exit(2)   # missing argument value (todo_0740 review)
        elif args[i] == "--json":
            json_mode = True
            args = args[:i] + args[i+1:]
        elif args[i] == "--no-color":
            Colors.disable()
            args = args[:i] + args[i+1:]
        elif args[i] in ("--help", "-h"):
            print(format_help(HELP_OVERVIEW))
            sys.exit(0)
        elif args[i] == "--version":
            print(f"todo_mgr v{VERSION}")
            sys.exit(0)
        else:
            i += 1

    # JSON mode — structured output for MCP/scripts
    if json_mode:
        Colors.disable()
        run_json_command(args)
        return

    # If no command args, run REPL
    if not args:
        repl()
        return

    # Otherwise, run single command (CLI mode)
    command_line = " ".join(shlex.quote(a) for a in args)
    reset_exit_code()
    result = run_command(command_line, interactive=False)

    if result:
        # Errors belong on stderr so a caller can separate them from output
        # (scripts/DESIGN.md: the log is the evidence channel, the exit code the
        # indicator). Both are required; neither substitutes for the other.
        print(result, file=sys.stderr if current_exit_code() else sys.stdout)
    _warn_load_errors()

    sys.exit(current_exit_code())


if __name__ == "__main__":
    main()
