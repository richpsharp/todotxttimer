"""Durable sync requests for disposable test lists and enrolled private libraries."""

from dataclasses import dataclass
import json
import sqlite3
import uuid

from todo_account import Account, AccountClient
from todo_core import format_timestamp
from todo_library import SQLiteStore, index_private_tags
from todo_sessions import recorded_time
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
    """Reject unsaved edits, unresolved recovery, other accounts and implicit imports.

    Returns:
        The connected list's sync state row, or None for a new empty list.
    """
    running = store.sessions._running(db)
    if store.has_unsaved_changes or (running and (not store.private_library or store.remote_recovery)):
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
            validate_batch(batch, private=store.private_library)
            return SyncRequest(store.sessions.library_id, service, uid, batch)
        changes = []
        cursor = 0
        if state is not None:
            cursor = state["cursor"]
            deleted = set()
            if store.private_library:
                device = db.execute("SELECT device_id FROM local_identity").fetchone()[0]
                deleted = {row[0] for row in db.execute("""SELECT id FROM tasks
                    WHERE deleted AND id IN (SELECT row_id FROM sync_outbox WHERE kind='tasks')""")}
            for kind, columns in FIELDS.items():
                # Coalesce successive edits to the same row, preserving insertion order.
                rows = db.execute(f"""SELECT {', '.join(columns)} FROM {kind}
                    JOIN (SELECT row_id, MIN(seq) AS first_edit FROM sync_outbox
                          WHERE kind=? GROUP BY row_id) ON id=row_id ORDER BY first_edit""", (kind,))
                task_key = "id" if kind == "tasks" else "task_id"
                changes.extend({"kind": kind, "row": dict(row)} for row in rows if row[task_key] not in deleted)
            changes.extend({"kind": "tombstones", "row": {"id": identity}} for identity in sorted(deleted))
    batch = {"operation": uuid.uuid4().hex, "cursor": cursor, "changes": changes}
    if store.private_library and changes:
        batch["device"] = device
    validate_batch(batch, private=store.private_library)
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
    if kind == "tombstones":
        db.execute("UPDATE tasks SET deleted=1 WHERE id=?", (row["id"],))
        return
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
    index_private_tags(db, row["id"], row["description"])


def _merge_task(db: sqlite3.Connection, local: dict, base: dict, remote: dict, device: str) -> dict:
    """Rebase local field changes on the last accepted task without adding balances.

    Args:
        db: Applying transaction. Review records are private to this device.
        local: Current SQLite task, including edits made during the request.
        base: Same task at the outbox's last acknowledged cursor.
        remote: Latest accepted task in the returned suffix.
        device: Device label for that revision, or a legacy attribution.

    Returns:
        A task to display locally and send only if it differs from the server.
    """
    merged = remote.copy()
    for field in ("description", "priority", "creation_date", "due_date"):
        if local[field] in (base[field], remote[field]):
            continue
        if remote[field] != base[field]:
            detail = {"local": local[field], "remote": remote[field], "device": device}
            db.execute("INSERT INTO sync_review(task_id, kind, detail) VALUES (?,?,?)",
                       (remote["id"], field, json.dumps(detail)))
            if field == "description":
                # Keep the published text until the user submits a new revision.
                continue
        merged[field] = local[field]
    # Treat completion and its date as one choice. Never reopen a remotely
    # archived task based on a stale edit to its other fields.
    if local["completed"] != base["completed"] and not remote["archived"]:
        merged.update(completed=local["completed"], completion_date=local["completion_date"])
    if local["archived"] != base["archived"]:
        merged.update(archived=local["archived"], completed=local["completed"],
                      completion_date=local["completion_date"])
    merged["last_worked_at"] = max(local["last_worked_at"] or "", remote["last_worked_at"] or "") or None
    return merged


