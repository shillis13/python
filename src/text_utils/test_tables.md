# Table Reformatter Test Cases

This file contains various table formats, prose, and non-table content for testing the markdown table reformatter. Each section is labeled with what the reformatter should do.

## 1. Standard pipe table with minimal separators

| Layer | Meaning | Owner |
|---|---|---|
| `tracking_id` | Workspace primary key (`YYYYMMDD_HHMMSS_{uuid8}_{platform3}`) | `ai_launcher.py` |
| Terminal session | Attachable tmux/zellij name (same as tracking_id) | Substrate |
| `cli_session_id` | Platform-native conversation UUID | Platform CLI + discovery |
| `parent_tracking_id` | Lineage: worker/fork/handoff parent | Launcher/session store |
| `display_name` | Human-friendly name (chosen by agent or user) | Session store |

## 2. Pipe table with aligned separators and colons

| Status   | Description                  | Count |
|:---------|:----------------------------:|------:|
| Active   | Currently running sessions   |    12 |
| Stopped  | Gracefully terminated        |     8 |
| Crashed  | Unexpected termination       |     1 |
| Pending  | Queued for launch            |     3 |

## 3. Simple two-column table

| Key | Value |
|-----|-------|
| name | Relay |
| role | MCP consolidation |
| status | complete |

## 4. Wide table that needs wrapping

| Server | Lines | Domain | Tools | Dependencies | Notes |
|--------|-------|--------|-------|-------------|-------|
| workflow | 857 | task management | workflow_list_tasks, workflow_gen_task, workflow_todo_list, workflow_todo_create, workflow_devtree_create, workflow_devtree_status | task_coord_lib, todo_mgr, devtree scripts | Consolidates task-coord + todo + devtree into single server |
| knowledge | 1961 | information retrieval | knowledge_search, knowledge_memory_read, knowledge_condense_history, knowledge_get_role, knowledge_read_session | search_lib, memory_lib, guidance_lib, read_jsonl.py | Largest group: 5 servers merged, 39 tools total |
| sessions | 928 | session lifecycle | sessions_launch_agent, sessions_set, sessions_reason_on_text, sessions_list_sessions | agent_ops, session_mgr.py, lllm_prompt.py | local-llm needs rework to pure prompt-response |

Some prose between tables to make sure the reformatter doesn't eat it.

Here's a paragraph with `backtick code` and **bold text** and a [markdown link](https://example.com). This should pass through completely unchanged. The reformatter should only touch table blocks.

## 5. Box-drawing table (already formatted)

┌──────────┬─────────┬────────────┐
│ **Name** │ **Age** │ **City**   │
├──────────┼─────────┼────────────┤
│ Alice    │ 30      │ Portland   │
├──────────┼─────────┼────────────┤
│ Bob      │ 25      │ Seattle    │
├──────────┼─────────┼────────────┤
│ Charlie  │ 35      │ San Diego  │
└──────────┴─────────┴────────────┘

## 6. Table with backtick-heavy content

| Function | Signature | Returns |
|----------|-----------|---------|
| `get_db()` | `() -> Optional[sqlite3.Connection]` | Database connection or None |
| `handle_search()` | `(arguments: dict, db: Connection) -> str` | JSON search results |
| `handle_get_role()` | `(arguments: dict, db: Connection) -> str` | Assembled role content |
| `parse_endpoint()` | `(uri: str) -> Endpoint` | Parsed callback endpoint |

## 7. Single-row table

| Platform | Config Path |
|----------|-------------|
| Claude CLI | `~/.claude/mcp_cli_config.json` |

## 8. Table with empty cells

| Field | Required | Default | Notes |
|-------|----------|---------|-------|
| name | yes | | Must be unique |
| description | no | | |
| status | yes | active | One of: active, deprecated, archived |
| audience | no | all | |
| depends_on | no | [] | Relative to AI_ROOT |

## 9. ASCII art that should NOT be reformatted

