# TodoTimerTXT repository audit

**12 December 2026 · Base revision `5a89a2c` · [Tracking issue #101](https://github.com/richpsharp/todotxttimer/issues/101)**

I reviewed all six tracked files, including the full task model, Tk application, both test files, README and license. The most consequential bugs were in the file and timer lifecycles. A failed open could redirect the next save into the wrong file. Archiving into the open file could delete completed work. A second window could hide a conflicting edit. All three have regression tests now.

**107 findings across the review. 63 addressed in the cleanup and 44 tracked separately.** The remaining work is grouped into 10 high, 22 medium and 12 lower-impact findings. The changes already made follow it. The entries distinguish verified behavior, possible failure sequences, and choices about what the app should do. The audit covers the base revision and the proposed cleanup. The linked issues carry the current status of follow-up work.

## Dependencies and size

- There are **zero third-party Python packages** to remove. Python 3.10 or newer and Tkinter are sufficient here. The unused application import was `AppConfig` in the window module.
- Git supplies the title timestamp and updates. A startup check can fetch from the configured remote. OpenAI is used only for requested reports via the standard library. System idle detection uses platform calls. Opening files and web links uses the desktop's installed handlers.
- Production Python went from **5,733 to 5,267 lines**, including the new [report module](todo_report.py). The biggest avoidable complexity came from repeated platform definitions, copied diff fields, repeated handlers and documentation restating signatures.
- No new packages, toolchain, services, schema dependencies or generated project scaffolding were added. I retained the existing desktop workflow and license.

## Remaining work

High means a plausible path to lost work, incorrect recorded time or unintended disclosure. Medium covers ordinary workflow errors or significant maintenance costs. Low covers narrower cases and usability. Each row names the relevant code and a concrete next step. Risks based on inspection do not imply that a user's files were affected.

### High

| ID | Where | Evidence and recommended action |
|---|---|---|
| [R01](https://github.com/richpsharp/todotxttimer/issues/102) | `save_todo_file`, `_atomic_write` | A writer can still change the target between the final comparison and replacement, especially during a permission retry. Archive appends have no equivalent version check. Check the exact version at commit time, use a cooperative lock for app instances and keep a recoverable previous copy for other writers. |
| [R02](https://github.com/richpsharp/todotxttimer/issues/103) | `TodoStore.archive_completed` | Caught exceptions now roll back ordinary failures. A process exit between file replacements can still leave both copies. A retry can append duplicates. Record pending moves by stable ID before writing and reconcile on restart. Test by stopping after the first write. |
| [R03](https://github.com/richpsharp/todotxttimer/issues/104) | `confirm_pending_edits`, `reload_external_change` | The task and daily settings still change before confirmation. Discarding a pending adjustment or deletion can leave its daily change behind. Keep daily counters and tasks in the same pending operation and restore both on discard. |
| [R04](https://github.com/richpsharp/todotxttimer/issues/105) | `ConfigStore.save` | Two running windows still overwrite the entire settings file. The second close can discard daily counters, recovery state or a key set in the first. Separate per-list state and detect conflicting settings writes. |
| [R05](https://github.com/richpsharp/todotxttimer/issues/106) | `trigger_idle_timeout` | The first save banks time through detection, while the daily counter stops at last activity. A crash or failed second save before the idle choice commits leaves those numbers inconsistent. Persist the pending decision or initially bank only the undisputed work. |
| [R06](https://github.com/richpsharp/todotxttimer/issues/107) | `TodoStore.load_content`, `running_items` | Imported files can already contain multiple active timers or a completed task with `active`. The app recovers only the first, can hide a completed running task, and refuses to time it. Add a repair prompt that preserves the original timestamps. Quick add now prevents creating this combination. |
| [R07](https://github.com/richpsharp/todotxttimer/issues/108) | `open_file`, `recover_left_running_timer` | Switching from list A to B leaves A's active timer running on disk without monitoring it. The single close timestamp covers only the current list. Prompt to stop or continue on switch and track recovery per file and task. |
| [R08](https://github.com/richpsharp/todotxttimer/issues/109) | `AppConfig.openai_api_key`, `ConfigStore` | A key saved through the UI remains readable in JSON and possibly a recovery backup. The config status link opens that file. An environment variable is now supported. Consider removing persistent key storage or integrating an OS credential store with an explicit migration. |
| [R09](https://github.com/richpsharp/todotxttimer/issues/110) | `TodoFileShadow` | A complete plaintext task list is retained for every opened file, even after the original is moved or deleted. The filename hash conceals only the source path. Offer a way to inspect and clear old copies and choose a retention policy. |
| [R10](https://github.com/richpsharp/todotxttimer/issues/111) | `TodoItem.start_timer`, `stop_timer` | Local wall-clock subtraction miscounts a session across a clock change, daylight-saving transition or timezone move. Negative elapsed time is silently clamped. Use a monotonic clock for live intervals and version persisted timestamps if offset-aware recovery is required. |

### Medium

| ID | Where | Evidence and recommended action |
|---|---|---|
| [R11](https://github.com/richpsharp/todotxttimer/issues/112) | `_atomic_write` | Replacing the pathname can replace a symlink, break a hard-link relationship or change file permissions. Decide on link handling, preserve applicable permissions and test on each supported filesystem. |
| [R12](https://github.com/richpsharp/todotxttimer/issues/113) | `serialize_content`, `parse_todo_line` | Every save rewrites the whole list. Blank lines, extra spaces, original line endings, a UTF-8 BOM and some metadata ordering are lost. Retain raw unchanged lines if the file doubles as a hand-edited document. |
| [R13](https://github.com/richpsharp/todotxttimer/issues/114) | `parse_todo_line`, `parse_duration` | Invalid `active` or `lastworked` blocks the file, while some invalid `tid` or `spent` text is kept literally. `spent:1:90:60` becomes `02:31:00`. Specify a compatibility policy before tightening validation and offer a line-level repair path. |
| [R14](https://github.com/richpsharp/todotxttimer/issues/115) | `worked_today_task_signature` | IDs are unique within one list, but independently authored files may both use `tid:1`. They share a daily key. Namespace counters by list as well as task. |
| [R15](https://github.com/richpsharp/todotxttimer/issues/116) | `migrate_daily_totals` | Legacy counters for two identical descriptions on the same creation date cannot be reliably split. They are left unassigned. An untouched task with no persisted ID also gets a new runtime ID on reload. Provide a one-time recovery view for ambiguous totals. |
| [R16](https://github.com/richpsharp/todotxttimer/issues/117) | `total_worked_today_seconds` | The status total covers only tasks still in the open list. Archiving or deleting tasks lowers it even though the work occurred. Decide whether the product needs an all-day ledger or a clearly labeled list subtotal. |
| [R17](https://github.com/richpsharp/todotxttimer/issues/118) | `ReallocateTimeDialog`, `apply_timer_reallocation` | “All” is measured when the dialog opens. Time spent in the dialog stays on the source. Manual time adjustments also change today's credit independently of the active segment. Define the cutoff and how adjustments follow transferred time. |
| [R18](https://github.com/richpsharp/todotxttimer/issues/119) | `_current_idle_seconds` | Linux and failed Windows idle queries fall back to activity inside this app. Work in another app can look like inactivity. A failed macOS query disables detection instead. Show the actual detection mode and allow disabling automatic idle stops. |
| [R19](https://github.com/richpsharp/todotxttimer/issues/120) | `_tick`, `wait_window` | The periodic checks now avoid interrupting an editor. Long modal sessions and check-ins can still delay idle handling until after the next input. Capture elapsed time independently from when it is safe to prompt. |
| [R20](https://github.com/richpsharp/todotxttimer/issues/121) | `activity_date` in [todo_report.py](todo_report.py) | Last work, completion and one running timestamp cannot reconstruct earlier sessions. A task worked last week and again today may be missing from last week's report. Record dated sessions if reports must account for every period. |
| [R21](https://github.com/richpsharp/todotxttimer/issues/122) | `report_tasks_in_range` | All matching descriptions, notes, links and tags in both files are eligible even when the tree is filtered. The dialog discloses this. Add a local preview with exclusions or redaction before sending private task text. |
| [R22](https://github.com/richpsharp/todotxttimer/issues/123) | `report_tasks_in_range`, `generate_openai_report` | Duplicate records across separate files are counted twice. One malformed archive line can abort the report, and every matching task goes into one request. Add file and line diagnostics, detect duplicate IDs and provide a size estimate or controlled batching. |
| [R23](https://github.com/richpsharp/todotxttimer/issues/124) | `check_for_updates`, `install_update` | Startup still fetches from the configured `origin` on `main`. The update trusts that remote and restarts its code after confirmation. Provide an opt-out, show the remote and commit before installation, and decide whether to distribute reviewed releases. |
| [R24](https://github.com/richpsharp/todotxttimer/issues/125) | `run_git_command`, `install_update` | The title lookup and local install commands still run on the Tk thread. A slow Git command can stall the window until timeout. Process creation alone also cannot confirm a healthy restart. Move slow work off the UI thread and verify startup. |
| [R25](https://github.com/richpsharp/todotxttimer/issues/126) | `ConfigStore.load`, `sync_config_from_state` | Unknown settings are ignored and disappear on the next write. A failed startup open can also clear the remembered path on a later save. Preserve unknown keys and the last successful file separately from the current view. |
| [R26](https://github.com/richpsharp/todotxttimer/issues/127) | `TodoTimerApp` | The controller still has 112 methods spanning widgets, recovery, file conflicts, time accounting and updates. Extract the daily clock and file operations next, with a single operation for changing task and settings state. The tests currently have to bypass window construction. |
| [R27](https://github.com/richpsharp/todotxttimer/issues/128) | `refresh_tree`, `on_project_filter_changed` | Time-based sorting still rebuilds all rows and calls `see` on the selection. Every filter keystroke also sorts, splits tags repeatedly and rebuilds the tree. Reuse rows, debounce typing and preserve the scroll position when the selection has not changed. |
| [R28](https://github.com/richpsharp/todotxttimer/issues/129) | `_atomic_write`, `save_todo_file` | Each mutation may read, serialize and replace full files and wait through ten permission attempts on the UI thread. Network folders can stall interaction. Measure full saves on real large lists and keep retry waits off the UI thread. |
| [R29](https://github.com/richpsharp/todotxttimer/issues/130) | `edit_selected`, `append_note_selected` | Some validation occurs after the dialog closes. A rejected reserved token can cost the user's draft. Validate the proposed serialized task before closing and leave the text selected for correction. |
| [R30](https://github.com/richpsharp/todotxttimer/issues/131) | `check_for_external_todo_changes_if_due` | Declining a reload can prompt again every minute. A pure reorder may report zero added and zero removed lines. A safe reload can also cancel the first archive attempt. Remember the declined version and distinguish reorder, metadata and task changes. |
| [R31](https://github.com/richpsharp/todotxttimer/issues/132) | `TodoStore`, configuration and user-selected paths | “All files” allows unrelated files as task data, including the settings file. Opening a settings file as a list risks a collision between the two writers. Reject app-owned paths and offer a preview for unfamiliar extensions. |
| [R32](https://github.com/richpsharp/todotxttimer/issues/133) | Test automation | No CI configuration was present. The suite now covers file, timer, app and report behavior, but native focus, live sleep/wake, platform idle APIs and restart failures still lack automated cross-platform coverage. Start with unittest on the supported desktop platforms. |

### Lower impact and design choices

| ID | Where | Evidence and recommended action |
|---|---|---|
| [R33](https://github.com/richpsharp/todotxttimer/issues/134) | `format_timestamp`, `stop_timer` | Fractional seconds are dropped from every stop, and saved start times lose fractional precision. Repeated short sessions or a reload can change totals. Pick one rounding boundary and test it. |
| [R34](https://github.com/richpsharp/todotxttimer/issues/135) | `_check_active_without_timer` | With a list open, a minute of activity can force a reminder with only Start or Quit. Start and Escape both focus quick add without starting anything. Offer a dismiss or disable option and label the action accurately. |
| [R35](https://github.com/richpsharp/todotxttimer/issues/136) | `debug_idle_timeout` | A hidden production shortcut simulates inactivity against the real running task and writes it to disk. Restrict it to an explicit debug mode or exercise the path only in tests. |
| [R36](https://github.com/richpsharp/todotxttimer/issues/137) | `QuickNoteDialog`, `TaskDialog` | Notes are appended to descriptions. A word beginning with `+` inside a note is also a tag and can be moved to the end by editing. The note time is when the dialog opened. Decide whether notes need their own syntax. |
| [R37](https://github.com/richpsharp/todotxttimer/issues/138) | `_build_ui`, `format_project_tags` | The shortcut row, labels and columns can exceed the minimum window width. There is no horizontal scrollbar. Only four project tags are displayed and a `+2` overflow count resembles a real tag. Add wrapping, scrolling or a full-text tooltip. |
| [R38](https://github.com/richpsharp/todotxttimer/issues/139) | `activate_modal_dialog` | Grabbing focus after a fixed delay can steal focus or fail silently. An existing input grab is not restored for nested dialogs. Exercise hidden, minimized and multi-monitor windows before changing focus policy. |
| [R39](https://github.com/richpsharp/todotxttimer/issues/140) | `webbrowser.open`, `extract_first_url` | The first-link action can include closing punctuation and shows “Opened” even if the browser returns false. Check the return value and test links inside parentheses. |
| [R40](https://github.com/richpsharp/todotxttimer/issues/141) | `ReportDateDialog`, `generate_report` | A future month-to-date preset can yield an inverted range. The app also demands an archive for a report containing only current tasks. Disable impossible ranges and decide whether an archive should be optional. |
| [R41](https://github.com/richpsharp/todotxttimer/issues/142) | `on_close`, `run_in_background` | Closing while a report is running can discard its result. An open report editor also has no unsaved-draft guard. Offer a warning or a local save option. |
| [R42](https://github.com/richpsharp/todotxttimer/issues/143) | `TodoItem.contexts`, `stop_other_task_timers`, sorting | The contexts property has no repo caller. Switching tasks scans running items repeatedly, and column sorting runs after the base sort. Keep useful tie-breaking explicit and remove redundant work after checking external callers. |
| [R43](https://github.com/richpsharp/todotxttimer/issues/144) | `TodoTimerApp` exception handling | Many handlers still catch all exceptions. Some save errors become a short status message that the next refresh can overwrite. Catch expected errors at the operation boundary and retain actionable failure details. |
| [R44](https://github.com/richpsharp/todotxttimer/issues/145) | `tests/test_external_todo_time_merge.py` | The divergent-time test proves the classifier refuses auto-accept. Its last two string comparisons do not exercise a three-way merge. Replace those comparisons when an actual merge policy exists. |

## Changes made in this pass

The line numbers below refer to **the original revision** for reproducibility. `Core` means [todo_core.py](todo_core.py) and `UI` means [todo_timer.pyw](todo_timer.pyw). “Test” indicates a failing case observed before the fix and a passing regression afterward. “Trace” indicates an inspected code path or cleanup. “Check” indicates a separate measurement, integration run or comparison.

### File safety, conflicts and settings

| ID | Original location | Finding and change | Evidence |
|---|---|---|---|
| F01 | Core 758–770 | A malformed second file changed the save destination before parsing succeeded. Load now commits the path and items only after parsing the whole list. | Test |
| F02 | Core 791–815 | Choosing the open file as its own archive could erase completed tasks. Reject the same underlying file before writing. | Test |
| F03 | UI 2871–2885 | Create could truncate an existing file in the picker, even before archive validation. Existing paths now require Open. | Test |
| F04 | Core 808–815 | Failure writing the active file after the archive append removed tasks from memory and could duplicate them on retry. Restore the list and roll back the append if it remains unchanged. | Test |
| F05 | Core 758–763, UI 4539–4547 | Opening a missing file silently created an empty one, masking a moved or unavailable list. Creation is explicit. Saving a disappeared list asks before recreating it. | Test / Trace |
| F06 | Core 364–384, UI 2314–2325 | A second instance could advance the shared shadow and conceal its edits. Each open window now compares disk content with its own snapshot. | Test |
| F07 | UI 2305–2312, 2340–2378 | Rereading after load or save could accept unseen edits as the baseline. Use the exact loaded or written content, including when accepting a reviewed change. | Test |
| F08 | UI 2346–2348 | The file could change again while the overwrite prompt was open. Recheck the reviewed text before honoring that overwrite. | Trace |
| F09 | UI 2371–2372 | Comparing normalized app text with raw disk text made untouched files with noncanonical spacing appear locally edited. Track the clean serialization separately. | Trace |
| F10 | UI 2998–3003, 4582–4596 | A canceled or failed save could disappear on close, reload or file switch. Guard pending edits with Save, Discard and Cancel choices. | Test |
| F11 | UI 3348–3366 | A canceled quick add left the submitted task in memory and the same draft ready to submit again. Clear it when the addition survives. | Test |
| F12 | UI 2393–2432, 4519–4533 | A read or parsing error could prevent scheduling the next tick, disabling checks and live time updates. Report expected errors and reschedule in a finally block. | Test |
| F13 | UI 2393–2432 | A periodic reload could replace objects under a modal editor. Defer periodic actions during a local grab and avoid polling over pending changes. | Test |
| F14 | Core 679–701, 745–750, 818–840 | Direct config and baseline writes could truncate files. Share the temporary-file replacement helper and retain its filename even if writing fails. | Test / Trace |
| F15 | Core 719–743 | JSON with correct keys but wrong value types could fail at startup. Validate types and sanitize nested daily values when loading. | Test |
| F16 | Core 741–748 | A failed config read fell back to defaults that could immediately overwrite the original. Back up the unreadable bytes first without replacing an earlier backup. | Test |
| F17 | UI 2214–2220, 2991–2996, 4590–4595 | Settings failures were swallowed or shown as successful. Record failure status and ask before closing when the final settings write fails. | Trace |

### Task format and editing

| ID | Original location | Finding and change | Evidence |
|---|---|---|---|
| F18 | Core 758–770, 842–857, 1099 | Duplicate IDs could collide in Tk, target the wrong item, or delete multiple rows. Reject duplicate IDs on load and add. File errors include the line number. | Test |
| F19 | Core 763, UI 3186–3196 | A UTF-8 BOM hid the first line's completion or priority marker. Read list, archive and baseline text with BOM support. | Test |
| F20 | Core 30–56 | Date checks accepted impossible calendar days. Parsing then raised a different error than callers caught. Validate real dates and report invalid dates and timestamps consistently, including during external comparisons. | Test |
| F21 | Core 1059–1086 | A bare `spent:` label vanished from ordinary prose. Keep the label and handle non-decimal numeric characters safely. | Test |
| F22 | Core 1059–1086 | Repeated valid metadata fields silently used the last value. Reject conflicting duplicates before rewriting a line. | Test |
| F23 | Core 1103–1127 | Moving metadata could expose a literal `x`, priority or date as a structural field. Keep a metadata token before ambiguous description prefixes. | Test |
| F24 | Core 901–909 | Invalid edits mutated the original item before validation. Validate a candidate first and restrict edits to fields the editor owns. | Test |
| F25 | Core 901–909, UI 3437–3467 | Notes and edits could turn ordinary text into timer or identity metadata at the next load. Check the serialized description before applying the edit. | Test |
| F26 | Core 874–893, UI 3735–3780 | Priority on completed tasks appeared to change but disappeared after saving. Skip the change and share one handler for the three priority actions. | Test |
| F27 | UI 1117–1157 | The editor accepted a missing item and immediately dereferenced it. It also showed only banked time and gave resize weight to an empty column. Require an item, show elapsed time and size the populated column. | Trace |

### Timing and responsiveness

| ID | Original location | Finding and change | Evidence |
|---|---|---|---|
| F28 | Core 925–929 | Switching timers ignored the supplied stop instant. Resolve both sides of the switch with one timestamp. | Test |
| F29 | Core 925–929 | A missing target stopped the previous timer, and a completed target could start. Validate the target before stopping anything. | Test |
| F30 | Core 842–846 | Pasting an active task into quick add could introduce a second running timer or run a completed task. Reject those additions. | Test |
| F31 | UI 3399–3435 | Checking Completed in Edit left both clocks running, unlike the completion shortcut. Stop and bank both before saving. | Test |
| F32 | UI 3555–3580 | Adjusting a running task converted all prior tracked hours into the active session. Apply adjustments to stored time and shorten the live interval only when needed. | Test |
| F33 | UI 2478–2483 | Two tasks with identical text and creation date shared daily time. Use task IDs, migrate unambiguous legacy keys once, and remove text-based renaming logic. | Test |
| F34 | UI 2434–2449 | Waking after midnight started the new day at wake time. Count the running interval from midnight or the actual start, whichever is later. | Test |
| F35 | UI 1778–1801, 2904–2990 | Startup reset active daily segments to now, even after choosing Continue. Resume from the recorded close or valid segment start. Rebuild tracking on open and clear stale starts for stopped rows. | Test |
| F36 | UI 3044–3058 | Archiving one file purged daily counters for all other files. Remove only the archived task keys. | Test |
| F37 | UI 3686–3733 | Reallocating across midnight put yesterday's hours into today. Conserve the lifetime total and move only the portion credited today. Preserve requested seconds separately from the amount actually transferred and display that amount. | Test |
| F38 | UI 1616–1629 | A value such as `--2` passed the quick-button numeric check and then raised an exception. Parse the integer once and handle invalid text. | Test |
| F39 | UI 4410–4427, 4488–4497 | Idle time could precede a timer's start or include yesterday in today's kept time. Bound the interval by the session and daily boundary. | Test / Trace |
| F40 | UI 2434–2509 | Each row revalidated every daily counter and timestamp. Validate once on config load. The 1,000-task subtotal fell from about 325 ms to about 1 ms in the isolated measurement below. | Check |
| F41 | UI 4065–4130, 4526–4530 | Every running second destroyed and reinserted every row, scrolling back to the selection. Update only the two live time cells for ordinary sorts. Refresh the whole list on date rollover, including when stopped. | Test / Check |
| F42 | UI 3994–4044 | Header sorts compared formatted durations, putting 100 hours before 12. Use numeric seconds, actual timestamps and full tag lists as keys. | Test |
| F43 | UI 2144–2181 | Global shortcuts reached other windows. Clear priority could run while typing, and adjust time had duplicate bindings. Scope actions to the main window or task tree. | Test / Trace |
| F44 | UI 4335–4390, 4519–4533 | The no-timer reminder could interrupt before a list was open. Choosing Quit could continue a tick after Tk was destroyed. Check the loaded list and stop scheduling on close. | Trace |

### Reports, updates and maintenance

| ID | Original location | Finding and change | Evidence |
|---|---|---|---|
| F45 | UI 3089–3158, README | The README described only completed archive tasks. The payload also contained current tasks, notes, links and tags. Disclose the scope in the dialog and docs. Offer a key via `OPENAI_API_KEY` when no key is saved. | Trace / Check |
| F46 | UI 3141–3148, 3316–3318 | Report HTTP ran on the event loop with a 60-second request timeout. Snapshot the task fields before dispatch and present results on the Tk thread. | Check |
| F47 | UI 3160–3177 | Using the same file as archive and current list counted completions twice. Reject that combination for reporting as well as moving tasks. | Test |
| F48 | UI 3246–3269 | A session spanning the entire report range vanished when neither endpoint fell inside. Test overlap and choose the latest in-range day. | Test |
| F49 | UI 3283–3315, 3340–3346 | Lifetime time appeared alongside a date range without qualification. Label it explicitly, serialize the selected task fields as data and instruct the report to avoid period totals. | Check |
| F50 | UI 3319–3338 | Partial output could look final and HTTP errors echoed the entire response body. Reject incomplete results and report the HTTP code. | Test / Trace |
| F51 | UI 1026–1054 | Copy always used the original response, losing edits. Read the visible editor contents when clicked. | Test |
| F52 | UI 799–800, 921–945 | Localized month strings were looked up in an English-only table. Manually entered years above 9999 reached date construction. Use one month table, check the year bounds and emit ISO dates. | Trace |
| F53 | UI 284–311 | Every Git call overrode the repository trust setting and could wait indefinitely for a prompt. Respect the user's Git settings, disable terminal prompts and bound command duration. | Trace |
| F54 | UI 2677–2709, 2780–2784 | A copy inside a parent repository could fetch there, and installation could switch away from another branch. Verify the checkout root and current branch at check and install time. Leave the branch selection alone. | Test / Trace |
| F55 | UI 2693–2704, 2781–2784 | A local branch ahead of the remote was called divergent. Installation fetched again and could install a different revision. Distinguish the ancestry cases and fast-forward only to the checked commit. | Check |
| F56 | UI 2657–2675, 2723–2745 | The background checker invoked Tk from its worker and could restore stale status over a newer action. Use a shared result queue and avoid status changes for silent startup checks. | Trace / Check |
| F57 | UI 2794–2810 | The replacement process started before close state was written. Save first and block updates during pending edits, quick-add drafts and running reports. | Trace |
| F58 | UI 95–264 | Windows and Linux had identical key sequences and labels in every entry. Share one default and keep explicit macOS values. | Check |
| F59 | Core 243–335, 432–493, 538–607 | Diff objects copied text, line numbers and descriptions already held elsewhere. The safe-change path compared the same time fields twice. Keep parsed tasks and perform each necessary comparison once. | Trace / Check |
| F60 | Both modules | Repetitive parameter documentation, an unused import, unused dialog state, redundant text normalization and repeated column names increased maintenance cost. Trim these, keeping the comments that explain behavioral constraints. | Trace |
| F61 | UI 3160–3346 | Report selection, prompt assembly and transport lived inside the desktop controller. Move them to a separately testable module with immutable request data. | Check |
| F62 | Tests and repository root | Default unittest discovery found four tests and skipped two. Group tests under an importable [tests](tests/) package and ignore interpreter caches and a local virtual environment. Leave the pre-existing cache files untouched. | Check |
| F63 | [README](README.md) | Both launch commands named absent files. The example described nonexistent `created` and `started` fields and omitted `tid` and `active`. Correct the commands, syntax, dependencies, settings, update and test instructions. | Trace |

## Verification and limits

- On Windows with Python 3.10.12 and Tk 8.6, **58 tests passed** using `python -B -m unittest discover -v`. The six original cases and their expectations remain. Entries marked Test were reproduced with synthetic data before the corresponding fixes. The tests include [storage](tests/test_storage.py), [format and mutations](tests/test_todo_core.py), [external comparisons](tests/test_external_todo_time_merge.py), [application handlers](tests/test_app.py) and [reporting](tests/test_report.py).
- Separate temporary-file checks exercised real, hidden Tk widgets through add, start, tick, complete, archive, filter, every column sort, priority edits, reload, close and settings readback. A mocked HTTP reply traveled from a worker thread back to the real Tk event loop. No personal tasks, stored keys, live report service or remote update installation were used.
- A generated set of **936** ordinary parse → serialize → parse cases preserved task fields other than runtime ID and line index. Four additional ambiguous prefixes failed before the fix and now have permanent regression coverage. The generated check allowed whitespace and formatting differences.
- All 17 shortcut actions retained their key sequences and labels for the Windows, Linux and macOS platform selections. Actual native keyboard events, idle detection and window focus on macOS and Linux were not exercised.
- The daily-total benchmark used five calls per size with one second of stored credit per task and no running timers. Median times in milliseconds for 100, 500 and 1,000 tasks were **4.63, 82.67, 325.46** before the change and **0.12, 0.54, 1.06** afterward. These numbers isolate the subtotal and exclude rendering and disk I/O.
- Live power failure, file synchronization tools, concurrent processes racing the final write, and an actual updater restart remain unverified. Tests used temporary data and the existing Python environment.
