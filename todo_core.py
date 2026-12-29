from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable
import hashlib
import json
import os
import re
import tempfile
import time
import uuid

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$")
PRIORITY_RE = re.compile(r"^\(([A-Z])\1*\)$")
URL_RE = re.compile(r"https?://\S+")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

DATE_FMT = "%Y-%m-%d"
DATETIME_FMT = "%Y-%m-%d-%H-%M-%S"


class TodoFormatError(ValueError):
    pass


class MigrationMarkerError(OSError):
    """The legacy file may have been superseded by a database."""

    def __init__(self, path: Path, reason: str):
        super().__init__(f"{path.name} is protected. {reason}")
        self.path = path


def check_legacy_file(path: Path) -> None:
    """Reject marked paths without trusting or opening marker contents.

    Args:
        path: Task or archive path, including a proposed new filename.

    Raises:
        MigrationMarkerError: A marker exists or cannot safely be ruled out.
    """
    if path.name.lower().endswith(".migrated.json"):
        raise MigrationMarkerError(path, "A migration marker is not a task file.")
    try:
        for candidate in dict.fromkeys((path.absolute(), path.resolve())):
            marker = candidate.with_name(candidate.name + ".migrated.json")
            try:
                marker.lstat()
            except FileNotFoundError:
                continue
            raise MigrationMarkerError(path, f"Migration marker found:\n{marker}")
    except MigrationMarkerError:
        raise
    except OSError as exc:
        raise MigrationMarkerError(path, f"Could not check for a migration marker.\n{exc}") from exc


def is_date_string(value: str | None) -> bool:
    if not value or not DATE_RE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, DATE_FMT)
    except ValueError:
        return False
    return True


def parse_date_string(value: str | None) -> str | None:
    if not value:
        return None
    if not is_date_string(value):
        raise TodoFormatError(f"Invalid date: {value!r}. Expected YYYY-MM-DD.")
    return value


def format_timestamp(value: datetime) -> str:
    return value.strftime(DATETIME_FMT)


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    if not DATETIME_RE.match(value):
        raise TodoFormatError(
            f"Invalid timestamp: {value!r}. Expected YYYY-MM-DD-HH-MM-SS."
        )
    try:
        return datetime.strptime(value, DATETIME_FMT)
    except ValueError as exc:
        raise TodoFormatError(f"Invalid timestamp {value!r}.") from exc


def parse_duration(value: str | None) -> int:
    """Parses either HH:MM:SS or <seconds>s."""
    if not value:
        return 0
    if value.endswith("s") and value[:-1].isdecimal():
        return max(0, int(value[:-1]))
    parts = value.split(":")
    if len(parts) != 3 or not all(p.isdecimal() for p in parts):
        raise TodoFormatError(
            f"Invalid duration: {value!r}. Expected HH:MM:SS or <seconds>s."
        )
    hours, minutes, seconds = map(int, parts)
    return max(0, hours * 3600 + minutes * 60 + seconds)


def format_duration(total_seconds: int) -> str:
    total_seconds = max(0, int(total_seconds))
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def normalize_priority(value: str | None) -> str | None:
    """Accept one letter repeated any number of times, without parentheses."""
    if value is None:
        return None
    priority = value.strip().upper()
    if not priority:
        return None
    if not re.fullmatch(r"[A-Z]+", priority) or len(set(priority)) != 1:
        raise TodoFormatError(
            f"Invalid priority {priority!r}. "
            "Expected repeated A-Z letters like A, AA, or BBB."
        )
    return priority


def priority_sort_key(priority: str | None) -> tuple[str, int]:
    """Longer priorities sort first within each letter. Unset priorities sort last."""
    normalized = normalize_priority(priority)
    if normalized is None:
        return ("Z{", 0)
    return (normalized[0], -len(normalized))


