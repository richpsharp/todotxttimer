"""Manual exchange for both disposable test lists and enrolled private libraries."""

from dataclasses import dataclass
import json
import sqlite3
import uuid

from todo_account import Account, AccountClient
from todo_core import split_task_description_tags
from todo_library import SQLiteStore, _link_private_tag
from todo_sync_protocol import FIELDS, MAX_HISTORY_BYTES, SyncConflict, validate_batch


@dataclass(frozen=True)
class SyncRequest:
    """A frozen exchange tied to a particular store, server and authenticated owner."""

    library_id: str
    service: str
    uid: str
    batch: dict


def install_sync_tracking(db: sqlite3.Connection, request: SyncRequest) -> None:
    """Install opt-in tracking inside the transaction applying the first pull.

    Args:
        db: Consenting desktop library inside its activation transaction.
        request: Confirmed connection, containing no password or bearer token.
    """
    db.execute("""CREATE TABLE sync_pilot (
        singleton INTEGER PRIMARY KEY CHECK (singleton=1),
        service TEXT NOT NULL, uid TEXT NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
        pending TEXT, through_seq INTEGER, applying INTEGER NOT NULL DEFAULT 0,
        last_sync TEXT
    )""")
    db.execute("INSERT INTO sync_pilot (singleton,service,uid) VALUES (1,?,?)",
               (request.service, request.uid))
    db.execute("""CREATE TABLE sync_outbox (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, row_id TEXT NOT NULL
    )""")
    # These triggers also cover nested timer changes and recovery. Never queue
    # a downloaded change, or a session that has not yet stopped.
    for kind, event in (("tasks", "INSERT"), ("tasks", "UPDATE"), ("work_sessions", "UPDATE"),
                        ("work_sessions", "INSERT"), ("time_adjustments", "INSERT")):
        closed = "AND NEW.ended_at IS NOT NULL" if kind == "work_sessions" else ""
        db.execute(f"""CREATE TRIGGER queue_{kind}_{event} AFTER {event} ON {kind}
            WHEN (SELECT applying FROM sync_pilot)=0 {closed}
            BEGIN INSERT INTO sync_outbox(kind,row_id) VALUES ('{kind}',NEW.id); END""")
    db.execute("""CREATE TRIGGER pilot_no_deletion BEFORE UPDATE OF deleted ON tasks
        WHEN NEW.deleted=1 BEGIN SELECT RAISE(ABORT, 'Deletion is not supported in test sync.'); END""")


def _check_list(store: SQLiteStore, db: sqlite3.Connection, service: str, uid: str) -> sqlite3.Row | None:
    """Reject list changes, live timers, other accounts and implicit imports.

    Returns:
        The connected list's sync state row, or None for a new empty list.
    """
    if store.has_unsaved_changes or store.sessions._running(db):
        raise ValueError("Save edits and stop the timer before syncing.")
    if store.sync_connected:
        state = db.execute("SELECT * FROM sync_pilot").fetchone()
        if (state["service"], state["uid"]) != (service, uid):
            raise ValueError("This list belongs to another account or service.")
        return state
    if (db.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()
            or db.execute("SELECT 1 FROM sqlite_master WHERE name='local_import'").fetchone()):
        raise ValueError("Use File > New local list and sync it before adding any test tasks.")
    return None


def prepare_sync(store: SQLiteStore, client: AccountClient, account: Account, *,
                 connect: bool = False) -> SyncRequest:
    """Freeze a push before network I/O, or resume the exact unacknowledged request.

    Args:
        store: Currently selected desktop list.
        client: Configured service endpoint.
        account: Activated identity returned by the service.
        connect: Explicit user consent to bind an empty list on the first pull.

    Returns:
        A request with an operation UUID, last applied cursor and changed rows.
        No SQLite connection or Tk object is passed to the network worker.
    """
    if account.status != "active" or not account.uid:
        raise ValueError("Sign in to an activated account first.")
    service, uid = client.service_url, account.uid
    with store.sessions.transaction() as db:
        state = _check_list(store, db, service, uid)
        if state is None and not connect:
            raise ValueError("Confirm the empty test list before connecting.")
        if state is not None and state["pending"]:
            batch = json.loads(state["pending"])
            validate_batch(batch)
            return SyncRequest(store.sessions.library_id, service, uid, batch)
        changes = []
        cursor = 0
        if state is not None:
            cursor = state["cursor"]
            for kind, columns in FIELDS.items():
                # Coalesce successive edits to the same row, preserving insertion order.
                rows = db.execute(f"""SELECT {', '.join(columns)} FROM {kind}
                    JOIN (SELECT row_id, MIN(seq) AS first_edit FROM sync_outbox
                          WHERE kind=? GROUP BY row_id) ON id=row_id ORDER BY first_edit""", (kind,))
                changes.extend({"kind": kind, "row": dict(row)} for row in rows)
    batch = {"operation": uuid.uuid4().hex, "cursor": cursor, "changes": changes}
    validate_batch(batch)
    if changes:
        payload = json.dumps(batch)
        if len(payload) > MAX_HISTORY_BYTES:
            raise ValueError("Too much data for the test library. Local changes are saved.")
        # A concurrent edit between the two transactions fails the desktop
        # revision check. Later edits get new sequence numbers, even to the same row.
        with store.sessions.transaction(write=True) as db:
            db.execute("UPDATE sync_pilot SET pending=?, through_seq=(SELECT MAX(seq) FROM sync_outbox)",
                       (payload,))
    return SyncRequest(store.sessions.library_id, service, uid, batch)


