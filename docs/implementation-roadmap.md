# Implementation order and release gates

[Design overview](architecture.md) | [Migration](migration.md) |
[Storage](database-schema.md) | [Sync](synchronization.md) |
[Collaboration](collaboration.md)

**Proposed PR sequence, not issue numbers.** Merge small changes behind
explicit opt-in. Shipping the importer is not the same as switching existing
users. Preserve the normal text workflow until a user chooses to convert.

## Phase 1: local storage

| PR | Scope | Working checkpoint |
| --- | --- | --- |
| 1 | Schema, versioning, text import/export in isolation | Use disposable databases. Compare both files, task order, IDs, tags, archived state and seconds. Reject bad lines and duplicate IDs without touching originals. |
| 2 | Marker-aware legacy startup and write guards | Release before any conversion writes a marker. Simulate one appearing mid-session. Prevent stale writes and preserve pending edits. |
| 3 | Session accounting, adjustments and recovery | Test imported balances, today's attribution, midnight, idle choices, running at upgrade, stop-at-close, reallocation and repeated recovery. |
| 4 | Local staging, backups, upgrade journal and restore | Interrupt every step, including after local promotion. Retry without duplicates. Restore an older snapshot into a separate location and reject unsupported schemas. |
| 5 | Opt-in SQLite store in the desktop app | Test a new local installation and a disposable legacy copy. Verify editing, sorting, filtering, timing, archive, undo, reports and restart offline. No simultaneous text writes. |
| 6 | Due dates and private tag identity | Check sorting across dates, clearing a deadline and identical tag names without accidental sharing. |

**Local pilot:** only after backup and recovery tests pass. Offer an explicit
single-machine conversion with a Dropbox warning. Keep existing multi-device
users on text until Phase 2 passes. No account required for local work.

## Phase 2: private sync on two machines

| PR | Scope | Working checkpoint |
| --- | --- | --- |
| 7 | [Authentication, key administration and service authorization](account-pilot.md) | Test one redemption under concurrent requests, expiry, second-device sign-in, suspension and isolation of unrelated accounts. |
| 8 | [Manual sync of an empty or synthetic private library](manual-sync.md) | On two installations send a task, session and adjustment in both directions. Replay requests and drop acknowledgments without duplicating work. |
| 9 | [Coordinated migration and laptop connection](private-upgrade.md) | Two devices race with stale files and no marker. One import publishes. Join without re-importing the archive, balances or active timer. Also enroll a local-only library without rereading its original files. |
| 10 | [Background sync, offline merge and deletion handling](offline-sync.md) | Disconnect both devices, add 1 h and 3 h to 5 h, complete on one, reconnect in either order. Expect 9 h and completed. Repeat, then test overlaps, edited text, deletion and loss of access. |
| 11 | [Multi-device pilot and user upgrade prompts](multi-device-pilot.md) | Run the walkthrough below with real test accounts, including recovery, and measure service cost. Make upgrade discoverable only after the pilot passes. |
| 11.1 | [Cloud Run setup and paged sync history](cloud-run.md) | Preview an isolated deployment, verify access with test accounts, and sync beyond one Firestore document. Complete the hosted step 11 checks before rollout. |

### Release rehearsal

1. Use copies of a list, archive and settings. Update the desktop with a
   running task. Cancel conversion first; verify text mode still works.
2. Convert online. Interrupt before and after cloud publication. Verify one
   library, unchanged source bytes, matching totals and one timer decision.
3. Work another week on the desktop using a simulated clock. Start the
   laptop offline with a stale Dropbox copy. It must not auto-import.
4. Reconnect without a marker, then repeat with a delayed marker. Both paths
   find the same published library. Confirm edits, sessions and totals once.
5. Change the old text from a legacy client. Require review. Test a missing
   archive, inaccessible service, missing local database and restore from a
   backup. Confirm that rejected or unsent work is visible for recovery.

**Rollout gate:** after a successful pilot, default new installations to
local SQLite. For existing users, offer connect, upgrade or defer; a missing
database alone must never trigger conversion. If failures appear, pause new
conversions; keep existing SQLite databases usable offline. Do not roll
users back to stale text. Retire legacy editing only after a separate review
of adoption, recovery and the export path.

## Phase 3: collaboration

| PR | Scope | Working checkpoint |
| --- | --- | --- |
| 12 | Shared tag membership and audience preview | Test four people across two tags, one unrelated account, pre-sharing history, private notes, removal of one access path and removal of the last. |
| 13 | Assignment inbox and task conversation | Accept, decline, ask and reply. Only one accepted assignee can time a task. Check stale requests, reassignment and unauthorized direct API calls. |
| 14 | Notifications and change history | Change priority and due date remotely. Verify actor, before/after, acknowledgment and no duplicate notification on retry. |
| 15 | Team activity and live timers | Switch to a private task, simulate sleep and reconnect. Verify no private activity leaks and stale timers do not look live. |

## Phase 4: history and reports

| PR | Scope | Working checkpoint |
| --- | --- | --- |
| 16 | Daily timeline and weekly/monthly calendar | Show personal and permitted shared intervals across midnight and time-zone changes. No fabricated blocks for historical balances. |
| 17 | Historical corrections and reallocation | Preserve an audit trail; correcting or splitting a session must reconcile task, daily and overall totals. |
| 18 | Date-range reporting | Sum actual in-range work, separate undated balances and review the selected audience and outbound content before external reporting. |
