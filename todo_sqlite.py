"""Standalone SQLite interchange for TodoTimerTXT. Never opens the app's settings."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path
import sqlite3
import uuid

from todo_core import (
    AppConfig,
    TodoFormatError,
    TodoItem,
    TodoStore,
    format_timestamp,
    parse_timestamp,
    serialize_todo_line,
)
from todo_sessions import DESKTOP_VERSION, SESSION_SCHEMA, SESSION_VERSION, import_time_state, recorded_time


SCHEMA_VERSION = 1
SQLITE_MAX_INTEGER = 2**63 - 1
SCHEMA = f"""
PRAGMA foreign_keys = ON;
BEGIN;
PRAGMA user_version = {SCHEMA_VERSION};

CREATE TABLE tasks (
    id TEXT PRIMARY KEY NOT NULL,
    tid TEXT NOT NULL UNIQUE,
    archived INTEGER NOT NULL CHECK (archived IN (0, 1)),
    line_number INTEGER NOT NULL CHECK (line_number > 0),
    description TEXT NOT NULL,
    priority TEXT,
    completed INTEGER NOT NULL CHECK (completed IN (0, 1)),
    creation_date TEXT,
    completion_date TEXT,
    opening_seconds INTEGER NOT NULL CHECK (opening_seconds >= 0),
    last_worked_at TEXT,
    active_since TEXT,
    UNIQUE (archived, line_number),
    CHECK (active_since IS NULL OR (completed = 0 AND archived = 0))
);
-- All active rows compete for a single slot in this single-user snapshot.
CREATE UNIQUE INDEX one_active_timer ON tasks (1) WHERE active_since IS NOT NULL;

CREATE TABLE task_tags (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (task_id, tag)
);
CREATE INDEX tasks_by_tag ON task_tags (tag, task_id);
"""


def import_files(
    todo_path: Path, database_path: Path, archive_path: Path | None = None, *,
    as_of: datetime | None = None, config: AppConfig | None = None,
    import_id: uuid.UUID | None = None,
) -> tuple[int, int]:
    """Import one snapshot into a new database without changing the text files.

    Args:
        todo_path: UTF-8 task list, including any completed but unarchived rows.
        database_path: New SQLite file. An existing file is never replaced.
        archive_path: Optional UTF-8 archive; membership is independent of completion.
        as_of: Opt into session accounting at this aware source-local instant.
            Omit for a plain version 1 snapshot without time zone assumptions.
        config: Optional matching settings snapshot for daily time and close recovery.
            Never read from disk here. Requires as_of.
        import_id: Journal attempt ID. Reuse only for identical input snapshots
            to retain row identities if staging is interrupted before commit.

    Returns:
        Counts of (todo rows, archive rows), excluding blank lines.

    Raises:
        TodoFormatError: A line is invalid, a task ID is repeated, or the
            snapshot cannot represent a single unambiguous running timer.
        FileExistsError: The database path already exists.
    """
    if config is not None and as_of is None:
        raise ValueError("Supply a timezone-aware import time to import timer settings.")
    if archive_path is not None and todo_path.samefile(archive_path):
        raise TodoFormatError("The task list and archive must be different files.")
    todo = TodoStore().load(todo_path)
    archive = TodoStore().load(archive_path) if archive_path is not None else []
    sources = ((todo_path, todo, False), (archive_path, archive, True))
    locations: dict[str, str] = {}
    running_at = None
    for path, items, archived in sources:
        for item in items:
            location = f"{path} line {item.line_index + 1}"
            if item.time_spent_seconds > SQLITE_MAX_INTEGER:
                raise TodoFormatError(f"{location}: Recorded seconds exceed the SQLite limit.")
            if import_id is not None and item.task_id is None:
                item.id = uuid.uuid5(import_id, f"tid:{archived}:{item.line_index}").hex
            tid = item.set_todo_tid_if_missing()
            if tid in locations:
                raise TodoFormatError(
                    f"{location}: Duplicate task ID {tid!r}; first seen at {locations[tid]}."
                )
            locations[tid] = location
            if item.timer_started_at:
                if archived or item.completed:
                    raise TodoFormatError(
                        f"{location}: An archived or completed task has an active timer."
                    )
                if running_at:
                    raise TodoFormatError(f"{location}: Another timer is active at {running_at}.")
                running_at = location

    # Claim the name exclusively before SQLite opens it. Only remove our own
    # new file if any part of schema creation or insertion fails.
    with ExitStack() as rollback:
        database_path.touch(mode=0o600, exist_ok=False)
        rollback.callback(database_path.unlink)
        with closing(sqlite3.connect(database_path)) as database, database:
            database.row_factory = sqlite3.Row
            database.executescript(SCHEMA + (SESSION_SCHEMA if as_of is not None else ""))
            for _, items, archived in sources:
                for item in items:
                    task_id = (uuid.uuid5(import_id, f"task:{item.task_id}") if import_id
                               else uuid.uuid4()).hex
                    database.execute(
                        """INSERT INTO tasks (
                            id, tid, archived, line_number, description, priority,
                            completed, creation_date, completion_date, opening_seconds,
                            last_worked_at, active_since
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            task_id, item.task_id, archived, item.line_index + 1,
                            item.description, item.priority, item.completed,
                            item.creation_date, item.completion_date, item.time_spent_seconds,
                            format_timestamp(item.last_worked_at) if item.last_worked_at else None,
                            format_timestamp(item.timer_started_at) if item.timer_started_at else None,
                        ),
                    )
                    # Index membership once; the description retains order and repetitions.
                    database.executemany(
                        "INSERT INTO task_tags (task_id, tag) VALUES (?, ?)",
                        ((task_id, tag) for tag in set(item.projects)),
                    )
            if as_of is not None:
                import_time_state(database, as_of, config or AppConfig())
        rollback.pop_all()
    return len(todo), len(archive)


