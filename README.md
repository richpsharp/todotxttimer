<img width="1377" height="910" alt="image" src="https://github.com/user-attachments/assets/8bebd658-1690-49eb-8a51-e50e69833c43" />

# TodoTimerTXT

TodoTimerTXT is a keyboard-driven desktop task list and timer. It stores tasks in a plain UTF-8 text file. The project was inspired by Gina Trapani’s todo.txt and [todotxt.net](https://github.com/benrhughes/todotxt.net).

## Run

Use Python 3.10 or newer with Tkinter. The app and tests use only the Python standard library.

```sh
python todo_timer.pyw
```

On Windows, `pythonw todo_timer.pyw` runs without a console. Keep `todo_timer.pyw`, `todo_core.py` and `todo_report.py` together.

## Work with tasks

1. Use **File → Open todo.txt** or **Create new todo.txt**. Create expects a new filename.
2. Press **Ctrl+N** to focus the entry and **Ctrl+Enter** to add a task. Use **Cmd** on macOS.
3. Double-click a task to start or stop its timer. Starting another stops the current one. Use the **Task** menu for editing, notes, time adjustments and reallocation.
4. Filter with words, exact project tags or exclusions. For example, `report +client !draft` matches tasks containing “report” with the `+client` tag, excluding “draft”.
5. Press **X** on a selected task to toggle completion. Choose a separate archive file in **File**, then use **Archive completed tasks** to move completed tasks there.

Task changes save automatically. The app checks for outside edits before saving and periodically while open. If a save fails or you cancel a conflict prompt, your edit can remain in memory. Use **File → Save** to retry. An external change to only `lastworked` can reload automatically when there are no local edits or running timers. Changes to accumulated or active time require review.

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
- **Time worked today** counts tasks in the open list, including hidden rows. Archiving or deleting a task removes its contribution. Daily amounts live in the local settings.

## Local files and network access

Settings live in `TodoTimerTXT/config.json` under the application data or configuration directory. The app keeps a full copy of each opened list under `TodoTimerTXT/todo_shadows/` to compare changes between launches. These files may contain private task text. An unreadable settings file is backed up before a replacement is written.

Git is optional. In a Git checkout on `main`, startup checks `origin/main` for updates. **Help → Check for Updates** runs the same check. Installation requires confirmation, a clean tracked checkout and a fast-forward.

**Tools → Generate report** sends matching tasks from the configured archive and the open list to OpenAI. This includes descriptions, notes, links, tags, activity dates, status and lifetime time totals. Tasks outside the current view can be included. The date range selects tasks using completion, last work and running session dates. The text files do not store a full time log.

Use the `OPENAI_API_KEY` environment variable or **Tools → OpenAI key**. A saved key takes precedence and is stored in plain text in `config.json`. Save an empty value to clear it. Reports are optional.

## Test

```sh
python -m unittest discover -v
```

Tests use temporary files and mocked network and dialog calls. They do not require a desktop session or an API key.

## License

[Apache License 2.0](LICENSE).
