"""Explicit local staging, promotion and SQLite recovery. Never activates a library."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, time
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import uuid

from todo_core import (
    AppConfig, TodoFormatError, TodoStore, check_legacy_file, format_timestamp, parse_timestamp,
)
from todo_sessions import (
    DESKTOP_VERSION, DESKTOP_VERSIONS, SESSION_VERSION, SESSION_VERSIONS, local_schema_version,
    recorded_time,
)
from todo_sqlite import SCHEMA_VERSION, import_files


def _publish(source: Path, destination: Path) -> None:
    """Publish a closed file on the same filesystem without replacing a racing writer."""
    if destination.is_symlink():
        raise FileExistsError(destination)
    if os.name == "nt":
        # Windows rename, unlike POSIX rename, fails if the destination exists.
        source.rename(destination)
    else:
        os.link(source, destination)
        source.unlink()


def _file_digest(path: Path) -> str:
    """Fingerprint a closed database or snapshot without loading it all into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _check_sidecars(path: Path) -> None:
    """Reject marker names and stray SQLite files before publishing a database."""
    if path.name.lower().endswith(".migrated.json"):
        raise TodoFormatError("Do not use a migration marker name for a database.")
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise TodoFormatError(f"Close the database and review its SQLite sidecar: {sidecar}")


def verify_database(db: sqlite3.Connection) -> int:
    """Check the library format, SQLite integrity, relationships and pending timer."""
    version = local_schema_version(db)
    if version not in (SCHEMA_VERSION, *SESSION_VERSIONS):
        raise TodoFormatError(f"Unsupported schema version {version}.")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise TodoFormatError("SQLite integrity check failed.")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise TodoFormatError("Invalid foreign key in the database.")
    # A version number alone does not identify a TodoTimer database.
    db.execute("""SELECT t.id, t.tid, t.archived, t.line_number, t.description, t.priority,
                         t.completed, t.creation_date, t.completion_date, t.opening_seconds,
                         t.last_worked_at, t.active_since
                  FROM tasks t LIMIT 0""")
    if version == DESKTOP_VERSION:
        db.execute("""SELECT t.due_date, tags.name, tags.name_key, tags.scope
                      FROM tasks t JOIN task_tags link ON link.task_id=t.id
                      JOIN tags ON tags.id=link.tag_id LIMIT 0""")
    else:
        db.execute("SELECT task_id, tag FROM task_tags LIMIT 0")
    if version in DESKTOP_VERSIONS:
        if len(db.execute("SELECT id, revision FROM desktop_library").fetchall()) != 1:
            raise TodoFormatError("Expected one desktop library identity.")
        if db.execute(
            """SELECT 1 FROM tasks t JOIN work_sessions s ON s.task_id=t.id
               WHERE (t.deleted OR t.archived OR t.completed) AND s.ended_at IS NULL"""
        ).fetchone():
            raise TodoFormatError("An inactive task has a running timer.")
    if version in SESSION_VERSIONS:
        if len(db.execute("SELECT worker_id, device_id FROM local_identity").fetchall()) != 1:
            raise TodoFormatError("Expected one local library identity.")
        if db.execute(
            """SELECT 1 FROM timer_recoveries r JOIN work_sessions s ON s.id=r.session_id
               WHERE r.choice IS NULL AND (s.ended_at IS NOT NULL OR s.revision != r.revision)"""
        ).fetchone():
            raise TodoFormatError("Pending timer recovery no longer matches the session.")
        if db.execute(
            """SELECT 1 FROM task_balances b JOIN tasks t ON t.id=b.task_id
               LEFT JOIN opening_days d ON d.task_id=t.id
               WHERE b.banked_seconds < 0 OR d.seconds > t.opening_seconds
                  OR t.active_since IS NOT NULL"""
        ).fetchone():
            raise TodoFormatError("Inconsistent task or timer balance.")
    return version


