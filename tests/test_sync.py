"""Two independent desktop libraries with an in-memory copy of the pilot log."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from todo_account import Account, AccountClient, AccountError
from todo_library import open_library
from todo_sync import apply_sync, prepare_sync
from todo_sync_protocol import SyncConflict, exchange, validate_batch


class ManualSyncTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.desktop = open_library(Path(folder.name) / "desktop.sqlite3", create=True)
        self.laptop = open_library(Path(folder.name) / "laptop.sqlite3", create=True)
        self.client = AccountClient("https://test.example", "public")
        self.owner = Account("owner@example.test", "active", "private-token", "owner")
        self.history = []
        self.now = datetime(2026, 8, 3, 9, tzinfo=timezone.utc)

    def sync(self, store):
        request = prepare_sync(store, self.client, self.owner, connect=True)
        return apply_sync(store, request, exchange(self.history, request.batch))

    def test_two_devices_exchange_tasks_sessions_adjustments_and_archive(self):
        a, b = self.desktop, self.laptop
        self.assertEqual(self.sync(a), (0, 0))
        a.add_from_text("(AA) Test +Project tid:t")
        a.update_item("t", due_date="2028-02-29")
        a.save(start_tid="t", now=self.now)
        with self.assertRaisesRegex(ValueError, "stop the timer"):
            prepare_sync(a, self.client, self.owner)
        end = self.now + timedelta(minutes=20)
        a.save(stop=True, now=end)
        a.sessions.adjust("t", -60, "Correction", end)
        a.reload()
        self.assertTrue(a.sync_pending)
        self.assertEqual(self.sync(a), (3, 0))
        self.assertFalse(a.sync_pending)
        self.assertEqual(self.sync(b), (0, 3))
        item = b.get_by_id("t")
        self.assertEqual((item.priority, item.due_date, item.time_spent_seconds), ("AA", "2028-02-29", 1140))
        with b.sessions.transaction() as db:
            tag, = db.execute("SELECT name, scope FROM tags JOIN task_tags ON tag_id=tags.id")
            self.assertEqual(tuple(tag), ("+Project", "private"))
        b.add_from_text("Other tid:b")
        b.update_item("t", description="Revised +review")
        b.save(start_tid="t", now=end)
        end += timedelta(minutes=10)
        b.save(stop=True, now=end)
        b.sessions.adjust("t", 30, "Extra", end)
        b.reload()
        self.assertEqual(self.sync(b), (4, 0))
        self.assertEqual(self.sync(a), (0, 4))
        for store in (a, b):
            self.assertEqual(store.get_by_id("b").description, "Other")
            self.assertEqual(store.get_by_id("t").description, "Revised +review")
            totals = store.sessions.totals(end)["t"]
            self.assertEqual((totals.total_seconds, totals.today_seconds), (1770, 1770))
            with store.sessions.transaction() as db:
                self.assertEqual(db.execute("SELECT count(DISTINCT device_id) FROM work_sessions").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM time_adjustments").fetchone()[0], 2)
            self.assertEqual(self.sync(store), (0, 0))
        a.toggle_complete("t")
        a.save()
        a.archive_completed()
        self.sync(a)
        self.sync(b)
        self.assertEqual(b.archived_items()[0].time_spent_seconds, 1770)
        self.assertEqual(len(self.history), 3)

    def test_lost_reply_restart_and_later_edits_to_same_row(self):
        a, b = self.desktop, self.laptop
        self.sync(a)
        a.add_from_text("First tid:t")
        a.save(start_tid="t", now=self.now)
        a.save(stop=True, now=self.now + timedelta(hours=1))
        a.sessions.adjust("t", 120, "Test", self.now)
        a.reload()
        original = prepare_sync(a, self.client, self.owner)
        lost = exchange(self.history, original.batch)
        a = open_library(a.path)
        a.update_item("t", description="Later edit")
        a.save()
        self.sync(b)
        b.add_from_text("After receipt tid:b")
        b.save()
        self.sync(b)
        retry = prepare_sync(a, self.client, self.owner)
        self.assertEqual(retry, original)
        self.assertEqual(exchange(self.history, retry.batch), lost)
        self.assertEqual(apply_sync(a, retry, lost), (3, 0))
        self.assertTrue(a.sync_pending)
        self.assertEqual(a.get_by_id("t").description, "Later edit")
        self.assertEqual(self.sync(a), (1, 1))
        self.assertEqual(self.sync(b), (0, 1))
        self.assertEqual(b.get_by_id("t").description, "Later edit")
        self.assertEqual(b.get_by_id("t").time_spent_seconds, 3720)
        self.assertNotIn("private-token", json.dumps(self.history))
        self.assertNotIn(b"private-token", a.path.read_bytes())

    def test_recovered_timer_syncs_only_after_it_is_stopped(self):
        a, b = self.desktop, self.laptop
        self.sync(a)
        a.add_from_text("Recovery tid:t")
        a.save(start_tid="t", now=self.now)
        event = a.sessions.pause(self.now + timedelta(minutes=1))
        a = open_library(a.path)
        with self.assertRaisesRegex(ValueError, "recovery"):
            prepare_sync(a, self.client, self.owner)
        a.sessions.resolve(event, "continue", self.now + timedelta(minutes=2))
        a.reload()
        a.save(stop=True, now=self.now + timedelta(minutes=3))
        self.assertEqual(self.sync(a), (2, 0))
        self.assertEqual(self.sync(b), (0, 2))
        self.assertEqual(b.get_by_id("t").time_spent_seconds, 180)
        self.assertIsNone(b.pending)
        self.assertFalse(b.running_items())
        self.assertNotIn("timer_recoveries", json.dumps(self.history))

    def test_pull_cannot_overwrite_edit_made_during_request(self):
        a, b = self.desktop, self.laptop
        self.sync(a)
        a.add_from_text("Shared test tid:t")
        a.save()
        self.sync(a)
        self.sync(b)
        a.update_item("t", description="On desktop")
        a.save()
        self.sync(a)
        request = prepare_sync(b, self.client, self.owner)
        reply = exchange(self.history, request.batch)
        b.update_item("t", description="On laptop")
        b.save()
        with self.assertRaisesRegex(SyncConflict, "Another edit"):
            apply_sync(b, request, reply)
        self.assertEqual(b.get_by_id("t").description, "On laptop")
        self.assertTrue(b.sync_pending)

    def test_pull_cannot_overlap_new_work_or_apply_to_a_different_list(self):
        a, b = self.desktop, self.laptop
        self.sync(a)
        self.sync(b)
        a.add_from_text("Desktop tid:a")
        a.save(start_tid="a", now=self.now)
        a.save(stop=True, now=self.now + timedelta(minutes=5))
        self.sync(a)
        request = prepare_sync(b, self.client, self.owner)
        reply = exchange(self.history, request.batch)
        with self.assertRaisesRegex(SyncConflict, "another test list"):
            apply_sync(a, request, reply)
        b.add_from_text("Laptop tid:b")
        b.save(start_tid="b", now=self.now + timedelta(minutes=2))
        b.save(stop=True, now=self.now + timedelta(minutes=4))
        with self.assertRaisesRegex(SyncConflict, "overlaps"):
            apply_sync(b, request, reply)
        with self.assertRaisesRegex(SyncConflict, "Overlapping"):
            self.sync(b)
        self.assertEqual(len(self.history), 1)
        self.assertEqual([item.id for item in open_library(b.path).items], ["b"])

    def test_requires_empty_list_and_confirmation_then_binds_owner_and_service(self):
        a, b = self.desktop, self.laptop
        with self.assertRaisesRegex(ValueError, "Confirm"):
            prepare_sync(a, self.client, self.owner)
        b.add_from_text("Private tid:t")
        b.save()
        with self.assertRaisesRegex(ValueError, "New local list"):
            prepare_sync(b, self.client, self.owner, connect=True)
        self.assertFalse(b.sync_connected)
        self.sync(a)
        other = Account(self.owner.email, "active", "other-token", "other")
        with self.assertRaisesRegex(ValueError, "another account"):
            prepare_sync(a, self.client, other, connect=True)
        with self.assertRaisesRegex(ValueError, "another account"):
            prepare_sync(a, AccountClient("https://other.example", "public"), self.owner)
        a.add_from_text("Keep tid:t")
        a.save()
        a.delete_item("t")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Deletion"):
            a.save()
        self.assertEqual(a.get_by_id("t").description, "Keep")

    def test_replay_mismatch_stale_edit_and_duplicate_time_record_are_rejected(self):
        a, b = self.desktop, self.laptop
        self.sync(a)
        a.add_from_text("Start tid:t")
        a.save()
        a.sessions.adjust("t", 60, "Test", self.now)
        self.sync(a)
        self.sync(b)
        changed = deepcopy(self.history[0])
        changed["changes"][0]["row"]["description"] = "Another task"
        with self.assertRaisesRegex(SyncConflict, "reused"):
            exchange(self.history, changed)
        changed.update(operation="a" * 32, cursor=1)
        with self.assertRaisesRegex(SyncConflict, "duplicate"):
            exchange(self.history, changed)
        a.update_item("t", description="One")
        a.save()
        b.update_item("t", description="Two")
        b.save()
        self.sync(a)
        with self.assertRaisesRegex(SyncConflict, "same task"):
            self.sync(b)
        self.assertEqual(len(self.history), 2)
        self.assertTrue(open_library(b.path).sync_pending)
        self.assertEqual(b.get_by_id("t").description, "Two")

    def test_apply_failure_rolls_back_cursor_records_and_acknowledgment(self):
        a, b = self.desktop, self.laptop
        self.sync(a)
        self.sync(b)
        a.add_from_text("One tid:one")
        a.add_from_text("Two tid:two")
        a.save()
        self.sync(a)
        b.add_from_text("Keep tid:keep")
        b.save()
        request = prepare_sync(b, self.client, self.owner)
        response = exchange(self.history, request.batch)
        with self.assertRaisesRegex(SyncConflict, "Missing sync receipt"):
            apply_sync(b, request, {"cursor": 1, "batches": response["batches"][:1]})
        self.assertEqual(prepare_sync(b, self.client, self.owner), request)
        broken = deepcopy(response)
        broken["batches"][0]["changes"][1]["row"]["tid"] = "keep"
        with self.assertRaises(sqlite3.IntegrityError):
            apply_sync(b, request, broken)
        b = open_library(b.path)
        self.assertEqual([item.id for item in b.items], ["keep"])
        self.assertEqual(prepare_sync(b, self.client, self.owner), request)
        self.assertEqual(apply_sync(b, request, response), (1, 2))
        self.assertFalse(b.sync_pending)

    def test_full_history_never_partially_accepts_a_batch_or_blocks_existing_receipts(self):
        a = self.desktop
        self.sync(a)
        a.add_from_text("First tid:t")
        a.save()
        self.sync(a)
        accepted, = self.history
        a.add_from_text("Second tid:s")
        a.save()
        request = prepare_sync(a, self.client, self.owner)
        with patch("todo_sync_protocol.MAX_HISTORY_BYTES", len(json.dumps(self.history))):
            with self.assertRaises(OverflowError):
                exchange(self.history, request.batch)
            self.assertEqual(exchange(self.history, accepted)["cursor"], 1)
        self.assertEqual(self.history, [accepted])
        self.assertEqual(prepare_sync(open_library(a.path), self.client, self.owner), request)

    def test_pilot_rejects_credentials_unrecognized_fields_and_open_intervals(self):
        a = self.desktop
        self.sync(a)
        a.add_from_text("Test tid:t")
        a.save(start_tid="t", now=self.now)
        a.save(stop=True, now=self.now + timedelta(seconds=60))
        batch = prepare_sync(a, self.client, self.owner).batch
        for index, key, value in ((0, "path", "secret"), (0, "tid", "a/b"), (0, "completed", True),
                                  (1, "ended_at", None), (1, "ended_at", 0)):
            invalid = deepcopy(batch)
            invalid["changes"][index]["row"][key] = value
            with self.assertRaises(ValueError):
                validate_batch(invalid)
        for status in (401, 403, 409, 413, 503):
            with patch.object(self.client, "_request", return_value=(status, {"error": "secret"})):
                with self.assertRaises(AccountError) as error:
                    self.client.sync(self.owner, batch)
                self.assertNotIn("secret", str(error.exception))
        self.assertEqual(prepare_sync(a, self.client, self.owner).batch, batch)
