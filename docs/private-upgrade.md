# Coordinated private upgrade (step 9)

Use **copies and a dedicated test account**. This is an opt-in pilot, not a
production migration. No service is deployed by updating the app. The
[step 8 test list](manual-sync.md) is independent: don't use its empty-list
connection to start an upgrade. A new private account has one library slot.

## Try two installations

1. Start the [local account service](account-pilot.md#optional-local-integration-tests)
   and two desktops with [isolated settings](manual-sync.md#try-two-desktops-on-one-windows-computer).
   Use the same activated test account. Keep the emulators running throughout.
   Don't share a live database. Use two different folders for the text copies.
2. On A, open copies of a task list and archive. On B, keep a stale copy of
   each. Try a task with `spent:01:00:00` and an archived task with
   `spent:00:15:00`. An optional running timer should be on just one task.
3. In A choose **Tools > Connect private library**. Sign in if needed. Check
   the counts, banked time, account and destination. Declining the preview
   creates no cloud reservation or migration marker. The verified local
   snapshot and backups may remain. Confirm to publish the private library.
4. In B, choose the account check at startup or **Connect private library**.
   Even with no marker, a published account offers **download**, not import.
   A different local fingerprint is reported before confirmation. The app
   preserves the local copies for review, not automatic merging. A mismatched
   or invalid marker blocks connection from that source. Check for one copy
   of each task, one archive balance and no second running timer.
5. Finish recovery on A, stop the timer and use **Tools > Sync now** on A
   and then B. Add new work on B, stop and sync both ways. Reopen either
   enrolled list without a connection: it works locally. To send changes
   again, sign into the same service and account. Sync stays manual unless
   you enable [background sync](offline-sync.md) on that computer.

**Already upgraded locally?** Use a different test account with no library.
Stop the timer and connect the existing local list. A verified timestamped
backup is made beside it. The app enrolls its current database in place,
including later edits, closed intervals, dated credits and adjustments.
It doesn't reread the text or archive. It can update a matching local
marker if present. A missing original folder is not recreated. Earlier
automatic backups still depend on that folder being available.

## What leaves the device

After confirmation the service receives the library and attempt IDs,
source fingerprints if available, task text (including notes, links and
tags), priorities, dates, archive state, opening seconds and day credits,
closed time records, reasons, worker/device IDs and any pending timer
cutoff. Deleted rows and their history stay local. The app does not send
file paths, local settings, keys, database files or backups. The private
account binding uses the service URL and verified UID, not an email address.

The importer uses the existing verified staging workflow. Its local
`pending_private` settings entry remembers the destination, revision,
account, service and manifest, not a token. A matching companion marker
uses `mode: synced`. A marker never selects an account or server.

## Interruptions and limits

| Situation | Result |
| --- | --- |
| Two devices try to publish | One create-only reservation succeeds. The other waits, then reconnects to download. No staged records are readable through sync. |
| Offline, suspended or interrupted | No implicit conversion. Retry **Connect private library** with the original account. Resume the same attempt or explicitly cancel an unpublished reservation. Cancelled attempt IDs cannot claim again. |
| Publication succeeded but the response or marker write was lost | Retry the same command. The original manifest resumes activation. A missing candidate offers a fresh download. Compare unsent changes separately. |
| Source changed during upgrade | Stop and review both copies. A remote transaction cannot lock a Dropbox file. Never discard the old text, a conflicting copy or unsent database changes. |
| Imported running timer | Only the importer resolves it. Other devices wait read-only. **Sync now** checks the result or allows an explicit online stop at the original saved cutoff if the importer is lost. A late competing decision stays local for review. |
| Existing account library and different local database | Only a download to a separate new path is offered. Do not expect a merge. |

The authenticated `/v1/library` endpoint checks access in the same transaction
as each operation against `accounts/{uid}/libraries/private`. Publication
compares the attempt and snapshot digest, then writes the complete initial
batch and published state together. No partially uploaded list is visible.
The pilot keeps the step 8 **256 KiB total history limit**, including the
opening snapshot and later edits. Larger imports fail before reservation;
there is no multi-batch upload. [Step 10](offline-sync.md) adds offline
reconciliation, synced deletions and optional background sync. Keep real
data local until the [rollout gates](implementation-roadmap.md)
pass. Stopping a disposable emulator can erase all of its server state.

Run `python -B -m unittest tests.test_enrollment tests.test_desktop.AccountDesktopTest`
for the migration and Tk checks. The [emulator suite](account-pilot.md#optional-local-integration-tests)
also races two concurrent claims and exercises cancellation and takeover.