```
+----------+----------+
| Header 1 | Header 2 |
+----------+----------+
| Cell 1   | Cell 2   |
+----------+----------+
```

And here is a simple diagram:

```
  ┌─────────┐     ┌──────────┐
  │ MCP     │────>│ Script   │
  │ Server  │     │ (CLI)    │
  └─────────┘     └──────────┘
       │
       v
  ┌─────────┐
  │ Claude  │
  │ Code    │
  └─────────┘
```

## 10. Table immediately after a code fence

```python
def hello():
    print("world")
```

| Input | Output | Status |
|-------|--------|--------|
| "hello" | "world" | pass |
| "" | RuntimeError | pass |
| None | TypeError | fail |

## 11. Pipe table with no leading/trailing pipes

Layer | Meaning | Owner
---|---|---
`tracking_id` | Primary key | Launcher
`display_name` | Friendly name | User

## 12. Table with very long single cell

| Error | Details |
|-------|---------|
| CONFLICT | File `ai_general/apps/mcps/knowledge/tools/knowledge_guidance.py` was modified by session `20260503_012859_893c929d_cla` since you last read it at 2026-05-03T17:06:20Z. Current mtime: 2026-05-03T19:48:33Z. Re-read the file before editing. |
| TIMEOUT | Request to `http://localhost:11881/v1/chat/completions` timed out after 300 seconds waiting for model `qwen3-30b-instruct` to respond. The server process (PID 48291) is still running but may be overloaded. |

## 13. Mixed content stress test

Here is some text before a table.

| A | B |
|---|---|
| 1 | 2 |

Here is text between two tables. It contains a | pipe character that is NOT a table.

| C | D | E |
|---|---|---|
| x | y | z |
| a | b | c |

And here is trailing text after the last table. This paragraph should survive intact, including its **bold**, `code`, and *italic* formatting.

## 14. Header wrapping with bold marker width regression

| Entity | Unique | Persists | Stateful | Takes action | Comms target | Notes |
|--------|--------|----------|----------|-------------|-------------|-------|
| Session | Yes | Yes | Yes | Yes | Yes | Primary actor. Identity in session_store (SQLite). |
| Project | Yes | Yes | Yes | No | Yes (via roles) | Unified entity — IS a team. Roles, sessions, optional sub-teams. |
| Game | Yes | Yes | Yes | Yes | Yes | Extends Project. Game engine, board state, turns. |
| Terminal | Yes | TBD | Yes | Maybe | Maybe | Addressable infrastructure. Entity status TBD — depends on whether Terminals gain comms. |

## 15. Bold first-column sizing at 140 chars

| Type | Lifecycle | Design impact |
|---|---|---|
| **knowledge / instructions** | Authored, edited, versioned. Relatively static. | Full CRUD + version history + convention lint. The "library" core. |
| **briefs** | *Generated* (condense/auto-brief), superseded/refreshed, freshness-tracked, **referenceable** by roles/profiles, archived-when-stale. | Must show provenance (generated-by session, source, generated-at), support supersede/regenerate (delegating to the condense pipeline), and appear as link *targets* in the reference graph. |
| **memories** | Continuously *appended* (slots), tiered load (AUTO/TOPIC/DEMAND), pruned/condensed, **shared** across sessions. | The Mgr edits slot *definitions* (manifest + tiers) and supports prune/condense of contents — not a plain file editor. |

## 16. Prose Description starved by proportional shrink (regression)

# Regression fixture: wrap-friendly Description must stay the widest column under -w 150.
# (Proportional natural-width shrink + reclaim-from-flex previously collapsed it to ~17.)

