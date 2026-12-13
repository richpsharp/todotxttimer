from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from todo_core import AppConfig, ConfigStore, TodoFormatError, TodoStore


class TodoStorageTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.todo = Path(directory.name) / "todo.txt"
        self.archive = self.todo.with_name("archive.txt")
        self.todo.write_text("First\nx Done tid:done\n", encoding="utf-8")
        self.store = TodoStore()
        self.store.load(self.todo)

    def test_failed_open_cannot_redirect_next_save(self) -> None:
        invalid = "Second active:bad\n"
        self.archive.write_text(invalid, encoding="utf-8")
        with self.assertRaises(TodoFormatError):
            self.store.load(self.archive)
        self.store.save()
        self.assertEqual(self.archive.read_text(encoding="utf-8"), invalid)
        self.assertEqual(self.store.path, self.todo)

    def test_open_missing_file_does_not_recreate_it(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.store.load(self.archive)
        self.assertFalse(self.archive.exists())

    def test_duplicate_ids_identify_the_bad_line(self) -> None:
        self.archive.write_text("A tid:q\n\nB tid:q\n", encoding="utf-8")
        with self.assertRaisesRegex(TodoFormatError, "line 3"):
            self.store.load(self.archive)
        self.assertEqual(self.store.path, self.todo)

    def test_utf8_bom_does_not_hide_completion(self) -> None:
        self.todo.write_text("x Done\n", encoding="utf-8-sig")
        self.assertTrue(self.store.load(self.todo)[0].completed)

    def test_archive_cannot_replace_live_file(self) -> None:
        before = self.todo.read_bytes()
        with self.assertRaises(ValueError):
            self.store.archive_completed(self.todo)
        self.assertEqual(self.todo.read_bytes(), before)

    def test_failed_todo_write_during_archive_keeps_both_tasks(self) -> None:
        self.archive.write_text("Previous", encoding="utf-8")
        before = self.store.serialize_content()
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.archive_completed(self.archive)
        self.assertEqual(self.store.serialize_content(), before)
        self.assertEqual(self.archive.read_text(encoding="utf-8"), "Previous")
        self.assertEqual(self.store.archive_completed(self.archive), 1)
        self.assertEqual(self.todo.read_text(encoding="utf-8"), "First\n")
        self.assertEqual(
            self.archive.read_text(encoding="utf-8"), "Previous\nx Done tid:done\n"
        )


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch.dict("os.environ", APPDATA=directory.name):
            self.store = ConfigStore()

    def test_preserve_valid_settings_when_other_values_are_invalid(self) -> None:
        self.store.path.write_text(
            '{"archive_file":null,"show_completed":"false","project_filter":"+test",'
            '"worked_today_seconds":{"a":3,"b":true},"worked_today_active_started_at":'
            '{"a":"2026-02-31-00-00-00"}}', encoding="utf-8"
        )
        config = self.store.load()
        self.assertEqual(config.archive_file, "")
        self.assertIs(config.show_completed, True)
        self.assertEqual(config.project_filter, "+test")
        self.assertEqual(config.worked_today_seconds, {"a": 3})
        self.assertEqual(config.worked_today_active_started_at, {})

    def test_failed_config_replace_keeps_previous_file(self) -> None:
        self.store.save(AppConfig(project_filter="+first"))
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.save(AppConfig(project_filter="+second"))
        self.assertEqual(self.store.load().project_filter, "+first")

    def test_malformed_config_is_recoverable_after_automatic_save(self) -> None:
        self.store.path.write_text("{broken", encoding="utf-8")
        self.store.save(self.store.load())
        backup = self.store.path.with_suffix(".json.bak")
        self.assertEqual(backup.read_text(encoding="utf-8"), "{broken")

    def test_second_corrupt_config_does_not_clobber_first_backup_or_block_saves(self) -> None:
        backup = self.store.path.with_suffix(".json.bak")
        backup.write_text("original", encoding="utf-8")
        self.store.path.write_text("broken again", encoding="utf-8")
        self.store.save(self.store.load())
        self.assertEqual(backup.read_text(encoding="utf-8"), "original")
        self.assertIn("broken again", [
            path.read_text(encoding="utf-8") for path in backup.parent.glob("config.json.bak*")
        ])
