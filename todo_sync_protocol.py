"""Shared, bounded wire format for the test list and private library."""

from collections import defaultdict
from datetime import date
import hashlib
import json
import re

from todo_core import TodoItem, parse_timestamp
from todo_sessions import recorded_time


# Explicit allowlists: no paths, settings, credentials, recovery rows or open timers.
FIELDS = {
    "tasks": ("id", "tid", "description", "priority", "creation_date", "completion_date",
              "due_date", "completed", "archived", "opening_seconds", "last_worked_at"),
    "work_sessions": ("id", "task_id", "worker_id", "device_id", "started_at", "start_offset",
                      "ended_at", "end_offset", "revision", "start_operation", "end_operation"),
    "time_adjustments": ("id", "task_id", "worker_id", "device_id", "recorded_at",
                         "recorded_offset", "day", "seconds", "day_seconds", "reason"),
}
# Limit one atomic upload, not a library's lifetime or a multi-batch download.
MAX_BATCH_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_BATCH_BYTES + 2048
ID = re.compile("[0-9a-f]{32}")


class SyncConflict(ValueError):
    """The changes need review, not a blind overwrite."""


def import_digest(batch: dict) -> str:
    """Fingerprint a verified initial batch independently of JSON key order."""
    payload = json.dumps(batch, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def validate_batch(batch: dict, *, initial: bool = False, private: bool = False) -> None:
    """Validate an untrusted request or returned change batch.

    Args:
        batch: Operation UUID, integer base cursor and ordered list of
            {kind, row} changes. Rows contain exactly the fields above.
        initial: Allow the opening-day attribution only on a migration snapshot.
        private: Accept device attribution and terminal task tombstones on
            enrolled libraries. Earlier receipts have no device field.

    Raises:
        ValueError: Invalid identifiers, field types, dates or time records.
    """
    keys = {"operation", "cursor", "changes"}
    if private and isinstance(batch, dict) and "device" in batch:
        keys.add("device")
        if not isinstance(batch["device"], str) or not ID.fullmatch(batch["device"]):
            raise ValueError("Invalid sync device.")
    if (not isinstance(batch, dict) or batch.keys() != keys
            or not isinstance(batch["operation"], str) or not ID.fullmatch(batch["operation"])
            or type(batch["cursor"]) is not int or batch["cursor"] < 0
            or not isinstance(batch["changes"], list)):
        raise ValueError("Invalid sync request.")
    seen = set()
    for change in batch["changes"]:
        if not isinstance(change, dict) or change.keys() != {"kind", "row"}:
            raise ValueError("Invalid change.")
        kind, row = change["kind"], change["row"]
        if private and kind == "tombstones":
            if (not isinstance(row, dict) or row.keys() != {"id"}
                    or not isinstance(row["id"], str) or not ID.fullmatch(row["id"])
                    or (kind, row["id"]) in seen):
                raise ValueError("Invalid deletion.")
            seen.add((kind, row["id"]))
            continue
        if initial and kind == "opening_days":
            if (not isinstance(row, dict) or row.keys() != {"task_id", "day", "seconds"}
                    or not isinstance(row["task_id"], str) or not ID.fullmatch(row["task_id"])
                    or not isinstance(row["day"], str) or date.fromisoformat(row["day"]).isoformat() != row["day"]
                    or type(row["seconds"]) is not int or row["seconds"] <= 0
                    or (kind, row["task_id"]) in seen):
                raise ValueError("Invalid opening-day attribution.")
            seen.add((kind, row["task_id"]))
            continue
        if (not isinstance(kind, str) or kind not in FIELDS or not isinstance(row, dict)
                or row.keys() != set(FIELDS[kind])):
            raise ValueError("Unexpected record fields.")
        for key, value in row.items():
            if key in ("id", "task_id", "worker_id", "device_id", "start_operation", "end_operation"):
                if not isinstance(value, str) or not ID.fullmatch(value):
                    raise ValueError("Invalid record identity.")
            elif key in ("priority", "creation_date", "completion_date", "due_date", "last_worked_at"):
                if value is not None and (not isinstance(value, str) or not value):
                    raise ValueError("Invalid optional task field.")
            elif key in ("description", "reason", "tid", "day"):
                if not isinstance(value, str) or not value.strip() or "\x00" in value:
                    raise ValueError("Invalid text field.")
            elif type(value) is not int or abs(value) > 10**12:
                raise ValueError("Invalid numeric field.")
        key = kind, row["id"]
        if key in seen:
            raise ValueError("Repeated record in one batch.")
        seen.add(key)
        if kind == "tasks":
            task = TodoItem(description=row["description"], task_id=row["tid"], priority=row["priority"],
                            creation_date=row["creation_date"], completion_date=row["completion_date"],
                            due_date=row["due_date"])
            parse_timestamp(row["last_worked_at"])
            if (task.priority != row["priority"] or task.description != row["description"]
                    or row["opening_seconds"] < 0 or row["completed"] not in (0, 1)
                    or row["archived"] not in (0, 1)
                    or (not initial and row["archived"] > row["completed"])):
                raise ValueError("Invalid task.")
        elif kind == "work_sessions":
            recorded_time(row["started_at"], row["start_offset"])
            recorded_time(row["ended_at"], row["end_offset"])
            # Continuing after an idle/close decision also advances the revision.
            if row["ended_at"] < row["started_at"] or row["revision"] < 2:
                raise ValueError("Expected a stopped session.")
        else:
            at = recorded_time(row["recorded_at"], row["recorded_offset"])
            seconds = row["seconds"]
            if (row["day"] != at.date().isoformat() or not seconds
                    or not seconds <= row["day_seconds"] <= max(seconds, 0)):
                raise ValueError("Invalid time adjustment.")


def exchange(history: list[dict], batch: dict) -> dict:
    """Append an accepted request once and return the caller's missing suffix.

    Args:
        history: This account's committed, ordered batches. List position plus
            one is the server revision. Keep every receipt for offline retries.
        batch: Validated request with the last applied cursor. Empty changes
            mean pull only and do not advance the revision.

    Returns:
        A dict with cursor and batches. An exact replay gets the original reply.

    Raises:
        SyncConflict: Stale task edit, reused ID, overlap or conflicting balance.
        OverflowError: One atomic batch is too large.
    """
    base = batch["cursor"]
    if base > len(history):
        raise SyncConflict("Unknown library revision.")
    tasks, tids = {}, set()
    balances = defaultdict(int)
    intervals = []
    records = set()
    changed, deleted = set(), set()
    for revision, entry in enumerate([*history, batch], start=1):
        incoming = revision > len(history)
        if not incoming and entry["operation"] == batch["operation"]:
            if entry != batch:
                raise SyncConflict("Operation ID reused with different contents.")
            return {"cursor": revision, "batches": history[base:revision]}
        for change in entry["changes"]:
            kind, row = change["kind"], change["row"]
            if kind == "opening_days":
                if (revision != 1 or row["task_id"] not in tasks
                        or row["seconds"] > tasks[row["task_id"]]["opening_seconds"]):
                    raise SyncConflict("Opening-day seconds do not match a task balance.")
                continue
            identity = row["id"]
            if kind == "tombstones":
                # A task created and deleted offline need never send its text.
                deleted.add(identity)
                continue
            if (identity if kind == "tasks" else row["task_id"]) in deleted:
                raise SyncConflict("This task was deleted.")
            if kind == "tasks":
                if incoming and identity in changed:
                    raise SyncConflict("Both devices edited the same task.")
                if not incoming and revision > base:
                    changed.add(identity)
                if identity in tasks:
                    old = tasks[identity]
                    if (old["tid"], old["opening_seconds"]) != (row["tid"], row["opening_seconds"]):
                        raise SyncConflict("Task identity or opening balance changed.")
                elif row["tid"] in tids:
                    raise SyncConflict("The same text ID identifies two tasks.")
                else:
                    tids.add(row["tid"])
                    balances[identity] = row["opening_seconds"]
                tasks[identity] = row
            else:
                if row["task_id"] not in tasks or (kind, identity) in records:
                    raise SyncConflict("Unknown task or duplicate time record.")
                records.add((kind, identity))
                if kind == "work_sessions":
                    start, end = row["started_at"], row["ended_at"]
                    if end > start:
                        intervals.append((start, end))
                    balances[row["task_id"]] += end - start
                else:
                    balances[row["task_id"]] += row["seconds"]
    intervals.sort()
    if any(first[1] > second[0] for first, second in zip(intervals, intervals[1:])):
        raise SyncConflict("Overlapping work sessions.")
    if any(seconds < 0 for seconds in balances.values()):
        raise SyncConflict("Negative time balance.")
    if batch["changes"]:
        if len(json.dumps(batch)) > MAX_BATCH_BYTES:
            raise OverflowError("The sync batch is too large.")
        history.append(batch)
    return {"cursor": len(history), "batches": history[base:]}
