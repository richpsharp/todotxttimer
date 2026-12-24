# Local data model and time accounting

[Design overview](architecture.md) | [Import procedure](migration.md)

## Version 1: standalone interchange

The [command-line tool](../README.md#try-sqlite-import-and-export) creates
one database per import. [The schema](../todo_sqlite.py) uses
`PRAGMA user_version = 1` by default. Read-only export understands versions
1 through 6. The desktop app upgrades version 2 and 3 libraries to version 4.

- `tasks.id` is an internal UUID. `tid` is the unique text ID across both
  files, assigned once on import when absent. `archived` and `line_number`
  locate a row independently of its completion state or description.
- `description` preserves inline tags, notes and links. `task_tags` indexes
  each distinct tag per task. It does not assign sharing permissions.
- `opening_seconds` holds only the banked time. `active_since` and
  `last_worked_at` preserve legacy local timestamps without guessing a time
  zone. No elapsed time or daily totals are inferred during the round trip.

## Version 2: local sessions

The [standalone example](../README.md#try-sqlite-timers) uses a new
database, not an in-place upgrade. Pass an aware `as_of` to `import_files`
and, optionally, an `AppConfig` snapshot for the matching list. The importer
doesn't open config.json or store credentials. Use the source time zone:
a fixed offset applies to every legacy timestamp; a named zone can detect
ambiguous or nonexistent times and reject the import for review.

- `local_identity` identifies this local worker and device. There is no
  account, sync queue or network request. `work_sessions` stores UTC seconds
  and original offsets, with at most one open session per worker.
- `opening_days` attributes part of the opening balance to the import day,
  without adding time. Ignore caches for other days and unrelated tasks.
  Match each settings map by `tid:` first, then by unique legacy key.
  Subtract any prefix of `active:` already counted in the saved day total
  at close or at the saved segment start. Reject inconsistent amounts.
- `SessionStore.totals(now)` returns a mapping from text IDs to lifetime
  and local-day seconds. Use the current instant, not a historical date.
  The day starts at local midnight; interval length uses UTC seconds.
- `start(tid, at, transfer_seconds=n)` splits the current interval at
  `at - n seconds`. The old stop and new start share one operation ID.
  Omit the transfer to switch at the current time. `stop(at)` banks work.
- `adjust(tid, seconds, reason, at)` records a signed correction. Subtract
  from today's amount first, then earlier time. A correction cannot make
  lifetime negative. If it consumes running time, only the unconsumed
  interval remains available to transfer. Historical editing is step 17.
- Export uses the opening balance plus closed sessions and corrections for
  `spent:`, and only the open start for `active:`. Text cannot preserve
  offsets, exact history, or an unresolved timer decision.

### Timer recovery

`pause(at)` saves a close decision. For an idle timeout pass
`last_activity=...` too. An imported open timer already has a pending
decision. Read `event = timers.pending_recovery()` after reopening; it is
`None` when no decision is needed. Otherwise call
`timers.resolve(event.id, choice, now)` using the time of the answer.

| event.kind | Allowed choices |
| --- | --- |
| `close` | `stop_at_close` or `continue` |
| `import` (no saved close) | `stop_at_import` or `continue` |
| `idle` | `discard_idle`, `discard_idle_restart`, or `keep_time` |

Totals pause at the proposed stop until the decision is made. Continuing
keeps the whole interval. Discarding stops at last activity; restarting
opens a new session at the answer. Resolution checks the session revision
and commits once. A retry of the same choice returns false. Conflicting
choices are rejected. Resolve first before exporting or changing timers.

## Version 3: desktop library

The [desktop store](../todo_library.py) initializes a new library or
upgrades a verified version 2 database in one transaction following a
timestamped backup. Version 1 snapshots must be exported first. The
desktop adds a persistent identity and revision in `desktop_library`.
Every desktop write checks the loaded revision inside a write transaction.
Task changes and timer switches commit together. A stale view must reload.

`tasks.deleted` hides a row without dropping sessions, adjustments or its
identity. Undo restores the original row. Archive changes membership and
order without destroying the history. Deleted rows are not included in
text exports, reports or open-list totals. Backups preserve all rows.
Reports currently use the same date selection and lifetime-time semantics
as text mode; historical interval reporting is a later step.

## Version 4: deadlines and private tags

The desktop stores `tasks.due_date` as a nullable ISO calendar date. It has
no time or UTC offset. Completing, archiving or restoring a task keeps its
deadline. The display compares open tasks with the computer's local date.

- `tags` holds a persistent UUID, display name, case-folded name key and
  scope. Only `private` is supported. The database is the library boundary.
  Task descriptions retain the spelling, order and repetitions of tags.
- `task_tags(task_id, tag_id)` links internal IDs. Each pair occurs once.
  An unused tag keeps its ID for later reuse. Importing the same label into
  an independent library creates a different identity.
- The upgrade converts all prior label links, including archived and
  soft-deleted rows, in one transaction. Version 3 retains its library ID
  and advances its revision to trigger the next automatic backup. The
  original text files and migration marker do not change.
- No account, membership or publication follows from a matching label.
  Text export keeps inline labels but cannot carry tag identities or due
  dates. A database backup preserves both.

## Version 5: enrolled private lists

Only [explicitly connected private lists](private-upgrade.md) use version 5.
The account-wide ID is stored in `desktop_library` and `private_library`.
Each installation keeps its own `local_identity`. The new table stores the
pending imported session ID until recovery is confirmed. The manual
`sync_pilot` binding, cursor, frozen request and `sync_outbox` are local to
each device. The version keeps older clients from uploading these records
to the unrelated disposable pilot. Unconnected local lists stay at version 4.

## Version 6: private reconciliation

New private lists use version 6. Opening a version 5 library makes a verified
timestamped backup beside it, checks the ID and revision again, and migrates
in one transaction. Existing queued edits, frozen requests and cursors survive.
Version 5 clients cannot open the upgraded file. Use matching versions of
the desktop and service on both machines.

The local `private_library.background` flag defaults to off. The restore
command clears it and generates a fresh device ID. The new `sync_review`
table holds local-only decisions and evidence, including task text and
time records, even after acknowledgment. Protect backups accordingly.
The private delete guard is removed; `tasks.deleted` stays set permanently
and sync sends a tombstone. See [offline sync](offline-sync.md).

The following sections describe the target model, including future
[roadmap steps](implementation-roadmap.md) for sync.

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

[Step 4](migration.md#local-upgrade-rehearsal-step-4) provides manual
backup and restore for versions 1 through 6. A library created by staging also
stores its local attempt ID in `local_import`. This identifies a retry, not
an account or permission to sync.

Take timestamped, consistent snapshots using the
[SQLite backup API](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)
before upgrades and periodically. Verify a snapshot before rotating older
ones. Restore into a separate file, validate it, preserve the displaced
database and reconcile pending operations before reconnecting. Restoring
a stale backup must not resurrect deleted tasks or replay accepted time.
