"""Exercise three disposable replicas with reproducible edits and partial delivery.

Run from the checkout: python -B -m tests.simulate_folder_sync --seed 181 --runs 6
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import shutil
from tempfile import TemporaryDirectory
from unittest.mock import patch

from todo_library import mark_converted_list, open_library
from todo_sessions import TaskTime
from todo_sync import exchange, find_backup, join_list
from todo_upgrade import promote_upgrade, stage_upgrade


def simulate(seed: int, steps: int) -> Counter:
    """Run one history with missing, delayed, reordered and repeated deliveries.

    Args:
        seed: Random seed for edit, device and delivery choices.
        steps: Number of edits, each one simulated minute apart on the same day.

    Returns:
        Counts of operations and delivery events in the history.

    Raises:
        AssertionError: A replica diverged or failed an accounting or integrity check.
    """
    rng = random.Random(seed)
    counts = Counter()
    start = datetime(2026, 3, 1, 6, tzinfo=timezone.utc)
    # The independent ledger counts actions once, regardless of when any
    # replica learns of them. Keep ample historical credit for offline debits.
    ledger = {f"t{i}": TaskTime(86400, 0) for i in range(10)}
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        folders = [root / name for name in ("desktop", "laptop", "third")]
        folders[0].mkdir()
        todo = folders[0] / "todo.txt"
        todo.write_text("".join(f"Plan {tid} tid:{tid} spent:86400s\n" for tid in ledger),
                        encoding="utf-8")
        original = todo.read_bytes()
        database = root / "original.sqlite3"
        stage_upgrade(todo, database, as_of=start)
        promote_upgrade(database)
        first = open_library(database)
        mark_converted_list(database)
        first.back_up_changes(datetime.now(), initial=True)
        replicas = [first]
        for folder in folders[1:]:
            shutil.copytree(folders[0], folder)
            local = root / (folder.name + ".sqlite3")
            source = folder / todo.name
            join_list(source, find_backup(source), local, "")
            replicas.append(open_library(local))

        # Track creation order separately from random UUIDs and file hashes.
        identities = []
        for store in replicas:
            with store.sessions.transaction() as db:
                identities.append(db.execute("SELECT device_id FROM local_identity").fetchone()[0])
        assert len(set(identities)) == 3
        library = first.sessions.library_id
        paths = [folder / "todo.txt.sync" / library for folder in folders]
        files = []

        def deliver(index, batch):
            """Copy only the selected shared files and run the normal import path."""
            store = replicas[index]
            for path in batch:
                target = paths[index] / path.name
                if target.exists():
                    counts["duplicate"] += 1
                else:
                    shutil.copyfile(path, target)
            incoming = exchange(store.path, library, store.backup_journal)
            if incoming:
                # Shuffle using source operation order rather than random hash names.
                batch = sorted(incoming, key=lambda key: recorded_order[key])
                rng.shuffle(batch)
                counts["waiting_scans"] += bool(store.receive_changes({key: incoming[key] for key in batch}))
            counts["scans"] += 1

        recorded_order = {}
        for store in replicas:
            exchange(store.path, library, store.backup_journal)
        for step in range(steps):
            index = step if step < 3 else rng.randrange(3)
            store = replicas[index]
            now = start + timedelta(minutes=step)
            if step == 3:
                for peer in range(3):
                    deliver(peer, files)
                    assert len(replicas[peer].conflicts["t0"]) == 3, (seed, peer)
            elif step > 3 and rng.random() < 0.35:
                deliver(index, rng.sample(files, rng.randint(1, len(files))))
            if rng.random() < 0.08:
                store = replicas[index] = open_library(store.path)
                counts["restart"] += 1
            active = sorted(item.id for item in store.items if not item.completed)
            review = sorted(store.conflicts)
            choices = ["add", "add"]
            if active:
                choices.extend(["timer", "timer", "timer", "adjust", "adjust",
                                "edit", "edit", "priority", "due", "complete", "delete"])
            if review:
                choices.extend(["review", "review"])
            if any(item.completed for item in store.items):
                choices.extend(["archive", "reopen"])
            action = rng.choice(choices)
            tid = rng.choice(active) if active else ""
            if step < 3:
                action, tid = "edit", "t0"
            if action == "edit" and tid in review:
                action = "review"
            counts[action] += 1
            delta = 0
            with patch("todo_sync.time.time_ns", return_value=int(now.timestamp()) * 10**9):
                if action == "add":
                    tid = f"new{step}"
                    store.add_from_text(f"Added {step} +work tid:{tid}")
                    store.save()
                    ledger[tid] = TaskTime(0, 0)
                elif action == "timer":
                    delta = rng.randint(1, 50)
                    store.save(start_tid=tid, now=now)
                    store.save(stop=True, now=now + timedelta(seconds=delta))
                elif action == "adjust":
                    delta = rng.randint(10, 180)
                    credit = store.sessions.totals(now)[tid].today_seconds
                    if tid.startswith("t") and credit and rng.choice([True, False]):
                        delta = -min(credit, delta)
                        counts["debit"] += 1
                    store.sessions.adjust(tid, delta, "Simulation", now)
                    store.reload()
                elif action == "archive":
                    store.archive_completed()
                elif action == "review":
                    store.resolve_description(rng.choice(review), f"Reviewed {step} +team")
                else:
                    if action == "edit":
                        store.update_item(tid, description=f"Edit {step} +project{index}")
                    elif action == "priority":
                        store.update_item(tid, priority=rng.choice(["A", "AA", "B", "C"]))
                    elif action == "due":
                        store.update_item(tid, due_date=f"2026-03-{rng.randint(1, 28):02d}")
                    elif action == "delete":
                        store.delete_item(tid)
                    else:
                        if action == "reopen":
                            tid = rng.choice(sorted(item.id for item in store.items if item.completed))
                        store.toggle_complete(tid, now.date().isoformat())
                    store.save()
            if delta:
                previous = ledger[tid]
                ledger[tid] = TaskTime(previous.total_seconds + delta, max(0, previous.today_seconds + delta))
            exchange(store.path, library, store.backup_journal, send_only=True)
            with store.sessions.transaction() as db:
                latest = db.execute("SELECT id FROM folder_log WHERE device=? ORDER BY sequence DESC LIMIT 1",
                                    (identities[index],)).fetchone()
            if latest:
                path = paths[index] / (latest[0] + ".json")
                if latest[0] not in recorded_order:
                    recorded_order[latest[0]] = step
                    files.append(path)

        expected = None
        for index, store in enumerate(replicas):
            rng.shuffle(files)
            deliver(index, files)
            revision = store.sessions.revision
            deliver(index, files)
            assert store.sessions.revision == revision, (seed, "duplicate replay", index)
            reopened = open_library(store.path)
            assert (folders[index] / todo.name).read_bytes() == original
            actual = reopened.sessions.totals(now + timedelta(minutes=1))
            for tid in ledger.keys() | actual.keys():
                assert actual[tid] == ledger[tid], (seed, index, tid, actual[tid], ledger[tid])
            with reopened.sessions.transaction() as db:
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert db.execute("PRAGMA foreign_key_check").fetchone() is None
                assert db.execute("SELECT COUNT(*) FROM folder_log").fetchone()[0] == len(files)
                tasks = [tuple(row) for row in db.execute(
                    """SELECT tid,description,priority,completed,completion_date,creation_date,
                              due_date,archived,deleted,last_worked_at FROM tasks ORDER BY tid"""
                )]
            state = tasks, reopened.conflicts
            if expected is None:
                expected = state
            assert state == expected, (seed, index, "task or conflict divergence")
        counts["changes"] = len(files)
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=181)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--steps", type=int, default=200)
    args = parser.parse_args()
    if not 4 <= args.steps <= 1000 or args.runs < 1:
        parser.error("Use 4-1000 steps and at least one run.")
    total = Counter()
    for seed in range(args.seed, args.seed + args.runs):
        print(f"Running seed {seed}, {args.steps} steps", flush=True)
        result = simulate(seed, args.steps)
        total.update(result)
        print("PASS", seed, dict(result), flush=True)
    print("TOTAL", dict(total))
