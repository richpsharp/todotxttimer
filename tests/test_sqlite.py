"""Exercise the standalone text/SQLite round trip with disposable files."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from todo_core import TodoFormatError, TodoStore
from todo_sqlite import SCHEMA_VERSION, export_files, import_files
from todo_sessions import SESSION_VERSION, SessionStore


class SQLiteTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.todo_script = Path(__file__).resolve().parents[1] / "todo_sqlite.py"
        self.todo = self.folder / "work.txt"
        self.archive = self.folder / "done.txt"
        self.database = self.folder / "list #1.sqlite3"
        self.output = self.folder / "export"
        self.todo.write_bytes(
            ("(AAAA) 2026-05-01 Write +team notes +team @desk +urgent tid:report "
             "spent:120:15:03 lastworked:2026-05-02-12-03-04 active:2026-05-03-10-00-00\r\n"
             "\r\nx 2026-05-03 2026-05-01 Finished tid:done spent:90s\r\n"
             "Repeat\r\nRepeat\r\n").encode("utf-8-sig")
        )
        self.archive.write_text(
            "x 2026-04-01 Caf\u00e9 +team note created at [2026-03-02 15:32:00]: "
            "https://example.com tid:old spent:02:00:00\n"
            "tid:legacy x literal prefix", encoding="utf-8"
        )

    def test_schema_source_lines_tag_membership_and_opening_balance(self):
        self.assertEqual(import_files(self.todo, self.database, self.archive), (4, 2))
        with closing(sqlite3.connect(self.database)) as database:
            self.assertEqual(database.execute("PRAGMA user_version").fetchone(), (SCHEMA_VERSION,))
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(database.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(database.execute(
                "SELECT archived, line_number, completed FROM tasks ORDER BY archived, line_number"
            ).fetchall(), [(0, 1, 0), (0, 3, 1), (0, 4, 0), (0, 5, 0), (1, 1, 1), (1, 2, 0)])
            self.assertEqual(database.execute(
                "SELECT opening_seconds, active_since FROM tasks WHERE tid='report'"
            ).fetchone(), (432903, "2026-05-03-10-00-00"))
            self.assertEqual(database.execute(
                """SELECT tid, tag FROM task_tags JOIN tasks ON tasks.id = task_tags.task_id
                   ORDER BY tid, tag"""
            ).fetchall(), [("old", "+team"), ("report", "+team"), ("report", "+urgent")])

    def test_round_trip_keeps_files_separate_and_generated_ids_stable(self):
        originals = (self.todo, self.archive)
        before = [path.read_bytes() for path in originals]
        import_files(self.todo, self.database, self.archive)
        first = export_files(self.database, self.output)
        second = export_files(self.database, self.folder / "again")
        self.assertEqual([path.read_bytes() for path in originals], before)
        for source, exported, repeated in zip(originals, first, second):
            self.assertEqual(exported.read_bytes(), repeated.read_bytes())
            expected = TodoStore().load(source)
            actual = TodoStore().load(exported)
            self.assertEqual(len(expected), len(actual))
            for index, (old, new) in enumerate(zip(expected, actual)):
                self.assertIsNotNone(new.task_id)
                if old.task_id is None:
                    old.id = old.task_id = new.task_id
                old.line_index = index  # Blank lines are not tasks.
                self.assertEqual(new, old)
        rows = TodoStore().load(first[0])
        self.assertNotEqual(rows[2].task_id, rows[3].task_id)
        self.assertEqual(rows[1].time_spent_seconds, 90)
        self.assertEqual(rows[0].time_spent_seconds, 432903)

    def test_missing_optional_archive_and_empty_lists(self):
        self.todo.write_bytes(b"")
        self.assertEqual(import_files(self.todo, self.database), (0, 0))
        for path in export_files(self.database, self.output):
            self.assertEqual(path.read_bytes(), b"")

    def test_bad_archive_does_not_leave_a_partial_database(self):
        for invalid in ("Bad lastworked:invalid", "2026-02-30 Invalid date",
                        "Too large spent:9223372036854775808s",
                        "Duplicate tid:done", "Two IDs tid:a tid:b",
                        "x Completed active:2026-05-01-01-02-03",
                        "Archived active:2026-05-01-01-02-03"):
            with self.subTest(line=invalid):
                self.archive.write_text(f"One tid:a\n\n{invalid}\n", encoding="utf-8")
                originals = self.todo.read_bytes(), self.archive.read_bytes()
                with self.assertRaisesRegex(TodoFormatError, "done.txt line 3"):
                    import_files(self.todo, self.database, self.archive)
                self.assertFalse(self.database.exists())
                self.assertEqual((self.todo.read_bytes(), self.archive.read_bytes()), originals)

    def test_reject_duplicate_ids_and_ambiguous_active_timers(self):
        for records in (
            "A tid:a\nB tid:a", "Normal\nx Done active:2026-05-01-12-00-00",
            "A active:2026-05-01-11-00-00\nB active:2026-05-01-12-00-00",
        ):
            with self.subTest(records=records):
                self.todo.write_text(records, encoding="utf-8")
                with self.assertRaisesRegex(TodoFormatError, "work.txt line 2"):
                    import_files(self.todo, self.database)
                self.assertFalse(self.database.exists())

    def test_missing_archive_and_reused_paths_cannot_damage_inputs(self):
        before = self.todo.read_bytes()
        with self.assertRaises(FileNotFoundError):
            import_files(self.todo, self.database, self.folder / "missing.txt")
        with self.assertRaises(TodoFormatError):
            import_files(self.todo, self.database, self.todo)
        with self.assertRaises(FileExistsError):
            import_files(self.todo, self.todo)
        self.assertEqual(self.todo.read_bytes(), before)
        self.assertFalse(self.database.exists())

    def test_failed_insertion_does_not_leave_a_database(self):
        self.todo.write_text("A tid:a\nB tid:b\n", encoding="utf-8")
        with patch("todo_sqlite.uuid.uuid4") as generate_id:
            generate_id.return_value.hex = "same"
            with self.assertRaises(sqlite3.IntegrityError):
                import_files(self.todo, self.database)
        self.assertFalse(self.database.exists())

    def test_export_refuses_missing_and_unsupported_databases(self):
        with self.assertRaises(sqlite3.OperationalError):
            export_files(self.database, self.output)
        self.assertFalse(self.database.exists())
        with closing(sqlite3.connect(self.database)) as database:
            database.execute(f"PRAGMA user_version = {SESSION_VERSION + 1}")
        with self.assertRaisesRegex(TodoFormatError, "Unsupported schema version"):
            export_files(self.database, self.output)
        self.assertFalse(self.output.exists())

    def test_second_filename_collision_preserves_existing_file(self):
        import_files(self.todo, self.database)
        previous = self.folder / "archive_2026_05_01_12_34_56.txt"
        previous.write_text("Keep", encoding="utf-8")
        with patch("todo_sqlite.datetime") as clock:
            clock.now.return_value = datetime(2026, 5, 1, 12, 34, 56)
            with self.assertRaises(FileExistsError):
                export_files(self.database, self.folder)
        self.assertEqual(previous.read_text(encoding="utf-8"), "Keep")
        self.assertFalse((self.folder / "todo_2026_05_01_12_34_56.txt").exists())

    def test_cli_round_trip_and_reimport(self):
        command = [sys.executable, "-B", str(self.todo_script)]
        subprocess.run(
            [*command, "import", self.todo.name, "--archive", self.archive.name],
            cwd=self.folder, check=True, capture_output=True,
        )
        database, = self.folder.glob("todotimer_*.sqlite3")
        subprocess.run(
            [*command, "export", database.name, "--output-dir", "export"],
            cwd=self.folder, check=True, capture_output=True,
        )
        exported_todo, = self.output.glob("todo_*.txt")
        exported_archive, = self.output.glob("archive_*.txt")
        import_files(exported_todo, self.database, exported_archive)
        todo_again, archive_again = export_files(self.database, self.folder / "again")
        self.assertEqual(exported_todo.read_bytes(), todo_again.read_bytes())
        self.assertEqual(exported_archive.read_bytes(), archive_again.read_bytes())

    def test_cli_session_import_and_recovery_export(self):
        command = [sys.executable, "-B", str(self.todo_script)]
        subprocess.run(
            [*command, "import", self.todo.name, "--database", self.database.name,
             "--as-of", "2026-05-03T10:15:00+00:00"],
            cwd=self.folder, check=True, capture_output=True,
        )
        store = SessionStore(self.database)
        pending = store.pending_recovery()
        self.assertEqual((pending.tid, pending.kind), ("report", "import"))
        store.resolve(pending.id, "stop_at_import", datetime(2026, 5, 3, 11, tzinfo=timezone.utc))
        subprocess.run(
            [*command, "export", self.database.name, "--output-dir", "export"],
            cwd=self.folder, check=True, capture_output=True,
        )
        exported, = self.output.glob("todo_*.txt")
        report = TodoStore().load(exported)[0]
        self.assertEqual(report.time_spent_seconds, 432903 + 900)
        self.assertIsNone(report.timer_started_at)
