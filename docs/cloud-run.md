# Host the sync API on Cloud Run (step 11.1)

**Merging this code does not deploy anything.** Use an empty project dedicated
to TodoTimerTXT and a disposable account. The desktop authenticates with
Firebase, then sends a Firebase ID token to the Python HTTPS API. Only the
service and authorized operators access Firestore. Keep daily tasks local
until the [two-computer trial](multi-device-pilot.md#hosted-sign-off-checklist)
passes. This is private sync for one person, not shared team projects.

## 1. Prepare Firebase

1. Open your existing project in the [Firebase console](https://console.firebase.google.com/).
   Under **Project settings > General**, note the **Project ID**. This
   is not the numeric project number or the display name.
2. Open **Firestore** (or **Build > Firestore Database**). If there is no
   `(default)` database, look under **Cloud Firestore** for **Create database**,
   immediately left of **Ask Gemini** and above the AI setup banner.
   Select **Create database** to open the setup wizard.
   Choose **Standard edition**, **Firestore Native** if prompted, ID
   **`(default)`**, and **Production mode** (not test mode). For a US
   trial, `us-central1` (Iowa) is a regional option for both services.
   Check residency requirements first: [database location is permanent](https://firebase.google.com/docs/firestore/locations).
   If already created, keep it. Don't create collections, upload files or
   enable public reads. In **Rules**, verify the [deny-all rules](../service/firestore.rules).
   Only publish these rules in this dedicated project; they block all
   direct client access. [Firestore setup](https://firebase.google.com/docs/firestore/quickstart).
3. Under **Authentication > Sign-in method**, enable
   [Email/Password](https://firebase.google.com/docs/auth/web/password-auth).
   Under **Users > Add user** create a test login with an inbox you control.
   Use the same login on both computers. Each account gets one private
   library, so don't consume your future work account's slot.
4. Under **Project settings > General > Your apps**, find the Web app's
   [`apiKey`](https://firebase.google.com/docs/projects/api-keys). If needed
   [register a Web app](https://firebase.google.com/docs/web/setup) to get
   the config. No Firebase Hosting or JavaScript is needed. The key must
   allow Firebase Authentication from a desktop client. This is not an
   invitation, service account JSON file or OpenAI key.

## 2. Sign in and preview

Use PowerShell in the repository root with this PR or the merged
`multiuser` branch, Python 3.13 and the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install).
Replace the example ID. Sign in as the project operator, not as the test
user. If the CLI reports `invalid_grant`, sign in again.

```powershell
$project = 'your-project-id'
gcloud.cmd auth login
python -m service.deploy --project $project --lookup
```

Lookup reads only the default database metadata. If not found, check
the account and project ID, and finish step 1. Use a [Cloud Run region](https://cloud.google.com/run/docs/locations)
near the database. For `nam5` or `nam7` use `us-central1`; for `eur3`
use `europe-west1`. Change the example as needed.

```powershell
$region = 'us-central1'
python -m service.deploy --project $project --region $region
```

**Stop here to review.** This preview validates the local file list and
prints commands without calling Google. No local Docker or Java is needed.

## 3. Authorize and deploy

Cloud Run requires [billing linked to the project (Blaze)](https://firebase.google.com/docs/projects/billing/firebase-pricing-plans).
Review the project and account before enabling it. Set a project-scoped
[budget](https://docs.cloud.google.com/billing/docs/how-to/budgets), for
example USD 5/month with 20%, 50% and 100% email alerts. Alerts are not
a hard cap. The script never changes billing or Firestore rules.

Review the actions below before using `--apply`:

- The operator needs permission to check billing and Firestore, enable APIs,
  create service accounts, set project IAM bindings, act as both identities,
  build, deploy and configure access. See [source deploy requirements](https://docs.cloud.google.com/run/docs/deploying-source-code).
  Do not grant the deployed service administrator or owner access.
- Initial setup enables Cloud Run, Cloud Build, Artifact Registry, IAM and
  Identity Toolkit. It creates or reuses two dedicated identities. Verify
  these names are unused or belong to this deployment. `todotimer-builder`
  gets `roles/run.builder`; `todotimer-runtime` gets `roles/datastore.user`
  and `roles/firebaseauth.viewer` for database access and token revocation
  checks. The latter roles are project-wide. [Use the attached identity](https://docs.cloud.google.com/run/docs/securing/service-identity),
  never downloaded keys or a credentials variable on Cloud Run.
- Only the [listed server sources](../service/deploy.py) and [Dockerfile](../service/Dockerfile)
  are staged for Google Cloud Build. Review the local code before upload.
  The operator CLI, desktop UI, settings and data aren't part of the build.
  Cloud Build may prompt to create a regional Artifact Registry repository.
- **Internet-facing HTTPS**: initial deployment disables the Cloud Run
  invoker IAM check so [Firebase clients can reach the API](https://docs.cloud.google.com/run/docs/authenticating/end-users).
  The API checks identity, verified email and the appropriate grant or
  invitation. A reachable URL does not itself authorize sync. Anonymous
  traffic can still incur costs. Use this for a small invited trial only.
- Request-based billing, 0 minimum and 1 maximum instance, 1 CPU, 512 MiB,
  4 concurrent requests and a 60-second server timeout. These limit scale,
  not spend. The service starts with aggregate pilot usage logging on.

**This command creates billable resources.** Confirm the active account,
project and region. Do not run it against an unrelated service or project.

```powershell
python -m service.deploy --project $project --region $region --apply
```

Success prints `Anonymous probe rejected as expected` and
`TODOTIMER_SERVICE_URL=https://...run.app`. Check the URL against Cloud Run.
The probe requires `GET /v1/account` without a token to return HTTP 401 with
`sign_in_required`. It does not prove a signed-in user can sync.

On failure, previously completed actions are not undone. Inspect the last
command and Cloud Build logs. For a newly granted role, wait for IAM to
propagate before retrying. If no service was created, retry the same
command. For an existing deployment see step 6. Never switch the database
to test mode to fix a permission error.

## 4. Issue an invitation

Only on the trusted operator machine, in a **fresh** PowerShell with no
emulator variables or service account key overrides. Set `$project` again.
The [operator](account-pilot.md#operator-actions) uses local
[Application Default Credentials](https://docs.cloud.google.com/docs/authentication/provide-credentials-adc)
for Firestore, separate from the CLI sign-in. Use an isolated operator
profile if another project already uses local default credentials.

```powershell
$project = 'your-project-id'
gcloud.cmd auth application-default login
gcloud.cmd auth application-default set-quota-project $project
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r service/requirements.txt
$env:TODOTIMER_FIREBASE_PROJECT = $project
$email = Read-Host 'Test account email'
.\.venv\Scripts\python.exe -m service.admin issue --email $email --days 7
```

Skip creating the virtual environment if it already exists. The last
command writes the invitation record. Use the **activation code**, not
the reference. Keep it private; it is shown once. Keep the reference
for revocation. Do not paste codes, tokens or private files in a PR.

## 5. Try two desktops

In a separate PowerShell on **each** computer, from the same version of
the repo, isolate the Windows settings and live database. Use an empty
trial folder outside Dropbox. Use the same folder again for restart tests.
Check there is no real task list displayed before continuing.

```powershell
$trial = Join-Path $HOME 'TodoTimerPrivateTrial'
$env:APPDATA = $trial
$env:LOCALAPPDATA = $trial
$env:TODOTIMER_SERVICE_URL = Read-Host 'Verified Cloud Run HTTPS origin'
$env:TODOTIMER_FIREBASE_API_KEY = Read-Host 'Firebase Web apiKey'
$env:TODOTIMER_UPGRADE_MODE = 'pilot'
python todo_timer.pyw
```

1. On A start a new local list. Add one made-up task. **Tools > Sync
   account**: sign in, send the verification link if requested, follow
   it, sign in again and redeem the invitation.
2. Use **Tools > Connect private library** on A. Verify the email, location
   and task count before publishing. Do not choose the separate empty-list
   test sync. Stop any running timer before enrolling a local list.
3. On B choose **Connect to my private library** and sign into the same
   account. Expect a **download**, not a second invitation or upload.
4. On B start and stop a timer. **Tools > Sync now** on B, then A. Check
   time matches and a second sync adds nothing. Close and reopen offline.
   Use the [full rehearsal](multi-device-pilot.md#hosted-sign-off-checklist)
   with another disposable login for text import and recovery.

## 6. Monitor, update or stop

- Compare Cloud Run requests, instance time, build and image storage,
  Firestore operations, egress and logs with the billing baseline. Inspect
  `private_usage` counters in Cloud Logging. Use Artifact Registry cleanup
  policies with a dry run before removing unused images. Keep debug and
  request body/header logging off. Disable usage logging after the trial:

  ```powershell
  gcloud.cmd run services update todotimer-sync --project=$project --region=$region --update-env-vars=TODOTIMER_PILOT_USAGE=0
  ```

- For an update preview, add `--update` to step 2's deployment command.
  Add `--apply` after review. Updates require the labelled service, skip
  role grants, and leave the current access policy and environment in place.
- To pause new reservations while allowing existing devices to sync:

  ```powershell
  gcloud.cmd run services update todotimer-sync --project=$project --region=$region --update-env-vars=TODOTIMER_UPGRADE_MODE=paused
  ```

  Resume by replacing the final flag with `--remove-env-vars=TODOTIMER_UPGRADE_MODE`.
  Set the pause on desktops separately to block local conversions too.
- To stop public access, re-enable the invoker IAM check in Cloud Run and
  verify there is no public invoker grant. This also stops desktop sync.
  Preserve unsent work on each device. [Route traffic back](https://cloud.google.com/run/docs/rollouts-rollbacks-traffic-migration)
  only to a revision supporting the current storage format. **Do not
  revert a paged database to a pre-11.1 server.** If none exists, keep the
  API offline while fixing forward. Do not delete Firestore or restore
  stale text as a rollback.

## Storage and limits

The two existing list paths retain separate histories. The list document
stores the cursor and page count; numbered `history_pages` documents each
contain up to 512 KiB, below [Firestore's document limit](https://firebase.google.com/docs/firestore/quotas).
Existing inline histories transition on the next accepted write, in the
same transaction as the new receipt. No re-import is needed. Update both
desktops before sending large lists. Earlier clients have smaller buffers.

There is **no 256 KiB lifetime cap**. One opening snapshot or queued upload
must fit in **4 MiB of serialized JSON**. Larger imports stop before
reservation; larger pending edits stay local. Downloads can exceed one
upload: the client checks the streamed batch and ancestor counts before
advancing SQLite. A failed transfer retries the exchange, not an individual
page. Polls with no changes read only the grant and list. Catch-up pulls
read recent pages back to the cursor. Writes still check previous pages
for conflicting work and replay; their cost grows with history. Processing
and memory limits still apply. Monitor latency and reads before wider use.
