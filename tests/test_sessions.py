"""Exercise step 3 on disposable databases, never the desktop configuration."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from todo_core import AppConfig, TodoFormatError, TodoStore
from todo_sessions import SESSION_VERSION, SessionStore, TaskTime
from todo_sqlite import export_files, import_files


class SessionTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.todo = self.folder / "trial.txt"
        self.archive = self.folder / "done.txt"
        self.database = self.folder / "test.sqlite3"
        self.todo.write_text("Project tid:a spent:20:15:00\nMeeting tid:b\n"
                             "x Done tid:c\n", encoding="utf-8")
        self.archive.write_text("Old tid:d spent:10s\n", encoding="utf-8")
        self.now = datetime(2026, 5, 2, 10, tzinfo=timezone(timedelta(hours=-7)))
        self.store = SessionStore(self.database)

    def create(self, config=None):
        import_files(self.todo, self.database, self.archive, as_of=self.now, config=config)

    def test_opening_balance_attributes_today_once_and_exports_only_banked_work(self):
        before = self.todo.read_bytes(), self.archive.read_bytes()
        self.create(AppConfig(worked_today_date="2026-05-02", worked_today_seconds={"tid:a": 1800}))
        self.assertEqual(self.store.totals(self.now)["a"], TaskTime(72900, 1800))
        self.store.start("a", self.now)
        end = self.now + timedelta(minutes=45)
        self.assertEqual(self.store.totals(end)["a"], TaskTime(75600, 4500))
        open_file, archive = export_files(self.database, self.folder / "running")
        running = TodoStore().load(open_file)[0]
        self.assertEqual(running.time_spent_seconds, 72900)
        self.assertEqual(running.timer_started_at, self.now.replace(tzinfo=None))
        self.assertEqual(TodoStore().load(archive)[0].time_spent_seconds, 10)
        self.store.stop(end)
        self.store.stop(end + timedelta(hours=1))
        self.assertEqual(self.store.totals(end)["a"], TaskTime(75600, 4500))
        self.assertEqual(self.store.totals(end + timedelta(days=1))["a"], TaskTime(75600, 0))
        closed, _ = export_files(self.database, self.folder / "stopped")
        stopped = TodoStore().load(closed)[0]
        self.assertEqual(stopped.time_spent_seconds, 75600)
        self.assertEqual(stopped.last_worked_at, end.replace(tzinfo=None))
        self.assertIsNone(stopped.timer_started_at)
        self.assertEqual((self.todo.read_bytes(), self.archive.read_bytes()), before)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (SESSION_VERSION,))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM work_sessions").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT opening_seconds FROM tasks WHERE tid='a'").fetchone(),
                             (72900,))

    def test_unique_legacy_cache_tid_precedence_and_other_files(self):
        self.todo.write_text('2026-05-01 Research spent:60s\nProject tid:a spent:90s\n',
                             encoding="utf-8")
        self.create(AppConfig(worked_today_date="2026-05-02", worked_today_seconds={
            '["2026-05-01","Research"]': 15, "tid:a": 30, '["","Project"]': 60, "tid:elsewhere": 500,
        }))
        totals = self.store.totals(self.now)
        self.assertIn(TaskTime(60, 15), totals.values())
        self.assertEqual(totals["a"], TaskTime(90, 30))

    def test_ambiguous_or_invalid_cache_rolls_back_but_yesterdays_is_ignored(self):
        self.todo.write_text("Same tid:a spent:60s\nSame tid:b\n", encoding="utf-8")
        for cache in ({'["","Same"]': 1}, {"tid:a": 61}, {"tid:a": -1}):
            with self.subTest(cache=cache), self.assertRaises(TodoFormatError):
                self.create(AppConfig(worked_today_date="2026-05-02", worked_today_seconds=cache))
            self.assertFalse(self.database.exists())
        self.create(AppConfig(worked_today_date="2026-05-01", worked_today_seconds={"tid:a": 90}))
        self.assertEqual(self.store.totals(self.now)["a"], TaskTime(60, 0))

    def test_recover_at_close_does_not_bank_the_same_active_prefix_twice(self):
        self.todo.write_text("Work tid:a spent:300s active:2026-05-02-09-00-00\n",
                             encoding="utf-8")
        self.create(AppConfig(last_closed_at="2026-05-02-09-30-00",
                              worked_today_date="2026-05-02", worked_today_seconds={"tid:a": 1900}))
        event = self.store.pending_recovery()
        self.assertEqual((event.tid, event.kind), ("a", "close"))
        self.assertEqual(event.cutoff, self.now.replace(hour=9, minute=30))
        self.assertEqual(self.store.totals(self.now)["a"], TaskTime(2100, 1900))
        with self.assertRaisesRegex(ValueError, "pending"):
            self.store.start("a", self.now)
        self.assertTrue(self.store.resolve(event.id, "stop_at_close", self.now))
        reopened = SessionStore(self.database)
        self.assertIsNone(reopened.pending_recovery())
        reopened.start("a", self.now)
        later = self.now + timedelta(minutes=10)
        self.assertFalse(reopened.resolve(event.id, "stop_at_close", later))
        with self.assertRaisesRegex(ValueError, "already resolved"):
            reopened.resolve(event.id, "continue", later)
        self.assertEqual(reopened.totals(later)["a"], TaskTime(2700, 2500))

    def test_continue_imported_timer_with_saved_active_segment(self):
        self.todo.write_text("Work tid:a spent:300s active:2026-05-02-09-00-00\n",
                             encoding="utf-8")
        self.create(AppConfig(worked_today_date="2026-05-02", worked_today_seconds={"tid:a": 700},
                              worked_today_active_started_at={'["","Work"]': "2026-05-02-09-10-00"}))
        event = self.store.pending_recovery()
        self.assertEqual(event.kind, "import")
        self.store.resolve(event.id, "continue", self.now)
        later = self.now + timedelta(minutes=5)
        self.assertEqual(self.store.totals(later)["a"], TaskTime(4200, 4000))
        self.store.stop(later)
        self.assertEqual(self.store.totals(later)["a"], TaskTime(4200, 4000))

    def test_stale_cache_and_overnight_close_use_only_the_current_day(self):
        self.todo.write_text("Work tid:a spent:300s active:2026-05-01-23-00-00\n",
                             encoding="utf-8")
        self.create(AppConfig(last_closed_at="2026-05-01-23-45-00",
                              worked_today_date="2026-05-01", worked_today_seconds={"tid:a": 2700}))
        self.assertEqual(self.store.totals(self.now)["a"], TaskTime(3000, 0))
        event = self.store.pending_recovery()
        self.store.resolve(event.id, "continue", self.now)
        self.assertEqual(self.store.totals(self.now)["a"], TaskTime(39900, 36000))

    def test_failed_idle_restart_and_stale_decision_preserve_pending_recovery(self):
        self.create()
        self.store.start("b", self.now)
        later = self.now + timedelta(minutes=10)
        event = self.store.pause(later, last_activity=self.now + timedelta(minutes=2))
        with self.assertRaisesRegex(TodoFormatError, "pending"):
            export_files(self.database, self.folder / "pending")
        self.assertFalse((self.folder / "pending").exists())
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("""CREATE TRIGGER fail BEFORE INSERT ON work_sessions
                          BEGIN SELECT RAISE(ABORT, 'no space'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "no space"):
            self.store.resolve(event, "discard_idle_restart", later)
        store = SessionStore(self.database)
        self.assertEqual(store.pending_recovery().id, event)
        self.assertEqual(store.totals(later)["b"], TaskTime(120, 120))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TRIGGER fail")
        self.assertTrue(store.resolve(event, "discard_idle_restart", later))
        event = store.pause(later + timedelta(minutes=1))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE work_sessions SET revision=revision+1 WHERE ended_at IS NULL")
        with self.assertRaisesRegex(ValueError, "changed"):
            store.resolve(event, "stop_at_close", later + timedelta(minutes=2))
        self.assertEqual(store.pending_recovery().id, event)

    def test_repeated_close_does_not_replay_a_previous_decision(self):
        self.create()
        self.store.start("b", self.now)
        first = self.store.pause(self.now + timedelta(seconds=30))
        self.store.resolve(first, "continue", self.now + timedelta(seconds=60))
        second = self.store.pause(self.now + timedelta(seconds=100))
        later = self.now + timedelta(hours=2)
        reopened = SessionStore(self.database)
        self.assertFalse(reopened.resolve(first, "continue", later))
        self.assertEqual(reopened.pending_recovery().id, second)
        reopened.resolve(second, "stop_at_close", later)
        self.assertEqual(reopened.totals(later)["b"], TaskTime(100, 100))

    def test_idle_choices_include_prompt_time_only_when_kept(self):
        for choice, expected in (("discard_idle", 120), ("discard_idle_restart", 180),
                                 ("keep_time", 960)):
            with self.subTest(choice=choice):
                self.database = self.folder / f"{choice}.sqlite3"
                self.create()
                store = SessionStore(self.database)
                store.start("b", self.now)
                event = store.pause(self.now + timedelta(minutes=12),
                                    last_activity=self.now + timedelta(minutes=2))
                answer = self.now + timedelta(minutes=15)
                self.assertEqual(store.totals(answer)["b"], TaskTime(120, 120))
                store = SessionStore(self.database)
                self.assertTrue(store.resolve(event, choice, answer))
                self.assertFalse(store.resolve(event, choice, answer))
                later = answer + timedelta(minutes=1)
                self.assertEqual(store.totals(later)["b"], TaskTime(expected, expected))

    def test_idle_before_start_and_pending_recovery_across_midnight(self):
        self.create()
        start = self.now.replace(hour=23, minute=55)
        self.store.start("b", start)
        event = self.store.pause(start + timedelta(minutes=10), last_activity=start - timedelta(hours=1))
        self.assertEqual(self.store.pending_recovery().cutoff, start)
        now = start + timedelta(minutes=15)
        self.store.resolve(event, "keep_time", now)
        self.assertEqual(self.store.totals(now)["b"], TaskTime(900, 600))

    def test_switch_and_reallocation_across_midnight_share_one_operation(self):
        self.create()
        start = self.now.replace(hour=22, minute=15)
        self.store.start("a", start)
        self.store.start("a", start + timedelta(minutes=15))
        now = start + timedelta(hours=2)
        self.store.start("b", now, transfer_seconds=1800)
        totals = self.store.totals(now)
        self.assertEqual(totals["a"], TaskTime(72900 + 5400, 0))
        self.assertEqual(totals["b"], TaskTime(1800, 900))
        with closing(sqlite3.connect(self.database)) as db:
            first, second = db.execute(
                "SELECT start_operation, end_operation, started_at, ended_at "
                "FROM work_sessions ORDER BY started_at"
            ).fetchall()
            self.assertEqual((first[1], first[3]), (second[0], second[2]))
            self.assertIsNone(second[3])
        later = now + timedelta(minutes=10)
        self.store.start("a", later)
        totals = self.store.totals(later + timedelta(minutes=2))
        self.assertEqual(totals["a"], TaskTime(72900 + 5520, 120))
        self.assertEqual(totals["b"], TaskTime(2400, 1500))

    def test_clock_rollback_cannot_overlap_work_or_bank_negative_seconds(self):
        self.create()
        self.store.start("b", self.now)
        earlier = self.now - timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, "before"):
            self.store.stop(earlier)
        self.assertEqual(self.store.totals(earlier)["b"], TaskTime(0, 0))
        end = self.now + timedelta(minutes=5)
        self.store.stop(end)
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.store.start("a", self.now)
        self.store.start("a", end)
        self.assertEqual(self.store.totals(end)["b"], TaskTime(300, 300))

    def test_failed_transfer_rolls_back_and_invalid_destinations_leave_clock_running(self):
        self.create()
        self.store.start("a", self.now)
        later = self.now + timedelta(seconds=30)
        for tid, amount in (("b", 31), ("a", 10), ("c", 10), ("d", 10), ("missing", 10)):
            with self.subTest(tid=tid), self.assertRaises(ValueError):
                self.store.start(tid, later, transfer_seconds=amount)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("""CREATE TRIGGER fail BEFORE INSERT ON work_sessions
                          BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated failure"):
            self.store.start("b", later, transfer_seconds=20)
        self.assertEqual(self.store.totals(later)["a"], TaskTime(72930, 30))
        self.assertEqual(self.store.totals(later)["b"], TaskTime(0, 0))

    def test_signed_adjustments_are_auditable_and_cannot_make_time_negative(self):
        self.create()
        self.store.adjust("a", -300, "Correct the opening balance", self.now)
        self.assertEqual(self.store.totals(self.now)["a"], TaskTime(72600, 0))
        self.store.start("b", self.now)
        later = self.now + timedelta(minutes=5)
        self.store.adjust("b", 60, "Call", later)
        self.store.adjust("b", -180, "Break", later)
        with self.assertRaisesRegex(ValueError, "negative"):
            self.store.adjust("b", -181, "Too much", later)
        self.assertEqual(self.store.totals(later + timedelta(seconds=5))["b"], TaskTime(185, 185))
        output, _ = export_files(self.database, self.folder)
        first, second, _ = TodoStore().load(output)
        self.assertEqual((first.time_spent_seconds, second.time_spent_seconds), (72600, 0))
        self.assertEqual(second.timer_started_at, (later - timedelta(seconds=180)).replace(tzinfo=None))
        self.assertEqual(second.total_elapsed_seconds(later.replace(tzinfo=None)), 180)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute(
                "SELECT seconds, day_seconds, reason FROM time_adjustments ORDER BY rowid"
            ).fetchall(), [
                (-300, 0, "Correct the opening balance"), (60, 60, "Call"), (-180, -180, "Break")
            ])

    def test_only_the_remaining_active_interval_can_be_transferred_after_a_debit(self):
        self.create(AppConfig(worked_today_date="2026-05-02", worked_today_seconds={"tid:a": 120}))
        self.store.start("a", self.now)
        now = self.now + timedelta(minutes=5)
        self.store.adjust("a", -60, "Correct earlier work", now)
        output, _ = export_files(self.database, self.folder / "first")
        self.assertEqual(TodoStore().load(output)[0].timer_started_at, self.now.replace(tzinfo=None))
        self.store.adjust("a", -180, "Remove break", now)
        with self.assertRaisesRegex(ValueError, "current session"):
            self.store.start("b", now, transfer_seconds=181)
        self.store.start("b", now, transfer_seconds=180)
        totals = self.store.totals(now)
        self.assertEqual(totals["a"], TaskTime(72780, 0))
        self.assertEqual(totals["b"], TaskTime(180, 180))

    def test_reject_unknown_offsets_and_unsupported_snapshot_without_mutating_it(self):
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            import_files(self.todo, self.database, as_of=self.now.replace(tzinfo=None))
        self.assertFalse(self.database.exists())
        import_files(self.todo, self.database)
        before = self.database.read_bytes()
        with self.assertRaises(TodoFormatError):
            self.store.start("a", self.now)
        self.assertEqual(self.database.read_bytes(), before)

    def test_daylight_saving_boundaries_use_elapsed_seconds(self):
        try:
            pacific = ZoneInfo("America/Los_Angeles")
        except ZoneInfoNotFoundError:
            self.skipTest("No IANA time zone data installed")
        self.now = datetime(2026, 11, 1, 2, 30, tzinfo=pacific)
        for timestamp in ("2026-11-01-01-30-00", "2026-03-08-02-30-00"):
            self.todo.write_text(f"Clock tid:a active:{timestamp}\n", encoding="utf-8")
            with self.assertRaisesRegex(TodoFormatError, "Ambiguous or nonexistent"):
                self.create()
            self.assertFalse(self.database.exists())
        self.todo.write_text("Clock tid:a active:2026-11-01-00-30-00\n", encoding="utf-8")
        self.create()
        self.store.resolve(self.store.pending_recovery().id, "stop_at_import", self.now)
        self.assertEqual(self.store.totals(self.now)["a"], TaskTime(10800, 10800))