def copy_database(
    source: Path, destination: Path, *, restore: bool = False,
    expected_library: tuple[str, int] | None = None,
    expected_id: str = "", sync_snapshot: bool = False,
) -> Path:
    """Back up or restore a consistent SQLite snapshot to a new path.

    Args:
        source: Existing snapshot or library, opened read-only.
        destination: New file, never a replacement for an active database.
        restore: Give the restored installation a new device ID. Existing
            sessions retain their original device and worker IDs.
        expected_library: The (desktop library ID, revision) to require for
            automatic and pre-upgrade snapshots.
        expected_id: Identity of the list being restored. Older revisions are allowed.
        sync_snapshot: Mark a backup of a linked replica as eligible for joining.

    Returns:
        The verified destination path.

    Raises:
        FileExistsError: The destination is already occupied.
        TodoFormatError: A schema, relationship or integrity check failed.
        sqlite3.Error: The source cannot be opened or copied as a library.
    """
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    # Never build an open database in the original, possibly synced folder.
    if expected_library is None:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = source.parent if expected_library is not None else destination.parent
    with TemporaryDirectory(dir=staging) as folder:
        temporary = Path(folder) / "copy.sqlite3"
        temporary.touch(mode=0o600)
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
            original.execute("BEGIN")
            version = verify_database(original)
            if expected_id and (version not in DESKTOP_VERSIONS or
                    original.execute("SELECT id FROM desktop_library").fetchone()[0] != expected_id):
                raise TodoFormatError("This backup belongs to a different library.")
            if expected_library is not None and (
                version not in DESKTOP_VERSIONS or original.execute(
                    "SELECT id, revision FROM desktop_library"
                ).fetchone() != expected_library
            ):
                raise TodoFormatError("The local list changed. Reload before backing it up.")
            with closing(sqlite3.connect(temporary)) as copy, copy:
                original.backup(copy)
                if restore and version in SESSION_VERSIONS:
                    copy.execute("UPDATE local_identity SET device_id=?", (uuid.uuid4().hex,))
                    copy.execute("DROP TABLE IF EXISTS folder_snapshot")
                elif sync_snapshot:
                    copy.execute("CREATE TABLE folder_snapshot (created_at TEXT NOT NULL)")
                    copy.execute("INSERT INTO folder_snapshot VALUES (?)",
                                 (datetime.now().astimezone().isoformat(),))
        with closing(sqlite3.connect(temporary.resolve().as_uri() + "?mode=ro", uri=True)) as copy:
            verify_database(copy)
        _check_sidecars(destination)
        try:
            _publish(temporary, destination)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            # A rename cannot cross drives. Transfer only the closed snapshot
            # and verify it again before publishing the final filename.
            with TemporaryDirectory(dir=destination.parent) as transfer:
                incoming = Path(transfer) / "backup.tmp"
                incoming.touch(mode=0o600)
                shutil.copyfile(temporary, incoming)
                if _file_digest(temporary) != _file_digest(incoming):
                    raise TodoFormatError("The backup changed while copying between drives.")
                _check_sidecars(destination)
                _publish(incoming, destination)
    return destination