| # | Capability | Description | Walker | Claude | Codex | OMP |
|---|---|---|---|---|---|---|
| 1 | `context_stats` | Report Context size: on-chain Records, estimated tokens, per-category bytes | entrance→claude+codex | ✅ | ✅ | ⚠️ Claude-shaped error |
| 1b | `context_stats --mode histo` | Same, rendered as a per-Turn histogram | entrance→claude+codex | ✅ | ✅ | ⚠️ Claude-shaped error |
| 2 | `offload_cycle` | Stop → back up → Offload → verify → restart, for one session | entrance→claude+codex | ✅ | ✅ | ✅ refuses by name |
| 3 | `summarize_turns` | Produce summary TEXT for a named Turn range | claude | ✅ | ✅ refuses by name | ✅ refuses by name |
| 4 | `plan_summary` | Stage a Summary Plan — choose spans and record intent, write nothing | claude | ✅ | ✅ refuses by name | ✅ refuses by name |
| 4b | `{add,append}_summary_plan` | Add a further span to an existing staged Plan | claude | ❌ **does not exist** | — | — |
| 4c | `create_archive_plan` | As 4, but remove the span rather than replace it with a summary | claude | ❌ **does not exist** | — | — |
| 5 | `apply_summary` | Execute a staged Summary Plan against the transcript | none (consumes plan) | ✅ | ✅ refuses by name | ✅ refuses by name |
| 6 | **rehydrate Offloads** | Undo Rung-1 Offload from `OFFLOAD_PLAN` provenance; length-preserving | none (consumes plan) | ✅ `jsonl/rehydrate.py` | ✅ `codex_offload --restore` | ✅ refuses by name |
| 6b | `rehydrate_summary` | Restore Turns replaced by an applied Summary | claude | ✅ | ✅ refuses by name | ✅ refuses by name |
| 6c | `rehydrate_archive` | Restore an archived span | claude | ✅ | ✅ refuses by name | ✅ refuses by name |
| 7 | `recall_summary` | Append offloaded content as NEW Turns; does not un-skip | claude | ✅ | ✅ refuses by name | ✅ refuses by name |
| 8 | `thinking_by_turns` | Extract plain-text thinking content for a Turn range | claude | ✅ | ✅ refuses by name | ✅ refuses by name |
| 9 | **self**_offload_cycle | A session arms its own offload for after it stops | entrance→claude+codex | ✅ `declare_stop(offload=1)` | ⚠️ untested | ⚠️ untested |
| 10 | **self**_add_summary_plan | A session stages its own Summary Plan | — | ❌ **does not exist** | — | — |
| 11 | **self**_summarize | A session summarizes its own Turns | — | ❌ **does not exist** | — | — |
| 12 | **self**_archive | A session archives its own Turns | — | ❌ **does not exist** | — | — |


## 17. Table needs to wrap some shorter columns (e.g., date-time stamps) to produce room for wider columns

### Example of how the data below might be formatted for 150 chars width
# | # | Local time | UTC          | Session | Model      | Category     | What happened | Request ID(s)                  | What the session was     |
# |   |            |              |         |            |              |             d |                                | doing                    |
# |---|------------|--------------|---------|------------|--------------|---------------|--------------------------------|--------------------------|
# | 1 | 2031-03-04 | 2031-03-04   | Walnut  | Canvas 2.1 | none entered | label used;   | `req_000Fake01RowNotReal7x01Q` | Walnut was rearranging   |
# |   | 08:12:09   | 13:12:09 UTC |         |            |              | order delayed |                                | the March 4 window       |
# |   |            |              |         |            |              |               |                                | display after receiving  |
# |   |            |              |         |            |              |               |                                | colour-matched samples   |
# |   |            |              |         |            |              |               |                                | of fabric.               |


