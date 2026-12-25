"""Prepare, publish and join one private library without importing a second copy."""

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import uuid

from todo_account import Account, AccountClient
from todo_core import AppConfig, TodoFormatError
from todo_library import SQLiteStore, install_private_review, mark_converted_list, open_library
from todo_sync import SyncRequest, apply_record, install_sync_tracking
from todo_sync_protocol import FIELDS, MAX_HISTORY_BYTES, SyncConflict, exchange, import_digest, validate_batch
from todo_upgrade import (
    _check_sidecars, _file_digest, _publish, _verify_sources, copy_database, promote_upgrade,
    stage_upgrade, verify_database,
)


def prepare_import(store, destination: Path, settings: AppConfig, client: AccountClient,
                   account: Account) -> tuple[dict, dict]:
    """Stage text privately or snapshot the current local database, without uploading.

    Args:
        store: Saved text list or unconnected desktop library.
        destination: New private path for text, current database for enrollment.
        settings: Local settings including the matching archive and day counters.
        client: Configured service; no requests are made here.
        account: Activated identity that will own this attempt.

    Returns:
        (local journal, preview counts). Only the nested manifest goes to the
        service. The journal stores no token, password, settings or task content.
    """
    if store.has_unsaved_changes or not store.path or not account.uid or account.status != "active":
        raise ValueError("Save your list and sign in to an activated account first.")
    enrolling = isinstance(store, SQLiteStore)
    if enrolling:
        if store.sync_connected or store.pending or store.running_items() or destination != store.path:
            raise ValueError("Choose an unconnected local list and stop its timer first.")
        library = store
        stamp = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
        backup = destination.with_name(f"{destination.stem}_before_sync_{uuid.uuid4().hex[:8]}_{stamp}.sqlite3")
        copy_database(destination, backup,
                      expected_library=(store.sessions.library_id, store.sessions.revision))
    else:
        if store.path.read_text(encoding="utf-8-sig") != store.loaded_content:
            raise TodoFormatError("The text list changed. Review it and reload before upgrading.")
        archive = Path(settings.archive_file) if settings.archive_file else None
        stage_upgrade(store.path, destination, as_of=datetime.now().astimezone(),
                      archive_path=archive, config=settings)
        # This is still a private candidate, not the user's selected database.
        promote_upgrade(destination)
        library = open_library(destination)

    manifest = {"attempt": uuid.uuid4().hex, "library": library.sessions.library_id,
                "todo": None, "archive": None, "pending_session": None, "cutoff": None}
    if library.backup_journal:
        proof = json.loads((library.backup_journal / "manifest.json").read_text(encoding="utf-8"))
        for name, source in proof["sources"].items():
            if source is not None:
                manifest[name] = source["sha256"]
    with library.sessions.transaction() as db:
        live = db.execute("""SELECT s.*, r.cutoff, r.cutoff_offset, r.id AS recovery
            FROM work_sessions s JOIN timer_recoveries r ON r.session_id=s.id
            WHERE s.ended_at IS NULL AND r.choice IS NULL""").fetchone()
        if live:
            manifest["pending_session"] = live["id"]
            # A recovery offer is not a banked interval. Only an explicit
            # takeover can commit this exact stop if the first device is lost.
            cutoff = {key: live[key] for key in FIELDS["work_sessions"]}
            cutoff.update(ended_at=live["cutoff"], end_offset=live["cutoff_offset"],
                          end_operation=live["recovery"], revision=live["revision"] + 1)
            manifest["cutoff"] = cutoff
        counts = db.execute("""SELECT count(*)-coalesce(sum(t.archived),0) AS tasks,
            coalesce(sum(t.archived),0) AS archive, coalesce(sum(b.banked_seconds),0) AS seconds
            FROM tasks t JOIN task_balances b ON t.id=b.task_id WHERE NOT t.deleted""").fetchone()
        batch = _snapshot(db, manifest["attempt"])
    manifest["digest"] = import_digest(batch)
    journal = {"path": str(destination), "enrolling": enrolling, "manifest": manifest,
               "revision": library.sessions.revision, "service": client.service_url, "uid": account.uid}
    return journal, dict(counts)


