"""Verify desktop library storage independently of the Tk display."""

from contextlib import closing
from datetime import datetime, timedelta
import errno
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import todo_upgrade
from todo_core import TodoFormatError, TodoStore
from todo_library import mark_converted_list, open_library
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
