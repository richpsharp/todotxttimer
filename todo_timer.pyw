from __future__ import annotations

import ctypes
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import partial
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import sqlite3
import subprocess
import sys
import threading
from time import monotonic
import tkinter as tk
from tkinter import font as tkfont
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import urlsplit
import uuid
import webbrowser

from todo_account import Account, AccountClient, AccountError, SignInRequired, SyncPaused
from todo_core import (
    AppConfig,
    ConfigStore,
    MigrationMarkerError,
    TodoFileChange,
    TodoFileShadow,
    TodoFormatError,
    TodoItem,
    TodoStore,
    check_legacy_file,
    compose_task_description,
    extract_first_url,
    format_duration,
    format_timestamp,
    is_date_string,
    normalize_priority,
    normalize_sort_text,
    priority_sort_key,
    parse_timestamp,
    parse_todo_line,
    serialize_todo_line,
    split_task_description_tags,
)
from todo_report import generate_openai_report, report_tasks_in_range
from todo_enrollment import activate_import, join_library, prepare_import, publish_import, review_source
from todo_library import SQLiteStore, mark_converted_list, open_library
from todo_sessions import recorded_time
from todo_sync import RetrySync, TimerBusy, apply_sync, prepare_sync
from todo_upgrade import check_import_source, copy_database, promote_upgrade, stage_upgrade

APP_TITLE = "TodoTimerTXT"
DEFAULT_IDLE_TIMEOUT_MINUTES = 10
DEFAULT_CHECK_IN_INTERVAL_MINUTES = 0
ACTIVE_WITHOUT_TIMER_SECONDS = 60
EXTERNAL_TODO_CHECK_SECONDS = 60
TREE_COLUMN_LABELS = {
    "projects": "+ Tags",
    "done": "✓",
    "priority": "⚑",
    "created": "Created",
    "due": "Due",
    "lastworked": "Last worked",
    "spent": "Total",
    "today": "Today",
    "task": "Task",
}
TREE_COLUMNS = tuple(TREE_COLUMN_LABELS)
TEXT_COLUMNS = tuple(column for column in TREE_COLUMNS if column != "due")
COLUMN_TIPS = {
    "projects": "Project tags. Use +tag in Match to filter.",
    "done": "Completed. Press X to complete or reopen a task.",
    "priority": "Priority, from A to Z.",
    "created": "Date the task was created.",
    "due": "Due date. ! marks overdue tasks. Undated tasks sort last.",
    "lastworked": "Last date worked, or Running for an active timer.",
    "spent": "All time recorded for this task, including the current session.",
    "today": "Time recorded for this task since midnight.",
    "task": "Double-click to start or stop. Right-click for task actions.",
}
TREE_COLUMN_OPTIONS = {
    "projects": (150, "w", False),
    "done": (34, "center", False),
    "priority": (42, "center", False),
    "created": (104, "center", False),
    "due": (116, "center", False),
    "lastworked": (108, "center", False),
    "spent": (104, "center", False),
    "today": (94, "center", False),
    "task": (160, "w", True),
}
TREE_COLUMN_WIDTHS = {
    column: options[0] for column, options in TREE_COLUMN_OPTIONS.items()
}
MIN_TREE_COLUMN_WIDTH = 20
MAX_TREE_COLUMN_WIDTH = 2000
COLUMN_SORT_DIRECTIONS = {"asc", "desc"}
MACOS_CORE_GRAPHICS_PATH = (
    "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
)
MACOS_EVENT_SOURCE_HID_SYSTEM_STATE = 1
MACOS_ANY_INPUT_EVENT_TYPE = 0xFFFFFFFF
_macos_core_graphics: ctypes.CDLL | None = None


@dataclass(frozen=True, slots=True)
class ShortcutSpec:
    keys: tuple[str, ...]
    mac_keys: tuple[str, ...]
    label: str
    mac_label: str


@dataclass(frozen=True, slots=True)
class FilterTerm:
    text: str
    is_excluded: bool
    tag_only: bool


SHORTCUTS = {
    "open_file": ShortcutSpec(
        ("<Control-o>",), ("<Command-o>",),
        "Ctrl+O", "Cmd+O",
    ),
    "save_file": ShortcutSpec(
        ("<Control-s>",), ("<Command-s>",),
        "Ctrl+S", "Cmd+S",
    ),
    "reload_file": ShortcutSpec(
        ("<F5>",), ("<Command-r>", "<F5>"),
        "F5", "Cmd+R",
    ),
    "new_task": ShortcutSpec(
        ("<Control-n>",), ("<Command-n>",),
        "Ctrl+N", "Cmd+N",
    ),
    "find_task": ShortcutSpec(
        ("<Control-f>",), ("<Command-f>",),
        "Ctrl+F", "Cmd+F",
    ),
    "submit_task": ShortcutSpec(
        ("<Control-Return>",), ("<Command-Return>", "<Control-Return>"),
        "Ctrl+Enter", "Cmd+Enter",
    ),
    "edit_task": ShortcutSpec(
        ("<F2>",), ("<Command-e>", "<F2>"),
        "F2", "Cmd+E",
    ),
    "append_note": ShortcutSpec(
        ("<Control-Alt-a>", "<Control-Alt-A>"), ("<Command-Shift-a>", "<Command-Shift-A>"),
        "Ctrl+Alt+A", "Cmd+Shift+A",
    ),
    "toggle_complete": ShortcutSpec(
        ("x",), ("x",),
        "X", "X",
    ),
    "delete_task": ShortcutSpec(
        ("<Delete>",), ("<BackSpace>", "<Delete>"),
        "Del", "Delete",
    ),
    "toggle_timer": ShortcutSpec(
        ("<Control-t>",), ("<Command-t>",),
        "Ctrl+T", "Cmd+T",
    ),
    "adjust_time": ShortcutSpec(
        ("<Control-Alt-t>", "<Control-Alt-T>"), ("<Command-Option-t>", "<Command-Option-T>"),
        "Ctrl+Alt+T", "Cmd+Option+T",
    ),
    "reallocate_time": ShortcutSpec(
        ("<Control-Alt-r>", "<Control-Alt-R>"), ("<Command-Shift-r>", "<Command-Shift-R>"),
        "Ctrl+Alt+R", "Cmd+Shift+R",
    ),
    "increase_priority": ShortcutSpec(
        ("<Alt-Up>",), ("<Command-Up>",),
        "Alt+Up", "Cmd+Up",
    ),
    "decrease_priority": ShortcutSpec(
        ("<Alt-Down>",), ("<Command-Down>",),
        "Alt+Down", "Cmd+Down",
    ),
    "clear_priority": ShortcutSpec(
        ("<Alt-Left>", "<Alt-Right>"), ("<Command-Left>", "<Command-Right>"),
        "Alt+Left / Alt+Right", "Cmd+Left / Cmd+Right",
    ),
    "open_first_link": ShortcutSpec(
        ("<Control-l>",), ("<Command-l>",),
        "Ctrl+L", "Cmd+L",
    ),
    "debug_idle_timeout": ShortcutSpec(
        ("<Control-Alt-Shift-b>", "<Control-Alt-Shift-B>"),
        ("<Command-Option-Shift-b>", "<Command-Option-Shift-B>"),
        "Ctrl+Alt+Shift+B", "Cmd+Option+Shift+B",
    ),
}


def shortcut_sequences(action: str) -> tuple[str, ...]:
    spec = SHORTCUTS[action]
    return spec.mac_keys if sys.platform == "darwin" else spec.keys


def shortcut_label(action: str) -> str:
    spec = SHORTCUTS[action]
    return spec.mac_label if sys.platform == "darwin" else spec.label


def run_git_command(
    repo_path: Path,
    args: list[str],
) -> subprocess.CompletedProcess[str]:
    """Run a bounded Git command with no terminal prompt."""
    repo = repo_path.resolve()
    command = ["git", "-C", str(repo), *args]
    run_options: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "check": False,
        "timeout": 30,
        "env": {**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform.startswith("win"):
        run_options["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(command, **run_options)
    except FileNotFoundError as exc:
        raise RuntimeError("Git is not installed or is not on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Git timed out after 30 seconds.") from exc
    except OSError as exc:
        raise RuntimeError(f"Could not run Git. {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        command_text = "git " + " ".join(args)
        message = f"{command_text} failed."
        if detail:
            message = f"{message}\n\n{detail}"
        raise RuntimeError(message)
    return result


def app_window_title(repo_path: Path) -> str:
    """Use the local time of the latest commit when Git is available."""
    try:
        result = run_git_command(repo_path, ["log", "-1", "--format=%ct"])
    except RuntimeError:
        return f"{APP_TITLE} version: unavailable"
    timestamp = result.stdout.strip()
    if not timestamp.isdigit():
        return f"{APP_TITLE} version: unavailable"
    try:
        version = datetime.fromtimestamp(int(timestamp)).strftime("%Y%m%d%H%M%S")
    except (OSError, OverflowError, ValueError):
        return f"{APP_TITLE} version: unavailable"
    return f"{APP_TITLE} version: {version}"


@dataclass(slots=True)
class IdleTimerEvent:
    item_id: str
    description: str
    detected_at: datetime
    last_activity_at: datetime
    running_seconds_at_last_activity: int


class ToolTip:
    def __init__(self, widget: tk.Widget, text: str = "") -> None:
        self.widget = widget
        self.text = text
        self.tip_window: tk.Toplevel | None = None
        widget.bind("<Enter>", self.show)
        widget.bind("<Leave>", self.hide)
        widget.bind("<ButtonPress>", self.hide)

    def set_text(self, text: str) -> None:
        self.text = text
        if self.tip_window is not None:
            label = self.tip_window.winfo_children()[0]
            if isinstance(label, ttk.Label):
                label.configure(text=text)

    def show(self, event: tk.Event[tk.Widget]) -> None:
        if self.tip_window is not None or not self.text:
            return
        self.tip_window = tk.Toplevel(self.widget)
        self.tip_window.wm_overrideredirect(True)
        self.tip_window.wm_geometry(f"+{event.x_root + 12}+{event.y_root + 10}")
        ttk.Label(
            self.tip_window,
            text=self.text,
            padding=(6, 4),
            relief="solid",
            borderwidth=1,
            wraplength=720,
        ).pack()

    def hide(self, event: tk.Event[tk.Widget] | None = None) -> None:
        if self.tip_window is None:
            return
        self.tip_window.destroy()
        self.tip_window = None


@dataclass(frozen=True, slots=True)
class UpdateSource:
    repository: str
    branch: str

    @classmethod
    def parse(cls, repository: str, branch: str) -> UpdateSource:
        """Validate settings before using them as Git arguments or saving them.

        Args:
            repository: Git remote name, GitHub owner/repo or GitHub HTTPS URL.
            branch: Short branch name, possibly containing slashes.

        Raises:
            ValueError: If either input is not a supported literal name.
        """
        repository = repository.strip()
        if "/" in repository:
            repository = repository.removeprefix("https://github.com/").removesuffix("/")
            repository = repository.removesuffix(".git")
            valid = re.fullmatch(r"\w[\w-]*/\w[\w.-]*", repository, re.ASCII)
        else:
            valid = re.fullmatch(r"\w[\w.-]*", repository, re.ASCII)
        if not valid or ".." in repository or repository.endswith((".", ".lock")):
            raise ValueError("Enter a Git remote name or a GitHub owner/repository.")
        branch = branch.strip()
        if (
            not re.fullmatch(r"\w[\w./-]*", branch)
            or branch == "HEAD"
            or branch.startswith("refs/")
            or ".." in branch
            or any(not part or part.startswith(".") or part.endswith((".", ".lock"))
                   for part in branch.split("/"))
        ):
            raise ValueError("Enter a branch name such as main or feature/example.")
        return cls(repository, branch)

    @property
    def local_branch(self) -> str:
        # Never fast-forward origin's main to a fork's main.
        if self.repository == "origin":
            return self.branch
        kind = "github" if "/" in self.repository else "remote"
        return f"updates/{kind}/{self.repository}/{self.branch}"


@dataclass(frozen=True, slots=True)
class UpdateCheckResult:
    source: UpdateSource
    repository_label: str
    current_branch: str
    local_revision: str
    revision: str


def center_dialog_on_master(dialog: tk.Toplevel, master: tk.Misc) -> None:
    dialog.update_idletasks()
    master.update_idletasks()

    dialog_width = dialog.winfo_width()
    dialog_height = dialog.winfo_height()
    master_width = master.winfo_width()
    master_height = master.winfo_height()

    screen_x = dialog.winfo_vrootx()
    screen_y = dialog.winfo_vrooty()
    screen_width = dialog.winfo_vrootwidth() or dialog.winfo_screenwidth()
    screen_height = dialog.winfo_vrootheight() or dialog.winfo_screenheight()

    if master_width > 1 and master_height > 1:
        x = master.winfo_rootx() + (master_width - dialog_width) // 2
        y = master.winfo_rooty() + (master_height - dialog_height) // 2
    else:
        x = screen_x + (screen_width - dialog_width) // 2
        y = screen_y + (screen_height - dialog_height) // 2

    max_x = screen_x + max(0, screen_width - dialog_width)
    max_y = screen_y + max(0, screen_height - dialog_height)
    x = min(max(x, screen_x), max_x)
    y = min(max(y, screen_y), max_y)

    dialog.geometry(f"+{x}+{y}")


def activate_modal_dialog(
    dialog: tk.Toplevel,
    master: tk.Misc,
    *,
    focus_widget: tk.Widget | None = None,
    min_width: int | None = None,
) -> None:
    """Defer the local grab until the window maps to avoid hanging startup."""
    master_window = master.winfo_toplevel()
    try:
        master_window.deiconify()
        master_window.lift()
        master_window.update_idletasks()
    except tk.TclError:
        pass

    dialog.update_idletasks()
    center_dialog_on_master(dialog, master_window)
    dialog.minsize(
        max(min_width or 0, dialog.winfo_width()),
        dialog.winfo_height(),
    )

    try:
        dialog.attributes("-topmost", True)
    except tk.TclError:
        pass

    def clear_topmost() -> None:
        try:
            if dialog.winfo_exists():
                dialog.attributes("-topmost", False)
        except tk.TclError:
            pass

    def focus_and_grab() -> None:
        try:
            if not dialog.winfo_exists():
                return
            master_window.deiconify()
            master_window.lift()
            dialog.deiconify()
            dialog.lift()
            (focus_widget or dialog).focus_force()
            dialog.grab_set()
        except tk.TclError:
            clear_topmost()
            return
        dialog.after(250, clear_topmost)

    dialog.deiconify()
    dialog.lift()
    dialog.after(50, focus_and_grab)


def close_modal_dialog(dialog: tk.Toplevel) -> None:
    try:
        dialog.grab_release()
    except tk.TclError:
        pass
    dialog.destroy()


class UpdateSourceDialog(tk.Toplevel):
    """Edit the update channel without changing the checkout."""

    def __init__(self, master: tk.Misc, config: AppConfig):
        super().__init__(master)
        self.title("Update Source")
        self.transient(master)
        self.resizable(False, False)
        self.result: UpdateSource | None = None
        self.repository = tk.StringVar(self, config.update_repository)
        self.branch = tk.StringVar(self, config.update_branch)
        self.startup = tk.BooleanVar(self, config.check_updates_on_startup)

        body = ttk.Frame(self, padding=14)
        body.grid()
        ttk.Label(body, text="Repository (remote name or GitHub owner/repo)").grid(
            sticky="w"
        )
        repository = ttk.Entry(body, textvariable=self.repository, width=46)
        repository.grid(sticky="ew", pady=(3, 10))
        ttk.Label(body, text="Branch").grid(sticky="w")
        ttk.Combobox(
            body, textvariable=self.branch, values=("main", "multiuser"),
        ).grid(sticky="ew", pady=(3, 10))
        ttk.Checkbutton(
            body, text="Check for updates on startup", variable=self.startup,
        ).grid(sticky="w")
        buttons = ttk.Frame(body)
        buttons.grid(sticky="ew", pady=(14, 0))
        ttk.Button(buttons, text="Defaults", command=self._defaults).pack(side="left")
        ttk.Button(buttons, text="Save & Check", command=self._save).pack(side="right")
        ttk.Button(
            buttons, text="Cancel", command=lambda: close_modal_dialog(self)
        ).pack(side="right", padx=8)
        self.bind("<Return>", lambda _: self._save())
        self.bind("<Escape>", lambda _: close_modal_dialog(self))
        activate_modal_dialog(self, master, focus_widget=repository)

    def _defaults(self) -> None:
        defaults = AppConfig()
        self.repository.set(defaults.update_repository)
        self.branch.set(defaults.update_branch)
        self.startup.set(defaults.check_updates_on_startup)

    def _save(self) -> None:
        try:
            self.result = UpdateSource.parse(self.repository.get(), self.branch.get())
        except ValueError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self)
            return
        close_modal_dialog(self)


class LibraryStartDialog(tk.Toplevel):
    """Choose a source before opening any old text or deciding a timer."""

    def __init__(self, master: tk.Misc, heading: str, detail: str, choices: list[tuple[str, str]]):
        """Present only actions which are safe for the current startup state.

        Args:
            master: Main desktop window, after it has mapped.
            heading: Reason to choose a list.
            detail: What happens to existing files or unconfirmed work.
            choices: Ordered (action, button label) pairs. Closing selects none.
        """
        super().__init__(master)
        self.title("Your task list")
        self.transient(master)
        self.resizable(False, False)
        self.result = None
        body = ttk.Frame(self, padding=18)
        body.grid()
        ttk.Label(body, text=heading, wraplength=430, font="TkHeadingFont").grid(sticky="w")
        ttk.Label(body, text=detail, wraplength=430, justify="left").grid(sticky="w", pady=(8, 12))
        for action, label in choices:
            ttk.Button(body, text=label, command=partial(self.finish, action)).grid(sticky="ew", pady=3)
        self.bind("<Escape>", lambda _: close_modal_dialog(self))
        self.protocol("WM_DELETE_WINDOW", lambda: close_modal_dialog(self))
        activate_modal_dialog(self, master)

    def finish(self, action: str) -> None:
        self.result = action
        close_modal_dialog(self)


class UpgradeListDialog(tk.Toplevel):
    """Offer a local upgrade without requiring a filename or storage choice."""

    def __init__(self, master: tk.Misc, store: TodoStore, archive: str, *,
                 preview_archive: TodoStore | None = None):
        super().__init__(master)
        self.title("Upgrade your task list")
        self.transient(master)
        self.resizable(False, False)
        self.result = None
        body = ttk.Frame(self, padding=18)
        body.grid()
        count = len(store.items)
        summary = f"{store.path.name} ({count} {'task' if count == 1 else 'tasks'})"
        if archive:
            summary += f" and {Path(archive).name}"
        if preview_archive is not None:
            seconds = sum(item.time_spent_seconds for item in store.items)
            seconds += sum(item.time_spent_seconds for item in preview_archive.items)
            summary += f"\n{len(preview_archive.items)} archived, {format_duration(seconds)} banked"
        ttk.Label(body, text=summary, wraplength=440, font="TkHeadingFont").grid(sticky="w")
        ttk.Label(
            body, wraplength=440, justify="left",
            text="Keep your tasks, archive and timer history together in one list. "
                 "TodoTimerTXT will back up your files and check the copied tasks, "
                 "notes and recorded time before switching.",
        ).grid(sticky="w", pady=(10, 8))
        ttk.Label(
            body, wraplength=440, justify="left",
            text="Your live list stays on this computer. The original files stay "
                 "unchanged. Updated apps will no longer edit the old list.",
        ).grid(sticky="w")
        ttk.Label(
            body, wraplength=440, justify="left",
            text=f"Automatic backups will go beside {store.path.name}. Anyone who can "
                 "read that folder can see your tasks, archive and timer history.",
        ).grid(sticky="w", pady=(8, 0))
        ttk.Label(
            body, wraplength=440, justify="left",
            text="Backups do not sync edits. If you work on another computer or "
                 "in a text editor, keep using text files.",
        ).grid(sticky="w", pady=(8, 16))
        buttons = ttk.Frame(body)
        buttons.grid(sticky="e")
        keep = ttk.Button(buttons, text="Not now, use text files" if preview_archive is not None
                          else "Keep using text files", command=lambda: self.finish("keep"))
        keep.pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Upgrade now", command=lambda: self.finish("upgrade")).pack(side="left")
        self.protocol("WM_DELETE_WINDOW", lambda: close_modal_dialog(self))
        self.bind("<Escape>", lambda _: close_modal_dialog(self))
        activate_modal_dialog(self, master, focus_widget=keep)

    def finish(self, choice: str) -> None:
        self.result = choice
        close_modal_dialog(self)


class IdleTimerDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, event: IdleTimerEvent):
        super().__init__(master)
        self.title("Timer stopped after inactivity")
        self.resizable(False, False)
        self.transient(master)
        self.result = "discard_idle"
        self.event = event
        self.idle_time_var = tk.StringVar()
        self._idle_update_id: str | None = None

        body = ttk.Frame(self, padding=14)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)

        ttk.Label(
            body,
            text=(
                "The timer stopped because no keyboard or mouse activity was "
                "detected."
            ),
            wraplength=520,
        ).grid(row=0, column=0, sticky="w", pady=(0, 10))
        ttk.Label(
            body,
            text=f"Task: {event.description}",
            wraplength=520,
        ).grid(row=1, column=0, sticky="w", pady=(0, 6))
        ttk.Label(
            body,
            textvariable=self.idle_time_var,
        ).grid(row=2, column=0, sticky="w", pady=(0, 6))
        ttk.Label(
            body,
            text=(
                "Discard idle time stops at your last activity. "
                "Discard & restart starts a fresh timer now. "
                "Keep time treats the idle period as work."
            ),
            wraplength=520,
        ).grid(row=3, column=0, sticky="w", pady=(0, 12))

        button_row = ttk.Frame(body)
        button_row.grid(row=4, column=0, sticky="e")
        ttk.Button(
            button_row,
            text="Keep Time & Continue",
            command=lambda: self._finish("keep_time"),
        ).pack(side="right")
        ttk.Button(
            button_row,
            text="Discard Idle Time",
            command=lambda: self._finish("discard_idle"),
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            button_row,
            text="Discard & Restart",
            command=lambda: self._finish("discard_idle_restart"),
        ).pack(side="right", padx=(0, 8))

        self.protocol("WM_DELETE_WINDOW", lambda: self._finish("discard_idle"))
        self.bind("<Escape>", lambda event_: self._finish("discard_idle"))
        self._update_idle_time()
        activate_modal_dialog(self, master)

    def _current_idle_seconds(self) -> int:
        return max(
            0,
            int((datetime.now() - self.event.last_activity_at).total_seconds()),
        )

    def _update_idle_time(self) -> None:
        self.idle_time_var.set(
            "Idle time: "
            f"{format_duration(self._current_idle_seconds())} "
            f"since {self.event.last_activity_at:%Y-%m-%d %H:%M:%S}"
        )
        self._idle_update_id = self.after(1000, self._update_idle_time)

    def _finish(self, result: str) -> None:
        self.result = result
        if self._idle_update_id is not None:
            self.after_cancel(self._idle_update_id)
        close_modal_dialog(self)


class ActiveWithoutTimerDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc):
        super().__init__(master)
        self.title("No timer running")
        self.resizable(False, False)
        self.transient(master)
        self.result = "start_timer"

        body = ttk.Frame(self, padding=14)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)

        ttk.Label(
            body,
            text=(
                "You've been working for a minute, but you don't have a "
                "project or timer going. Do you want to make one now or quit "
                "TodoTimerTXT?"
            ),
            wraplength=520,
        ).grid(row=0, column=0, sticky="w", pady=(0, 12))

        button_row = ttk.Frame(body)
        button_row.grid(row=1, column=0, sticky="e")
        ttk.Button(
            button_row,
            text="Quit TodoTimerTXT",
            command=lambda: self._finish("quit"),
        ).pack(side="right")
        ttk.Button(
            button_row,
            text="Start a Timer",
            command=lambda: self._finish("start_timer"),
        ).pack(side="right", padx=(0, 8))

        self.protocol("WM_DELETE_WINDOW", lambda: self._finish("start_timer"))
        self.bind("<Escape>", lambda event_: self._finish("start_timer"))
        activate_modal_dialog(self, master)

    def _finish(self, result: str) -> None:
        self.result = result
        close_modal_dialog(self)


class RunningTaskCheckInDialog(tk.Toplevel):
    def __init__(
        self,
        master: tk.Misc,
        item: TodoItem,
        elapsed_seconds: int,
    ):
        super().__init__(master)
        self.title("Task check-in")
        self.resizable(False, False)
        self.transient(master)
        self.result = "keep"

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Still working on this task?").pack(anchor="w")
        ttk.Label(
            body, text=item.description, wraplength=460, style="Title.TLabel"
        ).pack(anchor="w", pady=(8, 2))
        ttk.Label(
            body, text=f"Current session   {format_duration(elapsed_seconds)}", style="Muted.TLabel"
        ).pack(anchor="w")
        buttons = ttk.Frame(body)
        buttons.pack(anchor="e", pady=(16, 0))
        keep = ttk.Button(buttons, text="Keep timing", command=lambda: self.finish("keep"))
        keep.pack(side="left")
        ttk.Button(buttons, text="Stop timer", command=lambda: self.finish("stop")).pack(
            side="left", padx=8
        )
        ttk.Button(buttons, text="Reallocate time…", command=lambda: self.finish("move")).pack(
            side="left"
        )
        self.protocol("WM_DELETE_WINDOW", lambda: self.finish("keep"))
        self.bind("<Escape>", lambda event: self.finish("keep"))
        keep.bind("<Return>", lambda event: self.finish("keep"))
        activate_modal_dialog(self, master, focus_widget=keep)

    def finish(self, response: str) -> None:
        self.result = response
        close_modal_dialog(self)


class RunningTimerRecoveryDialog(tk.Toplevel):
    def __init__(
        self,
        master: tk.Misc,
        item: TodoItem,
        closed_at: datetime,
        opened_at: datetime,
    ):
        super().__init__(master)
        self.title("Timer left running")
        self.resizable(False, False)
        self.transient(master)
        self.result = "continue"

        closed_seconds = max(0, int((opened_at - closed_at).total_seconds()))

        body = ttk.Frame(self, padding=14)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)

        ttk.Label(
            body,
            text=(
                "The timer was left running on this task while the app was "
                "closed."
            ),
            wraplength=540,
        ).grid(row=0, column=0, sticky="w", pady=(0, 10))
        ttk.Label(
            body,
            text=f"Task: {item.description}",
            wraplength=540,
        ).grid(row=1, column=0, sticky="w", pady=(0, 6))
        ttk.Label(
            body,
            text=f"App closed at: {closed_at:%Y-%m-%d %H:%M:%S}",
        ).grid(row=2, column=0, sticky="w", pady=(0, 4))
        ttk.Label(
            body,
            text=f"Time closed: {format_duration(closed_seconds)}",
        ).grid(row=3, column=0, sticky="w", pady=(0, 12))

        button_row = ttk.Frame(body)
        button_row.grid(row=4, column=0, sticky="e")
        ttk.Button(
            button_row,
            text="Continue timer",
            command=lambda: self._finish("continue"),
        ).pack(side="right")
        ttk.Button(
            button_row,
            text="Stop at app close",
            command=lambda: self._finish("stop_at_close"),
        ).pack(side="right", padx=(0, 8))

        self.protocol("WM_DELETE_WINDOW", lambda: self._finish("continue"))
        self.bind("<Escape>", lambda event_: self._finish("continue"))
        activate_modal_dialog(self, master)

    def _finish(self, result: str) -> None:
        self.result = result
        close_modal_dialog(self)


