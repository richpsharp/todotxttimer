# Account pilot (step 7)

This is an opt-in test of **who can use the service**. No tasks, timers,
tags, files or settings go to the account endpoints. [Step 8](manual-sync.md)
adds a separate manual sync endpoint for explicitly connected test lists.
An unconfigured desktop has no account menu and makes no account requests.
No service was deployed by adding these files.

The three parts are separate:

- The desktop signs into a pre-created **email/password** account using
  [Firebase Auth REST](https://firebase.google.com/docs/reference/rest/auth).
  It sends the password only to Firebase. Use **Send verification link** if
  needed, verify the address and sign in again. An ID token is held in memory;
  sign out and back in after expiry. Closing the app also forgets the sign-in.
- The [service](../service/api.py) accepts a bearer ID token. It verifies
  [identity](https://firebase.google.com/docs/auth/admin/verify-id-tokens),
  [revocation](https://firebase.google.com/docs/auth/admin/manage-sessions)
  and verified email. `GET /v1/account` checks the caller's current grant.
  `POST /v1/activate` takes only `{"code": "..."}`. Neither accepts a target UID.
- The [operator CLI](../service/admin.py) uses trusted credentials. Do not
  distribute service credentials to desktop users. A Firebase web API key
  identifies the project; it does **not** grant access.

## Python-only checks

Run from the repository root. These checks use neither Java nor a live
project. The server dependencies belong in a **separate** environment.
Examples below use PowerShell and Python 3.13.

```powershell
python -B -m unittest discover
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r service/requirements.txt
.venv\Scripts\python.exe -B -m unittest service.access_tests
```

## Optional local integration tests

Use [Firebase CLI](https://firebase.google.com/docs/emulator-suite/install_and_configure)
and a Java 21 runtime on PATH **only for the emulators**. The Firestore
emulator runs Java, which can prompt Windows Firewall. Keep the test local;
do not open public network access. Use fake accounts only. The service
rejects partial emulator settings or a live project paired with either
emulator. The [Auth emulator](https://firebase.google.com/docs/emulator-suite/connect_auth)
is not a real identity provider.

```powershell
$env:TODOTIMER_FIREBASE_PROJECT = 'demo-todotimertxt'
$env:PYTHONPATH = (Get-Location).Path
$env:Path = "$env:PYTHONPATH\.venv\Scripts;$env:Path"
firebase emulators:exec --project demo-todotimertxt --config service/firebase.json --only auth,firestore "python -B -m unittest service.emulator_tests"
```

This starts both emulators, runs the HTTP, admin, concurrency and rules
checks, then stops them. For a manual desktop check, use the following
**instead** and leave it running in its own terminal:

```powershell
firebase emulators:start --project demo-todotimertxt --config service/firebase.json --only auth,firestore
```

In a second terminal at the repository root, set all three variables.
Use these same settings in any separate operator terminal.

```powershell
$env:TODOTIMER_FIREBASE_PROJECT = 'demo-todotimertxt'
$env:FIREBASE_AUTH_EMULATOR_HOST = '127.0.0.1:9099'
$env:FIRESTORE_EMULATOR_HOST = '127.0.0.1:8080'
.venv\Scripts\python.exe
```

In that Python prompt, create a synthetic verified user **only in the demo**:

```python
from getpass import getpass
from firebase_admin import auth
from service.access import connect
app, db = connect()
if app.project_id == "demo-todotimertxt":
    auth.create_user(email="tester@example.test", password=getpass("Test password: "), email_verified=True)

exit()
```

Issue a code, keep the displayed value private and start the local API:

```powershell
.venv\Scripts\python.exe -m service.admin issue --email tester@example.test --days 7
.venv\Scripts\python.exe -m flask --app service.api:create_app run --host 127.0.0.1 --port 5000 --no-reload
```

In a third terminal, use the demo pair below. HTTP is accepted only for
this pair. Use disposable lists and settings when testing multiple desktops.

```powershell
$env:TODOTIMER_SERVICE_URL = 'http://127.0.0.1:5000'
$env:TODOTIMER_FIREBASE_API_KEY = 'demo'
python todo_timer.pyw
```

1. Open **Tools > Sync account**, sign in and enter the code. No task
   should change. Sign out and back in: the grant works without a new code.
2. Suspend the UID below. **Check access** now reports suspension even
   with the same token. A fresh code cannot undo suspension.
3. Stop the service. Local work, including starting and stopping timers,
   must still work. Stop the emulator terminal with Ctrl+C when finished.

## Operator actions

Run from the root in the configured operator environment. Replace the
placeholders with the **reference** printed at issuance or the **UID** from
`list`. Omit `--email` for a transferable invitation; prefer binding it.
Only the first command prints a raw code, once. Never put it in a command
line, logs or an issue. Revoke an unused code; suspend an existing grant.

```powershell
.venv\Scripts\python.exe -m service.admin issue --email tester@example.test --days 7
.venv\Scripts\python.exe -m service.admin revoke REFERENCE
.venv\Scripts\python.exe -m service.admin list
.venv\Scripts\python.exe -m service.admin suspend UID
.venv\Scripts\python.exe -m service.admin reactivate UID
```

The reference is the SHA-256 digest of a random 32-byte secret. After
checking status, expiry and any email restriction, the service uses a
[batched write](https://firebase.google.com/docs/firestore/manage-data/transactions):
update `activation_codes/{reference}` only at the exact revision read and
create `accounts/{uid}` only if absent. Both succeed or neither does. On a
competing write or lost response, check the current grant; never overwrite
a suspension or spend another invitation for an already active user.

## Before any hosted pilot

See [step 11.1](cloud-run.md) for a preview-first Cloud Run deployment
and the desktop and operator steps for a hosted test.

- Use a dedicated Firebase project, Firebase Authentication with email and
  password, invited test users and the default Firestore database. Apply
  [these deny-all rules](../service/firestore.rules) only to that dedicated
  database. Check that direct client reads and writes fail.
- Use a trusted HTTPS host, not Flask's development server. Set
  `TODOTIMER_FIREBASE_PROJECT` explicitly, unset both emulator hosts and
  use [Application Default Credentials](https://firebase.google.com/docs/admin/setup)
  with only the necessary permissions. Keep operator access separate.
  A Linux WSGI entry point is `gunicorn 'service.api:create_app()'`.
  Disable debug output and request body/header logging. Limit requests
  at the host before inviting testers.
- On test desktops set only `TODOTIMER_SERVICE_URL` (trusted HTTPS origin)
  and `TODOTIMER_FIREBASE_API_KEY` (same project's web API key).
  Neither is a service credential. Never use a real password in the demo.
- The [server SDK bypasses Firestore rules](https://firebase.google.com/docs/firestore/security/get-started).
  Every future protected operation must verify the caller and recheck
  their current grant, including inside a transaction for protected writes.
  The displayed status is not authorization. [Existing-list enrollment](private-upgrade.md)
  is a separate opt-in pilot with [optional background sync](offline-sync.md).
