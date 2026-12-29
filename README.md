# TodoTimerTXT

TodoTimerTXT is a keyboard-driven desktop task list and timer. It stores tasks, archive and timer history in a local SQLite database. The project was inspired by Gina Trapani’s todo.txt and [todotxt.net](https://github.com/benrhughes/todotxt.net).

![The Windows task list with Meeting selected while the Proposal timer runs](docs/task-list.png)

## Run

Use Python 3.10 or newer with Tkinter. The app and tests use only the Python standard library.

```sh
python todo_timer.pyw
```

On Windows, `pythonw todo_timer.pyw` runs without a console. Keep all `todo_*.py` files beside `todo_timer.pyw`. Include `assets/` for the optional Christmas decorations.

## Upgrade your task list

When TodoTimerTXT finds your existing text list, it tells you it will upgrade
your database from text to SQLite. Select **OK**. The app backs up your
list and configured archive, verifies the imported tasks and time, and
shows the full path to your first SQLite backup. You don't have to pick a
database file or install anything.

The original files stay unchanged. A marker beside the task list tells
updated apps not to import it twice. **Cancel** leaves the list unopened.
Use **File → Reload** to retry. Before upgrading a shared list, make sure
you have the latest files and stop editing them on other computers.

After upgrading, the status bar shows **Local list**. Tasks, archive and
time are saved together on this computer, even offline. The app reopens
the local list automatically. No account, API key or shell setup is needed
to manage tasks. Updates and optional OpenAI reports still use the network.

**Already using a local list on `multiuser`?** Back it up first. Switch only
to a release with local list support. [Follow these steps](docs/migration.md#switching-from-multiuser)
instead of importing your old text files a second time.

### Use the same list on another computer

1. Use a trusted folder shared between your computers, such as Dropbox.
   Upgrade on one computer first. Stop the timer, choose **File → Sync now**,
   and let Dropbox deliver the entire folder, including backups, the
   `.migrated.json` marker and `todo.txt.sync`. Keep the working databases
   outside Dropbox.
2. Start the updated app on the other computer. If necessary, use **File →
   Import todo.txt** to select the original list. Check the backup date and
   task counts and choose **Restore latest backup**. This creates a local
   copy and connects to the same folder. If you see a normal upgrade prompt
   instead, cancel, wait for Dropbox, and use **File → Reload** or import again.
3. Work offline as usual. The app checks at startup and every minute,
   and sends outstanding changes on close. **File → Sync now** checks the
   local folder immediately; it cannot force Dropbox to deliver files.
   Only stopped intervals and saved adjustments travel. Stop your timer
   before switching machines. Overlapping sessions count separately.

If two descriptions change independently, **Review descriptions** lets you
combine them. See [sync and recovery](docs/migration.md#folder-sync) for
other conflicts. Do not edit the retired text files with older releases.

**Automatic backups** go beside your original text list. For example,
`work.txt` gets a snapshot named `work_backup_1ca9d2feaa03_2026_12_23_09_30_00.sqlite3`.
The app takes the first backup after upgrading, then a daily backup when
there are changes. It also saves outstanding changes when you close the
app or switch lists. Older backups are retained.

**Backups and sync files serve different purposes.** Snapshots establish
the initial local copy. Subsequent changes travel in separate files. Anyone
with read access can see tasks, archive and history; anyone with write access
can change your list. This is for your own trusted computers, not a public
folder. If a backup fails, your work is still saved locally. The status
bar shows a warning and the app retries automatically.

**File → Back up local list** creates a timestamped copy. **File →
Restore a backup** creates a **standalone recovery copy**, not a synced
computer. It does not replace the backup or the current database.
**File → New local list** starts an empty list without changing the current
one. New and separately restored lists have no original folder, so use
manual backups for them. Keep active local lists outside synced folders.
To import another text list into a separate database, stop the timer and
select **File → Import todo.txt**. This does not reuse your previous archive.
See [desktop recovery](docs/migration.md#desktop-upgrade).

## Work with tasks

1. Use **File → New local list**, **Open local list** (**Ctrl+O**), or **Import todo.txt**.
2. Press **Ctrl+N** to focus the entry and **Ctrl+Enter** to add a task. Use **Cmd** on macOS. **Add & start** switches the timer to the new task.
3. Press **Ctrl+F** to focus **Match**. For example, `report +client !draft` matches tasks containing “report” with the `+client` tag, excluding “draft”. Press **Down** to focus the results or **Esc** to clear the filter. If a new task falls outside the filter, use **Show task** to reveal it.
4. Right-click a row, press **Shift+F10**, or open **Task** to edit, append notes, adjust time, or copy a todo.txt line. **View → Show shortcuts** displays the keyboard reference for this session.
5. Press **X** to complete or reopen a task. When completed tasks are hidden, selection moves to the next visible task, or the previous one at the end of the list. Use **File → Archive completed tasks** to move completed tasks to the archive.

**Undo** appears immediately after a deletion. It restores the task in file order with its recorded time. If the timer was running, it stays stopped. Use Undo before another operation replaces the status message.

The [Santa hat and snow](docs/christmas-accents.png) appear in December by default. Use **View → Christmas accents** to turn them off in December or keep them on year-round by enabling them in another month. Toggle again in the same month to restore the December schedule.

### Due dates and private tags

In a **local list**, select a task and press **F2**. Enter a **Due** date
as `YYYY-MM-DD`, choose **Today**, or use **Clear** to remove it. Save the
task. Open tasks show `!` before an overdue date and **Today** on the day
it is due. Completed tasks retain the date without a warning. Click the
**Due** heading for earliest first, latest first, then the default order.
Tasks without a deadline sort last in both directions.

Project tags are private to each list. `+Work` and `+work` refer to the
same tag in one list. Using that name in another list does not connect the
two or share any tasks.

When importing text, a literal `due:2027-03-01` in a
description is still ordinary text. Copying or exporting a task as text
preserves its tag labels but not the private IDs or Due field. Use a local
list backup to preserve those.

## Time a task

Double-click a row or use **Ctrl+T** (**Cmd+T** on macOS) to start or stop its timer. Starting another task stops the previous timer. **Total** includes all recorded time. **Today** counts work since local midnight.

The running task and current session stay visible below the list, even when **Match** hides the row. **Show** reveals the task. **Stop timer** stops that session without changing your selection or filter. **Resume** starts a new session on the task you just stopped.

**Reallocate time** moves part or all of the active session. Select the destination row first or choose a task in the dialog. A new task overrides the selection. Check the two totals before confirming. **All** uses the session duration when the dialog opened. Time spent in the dialog stays on the original task. The destination timer continues running.

Use **View → Check-in interval** to schedule a prompt while timing a task. You can keep timing, stop, or reallocate from the prompt. Set the interval to zero to turn prompts off.

Task changes save automatically. If another window has saved newer work,
use **File → Reload** before editing again. **Review old files** flags
changes to the original text files without importing them into your database.

## File format

```text
(AA) 2026-04-23 Write report +client @desk tid:report-1 spent:00:31:56 lastworked:2026-04-23-15-42-08
2026-04-24 Prepare review tid:review-1 active:2026-04-24-09-00-00
x 2026-04-25 2026-04-23 Send invoice +client tid:invoice-1
```

- An open task can start with a priority and creation date. Longer repeats of the same priority letter sort first. A completed task starts with `x`, then an optional completion date and creation date.
- `tid` is a stable task ID. Existing lines can omit it. The app assigns one to new and edited tasks. Use unique IDs and only one value per metadata field.
- `spent` is accumulated time before the active session. The app also reads seconds such as `spent:90s`. `active` records the current session’s start. `lastworked` records the last stop or recorded work. Timestamps use local time.
- Saving normalizes whitespace, metadata order and duration formatting. Blank lines are dropped. Keep a backup if you need the original formatting.
- **Time worked today** counts tasks in the open list, including hidden rows. Archiving or deleting a task removes its contribution. The database tracks each day's work.

## Local files and network access

Settings live in `TodoTimerTXT/config.json` under the application data or configuration directory.
An unreadable settings file is backed up before a replacement is written. Earlier
versions may have stored private task text under `TodoTimerTXT/todo_shadows/`.
The upgrade checks this copy for changes without overwriting it.

## Protected lists

If `work.txt.migrated.json` exists beside `work.txt`, the app will not
import that list again, even if the marker is empty or damaged. An archive
marker also blocks an upgrade. Open the existing local list on the computer
where the upgrade took place or restore its verified backup.

Older versions or computers that haven't received the marker can still
write to the original files. See [migration and recovery](docs/migration.md).

## Updates

Git is optional. **Help → Update Source** selects a configured remote (default
`origin`) or a GitHub repository (`owner/repo` or its HTTPS URL), plus a branch
(default `main`). Use Git's credentials, not a token in the URL. **Save & Check**
remembers the choice in `config.json` and checks it immediately. **Defaults**
restores `origin`, `main` and startup checks.

For normal updates keep `origin` and choose `main`. Check
the repository and commit before confirming: the app will switch branches
and run that code. Canceling leaves the checkout unchanged. Startup checks
only run on the selected local branch; **Help → Check for Updates** can
switch branches and works even with startup checks turned off.

Updates require a clean tracked checkout and only fast-forward existing
branches. Other repositories use separate local branches under `updates/`;
the app never changes your remotes. To return, select `origin` and `main`.
If a branch predates Update Source, close the app and use `git switch main`
in the checkout before reopening it.

**Tools → Generate report** sends matching tasks from the configured archive and the open list to OpenAI. This includes descriptions, notes, links, tags, activity dates, status and lifetime time totals. Tasks outside the current view can be included. The date range selects tasks using completion, last work and running session dates. The text files do not store a full time log.

Use the `OPENAI_API_KEY` environment variable or **Tools → OpenAI key**. A saved key takes precedence and is stored in plain text in `config.json`. Save an empty value to clear it. Reports are optional.

## Try SQLite import and export

This standalone tool does not read your configuration,
write migration markers, start timers or contact a server.

From the checkout, point the commands at copies of your files in a private
test folder. The database must have a new filename.

```sh
python todo_sqlite.py import ../trial/todo.txt --archive ../trial/archive.txt --database ../trial/trial.sqlite3
python todo_sqlite.py export ../trial/trial.sqlite3 --output-dir ../trial/export
```

Omit `--archive` for a list without an archive. Omit `--database` to create
`todotimer_YYYY_MM_DD_HH_MM_SS.sqlite3` in the current directory. Export
creates `todo_YYYY_MM_DD_HH_MM_SS.txt` and `archive_YYYY_MM_DD_HH_MM_SS.txt`
in the selected directory (default: current directory). Existing files are
never replaced. Keep these files private: they include task text and notes.

Compare task order and recorded time, not raw bytes. The tool uses the
desktop text format, including whitespace and duration normalization. It
adds stable IDs to exported rows that didn't have one. Completed tasks stay
in their original list. A running start is preserved without increasing
`spent:`. Resolve duplicate IDs or multiple, completed or archived running
timers in the input copies before retrying.

## Try SQLite timers

[Step 3](docs/database-schema.md#version-2-local-sessions) adds an opt-in
Python API for testing timers **outside the desktop app**. The ordinary
import above still creates a version 1 snapshot. Adding
`--as-of 2026-05-02T10:00:00-07:00` opts into version 2 and interprets all
legacy timer timestamps using that fixed offset. Use the Python API with a
named time zone for intervals that span an offset change. Neither command
reads your settings or changes an existing database.

To try a transfer, create a disposable `trial.txt` with these two lines:

```text
Write report tid:report spent:20:15:00
Meeting tid:meeting
```

From the checkout, run this in Python with a fresh database filename:

```python
from datetime import datetime, timedelta
from pathlib import Path
from todo_core import AppConfig
from todo_sessions import SessionStore
from todo_sqlite import import_files

start = datetime.fromisoformat("2026-05-02T10:00:00-07:00")
database = Path("trial.sqlite3")
settings = AppConfig(worked_today_date="2026-05-02", worked_today_seconds={"tid:report": 1800})
import_files(Path("trial.txt"), database, as_of=start, config=settings)
timers = SessionStore(database)
timers.start("report", start)
now = start + timedelta(minutes=45)
print(timers.totals(now)["report"])  # 75,600 seconds total; 4,500 today
timers.start("meeting", now, transfer_seconds=900)
timers.stop(now)
print(timers.totals(now))  # Report: 20:45 total, 1:00 today. Meeting: 0:15.
```

If the input already has an `active:` timer, inspect
`timers.pending_recovery()` and [resolve the decision](docs/database-schema.md#timer-recovery)
before starting another timer or exporting.

## Rehearse an upgrade

[Step 4](docs/migration.md#local-upgrade-rehearsal-step-4) adds standalone
staging, promotion, backup and restore. Use disposable copies in a private
local directory outside Dropbox and the checkout. **These commands do not
switch the desktop app to SQLite.** With the example `trial.txt` above,
use a different, unused database name:

```sh
python todo_upgrade.py stage trial.txt local/library.sqlite3 --as-of 2026-05-02T10:00:00-07:00
python todo_upgrade.py promote local/library.sqlite3
python todo_upgrade.py backup local/library.sqlite3 --output-dir copies
```

Add `--archive done.txt` to `stage` for an archive. Use the correct source
time and offset for your test. The CLI does not read config.json. To restore,
substitute the backup filename printed above and choose a **new** path:

```sh
python todo_upgrade.py restore copies/library_backup_YYYY_MM_DD_HH_MM_SS.sqlite3 local/recovered.sqlite3
```

The journal and backups contain private task text. Keep them with the test
data. If interrupted, repeat the last command with the same inputs; if the
destination library already appeared, repeat `promote`, not `stage`.

## Test

```sh
python -m unittest discover -v
```

Tests use temporary files and require no API key. The widget tests in `tests/test_desktop.py` use hidden Tk windows and skip when no display is available. The other tests run without a desktop session.

## License

[Apache License 2.0](LICENSE).