def _verify_import(
    db: sqlite3.Connection, todo: Path, archive: Path | None, config: AppConfig, as_of: datetime,
) -> None:
    """Compare staged rows, day attribution and pending timer with the source snapshots.

    Args:
        db: Closed-for-writing staged library, using the default tuple row factory.
        todo: Private snapshot of the original task file.
        archive: Optional private archive snapshot.
        config: Saved daily totals, segment starts and close time for this import.
        as_of: Source-local instant used by the session importer.
    """
    if verify_database(db) != SESSION_VERSION:
        raise TodoFormatError("Staging requires a session database.")
    day = as_of.date().isoformat()
    midnight = datetime.combine(as_of.date(), time.min, as_of.tzinfo)
    attributed = dict(db.execute("SELECT task_id, seconds FROM opening_days WHERE day=?", (day,)))
    running = db.execute(
        """SELECT s.task_id, s.started_at, s.start_offset, r.kind, r.cutoff FROM work_sessions s
           LEFT JOIN timer_recoveries r ON r.session_id=s.id WHERE r.choice IS NULL"""
    ).fetchall()
    for archived, path in enumerate((todo, archive)):
        items = TodoStore().load(path) if path is not None else []
        rows = db.execute(
            """SELECT id, tid, line_number, description, priority, creation_date, completed,
                      completion_date, opening_seconds, last_worked_at
               FROM tasks WHERE archived=? ORDER BY line_number""", (archived,)
        ).fetchall()
        if len(rows) != len(items):
            raise TodoFormatError(f"Task count mismatch for {path}.")
        for item, row in zip(items, rows):
            expected = (
                item.line_index + 1, item.description, item.priority, item.creation_date,
                item.completed, item.completion_date, item.time_spent_seconds,
                format_timestamp(item.last_worked_at) if item.last_worked_at else None,
            )
            task_id, tid = row[:2]
            if row[2:] != expected or not tid or (item.task_id and tid != item.task_id):
                raise TodoFormatError(f"Task mismatch: {path} line {item.line_index + 1}.")
            daily = attributed.pop(task_id, 0)
            active_today = 0
            legacy_key = item.legacy_time_key
            key = f"tid:{tid}"
            if item.timer_started_at:
                if len(running) != 1 or running[0][0] != task_id:
                    raise TodoFormatError("Missing imported timer recovery.")
                _, start, offset, kind, cutoff = running.pop()
                if recorded_time(start, offset).replace(tzinfo=None) != item.timer_started_at:
                    raise TodoFormatError("Imported timer start differs from the source.")
                close = parse_timestamp(config.last_closed_at)
                stop = close.replace(tzinfo=as_of.tzinfo) if close else as_of
                if kind != ("close" if close else "import") or cutoff != int(stop.timestamp()):
                    raise TodoFormatError("Imported timer recovery differs from the source.")
                starts = config.worked_today_active_started_at
                segment = close or parse_timestamp(starts.get(key, starts.get(legacy_key)))
                if segment and config.worked_today_date == day:
                    end = int(segment.replace(tzinfo=as_of.tzinfo).timestamp())
                    active_today = max(0, end - max(start, int(midnight.timestamp())))
            if not archived and config.worked_today_date == day:
                saved = config.worked_today_seconds
                expected_daily = saved.get(key, saved.get(legacy_key))
                if expected_daily is None:
                    expected_daily = active_today
                if item.last_worked_at and item.last_worked_at.date() == as_of.date():
                    expected_daily = min(expected_daily, item.time_spent_seconds + active_today)
                if daily + active_today != expected_daily:
                    raise TodoFormatError(f"Daily seconds mismatch for {key}.")
    if running:
        raise TodoFormatError("Unexpected pending timer recovery.")


def check_import_source(path: Path) -> None:
    """Block upgrades when a marker or unresolved Dropbox conflict copy exists."""
    check_legacy_file(path)
    # A synced folder can deliver the backup or changes before the marker.
    if path.with_name(path.name + ".sync").exists() or any(
        p.name.startswith(path.stem + "_backup_") and p.suffix == ".sqlite3"
        for p in path.parent.iterdir()
    ):
        raise TodoFormatError(
            f"An upgrade of {path.name} may already exist. Wait for the marker to sync "
            "and reload instead of creating a second list."
        )
    prefix = path.stem.casefold() + " ("
    if any(sibling.name.casefold().startswith(prefix)
           and "conflicted copy" in sibling.name.casefold()
           and sibling.suffix.casefold() == path.suffix.casefold()
           for sibling in path.parent.iterdir()):
        raise TodoFormatError(f"Review the conflicted copy of {path.name} before importing.")


def _verify_sources(journal: Path, manifest: dict) -> None:
    """Reject changed originals, damaged snapshots and markers received since staging."""
    for name, entry in manifest["sources"].items():
        if entry is None:
            continue
        snapshot = journal / f"{name}_{manifest['stamp']}.txt"
        if _file_digest(snapshot) != entry["sha256"]:
            raise TodoFormatError(f"Damaged upgrade snapshot: {snapshot}")
        original = Path(entry["path"])
        check_import_source(original)
        if _file_digest(original) != entry["sha256"]:
            raise TodoFormatError(f"Source changed since staging: {original}. Review both copies.")