def _snapshot(db: sqlite3.Connection, attempt: str) -> dict:
    """Build the single bounded opening batch, excluding deleted tasks and live time."""
    changes = []
    for kind, columns in FIELDS.items():
        if kind == "tasks":
            where = "WHERE NOT deleted ORDER BY archived,line_number"
        else:
            where = "WHERE task_id IN (SELECT id FROM tasks WHERE NOT deleted)"
            if kind == "work_sessions":
                where += " AND ended_at IS NOT NULL"
            where += " ORDER BY id"
        for row in db.execute(f"SELECT {', '.join(columns)} FROM {kind} {where}"):
            changes.append({"kind": kind, "row": dict(row)})
    for row in db.execute("""SELECT task_id,day,seconds FROM opening_days
            WHERE task_id IN (SELECT id FROM tasks WHERE NOT deleted) AND seconds>0 ORDER BY task_id"""):
        changes.append({"kind": "opening_days", "row": dict(row)})
    batch = {"operation": attempt, "cursor": 0, "changes": changes}
    if len(json.dumps([batch])) > MAX_HISTORY_BYTES:
        raise ValueError("This list exceeds the private pilot limit. No reservation was made.")
    validate_batch(batch, initial=True)
    exchange([], batch)
    return batch


def publish_import(journal: dict, client: AccountClient, account: Account) -> dict:
    """Claim and publish a frozen import, or resume after an interrupted reply.

    Args:
        journal: Local attempt saved before the first network write.
        client: The original service.
        account: Activated owner, checked again by the service on every call.

    Returns:
        The published slot for exactly this attempt. No local activation here.
    """
    if (client.service_url, account.uid) != (journal["service"], journal["uid"]):
        raise ValueError("Sign in with the original account and service to resume.")
    manifest = journal["manifest"]
    slot = client.sync(account, {"action": "claim", "manifest": manifest}, private=True)
    if slot["manifest"] != manifest:
        raise SyncConflict("This account already has a different import.")
    if slot["state"] == "published":
        return slot
    library = open_library(Path(journal["path"]), expected_id=manifest["library"])
    if not journal["enrolling"]:
        path = library.backup_journal
        proof = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        _verify_sources(path, proof)
    with library.sessions.transaction() as db:
        batch = _snapshot(db, manifest["attempt"])
    if library.sessions.revision != journal["revision"] or import_digest(batch) != manifest["digest"]:
        raise SyncConflict("The local library changed. Review it before publishing.")
    return client.sync(account, {"action": "publish", "attempt": manifest["attempt"],
                                 "batch": batch}, private=True)


def _bind(db: sqlite3.Connection, request: SyncRequest, cursor: int, pending: str | None) -> None:
    """Install private tracking only in the transaction accepting a published snapshot."""
    install_sync_tracking(db, request)
    db.execute("UPDATE sync_pilot SET cursor=?, last_sync=datetime('now')", (cursor,))
    db.execute("CREATE TABLE private_library (library TEXT PRIMARY KEY NOT NULL, pending_session TEXT)")
    db.execute("INSERT INTO private_library VALUES (?,?)", (request.library_id, pending))
    db.execute("UPDATE desktop_library SET id=?", (request.library_id,))
    install_private_review(db)


