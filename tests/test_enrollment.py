"""Exercise migration against the real service decisions with an in-memory slot."""

from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from service.library import library_request, validate_library_request
from todo_account import Account
from todo_core import AppConfig, TodoFormatError, TodoStore, format_timestamp
from todo_enrollment import activate_import, join_library, prepare_import, publish_import, review_source
from todo_library import mark_converted_list, open_library
from todo_sync import apply_sync, prepare_sync
from todo_sync_protocol import SyncConflict
from todo_upgrade import promote_upgrade, stage_upgrade


class MemoryService:
    """Stand in for Firestore document I/O, not validation or state transitions."""

    service_url = "https://library.example.test"

    def __init__(self):
        self.slot = None
        self.pages = {}
        self.owner = Mock()
        self.ref = self.owner.collection.return_value.document.return_value
        self.ref.collection.side_effect = {"cancelled": Mock(), "history_pages": Mock()}.__getitem__
        self.cancelled = self.ref.collection("cancelled").document.return_value
        self.cancelled.get.return_value.exists = False
        self.ref.collection("history_pages").document.side_effect = self.page

    def page(self, key):
        ref = Mock(index=int(key))
        snapshot = ref.get.return_value
        snapshot.exists = ref.index in self.pages
        snapshot.get.side_effect = lambda field: self.pages[ref.index][field]
        return ref

    @property
    def history(self):
        """Expose the persisted batches for assertions, not the service response."""
        if "history" in self.slot:
            return json.loads(self.slot["history"])
        payload = b"".join(self.pages[i]["data"] for i in range(self.slot["pages"]))
        return [json.loads(line) for line in payload.splitlines()]

    def sync(self, account, data, *, private):
        assert private
        validate_library_request(data)
        self.ref.get.return_value.exists = self.slot is not None
        self.ref.get.return_value.to_dict.return_value = deepcopy(self.slot)
        return library_request(self, self.owner, data)

    def set(self, ref, data):
        if ref == self.cancelled:
            self.cancelled.get.return_value.exists = True
            return
        if ref == self.ref:
            self.slot = deepcopy(data)
        else:
            self.pages[ref.index] = data

    def create(self, ref, data):
        if self.slot is None:
            self.set(ref, data)
        elif self.slot["manifest"] != data["manifest"]:
            raise SyncConflict("Another installation won.")
        else:
            data.update({k: v for k, v in self.slot.items() if k not in ("history", "cursor", "pages")})

    def delete(self, ref):
        self.slot = None


class EnrollmentTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.todo = self.root / "work.txt"
        self.archive = self.root / "done.txt"
        self.todo.write_text("(AA) Task +work tid:t spent:02:00:00\n", encoding="utf-8")
        self.archive.write_text("x 2026-01-01 Closed tid:a spent:00:30:00\n", encoding="utf-8")
        self.config = AppConfig(last_file=str(self.todo), archive_file=str(self.archive),
                                worked_today_date=datetime.now().date().isoformat(),
                                worked_today_seconds={"tid:t": 90}, openai_api_key="local-only")
        self.account = Account("tester@example.test", "active", "secret-token", "one")
        self.service = MemoryService()
        self.path = self.root / "desktop.sqlite3"
        self.laptop = self.root / "laptop.sqlite3"

    def prepare(self):
        store = TodoStore()
        store.load(self.todo)
        return prepare_import(store, self.path, self.config, self.service, self.account)

    def sync(self, store):
        request = prepare_sync(store, self.service, self.account)
        reply = self.service.sync(self.account, {
            "action": "sync", "library": request.library_id, "batch": request.batch,
        }, private=True)
        return apply_sync(store, request, reply)

    def test_stale_laptop_joins_once_then_receives_only_new_work(self):
        originals = self.todo.read_bytes(), self.archive.read_bytes()
        journal, counts = self.prepare()
        self.assertEqual(counts, {"tasks": 1, "archive": 1, "seconds": 9000})
        published = publish_import(journal, self.service, self.account)
        # Lose the response, close the program and resume the saved attempt.
        retry = json.loads(json.dumps(journal))
        self.assertEqual(publish_import(retry, self.service, self.account), published)
        for hidden in (str(self.root), "secret-token", "local-only", self.account.email):
            self.assertNotIn(hidden, str(self.service.slot))
        self.assertNotIn("secret-token", json.dumps(journal))
        activate_import(retry, published)
        activate_import(retry, published)
        self.assertEqual((self.todo.read_bytes(), self.archive.read_bytes()), originals)
        marker = self.root / "work.txt.migrated.json"
        self.assertEqual(json.loads(marker.read_text())["mode"], "synced")
        self.assertEqual(review_source(self.todo, self.archive, published["manifest"]), "")
        stale = self.root / "stale.txt"
        stale.write_text("Stale tid:t active:2026-01-01-00-00-00\n", encoding="utf-8")
        self.assertIn("differ", review_source(stale, None, published["manifest"]))
        desktop = open_library(self.path)
        desktop.sessions.adjust("t", 60, "One minute", datetime.now().astimezone())
        desktop.reload()
        self.sync(desktop)
        with patch.object(TodoStore, "load", side_effect=AssertionError):
            join_library(self.laptop, published, self.service, self.account)
        laptop = open_library(self.laptop)
        self.assertEqual(laptop.sessions.library_id, desktop.sessions.library_id)
        self.assertEqual(laptop.get_by_id("t").time_spent_seconds, 7260)
        self.assertEqual(laptop.today["t"], 150)
        self.assertEqual([item.time_spent_seconds for item in laptop.archived_items()], [1800])
        self.assertIsNone(laptop.pending)
        self.assertFalse(laptop.running_items())
        laptop.add_from_text("From laptop tid:new")
        laptop.save()
        self.assertEqual(self.sync(laptop), (1, 0))
        self.assertEqual(self.sync(desktop), (0, 1))
        self.assertEqual(self.sync(desktop), (0, 0))
        self.assertEqual(desktop.get_by_id("new").description, "From laptop")
        self.assertEqual(len(self.service.history), 3)

    def test_active_timer_is_recovered_only_by_importer(self):
        close = datetime.now().astimezone().replace(microsecond=0) - timedelta(minutes=1)
        self.todo.write_text(f"Clock tid:t active:{format_timestamp(close - timedelta(minutes=20))}\n")
        self.config.last_closed_at = format_timestamp(close)
        self.config.worked_today_seconds.clear()
        journal, _ = self.prepare()
        slot = publish_import(journal, self.service, self.account)
        desktop = open_library(activate_import(journal, slot))
        laptop = open_library(join_library(self.laptop, slot, self.service, self.account))
        self.assertTrue(laptop.remote_recovery)
        self.assertFalse(laptop.running_items())
        self.assertIsNone(laptop.pending)
        self.assertEqual(laptop.get_by_id("t").time_spent_seconds, 0)
        desktop.sessions.resolve(desktop.pending.id, "stop_at_close", close + timedelta(minutes=1))
        desktop.reload()
        self.sync(desktop)
        self.sync(laptop)
        self.sync(laptop)
        self.assertIsNone(laptop.remote_recovery)
        self.assertEqual(laptop.get_by_id("t").time_spent_seconds, 1200)
        with laptop.sessions.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM work_sessions").fetchone()[0], 1)

    def test_existing_database_with_missing_sources_keeps_history_and_skips_deleted(self):
        now = datetime.now().astimezone()
        stage_upgrade(self.todo, self.path, archive_path=self.archive, as_of=now)
        store = open_library(promote_upgrade(self.path))
        mark_converted_list(self.path)
        self.todo.unlink()
        self.archive.unlink()
        store.add_from_text("Local only tid:hide")
        store.save(start_tid="t", now=now - timedelta(minutes=2))
        store.save(stop=True, now=now)
        store.sessions.adjust("t", -30, "Correction", now)
        store.reload()
        store.delete_item("hide")
        store.update_item("t", description="Later +local", due_date="2028-02-29")
        store.save()
        with patch.object(TodoStore, "load", side_effect=AssertionError):
            journal, _ = prepare_import(store, self.path, self.config, self.service, self.account)
            slot = publish_import(journal, self.service, self.account)
            activate_import(journal, slot)
            laptop = open_library(join_library(self.laptop, slot, self.service, self.account))
        self.assertEqual(laptop.get_by_id("t").time_spent_seconds, 7290)
        self.assertEqual(laptop.get_by_id("t").due_date, "2028-02-29")
        self.assertEqual(laptop.get_by_id("t").description, "Later +local")
        self.assertNotIn("Local only", str(self.service.slot))
        self.assertEqual(len(list(self.root.glob("*_before_sync_*.sqlite3"))), 1)
        self.assertEqual(json.loads((self.root / "work.txt.migrated.json").read_text())["mode"], "synced")

    def test_takeover_is_idempotent_and_quarantines_a_second_offline_decision(self):
        close = datetime.now().astimezone().replace(microsecond=0) - timedelta(minutes=1)
        self.todo.write_text(f"Timer tid:t active:{format_timestamp(close - timedelta(minutes=4))}\n")
        self.config.last_closed_at = format_timestamp(close)
        self.config.worked_today_seconds.clear()
        journal, _ = self.prepare()
        slot = publish_import(journal, self.service, self.account)
        original = open_library(activate_import(journal, slot))
        other = open_library(join_library(self.laptop, slot, self.service, self.account))
        self.assertTrue(other.waiting_for_importer)
        self.assertFalse(original.waiting_for_importer)
        takeover = {"action": "recover", "library": other.sessions.library_id, "session": other.remote_recovery}
        for _ in range(2):
            self.service.sync(self.account, takeover, private=True)
        self.sync(other)
        self.assertFalse(other.waiting_for_importer)
        self.assertEqual(other.get_by_id("t").time_spent_seconds, 240)
        original.sessions.resolve(original.pending.id, "continue", close + timedelta(minutes=2))
        original.reload()
        original.save(stop=True, now=close + timedelta(minutes=3))
        self.sync(original)
        self.assertEqual(original.review_count, 1)
        self.assertEqual(original.get_by_id("t").time_spent_seconds, 240)
        with original.sessions.transaction() as db:
            detail = json.loads(db.execute("SELECT detail FROM sync_review WHERE kind='interval'").fetchone()[0])
            self.assertEqual(detail["local"]["id"], detail["remote"]["id"])
            self.assertEqual(detail["recoveries"][0]["choice"], "continue")
        self.sync(original)
        self.assertFalse(original.sync_pending)
        self.assertEqual(self.sync(other), (0, 0))
        self.assertEqual(other.get_by_id("t").time_spent_seconds, 240)

    def test_changed_text_stops_publication_and_cancel_prevents_late_publish(self):
        journal, _ = self.prepare()
        self.todo.write_text("Changed outside the app\n")
        with self.assertRaisesRegex(TodoFormatError, "Source changed"):
            publish_import(journal, self.service, self.account)
        self.assertEqual(self.service.slot["state"], "preparing")
        self.assertNotIn("history", self.service.slot)
        manifest = journal["manifest"]
        with self.assertRaises(SyncConflict):
            join_library(self.laptop, self.service.slot, self.service, self.account)
        self.service.sync(self.account, {"action": "cancel", "attempt": manifest["attempt"]}, private=True)
        with self.assertRaisesRegex(SyncConflict, "Cancelled"):
            publish_import(journal, self.service, self.account)
        with self.assertRaises(SyncConflict):
            self.service.sync(self.account, {"action": "publish", "attempt": manifest["attempt"],
                "batch": {"operation": manifest["attempt"], "cursor": 0, "changes": []}}, private=True)
        self.assertFalse(self.laptop.exists())
        self.assertFalse((self.root / "work.txt.migrated.json").exists())

    def test_missing_archive_or_conflicted_copy_never_reserves_a_slot(self):
        self.archive.unlink()
        with self.assertRaises(FileNotFoundError):
            self.prepare()
        self.archive.touch()
        (self.root / "work (laptop's conflicted copy 2026-12-01).txt").write_text("Other work")
        with self.assertRaisesRegex(TodoFormatError, "conflicted copy"):
            self.prepare()
        self.assertIsNone(self.service.slot)

    def test_marker_failure_retries_without_reupload_and_unrelated_marker_blocks_join(self):
        journal, _ = self.prepare()
        slot = publish_import(journal, self.service, self.account)
        marker = self.root / "work.txt.migrated.json"
        marker.write_text('{"version": 1, "library_id": "different"}')
        with self.assertRaises(SyncConflict):
            review_source(self.todo, self.archive, slot["manifest"])
        with self.assertRaisesRegex(TodoFormatError, "unrelated"):
            activate_import(journal, slot)
        self.assertTrue(open_library(self.path).private_library)
        marker.unlink()
        activate_import(journal, publish_import(journal, self.service, self.account))
        self.assertEqual(len(self.service.history), 1)
        self.assertEqual(json.loads(marker.read_text())["library_id"], slot["manifest"]["library"])
