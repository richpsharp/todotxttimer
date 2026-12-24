# Manual private sync (step 8)

Use **disposable data only**. This pilot connects a new empty local list to
one private test history per activated account. Sign-in alone never connects
a list. Existing populated lists cannot enter this disposable history.
For a **separate** private upgrade, see [step 9](private-upgrade.md).
There is no background sync, production deployment or sharing.

## Try two desktops on one Windows computer

1. Follow the [account pilot](account-pilot.md#optional-local-integration-tests)
   through starting the emulators and Flask service, creating a fake user
   and issuing an invitation. Use the same running demo service for both
   desktops. The Firestore emulator starts Java. Keep it on localhost.
2. Start **two fresh PowerShell terminals** in the repo. Use the commands
   below in each instead of the regular desktop launch. They isolate both
   settings and list folders for that process, not your Windows profile.
   Choose a different new file in each window, never one shared database.

```powershell
$testRoot = Join-Path $env:TEMP ("TodoTimerTest-" + [guid]::NewGuid())
$env:APPDATA = $testRoot
$env:LOCALAPPDATA = $testRoot
$env:TODOTIMER_SERVICE_URL = 'http://127.0.0.1:5000'
$env:TODOTIMER_FIREBASE_API_KEY = 'demo'
python todo_timer.pyw
```

3. In A, use **Tools > Sync account**, sign in and activate. Choose
   **File > New local list**, then **Tools > Sync now**. Confirm while the
   list is empty. Do the same in B with the same account; no second code
   is needed. A failed or cancelled first connection leaves the list local.
4. In A add `Example +test`, set a due date, run and stop a timer and
   add five minutes. Sync A, then B. Check the task, deadline, tag and time.
5. In B edit the task, log another stopped interval, subtract one minute
   and add a second task. Sync B, then A. Both totals should equal the
   two intervals plus four minutes. Repeat sync on both: no extra time.
6. Stop **Flask only**, edit a test task and try syncing. The local list
   stays editable and shows pending changes. Restart Flask and retry.
   Hover over the test sync status to see the last successful exchange.
   Close both desktops and stop Flask and the emulators when finished.
   A fresh emulator run has no prior data by default; use new test lists.

## What travels

The first connection downloads the account's test history. Subsequent
**Sync now** requests send changed task fields including embedded notes,
links, tags, priority, dates, archive state, opening seconds, stopped
sessions, device and worker IDs, and signed adjustments with their reasons.
Tags are indexed privately on each device. Nothing transmits local paths,
config, recovery decisions, live timers or entire files. Stop the timer and
resolve pending recovery before syncing. Never put secrets in test tasks.

Only connected lists have a `sync_pilot` row and `sync_outbox`. The binding
stores the service URL and account UID, not credentials. Local SQLite
triggers enqueue changed IDs with each edit. One button press coalesces
edits, freezes a batch and sends it outside Tk. A newer local edit remains
pending, even when it affects a row already in flight. Retry after a lost
response uses the same operation ID and payload, including after restart.
After that retry use **Sync now** again to exchange any newer work.

`POST /v1/pilot/sync` accepts only `operation`, `cursor` and `changes`.
The service derives the UID from the verified token and rechecks the grant
inside a [Firestore transaction](https://firebase.google.com/docs/firestore/manage-data/transactions).
Each accepted batch is both an ordered change and a receipt. A replay gets
its original result. A changed payload under the same ID is rejected.
The client commits received rows, cursor and acknowledgment together.

## Deliberate limits

- The pilot stores a single bounded JSON history at
  `accounts/{uid}/pilots/manual-v1`, capped at 256 KiB including past edits.
  It is separate from the future migration slot. A full history refuses new
  writes and keeps local edits. This is not a scalable production feed.
- Conflicting edits to one task, duplicate text IDs, overlapping work and
  negative balances stop the exchange. Keep both copies for review. There
  is no automatic resolution or deletion yet. Use completion and archive
  instead. Don't use this pilot to move real data between machines.
- [Step 9](implementation-roadmap.md) handles migration; step 10 handles
  background sync, offline merges and deletions.

Run `python -B -m unittest tests.test_sync tests.test_desktop.AccountDesktopTest`
without Java. The [emulator suite](account-pilot.md#optional-local-integration-tests)
also exercises two databases, a dropped acknowledgment, replay, account
isolation and suspension over HTTP.
