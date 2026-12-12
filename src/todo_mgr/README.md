# todo_mgr

The todo manager: the one tool that reads and writes todos (folders under the todo root
holding `notes.md` or a one-line `summary`, a `<Status>.status` file and `origin.yml`).
Callers, the workflow MCP server and the UAI app included, go through it rather than
writing todo files directly.

- `todo_mgr` with no arguments opens an interactive REPL.
- `todo_mgr <command> [args...]` runs one command. `todo_mgr help` lists the commands and
  `todo_mgr help <command>` describes one.
- `todo_mgr --json <command> ...` prints a JSON result instead of text.
- `--root <dir>` points it at another todo root (tests use a temp folder).

The design is in `docs/01_current_design.md`.

## Exit codes

Every command exits with one of these, in text and JSON mode alike:

| Code | Meaning |
|---|---|
| 0 | success, including a filtered listing that matches nothing |
| 1 | the operation failed, or a target named explicitly does not exist |
| 2 | usage error: missing or malformed arguments |
| 3 | `set-notes --expect-sha256` refused: notes.md changed on disk or is gone, and nothing was written |

Code 3 belongs to `set-notes` only (todo_1777). It lets a caller such as the UAI todo
editor keep the user's draft and ask them to reload, without parsing stderr:

- The hash no longer matches, or the todo has no notes.md any more (a summary-only todo):
  **3**. The revision the caller read is gone.
- notes.md is there but can't be read (a permission error, say): **1**. That is a failure,
  not a conflict.
- A malformed `--expect-sha256` value: **2**, and nothing is written.

The stderr text for 3 still starts with `conflict:`.

## Tests

The `test_*.py` files beside `todo_mgr.py` run with pytest from this folder, with
`PYTHONPATH` set to `src`. Each one creates its own temp todo root, so none of them
touch the real todos.
