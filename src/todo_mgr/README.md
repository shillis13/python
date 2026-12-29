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

`set-notes --content-bytes <n>` (todo_2116) says how long the new text is. If it was cut off on the way, for example
because the app died while sending it, nothing is written: **1**, and stderr starts with `incomplete:`. A malformed number: **2**.

The stderr text for 3 still starts with `conflict:`.

## Replacing or adding to a section

`todo_mgr --json update --id <todo> --section <name> --content <text>` **replaces** the
section. To add to it instead, pass `--append` (or `--mode append`). Any other mode, and any of
these options given without its value, is refused and nothing is written. So is any word `update`
doesn't recognise, including the `--mode=append` form: write the value as a separate word.

Appended text has to stay inside its section, so an append is also refused when it contains a
heading at or above the section's own level (use a deeper one), or leaves a code fence open.

A replace is *destructive* when it would discard more than half of the section and more than
200 bytes (todo_1398). What happens then:

- **By default** it goes through, and one line is added to `.todo_1398_would_refuse.log` in the
  todo root.
- **With `TODO_1398_ENFORCE=1`** it is refused and notes.md is left as it was. This is off until
  PianoMan turns it on.
- **With `--override "<reason>"`** it goes through either way, and the reason is recorded in the
  todo's history.log first. If that line can't be written, nothing is changed.

## A change to the text leaves a history line

Every command that changes a todo's text or title (`set-notes`, `update`, `edit`, a note, `migrate`) adds one line to
history.log once the text is saved (todo_2149). Its kind is `section`, like the override line above, and its note begins
with `TEXT:`

    2026-12-26T00:30:00-05:00 | section | <session> | TEXT: replaced 'Plan' | sha256 1a2b3c4d5e6f

- **It never holds any of the text or the title,** only what was done, the section's name if it's known, and the first
  12 characters of the new notes.md's sha256.
- **Name somebody for the text only if that hash is still the file's.** Otherwise the file was changed directly
  since then, by nobody knows whom.
- **No line** when nothing changed, or only the end of the file, and for a new or duplicated todo, whose first line says so.
- **If the line can't be written, the save still counts,** and the caller gets a warning (`warning` in the result).
- The todo's "updated" time follows, because it's the time of the last history line.

## A todo with a damaged file

If one of a todo's files can't be read (bytes that aren't valid UTF-8, broken YAML, no permission), every command still
works (todo_1677). That todo loads under its folder name, with what the damaged file holds left empty.

- **Every command names it**, one line per damaged file, on stderr after its own output:
  `todo_mgr: todo_0012_example notes.md unreadable: invalid UTF-8 at byte 1234; shown by folder name`
- **`--json`** adds `load_errors` to the result: `todo`, `path`, `file`, `error`, `offset` (the byte, or null) and
  `effect`. In a list, the todo itself carries `load_error`. Neither key is there when every file was read. The text
  command `json` prints a bare list, so there the stderr line is the notice.
- **`validate`** reports each one as `unreadable_file`.

A command that writes the damaged file, or whose check reads it, refuses, and `--override` doesn't change that:

| Damaged file | What refuses on that todo |
|---|---|
| `notes.md` | `set-notes`, `update`, `get-section`, `edit` (menu, title, sections, note), `link` from it, `duplicate`, `migrate` |
| `assigned.yml`, `reviewer.yml` | status changes, `complete`, `assign`, `unassign`, `reviewer add`, `set` and `remove`, `move-session` (that todo only) |
| `history.log` | `comment`, `reviewer add` and `set`, `move-session` (that review only), `migrate` |
| `origin.yml` | `migrate` |
| `summary` | nothing |

`check-transition` and `reviewer check` say the same in advance. A comment is saved when `assigned.yml` is damaged, and
the reply says nobody was told.

**A damaged `history.log` never blocks a status change** (todo_0718). For a move out of Reviewing or Testing, the result
carries a `warning` that the check against approving your own work was skipped or incomplete.

Nothing repairs or rewrites a damaged file. Fix it by hand.

## One session's todos to another

`todo_mgr move-session <old id> <new id>` moves every open assignment and review of one session to another in one pass
(todo_2203). A takeover does the same by importing `ops_move_session(old, new, root=..., actor=...)`. `--dry-run` lists what
it would move. `todo_mgr help move-session` has the rules.

**Who writes `assigned.yml` and `reviewer.yml`** (`assign`, `unassign`, `reviewer add`, `set`, `remove`, `move-session`) holds the
todo's `notes_lock` from reading the list to replacing it, so two writers can't undo each other, and replaces the file whole
(`_write_uri_list`). `move-session` also holds the todo-number lock, so no todo is moved while it looks. Take that one first.

## A todo's commits

`todo_mgr commits <todo>` lists the commits that serve a todo, by commit ID. Add `--json` for the full record. Each one is either:

- **label:** a published commit with its own `Todo: todo_NNNN` line; or
- **recorded:** a `commit` line in the todo's history.log.

*Published* means on this machine's copy of `origin/main`; git is asked for each recorded commit. If two todos share a number, a
label can't tell them apart: its commits show on both, and `same_number` names the other one.

Nothing is guessed from dates or files, and a commit that only moves submodule pointers isn't listed. `searched` names the
repos that were read. One that can't be read is named under `unread`, and `complete` is then false. It's also false if the
todo's own history.log is damaged, since recorded commits may be missing. The list of repos is in `_commit_repos()`.

`folders` says where each repo in `searched` is on this machine, for a program that asks git for more, such as the app's Files
tab. `also` holds the numbers of the other todos a commit is labelled for (todo_1444).

## Kinds of history line

A history.log line is a status change if its kind starts with a capital, and an event if it starts with a lowercase letter
(`comment`, `assign`, `commit` and so on). Keep any new event kind lowercase: that is the whole rule, here and in the app.

## Tests

The `test_*.py` files beside `todo_mgr.py` run with pytest from this folder, with
`PYTHONPATH` set to `src`. Each one creates its own temp todo root, so none of them
touch the real todos.

## Updates sent (todo_0771)

`updates_sent.log` in a todo's folder says who was told about it with Work Mgr's "Send Updates", and when. One line per
send: `<sent at> | <sender> | <recipients> | <changes from> | <changes up to> | <kinds>`. The last three say what the message
covered. A change of another kind, or from another time, was in no message.

- `--json update-sent` records one round for several todos. The JSON comes on stdin:
  `{"from": "<ISO time>", "through": "<ISO time>", "kinds": ["status"], "sent": [{"todo": "todo_0001_folder_name", "to": ["<session id>"]}]}`. A malformed payload records
  nothing (exit 2). Otherwise `results` has one entry per todo, and the exit code is 1 if one couldn't be written.
- `--json last-updates-sent` gives the last 50 sends of every todo that has any, newest last, by folder name, because a few numbers belong
  to two todos. A damaged file is named in `unreadable`:
  show that todo, don't take it for "nothing new".

It tells nobody and isn't in `history.log`, so sending doesn't change a todo's "updated" time. `duplicate` leaves it out.