def validate_task_id(value: str) -> str:
    if not TASK_ID_RE.fullmatch(value):
        raise TodoFormatError(
            f"Invalid task id {value!r}. Expected letters, numbers, "
            "underscores, or hyphens."
        )
    return value


@dataclass(slots=True)
class TodoItem:
    description: str = ""
    completed: bool = False
    priority: str | None = None
    creation_date: str | None = None
    completion_date: str | None = None
    time_spent_seconds: int = 0
    timer_started_at: datetime | None = None
    last_worked_at: datetime | None = None
    line_index: int = -1
    task_id: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    due_date: str | None = None

    def __post_init__(self) -> None:
        self.priority = normalize_priority(self.priority)
        if self.task_id is not None:
            self.task_id = validate_task_id(self.task_id)
        self.creation_date = parse_date_string(self.creation_date)
        self.completion_date = parse_date_string(self.completion_date)
        self.due_date = parse_date_string(self.due_date)
        self.time_spent_seconds = max(0, int(self.time_spent_seconds))
        if isinstance(self.timer_started_at, str):
            self.timer_started_at = parse_timestamp(self.timer_started_at)
        if isinstance(self.last_worked_at, str):
            self.last_worked_at = parse_timestamp(self.last_worked_at)
        self.description = normalize_single_line(self.description)

    def set_todo_tid_if_missing(self) -> str:
        """Leave untouched legacy lines free of generated IDs until their first edit."""
        if self.task_id is None:
            self.task_id = validate_task_id(self.id)
        return self.task_id

    @property
    def legacy_time_key(self) -> str:
        """Return the date/description key used for daily time before persisted IDs."""
        return json.dumps([self.creation_date or "", self.description], separators=(",", ":"))

    @property
    def projects(self) -> list[str]:
        return split_task_description_tags(self.description)[1]

    @property
    def contexts(self) -> list[str]:
        return [
            token
            for token in self.description.split()
            if token.startswith("@") and len(token) > 1
        ]

    def total_elapsed_seconds(self, now: datetime | None = None) -> int:
        total = self.time_spent_seconds
        if self.timer_started_at is not None:
            current = now or datetime.now()
            elapsed = int((current - self.timer_started_at).total_seconds())
            total += max(0, elapsed)
        return total

    def start_timer(self, now: datetime | None = None) -> None:
        if self.timer_started_at is None:
            self.set_todo_tid_if_missing()
            self.timer_started_at = now or datetime.now()

    def stop_timer(self, now: datetime | None = None) -> int:
        if self.timer_started_at is None:
            return 0
        self.set_todo_tid_if_missing()
        current = now or datetime.now()
        elapsed = max(0, int((current - self.timer_started_at).total_seconds()))
        self.time_spent_seconds += elapsed
        self.last_worked_at = current
        self.timer_started_at = None
        return elapsed


@dataclass(slots=True)
class AppConfig:
    last_file: str = ""
    archive_file: str = ""
    sqlite_file: str = ""
    sqlite_library_id: str = ""
    pending_migration: str = ""
    update_repository: str = "origin"
    update_branch: str = "main"
    check_updates_on_startup: bool = True
    openai_api_key: str = ""
    last_closed_at: str = ""
    project_filter: str = ""
    column_widths: dict[str, int] = field(default_factory=dict)
    window_geometry: str = ""
    sort_mode: str = "priority"
    column_sort_column: str = ""
    column_sort_direction: str = ""
    show_completed: bool = True
    christmas_accents: str = "december"
    idle_timeout_minutes: int = 10
    check_in_interval_minutes: int = 0
    worked_today_date: str = ""
    worked_today_seconds: dict[str, int] = field(default_factory=dict)
    worked_today_active_started_at: dict[str, str] = field(default_factory=dict)

    @property
    def text_list_to_upgrade(self) -> Path | None:
        """Return the original list only if no local database has been selected."""
        if self.sqlite_file or self.sqlite_library_id or self.pending_migration or not self.last_file:
            return None
        return Path(self.last_file).absolute()