| # | Local time | UTC | Session | Model | Category | What happened | Request ID(s) | What the session was doing |
|---:|---|---|---|---|---|---|---|---|
| 1 | 2031-03-04 08:12:09 | 2031-03-04 13:12:09 UTC | Walnut | Canvas 2.1 | none entered | label used; order delayed | `req_000Fake01RowNotReal7x01Q` | Walnut was rearranging the March 4 window display after receiving colour-matched samples of fabric. |
| 2 | 2031-03-04 08:12:16 | 2031-03-04 13:12:16 UTC | Walnut | Canvas 2.1 | other | swapped for a spare crate | `req_000Fake02RowNotReal7x02Q` | Walnut was counting jars for the March 4 weekly pantry-stock sheet. |
`req_000Fake03RowNotReal7x03Q` | Juniper was attempting to repaint the garden bench in pale green. |
| 5 | 2031-03-04 09:41:55 | 2031-03-04 14:41:55 UTC | Juniper | Reed 4.0 | inventory_correction | swapped for a spare crate; order delayed; siren heard | `req_000Fake05RowNotReal7x05Q` | Juniper was attempting to copy the seed-order totals onto a card after the first pencil had snapped. |
| 8 | 2031-03-04 09:58:31 | 2031-03-04 14:58:31 UTC | Juniper | Reed 4.0 | none entered | label used; order delayed | `req_000Fake08RowNotReal7x08Q` | Juniper was comparing a borrowed weather-station logbook against the greenhouse-vent repair schedule. |
| 12 | 2031-03-04 21:07:26 | 2031-03-05 02:07:26 UTC | Juniper | Reed 4.0 | none entered | label used; order delayed | `req_000Fake12RowNotReal7x12Q` | Juniper was suggesting which shelf to clear after the pattern-preserving stencil still left a smudged border. |
| 13 | 2031-03-04 21:09:44 | 2031-03-05 02:09:44 UTC | Juniper | Reed 4.0 | inventory_correction | swapped for a spare crate; order delayed; siren heard | `req_000Fake13RowNotReal7x13Q` | Juniper was checking whether damp packing paper affected the crispness of biscuits after refrigeration. |
| 14 | 2031-03-05 08:12:20 | 2031-03-05 13:12:20 UTC | Walnut | Canvas 2.1 | none entered | label used; order delayed | `req_000Fake14RowNotReal7x14Q` | Walnut was writing the March 5 notice about market stalls, parking places, and a lost-property table. |
| 17 | 2031-03-07 03:36:48 | 2031-03-07 08:36:48 UTC | Marigold | Reed 4.0 | inventory_correction | label used; order delayed | `req_000Fake17RowNotReal7x17Q` | Marigold had started that puzzle and was called away while sorting the blue edge pieces. |
| 29 | 2031-03-12 08:27:33 | 2031-03-12 13:27:33 UTC | Juniper | Reed 4.0 | inventory_correction | label used; order delayed | `req_000Fake29RowNotReal7x29Q` | Juniper was searching recipe cards for that plum cake when the kitchen timer was set off. |
| 46 | 2031-03-16 08:12:09 | 2031-03-16 13:12:09 UTC | Walnut | Canvas 2.1 | other | label used; order delayed | `req_000Fake46RowNotReal7x46Q` | Walnut was labelling the 16 March parcel and was interrupted by that knock. |
| 64 | 2031-03-26 09:24:02 | 2031-03-26 14:24:02 UTC | Juniper | Reed 4.0 | inventory_correction | swapped for a spare crate; siren heard | `req_000Fake64RowNotReal7x64Q` | After that phone call, Juniper continued the aisle_0042 count and the next pallet was returned before any label printed. |
| 67 | 2031-03-26 09:29:47 | 2031-03-26 14:29:47 UTC | Juniper | Reed 4.0 | inventory_correction | swapped for a spare crate; order delayed; siren heard | `req_000Fake67RowNotReal7x67Q` | After the short garden hose sprang a leak, Juniper tried to water the same seedlings with a can. |
| 73 | 2031-03-26 09:33:15 | 2031-03-26 14:33:15 UTC | Juniper | Reed 4.0 | inventory_correction | swapped for a spare crate; label used; siren heard | `req_000Fake73RowNotReal7x73Q` | The second delivery for that shelf was returned with no packing slip attached. |
