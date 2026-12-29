"""Local session accounting for opt-in SQLite imports, independent of the GUI."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Iterator
import uuid

from todo_core import AppConfig, TodoFormatError, format_timestamp, parse_timestamp
from todo_sync import record_edits


SESSION_VERSION = 2
DESKTOP_VERSION = 4
DESKTOP_VERSIONS = (3, DESKTOP_VERSION)
SESSION_VERSIONS = (SESSION_VERSION, *DESKTOP_VERSIONS)
SESSION_SCHEMA = f"""
PRAGMA user_version = {SESSION_VERSION};

CREATE TABLE local_identity (worker_id TEXT PRIMARY KEY NOT NULL, device_id TEXT NOT NULL);
CREATE UNIQUE INDEX one_local_identity ON local_identity(1);

CREATE TABLE opening_days (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
    day TEXT NOT NULL,
    seconds INTEGER NOT NULL CHECK (seconds >= 0)
);

CREATE TABLE work_sessions (
    id TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    worker_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    start_offset INTEGER NOT NULL,
    ended_at INTEGER CHECK (ended_at >= started_at),
    end_offset INTEGER,
    revision INTEGER NOT NULL DEFAULT 1,
    start_operation TEXT NOT NULL,
    end_operation TEXT,
    CHECK ((ended_at IS NULL) = (end_offset IS NULL)),
    CHECK ((ended_at IS NULL) = (end_operation IS NULL))
);
CREATE UNIQUE INDEX one_open_session ON work_sessions(worker_id) WHERE ended_at IS NULL;
CREATE INDEX sessions_by_task ON work_sessions(task_id, started_at);
CREATE INDEX sessions_by_end ON work_sessions(ended_at);

CREATE TABLE time_adjustments (
    id TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    worker_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    recorded_at INTEGER NOT NULL,
    recorded_offset INTEGER NOT NULL,
    day TEXT NOT NULL,
    seconds INTEGER NOT NULL CHECK (seconds != 0),
    day_seconds INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0)
);

CREATE TABLE timer_recoveries (
    id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL REFERENCES work_sessions(id),
    revision INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('idle', 'close', 'import')),
    cutoff INTEGER NOT NULL,
    cutoff_offset INTEGER NOT NULL,
    detected_at INTEGER NOT NULL CHECK (detected_at >= cutoff),
    choice TEXT,
    resolved_at INTEGER,
    CHECK ((choice IS NULL) = (resolved_at IS NULL)),
    UNIQUE (session_id, revision)
);
CREATE UNIQUE INDEX one_pending_recovery ON timer_recoveries(1) WHERE choice IS NULL;

-- Closed intervals and adjustments count toward spent:, never a live interval.
CREATE VIEW task_balances AS
SELECT t.id AS task_id, t.opening_seconds
    + COALESCE(s.duration, 0) + COALESCE(a.correction, 0) AS banked_seconds,
    live.started_at, live.start_offset
FROM tasks t
LEFT JOIN (SELECT task_id, SUM(ended_at - started_at) AS duration
           FROM work_sessions WHERE ended_at IS NOT NULL GROUP BY task_id) s
    ON t.id = s.task_id
LEFT JOIN (SELECT task_id, SUM(seconds) AS correction
           FROM time_adjustments GROUP BY task_id) a ON t.id = a.task_id
