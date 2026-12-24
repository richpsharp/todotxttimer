"""One authenticated private library slot per account, separate from test sync."""

from collections import Counter
import json
import re

from todo_sync_protocol import ID, SyncConflict, exchange, import_digest, validate_batch
from todo_core import format_timestamp
from todo_sessions import recorded_time


def library_request(transaction, owner, data: dict, *, usage: Counter | None = None) -> dict:
    """Read, reserve, publish or exchange one account's library atomically.

    Args:
        transaction: Firestore transaction; performs no desktop or file I/O.
        owner: Account document derived from the verified token.
        data: Action and arguments. A claim describes a frozen snapshot; publish
            supplies that same attempt and batch. Sync takes a library ID and batch.
        usage: Optional request-local counts of document read attempts and
            writes or deletes staged by this transaction. No record contents.

    Returns:
        Slot state and non-secret manifest, or an ordered sync response. Never
        includes task records in a status, claim or publish response.
    """
    ref = owner.collection("libraries").document("private")
    action = data["action"]
    if usage is None:
        usage = Counter()
    usage["read_attempts"] += 1
    if action == "claim":
        # A create-only write avoids two readers trying to upgrade locks on
        # the absent slot. The API handles AlreadyExists in a fresh transaction.
        manifest = data["manifest"]
        cancelled = ref.collection("cancelled").document(manifest["attempt"])
        if cancelled.get(transaction=transaction).exists:
            raise SyncConflict("Cancelled import.")
        slot = {"state": "preparing", "manifest": manifest}
        transaction.create(ref, slot)
        usage["writes"] += 1
        return slot
    snapshot = ref.get(transaction=transaction)
    slot = snapshot.to_dict() if snapshot.exists else {"state": "absent"}
    history = json.loads(slot.pop("history")) if slot["state"] == "published" else []
    if action == "status":
        return slot
    if action == "cancel":
        if slot["state"] != "absent":
            if slot["state"] != "preparing" or slot["manifest"]["attempt"] != data["attempt"]:
                raise SyncConflict("A different or published import cannot be cancelled.")
            transaction.delete(ref)
            usage["deletes"] += 1
        transaction.set(ref.collection("cancelled").document(data["attempt"]), {"cancelled": True})
        usage["writes"] += 1
        return {"state": "absent"}
    if slot["state"] == "absent":
        raise SyncConflict("No private library.")
    manifest = slot["manifest"]
    if action == "recover":
        cutoff = manifest["cutoff"]
        if (slot["state"] != "published" or data["library"] != manifest["library"]
                or not cutoff or data["session"] != cutoff["id"]):
            raise SyncConflict("No matching timer to recover.")
        if slot["pending_session"]:
            # While recovery is pending no other batch can have been accepted.
            task = next(change["row"] for change in history[0]["changes"]
                        if change["kind"] == "tasks" and change["row"]["id"] == cutoff["task_id"])
            stopped = format_timestamp(recorded_time(cutoff["ended_at"], cutoff["end_offset"]))
            batch = {"operation": cutoff["end_operation"], "cursor": len(history), "changes": [
                {"kind": "tasks", "row": {**task, "last_worked_at": stopped}},
                {"kind": "work_sessions", "row": cutoff},
            ]}
            exchange(history, batch)
            transaction.update(ref, {"history": json.dumps(history), "pending_session": None})
            usage["writes"] += 1
        return {"pending_session": None}
    if action == "sync":
        if slot["state"] != "published" or data["library"] != manifest["library"]:
            raise SyncConflict("No matching published library.")
        batch = data["batch"]
        before = len(history)
        cursor = batch["cursor"]
        if batch["changes"] and cursor < before:
            # Do not commit a stale snapshot. Supply the common ancestors from
            # the authenticated log, not the other device's cumulative totals.
            # A lost receipt must still match the original upload exactly.
            accepted = next((index for index, entry in enumerate(history)
                             if entry["operation"] == batch["operation"]), None)
            if accepted is not None and history[accepted] != batch:
                raise SyncConflict("Operation ID reused with different contents.")
            # Version 5 could accept an upload behind *unrelated* changes.
            # Return that receipt too, but never acknowledge a later operation.
            end = before if accepted is None else accepted + 1
            suffix = history[cursor:end]
            if accepted == cursor:
                return {"cursor": end, "batches": suffix, "pending_session": slot["pending_session"]}
            changed = {change["row"]["id"] for change in batch["changes"] if change["kind"] == "tasks"}
            changed.update(change["row"]["id"] for entry in suffix for change in entry["changes"]
                           if change["kind"] == "tasks")
            ancestors = {change["row"]["id"]: change["row"] for entry in history[:cursor]
                         for change in entry["changes"]
                         if change["kind"] == "tasks" and change["row"]["id"] in changed}
            return {"cursor": end, "batches": suffix, "ancestors": list(ancestors.values()),
                    "pending_session": slot["pending_session"]}
        result = exchange(history, batch)
        if len(history) != before:
            if slot["pending_session"]:
                cutoff = manifest["cutoff"]
                matching = next((change["row"] for change in batch["changes"]
                                 if change["kind"] == "work_sessions"
                                 and change["row"]["id"] == cutoff["id"]), None)
                if (not matching or matching["revision"] < cutoff["revision"]
                        or any(matching[key] != cutoff[key] for key in
                               ("task_id", "started_at", "start_offset", "start_operation", "worker_id", "device_id"))):
                    raise SyncConflict("Finish timer recovery on the importing computer first.")
            slot["pending_session"] = None
            transaction.update(ref, {"history": json.dumps(history), "pending_session": None})
            usage["writes"] += 1
        return {**result, "pending_session": slot["pending_session"]}

    if data["attempt"] != manifest["attempt"]:
        raise SyncConflict("Different import attempt.")
    batch = data["batch"]
    if (batch["operation"] != manifest["attempt"] or batch["cursor"] != 0
            or import_digest(batch) != manifest["digest"]):
        raise SyncConflict("Import does not match the reservation.")
    if slot["state"] == "preparing":
        if manifest["cutoff"] and not any(
                change["kind"] == "tasks" and change["row"]["id"] == manifest["cutoff"]["task_id"]
                and not change["row"]["archived"] and not change["row"]["completed"]
                for change in batch["changes"]):
            raise SyncConflict("No open task for this recovery.")
        exchange(history, batch)
        slot.update(state="published", pending_session=manifest["pending_session"])
        transaction.set(ref, {**slot, "history": json.dumps(history)})
        usage["writes"] += 1
    return slot