def _apply_deletion(db: sqlite3.Connection, identity: str) -> None:
    """Keep unsent work in local review, outside the accepted session ledger.

    Args:
        db: Cursor transaction, before acknowledging the local deletion.
        identity: Deleted task UUID. Previously synced intervals remain intact.
    """
    for kind in FIELDS:
        key = "id" if kind == "tasks" else "task_id"
        rows = db.execute(f"""SELECT * FROM {kind} WHERE {key}=? AND id IN
            (SELECT row_id FROM sync_outbox WHERE kind=?)""", (identity, kind)).fetchall()
        for row in rows:
            detail = dict(row)
            if kind == "work_sessions":
                events = db.execute("SELECT * FROM timer_recoveries WHERE session_id=?", (row["id"],))
                detail["recoveries"] = [dict(event) for event in events]
                db.execute("DELETE FROM timer_recoveries WHERE session_id=?", (row["id"],))
            if kind != "tasks" or not row["deleted"]:
                db.execute("INSERT INTO sync_review(task_id, kind, detail) VALUES (?, 'deleted', ?)",
                           (identity, json.dumps(detail)))
            if kind != "tasks":
                db.execute(f"DELETE FROM {kind} WHERE id=?", (row["id"],))
            db.execute("DELETE FROM sync_outbox WHERE kind=? AND row_id=?", (kind, row["id"]))
    db.execute("UPDATE tasks SET deleted=1 WHERE id=?", (identity,))


def _apply_private_changes(db: sqlite3.Connection, incoming: list[dict], ancestors: dict | None) -> None:
    """Reconcile a remote suffix and unsent edits in the cursor transaction.

    Args:
        db: Write transaction with echo triggers suppressed.
        incoming: Ordered batches excluding the receipt. Task snapshots can
            be coalesced; each immutable time record must be applied once.
        ancestors: Tasks keyed by ID at the last cursor for a rejected stale
            push. None for a pull or a successful receipt.
    """
    if not incoming:
        return
    tasks, tombstones, times = {}, set(), []
    for entry in incoming:
        device = entry["device"][:8] if "device" in entry else "earlier client"
        for change in entry["changes"]:
            kind, row = change["kind"], change["row"]
            if kind == "tasks":
                tasks[row["id"]] = row, device
            elif kind == "tombstones":
                tombstones.add(row["id"])
            else:
                times.append(change)

    running = db.execute("SELECT task_id, started_at FROM work_sessions WHERE ended_at IS NULL").fetchone()
    if running:
        identity = running["task_id"]
        if (identity in tombstones or (identity in tasks and tasks[identity][0]["completed"])
                or any(change["kind"] == "work_sessions" and change["row"]["ended_at"] > running["started_at"]
                       for change in times)):
            raise TimerBusy("Stop your current timer to reconcile incoming work.")

    pending = {row[0] for row in db.execute("SELECT row_id FROM sync_outbox WHERE kind='tasks'")}
    if ancestors is None and db.execute("SELECT 1 FROM sync_outbox LIMIT 1").fetchone():
        raise RetrySync("New local edit during download. Retry sync.")
    # A quarantined interval must not advance the task's report date, even
    # when the accepted work was on a different task.
    rejected, new_times = set(), []
    for change in times:
        kind, row = change["kind"], change["row"]
        existing = db.execute(f"SELECT * FROM {kind} WHERE id=?", (row["id"],)).fetchone()
        if existing and dict(existing) == row:
            db.execute("DELETE FROM sync_outbox WHERE kind=? AND row_id=?", (kind, row["id"]))
            continue
        new_times.append(change)
        if change["kind"] == "work_sessions":
            rejected.update(_quarantine_overlaps(db, change["row"]))
    for identity in rejected:
        last = ancestors[identity]["last_worked_at"] if identity in ancestors else None
        for stop, offset in db.execute("""SELECT ended_at, end_offset FROM work_sessions
                WHERE task_id=? AND id IN (SELECT row_id FROM sync_outbox WHERE kind='work_sessions')""",
                                       (identity,)):
            last = max(last or "", format_timestamp(recorded_time(stop, offset)))
        db.execute("UPDATE tasks SET last_worked_at=? WHERE id=?", (last, identity))
    deleting = {row[0] for row in db.execute("SELECT id FROM tasks WHERE deleted")}
    for identity, (remote, device) in tasks.items():
        row = remote
        if identity in pending and identity not in deleting and identity not in tombstones:
            if ancestors is None or identity not in ancestors:
                raise RetrySync("New local edit during download. Retry sync.")
            local = dict(db.execute("SELECT * FROM tasks WHERE id=?", (identity,)).fetchone())
            row = _merge_task(db, local, ancestors[identity], remote, device)
            if row == remote:
                db.execute("DELETE FROM sync_outbox WHERE kind='tasks' AND row_id=?", (identity,))
        elif identity in deleting or (identity in pending and identity in tombstones):
            # Preserve the losing description before the task disappears.
            if identity in deleting:
                db.execute("INSERT INTO sync_review(task_id, kind, detail) VALUES (?, 'deleted', ?)",
                           (identity, json.dumps(remote)))
            continue
        apply_record(db, {"kind": "tasks", "row": row})

    for change in new_times:
        apply_record(db, change)
        if change["row"]["task_id"] in deleting:
            db.execute("INSERT INTO sync_review(task_id, kind, detail) VALUES (?, 'deleted', ?)",
                       (change["row"]["task_id"], json.dumps(change["row"])))

    for identity in tombstones:
        _apply_deletion(db, identity)
    _review_excess_corrections(db)


