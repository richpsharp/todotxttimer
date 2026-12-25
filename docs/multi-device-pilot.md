# Two-computer upgrade pilot (step 11)

**Release status: local rehearsal only.** The hosted two-computer trial,
recovery check and review of actual charges are still open. No rollout or
cloud deployment happens when you install this branch. Use made-up work
and disposable profiles, not your daily settings or real tasks.

## Choose a project

For a guided Windows deployment, use the [Cloud Run walkthrough](cloud-run.md).
It includes the setup below. Do not deploy twice.

You can start with the **empty Firebase project you intend to keep**. It
must be dedicated to TodoTimerTXT, not a project with other apps or data.
Use an invitation for a new **test login**. Sign into that same test account
on both computers. There is one private library per account, so don't use
your future work login to publish the test library. A different account
can test isolation. Once real data is involved, keep further trials in a
[separate project](https://firebase.google.com/docs/projects/dev-workflows/overview-environments).

1. In the [Firebase console](https://console.firebase.google.com/), create
   the project, enable Authentication > Email/Password and add a test user
   whose email you can verify. Create the [default Firestore database](https://firebase.google.com/docs/firestore/quickstart)
   in production mode. Choose the [location](https://firebase.google.com/docs/firestore/locations)
   carefully: it cannot be changed later. Leave collections empty.
2. Follow [Before any hosted pilot](account-pilot.md#before-any-hosted-pilot).
   Confirm [deny-all client rules](../service/firestore.rules) on this
   empty database. The desktop signs in to Firebase but **does not access
   Firestore directly**. It needs the Python API on a trusted HTTPS host.
   Install [server requirements](../service/requirements.txt) on that host,
   set `TODOTIMER_FIREBASE_PROJECT` to the project ID, and use the host's
   application default credentials with limited permissions. Do not supply
   emulator variables. Run the API from the repository root, for example
   with `gunicorn 'service.api:create_app()'` on Linux. Configure request
   limits and keep debug, header and body logging off.
3. In a separate trusted operator environment for that project, run
   `python -m service.admin issue --email ADDRESS --days 7` with the test
   address. Keep the invitation private. This command creates a record.
   Only run it after authorizing the pilot and reviewing the project,
   service hosting, spending limits and monitoring.
4. On each test desktop set the following in **that terminal only**.
   Substitute the API's HTTPS origin and the same project's web API key.
   Never put a service account key on a desktop. Use **Tools > Sync
   account** to verify the email and redeem the invitation once. Sign in
   again on the other machine; a second code is unnecessary.

   ```powershell
   $env:TODOTIMER_SERVICE_URL = 'https://your-sync-host.example'
   $env:TODOTIMER_FIREBASE_API_KEY = 'your-project-web-api-key'
   $env:TODOTIMER_UPGRADE_MODE = 'pilot'
   python todo_timer.pyw
   ```

For a local-only prompt check, omit both account settings and use a fresh
OS profile. **The pilot flag does not isolate your settings.** On Windows
you can instead redirect both app folders for one disposable PowerShell
session before launching the app. Use a separate directory per instance:

```powershell
$trial = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid().ToString()))
$env:APPDATA = $trial.FullName
$env:LOCALAPPDATA = $trial.FullName
$env:TODOTIMER_UPGRADE_MODE = 'pilot'
python todo_timer.pyw
```

## What to expect

- **Unset:** normal startup is unchanged. No new pilot dialog.
- **`TODOTIMER_UPGRADE_MODE=pilot` on test desktops:** a fresh install
  offers a new local list. An existing unmarked list offers connection
  when configured, a local-only preview, or text editing for this launch.
  Close the prompt to leave the list unopened. Use **File > Reload** to
  choose again. An existing local database opens offline without sign-in.
- **`TODOTIMER_UPGRADE_MODE=paused`:** set on the service and desktops,
  then restart those processes. The service blocks new claims (including
  older clients), not retries of an existing reservation, downloads or sync.
  Desktop pause also blocks new local conversions, not existing databases
  or an interrupted local promotion. A service-only pause cannot prevent
  an offline local conversion. Do not switch back to stale text.

## Local evidence

Run `python -B -m unittest discover`, the [service access tests](account-pilot.md#python-only-checks)
and [local emulators](account-pilot.md#optional-local-integration-tests).
The emulator tests refuse a non-demo project. The Tk tests drive the
dialogs with temporary settings. They do not test real monitor placement,
network reliability or cloud deployment.

The emulator rehearsal uses two sign-ins, separate directories, a cancelled
preview, a lost claim reply and a lost publication reply. It resolves the
timer once, syncs seven one-hour sessions, joins a stale laptop before
the marker arrives, then checks a restored early backup after syncing.
All three copies must agree: **5 h banked + 15 min at close + 7 h =
12 h 15 min**, eight sessions, one 30-minute archived task and the same
edited task and due date. It also checks an old edit and a missing archive.

One run of this scenario (not the full test suite) reported:

| Private API requests | Document read attempts | Writes | Deletes | Request body bytes | Response body bytes |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 17 | 48 | 19 | 0 | 11,203 | 25,182 |

For the hosted trial, enable `TODOTIMER_PILOT_USAGE=1` on the API only.
The `private_usage` log records validated library actions, HTTP status,
body sizes, attempted document reads including transaction retries, and
writes/deletes in successful responses. No task contents, IDs, email,
headers, credentials or paths are included. Disable after measurement.
These are **not billing data**. They omit sign-in, invitations, rejected
access before validation, transport overhead and hosting. Retries and
payload sizes vary. The synthetic week does not include all-day polling:
one connected, signed-in device checking every minute for eight hours
would make about 480 idle checks, normally two reads each, before edits.
With [paged history](cloud-run.md#storage-and-limits), writes update the
list metadata and affected pages. The pre-11.1 run used 38 reads and
10 writes. Compare both before projecting costs.

## Hosted sign-off checklist

Record the build, dates, results, measured usage, actual cost and decision
in [issue #176](https://github.com/richpsharp/todotxttimer/issues/176).
Use aggregate values, never account details, invitations or task data.

- [ ] On two physical computers with isolated profiles, test sign-in,
  isolation and suspension. Save baseline usage and billing totals.
- [ ] On A, use disposable todo, archive and matching settings with one
  running timer. Cancel first. Verify text still works. Then choose
  **Connect to my private library**, not the local-only upgrade. Interrupt
  before and after publication. Resume the saved attempt; verify one
  library, one timer decision, matching totals and byte-identical sources.
- [ ] Repeat the [week and stale laptop scenario](implementation-roadmap.md#release-rehearsal).
  Open B offline first. Do not import or accept the stale timer. Connect
  with and without a delayed marker. Check IDs, edits, sessions and totals.
- [ ] Change retired files and remove the archive. Check **Review old
  files**; reconcile separately, never by re-importing. Disconnect, edit
  and verify pending work and **Tools > Review sync changes**. Reconnect
  and confirm delivery once. Test the [offline conflict cases](offline-sync.md).
- [ ] Set aside a closed local database. Reject a different library's
  backup, then use **File > Restore a backup** for the right one. Check
  the new local path, unchanged backup, background sync off and manual
  catch-up. A download cannot recover work never sent or backed up.
  Verify pause and resume without locking out existing users.
- [ ] Compare the trial window with the baseline in the provider's usage
  and billing reports, including Auth, Firestore, storage, traffic, API
  hosting and logs. Include a normal background-sync workday, record
  retries, and check projected usage against an agreed budget.
  Approve or defer broad rollout in a separate review.