@dataclass(frozen=True, slots=True)
class TodoTaskLineChange:
    shadow_item: TodoItem
    disk_item: TodoItem


@dataclass(slots=True)
class TodoTaskLineDiff:
    modified_tasks: list[TodoTaskLineChange] = field(default_factory=list)
    added_tasks: list[TodoItem] = field(default_factory=list)
    removed_tasks: list[TodoItem] = field(default_factory=list)
    unmatched_added_lines: list[str] = field(default_factory=list)
    unmatched_removed_lines: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class TodoFileChange:
    todo_path: Path
    disk_content: str
    added_lines: int
    removed_lines: int
    task_diff: TodoTaskLineDiff


def _atomic_write(path: Path, content: str, *, legacy_paths: tuple[Path, ...] = ()) -> None:
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            delete=False,
            dir=path.parent,
            encoding="utf-8",
        ) as handle:
            temp_name = handle.name
            handle.write(content)

        for attempt in range(10):
            # A marker can arrive while the temporary file or a lock is pending.
            for legacy_path in legacy_paths:
                check_legacy_file(legacy_path)
            try:
                Path(temp_name).replace(path)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.2)
    finally:
        if temp_name and Path(temp_name).exists():
            Path(temp_name).unlink()


class TodoFileShadow:
    """Stores per-file todo.txt baselines for external change detection."""

    def __init__(self, folder: str | os.PathLike[str]) -> None:
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)

    def shadow_path_for(self, todo_path: str | os.PathLike[str]) -> Path:
        resolved = str(Path(todo_path).resolve())
        digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
        return self.folder / f"todo_{digest}.txt"

    def detect_external_change(
        self,
        todo_path: str | os.PathLike[str],
        baseline: str | None = None,
    ) -> TodoFileChange | None:
        """Use the shared shadow on open and this window's snapshot thereafter."""
        file_path = Path(todo_path)
        if baseline is None:
            shadow_path = self.shadow_path_for(file_path)
            if not shadow_path.exists():
                return None
            baseline = shadow_path.read_text(encoding="utf-8-sig")
        disk_content = file_path.read_text(encoding="utf-8-sig")
        if disk_content == baseline:
            return None

        disk_lines = Counter(disk_content.splitlines())
        shadow_lines = Counter(baseline.splitlines())
        added_lines = sum((disk_lines - shadow_lines).values())
        removed_lines = sum((shadow_lines - disk_lines).values())
        task_diff = self.describe_task_line_changes(baseline, disk_content)
        return TodoFileChange(
            todo_path=file_path,
            disk_content=disk_content,
            added_lines=added_lines,
            removed_lines=removed_lines,
            task_diff=task_diff,
        )

    def describe_task_line_changes(
        self,
        shadow_content: str,
        disk_content: str,
    ) -> TodoTaskLineDiff:
        """Compare by stable ID, treating duplicate IDs as unmatched lines."""
        shadow_tasks, shadow_unmatched = self.task_lines_by_tid(shadow_content)
        disk_tasks, disk_unmatched = self.task_lines_by_tid(disk_content)
        unmatched_added_lines = self.changed_unmatched_lines(
            disk_unmatched,
            shadow_unmatched,
        )
        unmatched_removed_lines = self.changed_unmatched_lines(
            shadow_unmatched,
            disk_unmatched,
        )

        modified = []
        for task_id in sorted(shadow_tasks.keys() & disk_tasks.keys()):
            previous_line, previous = shadow_tasks[task_id]
            current_line, current = disk_tasks[task_id]
            if previous_line != current_line:
                modified.append(TodoTaskLineChange(previous, current))

        return TodoTaskLineDiff(
            modified_tasks=modified,
            added_tasks=[
                item for key, (_, item) in disk_tasks.items() if key not in shadow_tasks
            ],
            removed_tasks=[
                item for key, (_, item) in shadow_tasks.items() if key not in disk_tasks
            ],
            unmatched_added_lines=unmatched_added_lines,
            unmatched_removed_lines=unmatched_removed_lines,
        )

    @staticmethod
    def diff_updates_only_time_metadata(
        task_diff: TodoTaskLineDiff,
    ) -> bool:
        """Only matched tasks may change, and only spent, active or lastworked."""
        if (
            not task_diff.modified_tasks
            or task_diff.added_tasks
            or task_diff.removed_tasks
            or task_diff.unmatched_added_lines
            or task_diff.unmatched_removed_lines
        ):
            return False
        return all(
            TodoFileShadow.task_change_updates_only_time_metadata(change)
            for change in task_diff.modified_tasks
        )

    @staticmethod
    def diff_can_auto_accept_without_merge_base(
        task_diff: TodoTaskLineDiff,
    ) -> bool:
        """Only lastworked can change safely without merging work from both copies."""
        if not TodoFileShadow.diff_updates_only_time_metadata(task_diff):
            return False
        return all(
            change.shadow_item.time_spent_seconds == change.disk_item.time_spent_seconds
            and change.shadow_item.timer_started_at == change.disk_item.timer_started_at
            for change in task_diff.modified_tasks
        )

    @staticmethod
    def task_change_updates_only_time_metadata(
        change: TodoTaskLineChange,
    ) -> bool:
        shadow = change.shadow_item
        disk = change.disk_item
        non_time_fields_match = (
            shadow.task_id == disk.task_id
            and shadow.description == disk.description
            and shadow.completed == disk.completed
            and shadow.priority == disk.priority
            and shadow.creation_date == disk.creation_date
            and shadow.completion_date == disk.completion_date
        )
        time_fields_changed = (
            shadow.time_spent_seconds != disk.time_spent_seconds
            or shadow.timer_started_at != disk.timer_started_at
            or shadow.last_worked_at != disk.last_worked_at
        )
        return non_time_fields_match and time_fields_changed

    @staticmethod
    def changed_unmatched_lines(
        changed_lines: list[str],
        baseline_lines: list[str],
    ) -> list[str]:
        """Subtract equal lines with multiplicity, preserving source order."""
        remaining_baseline = Counter(baseline_lines)
        result: list[str] = []
        for line in changed_lines:
            if remaining_baseline[line]:
                remaining_baseline[line] -= 1
            else:
                result.append(line)
        return result

    @staticmethod
    def task_lines_by_tid(
        content: str,
    ) -> tuple[dict[str, tuple[str, TodoItem]], list[str]]:
        """Map unique IDs to raw and parsed lines. Keep ambiguous lines separate."""
        task_lines: dict[str, tuple[str, TodoItem]] = {}
        unmatched_lines: list[str] = []
        duplicate_task_ids: set[str] = set()

        for line_number, line in enumerate(content.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                item = parse_todo_line(line, line_index=line_number - 1)
            except TodoFormatError:
                unmatched_lines.append(line)
                continue
            if item.task_id is None:
                unmatched_lines.append(line)
                continue
            if item.task_id in task_lines:
                duplicate_task_ids.add(item.task_id)
                unmatched_lines.append(task_lines[item.task_id][0])
                unmatched_lines.append(line)
                del task_lines[item.task_id]
                continue
            if item.task_id in duplicate_task_ids:
                unmatched_lines.append(line)
                continue
            task_lines[item.task_id] = (line, item)

        return task_lines, unmatched_lines

    def write_baseline(
        self,
        todo_path: str | os.PathLike[str],
        content: str | None = None,
    ) -> None:
        file_path = Path(todo_path)
        baseline = (
            file_path.read_text(encoding="utf-8-sig")
            if content is None
            else content
        )
        self.folder.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.shadow_path_for(file_path), baseline)