class ReportDateDialog(tk.Toplevel):
    MONTHS = [
        ("January", 1),
        ("February", 2),
        ("March", 3),
        ("April", 4),
        ("May", 5),
        ("June", 6),
        ("July", 7),
        ("August", 8),
        ("September", 9),
        ("October", 10),
        ("November", 11),
        ("December", 12),
    ]

    def __init__(self, master: tk.Misc):
        super().__init__(master)
        self.title("Generate report")
        self.resizable(False, False)
        self.transient(master)
        self.result: tuple[str, str] | None = None

        today = date.today()
        self.today = today
        self.start_var = tk.StringVar()
        self.end_var = tk.StringVar()
        self.month_var = tk.StringVar(value=self.MONTHS[today.month - 1][0])
        self.year_var = tk.IntVar(value=today.year)

        body = ttk.Frame(self, padding=14)
        body.grid(sticky="nsew")
        body.columnconfigure(1, weight=1)

        preset_frame = ttk.LabelFrame(body, text="Quick ranges", padding=10)
        preset_frame.grid(
            row=0,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(0, 12),
        )
        ttk.Button(
            preset_frame,
            text="Current month to date",
            command=self.apply_current_month,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(
            preset_frame,
            text="Last month",
            command=self.apply_last_month,
        ).grid(row=0, column=1, sticky="ew")

        month_frame = ttk.LabelFrame(body, text="Pick a month", padding=10)
        month_frame.grid(
            row=1,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(0, 12),
        )
        ttk.Label(month_frame, text="Month").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.month_combo = ttk.Combobox(
            month_frame,
            textvariable=self.month_var,
            values=[month for month, _ in self.MONTHS],
            width=14,
            state="readonly",
        )
        self.month_combo.grid(row=0, column=1, sticky="w", padx=(0, 12))
        ttk.Label(month_frame, text="Year").grid(
            row=0, column=2, sticky="w", padx=(0, 8)
        )
        ttk.Spinbox(
            month_frame,
            textvariable=self.year_var,
            from_=1970,
            to=9999,
            width=7,
        ).grid(row=0, column=3, sticky="w")
        ttk.Button(
            month_frame,
            text="Use full month",
            command=self.apply_selected_month,
        ).grid(row=1, column=1, sticky="ew", pady=(10, 0), padx=(0, 8))
        ttk.Button(
            month_frame,
            text="Use month to date",
            command=self.apply_selected_month_to_date,
        ).grid(row=1, column=2, columnspan=2, sticky="ew", pady=(10, 0))

        ttk.Label(body, text="Start date").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        ttk.Entry(body, textvariable=self.start_var, width=18).grid(
            row=2, column=1, sticky="w", pady=(0, 8)
        )
        ttk.Label(body, text="End date").grid(
            row=3, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        ttk.Entry(body, textvariable=self.end_var, width=18).grid(
            row=3, column=1, sticky="w", pady=(0, 8)
        )
        ttk.Label(
            body,
            text=(
                "Use YYYY-MM-DD. Generate sends matching tasks from the archive "
                "and the open list to OpenAI, including notes, links, tags, "
                "activity dates and lifetime time totals."
            ),
            wraplength=370,
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(0, 10))

        button_row = ttk.Frame(body)
        button_row.grid(row=5, column=0, columnspan=2, sticky="e")
        ttk.Button(
            button_row,
            text="Cancel",
            command=lambda: close_modal_dialog(self),
        ).pack(side="right")
        ttk.Button(button_row, text="Generate", command=self._on_generate).pack(
            side="right", padx=(0, 8)
        )

        self.bind("<Escape>", lambda event: close_modal_dialog(self))
        self.bind("<Return>", lambda event: self._on_generate())
        self.apply_current_month()
        activate_modal_dialog(self, master)

    def apply_current_month(self) -> None:
        self.set_range(date(self.today.year, self.today.month, 1), self.today)

    def apply_last_month(self) -> None:
        year = self.today.year
        month = self.today.month - 1
        if month == 0:
            year -= 1
            month = 12
        self.set_month_range(year, month)

    def apply_selected_month(self) -> None:
        year, month = self.selected_year_month()
        if year is None or month is None:
            return
        self.set_month_range(year, month)

    def apply_selected_month_to_date(self) -> None:
        year, month = self.selected_year_month()
        if year is None or month is None:
            return
        start = date(year, month, 1)
        self.set_range(start, self.today)

    def selected_year_month(self) -> tuple[int | None, int | None]:
        month_lookup = dict(self.MONTHS)
        month = month_lookup.get(self.month_var.get())
        try:
            year = int(self.year_var.get())
        except (TypeError, tk.TclError, ValueError):
            year = None
        if month is None or year is None or not 1 <= year <= 9999:
            messagebox.showerror(
                APP_TITLE,
                "Choose a valid month and year.",
                parent=self,
            )
            return None, None
        return year, month

    def set_month_range(self, year: int, month: int) -> None:
        self.month_var.set(self.MONTHS[month - 1][0])
        self.year_var.set(year)
        self.set_range(date(year, month, 1), self.last_day_of_month(year, month))

    def set_range(self, start_date: date, end_date: date) -> None:
        self.start_var.set(start_date.isoformat())
        self.end_var.set(end_date.isoformat())

    @staticmethod
    def last_day_of_month(year: int, month: int) -> date:
        if month == 12:
            return date(year, 12, 31)
        return date(year, month + 1, 1) - timedelta(days=1)

    def _on_generate(self) -> None:
        start_date = self.start_var.get().strip()
        end_date = self.end_var.get().strip()
        if not is_date_string(start_date) or not is_date_string(end_date):
            messagebox.showerror(
                APP_TITLE,
                "Start and end dates must use YYYY-MM-DD.",
                parent=self,
            )
            return
        if start_date > end_date:
            messagebox.showerror(
                APP_TITLE,
                "Start date must be before or equal to end date.",
                parent=self,
            )
            return
        self.result = (start_date, end_date)
        close_modal_dialog(self)


class SyncReviewDialog(tk.Toplevel):
    """Present one durable conflict. Dismissing this window changes nothing."""

    def __init__(self, master: tk.Misc, record: sqlite3.Row, count: int):
        """Show both task versions or a read-only record of work not credited.

        Args:
            master: Desktop parent for the modal.
            record: Review kind and JSON detail joined to the current task.
            count: Number of outstanding decisions, including this one.
        """
        super().__init__(master)
        self.title(f"Review sync changes ({count} remaining)")
        self.transient(master)
        self.result = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        kind, detail = record["kind"], json.loads(record["detail"])
        current = record["description"]
        editable = kind == "description" and not record["deleted"]
        if editable:
            heading = "Edit the combined description"
            content = detail["local"] + "\n" + detail["remote"]
            if current not in (detail["local"], detail["remote"]):
                content += "\n" + current
        elif kind == "interval":
            heading = "Overlapping work or different stops"
            intervals = []
            for key, label in (("local", "Set aside on this computer"), ("remote", "Counted")):
                row = detail[key]
                start = recorded_time(row["started_at"], row["start_offset"])
                end = recorded_time(row["ended_at"], row["end_offset"])
                intervals.append(f"{label} ({row['device_id'][:8]})\n{start} to {end}\n"
                                 f"{format_duration(row['ended_at'] - row['started_at'])}")
            content = "\n\n".join(intervals)
        elif kind == "adjustment":
            heading = "Time correction set aside to prevent a negative balance"
            content = f"{detail['day']}   {detail['seconds']:+d} seconds\n{detail['reason']}"
        elif record["deleted"]:
            heading = "Task deleted. These changes were kept for review."
            if "started_at" in detail:
                start = recorded_time(detail["started_at"], detail["start_offset"])
                end = recorded_time(detail["ended_at"], detail["end_offset"])
                content = f"Work: {start} to {end}\nDuration: {format_duration(detail['ended_at'] - detail['started_at'])}"
            elif "seconds" in detail:
                content = f"{detail['day']}   {detail['seconds']:+d} seconds\n{detail['reason']}"
            elif "description" in detail:
                content = detail["description"] + "\n\n" + "\n".join(
                    f"{key.replace('_', ' ').title()}: {detail[key]}"
                    for key in ("priority", "creation_date", "completion_date", "due_date", "last_worked_at")
                    if detail[key] is not None)
            else:
                content = f"This computer: {detail['local']}\nOther computer: {detail['remote']}"
        else:
            heading = f"Competing {kind.replace('_', ' ')} changes"
            content = (f"Previous revision ({detail['device']}): {detail['remote'] or 'None'}\n"
                       f"This computer: {detail['local'] or 'None'}\nCurrent: {record[kind] or 'None'}")
        ttk.Label(self, text=heading, style="Strong.TLabel", wraplength=510).grid(
            row=0, column=0, sticky="w", padx=14, pady=(14, 4))
        ttk.Label(self, text=f"{record['tid']}: {current[:130]}", wraplength=510).grid(
            row=1, column=0, sticky="w", padx=14, pady=(0, 8))
        self.text = tk.Text(self, width=64, height=10, wrap="word", undo=True, padx=6, pady=6)
        self.text.grid(row=2, column=0, sticky="nsew", padx=(14, 0))
        scroll = ttk.Scrollbar(self, command=self.text.yview)
        scroll.grid(row=2, column=1, sticky="ns", padx=(0, 14))
        self.text.configure(yscrollcommand=scroll.set)
        self.text.insert("1.0", content)
        if not editable:
            self.text.configure(state="disabled")
        buttons = ttk.Frame(self)
        buttons.grid(row=3, column=0, sticky="e", padx=14, pady=14)
        later = ttk.Button(buttons, text="Later", command=lambda: close_modal_dialog(self))
        later.pack(side="left", padx=8)

        def accept():
            self.result = self.text.get("1.0", "end-1c").strip() if editable else ""
            if editable:
                try:
                    if not self.result:
                        raise TodoFormatError("Enter a task description.")
                    TodoItem(task_id=record["tid"], description=self.result).validate_description()
                except TodoFormatError as exc:
                    messagebox.showerror(APP_TITLE, str(exc), parent=self)
                    self.result = None
                    return
            close_modal_dialog(self)

        ttk.Button(buttons, text="Save description" if editable else "Mark reviewed", command=accept).pack(side="left")
        self.bind("<Escape>", lambda _: close_modal_dialog(self))
        self.bind("<Control-Return>", lambda _: accept())
        activate_modal_dialog(self, master, focus_widget=self.text if editable else later)


class SyncAccountDialog(tk.Toplevel):
    """Collect one pilot account action. The app runs it after releasing the grab."""

    def __init__(self, master: tk.Misc, client: AccountClient, account: Account | None):
        super().__init__(master)
        self.title("Sync account")
        self.transient(master)
        self.resizable(False, False)
        self.action = None
        body = ttk.Frame(self, padding=16)
        body.grid()
        body.columnconfigure(1, weight=1)
        buttons = ttk.Frame(body)
        buttons.grid(row=4, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="Close", command=lambda: close_modal_dialog(self)).pack(side="right")

        def submit():
            if account is None:
                if not email.get().strip() or not password.get():
                    (email if not email.get().strip() else password).focus_set()
                    messagebox.showwarning(APP_TITLE, "Enter your email and password.", parent=self)
                    return
                self.action = partial(client.sign_in, email.get().strip(), password.get())
            elif account.status == "activation_required":
                if not code.get().strip():
                    code.focus_set()
                    messagebox.showwarning(APP_TITLE, "Enter your activation code.", parent=self)
                    return
                self.action = partial(client.check_access, account, code.get().strip())
            elif account.status == "verify_email":
                self.action = partial(client.send_verification, account)
            else:
                self.action = partial(client.check_access, account)
            close_modal_dialog(self)

        if account is None:
            ttk.Label(body, text="Email").grid(row=0, column=0, sticky="w", padx=(0, 10))
            email = ttk.Entry(body, width=36)
            email.grid(row=0, column=1, sticky="ew")
            ttk.Label(body, text="Password").grid(row=1, column=0, sticky="w", pady=6)
            password = ttk.Entry(body, show="*", exportselection=False)
            password.grid(row=1, column=1, sticky="ew")
            label, focus = "Sign in", email
        else:
            ttk.Label(body, text=account.email, wraplength=380, style="Strong.TLabel").grid(
                row=0, columnspan=2, sticky="w",
            )
            message = {
                "active": "Account active. Sync is available.",
                "suspended": "Access suspended. Contact your administrator.",
                "verify_email": "Verify your email, then sign in again.",
                "activation_required": "Activation code",
            }[account.status]
            ttk.Label(body, text=message).grid(row=1, columnspan=2, sticky="w", pady=6)
            label, focus = "Check access", None
            if account.status == "activation_required":
                code = ttk.Entry(body, width=42, show="*", exportselection=False)
                code.grid(row=2, columnspan=2, sticky="ew")
                label, focus = "Activate", code
            elif account.status == "verify_email":
                label = "Send verification link"

            def sign_out():
                self.action = "sign_out"
                close_modal_dialog(self)

            ttk.Button(buttons, text="Sign out", command=sign_out).pack(side="left")

        submit_button = ttk.Button(buttons, text=label, command=submit)
        submit_button.pack(side="right", padx=8)
        self.bind("<Escape>", lambda _: close_modal_dialog(self))
        self.bind("<Return>", lambda _: submit())
        activate_modal_dialog(self, master, focus_widget=focus or submit_button)


class OpenAIKeyDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, current_key: str):
        super().__init__(master)
        self.title("OpenAI key")
        self.resizable(True, False)
        self.transient(master)
        self.result: str | None = None
        self.key_var = tk.StringVar(value=current_key)

        body = ttk.Frame(self, padding=14)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)

        ttk.Label(
            body,
            text=(
                "Saved keys are plain text in config.json. "
                "Leave blank to use OPENAI_API_KEY."
            ),
        ).grid(
            row=0, column=0, sticky="w", pady=(0, 6)
        )
        entry = ttk.Entry(body, textvariable=self.key_var, width=72, show="*")
        entry.grid(row=1, column=0, sticky="ew", pady=(0, 10))

        button_row = ttk.Frame(body)
        button_row.grid(row=2, column=0, sticky="e")
        ttk.Button(
            button_row,
            text="Cancel",
            command=lambda: close_modal_dialog(self),
        ).pack(side="right")
        ttk.Button(button_row, text="Save", command=self._on_save).pack(
            side="right", padx=(0, 8)
        )

        self.bind("<Escape>", lambda event: close_modal_dialog(self))
        self.bind("<Return>", lambda event: self._on_save())
        activate_modal_dialog(self, master, focus_widget=entry, min_width=520)

    def _on_save(self) -> None:
        self.result = self.key_var.get().strip()
        close_modal_dialog(self)


class ReportResultDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, title: str, report_text: str):
        super().__init__(master)
        self.title(title)
        self.resizable(True, True)
        self.transient(master)

        body = ttk.Frame(self, padding=10)
        body.grid(sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        text = tk.Text(body, width=100, height=34, wrap="word")
        text.grid(row=0, column=0, sticky="nsew")
        text.insert("1.0", report_text)

        scrollbar = ttk.Scrollbar(body, orient="vertical", command=text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        text.configure(yscrollcommand=scrollbar.set)

        button_row = ttk.Frame(body)
        button_row.grid(row=1, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(
            button_row,
            text="Close",
            command=self.destroy,
        ).pack(side="right")
        ttk.Button(
            button_row,
            text="Copy",
            command=lambda: self._copy_report(text.get("1.0", "end-1c")),
        ).pack(side="right", padx=(0, 8))

        self.bind("<Escape>", lambda event: self.destroy())
        self.update_idletasks()
        self.minsize(760, 460)

    def _copy_report(self, report_text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(report_text)


class LastInputInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("dwTime", ctypes.c_uint),
    ]


def get_windows_system_idle_seconds() -> int | None:
    if not sys.platform.startswith("win"):
        return None
    try:
        last_input = LastInputInfo()
        last_input.cbSize = ctypes.sizeof(last_input)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(last_input)):
            return None
        tick_count = ctypes.windll.kernel32.GetTickCount()
        elapsed_ms = (tick_count - last_input.dwTime) & 0xFFFFFFFF
        return max(0, int(elapsed_ms / 1000))
    except Exception:
        return None


def get_macos_core_graphics() -> ctypes.CDLL:
    global _macos_core_graphics
    if _macos_core_graphics is None:
        _macos_core_graphics = ctypes.CDLL(MACOS_CORE_GRAPHICS_PATH)
        seconds_since_last_event = (
            _macos_core_graphics.CGEventSourceSecondsSinceLastEventType
        )
        seconds_since_last_event.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        seconds_since_last_event.restype = ctypes.c_double
    return _macos_core_graphics


def get_macos_system_idle_seconds() -> int | None:
    if sys.platform != "darwin":
        return None
    try:
        seconds_since_last_event = (
            get_macos_core_graphics().CGEventSourceSecondsSinceLastEventType
        )
        idle_seconds = seconds_since_last_event(
            MACOS_EVENT_SOURCE_HID_SYSTEM_STATE,
            MACOS_ANY_INPUT_EVENT_TYPE,
        )
        if not math.isfinite(idle_seconds) or idle_seconds < 0:
            return None
        return max(0, int(idle_seconds))
    except Exception:
        return None


def get_system_idle_seconds() -> int | None:
    if sys.platform.startswith("win"):
        return get_windows_system_idle_seconds()
    if sys.platform == "darwin":
        return get_macos_system_idle_seconds()
    return None


class TaskDialog(tk.Toplevel):
    def __init__(
        self, master: tk.Misc, title: str, item: TodoItem, *, local_list: bool = False
    ):
        super().__init__(master)
        self.title(title)
        self.resizable(True, True)
        self.transient(master)
        self.result: dict[str, object] | None = None

        self.priority_var = tk.StringVar(value=item.priority or "")
        self.created_var = tk.StringVar(value=item.creation_date or "")
        self.due_var = tk.StringVar(value=item.due_date or "") if local_list else None
        self.completed_var = tk.BooleanVar(value=item.completed)
        self.completed_date_var = tk.StringVar(value=item.completion_date or "")
        self.time_spent_var = tk.StringVar(
            value=format_duration(item.total_elapsed_seconds())
        )
        self.last_worked_var = tk.StringVar(
            value=(
                item.last_worked_at.strftime("%Y-%m-%d-%H-%M-%S")
                if item.last_worked_at
                else ""
            )
        )
        description_value, project_tags = split_task_description_tags(item.description)
        self.project_tags_var = tk.StringVar(value=" ".join(project_tags))

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        body = ttk.Frame(self, padding=12)
        body.grid(sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        ttk.Label(body, text="Description").grid(
            row=0, column=0, sticky="nw", padx=(0, 8), pady=(0, 8)
        )
        self.description_text = tk.Text(body, height=5, width=90, wrap="word")
        self.description_text.grid(row=0, column=1, sticky="nsew", pady=(0, 8))
        self.description_text.insert("1.0", description_value)

        ttk.Label(body, text="+ Tags").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Entry(
            body,
            textvariable=self.project_tags_var,
            width=72,
        ).grid(row=1, column=1, sticky="ew", pady=4)

        ttk.Label(body, text="Priority").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.priority_entry = ttk.Entry(
            body,
            textvariable=self.priority_var,
            width=12,
        )
        self.priority_entry.grid(row=2, column=1, sticky="w", pady=4)

        ttk.Label(body, text="Created").grid(
            row=3, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Entry(body, textvariable=self.created_var, width=18).grid(
            row=3, column=1, sticky="w", pady=4
        )

        if local_list:
            ttk.Label(body, text="Due").grid(row=4, column=0, sticky="w", pady=4)
            deadline = ttk.Frame(body)
            deadline.grid(row=4, column=1, sticky="w", pady=4)
            ttk.Entry(deadline, textvariable=self.due_var, width=18).pack(side="left")
            ttk.Label(deadline, text="YYYY-MM-DD", style="Small.TLabel").pack(side="left", padx=8)
            ttk.Button(deadline, text="Today", command=lambda: self.due_var.set(
                date.today().isoformat()
            )).pack(side="left")
            ttk.Button(deadline, text="Clear", command=lambda: self.due_var.set("")).pack(
                side="left", padx=4
            )

        ttk.Checkbutton(
            body,
            text="Completed",
            variable=self.completed_var,
            command=self._toggle_completion,
        ).grid(row=5, column=1, sticky="w", pady=4)

        ttk.Label(body, text="Completed date").grid(
            row=6, column=0, sticky="w", padx=(0, 8), pady=4
        )
        self.completed_entry = ttk.Entry(
            body, textvariable=self.completed_date_var, width=18
        )
        self.completed_entry.grid(row=6, column=1, sticky="w", pady=4)

        ttk.Separator(body, orient="horizontal").grid(
            row=7, column=0, columnspan=2, sticky="ew", pady=8
        )

        ttk.Label(body, text="Tracked time").grid(
            row=8, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Entry(
            body, textvariable=self.time_spent_var, width=18, state="readonly"
        ).grid(row=8, column=1, sticky="w", pady=4)

        ttk.Label(body, text="Last worked").grid(
            row=9, column=0, sticky="w", padx=(0, 8), pady=4
        )
        ttk.Entry(
            body, textvariable=self.last_worked_var, width=22, state="readonly"
        ).grid(row=9, column=1, sticky="w", pady=4)

        button_row = ttk.Frame(body)
        button_row.grid(row=10, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(
            button_row,
            text="Cancel",
            command=lambda: close_modal_dialog(self),
        ).pack(side="right")
        ttk.Button(button_row, text="Save", command=self._on_save).pack(
            side="right", padx=(0, 8)
        )

        self._toggle_completion()
        self.bind("<Escape>", lambda event: close_modal_dialog(self))
        for sequence in shortcut_sequences("submit_task"):
            self.bind(sequence, lambda event: self._on_save() or "break")
        activate_modal_dialog(
            self,
            master,
            focus_widget=self.description_text,
            min_width=700,
        )

    def _toggle_completion(self) -> None:
        state = "normal" if self.completed_var.get() else "disabled"
        self.completed_entry.configure(state=state)
        if not self.completed_var.get():
            self.completed_date_var.set("")

    def _on_save(self) -> None:
        raw_description = self.description_text.get("1.0", "end")
        description = compose_task_description(
            raw_description,
            self.project_tags_var.get(),
        )
        if not description:
            messagebox.showerror(
                APP_TITLE, "Description or tags cannot be empty.", parent=self
            )
            return
        created = self.created_var.get().strip()
        due = self.due_var.get().strip() if self.due_var is not None else ""
        completed = self.completed_var.get()
        completed_date = self.completed_date_var.get().strip()

        if created and not is_date_string(created):
            messagebox.showerror(
                APP_TITLE, "Created date must be YYYY-MM-DD.", parent=self
            )
            return
        if due and not is_date_string(due):
            messagebox.showerror(APP_TITLE, "Enter a valid due date as YYYY-MM-DD.", parent=self)
            return
        if completed and completed_date and not is_date_string(completed_date):
            messagebox.showerror(
                APP_TITLE, "Completed date must be YYYY-MM-DD.", parent=self
            )
            return
        if not completed:
            completed_date = ""
        try:
            priority = normalize_priority(self.priority_var.get())
        except TodoFormatError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self)
            return

        self.result = {
            "description": description,
            "priority": priority,
            "creation_date": created or None,
            "completed": completed,
            "completion_date": completed_date or None,
        }
        if self.due_var is not None:
            self.result["due_date"] = due or None
        close_modal_dialog(self)


class QuickNoteDialog(tk.Toplevel):
    def __init__(self, master: tk.Misc, item: TodoItem):
        super().__init__(master)
        self.title("Append note")
        self.resizable(True, True)
        self.transient(master)
        self.result: str | None = None
        self.created_at = datetime.now()

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        body = ttk.Frame(self, padding=12)
        body.grid(sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)

        ttk.Label(
            body,
            text="What note do you want to add to this task?",
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))
        ttk.Label(
            body,
            text=serialize_todo_line(item),
            wraplength=660,
        ).grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(
            body,
            text=f"Note created at: {self.created_at:%Y-%m-%d %H:%M:%S}",
        ).grid(row=2, column=0, sticky="w", pady=(0, 8))

        self.note_text = tk.Text(body, height=5, width=78, wrap="word")
        self.note_text.grid(row=3, column=0, sticky="nsew", pady=(0, 8))

        button_row = ttk.Frame(body)
        button_row.grid(row=4, column=0, sticky="e", pady=(4, 0))
        ttk.Button(
            button_row,
            text="Cancel",
            command=lambda: close_modal_dialog(self),
        ).pack(side="right")
        ttk.Button(button_row, text="Save", command=self._on_save).pack(
            side="right", padx=(0, 8)
        )

        self.bind("<Escape>", lambda event: close_modal_dialog(self))
        for sequence in shortcut_sequences("submit_task"):
            self.bind(sequence, lambda event: self._on_save() or "break")
        activate_modal_dialog(
            self,
            master,
            focus_widget=self.note_text,
            min_width=620,
        )

    def _on_save(self) -> None:
        note = " ".join(self.note_text.get("1.0", "end").split())
        if not note:
            messagebox.showerror(APP_TITLE, "Note cannot be empty.", parent=self)
            return
        self.result = note
        close_modal_dialog(self)


class AdjustTimeDialog(tk.Toplevel):
    QUICK_MINUTES = (1, 5, 15, 60)

    def __init__(self, master: tk.Misc, item: TodoItem):
        super().__init__(master)
        self.title("Adjust tracked time")
        self.resizable(False, False)
        self.transient(master)
        self.result_minutes: int | None = None
        self.adjustment_var = tk.StringVar(value="+0")

        body = ttk.Frame(self, padding=12)
        body.grid(sticky="nsew")
        body.columnconfigure(1, weight=1)

        ttk.Label(body, text="Task").grid(
            row=0, column=0, sticky="nw", padx=(0, 8), pady=(0, 8)
        )
        ttk.Label(
            body,
            text=serialize_todo_line(item),
            wraplength=640,
        ).grid(row=0, column=1, sticky="ew", pady=(0, 8))

        ttk.Label(body, text="Current time").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        ttk.Label(
            body,
            text=format_duration(item.total_elapsed_seconds()),
        ).grid(row=1, column=1, sticky="w", pady=(0, 8))

        ttk.Label(body, text="Adjustment").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        adjustment_row = ttk.Frame(body)
        adjustment_row.grid(row=2, column=1, sticky="w", pady=(0, 8))
        self.adjustment_entry = ttk.Entry(
            adjustment_row,
            textvariable=self.adjustment_var,
            width=10,
        )
        self.adjustment_entry.pack(side="left")
        ttk.Label(
            adjustment_row,
            text="minutes; + adds, - subtracts",
        ).pack(side="left", padx=(8, 0))

        quick_frame = ttk.LabelFrame(body, text="Quick adjust")
        quick_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        for minutes in self.QUICK_MINUTES:
            ttk.Button(
                quick_frame,
                text=f"+{minutes}",
                width=6,
                command=lambda minutes=minutes: self.add_minutes(minutes),
            ).pack(side="left", padx=(0, 4), pady=6)
        for minutes in self.QUICK_MINUTES:
            ttk.Button(
                quick_frame,
                text=f"-{minutes}",
                width=6,
                command=lambda minutes=minutes: self.add_minutes(-minutes),
            ).pack(side="left", padx=(8 if minutes == 1 else 0, 4), pady=6)

        button_row = ttk.Frame(body)
        button_row.grid(row=4, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(
            button_row,
            text="Cancel",
            command=lambda: close_modal_dialog(self),
        ).pack(side="right")
        ttk.Button(button_row, text="Save", command=self._on_save).pack(
            side="right", padx=(0, 8)
        )

        self.bind("<Escape>", lambda event: close_modal_dialog(self))
        for sequence in shortcut_sequences("submit_task"):
            self.bind(sequence, lambda event: self._on_save() or "break")
        self.adjustment_entry.selection_range(0, "end")
        activate_modal_dialog(self, master, focus_widget=self.adjustment_entry)

    def current_adjustment_minutes(self) -> int:
        value = self.adjustment_var.get().strip()
        if not value:
            return 0
        return int(value)

    def set_adjustment_minutes(self, minutes: int) -> None:
        sign = "+" if minutes >= 0 else ""
        self.adjustment_var.set(f"{sign}{minutes}")

    def add_minutes(self, minutes: int) -> None:
        try:
            current = self.current_adjustment_minutes()
        except ValueError:
            current = 0
        self.set_adjustment_minutes(current + minutes)

    def _on_save(self) -> None:
        try:
            self.result_minutes = self.current_adjustment_minutes()
        except ValueError:
            messagebox.showerror(
                APP_TITLE,
                "Adjustment must be whole minutes, like +15 or -5.",
                parent=self,
            )
            return
        close_modal_dialog(self)


@dataclass(frozen=True, slots=True)
class TimerTransfer:
    destination: TodoItem
    create_task: bool
    seconds: int


@dataclass(frozen=True, slots=True)
class DeletedTask:
    item: TodoItem
    position: int
    day: date
    worked_today: int


class ReallocateTimeDialog(tk.Toplevel):
    QUICK_MINUTES = (1, 5, 30)

    def __init__(
        self,
        master: tk.Misc,
        source_item: TodoItem,
        tasks: list[TodoItem],
        active_seconds: int,
        selected_destination_id: str | None = None,
    ):
        super().__init__(master)
        self.title("Reallocate active timer time")
        self.resizable(True, True)
        self.transient(master)
        self.result: TimerTransfer | None = None
        self.task_ids = {task.id for task in tasks}
        self.destination_labels: dict[str, TodoItem] = {}
        self.source_item = source_item
        self.active_seconds = max(0, active_seconds)
        initial_amount = "15" if self.active_seconds >= 900 else ""
        self.amount_var = tk.StringVar(value=initial_amount)
        self.destination_var = tk.StringVar()

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        body = ttk.Frame(self, padding=12)
        body.grid(sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(3, weight=1)

        ttk.Label(body, text="Move time from", style="Muted.TLabel").grid(
            row=0, column=0, sticky="nw", padx=(0, 16), pady=(0, 8)
        )
        ttk.Label(
            body,
            text=source_item.description,
            style="Strong.TLabel", wraplength=460,
        ).grid(row=0, column=1, sticky="ew", pady=(0, 8))

        ttk.Label(body, text="Active session", style="Muted.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        ttk.Label(
            body,
            text=format_duration(self.active_seconds), style="Strong.TLabel",
        ).grid(row=1, column=1, sticky="w", pady=(0, 8))

        ttk.Label(body, text="Existing task", style="Muted.TLabel").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        labels: list[str] = []
        selected_label = ""
        for item in tasks:
            if item.id == source_item.id or item.completed:
                continue
            label = f"{len(labels) + 1}. {item.description}"
            labels.append(label)
            self.destination_labels[label] = item
            if item.id == selected_destination_id:
                selected_label = label
        self.destination_combo = ttk.Combobox(
            body,
            textvariable=self.destination_var,
            values=labels,
            state="readonly" if labels else "disabled",
        )
        self.destination_combo.grid(row=2, column=1, sticky="ew", pady=(0, 8))
        if labels:
            self.destination_var.set(selected_label or labels[0])

        ttk.Label(body, text="Or new task", style="Muted.TLabel").grid(
            row=3, column=0, sticky="nw", padx=(0, 8), pady=(5, 8)
        )
        self.new_task_text = tk.Text(
            body, height=2, width=46, wrap="word", font="TkTextFont",
            padx=7, pady=5, borderwidth=0, highlightthickness=1,
            highlightbackground="#c1c7d0", highlightcolor="#125ca4",
        )
        self.new_task_text.grid(row=3, column=1, sticky="nsew", pady=(0, 8))

        ttk.Label(body, text="Reallocate", style="Muted.TLabel").grid(
            row=4, column=0, sticky="w", padx=(0, 8), pady=(0, 8)
        )
        amount_row = ttk.Frame(body)
        amount_row.grid(row=4, column=1, sticky="ew", pady=(0, 8))
        ttk.Entry(
            amount_row,
            textvariable=self.amount_var,
            width=6,
        ).pack(side="left")
        ttk.Label(amount_row, text="minutes").pack(side="left", padx=(8, 12))
        ttk.Button(
            amount_row,
            text="All",
            command=lambda: self.amount_var.set("ALL"),
        ).pack(side="left", padx=(0, 6))
        ttk.Button(
            amount_row,
            text="Reset",
            command=lambda: self.amount_var.set(""),
        ).pack(side="left", padx=(0, 6))

        quick_frame = ttk.Frame(body)
        quick_frame.grid(row=5, column=1, sticky="w", pady=(0, 12))
        for sign in (1, -1):
            for minutes in self.QUICK_MINUTES:
                change = sign * minutes
                ttk.Button(
                    quick_frame, text=f"{change:+d}", width=3,
                    command=lambda delta=change: self.add_minutes(delta),
                ).pack(side="left", padx=(0, 6))

        summary = ttk.Frame(body)
        summary.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        summary.columnconfigure(0, weight=1)
        ttk.Frame(summary, height=1, style="Divider.TFrame").grid(
            row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10)
        )
        self.source_name = ttk.Label(summary, width=1)
        self.target_name = ttk.Label(summary, width=1)
        self.source_time = ttk.Label(summary, style="Strong.TLabel")
        self.target_time = ttk.Label(summary, style="Strong.TLabel")
        for row, (name, times) in enumerate((
            (self.source_name, self.source_time), (self.target_name, self.target_time),
        ), start=1):
            name.grid(row=row, column=0, sticky="ew", padx=(0, 10), pady=(0, 4))
            times.grid(row=row, column=1, sticky="e", pady=(0, 4))
        self.preview_message = ttk.Label(summary, width=1)
        self.preview_message.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(1, 3))
        ttk.Label(
            summary, style="Small.TLabel",
            text="Time spent in this dialog stays on the original task.",
        ).grid(row=4, column=0, columnspan=2, sticky="w")
        self.amount_var.trace_add("write", self.update_preview)
        self.destination_var.trace_add("write", self.update_preview)
        self.new_task_text.bind("<<Modified>>", self.on_new_task_change)
        self.update_preview()

        button_row = ttk.Frame(body)
        button_row.grid(row=7, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(
            button_row,
            text="Cancel",
            command=lambda: close_modal_dialog(self),
        ).pack(side="right")
        ttk.Button(button_row, text="Reallocate", command=self._on_save).pack(
            side="right", padx=(0, 8)
        )

        self.bind("<Escape>", lambda event: close_modal_dialog(self))
        for sequence in shortcut_sequences("submit_task"):
            self.bind(sequence, lambda event: self._on_save() or "break")
        activate_modal_dialog(
            self,
            master,
            focus_widget=self.destination_combo if labels else self.new_task_text,
            min_width=576,
        )

    def add_minutes(self, minutes: int) -> None:
        value = self.amount_var.get().strip()
        if value.casefold() == "all":
            current = self.active_seconds
        else:
            try:
                current = max(0, int(value) * 60)
            except ValueError:
                current = 0
        seconds = min(max(0, current + minutes * 60), self.active_seconds)
        self.amount_var.set(
            "ALL" if seconds == self.active_seconds else str(seconds // 60)
        )

    def on_new_task_change(self, event: tk.Event) -> None:
        if self.new_task_text.edit_modified():
            self.new_task_text.edit_modified(False)
            self.update_preview()

    def read_transfer(self) -> TimerTransfer:
        """Use the same session cutoff and destination checks for preview and submit."""
        amount = self.amount_var.get().strip()
        if amount.casefold() == "all":
            seconds = self.active_seconds
        else:
            try:
                seconds = min(self.active_seconds, int(amount or "0") * 60)
            except ValueError as exc:
                raise TodoFormatError("Enter whole minutes or ALL.") from exc
        if seconds <= 0:
            raise TodoFormatError("Enter positive whole minutes or ALL.")

        new_text = self.new_task_text.get("1.0", "end").strip()
        if new_text:
            destination = parse_todo_line(new_text)
            if destination.completed or destination.timer_started_at:
                raise TodoFormatError("Enter an open task without an active timer.")
            if destination.id in self.task_ids:
                raise TodoFormatError("This task ID already exists. Choose the existing task.")
        else:
            destination = self.destination_labels.get(self.destination_var.get())
            if destination is None:
                raise TodoFormatError("Choose an existing task or enter a new task.")
        return TimerTransfer(destination, create_task=bool(new_text), seconds=seconds)

    def update_preview(self, *_args) -> None:
        new_text = self.new_task_text.get("1.0", "end").strip()
        self.destination_combo.configure(
            state="disabled" if new_text or not self.destination_labels else "readonly"
        )
        try:
            transfer = self.read_transfer()
        except ValueError as exc:
            for label in (self.source_name, self.source_time, self.target_name, self.target_time):
                label.configure(text="")
            self.preview_message.configure(text=str(exc), style="Muted.TLabel")
            return
        destination = transfer.destination
        seconds = transfer.seconds
        source_total = self.source_item.time_spent_seconds + self.active_seconds
        target_total = destination.time_spent_seconds
        self.source_name.configure(text=self.source_item.description)
        self.source_time.configure(
            text=f"{format_duration(source_total)}  →  {format_duration(source_total - seconds)}"
        )
        self.target_name.configure(text=destination.description)
        self.target_time.configure(
            text=f"{format_duration(target_total)}  →  {format_duration(target_total + seconds)}"
        )
        self.preview_message.configure(
            text=f"Timer will switch to {destination.description}", style="Active.TLabel"
        )

    def _on_save(self) -> None:
        try:
            self.result = self.read_transfer()
        except ValueError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self)
            return
        close_modal_dialog(self)


class TodoTimerApp:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self._closing = False
        self.repo_path = Path(__file__).resolve().parent
        self.root.title(app_window_title(self.repo_path))
        self.root.geometry("1180x720")
        self.root.minsize(920, 560)

        self.store = TodoStore()
        self.config_store = ConfigStore(APP_TITLE)
        self.todo_shadow = TodoFileShadow(
            self.config_store.path.parent / "todo_shadows"
        )
        self.config = self.config_store.load()
        self.config.column_widths = self.normalized_tree_column_widths(
            self.config.column_widths
        )
        self.sort_mode = self.config.sort_mode or "priority"
        self.column_sort_column = (
            self.config.column_sort_column
            if self.config.column_sort_column in TREE_COLUMNS
            else ""
        )
        self.column_sort_direction = (
            self.config.column_sort_direction
            if self.config.column_sort_direction in COLUMN_SORT_DIRECTIONS
            else ""
        )
        if not self.column_sort_column or not self.column_sort_direction:
            self.column_sort_column = ""
            self.column_sort_direction = ""
        self.idle_timeout_minutes = self._normalized_idle_timeout(
            self.config.idle_timeout_minutes
        )
        self.check_in_interval_minutes = self._normalized_check_in_interval(
            self.config.check_in_interval_minutes
        )
        self.last_app_activity_at = datetime.now()
        self.idle_dialog_open = False
        self.check_in_dialog_open = False
        self.update_check_running = False
        self.report_running = False
        self.sync_account: Account | None = None
        self.sync_configured = bool(os.environ.get("TODOTIMER_SERVICE_URL")
                                    and os.environ.get("TODOTIMER_FIREBASE_API_KEY"))
        self.upgrade_mode = os.environ.get("TODOTIMER_UPGRADE_MODE", "")
        self.startup_problem = ""
        self.legacy_review = ""
        self.checking_originals = False
        self.account_request_running = False
        self.background_sync_var = tk.BooleanVar(value=False)
        self.check_in_prompt_buckets: dict[str, int] = {}
        self.active_without_timer_started_at: datetime | None = None
        self.active_without_timer_prompt_open = False
        self.active_without_timer_prompt_shown = False
        self.external_todo_change_prompt_open = False
        self.next_external_todo_check_at = (
            datetime.now() + timedelta(seconds=EXTERNAL_TODO_CHECK_SECONDS)
        )
        self.show_completed_var = tk.BooleanVar(
            value=self.config.show_completed
        )
        self.path_var = tk.StringVar(value="")
        self.archive_path_var = tk.StringVar(
            value=self.config.archive_file.strip()
        )
        self.project_filter_var = tk.StringVar(
            value=self.config.project_filter.strip()
        )
        self.status_var = tk.StringVar(value="Open a todo.txt file to begin.")
        self.filter_status_var = tk.StringVar(value="")
        self.config_status_var = tk.StringVar(value="")
        self.todo_status_var = tk.StringVar(value="")
        self.archive_status_var = tk.StringVar(value="")
        self.idle_status_var = tk.StringVar(value="")
        self.session_name_var = tk.StringVar(value="No timer running")
        self.session_time_var = tk.StringVar()
        self.show_shortcuts_var = tk.BooleanVar(value=False)
        self.christmas_var = tk.BooleanVar(value=False)
        self.last_stopped: TodoItem | None = None
        self.hidden_addition: TodoItem | None = None
        self.deleted_task: DeletedTask | None = None
        self.todo_save_pending = False
        self.migration_blocked = False
        self.tree_tip_after: str | None = None
        self._last_saved_column_widths: dict[str, int] = {}

        self._build_styles()
        self._build_ui()
        self._build_menu()
        self._bind_shortcuts()
        self._bind_activity_tracking()

        if self.config.window_geometry:
            try:
                self.root.geometry(self.config.window_geometry)
            except tk.TclError:
                pass

        last_file = self.config.last_file.strip()
        self.check_library_first = bool(self.sync_configured and last_file and not self.config.sqlite_file
                                        and not self.config.pending_migration)
        missing_library = bool(self.config.sqlite_library_id or self.config.pending_migration)
        self.choose_startup_list = (
            not self.config.sqlite_file and not self.config.pending_private
            and (self.upgrade_mode == "pilot" or (self.upgrade_mode == "paused" and missing_library))
        )
        if self.config.pending_private or self.choose_startup_list or self.check_library_first:
            # Do not read a stale active: token, accept a shadow baseline or roll
            # over day counters before the user chooses the source of truth.
            self.migration_blocked = True
            self.path_var.set(last_file)
        elif self.config.sqlite_file:
            self.open_sqlite(Path(self.config.sqlite_file), startup=True)
        elif last_file:
            self.open_file(last_file)
        worked_today_date_changed = (
            not self.config.sqlite_file and not self.migration_blocked
            and self.roll_over_worked_today_if_date_changed()
        )
        self.update_connection_status()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(
            250, self.finish_startup_after_window_is_visible, worked_today_date_changed
        )

    def finish_startup_after_window_is_visible(
        self,
        worked_today_date_changed: bool,
    ) -> None:
        """Offer a saved text list's upgrade before recovering its timer in one store."""
        if self.config.pending_private:
            self.status_var.set("Private upgrade paused. Use Tools > Connect private library to resume.")
            if self.sync_configured:
                self.connect_private_library()
        elif self.choose_startup_list or self.startup_problem:
            self.choose_pilot_list()
        elif self.check_library_first:
            if messagebox.askyesno(
                APP_TITLE, "Check your private library before opening the old text list?\n\n"
                "Yes checks the signed-in account before any import or timer recovery. "
                "No opens the local text list if it is not protected.", parent=self.root,
            ):
                self.connect_private_library()
            else:
                self.migration_blocked = False
                self.open_file(self.config.last_file)
        if (self.upgrade_mode not in ("paused", "pilot")
                and not self.config.sqlite_file and self.store.path and not self.migration_blocked
                and str(self.store.path.absolute()) not in self.config.keep_text_files):
            self.offer_list_upgrade(startup=True)
        if isinstance(self.store, SQLiteStore) and not self.choose_startup_list and not self.startup_problem:
            self.recover_sqlite_timer()
        elif not self.config.sqlite_file and not self.migration_blocked and not self.legacy_file_blocked():
            self.restore_daily_timers()
            self.recover_left_running_timer()
            if self.store.running_items() or worked_today_date_changed:
                self.save_current_config()

        self._tick()
        self.root.after(1000, lambda: self.check_for_updates(manual=False))

    def choose_pilot_list(self) -> None:
        """Route first use, legacy data and recovery without guessing a source.

        A missing database, damaged settings or existing local artifacts are
        recovery cases, never permission to create or import a replacement.
        """
        self.migration_blocked = True
        config = self.config
        source = Path(config.last_file) if config.last_file else None
        choices = []
        if self.sync_configured:
            choices.append(("connect", "Connect to my private library"))
        locate = [("open", "Open an existing local list"), ("restore", "Restore a backup")]
        if self.startup_problem or config.sqlite_library_id or config.pending_migration:
            heading = "Your local list needs attention"
            detail = (self.startup_problem or "The saved library location is missing.") + (
                "\n\nA backup or download may lack unsent work. Your old text files will not be imported.")
            choices = locate + ([] if config.pending_migration else choices)
        elif source:
            heading = f"How do you want to use {source.name}?"
            try:
                check_legacy_file(source)
                if config.archive_file:
                    check_legacy_file(Path(config.archive_file))
            except MigrationMarkerError as exc:
                detail = f"{exc}\n\nThis list is protected. Connect or locate the upgraded list."
                choices.extend(locate)
            else:
                detail = ("Use disposable copies for this pilot. If another computer has already "
                          "upgraded, connect to that library, even if Dropbox hasn't caught up. "
                          "A local upgrade does not sync. Your original files stay unchanged.")
                choices.extend([("local", "Preview upgrade on this computer only"), ("text", "Not now, use text files")])
        else:
            folder = self.local_list_folder()
            try:
                existing = (self.config_store.path.exists() or bool(config.archive_file)
                            or any(self.config_store.path.parent.glob("config*.bak*"))
                            or any(self.todo_shadow.folder.iterdir())
                            or (folder.exists() and any(folder.iterdir())))
            except OSError:
                existing = True
            if existing:
                heading = "Locate your task list"
                detail = "Settings or list files already exist. Choose the correct list before continuing."
            else:
                heading = "Start your task list"
                detail = "A new list is saved on this computer. No account or internet connection is needed."
                choices.insert(0, ("new", "Start a new local list"))
            choices.extend([*locate, ("legacy", "Open a todo.txt file")])
        dialog = LibraryStartDialog(self.root, heading, detail, choices)
        self.root.wait_window(dialog)
        action = dialog.result
        if action == "connect":
            self.connect_private_library()
        elif action in ("open", "restore"):
            self.choose_sqlite(action)
        elif action == "legacy":
            self.choose_file()
        elif action == "new":
            stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
            self.open_sqlite(self.local_list_folder() / f"tasks_{uuid.uuid4().hex[:8]}_{stamp}.sqlite3",
                             action="new")
        elif action == "text":
            self.open_file(str(source))
        elif action == "local":
            try:
                check_import_source(source)
                change = self.todo_shadow.detect_external_change(source)
                if change and not messagebox.askyesno(
                    APP_TITLE, self.external_todo_change_message(change, "Use the disk copy for this upgrade?"),
                    default="no", parent=self.root,
                ):
                    return
                preview = TodoStore()
                preview.load(source)
                self.offer_list_upgrade(preview=preview)
            except (OSError, ValueError) as exc:
                messagebox.showerror(APP_TITLE, f"Could not prepare this list.\n{exc}", parent=self.root)
        else:
            self.status_var.set("No list opened. Use File > Reload to choose again.")

    def _build_styles(self) -> None:
        style = ttk.Style(self.root)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        body = tkfont.nametofont("TkDefaultFont", root=self.root)
        if sys.platform == "win32":
            size = max(10, body.actual("size"))
            body.configure(family="Segoe UI", size=size)
            tkfont.nametofont("TkTextFont", root=self.root).configure(family="Segoe UI", size=size)
        else:
            size = body.actual("size")

        def emphasis(points: int) -> tuple:
            if sys.platform == "win32":
                return ("Segoe UI Semibold", points)
            return (body.actual("family"), points, "bold")

        self.strong_font = emphasis(size)
        height = body.metrics("linespace")
        gap = round(height / 4)
        style.configure("TButton", padding=(3 * gap, gap), width=-5)
        style.configure("TEntry", padding=(2 * gap, gap))
        style.configure("TCombobox", padding=(2 * gap, gap))
        style.configure("Strong.TLabel", font=self.strong_font)
        style.configure("Title.TLabel", font=emphasis(size + 3))
        style.configure("Session.TLabel", font=emphasis(size + 1))
        style.configure("Clock.TLabel", font=emphasis(size + 2))
        style.configure("Small.TLabel", font=(body.actual("family"), size - 1))
        style.configure("Treeview", font=body, rowheight=height + 3 * gap)
        style.configure("Treeview.Heading", padding=(gap, gap + 1))
        style.configure("Treeview.Cell", padding=(5, 0))
        # Older settings may have been saved with a smaller text size.
        heading = tkfont.nametofont("TkHeadingFont", root=self.root)
        self.readable_widths = {
            key: max(body.measure(sample) + 20, heading.measure(TREE_COLUMN_LABELS[key] + " ↑") + 14)
            for key, sample in (
                ("done", ""), ("priority", "A"),
                ("created", "2000-12-31"), ("due", "! 2000-12-31"), ("lastworked", "not started"),
                ("spent", "00:00:00 ▶"), ("today", "00:00:00"),
            )
        }
        self.readable_widths["lastworked"] = max(
            self.readable_widths["lastworked"], self.readable_widths["created"]
        )
        style.configure("Muted.TLabel", foreground="#535f6f")
        style.configure("Active.TLabel", font=self.strong_font, foreground="#116441")
        if sys.platform == "win32" and self.root.winfo_rgb("SystemWindow") == (65535,) * 3:
            style.configure(".", background="#f3f4f6", foreground="#19202a")
            style.configure("Small.TLabel", foreground="#535f6f")
            style.configure("Clock.TLabel", foreground="#116441")
            style.configure("Divider.TFrame", background="#c1c7d0")
            self._style_windows_table(style)

    def _style_windows_table(self, style: ttk.Style) -> None:
        style.configure("Treeview", background="#ffffff", fieldbackground="#ffffff")
        style.map("Treeview", background=[("selected", "#dbeafe")],
                  foreground=[("selected", "#19202a")])

        # Transparent borders let ttk draw each row's own fill, text and focus.
        self.row_line = tk.PhotoImage(master=self.root, width=32, height=16)
        self.row_line.put("#e6e9ee", to=(0, 15, 32, 16))
        self.selected_line = self.row_line.copy()
        self.selected_line.put("#125ca4", to=(0, 0, 3, 16))
        style.element_create("Table.rule", "image", self.row_line,
                             ("selected", self.selected_line), border=(3, 0, 0, 1))
        style.layout("Treeview.Row", [
            ("Treeitem.row", {"sticky": "nswe"}),
            ("Table.rule", {"sticky": "nswe"}),
        ])
        self.heading_line = tk.PhotoImage(master=self.root, width=16, height=16)
        self.heading_line.put("#c1c7d0", to=(0, 15, 16, 16))
        self.heading_line.put("#c1c7d0", to=(15, 0, 16, 16))
        style.element_create("Table.dividers", "image", self.heading_line, border=(0, 0, 1, 1))
        style.configure("Treeview.Heading", background="#eff2f6", padding=(6, 7))
        style.map("Treeview.Heading", background=[("pressed", "#dbeafe"), ("active", "#e4eefb")])
        style.layout("Treeview.Heading", [
            ("Treeheading.cell", {"sticky": "nswe"}),
            ("Table.dividers", {"sticky": "nswe"}),
            ("Treeheading.padding", {"sticky": "nswe", "children": [
                ("Treeheading.text", {"sticky": "we"}),
            ]}),
        ])

    def _build_menu(self) -> None:
        menu = tk.Menu(self.root)

        file_menu = tk.Menu(menu, tearoff=False)
        self.file_menu = file_menu
        self.storage_menu_state = None
        file_menu.add_command(
            label="Open todo.txt...",
            accelerator=shortcut_label("open_file"),
            command=self.choose_file,
        )
        file_menu.add_command(
            label="Create new todo.txt...", command=self.create_new_file
        )
        file_menu.add_command(
            label="Reload",
            accelerator=shortcut_label("reload_file"),
            command=self.reload_file,
        )
        file_menu.add_command(
            label="Save",
            accelerator=shortcut_label("save_file"),
            command=self.save_file,
        )
        file_menu.add_separator()
        file_menu.add_command(
            label="Open archive.txt...",
            command=self.choose_archive_file,
        )
        file_menu.add_command(
            label="Create new archive.txt...",
            command=self.create_new_archive_file,
        )
        file_menu.add_command(
            label="Archive completed tasks",
            command=self.archive_completed_tasks,
        )
        file_menu.add_separator()
        file_menu.add_command(label="Upgrade this list...", command=self.offer_list_upgrade)
        file_menu.add_command(label="New local list...", command=lambda: self.choose_sqlite("new"))
        file_menu.add_command(label="Open local list...", command=lambda: self.choose_sqlite("open"))
        file_menu.add_command(label="Back up local list...", command=lambda: self.choose_sqlite("backup"))
        if self.upgrade_mode in ("pilot", "paused"):
            file_menu.add_command(label="Restore a backup...", command=lambda: self.choose_sqlite("restore"))
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.on_close)
        menu.add_cascade(label="File", menu=file_menu)

        task_menu = tk.Menu(menu, tearoff=False)
        task_menu.add_command(
            label="Edit task...",
            accelerator=shortcut_label("edit_task"),
            command=self.edit_selected,
        )
        task_menu.add_command(
            label="Append note...",
            accelerator=shortcut_label("append_note"),
            command=self.append_note_selected,
        )
        task_menu.add_command(
            label="Toggle complete",
            accelerator=shortcut_label("toggle_complete"),
            command=self.toggle_complete_selected,
        )
        task_menu.add_command(
            label="Delete task",
            accelerator=shortcut_label("delete_task"),
            command=self.delete_selected,
        )
        task_menu.add_separator()
        task_menu.add_command(
            label="Start / stop timer",
            accelerator=shortcut_label("toggle_timer"),
            command=self.toggle_timer_selected,
        )
        task_menu.add_command(
            label="Adjust tracked time...",
            accelerator=shortcut_label("adjust_time"),
            command=self.adjust_time_selected,
        )
        task_menu.add_command(
            label="Reallocate active time...",
            accelerator=shortcut_label("reallocate_time"),
            command=self.reallocate_time_selected,
        )
        task_menu.add_separator()
        task_menu.add_command(
            label="Increase priority",
            accelerator=shortcut_label("increase_priority"),
            command=self.increase_priority,
        )
        task_menu.add_command(
            label="Decrease priority",
            accelerator=shortcut_label("decrease_priority"),
            command=self.decrease_priority,
        )
        task_menu.add_command(
            label="Clear priority",
            accelerator=shortcut_label("clear_priority"),
            command=self.clear_priority,
        )
        task_menu.add_separator()
        task_menu.add_command(
            label="Open first link",
            accelerator=shortcut_label("open_first_link"),
            command=self.open_first_link,
        )
        task_menu.add_command(label="Copy as todo.txt", command=self.copy_task_line)
        menu.add_cascade(label="Task", menu=task_menu)
        self.task_menu = task_menu

        sort_menu = tk.Menu(menu, tearoff=False)
        self.sort_var = tk.StringVar(value=self.sort_mode)
        for label, value in [
            ("Priority", "priority"),
            ("Created date", "created"),
            ("Tracked time", "worked"),
            ("Description", "description"),
            ("File order", "file"),
        ]:
            sort_menu.add_radiobutton(
                label=label,
                value=value,
                variable=self.sort_var,
                command=self.on_sort_changed,
            )
        menu.add_cascade(label="Sort", menu=sort_menu)

        view_menu = tk.Menu(menu, tearoff=False)
        view_menu.add_checkbutton(
            label="Show completed tasks",
            variable=self.show_completed_var,
            command=self.refresh_tree,
        )
        view_menu.add_checkbutton(
            label="Show shortcuts", variable=self.show_shortcuts_var,
            command=self.update_shortcuts,
        )
        if self.christmas_images:
            view_menu.add_checkbutton(
                label="Christmas accents", variable=self.christmas_var,
                command=self.toggle_christmas_accents,
            )
        view_menu.add_command(
            label="Find task", command=self.focus_filter,
            accelerator=shortcut_label("find_task"),
        )
        view_menu.add_separator()
        view_menu.add_command(
            label="Idle timeout...",
            command=self.configure_idle_timeout,
        )
        view_menu.add_command(
            label="Check-in interval...",
            command=self.configure_check_in_interval,
        )
        menu.add_cascade(label="View", menu=view_menu)

        tools_menu = tk.Menu(menu, tearoff=False)
        self.tools_menu = tools_menu
        if self.sync_configured:
            tools_menu.add_command(label="Sync account...", command=self.manage_sync_account)
            tools_menu.add_command(label="Connect private library...", command=self.connect_private_library)
            tools_menu.add_command(label="Sync now...", command=self.sync_now)
            tools_menu.add_checkbutton(label="Background sync", variable=self.background_sync_var,
                                       command=self.toggle_background_sync, state="disabled")
        tools_menu.add_command(label="Review sync changes...", command=self.review_sync_changes, state="disabled")
        tools_menu.add_command(
            label="Generate report...",
            command=self.generate_report,
        )
        tools_menu.add_command(
            label="OpenAI key...",
            command=self.configure_openai_key,
        )
        menu.add_cascade(label="Tools", menu=tools_menu)

        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(
            label="Check for Updates...",
            command=self.check_for_updates,
        )
        help_menu.add_command(
            label="Update Source...",
            command=self.configure_update_source,
        )
        help_menu.add_separator()
        help_menu.add_command(label="About", command=self.show_about)
        menu.add_cascade(label="Help", menu=help_menu)

        self.root.config(menu=menu)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=(12, 10, 12, 8))
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        self._build_quick_add(outer)
        self._build_task_table(outer)
        self._build_filter(outer)
        self._build_session(outer)
        self._build_status(outer)
        self._build_shortcut_row(outer)
        self._build_christmas_accents(outer)

    def _build_christmas_accents(self, outer: ttk.Frame) -> None:
        # A standalone copy of the three Python files can run without the artwork.
        try:
            self.christmas_images = {
                name: tk.PhotoImage(master=self.root, file=self.repo_path / "assets" / f"{name}.png")
                for name in ("snowflakes", "snowdrift", "santa-hat")
            }
        except tk.TclError:
            self.christmas_images = {}
            return
        style = ttk.Style(self.root)
        panel = style.lookup("TFrame", "background") or self.root.cget("background")
        field = style.lookup("Treeview", "fieldbackground") or style.lookup("Treeview", "background")

        def decoration(parent, name, background):
            return tk.Label(
                parent, image=self.christmas_images[name], background=background,
                borderwidth=0, highlightthickness=0, takefocus=False,
            )

        self.snowflakes = decoration(self.quick_add_entry.master, "snowflakes", panel)
        self.santa_hat = decoration(outer, "santa-hat", panel)
        self.snowdrift = decoration(self.tree, "snowdrift", field or panel)
        # Treeview computes row bounds after the resize event has been delivered.
        self.tree.bind(
            "<Configure>", lambda _: self.tree.after_idle(self.position_snowdrift), add="+"
        )
        self.update_christmas_accents()

    def toggle_christmas_accents(self) -> None:
        enabled = self.christmas_var.get()
        # Switching back to the seasonal default clears the manual override.
        if enabled == (date.today().month == 12):
            self.config.christmas_accents = "december"
        else:
            self.config.christmas_accents = "always" if enabled else "never"
        self.update_christmas_accents()
        self.save_current_config()

    def position_snowdrift(self) -> None:
        if not self.christmas_var.get():
            return
        # Only use empty space below the last row, even after a filter or resize.
        top = self.tree.winfo_height() - self.snowdrift.winfo_reqheight() - 1
        if top > 0 and self.tree.identify_region(8, top) == "nothing":
            self.snowdrift.place(relx=1, rely=1, x=-1, y=-1, anchor="se")
        else:
            self.snowdrift.place_forget()

    def update_christmas_accents(self) -> None:
        if not self.christmas_images:
            return
        preference = self.config.christmas_accents
        enabled = preference == "always" or (
            preference == "december" and date.today().month == 12
        )
        if enabled != bool(self.snowflakes.winfo_manager()):
            self.christmas_var.set(enabled)
            if enabled:
                self.snowflakes.place(relx=1, anchor="ne")
                self.position_snowdrift()
            else:
                self.snowflakes.place_forget()
                self.snowdrift.place_forget()

        show_hat = enabled and bool(self.session_time_var.get())
        if show_hat == bool(self.santa_hat.winfo_manager()):
            return
        if show_hat:
            self.santa_hat.place(
                in_=self.session_clock, anchor="sw", x=-12,
                y=self.session_clock.winfo_reqheight() // 4 + 1,
            )
        else:
            self.santa_hat.place_forget()

    def _build_quick_add(self, outer: ttk.Frame) -> None:
        add_frame = ttk.Frame(outer)
        add_frame.grid(row=0, column=0, sticky="ew")
        add_frame.columnconfigure(0, weight=1)

        hint = ttk.Frame(add_frame)
        hint.grid(row=0, column=0, sticky="w", pady=(0, 5))
        ttk.Label(hint, text="New task", style="Strong.TLabel").pack(side="left", padx=(0, 8))
        ttk.Label(
            hint, style="Small.TLabel",
            text=f"{shortcut_label('new_task')}     ·     "
                 f"{shortcut_label('submit_task')} to add     ·     Esc to return",
        ).pack(side="left")

        self.quick_add_var = tk.StringVar()
        self.quick_add_entry = ttk.Entry(
            add_frame, textvariable=self.quick_add_var
        )
        self.quick_add_entry.grid(
            row=1, column=0, sticky="ew", padx=0, pady=(0, 9)
        )
        ttk.Button(add_frame, text="Add", command=self.quick_add).grid(
            row=1, column=1, padx=6, pady=(0, 9)
        )
        ttk.Button(add_frame, text="Add & start", command=lambda: self.quick_add(start=True)).grid(
            row=1, column=2, pady=(0, 9)
        )
        for sequence in shortcut_sequences("submit_task"):
            self.quick_add_entry.bind(
                sequence, lambda event: self.quick_add() or "break"
            )
        self.quick_add_entry.bind(
            "<Escape>",
            lambda event: self.tree.focus_set() or "break",
        )

    def _build_shortcut_row(self, outer: ttk.Frame) -> None:
        self.shortcut_frame = ttk.Frame(outer)
        self.shortcut_frame.grid(row=6, column=0, sticky="ew", pady=(4, 0))
        self.update_shortcuts()
        shortcut_text = ttk.Label(
            self.shortcut_frame,
            text=(
                f"{shortcut_label('find_task')}  Find      "
                f"{shortcut_label('toggle_timer')}  Start / stop      "
                f"{shortcut_label('reallocate_time')}  Reallocate      "
                f"{shortcut_label('edit_task')}  Edit      "
                f"{shortcut_label('toggle_complete')}  Complete      "
                f"{shortcut_label('delete_task')}  Delete      "
                "Right-click for more"
            ), style="Small.TLabel",
        )
        shortcut_text.pack(side="left")
        self.shortcut_frame.bind(
            "<Configure>", lambda event: shortcut_text.configure(wraplength=max(1, event.width - 4))
        )

    def _build_task_table(self, outer: ttk.Frame) -> None:
        table_frame = ttk.Frame(outer)
        table_frame.grid(row=1, column=0, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            table_frame,
            columns=TREE_COLUMNS,
            displaycolumns=TREE_COLUMNS if self.config.sqlite_file else TEXT_COLUMNS,
            show="headings",
            selectmode="browse",
        )
        self.update_tree_headings()
        for column, (_, anchor, stretch) in TREE_COLUMN_OPTIONS.items():
            self.tree.column(
                column,
                width=self.tree_column_width(column),
                minwidth=140 if column == "task" else MIN_TREE_COLUMN_WIDTH,
                anchor=anchor,
                stretch=stretch,
            )
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.bind("<Double-1>", self.on_tree_double_click)
        self.tree.bind(
            "<ButtonRelease-1>",
            self.on_tree_button_release,
            add="+",
        )
        self._last_saved_column_widths = self.current_tree_column_widths()

        y_scroll = ttk.Scrollbar(
            table_frame, orient="vertical", command=self.tree.yview
        )
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        x_scroll.grid(row=1, column=0, sticky="ew")

        def fit_columns(first, last):
            x_scroll.set(first, last)
            if float(first) == 0 and float(last) == 1:
                x_scroll.grid_remove()
            else:
                x_scroll.grid()

        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=fit_columns)

        self.tree.tag_configure("completed", foreground="#637080")
        self.tree.tag_configure("running", background="#e3f5eb", font=self.strong_font)
        self.tree_tip = ToolTip(self.tree)
        self.tree.bind("<Motion>", self.queue_tree_tip)
        for sequence in ("<Leave>", "<ButtonPress>", "<MouseWheel>", "<KeyPress>"):
            self.tree.bind(sequence, self.hide_tree_tip, add="+")
        self.tree.bind("<Button-2>" if sys.platform == "darwin" else "<Button-3>", self.open_task_menu)
        self.tree.bind("<Shift-F10>", lambda event: self.open_task_menu())

    def _build_filter(self, outer: ttk.Frame) -> None:
        filter_frame = ttk.Frame(outer)
        filter_frame.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        filter_frame.columnconfigure(1, weight=1)
        ttk.Label(filter_frame, text="Match").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.project_filter_entry = ttk.Entry(
            filter_frame,
            textvariable=self.project_filter_var,
        )
        self.project_filter_entry.grid(row=0, column=1, sticky="ew")
        self.project_filter_entry.bind("<Escape>", self.leave_filter)
        self.project_filter_entry.bind("<Down>", self.focus_results)
        self.project_filter_var.trace_add(
            "write", lambda *args: self.on_project_filter_changed()
        )
        ttk.Button(filter_frame, text="Clear", command=self.leave_filter).grid(
            row=0, column=2, padx=(5, 10)
        )
        ttk.Label(filter_frame, textvariable=self.filter_status_var, style="Muted.TLabel").grid(row=0, column=3)
        ttk.Checkbutton(
            filter_frame, text="Show completed", variable=self.show_completed_var,
            command=self.refresh_tree,
        ).grid(row=0, column=4, padx=(14, 0))

    def _build_session(self, outer: ttk.Frame) -> None:
        ttk.Frame(outer, height=1, style="Divider.TFrame").grid(
            row=3, column=0, sticky="ew", pady=(8, 11)
        )
        session = ttk.Frame(outer)
        session.grid(row=4, column=0, sticky="ew")
        session.columnconfigure(0, weight=1)
        self.session_label = ttk.Label(
            session, textvariable=self.session_name_var, width=1,
            style="Session.TLabel",
        )
        self.session_label.grid(row=0, column=0, sticky="ew")
        self.session_tip = ToolTip(self.session_label)
        self.session_clock = ttk.Label(
            session, textvariable=self.session_time_var, style="Clock.TLabel"
        )
        self.session_clock.grid(row=0, column=1, padx=12)
        self.timer_controls = ttk.Frame(session)
        self.timer_controls.grid(row=0, column=2, sticky="e")
        self.session_actions = ttk.Frame(self.timer_controls)
        self.session_actions.grid(row=0, column=0, sticky="e")
        for label, command in (
            ("Show", self.show_running_timer),
            ("Stop timer", self.stop_running_timer),
            ("Reallocate time…", self.reallocate_time_selected),
        ):
            ttk.Button(self.session_actions, text=label, command=command).pack(
                side="left", padx=(5, 0)
            )
        self.resume_button = ttk.Button(self.timer_controls, text="Resume", command=self.resume_last_timer)
        self.resume_button.grid(row=0, column=0, sticky="e")
        self.resume_button.grid_remove()
        self.session_actions.grid_remove()
        self.session_details = ttk.Label(
            session, textvariable=self.idle_status_var, style="Small.TLabel", width=1
        )
        self.session_details.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(3, 4))
        self.session_details.bind(
            "<Configure>", lambda event: self.session_details.configure(wraplength=max(1, event.width - 4))
        )
        session.bind("<Configure>", self.layout_session)

    def _build_status(self, outer: ttk.Frame) -> None:
        status_frame = ttk.Frame(outer)
        status_frame.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        status_frame.columnconfigure(0, weight=1)
        status = ttk.Label(status_frame, textvariable=self.status_var, width=1, style="Small.TLabel")
        status.grid(row=0, column=0, sticky="ew")
        self.status_tip = ToolTip(status, self.status_var.get())
        self.status_var.trace_add("write", self.on_status_changed)
        self.show_added_button = ttk.Button(status_frame, text="Show task", command=self.show_added_task)
        self.show_added_button.grid(row=0, column=1, padx=(0, 8))
        self.show_added_button.grid_remove()
        self.undo_button = ttk.Button(status_frame, text="Undo", command=self.undo_delete)
        self.undo_button.grid(row=0, column=1, padx=(0, 8))
        self.undo_button.grid_remove()
        connection_frame = ttk.Frame(status_frame)
        connection_frame.grid(row=0, column=2, sticky="e")
        self.config_status_label = ttk.Label(
            connection_frame,
            textvariable=self.config_status_var, style="Small.TLabel",
            cursor="hand2",
        )
        self.config_status_label.grid(row=0, column=0, sticky="w")
        self.config_status_label.bind(
            "<Button-1>",
            lambda event: self.open_status_file(
                self.config_store.path,
                "config.json",
            ),
        )
        self.config_status_tooltip = ToolTip(self.config_status_label)
        self.todo_status_label = ttk.Label(
            connection_frame,
            textvariable=self.todo_status_var, style="Small.TLabel",
            cursor="hand2",
        )
        self.todo_status_label.grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.todo_status_label.bind(
            "<Button-1>",
            lambda event: self.open_status_file(
                self.path_var.get().strip(),
                "todo.txt",
            ),
        )
        self.todo_status_tooltip = ToolTip(self.todo_status_label)
        self.archive_status_label = ttk.Label(
            connection_frame,
            textvariable=self.archive_status_var, style="Small.TLabel",
            cursor="hand2",
        )
        self.archive_status_label.grid(row=0, column=2, sticky="w", padx=(12, 0))
        self.archive_status_label.bind(
            "<Button-1>",
            lambda event: self.open_status_file(
                self.archive_path_var.get().strip(),
                "archive.txt",
            ),
        )
        self.archive_status_tooltip = ToolTip(self.archive_status_label)
        self.legacy_review_button = ttk.Button(
            connection_frame, text="Review old files",
            command=lambda: messagebox.showwarning(APP_TITLE, self.legacy_review, parent=self.root),
        )
        self.legacy_review_button.grid(row=0, column=3, padx=(10, 0))
        self.legacy_review_button.grid_remove()

    def layout_session(self, event: tk.Event) -> None:
        # At large text sizes, put the actions beside the detail line to leave room for the title.
        compact = event.width < self.root.winfo_fpixels("7.5i")
        self.session_label.grid_configure(columnspan=2 if compact else 1)
        self.session_clock.grid_configure(
            column=2 if compact else 1, sticky="e", padx=0 if compact else 12
        )
        self.timer_controls.grid_configure(row=1 if compact else 0)
        self.session_details.grid_configure(columnspan=2 if compact else 3)

    def update_shortcuts(self) -> None:
        if self.show_shortcuts_var.get():
            self.shortcut_frame.grid()
        else:
            self.shortcut_frame.grid_remove()

    def on_status_changed(self, *_args) -> None:
        self.status_tip.set_text(self.status_var.get())
        self.deleted_task = None
        self.undo_button.grid_remove()
        self.hidden_addition = None
        self.show_added_button.grid_remove()

    def show_added_task(self) -> None:
        if self.hidden_addition is not None:
            self.reveal_task(self.hidden_addition)

    def reveal_task(self, item: TodoItem) -> None:
        if item.completed:
            self.show_completed_var.set(True)
        if not self.item_matches_project_filter(item, self.project_filter_terms()):
            self.clear_project_filter()
        self.refresh_tree(select_item_id=item.id)
        self.tree.focus_set()

    def focus_filter(self) -> None:
        self.project_filter_entry.focus_set()
        self.project_filter_entry.selection_range(0, "end")

    def focus_results(self, _event=None) -> str:
        rows = self.tree.get_children()
        if rows:
            selected = self.tree.selection()
            target = selected[0] if selected else rows[0]
            self.tree.selection_set(target)
            self.tree.focus(target)
            self.tree.see(target)
        self.tree.focus_set()
        return "break"

    def leave_filter(self, _event=None) -> str:
        self.clear_project_filter()
        return self.focus_results()

    def open_task_menu(self, event=None) -> str:
        self.hide_tree_tip()
        if event is not None:
            if self.tree.identify_region(event.x, event.y) != "cell":
                return "break"
            target = self.tree.identify_row(event.y)
            self.tree.selection_set(target)
            self.tree.focus(target)
            x, y = event.x_root, event.y_root
        else:
            item = self.selected_item()
            if not item:
                return "break"
            self.tree.see(item.id)
            bounds = self.tree.bbox(item.id, "task")
            if not bounds:
                return "break"
            x = self.tree.winfo_rootx() + bounds[0]
            y = self.tree.winfo_rooty() + bounds[1] + bounds[3]
        self.tree.focus_set()
        try:
            self.task_menu.tk_popup(x, y)
        finally:
            self.task_menu.grab_release()
        return "break"

    def copy_task_line(self) -> None:
        item = self.selected_item()
        if item:
            self.root.clipboard_clear()
            self.root.clipboard_append(serialize_todo_line(item))
            self.status_var.set("Copied todo.txt line.")

    def hide_tree_tip(self, _event=None) -> None:
        if self.tree_tip_after is not None:
            self.tree.after_cancel(self.tree_tip_after)
            self.tree_tip_after = None
        self.tree_tip.hide()
        self.tree_tip.set_text("")

    def queue_tree_tip(self, event: tk.Event) -> None:
        self.hide_tree_tip()

        def show() -> None:
            self.tree_tip_after = None
            column = self.tree_column_from_event(event)
            region = self.tree.identify_region(event.x, event.y)
            if region == "heading" and column:
                text = COLUMN_TIPS[column]
            elif region == "cell" and column in ("projects", "task", "due"):
                item_id = self.tree.identify_row(event.y)
                if not item_id:
                    return
                item = self.store.get_by_id(item_id)
                if column == "due":
                    if not item.due_date:
                        return
                    overdue = not item.completed and item.due_date < self.today_string()
                    text = f"Overdue since {item.due_date}" if overdue else f"Due {item.due_date}"
                else:
                    text = item.description
            else:
                return
            self.tree_tip.set_text(text)
            self.tree_tip.show(event)

        self.tree_tip_after = self.tree.after(500, show)

    def _bind_shortcuts(self) -> None:
        self.bind_app_shortcut("find_task", self.focus_filter)
        self.bind_app_shortcut("open_file", self.choose_file)
        self.bind_app_shortcut("save_file", self.save_file)
        self.bind_app_shortcut("reload_file", self.reload_file)
        self.bind_app_shortcut(
            "new_task",
            lambda: self.quick_add_entry.focus_set(),
        )
        self.bind_tree_shortcut("edit_task", self.edit_selected)
        self.bind_tree_shortcut("delete_task", self.delete_selected)
        self.bind_tree_shortcut("increase_priority", self.increase_priority)
        self.bind_tree_shortcut("decrease_priority", self.decrease_priority)
        self.bind_tree_shortcut("clear_priority", self.clear_priority)
        self.bind_tree_shortcut("toggle_complete", self.toggle_complete_selected)
        self.bind_tree_shortcut("toggle_timer", self.toggle_timer_selected)
        self.bind_app_shortcut("adjust_time", self.adjust_time_selected)
        self.bind_app_shortcut("reallocate_time", self.reallocate_time_selected)
        self.bind_app_shortcut("append_note", self.append_note_selected)
        self.bind_app_shortcut("open_first_link", self.open_first_link)
        self.bind_app_shortcut(
            "debug_idle_timeout",
            self.debug_trigger_idle_timeout,
        )

    def bind_app_shortcut(self, action: str, command) -> None:
        for sequence in shortcut_sequences(action):
            self.root.bind(
                sequence,
                lambda event, command=command: command() or "break",
            )

    def bind_tree_shortcut(self, action: str, command) -> None:
        for sequence in shortcut_sequences(action):
            self.tree.bind(
                sequence,
                lambda event, command=command: command() or "break",
            )

    def _bind_activity_tracking(self) -> None:
        for sequence in (
            "<KeyPress>",
            "<ButtonPress>",
            "<ButtonRelease>",
            "<Motion>",
            "<MouseWheel>",
        ):
            self.root.bind_all(
                sequence,
                lambda event: self._record_app_activity(),
                add="+",
            )

    def _record_app_activity(self) -> None:
        self.last_app_activity_at = datetime.now()

    def sync_config_from_state(self) -> None:
        if not self.config.sqlite_file:
            self.config.last_file = self.path_var.get().strip()
            self.config.archive_file = self.archive_path_var.get().strip()
        self.config.project_filter = self.project_filter_var.get().strip()
        self.config.column_widths = self.current_tree_column_widths()
        self.config.window_geometry = self.root.geometry()
        self.config.sort_mode = self.sort_mode
        self.config.column_sort_column = self.column_sort_column
        self.config.column_sort_direction = self.column_sort_direction
        self.config.show_completed = self.show_completed_var.get()
        self.config.idle_timeout_minutes = self.idle_timeout_minutes
        self.config.check_in_interval_minutes = self.check_in_interval_minutes

    def save_current_config(self) -> None:
        self.sync_config_from_state()
        try:
            self.config_store.save(self.config)
        except OSError as exc:
            self.status_var.set(f"Could not save settings. {exc}")
        self.update_connection_status()

    def external_todo_change_message(
        self,
        change: TodoFileChange,
        action_text: str,
    ) -> str:
        task_diff = change.task_diff
        summary_parts = []
        if task_diff.modified_tasks:
            summary_parts.append(
                f"{len(task_diff.modified_tasks)} modified task(s)"
            )
        if task_diff.added_tasks:
            summary_parts.append(f"{len(task_diff.added_tasks)} added task(s)")
        if task_diff.removed_tasks:
            summary_parts.append(
                f"{len(task_diff.removed_tasks)} removed task(s)"
            )
        if task_diff.unmatched_added_lines:
            summary_parts.append(
                f"{len(task_diff.unmatched_added_lines)} unmatched added line(s)"
            )
        if task_diff.unmatched_removed_lines:
            summary_parts.append(
                f"{len(task_diff.unmatched_removed_lines)} "
                "unmatched removed line(s)"
            )
        if not summary_parts:
            summary_parts.append(
                f"{change.added_lines} added line(s), "
                f"{change.removed_lines} removed line(s)"
            )

        detail_lines: list[str] = []
        for item in task_diff.modified_tasks[:3]:
            if item.shadow_item.description == item.disk_item.description:
                detail_lines.append(f"- Modified: {item.disk_item.description}")
            else:
                detail_lines.append(
                    "- Modified: "
                    f"{item.shadow_item.description} -> {item.disk_item.description}"
                )
        for item in task_diff.added_tasks[:2]:
            detail_lines.append(f"- Added: {item.description}")
        for item in task_diff.removed_tasks[:2]:
            detail_lines.append(f"- Removed: {item.description}")

        shown_details = len(detail_lines)
        total_details = (
            len(task_diff.modified_tasks)
            + len(task_diff.added_tasks)
            + len(task_diff.removed_tasks)
        )
        if total_details > shown_details:
            detail_lines.append(
                f"- {total_details - shown_details} more task-level change(s)"
            )

        details = ""
        if detail_lines:
            details = "\n\nTask-level changes:\n" + "\n".join(detail_lines)

        return (
            "todo.txt changed outside TodoTimerTXT.\n\n"
            f"File: {change.todo_path}\n"
            f"Detected changes: {', '.join(summary_parts)}."
            f"{details}\n\n"
            f"{action_text}"
        )

    def accept_current_todo_file_as_baseline(self) -> None:
        """Stores the current todo.txt file as the external-change baseline."""
        if self.store.path is None or self.legacy_file_blocked():
            return
        self.todo_save_pending = False
        self.deleted_task = None
        try:
            self.todo_shadow.write_baseline(self.store.path, self.store.loaded_content)
        except OSError as exc:
            messagebox.showwarning(
                APP_TITLE,
                f"Could not save the baseline for the next launch.\n{exc}",
                parent=self.root,
            )
        self.next_external_todo_check_at = (
            datetime.now() + timedelta(seconds=EXTERNAL_TODO_CHECK_SECONDS)
        )

    def legacy_file_blocked(self, error: MigrationMarkerError | None = None) -> bool:
        """Stop using a migrated list until an explicit open succeeds.

        Args:
            error: A marker detected by a late storage check, if any.

        Returns:
            True when the current list must not be changed or reloaded in place.
        """
        if self.config.pending_private:
            self.status_var.set("Private upgrade paused. Use Tools > Connect private library.")
            return True
        if isinstance(self.store, SQLiteStore):
            if self.store.waiting_for_importer:
                self.status_var.set("Waiting for timer recovery. Use Tools > Sync now.")
                return True
            if self.store.pending or self.config.pending_migration:
                self.status_var.set("Resolve the pending timer before editing. Use File > Reload.")
                return True
            return False
        if self.migration_blocked:
            self.status_var.set("List protected. Open a different list to continue.")
            return True
        if error is None:
            if self.store.path is None:
                return False
            try:
                check_legacy_file(self.store.path)
                return False
            except MigrationMarkerError as exc:
                error = exc

        self.migration_blocked = True
        now = datetime.now()
        running = self.store.running_items()
        for item in running:
            self.finish_worked_today_segment(item, now)
            item.stop_timer(now)
        self.todo_save_pending = self.store.has_unsaved_changes
        self.status_var.set("List protected. No further changes will be saved to this file.")
        if self.store.path:
            self.refresh_tree()
        message = (
            f"{error}\n\nThis list may have been upgraded on another computer. "
            "Use File > Open local list on the computer where you upgraded, "
            "or open a different text list."
        )
        if running:
            message += "\nThe timer was stopped in this window only."
        if self.todo_save_pending:
            if messagebox.askyesno(
                APP_TITLE,
                message + "\n\nSave your unsaved work to a separate recovery file? "
                "You can also do this later with File > Save.",
                parent=self.root,
            ):
                self.save_recovery_copy()
        else:
            messagebox.showwarning(APP_TITLE, message, parent=self.root)
        return True

    def save_recovery_copy(self) -> bool:
        """Write the protected in-memory list to a new file, never its original."""
        path = filedialog.asksaveasfilename(
            title="Save recovery copy",
            initialfile=f"{self.store.path.stem}_recovery_{datetime.now():%Y_%m_%d_%H_%M_%S}.txt",
            defaultextension=".txt",
            filetypes=self.text_filetypes(),
            confirmoverwrite=False,
            parent=self.root,
        )
        if not path:
            return False
        destination = Path(path)
        try:
            check_legacy_file(destination)
            if destination.resolve() == self.store.path.resolve():
                raise ValueError("Choose a different filename for the recovery copy.")
            content = self.store.serialize_content()
            with destination.open("x", encoding="utf-8") as output:
                output.write(content)
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_TITLE, f"Could not save recovery copy.\n{exc}", parent=self.root)
            return False
        self.todo_save_pending = False
        self.status_var.set(f"Recovery copy saved to {destination}")
        return True

    def confirm_todo_save_target_is_current(self) -> bool:
        """Return False after a reload or cancellation."""
        self.ensure_file_loaded()
        if self.legacy_file_blocked():
            return False
        if not self.store.path.exists():
            recreate = messagebox.askyesno(
                APP_TITLE,
                f"The open file is missing. Recreate it?\n{self.store.path}",
                parent=self.root,
            )
            if not recreate:
                self.refresh_tree()
                self.status_var.set("The file is missing. Changes are still unsaved.")
            return recreate and not self.legacy_file_blocked()
        change = self.todo_shadow.detect_external_change(
            self.store.path, self.store.loaded_content
        )
        if change is None:
            return True
        if self.accept_safe_external_time_change(change):
            return False

        choice = messagebox.askyesnocancel(
            APP_TITLE,
            self.external_todo_change_message(
                change,
                (
                    "Yes: reload todo.txt from disk and cancel this save.\n"
                    "No: overwrite todo.txt with the current app state.\n"
                    "Cancel: keep current app changes unsaved."
                ),
            ),
            parent=self.root,
        )
        if self.legacy_file_blocked():
            return False
        if choice is True:
            self.reload_external_change(change)
            self.status_var.set("Reloaded todo.txt after external changes.")
            return False
        if choice is False:
            if self.store.path.read_text(encoding="utf-8-sig") != change.disk_content:
                raise OSError("The file changed again. Review the latest changes and retry.")
            return True
        self.refresh_tree()
        self.status_var.set(
            "Save canceled; current app changes are still unsaved."
        )
        return False

    def accept_safe_external_time_change(self, change: TodoFileChange) -> bool:
        """Auto-reload lastworked only when no timer or pending local edit is at risk."""
        if self.store.running_items():
            return False
        if not self.todo_shadow.diff_can_auto_accept_without_merge_base(
            change.task_diff
        ):
            return False
        if self.store.has_unsaved_changes:
            return False

        self.reload_external_change(change)
        self.status_var.set("Accepted external time-only todo.txt change.")
        return True

    def reload_external_change(self, change: TodoFileChange) -> None:
        self.store.load_content(change.todo_path, change.disk_content)
        self.restore_daily_timers()
        self.accept_current_todo_file_as_baseline()
        self.refresh_tree()

    def confirm_pending_edits(self) -> bool:
        """Check for a late marker and offer recovery before switching lists or closing."""
        if isinstance(self.store, SQLiteStore) and not self.store.has_unsaved_changes:
            return True
        if not self.migration_blocked and self.legacy_file_blocked():
            return not self.todo_save_pending
        if self.migration_blocked:
            if not self.todo_save_pending:
                return True
            choice = messagebox.askyesnocancel(
                APP_TITLE,
                "Save a separate recovery copy before leaving this protected list?\n"
                "No discards unsaved work. Cancel keeps this window open.",
                default=messagebox.CANCEL, parent=self.root,
            )
            return self.save_recovery_copy() if choice else choice is False
        if not self.store.has_unsaved_changes:
            return True
        choice = messagebox.askyesnocancel(
            APP_TITLE,
            "Save your pending changes? Choose No to discard them or Cancel to stay.",
            parent=self.root,
        )
        if choice is None:
            return False
        if not choice:
            return True
        try:
            return self.save_todo_file()
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self.root)
            return False

    def save_todo_file(self, **timer_action) -> bool:
        """Save edits to the active store only, returning False on cancellation or rollback.

        Args:
            **timer_action: SQLiteStore.save options for a timer change or undo
                committed with the edited rows. Text mode updates items directly.
        """
        if isinstance(self.store, SQLiteStore):
            try:
                self.store.save(**timer_action)
                return True
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.refresh_tree()
                messagebox.showerror(APP_TITLE, f"Could not save the change to your local list.\n{exc}",
                                     parent=self.root)
                return False
        try:
            if not self.confirm_todo_save_target_is_current():
                if not self.migration_blocked:
                    self.todo_save_pending = self.store.has_unsaved_changes
                return False
            self.store.save()
        except MigrationMarkerError as exc:
            self.legacy_file_blocked(exc)
            return False
        except (OSError, ValueError):
            self.todo_save_pending = True
            self.refresh_tree()
            self.status_var.set("Changes are unsaved. Use Save to retry.")
            raise
        self.accept_current_todo_file_as_baseline()
        return True

    def check_for_external_todo_changes_if_due(self) -> None:
        """Check text edits or, during the pilot, compare retired files read-only."""
        if isinstance(self.store, SQLiteStore):
            store = self.store
            if (self.upgrade_mode not in ("pilot", "paused") or self.checking_originals
                    or datetime.now() < self.next_external_todo_check_at or not self.config.last_file):
                return
            self.next_external_todo_check_at = datetime.now() + timedelta(seconds=EXTERNAL_TODO_CHECK_SECONDS)
            identity = store.sessions.library_id
            fingerprints = self.config.legacy_fingerprints
            todo = Path(self.config.last_file)
            archive = Path(self.config.archive_file) if self.config.archive_file else None
            if not store.backup_journal and fingerprints.get("library") != identity:
                return

            def compare():
                if store.backup_journal:
                    journal = json.loads((store.backup_journal / "manifest.json").read_text(encoding="utf-8"))
                    sources = journal["sources"]
                    if Path(sources["todo"]["path"]) != todo.absolute():
                        return ""
                    expected = {"library": identity, "todo": sources["todo"]["sha256"],
                                "archive": sources["archive"]["sha256"] if sources["archive"] else None}
                else:
                    expected = fingerprints
                return review_source(todo, archive, expected)

            def finished(result):
                self.checking_originals = False
                if self.store is not store:
                    return
                if result:
                    self.legacy_review = (f"{result}\nYour current list is unchanged. Compare the old files "
                                          "with your backup before copying any missing work.")
                    self.legacy_review_button.grid()
                else:
                    self.legacy_review = ""
                    self.legacy_review_button.grid_remove()

            self.checking_originals = True
            self.run_in_background(compare, finished)
            return
        if (
            self.store.path is None
            or self.migration_blocked
            or self.external_todo_change_prompt_open
            or datetime.now() < self.next_external_todo_check_at
        ):
            return

        self.next_external_todo_check_at = (
            datetime.now() + timedelta(seconds=EXTERNAL_TODO_CHECK_SECONDS)
        )
        if self.legacy_file_blocked() or self.store.has_unsaved_changes:
            return
        change = self.todo_shadow.detect_external_change(
            self.store.path, self.store.loaded_content
        )
        if change is None:
            return
        if self.accept_safe_external_time_change(change):
            return

        self.external_todo_change_prompt_open = True
        try:
            should_reload = messagebox.askyesno(
                APP_TITLE,
                self.external_todo_change_message(
                    change,
                    "Reload todo.txt from disk now?",
                ),
                parent=self.root,
            )
            if self.legacy_file_blocked():
                return
            if should_reload:
                self.reload_external_change(change)
                self.status_var.set("Reloaded todo.txt after external changes.")
            else:
                self.status_var.set(
                    "External todo.txt changes detected; save will ask before "
                    "overwriting."
                )
        finally:
            self.external_todo_change_prompt_open = False

    def roll_over_worked_today_if_date_changed(
        self,
        now: datetime | None = None,
    ) -> bool:
        current = now or datetime.now()
        if isinstance(self.store, SQLiteStore):
            if self.store.day == current.date():
                return False
            self.store.reload()
            return True
        today = current.date().isoformat()
        if self.config.worked_today_date == today:
            return False

        self.config.worked_today_date = today
        self.config.worked_today_seconds = {}
        midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
        self.config.worked_today_active_started_at = {
            self.worked_today_task_signature(item): format_timestamp(
                max(midnight, item.timer_started_at)
            )
            for item in self.store.running_items()
        }
        return True

    @staticmethod
    def worked_today_task_signature(item: TodoItem) -> str:
        return f"tid:{item.id}"

    def migrate_daily_totals(self) -> None:
        """Use a legacy description key only when it identifies a single task."""
        totals = self.config.worked_today_seconds
        starts = self.config.worked_today_active_started_at
        if not any(key.startswith("[") for key in totals.keys() | starts.keys()):
            return
        matches: dict[str, list[TodoItem]] = {}
        for item in self.store.items:
            matches.setdefault(item.legacy_time_key, []).append(item)
        for old_key, items in matches.items():
            if len(items) == 1:
                new_key = self.worked_today_task_signature(items[0])
                for values in (totals, starts):
                    if old_key in values and new_key not in values:
                        values[new_key] = values.pop(old_key)

    def current_worked_today_seconds(
        self,
        item: TodoItem,
        now: datetime | None = None,
    ) -> int:
        current = now or datetime.now()
        if isinstance(self.store, SQLiteStore):
            return self.store.worked_today(item, current)
        self.roll_over_worked_today_if_date_changed(current)
        key = self.worked_today_task_signature(item)
        total = self.config.worked_today_seconds.get(key, 0)
        started_at = parse_timestamp(
            self.config.worked_today_active_started_at.get(key)
        )
        if started_at is not None and item.timer_started_at is not None:
            total += max(0, int((current - started_at).total_seconds()))
        return total

    def total_worked_today_seconds(
        self,
        now: datetime | None = None,
    ) -> int:
        current = now or datetime.now()
        return sum(
            self.current_worked_today_seconds(item, now=current)
            for item in self.store.items
        )

    def start_worked_today_segment(
        self,
        item: TodoItem,
        now: datetime,
    ) -> None:
        self.roll_over_worked_today_if_date_changed(now)
        key = self.worked_today_task_signature(item)
        self.config.worked_today_active_started_at.setdefault(
            key,
            format_timestamp(now),
        )

    def finish_worked_today_segment(
        self,
        item: TodoItem,
        now: datetime,
    ) -> None:
        if isinstance(self.store, SQLiteStore):
            return
        self.roll_over_worked_today_if_date_changed()
        key = self.worked_today_task_signature(item)
        started_at = parse_timestamp(
            self.config.worked_today_active_started_at.pop(key, None)
        )
        if started_at is None:
            return

        elapsed = max(0, int((now - started_at).total_seconds()))
        total = self.config.worked_today_seconds.get(key, 0) + elapsed
        if total:
            self.config.worked_today_seconds[key] = total
        else:
            self.config.worked_today_seconds.pop(key, None)

    def set_worked_today_total(
        self,
        item: TodoItem,
        total_seconds: int,
        now: datetime,
    ) -> None:
        self.roll_over_worked_today_if_date_changed(now)
        key = self.worked_today_task_signature(item)
        total = max(0, int(total_seconds))
        if total:
            self.config.worked_today_seconds[key] = total
        else:
            self.config.worked_today_seconds.pop(key, None)

        if item.timer_started_at is not None:
            self.config.worked_today_active_started_at[key] = format_timestamp(now)
        else:
            self.config.worked_today_active_started_at.pop(key, None)

    @staticmethod
    def normalized_tree_column_widths(raw_widths: object) -> dict[str, int]:
        if not isinstance(raw_widths, dict):
            return {}

        widths: dict[str, int] = {}
        for column in TREE_COLUMN_WIDTHS:
            width = raw_widths.get(column)
            if not isinstance(width, int) or isinstance(width, bool):
                continue
            widths[column] = max(
                MIN_TREE_COLUMN_WIDTH,
                min(width, MAX_TREE_COLUMN_WIDTH),
            )
        return widths

    def tree_column_width(self, column: str) -> int:
        width = self.config.column_widths.get(column, TREE_COLUMN_WIDTHS[column])
        return max(width, self.readable_widths.get(column, 0))

    def current_tree_column_widths(self) -> dict[str, int]:
        return {
            column: int(self.tree.column(column, "width"))
            for column in TREE_COLUMN_WIDTHS
        }

    def save_tree_column_widths_if_changed(self) -> None:
        column_widths = self.current_tree_column_widths()
        if column_widths == self._last_saved_column_widths:
            return

        self.save_current_config()
        self._last_saved_column_widths = column_widths

    def run_in_background(self, work, on_done) -> None:
        """Only the Tk thread may present results, and only outside other dialogs."""
        results = SimpleQueue()

        def worker() -> None:
            try:
                results.put(work())
            except Exception as exc:
                results.put(exc)

        def poll() -> None:
            if self.root.grab_current() is None:
                try:
                    result = results.get_nowait()
                except Empty:
                    pass
                else:
                    on_done(result)
                    return
            self.root.after(150, poll)

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(150, poll)

    def configure_update_source(self) -> None:
        """Persist an explicit source choice before checking it in the background."""
        if self.update_check_running:
            messagebox.showinfo(APP_TITLE, "An update check is already running.", parent=self.root)
            return
        dialog = UpdateSourceDialog(self.root, self.config)
        # The scheduled startup check can fire while wait_window processes events.
        self.update_check_running = True
        try:
            self.root.wait_window(dialog)
        finally:
            self.update_check_running = False
        if dialog.result is None:
            return
        updated = replace(
            self.config,
            update_repository=dialog.result.repository,
            update_branch=dialog.result.branch,
            check_updates_on_startup=dialog.startup.get(),
        )
        try:
            self.config_store.save(updated)
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"Could not save update source:\n{exc}", parent=self.root)
            return
        self.config = updated
        self.check_for_updates()

    def check_for_updates(self, *, manual: bool = True) -> None:
        """Check the saved source. Only a manual check may offer to switch branches."""
        if self.update_check_running:
            if manual:
                messagebox.showinfo(
                    APP_TITLE,
                    "An update check is already running.",
                    parent=self.root,
                )
            return

        if not manual and not self.config.check_updates_on_startup:
            return
        self.update_check_running = True
        if manual:
            self.status_var.set("Checking for updates...")
        self.run_in_background(
            lambda: self._check_for_updates_in_background(manual=manual),
            lambda result: self._finish_update_check(result, manual=manual),
        )

    def update_checkout(self, target: str) -> tuple[str, str]:
        """Return (current branch, local target SHA or empty if absent).

        Args:
            target: Local branch name without the refs/heads/ prefix.

        Raises:
            RuntimeError: The app is not at the root of a branch checkout.
        """
        root = run_git_command(self.repo_path, ["rev-parse", "--show-toplevel"])
        if Path(root.stdout.strip()).resolve() != self.repo_path:
            raise RuntimeError("Updates require the application's own Git checkout.")
        current = run_git_command(self.repo_path, ["branch", "--show-current"]).stdout.strip()
        if not current:
            raise RuntimeError("Updates require a checked-out branch, not a detached HEAD.")
        refs = run_git_command(self.repo_path, [
            "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", "refs/heads",
        ])
        branches = dict(line.split() for line in refs.stdout.splitlines())
        return current, branches.get(target, "")

    def _check_for_updates_in_background(self, *, manual: bool) -> UpdateCheckResult:
        """Fetch one branch without changing the worktree, Git remotes or FETCH_HEAD.

        Returns:
            A snapshot of the checkout and the exact commit to offer, or an
            empty revision when the selected branch is already up to date.
        """
        source = UpdateSource.parse(self.config.update_repository, self.config.update_branch)
        target = source.local_branch
        current, local = self.update_checkout(target)
        if current != target and not manual:
            raise RuntimeError("Use Help > Check for Updates to switch branches.")

        repository = source.repository
        if "/" in repository:
            repository = f"https://github.com/{repository}.git"
            label = repository
        else:
            # Only pass a remote name to fetch if it really is configured.
            url = run_git_command(self.repo_path, ["remote", "get-url", "--", repository])
            address = url.stdout.strip()
            if "://" in address:
                parsed = urlsplit(address)
                address = f"{parsed.hostname}{parsed.path}"
            else:
                address = address.rsplit("@", 1)[-1]
            label = f"{repository} ({address})"

        # Isolate concurrent checks from other fetches, including another app instance.
        ref = f"refs/todotimertxt/check-{uuid.uuid4().hex}"
        try:
            run_git_command(self.repo_path, [
                "fetch", "--no-write-fetch-head", "--no-tags", "--no-prune",
                "--no-recurse-submodules", "--refmap=", "--", repository,
                f"refs/heads/{source.branch}:{ref}",
            ])
        except RuntimeError as exc:
            # Git's transport diagnostics can contain the remote's credentials.
            raise RuntimeError(
                f"Could not fetch {source.branch} from {label}.\n"
                "Check the repository, branch, connection and Git access."
            ) from exc
        try:
            revision = run_git_command(
                self.repo_path, ["rev-parse", "--verify", f"{ref}^{{commit}}"]
            ).stdout.strip()
        finally:
            run_git_command(self.repo_path, ["update-ref", "-d", ref])
        if local == revision and current == target:
            revision = ""
        elif local != revision:
            base = run_git_command(
                self.repo_path, ["merge-base", local or "HEAD", revision]
            ).stdout.strip()
            if local and base != local:
                if base == revision and current == target:
                    revision = ""
                else:
                    raise RuntimeError(
                        f"Local {target} cannot fast-forward to {label} / {source.branch}. "
                        "Your local commits have been left intact."
                    )
        if revision:
            try:
                run_git_command(self.repo_path, ["cat-file", "-e", f"{revision}:todo_timer.pyw"])
            except RuntimeError as exc:
                raise RuntimeError(
                    f"No todo_timer.pyw found on {label} / {source.branch}."
                ) from exc
        return UpdateCheckResult(source, label, current, local, revision)

    def _finish_update_check(
        self, result: UpdateCheckResult | Exception, *, manual: bool
    ) -> None:
        self.update_check_running = False
        if isinstance(result, Exception):
            if not manual:
                return
            self.status_var.set("Could not check for updates.")
            messagebox.showerror(
                APP_TITLE,
                f"Could not check for updates:\n\n{result}",
                parent=self.root,
            )
            return

        source = result.source
        details = f"Repository: {result.repository_label}\nBranch: {source.branch}"
        if not result.revision:
            if manual:
                self.status_var.set("TodoTimerTXT is up to date.")
                messagebox.showinfo(
                    APP_TITLE,
                    f"TodoTimerTXT is up to date.\n\n{details}",
                    parent=self.root,
                )
            return

        self.status_var.set("Update available.")
        action = "Install this update"
        warning = "Only run code from a source you trust."
        if result.current_branch != source.local_branch:
            action = f"Switch from {result.current_branch} to {source.local_branch}"
            warning += "\nOlder versions may require Git to switch back."
        if messagebox.askyesno(
            APP_TITLE,
            f"{details}\nCommit: {result.revision}\n\n"
            f"{action} and restart TodoTimerTXT?\n\n{warning}",
            parent=self.root,
            default=messagebox.NO,
        ):
            self.install_update(result)
        else:
            self.status_var.set("Update canceled. Checkout unchanged.")

    def install_update(self, result: UpdateCheckResult) -> None:
        """Switch or fast-forward to the confirmed commit, then restart the app."""
        try:
            pending = self.store.has_unsaved_changes
            if self.store.path and self.legacy_file_blocked():
                pending = self.todo_save_pending
            if pending or self.quick_add_var.get().strip():
                raise RuntimeError("Finish your pending task edits before updating.")
            if self.report_running:
                raise RuntimeError("Wait for the current report before updating.")
            target = result.source.local_branch
            if self.update_checkout(target) != (result.current_branch, result.local_revision):
                raise RuntimeError("The checkout changed. Check for updates again.")
            tracked_changes = run_git_command(
                self.repo_path,
                ["status", "--porcelain", "--untracked-files=no"],
            ).stdout.strip()
            if tracked_changes:
                self.status_var.set("Update blocked by local changes.")
                messagebox.showwarning(
                    APP_TITLE,
                    "TodoTimerTXT cannot update while tracked local changes "
                    "are present.\n\nCommit, stash, or discard those changes, "
                    "then try again.",
                    parent=self.root,
                )
                return

            self.status_var.set("Updating TodoTimerTXT...")
            self.root.update_idletasks()
            if result.current_branch != target:
                switch = ["switch", "--no-overwrite-ignore", "--no-guess"]
                if result.local_revision:
                    switch.append(target)
                else:
                    switch.extend(["--no-track", "-c", target, result.revision])
                run_git_command(self.repo_path, switch)
            if result.local_revision and result.local_revision != result.revision:
                run_git_command(self.repo_path, [
                    "merge", "--ff-only", "--no-overwrite-ignore", result.revision,
                ])
        except RuntimeError as exc:
            self.status_var.set("Update failed.")
            messagebox.showerror(
                APP_TITLE,
                f"Could not update TodoTimerTXT:\n\n{exc}",
                parent=self.root,
            )
            return

        script_path = Path(__file__).resolve()
        restart_options: dict[str, object] = {"cwd": str(self.repo_path)}
        if sys.platform.startswith("win"):
            restart_options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            self.save_close_state()
            subprocess.Popen([sys.executable, str(script_path)], **restart_options)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.status_var.set("Updated, but restart failed.")
            messagebox.showerror(
                APP_TITLE,
                f"TodoTimerTXT updated, but could not restart:\n\n{exc}",
                parent=self.root,
            )
            return

        self._closing = True
        self.root.destroy()

    def show_about(self) -> None:
        messagebox.showinfo(
            APP_TITLE,
            (
                "TodoTimerTXT\n\n"
                "Task timing with text files or a local task list.\n\n"
                "In text mode, each task line can include:\n"
                "  spent:HH:MM:SS\n"
                "  lastworked:YYYY-MM-DD-HH-MM-SS\n"
                "  active:YYYY-MM-DD-HH-MM-SS\n\n"
                "Shortcuts:\n"
                f"  {shortcut_label('open_file')} open file\n"
                f"  {shortcut_label('edit_task')} edit\n"
                f"  {shortcut_label('increase_priority')} / "
                f"{shortcut_label('decrease_priority')} change priority\n"
                f"  {shortcut_label('toggle_timer')} start/stop timer\n"
                f"  {shortcut_label('adjust_time')} adjust tracked time\n"
                f"  {shortcut_label('reallocate_time')} reallocate active time\n"
                f"  {shortcut_label('append_note')} append note\n"
                f"  {shortcut_label('open_first_link')} open first link\n"
                "  Reports include matching archive and open tasks.\n"
            ),
            parent=self.root,
        )

    @staticmethod
    def local_list_folder() -> Path:
        """Return the user's local data directory for lists, outside roaming settings."""
        if sys.platform == "win32":
            data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        elif sys.platform == "darwin":
            data = Path.home() / "Library" / "Application Support"
        else:
            data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        return data / APP_TITLE / "lists"

    def offer_list_upgrade(self, *, startup: bool = False, preview: TodoStore | None = None) -> None:
        """Upgrade the current list in a new private location after explicit approval.

        Args:
            startup: Leave timer recovery to the startup callback so it runs only once.
            preview: Unselected text list in the pilot. Do not accept a new
                baseline or resolve its timer until a storage choice is made.
        """
        if self.upgrade_mode == "paused":
            self.status_var.set("New upgrades are paused. Your current list is unchanged.")
            return
        store = preview or self.store
        if self.config.sqlite_file or not store.path or (not preview and self.legacy_file_blocked()):
            return
        if self.store.has_unsaved_changes or self.quick_add_var.get().strip():
            self.status_var.set("Finish your draft and save any changes before upgrading.")
            return
        source = store.path.absolute()
        archive = None
        if preview:
            archive = TodoStore()
            if self.config.archive_file:
                check_import_source(Path(self.config.archive_file))
                archive.load(self.config.archive_file)
        dialog = UpgradeListDialog(self.root, store, self.config.archive_file, preview_archive=archive)
        self.root.wait_window(dialog)
        if not store.path or store.path.absolute() != source:
            return
        if dialog.result == "keep":
            if preview:
                self.open_file(str(source))
                return
            self.status_var.set("Still using text files. You can upgrade later from the File menu.")
            if str(source) not in self.config.keep_text_files:
                self.config.keep_text_files.append(str(source))
                self.save_current_config()
        elif dialog.result == "upgrade" and (preview or not self.legacy_file_blocked()):
            if archive and archive.path and archive.path.read_text(encoding="utf-8-sig") != archive.loaded_content:
                raise TodoFormatError("The archive changed during the preview. Review it before upgrading.")
            stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
            path = self.local_list_folder() / f"tasks_{uuid.uuid4().hex[:8]}_{stamp}.sqlite3"
            self.status_var.set("Backing up and checking your task list...")
            self.root.update_idletasks()
            self.open_sqlite(path, action="convert", startup=startup, preview=preview)

    def back_up_local_list(self, *, final: bool = False) -> None:
        """Report snapshot failures separately from saving the user's local work.

        Args:
            final: Save outstanding changes before a list switch, exit or restart.
        """
        if not isinstance(self.store, SQLiteStore):
            return
        try:
            retrying = self.store.backup_error
            self.store.back_up_changes(datetime.now(), final=final)
            if retrying and not self.store.backup_error:
                self.status_var.set("Automatic backup succeeded.")
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
            self.store.backup_error = str(exc)
            self.status_var.set("Saved locally. Automatic backup failed. Use File > Back up local list.")
            if final:
                messagebox.showwarning(
                    APP_TITLE, "Your work is saved on this computer, but the automatic backup "
                    f"failed. Check the original list's folder.\n\n{exc}", parent=self.root,
                )

    def choose_sqlite(self, action: str) -> None:
        """Select or back up a local list outside the guided upgrade flow.

        Args:
            action: File menu command: new, open, restore or backup.
        """
        if self.config.pending_migration:
            if action not in ("open", "restore"):
                self.status_var.set("Finish upgrading with File > Reload, or open a restored list.")
                return
            if not messagebox.askyesno(
                APP_TITLE, "Leave the unfinished upgrade and open a different list?\n\n"
                "Your original files and backups will be kept.",
                default=messagebox.NO, parent=self.root,
            ):
                return
        if action == "backup":
            folder = filedialog.askdirectory(title="Back up local list", parent=self.root)
            if folder:
                try:
                    stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
                    path = Path(folder) / f"{self.store.path.stem}_backup_{stamp}.sqlite3"
                    copy_database(self.store.path, path)
                    self.status_var.set(f"Backup saved to {path}")
                except (OSError, ValueError, sqlite3.Error) as exc:
                    messagebox.showerror(APP_TITLE, f"Could not back up list.\n{exc}", parent=self.root)
            return
        if self.store.running_items() and not (
            isinstance(self.store, SQLiteStore) and self.store.pending
        ):
            messagebox.showwarning(APP_TITLE, "Stop the current timer before switching lists.",
                                   parent=self.root)
            return
        folder = self.local_list_folder()
        options = {
            "parent": self.root, "filetypes": [("TodoTimerTXT list", "*.sqlite3 *.db")],
            "initialdir": str(folder if folder.is_dir() else self.config_store.path.parent),
        }
        if action in ("open", "restore"):
            title = "Select a backup to restore" if action == "restore" else "Open local list"
            path = filedialog.askopenfilename(title=title, **options)
        else:
            path = filedialog.asksaveasfilename(
                title="Create a local list outside Dropbox",
                defaultextension=".sqlite3", initialfile="todotimer.sqlite3",
                confirmoverwrite=False, **options,
            )
        if not path or not self.confirm_pending_edits():
            return
        if action == "restore":
            if not messagebox.askyesno(
                APP_TITLE, f"Restore {Path(path).name} to a new local list?\n\n"
                "The backup and any newer files will be kept. Unsent work may be missing. "
                "Background sync will be off.", default="no", parent=self.root,
            ):
                return
            stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
            destination = folder / f"restored_{uuid.uuid4().hex[:8]}_{stamp}.sqlite3"
            try:
                copy_database(Path(path), destination, restore=True,
                              expected_id=self.config.sqlite_library_id)
            except (ValueError, OSError, sqlite3.Error) as exc:
                messagebox.showerror(APP_TITLE, f"Could not restore this backup.\n{exc}", parent=self.root)
                return
            self.open_sqlite(destination)
            return
        self.open_sqlite(Path(path), action=action)

    def import_settings(self, source: TodoStore | None = None) -> AppConfig:
        """Map the text view's temporary row IDs back to keys the importer can match."""
        totals = self.config.worked_today_seconds.copy()
        starts = self.config.worked_today_active_started_at.copy()
        for item in (source or self.store).items:
            if not item.task_id:
                key = self.worked_today_task_signature(item)
                for values in (totals, starts):
                    if key in values:
                        values[item.legacy_time_key] = values.pop(key)
        # A close cutoff already ends the saved segment. Today's text view
        # may have started a provisional new segment at midnight.
        return replace(self.config, worked_today_seconds=totals,
                       worked_today_active_started_at={} if self.config.last_closed_at else starts)

    def open_sqlite(self, path: Path, *, action: str = "open", startup: bool = False,
                    preview: TodoStore | None = None) -> None:
        """Activate a verified database without falling back to the previous text list.

        Args:
            path: Local desktop library path.
            action: Open an existing library, create a new one, or convert the current list.
            startup: Require the remembered identity and defer recovery until Tk is visible.
            preview: Verified text selection that hasn't been opened for editing.
        """
        if self.config.pending_private:
            self.status_var.set("Resume the private upgrade from Tools > Connect private library.")
            return
        path = path.absolute()
        same = str(path) == self.config.sqlite_file
        try:
            if action == "new" and same:
                raise TodoFormatError("Choose a new name or restore the missing list from backup.")
            if action == "convert":
                if self.upgrade_mode == "paused":
                    raise TodoFormatError("New upgrades are paused.")
                source = preview or self.store
                if source.path.read_text(encoding="utf-8-sig") != source.loaded_content:
                    raise TodoFormatError("The list changed outside the app. Reload before upgrading.")
                archive = Path(self.config.archive_file) if self.config.archive_file else None
                staged = stage_upgrade(source.path, path, archive_path=archive,
                                       as_of=datetime.now().astimezone(), config=self.import_settings(source))
                proof = json.loads((staged.parent / "verified.json").read_text(encoding="utf-8"))
                # A crash from here onward must resume this exact attempt, not the legacy path.
                pending = replace(self.config, sqlite_file=str(path), sqlite_library_id="",
                                  pending_migration=proof["attempt"])
                self.config_store.save(pending)
                self.config = pending
                self.store = TodoStore()
                self.path_var.set(str(path))
                self.archive_path_var.set("")
            resuming = bool(self.config.pending_migration) and (same or action == "convert")
            if resuming:
                promote_upgrade(path, expected_attempt=self.config.pending_migration)
            library = open_library(
                path, create=action == "new",
                expected_id=self.config.sqlite_library_id if same else "",
            )
            updated = replace(
                self.config, sqlite_file=str(path), sqlite_library_id=library.sessions.library_id,
                pending_migration="",
            )
            if resuming:
                mark_converted_list(path)
            if not same:
                self.back_up_local_list(final=True)
            if not startup or resuming:
                self.config_store.save(updated)
            self.config = updated
            self.store = library
            self.legacy_review = ""
            self.legacy_review_button.grid_remove()
            self.next_external_todo_check_at = datetime.min
            self.last_stopped = self.deleted_task = self.hidden_addition = None
            self.undo_button.grid_remove()
            self.check_in_prompt_buckets.clear()
            self.todo_save_pending = self.migration_blocked = False
            self.path_var.set(str(path))
            self.archive_path_var.set("")
            self.refresh_tree()
            self.status_var.set(
                "Upgrade complete. Your live list is on this computer. Your original files were kept."
                if resuming else "Local list opened."
            )
            self.back_up_local_list()
            self.update_connection_status()
            if not startup:
                self.recover_sqlite_timer()
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
            if self.config.pending_migration:
                self.refresh_tree()
                self.update_connection_status()
                detail = ("Upgrade paused. Keep the original files and backups. "
                          "Use File > Reload to retry or open a restored local list.")
            elif preview:
                detail = "Your original files were not replaced. Use File > Reload to choose again."
            elif action == "convert":
                detail = "Your text files are still in use. To retry, choose File > Upgrade this list."
            elif startup:
                detail = "Open the correct local list or a restored copy. Text files were not reopened."
            else:
                detail = "Your current list was not replaced."
            self.status_var.set(detail)
            if startup and self.upgrade_mode in ("pilot", "paused"):
                self.startup_problem = f"{path}\n{exc}"
                self.migration_blocked = True
                return
            heading = ("Could not finish upgrading your task list."
                       if self.config.pending_migration or action == "convert"
                       else "Could not open the local list.")
            messagebox.showerror(APP_TITLE, f"{heading}\n\n{detail}\n\n{exc}", parent=self.root)

    def choose_file(self) -> None:
        path = self.ask_existing_text_file("Open todo.txt", "todo.txt")
        if path:
            self.open_file(path)

    def create_new_file(self) -> None:
        if self.config.pending_migration or (
            isinstance(self.store, SQLiteStore) and self.store.running_items()
        ):
            self.status_var.set("Finish upgrading or stop the timer before creating another list.")
            return
        path = self.ask_save_text_file("Create new todo.txt", "todo.txt")
        if path:
            self.open_file(path)

    def choose_archive_file(self) -> None:
        path = self.ask_existing_text_file("Open archive.txt", "archive.txt")
        if path:
            self.set_archive_file(path)

    def create_new_archive_file(self) -> None:
        path = self.ask_save_text_file("Create new archive.txt", "archive.txt")
        if path:
            self.set_archive_file(path)

    @staticmethod
    def text_filetypes(preferred_name: str | None = None) -> list[tuple[str, str]]:
        filetypes = []
        if preferred_name:
            filetypes.append((f"{preferred_name} files", "*.txt"))
        filetypes.extend([("Text files", "*.txt"), ("All files", "*.*")])
        return filetypes

    def ask_existing_text_file(self, title: str, preferred_name: str) -> str:
        return filedialog.askopenfilename(
            title=title,
            filetypes=self.text_filetypes(preferred_name),
        )

    def ask_save_text_file(
        self,
        title: str,
        initialfile: str,
        allow_existing: bool = False,
    ) -> str:
        path = filedialog.asksaveasfilename(
            title=title,
            defaultextension=".txt",
            initialfile=initialfile,
            filetypes=self.text_filetypes(),
            confirmoverwrite=False,
        )
        if not path:
            return ""
        # The archive chooser may have stayed open while the list migrated.
        if allow_existing and self.store.path:
            check_legacy_file(self.store.path)
        try:
            check_legacy_file(Path(path))
            Path(path).touch(exist_ok=False)
        except FileExistsError:
            if not allow_existing:
                messagebox.showerror(
                    APP_TITLE,
                    "That file already exists. Use Open to select it.",
                    parent=self.root,
                )
                return ""
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"Could not create file.\n{exc}", parent=self.root)
            return ""
        return path

    def set_archive_file(self, path: str) -> None:
        try:
            check_legacy_file(Path(path))
        except MigrationMarkerError as exc:
            messagebox.showwarning(APP_TITLE, str(exc), parent=self.root)
            return
        archive_path = str(Path(path))
        self.archive_path_var.set(archive_path)
        self.config.archive_file = archive_path
        try:
            self.config_store.save(self.config)
        except Exception as exc:
            self.update_connection_status()
            messagebox.showerror(
                APP_TITLE,
                f"Could not save archive file setting:\n{exc}",
                parent=self.root,
            )
            return
        self.update_connection_status()
        self.status_var.set(f"Archive file set to {archive_path}")

    def open_file(self, path: str) -> None:
        if self.config.pending_migration or self.config.pending_private:
            self.status_var.set("Finish upgrading with File > Reload before switching.")
            return
        if isinstance(self.store, SQLiteStore) and self.store.running_items():
            messagebox.showwarning(APP_TITLE, "Stop the timer before opening another list.",
                                   parent=self.root)
            return
        if self.config.sqlite_file and Path(path).resolve() == Path(self.config.sqlite_file).resolve():
            messagebox.showwarning(APP_TITLE, "Use File > Open local list for this file.", parent=self.root)
            return
        try:
            check_legacy_file(Path(path))
            if not self.confirm_pending_edits():
                return
            external_change = self.todo_shadow.detect_external_change(path)
            target = TodoStore() if self.config.sqlite_file else self.store
            if external_change is None:
                target.load(path)
            else:
                target.load_content(
                    external_change.todo_path, external_change.disk_content
                )
            if self.config.sqlite_file:
                self.back_up_local_list(final=True)
                previous = Path(self.config.last_file)
                same_list = previous.resolve() == Path(path).resolve()
                updated = replace(
                    self.config, sqlite_file="", sqlite_library_id="", last_file=str(path),
                    archive_file=self.config.archive_file if same_list else "",
                    last_closed_at=self.config.last_closed_at if same_list else "",
                )
                self.config_store.save(updated)
                self.store = target
                self.config = updated
                self.archive_path_var.set(self.config.archive_file)
                self.last_stopped = self.deleted_task = self.hidden_addition = None
        except MigrationMarkerError as exc:
            if self.store.path == Path(path) or (
                self.store.path is None and path == self.config.last_file.strip()
            ):
                self.path_var.set(path)
                self.legacy_file_blocked(exc)
            else:
                messagebox.showwarning(APP_TITLE, str(exc), parent=self.root)
            return
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_TITLE, f"Could not open {path}.\n{exc}", parent=self.root)
            return
        self.migration_blocked = False
        self.legacy_review = ""
        self.legacy_review_button.grid_remove()
        self.restore_daily_timers()
        self.path_var.set(str(Path(path)))
        self.config.last_file = str(Path(path))
        config_save_error = None
        try:
            self.config_store.save(self.config)
        except Exception as exc:
            config_save_error = exc
        self.accept_current_todo_file_as_baseline()
        self.update_connection_status()
        self.refresh_tree()
        if external_change is not None:
            messagebox.showwarning(
                APP_TITLE,
                self.external_todo_change_message(
                    external_change,
                    (
                        "The current disk version was loaded and is now the "
                        "baseline for future change checks."
                    ),
                ),
                parent=self.root,
            )
        if config_save_error:
            self.status_var.set(
                f"Loaded file, but could not save config: {config_save_error}"
            )
        else:
            self.status_var.set(
                f"Loaded {len(self.store.items)} task(s) from {path}"
            )

    def restore_daily_timers(self) -> None:
        self.migrate_daily_totals()
        now = datetime.now()
        self.roll_over_worked_today_if_date_changed(now)
        self.check_in_prompt_buckets.clear()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            closed_at = parse_timestamp(self.config.last_closed_at)
        except TodoFormatError:
            closed_at = None
        starts = self.config.worked_today_active_started_at
        for item in self.store.items:
            key = self.worked_today_task_signature(item)
            if item.timer_started_at is None:
                starts.pop(key, None)
                continue
            previous = parse_timestamp(starts.get(key))
            start = max(
                midnight, item.timer_started_at, closed_at or midnight, previous or midnight
            )
            starts[key] = format_timestamp(start)

    def recover_sqlite_timer(self) -> None:
        """Resolve the persisted idle, import or close decision for this library once."""
        event = self.store.pending
        if not event or self.config.pending_migration:
            return
        item = self.store.get_by_id(event.tid)
        cutoff = event.cutoff.astimezone().replace(tzinfo=None)
        self.idle_dialog_open = True
        try:
            if event.kind == "idle":
                dialog = IdleTimerDialog(self.root, IdleTimerEvent(
                    item.id, item.description, datetime.now(), cutoff, item.total_elapsed_seconds(cutoff),
                ))
                self.root.wait_window(dialog)
                choice = dialog.result
            elif event.kind == "close":
                dialog = RunningTimerRecoveryDialog(self.root, item, cutoff, datetime.now())
                self.root.wait_window(dialog)
                choice = dialog.result
            else:
                keep = messagebox.askyesno(
                    APP_TITLE, f"Keep the timer running for {item.description}?\n\n"
                    f"No stops it at {cutoff:%Y-%m-%d %H:%M:%S}, when the list was upgraded.",
                    parent=self.root,
                )
                choice = "continue" if keep else "stop_at_import"
            self.store.sessions.resolve(event.id, choice, datetime.now().astimezone())
            self.store.reload()
            self.refresh_tree(select_item_id=item.id)
            self.status_var.set("Timer running." if item.timer_started_at else "Timer stopped.")
        except (OSError, ValueError, sqlite3.Error) as exc:
            messagebox.showerror(APP_TITLE, f"Timer recovery failed. Use File > Reload to retry.\n{exc}",
                                 parent=self.root)
        finally:
            self.idle_dialog_open = False
            self._record_app_activity()

    def recover_left_running_timer(self) -> None:
        if self.store.path is None:
            return

        try:
            closed_at = parse_timestamp(self.config.last_closed_at.strip())
        except TodoFormatError:
            self.clear_last_closed_at()
            return
        if closed_at is None:
            return

        running = self.store.running_items()
        if not running:
            self.clear_last_closed_at()
            return

        item = running[0]
        if item.timer_started_at is None or closed_at < item.timer_started_at:
            self.clear_last_closed_at()
            return

        opened_at = datetime.now()
        if closed_at > opened_at:
            closed_at = opened_at

        dialog = RunningTimerRecoveryDialog(
            self.root,
            item,
            closed_at,
            opened_at,
        )
        self.root.wait_window(dialog)

        try:
            if self.legacy_file_blocked():
                return
            if dialog.result == "stop_at_close":
                self.config.worked_today_active_started_at.pop(
                    self.worked_today_task_signature(item), None
                )
                self.store.stop_timer(item.id, now=closed_at)
                if not self.save_todo_file():
                    return
                self.refresh_tree(select_item_id=item.id)
                self.status_var.set(
                    "Timer was stopped at the previous app close time."
                )
            else:
                self.status_var.set("Timer left running from previous session.")
            self.clear_last_closed_at()
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not recover the running timer:\n{exc}",
                parent=self.root,
            )

    def clear_last_closed_at(self) -> None:
        self.config.last_closed_at = ""
        try:
            self.config_store.save(self.config)
        except OSError as exc:
            self.status_var.set(f"Could not save settings. {exc}")

    def reload_file(self) -> None:
        if self.config.sqlite_file:
            self.open_sqlite(Path(self.config.sqlite_file))
            return
        if (self.choose_startup_list and not self.store.path
                and self.migration_blocked and not self.config.pending_private):
            self.choose_pilot_list()
            if self.store.path and not self.migration_blocked and not isinstance(self.store, SQLiteStore):
                self.recover_left_running_timer()
            return
        if not self.store.path:
            self.choose_file()
            return
        self.open_file(str(self.store.path))

    def save_file(self) -> None:
        if self.config.sqlite_file and not isinstance(self.store, SQLiteStore):
            self.status_var.set("Open a local list or use File > Reload to retry.")
            return
        if isinstance(self.store, SQLiteStore):
            self.save_current_config()
            self.status_var.set("Task changes are saved automatically on this computer.")
            return
        if self.migration_blocked and self.store.path:
            self.save_recovery_copy()
            return
        if not self.store.path:
            self.choose_file()
            return
        try:
            if not self.save_todo_file():
                return
            self.save_current_config()
            self.status_var.set(
                f"Saved {len(self.store.items)} task(s) to {self.store.path}"
            )
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE, f"Could not save file:\n{exc}", parent=self.root
            )

    def archive_completed_tasks(self) -> None:
        try:
            if self.legacy_file_blocked():
                return
            self.ensure_file_loaded()
            completed_keys = [
                self.worked_today_task_signature(item)
                for item in self.store.items if item.completed
            ]
            if not completed_keys:
                messagebox.showinfo(
                    APP_TITLE,
                    "There are no completed tasks to archive.",
                    parent=self.root,
                )
                return
            if isinstance(self.store, SQLiteStore):
                if messagebox.askyesno(
                    APP_TITLE, f"Archive {len(completed_keys)} completed task(s) in this list?",
                    parent=self.root,
                ):
                    count = self.store.archive_completed()
                    self.refresh_tree()
                    self.status_var.set(f"Archived {count} completed task(s) in this list.")
                return
            archive_path = self.ensure_archive_file_loaded()
            check_legacy_file(Path(archive_path))
            if not messagebox.askyesno(
                APP_TITLE,
                (
                    f"Archive {len(completed_keys)} completed task(s) to:\n\n"
                    f"{archive_path}"
                ),
                parent=self.root,
            ):
                return
            if not self.confirm_todo_save_target_is_current():
                return
            archived_count = self.store.archive_completed(archive_path)
            self.accept_current_todo_file_as_baseline()
            for key in completed_keys:
                self.config.worked_today_seconds.pop(key, None)
                self.config.worked_today_active_started_at.pop(key, None)
            self.save_current_config()
            self.refresh_tree()
            self.update_connection_status()
            self.status_var.set(
                f"Archived {archived_count} completed task(s) to {archive_path}"
            )
        except MigrationMarkerError as exc:
            if exc.path == self.store.path:
                self.legacy_file_blocked(exc)
            else:
                messagebox.showwarning(APP_TITLE, str(exc), parent=self.root)
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not archive completed tasks:\n{exc}",
                parent=self.root,
            )

    def manage_sync_account(self, on_active=None) -> None:
        """Run an explicit pilot sign-in or access check without touching local tasks."""
        if self.account_request_running:
            self.status_var.set("Checking account access...")
            return
        try:
            client = AccountClient.from_environment()
        except ValueError:
            messagebox.showerror(APP_TITLE, "Check the sync account service settings.", parent=self.root)
            return
        if client is None:
            return
        dialog = SyncAccountDialog(self.root, client, self.sync_account)
        self.root.wait_window(dialog)
        if dialog.action is None:
            return
        if dialog.action == "sign_out":
            self.sync_account = None
            if isinstance(self.store, SQLiteStore):
                self.store.sync_message = ""
            self.update_connection_status()
            self.status_var.set("Signed out. Your local list is unchanged.")
            return

        def finished(result):
            self.account_request_running = False
            if isinstance(result, Exception):
                self.status_var.set("Account check failed. Your local list is unchanged.")
                message = str(result) if isinstance(result, AccountError) else "Account service unavailable."
                messagebox.showerror(APP_TITLE, message, parent=self.root)
            elif result is None:
                self.sync_account = None
                self.status_var.set("Verification link sent. Sign in again after verifying your email.")
            else:
                self.sync_account = result
                if result.status == "active":
                    self.status_var.set("Account active. Sync is available.")
                    if isinstance(self.store, SQLiteStore):
                        self.store.next_sync = self.store.retry_delay = 0
                        self.store.sync_message = ""
                    if on_active:
                        on_active()
                else:
                    self.status_var.set("Account access not active. Your local list is unchanged.")
                    self.manage_sync_account(on_active)

        self.account_request_running = True
        self.status_var.set("Checking account access...")
        self.run_in_background(dialog.action, finished)

    def connect_private_library(self) -> None:
        """Check the account before choosing to publish, resume or join a library."""
        if self.account_request_running or self.config.pending_migration:
            self.status_var.set("Finish the current request or local upgrade first.")
            return
        account = self.sync_account
        if account is None or account.status != "active":
            self.manage_sync_account(self.connect_private_library)
            return
        store = self.store
        if isinstance(store, SQLiteStore) and store.sync_connected:
            self.status_var.set("This list is already connected. Use Tools > Sync now.")
            return
        if self.quick_add_var.get().strip() or store.has_unsaved_changes or self.todo_save_pending:
            self.status_var.set("Finish your draft and save changes first.")
            return
        try:
            client = AccountClient.from_environment()
        except ValueError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self.root)
            return
        if client is None:
            return
        pending = self.config.pending_private
        if pending and (pending["service"], pending["uid"]) != (client.service_url, account.uid):
            messagebox.showerror(APP_TITLE, "Sign in with the account that started this upgrade.",
                                 parent=self.root)
            return

        def run(work, complete):
            """Keep HTTP off Tk, and never apply a callback to a replacement list."""
            def finished(result):
                self.account_request_running = False
                if self.store is not store:
                    self.status_var.set("List changed. Check the private library again.")
                    return
                try:
                    if isinstance(result, Exception):
                        raise result
                    complete(result)
                except (AccountError, OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                    self.status_var.set("Connection paused. Retry Tools > Connect private library.")
                    messagebox.showerror(APP_TITLE, f"Private library not opened.\n\n{exc}", parent=self.root)

            self.account_request_running = True
            self.run_in_background(work, finished)

        def select(path, manifest):
            if (store.has_unsaved_changes or self.quick_add_var.get().strip()
                    or (not self.config.pending_private and store.running_items())):
                raise ValueError("Save your changes and stop the current timer before switching lists.")
            # Commit the selection and clear the retry journal in one settings write.
            library = open_library(path)
            if not library.private_library:
                raise ValueError("Expected a verified private library.")
            updated = replace(self.config, sqlite_file=str(path), sqlite_library_id=library.sessions.library_id,
                              pending_private={}, legacy_fingerprints={
                                  key: manifest[key] for key in ("library", "todo", "archive")
                              } if self.config.last_file and manifest["todo"] else {})
            self.config_store.save(updated)
            self.config = updated
            self.open_sqlite(path)
            if self.store is not store and library.waiting_for_importer:
                self.status_var.set("Timer recovery pending on the importing computer. Sync again after it stops.")

        def cancelled(result):
            if result["state"] != "absent":
                raise ValueError("This library is already published. Resume the connection.")
            updated = replace(self.config, pending_private={})
            self.config_store.save(updated)
            self.config = updated
            self.status_var.set("Upgrade cancelled. Original files and local copies kept. Reopen your list.")

        def decide(slot):
            if store.has_unsaved_changes or self.quick_add_var.get().strip():
                raise ValueError("Finish your edits and retry.")
            journal = pending
            recovery_notice = ""
            if journal and slot["state"] == "published" and not Path(journal["path"]).is_file():
                recovery_notice = "The prepared database is missing. Unsent changes may be missing too. "
                journal = None
            if journal and slot["state"] != "absent" and slot["manifest"] != journal["manifest"]:
                # This device lost the claim race. It can only join the winner.
                if slot["state"] != "published":
                    raise ValueError("Another computer is preparing this library. Retry when it finishes.")
                journal = None
            if journal and slot["state"] != "published":
                choice = messagebox.askyesnocancel(
                    APP_TITLE, f"Resume the private upgrade for {account.email}?\n\n"
                    "Yes resumes this upload. No cancels the unpublished reservation. "
                    "Cancel leaves it paused.", default="cancel", parent=self.root)
                if choice is None:
                    return
                if not choice:
                    data = {"action": "cancel", "attempt": journal["manifest"]["attempt"]}
                    run(partial(client.sync, account, data, private=True), cancelled)
                    return
                if self.upgrade_mode == "paused" and slot["state"] == "absent":
                    raise ValueError("New upgrades are paused. Keep your local files and retry later.")
            if not journal:
                if slot["state"] == "preparing":
                    raise ValueError("Another computer is preparing this library. Retry when it finishes.")
                stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
                path = self.local_list_folder() / f"private_{uuid.uuid4().hex[:8]}_{stamp}.sqlite3"
                if slot["state"] == "published":
                    if (self.config.sqlite_library_id and not isinstance(store, SQLiteStore)
                            and self.config.sqlite_library_id != slot["manifest"]["library"]):
                        raise ValueError("This account has a different library. Use the original account or backup.")
                    if store.running_items():
                        raise ValueError("Stop the current timer before switching to the published library.")
                    notice = recovery_notice
                    if isinstance(store, SQLiteStore):
                        if store.pending:
                            raise ValueError("Stop the current local timer before switching lists.")
                        notice += "This computer's local database will be kept separately, not merged. "
                    elif self.config.last_file:
                        archive = Path(self.config.archive_file) if self.config.archive_file else None
                        notice += review_source(Path(self.config.last_file), archive, slot["manifest"])
                    if self.config.sqlite_library_id and not isinstance(store, SQLiteStore):
                        notice += "Your old database is unavailable. Unsent work may be missing. "
                    if slot["pending_session"]:
                        notice += "Timer recovery is pending on the importing computer. "
                    if messagebox.askyesno(
                        APP_TITLE, f"{notice}Connect to {account.email}'s existing library?\n\n"
                        f"Download to a new local list at {path}. No local tasks or timers will be imported.",
                        default="no", parent=self.root,
                    ):
                        self.status_var.set("Downloading private library...")
                        run(partial(join_library, path, slot, client, account),
                            lambda destination: select(destination, slot["manifest"]))
                    return
                if self.upgrade_mode == "paused":
                    raise ValueError("New upgrades are paused. Existing libraries can still connect.")
                source = store
                if isinstance(store, SQLiteStore):
                    path = store.path
                elif self.config.sqlite_file or self.config.sqlite_library_id:
                    raise ValueError("Restore the missing local database before starting a new import.")
                elif not store.path:
                    if not self.config.last_file:
                        raise ValueError("No private library yet. Open the list to upgrade first.")
                    change = self.todo_shadow.detect_external_change(self.config.last_file)
                    if change and not messagebox.askyesno(
                        APP_TITLE, self.external_todo_change_message(
                            change, "Review both copies. Use the current disk version for the preview?"
                        ), default="no", parent=self.root,
                    ):
                        return
                    source = TodoStore()
                    source.load(self.config.last_file)
                journal, counts = prepare_import(source, path, self.import_settings(source), client, account)
                if not messagebox.askyesno(
                    APP_TITLE, f"Publish a private library for {account.email}?\n\n"
                    f"{counts['tasks']} tasks, {counts['archive']} archived, "
                    f"{format_duration(counts['seconds'])} banked.\nLocal copy: {path}\n\n"
                    "Upload task text including notes, links, tags, dates, time history, any pending "
                    "timer cutoff and source fingerprints. Keep originals unchanged. Sync is manual unless "
                    "you enable background sync. Deletions sync too. Use pilot data only.", default="no", parent=self.root,
                ):
                    return
                updated = replace(self.config, pending_private=journal)
                self.config_store.save(updated)
                self.config = updated
                self.migration_blocked = True
            self.status_var.set("Publishing private library...")
            run(partial(publish_import, journal, client, account),
                lambda confirmed: select(activate_import(journal, confirmed), confirmed["manifest"]))

        self.status_var.set("Checking private library...")
        run(partial(client.sync, account, {"action": "status"}, private=True), decide)

    def review_sync_changes(self) -> None:
        """Resolve queued decisions locally, even when offline or signed out."""
        store = self.store
        if self.account_request_running or self.legacy_file_blocked():
            self.status_var.set("Finish the current sync or timer recovery first.")
            return
        try:
            while store.review_count:
                with store.sessions.transaction() as db:
                    record = db.execute("""SELECT r.*, t.tid, t.description, t.deleted, t.priority,
                        t.due_date, t.creation_date FROM sync_review r JOIN tasks t ON t.id=r.task_id
                        WHERE NOT r.reviewed ORDER BY r.id LIMIT 1""").fetchone()
                dialog = SyncReviewDialog(self.root, record, store.review_count)
                self.root.wait_window(dialog)
                if dialog.result is None or self.store is not store:
                    return
                store.save_sync_review(record["id"], dialog.result)
                self.refresh_tree()
                self.update_connection_status()
        except (ValueError, OSError, sqlite3.Error) as exc:
            messagebox.showerror(APP_TITLE, f"Could not save review. {exc}", parent=self.root)

    def toggle_background_sync(self) -> None:
        """Remember explicit permission to sync this private list while signed in."""
        store = self.store
        enabled = self.background_sync_var.get()
        if enabled and not messagebox.askyesno(
            APP_TITLE, "Sync this private list automatically while signed in?\n\n"
            "This sends changes including notes, completed work and deletions, and downloads "
            "edits from your other computers. Live timers stay local.", default="no", parent=self.root,
        ):
            self.background_sync_var.set(False)
            return
        try:
            with store.sessions.transaction(write=True) as db:
                db.execute("UPDATE private_library SET background=?", (enabled,))
            store.background_sync = enabled
            store.next_sync = store.retry_delay = 0
            store.sync_message = ""
            self.update_connection_status()
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.background_sync_var.set(store.background_sync)
            messagebox.showerror(APP_TITLE, str(exc), parent=self.root)

    def sync_if_due(self) -> None:
        """Poll once a minute, send queued changes promptly and respect retry delays."""
        store = self.store
        if (not store.background_sync or self.account_request_running or self._closing
                or not self.sync_account or self.sync_account.status != "active"
                or self.config.pending_private or self.config.pending_migration
                or store.pending or store.has_unsaved_changes or self.root.grab_current() is not None
                or ((store.remote_recovery or store.waiting_for_timer) and store.running_items())):
            return
        if monotonic() >= store.next_sync or (store.sync_pending and not store.retry_delay):
            self.sync_now(background=True)

    def sync_now(self, *, background: bool = False, retry: bool = True) -> None:
        """Exchange an opted-in library without waiting for HTTP on the Tk thread.

        Args:
            background: Never ask for credentials, takeover or confirmation.
            retry: Allow one immediate send after rebasing a stale request.
        """
        store = self.store
        if background and not (isinstance(store, SQLiteStore) and store.background_sync):
            return
        if self.account_request_running or self.config.pending_private:
            self.status_var.set("An account request is already running.")
            return
        if not isinstance(store, SQLiteStore):
            messagebox.showinfo(APP_TITLE, "Test sync needs a new, empty local list. "
                                "Text files cannot be synced.", parent=self.root)
            return
        account = self.sync_account
        if account is None or account.status != "active":
            if not background:
                self.manage_sync_account(self.sync_now)
            return
        connect = not store.sync_connected
        if connect:
            if store.items or store.backup_journal:
                messagebox.showinfo(APP_TITLE, "Only empty test lists can connect. "
                                    "Choose File > New local list first.", parent=self.root)
                return
            if not messagebox.askyesno(
                APP_TITLE, f"Connect this empty test list to {account.email}?\n\n{store.path}\n\n"
                "This downloads the account's test tasks. Future Sync now requests send task text "
                "(including notes and tags), dates, archived tasks, stopped timers and time adjustments."
                "\n\nUse disposable data only. Deletion and conflict merging are not available yet.",
                default="no", parent=self.root,
            ):
                return

        def failed(error):
            """Retry only temporary failures. A permanent rejection leaves the outbox intact."""
            message = str(error)
            store.waiting_for_timer = isinstance(error, TimerBusy)
            if isinstance(error, SignInRequired):
                self.sync_account = None
                store.sync_message = "access paused"
                store.retry_delay = 0
            elif isinstance(error, (RetrySync, TimerBusy)):
                store.sync_message = "waiting for timer" if isinstance(error, TimerBusy) else "retry pending"
                store.retry_delay = 5
            elif isinstance(error, AccountError) and not isinstance(error, SyncPaused):
                store.retry_delay = min(300, max(5, store.retry_delay * 2))
                store.sync_message = "offline"
            else:
                store.retry_delay = math.inf
                store.sync_message = "paused: use Sync now"
            store.next_sync = monotonic() + store.retry_delay
            self.update_connection_status()
            if not background:
                self.status_var.set("Sync paused. Local work is saved.")
                messagebox.showerror(APP_TITLE, message, parent=self.root)

        try:
            client = AccountClient.from_environment()
            if client is None:
                return
            request = prepare_sync(store, client, account, connect=connect)
        except (ValueError, OSError, sqlite3.Error) as exc:
            failed(exc)
            return

        def finished(result):
            self.account_request_running = False
            if self.store is not store or self.sync_account is not account or self._closing:
                if not background:
                    self.status_var.set("List changed. Retry sync when you reopen the list.")
                return
            if isinstance(result, Exception):
                failed(result if isinstance(result, AccountError) else AccountError("Sync service unavailable."))
                return
            try:
                sent, received = apply_sync(store, request, result)
            except (ValueError, OSError, OverflowError, sqlite3.Error) as exc:
                failed(exc)
                return
            store.sync_message = ""
            store.retry_delay = 0
            store.waiting_for_timer = False
            store.next_sync = monotonic() + 60
            if received or connect:
                self.refresh_tree()
            self.update_connection_status()
            if retry and "ancestors" in result and store.sync_pending:
                self.sync_now(background=background, retry=False)
                return
            if background:
                return
            pending = " More changes pending." if store.sync_pending else ""
            label = "Private sync" if store.private_library else "Test sync"
            self.status_var.set(f"{label}: sent {sent}, received {received}.{pending}")

        self.account_request_running = True
        if not background:
            self.status_var.set("Syncing list...")
        if store.private_library:
            data = {"action": "sync", "library": request.library_id, "batch": request.batch}
            takeover = None
            if store.waiting_for_importer and not background:
                choice = messagebox.askyesnocancel(
                    APP_TITLE, "The importing computer has a pending timer.\n\n"
                    "Yes: check for its decision.\nNo: take over and stop at the saved cutoff. "
                    "Only do this if the original computer is unavailable.\nCancel: wait.",
                    default="yes", parent=self.root,
                )
                if choice is None:
                    self.account_request_running = False
                    self.status_var.set("Waiting for the importing computer.")
                    return
                if not choice:
                    takeover = {"action": "recover", "library": request.library_id,
                                "session": store.remote_recovery}

            def work():
                if takeover:
                    client.sync(account, takeover, private=True)
                return client.sync(account, data, private=True)
        else:
            work = partial(client.sync, account, request.batch)
        self.run_in_background(work, finished)

    def configure_openai_key(self) -> None:
        dialog = OpenAIKeyDialog(self.root, self.config.openai_api_key)
        self.root.wait_window(dialog)
        if dialog.result is None:
            return
        self.config.openai_api_key = dialog.result
        try:
            self.config_store.save(self.config)
            self.update_connection_status()
            self.status_var.set("OpenAI key saved.")
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not save OpenAI key:\n{exc}",
                parent=self.root,
            )

    def generate_report(self) -> None:
        if self.config.sqlite_file and (
            not isinstance(self.store, SQLiteStore) or self.store.pending
        ):
            self.status_var.set("Open the local list and resolve any pending timer before reporting.")
            return
        if self.report_running:
            self.status_var.set("A report is already being generated.")
            return
        api_key = self.config.openai_api_key.strip() or os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key:
            self.configure_openai_key()
            api_key = self.config.openai_api_key.strip()
            if not api_key:
                return

        archive_path = self.archive_path_var.get().strip()
        sqlite_mode = isinstance(self.store, SQLiteStore)
        if not sqlite_mode and not archive_path:
            messagebox.showinfo(
                APP_TITLE,
                "Choose or create an archive.txt file before generating a report.",
                parent=self.root,
            )
            try:
                archive_path = self.ensure_archive_file_loaded()
            except Exception:
                return
        archive_file = None if sqlite_mode else Path(archive_path)
        if archive_file and not archive_file.exists():
            messagebox.showerror(
                APP_TITLE,
                f"Archive file does not exist:\n{archive_file}",
                parent=self.root,
            )
            self.update_connection_status()
            return

        dialog = ReportDateDialog(self.root)
        self.root.wait_window(dialog)
        if not dialog.result:
            return
        start_date, end_date = dialog.result

        try:
            tasks = report_tasks_in_range(
                self.store, archive_file, start_date, end_date,
                archived=self.store.archived_items() if sqlite_mode else None,
            )
            if not tasks:
                messagebox.showinfo(
                    APP_TITLE,
                    (
                        "No archived or active tasks were found between "
                        f"{start_date} and {end_date}."
                    ),
                    parent=self.root,
                )
                return
        except (OSError, ValueError, sqlite3.Error) as exc:
            messagebox.showerror(APP_TITLE, f"Could not read tasks.\n{exc}", parent=self.root)
            return

        def show_result(result: str | Exception) -> None:
            self.report_running = False
            if isinstance(result, Exception):
                messagebox.showerror(
                    APP_TITLE, f"Could not generate report.\n{result}", parent=self.root
                )
                self.status_var.set("Report generation failed.")
                return
            ReportResultDialog(self.root, f"Report {start_date} to {end_date}", result)
            self.status_var.set(f"Generated report for {len(tasks)} task(s).")

        self.report_running = True
        self.status_var.set("Generating report with OpenAI...")
        self.run_in_background(
            lambda: generate_openai_report(api_key, tasks, start_date, end_date),
            show_result,
        )

    def quick_add(self, *, start: bool = False) -> None:
        text = self.quick_add_var.get().strip()
        if not text or self.legacy_file_blocked():
            return
        try:
            self.ensure_file_loaded()
            item = parse_todo_line(text)
            if start and item.completed:
                raise TodoFormatError("Only open tasks can be started.")
            self.store.add_item(item)
            if not item.creation_date and not item.completed:
                item.creation_date = self.today_string()
            timer_action = {}
            if isinstance(self.store, SQLiteStore):
                if start:
                    timer_action["start_tid"] = item.id
            elif item.timer_started_at:
                self.restore_daily_timers()
            elif start:
                self.start_task_timer(item, datetime.now())
            try:
                if not self.save_todo_file(**timer_action):
                    return
            finally:
                # Keep the draft only if a reload actually discarded the addition.
                if item in self.store.items:
                    self.quick_add_var.set("")
            if start:
                self.save_current_config()
            self.refresh_tree(select_item_id=item.id)
            self.tree.focus_set()
            message = "Task added and timer started" if start else "Task added"
            if self.tree.exists(item.id):
                self.status_var.set(message + ".")
            else:
                self.status_var.set(message + ", hidden by current filter.")
                self.hidden_addition = item
                self.show_added_button.grid()
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE, f"Could not add task:\n{exc}", parent=self.root
            )

    def selected_item(self) -> TodoItem | None:
        selection = self.tree.selection()
        if not selection:
            return None
        item_id = selection[0]
        try:
            return self.store.get_by_id(item_id)
        except KeyError:
            return None

    def on_tree_double_click(self, event: tk.Event[ttk.Treeview]) -> str:
        if self.tree.identify_region(event.x, event.y) != "cell":
            return "break"
        item_id = self.tree.identify_row(event.y)
        if not item_id:
            return "break"
        self.tree.selection_set(item_id)
        self.tree.focus(item_id)
        self.toggle_timer_selected()
        return "break"

    def edit_selected(self) -> None:
        item = self.selected_item()
        if item is None or self.legacy_file_blocked():
            return
        dialog = TaskDialog(self.root, "Edit task", item=item, local_list=isinstance(self.store, SQLiteStore))
        self.root.wait_window(dialog)
        if not dialog.result:
            return
        try:
            self.store.update_item(item.id, **dialog.result)
            if item.completed:
                if item.timer_started_at is not None:
                    now = datetime.now()
                    self.finish_worked_today_segment(item, now)
                    item.stop_timer(now)
                item.priority = None
                if not item.completion_date:
                    item.completion_date = self.today_string()
            else:
                item.completion_date = None
            if not self.save_todo_file():
                return
            self.save_current_config()
            self.refresh_tree(select_item_id=item.id)
            self.status_var.set("Task updated.")
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE, f"Could not update task:\n{exc}", parent=self.root
            )

    def append_note_selected(self) -> None:
        item = self.selected_item()
        if item is None or self.legacy_file_blocked():
            return
        dialog = QuickNoteDialog(self.root, item)
        self.root.wait_window(dialog)
        if not dialog.result:
            return
        timestamp = f"{dialog.created_at:%Y-%m-%d %H:%M:%S}"
        note_text = f"note created at [{timestamp}]: {dialog.result}"
        description = " ".join(
            part
            for part in [item.description.strip(), note_text]
            if part
        )
        try:
            self.store.update_item(item.id, description=description)
            if not self.save_todo_file():
                return
            self.save_current_config()
            self.refresh_tree(select_item_id=item.id)
            self.status_var.set("Note appended.")
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE, f"Could not append note:\n{exc}", parent=self.root
            )

    def toggle_complete_selected(self) -> None:
        item = self.selected_item()
        if item is None or self.legacy_file_blocked():
            return
        try:
            if item.timer_started_at is not None:
                self.finish_worked_today_segment(item, datetime.now())
            target = item.id
            if not item.completed and not self.show_completed_var.get():
                target = self.tree.next(item.id) or self.tree.prev(item.id) or None
            self.store.toggle_complete(item.id, today=self.today_string())
            if not self.save_todo_file():
                return
            self.save_current_config()
            self.refresh_tree(select_item_id=target)
            self.status_var.set("Task completed." if item.completed else "Task reopened.")
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not toggle completion:\n{exc}",
                parent=self.root,
            )

    def delete_selected(self) -> None:
        item = self.selected_item()
        if item is None or self.legacy_file_blocked():
            return
        private = isinstance(self.store, SQLiteStore) and self.store.private_library
        if isinstance(self.store, SQLiteStore) and self.store.sync_connected and not private:
            messagebox.showinfo(APP_TITLE, "Deletion is not available for test lists. "
                                "You can complete and archive this task.", parent=self.root)
            return
        if not messagebox.askyesno(
            APP_TITLE,
            ("Delete this task on all connected computers? This cannot be undone.\n\n"
             if private else "Delete this task?\n\n") + item.description,
            default="no",
            parent=self.root,
        ) or self.legacy_file_blocked():
            return
        try:
            now = datetime.now()
            daily_seconds = self.current_worked_today_seconds(item, now)
            position = self.store.items.index(item)
            if not isinstance(self.store, SQLiteStore):
                signature = self.worked_today_task_signature(item)
                self.config.worked_today_seconds.pop(signature, None)
                self.config.worked_today_active_started_at.pop(signature, None)
            self.store.delete_item(item.id)
            if not self.save_todo_file():
                return
            self.save_current_config()
            self.refresh_tree()
            item.stop_timer(now)
            self.status_var.set("Task deleted.")
            if not private:
                self.deleted_task = DeletedTask(item, position, now.date(), daily_seconds)
                self.undo_button.grid()
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE, f"Could not delete task:\n{exc}", parent=self.root
            )

    def undo_delete(self) -> None:
        deleted = self.deleted_task
        if deleted is None or self.legacy_file_blocked():
            return
        item = deleted.item
        if any(task.id == item.id for task in self.store.items):
            self.status_var.set("Task already exists.")
            return
        try:
            self.deleted_task = None
            self.undo_button.grid_remove()
            self.store.items.insert(deleted.position, item)
            for index, task in enumerate(self.store.items):
                task.line_index = index
            now = datetime.now()
            if now.date() == deleted.day and not isinstance(self.store, SQLiteStore):
                self.set_worked_today_total(item, deleted.worked_today, now)
            if not self.save_todo_file(restore_tid=item.id):
                return
            self.reveal_task(item)
            self.status_var.set("Task restored.")
            self.save_current_config()
        except (OSError, ValueError) as exc:
            messagebox.showerror(APP_TITLE, f"Could not restore task. {exc}", parent=self.root)

    def running_task(self) -> TodoItem | None:
        running = self.store.running_items()
        return running[0] if len(running) == 1 else None

    def show_running_timer(self) -> None:
        item = self.running_task()
        if item:
            self.reveal_task(item)

    def stop_running_timer(self) -> None:
        item = self.running_task()
        if item:
            self.toggle_task_timer(item, keep_selection=True)

    def resume_last_timer(self) -> None:
        item = self.last_stopped
        if item and not item.completed and not self.store.running_items():
            if any(current is item for current in self.store.items):
                self.toggle_task_timer(item, keep_selection=True)

    def start_task_timer(self, item: TodoItem, now: datetime) -> bool:
        """Close daily segments before TodoStore switches the active timer."""
        previous = self.store.running_items()
        for running in previous:
            self.finish_worked_today_segment(running, now)
        self.check_in_prompt_buckets.pop(item.id, None)
        self.store.start_timer(item.id, now=now)
        self.start_worked_today_segment(item, now)
        self.last_stopped = None
        return bool(previous)

    def toggle_timer_selected(self) -> None:
        item = self.selected_item()
        if item is not None:
            self.toggle_task_timer(item)

    def toggle_task_timer(self, item: TodoItem, *, keep_selection: bool = False) -> None:
        if self.legacy_file_blocked():
            return
        try:
            self.ensure_file_loaded()
            if item.completed and item.timer_started_at is None:
                messagebox.showinfo(
                    APP_TITLE,
                    "Reopen the task before timing it.",
                    parent=self.root,
                )
                return
            now = datetime.now()
            if isinstance(self.store, SQLiteStore):
                stopping = item.timer_started_at is not None
                if self.save_todo_file(start_tid=None if stopping else item.id, stop=stopping, now=now):
                    self.last_stopped = item if stopping else None
                    self.check_in_prompt_buckets.pop(item.id, None)
                    self.refresh_tree(select_item_id=None if keep_selection else item.id)
                    self.status_var.set("Timer stopped." if stopping else "Timer started.")
                return
            if item.timer_started_at is None:
                switched = self.start_task_timer(item, now)
                message = "Switched timers." if switched else "Timer started."
            else:
                self.finish_worked_today_segment(item, now)
                self.store.stop_timer(item.id, now=now)
                self.last_stopped = item
                message = "Timer stopped."
            if not self.save_todo_file():
                return
            self.refresh_tree(select_item_id=None if keep_selection else item.id)
            self.status_var.set(message)
            self.save_current_config()
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE, f"Could not toggle timer:\n{exc}", parent=self.root
            )

    def adjust_time_selected(self) -> None:
        item = self.selected_item()
        if item is None or self.legacy_file_blocked():
            return
        dialog = AdjustTimeDialog(self.root, item)
        self.root.wait_window(dialog)
        if dialog.result_minutes is None or self.legacy_file_blocked():
            return
        delta_seconds = dialog.result_minutes * 60
        try:
            self.ensure_file_loaded()
            now = datetime.now()
            current_total = item.total_elapsed_seconds(now)
            current_worked_today = self.current_worked_today_seconds(item, now)
            new_total = max(0, current_total + delta_seconds)
            actual_delta = new_total - current_total
            if isinstance(self.store, SQLiteStore):
                if actual_delta:
                    self.store.sessions.adjust(item.id, actual_delta, "Manual adjustment", now.astimezone())
                    self.store.reload()
                    self.refresh_tree(select_item_id=item.id)
                self.status_var.set(f"Adjusted tracked time to {format_duration(new_total)}.")
                return
            new_worked_today = max(0, current_worked_today + actual_delta)
            item.set_todo_tid_if_missing()
            # Keep prior work separate from time available for reallocation.
            adjusted_bank = item.time_spent_seconds + actual_delta
            if item.timer_started_at is not None and adjusted_bank < 0:
                item.timer_started_at = now - timedelta(seconds=new_total)
            item.time_spent_seconds = max(0, adjusted_bank)
            self.set_worked_today_total(item, new_worked_today, now)
            if not self.save_todo_file():
                return
            self.save_current_config()
            self.refresh_tree(select_item_id=item.id)
            self.status_var.set(
                f"Adjusted tracked time to {format_duration(new_total)}."
            )
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not adjust tracked time:\n{exc}",
                parent=self.root,
            )

    def reallocate_time_selected(self) -> None:
        if self.legacy_file_blocked():
            return
        try:
            self.ensure_file_loaded()
            running = [
                item
                for item in self.store.running_items()
                if not item.completed and item.timer_started_at is not None
            ]
            if len(running) != 1:
                messagebox.showinfo(
                    APP_TITLE,
                    "Start exactly one task timer before reallocating time.",
                    parent=self.root,
                )
                return

            source_item = running[0]
            now = datetime.now()
            active_seconds = max(
                0,
                int((now - source_item.timer_started_at).total_seconds()),
            )
            if active_seconds <= 0:
                messagebox.showinfo(
                    APP_TITLE,
                    "The active timer has no time to reallocate yet.",
                    parent=self.root,
                )
                return

            selected_destination = self.selected_item()
            dialog = ReallocateTimeDialog(
                self.root,
                source_item,
                self.store.items,
                active_seconds,
                selected_destination_id=selected_destination.id if selected_destination else None,
            )
            self.root.wait_window(dialog)
            if not dialog.result or self.legacy_file_blocked():
                return

            destination_item = dialog.result.destination
            if dialog.result.create_task:
                if not destination_item.creation_date:
                    destination_item.creation_date = self.today_string()
                self.store.add_item(destination_item)

            if isinstance(self.store, SQLiteStore):
                transferred = dialog.result.seconds
                if not self.save_todo_file(start_tid=destination_item.id, transfer_seconds=transferred):
                    return
            else:
                transferred = self.apply_timer_reallocation(
                    source_item, destination_item, dialog.result.seconds, now=datetime.now(),
                )
                if not self.save_todo_file():
                    return
            self.check_in_prompt_buckets.pop(source_item.id, None)
            self.check_in_prompt_buckets.pop(destination_item.id, None)
            self.save_current_config()
            self.refresh_tree(select_item_id=destination_item.id)
            self.status_var.set(
                "Reallocated "
                f"{format_duration(transferred)} "
                f"to {destination_item.description}."
            )
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not reallocate active time:\n{exc}",
                parent=self.root,
            )

    def apply_timer_reallocation(
        self,
        source_item: TodoItem,
        destination_item: TodoItem,
        reallocated_seconds: int,
        now: datetime,
    ) -> int:
        if source_item.timer_started_at is None:
            raise RuntimeError("Source task timer is not running.")
        if source_item.id == destination_item.id:
            raise RuntimeError("Choose a different destination task.")
        if destination_item.completed:
            raise RuntimeError("Destination task cannot be completed.")

        active_seconds = max(
            0,
            int((now - source_item.timer_started_at).total_seconds()),
        )
        transfer = min(max(0, reallocated_seconds), active_seconds)
        if transfer <= 0:
            raise RuntimeError("Reallocated time must be greater than zero.")
        source_item.set_todo_tid_if_missing()
        destination_item.set_todo_tid_if_missing()

        source_today = self.current_worked_today_seconds(source_item, now)
        destination_today = self.current_worked_today_seconds(destination_item, now)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        transfer_today = min(transfer, source_today, int((now - midnight).total_seconds()))

        source_item.time_spent_seconds += active_seconds - transfer
        source_item.last_worked_at = now
        source_item.timer_started_at = None
        destination_item.timer_started_at = now - timedelta(seconds=transfer)
        self.set_worked_today_total(source_item, source_today - transfer_today, now)
        self.set_worked_today_total(destination_item, destination_today + transfer_today, now)
        return transfer

    def increase_priority(self) -> None:
        self.change_priority(-1)

    def decrease_priority(self) -> None:
        self.change_priority(1)

    def clear_priority(self) -> None:
        self.change_priority(None)

    def change_priority(self, direction: int | None) -> None:
        item = self.selected_item()
        if item is None or item.completed or self.legacy_file_blocked():
            return
        try:
            if direction is None:
                self.store.clear_priority(item.id)
            else:
                self.store.adjust_priority(item.id, direction)
            if self.save_todo_file():
                self.refresh_tree(select_item_id=item.id)
        except (OSError, ValueError) as exc:
            messagebox.showerror(
                APP_TITLE, f"Could not change priority.\n{exc}", parent=self.root
            )

    def open_first_link(self) -> None:
        item = self.selected_item()
        if item is None:
            return
        url = extract_first_url(item.description)
        if not url:
            messagebox.showinfo(
                APP_TITLE,
                "No URL found in the selected task.",
                parent=self.root,
            )
            return
        webbrowser.open(url)
        self.status_var.set(f"Opened {url}")

    def open_status_file(self, path: str | Path, label: str) -> None:
        if self.config.sqlite_file and label in ("todo.txt", "archive.txt"):
            return
        if not path:
            messagebox.showinfo(
                APP_TITLE,
                f"No {label} file is configured.",
                parent=self.root,
            )
            return
        file_path = Path(path)
        if not file_path.exists():
            messagebox.showinfo(
                APP_TITLE,
                f"{label} does not exist yet:\n{file_path}",
                parent=self.root,
            )
            self.update_connection_status()
            return
        try:
            self.open_file_in_default_app(file_path)
            self.status_var.set(f"Opened {label}: {file_path}")
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not open {label}:\n{exc}",
                parent=self.root,
            )

    @staticmethod
    def open_file_in_default_app(path: Path) -> None:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])

    def configure_idle_timeout(self) -> None:
        minutes = simpledialog.askinteger(
            "Idle timeout",
            "Stop a running timer after how many idle minutes?",
            parent=self.root,
            initialvalue=self.idle_timeout_minutes,
            minvalue=1,
            maxvalue=1440,
        )
        if minutes is None:
            return
        self.idle_timeout_minutes = self._normalized_idle_timeout(minutes)
        self.config.idle_timeout_minutes = self.idle_timeout_minutes
        try:
            self.config_store.save(self.config)
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not save idle timeout:\n{exc}",
                parent=self.root,
            )
            return
        self.status_var.set(
            f"Idle timeout set to {self.idle_timeout_minutes} minute(s)."
        )

    def configure_check_in_interval(self) -> None:
        minutes = simpledialog.askinteger(
            "Check-in interval",
            (
                "Check in after how many minutes on the same task?\n\n"
                "Use 0 to disable check-ins."
            ),
            parent=self.root,
            initialvalue=self.check_in_interval_minutes,
            minvalue=0,
        )
        if minutes is None:
            return
        self.check_in_interval_minutes = self._normalized_check_in_interval(
            minutes
        )
        self.check_in_prompt_buckets = {}
        self.save_current_config()
        if self.check_in_interval_minutes:
            self.status_var.set(
                "Check-in interval set to "
                f"{self.check_in_interval_minutes} minute(s)."
            )
        else:
            self.status_var.set("Task check-ins disabled.")

    def on_project_filter_changed(self) -> None:
        self.config.project_filter = self.project_filter_var.get().strip()
        self.refresh_tree()

    def clear_project_filter(self) -> None:
        if self.project_filter_var.get():
            self.project_filter_var.set("")

    def project_filter_terms(self) -> list[FilterTerm]:
        expression = self.project_filter_var.get().strip()
        if not expression:
            return []

        terms: list[FilterTerm] = []
        for raw_term in expression.split():
            text = raw_term.strip()
            if not text:
                continue
            is_excluded = text.startswith("!")
            if is_excluded:
                text = text[1:].strip()
                if not text:
                    continue
            term = FilterTerm(
                text=text.casefold(),
                is_excluded=is_excluded,
                tag_only=text.startswith("+"),
            )
            if term not in terms:
                terms.append(term)
        return terms

    def item_matches_project_filter(
        self,
        item: TodoItem,
        filter_terms: list[FilterTerm],
    ) -> bool:
        if not filter_terms:
            return True
        item_projects = {project.casefold() for project in item.projects}
        item_text = item.description.casefold()
        for term in filter_terms:
            if term.tag_only:
                is_match = term.text in item_projects
            else:
                is_match = term.text in item_text
            if term.is_excluded and is_match:
                return False
            if not term.is_excluded and not is_match:
                return False
        return True

    @staticmethod
    def format_project_tags(projects: list[str]) -> str:
        shown = projects[:4]
        if len(projects) > len(shown):
            shown.append(f"+{len(projects) - len(shown)}")
        return " ".join(shown)

    @staticmethod
    def task_text_without_projects(item: TodoItem) -> str:
        return split_task_description_tags(item.description)[0]

    def update_tree_headings(self) -> None:
        for column in TREE_COLUMNS:
            label = TREE_COLUMN_LABELS[column]
            if column == self.column_sort_column:
                if self.column_sort_direction == "asc":
                    label = f"{label} ↑"
                elif self.column_sort_direction == "desc":
                    label = f"{label} ↓"
            self.tree.heading(
                column,
                text=label,
                anchor=TREE_COLUMN_OPTIONS[column][1],
            )

    def tree_column_from_event(self, event: tk.Event[ttk.Treeview]) -> str | None:
        column_id = event.widget.identify_column(event.x)
        if not column_id or column_id == "#0":
            return None
        return event.widget.column(column_id, "id")

    def on_tree_button_release(self, event: tk.Event[ttk.Treeview]) -> None:
        if event.widget.identify_region(event.x, event.y) == "heading":
            column = self.tree_column_from_event(event)
            if column:
                self.on_tree_heading_clicked(column)
            return
        self.save_tree_column_widths_if_changed()

    def on_tree_heading_clicked(self, column: str) -> None:
        if column != self.column_sort_column:
            self.column_sort_column = column
            self.column_sort_direction = "asc"
        elif self.column_sort_direction == "asc":
            self.column_sort_direction = "desc"
        else:
            self.column_sort_column = ""
            self.column_sort_direction = ""

        self.update_tree_headings()
        self.save_current_config()
        self.refresh_tree()

    def sort_items_for_tree(self, items: list[TodoItem]) -> list[TodoItem]:
        """Apply the active heading sort, leaving undated rows last in either direction."""
        column = self.column_sort_column
        if not column or self.column_sort_direction not in COLUMN_SORT_DIRECTIONS:
            return items
        if column == "due":
            dated = [item for item in items if item.due_date]
            dated.sort(key=lambda item: item.due_date, reverse=self.column_sort_direction == "desc")
            return dated + [item for item in items if not item.due_date]

        now = datetime.now()
        keys = {
            "projects": lambda item: normalize_sort_text(" ".join(item.projects)),
            "done": lambda item: item.completed,
            "priority": lambda item: priority_sort_key(item.priority),
            "created": lambda item: item.creation_date or "",
            "lastworked": lambda item: item.last_worked_at or datetime.max,
            "spent": lambda item: item.total_elapsed_seconds(now),
            "today": lambda item: self.current_worked_today_seconds(item, now),
            "task": lambda item: normalize_sort_text(self.task_text_without_projects(item)),
        }
        return sorted(items, key=keys[column], reverse=self.column_sort_direction == "desc")

    def on_sort_changed(self) -> None:
        self.sort_mode = self.sort_var.get()
        self.column_sort_column = ""
        self.column_sort_direction = ""
        self.update_tree_headings()
        self.save_current_config()
        self.refresh_tree()

    def refresh_tree(self, select_item_id: str | None = None) -> None:
        self.hide_tree_tip()
        current_selection = select_item_id or (
            self.tree.selection()[0] if self.tree.selection() else None
        )
        for child in self.tree.get_children():
            self.tree.delete(child)

        visible_by_completion = list(
            self.store.iter_sorted(
                self.sort_mode,
                show_completed=self.show_completed_var.get(),
            )
        )
        filter_terms = self.project_filter_terms()
        items = [
            item
            for item in visible_by_completion
            if self.item_matches_project_filter(item, filter_terms)
        ]
        items = self.sort_items_for_tree(items)
        now = datetime.now()
        today = now.date().isoformat()
        for item in items:
            tags: tuple[str, ...] = tuple(
                tag
                for tag, active in [
                    ("completed", item.completed),
                    ("running", item.timer_started_at is not None),
                ]
                if active
            )
            if item.timer_started_at:
                last_worked = "Running"
            elif item.last_worked_at:
                last_worked = item.last_worked_at.strftime("%Y-%m-%d")
            else:
                last_worked = "not started"
            due = item.due_date or ""
            if due and not item.completed:
                if due < today:
                    due = f"! {due}"
                elif due == today:
                    due = "Today"
            spent = format_duration(item.total_elapsed_seconds(now))
            worked_today_seconds = self.current_worked_today_seconds(
                item,
                now=now,
            )
            worked_today = (
                format_duration(worked_today_seconds)
                if worked_today_seconds
                else ""
            )
            self.tree.insert(
                "",
                "end",
                iid=item.id,
                values=(
                    self.format_project_tags(item.projects),
                    "x" if item.completed else "",
                    item.priority or "",
                    item.creation_date or "",
                    due,
                    last_worked,
                    spent + (" ▶" if item.timer_started_at else ""),
                    worked_today,
                    self.task_text_without_projects(item),
                ),
                tags=tags,
            )

        if current_selection and self.tree.exists(current_selection):
            self.tree.selection_set(current_selection)
            self.tree.focus(current_selection)
            self.tree.see(current_selection)

        self.filter_status_var.set(f"{len(items)} of {len(self.store.items)} tasks")
        self.position_snowdrift()
        if self.hidden_addition is not None and (
            self.tree.exists(self.hidden_addition.id)
            or not any(item is self.hidden_addition for item in self.store.items)
        ):
            self.status_var.set("Ready.")
        self._update_idle_status()

    def update_connection_status(self) -> None:
        config_ok = self.config_store.loaded
        self.config_status_var.set(("✓ " if config_ok else "! ") + self.config_store.path.name)
        self.config_status_tooltip.set_text(
            f"Config: {self.config_store.path}\n{self.config_store.load_message}"
        )
        self.config_status_label.configure(
            foreground="#526270" if config_ok else "#8a6d00"
        )
        library = isinstance(self.store, SQLiteStore)
        sqlite_mode = bool(self.config.sqlite_file)
        can_convert = (self.store.path is not None and not sqlite_mode and not self.migration_blocked
                       and self.upgrade_mode != "paused")
        private = library and self.store.private_library
        reviews = self.store.review_count if private else 0
        mode = (sqlite_mode, library, can_convert, private, reviews, private and self.store.background_sync)
        if mode != self.storage_menu_state:
            self.storage_menu_state = mode
            if self.sync_configured:
                self.background_sync_var.set(bool(private and self.store.background_sync))
                self.tools_menu.entryconfigure("Background sync", state="normal" if private else "disabled")
            self.tools_menu.entryconfigure("Review sync changes...", state="normal" if reviews else "disabled")
            self.tree.configure(displaycolumns=TREE_COLUMNS if sqlite_mode else TEXT_COLUMNS)
            for label in ("Open archive.txt...", "Create new archive.txt..."):
                self.file_menu.entryconfigure(label, state="disabled" if sqlite_mode else "normal")
            self.file_menu.entryconfigure("Upgrade this list...",
                                          state="normal" if can_convert else "disabled")
            self.file_menu.entryconfigure("Back up local list...", state="normal" if library else "disabled")
            self.todo_status_label.configure(cursor="" if sqlite_mode else "hand2")
            if sqlite_mode:
                self.archive_status_label.grid_remove()
            else:
                self.archive_status_label.grid()
        if sqlite_mode:
            path = Path(self.config.sqlite_file)
            ready = library and path.is_file() and not self.config.pending_migration
            if ready and self.store.backup_error:
                self.todo_status_var.set("! Local list: backup failed")
                self.todo_status_tooltip.set_text(f"{path}\nBackup failed: {self.store.backup_error}")
                self.todo_status_label.configure(foreground="#8a6d00")
            elif ready and self.store.sync_connected:
                pending = self.store.sync_pending
                label = "Private sync" if self.store.private_library else "Test sync"
                detail = "changes pending" if pending else "saved locally"
                if private:
                    if self.store.sync_message:
                        detail = self.store.sync_message + (", pending" if pending else "")
                    elif self.store.background_sync:
                        if not self.sync_account:
                            detail = "sign in" + (", pending" if pending else "")
                        elif not pending:
                            detail = "automatic"
                    if reviews:
                        detail += f" | Review: {reviews}"
                if self.store.remote_recovery and not self.store.sync_message:
                    detail = "timer recovery pending"
                self.todo_status_var.set(f"{label}: {detail}")
                tooltip = f"{path}\nLast sync: {self.store.last_sync} UTC"
                if reviews:
                    tooltip += "\nTools > Review sync changes"
                self.todo_status_tooltip.set_text(tooltip)
                warning = pending or reviews or self.store.sync_message
                self.todo_status_label.configure(foreground="#8a6d00" if warning else "#526270")
            else:
                self.todo_status_var.set("✓ Local list" if ready else "! Local list unavailable")
                self.todo_status_tooltip.set_text(str(path))
                self.todo_status_label.configure(foreground="#526270" if ready else "#8a6d00")
            return
        todo_path = self.path_var.get().strip()
        todo_ok = bool(todo_path) and Path(todo_path).exists()
        todo_name = Path(todo_path).name if todo_path else "not loaded"
        if self.migration_blocked:
            todo_ok = False
            todo_name += " (protected)"
        if self.todo_save_pending:
            todo_ok = False
            todo_name += " (unsaved)"
        self.todo_status_var.set(("✓ " if todo_ok else "! ") + todo_name)
        self.todo_status_tooltip.set_text(
            f"todo.txt: {todo_path if todo_path else 'not loaded'}"
        )
        self.todo_status_label.configure(
            foreground="#526270" if todo_ok else "#8a6d00"
        )

        archive_path = self.archive_path_var.get().strip()
        archive_ok = bool(archive_path) and Path(archive_path).exists()
        archive_name = Path(archive_path).name if archive_path else "not set"
        self.archive_status_var.set(("✓ " if archive_ok else "! ") + archive_name)
        self.archive_status_tooltip.set_text(
            f"archive.txt: {archive_path if archive_path else 'not set'}"
        )
        self.archive_status_label.configure(
            foreground="#526270" if archive_ok else "#8a6d00"
        )

    def _update_idle_status(self) -> None:
        now = datetime.now()
        running = self.store.running_items()
        item = running[0] if len(running) == 1 else None
        parts = [f"Today   {format_duration(self.total_worked_today_seconds(now))}"]
        if item and item.timer_started_at:
            self.resume_button.grid_remove()
            self.session_actions.grid()
            hidden = " (filtered out)" if not self.tree.exists(item.id) else ""
            self.session_name_var.set(f"▶  Running{hidden}     {item.description}")
            self.session_label.configure(foreground="#116441")
            elapsed = max(0, int((now - item.timer_started_at).total_seconds()))
            self.session_time_var.set(format_duration(elapsed))
            idle = self._current_idle_seconds()
            if idle is None:
                parts.append("Idle time unavailable")
            else:
                until_pause = max(0, self.idle_timeout_minutes * 60 - idle)
                parts.append(f"Idle pause in {format_duration(until_pause)}")
            if self.check_in_interval_minutes > 0:
                interval = self.check_in_interval_minutes * 60
                until_check_in = interval - elapsed % interval
                parts.append(f"Time until check-in: {format_duration(until_check_in)}")
        else:
            self.session_actions.grid_remove()
            self.session_label.configure(foreground="#505860")
            self.session_time_var.set("")
            last = self.last_stopped
            if running:
                self.session_name_var.set(f"{len(running)} timers running. Check the open list.")
                self.resume_button.grid_remove()
            elif last and not last.completed and any(t is last for t in self.store.items):
                self.session_name_var.set(f"Stopped     {last.description}")
                self.resume_button.grid()
            else:
                self.last_stopped = None
                self.session_name_var.set("No timer running")
                self.resume_button.grid_remove()
        self.session_tip.set_text(self.session_name_var.get())
        self.update_christmas_accents()
        self.idle_status_var.set("     ·     ".join(parts))

    def _current_idle_seconds(self) -> int | None:
        system_idle_seconds = get_system_idle_seconds()
        if system_idle_seconds is not None:
            return system_idle_seconds
        if sys.platform == "darwin":
            return None
        return max(
            0,
            int((datetime.now() - self.last_app_activity_at).total_seconds()),
        )

    def _check_idle_timer(self) -> None:
        if self.idle_dialog_open:
            return
        running = self.store.running_items()
        if not running:
            return

        idle_seconds = self._current_idle_seconds()
        if idle_seconds is None:
            return
        threshold_seconds = self.idle_timeout_minutes * 60
        if idle_seconds < threshold_seconds:
            return

        self.trigger_idle_timeout(idle_seconds)

    def _check_running_task_check_in(self) -> None:
        if (
            self.check_in_dialog_open
            or self.idle_dialog_open
            or self.check_in_interval_minutes <= 0
        ):
            return

        running = [
            item
            for item in self.store.running_items()
            if not item.completed and item.timer_started_at is not None
        ]
        active_ids = {item.id for item in running}
        self.check_in_prompt_buckets = {
            item_id: bucket
            for item_id, bucket in self.check_in_prompt_buckets.items()
            if item_id in active_ids
        }
        if len(running) != 1:
            return

        item = running[0]
        if item.timer_started_at is None:
            return
        now = datetime.now()
        elapsed_seconds = max(
            0,
            int((now - item.timer_started_at).total_seconds()),
        )
        interval_seconds = self.check_in_interval_minutes * 60
        bucket = elapsed_seconds // interval_seconds
        if bucket <= 0 or self.check_in_prompt_buckets.get(item.id, 0) >= bucket:
            return

        self.check_in_prompt_buckets[item.id] = bucket
        self._show_running_task_check_in(item, elapsed_seconds)

    def _show_running_task_check_in(
        self,
        item: TodoItem,
        elapsed_seconds: int,
    ) -> None:
        self.check_in_dialog_open = True
        try:
            dialog = RunningTaskCheckInDialog(self.root, item, elapsed_seconds)
            self.root.wait_window(dialog)
            if self.running_task() is not item:
                return
            if dialog.result == "stop":
                self.stop_running_timer()
            elif dialog.result == "move":
                self.reallocate_time_selected()
            else:
                self.status_var.set("Continuing timer.")
        finally:
            self.check_in_dialog_open = False

    def _check_active_without_timer(self) -> None:
        """Remind once per active stretch. Idle time or a running timer resets the watch."""
        if (
            not self.store.path
            or self.idle_dialog_open
            or self.active_without_timer_prompt_open
        ):
            return

        if self.store.running_items():
            self.active_without_timer_started_at = None
            self.active_without_timer_prompt_shown = False
            return

        now = datetime.now()
        idle_seconds = self._current_idle_seconds()
        if idle_seconds is None:
            self.active_without_timer_started_at = None
            self.active_without_timer_prompt_shown = False
            return
        if idle_seconds >= ACTIVE_WITHOUT_TIMER_SECONDS:
            self.active_without_timer_started_at = None
            self.active_without_timer_prompt_shown = False
            return

        if self.active_without_timer_prompt_shown:
            return

        if self.active_without_timer_started_at is None:
            self.active_without_timer_started_at = now
            return

        active_seconds = int(
            (now - self.active_without_timer_started_at).total_seconds()
        )
        if active_seconds < ACTIVE_WITHOUT_TIMER_SECONDS:
            return

        self.active_without_timer_prompt_open = True
        self.active_without_timer_prompt_shown = True
        try:
            dialog = ActiveWithoutTimerDialog(self.root)
            self.root.wait_window(dialog)
            if dialog.result == "quit":
                self.on_close()
                return
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self.quick_add_entry.focus_set()
            self.status_var.set("Choose a task or start a timer.")
        finally:
            self.active_without_timer_prompt_open = False
            self._record_app_activity()

    def debug_trigger_idle_timeout(self) -> None:
        if self.idle_dialog_open:
            return
        forced_idle_seconds = max(1, self.idle_timeout_minutes * 60)
        if not self.trigger_idle_timeout(forced_idle_seconds):
            self.status_var.set("Start a timer before testing idle timeout.")

    def trigger_idle_timeout(self, idle_seconds: int) -> bool:
        if self.idle_dialog_open or self.legacy_file_blocked():
            return False
        running = self.store.running_items()
        if not running:
            return False

        item = running[0]
        if item.timer_started_at is None:
            return False

        detected_at = datetime.now()
        last_activity_at = max(
            item.timer_started_at, detected_at - timedelta(seconds=idle_seconds)
        )
        if isinstance(self.store, SQLiteStore):
            self.store.sessions.pause(
                detected_at.astimezone(), last_activity=last_activity_at.astimezone(),
            )
            self.store.reload()
            self.recover_sqlite_timer()
            return True
        elapsed_to_last_activity = max(
            0,
            int((last_activity_at - item.timer_started_at).total_seconds()),
        )
        event = IdleTimerEvent(
            item_id=item.id,
            description=item.description,
            detected_at=detected_at,
            last_activity_at=last_activity_at,
            running_seconds_at_last_activity=(
                item.time_spent_seconds + elapsed_to_last_activity
            ),
        )

        self.finish_worked_today_segment(item, last_activity_at)
        self.store.stop_timer(item.id, now=detected_at)
        if not self.save_todo_file():
            return False
        self.save_current_config()
        self.refresh_tree(select_item_id=item.id)
        self.status_var.set("Timer stopped after keyboard/mouse inactivity.")
        self._show_idle_timer_dialog(event)
        return True

    def _show_idle_timer_dialog(self, event: IdleTimerEvent) -> None:
        self.idle_dialog_open = True
        try:
            dialog = IdleTimerDialog(self.root, event)
            self.root.wait_window(dialog)
            self._handle_idle_timer_choice(event, dialog.result)
        finally:
            self.idle_dialog_open = False
            self._record_app_activity()

    def _handle_idle_timer_choice(
        self, event: IdleTimerEvent, choice: str
    ) -> None:
        if self.legacy_file_blocked():
            return
        try:
            item = self.store.get_by_id(event.item_id)
        except KeyError:
            self.status_var.set("Idle timer task no longer exists.")
            return

        try:
            item.set_todo_tid_if_missing()
            if choice == "discard_idle":
                item.time_spent_seconds = event.running_seconds_at_last_activity
                item.last_worked_at = event.last_activity_at
                item.timer_started_at = None
                self.status_var.set(
                    "Idle time discarded; timer stopped at last activity."
                )
            elif choice == "discard_idle_restart":
                if item.completed:
                    messagebox.showinfo(
                        APP_TITLE,
                        "Reopen the task before timing it.",
                        parent=self.root,
                    )
                    return
                now = datetime.now()
                item.time_spent_seconds = event.running_seconds_at_last_activity
                item.last_worked_at = event.last_activity_at
                self.store.start_timer(item.id, now=now)
                self.start_worked_today_segment(item, now)
                self.status_var.set(
                    "Idle time discarded; timer restarted on this task."
                )
            elif choice == "keep_time":
                if item.completed:
                    messagebox.showinfo(
                        APP_TITLE,
                        "Reopen the task before timing it.",
                        parent=self.root,
                    )
                    return
                now = datetime.now()
                self.roll_over_worked_today_if_date_changed(now)
                midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
                kept_idle_seconds = max(
                    0, int((now - max(event.last_activity_at, midnight)).total_seconds())
                )
                signature = self.worked_today_task_signature(item)
                self.config.worked_today_seconds[signature] = (
                    self.config.worked_today_seconds.get(signature, 0)
                    + kept_idle_seconds
                )
                item.time_spent_seconds += max(
                    0,
                    int((now - event.detected_at).total_seconds()),
                )
                item.last_worked_at = now
                self.store.start_timer(item.id, now=now)
                self.start_worked_today_segment(item, now)
                self.status_var.set("Idle time kept; timer is still running.")
            else:
                self.status_var.set("Timer left stopped after inactivity.")
            if not self.save_todo_file():
                return
            self.save_current_config()
            self.refresh_tree(select_item_id=item.id)
        except Exception as exc:
            messagebox.showerror(
                APP_TITLE,
                f"Could not update idle timer action:\n{exc}",
                parent=self.root,
            )

    def _tick(self) -> None:
        try:
            if isinstance(self.store, SQLiteStore) and self.store.private_library and not self.migration_blocked:
                self.sync_if_due()
            if self.migration_blocked or (
                self.config.sqlite_file and (
                    not isinstance(self.store, SQLiteStore) or self.store.pending or self.store.waiting_for_importer
                    or self.config.pending_migration
                )
            ):
                self.update_connection_status()
                return
            new_day = self.roll_over_worked_today_if_date_changed()
            if new_day:
                self.save_current_config()
            if self.root.grab_current() is None:
                self.back_up_local_list()
                self.check_for_external_todo_changes_if_due()
                if self.migration_blocked:
                    return
                self._check_idle_timer()
                self._check_running_task_check_in()
                self._check_active_without_timer()
                if self._closing:
                    return
            running = self.store.running_items()
            sort_by_time = (
                self.sort_mode == "worked" or self.column_sort_column in {"spent", "today"}
            )
            rebuild = new_day or (bool(running) and sort_by_time)
            if rebuild:
                self.refresh_tree()
            elif running:
                now = datetime.now()
                for item in running:
                    if self.tree.exists(item.id):
                        spent = format_duration(item.total_elapsed_seconds(now))
                        today = self.current_worked_today_seconds(item, now)
                        self.tree.set(item.id, "spent", spent + " ▶")
                        self.tree.set(
                            item.id, "today", format_duration(today) if today else ""
                        )
            self.update_connection_status()
            if not rebuild:
                self._update_idle_status()
        except MigrationMarkerError as exc:
            self.legacy_file_blocked(exc)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.status_var.set(f"Could not update the task list. {exc}")
        finally:
            if not self._closing:
                self.root.after(1000, self._tick)

    def ensure_file_loaded(self) -> None:
        if not self.store.path:
            raise RuntimeError("Open or create a todo.txt file first.")

    def ensure_archive_file_loaded(self) -> str:
        archive_path = self.archive_path_var.get().strip()
        if archive_path:
            path = Path(archive_path)
            if not path.is_file():
                raise FileNotFoundError(f"Choose or create the missing archive file {path}.")
            self.update_connection_status()
            return str(path)

        path = self.ask_save_text_file(
            "Choose or create archive.txt",
            "archive.txt",
            allow_existing=True,
        )
        if not path:
            raise RuntimeError("Choose or create an archive.txt file first.")
        self.set_archive_file(path)
        archive_path = self.archive_path_var.get().strip()
        if not archive_path:
            raise RuntimeError("Choose or create an archive.txt file first.")
        return archive_path

    @staticmethod
    def today_string() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    @staticmethod
    def _normalized_idle_timeout(value: object) -> int:
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            return DEFAULT_IDLE_TIMEOUT_MINUTES
        return max(1, minutes)

    @staticmethod
    def _normalized_check_in_interval(value: object) -> int:
        try:
            minutes = int(value)
        except (TypeError, ValueError):
            return DEFAULT_CHECK_IN_INTERVAL_MINUTES
        return max(0, minutes)

    def save_close_state(self) -> None:
        if self.migration_blocked:
            return
        now = datetime.now()
        self.sync_config_from_state()
        if self.config.sqlite_file:
            self.config_store.save(self.config)
            if (isinstance(self.store, SQLiteStore) and self.store.running_items()
                    and not self.store.pending):
                self.store.sessions.pause(now.astimezone())
                self.store.reload()
            self.back_up_local_list(final=True)
            return
        running = self.store.running_items()
        for item in running:
            self.finish_worked_today_segment(item, now)
        self.config.last_closed_at = format_timestamp(now) if running else ""
        try:
            self.config_store.save(self.config)
        finally:
            # If restarting or closing fails, keep accounting for the next segment.
            for item in running:
                self.start_worked_today_segment(item, now)
            self.config.last_closed_at = ""

    def on_close(self) -> None:
        if not self.confirm_pending_edits():
            return
        try:
            self.save_close_state()
        except (OSError, ValueError, sqlite3.Error) as exc:
            if not messagebox.askyesno(
                APP_TITLE,
                f"Could not save settings.\n{exc}\n\nClose anyway?",
                parent=self.root,
            ):
                return
        self._closing = True
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    try:
        TodoTimerApp().run()
    except TodoFormatError as exc:
        messagebox.showerror(APP_TITLE, str(exc))
