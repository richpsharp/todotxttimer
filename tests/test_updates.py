"""Check and install updates from disposable Git repositories without a network."""

from pathlib import Path
from runpy import run_path
from shutil import which
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from todo_core import AppConfig, TodoStore

ui = run_path(str(Path(__file__).resolve().parents[1] / "todo_timer.pyw"))
App = ui["TodoTimerApp"]
UpdateSource = ui["UpdateSource"]
git = ui["run_git_command"]


class SourceTest(unittest.TestCase):
    def test_reject_options_paths_credentials_and_refspecs(self):
        for repository in ("", "--upload-pack", ".", "../local", "owner/repo/extra",
                           "https://secret@github.com/user/repo", "file:///repo"):
            with self.subTest(repository=repository), self.assertRaises(ValueError):
                UpdateSource.parse(repository, "main")
        for branch in ("", "--all", "HEAD", "@{-1}", "refs/heads/main", "a:b",
                       "feature/*", "feature/../dev", "a.lock", "a//b"):
            with self.subTest(branch=branch), self.assertRaises(ValueError):
                UpdateSource.parse("origin", branch)

    def test_remote_errors_do_not_expose_credentials(self):
        app = App.__new__(App)
        app.config = AppConfig()
        app.repo_path = Path.cwd()
        app.update_checkout = Mock(return_value=("main", "abc"))
        check = app._check_for_updates_in_background
        remote = "https://user:secret@github.com/owner/repo.git?token=secret"
        commands = Mock(side_effect=[Mock(stdout=remote), RuntimeError(remote)])
        with patch.dict(check.__globals__, run_git_command=commands), \
                self.assertRaises(RuntimeError) as error:
            check(manual=True)
        self.assertIn("github.com/owner/repo.git", str(error.exception))
        self.assertNotIn("secret", str(error.exception))


@unittest.skipUnless(which("git"), "Git is optional")
class UpdateTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.remote = self.root / "upstream"
        self.local = self.root / "app"
        git(self.root, ["init", "-b", "main", str(self.remote)])
        self.original = self.commit(self.remote, "First release")
        git(self.root, ["clone", str(self.remote), str(self.local)])
        self.app = App.__new__(App)
        self.app.config = AppConfig()
        self.app.repo_path = self.local
        self.app.root = Mock()
        self.app.status_var = Mock()
        self.app.store = TodoStore()
        self.app.quick_add_var = Mock()
        self.app.quick_add_var.get.return_value = ""
        self.app.report_running = False
        self.app.save_close_state = Mock()
        self.check = self.app._check_for_updates_in_background

    def commit(self, repo, text):
        """Create a version of the desktop entry point and return its commit ID."""
        (repo / "todo_timer.pyw").write_text(text + "\n", encoding="utf-8")
        git(repo, ["add", "todo_timer.pyw"])
        git(repo, ["-c", "user.name=Tester", "-c", "user.email=test@example.com",
                   "commit", "--no-gpg-sign", "-m", text])
        return git(repo, ["rev-parse", "HEAD"]).stdout.strip()

    def install(self, result):
        """Run real Git commands but replace the final app restart."""
        processes = Mock(run=subprocess.run)
        if sys.platform.startswith("win"):
            processes.CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW
        with patch("tkinter.messagebox.showerror", side_effect=AssertionError), \
                patch("tkinter.messagebox.showwarning", side_effect=AssertionError), \
                patch.dict(App.install_update.__globals__, subprocess=processes):
            self.app.install_update(result)
            processes.Popen.assert_called_once()
        self.assertEqual(git(self.local, ["rev-parse", "HEAD"]).stdout.strip(), result.revision)

    def test_switch_update_and_return_to_main(self):
        git(self.remote, ["switch", "-c", "multiuser"])
        first = self.commit(self.remote, "Preview")
        self.app.config.update_branch = "multiuser"
        with self.assertRaises(RuntimeError):
            self.check(manual=False)
        result = self.check(manual=True)
        self.assertEqual(result.revision, first)
        with patch("tkinter.messagebox.askyesno", return_value=False) as prompt:
            self.app._finish_update_check(result, manual=True)
        for detail in ("origin", "multiuser", first):
            self.assertIn(detail, prompt.call_args.args[1])
        self.assertEqual(self.app.update_checkout("multiuser"), ("main", ""))
        self.install(result)
        self.assertEqual(self.app.update_checkout("main"), ("multiuser", self.original))
        self.assertFalse(self.check(manual=False).revision)
        second = self.commit(self.remote, "Second preview")
        self.install(self.check(manual=False))
        self.app.config.update_branch = "main"
        self.install(self.check(manual=True))
        self.assertEqual(self.app.update_checkout("multiuser"), ("main", second))
        self.assertFalse(git(self.local, ["for-each-ref", "refs/todotimertxt"]).stdout)

    def test_fork_main_does_not_advance_local_main_or_change_origin(self):
        fork = self.root / "fork"
        git(self.root, ["clone", str(self.remote), str(fork)])
        release = self.commit(fork, "Forked release")
        git(self.local, ["remote", "add", "team", str(fork)])
        self.app.config.update_repository = "team"
        self.install(self.check(manual=True))
        self.assertEqual(self.app.update_checkout("main"), ("updates/remote/team/main", self.original))
        self.assertEqual(git(self.local, ["rev-parse", "HEAD"]).stdout.strip(), release)
        self.assertEqual(Path(git(self.local, ["remote", "get-url", "origin"]).stdout.strip()),
                         self.remote)

    def test_local_ahead_and_diverged_never_overwrite_commits(self):
        mine = self.commit(self.local, "Local release")
        self.assertFalse(self.check(manual=True).revision)
        self.commit(self.remote, "Conflicting release")
        with self.assertRaisesRegex(RuntimeError, "cannot fast-forward"):
            self.check(manual=True)
        self.assertEqual(self.app.update_checkout("main"), ("main", mine))

    def test_github_repository_and_nested_branch_use_the_exact_selected_commit(self):
        # Route this repository URL to a local fixture, without contacting GitHub.
        url = "https://github.com/example/todotxttimer.git"
        git(self.local, ["config", f"url.{self.remote.as_uri()}.insteadOf", url])
        git(self.remote, ["switch", "-c", "preview/next"])
        revision = self.commit(self.remote, "Preview build")
        self.app.config.update_repository = "example/todotxttimer"
        self.app.config.update_branch = "preview/next"
        result = self.check(manual=True)
        self.assertEqual(result.revision, revision)
        self.assertEqual(result.repository_label, url)
        self.commit(self.remote, "Changed while user was reading")
        self.install(result)
        self.assertEqual(self.app.update_checkout("main"),
                         ("updates/github/example/todotxttimer/preview/next", self.original))

    def test_missing_source_cannot_install_a_stale_revision(self):
        self.app.config.update_branch = "missing"
        with self.assertRaisesRegex(RuntimeError, "Could not fetch missing"):
            self.check(manual=True)
        self.assertEqual(self.app.update_checkout("main"), ("main", self.original))

    def test_dirty_checkout_and_stale_results_block_install(self):
        self.commit(self.remote, "New release")
        result = self.check(manual=True)
        (self.local / "todo_timer.pyw").write_text("Pending", encoding="utf-8")
        with patch("tkinter.messagebox.showwarning") as warning:
            self.app.install_update(result)
            warning.assert_called_once()
        mine = self.commit(self.local, "Changed during confirmation")
        with patch("tkinter.messagebox.showerror") as error:
            self.app.install_update(result)
            error.assert_called_once()
        self.assertEqual(self.app.update_checkout("main"), ("main", mine))
        self.app.save_close_state.assert_not_called()
