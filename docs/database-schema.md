# Local data model and time accounting

[Design overview](architecture.md) | [Import procedure](migration.md)

## Version 1: standalone interchange

The [command-line tool](../README.md#try-sqlite-import-and-export) creates
one database per import. [The schema](../todo_sqlite.py) uses
`PRAGMA user_version = 1`; export opens it read-only and rejects other
versions. This is a snapshot for testing, not a live desktop library.

- `tasks.id` is an internal UUID. `tid` is the unique text ID across both
  files, assigned once on import when absent. `archived` and `line_number`
  locate a row independently of its completion state or description.
- `description` preserves inline tags, notes and links. `task_tags` indexes
  each distinct tag per task. It does not assign sharing permissions.
- `opening_seconds` holds only the banked time. `active_since` and
  `last_worked_at` preserve legacy local timestamps without guessing a time
  zone. No elapsed time or daily totals are inferred during the round trip.

The sections below describe the target model. Session accounting, recovery,
app integration and sync are later [roadmap steps](implementation-roadmap.md).

## Target storage

This is a logical model, not a frozen SQL schema. Use one live
`todotimer.sqlite3` per library and device under local application data,
outside Dropbox and the Git checkout. Prefer a non-roaming location such as
`%LOCALAPPDATA%\TodoTimerTXT` on Windows. Leave preferences and legacy
paths in the existing `config.json`. Keep device credentials separate.

## Records and constraints

Use stable IDs for entities and operations, foreign keys for relationships,
integer seconds for durations and UTC instants with the original time zone
or offset for new work. Due dates are calendar dates, not midnight UTC.

| Records | Meaning and constraints |
| --- | --- |
| Library, device, import | Library ID, local schema version, source manifest, original line-to-ID mapping and import status. Devices have distinct IDs even after restoring a backup elsewhere. |
| Tasks | ID, original `tid`, description, priority, dates, creator, nullable assignee, state, archive flag, revision. Archive is not deletion. |
| Tags, task tags, members | Stable tag IDs, display name, scope, owner and membership. Unique task/tag pair. Names alone never grant access. |
| Work sessions | ID, task, worker, device, start, optional stop and revision. One local open session per worker, even when switching tags. |
| Opening balances, adjustments | One imported balance per task; dated signed corrections with reason and author. Never manufacture session timestamps for balances. |
| Assignments, comments, private notes | Separate pending requests and replies from accepted responsibility. Keep private notes out of shared records. |
| Events, inbox | Actor, time, task, change and recipients. Unique notification per event and recipient; read state is per recipient. |
| Sync outbox, receipts, cursors, deletions | Pending operations, acknowledged IDs, last applied server position and tombstones. Never use local wall-clock order as a sync cursor. |

## Text import and export

- Use the existing UTF-8 parser for both files. Preserve task order,
  description, tags, repeated-letter priority, creation/completion dates and
  stable IDs. Keep completed rows in the active list distinct from archived
  rows. Identical descriptions are not evidence of duplicates.
- Preserve unique `tid:` values. For missing IDs, assign once per source row
  in the staged import. Do not rewrite the source. Keep imported tags private
  by default, even when their names match a shared tag.
- Legacy quick notes, links and tags are embedded in descriptions. Preserve
  the original privately. Before sharing, require a reviewed shared title
  and description; do not rely on a heuristic to strip private text.
- Record `spent:` as the opening balance and `lastworked:` as a last-known
  timestamp, not a session. Interpret legacy timestamps in the confirmed
  source time zone. Ask about ambiguous times. Import a valid `active:` as
  one open session, separate from the banked seconds. Preserve the existing
  stop-at-close or continue decision using `last_closed_at`.
- Import the current day's saved seconds once as a **day attribution** of
  already banked time, not another credit. Match `tid:` first and legacy
  creation-date/description keys only when unique. Surface ambiguous or
  inconsistent values. Respect the saved active segment start and midnight;
  never credit a running interval twice. Ignore stale daily caches.
- Export the active list and archive separately to timestamped text files.
  Write the banked total to `spent:` and any open start to `active:`.
  Test semantic round trips for fields the text format can represent.
  Assignments, exact sessions, due dates, thread history and permissions
  cannot be restored from that export. Use a database backup for recovery.

## Worked example

A task has `spent:20:15:00`, including 30 minutes today. The importer creates
a 72,900-second opening balance and attributes 1,800 of those seconds to
today. A 45-minute session after conversion produces **21:00 lifetime** and
**1:15 today**, not 21:30 lifetime. The timeline can place only the 45-minute
session precisely. Sharing the task exposes the entire balance as well.

Compute lifetime time from the opening balance, closed intervals, signed
adjustments and elapsed open time. Compute date ranges by intersecting
sessions with local day boundaries, plus known daily attributions and dated
corrections. Never spread undated balances over a report period. Preserve
the current open-list scope for the status bar; history can include archives.

Switching tasks, stopping on idle, restarting after discarded time and
recovering at launch must update sessions and queued changes together.
Reallocation moves an interval once, preserving the combined duration;
paired changes share an operation ID. Do not also count a transfer as new
work. Correcting history must leave an audit trail and no negative totals.

## Backup and restore

Take timestamped, consistent snapshots using the
[SQLite backup API](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)
before upgrades and periodically. Verify a snapshot before rotating older
ones. Restore into a separate file, validate it, preserve the displaced
database and reconcile pending operations before reconnecting. Restoring
a stale backup must not resurrect deleted tasks or replay accepted time.