LEFT JOIN work_sessions live ON live.task_id = t.id AND live.ended_at IS NULL;
"""


@dataclass(frozen=True)
class TaskTime:
    """Lifetime and local-day seconds, both including any running interval."""

    total_seconds: int
    today_seconds: int


@dataclass(frozen=True)
class Recovery:
    """A durable decision about one session; cutoff is the proposed stop time."""

    id: str
    tid: str
    kind: str
    cutoff: datetime


def local_schema_version(db: sqlite3.Connection) -> int:
    """Read the schema inside the caller's transaction before using a local list.

    Args:
        db: Open connection to a candidate task database.

    Returns:
        The SQLite user version to check against the caller's supported versions.

    Raises:
        TodoFormatError: The database has an experimental sync binding. Early
            connected lists still used the same version as ordinary local lists.
    """
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_pilot'").fetchone():
        raise TodoFormatError(
            "This list was connected to sync. Reopen it with the multiuser version. "
            "Only local lists are supported here."
        )
    return db.execute("PRAGMA user_version").fetchone()[0]


def _instant(value: datetime) -> int:
    """Return whole UTC seconds, requiring an explicit time zone."""
    if value.utcoffset() is None:
        raise ValueError("Use a timezone-aware time.")
    return int(value.timestamp())


def recorded_time(seconds: int, offset: int) -> datetime:
    """Reconstruct the recorded wall clock independently of the machine's zone."""
    return datetime.fromtimestamp(seconds, timezone(timedelta(seconds=offset)))


def _legacy_time(value: str, as_of: datetime) -> datetime:
    """Interpret an unzoned text timestamp only if it names one real instant."""
    local = parse_timestamp(value)
    if local is None:
        raise TodoFormatError("Missing local timestamp.")
    zoned = local.replace(tzinfo=as_of.tzinfo)
    if (zoned.utcoffset() != zoned.replace(fold=1).utcoffset()
            or datetime.fromtimestamp(zoned.timestamp(), as_of.tzinfo).replace(tzinfo=None) != local):
        raise TodoFormatError(f"Ambiguous or nonexistent local time: {value}. Confirm the offset.")
    if _instant(zoned) > _instant(as_of):
        raise TodoFormatError(f"Timer timestamp is after the import time: {value}.")
    return zoned


def _start(db: sqlite3.Connection, task_id: str, at: datetime, operation: str) -> None:
    """Start a session under the local worker and device of this import."""
    started_at = _instant(at)
    if db.execute("""SELECT 1 FROM work_sessions JOIN local_identity USING(device_id)
                     WHERE ended_at > ? LIMIT 1""", (started_at,)).fetchone():
        raise ValueError("The new timer would overlap previously recorded work. Check the clock.")
    db.execute(
        """INSERT INTO work_sessions
           (id, task_id, worker_id, device_id, started_at, start_offset, start_operation)
           SELECT ?, ?, worker_id, device_id, ?, ?, ? FROM local_identity""",
        (uuid.uuid4().hex, task_id, started_at, int(at.utcoffset().total_seconds()), operation),
    )


def _finish(db: sqlite3.Connection, session: sqlite3.Row, at: datetime, operation: str) -> None:
    """End an interval and advance the text export's last-worked timestamp together."""
    if _instant(at) < session["started_at"]:
        raise ValueError("Cannot stop a timer before its start.")
    db.execute(
        """UPDATE work_sessions SET ended_at=?, end_offset=?, end_operation=?,
           revision=revision+1 WHERE id=?""",
        (_instant(at), int(at.utcoffset().total_seconds()), operation, session["id"]),
    )
    db.execute("UPDATE tasks SET last_worked_at=MAX(COALESCE(last_worked_at,''),?) WHERE id=?",
               (format_timestamp(at), session["task_id"]))


def _pause(db: sqlite3.Connection, kind: str, cutoff: datetime, detected: datetime) -> str:
    """Freeze credit at the proposed cutoff until the user decides."""
    recovery_id = uuid.uuid4().hex
    db.execute(
        """INSERT INTO timer_recoveries
           (id, session_id, revision, kind, cutoff, cutoff_offset, detected_at)
           SELECT ?, id, revision, ?, ?, ?, ? FROM work_sessions WHERE ended_at IS NULL""",
        (recovery_id, kind, _instant(cutoff), int(cutoff.utcoffset().total_seconds()),
         _instant(detected)),
    )
    return recovery_id