def apply_record(db: sqlite3.Connection, change: dict) -> None:
    """Apply one validated task snapshot or immutable time row, preserving local IDs."""
    kind, row = change["kind"], change["row"]
    if kind == "opening_days":
        db.execute("INSERT INTO opening_days VALUES (:task_id, :day, :seconds)", row)
        return
    columns = FIELDS[kind]
    if kind != "tasks":
        db.execute(f"INSERT INTO {kind} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                   tuple(row[key] for key in columns))
        return
    current = db.execute("SELECT tid, archived, opening_seconds, line_number FROM tasks WHERE id=?",
                         (row["id"],)).fetchone()
    if current and (current["tid"], current["opening_seconds"]) != (row["tid"], row["opening_seconds"]):
        raise SyncConflict("Task identity or opening time changed.")
    if current and current["archived"] == row["archived"]:
        position = current["line_number"]
    else:
        position = db.execute("SELECT COALESCE(MAX(line_number),0)+1 FROM tasks WHERE archived=?",
                              (row["archived"],)).fetchone()[0]
    fields = (*columns, "line_number")
    db.execute(f"""INSERT INTO tasks ({', '.join(fields)}) VALUES ({', '.join(':'+key for key in fields)})
                   ON CONFLICT(id) DO UPDATE SET {', '.join(key+'=excluded.'+key for key in fields[1:])}""",
               {**row, "line_number": position})
    db.execute("DELETE FROM task_tags WHERE task_id=?", (row["id"],))
    for label in split_task_description_tags(row["description"])[1]:
        _link_private_tag(db, row["id"], label)


def apply_sync(store: SQLiteStore, request: SyncRequest, reply: dict) -> tuple[int, int]:
    """Apply a response, acknowledge only the frozen rows and move the cursor atomically.

    Args:
        store: The same list used for prepare_sync, on the desktop thread.
        request: Frozen operation sent to the service.
        reply: Server cursor and ordered batches including the caller's own receipt.

    Returns:
        (sent record count, received record count), excluding echoed changes.

    Raises:
        SyncConflict: A mismatch or newer local edit prevents safe application.
    """
    batch = request.batch
    if store.sessions.library_id != request.library_id:
        raise SyncConflict("This response belongs to another test list.")
    if store.private_library:
        if not isinstance(reply, dict) or "pending_session" not in reply:
            raise SyncConflict("Missing private library state. Changes are still queued.")
        reply = reply.copy()
        recovery = reply.pop("pending_session")
    if (not isinstance(reply, dict) or reply.keys() != {"cursor", "batches"}
            or type(reply["cursor"]) is not int or not isinstance(reply["batches"], list)
            or reply["cursor"] != batch["cursor"] + len(reply["batches"])):
        raise SyncConflict("Invalid sync response. Changes are still queued.")
    incoming = reply["batches"]
    if batch["changes"]:
        if not incoming or incoming[-1] != batch:
            raise SyncConflict("Missing sync receipt. Retry Sync now.")
        incoming = incoming[:-1]
    for position, entry in enumerate(incoming, start=batch["cursor"]):
        validate_batch(entry)
        if entry["cursor"] > position or not entry["changes"]:
            raise SyncConflict("Invalid sync history. Changes are still queued.")
    received = 0
    with store.sessions.transaction(write=True) as db:
        state = _check_list(store, db, request.service, request.uid)
        if state is None:
            if batch["cursor"] or batch["changes"]:
                raise SyncConflict("The connected test list changed.")
            install_sync_tracking(db, request)
        elif (state["cursor"] != batch["cursor"]
              or state["pending"] != (json.dumps(batch) if batch["changes"] else None)):
            raise SyncConflict("The local sync position changed. Retry Sync now.")
        db.execute("UPDATE sync_pilot SET applying=1")
        for entry in incoming:
            for change in entry["changes"]:
                if db.execute("SELECT 1 FROM sync_outbox WHERE kind=? AND row_id=? LIMIT 1",
                              (change["kind"], change["row"]["id"])).fetchone():
                    raise SyncConflict("Another edit is pending for this record. Keep both copies for review.")
                apply_record(db, change)
                received += 1
        if db.execute("SELECT 1 FROM task_balances WHERE banked_seconds < 0").fetchone():
            raise SyncConflict("The sync would leave a negative time balance.")
        # Work can start and finish locally while the server is processing a pull.
        if db.execute("""SELECT 1 FROM (
                SELECT started_at, lag(ended_at) OVER (ORDER BY started_at) AS previous_end
                FROM work_sessions WHERE ended_at > started_at
            ) WHERE started_at < previous_end LIMIT 1""").fetchone():
            raise SyncConflict("Downloaded work overlaps a local session. Keep both copies for review.")
        db.execute("DELETE FROM sync_outbox WHERE seq <= (SELECT through_seq FROM sync_pilot)")
        if store.private_library:
            db.execute("UPDATE private_library SET pending_session=?", (recovery,))
        db.execute("""UPDATE sync_pilot SET cursor=?, pending=NULL, through_seq=NULL,
                      applying=0, last_sync=datetime('now')""", (reply["cursor"],))
    store.reload()
    return len(batch["changes"]), received
