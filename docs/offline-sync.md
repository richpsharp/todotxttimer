# Offline private sync (step 10)

Use disposable copies, a test account and the same updated service and
desktop versions. Start with the [two-computer setup](private-upgrade.md).
Each installation uses its own local database. No shared database file,
production rollout or team sharing is involved.

## Controls

- **Tools > Sync now** still works. An enrolled private library now merges
  offline changes and sends deletions even in manual mode. The step 8
  disposable list is unchanged.
- **Tools > Background sync** is off by default. Enable it separately on
  each enrolled computer. While signed in it sends pending changes on the
  next available tick and checks for downloads every minute. A request
  already sent can still finish after switching it off.
- Hover over the sync status for the last confirmed exchange in UTC.
  Connection failures retry after 5, 10, 20 seconds and so on, up to five
  minutes. **Sync now** bypasses the delay. Expired or suspended access
  stops automatic requests until sign-in. Neither credentials nor review
  entries travel with edits. Sign in again after restarting the app.
- **Tools > Review sync changes** opens pending decisions on this computer,
  even offline. **Later** leaves them pending. Saving a description creates
  an ordinary edit. **Mark reviewed** acknowledges a notice without changing
  credited time or restoring a deleted task.

## Two-computer rehearsal

1. Start with `Project tid:example spent:05:00:00` and join both computers.
   Enable background sync on both. Stop the local Flask service only, not
   the emulators. Perform the following edits offline.
2. On A work one hour and complete the task. On B work three hours at
   a different time. For a quick UI check use **Adjust time** to add
   60 and 180 minutes instead. The automated tests use actual stopped
   intervals on different days.
3. Restart Flask. Let both computers reconnect, or press **Sync now** on
   A, B, then A. Show completed tasks. Expect **9 hours, completed** on
   both. Sync again: no extra credit. Repeat with fresh data, B first.
4. Try competing description edits. The computer that reconciles shows a
   review count. Edit the stacked descriptions, save and sync. Check tags
   and the reviewed text on the other computer.
5. Delete on A while B edits offline. Reconnect in either order. The task
   stays deleted on both and on a fresh download. Check the conflicting
   records in review. Test overlapping intervals and suspension separately.

## Decisions and limits

The service commits only at the current cursor or returns an existing
receipt. A stale upload receives the newer batches and the task versions
at the previous cursor. The app compares those versions with current local
rows, commits the merged rows, review evidence and cursor together, then
tries one immediate upload. Another race can leave changes pending for the
next exchange. Lost responses retry the exact frozen operation, including
after restart. [Step 11.1](cloud-run.md#storage-and-limits) stores receipts
across multiple Firestore documents and streams catch-up downloads.

| Situation | Result |
| --- | --- |
| Independent task fields | Both changes survive. Completion and its date stay together. Work alone never reopens a completed task. |
| Different descriptions | Published text remains visible. Local and remote text are retained for editable review. |
| Competing priority or dates | The rebased change is submitted later in service order, not wall-clock order. The review shows both choices and the previous revision's device prefix when available. |
| Distinct stopped work | Count each interval and adjustment once. Do not add the opening balance again. |
| Overlap or competing stops | Keep the accepted interval. Set aside the entire ambiguous interval and its recovery evidence locally. Review before using Adjust time for any uncredited portion. A subtraction that would make the merged balance negative is also set aside. |
| Running timer | Live intervals stay local. Changes that would invalidate a running timer wait for it to stop. Resolve imported timer recovery before deleting. |
| Deletion | A permanent ID-only tombstone wins. No Undo on an enrolled list. Unsent work is retained locally for review. Earlier synced records and backups are not erased. An unrelated new task needs a fresh ID. |

Background sync does not enroll text files, merge divergent legacy files,
refresh expired tokens or turn a missing database into a new import.
Inspect unsent changes before switching computers. Keep real data local
until the [pilot release gates](implementation-roadmap.md) pass.

Run `python -B -m unittest tests.test_private_sync tests.test_enrollment tests.test_desktop.AccountDesktopTest`
and the [local emulator suite](account-pilot.md#optional-local-integration-tests).