def import_time_state(db: sqlite3.Connection, as_of: datetime, config: AppConfig) -> None:
    """Seed day attribution and a pending session in the text import transaction.

    Args:
        db: Newly populated session schema, with sqlite3.Row results.
        as_of: Import instant in the confirmed source time zone.
        config: Snapshot of the matching text settings. Daily keys are
            'tid:<id>' or compact JSON [creation_date, description] strings.

    Raises:
        TodoFormatError: The saved cache or timer cannot be reconciled.
    """
    _instant(as_of)
    db.execute("INSERT INTO local_identity VALUES (?, ?)", (uuid.uuid4().hex, uuid.uuid4().hex))
    tasks = db.execute("SELECT * FROM tasks WHERE archived=0").fetchall()
    by_description = defaultdict(list)
    for task in tasks:
        key = json.dumps([task["creation_date"] or "", task["description"]], separators=(",", ":"))
        by_description[key].append(task)

    day = as_of.date().isoformat()
    current = config.worked_today_date == day
    saved = config.worked_today_seconds if current else {}
    starts = config.worked_today_active_started_at if current else {}
    midnight = _instant(datetime.combine(as_of.date(), time.min, as_of.tzinfo))
    for legacy_key, matches in by_description.items():
        for task in matches:
            key = "tid:" + task["tid"]
            # The two settings maps may have been converted to tid keys separately.
            seconds_key = key if key in saved else legacy_key
            start_key = key if key in starts else legacy_key
            if len(matches) > 1 and (
                (seconds_key == legacy_key and legacy_key in saved)
                or (start_key == legacy_key and legacy_key in starts)
            ):
                raise TodoFormatError(f"Ambiguous daily time key: {legacy_key}")
            seconds = saved.get(seconds_key, 0)
            if type(seconds) is not int or seconds < 0:
                raise TodoFormatError(f"Invalid saved seconds for {key}.")
            if task["active_since"]:
                start = _legacy_time(task["active_since"], as_of)
                close = _legacy_time(config.last_closed_at, as_of) if config.last_closed_at else None
                segment = _legacy_time(starts[start_key], as_of) if start_key in starts else None
                if any(_instant(t) < _instant(start) for t in (close, segment) if t is not None):
                    raise TodoFormatError(f"Invalid timer boundary for {key}.")
                if segment and (
                    _instant(segment) < midnight or (close and _instant(segment) > _instant(close))
                ):
                    raise TodoFormatError(f"Invalid daily segment for {key}.")
                # Closing the text app banks today's segment in config, but not in spent:.
                # The full active: interval will already contribute that prefix once.
                if seconds_key in saved and (close or segment):
                    covered = _instant(close or segment)
                    seconds -= max(0, covered - max(midnight, _instant(start)))
                _start(db, task["id"], start, uuid.uuid4().hex)
                _pause(db, "close" if close else "import", close or as_of, as_of)
                db.execute("UPDATE tasks SET active_since=NULL WHERE id=?", (task["id"],))
            elif start_key in starts:
                raise TodoFormatError(f"Saved active segment for a stopped task: {key}.")
            # The text app truncated each saved start to a whole second for
            # Today, but not for spent:. Each stop can add a second of drift.
            if task["last_worked_at"] and task["last_worked_at"].startswith(day):
                seconds = min(seconds, task["opening_seconds"])
            if not 0 <= seconds <= task["opening_seconds"]:
                raise TodoFormatError(f"Daily seconds disagree with recorded work for {key}.")
            if seconds:
                db.execute("INSERT INTO opening_days VALUES (?, ?, ?)", (task["id"], day, seconds))