class ConfigStore:
    def __init__(self, app_name: str = "TodoTimerTXT") -> None:
        self._needs_backup = False
        self.path = self._default_path(app_name)
        self.loaded = False
        self.load_message = "Config not loaded yet."

    @staticmethod
    def _default_path(app_name: str) -> Path:
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / ".config"
        folder = base / app_name
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "config.json"

    def load(self) -> AppConfig:
        self.loaded = False
        self._needs_backup = False
        if not self.path.exists():
            self.load_message = "Config file not found; using defaults."
            return AppConfig()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Config file must contain a JSON object.")
            if data.get("pending_private"):
                raise TodoFormatError(
                    "This profile has an unfinished sync setup. Reopen it with the "
                    "multiuser version before switching. Your files have not been changed."
                )
            defaults = AppConfig()
            filtered = {
                setting.name: data[setting.name]
                for setting in fields(AppConfig)
                if type(data.get(setting.name)) is type(getattr(defaults, setting.name))
            }
            self.loaded = True
            ignored = len(data) - len(filtered)
            if ignored:
                self.load_message = (
                    f"Ignored {ignored} unknown or invalid setting(s)."
                )
            else:
                self.load_message = "Loaded config."
            config = AppConfig(**filtered)
            config.worked_today_seconds = {
                key: value for key, value in config.worked_today_seconds.items()
                if type(value) is int and value > 0
            }
            for key, value in list(config.worked_today_active_started_at.items()):
                try:
                    if isinstance(value, str) and parse_timestamp(value):
                        continue
                except TodoFormatError:
                    pass
                del config.worked_today_active_started_at[key]
            return config
        except TodoFormatError:
            # An interrupted enrollment is not corrupt settings. Never replace its journal.
            raise
        except (OSError, ValueError) as exc:
            self._needs_backup = True
            self.load_message = f"Could not load config: {exc}"
            return AppConfig()

    def save(self, config: AppConfig) -> None:
        try:
            if self._needs_backup:
                # Startup can save defaults before the user sees a load error.
                original = self.path.read_bytes()
                backup_path = self.path.with_suffix(".json.bak")
                if backup_path.exists():
                    backup_path = backup_path.with_suffix(f".bak.{uuid.uuid4().hex}")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                with os.fdopen(os.open(backup_path, flags, 0o600), "wb") as backup:
                    backup.write(original)
                self._needs_backup = False
            _atomic_write(self.path, json.dumps(asdict(config), indent=2))
        except OSError as exc:
            self.loaded = False
            self.load_message = f"Could not save config: {exc}"
            raise
        self.loaded = True
        self.load_message = "Saved config."


