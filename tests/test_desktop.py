"""Exercise the real Tk widgets with temporary files and no startup timers."""
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from runpy import run_path
import sqlite3
from tempfile import TemporaryDirectory
import tkinter as tk
from tkinter import font as tkfont
import unittest
from unittest.mock import Mock, patch

from todo_account import Account, AccountError, SignInRequired
from todo_core import AppConfig, TodoStore, format_timestamp
from todo_enrollment import join_library
from todo_library import SQLiteStore, open_library
from todo_report import report_tasks_in_range
from todo_sync import apply_sync, prepare_sync
from todo_sync_protocol import exchange
from todo_upgrade import copy_database
from tests.test_enrollment import MemoryService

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
        resources.enter_context(patch("todo_core.ConfigStore._default_path",
                                      return_value=self.folder / "config.json"))
        resources.enter_context(patch.object(App, "local_list_folder", return_value=self.folder / "local"))
        resources.enter_context(patch.dict(
            App.__init__.__globals__, app_window_title=lambda _: "Test",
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
            self.app.finish_startup_after_window_is_visible(False)
        return self.app


class UpgradePilotTest(DesktopFixture):
    def setUp(self):
        super().setUp()
        mode = patch.dict("os.environ", {"TODOTIMER_UPGRADE_MODE": "pilot",
                                       "TODOTIMER_SERVICE_URL": "", "TODOTIMER_FIREBASE_API_KEY": ""})
        mode.start()
        self.addCleanup(mode.stop)

    def start(self, *actions):
        """Select explicit choices in real modal windows, without grabbing the test desktop."""
        self.labels = []
        choices = iter(actions)

        def choose(dialog):
            widgets = [child for frame in dialog.winfo_children() for child in frame.winfo_children()]
            self.labels.extend(w.cget("text") for w in widgets if w.winfo_class() == "TButton")
            if type(dialog).__name__ == "UpgradeListDialog":
                self.summary = next(w.cget("text") for w in widgets if w.winfo_class() == "TLabel")
            action = next(choices)
            if action is None:
                dialog.destroy()
            elif action == "stop_at_close":
                dialog._finish(action)
            else:
                dialog.finish(action)

        with patch.object(self.app.root, "wait_window", side_effect=choose):
            app = self.restart()
        self.assertEqual(list(choices), [])
        return app

    def test_new_install_defaults_to_local_only_after_confirmation(self):
        app = self.start(None)
        self.assertIn("Start a new local list", self.labels)
        self.assertFalse(app.config.sqlite_file)
        self.assertFalse((self.folder / "local").exists())
        app = self.start("new")
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertFalse(app.store.sync_connected)
        self.assertTrue(app.store.path.is_file())
        app.quick_add_var.set("Still here tid:one")
        app.quick_add()
        app = self.start()
        self.assertEqual(app.store.get_by_id("one").description, "Still here")

    def test_lost_or_broken_config_does_not_offer_a_fresh_install(self):
        local = self.folder / "local"
        previous = open_library(local / "old.sqlite3", create=True)
        for broken in (False, True):
            if broken:
                self.app.config_store.path.write_text("bad config")
            app = self.start(None)
            self.assertNotIn("Start a new local list", self.labels)
            self.assertIn("Restore a backup", self.labels)
            self.assertTrue(app.migration_blocked)
            app.save_close_state()
            self.assertEqual(list(local.iterdir()), [previous.path])
            if broken:
                self.assertEqual(app.config_store.path.read_text(), "bad config")

    def test_legacy_defer_then_local_verification_and_old_file_warning(self):
        todo, archive = self.folder / "work.txt", self.folder / "done.txt"
        todo.write_text("Work tid:work spent:01:00:00\n")
        archive.write_text("x 2026-04-02 Done tid:done spent:00:10:00\n")
        self.app.open_file(str(todo))
        self.app.set_archive_file(str(archive))
        app = self.start("text")
        self.assertEqual(app.store.path, todo)
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        config = app.config_store.path.read_bytes()
        app = self.start("local", None)
        self.assertEqual(app.config_store.path.read_bytes(), config)
        self.assertFalse(app.store.items)
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        with patch.object(App, "run_in_background", lambda self, work, done: done(work())):
            app = self.start("local", "upgrade")
            self.assertIsInstance(app.store, SQLiteStore)
            self.assertFalse(app.legacy_review)
            archive.write_text("x Changed on an old machine tid:done\n")
            todo.write_text("New work from old app tid:late\n")
            app.next_external_todo_check_at = datetime.min
            app.check_for_external_todo_changes_if_due()
        self.assertIn(str(todo), app.legacy_review)
        self.assertIn(str(archive), app.legacy_review)
        self.assertTrue(app.legacy_review_button.grid_info())
        self.assertEqual(app.store.get_by_id("work").time_spent_seconds, 3600)
        self.assertEqual(app.store.archived_items()[0].time_spent_seconds, 600)
        self.assertFalse(app.tree.exists("late"))
        self.assertIn("New work", todo.read_text())

    def test_upgrade_refuses_missing_archive_and_conflicted_copy_before_activation(self):
        todo = self.folder / "work.txt"
        archive = self.folder / "archive.txt"
        todo.write_text("Original tid:one\n")
        self.app.open_file(str(todo))
        self.app.set_archive_file(str(archive))
        with patch("tkinter.messagebox.showerror") as error:
            app = self.start("local")
            self.assertIn("archive.txt", error.call_args.args[1])
            self.assertTrue(app.migration_blocked)
            self.assertFalse(app.config.sqlite_file)
            archive.touch()
            (self.folder / "work (laptop's conflicted copy).txt").touch()
            app = self.start("local")
            self.assertIn("conflicted copy", error.call_args.args[1])
            self.assertFalse(app.config.sqlite_file)
            self.assertFalse(list(self.folder.glob("*.migrated.json")))

    def test_preview_checks_banked_time_and_recovers_a_running_timer_once(self):
        todo, archive = self.folder / "todo.txt", self.folder / "archive.txt"
        close = datetime.now() - timedelta(minutes=1)
        start = format_timestamp(close - timedelta(minutes=10))
        todo.write_text(f"Working tid:task spent:00:30:00 active:{start}\n")
        archive.write_text("x 2026-04-02 Done tid:done spent:00:20:00\n")
        config = self.app.config
        config.last_file, config.archive_file = str(todo), str(archive)
        config.last_closed_at = format_timestamp(close)
        self.app.config_store.save(config)
        with patch.object(App, "run_in_background", lambda self, work, done: done(work())), \
                patch("tkinter.messagebox.askyesno", side_effect=AssertionError):
            app = self.start("local", "upgrade", "stop_at_close")
            self.assertIn("1 archived, 00:50:00 banked", self.summary)
            self.assertFalse(app.store.running_items())
            app = self.start()
        self.assertEqual(app.store.get_by_id("task").time_spent_seconds, 2400)
        self.assertIsNone(app.store.pending)
        with app.store.sessions.transaction() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT choice FROM timer_recoveries")],
                             ["stop_at_close"])

    def test_missing_list_rejects_wrong_backup_then_restores_separately(self):
        app = self.app
        original = self.folder / "missing.sqlite3"
        backup = self.folder / "backup.sqlite3"
        wrong = self.folder / "other.sqlite3"
        open_library(wrong, create=True)
        app.open_sqlite(original, action="new")
        app.quick_add_var.set("Recovered tid:work")
        app.quick_add()
        copy_database(original, backup)
        before = backup.read_bytes()
        original.unlink()
        with patch("tkinter.filedialog.askopenfilename", side_effect=[str(wrong), str(backup)]), \
                patch("tkinter.messagebox.askyesno", return_value=True), \
                patch("tkinter.messagebox.showerror") as error:
            app = self.start("restore")
            self.assertNotIn("Start a new local list", self.labels)
            self.assertIn("different library", error.call_args.args[1])
            self.assertEqual(app.config.sqlite_file, str(original))
            app = self.start("restore")
        self.assertFalse(original.exists())
        self.assertEqual(backup.read_bytes(), before)
        self.assertNotEqual(app.store.path, backup)
        self.assertTrue(app.tree.exists("work"))
        self.assertEqual(app.store.path, Path(app.config_store.load().sqlite_file))

    def test_paused_mode_blocks_conversion_but_keeps_local_lists_usable(self):
        todo = self.folder / "work.txt"
        todo.write_text("Task tid:t\n")
        self.app.open_file(str(todo))
        with patch.dict("os.environ", TODOTIMER_UPGRADE_MODE="paused"):
            app = self.start()
            self.assertEqual(app.file_menu.entrycget("Upgrade this list...", "state"), "disabled")
            app.offer_list_upgrade()
            self.assertEqual(app.store.path, todo)
            self.assertFalse(list(self.folder.glob("*.migrated.json")))
            app.open_sqlite(self.folder / "existing.sqlite3", action="new")
            app.quick_add_var.set("Available tid:local")
            app.quick_add()
            app = self.start()
            self.assertTrue(app.tree.exists("local"))

    def test_offline_account_failure_does_not_load_stale_timer_with_or_without_marker(self):
        todo = self.folder / "stale.txt"
        todo.write_text("Old tid:stale active:2026-01-01-00-00-00\n")
        self.app.config.last_file = str(todo)
        self.app.config_store.save(self.app.config)
        saved = self.app.config_store.path.read_bytes()

        def sign_in(instance, callback):
            instance.sync_account = Account("test@example.test", "active", "token", "owner")
            callback()

        with patch.dict("os.environ", TODOTIMER_SERVICE_URL="https://test.example",
                        TODOTIMER_FIREBASE_API_KEY="public"), patch.object(App, "manage_sync_account", sign_in), \
                patch.object(App, "run_in_background", lambda self, work, done: done(AccountError("Offline"))), \
                patch("tkinter.messagebox.showerror") as error, \
                patch.object(TodoStore, "load", side_effect=AssertionError):
            for marked in (False, True):
                if marked:
                    todo.with_name("stale.txt.migrated.json").write_text("{}")
                app = self.start("connect")
                self.assertIn("Connect to my private library", self.labels)
                self.assertEqual("Not now, use text files" in self.labels, not marked)
                self.assertTrue(app.migration_blocked)
                self.assertFalse(app.store.items)
                self.assertFalse(app.todo_shadow.shadow_path_for(todo).exists())
                self.assertEqual(app.config_store.path.read_bytes(), saved)
            self.assertEqual(error.call_count, 2)

    def test_join_checks_delayed_marker_and_reports_old_edits_after_offline_restart(self):
        todo, laptop = self.folder / "original.txt", self.folder / "laptop.txt"
        todo.write_text("From the desktop tid:work spent:01:00:00\n")
        laptop.write_bytes(todo.read_bytes())
        self.app.open_file(str(todo))
        owner = Account("test@example.test", "active", "token", "owner")
        self.app.sync_account = owner
        service = MemoryService()

        def sign_in(instance, callback):
            instance.sync_account = owner
            callback()

        with patch.object(App, "run_in_background", lambda self, work, done: done(work())), \
                patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", return_value=True):
            self.app.connect_private_library()
            # Simulate the second profile before Dropbox has delivered its marker.
            self.app.config_store.save(AppConfig(last_file=str(laptop)))
            with patch.dict("os.environ", TODOTIMER_SERVICE_URL=service.service_url,
                            TODOTIMER_FIREBASE_API_KEY="public"), \
                    patch.object(App, "manage_sync_account", sign_in), \
                    patch.object(TodoStore, "load", side_effect=AssertionError):
                app = self.start("connect")
            self.assertTrue(app.store.private_library)
            self.assertFalse(app.legacy_review)
            marker = self.folder / "laptop.txt.migrated.json"
            marker.write_bytes((self.folder / "original.txt.migrated.json").read_bytes())
            app = self.start()
            self.assertFalse(app.legacy_review)
            laptop.write_text("Old client edited this tid:work\n")
            app = self.start()
        self.assertIn(str(laptop), app.legacy_review)
        self.assertTrue(app.legacy_review_button.grid_info())
        self.assertEqual(app.store.get_by_id("work").description, "From the desktop")
        self.assertEqual(len(json.loads(service.slot["history"])), 1)

    def test_paused_desktop_cannot_start_a_saved_but_unclaimed_import(self):
        app = self.app
        service = MemoryService()
        app.upgrade_mode = "paused"
        app.sync_account = Account("test@example.test", "active", "token", "owner")
        app.config.pending_private = {"service": service.service_url, "uid": "owner"}
        with patch.object(app, "run_in_background", side_effect=lambda work, done: done(work())), \
                patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesnocancel", return_value=True), \
                patch("tkinter.messagebox.showerror") as error:
            app.connect_private_library()
        self.assertIn("upgrades are paused", error.call_args.args[1])
        self.assertIsNone(service.slot)
        self.assertTrue(app.config.pending_private)


class AccountDesktopTest(DesktopFixture):
    def test_background_sync_opt_in_backoff_and_access_loss(self):
        app = self.app
        app.open_sqlite(self.folder / "source.sqlite3", action="new")
        owner = Account("tester@example.test", "active", "test-token", "tester")
        app.sync_account = owner
        service = MemoryService()
        clock = Mock(return_value=0)
        with patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", side_effect=[True, False, True]), \
                patch.dict(App.sync_now.__globals__, monotonic=clock), \
                patch.object(app, "run_in_background", side_effect=lambda work, done: done(work())) as run:
            app.connect_private_library()
            run.reset_mock()
            app.sync_if_due()
            run.assert_not_called()
            app.background_sync_var.set(True)
            app.toggle_background_sync()
            self.assertFalse(app.store.background_sync)
            app.background_sync_var.set(True)
            app.toggle_background_sync()
            self.assertTrue(open_library(app.store.path).background_sync)
            app.sync_if_due()
            app.sync_if_due()
            self.assertEqual(run.call_count, 1)
            clock.return_value = 60
            app.sync_if_due()
            self.assertEqual(run.call_count, 2)
            app.quick_add_var.set("Offline tid:first")
            app.quick_add()
            run.side_effect = lambda work, done: done(AccountError("Offline"))
            app.sync_if_due()
            self.assertIn("offline", app.todo_status_var.get())
            self.assertIn("pending", app.todo_status_var.get())
            self.assertTrue(app.store.sync_pending)
            app.sync_if_due()
            self.assertEqual(run.call_count, 3)
            clock.return_value = 65
            run.side_effect = lambda work, done: done(SignInRequired("Suspended"))
            app.sync_if_due()
            self.assertIsNone(app.sync_account)
            self.assertIn("access paused", app.todo_status_var.get())
            clock.return_value = 3600
            app.sync_if_due()
            self.assertEqual(run.call_count, 4)
            self.assertTrue(open_library(app.store.path).sync_pending)
            app.sync_account = owner
            run.side_effect = lambda work, done: done(work())
            app.sync_now()
            self.assertFalse(app.store.sync_pending)
            app.background_sync_var.set(False)
            app.toggle_background_sync()
            self.assertFalse(open_library(app.store.path).background_sync)

    def test_private_sync_review_dialog_and_delete(self):
        app = self.app
        app.open_sqlite(self.folder / "source.sqlite3", action="new")
        app.quick_add_var.set("Original tid:t")
        app.quick_add()
        owner = Account("tester@example.test", "active", "test-token", "tester")
        app.sync_account = owner
        service = MemoryService()
        with patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", return_value=True), \
                patch.object(app, "run_in_background", side_effect=lambda work, done: done(work())):
            app.connect_private_library()
            other = open_library(join_library(self.folder / "other.sqlite3", service.slot, service, owner))
            other.update_item("t", description="Remote description")
            other.save()
            request = prepare_sync(other, service, owner)
            reply = service.sync(owner, {"action": "sync", "library": request.library_id,
                                         "batch": request.batch}, private=True)
            apply_sync(other, request, reply)
            app.store.update_item("t", description="Local description", priority="AA")
            app.store.save()
            app.sync_now()
            self.assertFalse(app.store.sync_pending)
            self.assertIn("Review: 1", app.todo_status_var.get())
            self.assertEqual(app.tools_menu.entrycget("Review sync changes...", "state"), "normal")

            def edit(dialog):
                self.assertEqual(dialog.text.get("1.0", "end-1c"), "Local description\nRemote description")
                dialog.text.delete("1.0", "end")
                dialog.text.insert("1.0", "Reviewed +project")
                for child in dialog.winfo_children():
                    for button in child.winfo_children():
                        if button.cget("text") == "Save description":
                            button.invoke()
                            return
                self.fail("Missing save button")

            with patch.object(app.root, "wait_window", side_effect=edit):
                app.review_sync_changes()
            self.assertEqual(app.store.get_by_id("t").description, "Reviewed +project")
            self.assertTrue(app.store.sync_pending)
            self.assertFalse(app.store.review_count)
            app.sync_now()
            app.tree.selection_set("t")
            app.delete_selected()
            self.assertIsNone(app.deleted_task)
            self.assertFalse(app.store.items)
            app.sync_now()
            self.assertEqual(json.loads(service.slot["history"])[-1]["changes"][0]["kind"], "tombstones")

    def test_lost_publication_reply_and_missing_candidate_offer_download_not_import(self):
        app = self.app
        todo = self.folder / "source.txt"
        todo.write_text("Winner tid:source spent:01:00:00\n")
        app.open_file(str(todo))
        owner = Account("tester@example.test", "active", "secret", "tester")
        app.sync_account = owner
        service = MemoryService()

        def lose_reply(work, done):
            result = work()
            done(AccountError("Offline") if result["state"] == "published" else result)

        with patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", return_value=True), \
                patch("tkinter.messagebox.showerror") as error, \
                patch.object(app, "run_in_background", side_effect=lose_reply):
            app.connect_private_library()
            error.assert_called_once()
        saved = app.config_store.load().pending_private
        self.assertEqual(saved["manifest"], service.slot["manifest"])
        Path(saved["path"]).unlink()
        todo.write_text("Changed locally tid:other\n")
        app = self.restart()
        app.sync_account = owner
        with patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", return_value=True) as confirm, \
                patch.object(app, "run_in_background", side_effect=lambda work, done: done(work())), \
                patch.object(TodoStore, "load", side_effect=AssertionError):
            app.connect_private_library()
        self.assertIn("missing", confirm.call_args.args[1])
        self.assertEqual(app.store.get_by_id("source").time_spent_seconds, 3600)
        self.assertFalse(app.config_store.load().pending_private)
        self.assertFalse(app.tree.exists("other"))

    def test_publish_and_sync_existing_text_then_reopen_offline(self):
        app = self.app
        todo = self.folder / "work.txt"
        todo.write_text("Local tid:local spent:01:00:00\n")
        app.open_file(str(todo))
        app.sync_account = Account("tester@example.test", "active", "secret", "tester")
        service = MemoryService()
        with patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", side_effect=[False, True]), \
                patch.object(app, "run_in_background", side_effect=lambda work, done: done(work())):
            app.connect_private_library()
            self.assertIsNone(service.slot)
            self.assertFalse(app.config.pending_private)
            self.assertFalse((self.folder / "work.txt.migrated.json").exists())
            app.connect_private_library()
            self.assertTrue(app.store.private_library)
            self.assertFalse(app.config.pending_private)
            app.quick_add_var.set("After publication tid:second")
            app.quick_add()
            app.sync_now()
            self.assertEqual(len(json.loads(service.slot["history"])), 2)
        self.assertNotIn("secret", app.config_store.path.read_text())
        with patch("todo_account.AccountClient.from_environment", side_effect=AssertionError):
            app = self.restart()
        self.assertTrue(app.store.private_library)
        self.assertEqual(app.store.get_by_id("local").time_spent_seconds, 3600)
        self.assertTrue(app.tree.exists("second"))

    def test_startup_checks_account_before_loading_stale_timer_or_touching_shadow(self):
        app = self.app
        app.open_sqlite(self.folder / "original.sqlite3", action="new")
        app.quick_add_var.set("Published tid:original")
        app.quick_add()
        owner = Account("tester@example.test", "active", "secret", "tester")
        app.sync_account = owner
        service = MemoryService()
        with patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", return_value=True), \
                patch.object(app, "run_in_background", side_effect=lambda work, done: done(work())):
            app.connect_private_library()
        stale = self.folder / "stale.txt"
        stale.write_text("Stale tid:stale active:2026-01-01-00-00-00\n")
        app.config.sqlite_file = app.config.sqlite_library_id = ""
        app.config.last_file = str(stale)
        app.config_store.save(app.config)

        def sign_in(instance, callback):
            instance.sync_account = owner
            callback()

        with patch.dict("os.environ", {"TODOTIMER_SERVICE_URL": service.service_url,
                                       "TODOTIMER_FIREBASE_API_KEY": "public"}), \
                patch.object(App, "manage_sync_account", sign_in), \
                patch("todo_account.AccountClient.from_environment", return_value=service), \
                patch("tkinter.messagebox.askyesno", return_value=True) as confirm, \
                patch.object(App, "run_in_background", lambda self, work, done: done(work())), \
                patch.object(TodoStore, "load", side_effect=AssertionError), \
                patch.object(App, "recover_left_running_timer", side_effect=AssertionError):
            app = self.restart()
        self.assertIn("differ", confirm.call_args.args[1])
        self.assertTrue(app.store.private_library)
        self.assertFalse(app.store.running_items())
        self.assertTrue(app.tree.exists("original"))
        self.assertFalse(app.todo_shadow.shadow_path_for(stale).exists())

    def test_manual_sync_requires_consent_and_keeps_a_failed_push_pending(self):
        app = self.app
        app.open_sqlite(self.folder / "pilot.sqlite3", action="new")
        app.sync_account = Account("tester@example.test", "active", "test-token", "tester")
        client = Mock(service_url="https://test.example")
        history = []
        client.sync.side_effect = lambda account, batch: exchange(history, batch)
        with patch("todo_account.AccountClient.from_environment", return_value=client), \
                patch.object(app, "run_in_background") as run, \
                patch("tkinter.messagebox.askyesno", side_effect=[False, True]) as prompt:
            app.sync_now()
            run.assert_not_called()
            self.assertFalse(app.store.sync_connected)
            app.sync_now()
            self.assertTrue(app.account_request_running)
            client.sync.assert_not_called()
            work, done = run.call_args.args
            done(work())
            self.assertTrue(app.store.sync_connected)
            self.assertIn("Test sync", app.todo_status_var.get())
            app.quick_add_var.set("Synthetic tid:example")
            app.quick_add()
            app.sync_now()
            work, done = run.call_args.args
            with patch("tkinter.messagebox.showerror") as error:
                done(AccountError("Offline"))
                error.assert_called_once()
            app.update_connection_status()
            self.assertIn("pending", app.todo_status_var.get())
            self.assertFalse(app.account_request_running)
            app.sync_now()
            retry, done = run.call_args.args
            self.assertEqual(retry.args, work.args)
            done(retry())
            self.assertEqual(len(history), 1)
            self.assertFalse(app.store.sync_pending)
            self.assertIn("sent 1", app.status_var.get())
            self.assertEqual(prompt.call_count, 2)

    def test_switching_lists_during_sync_does_not_connect_either_list(self):
        app = self.app
        first = self.folder / "first.sqlite3"
        app.open_sqlite(first, action="new")
        app.sync_account = Account("tester@example.test", "active", "token", "tester")
        with patch("todo_account.AccountClient.from_environment", return_value=Mock(service_url="test")), \
                patch.object(app, "run_in_background") as run, \
                patch("tkinter.messagebox.askyesno", return_value=True):
            app.sync_now()
            app.open_sqlite(self.folder / "other.sqlite3", action="new")
            run.call_args.args[1]({"cursor": 0, "batches": []})
        self.assertFalse(app.store.sync_connected)
        self.assertFalse(open_library(first).sync_connected)
        self.assertFalse(app.account_request_running)

    def test_manual_sync_never_sends_text_or_existing_local_tasks(self):
        app = self.app
        app.sync_account = Account("tester@example.test", "active", "token", "tester")
        with patch.object(app, "run_in_background") as run, patch("tkinter.messagebox.showinfo") as info:
            app.sync_now()
            app.open_sqlite(self.folder / "existing.sqlite3", action="new")
            app.quick_add_var.set("Do not upload tid:private")
            app.quick_add()
            app.sync_now()
            run.assert_not_called()
            self.assertEqual(info.call_count, 2)

    def test_sign_in_activate_and_sign_out_leave_no_saved_credentials(self):
        app = self.app
        app.open_sqlite(self.folder / "local.sqlite3", action="new")
        app.quick_add_var.set("Local only tid:local")
        app.quick_add(start=True)
        email, password, token, code = "tester@example.test", "test-password", "test-token", "test-code"
        client = Mock()
        pending = Account(email, "activation_required", token)
        client.sign_in.return_value = pending
        client.check_access.return_value = Account(email, "active", token)
        actions = iter([("Sign in", [email, password]), ("Activate", [code]), ("Sign out", [])])

        def respond(dialog):
            action, values = next(actions)
            body, = dialog.winfo_children()
            entries = [w for w in body.winfo_children() if w.winfo_class() == "TEntry"]
            for entry, value in zip(entries, values, strict=True):
                if value != email:
                    self.assertEqual(entry.cget("show"), "*")
                entry.insert(0, value)
            buttons = next(w for w in body.winfo_children() if w.winfo_class() == "TFrame")
            next(b for b in buttons.winfo_children() if b.cget("text") == action).invoke()

        with patch("todo_account.AccountClient.from_environment", return_value=client), \
                patch.object(app.root, "wait_window", respond), \
                patch.object(app, "run_in_background", side_effect=lambda work, done: done(work())):
            app.manage_sync_account()
            client.sign_in.assert_called_once_with(email, password)
            client.check_access.assert_called_once_with(pending, code)
            self.assertEqual(app.sync_account.status, "active")
            app.save_current_config()
            for path in self.folder.rglob("*"):
                if path.is_file():
                    contents = path.read_bytes()
                    for value in (email, password, token, code):
                        self.assertNotIn(value.encode(), contents, path.name)
            app.manage_sync_account()
        self.assertIsNone(app.sync_account)
        self.assertEqual(app.store.running_items()[0].id, "local")

    def test_unavailable_service_does_not_interrupt_a_text_timer(self):
        app = self.app
        todo = self.folder / "todo.txt"
        todo.write_text("Local only tid:local\n", encoding="utf-8")
        app.open_file(str(todo))
        app.tree.selection_set("local")
        app.toggle_timer_selected()
        original = todo.read_bytes()
        app.sync_account = Account("tester@example.test", "active", "test-token")
        dialog = Mock(action=Mock())
        with patch("todo_account.AccountClient.from_environment", return_value=Mock()), \
                patch.dict(App.manage_sync_account.__globals__, SyncAccountDialog=Mock(return_value=dialog)), \
                patch.object(app.root, "wait_window"), \
                patch.object(app, "run_in_background") as run, patch("tkinter.messagebox.showerror") as error:
            app.manage_sync_account()
            self.assertTrue(app.account_request_running)
            app.manage_sync_account()
            run.assert_called_once()
            run.call_args.args[1](AccountError("Offline"))
            error.assert_called_once()
        self.assertFalse(app.account_request_running)
        self.assertEqual(app.store.running_items()[0].id, "local")
        self.assertEqual(todo.read_bytes(), original)


class SQLiteDesktopTest(DesktopFixture):
    def setUp(self):
        super().setUp()
        self.database = self.folder / "library.sqlite3"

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

    def test_keep_text_remembers_this_list_but_still_allows_a_later_upgrade(self):
        todo = self.folder / "work.txt"
        todo.write_text("Meeting tid:work spent:00:05:00\n", encoding="utf-8")
        self.app.open_file(str(todo))
        with patch.object(self.app.root, "wait_window", lambda dialog: dialog.finish("keep")):
            app = self.restart()
        self.assertEqual(app.config_store.load().keep_text_files, [str(todo)])
        self.assertFalse((self.folder / "local").exists())
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        with patch.object(app.root, "wait_window", side_effect=AssertionError):
            app = self.restart()
        self.assertEqual(app.store.path, todo)
        with patch.object(app.root, "wait_window", lambda dialog: dialog.finish("upgrade")), \
                patch("tkinter.filedialog.asksaveasfilename", side_effect=AssertionError):
            app.file_menu.invoke("Upgrade this list...")
        self.assertIsInstance(app.store, SQLiteStore)
        self.assertEqual(app.store.get_by_id("work").time_spent_seconds, 300)
        self.assertEqual(app.file_menu.entrycget("Upgrade this list...", "state"), "disabled")

    def test_dismissing_upgrade_defers_it_and_a_missing_archive_keeps_text_active(self):
        todo = self.folder / "work.txt"
        todo.write_text("Still here tid:work\n", encoding="utf-8")
        archive = self.folder / "missing.txt"
        self.app.open_file(str(todo))
        self.app.config.archive_file = str(archive)
        self.app.config_store.save(self.app.config)
        with patch.object(self.app.root, "wait_window", lambda dialog: dialog.destroy()):
            app = self.restart()
        self.assertEqual(app.config.keep_text_files, [])
        self.assertFalse((self.folder / "local").exists())
        with patch.object(app.root, "wait_window", lambda dialog: dialog.finish("upgrade")), \
                patch("tkinter.messagebox.showerror") as error:
            app = self.restart()
        error.assert_called_once()
        self.assertIn("text files are still in use", error.call_args.args[1])
        self.assertEqual(app.store.path, todo)
        self.assertTrue(app.tree.exists("work"))
        self.assertFalse(app.config_store.load().sqlite_file)
        self.assertFalse(list(self.folder.glob("*.migrated.json")))

    def test_failed_verification_does_not_switch_or_protect_the_list(self):
        todo = self.folder / "work.txt"
        todo.write_text("Planning tid:work spent:120s\n", encoding="utf-8")
        self.app.open_file(str(todo))
        before = todo.read_bytes()
        with patch.object(self.app.root, "wait_window", lambda dialog: dialog.finish("upgrade")), \
                patch("todo_upgrade._verify_import", side_effect=ValueError("Task mismatch")), \
                patch("tkinter.messagebox.showerror") as error:
            app = self.restart()
        self.assertIn("Task mismatch", error.call_args.args[1])
        self.assertEqual(app.store.path, todo)
        self.assertEqual(app.store.get_by_id("work").time_spent_seconds, 120)
        self.assertEqual(todo.read_bytes(), before)
        self.assertFalse(app.config_store.load().pending_migration)
        self.assertFalse(app.config.sqlite_file)
        self.assertFalse(list(self.folder.glob("*.migrated.json")))
        self.assertFalse(list((self.folder / "local").glob("*.sqlite3")))

    def test_upgrade_recovers_a_timer_left_running_at_close_exactly_once(self):
        todo = self.folder / "work.txt"
        start = format_timestamp(datetime.now() - timedelta(minutes=5))
        todo.write_text(f"Writing tid:work active:{start}\n", encoding="utf-8")
        self.app.open_file(str(todo))
        self.app.save_close_state()
        prompts = []

        def respond(dialog):
            prompts.append(type(dialog).__name__)
            if len(prompts) == 1:
                dialog.finish("upgrade")
            else:
                dialog._finish("stop_at_close")

        with patch.object(self.app.root, "wait_window", respond), \
                patch("tkinter.messagebox.askyesno", side_effect=AssertionError):
            app = self.restart()
            app = self.restart()
        self.assertEqual(prompts, ["UpgradeListDialog", "RunningTimerRecoveryDialog"])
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
        with patch.object(self.app.root, "wait_window", lambda dialog: dialog.finish("upgrade")):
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

        def respond(dialog):
            if isinstance(dialog, App.__init__.__globals__["UpgradeListDialog"]):
                dialog.finish("upgrade")
            else:
                dialog._finish("stop_at_close")

        with patch.object(self.app.root, "wait_window", respond):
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
                patch.object(App, "_current_idle_seconds", return_value=0), \
                patch.object(app.root, "wait_window", lambda dialog: dialog.finish("upgrade")), \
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
        self.assertRegex(snapshot.name, r"^work_backup_\d{4}(_\d{2}){5}\.sqlite3$")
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
        app.open_file(str(todo))
        app.open_sqlite(self.database, action="convert")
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
        app.open_file(str(todo))
        app.open_sqlite(self.database, action="convert")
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
        app.open_file(str(todo))
        app.open_sqlite(self.database, action="convert")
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
        app.open_file(str(todo))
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
        app.open_file(str(todo))
        self.assertTrue(app.tree.exists("old"))
        self.assertEqual(app.config.sqlite_file, "")

    def test_promotion_interrupted_before_publication_resumes_the_confirmed_attempt(self):
        app = self.app
        todo = self.folder / "trial.txt"
        todo.write_text("Task without ID\n", encoding="utf-8")
        app.open_file(str(todo))
        with patch.dict(App.open_sqlite.__globals__, promote_upgrade=Mock(side_effect=InterruptedError)), \
                patch("tkinter.messagebox.showerror") as error:
            app.open_sqlite(self.database, action="convert")
        error.assert_called_once()
        self.assertTrue(app.config_store.load().pending_migration)
        self.assertFalse(self.database.exists())
        self.assertIsNone(app.store.path)
        with patch("todo_upgrade.import_files", side_effect=AssertionError):
            app = self.restart()
        self.assertEqual(len(app.store.items), 1)
        self.assertTrue(todo.with_name("trial.txt.migrated.json").is_file())
        self.assertFalse(app.config_store.load().pending_migration)

    def test_failed_marker_is_retried_before_work_can_resume(self):
        app = self.app
        todo = self.folder / "trial.txt"
        todo.write_text("Keep tid:k\n", encoding="utf-8")
        app.open_file(str(todo))
        with patch.dict(App.open_sqlite.__globals__, mark_converted_list=Mock(side_effect=PermissionError)), \
                patch("tkinter.messagebox.showerror") as error:
            app.open_sqlite(self.database, action="convert")
        error.assert_called_once()
        self.assertTrue(app.config_store.load().pending_migration)
        self.assertIsNone(app.store.path)
        self.assertTrue(self.database.is_file())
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
        app.open_file(str(todo))
        app.set_archive_file(str(archive))
        app.open_sqlite(self.database, action="convert")
        other = self.folder / "other.txt"
        other.write_text("x Private tid:c\n", encoding="utf-8")
        app.open_file(str(other))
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
                patch.object(App, "recover_left_running_timer") as recovery:
            restarted = App()
            restarted.finish_startup_after_window_is_visible(True)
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
