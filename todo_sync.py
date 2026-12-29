"""Exchange immutable changes between local replicas of one upgraded list."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import time
from typing import Iterator

from todo_core import TodoFormatError, TodoItem, _atomic_write, format_timestamp, is_date_string


# Local revision numbers identify stale windows, not shared history. Each device
# has its own sequence; a change records the last sequence it saw on each device.
TABLES = (
    """CREATE TABLE folder_log (
        id TEXT PRIMARY KEY, device TEXT NOT NULL, sequence INTEGER NOT NULL,
        body TEXT NOT NULL, UNIQUE(device, sequence))""",
    """CREATE TABLE folder_fields (
        task TEXT NOT NULL REFERENCES tasks(id), field TEXT NOT NULL,
        device TEXT NOT NULL, sequence INTEGER NOT NULL, stamp INTEGER NOT NULL,
        value TEXT NOT NULL, PRIMARY KEY(task, field, device))""",
)
FIELDS = ("description", "priority", "creation_date", "due_date", "deleted", "state")
WORK = {
    "work_sessions": ("id", "task_id", "worker_id", "device_id", "started_at", "start_offset",
                      "ended_at", "end_offset", "revision", "start_operation", "end_operation"),
    "time_adjustments": ("id", "task_id", "worker_id", "device_id", "recorded_at",
                         "recorded_offset", "day", "seconds", "day_seconds", "reason"),
}
ID = re.compile("[0-9a-f]{32}")
DIGEST = re.compile("[0-9a-f]{64}")


def _clock(db: sqlite3.Connection) -> dict[str, int]:
    """Return the gap-free prefix of applied changes for each device."""
    return dict(db.execute("SELECT device, MAX(sequence) FROM folder_log GROUP BY device"))


def _remember(db: sqlite3.Connection, digest: str, body: str, change: dict) -> None:
    """Keep the file for retry, replacing only field values its author had seen."""
    device = change["device"]
    sequence = change["sequence"]
    db.execute("INSERT INTO folder_log VALUES (?,?,?,?)", (digest, device, sequence, body))
    for task, patch in change["edits"].items():
        for field, value in patch.items():
            db.executemany(
                "DELETE FROM folder_fields WHERE task=? AND field=? AND device=? AND sequence<=?",
                ((task, field, peer, number) for peer, number in change["seen"].items()),
            )
            db.execute("INSERT INTO folder_fields VALUES (?,?,?,?,?,?)",
                       (task, field, device, sequence, change["stamp"], json.dumps(value)))


@contextmanager
def record_edits(db: sqlite3.Connection, *, resolve: str = "") -> Iterator[None]:
    """Journal a local edit in the same transaction as the desktop write.

    Args:
        db: Writable desktop connection. Temporary triggers only live on this
            connection and do not run during replay or travel in a backup.
        resolve: Text task ID when confirming a description, even if unchanged.
    """
    db.execute("CREATE TEMP TABLE touched (kind TEXT, id TEXT, PRIMARY KEY(kind,id))")
    for kind, table, event in (
        ("new", "tasks", "INSERT"),
        ("work_sessions", "work_sessions", "UPDATE OF ended_at"),
        ("time_adjustments", "time_adjustments", "INSERT"),
    ):
        db.execute(f"""CREATE TEMP TRIGGER track_{kind} AFTER {event} ON {table}
                       BEGIN INSERT OR IGNORE INTO touched VALUES ('{kind}', NEW.id); END""")
    for field in FIELDS:
        columns = ("completed", "completion_date", "archived") if field == "state" else (field,)
        changed = " OR ".join(f"OLD.{name} IS NOT NEW.{name}" for name in columns)
        db.execute(f"""CREATE TEMP TRIGGER track_{field} AFTER UPDATE ON tasks WHEN {changed}
                       BEGIN INSERT OR IGNORE INTO touched VALUES ('{field}', NEW.id); END""")
    yield
    touched = defaultdict(set)
    if resolve:
        task_id, = db.execute("SELECT id FROM tasks WHERE tid=?", (resolve,)).fetchone()
        touched[task_id].add("description")
    rows = {table: [] for table in WORK}
    for kind, key in db.execute("SELECT kind,id FROM touched"):
        if kind in WORK:
            columns = ", ".join(WORK[kind])
            rows[kind].append(list(db.execute(
                f"SELECT {columns} FROM {kind} WHERE id=?", (key,)
            ).fetchone()))
        else:
            touched[key].add(kind)
    if not touched and not any(rows.values()):
        return
    new, edits = {}, {}
    for key, fields in touched.items():
        row = db.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
        if "new" in fields:
            new[key] = [row["tid"], row["opening_seconds"], row["last_worked_at"]]
            fields = FIELDS
        state = [row["completed"], row["completion_date"], row["archived"]]
        edits[key] = {name: state if name == "state" else row[name] for name in fields}
    device, library = db.execute("SELECT device_id,id FROM local_identity,desktop_library").fetchone()
    seen = _clock(db)
    change = dict(version=1, device=device, library=library, sequence=seen.get(device, 0) + 1,
                  stamp=time.time_ns(), seen=seen, new=new, edits=edits, **rows)
    body = json.dumps(change, sort_keys=True, separators=(",", ":"))
    _remember(db, hashlib.sha256(body.encode()).hexdigest(), body, change)


def description_conflicts(db: sqlite3.Connection) -> dict[str, list[str]]:
    """Return concurrent descriptions keyed by text task ID, newest first."""
    conflicts = defaultdict(list)
    for tid, value in db.execute("""
        SELECT tid, value FROM folder_fields JOIN tasks ON task=tasks.id
        WHERE field='description' AND NOT deleted GROUP BY task,value
        ORDER BY MAX(stamp) DESC, value"""):
        conflicts[tid].append(json.loads(value))
    return {key: values for key, values in conflicts.items() if len(values) > 1}


def _apply(db: sqlite3.Connection, change: dict) -> None:
    """Materialize the winning fields and immutable intervals of one ready change.

    Args:
        db: Replica transaction with the change already recorded in folder_log.
        change: JSON object containing new task identities, per-task field edits,
            and closed work_sessions and time_adjustments in WORK column order.

    Raises:
        TodoFormatError: A change is invalid or would hide an active timer.
    """
    from todo_library import _link_private_tag
    from todo_sessions import recorded_time

    for task, patch in change["edits"].items():
        row = dict(db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone())
        for field in patch:
            versions = db.execute(
                """SELECT value FROM folder_fields WHERE task=? AND field=?
                   ORDER BY stamp DESC, device DESC""", (task, field)
            )
            values = [json.loads(v) for v, in versions]
            if field == "state":
                # A concurrent completion wins over reopening. A later explicit
                # reopen observes and supersedes the previous completion.
                row["completed"], row["completion_date"], row["archived"] = max(
                    values, key=lambda state: (state[2], state[0])
                )
            elif field in FIELDS:
                row[field] = max(values) if field == "deleted" else values[0]
            else:
                raise TodoFormatError("Unknown task field in folder change.")
        item = TodoItem(description=row["description"], priority=row["priority"],
                        creation_date=row["creation_date"], completion_date=row["completion_date"],
                        due_date=row["due_date"])
        if not isinstance(row["description"], str) or item.description != row["description"]:
            raise TodoFormatError("Invalid task description in folder change.")
        if row["archived"] and not row["completed"]:
            raise TodoFormatError("Cannot archive an incomplete task.")
        if (row["completed"] or row["deleted"]) and db.execute(
            "SELECT 1 FROM work_sessions WHERE task_id=? AND ended_at IS NULL", (task,)
        ).fetchone():
            raise TodoFormatError("Stop your running timer to receive a change to this task.")
        db.execute("""UPDATE tasks SET description=:description, priority=:priority,
                      creation_date=:creation_date, due_date=:due_date, completed=:completed,
                      completion_date=:completion_date, deleted=:deleted, archived=:archived,
                      line_number=CASE WHEN archived=:archived THEN line_number ELSE
                        (SELECT COALESCE(MAX(line_number),0)+1 FROM tasks WHERE archived=:archived)
                      END WHERE id=:id""", row)
        if "description" in patch:
            db.execute("DELETE FROM task_tags WHERE task_id=?", (task,))
            for label in set(item.projects):
                _link_private_tag(db, task, label)
    for table, columns in WORK.items():
        for values in change[table]:
            record = dict(zip(columns, values, strict=True))
            if record["device_id"] != change["device"] or not ID.fullmatch(record["id"]):
                raise TodoFormatError("Wrong device or ID for recorded time.")
            if table == "work_sessions":
                if type(record["ended_at"]) is not int or type(record["started_at"]) is not int:
                    raise TodoFormatError("Only closed intervals can be synchronized.")
                recorded_time(record["started_at"], record["start_offset"])
                end = recorded_time(record["ended_at"], record["end_offset"])
                db.execute("""UPDATE tasks SET last_worked_at=MAX(COALESCE(last_worked_at,''),?)
                              WHERE id=?""", (format_timestamp(end), record["task_id"]))
            elif (type(record["seconds"]) is not int or type(record["day_seconds"]) is not int
                  or not is_date_string(record["day"])
                  or not min(0, record["seconds"]) <= record["day_seconds"] <= max(0, record["seconds"])):
                raise TodoFormatError("Invalid adjustment in folder change.")
            db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                       values)


def replay(db: sqlite3.Connection, incoming: dict[str, str]) -> int:
    """Apply changes in causal order, leaving gaps for the next folder scan.

    Args:
        db: Local write transaction, with change recording disabled.
        incoming: SHA-256 filename stems mapped to the original JSON text.

    Returns:
        Number of files waiting for predecessors.
    """
    library = db.execute("SELECT id FROM desktop_library").fetchone()[0]
    clock = _clock(db)
    waiting = {}
    for key, body in incoming.items():
        if db.execute("SELECT 1 FROM folder_log WHERE id=?", (key,)).fetchone():
            continue
        if hashlib.sha256(body.encode()).hexdigest() != key:
            raise TodoFormatError(f"Damaged folder change: {key}.json. Restore a good copy.")
        change = json.loads(body)
        if (change["version"] != 1
                or change["library"] != library or not ID.fullmatch(change["device"])
                or not isinstance(change["seen"], dict)
                or any(not ID.fullmatch(peer) or type(n) is not int or n < 1
                       for peer, n in change["seen"].items())
                or type(change["sequence"]) is not int
                or change["sequence"] != change["seen"].get(change["device"], 0) + 1
                or type(change["stamp"]) is not int):
            raise TodoFormatError(f"Invalid folder change: {key}.json")
        waiting[key] = change
    # A device can only advance by one. Avoid rescanning a whole offline day's
    # work once per change: wake dependents when their last missing peer arrives.
    blocked = defaultdict(list)
    outstanding = defaultdict(int)
    ready = []
    for key, change in waiting.items():
        for peer, number in change["seen"].items():
            if clock.get(peer, 0) < number:
                blocked[peer, number].append(key)
                outstanding[key] += 1
        if not outstanding[key]:
            ready.append(key)
    while ready:
        key = ready.pop()
        change = waiting.pop(key)
        for task, (tid, seconds, last) in change["new"].items():
            if (not ID.fullmatch(task) or set(change["edits"][task]) != set(FIELDS)
                    or type(seconds) is not int or not isinstance(tid, str)
                    or (last is not None and not isinstance(last, str))):
                raise TodoFormatError("Incomplete new task in folder change.")
            TodoItem(task_id=tid, last_worked_at=last)
            db.execute("""INSERT INTO tasks (id,tid,opening_seconds,last_worked_at,description,
                          completed,archived,line_number)
                          SELECT ?,?,?,?,'',0,0,COALESCE(MAX(line_number),0)+1
                          FROM tasks WHERE archived=0""", (task, tid, seconds, last))
        _remember(db, key, incoming[key], change)
        _apply(db, change)
        for dependent in blocked[change["device"], change["sequence"]]:
            outstanding[dependent] -= 1
            if not outstanding[dependent]:
                ready.append(dependent)
    if db.execute("SELECT 1 FROM task_balances WHERE banked_seconds < 0").fetchone():
        raise TodoFormatError("Conflicting adjustments would make recorded time negative. "
                              "Correct the subtraction on one computer and sync again.")
    if db.execute("SELECT 1 FROM task_balances WHERE typeof(banked_seconds)!='integer'").fetchone():
        raise TodoFormatError("Recorded time exceeds the supported range.")
    return len(waiting)


def read_marker(todo: Path) -> dict:
    """Validate a local-list marker. Never use a path supplied by a shared file."""
    marker = todo.with_name(todo.name + ".migrated.json")
    if marker.is_symlink() or not marker.is_file():
        raise TodoFormatError(f"Missing or invalid marker: {marker}")
    if any(p.name.casefold().startswith(todo.name.casefold() + ".migrated (")
           and "conflicted copy" in p.name.casefold() for p in todo.parent.iterdir()):
        raise TodoFormatError("Conflicting migration markers. Keep both local lists for review.")
    data = json.loads(marker.read_text(encoding="utf-8"))
    if (data["version"] != 1 or data["mode"] != "local" or not ID.fullmatch(data["library_id"])
            or not DIGEST.fullmatch(data["todo_sha256"])
            or (data["archive_sha256"] is not None and not DIGEST.fullmatch(data["archive_sha256"]))):
        raise TodoFormatError(f"Unsupported list marker: {marker}")
    folder = todo.with_name(todo.name + ".sync")
    if folder.is_symlink() or (folder / data["library_id"]).is_symlink():
        raise TodoFormatError("The sync folder cannot be a symbolic link.")
    if folder.is_dir() and any(ID.fullmatch(p.name) and p.name != data["library_id"] for p in folder.iterdir()):
        raise TodoFormatError("Multiple upgrades found. Keep both local lists for review.")
    return data


@dataclass(frozen=True)
class Backup:
    """A verified restore candidate, never a live shared database."""

    path: Path
    library: str
    modified: datetime
    tasks: int
    archived: int
    digest: str


def find_backup(todo: Path, selected: Path | None = None) -> Backup:
    """Choose the newest readable sync snapshot for the marker beside todo.

    Args:
        todo: Original task filename on this computer.
        selected: An explicit user selection; never silently substitute another.

    Returns:
        Verified snapshot information for the confirmation dialog.

    Raises:
        TodoFormatError: No suitable backup has reached this folder yet.
    """
    from todo_upgrade import _check_sidecars, _file_digest, verify_database

    library = read_marker(todo)["library_id"]
    if selected:
        paths = [selected]
    else:
        paths = sorted(
            (p for p in todo.parent.iterdir()
             if p.name.startswith(todo.stem + "_backup_") and p.suffix == ".sqlite3"
             and p.is_file() and not p.is_symlink()),
            key=lambda p: p.stat().st_mtime_ns, reverse=True,
        )
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                raise TodoFormatError("Select a regular backup file.")
            _check_sidecars(path)
            digest = _file_digest(path)
            with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                verify_database(db)
                if db.execute("SELECT id FROM desktop_library").fetchone() != (library,):
                    raise TodoFormatError("This backup belongs to a different list.")
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='folder_snapshot'").fetchone():
                    raise TodoFormatError("Choose a backup made with folder sync enabled.")
                created = db.execute("SELECT created_at FROM folder_snapshot").fetchone()[0]
                db.execute("SELECT id,device,sequence,body FROM folder_log LIMIT 0")
                db.execute("SELECT task,field,device,sequence,stamp,value FROM folder_fields LIMIT 0")
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
                    raise TodoFormatError("Unexpected triggers in backup.")
                counts = dict(db.execute(
                    "SELECT archived,COUNT(*) FROM tasks WHERE NOT deleted GROUP BY archived"
                ))
            return Backup(path, library, datetime.fromisoformat(created).astimezone(),
                          counts.get(0, 0), counts.get(1, 0), digest)
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            if selected:
                raise
    raise TodoFormatError(
        "No verified folder-sync backup is available yet. Let Dropbox finish syncing. "
        "If necessary, open the upgraded app on the original computer to create one."
    )


def join_list(todo: Path, backup: Backup, destination: Path, archive: str) -> None:
    """Restore a distinct replica, keeping only completed intervals from its peer.

    Args:
        todo: Original text path used to locate the marker and sync folder.
        backup: Verified candidate the user confirmed.
        destination: New local filename, outside the shared folder.
        archive: Locally configured archive path, or an empty string.
    """
    from todo_upgrade import _file_digest, copy_database

    marker = read_marker(todo)
    if marker["library_id"] != backup.library or _file_digest(backup.path) != backup.digest:
        raise TodoFormatError("The marker or backup changed. Reload and confirm the new backup.")
    journal = destination.with_name(destination.name + ".upgrade")
    if journal.exists() or destination.parent.resolve() == todo.parent.resolve():
        raise TodoFormatError("Choose a fresh local destination outside the backup folder.")
    copy_database(backup.path, destination, restore=True, expected_id=backup.library)
    with closing(sqlite3.connect(destination)) as db, db:
        # The source computer alone can bank its open session. Its eventual
        # completed record arrives through the log, even after idle recovery.
        db.execute("""DELETE FROM timer_recoveries WHERE session_id IN
                      (SELECT id FROM work_sessions WHERE ended_at IS NULL)""")
        db.execute("DELETE FROM work_sessions WHERE ended_at IS NULL")
        revision = db.execute("SELECT revision FROM desktop_library").fetchone()[0]
    journal.mkdir(mode=0o700)
    sources = {
        "todo": {"path": str(todo), "sha256": marker["todo_sha256"]},
        "archive": {"path": archive, "sha256": marker["archive_sha256"]}
        if archive and marker["archive_sha256"] else None,
    }
    _atomic_write(journal / "manifest.json", json.dumps({
        "destination": str(destination), "sources": sources,
    }))
    _atomic_write(journal / "backup.json", json.dumps({
        "library_id": backup.library, "revision": revision, "day": backup.modified.date().isoformat(),
    }))


def exchange(database: Path, library: str, journal: Path, *, send_only: bool = False) -> dict[str, str]:
    """Publish missing files atomically and collect unseen changes off the Tk thread.

    Args:
        database: Local SQLite file. No transaction stays open during folder I/O.
        library: Expected UUID from the open desktop list.
        journal: Local conversion or join receipt directory.
        send_only: Flush writes without reading incoming edits on exit.

    Returns:
        Unseen change IDs mapped to JSON text for transactional replay.
    """
    from todo_upgrade import _publish

    manifest = json.loads((journal / "manifest.json").read_text(encoding="utf-8"))
    todo = Path(manifest["sources"]["todo"]["path"])
    if not todo.is_absolute() or Path(manifest["destination"]) != database:
        raise TodoFormatError("The folder sync record does not match this list.")
    if read_marker(todo)["library_id"] != library:
        raise TodoFormatError("A different list was upgraded here. Keep both databases for review.")
    directory = todo.with_name(todo.name + ".sync") / library
    directory.parent.mkdir(exist_ok=True)
    directory.mkdir(exist_ok=True)
    files = {path.stem: path for path in directory.iterdir() if path.suffix == ".json"}
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if db.execute("SELECT id FROM desktop_library").fetchone() != (library,):
            raise TodoFormatError("The local database changed during sync.")
        known = {key for key, in db.execute("SELECT id FROM folder_log")}
        outgoing = {key: db.execute("SELECT body FROM folder_log WHERE id=?", (key,)).fetchone()[0]
                    for key in known - files.keys()}
    for key, body in outgoing.items():
        if not DIGEST.fullmatch(key) or hashlib.sha256(body.encode()).hexdigest() != key:
            raise TodoFormatError("The local sync history is damaged.")
        with TemporaryDirectory(dir=directory) as folder:
            temp = Path(folder) / "change.tmp"
            temp.write_bytes(body.encode())
            try:
                _publish(temp, directory / f"{key}.json")
            except FileExistsError:
                if (directory / f"{key}.json").read_bytes() != body.encode():
                    raise
    incoming = {}
    if not send_only:
        for key in files.keys() - known:
            path = files[key]
            if not DIGEST.fullmatch(key) or path.is_symlink():
                raise TodoFormatError(f"Review the unexpected sync file: {path.name}")
            incoming[key] = path.read_bytes().decode()
    return incoming
