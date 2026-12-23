"""Standalone SQLite interchange for TodoTimerTXT. Never opens the app's settings."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path
import sqlite3
import uuid

from todo_core import (
    TodoFormatError,
    TodoItem,
    TodoStore,
    format_timestamp,
    parse_timestamp,
    serialize_todo_line,
)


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
    todo_path: Path, database_path: Path, archive_path: Path | None = None
) -> tuple[int, int]:
    """Import one snapshot into a new database without changing the text files.

    Args:
        todo_path: UTF-8 task list, including any completed but unarchived rows.
        database_path: New SQLite file. An existing file is never replaced.
        archive_path: Optional UTF-8 archive; membership is independent of completion.

    Returns:
        Counts of (todo rows, archive rows), excluding blank lines.

    Raises:
        TodoFormatError: A line is invalid, a task ID is repeated, or the
            snapshot cannot represent a single unambiguous running timer.
        FileExistsError: The database path already exists.
    """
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
            database.executescript(SCHEMA)
            for _, items, archived in sources:
                for item in items:
                    task_id = uuid.uuid4().hex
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
        version = database.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise TodoFormatError(f"Unsupported schema version {version}; expected {SCHEMA_VERSION}.")
        output_dir.mkdir(parents=True, exist_ok=True)
        database.execute("BEGIN")
        for path, archived in ((todo_path, False), (archive_path, True)):
            rows = database.execute(
                "SELECT * FROM tasks WHERE archived = ? ORDER BY line_number", (archived,)
            )
            with path.open("x", encoding="utf-8", newline="\n") as output:
                rollback.callback(path.unlink)
                for row in rows:
                    item = TodoItem(
                        description=row["description"],
                        task_id=row["tid"],
                        priority=row["priority"],
                        creation_date=row["creation_date"],
                        completion_date=row["completion_date"],
                        completed=bool(row["completed"]),
                        time_spent_seconds=row["opening_seconds"],
                        last_worked_at=parse_timestamp(row["last_worked_at"]),
                        timer_started_at=parse_timestamp(row["active_since"]),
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
    exporter = commands.add_parser("export", help="Export two new timestamped text files")
    exporter.add_argument("database", type=Path)
    exporter.add_argument("--output-dir", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        if args.command == "import":
            database = args.database or Path(f"todotimer_{datetime.now():%Y_%m_%d_%H_%M_%S}.sqlite3")
            todo, archive = import_files(args.todo, database, args.archive)
            print(f"Imported {todo} task list rows and {archive} archive rows into {database}")
        else:
            todo_path, archive_path = export_files(args.database, args.output_dir)
            print(f"Task list: {todo_path}\nArchive: {archive_path}")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
