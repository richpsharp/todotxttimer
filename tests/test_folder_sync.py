"""Two independent desktop databases, with only shared files in transit."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from todo_core import TodoFormatError
from todo_library import mark_converted_list, open_library
from todo_sessions import TaskTime
from todo_sync import exchange, find_backup, join_list
from todo_upgrade import check_import_source, copy_database, promote_upgrade, stage_upgrade


class FolderSyncTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.first = self.root / "desktop"
        self.second = self.root / "laptop"
        self.first.mkdir()
        self.source = self.first / "todo.txt"
        self.source.write_text("Design +work tid:a\nOther tid:b spent:900s\n", encoding="utf-8")
        self.now = datetime(2026, 3, 1, 8, tzinfo=timezone.utc)
        database = self.root / "A.sqlite3"
        stage_upgrade(self.source, database, as_of=self.now)
        promote_upgrade(database)
        self.a = open_library(database)
        mark_converted_list(database)
        self.initial = self.a.back_up_changes(datetime.now(), initial=True)
        self.b = self.join(self.second)

    def join(self, folder):
        shutil.copytree(self.first, folder)
        todo = folder / "todo.txt"
        local = self.root / (folder.name + ".sqlite3")
        join_list(todo, find_backup(todo), local, "")
        return open_library(local)

    def send(self, source, recipient):
        shared = self.first if source is self.a else self.second
        other = self.second if source is self.a else self.first
        exchange(source.path, source.sessions.library_id, source.backup_journal, send_only=True)
        shutil.copytree(shared, other, dirs_exist_ok=True)
        incoming = exchange(recipient.path, recipient.sessions.library_id, recipient.backup_journal)
        if incoming:
            self.assertEqual(recipient.receive_changes(incoming), 0)
        return incoming

    def test_concurrent_work_and_completion_across_restarts(self):
        for store, start, hours in ((self.a, self.now, 1), (self.b, self.now + timedelta(days=1), 3)):
            store.sessions.start("a", start)
            store.sessions.stop(start + timedelta(hours=hours))
            store.reload()
        self.a.toggle_complete("a", "2026-03-01")
        self.a.save()
        self.b.update_item("a", description="Edited +design", due_date="2026-03-31")
        self.b.save()
        self.a = open_library(self.a.path)
        self.b = open_library(self.b.path)
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        self.assertFalse(self.send(self.a, self.b))
        for store in (self.a, self.b):
            task = store.get_by_id("a")
            self.assertTrue(task.completed)
            self.assertEqual(task.time_spent_seconds, 14400)
            self.assertEqual(task.due_date, "2026-03-31")
            self.assertEqual(task.description, "Edited +design")
            self.assertEqual(store.sessions.totals(self.now + timedelta(days=1, hours=5))["a"].today_seconds, 10800)
            with store.sessions.transaction() as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertIsNone(db.execute("PRAGMA foreign_key_check").fetchone())
                self.assertEqual(db.execute("SELECT COUNT(DISTINCT device_id) FROM work_sessions").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT name FROM tags JOIN task_tags ON tags.id=tag_id").fetchone()[0],
                                 "+design")

    def test_late_join_and_bidirectional_adjustments_are_counted_once(self):
        self.a.sessions.adjust("b", 600, "First", self.now)
        self.a.back_up_changes(datetime.now(), final=True)
        self.b = self.join(self.root / "late")
        self.second = self.root / "late"
        self.assertEqual(self.b.get_by_id("b").time_spent_seconds, 1500)
        self.b.sessions.adjust("b", 180, "Offline", self.now)
        self.a.sessions.adjust("b", 120, "Offline", self.now)
        self.send(self.b, self.a)
        self.send(self.a, self.b)
        self.assertFalse(self.send(self.b, self.a))
        for store in self.a, self.b:
            self.assertEqual(store.get_by_id("b").time_spent_seconds, 1800)
        self.assertEqual(self.b.back_up_changes(datetime.now(), final=True).parent, self.second)

    def test_out_of_order_duplicate_and_missing_files(self):
        self.a.add_from_text("New tid:new")
        self.a.save()
        self.a.sessions.adjust("new", 42, "Added", self.now)
        with self.a.sessions.transaction() as db:
            first, last = db.execute("SELECT id,body FROM folder_log ORDER BY sequence").fetchall()
        revision = self.b.sessions.revision
        self.assertEqual(self.b.receive_changes(dict([last])), 1)
        self.assertEqual(self.b.sessions.revision, revision)
        self.assertEqual(len(self.b.items), 2)
        self.assertEqual(self.b.receive_changes(dict([last, first])), 0)
        self.b.receive_changes(dict([last]))
        self.assertEqual(self.b.get_by_id("new").time_spent_seconds, 42)
        self.assertFalse(self.send(self.b, self.a))
        published = list(self.first.rglob("*.sync/*/*.json"))
        self.assertEqual(len(published), 2)
        published[0].unlink()
        self.send(self.a, self.b)
        self.assertTrue(published[0].exists())

    def test_conflicting_descriptions_are_retained_until_review(self):
        for store, description in ((self.a, "A +one"), (self.b, "B +two")):
            store.update_item("a", description=description)
            store.save()
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        self.assertEqual(self.a.conflicts, self.b.conflicts)
        key, = self.a.conflicts
        self.assertCountEqual(self.a.conflicts[key], ["A +one", "B +two"])
        self.b = open_library(self.b.path)
        self.b.resolve_description(key, "Combined +team")
        self.send(self.b, self.a)
        self.assertFalse(self.a.conflicts)
        self.assertEqual(self.a.get_by_id("a").description, "Combined +team")

    def test_unreviewed_description_cannot_be_replaced_by_a_note_or_edit(self):
        for store, text in ((self.a, "Desktop draft"), (self.b, "Laptop draft")):
            store.update_item("a", description=text)
            store.save()
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        versions = self.a.conflicts.copy()
        self.assertTrue(versions)
        current = self.a.get_by_id("a").description
        for text in (current + " note created at [2026-03-01 13:45:00]: Call", "Overwrite"):
            self.a.update_item("a", description=text)
            with self.assertRaisesRegex(TodoFormatError, "Review"):
                self.a.save()
            self.assertEqual(self.a.get_by_id("a").description, current)
            self.assertFalse(self.send(self.a, self.b))
        self.a.update_item("a", priority="AA")
        self.a.save()
        self.a.update_item("b", description="Other task note")
        self.a.save()
        self.send(self.a, self.b)
        for store in (self.a, self.b):
            self.assertEqual(open_library(store.path).conflicts, versions)
            self.assertEqual(store.get_by_id("a").priority, "AA")
            self.assertEqual(store.get_by_id("b").description, "Other task note")

    def test_deletion_wins_and_archive_preserves_time(self):
        self.a.delete_item("b")
        self.a.toggle_complete("a")
        self.a.save()
        self.a.archive_completed()
        self.b.sessions.adjust("a", 300, "Extra", self.now)
        self.b.update_item("b", description="Edited")
        self.b.save()
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        for store in self.a, self.b:
            self.assertEqual(store.items, [])
            self.assertEqual(store.archived_items()[0].time_spent_seconds, 300)

    def test_join_does_not_take_a_live_timer_or_recover_it_twice(self):
        self.a.sessions.start("a", self.now)
        self.a.sessions.pause(self.now + timedelta(minutes=7))
        self.a.back_up_changes(datetime.now(), final=True)
        self.second = self.root / "active"
        self.b = self.join(self.second)
        self.assertIsNone(self.b.pending)
        self.assertFalse(self.b.running_items())
        self.a.sessions.resolve(self.a.sessions.pending_recovery().id, "stop_at_close",
                                self.now + timedelta(days=1))
        self.send(self.a, self.b)
        self.assertEqual(self.b.get_by_id("a").time_spent_seconds, 420)

    def test_remote_deletion_waits_for_local_stop(self):
        self.b.save(start_tid="b", now=self.now)
        self.a.delete_item("b")
        self.a.save()
        with self.assertRaisesRegex(TodoFormatError, "running timer"):
            self.send(self.a, self.b)
        self.assertTrue(self.b.running_items())
        self.b.save(stop=True, now=self.now + timedelta(minutes=2))
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        self.assertEqual(self.a.sessions.totals(self.now)["b"].total_seconds, 1020)

    def test_wrong_library_and_corrupt_changes_rollback(self):
        self.a.sessions.adjust("a", 60, "One", self.now)
        self.a.sessions.adjust("a", 120, "Two", self.now)
        with self.a.sessions.transaction() as db:
            first, second = db.execute("SELECT id,body FROM folder_log ORDER BY sequence").fetchall()
        wrong = json.dumps(dict(json.loads(second[1]), library="other"))
        for key, body in ((second[0], first[1]), (hashlib.sha256(wrong.encode()).hexdigest(), wrong)):
            with self.assertRaises(TodoFormatError):
                self.b.receive_changes(dict([first, (key, body)]))
            self.assertEqual(self.b.sessions.totals(self.now)["a"].total_seconds, 0)
        self.send(self.a, self.b)
        self.assertEqual(self.b.get_by_id("a").time_spent_seconds, 180)

    def test_failure_in_local_recording_rolls_back_both_writes(self):
        with patch("todo_sync._remember", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertRaises(sqlite3.OperationalError):
            self.a.sessions.adjust("a", 60, "No space", self.now)
        self.assertEqual(self.a.sessions.totals(self.now)["a"].total_seconds, 0)
        self.assertFalse(self.send(self.a, self.b))

    def test_outage_keeps_unsent_changes_durable(self):
        hidden = self.root / "unavailable"
        self.first.rename(hidden)
        self.a.sessions.adjust("a", 300, "Offline", self.now)
        with self.assertRaises(TodoFormatError):
            exchange(self.a.path, self.a.sessions.library_id, self.a.backup_journal)
        self.assertFalse(self.first.exists())
        self.a = open_library(self.a.path)
        hidden.rename(self.first)
        self.send(self.a, self.b)
        self.assertEqual(self.b.get_by_id("a").time_spent_seconds, 300)

    def test_backup_before_marker_prevents_second_import(self):
        (self.first / "todo.txt.migrated.json").unlink()
        with self.assertRaisesRegex(TodoFormatError, "already exist"):
            check_import_source(self.source)

    def test_replaced_backup_is_not_activated(self):
        backup = find_backup(self.source)
        backup.path.write_bytes(b"damaged")
        with self.assertRaises(TodoFormatError):
            join_list(self.source, backup, self.root / "new.sqlite3", "")
        self.assertFalse((self.root / "new.sqlite3").exists())

    def test_standalone_recovery_is_not_a_sync_source(self):
        local = copy_database(self.initial, self.root / "recovered.sqlite3", restore=True)
        recovered = open_library(local, desktop=True)
        recovered.sessions.adjust("b", 3600, "Private", self.now)
        detached = copy_database(local, self.first / "todo_backup_detached.sqlite3")
        with self.assertRaisesRegex(TodoFormatError, "folder sync enabled"):
            find_backup(self.source, detached)
        self.assertEqual(find_backup(self.source).path, self.initial)

    def test_existing_v4_baseline_gets_a_new_snapshot_even_without_an_edit(self):
        # Reproduce the previous release's v4 database and matching backup receipt.
        with closing(sqlite3.connect(self.a.path)) as db, db:
            db.execute("DROP TABLE folder_fields")
            db.execute("DROP TABLE folder_log")
            db.execute("UPDATE tasks SET opening_seconds=3600 WHERE tid='b'")
        self.initial.unlink()
        previous = copy_database(self.a.path, self.first / "todo_backup_previous.sqlite3")
        with self.assertRaises(TodoFormatError):
            find_backup(self.source)
        self.a = open_library(self.a.path)
        current = self.a.back_up_changes(datetime.now())
        self.assertNotEqual(previous, current)
        self.assertEqual(find_backup(self.source).path, current)
        laptop = self.join(self.root / "new_device")
        self.assertEqual(laptop.get_by_id("b").time_spent_seconds, 3600)
        self.assertIsNone(open_library(self.a.path).back_up_changes(datetime.now()))

    def test_corrupt_or_unrelated_newest_backup_is_skipped(self):
        unrelated = self.first / "todo_backup_other.sqlite3"
        open_library(unrelated, create=True)
        broken = self.first / "todo_backup_latest.sqlite3"
        broken.write_bytes(b"incomplete")
        self.assertEqual(find_backup(self.source).path, self.initial)
        with self.assertRaisesRegex(TodoFormatError, "different list"):
            find_backup(self.source, unrelated)
        self.assertEqual(broken.read_bytes(), b"incomplete")

    def test_overdraw_stops_replay_until_correction_arrives(self):
        for store in (self.a, self.b):
            store.sessions.adjust("b", -600, "Correction", self.now)
        with self.assertRaisesRegex(TodoFormatError, "negative"):
            self.send(self.a, self.b)
        self.assertEqual(self.b.sessions.totals(self.now)["b"].total_seconds, 300)
        self.a.sessions.adjust("b", 600, "Undo", self.now)
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        for store in (self.a, self.b):
            self.assertEqual(store.get_by_id("b").time_spent_seconds, 300)

    def test_concurrent_daily_debits_use_earlier_time_without_a_future_deficit(self):
        self.a.sessions.start("b", self.now)
        self.a.sessions.stop(self.now + timedelta(minutes=10))
        self.send(self.a, self.b)
        debit = self.now + timedelta(minutes=15)
        for store in self.a, self.b:
            store.sessions.adjust("b", -420, "Subtract seven minutes", debit)
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        for store in self.a, self.b:
            self.assertEqual(store.sessions.totals(debit)["b"], TaskTime(660, 0))
            with store.sessions.transaction() as db:
                adjustments = db.execute("SELECT seconds,day_seconds FROM time_adjustments")
                self.assertEqual([tuple(row) for row in adjustments], [(-420, -420)] * 2)

        start = debit + timedelta(minutes=1)
        stop = start + timedelta(minutes=1)
        self.a.sessions.start("b", start)
        self.assertEqual(self.a.sessions.totals(stop)["b"], TaskTime(720, 60))
        self.a.sessions.stop(stop)
        self.b.sessions.adjust("b", 120, "New work", stop)
        self.send(self.b, self.a)
        self.send(self.a, self.b)
        for store in self.a, self.b:
            reopened = open_library(store.path)
            self.assertEqual(reopened.sessions.totals(stop)["b"], TaskTime(840, 180))
            tomorrow = stop + timedelta(days=1)
            self.assertEqual(reopened.sessions.totals(tomorrow)["b"], TaskTime(840, 0))

    def test_late_daily_debit_does_not_consume_newer_work(self):
        self.a.sessions.adjust("b", 600, "Shared ten minutes", self.now)
        self.send(self.a, self.b)
        debit = self.now + timedelta(minutes=2)
        for store in self.a, self.b:
            store.sessions.adjust("b", -420, "Subtract seven minutes", debit)
        later = debit + timedelta(minutes=2)
        self.a.sessions.adjust("b", 60, "After the subtraction", later)
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        for store in self.a, self.b:
            self.assertEqual(store.sessions.totals(later)["b"], TaskTime(720, 60))

    def test_debit_during_overlapping_sessions_uses_only_elapsed_work(self):
        self.a.sessions.adjust("b", 300, "Shared five minutes", self.now)
        self.send(self.a, self.b)
        start = self.now + timedelta(minutes=1)
        debit = start + timedelta(minutes=1)
        stop = debit + timedelta(minutes=2)
        for store in self.a, self.b:
            store.sessions.start("b", start)
            store.sessions.adjust("b", -300, "Overlapping correction", debit)
            store.sessions.stop(stop)
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        for store in self.a, self.b:
            # At debit: 5 shared + 2 elapsed - 10 = 3 minutes from prior work.
            # The remaining two minutes on each timer are all new work.
            self.assertEqual(store.sessions.totals(stop)["b"], TaskTime(960, 240))

    def test_priority_converges_and_later_observed_edit_beats_clock_skew(self):
        for store, priority, clock in ((self.a, "AA", 42), (self.b, "C", 15)):
            store.update_item("a", priority=priority)
            with patch("todo_sync.time.time_ns", return_value=clock):
                store.save()
        self.send(self.a, self.b)
        self.send(self.b, self.a)
        self.assertEqual(self.b.get_by_id("a").priority, "AA")
        self.b.update_item("a", priority="AAAA")
        with patch("todo_sync.time.time_ns", return_value=20):
            self.b.save()
        self.send(self.b, self.a)
        self.assertEqual(self.a.get_by_id("a").priority, "AAAA")

    def test_conflicting_marker_keeps_history_local(self):
        self.a.sessions.adjust("a", 300, "Extra", self.now)
        (self.first / "todo.txt.migrated (Laptop's conflicted copy).json").touch()
        with self.assertRaisesRegex(TodoFormatError, "Conflicting"):
            exchange(self.a.path, self.a.sessions.library_id, self.a.backup_journal)
        self.assertFalse(list(self.first.glob("*.sync")))
        self.assertEqual(self.a.sessions.totals(self.now)["a"].total_seconds, 300)

    def test_timers_overlap_on_different_devices_without_blocking_switch(self):
        self.a.sessions.start("a", self.now)
        self.b.sessions.start("a", self.now)
        self.b.sessions.stop(self.now + timedelta(minutes=10))
        self.send(self.b, self.a)
        self.a.sessions.start("b", self.now + timedelta(minutes=12), transfer_seconds=300)
        self.a.sessions.stop(self.now + timedelta(minutes=14))
        self.send(self.a, self.b)
        self.assertEqual(self.b.get_by_id("a").time_spent_seconds, 17 * 60)
        self.assertEqual(self.b.get_by_id("b").time_spent_seconds, 900 + 7 * 60)

    def test_unchanged_review_choice_sends_resolution_to_other_device(self):
        for store, text in ((self.a, "One"), (self.b, "Two")):
            store.update_item("a", description=text)
            store.save()
        self.send(self.a, self.b)
        key, = self.b.conflicts
        self.b.resolve_description(key, self.b.get_by_id("a").description)
        self.send(self.b, self.a)
        self.assertFalse(self.a.conflicts)
        self.assertEqual(self.a.get_by_id("a").description, self.b.get_by_id("a").description)
