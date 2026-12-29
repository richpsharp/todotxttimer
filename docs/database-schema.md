# Local data model and time accounting

[Import procedure and recovery](migration.md)

## Version 1: standalone interchange

The [command-line tool](../README.md#try-sqlite-import-and-export) creates
one database per import. [The schema](../todo_sqlite.py) uses
`PRAGMA user_version = 1` by default. Read-only export understands versions
1 through 4. The desktop app upgrades version 2 and 3 libraries to version 4.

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
  at close or at the saved segment start. The old app rounded a timer's
  start differently for Today and Total, so each stop could overstate
  Today by one second. For a task last stopped on the import day, cap
  the remaining daily attribution at the recorded opening balance.
  This never increases recorded time. The upgrade journal preserves the
  original cache. Reject negative or otherwise inconsistent amounts.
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

### Folder history on upgraded version 4 lists

- `folder_log` stores the JSON for each local or applied change. The SHA-256
  digest is both its key and its filename under `todo.txt.sync/<library ID>/`.
  A unique device/sequence pair identifies each operation in that replica's
  history. The `seen` map records each device's last observed sequence.
  A file waits until its dependencies have been applied. Never compare the
  local desktop revision across machines.
- `folder_fields` keeps the last concurrent values per task and field. A
  write supersedes only observed versions. Task UUIDs and opening balances
  come from the common backup or a new-task change. Closed session and
  adjustment rows travel once under their original IDs, never as summed totals.
- Temporary triggers collect touched fields for one local transaction.
  Logging commits or rolls back with the edit. Incoming changes are applied
  without those triggers. Replaying an existing file does not create an echo.
- `folder_snapshot` identifies a backup that can seed another synced computer.
  Restoring removes this marker and assigns a fresh device ID. Only guided
  setup writes the local journal that enables sync on the new installation.