class TodoStore:
    editable_fields = frozenset({"description", "priority", "creation_date", "completed", "completion_date"})

    def __init__(self) -> None:
        self.path: Path | None = None
        self.items: list[TodoItem] = []
        self.loaded_content = ""
        self._clean_serialization = ""

    @property
    def has_unsaved_changes(self) -> bool:
        # Whitespace and legacy metadata can normalize even without a user edit.
        return self.serialize_content() != self._clean_serialization

    def load(self, path: str | os.PathLike[str]) -> list[TodoItem]:
        file_path = Path(path)
        check_legacy_file(file_path)
        return self.load_content(file_path, file_path.read_text(encoding="utf-8-sig"))

    def load_content(self, file_path: Path, content: str) -> list[TodoItem]:
        check_legacy_file(file_path)
        items = []
        ids = set()
        for index, line in enumerate(content.splitlines()):
            if not line.strip():
                continue
            try:
                item = parse_todo_line(line, line_index=index)
                if item.id in ids:
                    raise TodoFormatError(f"Duplicate task ID {item.id!r}.")
            except TodoFormatError as exc:
                raise TodoFormatError(
                    f"{file_path.name} line {index + 1}: {exc}"
                ) from exc
            ids.add(item.id)
            items.append(item)

        self.path = file_path
        self.items = items
        self.loaded_content = content
        self._clean_serialization = self.serialize_content()
        return self.items

    def save(self, *, archive_path: Path | None = None) -> None:
        """Save the current list, guarding both paths during an archive operation."""
        if self.path is None:
            raise RuntimeError("No todo.txt file is loaded.")
        content = self.serialize_content()
        paths = (self.path,) if archive_path is None else (archive_path, self.path)
        _atomic_write(self.path, content, legacy_paths=paths)
        self.loaded_content = self._clean_serialization = content
        for index, item in enumerate(self.items):
            item.line_index = index

    def serialize_content(self) -> str:
        """Include the final newline used by save for any non-empty list."""
        serialized = "\n".join(serialize_todo_line(item) for item in self.items)
        if serialized:
            serialized += "\n"
        return serialized

    def archive_completed(self, archive_path: str | os.PathLike[str]) -> int:
        if self.path is None:
            raise RuntimeError("No todo.txt file is loaded.")

        completed = [item for item in self.items if item.completed]
        if not completed:
            return 0
        file_path = Path(archive_path)
        check_legacy_file(self.path)
        check_legacy_file(file_path)
        if file_path.exists() and file_path.samefile(self.path):
            raise ValueError("Choose a different file for the archive.")
        file_path.parent.mkdir(parents=True, exist_ok=True)
        existing = (
            file_path.read_text(encoding="utf-8")
            if file_path.exists()
            else ""
        )
        archive_lines = "\n".join(
            serialize_todo_line(replace(item, task_id=item.id)) for item in completed
        )
        separator = "" if not existing or existing.endswith("\n") else "\n"
        appended = f"{existing}{separator}{archive_lines}\n"
        _atomic_write(file_path, appended, legacy_paths=(self.path, file_path))

        previous_items = self.items
        self.items = [item for item in self.items if not item.completed]
        try:
            self.save(archive_path=file_path)
        except Exception:
            self.items = previous_items
            # A failed second write must not duplicate tasks on the next attempt.
            if file_path.read_text(encoding="utf-8") == appended:
                _atomic_write(file_path, existing, legacy_paths=(file_path,))
            raise
        return len(completed)

    def add_from_text(self, text: str) -> TodoItem:
        return self.add_item(parse_todo_line(text))

    def add_item(self, item: TodoItem) -> TodoItem:
        """Add an already parsed task using the same checks as a pasted line."""
        item.set_todo_tid_if_missing()
        if any(other.id == item.id for other in self.items):
            raise TodoFormatError(f"Duplicate task ID {item.id!r}.")
        if item.timer_started_at and (item.completed or self.running_items()):
            raise TodoFormatError("Only one incomplete task can have an active timer.")
        item.line_index = len(self.items)
        self.items.append(item)
        return item

    def get_by_id(self, item_id: str) -> TodoItem:
        for item in self.items:
            if item.id == item_id:
                return item
        raise KeyError(item_id)

    def delete_item(self, item_id: str) -> None:
        self.items = [item for item in self.items if item.id != item_id]
        for index, item in enumerate(self.items):
            item.line_index = index

    def toggle_complete(
        self, item_id: str, today: str | None = None
    ) -> TodoItem:
        item = self.get_by_id(item_id)
        item.set_todo_tid_if_missing()
        if item.completed:
            item.completed = False
            item.completion_date = None
        else:
            item.stop_timer()
            item.completed = True
            item.completion_date = today or datetime.now().strftime(DATE_FMT)
            item.priority = None
        return item

    def adjust_priority(self, item_id: str, direction: int) -> TodoItem:
        item = self.get_by_id(item_id)
        if item.completed or direction == 0:
            return item
        item.set_todo_tid_if_missing()
        if item.priority is None:
            item.priority = "A" if direction < 0 else "Z"
            return item
        if direction < 0:
            if item.priority[0] == "A":
                item.priority += "A"
                return item
            code = ord(item.priority[0]) - 1
        else:
            if len(item.priority) > 1:
                item.priority = item.priority[:-1]
                return item
            code = min(ord("Z"), ord(item.priority[0]) + 1)
        item.priority = chr(code)
        return item

    def clear_priority(self, item_id: str) -> TodoItem:
        item = self.get_by_id(item_id)
        item.set_todo_tid_if_missing()
        item.priority = None
        return item

    def update_item(self, item_id: str, **changes: object) -> TodoItem:
        item = self.get_by_id(item_id)
        for key in changes:
            if key not in self.editable_fields:
                raise AttributeError(key)
        validated = replace(item, **changes)
        if "description" in changes:
            parsed = parse_todo_line(serialize_todo_line(validated))
            if parsed.description != validated.description:
                raise TodoFormatError(
                    "The description contains reserved todo.txt fields. "
                    "Reword it to keep those fields as text."
                )
        item.set_todo_tid_if_missing()
        for key in changes:
            setattr(item, key, getattr(validated, key))
        return item

    def stop_all_timers(
        self,
        except_item_id: str | None = None,
        now: datetime | None = None,
    ) -> list[TodoItem]:
        changed: list[TodoItem] = []
        for item in self.items:
            if item.id == except_item_id:
                continue
            if item.timer_started_at is not None:
                item.stop_timer(now=now)
                changed.append(item)
        return changed

    def start_timer(self, item_id: str, now: datetime | None = None) -> TodoItem:
        item = self.get_by_id(item_id)
        if item.completed:
            raise ValueError("Reopen the task before timing it.")
        current = now or datetime.now()
        self.stop_all_timers(except_item_id=item_id, now=current)
        item.start_timer(now=current)
        return item

    def stop_timer(self, item_id: str, now: datetime | None = None) -> TodoItem:
        item = self.get_by_id(item_id)
        item.stop_timer(now=now)
        return item

    def running_items(self) -> list[TodoItem]:
        return [
            item for item in self.items if item.timer_started_at is not None
        ]

    def iter_sorted(
        self, sort_mode: str = "priority", show_completed: bool = True
    ) -> Iterable[TodoItem]:
        items = list(self.items)
        if not show_completed:
            items = [item for item in items if not item.completed]

        if sort_mode == "file":
            key = lambda item: item.line_index
        elif sort_mode == "created":
            key = lambda item: (
                item.completed,
                item.creation_date or "9999-99-99",
                priority_sort_key(item.priority),
                item.line_index,
            )
        elif sort_mode == "description":
            key = lambda item: (
                item.completed,
                normalize_sort_text(item.description),
                priority_sort_key(item.priority),
                item.line_index,
            )
        elif sort_mode == "worked":
            key = lambda item: (
                item.completed,
                -item.total_elapsed_seconds(),
                priority_sort_key(item.priority),
                item.line_index,
            )
        else:  # priority
            key = lambda item: (
                item.completed,
                priority_sort_key(item.priority),
                item.creation_date or "9999-99-99",
                item.line_index,
            )
        return sorted(items, key=key)


