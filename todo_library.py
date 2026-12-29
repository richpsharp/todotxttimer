"""Local desktop library. Keep task edits, archive state and session changes together."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import fields, replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from typing import Iterator
import uuid

from todo_core import (
    TodoFormatError, TodoItem, TodoStore, _atomic_write, format_timestamp, parse_timestamp,
)
from todo_sessions import (
    DESKTOP_VERSION, DESKTOP_VERSIONS, SESSION_SCHEMA, SESSION_VERSION, SessionStore,
)
from todo_sqlite import SCHEMA
from todo_sync import TABLES, description_conflicts, replay
from todo_upgrade import (
    _check_sidecars, _file_digest, _publish, _verify_sources, copy_database, verify_database,
)


def _link_private_tag(db: sqlite3.Connection, task_id: str, label: str) -> None:
    """Link a task to a private tag in this library only.

    Args:
        db: Desktop database in the task's write or migration transaction.
        task_id: Internal task UUID, not the text tid.
        label: Original project token including the leading plus sign.
    """
    key = label.casefold()
    db.execute(
        """INSERT INTO tags (id, name, name_key, scope)
           VALUES (?, ?, ?, 'private') ON CONFLICT(scope, name_key) DO NOTHING""",
        (uuid.uuid4().hex, label, key),
    )
    db.execute(
        """INSERT INTO task_tags (task_id, tag_id)
           SELECT ?, id FROM tags WHERE scope='private' AND name_key=?
           ON CONFLICT(task_id, tag_id) DO NOTHING""",
        (task_id, key),
    )


def _snapshot_path(source: Path, purpose: str, now: datetime) -> Path:
    """Choose a sibling backup name, preserving earlier copies on a same-second retry."""
    stamp = now.strftime("%Y_%m_%d_%H_%M_%S")
    prefix = f"{source.stem}_{purpose}"
    destination = source.with_name(f"{prefix}_{stamp}.sqlite3")
    if destination.exists():
        destination = source.with_name(f"{prefix}_{uuid.uuid4().hex[:8]}_{stamp}.sqlite3")
    return destination


def open_library(path: Path, *, create: bool = False, expected_id: str = "",
                 desktop: bool = False) -> SQLiteStore:
    """Create an empty library or validate and open an existing one.

    Args:
        path: Local database path. Never implicitly create a missing library.
        create: Require a new path and initialize an empty desktop database.
        expected_id: Previously selected identity, checked on startup and reload.
        desktop: Reject direct activation of a backup, even after renaming it.

    Returns:
        A desktop store ready to display, possibly with pending timer recovery.
    """
    path = path.absolute()
    version = None
    if path.is_symlink():
        raise TodoFormatError("Select a local library file, not a shortcut or symbolic link.")
    if path.parent.name == "ready" and path.parent.parent.name.endswith(".upgrade"):
        raise TodoFormatError("Open the promoted library, not the temporary upgrade stage.")
    if create:
        if path.exists():
            raise FileExistsError(path)
        _check_sidecars(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        if not path.is_file():
            raise FileNotFoundError(f"Library not found: {path}")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            version = verify_database(db)
            if desktop and db.execute("SELECT 1 FROM sqlite_master WHERE name='folder_snapshot'").fetchone():
                raise TodoFormatError("This is a backup. Import the original todo.txt to sync "
                                      "or use File > Restore a backup for a separate copy.")
            if version in DESKTOP_VERSIONS:
                identity, revision = db.execute("SELECT id, revision FROM desktop_library").fetchone()
                if expected_id and expected_id != identity:
                    raise TodoFormatError("A different library is now at this path.")
            elif version != SESSION_VERSION or expected_id:
                raise TodoFormatError("Open a desktop library or a version 2 session database.")
        if version != DESKTOP_VERSION:
            copy_database(
                path, _snapshot_path(path, f"before_desktop_v{DESKTOP_VERSION}", datetime.now()),
                expected_library=(identity, revision) if version in DESKTOP_VERSIONS else None,
            )

    if version != DESKTOP_VERSION:
        with TemporaryDirectory(dir=path.parent) as folder:
            target = Path(folder) / "new.sqlite3" if create else path
            if create:
                target.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as db, db:
                db.execute("PRAGMA foreign_keys = ON")
                if create:
                    db.executescript(SCHEMA + SESSION_SCHEMA)
                    db.execute("INSERT INTO local_identity VALUES (?, ?)",
                               (uuid.uuid4().hex, uuid.uuid4().hex))
                else:
                    db.execute("BEGIN IMMEDIATE")
                    if verify_database(db) != version:
                        raise TodoFormatError("Library changed during upgrade. Reopen it.")
                if create or version == SESSION_VERSION:
                    identity, revision = uuid.uuid4().hex, 0
                    db.execute("ALTER TABLE tasks ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0 "
                               "CHECK (deleted IN (0,1))")
                    db.execute("CREATE TABLE desktop_library (id TEXT PRIMARY KEY NOT NULL, "
                               "revision INTEGER NOT NULL)")
                    db.execute("INSERT INTO desktop_library VALUES (?, ?)", (identity, revision))
                else:
                    # Keep the existing marker and make the new schema eligible for backup.
                    changed = db.execute(
                        "UPDATE desktop_library SET revision=revision+1 WHERE id=? AND revision=?",
                        (identity, revision),
                    )
                    if not changed.rowcount:
                        raise TodoFormatError("Library changed during upgrade. Reopen it.")
                    revision += 1
                db.execute("""ALTER TABLE tasks ADD COLUMN due_date TEXT CHECK (
                    due_date IS NULL OR (due_date >= '0001-01-01' AND due_date IS date(due_date, '+0 days'))
                )""")
                db.execute("""CREATE TABLE tags (
                    id TEXT PRIMARY KEY NOT NULL,
                    name TEXT NOT NULL,
                    name_key TEXT NOT NULL,
                    scope TEXT NOT NULL CHECK (scope='private'),
                    UNIQUE (scope, name_key)
                )""")
                db.execute("ALTER TABLE task_tags RENAME TO legacy_task_tags")
                db.execute("""CREATE TABLE task_tags (
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    tag_id TEXT NOT NULL REFERENCES tags(id),
                    PRIMARY KEY (task_id, tag_id)
                )""")
                for task_id, label in db.execute("SELECT task_id, tag FROM legacy_task_tags"):
                    _link_private_tag(db, task_id, label)
                db.execute("DROP TABLE legacy_task_tags")
                db.execute("CREATE INDEX tasks_by_tag ON task_tags (tag_id, task_id)")
                db.execute(f"PRAGMA user_version={DESKTOP_VERSION}")
                verify_database(db)
            if create:
                _publish(target, path)
    return SQLiteStore(path, identity, revision)


def mark_converted_list(database: Path) -> None:
    """Publish only a matching local migration marker, including on a retry.

    Args:
        database: Promoted library identified by the adjacent upgrade journal.
            Neither absolute paths nor settings are copied to the marker.
    """
    journal = database.with_name(database.name + ".upgrade")
    manifest = json.loads((journal / "manifest.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        attempt, identity = db.execute("SELECT attempt, id FROM local_import, desktop_library").fetchone()
    if attempt != manifest["attempt"] or database != Path(manifest["destination"]):
        raise TodoFormatError("The selected library does not match the conversion journal.")
    sources = manifest["sources"]
    todo = Path(sources["todo"]["path"])
    marker = todo.with_name(todo.name + ".migrated.json")
    content = {
        "version": 1, "mode": "local", "library_id": identity, "migrated_at": manifest["as_of"],
        "todo_sha256": sources["todo"]["sha256"],
        "archive_sha256": sources["archive"]["sha256"] if sources["archive"] else None,
    }
    if marker.exists() and json.loads(marker.read_text(encoding="utf-8")) == content:
        return
    _verify_sources(journal, manifest)
    with TemporaryDirectory(dir=todo.parent) as folder:
        temporary = Path(folder) / "marker.json"
        temporary.write_text(json.dumps(content, indent=2), encoding="utf-8")
        _publish(temporary, marker)


class SQLiteStore(TodoStore):
    """Editable task view over a local database, using text IDs as tree row IDs."""

    editable_fields = TodoStore.editable_fields | {"due_date"}

    def __init__(self, path: Path, identity: str, revision: int):
        super().__init__()
        self.path = path
        self.sessions = SessionStore(path)
        self.sessions.library_id = identity
        self.sessions.revision = revision
        self._saved: dict[str, TodoItem] = {}
        journal = path.with_name(path.name + ".upgrade")
        self.backup_journal = journal if journal.is_dir() else None
        self.sync_error = ""
        self.conflicts = {}
        if self.backup_journal:
            with self.sessions.transaction() as db:
                installed = db.execute("SELECT 1 FROM sqlite_master WHERE name='folder_log'").fetchone()
            if not installed:
                # A first sync-capable backup becomes the common baseline. Earlier
                # snapshots lack the history needed to catch up after a restore.
                with self.sessions.transaction(write=True) as db:
                    for statement in TABLES:
                        db.execute(statement)
            self.sessions.folder_sync = True
        self.backed_up_revision = -1
        self.next_backup_check = datetime.min
        self.backup_error = ""
        self.reload()

    def back_up_changes(
        self, now: datetime, *, final: bool = False, initial: bool = False,
    ) -> Path | None:
        """Save a verified snapshot beside the original text list after a change.

        Args:
            now: Local wall time for the daily schedule and timestamped filename.
            final: Flush same-day edits before closing or leaving this list.
            initial: Require a verified backup path for the upgrade notice,
                even when restarting after writing the first backup.

        Returns:
            The verified snapshot path, or None when no backup was due.

        Raises:
            OSError, ValueError, sqlite3.Error: The original location, library
                identity or snapshot could not be verified. The live list stays open.
        """
        journal = self.backup_journal
        revision = self.sessions.revision
        if journal is None:
            if initial:
                raise TodoFormatError("The upgrade record is missing.")
            return None
        if not initial and (revision == self.backed_up_revision or
                            (not final and now < self.next_backup_check)):
            return None

        # Retry an unavailable folder without doing filesystem I/O on every tick.
        self.next_backup_check = now + timedelta(minutes=5)
        identity = self.sessions.library_id
        receipt = journal / "backup.json"
        today = now.date().isoformat()
        midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        previous = None
        if receipt.exists():
            previous = json.loads(receipt.read_text(encoding="utf-8"))
            if previous["library_id"] != identity:
                raise TodoFormatError("The backup record belongs to another list.")
            if previous["revision"] == revision and not initial:
                self.backed_up_revision = revision
                self.next_backup_check = midnight if previous["day"] == today else now
                self.backup_error = ""
                return

        # Never use the most recently opened text file as a backup destination.
        manifest = json.loads((journal / "manifest.json").read_text(encoding="utf-8"))
        todo = Path(manifest["sources"]["todo"]["path"])
        if Path(manifest["destination"]) != self.path or not todo.is_absolute():
            raise TodoFormatError("The upgrade record does not match this list.")
        marker = todo.with_name(todo.name + ".migrated.json")
        if json.loads(marker.read_text(encoding="utf-8"))["library_id"] != identity:
            raise TodoFormatError("The original folder's marker belongs to another list.")
        destination = None
        if initial and previous and previous["revision"] == revision and "snapshot" in previous:
            candidate = todo.with_name(previous["snapshot"])
            if candidate.is_file() and _file_digest(candidate) == previous["sha256"]:
                destination = candidate
        if destination is None:
            destination = _snapshot_path(todo, f"backup_{uuid.uuid4().hex[:12]}", now)
            copy_database(self.path, destination, expected_library=(identity, revision), sync_snapshot=True)
            record = {"library_id": identity, "revision": revision, "day": today}
            if initial:
                record.update(snapshot=destination.name, sha256=_file_digest(destination))
            _atomic_write(receipt, json.dumps(record))
        self.backed_up_revision = revision
        self.next_backup_check = midnight
        self.backup_error = ""
        return destination

    @property
    def has_unsaved_changes(self) -> bool:
        return self.items != list(self._saved.values())

    @staticmethod
    def _read_tasks(db: sqlite3.Connection, archived: bool) -> list[TodoItem]:
        """Read the matching rows and session balances in original list order."""
        rows = db.execute(
            """SELECT t.*, b.banked_seconds, b.started_at FROM tasks t
               JOIN task_balances b ON b.task_id=t.id WHERE t.archived=? AND NOT t.deleted
               ORDER BY t.line_number""", (archived,)
        )
        return [
            TodoItem(
                id=row["tid"], task_id=row["tid"], line_index=index,
                description=row["description"], priority=row["priority"],
                creation_date=row["creation_date"], completion_date=row["completion_date"],
                due_date=row["due_date"],
                completed=bool(row["completed"]), time_spent_seconds=row["banked_seconds"],
                last_worked_at=parse_timestamp(row["last_worked_at"]),
                timer_started_at=(datetime.fromtimestamp(row["started_at"])
                                  if row["started_at"] is not None else None),
            )
            for index, row in enumerate(rows)
        ]

    def archived_items(self) -> list[TodoItem]:
        """Read archived tasks for the report without creating text files."""
        with self.sessions.transaction() as db:
            return self._read_tasks(db, True)

    def reload(self) -> None:
        """Refresh row values and daily counters, preserving references held by the UI."""
        now = datetime.now().astimezone()
        with self.sessions.transaction() as db:
            rows = self._read_tasks(db, False)
            totals = self.sessions.totals(now)
            self.pending = self.sessions.pending_recovery()
            if self.sessions.folder_sync:
                self.conflicts = description_conflicts(db)
        current = {item.id: item for item in self.items}
        for index, row in enumerate(rows):
            if row.id in current:
                item = current[row.id]
                for field in fields(TodoItem):
                    setattr(item, field.name, getattr(row, field.name))
                rows[index] = item
        self.items = rows
        self._saved = {item.id: replace(item) for item in rows}
        self.day = now.date()
        self.today = {tid: value.today_seconds for tid, value in totals.items()}
        self.read_at = now.timestamp()

    def receive_changes(self, incoming: dict[str, str]) -> int:
        """Apply unseen file contents by digest and return the number still waiting."""
        if not self.sessions.folder_sync or self.has_unsaved_changes or self.pending:
            raise TodoFormatError("Finish the local edit or timer decision before syncing.")
        previous = self.sessions.revision
        with self.sessions.transaction(write=True, receiving=True) as db:
            waiting = replay(db, incoming)
        if self.sessions.revision != previous:
            self.reload()
        return waiting

    def resolve_description(self, tid: str, text: str) -> None:
        """Publish one combined description, superseding all reviewed versions.

        Args:
            tid: Text ID of a conflicting active or archived task.
            text: User-reviewed task text with optional +tags.
        """
        item = TodoItem(description=text)
        if not item.description or tid not in self.conflicts:
            raise TodoFormatError("Choose a current conflict and a nonempty description.")
        with self.sessions.transaction(write=True, resolve=tid) as db:
            db.execute("UPDATE tasks SET description=? WHERE tid=?", (item.description, tid))
            self._replace_tags(db, tid, item)
        self.reload()

    @staticmethod
    def _replace_tags(db: sqlite3.Connection, tid: str, item: TodoItem) -> None:
        """Rebuild a task's project links in the transaction changing its description."""
        task_id, = db.execute("SELECT id FROM tasks WHERE tid=?", (tid,)).fetchone()
        db.execute("DELETE FROM task_tags WHERE task_id=?", (task_id,))
        for label in dict.fromkeys(item.projects):
            _link_private_tag(db, task_id, label)

    def worked_today(self, item: TodoItem, now: datetime) -> int:
        """Add elapsed clock seconds only after the last totals snapshot."""
        seconds = self.today[item.id]
        if item.timer_started_at and not self.pending:
            seconds += max(0, int(now.timestamp()) - int(self.read_at))
        return seconds

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Revert the editable view on failure, retaining the last committed rows."""
        try:
            with self.sessions.transaction(write=True) as db:
                self.sessions._running(db)
                yield db
        except Exception:
            self.items = [replace(item) for item in self._saved.values()]
            raise
        self.reload()

    def save(self, *, start_tid: str | None = None, transfer_seconds: int = 0,
             stop: bool = False, now: datetime | None = None, restore_tid: str | None = None) -> None:
        """Commit changed task fields, membership, tags and optional clock action.

        Args:
            start_tid: Destination text ID, including a newly added task.
            transfer_seconds: Tail of the current interval to move to start_tid.
            stop: Explicitly stop the current timer without starting another.
            now: Local time of the action. Completion and deletion also stop work.
            restore_tid: Only Undo may restore an existing soft-deleted task.
        """
        at = (now or datetime.now()).astimezone()
        items = {item.id: item for item in self.items}
        removed = self._saved.keys() - items.keys()
        with self._write() as db:
            if stop or any(
                task.timer_started_at and (tid in removed or items[tid].completed)
                for tid, task in self._saved.items()
            ):
                self.sessions.stop(at)
            for tid in removed:
                db.execute("UPDATE tasks SET deleted=1 WHERE tid=?", (tid,))
            for tid, item in items.items():
                if self._saved.get(tid) == item:
                    continue
                if tid in self.conflicts and item.description != self._saved[tid].description:
                    raise TodoFormatError("Review descriptions before changing this task's text.")
                if tid == restore_tid:
                    restored = db.execute("UPDATE tasks SET deleted=0 WHERE tid=? AND deleted", (tid,))
                    if not restored.rowcount:
                        raise TodoFormatError("This task can no longer be restored.")
                    continue
                if tid not in self._saved:
                    if db.execute("SELECT 1 FROM tasks WHERE tid=?", (tid,)).fetchone():
                        raise TodoFormatError(f"Task ID {tid!r} is already archived or deleted.")
                    if item.timer_started_at:
                        raise TodoFormatError("Remove active: and use Add & start to begin timing.")
                    db.execute(
                        """INSERT INTO tasks (id, tid, archived, line_number, description, completed,
                                              opening_seconds, last_worked_at)
                           SELECT ?, ?, 0, COALESCE(MAX(line_number), 0)+1, ?, ?, ?, ?
                           FROM tasks WHERE archived=0""",
                        (uuid.uuid4().hex, tid, item.description, item.completed,
                         item.time_spent_seconds,
                         format_timestamp(item.last_worked_at) if item.last_worked_at else None),
                    )
                db.execute(
                    """UPDATE tasks SET description=?, priority=?, completed=?, creation_date=?,
                       completion_date=?, due_date=? WHERE tid=?""",
                    (item.description, item.priority, item.completed,
                     item.creation_date, item.completion_date, item.due_date, tid),
                )
                if tid not in self._saved or item.description != self._saved[tid].description:
                    self._replace_tags(db, tid, item)
            if start_tid:
                self.sessions.start(start_tid, at, transfer_seconds=transfer_seconds)

    def archive_completed(self, archive_path=None) -> int:
        """Move completed rows to the end of the database archive in one transaction."""
        with self._write() as db:
            last = db.execute(
                "SELECT COALESCE(MAX(line_number), 0) FROM tasks WHERE archived=1"
            ).fetchone()[0]
            result = db.execute(
                """UPDATE tasks SET archived=1, line_number=line_number+?
                   WHERE archived=0 AND completed AND NOT deleted""", (last,)
            )
        return result.rowcount