def _task_times(db: sqlite3.Connection, as_of: datetime) -> dict[str, TaskTime]:
    """Apply daily corrections to work accrued by their recorded time.

    Args:
        db: Session database in the caller's read or write transaction.
        as_of: Current aware local time, used for midnight and open intervals.

    Returns:
        Text task IDs mapped to lifetime and local-day seconds. Concurrent
        subtractions can spend the same daily credit only once. Any excess
        still reduces lifetime, but cannot consume later work.
    """
    now = _instant(as_of)
    midnight = _instant(datetime.combine(as_of.date(), time.min, as_of.tzinfo))
    day = as_of.date().isoformat()
    # Sweep interval boundaries and adjustments in recorded order, not delivery
    # order. Each overlapping device contributes one second per elapsed second.
    events = defaultdict(list)
    live = defaultdict(int)
    for task, start, end, running in db.execute(
        """SELECT s.task_id, s.started_at, COALESCE(s.ended_at, r.cutoff, ?), s.ended_at IS NULL
           FROM work_sessions s LEFT JOIN timer_recoveries r
             ON r.session_id=s.id AND r.choice IS NULL
           WHERE s.ended_at > ? OR s.ended_at IS NULL""", (now, midnight)
    ):
        if running:
            live[task] = max(0, end - start)
        if end > max(start, midnight):
            events[task].append((max(start, midnight), 1, 0))
            events[task].append((end, -1, 0))
    for task, at, seconds in db.execute(
        """SELECT task_id, recorded_at, SUM(day_seconds) FROM time_adjustments
           WHERE day=? GROUP BY task_id, recorded_at""", (day,)
    ):
        events[task].append((at, 0, seconds))

    totals = {}
    for task, tid, banked, today in db.execute(
        """SELECT t.id, t.tid, b.banked_seconds, COALESCE(d.seconds, 0)
           FROM tasks t JOIN task_balances b ON b.task_id=t.id
           LEFT JOIN opening_days d ON d.task_id=t.id AND d.day=?""", (day,)
    ):
        previous, running = midnight, 0
        for at, change, adjustment in sorted(events[task]):
            today = max(0, today + (at - previous) * running + adjustment)
            running += change
            previous = at
        total = banked + live[task]
        totals[tid] = TaskTime(total, min(today, total))
    return totals


