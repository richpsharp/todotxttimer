"""Exercise the application handlers without starting Tk or using a real config."""
from datetime import datetime, timedelta
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from todo_core import AppConfig, TodoFileShadow, TodoItem, TodoStore, format_timestamp

ui = run_path(str(Path(__file__).resolve().parents[1] / "todo_timer.pyw"))
App = ui["TodoTimerApp"]


class AppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.app = App.__new__(App)
        self.app.root = Mock()
        self.app.root.grab_current.return_value = None
        self.app._closing = False
        self.app.sort_mode = "priority"
        self.app.column_sort_column = ""
        self.app.status_var = Mock()
        self.app.save_current_config = Mock()
        self.app.refresh_tree = Mock()
        self.app.store = TodoStore()
        self.app.migration_blocked = False
        self.app.check_library_first = False
        self.app.choose_startup_list = False
        self.app.startup_problem = ""
        self.app.upgrade_mode = ""
        self.now = datetime.now().replace(microsecond=0)
        self.app.config = AppConfig(worked_today_date=self.now.date().isoformat())
        self.app.check_in_prompt_buckets = {}

    def test_editing_a_running_task_to_completed_stops_both_clocks(self) -> None:
        item = self.app.store.add_from_text("Working")
        start = self.now - timedelta(seconds=120)
        item.start_timer(start)
        self.app.start_worked_today_segment(item, start)
        self.app.selected_item = lambda: item
        self.app.save_todo_file = Mock(return_value=True)
        dialog = Mock(result={"description": "Done", "completed": True})
        with patch.dict(App.edit_selected.__globals__, TaskDialog=lambda *a, **kw: dialog):
            self.app.edit_selected()
        self.assertTrue(item.completed)
        self.assertIsNone(item.timer_started_at)
        self.assertGreaterEqual(item.time_spent_seconds, 120)
        self.assertEqual(self.app.config.worked_today_active_started_at, {})

    def test_adjusting_a_running_task_keeps_history_out_of_current_session(self) -> None:
        item = self.app.store.add_from_text("Working spent:02:00:00")
        start = self.now - timedelta(minutes=5)
        item.start_timer(start)
        self.app.selected_item = lambda: item
        self.app.ensure_file_loaded = Mock()
        self.app.save_todo_file = Mock(return_value=True)
        dialog = Mock(result_minutes=1)
        with patch.dict(App.adjust_time_selected.__globals__, AdjustTimeDialog=lambda *a: dialog):
            self.app.adjust_time_selected()
        self.assertEqual(item.timer_started_at, start)
        self.assertEqual(item.time_spent_seconds, 7260)

    def test_same_name_tasks_do_not_share_daily_time(self) -> None:
        first = self.app.store.add_from_text("Meeting tid:one")
        other = self.app.store.add_from_text("Meeting tid:two")
        self.app.set_worked_today_total(first, 240, self.now)
        self.assertEqual(self.app.current_worked_today_seconds(other, self.now), 0)
        self.assertEqual(self.app.total_worked_today_seconds(self.now), 240)

    def test_new_day_includes_time_since_midnight_after_sleep(self) -> None:
        item = self.app.store.add_from_text("Working")
        item.start_timer(datetime(2026, 5, 1, 23, 55))
        self.app.config.worked_today_date = "2026-05-01"
        now = datetime(2026, 5, 2, 0, 15)
        self.assertEqual(self.app.current_worked_today_seconds(item, now), 900)

    def test_reallocation_only_moves_todays_share_into_today(self) -> None:
        now = datetime(2026, 5, 2, 0, 15)
        first = self.app.store.add_from_text("Working")
        second = self.app.store.add_from_text("Meeting")
        first.start_timer(now - timedelta(hours=2))
        self.app.config.worked_today_date = "2026-05-02"
        key = self.app.worked_today_task_signature(first)
        self.app.config.worked_today_active_started_at[key] = "2026-05-02-00-00-00"
        transferred = self.app.apply_timer_reallocation(first, second, 1800, now)
        self.assertEqual(transferred, 1800)
        self.assertEqual(first.total_elapsed_seconds(now), 5400)
        self.assertEqual(second.total_elapsed_seconds(now), 1800)
        self.assertEqual(self.app.current_worked_today_seconds(first, now), 0)
        self.assertEqual(self.app.current_worked_today_seconds(second, now), 900)

    def test_sort_by_duration_above_99_hours(self) -> None:
        self.app.column_sort_direction = "asc"
        self.app.column_sort_column = "spent"
        long = TodoItem(time_spent_seconds=100 * 3600)
        short = TodoItem(time_spent_seconds=12 * 3600)
        self.assertEqual(self.app.sort_items_for_tree([long, short]), [short, long])

    def stub_tick_handlers(self) -> None:
        self.app._check_idle_timer = Mock()
        self.app._check_running_task_check_in = Mock()
        self.app._check_active_without_timer = Mock()
        self.app._update_idle_status = Mock()
        self.app.update_connection_status = Mock()
        self.app.check_for_external_todo_changes_if_due = Mock()

    def test_polling_recovers_from_an_unreadable_external_file(self) -> None:
        self.stub_tick_handlers()
        self.app.check_for_external_todo_changes_if_due.side_effect = OSError("file locked")
        self.app._tick()
        self.app.root.after.assert_called_once_with(1000, self.app._tick)

    def test_second_instance_advancing_shadow_cannot_hide_a_conflict(self) -> None:
        with TemporaryDirectory() as folder:
            todo = Path(folder) / "todo.txt"
            todo.write_text("Initial\n", encoding="utf-8")
            self.app.todo_shadow = TodoFileShadow(Path(folder) / "shadows")
            self.app.store.load(todo)
            self.app.accept_current_todo_file_as_baseline()
            self.app.store.add_from_text("My edit")
            todo.write_text("Other instance\n", encoding="utf-8")
            self.app.todo_shadow.write_baseline(todo)
            with patch("tkinter.messagebox.askyesnocancel", return_value=None):
                self.assertFalse(self.app.save_todo_file())
            self.assertEqual(todo.read_text(encoding="utf-8"), "Other instance\n")

    def test_failed_save_cannot_be_lost_by_closing(self) -> None:
        self.app.store.add_from_text("Unsaved")
        self.app.sync_config_from_state = Mock()
        with patch("tkinter.messagebox.askyesnocancel", return_value=None):
            self.app.on_close()
        self.app.root.destroy.assert_not_called()

    def test_creation_dialog_cannot_truncate_a_live_file(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "todo.txt"
            path.write_text("Keep\n", encoding="utf-8")
            self.app.store.load(path)
            with patch("tkinter.filedialog.asksaveasfilename", return_value=str(path)), \
                    patch("tkinter.messagebox.showerror"):
                self.app.ask_save_text_file("Create archive", "archive.txt")
            self.assertEqual(path.read_text(encoding="utf-8"), "Keep\n")

    def test_create_cannot_replace_a_missing_marked_list_or_create_a_marker(self) -> None:
        with TemporaryDirectory() as folder:
            todo = Path(folder) / "todo.txt"
            todo.with_name("todo.txt.migrated.json").touch()
            for target in (todo, todo.with_name("other.txt.migrated.json")):
                with self.subTest(target=target), \
                        patch("tkinter.filedialog.asksaveasfilename", return_value=str(target)), \
                        patch("tkinter.messagebox.showerror") as error:
                    self.app.create_new_file()
                    error.assert_called_once()
                    self.assertFalse(target.exists())

    def test_shadow_uses_the_snapshot_loaded_by_this_window(self) -> None:
        with TemporaryDirectory() as folder:
            todo = Path(folder) / "todo.txt"
            todo.write_text("First\n", encoding="utf-8")
            self.app.todo_shadow = TodoFileShadow(Path(folder) / "shadows")
            self.app.store.load(todo)
            todo.write_text("Second\n", encoding="utf-8")
            self.app.accept_current_todo_file_as_baseline()
            self.assertIsNotNone(self.app.todo_shadow.detect_external_change(todo))

    def test_periodic_reload_waits_for_the_editor(self) -> None:
        self.app.root.grab_current.return_value = Mock()
        self.stub_tick_handlers()
        self.app._tick()
        self.app.check_for_external_todo_changes_if_due.assert_not_called()
        self.app.root.after.assert_called_once()

    def test_update_check_skips_parent_repositories_and_other_branches(self) -> None:
        self.app.repo_path = Path(__file__).resolve().parent
        for repo, branch in ((self.app.repo_path.parent, "main"), (self.app.repo_path, "work")):
            def run_git(path, args):
                if args == ["rev-parse", "--show-toplevel"]:
                    return Mock(stdout=str(repo))
                if args == ["branch", "--show-current"]:
                    return Mock(stdout=branch)
                if args[0] == "for-each-ref":
                    return Mock(stdout=f"{branch} abc")
                self.fail(f"Unexpected Git command: {args}")

            with self.subTest(repo=repo, branch=branch):
                git = Mock(side_effect=run_git)
                check = self.app._check_for_updates_in_background
                with patch.dict(check.__globals__, run_git_command=git), self.assertRaises(RuntimeError):
                    check(manual=False)
                self.assertFalse(any(c.args[1][0] == "fetch" for c in git.call_args_list))

    def test_report_copy_uses_edited_text(self) -> None:
        dialog = Mock(spec=ui["ReportResultDialog"])
        with patch("tkinter.Text") as text, patch("tkinter.Toplevel.__init__"), \
                patch("tkinter.ttk.Frame"), patch("tkinter.ttk.Scrollbar"), \
                patch("tkinter.ttk.Button") as button:
            text.return_value.get.return_value = "Edited"
            dialog._copy_report = lambda value: ui["ReportResultDialog"]._copy_report(dialog, value)
            ui["ReportResultDialog"].__init__(dialog, Mock(), "Title", "Original")
            button.call_args.kwargs["command"]()
            dialog.clipboard_append.assert_called_once_with("Edited")

    def test_no_app_shortcuts_bound_inside_other_windows(self) -> None:
        self.app.bind_app_shortcut("reload_file", Mock())
        self.app.root.bind_all.assert_not_called()

    def test_running_tick_updates_cells_without_rebuilding_or_scrolling(self) -> None:
        self.app.store.add_from_text("Active tid:abc").start_timer(self.now)
        self.app.tree = Mock()
        self.stub_tick_handlers()
        self.app._tick()
        self.app.refresh_tree.assert_not_called()
        self.assertEqual(self.app.tree.set.call_count, 2)

    def test_resume_daily_segment_uses_close_time(self) -> None:
        item = self.app.store.add_from_text("Task tid:abc")
        now = datetime(2026, 5, 1, 13)
        self.app.config.worked_today_date = now.date().isoformat()
        item.start_timer(now - timedelta(minutes=15))
        self.app.config.last_closed_at = format_timestamp(now - timedelta(minutes=5))
        self.app.set_worked_today_total(item, 600, now - timedelta(minutes=5))
        self.app.config.worked_today_active_started_at.clear()
        self.app.recover_left_running_timer = Mock()
        self.app._tick = Mock()
        clock = Mock(wraps=datetime)
        clock.now.return_value = now
        with patch.dict(App.restore_daily_timers.__globals__, datetime=clock):
            self.app.finish_startup_after_window_is_visible(False)
        self.assertEqual(self.app.current_worked_today_seconds(item, now), 900)

    def test_priority_changes_do_not_disappear_after_reload(self) -> None:
        done = self.app.store.add_from_text("x Done")
        self.app.selected_item = lambda: done
        self.app.save_todo_file = Mock(return_value=True)
        self.app.increase_priority()
        self.assertIsNone(done.priority)

    def test_idle_cannot_predate_timer_start(self) -> None:
        item = self.app.store.add_from_text("Active")
        item.start_timer(self.now)
        self.app.idle_dialog_open = False
        self.app.save_todo_file = Mock(return_value=True)
        self.app._show_idle_timer_dialog = Mock()
        self.app.trigger_idle_timeout(600)
        event = self.app._show_idle_timer_dialog.call_args.args[0]
        self.assertGreaterEqual(event.last_activity_at, self.now)

    def test_pending_quick_add_does_not_leave_a_duplicate_draft(self) -> None:
        self.app.ensure_file_loaded = Mock()
        self.app.quick_add_var = Mock()
        self.app.quick_add_var.get.return_value = "Pending"
        self.app.save_todo_file = Mock(return_value=False)
        self.app.quick_add()
        self.assertEqual(len(self.app.store.items), 1)
        self.app.quick_add_var.set.assert_called_once_with("")

    def test_add_and_start_saves_a_single_running_task(self) -> None:
        app = self.app
        original = app.store.add_from_text("Original")
        started = self.now - timedelta(minutes=5)
        original.start_timer(started)
        app.start_worked_today_segment(original, started)
        app.ensure_file_loaded = Mock()
        app.quick_add_var = Mock()
        app.tree = Mock()
        app.save_todo_file = Mock(return_value=True)
        app.quick_add_var.get.return_value = "x Already done"
        with patch("tkinter.messagebox.showerror") as error:
            app.quick_add(start=True)
            error.assert_called_once()
        self.assertEqual(app.store.items, [original])
        app.save_todo_file.assert_not_called()
        app.quick_add_var.get.return_value = "New call +client"
        app.quick_add(start=True)
        app.save_todo_file.assert_called_once_with()
        self.assertGreaterEqual(original.time_spent_seconds, 300)
        self.assertEqual([item.description for item in app.store.running_items()],
                         ["New call +client"])

    def test_check_in_stops_the_running_task_even_when_another_is_selected(self) -> None:
        app = self.app
        running = app.store.add_from_text("Writing")
        selected = app.store.add_from_text("Meeting")
        running.start_timer(self.now - timedelta(minutes=45))
        app.selected_item = lambda: selected
        app.ensure_file_loaded = Mock()
        app.save_todo_file = Mock(return_value=True)
        app.idle_dialog_open = app.check_in_dialog_open = False
        app.check_in_interval_minutes = 30
        dialog = Mock(return_value=Mock(result="stop"))
        with patch.dict(App._show_running_task_check_in.__globals__,
                        RunningTaskCheckInDialog=dialog):
            app._check_running_task_check_in()
            app._check_running_task_check_in()
        dialog.assert_called_once()
        self.assertFalse(app.store.running_items())
        self.assertGreaterEqual(running.time_spent_seconds, 2700)
        self.assertEqual(selected.time_spent_seconds, 0)
        self.assertFalse(app.check_in_dialog_open)

    def test_archiving_preserves_other_files_daily_totals(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "todo.txt"
            path.write_text("x Done tid:done\n", encoding="utf-8")
            self.app.store.load(path)
            self.app.config.worked_today_seconds = {"tid:done": 50, "tid:other": 80}
            self.app.ensure_archive_file_loaded = lambda: str(path.with_name("archive.txt"))
            self.app.confirm_todo_save_target_is_current = lambda: True
            self.app.accept_current_todo_file_as_baseline = Mock()
            self.app.update_connection_status = Mock()
            with patch("tkinter.messagebox.askyesno", return_value=True):
                self.app.archive_completed_tasks()
            self.assertEqual(self.app.config.worked_today_seconds, {"tid:other": 80})

    def test_refresh_discards_a_stale_active_segment(self) -> None:
        item = self.app.store.add_from_text("Stopped tid:stopped")
        key = self.app.worked_today_task_signature(item)
        self.app.config.worked_today_active_started_at[key] = format_timestamp(self.now)
        self.app.restore_daily_timers()
        self.assertNotIn(key, self.app.config.worked_today_active_started_at)

    def test_legacy_daily_times_migrate_once(self) -> None:
        item = self.app.store.add_from_text("Task tid:one")
        self.app.config.worked_today_seconds = {'["","Task"]': 120}
        self.app.migrate_daily_totals()
        self.app.store.update_item(item.id, description="Renamed")
        self.app.migrate_daily_totals()
        self.assertEqual(self.app.current_worked_today_seconds(item), 120)

    def test_reallocation_quick_buttons_survive_invalid_input(self) -> None:
        dialog = Mock(active_seconds=600)
        dialog.amount_var.get.return_value = "--2"
        ui["ReallocateTimeDialog"].add_minutes(dialog, 1)
        dialog.amount_var.set.assert_called_once_with("1")

    def test_conflict_prompt_describes_all_kinds_of_changes(self) -> None:
        with TemporaryDirectory() as folder:
            todo = Path(folder) / "todo.txt"
            shadow = TodoFileShadow(Path(folder) / "shadows")
            todo.write_text("After tid:1\nNew tid:2\n", encoding="utf-8")
            change = shadow.detect_external_change(todo, "Before tid:1\nGone tid:3\n")
            message = self.app.external_todo_change_message(change, "Reload?")
            for detail in ("Before -> After", "Added: New", "Removed: Gone"):
                self.assertIn(detail, message)

    def test_disabling_startup_checks_still_allows_manual_checks(self) -> None:
        self.app.config.check_updates_on_startup = False
        self.app.update_check_running = False
        self.app.run_in_background = Mock()
        self.app.check_for_updates(manual=False)
        self.app.run_in_background.assert_not_called()
        self.app.check_for_updates()
        self.app.run_in_background.assert_called_once()