def _review_excess_corrections(db: sqlite3.Connection) -> None:
    """Set aside pending debits that no longer fit the merged day or lifetime.

    Args:
        db: Applying transaction after downloaded work and removals. Compute
            each day in the offset of the original correction, not today's.
    """
    corrections = db.execute("""SELECT a.* FROM time_adjustments a
        JOIN sync_outbox q ON a.id=q.row_id AND q.kind='time_adjustments'
        WHERE seconds<0 ORDER BY q.seq DESC""").fetchall()
    for correction in corrections:
        identity = correction["task_id"]
        total = db.execute("SELECT banked_seconds FROM task_balances WHERE task_id=?", (identity,)).fetchone()[0]
        day = correction["day"]
        midnight = recorded_time(correction["recorded_at"], correction["recorded_offset"]).replace(
            hour=0, minute=0, second=0)
        start = int(midnight.timestamp())
        daily = db.execute("""SELECT
            COALESCE((SELECT seconds FROM opening_days WHERE task_id=:id AND day=:day),0)
            + COALESCE((SELECT SUM(day_seconds) FROM time_adjustments WHERE task_id=:id AND day=:day),0)
            + COALESCE((SELECT SUM(MIN(ended_at,:end)-MAX(started_at,:start)) FROM work_sessions
                        WHERE task_id=:id AND ended_at>:start AND started_at<:end),0)""",
            {"id": identity, "day": day, "start": start, "end": start + 86400}).fetchone()[0]
        if total >= 0 and (daily >= 0 or not correction["day_seconds"]):
            continue
        db.execute("INSERT INTO sync_review(task_id,kind,detail) VALUES (?, 'adjustment', ?)",
                   (identity, json.dumps(dict(correction))))
        db.execute("DELETE FROM sync_outbox WHERE kind='time_adjustments' AND row_id=?", (correction["id"],))
        db.execute("DELETE FROM time_adjustments WHERE id=?", (correction["id"],))


class RetrySync(SyncConflict):
    """A new local edit needs a fresh merge against the same cursor."""


class TimerBusy(SyncConflict):
    """Incoming work cannot be applied safely until the local clock stops."""


def _quarantine_overlaps(db: sqlite3.Connection, remote: dict) -> set[str]:
    """Keep accepted work and move any ambiguous offline credit into review.

    Args:
        db: Applying transaction. The outbox distinguishes unconfirmed local
            work from previously acknowledged records.
        remote: One validated stopped work_sessions row in server order.

    Returns:
        Task IDs whose last-worked timestamp must be recalculated.
    """
    rejected = set()
    matches = db.execute("""SELECT * FROM work_sessions WHERE id=:id OR
        (ended_at > started_at AND :ended_at > :started_at
         AND started_at < :ended_at AND ended_at > :started_at)""", remote).fetchall()
    for local in matches:
        removed = db.execute("DELETE FROM sync_outbox WHERE kind='work_sessions' AND row_id=?",
                             (local["id"],))
        if not removed.rowcount:
            raise SyncConflict("A published session conflicts with previously accepted work.")
        events = db.execute("SELECT * FROM timer_recoveries WHERE session_id=?", (local["id"],))
        detail = {"local": dict(local), "remote": remote, "recoveries": [dict(event) for event in events]}
        db.execute("INSERT INTO sync_review(task_id, kind, detail) VALUES (?, 'interval', ?)",
                   (local["task_id"], json.dumps(detail)))
        db.execute("DELETE FROM timer_recoveries WHERE session_id=?", (local["id"],))
        db.execute("DELETE FROM work_sessions WHERE id=?", (local["id"],))
        rejected.add(local["task_id"])
    return rejected