class SessionStore:
    """Time operations for one local SQLite library. All public times are aware."""

    def __init__(self, database_path: Path):
        self.uri = database_path.resolve().as_uri() + "?mode=rw"
        self._connection: sqlite3.Connection | None = None
        self.library_id = ""
        self.revision = 0
        self.folder_sync = False

    @contextmanager
    def transaction(self, *, write: bool = False, receiving: bool = False,
                    resolve: str = "") -> Iterator[sqlite3.Connection]:
        """Share one transaction for a task mutation and its associated timer change.

        Args:
            write: Lock before reading the session and reject stale desktop views.
            receiving: Apply existing folder operations without echoing them.
            resolve: Text task ID to publish a confirmed description for.

        Yields:
            The current thread's connection for this store. Nested operations
            commit or roll back with the outermost operation.
        """
        if self._connection is not None:
            yield self._connection
            return
        with closing(sqlite3.connect(self.uri, uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = local_schema_version(db)
            if version in DESKTOP_VERSIONS:
                identity, revision = db.execute("SELECT id, revision FROM desktop_library").fetchone()
                if self.library_id and (identity, revision) != (self.library_id, self.revision):
                    raise TodoFormatError("The library changed in another window. Reload before editing.")
            elif version != SESSION_VERSION or self.library_id:
                raise TodoFormatError(
                    f"Unsupported session schema {version}."
                )
            self._connection = db
            try:
                recording = self.folder_sync and write and not receiving
                with record_edits(db, resolve=resolve) if recording else nullcontext():
                    yield db
                changed = write and (not receiving or db.total_changes > 0)
                if version in DESKTOP_VERSIONS and changed:
                    db.execute("UPDATE desktop_library SET revision=revision+1")
            finally:
                self._connection = None
        if self.library_id and changed:
            self.revision += 1

    @staticmethod
    def _running(db: sqlite3.Connection) -> sqlite3.Row | None:
        """Require a resolved clock before changing sessions or their balances."""
        if db.execute("SELECT 1 FROM timer_recoveries WHERE choice IS NULL").fetchone():
            raise ValueError("Resolve the pending timer recovery first.")
        return db.execute("SELECT * FROM work_sessions WHERE ended_at IS NULL").fetchone()

    def totals(self, as_of: datetime) -> dict[str, TaskTime]:
        """Return current lifetime and local-day seconds keyed by text task ID.

        Args:
            as_of: Current clock reading in the reporting zone, not a historical query.

        Returns:
            Mapping of tid to TaskTime, including archived tasks. Pending timers
            accrue only to the proposed cutoff until the decision is recorded.
        """
        with self.transaction() as db:
            return _task_times(db, as_of)

    def start(self, tid: str, at: datetime, *, transfer_seconds: int = 0) -> None:
        """Start or switch timers, optionally moving the tail of the active interval.

        Args:
            tid: Destination text task ID, without the 'tid:' prefix.
            at: Switch instant in the local time zone.
            transfer_seconds: Seconds of the running interval to give the new task.
                Zero is a normal switch. Both sides share one operation ID.
        """
        now = _instant(at)
        if type(transfer_seconds) is not int or transfer_seconds < 0:
            raise ValueError("Transfer a whole, nonnegative number of seconds.")
        with self.transaction(write=True) as db:
            session = self._running(db)
            task = db.execute(
                "SELECT id FROM tasks WHERE tid=? AND completed=0 AND archived=0", (tid,)
            ).fetchone()
            if not task:
                raise ValueError("Choose an existing, open task.")
            if session and session["task_id"] == task["id"]:
                if transfer_seconds:
                    raise ValueError("Choose a different task for reallocation.")
                return
            if transfer_seconds and (not session or transfer_seconds > now - session["started_at"]):
                raise ValueError("Cannot transfer more than the current session.")
            split = datetime.fromtimestamp(now - transfer_seconds, at.tzinfo)
            operation = uuid.uuid4().hex
            if session:
                _finish(db, session, split, operation)
            _start(db, task["id"], split, operation)

    def stop(self, at: datetime) -> None:
        """Bank the active interval once at the supplied local instant."""
        with self.transaction(write=True) as db:
            session = self._running(db)
            if session:
                _finish(db, session, at, uuid.uuid4().hex)

    def adjust(self, tid: str, seconds: int, reason: str, at: datetime) -> None:
        """Record a signed correction without manufacturing work sessions.

        Args:
            tid: Text ID of the task to correct.
            seconds: Signed whole seconds. Subtractions use today's work first,
                then earlier banked time; neither total can go negative.
            reason: Explanation retained with the adjustment.
            at: Local instant determining the correction's date.
        """
        if type(seconds) is not int or not seconds or not reason.strip():
            raise ValueError("A correction requires nonzero whole seconds and a reason.")
        with self.transaction(write=True) as db:
            session = self._running(db)
            task = db.execute("SELECT id FROM tasks WHERE tid=?", (tid,)).fetchone()
            if not task:
                raise ValueError(f"Unknown task ID: {tid}.")
            totals = _task_times(db, at)[tid]
            if totals.total_seconds + seconds < 0:
                raise ValueError("A correction cannot make recorded work negative.")
            day_seconds = max(seconds, -totals.today_seconds)
            operation = uuid.uuid4().hex
            if session and session["task_id"] == task["id"] and seconds < 0:
                # Keep as much of the live tail as can still be transferred. Its
                # lifetime and post-midnight parts must both fit the new totals.
                now = _instant(at)
                midnight = _instant(datetime.combine(at.date(), time.min, at.tzinfo))
                boundary = now - (totals.total_seconds + seconds)
                if totals.today_seconds + day_seconds < now - midnight:
                    boundary = max(boundary, now - (totals.today_seconds + day_seconds))
                if boundary > session["started_at"]:
                    split = datetime.fromtimestamp(boundary, at.tzinfo)
                    _finish(db, session, split, operation)
                    _start(db, task["id"], split, operation)
            db.execute(
                """INSERT INTO time_adjustments
                   SELECT ?, ?, worker_id, device_id, ?, ?, ?, ?, ?, ? FROM local_identity""",
                (operation, task["id"], _instant(at), int(at.utcoffset().total_seconds()), at.date().isoformat(),
                 seconds, day_seconds, reason),
            )

    def pause(self, at: datetime, *, last_activity: datetime | None = None) -> str:
        """Save an unresolved close or idle timeout before displaying a prompt.

        Args:
            at: Time the app closed or the idle timeout fired.
            last_activity: Last keyboard/mouse activity for idle, omitted for close.

        Returns:
            Durable recovery ID to pass to resolve, even after reopening the database.
        """
        with self.transaction(write=True) as db:
            session = self._running(db)
            if not session or _instant(at) < session["started_at"]:
                raise ValueError("No running timer at the requested time.")
            if last_activity is None:
                return _pause(db, "close", at, at)
            if _instant(last_activity) > _instant(at):
                raise ValueError("Last activity cannot be after detection.")
            cutoff = max(_instant(last_activity), session["started_at"])
            return _pause(db, "idle", datetime.fromtimestamp(cutoff, at.tzinfo), at)

    def pending_recovery(self) -> Recovery | None:
        """Read the outstanding decision, including the proposed end of work."""
        with self.transaction() as db:
            row = db.execute(
                """SELECT r.*, t.tid FROM timer_recoveries r JOIN work_sessions s
                   ON s.id=r.session_id JOIN tasks t ON t.id=s.task_id WHERE r.choice IS NULL"""
            ).fetchone()
            if row:
                return Recovery(row["id"], row["tid"], row["kind"],
                                recorded_time(row["cutoff"], row["cutoff_offset"]))
            return None

    def resolve(self, recovery_id: str, choice: str, at: datetime) -> bool:
        """Resolve exactly one decision without affecting a newer timer.

        Args:
            recovery_id: ID returned by pause or pending_recovery.
            choice: 'continue' or 'stop_at_close' for close, 'continue' or
                'stop_at_import' without a known close, or 'keep_time',
                'discard_idle', 'discard_idle_restart' for inactivity.
            at: Local time of the decision, including time in the dialog.

        Returns:
            True on the first application, False for a replay of the same choice.

        Raises:
            ValueError: Unknown, stale, conflicting or invalid recovery.
        """
        with self.transaction(write=True) as db:
            event = db.execute(
                "SELECT * FROM timer_recoveries WHERE id=?", (recovery_id,)
            ).fetchone()
            if not event:
                raise ValueError("Unknown timer recovery.")
            if event["choice"] is not None:
                if event["choice"] == choice:
                    return False
                raise ValueError("This timer recovery was already resolved differently.")
            options = {
                "idle": ("keep_time", "discard_idle", "discard_idle_restart"),
                "close": ("continue", "stop_at_close"),
                "import": ("continue", "stop_at_import"),
            }
            if choice not in options[event["kind"]] or _instant(at) < event["detected_at"]:
                raise ValueError("Invalid timer recovery choice or time.")
            session = db.execute(
                "SELECT * FROM work_sessions WHERE id=? AND revision=? AND ended_at IS NULL",
                (event["session_id"], event["revision"]),
            ).fetchone()
            if not session:
                raise ValueError("The timer changed while recovery was pending.")
            if choice in ("keep_time", "continue"):
                db.execute("UPDATE work_sessions SET revision=revision+1 WHERE id=?", (session["id"],))
            else:
                cutoff = recorded_time(event["cutoff"], event["cutoff_offset"])
                _finish(db, session, cutoff, recovery_id)
                if choice == "discard_idle_restart":
                    _start(db, session["task_id"], at, recovery_id)
            db.execute(
                "UPDATE timer_recoveries SET choice=?, resolved_at=? WHERE id=?",
                (choice, _instant(at), recovery_id),
            )
            return True