def validate_library_request(data: dict) -> None:
    """Reject client-supplied ownership, paths, extra fields and malformed imports.

    Args:
        data: JSON request. Manifest includes two UUIDs, snapshot digest,
            optional source hashes and an optional unresolved session UUID.
    """
    actions = {
        "status": {"action"}, "claim": {"action", "manifest"},
        "publish": {"action", "attempt", "batch"}, "cancel": {"action", "attempt"},
        "sync": {"action", "library", "batch"},
        "recover": {"action", "library", "session"},
    }
    if (not isinstance(data, dict) or not isinstance(data.get("action"), str)
            or data["action"] not in actions or data.keys() != actions[data["action"]]):
        raise ValueError("Invalid library request.")
    fields = data
    if data["action"] == "claim":
        fields = data["manifest"]
        if not isinstance(fields, dict) or fields.keys() != {
                "attempt", "library", "todo", "archive", "digest", "pending_session", "cutoff"}:
            raise ValueError("Invalid import manifest.")
        for name in ("digest", "todo", "archive"):
            value = fields[name]
            if name != "digest" and value is None:
                continue
            if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
                raise ValueError("Invalid fingerprint.")
        if fields["cutoff"] is not None:
            validate_batch({"operation": fields["attempt"], "cursor": 0, "changes": [
                {"kind": "work_sessions", "row": fields["cutoff"]}]})
            if fields["cutoff"]["id"] != fields["pending_session"]:
                raise ValueError("Mismatched recovery.")
        elif fields["pending_session"] is not None:
            raise ValueError("Missing recovery cutoff.")
    for name in ("attempt", "library", "pending_session", "session"):
        if name in fields and not (name == "pending_session" and fields[name] is None):
            if not isinstance(fields[name], str) or not ID.fullmatch(fields[name]):
                raise ValueError("Invalid migration identity.")
    if "batch" in data:
        validate_batch(data["batch"], initial=data["action"] == "publish",
                       private=data["action"] == "sync")