def apply_sync(store: SQLiteStore, request: SyncRequest, reply: dict) -> tuple[int, int]:
    """Apply a response, acknowledge only the frozen rows and move the cursor atomically.

    Args:
        store: The same list used for prepare_sync, on the desktop thread.
        request: Frozen operation sent to the service.
        reply: Server cursor and ordered batches. An enrolled stale push gets
            ancestors instead of a receipt, so no local changes are acknowledged.

    Returns:
        (sent record count, received record count), excluding echoed changes.

    Raises:
        SyncConflict: A mismatch or newer local edit prevents safe application.
    """
    batch = request.batch
    if store.sessions.library_id != request.library_id:
        raise SyncConflict("This response belongs to another test list.")
    ancestors = None
    if store.private_library:
        if not isinstance(reply, dict) or "pending_session" not in reply:
            raise SyncConflict("Missing private library state. Changes are still queued.")
        reply = reply.copy()
        recovery = reply.pop("pending_session")
        if "ancestors" in reply:
            rows = reply.pop("ancestors")
            if not batch["changes"] or not isinstance(rows, list):
                raise SyncConflict("Unexpected merge response.")
            validate_batch({"operation": batch["operation"], "cursor": 0, "changes": [
                {"kind": "tasks", "row": row} for row in rows]}, initial=True)
            ancestors = {row["id"]: row for row in rows}
    if (not isinstance(reply, dict) or reply.keys() != {"cursor", "batches"}
            or type(reply["cursor"]) is not int or not isinstance(reply["batches"], list)
            or reply["cursor"] != batch["cursor"] + len(reply["batches"])):
        raise SyncConflict("Invalid sync response. Changes are still queued.")
    incoming = reply["batches"]
    accepted = bool(batch["changes"] and incoming and incoming[-1] == batch)
    if accepted:
        incoming = incoming[:-1]
    elif batch["changes"]:
        if not incoming or ancestors is None:
            raise SyncConflict("Missing sync receipt. Retry Sync now.")
    for position, entry in enumerate(incoming, start=batch["cursor"]):
        validate_batch(entry, private=store.private_library)
        if entry["cursor"] > position or not entry["changes"] or entry["operation"] == batch["operation"]:
            raise SyncConflict("Invalid sync history. Changes are still queued.")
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
        if accepted:
            for change in batch["changes"]:
                if change["kind"] == "tombstones":
                    _apply_deletion(db, change["row"]["id"])
            db.execute("DELETE FROM sync_outbox WHERE seq <= (SELECT through_seq FROM sync_pilot)")
        if store.private_library:
            _apply_private_changes(db, incoming, ancestors)
        else:
            for entry in incoming:
                for change in entry["changes"]:
                    if db.execute("SELECT 1 FROM sync_outbox WHERE kind=? AND row_id=? LIMIT 1",
                                  (change["kind"], change["row"]["id"])).fetchone():
                        raise SyncConflict("Another edit is pending for this record. Keep both copies for review.")
                    apply_record(db, change)
        received = sum(len(entry["changes"]) for entry in incoming)
        if db.execute("SELECT 1 FROM task_balances WHERE banked_seconds < 0").fetchone():
            raise SyncConflict("The sync would leave a negative time balance.")
        # Work can start and finish locally while the server is processing a pull.
        if db.execute("""SELECT 1 FROM (
                SELECT started_at, lag(ended_at) OVER (ORDER BY started_at) AS previous_end
                FROM work_sessions WHERE ended_at > started_at
            ) WHERE started_at < previous_end LIMIT 1""").fetchone():
            raise SyncConflict("Downloaded work overlaps a local session. Keep both copies for review.")
        if store.private_library:
            db.execute("UPDATE private_library SET pending_session=?", (recovery,))
        db.execute("""UPDATE sync_pilot SET cursor=?, pending=NULL, through_seq=NULL,
                      applying=0, last_sync=datetime('now')""", (reply["cursor"],))
    store.reload()
    return len(batch["changes"]) if accepted else 0, received
