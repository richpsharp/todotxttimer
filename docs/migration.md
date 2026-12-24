# Upgrading an existing list

[Design overview](architecture.md) | [Release checkpoints](implementation-roadmap.md)

## Desktop pilot (step 5)

The [guided upgrade](../README.md#upgrade-your-task-list) is for one
computer. For testing, select disposable copies of **both** the task list
and archive. Keep live multi-computer lists in text mode. No account or
internet connection is needed to manage tasks.

On startup, a loaded, unmarked text list gets an upgrade prompt.
**Keep using text files** records its absolute path in `keep_text_files`.
Closing the prompt does not record a decision. **File > Upgrade this list**
offers the same prompt even after declining. **Upgrade now** creates a
unique timestamped destination under `TodoTimerTXT/lists` in the user's
local data folder: `%LOCALAPPDATA%` on Windows, `~/Library/Application Support`
on macOS, or `$XDG_DATA_HOME` (default `~/.local/share`) on Linux.

1. After confirmation, the app runs the step 4 checks and snapshots. If
   staging or verification fails, the text list stays active. Only after
   verification does the app save the attempt ID in `pending_migration`
   and the target in `sqlite_file` before promotion. No text path is repurposed.
2. It promotes the verified stage, backs up the version 2 database, then
   prepares the desktop schema. It publishes a local-only companion marker
   with the library ID, import time and source fingerprints. It does not
   include local paths, credentials or task descriptions.
3. It records `sqlite_library_id` and clears the pending attempt. A timer
   imported without a known close time can continue or stop at import.
   Routine restarts offer the saved close or idle decision once.
4. If interrupted after confirmation was recorded, restart or choose
   **File > Reload** to finish the same attempt. A changed source or marker
   blocks completion. Keep both versions for review. A separate restored
   library can be opened with **File > Open local list**; this does not
   remove any marker.
5. A missing, invalid or replaced library is not recreated. Locate the
   correct database or restore a backup to a new file. The app never
   silently resumes the old text list. If another window has saved newer
   work, reload before editing again.

The desktop uses the computer's current local offset when importing old
timestamps. For historical offset changes, use the named-zone Python
import from step 3 before opening a version 2 library. Keep the database,
backups and journal private. SQLite does not write task changes to the
originals or merge edits from another computer. Version 1 interchange
snapshots cannot be opened as live lists.

### Existing local lists (step 6)

Opening a version 2 session database or a version 3 desktop list creates a
verified, timestamped `*_before_desktop_v4_*.sqlite3` backup beside the
local database. The app then adds [deadlines and private tag IDs](database-schema.md#version-4-deadlines-and-private-tags)
in a transaction. It does not re-import the original text files. Existing
tasks start without deadlines. A failed backup stops the upgrade; a failed
schema change rolls back. Earlier app versions cannot open version 4, so
use the pre-upgrade backup for a rollback, keeping any newer work separate.

### Automatic backups

The desktop uses the original task path in the local upgrade journal,
not the last text file in settings. The original folder must still have
the matching `.migrated.json` marker. The task file itself need not be
present. The app never reads a destination path from the marker.

- On activation, take a snapshot if the current revision has not been
  backed up. While open, take the next daily snapshot on the first check
  after local midnight with outstanding changes. Flush outstanding edits
  before switching lists, restarting or closing, after recording any timer
  left running. Unchanged revisions do not produce extra copies.
- Use the SQLite backup API, checking the library ID and revision in the
  same read transaction. Verify the copy before publishing it beside the
  original list as `<stem>_backup_YYYY_MM_DD_HH_MM_SS.sqlite3`. A same-second
  collision adds a unique identifier before the timestamp. Record the
  successful revision and date in `backup.json` in the local upgrade journal.
- If the folder or marker is missing, or a backup fails, keep working
  locally. Check the local list's status tooltip. The app retries after
  five minutes and on close or reopen. Use **File > Back up local list**
  for an immediate copy elsewhere. No automatic retention limit is applied.
- These are full snapshots, not a synchronization channel. Keep the active
  list outside Dropbox. [Restore a snapshot](../README.md#rehearse-an-upgrade)
  to a new local filename before opening it. Standalone and restored copies
  without an upgrade journal do not inherit a backup destination.

## Text protection (step 2)

In text mode the app checks for the companion marker
before opening a list, during the regular 60-second external-change check,
before changing timers and before writing. It checks both files when
archiving. The marker's presence is enough: no contents are interpreted.
If the filesystem cannot confirm the marker is absent, the app also stops.
Protection lasts until an unmarked list is explicitly opened. The standalone
SQLite importer uses the same guard when loading source files.

To test on a **disposable list**:

1. Open `trial.txt`, start a timer, and note the saved file contents.
2. Create an empty `trial.txt.migrated.json` beside it. Try stopping the
   timer or wait for the next external-change check.
3. Save a recovery copy under a new name. Verify it has the stopped time
   and the original is unchanged. Reopen the app with the marker still
   present: it should warn without restoring the old timer.
4. Open another unmarked test list and verify normal saves still work.

The checks cannot lock out another computer or make two file replacements
atomic. A delayed marker or one arriving after the final check can still
leave divergent copies. Keep the originals and review recovery copies
before combining work. See [the step 9 pilot](private-upgrade.md) for the
implemented subset of the cloud connection design below.

## Local upgrade rehearsal (step 4)

The [standalone commands](../README.md#rehearse-an-upgrade) prepare a new
local version 2 library. They do **not** change desktop storage, write a
marker, update config.json, contact a server, or upgrade a database in
place. Use private, disposable inputs. Close writers and make sure the
text files are up to date first. A final fingerprint check cannot lock
Dropbox against a change made immediately afterward.

The journal is a directory beside the requested destination, for example
`library.sqlite3.upgrade/`. Each completed step leaves a separate record:

| Last completed step | Evidence | After an interruption |
| --- | --- | --- |
| Snapshot | `manifest.json` and timestamped, byte-for-byte input copies | Repeat `stage` with the same source paths, time and settings. |
| Verified import | `ready/verified.json` and `ready/library.sqlite3` | Run `promote`. Do not edit or use the staged copy as a live database. |
| Database published | Database at the requested path with a matching import ID | Repeat `promote`. It checks the existing database and finishes the receipt without re-importing or replaying timers. |
| Promotion recorded | `promoted.json` | Never rebuild a missing database from old text. Restore a backup into a new path. |

The snapshot records absence of an archive separately from an empty
archive. The Python API `stage_upgrade(..., config=settings)` accepts the
matching `AppConfig` explicitly. Only the daily timer maps, their date and
the last close time enter the private journal. The CLI uses empty settings;
use the Python API to rehearse stop-at-close or supply a named time zone.
Do not upload the journal: it includes local paths and private work data.

The attempt ID and source positions keep generated task IDs stable on
retry, even for identical descriptions. Stage checks imported fields,
counts, time balances and pending recovery. Promotion rechecks the original
files, migration markers, snapshot and verified database before publishing
without overwriting. If the inputs changed, leave the attempt intact,
review the differences and choose a fresh destination for a new rehearsal.
Incomplete temporary directories are not checkpoints.

Backups and restores use SQLite's backup API, including committed WAL
changes. The tool checks schema, integrity and foreign keys before and
after copying. Restore preserves historical attribution and pending timer
decisions but assigns a new device ID to the restored session or desktop library. It does not
merge work recorded after the backup. Keep the newer database. Automatic
backup scheduling, desktop activation and sync are not part of this tool.

## Planned upgrade

**Updating the program is not consent to move data or upload it.** The
existing updater still updates the checkout and restarts. Before the app opens
`last_file`, it checks the saved storage choice, any pending import and the
companion marker. Do this before the old startup path writes settings,
accepts a new text baseline or resolves a running timer.

## Example: desktop first, laptop a week later

1. Close other copies, let Dropbox finish and resolve outstanding text
   conflicts. The desktop previews the configured list and archive, counts,
   recorded time, destination and what would leave the machine. Choose
   **Not now**, **Use on this computer only** or **Sync across computers**.
   The last option requires sign-in, activation and an online check. **Not
   now** keeps text mode only if no prior conversion has been detected.
2. For sync, the desktop claims the account's library, imports and verifies
   the data, then publishes the completed library. Leave the original files
   unchanged. Put a small `todo.txt.migrated.json` next to `todo.txt`.
   Use the actual filename, e.g. `work.txt.migrated.json`.
3. Work normally for a week. New sessions live in SQLite and sync as
   records. They do **not** appear in the old Dropbox text file.
4. After updating, the laptop sees the marker and offers **Connect to
   existing library**. After sign-in, verify access and identity, download
   the published records into a temporary local database, validate and
   activate it. Do not import the old text, today's cached counters or the
   old `active:` token again. The desktop's unpublished work arrives only
   when it reconnects. Show the last confirmed sync, not a claim of freshness.

A user without a key can migrate locally, with a warning that Dropbox will
stop carrying edits. Do not offer this as an automatic fallback for a failed
cloud connection. A second machine needs a verified backup transfer with
the first writer stopped, or enrollment of the **existing database** into
private sync. Never re-import the original files to enable sync.

## What identifies a migration?

The local settings remember the selected storage mode, library ID and path
after success. The database records its own identity and schema version.
Keep a durable local import journal until activation and marker writing
finish, so a crash between these steps is recoverable.

The Dropbox marker is a **discovery hint**, not a lock, a database backup or
authorization. Store a format version, opaque library ID, local-only or
synced mode, migration time and fingerprints of the original task and
archive bytes (distinguish no archive). No credentials, task text, user
email, absolute paths or service URLs. Never execute instructions from a
marker or grant access based on it. Do not put a flag in the task file:
[the current parser](../todo_core.py) treats nonblank lines as tasks.

For the pilot, reserve **one library slot per authenticated account** in a
[Firestore transaction](https://firebase.google.com/docs/firestore/manage-data/transactions).
The service atomically reads or creates the slot with a library ID, import
attempt ID, source manifest and state. Different paths, file hashes and
random IDs generated independently by each computer cannot serve as the
coordination key. Never perform local file operations in a retryable cloud
transaction.

| Slot state | Decision |
| --- | --- |
| Absent, online | Only an explicitly confirmed new import may claim it. |
| Preparing | Resume the same attempt from its journal, or wait. Another device must not start a second import. |
| Published | Connect to this library. If the source or marker disagrees, show the mismatch for review, not a silent attachment or overwrite. |
| Unknown, offline or access denied | No new synced import. Retry sign-in or connection; an established local database still works offline. |

This prevents duplicate enrollment for **the same account**, not two
different accounts converting unrelated or identical copies. Designate one
importer for a common legacy list; other people join via shared tags, not by
redeeming a marker. Local-only imports cannot be coordinated offline.

## Import and recovery protocol

1. **Preflight.** Read `last_file` and `archive_file` via the existing config.
   An unset archive is optional; a configured but inaccessible file is an
   error. Distinguish a new installation from missing settings. Check paths,
   shadow differences and conflicted copies. Report source and line for bad
   data, duplicate IDs across either file and ambiguous running timers.
   Resolve or defer; never silently skip tasks or create empty replacements.
2. **Snapshot.** Pause edits, save timestamped private copies of both input
   files and the settings needed for recovery. Keep secrets out of portable
   backups. Record fingerprints and the import attempt locally. For synced
   imports, acquire the slot before publishing any records.
3. **Stage.** Parse the snapshot using the [mapping rules](database-schema.md).
   Commit into a temporary SQLite file in the destination directory.
   Persist IDs for rows without a `tid` so retries reuse the same records.
   Compare counts by source, IDs, fields, per-task seconds, daily values and
   any active session with the input. Check integrity and foreign keys.
4. **Publish.** Recheck the source fingerprints. If changed, preserve both
   versions and require review. For sync, upload in retryable batches under
   the attempt ID. Readers cannot see partial imports. Verify the manifest,
   recheck source fingerprints and conditionally publish only the current
   attempt. A lost acknowledgment means query the slot, not start over.
   No cloud transaction can also lock Dropbox; later edits still need review.
5. **Activate.** Close and atomically promote the verified local database
   without replacing an existing library. Record the storage choice, write
   the companion marker atomically and finish the journal. If publication
   already succeeded, recover by resuming activation or downloading that
   library. A marker write failure needs a visible warning and retry, not a
   second import.
6. **Recover the timer.** Mark any imported open session awaiting recovery.
   The importing device offers the existing stop-at-close or continue choice.
   Other devices show recovery pending, not another running timer. Apply
   the decision once against that session ID and pending revision. If the
   importer is lost, allow explicit takeover online; a conflicting offline
   decision then needs review, never a second time credit.

Before publication, a failed import leaves the originals usable. Discarding
a remote attempt requires an explicit, authorized cancellation that prevents
late writes from publishing it. After activation, switching back to the old
text loses newer work: offer restore or a fresh export instead.

## Startup and mixed versions

| Observation | Action |
| --- | --- |
| Known healthy local database | Open locally, even offline. Back up before ordered schema upgrades. Refuse a newer unsupported schema. |
| Local database missing or corrupt after conversion | Offer verified backup restore or cloud recovery, never a new empty database. Warn that unsent changes may be missing. |
| Marker but no access, invalid marker, multiple conflicting markers | Explain and offer repair or sign-in. Do not import or edit the stale text automatically. |
| Legacy list, no marker or local database | Offer to connect, import or defer. Check the account slot before any synced import, even if the user chose import. |
| Fresh install, no known data | Offer a new local library, locate existing data or connect. Never infer a fresh install from a missing database alone. |
| Old text changed after conversion | Preserve the changed text and compare to the original snapshot. Review differences; never add two cumulative totals. |

Ship a marker-aware text release **before** enabling conversions. Check for
markers on open and before saves, timer changes and archiving; offer recovery
of pending edits instead of overwriting. A pre-marker client or an offline
Dropbox copy can still write old text. No marker eliminates that race. Keep
the original snapshot and warn on divergence when it becomes visible.

## Later app updates

An existing SQLite library never goes through text import again. Read
[`PRAGMA user_version`](https://www.sqlite.org/pragma.html#pragma_user_version)
before opening for writes. Take a verified backup, apply any missing
schema steps in order and advance the version in the same transaction as
each step. On failure, stop at the last committed version and offer retry
or restore. Test skipped releases as well as the immediately prior version.