def activate_import(journal: dict, slot: dict) -> Path:
    """Bind the verified original and publish its marker, safely retried after a crash.

    Args:
        journal: Persisted import and source revision from prepare_import.
        slot: Service confirmation for this exact manifest.

    Returns:
        Path to select only after successful publication and marker handling.
    """
    manifest = journal["manifest"]
    if slot["state"] != "published" or slot["manifest"] != manifest:
        raise SyncConflict("The server has not confirmed this import.")
    path = Path(journal["path"])
    library = open_library(path, expected_id=manifest["library"])
    if not library.private_library:
        if library.sessions.revision != journal["revision"] or library.sync_connected:
            raise SyncConflict("Local changes since publication need review. Keep both copies.")
        with library.sessions.transaction(write=True) as db:
            batch = _snapshot(db, manifest["attempt"])
            if import_digest(batch) != manifest["digest"]:
                raise SyncConflict("Local snapshot does not match the published library.")
            request = SyncRequest(manifest["library"], journal["service"], journal["uid"], batch)
            _bind(db, request, int(bool(batch["changes"])), slot["pending_session"])
    if library.backup_journal:
        mark_converted_list(path, synced=True, enrolling=journal["enrolling"])
    return path


def join_library(destination: Path, slot: dict, client: AccountClient, account: Account) -> Path:
    """Download a published library into a fresh device, never reading a text list.

    Args:
        destination: Unoccupied path outside synchronized folders.
        slot: Published metadata that the user reviewed.
        client: Service that confirmed the account's library.
        account: Signed-in owner of the library.

    Returns:
        The verified, atomically promoted database with a new device identity.
    """
    if slot["state"] != "published":
        raise SyncConflict("Wait for the first computer to finish publishing.")
    manifest = slot["manifest"]
    library_id = manifest["library"]
    pull = {"operation": uuid.uuid4().hex, "cursor": 0, "changes": []}
    reply = client.sync(account, {"action": "sync", "library": library_id, "batch": pull}, private=True)
    history = reply["batches"]
    if reply["cursor"] != len(history):
        raise SyncConflict("Incomplete private history.")
    first = {"operation": manifest["attempt"], "cursor": 0, "changes": []}
    if history and history[0]["operation"] == manifest["attempt"]:
        first = history[0]
    if import_digest(first) != manifest["digest"]:
        raise SyncConflict("The downloaded library does not match the published import.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as folder:
        candidate = Path(folder) / "download.sqlite3"
        library = open_library(candidate, create=True)
        with library.sessions.transaction(write=True) as db:
            for index, batch in enumerate(history):
                validate_batch(batch, initial=index == 0, private=True)
                if batch["cursor"] > index or not batch["changes"]:
                    raise SyncConflict("Invalid private history.")
                for change in batch["changes"]:
                    apply_record(db, change)
            request = SyncRequest(library_id, client.service_url, account.uid, pull)
            _bind(db, request, reply["cursor"], reply["pending_session"])
        with closing(sqlite3.connect(candidate)) as db:
            verify_database(db)
        _check_sidecars(destination)
        _publish(candidate, destination)
    return destination


def review_source(todo: Path, archive: Path | None, manifest: dict) -> str:
    """Compare legacy files without importing them or accepting a new baseline.

    Args:
        todo: Locally configured original text list.
        archive: Its configured archive, or None.
        manifest: Library UUID in library and original digests in todo and
            archive. A missing archive has a null digest.

    Returns:
        An empty string on a match, or a notice naming all divergent copies.

    Raises:
        SyncConflict: A marker does not identify the expected library.
    """
    marker = todo.with_name(todo.name + ".migrated.json")
    if marker.is_symlink():
        raise SyncConflict("Review the linked migration marker before connecting.")
    if marker.exists():
        data = json.loads(marker.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("version") != 1
                or data.get("library_id") != manifest["library"]
                or data.get("mode") not in ("synced", "local")
                or data.get("todo_sha256") != manifest["todo"]
                or data.get("archive_sha256") != manifest["archive"]):
            raise SyncConflict("The local migration marker does not match this account. Review it first.")
    differences = []
    for name, path in (("todo", todo), ("archive", archive)):
        if path is None:
            if manifest[name] is not None:
                differences.append(f"No local {name} file selected")
        elif not path.is_file():
            differences.append(f"Unavailable: {path}")
        elif _file_digest(path) != manifest[name]:
            differences.append(f"Changed: {path}")
    if not differences:
        return ""
    return "Local files differ from the originals. Keep them for review.\n" + "\n".join(differences) + "\n\n"
