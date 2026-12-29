"""Exercise the real Tk widgets with temporary files and no startup timers."""
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from runpy import run_path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import tkinter as tk
from tkinter import font as tkfont
import unittest
from unittest.mock import Mock, patch

from todo_core import TodoStore, format_timestamp
from todo_library import SQLiteStore, open_library
from todo_report import report_tasks_in_range
from todo_sync import exchange, find_backup, join_list
from todo_upgrade import copy_database

App = run_path(str(Path(__file__).resolve().parents[1] / "todo_timer.pyw"))["TodoTimerApp"]


class DesktopFixture(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            if "display" in str(exc).lower():
                self.skipTest(str(exc))
            raise
        root.withdraw()
        resources.callback(root.destroy)
        # Drain pending theme changes before the next test processes window events.
        resources.callback(root.update_idletasks)
        self.folder = Path(resources.enter_context(TemporaryDirectory()))
        # These tests suppress Tk's after() queue. Wait for actual worker I/O
        # before Windows removes the temporary list and its sync directory.
        start = threading.Thread.start

        def start_worker(thread):
            start(thread)
            resources.callback(thread.join)

        resources.enter_context(patch.object(threading.Thread, "start", start_worker))
        resources.enter_context(patch("todo_core.ConfigStore._default_path",
                                      return_value=self.folder / "config.json"))
        resources.enter_context(patch.object(App, "local_list_folder", return_value=self.folder / "local"))
        resources.enter_context(patch.dict(
            App.__init__.__globals__, app_window_title=lambda _: "Test",
            get_system_idle_seconds=lambda: 0,
            activate_modal_dialog=lambda dialog, *a, **kw: dialog.withdraw(),
        ))
        for kind in ("showerror", "showwarning", "showinfo"):
            resources.enter_context(patch(f"tkinter.messagebox.{kind}", side_effect=AssertionError))
        with patch("tkinter.Tk", return_value=root), patch.object(root, "after"):
            self.app = App()
        self.app.show_completed_var.set(False)

    def restart(self):
        with patch("tkinter.Tk", return_value=self.app.root), patch.object(self.app.root, "after"), \
                patch.object(App, "_style_windows_table"):
            self.app = App()
            self.app.finish_startup_after_window_is_visible()
        return self.app


class SQLiteDesktopTest(DesktopFixture):
    def setUp(self):
        super().setUp()
        self.database = self.folder / "library.sqlite3"
        dialogs = ExitStack()
        self.addCleanup(dialogs.close)
        self.confirm_upgrade = dialogs.enter_context(patch("tkinter.messagebox.askokcancel", return_value=True))
        self.upgrade_notice = dialogs.enter_context(patch("tkinter.messagebox.showinfo"))

    def test_second_computer_joins_replays_and_never_edits_backup(self):
        todo = self.folder / "todo.txt"
        todo.write_text("Task tid:t spent:900s\n")
        self.app.upgrade_text_list(todo)
        first = self.app.store
        backup, = self.folder.glob("todo_backup_*.sqlite3")
        before = backup.read_bytes()
        first.sessions.adjust("t", 600, "On A", datetime.now().astimezone())
        exchange(first.path, first.sessions.library_id, first.backup_journal)
        config = self.app.config
        config.sqlite_file = config.sqlite_library_id = ""
        self.app.config_store.save(config)

        def click_restore(dialog):
            buttons = dialog.winfo_children()[0].winfo_children()[-1].winfo_children()
            labels = {button.cget("text"): button for button in buttons}
            self.assertIn("Choose backup...", labels)
            labels["Restore latest backup"].invoke()

        with patch.object(self.app.root, "wait_window", side_effect=click_restore), \
                patch.object(App, "run_in_background", lambda self, work, done: done(work())):
            app = self.restart()
            self.assertEqual(app.store.get_by_id("t").time_spent_seconds, 1500)
            joined = app.store.path
            self.assertNotIn(joined, (first.path, backup))
            self.assertIn("Folder sync", app.todo_status_var.get())
            first.sessions.adjust("t", 120, "More", datetime.now().astimezone())
            exchange(first.path, first.sessions.library_id, first.backup_journal)
            app.file_menu.invoke("Sync now")
            app = self.restart()
            self.assertEqual(app.store.path, joined)
            self.assertEqual(app.store.get_by_id("t").time_spent_seconds, 1620)
            renamed = self.folder / "renamed.sqlite3"
            renamed.write_bytes(before)
            with patch("tkinter.messagebox.showerror") as error:
                app.open_sqlite(renamed)
            self.assertIn("Restore a backup", error.call_args.args[1])
            self.assertEqual(app.store.path, joined)
        self.assertEqual(backup.read_bytes(), before)

    def test_join_cancel_before_backup_arrives_allows_reload(self):
        todo = self.folder / "todo.txt"
        todo.write_text("Task tid:t\n")
        self.app.upgrade_text_list(todo)
        snapshot, = self.folder.glob("todo_backup_*.sqlite3")
        waiting = self.folder / "waiting"
        snapshot.rename(waiting)
        config = self.app.config
        config.sqlite_file = config.sqlite_library_id = ""
        self.app.config_store.save(config)

        def cancel(dialog):
            buttons = dialog.winfo_children()[0].winfo_children()[-1].winfo_children()
            self.assertNotIn("Restore latest backup", [b.cget("text") for b in buttons])
            dialog.destroy()

        with patch.object(self.app.root, "wait_window", side_effect=cancel):
            app = self.restart()
        self.assertFalse(app.config_store.load().sqlite_file)
        self.assertFalse(app.store.items)
        waiting.rename(snapshot)
        with patch.object(app.root, "wait_window", side_effect=lambda dialog: dialog._finish("latest")), \
                patch.object(App, "run_in_background", lambda self, work, done: done(work())):
            app.file_menu.invoke("Reload")
        self.assertTrue(app.tree.exists("t"))
        self.confirm_upgrade.assert_called_once()

    def test_note_and_edit_require_review_of_only_the_selected_description(self):
        todo = self.folder / "todo.txt"
        todo.write_text("First tid:a\nSecond tid:b\n")
        self.app.upgrade_text_list(todo)
        app = self.app
        other_path = self.folder / "laptop" / "local.sqlite3"
        join_list(todo, find_backup(todo), other_path, "")
        other = open_library(other_path)
        for store, text in ((app.store, "Desktop"), (other, "Laptop")):
            for tid in ("a", "b"):
                store.update_item(tid, description=f"{text} {tid}")
            store.save()
        exchange(other.path, other.sessions.library_id, other.backup_journal)
        with patch.object(app, "run_in_background", lambda work, done: done(work())):
            app.sync_folder()
        app.tree.selection_set("b")
        note = Mock(result="Call back", created_at=datetime.now())

        def review(dialog):
            if dialog is note:
                return
            self.assertEqual(dialog.title(), "Review task descriptions")
            editor = next(widget for widget in dialog.winfo_children() if isinstance(widget, tk.Text))
            self.assertCountEqual(editor.get("1.0", "end").strip().split("\n\n"),
                                  ["Desktop b", "Laptop b"])
            editor.delete("1.0", "end")
            editor.insert("1.0", "Combined")
            buttons = dialog.winfo_children()[-1].winfo_children()
            next(button for button in buttons if button.cget("text") == "Save description").invoke()

        with patch.dict(App.edit_selected.__globals__, TaskDialog=Mock(side_effect=AssertionError),
                        QuickNoteDialog=Mock(return_value=note)) as dialogs:
            with patch.object(app.root, "wait_window", side_effect=lambda dialog: dialog.destroy()):
                app.edit_selected()
                app.append_note_selected()
            dialogs["QuickNoteDialog"].assert_not_called()
            self.assertEqual(len(app.store.conflicts), 2)
            with patch.object(app.root, "wait_window", side_effect=review):
                app.append_note_selected()
        exchange(app.store.path, app.store.sessions.library_id, app.store.backup_journal)
        other.receive_changes(exchange(other.path, other.sessions.library_id, other.backup_journal))
        for store in (app.store, other):
            self.assertEqual(len(store.conflicts), 1)
            self.assertRegex(store.get_by_id("b").description, r"^Combined note created at .*: Call back$")

    def test_existing_local_list_ignores_pilot_settings_and_preserves_close_decision(self):
        app = self.app
        todo = self.folder / "work.txt"
        todo.write_text("Task +work tid:work spent:00:10:00\n")
        app.upgrade_text_list(todo)
        database = app.store.path
        app.store.update_item("work", due_date="2028-02-29")
        app.store.save()
        now = datetime.now().astimezone()
        app.store.sessions.start("work", now - timedelta(seconds=174))
        app.store.sessions.pause(now)
        saved = app.config_store.path
        settings = json.loads(saved.read_text())
        settings.update(pending_private={}, legacy_fingerprints={})
        saved.write_text(json.dumps(settings))
        todo.write_text("Old copy tid:work spent:01:00:00\n")
        with patch.dict("os.environ", TODOTIMER_SERVICE_URL="https://example.invalid",
                        TODOTIMER_FIREBASE_API_KEY="unused", TODOTIMER_UPGRADE_MODE="pilot"), \
                patch.object(App, "run_in_background", lambda self, work, done: done(work())), \
                patch.object(app.root, "wait_window", side_effect=lambda dialog: dialog._finish("stop_at_close")) as wait:
            app = self.restart()
            app = self.restart()
        wait.assert_called_once()
        self.assertEqual(app.store.path, database)
        self.assertIsNone(app.store.pending)
        task = app.store.get_by_id("work")
        self.assertEqual((task.time_spent_seconds, task.due_date), (774, "2028-02-29"))
        self.assertEqual(task.description, "Task +work")
        self.assertIn(str(todo), app.legacy_review)
        self.assertTrue(app.legacy_review_button.grid_info())
        self.assertIn("Old copy", todo.read_text())
        self.assertFalse(hasattr(app, "sync_account"))

    def test_lost_local_path_does_not_reopen_old_text_or_forget_the_list(self):
        app = self.app
        todo = self.folder / "old.txt"
        todo.write_text("Old copy tid:old\n")
        app.open_file(str(todo))
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Current task tid:current")
        app.quick_add()
        app.config.sqlite_file = ""
        app.config_store.save(app.config)

        app = self.restart()
        self.assertIsNone(app.store.path)
        self.assertIn("Open local list", app.status_var.get())
        app.save_current_config()
        self.assertEqual(app.config_store.load().last_file, str(todo))
        with patch("tkinter.filedialog.askopenfilename", return_value=str(self.database)):
            app.file_menu.invoke("Open local list...")
        self.assertTrue(app.tree.exists("current"))
        self.assertEqual(app.config_store.load().sqlite_file, str(self.database))
        self.assertEqual(todo.read_text(), "Old copy tid:old\n")

    def test_restore_checks_the_remembered_identity_and_keeps_both_sources(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Recovered tid:work")
        app.quick_add()
        backup = copy_database(self.database, self.folder / "backup.sqlite3")
        other = self.folder / "other.sqlite3"
        open_library(other, create=True)
        app.quick_add_var.set("Newer tid:later")
        app.quick_add()
        before = [path.read_bytes() for path in (backup, self.database)]
        with patch("tkinter.filedialog.askopenfilename", side_effect=[str(other), str(backup)]), \
                patch("tkinter.messagebox.askyesno", return_value=True), \
                patch("tkinter.messagebox.showerror") as error:
            app.file_menu.invoke("Restore a backup...")
            self.assertIn("different library", error.call_args.args[1])
            self.assertEqual(app.store.path, self.database)
            app.file_menu.invoke("Restore a backup...")
        self.assertEqual(before, [path.read_bytes() for path in (backup, self.database)])
        self.assertNotIn(app.store.path, (backup, self.database))
        self.assertTrue(app.tree.exists("work"))
        self.assertFalse(app.tree.exists("later"))

    def test_edit_due_date_validates_saves_and_clears_it(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Proposal +work tid:task")
        app.quick_add()

        def set_deadline(dialog):
            dialog.due_var.set("2027-02-29")
            with patch("tkinter.messagebox.showerror") as error:
                dialog._on_save()
            self.assertIn("YYYY-MM-DD", error.call_args.args[1])
            self.assertIsNone(dialog.result)
            dialog.due_var.set("2028-02-29")
            dialog._on_save()

        with patch.object(app.root, "wait_window", set_deadline):
            app.edit_selected()
        app = self.restart()
        self.assertEqual(app.store.get_by_id("task").due_date, "2028-02-29")
        app.tree.selection_set("task")

        def clear_deadline(dialog):
            self.assertEqual(dialog.due_var.get(), "2028-02-29")
            dialog.due_var.set("")
            dialog._on_save()

        with patch.object(app.root, "wait_window", clear_deadline):
            app.edit_selected()
        app.reload_file()
        self.assertIsNone(app.store.get_by_id("task").due_date)
        self.assertEqual(app.tree.set("task", "due"), "")

    def test_due_sort_keeps_blanks_last_in_both_directions_and_survives_restart(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        for tid, due in (("new", "2027-01-01"), ("none", None), ("old", "2026-12-31"),
                         ("late", "2027-11-15")):
            app.store.add_from_text(f"Task tid:{tid}")
            app.store.update_item(tid, due_date=due)
        app.store.save()
        app.tree.column("due", width=185)
        app.on_tree_heading_clicked("due")
        self.assertEqual(app.tree.get_children(), ("old", "new", "late", "none"))
        app.on_tree_heading_clicked("due")
        app = self.restart()
        self.assertEqual(app.tree.get_children(), ("late", "new", "old", "none"))
        self.assertEqual(app.tree.heading("due", "text"), "Due ↓")
        self.assertEqual(app.tree.column("due", "width"), 185)
        app.on_tree_heading_clicked("due")
        self.assertEqual(app.tree.heading("due", "text"), "Due")

    def test_due_cells_use_local_days_and_completed_rows_never_warn(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        today = date.today()
        for tid, offset in (("late", -1), ("done", -1), ("today", 0), ("next", 1)):
            app.store.add_from_text(f"Task tid:{tid}")
            app.store.update_item(tid, due_date=(today + timedelta(days=offset)).isoformat(),
                                  completed=tid == "done")
        app.store.save()
        app.show_completed_var.set(True)
        app.refresh_tree()
        yesterday = (today - timedelta(days=1)).isoformat()
        self.assertEqual(app.tree.set("late", "due"), f"! {yesterday}")
        self.assertEqual(app.tree.set("done", "due"), yesterday)
        self.assertEqual(app.tree.set("today", "due"), "Today")
        self.assertEqual(app.tree.set("next", "due"), (today + timedelta(days=1)).isoformat())

    def test_due_heading_is_local_only_and_does_not_shift_text_heading_clicks(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Example tid:example")
        app.quick_add()
        app.root.geometry("920x560")
        app.root.deiconify()
        app.root.update()
        self.assertGreaterEqual(app.tree.column("task", "width"), 140)
        self.assertIn("due", app.tree["displaycolumns"])
        x, y, width, _ = app.tree.bbox("example", "due")
        event = Mock(widget=app.tree, x=x + width // 2, y=y // 2)
        app.on_tree_button_release(event)
        self.assertEqual(app.column_sort_column, "due")
        todo = self.folder / "work.txt"
        todo.write_text("Legacy due:2027-02-01 tid:legacy\n", encoding="utf-8")
        app.open_file(str(todo))
        app.root.update_idletasks()
        self.assertNotIn("due", app.tree["displaycolumns"])
        self.assertEqual(app.tree.set("legacy", "task"), "Legacy due:2027-02-01")
        x, y, width, _ = app.tree.bbox("legacy", "lastworked")
        app.on_tree_button_release(Mock(widget=app.tree, x=x + width // 2, y=y // 2))
        self.assertEqual(app.column_sort_column, "lastworked")
        app.tree.selection_set("legacy")

        def check_text_editor(dialog):
            self.assertIsNone(dialog.due_var)
            dialog.destroy()

        with patch.object(app.root, "wait_window", check_text_editor):
            app.edit_selected()

    def test_new_library_works_without_text_files_and_remembers_view(self):
        app = self.app
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(self.database)):
            app.file_menu.invoke("New local list...")
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertIn("Local list", app.todo_status_var.get())
        self.assertFalse(app.archive_status_label.grid_info())
        for task in ("Beta +work tid:b", "Alpha +work tid:a", "Home +home tid:h"):
            app.quick_add_var.set(task)
            app.quick_add()
        app.tree.selection_set("b")
        app.increase_priority()
        ui = App.__init__.__globals__
        with patch.dict(ui, TaskDialog=Mock(return_value=Mock(
                result={"description": "Bravo +work +review", "priority": "AA"})),
                QuickNoteDialog=Mock(return_value=Mock(result="Call back", created_at=datetime.now()))), \
                patch.object(app.root, "wait_window"):
            app.edit_selected()
            app.append_note_selected()
        app.project_filter_var.set("+work")
        app.on_tree_heading_clicked("task")
        app.save_close_state()
        app = self.restart()
        self.assertEqual(app.tree.get_children(), ("a", "b"))
        self.assertIn("Call back", app.store.get_by_id("b").description)
        self.assertEqual(app.store.get_by_id("b").priority, "AA")
        self.assertEqual(app.config.sqlite_file, str(self.database))
        self.assertFalse(list(self.folder.rglob("*.txt")))
        with app.store.sessions.transaction() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM task_tags JOIN tags ON tags.id=tag_id WHERE name='+review'"
            ).fetchone()[0], 1)

    def test_archive_and_reports_use_only_database_rows(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Plan tid:p")
        app.quick_add()
        app.tree.selection_set("p")
        app.toggle_complete_selected()
        with patch("tkinter.messagebox.askyesno", return_value=True), \
                patch.object(app, "ensure_archive_file_loaded", side_effect=AssertionError):
            app.archive_completed_tasks()
        self.assertFalse(app.store.items)
        app.quick_add_var.set("Doing tid:d")
        app.quick_add(start=True)
        app.stop_running_timer()
        app = self.restart()
        today = date.today().isoformat()
        tasks = report_tasks_in_range(app.store, None, today, today, archived=app.store.archived_items())
        self.assertEqual({task.description for task in tasks}, {"Doing", "Plan"})
        self.assertEqual({task.source for task in tasks}, {"Local archive", "Local list"})
        app.config.openai_api_key = "test-only"
        generate = Mock()
        with patch.dict(App.generate_report.__globals__, generate_openai_report=generate,
                        ReportDateDialog=Mock(return_value=Mock(result=(today, today)))), \
                patch.object(app.root, "wait_window"), \
                patch.object(app, "run_in_background", side_effect=lambda work, done: work()):
            app.generate_report()
        generate.assert_called_once_with("test-only", tasks, today, today)
        self.assertFalse(list(self.folder.rglob("*.txt")))

    def test_active_delete_undo_idle_and_close_recovery(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Running tid:r spent:10s")
        app.quick_add(start=True)
        self.assertEqual(app.running_task().id, "r")
        with patch("tkinter.messagebox.askyesno", return_value=True):
            app.delete_selected()
        self.assertFalse(app.store.items)
        app.undo_delete()
        self.assertFalse(app.running_task())
        self.assertGreaterEqual(app.selected_item().time_spent_seconds, 10)
        app.toggle_timer_selected()
        with patch.object(app.root, "wait_window", lambda dialog: dialog._finish("discard_idle_restart")):
            self.assertTrue(app.trigger_idle_timeout(60))
        self.assertIsNotNone(app.running_task())
        app.save_close_state()
        self.assertEqual(app.store.pending.kind, "close")
        with patch.object(app.root, "wait_window", lambda dialog: dialog._finish("stop_at_close")):
            app = self.restart()
        self.assertIsNone(app.running_task())
        self.assertIsNone(app.store.pending)
        self.assertFalse(app.config.worked_today_seconds)
        self.assertFalse(app.config.worked_today_active_started_at)

    def test_upgrade_ignores_legacy_opt_out_and_shows_verified_backup_once(self):
        todo = self.folder / "work.txt"
        todo.write_text("Meeting tid:work spent:00:05:00\n", encoding="utf-8")
        self.app.config_store.path.write_text(json.dumps({
            "last_file": str(todo), "keep_text_files": [str(todo)],
        }))
        with patch("tkinter.filedialog.asksaveasfilename", side_effect=AssertionError):
            app = self.restart()
            app = self.restart()
        self.confirm_upgrade.assert_called_once()
        self.assertIn("from text to SQLite", self.confirm_upgrade.call_args.args[1])
        self.upgrade_notice.assert_called_once()
        backup, = self.folder.glob("work_backup_*.sqlite3")
        self.assertIn(str(backup), self.upgrade_notice.call_args.args[1])
        self.assertEqual(open_library(backup).get_by_id("work").time_spent_seconds, 300)
        self.assertEqual(app.store.get_by_id("work").time_spent_seconds, 300)
        self.assertNotIn("keep_text_files", json.loads(app.config_store.path.read_text()))
        labels = [app.file_menu.entrycget(index, "label")
                  for index in range(app.file_menu.index("end") + 1)
                  if app.file_menu.type(index) == "command"]
        self.assertIn("Import todo.txt...", labels)
        self.assertFalse({"Upgrade this list...", "Open todo.txt...", "Create new todo.txt...",
                          "Open archive.txt...", "Create new archive.txt..."} & set(labels))

    def test_cancel_keeps_timer_and_settings_untouched_until_reload(self):
        todo = self.folder / "work.txt"
        start = format_timestamp(datetime.now() - timedelta(minutes=5))
        todo.write_text(f"Working tid:task active:{start}\n")
        self.app.config.last_file = str(todo)
        self.app.config.last_closed_at = format_timestamp(datetime.now())
        self.app.config_store.save(self.app.config)
        before = [path.read_bytes() for path in (todo, self.app.config_store.path)]
        self.confirm_upgrade.return_value = False
        app = self.restart()
        self.assertIsNone(app.store.path)
        self.assertFalse(app.store.running_items())
        app.save_close_state()
        self.assertEqual(before, [path.read_bytes() for path in (todo, app.config_store.path)])
        self.assertFalse((self.folder / "local").exists())
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        self.upgrade_notice.assert_not_called()
        self.confirm_upgrade.return_value = True
        with patch.object(app.root, "wait_window", lambda dialog: dialog._finish("stop_at_close")):
            app.file_menu.invoke("Reload")
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertGreaterEqual(app.store.get_by_id("task").time_spent_seconds, 300)

    def test_missing_archive_blocks_upgrade_until_both_sources_are_available(self):
        todo = self.folder / "work.txt"
        todo.write_text("Still here tid:work\n", encoding="utf-8")
        archive = self.folder / "missing.txt"
        self.app.config.last_file = str(todo)
        self.app.config.archive_file = str(archive)
        self.app.config_store.save(self.app.config)
        with patch("tkinter.messagebox.showerror") as error:
            app = self.restart()
        self.assertIn("Reload", error.call_args.args[1])
        self.assertFalse(app.config_store.load().sqlite_file)
        self.assertIsNone(app.store.path)
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        self.upgrade_notice.assert_not_called()
        archive.write_text("x Completed tid:old\n")
        app.reload_file()
        self.assertEqual(app.store.archived_items()[0].id, "old")

    def test_changed_text_is_flagged_and_archive_edits_during_confirmation_stop_upgrade(self):
        todo = self.folder / "work.txt"
        archive = self.folder / "archive.txt"
        todo.write_text("Old tid:a\n")
        self.app.todo_shadow.write_baseline(todo)
        todo.write_text("Updated tid:a\n")
        archive.write_text("x Finished tid:b\n")
        self.app.config.last_file = str(todo)
        self.app.config.archive_file = str(archive)
        self.app.config_store.save(self.app.config)

        def sync_while_visible(title, message, **kwargs):
            self.assertIn("work.txt has changed", message)
            self.assertIn("archive.txt", message)
            archive.write_text("x Remote change tid:b\n")
            return True

        self.confirm_upgrade.side_effect = sync_while_visible
        with patch("tkinter.messagebox.showerror") as error:
            app = self.restart()
        self.assertIn("changed during confirmation", error.call_args.args[1])
        self.assertIsNone(app.store.path)
        self.assertFalse(app.config_store.load().sqlite_file)
        self.assertFalse(list(self.folder.rglob("*.sqlite3")))
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        self.assertEqual(archive.read_text(), "x Remote change tid:b\n")
        self.assertEqual(app.todo_shadow.shadow_path_for(todo).read_text(), "Old tid:a\n")
        self.upgrade_notice.assert_not_called()

    def test_failed_verification_leaves_the_current_database_open(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Existing tid:current")
        app.quick_add()
        todo = self.folder / "work.txt"
        todo.write_text("Planning tid:work spent:120s\n", encoding="utf-8")
        before = todo.read_bytes()
        with patch("tkinter.filedialog.askopenfilename", return_value=str(todo)), \
                patch("todo_upgrade._verify_import", side_effect=ValueError("Task mismatch")), \
                patch("tkinter.messagebox.showerror") as error:
            app.file_menu.invoke("Import todo.txt...")
        self.assertIn("Task mismatch", error.call_args.args[1])
        self.assertEqual(app.store.path, self.database)
        self.assertTrue(app.tree.exists("current"))
        self.assertEqual(todo.read_bytes(), before)
        self.assertEqual(app.config_store.load().sqlite_file, str(self.database))
        self.assertFalse(app.config.pending_migration)
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        self.assertFalse(list((self.folder / "local").glob("*.sqlite3")))
        self.upgrade_notice.assert_not_called()

    def test_first_backup_failure_identifies_text_snapshots_not_a_missing_database_backup(self):
        todo = self.folder / "work.txt"
        todo.write_text("Keep tid:work\n")
        self.app.config.last_file = str(todo)
        self.app.config_store.save(self.app.config)
        with patch.object(SQLiteStore, "back_up_changes", side_effect=PermissionError("read-only")), \
                patch("tkinter.messagebox.showwarning") as warning:
            app = self.restart()
        self.upgrade_notice.assert_not_called()
        self.assertEqual(app.store.get_by_id("work").description, "Keep")
        self.assertIn("Back up local list", warning.call_args.args[1])
        self.assertIn(str(app.store.backup_journal), warning.call_args.args[1])
        self.assertEqual(next(app.store.backup_journal.glob("todo_*.txt")).read_bytes(), todo.read_bytes())
        self.assertFalse(list(self.folder.glob("work_backup_*.sqlite3")))
        self.assertIn("backup failed", app.todo_status_var.get())
        self.assertTrue(app.back_up_local_list().is_file())

    def test_upgrade_recovers_a_timer_left_running_at_close_exactly_once(self):
        todo = self.folder / "work.txt"
        start = format_timestamp(datetime.now() - timedelta(minutes=5))
        todo.write_text(f"Writing tid:work active:{start}\n", encoding="utf-8")
        self.app.config.last_file = str(todo)
        self.app.config.last_closed_at = format_timestamp(datetime.now())
        self.app.config_store.save(self.app.config)
        with patch.object(self.app.root, "wait_window",
                          side_effect=lambda dialog: dialog._finish("stop_at_close")) as recovery, \
                patch("tkinter.messagebox.askyesno", side_effect=AssertionError):
            app = self.restart()
            app = self.restart()
        recovery.assert_called_once()
        self.confirm_upgrade.assert_called_once()
        self.upgrade_notice.assert_called_once()
        self.assertFalse(app.store.running_items())
        self.assertGreaterEqual(app.store.get_by_id("work").time_spent_seconds, 300)

    def test_startup_preserves_daily_time_for_legacy_rows_without_ids(self):
        todo = self.folder / "work.txt"
        todo.write_text("Research spent:600s\n", encoding="utf-8")
        config = self.app.config
        config.last_file = str(todo)
        config.worked_today_date = date.today().isoformat()
        config.worked_today_seconds = {'["","Research"]': 240}
        self.app.config_store.save(config)
        app = self.restart()
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertEqual(app.total_worked_today_seconds(), 240)
        self.assertEqual(app.store.items[0].time_spent_seconds, 600)
        self.assertEqual(todo.read_text(encoding="utf-8"), "Research spent:600s\n")

    def test_upgrade_with_yesterdays_close_does_not_count_today(self):
        todo = self.folder / "work.txt"
        yesterday = date.today() - timedelta(days=1)
        todo.write_text(f"Writing tid:w active:{yesterday}-13-00-00\n", encoding="utf-8")
        config = self.app.config
        config.last_file = str(todo)
        config.last_closed_at = f"{yesterday}-13-30-00"
        config.worked_today_date = yesterday.isoformat()
        config.worked_today_seconds = {"tid:w": 1800}
        self.app.config_store.save(config)

        with patch.object(self.app.root, "wait_window", lambda dialog: dialog._finish("stop_at_close")):
            app = self.restart()
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertEqual(app.total_worked_today_seconds(), 0)
        self.assertEqual(app.store.get_by_id("w").time_spent_seconds, 1800)

    def test_startup_upgrades_running_timer_and_archive_without_a_file_picker(self):
        app = self.app
        todo = self.folder / "work.txt"
        archive = self.folder / "done.txt"
        start = format_timestamp(datetime.now() - timedelta(minutes=15))
        todo.write_text(f"Task tid:work active:{start}\n", encoding="utf-8")
        archive.write_text("x 2026-06-01 Done tid:done\n", encoding="utf-8")
        app.open_file(str(todo))
        app.set_archive_file(str(archive))
        shadow = app.todo_shadow.shadow_path_for(todo)
        before = [path.read_bytes() for path in (todo, archive, shadow)]
        with patch("tkinter.filedialog.asksaveasfilename", side_effect=AssertionError), \
                patch("tkinter.messagebox.askyesno", return_value=True) as recovery:
            app = self.restart()
        recovery.assert_called_once()
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertEqual(app.store.path.parent, self.folder / "local")
        self.assertEqual(str(app.store.path), app.config_store.load().sqlite_file)
        journal = app.store.path.with_suffix(".sqlite3.upgrade")
        self.assertEqual(next(journal.glob("todo_*.txt")).read_bytes(), before[0])
        self.assertEqual(next(journal.glob("archive_*.txt")).read_bytes(), before[1])
        self.assertEqual(app.running_task().id, "work")
        marker = json.loads((self.folder / "work.txt.migrated.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["library_id"], app.config.sqlite_library_id)
        self.assertNotIn(str(self.folder), str(marker))
        self.assertFalse(app.config.pending_migration)
        self.assertEqual(app.store.archived_items()[0].id, "done")
        snapshot, = self.folder.glob("work_backup_*.sqlite3")
        self.assertRegex(snapshot.name, r"^work_backup_[a-f0-9]{12}_\d{4}(_\d{2}){5}\.sqlite3$")
        self.assertEqual(open_library(snapshot).archived_items()[0].id, "done")
        app.stop_running_timer()
        app.quick_add_var.set("SQLite only tid:new")
        app.quick_add()
        app.save_file()
        self.assertEqual([path.read_bytes() for path in (todo, archive, shadow)], before)
        self.assertTrue(list(app.store.path.parent.glob("*_before_desktop_*.sqlite3")))
        todo.unlink()
        archive.unlink()
        with patch.object(TodoStore, "load", side_effect=AssertionError):
            app = self.restart()
        self.assertGreaterEqual(app.store.get_by_id("work").time_spent_seconds, 900)
        self.assertTrue(app.tree.exists("new"))
        self.assertEqual(app.config.last_file, str(todo))
        self.assertEqual(app.config.archive_file, str(archive))

    def test_automatic_backups_follow_revisions_across_restarts_and_close(self):
        source = self.folder / "synced"
        source.mkdir()
        todo = source / "work.txt"
        todo.write_text("Task tid:t spent:90s\n", encoding="utf-8")
        app = self.app
        app.upgrade_text_list(todo)
        first, = source.glob("work_backup_*.sqlite3")
        original = first.read_bytes()
        app.save_close_state()
        app = self.restart()
        app.quick_add_var.set("New tid:new")
        app.quick_add()
        now = datetime.now()
        app.store.back_up_changes(now)
        self.assertEqual(list(source.glob("*.sqlite3")), [first])
        tomorrow = now + timedelta(days=1)
        app.store.back_up_changes(tomorrow)
        daily, = set(source.glob("*.sqlite3")) - {first}
        self.assertEqual(open_library(daily).get_by_id("t").time_spent_seconds, 90)
        self.assertEqual(open_library(daily).get_by_id("new").description, "New")
        app.store.back_up_changes(tomorrow + timedelta(days=1))
        self.assertEqual(len(list(source.glob("*.sqlite3"))), 2)
        app.tree.selection_set("new")
        app.toggle_timer_selected()
        app.save_close_state()
        final, = set(source.glob("*.sqlite3")) - {first, daily}
        self.assertEqual(open_library(final).pending.kind, "close")
        self.assertEqual(first.read_bytes(), original)
        self.assertEqual(todo.read_text(encoding="utf-8"), "Task tid:t spent:90s\n")

    def test_switch_flushes_old_list_but_never_copies_unrelated_work(self):
        app = self.app
        todo = self.folder / "shared.txt"
        todo.write_text("Shared tid:s\n", encoding="utf-8")
        app.upgrade_text_list(todo)
        first, = self.folder.glob("shared_backup_*.sqlite3")
        app.quick_add_var.set("Last edit tid:edit")
        app.quick_add()
        app.open_sqlite(self.folder / "private.sqlite3", action="new")
        final, = set(self.folder.glob("shared_backup_*.sqlite3")) - {first}
        self.assertEqual(open_library(final).get_by_id("edit").description, "Last edit")
        app.quick_add_var.set("Private tid:secret")
        app.quick_add()
        app.save_close_state()
        self.restart()
        self.assertEqual(set(self.folder.glob("*_backup_*.sqlite3")), {first, final})

    def test_missing_backup_folder_does_not_block_local_work_and_retries(self):
        app = self.app
        folder = self.folder / "synced"
        folder.mkdir()
        todo = folder / "work.txt"
        todo.write_text("Planning tid:plan\n", encoding="utf-8")
        app.upgrade_text_list(todo)
        moved = self.folder / "offline"
        folder.rename(moved)
        app.quick_add_var.set("More work tid:more")
        app.quick_add()
        with patch("tkinter.messagebox.showwarning") as warning:
            app.save_close_state()
        warning.assert_called_once()
        self.assertFalse(folder.exists())
        app = self.restart()
        self.assertTrue(app.tree.exists("more"))
        self.assertIn("backup failed", app.todo_status_var.get())
        moved.rename(folder)
        app.back_up_local_list()
        self.assertEqual(len(list(folder.glob("work_backup_*.sqlite3"))), 1)
        clock = Mock(wraps=datetime)
        clock.now.return_value = datetime.now() + timedelta(minutes=6)
        with patch.dict(App.back_up_local_list.__globals__, datetime=clock):
            app.back_up_local_list()
        app.update_connection_status()
        self.assertNotIn("backup failed", app.todo_status_var.get())
        self.assertEqual(len(list(folder.glob("work_backup_*.sqlite3"))), 2)

    def test_missing_database_never_opens_remembered_text_or_creates_a_replacement(self):
        app = self.app
        todo = self.folder / "old.txt"
        todo.write_text("Old tid:old\n", encoding="utf-8")
        app.config.last_file = str(todo)
        app.open_sqlite(self.database, action="new")
        self.database.unlink()
        with patch("tkinter.messagebox.showerror") as error:
            app = self.restart()
        error.assert_called_once()
        self.assertFalse(app.store.items)
        self.assertFalse(self.database.exists())
        self.assertEqual(app.config.sqlite_file, str(self.database))
        with patch.object(app, "configure_openai_key", side_effect=AssertionError):
            app.generate_report()
        self.confirm_upgrade.assert_not_called()
        with patch("tkinter.filedialog.askopenfilename", return_value=str(todo)):
            app.file_menu.invoke("Import todo.txt...")
        self.assertTrue(app.tree.exists("old"))
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertNotEqual(app.store.path, self.database)

    def test_promotion_interrupted_before_publication_resumes_the_confirmed_attempt(self):
        app = self.app
        todo = self.folder / "trial.txt"
        todo.write_text("Task without ID\n", encoding="utf-8")
        with patch.dict(App.open_sqlite.__globals__, promote_upgrade=Mock(side_effect=InterruptedError)), \
                patch("tkinter.messagebox.showerror") as error:
            app.upgrade_text_list(todo)
        error.assert_called_once()
        self.assertTrue(app.config_store.load().pending_migration)
        self.assertFalse(Path(app.config.sqlite_file).exists())
        self.upgrade_notice.assert_not_called()
        self.assertIsNone(app.store.path)
        with patch("todo_upgrade.import_files", side_effect=AssertionError):
            app = self.restart()
        self.assertEqual(len(app.store.items), 1)
        self.confirm_upgrade.assert_called_once()
        self.upgrade_notice.assert_called_once()
        self.assertIn(str(next(self.folder.glob("trial_backup_*.sqlite3"))),
                      self.upgrade_notice.call_args.args[1])
        self.assertTrue(todo.with_name("trial.txt.migrated.json").is_file())
        self.assertFalse(app.config_store.load().pending_migration)

    def test_failed_settings_write_never_announces_success_and_can_resume(self):
        app = self.app
        todo = self.folder / "trial.txt"
        todo.write_text("Only once tid:k spent:132s\n")
        save = app.config_store.save

        def fail_activation(settings):
            if settings.sqlite_library_id:
                raise PermissionError("settings locked")
            save(settings)

        with patch.object(app.config_store, "save", side_effect=fail_activation), \
                patch("tkinter.messagebox.showerror") as error:
            app.upgrade_text_list(todo)
        self.upgrade_notice.assert_not_called()
        self.assertIn("settings locked", error.call_args.args[1])
        saved = app.config_store.load()
        self.assertTrue(saved.pending_migration)
        self.assertIsNone(app.store.path)
        with patch("todo_upgrade.import_files", side_effect=AssertionError):
            app = self.restart()
            app = self.restart()
        self.upgrade_notice.assert_called_once()
        self.confirm_upgrade.assert_called_once()
        self.assertEqual(str(app.store.path), saved.sqlite_file)
        self.assertEqual(app.store.get_by_id("k").time_spent_seconds, 132)
        self.assertFalse(app.config.pending_migration)

    def test_crash_before_first_backup_restarts_without_a_second_import(self):
        todo = self.folder / "trial.txt"
        todo.write_text("Keep tid:k spent:132s\n")
        with patch.object(SQLiteStore, "back_up_changes", side_effect=SystemExit), \
                self.assertRaises(SystemExit):
            self.app.upgrade_text_list(todo)
        saved = self.app.config_store.load()
        self.assertTrue(saved.pending_migration)
        self.assertEqual(saved.sqlite_library_id, open_library(Path(saved.sqlite_file)).sessions.library_id)
        self.assertFalse(list(self.folder.glob("trial_backup_*.sqlite3")))
        with patch("todo_upgrade.import_files", side_effect=AssertionError):
            app = self.restart()
            app = self.restart()
        self.assertEqual(str(app.store.path), saved.sqlite_file)
        self.assertFalse(app.config.pending_migration)
        self.confirm_upgrade.assert_called_once()
        self.upgrade_notice.assert_called_once()
        backup, = self.folder.glob("trial_backup_*.sqlite3")
        self.assertIn(str(backup), self.upgrade_notice.call_args.args[1])
        self.assertEqual(open_library(backup).get_by_id("k").time_spent_seconds, 132)

    def test_interrupted_notification_reuses_the_verified_backup(self):
        todo = self.folder / "trial.txt"
        todo.write_text("Keep tid:k\n")
        with patch("tkinter.messagebox.showinfo", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.app.upgrade_text_list(todo)
        backup, = self.folder.glob("trial_backup_*.sqlite3")
        with patch("todo_library.copy_database", side_effect=AssertionError):
            self.restart()
            self.restart()
        self.upgrade_notice.assert_called_once()
        self.assertIn(str(backup), self.upgrade_notice.call_args.args[1])
        self.confirm_upgrade.assert_called_once()

    def test_interrupted_notification_does_not_report_a_damaged_backup(self):
        todo = self.folder / "trial.txt"
        todo.write_text("Keep tid:k\n")
        with patch("tkinter.messagebox.showinfo", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.app.upgrade_text_list(todo)
        backup, = self.folder.glob("trial_backup_*.sqlite3")
        backup.write_bytes(b"damaged")
        app = self.restart()
        replacement, = set(self.folder.glob("trial_backup_*.sqlite3")) - {backup}
        self.assertEqual(backup.read_bytes(), b"damaged")
        self.assertIn(str(replacement), self.upgrade_notice.call_args.args[1])
        self.assertEqual(open_library(replacement).sessions.library_id, app.config.sqlite_library_id)

    def test_failed_marker_is_retried_before_work_can_resume(self):
        app = self.app
        todo = self.folder / "trial.txt"
        todo.write_text("Keep tid:k\n", encoding="utf-8")
        with patch.dict(App.open_sqlite.__globals__, mark_converted_list=Mock(side_effect=PermissionError)), \
                patch("tkinter.messagebox.showerror") as error:
            app.upgrade_text_list(todo)
        error.assert_called_once()
        self.assertTrue(app.config_store.load().pending_migration)
        self.assertIsNone(app.store.path)
        self.assertTrue(Path(app.config.sqlite_file).is_file())
        with patch("todo_upgrade.import_files", side_effect=AssertionError):
            app.reload_file()
        self.assertFalse(app.config.pending_migration)
        self.assertEqual([item.id for item in app.store.items], ["k"])
        self.assertTrue((self.folder / "trial.txt.migrated.json").exists())

    def test_opening_another_text_list_does_not_reuse_the_converted_archive(self):
        app = self.app
        todo = self.folder / "first.txt"
        archive = self.folder / "archive.txt"
        todo.write_text("Task tid:a\n", encoding="utf-8")
        archive.write_text("x Original tid:b\n", encoding="utf-8")
        app.config.last_file = str(todo)
        app.config.archive_file = str(archive)
        app.upgrade_text_list(todo)
        other = self.folder / "other.txt"
        other.write_text("x Private tid:c\n", encoding="utf-8")
        with patch("tkinter.filedialog.askopenfilename", return_value=str(other)):
            app.file_menu.invoke("Import todo.txt...")
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertFalse(app.store.archived_items())
        self.assertEqual(other.read_text(), "x Private tid:c\n")
        self.assertEqual(app.archive_path_var.get(), "")
        self.assertEqual(app.config_store.load().archive_file, "")
        self.assertTrue(app.store.get_by_id("c").completed)
        self.assertEqual(archive.read_text(encoding="utf-8"), "x Original tid:b\n")

    def test_replaced_database_and_unknown_version_are_not_activated(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        self.database.rename(self.folder / "original.sqlite3")
        open_library(self.database, create=True)
        before = self.database.read_bytes()
        with patch("tkinter.messagebox.showerror") as error:
            app = self.restart()
        error.assert_called_once()
        self.assertIsNone(app.store.path)
        self.assertEqual(before, self.database.read_bytes())
        with sqlite3.connect(self.database) as db:
            db.execute("PRAGMA user_version=999")
        db.close()
        with patch("tkinter.messagebox.showerror") as error:
            app.reload_file()
        self.assertIn("Unsupported schema", error.call_args.args[1])
        self.assertIsNone(app.store.path)

    def test_adjust_and_transfer_to_a_new_task_as_one_transaction(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Plan tid:p")
        app.quick_add()
        store = app.store
        store.sessions.start("p", (datetime.now() - timedelta(minutes=15)).astimezone())
        store.reload()
        app.refresh_tree(select_item_id="p")
        ui = App.__init__.__globals__
        transfer = ui["TimerTransfer"](ui["parse_todo_line"]("Meeting tid:m"), True, 300)
        with patch.object(app.root, "wait_window"), patch.dict(
            ui, AdjustTimeDialog=Mock(return_value=Mock(result_minutes=1)),
            ReallocateTimeDialog=Mock(return_value=Mock(result=transfer)),
        ):
            app.adjust_time_selected()
            app.reallocate_time_selected()
        self.assertEqual(app.running_task().id, "m")
        self.assertGreaterEqual(app.store.get_by_id("p").time_spent_seconds, 660)
        app.stop_running_timer()
        self.assertGreaterEqual(app.store.get_by_id("m").time_spent_seconds, 300)
        self.assertFalse(app.config.worked_today_seconds)
        self.assertEqual(len(self.restart().store.items), 2)

    def test_failed_reallocation_rolls_back_new_task_and_leaves_source_running(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        app.quick_add_var.set("Plan tid:p")
        app.quick_add(start=True)
        app.store.add_from_text("Failed transfer tid:bad")
        with patch("tkinter.messagebox.showerror") as error:
            self.assertFalse(app.save_todo_file(start_tid="bad", transfer_seconds=600))
        error.assert_called_once()
        self.assertEqual([item.id for item in app.store.items], ["p"])
        app.reload_file()
        self.assertEqual(app.running_task().id, "p")
        self.assertEqual([item.id for item in app.store.items], ["p"])

    def test_stale_second_window_cannot_overwrite_newer_edits(self):
        app = self.app
        app.open_sqlite(self.database, action="new")
        other = open_library(self.database)
        other.add_from_text("Newer tid:other")
        other.save()
        app.quick_add_var.set("Draft tid:mine")
        with patch("tkinter.messagebox.showerror") as error:
            app.quick_add()
        error.assert_called_once()
        self.assertEqual(app.quick_add_var.get(), "Draft tid:mine")
        app.reload_file()
        self.assertEqual([item.id for item in app.store.items], ["other"])
        app.quick_add()
        self.assertEqual([item.id for item in app.store.items], ["other", "mine"])


class DesktopTest(DesktopFixture):
    def setUp(self):
        super().setUp()
        start = datetime.now() - timedelta(minutes=45)
        path = self.folder / "todo.txt"
        path.write_text(
            f"(A) Proposal +client tid:proposal active:{format_timestamp(start)}\n"
            "(B) Meeting +client tid:meeting spent:00:10:00\n"
            "(C) Expenses +admin tid:expenses\n",
            encoding="utf-8",
        )
        self.app.open_file(str(path))
        self.app.tree.selection_set("meeting")

    def test_first_active_session_is_not_marked_unstarted(self):
        self.assertEqual(self.app.tree.set("proposal", "lastworked"), "Running")

    def test_marked_startup_never_loads_or_recovers_the_old_list(self):
        app = self.app
        path = app.store.path
        marker = path.with_name("todo.txt.migrated.json")
        marker.write_text("{", encoding="utf-8")
        shadow = app.todo_shadow.shadow_path_for(path)
        shadow.write_text("Keep prior baseline", encoding="utf-8")
        before = app.config_store.path.read_bytes()
        with patch("tkinter.Tk", return_value=app.root), patch.object(app.root, "after"), \
                patch.object(App, "_style_windows_table"), \
                patch("tkinter.messagebox.showwarning") as warning, \
                patch.object(App, "recover_sqlite_timer") as recovery:
            restarted = App()
            restarted.finish_startup_after_window_is_visible()
            restarted.save_close_state()
        warning.assert_called_once()
        self.assertIn(marker.name, warning.call_args.args[1])
        recovery.assert_not_called()
        self.assertIsNone(restarted.store.path)
        self.assertFalse(restarted.store.items)
        self.assertEqual(app.config_store.path.read_bytes(), before)
        self.assertEqual(shadow.read_text(encoding="utf-8"), "Keep prior baseline")
        self.assertIn("protected", restarted.todo_status_var.get())

    def test_mid_session_marker_preserves_timer_and_pending_edit_for_recovery(self):
        app = self.app
        path = app.store.path
        before = path.read_bytes()
        shadow = app.todo_shadow.shadow_path_for(path)
        baseline = shadow.read_bytes()
        app.store.add_from_text("Unsaved tid:new")
        marker = path.with_name("todo.txt.migrated.json")
        marker.touch()
        app.next_external_todo_check_at = datetime.min
        with patch("tkinter.messagebox.askyesno", return_value=False) as offer:
            app.check_for_external_todo_changes_if_due()
            app.check_for_external_todo_changes_if_due()
            app.toggle_timer_selected()
        offer.assert_called_once()
        self.assertFalse(app.store.running_items())
        self.assertTrue(app.todo_save_pending)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(shadow.read_bytes(), baseline)
        with patch("tkinter.messagebox.askyesnocancel", return_value=None):
            self.assertFalse(app.confirm_pending_edits())
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(path)), \
                patch("tkinter.messagebox.showerror") as error:
            app.save_file()
        error.assert_called_once()
        self.assertTrue(app.todo_save_pending)
        recovery = self.folder / "recovered.txt"
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(recovery)):
            app.save_file()
        self.assertTrue(app.confirm_pending_edits())
        copy = TodoStore()
        copy.load(recovery)
        self.assertEqual(copy.get_by_id("new").description, "Unsaved")
        self.assertGreaterEqual(copy.get_by_id("proposal").time_spent_seconds, 2700)
        self.assertFalse(copy.running_items())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(shadow.read_bytes(), baseline)
        self.assertEqual(app.store.path, path)
        other = self.folder / "other.txt"
        other.write_text("Unmarked\n", encoding="utf-8")
        app.open_file(str(other))
        app.quick_add_var.set("Normal")
        app.quick_add()
        self.assertIn("Normal", other.read_text(encoding="utf-8"))
        self.assertFalse((self.folder / "other.txt.migrated.json").exists())

    def test_marker_before_timer_switch_does_not_start_selected_task(self):
        app = self.app
        path = app.store.path
        before = path.read_bytes()
        path.with_name("todo.txt.migrated.json").touch()
        with patch("tkinter.messagebox.askyesno", return_value=False) as offer:
            app.toggle_timer_selected()
            app.increase_priority()
            app.toggle_complete_selected()
            app.quick_add_var.set("Pending draft")
            app.quick_add(start=True)
        offer.assert_called_once()
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(app.store.running_items())
        self.assertEqual(app.store.get_by_id("meeting").priority, "B")
        self.assertFalse(app.store.get_by_id("meeting").completed)
        self.assertEqual(app.quick_add_var.get(), "Pending draft")

    def test_close_before_next_poll_preserves_time_until_user_decides(self):
        app = self.app
        path = app.store.path
        before = path.read_bytes()
        path.with_name("todo.txt.migrated.json").touch()
        with patch.object(app.root, "destroy") as close, \
                patch("tkinter.messagebox.askyesno", return_value=False) as offer, \
                patch("tkinter.messagebox.askyesnocancel", return_value=False) as discard:
            app.on_close()
            offer.assert_called_once()
            discard.assert_not_called()
            close.assert_not_called()
            self.assertTrue(app.todo_save_pending)
            self.assertFalse(app.store.running_items())
            app.on_close()
            discard.assert_called_once()
            close.assert_called_once()
        self.assertEqual(path.read_bytes(), before)

    def test_switch_before_next_poll_can_be_canceled_for_recovery(self):
        app = self.app
        path = app.store.path
        path.with_name("todo.txt.migrated.json").touch()
        other = self.folder / "other.txt"
        other.write_text("Unrelated\n", encoding="utf-8")
        with patch("tkinter.messagebox.askyesno", return_value=True), \
                patch("tkinter.filedialog.asksaveasfilename", return_value=""):
            app.open_file(str(other))
        self.assertTrue(app.todo_save_pending)
        self.assertEqual(app.store.path, path)
        self.assertEqual(app.config.last_file, str(path))
        self.assertFalse(app.store.running_items())

    def test_marker_arriving_in_editor_offers_recovery_with_the_edit(self):
        app = self.app
        path = app.store.path
        before = path.read_bytes()
        marker = path.with_name("todo.txt.migrated.json")
        recovery = self.folder / "recovered.txt"
        dialog = Mock(result={"description": "Updated meeting"})
        with patch.dict(App.edit_selected.__globals__, TaskDialog=Mock(return_value=dialog)), \
                patch.object(app.root, "wait_window", side_effect=lambda _: marker.touch()), \
                patch("tkinter.messagebox.askyesno", return_value=True) as offer, \
                patch("tkinter.filedialog.asksaveasfilename", return_value=str(recovery)):
            app.edit_selected()
        offer.assert_called_once()
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("Updated meeting", recovery.read_text(encoding="utf-8"))
        self.assertFalse(app.todo_save_pending)

    def test_marker_appearing_in_archive_confirmation_prevents_both_writes(self):
        app = self.app
        path = app.store.path
        before = path.read_bytes()
        archive = self.folder / "done.txt"
        archive.write_text("Previous\n", encoding="utf-8")
        app.set_archive_file(str(archive))
        app.store.get_by_id("meeting").completed = True

        def confirm(*args, **kwargs):
            archive.with_name("done.txt.migrated.json").touch()
            return True

        with patch("tkinter.messagebox.askyesno", side_effect=confirm), \
                patch("tkinter.messagebox.showwarning") as warning:
            app.archive_completed_tasks()
        warning.assert_called_once()
        self.assertEqual(archive.read_text(encoding="utf-8"), "Previous\n")
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(app.store.get_by_id("meeting").completed)
        self.assertFalse(app.migration_blocked)

    def test_list_migrating_in_archive_chooser_does_not_create_an_archive(self):
        app = self.app
        path = app.store.path
        archive = self.folder / "new.txt"
        app.store.get_by_id("meeting").completed = True

        def choose(**kwargs):
            path.with_name("todo.txt.migrated.json").touch()
            return str(archive)

        with patch("tkinter.filedialog.asksaveasfilename", side_effect=choose), \
                patch("tkinter.messagebox.askyesno", return_value=False) as offer:
            app.archive_completed_tasks()
        offer.assert_called_once()
        self.assertFalse(archive.exists())
        self.assertTrue(app.migration_blocked)

    def test_update_source_menu_remembers_only_confirmed_changes(self):
        app = self.app
        menu = app.root.nametowidget(str(app.root.cget("menu")))
        help_menu = app.root.nametowidget(str(menu.entrycget("Help", "menu")))
        app.check_for_updates = Mock()

        def edit(dialog):
            App.check_for_updates(app, manual=False)
            self.assertTrue(app.update_check_running)
            dialog.repository.set("https://github.com/example/todotxttimer.git")
            dialog.branch.set("multiuser")
            dialog.startup.set(False)
            dialog._save()

        with patch.object(app.root, "wait_window", side_effect=edit), \
                patch.object(app, "run_in_background") as background:
            help_menu.invoke("Update Source...")
        background.assert_not_called()
        app.check_for_updates.assert_called_once_with()
        saved = app.config_store.load()
        self.assertEqual(saved.update_repository, "example/todotxttimer")
        self.assertEqual(saved.update_branch, "multiuser")
        self.assertFalse(saved.check_updates_on_startup)

        def cancel(dialog):
            self.assertEqual(dialog.branch.get(), "multiuser")
            dialog._defaults()
            self.assertEqual(dialog.repository.get(), "origin")
            self.assertEqual(dialog.branch.get(), "main")
            dialog.destroy()

        with patch.object(app.root, "wait_window", side_effect=cancel):
            app.configure_update_source()
        app.check_for_updates.assert_called_once()
        self.assertEqual(app.config_store.load(), saved)

    def test_completion_selects_next_then_previous_visible_task(self):
        app = self.app
        app.toggle_complete_selected()
        self.assertEqual(app.tree.selection(), ("expenses",))
        app.toggle_complete_selected()
        self.assertEqual(app.tree.selection(), ("proposal",))
        self.assertEqual(app.status_var.get(), "Task completed.")

    def test_stop_and_resume_do_not_target_the_selected_row(self):
        app = self.app
        app.project_filter_var.set("+admin")
        app.focus_results()
        self.assertEqual(app.tree.selection(), ("expenses",))
        self.assertIn("Proposal", app.session_name_var.get())
        self.assertFalse(app.tree.exists("proposal"))
        app.stop_running_timer()
        self.assertFalse(app.store.running_items())
        self.assertEqual(app.tree.selection(), ("expenses",))
        self.assertEqual(app.project_filter_var.get(), "+admin")
        self.assertGreaterEqual(app.store.get_by_id("proposal").time_spent_seconds, 2700)
        app.resume_last_timer()
        self.assertEqual(app.store.running_items()[0].id, "proposal")
        app.show_running_timer()
        self.assertEqual(app.tree.selection(), ("proposal",))
        self.assertEqual(app.project_filter_var.get(), "")

    def test_multiple_imported_timers_do_not_look_stopped(self):
        app = self.app
        other = self.folder / "import.txt"
        started = format_timestamp(datetime.now())
        other.write_text(f"One active:{started}\nTwo active:{started}\n", encoding="utf-8")
        app.open_file(str(other))
        self.assertIn("2 timers running", app.session_name_var.get())
        self.assertFalse(app.session_actions.grid_info())
        self.assertFalse(app.resume_button.grid_info())

    def test_stop_works_for_an_imported_timer_on_a_completed_row(self):
        app = self.app
        other = self.folder / "completed.txt"
        started = format_timestamp(datetime.now() - timedelta(minutes=5))
        other.write_text(f"x Done active:{started}\n", encoding="utf-8")
        app.open_file(str(other))
        with patch("tkinter.messagebox.showinfo"):
            app.stop_running_timer()
        self.assertFalse(app.store.running_items())
        self.assertTrue(app.store.items[0].completed)
        self.assertFalse(app.resume_button.grid_info())

    def test_copy_uses_the_selected_todo_line(self):
        app = self.app
        with patch.object(app.root, "clipboard_clear") as clear, \
             patch.object(app.root, "clipboard_append") as append:
            app.copy_task_line()
        clear.assert_called_once()
        append.assert_called_once_with("(B) Meeting +client tid:meeting spent:00:10:00")

    def test_hidden_addition_can_be_revealed_explicitly(self):
        app = self.app
        app.project_filter_var.set("+admin")
        app.quick_add_var.set("Call +client")
        app.quick_add()
        self.assertEqual(app.project_filter_var.get(), "+admin")
        self.assertIn("hidden", app.status_var.get())
        app.show_added_button.invoke()
        self.assertEqual(app.selected_item().description, "Call +client")

    def test_timer_controls_and_shortcuts_menu(self):
        app = self.app
        self.assertEqual(
            [b.cget("text") for b in app.session_actions.winfo_children()],
            ["Show", "Stop timer", "Reallocate time…"],
        )
        menu = app.root.nametowidget(str(app.root.cget("menu")))
        view = app.root.nametowidget(str(menu.entrycget("View", "menu")))
        self.assertFalse(app.shortcut_frame.grid_info())
        view.invoke("Show shortcuts")
        self.assertTrue(app.shortcut_frame.grid_info())
        view.invoke("Show shortcuts")
        self.assertFalse(app.shortcut_frame.grid_info())

    def test_christmas_accents_follow_the_visible_clock_and_view_menu(self):
        app = self.app
        menu = app.root.nametowidget(str(app.root.cget("menu")))
        view = app.root.nametowidget(str(menu.entrycget("View", "menu")))
        app.project_filter_var.set("+admin")
        app.focus_results()
        started = app.running_task().timer_started_at
        calendar = Mock(wraps=date)
        with patch.dict(App.__init__.__globals__, date=calendar):
            calendar.today.return_value = date(2026, 12, 14)
            app._update_idle_status()
            self.assertTrue(app.snowflakes.place_info())
            self.assertTrue(app.santa_hat.place_info())
            view.invoke("Christmas accents")
            self.assertFalse(app.snowflakes.place_info())
            self.assertFalse(app.santa_hat.place_info())
            self.assertEqual(app.config_store.load().christmas_accents, "never")
            view.invoke("Christmas accents")
            self.assertTrue(app.santa_hat.place_info())
            self.assertEqual(app.project_filter_var.get(), "+admin")
            self.assertEqual(app.tree.selection(), ("expenses",))
            self.assertEqual(app.running_task().timer_started_at, started)
            app.stop_running_timer()
            self.assertFalse(app.santa_hat.place_info())
            self.assertTrue(app.snowflakes.place_info())
            app.resume_last_timer()
            self.assertTrue(app.santa_hat.place_info())
            calendar.today.return_value = date(2027, 1, 1)
            app._update_idle_status()
            self.assertFalse(app.snowflakes.place_info())
            self.assertFalse(app.santa_hat.place_info())
            view.invoke("Christmas accents")
            self.assertTrue(app.santa_hat.place_info())
            self.assertEqual(app.config_store.load().christmas_accents, "always")
            view.invoke("Christmas accents")
            self.assertEqual(app.config_store.load().christmas_accents, "december")

    def test_snowdrift_never_covers_rows_on_startup_or_after_filtering(self):
        app = self.app
        app.config.christmas_accents = "always"
        for index in range(30):
            app.store.add_from_text(f"Another task {index}")
        app.refresh_tree()
        app.root.attributes("-alpha", 0)
        app.root.geometry("920x560")
        app.root.deiconify()
        app.root.update()
        self.assertTrue(app.tree.winfo_ismapped())
        self.assertFalse(app.snowdrift.winfo_ismapped())
        app.project_filter_var.set("+admin")
        app.root.update_idletasks()
        self.assertTrue(app.snowdrift.winfo_ismapped())
        app.project_filter_var.set("")
        app.root.update_idletasks()
        self.assertFalse(app.snowdrift.winfo_ismapped())

    def test_saved_column_widths_fit_the_timer_font(self):
        app = self.app
        font = tkfont.nametofont("TkDefaultFont", root=app.root)
        app.config.column_widths.update(created=80, spent=70, today=132)
        for column, content in (("spent", "00:45:00 ▶"), ("created", "2026-12-13")):
            self.assertGreaterEqual(app.tree_column_width(column), font.measure(content) + 16)
        self.assertGreaterEqual(app.tree_column_width("today"), 132)

    def test_transfer_preview_and_confirmation(self):
        app = self.app

        def transfer(dialog):
            dialog.amount_var.set("wrong")
            self.assertIn("minutes", dialog.preview_message.cget("text"))
            self.assertEqual(dialog.target_time.cget("text"), "")
            dialog.amount_var.set("15")
            self.assertEqual(dialog.target_time.cget("text"), "00:10:00  →  00:25:00")
            self.assertEqual(dialog.source_name.cget("text"), "Proposal +client")
            self.assertEqual(dialog.target_name.cget("text"), "Meeting +client")
            dialog.new_task_text.insert("1.0", "Another call +client")
            dialog.update_preview()
            self.assertIn("Another call", dialog.preview_message.cget("text"))
            self.assertEqual(dialog.target_time.cget("text"), "00:00:00  →  00:15:00")
            dialog.new_task_text.delete("1.0", "end")
            dialog._on_save()

        with patch.object(app.root, "wait_window", transfer):
            app.reallocate_time_selected()
        self.assertEqual(app.store.running_items()[0].id, "meeting")
        self.assertGreaterEqual(app.store.get_by_id("proposal").time_spent_seconds, 1800)
        self.assertGreaterEqual(app.store.get_by_id("meeting").total_elapsed_seconds(), 1500)

    def test_invalid_new_destination_stays_in_the_transfer_dialog(self):
        app = self.app

        def try_invalid(dialog):
            for title in ("x Already complete", "Other tid:proposal", "Bad active:invalid"):
                with self.subTest(title=title):
                    dialog.new_task_text.delete("1.0", "end")
                    dialog.new_task_text.insert("1.0", title)
                    dialog.update_preview()
                    self.assertEqual(dialog.target_time.cget("text"), "")
                    with patch("tkinter.messagebox.showerror"):
                        dialog._on_save()
                    self.assertIsNone(dialog.result)
                    self.assertTrue(dialog.winfo_exists())
            dialog.destroy()

        with patch.object(app.root, "wait_window", try_invalid):
            app.reallocate_time_selected()
        self.assertEqual(app.store.running_items()[0].id, "proposal")

    def test_failed_save_remains_visible_after_filter_change_and_retry(self):
        app = self.app
        app.quick_add_var.set("Retry me")
        with patch.object(app.store, "save", side_effect=OSError("locked")), \
             patch("tkinter.messagebox.showerror"):
            app.quick_add()
        app.project_filter_var.set("+admin")
        app.update_connection_status()
        self.assertIn("unsaved", app.todo_status_var.get())
        app.save_file()
        self.assertNotIn("unsaved", app.todo_status_var.get())
        self.assertEqual(app.store.path.read_text(encoding="utf-8").count("Retry me"), 1)

    def test_scheduled_check_in_can_keep_timing_or_open_reallocation(self):
        app = self.app
        for choice in ("keep", "move"):
            with self.subTest(choice=choice), \
                 patch.object(app.root, "wait_window", lambda dialog: dialog.finish(choice)), \
                 patch.object(app, "reallocate_time_selected") as move:
                app._show_running_task_check_in(app.store.get_by_id("proposal"), 2700)
                self.assertEqual(move.called, choice == "move")
                self.assertEqual(app.store.running_items()[0].id, "proposal")
                self.assertFalse(app.check_in_dialog_open)

    def test_undo_delete_restores_order_and_time_without_restarting(self):
        app = self.app
        app.tree.selection_set("proposal")
        before = [item.id for item in app.store.items]
        today = app.total_worked_today_seconds()
        with patch("tkinter.messagebox.askyesno", return_value=True):
            app.delete_selected()
        self.assertFalse(app.tree.exists("proposal"))
        app.undo_button.invoke()
        self.assertEqual(app.selected_item().id, "proposal")
        self.assertFalse(app.store.running_items())
        self.assertGreaterEqual(app.selected_item().time_spent_seconds, 2700)
        self.assertGreaterEqual(app.total_worked_today_seconds(), today)
        self.assertFalse(app.store.has_unsaved_changes)
        app.undo_delete()
        self.assertEqual([item.id for item in app.store.items], before)

    def test_undo_cannot_insert_into_another_file(self):
        app = self.app
        with patch("tkinter.messagebox.askyesno", return_value=True):
            app.delete_selected()
        other = self.folder / "other.txt"
        other.write_text("Different list\n", encoding="utf-8")
        app.open_file(str(other))
        app.undo_delete()
        self.assertEqual(other.read_text(encoding="utf-8"), "Different list\n")