def normalize_single_line(value: str) -> str:
    return " ".join(value.split())


def normalize_sort_text(value: str) -> str:
    return normalize_single_line(value).casefold()


def is_project_tag_token(token: str) -> bool:
    return token.startswith("+") and len(token) > 1


def split_task_description_tags(description: str) -> tuple[str, list[str]]:
    tokens = description.split()
    tag_tokens = [token for token in tokens if is_project_tag_token(token)]
    description_tokens = [
        token for token in tokens if not is_project_tag_token(token)
    ]
    return " ".join(description_tokens), tag_tokens


def normalize_project_tag_tokens(tags: str) -> list[str]:
    project_tags: list[str] = []
    for token in tags.split():
        tag = token if token.startswith("+") else f"+{token}"
        if is_project_tag_token(tag):
            project_tags.append(tag)
    return project_tags


def compose_task_description(description: str, tags: str) -> str:
    description_text, inline_tags = split_task_description_tags(description)
    project_tags = inline_tags + normalize_project_tag_tokens(tags)
    return normalize_single_line(" ".join([description_text, *project_tags]))


def extract_first_url(text: str) -> str | None:
    match = URL_RE.search(text)
    return match.group(0) if match else None


def parse_todo_line(line: str, line_index: int = -1) -> TodoItem:
    raw = normalize_single_line(line)
    if not raw:
        return TodoItem(description="", line_index=line_index)

    tokens = raw.split()
    index = 0
    completed = False
    priority = None
    creation_date = None
    completion_date = None

    if tokens and tokens[0] == "x":
        completed = True
        index += 1
        if index < len(tokens) and DATE_RE.fullmatch(tokens[index]):
            completion_date = tokens[index]
            index += 1
        if index < len(tokens) and DATE_RE.fullmatch(tokens[index]):
            creation_date = tokens[index]
            index += 1
    else:
        if index < len(tokens):
            match = PRIORITY_RE.match(tokens[index])
            if match:
                priority = tokens[index][1:-1]
                index += 1
        if index < len(tokens) and DATE_RE.fullmatch(tokens[index]):
            creation_date = tokens[index]
            index += 1

    description_tokens: list[str] = []
    metadata = {}
    for token in tokens[index:]:
        key, _, value = token.partition(":")
        if value and key in {"tid", "spent", "active", "lastworked"}:
            try:
                if key == "tid":
                    parsed = validate_task_id(value)
                elif key == "spent":
                    parsed = parse_duration(value)
                else:
                    parsed = parse_timestamp(value)
            except TodoFormatError:
                # Legacy files may use spent: or tid: labels as ordinary words.
                if key in {"active", "lastworked"}:
                    raise
            else:
                if key in metadata:
                    raise TodoFormatError(f"Multiple {key} fields in one task.")
                metadata[key] = parsed
                continue
        description_tokens.append(token)

    task_id = metadata.get("tid")
    return TodoItem(
        description=" ".join(description_tokens),
        completed=completed,
        priority=priority,
        creation_date=creation_date,
        completion_date=completion_date,
        time_spent_seconds=metadata.get("spent", 0),
        timer_started_at=metadata.get("active"),
        last_worked_at=metadata.get("lastworked"),
        line_index=line_index,
        task_id=task_id,
        id=task_id or uuid.uuid4().hex,
    )


