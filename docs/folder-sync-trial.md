# Try folder sync on two Windows computers

Use a trusted private Dropbox folder that is available offline on both PCs.
Use the same local date on both for this trial. Stop any running timers and
close the regular app so you don't mix up windows. The trial launcher uses
separate settings and databases under `%LOCALAPPDATA%\TodoTimerTXT-Trials`.
It disables startup update checks. It does not restrict the file picker:
**never open your real list in the trial**.

## Prepare both computers

Download the [PR branch ZIP](https://github.com/richpsharp/todotxttimer/archive/refs/heads/feature/180-local-sqlite-lists.zip)
on both PCs and extract it **outside Dropbox**. In the extracted folder
containing `todo_timer.pyw`, open PowerShell. Run only the command for
that computer below. Use `py` instead of `python` if that's your Python
3.10+ launcher. Adapt the Dropbox root on each PC as needed, but point at
the same new folder. Don't create that folder yourself.

### Computer A

```powershell
python tests/try_folder_sync.py A "$HOME\Dropbox\TimerTrial181"
```

1. Confirm **Upgrade task list** in **SYNC TRIAL A**. Check for **Trial time**
   (15 minutes total) and **Trial description**. Do not start a timer.
2. Select **Trial time**, press **Ctrl+Alt+T**, enter `+10` and save.
   Expect **25 min total, 10 min today**. Close the trial to flush changes.
3. Wait until the trial folder on B has the sample text file, migration
   marker, SQLite backup and `todo.txt.sync` folder. Do not open any of
   the database files directly.

### Computer B

```powershell
python tests/try_folder_sync.py B "$HOME\Dropbox\TimerTrial181"
```

Choose **Restore latest backup** in **SYNC TRIAL B**. If the launcher
reports missing files, wait for Dropbox and run the command again.
Do not approve a new text upgrade on B. Reopen A with its original
command. Wait for **25 min total, 10 min today** on both before continuing.

## Reproduce the offline changes

1. Pause Dropbox on B. On **each** PC, select **Trial time** and save a
   `-7` minute adjustment. Each should now show **18 min total, 3 min today**.
2. Still offline, select **Trial description** and use **F2**. Save
   `Desktop draft` on A and `Laptop draft` on B.
3. Choose **File > Sync now** on each PC, then resume Dropbox on B.
   Once Dropbox finishes, use **Sync now** again on both or allow a
   minute for the automatic check. Sync now checks the local folder;
   it cannot force Dropbox to deliver files.
4. Both should show **11 min total, zero today** for Trial time. Zero
   appears blank in the Today column. Add `+1` on A. Sync again. Expect
   **12 min total, 1 min today** on both.
5. On B select the disputed description and press **Ctrl+Alt+A**. Review
   must show both drafts before the note dialog opens. Click **Later**.
   Try again: both should still be there. Combine them, click **Save
   description**, then add a note and save. After syncing, check both
   computers for the merged text and one note.
6. Close both trial windows, let Dropbox finish, and relaunch with the
   same commands. No repeat upgrades, duplicate notes, or time changes
   should occur. As an optional timer check, run a short timer on A,
   stop it, sync both PCs and verify that the elapsed time arrives once.

If anything differs, stop the trial. Keep both local trial profiles and the
sample folder, and report the step, totals, window titles and status text.
If all checks pass, close the trials and open your normal app as usual.
The sample can be kept for retesting. Use a new folder name for a fresh run.

## Automated reproduction

From the same checkout, run the regression suite and seeded three-replica
simulation with temporary directories only. No Dropbox client is required.

```powershell
python -B -m unittest discover
python -B -m tests.simulate_folder_sync --seed 181 --runs 6 --steps 200
```
