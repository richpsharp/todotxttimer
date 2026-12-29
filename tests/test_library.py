"""Verify desktop library storage independently of the Tk display."""

from contextlib import closing
from datetime import datetime, timedelta
import errno
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import todo_upgrade
from todo_core import TodoFormatError, TodoStore
from todo_library import mark_converted_list, open_library
from todo_sessions import DESKTOP_VERSION, SessionStore
from todo_sqlite import export_files, import_files
from todo_upgrade import copy_database, promote_upgrade, stage_upgrade


class LibraryTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.path = self.folder / "library.sqlite3"
        self.todo = self.folder / "trial.txt"
        self.todo.write_text("One tid:a spent:10s\nTwo tid:b\n", encoding="utf-8")
        self.now = datetime.now().astimezone()

    def create_previous_desktop_list(self):
        """Build a step 5 database with its original tag index, marker and backup receipt."""
        self.todo.write_text("Plan +Work +work tid:a spent:10s\nOld tid:b\n", encoding="utf-8")
        archive = self.folder / "archive.txt"
        archive.write_text("x Delivered +work tid:done\n", encoding="utf-8")
        stage_upgrade(self.todo, self.path, archive_path=archive, as_of=self.now)
        promote_upgrade(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                ALTER TABLE tasks ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0 CHECK (deleted IN (0,1));
                UPDATE tasks SET deleted=1 WHERE tid='b';
                CREATE TABLE desktop_library (id TEXT PRIMARY KEY NOT NULL, revision INTEGER NOT NULL);
                INSERT INTO desktop_library VALUES ('existing', 7);
                PRAGMA user_version=3;
            """)
        mark_converted_list(self.path)
        journal = self.folder / "library.sqlite3.upgrade"
        (journal / "backup.json").write_text(json.dumps({
            "library_id": "existing", "revision": 7, "day": self.now.date().isoformat(),
        }), encoding="utf-8")

    def test_version_three_upgrade_preserves_history_identity_and_automatic_backups(self):
        self.create_previous_desktop_list()
        timers = SessionStore(self.path)
        timers.start("a", self.now - timedelta(minutes=2))
        timers.pause(self.now)
        event = timers.pending_recovery()
        marker = self.folder / "trial.txt.migrated.json"
        before = marker.read_bytes()
        store = open_library(self.path, expected_id="existing")
        self.assertEqual(store.sessions.library_id, "existing")
        self.assertEqual(store.pending, event)
        self.assertEqual([item.id for item in store.items], ["a"])
        self.assertEqual([item.id for item in store.archived_items()], ["done"])
        self.assertIsNone(store.get_by_id("a").due_date)
        self.assertEqual(marker.read_bytes(), before)
        previous, = self.folder.glob("*_before_desktop_v4_*.sqlite3")
        with closing(sqlite3.connect(previous)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT count(*) FROM task_tags").fetchone(), (3,))
        with store.sessions.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DESKTOP_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM tags").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM task_tags").fetchone()[0], 2)
        store.back_up_changes(self.now.replace(tzinfo=None))
        snapshot, = self.folder.glob("trial_backup_*.sqlite3")
        self.assertEqual(open_library(snapshot).pending, event)
        store.sessions.resolve(event.id, "stop_at_close", self.now)
        store.reload()
        self.assertEqual(store.get_by_id("a").time_spent_seconds, 130)
        self.assertEqual(len(list(self.folder.glob("*_before_desktop_v4_*.sqlite3"))), 1)

    def test_tag_migration_failure_rolls_back_schema_and_revision(self):
        self.create_previous_desktop_list()
        with patch("todo_library._link_private_tag", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                open_library(self.path, expected_id="existing")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT * FROM desktop_library").fetchone(), ("existing", 7))
            self.assertNotIn("due_date", [row[1] for row in db.execute("PRAGMA table_info(tasks)")])
            self.assertEqual(db.execute("SELECT count(tag) FROM task_tags").fetchone(), (3,))
        todo, archive = export_files(self.path, self.folder / "legacy")
        self.assertEqual([item.id for item in TodoStore().load(todo)], ["a"])
        self.assertEqual([item.id for item in TodoStore().load(archive)], ["done"])

    def test_same_second_schema_retry_preserves_both_verified_snapshots(self):
        self.create_previous_desktop_list()
        with patch("todo_library.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now.replace(tzinfo=None)
            with patch("todo_library._link_private_tag", side_effect=sqlite3.IntegrityError), \
                    self.assertRaises(sqlite3.IntegrityError):
                open_library(self.path, expected_id="existing")
            original, = self.folder.glob("*_before_desktop_v4_*.sqlite3")
            before = original.read_bytes()
            store = open_library(self.path, expected_id="existing")
        self.assertEqual(store.sessions.library_id, "existing")
        self.assertEqual(original.read_bytes(), before)
        previous = list(self.folder.glob("*_before_desktop_v4_*.sqlite3"))
        self.assertEqual(len(previous), 2)
        for snapshot in previous:
            with closing(sqlite3.connect(snapshot)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def test_upgrade_stops_if_another_window_saves_after_backup(self):
        self.create_previous_desktop_list()

        def snapshot_then_edit(source, destination, **kwargs):
            copy_database(source, destination, **kwargs)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("UPDATE tasks SET priority='AAA' WHERE tid='a'")
                db.execute("UPDATE desktop_library SET revision=revision+1")

        with patch("todo_library.copy_database", side_effect=snapshot_then_edit):
            with self.assertRaisesRegex(TodoFormatError, "changed during upgrade"):
                open_library(self.path, expected_id="existing")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT priority FROM tasks WHERE tid='a'").fetchone(), ("AAA",))
            self.assertEqual(db.execute("SELECT revision FROM desktop_library").fetchone(), (8,))

    def test_connected_databases_are_not_local_even_with_the_same_version(self):
        store = open_library(self.path, create=True)
        store.add_from_text("Local tid:one")
        store.save()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE sync_pilot (singleton INTEGER PRIMARY KEY)")
        for version in (4, 5, 6):
            with self.subTest(version=version):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute(f"PRAGMA user_version={version}")
                before = self.path.read_bytes()
                with self.assertRaisesRegex(TodoFormatError, "multiuser"):
                    open_library(self.path)
                with self.assertRaisesRegex(TodoFormatError, "multiuser"):
                    store.sessions.start("one", self.now)
                with self.assertRaisesRegex(TodoFormatError, "multiuser"):
                    copy_database(self.path, self.folder / "restore.sqlite3", restore=True)
                self.assertEqual(self.path.read_bytes(), before)
                self.assertFalse((self.folder / "restore.sqlite3").exists())

    def test_conflict_copy_blocks_import_and_promotion(self):
        conflict = self.folder / "trial (Laptop's conflicted copy).txt"
        conflict.touch()
        with self.assertRaisesRegex(TodoFormatError, "conflicted copy"):
            stage_upgrade(self.todo, self.path, as_of=self.now)
        conflict.unlink()
        stage_upgrade(self.todo, self.path, as_of=self.now)
        conflict.touch()
        with self.assertRaisesRegex(TodoFormatError, "conflicted copy"):
            promote_upgrade(self.path)
        self.assertFalse(self.path.exists())

    def test_private_tags_are_stable_within_but_not_between_libraries(self):
        store = open_library(self.path, create=True)
        store.add_from_text("Plan +Work +work tid:a")
        store.save()
        with store.sessions.transaction() as db:
            tag, = db.execute("SELECT id, scope, name_key FROM tags")
            self.assertEqual(tuple(tag)[1:], ("private", "+work"))
            self.assertEqual(db.execute("SELECT count(*) FROM task_tags").fetchone()[0], 1)
        store.update_item("a", description="No label")
        store.save()
        store = open_library(self.path)
        store.update_item("a", description="Plan +WORK")
        store.toggle_complete("a")
        store.save()
        store.archive_completed()
        store.add_from_text("Other +work tid:b")
        store.save()
        with store.sessions.transaction() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT tag_id FROM task_tags")],
                             [tag["id"], tag["id"]])
        unrelated = open_library(self.folder / "other.sqlite3", create=True)
        unrelated.add_from_text("Elsewhere +work tid:b")
        unrelated.save()
        with unrelated.sessions.transaction() as db:
            self.assertNotEqual(db.execute("SELECT id FROM tags").fetchone()[0], tag["id"])

    def test_due_date_survives_undo_archive_and_restore_but_not_text_export(self):
        store = open_library(self.path, create=True)
        item = store.add_from_text("Plan +Team tid:a")
        store.save()
        with self.assertRaises(TodoFormatError):
            store.update_item("a", due_date="2025-02-29")
        store.update_item("a", due_date="2028-02-29")
        store.save()
        store.delete_item("a")
        store.save()
        store.add_item(item)
        store.save(restore_tid="a")
        store.toggle_complete("a")
        store.save()
        store.archive_completed()
        restored = copy_database(self.path, self.folder / "restored.sqlite3", restore=True)
        row, = open_library(restored).archived_items()
        self.assertEqual((row.due_date, row.description), ("2028-02-29", "Plan +Team"))
        _, archive = export_files(restored, self.folder / "export")
        text_row, = TodoStore().load(archive)
        self.assertEqual(text_row.description, "Plan +Team")
        self.assertIsNone(text_row.due_date)

    def test_deleted_rows_stay_out_of_export_and_reused_id_does_not_undo(self):
        import_files(self.todo, self.path, as_of=self.now)
        store = open_library(self.path)
        store.delete_item("a")
        store.save()
        store.add_from_text("Unrelated tid:a")
        with self.assertRaisesRegex(TodoFormatError, "deleted"):
            store.save()
        self.assertEqual([item.id for item in store.items], ["b"])
        store.toggle_complete("b")
        store.save()
        self.assertEqual(store.archive_completed(), 1)
        todo, archive = export_files(self.path, self.folder / "exports")
        self.assertFalse(TodoStore().load(todo))
        self.assertEqual([item.id for item in TodoStore().load(archive)], ["b"])
        self.assertFalse(open_library(self.path).items)

    def test_backup_restore_retains_history_and_can_be_opened_separately(self):
        store = open_library(self.path, create=True)
        store.add_from_text("One tid:a")
        store.save(start_tid="a", now=self.now - timedelta(minutes=5))
        store.save(stop=True, now=self.now)
        snapshot = copy_database(self.path, self.folder / "copy.sqlite3")
        store.sessions.adjust("a", 50, "More work", self.now)
        restored = copy_database(snapshot, self.folder / "restore.sqlite3", restore=True)
        self.assertEqual(open_library(restored).get_by_id("a").time_spent_seconds, 300)
        self.assertEqual(open_library(self.path).get_by_id("a").time_spent_seconds, 350)
        with closing(sqlite3.connect(restored)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM work_sessions").fetchone(), (1,))

    def test_backup_failure_before_version_change_preserves_snapshot(self):
        import_files(self.todo, self.path, as_of=self.now)
        before = self.path.read_bytes()
        with patch("todo_library.copy_database", side_effect=OSError("out of space")):
            with self.assertRaisesRegex(OSError, "out of space"):
                open_library(self.path)
        self.assertEqual(before, self.path.read_bytes())

    def test_same_second_backups_leave_the_first_snapshot_unchanged(self):
        stage_upgrade(self.todo, self.path, as_of=self.now)
        promote_upgrade(self.path)
        store = open_library(self.path)
        mark_converted_list(self.path)
        now = self.now.replace(tzinfo=None)
        store.back_up_changes(now)
        first, = self.folder.glob("trial_backup_*.sqlite3")
        before = first.read_bytes()
        store.add_from_text("New tid:new")
        store.save()
        store.back_up_changes(now, final=True)
        second, = set(self.folder.glob("trial_backup_*.sqlite3")) - {first}
        self.assertTrue(second.name.endswith(now.strftime("_%Y_%m_%d_%H_%M_%S.sqlite3")))
        self.assertEqual(first.read_bytes(), before)
        self.assertEqual(open_library(second).get_by_id("new").description, "New")

    def test_auto_backup_rejects_replaced_library_and_wrong_marker(self):
        stage_upgrade(self.todo, self.path, as_of=self.now)
        promote_upgrade(self.path)
        store = open_library(self.path)
        mark_converted_list(self.path)
        now = self.now.replace(tzinfo=None)
        self.path.rename(self.folder / "original.sqlite3")
        open_library(self.path, create=True)
        with self.assertRaisesRegex(TodoFormatError, "changed"):
            store.back_up_changes(now)
        marker = self.folder / "trial.txt.migrated.json"
        marker.write_text('{"library_id":"unrelated"}', encoding="utf-8")
        with self.assertRaisesRegex(TodoFormatError, "marker"):
            store.back_up_changes(now, final=True)
        self.assertFalse(list(self.folder.glob("trial_backup_*.sqlite3")))
        self.assertFalse((self.folder / "library.sqlite3.upgrade" / "backup.json").exists())

    def test_cross_drive_backup_publishes_only_a_verified_transfer(self):
        store = open_library(self.path, create=True)
        store.add_from_text("Example tid:e")
        store.save()
        synced = self.folder / "synced"
        synced.mkdir()
        snapshot = synced / "snapshot.sqlite3"
        identity = store.sessions.library_id, store.sessions.revision
        publish = todo_upgrade._publish

        def publish_on_same_drive(source, destination):
            if not source.is_relative_to(synced):
                raise OSError(errno.EXDEV, "Different drives")
            publish(source, destination)

        with patch("todo_upgrade._publish", side_effect=publish_on_same_drive):
            with patch("todo_upgrade.shutil.copyfile"), self.assertRaisesRegex(TodoFormatError, "drives"):
                copy_database(self.path, snapshot, expected_library=identity)
            self.assertEqual(list(synced.iterdir()), [])
            copy_database(self.path, snapshot, expected_library=identity)
        self.assertEqual(list(synced.iterdir()), [snapshot])
        self.assertEqual(open_library(snapshot).get_by_id("e").description, "Example")

    def test_refuse_snapshot_stage_and_occupied_new_filename(self):
        import_files(self.todo, self.path)
        before = self.path.read_bytes()
        with self.assertRaises(TodoFormatError):
            open_library(self.path)
        with self.assertRaises(FileExistsError):
            open_library(self.path, create=True)
        self.assertEqual(before, self.path.read_bytes())
        stage = stage_upgrade(self.todo, self.folder / "upgrade.sqlite3", as_of=self.now)
        with self.assertRaisesRegex(TodoFormatError, "stage"):
            open_library(stage)

    def test_completion_stops_running_task_and_archive_preserves_unique_line_order(self):
        store = open_library(self.path, create=True)
        store.add_from_text("First tid:first")
        store.save(start_tid="first", now=self.now - timedelta(seconds=30))
        store.toggle_complete("first")
        store.save(now=self.now)
        self.assertEqual(store.get_by_id("first").time_spent_seconds, 30)
        self.assertFalse(store.running_items())
        store.archive_completed()
        store.add_from_text("x Second tid:second")
        store.save()
        store.archive_completed()
        self.assertEqual([item.id for item in store.archived_items()], ["first", "second"])