def stage_upgrade(
    todo_path: Path, database_path: Path, *, as_of: datetime,
    archive_path: Path | None = None, config: AppConfig | None = None,
    confirmed_files: dict[Path, str] | None = None,
) -> Path:
    """Create or resume a verified local import without switching storage.

    Args:
        todo_path: Original task file, left unchanged.
        database_path: Reserved final database name on a private local volume.
        as_of: Aware import instant in the source zone. Reuse on retry.
        archive_path: Optional archive. A configured missing file is an error.
        config: Matching settings snapshot. Only daily timer maps, their date
            and last_closed_at are retained; no API keys or other preferences.
        confirmed_files: Each original path mapped to its SHA-256 hex digest
            when the desktop displayed the upgrade prompt.

    Returns:
        Path of the verified staged database. Do not use it as a live library.

    Raises:
        TodoFormatError: Inputs changed, are marked, or did not verify.
        FileExistsError: Another database already occupies the requested path.
    """
    if database_path.exists() or database_path.is_symlink():
        raise FileExistsError(database_path)
    _check_sidecars(database_path)
    if as_of.utcoffset() is None:
        raise ValueError("Supply a timezone-aware import time.")
    if archive_path is not None and todo_path.samefile(archive_path):
        raise TodoFormatError("The task list and archive must be different files.")
    database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal = database_path.with_name(database_path.name + ".upgrade")
    config = config or AppConfig()
    settings = {
        "worked_today_date": config.worked_today_date,
        "worked_today_seconds": config.worked_today_seconds,
        "worked_today_active_started_at": config.worked_today_active_started_at,
        "last_closed_at": config.last_closed_at,
    }
    paths = {"todo": todo_path, "archive": archive_path}
    contents = {}
    for name, path in paths.items():
        if path is not None:
            check_import_source(path)
            contents[name] = path.read_bytes()
    fingerprints = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    if confirmed_files is not None and any(
        fingerprints[name] != confirmed_files[paths[name]] for name in contents
    ):
        raise TodoFormatError("A source file changed during confirmation.")
    request = {
        "destination": str(database_path.absolute()),
        "as_of": as_of.isoformat(),
        "zone": str(as_of.tzinfo),
        "settings": settings,
        "sources": {
            name: {"path": str(path.absolute()), "sha256": fingerprints[name]}
            if path is not None else None for name, path in paths.items()
        },
    }
    # Publish whole directories as checkpoints. A crash inside a temporary
    # directory cannot leave a partial snapshot or a half-ready stage.
    if not journal.exists():
        stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
        manifest = dict(request, attempt=uuid.uuid4().hex, stamp=stamp)
        with TemporaryDirectory(dir=database_path.parent) as folder:
            private = Path(folder)
            for name, data in contents.items():
                (private / f"{name}_{stamp}.txt").write_bytes(data)
            (private / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            private.rename(journal)
    manifest = json.loads((journal / "manifest.json").read_text(encoding="utf-8"))
    if any(manifest[key] != value for key, value in request.items()):
        raise TodoFormatError("This destination has a different upgrade in progress. Review it first.")
    _verify_sources(journal, manifest)
    ready = journal / "ready"
    staged = ready / "library.sqlite3"
    if (journal / "promoted.json").exists():
        raise TodoFormatError("The promoted database is missing. Restore a verified backup.")
    if ready.exists():
        return _verify_stage(journal, manifest)

    stamp = manifest["stamp"]
    todo = journal / f"todo_{stamp}.txt"
    archive = journal / f"archive_{stamp}.txt" if archive_path is not None else None
    with TemporaryDirectory(dir=journal) as folder:
        temporary = Path(folder) / staged.name
        saved_config = AppConfig(**manifest["settings"])
        import_files(todo, temporary, archive, as_of=as_of, config=saved_config,
                     import_id=uuid.UUID(manifest["attempt"]))
        with closing(sqlite3.connect(temporary)) as db, db:
            _verify_import(db, todo, archive, saved_config, as_of)
            db.execute("CREATE TABLE local_import (attempt TEXT PRIMARY KEY NOT NULL)")
            db.execute("INSERT INTO local_import VALUES (?)", (manifest["attempt"],))
        proof = {
            "attempt": manifest["attempt"],
            "manifest": _file_digest(journal / "manifest.json"),
            "sha256": _file_digest(temporary),
        }
        (temporary.parent / "verified.json").write_text(json.dumps(proof), encoding="utf-8")
        _verify_sources(journal, manifest)
        temporary.parent.rename(ready)
    return staged


def _verify_stage(journal: Path, manifest: dict) -> Path:
    """Verify the closed stage and its association with this exact source manifest."""
    ready = journal / "ready"
    staged = ready / "library.sqlite3"
    proof = json.loads((ready / "verified.json").read_text(encoding="utf-8"))
    if (proof["attempt"] != manifest["attempt"]
            or proof["manifest"] != _file_digest(journal / "manifest.json")):
        raise TodoFormatError("The upgrade journal does not match the verified import.")
    _check_sidecars(staged)
    if staged.is_symlink() or _file_digest(staged) != proof["sha256"]:
        raise TodoFormatError("The staged database changed. Do not promote it.")
    return staged


def promote_upgrade(database_path: Path, *, expected_attempt: str = "") -> Path:
    """Publish a verified stage or finish recording an interrupted promotion.

    Args:
        database_path: Same local destination specified to stage_upgrade.
        expected_attempt: Previously confirmed journal ID for desktop activation.

    Returns:
        The published path. Repeating this command never re-imports text or
        replaces data, even if the database was used after promotion.

    Raises:
        TodoFormatError: The journal, staged data or original files changed.
        FileExistsError: Another library occupies the destination.
    """
    journal = database_path.with_name(database_path.name + ".upgrade")
    manifest = json.loads((journal / "manifest.json").read_text(encoding="utf-8"))
    if expected_attempt and manifest["attempt"] != expected_attempt:
        raise TodoFormatError("The journal does not match the confirmed conversion.")
    if Path(manifest["destination"]) != database_path.absolute():
        raise TodoFormatError("The journal belongs to another destination.")
    receipt = journal / "promoted.json"
    if database_path.is_symlink():
        raise FileExistsError(database_path)
    if not database_path.exists():
        if receipt.exists():
            raise TodoFormatError("The promoted database is missing. Restore a verified backup.")
        staged = _verify_stage(journal, manifest)
        _verify_sources(journal, manifest)
        _check_sidecars(database_path)
        _publish(staged, database_path)
    # A process may have exited between publishing and writing the receipt.
    # Do not consult the original text again once this import owns the path.
    with closing(sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_import'"
        ).fetchone():
            raise FileExistsError(database_path)
        if db.execute("SELECT attempt FROM local_import").fetchall() != [(manifest["attempt"],)]:
            raise FileExistsError(database_path)
        verify_database(db)
    if not receipt.exists():
        with TemporaryDirectory(dir=journal) as folder:
            temporary = Path(folder) / receipt.name
            temporary.write_text(json.dumps({"attempt": manifest["attempt"]}), encoding="utf-8")
            _publish(temporary, receipt)
    elif json.loads(receipt.read_text(encoding="utf-8"))["attempt"] != manifest["attempt"]:
        raise TodoFormatError("The promotion receipt belongs to another import.")
    return database_path


def main() -> None:
    """Run one explicit local upgrade checkpoint, backup or restore."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("stage", help="Prepare a new session library from text")
    stage.add_argument("todo", type=Path)
    stage.add_argument("database", type=Path)
    stage.add_argument("--archive", type=Path)
    stage.add_argument("--as-of", type=datetime.fromisoformat, required=True,
                       help="Source-local import time, including the UTC offset")
    promote = commands.add_parser("promote", help="Publish the verified stage without activating it")
    promote.add_argument("database", type=Path)
    backup = commands.add_parser("backup", help="Create a new timestamped SQLite backup")
    backup.add_argument("database", type=Path)
    backup.add_argument("--output-dir", type=Path)
    restore = commands.add_parser("restore", help="Restore a snapshot into a new file")
    restore.add_argument("backup", type=Path)
    restore.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "stage":
            print("Verified stage:", stage_upgrade(
                args.todo, args.database, as_of=args.as_of, archive_path=args.archive,
            ))
        elif args.command == "promote":
            print("Local database:", promote_upgrade(args.database))
        elif args.command == "backup":
            stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
            path = (args.output_dir or args.database.parent) / f"{args.database.stem}_backup_{stamp}.sqlite3"
            print("Backup:", copy_database(args.database, path))
        else:
            print("Restored copy:", copy_database(args.backup, args.destination, restore=True))
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