def serialize_todo_line(item: TodoItem) -> str:
    parts: list[str] = []
    if item.completed:
        parts.append("x")
        if item.completion_date:
            parts.append(item.completion_date)
        if item.creation_date:
            parts.append(item.creation_date)
    else:
        if item.priority:
            parts.append(f"({item.priority})")
        if item.creation_date:
            parts.append(item.creation_date)

    metadata = []
    if item.task_id:
        metadata.append(f"tid:{item.task_id}")
    if item.time_spent_seconds > 0:
        metadata.append(f"spent:{format_duration(item.time_spent_seconds)}")
    if item.last_worked_at is not None:
        metadata.append(f"lastworked:{format_timestamp(item.last_worked_at)}")
    if item.timer_started_at is not None:
        metadata.append(f"active:{format_timestamp(item.timer_started_at)}")

    if item.description:
        description = normalize_single_line(item.description)
        first = description.partition(" ")[0]
        # Moving all metadata to the end can expose a literal prefix as a field.
        if (not parts and (first == "x" or PRIORITY_RE.fullmatch(first))) or (
            not item.creation_date and DATE_RE.fullmatch(first)
        ):
            parts.append(metadata.pop(0) if metadata else "spent:00:00:00")
        parts.append(description)
    parts.extend(metadata)
    return " ".join(part for part in parts if part)