def export_files(database_path: Path, output_dir: Path) -> tuple[Path, Path]:
    """Export the active list and archive in their respective source orders.

    Args:
        database_path: Existing TodoTimerTXT database, opened read-only.
        output_dir: Directory for the two new timestamped UTF-8 files.

    Returns:
        Paths to (todo export, archive export), including empty lists.

    Raises:
        TodoFormatError: The database schema version is unsupported.
        FileExistsError: Either output filename already exists.
    """
    stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
    todo_path = output_dir / f"todo_{stamp}.txt"
    archive_path = output_dir / f"archive_{stamp}.txt"
    uri = database_path.resolve().as_uri() + "?mode=ro"
    with ExitStack() as rollback, closing(sqlite3.connect(uri, uri=True)) as database:
        database.row_factory = sqlite3.Row
        database.execute("BEGIN")
        version = database.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            query = "SELECT * FROM tasks WHERE archived = ? ORDER BY line_number"
        elif version in (SESSION_VERSION, DESKTOP_VERSION):
            if database.execute("SELECT 1 FROM timer_recoveries WHERE choice IS NULL").fetchone():
                raise TodoFormatError("Resolve the pending timer recovery before exporting.")
            query = """SELECT t.*, b.banked_seconds, b.started_at, b.start_offset
                       FROM tasks t JOIN task_balances b ON t.id=b.task_id
                       WHERE t.archived = ?"""
            if version == DESKTOP_VERSION:
                query += " AND NOT t.deleted"
            query += " ORDER BY t.line_number"
        else:
            raise TodoFormatError(f"Unsupported schema version {version}.")
        output_dir.mkdir(parents=True, exist_ok=True)
        for path, archived in ((todo_path, False), (archive_path, True)):
            rows = database.execute(query, (archived,))
            with path.open("x", encoding="utf-8", newline="\n") as output:
                rollback.callback(path.unlink)
                for row in rows:
                    if version in (SESSION_VERSION, DESKTOP_VERSION):
                        seconds = row["banked_seconds"]
                        active = None
                        if row["started_at"] is not None:
                            active = recorded_time(row["started_at"], row["start_offset"])
                    else:
                        seconds = row["opening_seconds"]
                        active = parse_timestamp(row["active_since"])
                    item = TodoItem(
                        description=row["description"],
                        task_id=row["tid"],
                        priority=row["priority"],
                        creation_date=row["creation_date"],
                        completion_date=row["completion_date"],
                        completed=bool(row["completed"]),
                        time_spent_seconds=seconds,
                        last_worked_at=parse_timestamp(row["last_worked_at"]),
                        timer_started_at=active,
                    )
                    output.write(serialize_todo_line(item) + "\n")
        rollback.pop_all()
    return todo_path, archive_path


def main() -> None:
    """Run an explicit text import or export, independent of the desktop app."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="Create a new SQLite database")
    importer.add_argument("todo", type=Path)
    importer.add_argument("--archive", type=Path)
    importer.add_argument("--database", type=Path, help="New file (default: timestamped)")
    importer.add_argument("--as-of", type=datetime.fromisoformat,
                          help="Enable session accounting at an ISO timestamp with UTC offset")
    exporter = commands.add_parser("export", help="Export two new timestamped text files")
    exporter.add_argument("database", type=Path)
    exporter.add_argument("--output-dir", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        if args.command == "import":
            database = args.database or Path(f"todotimer_{datetime.now():%Y_%m_%d_%H_%M_%S}.sqlite3")
            todo, archive = import_files(args.todo, database, args.archive, as_of=args.as_of)
            print(f"Imported {todo} task list rows and {archive} archive rows into {database}")
        else:
            todo_path, archive_path = export_files(args.database, args.output_dir)
            print(f"Task list: {todo_path}\nArchive: {archive_path}")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
