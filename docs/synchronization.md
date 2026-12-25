# Private sync before collaboration

[Design overview](architecture.md) | [Account enrollment](migration.md) |
[Task visibility](collaboration.md)

## Who can use the service?

See the [account pilot](account-pilot.md) for step 7 and the
[two-device walkthrough](manual-sync.md) for step 8. [Step 9](private-upgrade.md)
adds a separate account library. [Step 10](offline-sync.md) adds reconciliation
and optional background sync only for that library. Both use [paged logs](cloud-run.md#storage-and-limits),
not the collaboration layout proposed below.

An account identifies a person. An activation key enables sync for that
account. Tag membership controls the shared records they can see. None
substitutes for the others.

- Start with trusted colleagues, not payments or public enrollment. An
  administrator issues single-use codes with optional email binding and
  expiry, lists grants, suspends or reactivates service and revokes codes.
  Keep this tool separate from the distributed desktop app.
- Sign in using Firebase Authentication. The service verifies identity,
  email and activation status. Redeem a code and grant access in one
  atomic commit. Store a verifier, not the raw code. Retry by checking the
  account's grant. Other devices sign in to the same account without a new
  code. [Firebase API keys](https://firebase.google.com/docs/projects/api-keys)
  are not activation codes.
- Use a trusted API over Firestore for enrollment, sync and membership.
  Deny direct client database access. Authorize every read and write in the
  service, including nested records, exports, conflict responses and live
  status. [Server libraries bypass Firestore rules](https://firebase.google.com/docs/firestore/security/rules-fields).
  Never ship a service credential or put tokens in config, logs or markers.
- Suspension blocks subsequent service access, not local work. On restored
  connectivity quarantine rejected operations and explain why. Remove
  inaccessible shared content from normal views. Revocation cannot erase
  offline copies, previously exported records or backups.

This proposal needs a hosted service. If using
[Cloud Functions for Firebase](https://firebase.google.com/docs/functions/get-started),
deployment requires Blaze. Do not promise zero cost. Measure reads, writes,
storage and service usage in the pilot before inviting more accounts.

## Shared record identity

Use one canonical task ID across devices and audiences. A library is a
person's collection, not an extra copy of a task per viewer. For example,
the service could organize [Firestore documents](https://firebase.google.com/docs/firestore/data-model)
as follows:

| Path | Purpose |
| --- | --- |
| `accounts/{uid}` | Activation and the private library slot used for migration. |
| `tags/{tagId}/members/{uid}` | Membership and role, independent of the display name. |
| `tasks/{taskId}` | Reviewed task fields, assignment, shared tag IDs and revision. |
| `tasks/{taskId}/sessions/{sessionId}` | Individually identified work. Comments and events use separate collections under the same task. |
| `accounts/{uid}/private/{taskId}` | Owner-only fields selected for private sync. Never return these through a shared task read. |

Treat the legacy `tid` as scoped to its source, not a global permission or
identity. Assign the canonical ID once on import and retain the mapping.
Sharing adds audiences to the task; it does not duplicate sessions. A query
through either tag must return the same task revision. Historical access
includes work and shared comments, not a previous private revision.

## How a change travels

Use SQLite for offline work, not the Python client's cache:
[Firestore offline persistence](https://firebase.google.com/docs/firestore/manage-data/enable-offline)
does not cover that client. Distinguish local-only data from records opted
into private sync and the explicitly shared subset.

1. Commit the local edit and a durable outbox entry together. Include an
   operation ID, entity ID, base revision and the fields changed. Never
   queue local-only records, credentials or unreviewed private text.
2. Start with **Sync now**. After testing, sync in the background on
   reconnect, after changes and periodically. Retry transient failures with
   backoff. Show offline, pending, last confirmed sync and review-needed
   states. No network call on the Tk thread.
3. The service checks access and validates the change. Atomically commit
   the accepted revision, change record and receipt for that operation ID.
   A replay returns the prior outcome, not a second session or notification.
   Reject reuse of an ID with different contents.
4. Pull authorized changes in server order, including removals. Apply each
   page and advance its cursor in one local transaction. Keep unacknowledged
   edits across crashes. If a cursor expires, refresh the authorized snapshot
   and reconcile pending edits before replaying them.
5. Recheck visibility after membership changes. Grant access to existing
   history on entry and send a removal notice without task contents on loss
   of the last access path. Never expose a change feed for the whole service.

## Merge policy to test

| Case | Result |
| --- | --- |
| Only the other device changed a field | Apply without a prompt. Merge independent field changes. |
| Both edited the description differently | Preserve both versions. Offer one editable text box with local and remote text stacked, then save a reviewed revision. |
| Priority or due date changed | Use latest accepted service order for competing changes, show the actor and old/new values. This is not guaranteed wall-clock order offline. |
| One device completes a task; another records work | Keep completion and valid work. Do not reopen implicitly. Require explicit reopen against the current state. |
| Two distinct non-overlapping sessions | Add both once. With a 5 h balance, 1 h and 3 h produce 9 h, not 14 h. Never merge by adding cumulative totals. |
| Same session arrives twice or stops disagree | Deduplicate the same revision. Review conflicting stops, overlapping work or two active devices for one worker before crediting ambiguous intervals. |
| Edit meets deletion | A tombstone wins. Retain unsent work for review, not automatic resurrection. |
| Assignment or membership changed offline | Recheck permission and assignment revision. Preserve rejected work for local review without disclosing it or assigning it to somebody else. |

Simulate two independent clients with delayed delivery, dropped replies,
out-of-order retries, crashes and clock skew. Verify both converge after
review and a second sync changes nothing. A Dropbox file snapshot has no
operation history; do not infer these outcomes from two legacy totals.
