# Upgrading an existing list

[Local database schema](database-schema.md)

## Switching from multiuser

1. If the status bar says **Local list**, stop any active timer or resolve
   its recovery prompt. Choose **File > Back up local list** and keep the
   snapshot. If the list is connected to sync or enrollment is unfinished,
   stay on `multiuser`. This version does not detach or downgrade those lists.
2. After local list support is merged into `main`, choose **Help > Update
   Source**, select `origin` and `main`, and check the offered commit before
   restarting. Older text-only releases ignore the migration marker.
3. Check for **Local list**, your latest tasks and the expected timer totals.
   The local version 4 database opens in place. Do not re-import the text
   files or remove the marker. If the list is missing, locate the original
   database or use **File > Restore a backup**.

## Desktop upgrade

The [desktop upgrade](../README.md#upgrade-your-task-list) is for one
computer. Before upgrading, stop working on other computers and check
that the original task list and archive are up to date. No account or
internet connection is needed.

On startup, TodoTimerTXT checks for a saved text list with no active local
database. It explains the switch to SQLite and where backups will go.
If the list differs from the last saved text snapshot, the same prompt
flags the change. **Cancel** leaves the list unopened, including any
pending timer. **File > Reload** retries. The app does not offer a plain
text editing mode. **OK** upgrades the list and configured archive to a
unique timestamped destination under `TodoTimerTXT/lists` in the user's
local data folder: `%LOCALAPPDATA%` on Windows, `~/Library/Application Support`
on macOS, or `$XDG_DATA_HOME` (default `~/.local/share`) on Linux.

1. The app checks that neither source changed during confirmation. It
   snapshots both files and validates the import. If this fails, it leaves
   the original files and any open database alone. Only after verification
   does it save the attempt ID in `pending_migration` and the target in
   `sqlite_file` before promotion. No text path is repurposed.
2. It promotes the verified stage, backs up the version 2 database, then
   prepares the desktop schema. It publishes a local-only companion marker
   with the library ID, import time and source fingerprints. It does not
   include local paths, credentials or task descriptions.
3. It saves the selected library ID and shows the full path of the verified
   SQLite backup beside the task file. If the backup fails, it shows the
   local folder containing the text snapshots and how to make a manual
   copy. After the message is dismissed, it clears the pending attempt.
   A timer imported without a known close time can continue or stop at
   import. Routine restarts offer the saved close or idle decision once.
4. If interrupted after confirmation was recorded, restart or choose
   **File > Reload** to finish the same attempt. A changed source or marker
   blocks completion. Keep both versions for review. The app also stops
   if it finds an adjacent Dropbox conflicted copy during upgrade.
   If the first backup was already recorded, the app checks its contents
   before showing the path again. If the copy is missing or damaged, the
   app makes a new one. A retry never overwrites an existing backup.
5. A missing, invalid or replaced library is not recreated. Locate the
   correct database or use **File > Restore a backup** to make a new local
   copy. When the original identity is known, a snapshot of a different
   library is rejected. Newer work is not merged into a restore. The app never
   silently resumes the old text list. If another window has saved newer
   work, reload before editing again.

### Recovering an interrupted upgrade

| What happened | What to do |
| --- | --- |
| Not enough disk space, a missing archive or a file changed before verification | Free space, restore the missing file or finish syncing, then choose **File > Reload** for a saved list. For a manual import, use **File > Import todo.txt** again. |
| The app stopped during the upgrade | Restart. The app resumes a verified attempt without importing the text twice. If it had not verified yet, confirm the upgrade again. |
| The backup folder is unavailable | Use **File > Back up local list** to make a manual backup elsewhere. The live database is on this computer. |
| A timer was running | Answer the timer prompt once. **Stop at app close** credits only time through the saved close. A decision already saved will not be applied again. |
| The old task file has a migration marker | Open the existing local list on the original computer or use **File > Restore a backup**. Do not delete the marker or start a second import. |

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

## Text protection

The desktop and standalone import tools refuse a source with an adjacent
migration marker. A new import never loads text as an editable list or
replaces a previous library. **File > Import todo.txt** creates a separate
local database for the selected file. A different task list never inherits
the previous list's archive or daily timer data.

To test on a **disposable list**:

1. Create a copy named `trial.txt` and select **File > Import todo.txt**.
2. Cancel and verify no database, marker or backup was created.
3. Import it again and select **OK**. Verify that the backup path shown
   exists and the original task file hasn't changed.
4. Restart and check that the local list opens without another prompt.
   Importing the same text file again should be blocked by its marker.

The checks cannot lock out another computer or make two file replacements
atomic. A delayed marker or one arriving after the final check can still
leave divergent copies. Keep the originals and review recovery copies
before combining work. For upgraded lists with a local journal, the app
periodically compares the original text files to the saved fingerprints.
**Review old files** names any changed or unavailable originals. No work is
imported automatically: compare time changes against the pre-upgrade snapshot
and the local sessions before adding time to avoid counting it twice.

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
