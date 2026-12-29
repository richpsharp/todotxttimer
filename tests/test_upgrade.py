"""Interrupt local upgrades and recover disposable SQLite libraries."""

from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from todo_core import AppConfig, MigrationMarkerError, TodoFormatError
from todo_sessions import SessionStore, TaskTime
from todo_sqlite import import_files
import todo_upgrade
from todo_upgrade import copy_database, promote_upgrade, stage_upgrade


class UpgradeTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.todo = self.folder / "work.txt"
        self.archive = self.folder / "old.txt"
        self.database = self.folder / "local" / "library #1.sqlite3"
        self.journal = self.database.with_name(self.database.name + ".upgrade")
        self.backup = self.folder / "snapshot.sqlite3"
        self.now = datetime.fromisoformat("2026-05-02T10:00:00-07:00")
        self.config = AppConfig(
            worked_today_date="2026-05-02", worked_today_seconds={"tid:a": 1900},
            last_closed_at="2026-05-02-09-30-00", openai_api_key="not-for-backups",
        )
        self.todo.write_bytes(b"(AA) Work +team tid:a spent:300s active:2026-05-02-09-00-00\r\n"
                              b"\r\nNo ID\r\nNo ID\r\n")
        self.archive.write_bytes(b"x 2026-05-01 Finished tid:b spent:20s\n")

    def stage(self):
        return stage_upgrade(self.todo, self.database, as_of=self.now,
                             archive_path=self.archive, config=self.config)

    def test_stage_preserves_original_bytes_and_only_selected_settings(self):
        before = self.todo.read_bytes(), self.archive.read_bytes()
        staged = self.stage()
        self.assertFalse(self.database.exists())
        self.assertEqual(before, (self.todo.read_bytes(), self.archive.read_bytes()))
        self.assertEqual(next(self.journal.glob("todo_*.txt")).read_bytes(), before[0])
        self.assertEqual(next(self.journal.glob("archive_*.txt")).read_bytes(), before[1])
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        for path in self.journal.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"not-for-backups", path.read_bytes())
        store = SessionStore(staged)
        event = store.pending_recovery()
        self.assertEqual((event.tid, event.kind), ("a", "close"))
        self.assertEqual(store.totals(self.now)["a"], TaskTime(2100, 1900))
        self.assertEqual(store.totals(self.now)["b"], TaskTime(20, 0))
        self.assertEqual(len(store.totals(self.now)), 4)
        self.assertEqual(self.stage(), staged)
        self.assertEqual(store.pending_recovery(), event)

    def test_interrupted_snapshot_and_stage_resume_at_last_complete_checkpoint(self):
        with patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.stage()
        self.assertFalse(self.journal.exists())
        with patch("todo_upgrade.import_files", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.stage()
        manifest = (self.journal / "manifest.json").read_bytes()
        self.assertFalse((self.journal / "ready").exists())
        ids = []

        def interrupt_verification(db, *args):
            ids.extend(db.execute("SELECT id, tid FROM tasks ORDER BY archived, line_number"))
            raise InterruptedError

        with patch("todo_upgrade._verify_import", side_effect=interrupt_verification):
            with self.assertRaises(InterruptedError):
                self.stage()
        self.assertFalse(self.database.exists())
        self.assertEqual((self.journal / "manifest.json").read_bytes(), manifest)
        staged = self.stage()
        with closing(sqlite3.connect(staged)) as db:
            rows = db.execute("SELECT id, tid FROM tasks ORDER BY archived, line_number")
            self.assertEqual(rows.fetchall(), ids)
            self.assertNotEqual(ids[1], ids[2])
        with patch("todo_upgrade.import_files", side_effect=AssertionError):
            self.assertEqual(self.stage(), staged)
            with patch("todo_upgrade._publish", side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    promote_upgrade(self.database)
            self.assertFalse(self.database.exists())
            self.assertTrue(staged.is_file())
            promote_upgrade(self.database)
        self.assertTrue((self.journal / "promoted.json").is_file())

    def test_interruption_after_promotion_does_not_reimport_or_replay_a_timer(self):
        staged = self.stage()
        original = SessionStore(staged)
        event = original.pending_recovery()
        ids = set(original.totals(self.now))
        publish = todo_upgrade._publish

        def interrupt(source, destination):
            publish(source, destination)
            raise InterruptedError("after promotion")

        with patch("todo_upgrade._publish", side_effect=interrupt):
            with self.assertRaisesRegex(InterruptedError, "after promotion"):
                promote_upgrade(self.database)
        self.assertFalse((self.journal / "promoted.json").exists())
        store = SessionStore(self.database)
        self.assertEqual(store.pending_recovery(), event)
        self.assertTrue(store.resolve(event.id, "stop_at_close", self.now))
        store.adjust("a", 10, "new work", self.now)
        self.todo.write_text("A newer unrelated list\n", encoding="utf-8")
        with patch("todo_upgrade.import_files", side_effect=AssertionError):
            self.assertEqual(promote_upgrade(self.database), self.database)
            self.assertEqual(promote_upgrade(self.database), self.database)
        self.assertEqual(set(store.totals(self.now)), ids)
        self.assertEqual(store.totals(self.now)["a"], TaskTime(2110, 1910))
        self.assertIsNone(store.pending_recovery())
        self.assertFalse(store.resolve(event.id, "stop_at_close", self.now))

    def test_different_settings_and_absent_or_empty_archive_are_distinct(self):
        stage_upgrade(self.todo, self.database, as_of=self.now)
        self.archive.write_bytes(b"")
        with self.assertRaisesRegex(TodoFormatError, "different upgrade"):
            stage_upgrade(self.todo, self.database, as_of=self.now, archive_path=self.archive)
        with self.assertRaisesRegex(TodoFormatError, "different upgrade"):
            stage_upgrade(self.todo, self.database, as_of=self.now, config=self.config)
        self.assertIsNone(json.loads((self.journal / "manifest.json").read_bytes())["sources"]["archive"])
        promote_upgrade(self.database)
        self.assertEqual(len(SessionStore(self.database).totals(self.now)), 3)

    def test_changes_to_either_source_or_snapshot_block_promotion(self):
        self.stage()
        for path in (self.todo, self.archive, *self.journal.glob("*.txt")):
            with self.subTest(path=path):
                before = path.read_bytes()
                path.write_bytes(before + b"New work\n")
                with self.assertRaises(TodoFormatError):
                    promote_upgrade(self.database)
                self.assertFalse(self.database.exists())
                self.assertTrue(path.read_bytes().endswith(b"New work\n"))
                path.write_bytes(before)
        for path in (self.todo, self.archive):
            marker = path.with_name(path.name + ".migrated.json")
            marker.touch()
            with self.assertRaises(MigrationMarkerError):
                promote_upgrade(self.database)
            self.assertFalse(self.database.exists())
            marker.unlink()
        self.archive.unlink()
        with self.assertRaises(FileNotFoundError):
            promote_upgrade(self.database)
        self.assertFalse(self.archive.exists())

    def test_tampered_stage_and_mismatched_journal_cannot_be_published(self):
        staged = self.stage()
        manifest = self.journal / "manifest.json"
        data = manifest.read_bytes()
        manifest.write_bytes(data + b" ")
        with self.assertRaisesRegex(TodoFormatError, "journal"):
            promote_upgrade(self.database)
        manifest.write_bytes(data)
        staged.write_bytes(b"truncated")
        with self.assertRaisesRegex(TodoFormatError, "staged database"):
            promote_upgrade(self.database)
        self.assertFalse(self.database.exists())

    def test_plausible_but_incorrect_daily_total_stops_before_promotion(self):
        def import_with_wrong_total(todo, destination, *args, **kwargs):
            import_files(todo, destination, *args, **kwargs)
            with closing(sqlite3.connect(destination)) as db, db:
                db.execute("UPDATE opening_days SET seconds=seconds+1")

        with patch("todo_upgrade.import_files", side_effect=import_with_wrong_total):
            with self.assertRaisesRegex(TodoFormatError, "Daily seconds mismatch"):
                self.stage()
        self.assertFalse((self.journal / "ready").exists())
        self.assertFalse(self.database.exists())
        self.assertTrue(self.stage().exists())

    def test_same_day_rounding_never_creates_time_or_replays_the_active_prefix(self):
        self.todo.write_text(
            "Stopped tid:d spent:300s lastworked:2026-05-02-08-10-00\n"
            "Resumed tid:a spent:60s lastworked:2026-05-02-08-30-00 active:2026-05-02-09-00-00\n"
            "Short tid:c lastworked:2026-05-02-08-40-00\n",
            encoding="utf-8",
        )
        self.config.worked_today_seconds = {"tid:a": 1862, "tid:d": 301, "tid:c": 1}
        self.stage()
        promote_upgrade(self.database)
        store = SessionStore(self.database)
        recovery = store.pending_recovery()
        store.resolve(recovery.id, "stop_at_close", self.now)
        expected = {"a": TaskTime(1860, 1860), "d": TaskTime(300, 300), "c": TaskTime(0, 0)}
        totals = SessionStore(self.database).totals(self.now)
        for tid, balance in expected.items():
            self.assertEqual(totals[tid], balance)
        manifest = json.loads((self.journal / "manifest.json").read_bytes())
        self.assertEqual(manifest["settings"]["worked_today_seconds"], self.config.worked_today_seconds)

    def test_daily_excess_without_a_stop_today_still_blocks_the_upgrade(self):
        self.todo.write_text("Earlier tid:a spent:60s lastworked:2026-05-01-10-30-00\n")
        self.config.worked_today_seconds = {"tid:a": 61}
        with self.assertRaisesRegex(TodoFormatError, "Daily seconds disagree"):
            self.stage()
        self.assertFalse(self.database.exists())
        self.assertFalse((self.journal / "ready").exists())

    def test_never_replace_an_unrelated_target_or_reimport_a_missing_database(self):
        self.stage()
        import_files(self.todo, self.database, as_of=self.now)
        before = self.database.read_bytes()
        with self.assertRaises(FileExistsError):
            promote_upgrade(self.database)
        self.assertEqual(self.database.read_bytes(), before)
        self.database.unlink()
        promote_upgrade(self.database)
        self.database.unlink()
        with self.assertRaisesRegex(TodoFormatError, "Restore"):
            promote_upgrade(self.database)
        with self.assertRaisesRegex(TodoFormatError, "Restore"):
            self.stage()
        self.assertFalse(self.database.exists())

    def test_destination_created_during_promotion_is_not_overwritten(self):
        staged = self.stage()
        publish = todo_upgrade._publish

        def another_writer(source, destination):
            destination.write_bytes(b"other library")
            publish(source, destination)

        with patch("todo_upgrade._publish", side_effect=another_writer):
            with self.assertRaises(FileExistsError):
                promote_upgrade(self.database)
        self.assertEqual(self.database.read_bytes(), b"other library")
        self.assertTrue(staged.is_file())
        self.assertFalse((self.journal / "promoted.json").exists())

    def test_restore_preserves_newer_work_and_pending_recovery_in_older_snapshot(self):
        self.stage()
        promote_upgrade(self.database)
        store = SessionStore(self.database)
        event = store.pending_recovery()
        copy_database(self.database, self.backup)
        before = self.backup.read_bytes()
        store.resolve(event.id, "continue", self.now)
        store.stop(self.now + timedelta(minutes=10))
        with self.assertRaises(FileExistsError):
            copy_database(self.backup, self.database, restore=True)
        restored = self.folder / "restore" / "older.sqlite3"
        copy_database(self.backup, restored, restore=True)
        self.assertEqual(before, self.backup.read_bytes())
        older = SessionStore(restored)
        self.assertEqual(older.pending_recovery(), event)
        older.resolve(event.id, "stop_at_close", self.now)
        self.assertEqual(older.totals(self.now)["a"], TaskTime(2100, 1900))
        self.assertEqual(store.totals(self.now + timedelta(minutes=10))["a"], TaskTime(4500, 4300))
        with closing(sqlite3.connect(self.database)) as active, closing(sqlite3.connect(restored)) as copy:
            query = "SELECT worker_id, device_id FROM local_identity"
            worker, device = active.execute(query).fetchone()
            restored_worker, restored_device = copy.execute(query).fetchone()
            self.assertEqual(worker, restored_worker)
            self.assertNotEqual(device, restored_device)

    def test_backup_includes_committed_wal_data_but_not_uncommitted_edits(self):
        import_files(self.todo, self.backup)
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("UPDATE tasks SET opening_seconds=333 WHERE tid='a'")
            db.commit()
            db.execute("UPDATE tasks SET opening_seconds=999 WHERE tid='a'")
            copy_database(self.backup, self.database)
        with closing(sqlite3.connect(self.database)) as copy:
            self.assertEqual(copy.execute("SELECT opening_seconds FROM tasks WHERE tid='a'").fetchone(),
                             (333,))

    def test_missing_corrupt_or_unsupported_snapshot_is_never_restored(self):
        with self.assertRaises(sqlite3.OperationalError):
            copy_database(self.backup, self.database, restore=True)
        self.assertFalse(self.backup.exists())
        self.backup.write_bytes(b"truncated database")
        with self.assertRaises(sqlite3.DatabaseError):
            copy_database(self.backup, self.database, restore=True)
        self.backup.unlink()
        with closing(sqlite3.connect(self.backup)) as db:
            db.execute("PRAGMA user_version=999")
        with self.assertRaisesRegex(TodoFormatError, "Unsupported schema"):
            copy_database(self.backup, self.database, restore=True)
        self.assertFalse(self.database.exists())

    def test_restore_rejects_bad_references_or_stray_journals(self):
        import_files(self.todo, self.backup)
        self.database.parent.mkdir()
        sidecar = self.database.with_name(self.database.name + "-wal")
        sidecar.write_bytes(b"other work")
        with self.assertRaisesRegex(TodoFormatError, "sidecar"):
            copy_database(self.backup, self.database, restore=True)
        self.assertEqual(sidecar.read_bytes(), b"other work")
        self.assertFalse(self.database.exists())
        sidecar.unlink()
        with closing(sqlite3.connect(self.backup)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("INSERT INTO task_tags VALUES ('missing', '+tag')")
        with self.assertRaisesRegex(TodoFormatError, "foreign key"):
            copy_database(self.backup, self.database, restore=True)
        self.assertFalse(self.database.exists())

    def test_cli_stages_promotes_backs_up_and_restores_in_separate_processes(self):
        script = Path(__file__).resolve().parents[1] / "todo_upgrade.py"

        def run(*args):
            subprocess.run([sys.executable, "-B", script, *args], cwd=self.folder,
                           capture_output=True, check=True)

        run("stage", "work.txt", "trial.sqlite3", "--archive", "old.txt",
            "--as-of", self.now.isoformat())
        run("promote", "trial.sqlite3")
        run("promote", "trial.sqlite3")
        run("backup", "trial.sqlite3", "--output-dir", "copies")
        snapshot, = (self.folder / "copies").glob("trial_backup_*.sqlite3")
        run("restore", snapshot, "older.sqlite3")
        original = SessionStore(self.folder / "trial.sqlite3")
        restored = SessionStore(self.folder / "older.sqlite3")
        self.assertEqual(original.totals(self.now), restored.totals(self.now))
        self.assertEqual(original.pending_recovery(), restored.pending_recovery())
