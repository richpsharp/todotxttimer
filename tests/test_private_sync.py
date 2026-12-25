"""Offline changes on independent computers using the actual private service decisions."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_enrollment import MemoryService
from todo_account import Account
from todo_core import AppConfig
from todo_enrollment import activate_import, join_library, prepare_import, publish_import
from todo_library import open_library
from todo_sync import RetrySync, TimerBusy, apply_sync, prepare_sync
from todo_sync_protocol import SyncConflict, exchange, validate_batch
from todo_upgrade import copy_database


class PrivateSyncTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.service = MemoryService()
        self.owner = Account("owner@example.test", "active", "secret", "owner")
        self.start = datetime(2026, 4, 1, 9, tzinfo=timezone.utc)
        store = open_library(self.root / "desktop.sqlite3", create=True)
        store.add_from_text("Common +team tid:task spent:05:00:00")
        store.save()
        journal, _ = prepare_import(store, store.path, AppConfig(), self.service, self.owner)
        self.slot = publish_import(journal, self.service, self.owner)
        self.desktop = open_library(activate_import(journal, self.slot))
        self.laptop = open_library(join_library(self.root / "laptop.sqlite3", self.slot, self.service, self.owner))

    def send(self, store):
        request = prepare_sync(store, self.service, self.owner)
        reply = self.service.sync(self.owner, {
            "action": "sync", "library": request.library_id, "batch": request.batch,
        }, private=True)
        return request, reply

    def sync(self, store):
        for _ in range(3):
            apply_sync(store, *self.send(store))
            if not store.sync_pending:
                return
        self.fail("Changes are still pending after reconciliation.")

    def work(self, store, start, hours):
        store.save(start_tid="task", now=self.start + timedelta(hours=start))
        store.save(stop=True, now=self.start + timedelta(hours=start + hours))

    def check_nine_hours(self, first, second):
        self.work(self.desktop, 0, 1)
        self.desktop.toggle_complete("task", today="2026-04-01")
        self.desktop.save()
        self.work(self.laptop, 24, 3)
        self.laptop.update_item("task", description="Revised +lab")
        self.laptop.save()
        self.sync(first)
        stale, suffix = self.send(second)
        self.assertIn("ancestors", suffix)
        apply_sync(second, stale, suffix)
        self.assertTrue(second.sync_pending)
        sent, lost = self.send(second)
        restarted = open_library(second.path)
        self.assertEqual(self.send(restarted), (sent, lost))
        self.sync(restarted)
        self.sync(first)
        for store in (first, restarted):
            self.sync(store)
            item = store.get_by_id("task")
            self.assertTrue(item.completed)
            self.assertEqual(item.completion_date, "2026-04-01")
            self.assertEqual(item.description, "Revised +lab")
            self.assertEqual(item.time_spent_seconds, 9 * 3600)
            self.assertEqual(store.review_count, 0)
            with store.sessions.transaction() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM work_sessions").fetchone()[0], 2)
        self.assertEqual(len(self.service.history), 3)

    def test_completed_desktop_reconnects_first(self):
        self.check_nine_hours(self.desktop, self.laptop)

    def test_working_laptop_reconnects_first(self):
        self.check_nine_hours(self.laptop, self.desktop)

    def test_split_log_preserves_stale_merge_and_replay_across_many_pages(self):
        initial = self.service.history
        with patch("service.history.PAGE_BYTES", 97):
            self.service.pages.clear()
            self.service.slot["history"] = json.dumps(initial)
            del self.service.slot["pages"], self.service.slot["cursor"]
            self.check_nine_hours(self.desktop, self.laptop)
            self.assertGreater(len(self.service.pages), 3)
            self.assertLessEqual(max(len(page["data"]) for page in self.service.pages.values()), 97)
            self.service.pages.pop(0)
            # No old pages are needed for an idle poll. A new download must fail closed.
            self.assertEqual(self.send(self.desktop)[1]["batches"], [])
            with self.assertRaisesRegex(SyncConflict, "Missing history page"):
                join_library(self.root / "incomplete.sqlite3", self.slot, self.service, self.owner)
            self.assertFalse((self.root / "incomplete.sqlite3").exists())

    def test_merge_uses_current_local_fields_and_latest_service_order(self):
        desktop, laptop = self.desktop, self.laptop
        desktop.update_item("task", priority="A", due_date="2026-05-01", description="Desktop")
        desktop.save()
        laptop.update_item("task", priority="B", due_date="2026-05-02", description="Laptop")
        laptop.save()
        self.sync(desktop)
        stale = self.send(laptop)
        laptop.update_item("task", description="Later laptop edit")
        laptop.save()
        apply_sync(laptop, *stale)
        laptop = open_library(laptop.path)
        self.assertEqual(laptop.review_count, 3)
        with laptop.sessions.transaction() as db:
            details = {kind: json.loads(detail) for kind, detail in db.execute("SELECT kind,detail FROM sync_review")}
            self.assertEqual(details["description"]["local"], "Later laptop edit")
            self.assertEqual(details["description"]["remote"], "Desktop")
            self.assertEqual(details["priority"]["remote"], "A")
        self.sync(laptop)
        self.sync(desktop)
        item = desktop.get_by_id("task")
        self.assertEqual((item.description, item.priority, item.due_date), ("Desktop", "B", "2026-05-02"))
        with laptop.sessions.transaction() as db:
            review = db.execute("SELECT id FROM sync_review WHERE kind='description'").fetchone()[0]
        with self.assertRaises(ValueError):
            laptop.save_sync_review(review, "Reserved tid:bad")
        self.assertEqual(laptop.review_count, 3)
        laptop.save_sync_review(review, "Reviewed +tag\nmerged")
        self.assertEqual(laptop.review_count, 2)
        self.sync(laptop)
        self.sync(desktop)
        self.assertEqual(desktop.get_by_id("task").description, "Reviewed +tag merged")
        with laptop.sessions.transaction() as db:
            self.assertEqual(db.execute("SELECT name FROM tags JOIN task_tags ON tags.id=tag_id").fetchone()[0],
                             "+tag")

    def test_negative_combined_adjustment_preserves_unsent_correction(self):
        for store in (self.desktop, self.laptop):
            store.sessions.adjust("task", -3 * 3600, "Correction", self.start)
            store.reload()
            self.sync(store)
        self.assertEqual(self.laptop.review_count, 1)
        self.assertEqual(self.laptop.get_by_id("task").time_spent_seconds, 7200)
        with self.laptop.sessions.transaction() as db:
            row = db.execute("SELECT detail FROM sync_review WHERE kind='adjustment'").fetchone()
            self.assertEqual(json.loads(row[0])["seconds"], -10800)

    def test_two_corrections_cannot_spend_the_same_daily_credit_twice(self):
        self.work(self.desktop, 0, 1)
        self.sync(self.desktop)
        self.sync(self.laptop)
        at = self.start + timedelta(hours=2)
        for store in (self.desktop, self.laptop):
            store.sessions.adjust("task", -2700, "Shorten", at)
            store.reload()
            self.sync(store)
        self.assertEqual(self.laptop.review_count, 1)
        for store in (self.desktop, self.laptop):
            totals = store.sessions.totals(at)["task"]
            self.assertEqual((totals.total_seconds, totals.today_seconds), (18900, 900))

    def test_overlapping_work_stays_local_for_review_unrelated_edits_sync(self):
        self.work(self.desktop, 0, 2)
        self.work(self.laptop, 1, 2)
        self.laptop.add_from_text("Unrelated tid:other")
        self.laptop.save()
        self.sync(self.desktop)
        self.sync(self.laptop)
        self.sync(self.desktop)
        self.assertEqual(self.desktop.get_by_id("other").description, "Unrelated")
        self.assertEqual(open_library(self.laptop.path).review_count, 1)
        for store in (self.desktop, self.laptop):
            self.assertEqual(store.get_by_id("task").time_spent_seconds, 7 * 3600)
        self.assertNotIn("sync_review", json.dumps(self.service.history))

    def test_deletion_wins_over_late_work_and_new_device_never_resurrects(self):
        desktop, laptop = self.desktop, self.laptop
        desktop.delete_item("task")
        desktop.save()
        self.work(laptop, 1, 2)
        laptop.update_item("task", description="Do not lose me")
        laptop.save()
        self.sync(desktop)
        self.sync(laptop)
        self.assertFalse(laptop.items)
        self.assertEqual(laptop.review_count, 2)
        self.assertNotIn("Do not lose me", json.dumps(self.service.history))
        with laptop.sessions.transaction() as db:
            details = [json.loads(row[0]) for row in db.execute("SELECT detail FROM sync_review")]
            self.assertEqual(details[0]["description"], "Do not lose me")
            self.assertEqual(details[1]["ended_at"] - details[1]["started_at"], 7200)
        third = open_library(join_library(self.root / "third.sqlite3", self.slot, self.service, self.owner))
        self.assertFalse(third.items)
        history = self.service.history
        tombstone = history[-1]
        self.assertEqual(tombstone["changes"][0]["kind"], "tombstones")
        with self.assertRaises(ValueError):
            validate_batch(tombstone)
        with self.assertRaisesRegex(SyncConflict, "deleted"):
            self.service.sync(self.owner, {"action": "sync", "library": desktop.sessions.library_id,
                "batch": {**history[0], "operation": "d"*32, "cursor": len(history)}}, private=True)

    def test_offline_delete_wins_after_work_was_already_accepted(self):
        self.work(self.desktop, 0, 1)
        self.sync(self.desktop)
        self.laptop.delete_item("task")
        self.laptop.save()
        self.sync(self.laptop)
        self.sync(self.desktop)
        self.assertFalse(self.desktop.items)
        self.assertFalse(self.laptop.items)
        self.assertGreater(self.laptop.review_count, 0)

    def test_unsent_time_on_deleted_task_does_not_block_another_tasks_session(self):
        self.work(self.laptop, 0, 2)
        self.laptop.delete_item("task")
        self.laptop.save()
        self.sync(self.laptop)
        self.assertEqual(self.laptop.review_count, 1)
        self.desktop.add_from_text("Other tid:other")
        self.desktop.save(start_tid="other", now=self.start)
        self.desktop.save(stop=True, now=self.start + timedelta(hours=1))
        self.sync(self.desktop)
        self.sync(self.laptop)
        self.assertEqual(self.laptop.get_by_id("other").time_spent_seconds, 3600)

    def test_active_timer_is_never_uploaded_or_silently_invalidated(self):
        self.laptop.save(start_tid="task", now=self.start)
        self.desktop.add_from_text("New tid:new")
        self.desktop.save()
        self.sync(self.desktop)
        self.sync(self.laptop)
        self.assertEqual(len(self.laptop.items), 2)
        self.assertNotIn("work_sessions", json.dumps(self.service.history))
        self.desktop.toggle_complete("task")
        self.desktop.save()
        self.sync(self.desktop)
        with self.assertRaises(TimerBusy):
            self.sync(self.laptop)
        self.assertTrue(self.laptop.running_items())
        self.laptop.save(stop=True, now=self.start + timedelta(hours=1))
        self.sync(self.laptop)
        self.sync(self.desktop)
        self.assertEqual(self.desktop.get_by_id("task").time_spent_seconds, 6 * 3600)
        self.assertTrue(self.desktop.get_by_id("task").completed)

    def test_v5_upgrade_backs_up_and_retains_an_unacknowledged_push(self):
        self.desktop.update_item("task", description="Retry me")
        self.desktop.save()
        request = prepare_sync(self.desktop, self.service, self.owner)
        del request.batch["device"]  # Version 5 never supplied a device on the batch.
        self.laptop.add_from_text("A different task tid:second")
        self.laptop.save()
        self.sync(self.laptop)
        history = self.service.history
        exchange(history, request.batch)  # Simulate acceptance by the version 5 service.
        del self.service.slot["pages"], self.service.slot["cursor"]
        self.service.pages.clear()
        self.service.slot["history"] = json.dumps(history)
        path = self.desktop.path
        with sqlite3.connect(path) as db:
            db.execute("UPDATE sync_pilot SET pending=?", (json.dumps(request.batch),))
            db.executescript("""
                DROP TABLE sync_review;
                ALTER TABLE private_library DROP COLUMN background;
                CREATE TRIGGER pilot_no_deletion BEFORE UPDATE OF deleted ON tasks
                    WHEN NEW.deleted=1 BEGIN SELECT RAISE(ABORT, 'No deletion'); END;
                PRAGMA user_version=5;
            """)
        db.close()
        upgraded = open_library(path)
        self.assertEqual(len(list(self.root.glob("desktop_before_desktop_v6_*.sqlite3"))), 1)
        self.assertFalse(upgraded.background_sync)
        self.assertEqual(prepare_sync(upgraded, self.service, self.owner), request)
        upgraded.update_item("task", description="After the lost reply")
        upgraded.save()
        self.sync(upgraded)
        self.assertEqual(upgraded.get_by_id("second").description, "A different task")
        self.sync(self.laptop)
        self.assertEqual(self.laptop.get_by_id("task").description, "After the lost reply")
        self.assertNotIn("history", self.service.slot)
        self.assertEqual(len(self.service.history), 4)

    def test_restoring_a_private_copy_requires_fresh_background_consent(self):
        with self.desktop.sessions.transaction(write=True) as db:
            db.execute("UPDATE private_library SET background=1")
        restored = copy_database(self.desktop.path, self.root / "restored.sqlite3", restore=True)
        self.assertFalse(open_library(restored).background_sync)
        self.assertTrue(open_library(self.desktop.path).background_sync)

    def test_pull_racing_a_local_edit_retries_without_advancing_cursor(self):
        self.desktop.update_item("task", description="Desktop")
        self.desktop.save()
        self.sync(self.desktop)
        pull = self.send(self.laptop)
        self.laptop.update_item("task", priority="AAA")
        self.laptop.save()
        with self.assertRaises(RetrySync):
            apply_sync(self.laptop, *pull)
        self.assertEqual(self.laptop.get_by_id("task").description, "Common +team")
        self.sync(self.laptop)
        self.sync(self.desktop)
        for store in (self.desktop, self.laptop):
            self.assertEqual(store.get_by_id("task").priority, "AAA")
            self.assertEqual(store.get_by_id("task").description, "Desktop")
