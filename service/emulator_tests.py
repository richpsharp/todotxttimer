"""End-to-end account tests. Run only through the documented local emulators."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from io import StringIO
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
import uuid

from firebase_admin import auth, firestore, get_app
from werkzeug.serving import make_server

from todo_account import AccountClient, AccountError, SignInRequired
from todo_core import AppConfig, TodoStore, format_timestamp
from todo_enrollment import activate_import, join_library, prepare_import, publish_import
from todo_library import open_library
from todo_sync import apply_sync, prepare_sync
from . import admin
from .api import create_app


class AccountServiceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("TODOTIMER_FIREBASE_PROJECT") != "demo-todotimertxt":
            raise RuntimeError("Use the demo project only.")
        cls.api = create_app()
        cls.db = firestore.client()
        cls.server = make_server("127.0.0.1", 0, cls.api, threaded=True)
        thread = Thread(target=cls.server.serve_forever)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.client = AccountClient("http://127.0.0.1:5000", "demo")
        self.client.service_url = f"http://127.0.0.1:{self.server.server_port}"
        self.email = f"{uuid.uuid4().hex}@example.test"
        self.password = secrets.token_urlsafe(20)
        self.user = auth.create_user(email=self.email, password=self.password, email_verified=True)
        self.account = self.client.sign_in(self.email, self.password)
        self.assertEqual(self.account.status, "activation_required")

    def operator(self, *args):
        """Run the operator CLI against this test's Firebase app, capturing its output."""
        output = StringIO()
        with patch.object(admin, "connect", return_value=(get_app(), self.db)), \
                patch("sys.argv", ["admin", *args]), redirect_stdout(output):
            admin.main()
        return output.getvalue()

    def test_two_accounts_racing_for_one_code(self):
        email = f"{uuid.uuid4().hex}@example.test"
        auth.create_user(email=email, password=self.password, email_verified=True)
        other = self.client.sign_in(email, self.password)
        reference, code = admin.issue_code(self.db, None, 1)
        ready = Barrier(2)

        def redeem(account):
            ready.wait(timeout=5)
            try:
                return self.client.check_access(account, code).status
            except AccountError as error:
                self.assertIn("unavailable for this account", str(error))
                return self.client.check_access(account).status

        with ThreadPoolExecutor(max_workers=2) as workers:
            states = list(workers.map(redeem, [self.account, other]))
        self.assertCountEqual(states, ["active", "activation_required"])
        record = self.db.collection("activation_codes").document(reference).get().to_dict()
        self.assertEqual(record["status"], "redeemed")
        self.assertNotIn(code, str(record))
        grants = [self.db.collection("accounts").document(user.uid).get().exists
                  for user in (self.user, auth.get_user_by_email(email))]
        self.assertEqual(sum(grants), 1)

    def test_another_device_retry_suspension_and_reactivation(self):
        output = self.operator("issue", "--email", self.email.upper(), "--days", "2")
        code = output.splitlines()[1].split(": ")[1]
        self.assertEqual(self.client.check_access(self.account, code).status, "active")
        self.assertEqual(self.client.check_access(self.account, code).status, "active")
        second = self.client.sign_in(self.email, self.password)
        self.assertEqual(second.status, "active")
        other_ref, other_code = admin.issue_code(self.db, None, 1)
        self.assertEqual(self.client.check_access(second, other_code).status, "active")
        self.operator("suspend", self.user.uid)
        self.assertIn(f"{self.user.uid}\t{self.email}\tsuspended", self.operator("list"))
        self.assertEqual(self.client.check_access(second).status, "suspended")
        self.assertEqual(self.client.check_access(self.account, other_code).status, "suspended")
        self.assertEqual(self.db.collection("activation_codes").document(other_ref).get().get("status"),
                         "unused")
        self.operator("reactivate", self.user.uid)
        self.assertEqual(self.client.check_access(second).status, "active")
        auth.update_user(self.user.uid, disabled=True)
        with self.assertRaises(AccountError):
            self.client.check_access(second)

    def test_invalid_expired_revoked_and_wrong_email_codes(self):
        expired_ref, expired = admin.issue_code(self.db, None, 1)
        self.db.collection("activation_codes").document(expired_ref).update({
            "expires_at": datetime.now(timezone.utc) - timedelta(seconds=1),
        })
        revoked_ref, revoked = admin.issue_code(self.db, None, 1)
        self.operator("revoke", revoked_ref)
        bound_ref, bound = admin.issue_code(self.db, "elsewhere@example.test", 1)
        for code in ("unknown", expired, revoked, bound):
            with self.assertRaisesRegex(AccountError, "unavailable"):
                self.client.check_access(self.account, code)
        self.assertEqual(self.client.check_access(self.account).status, "activation_required")
        self.assertEqual(self.db.collection("activation_codes").document(bound_ref).get().get("status"),
                         "unused")

    def test_verified_email_and_caller_identity_are_required(self):
        api = self.api.test_client()
        self.assertEqual(api.get("/v1/account").status_code, 401)
        self.assertEqual(api.get("/v1/account", headers={"Authorization": "Bearer invalid"}).status_code, 401)
        email = f"{uuid.uuid4().hex}@example.test"
        auth.create_user(email=email, password=self.password)
        unverified = self.client.sign_in(email, self.password)
        self.assertEqual(unverified.status, "verify_email")
        _, code = admin.issue_code(self.db, None, 1)
        self.assertEqual(self.client.check_access(unverified, code).status, "verify_email")
        headers = {"Authorization": "Bearer " + self.account.token}
        self.assertEqual(api.post("/v1/activate", json={"uid": "other", "code": code},
                                  headers=headers).status_code, 400)
        self.assertEqual(api.get("/v1/account?uid=other", headers=headers).status_code, 400)
        self.assertEqual(api.get("/v1/account/other", headers=headers).status_code, 404)
        self.assertEqual(self.client.check_access(self.account, code).status, "active")

    def test_even_an_activated_client_cannot_read_or_write_firestore_directly(self):
        _, code = admin.issue_code(self.db, None, 1)
        self.client.check_access(self.account, code)
        for method in ("GET", "PATCH"):
            connection = HTTPConnection("127.0.0.1:8080", timeout=5)
            self.addCleanup(connection.close)
            connection.request(
                method, "/v1/projects/demo-todotimertxt/databases/(default)/documents/accounts/"
                + self.user.uid, b'{"fields":{}}' if method == "PATCH" else None,
                {"Authorization": "Bearer " + self.account.token, "Content-Type": "application/json"},
            )
            self.assertEqual(connection.getresponse().status, 403)

    def test_manual_sync_two_devices_lost_acknowledgment_and_private_access(self):
        _, code = admin.issue_code(self.db, self.email, 1)
        owner = self.client.check_access(self.account, code)
        second = self.client.sign_in(self.email, self.password)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        desktop = open_library(Path(directory.name) / "desktop.sqlite3", create=True)
        laptop = open_library(Path(directory.name) / "laptop.sqlite3", create=True)

        def sync(store, account):
            request = prepare_sync(store, self.client, account, connect=True)
            reply = self.client.sync(account, request.batch)
            return apply_sync(store, request, reply)

        self.assertEqual(self.client.sync(owner, {
            "operation": "a" * 32, "cursor": 0, "changes": [],
        }), {"cursor": 0, "batches": []})
        self.assertEqual(sync(desktop, owner), (0, 0))
        start = datetime(2026, 8, 1, 9, tzinfo=timezone.utc)
        end = start + timedelta(hours=1)
        desktop.add_from_text("Synthetic +test tid:task")
        desktop.save(start_tid="task", now=start)
        desktop.save(stop=True, now=end)
        desktop.sessions.adjust("task", 300, "Test", end)
        request = prepare_sync(desktop, self.client, owner)
        lost = self.client.sync(owner, request.batch)
        self.assertEqual(lost["cursor"], 1)
        desktop = open_library(desktop.path)
        self.assertEqual(prepare_sync(desktop, self.client, owner), request)
        self.assertEqual(self.client.sync(owner, request.batch), lost)
        self.assertEqual(sync(desktop, owner), (3, 0))
        with self.assertRaisesRegex(AccountError, "conflict"):
            self.client.sync(owner, {**request.batch, "changes": request.batch["changes"][:1]})
        self.assertEqual(sync(laptop, second), (0, 3))
        self.assertEqual(laptop.get_by_id("task").time_spent_seconds, 3900)
        laptop.add_from_text("Other tid:other")
        laptop.save(start_tid="task", now=end)
        laptop.save(stop=True, now=end + timedelta(hours=2))
        laptop.sessions.adjust("task", -60, "Correction", end + timedelta(hours=2))
        self.assertEqual(sync(laptop, second), (4, 0))
        self.assertEqual(sync(desktop, owner), (0, 4))
        self.assertEqual(desktop.get_by_id("task").time_spent_seconds, 11040)
        self.assertEqual(desktop.get_by_id("other").description, "Other")
        self.assertEqual(sync(laptop, second), (0, 0))

        # Other accounts have independent cursors and cannot select this user's path.
        email = f"{uuid.uuid4().hex}@example.test"
        auth.create_user(email=email, password=self.password, email_verified=True)
        other = self.client.sign_in(email, self.password)
        pull = {"operation": "b" * 32, "cursor": 0, "changes": []}
        headers = {"Authorization": "Bearer " + other.token}
        api = self.api.test_client()
        self.assertEqual(api.post("/v1/pilot/sync", headers=headers, json=pull).status_code, 403)
        _, other_code = admin.issue_code(self.db, email, 1)
        other = self.client.check_access(other, other_code)
        self.assertEqual(self.client.sync(other, pull), {"cursor": 0, "batches": []})
        self.assertEqual(api.post("/v1/pilot/sync", headers=headers,
                                  json={**pull, "uid": owner.uid}).status_code, 400)
        self.operator("suspend", owner.uid)
        for batch in (pull, request.batch):
            with self.assertRaisesRegex(AccountError, "access denied"):
                self.client.sync(owner, batch)
        self.operator("reactivate", owner.uid)
        self.assertEqual(self.client.sync(second, pull)["cursor"], 2)

    def test_two_stale_imports_race_then_join_one_private_library(self):
        _, code = admin.issue_code(self.db, self.email, 1)
        owner = self.client.check_access(self.account, code)
        second = self.client.sign_in(self.email, self.password)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        devices = []
        for name, account in (("desktop", owner), ("laptop", second)):
            todo = root / f"{name}.txt"
            todo.write_text(f"From {name} tid:t spent:01:00:00\n")
            archive = root / f"{name}-archive.txt"
            archive.write_text("x 2026-01-01 Done tid:a spent:00:15:00\n")
            store = TodoStore()
            store.load(todo)
            config = AppConfig(last_file=str(todo), archive_file=str(archive))
            journal, _ = prepare_import(store, root / f"{name}.sqlite3", config, self.client, account)
            devices.append((journal, account))
        ready = Barrier(2)

        def claim(device):
            journal, account = device
            ready.wait(timeout=5)
            try:
                return self.client.sync(account, {"action": "claim", "manifest": journal["manifest"]},
                                        private=True)
            except AccountError as exc:
                self.assertIn("changed", str(exc))
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(claim, devices))
        self.assertEqual(results.count(None), 1)
        loser = results.index(None)
        journal, importer = devices[1 - loser]
        other = devices[loser][1]
        state = self.client.sync(other, {"action": "status"}, private=True)
        self.assertEqual(state["state"], "preparing")
        self.assertNotIn("history", state)
        with self.assertRaisesRegex(AccountError, "changed"):
            publish_import(devices[loser][0], self.client, other)
        published = publish_import(journal, self.client, importer)
        self.assertEqual(publish_import(journal, self.client, importer), published)
        desktop = open_library(activate_import(journal, published))
        laptop = open_library(join_library(root / "joined.sqlite3", published, self.client, other))
        self.assertEqual(laptop.sessions.library_id, desktop.sessions.library_id)
        self.assertEqual(laptop.get_by_id("t").description, desktop.get_by_id("t").description)
        self.assertEqual(laptop.get_by_id("t").time_spent_seconds, 3600)
        self.assertEqual([item.time_spent_seconds for item in laptop.archived_items()], [900])
        self.assertEqual(self.client.sync(other, {"action": "status"}, private=True), published)
        self.operator("suspend", owner.uid)
        with self.assertRaisesRegex(AccountError, "access denied"):
            self.client.sync(other, {"action": "status"}, private=True)

    def test_private_reconnect_suspension_replay_and_deletion(self):
        """Exercise the roadmap example over HTTP with independent sign-ins and files."""
        _, code = admin.issue_code(self.db, self.email, 1)
        owner = self.client.check_access(self.account, code)
        second = self.client.sign_in(self.email, self.password)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        source = open_library(root / "desktop.sqlite3", create=True)
        source.add_from_text("Original tid:t spent:05:00:00")
        source.save()
        journal, _ = prepare_import(source, source.path, AppConfig(), self.client, owner)
        slot = publish_import(journal, self.client, owner)
        desktop = open_library(activate_import(journal, slot))
        laptop = open_library(join_library(root / "laptop.sqlite3", slot, self.client, second))

        def send(store, account):
            request = prepare_sync(store, self.client, account)
            data = {"action": "sync", "library": request.library_id, "batch": request.batch}
            return request, self.client.sync(account, data, private=True)

        for day, store, hours in ((1, desktop, 1), (2, laptop, 3)):
            start = datetime(2026, 6, day, 10, tzinfo=timezone.utc)
            store.save(start_tid="t", now=start)
            store.save(stop=True, now=start + timedelta(hours=hours))
        desktop.toggle_complete("t")
        desktop.save()
        apply_sync(desktop, *send(desktop, owner))
        self.operator("suspend", owner.uid)
        with self.assertRaises(SignInRequired):
            send(laptop, second)
        queued = prepare_sync(laptop, self.client, second)
        laptop = open_library(laptop.path)
        self.operator("reactivate", owner.uid)
        stale, suffix = send(laptop, second)
        self.assertEqual(stale, queued)
        self.assertIn("ancestors", suffix)
        apply_sync(laptop, stale, suffix)
        lost = send(laptop, second)
        self.assertEqual(send(laptop, second), lost)
        apply_sync(laptop, *lost)
        apply_sync(desktop, *send(desktop, owner))
        for store in (laptop, desktop):
            self.assertTrue(store.get_by_id("t").completed)
            self.assertEqual(store.get_by_id("t").time_spent_seconds, 9 * 3600)
        laptop.delete_item("t")
        laptop.save()
        desktop.update_item("t", description="Offline edit")
        desktop.save()
        apply_sync(laptop, *send(laptop, second))
        apply_sync(desktop, *send(desktop, owner))
        self.assertFalse(desktop.items)
        self.assertEqual(desktop.review_count, 1)
        self.assertFalse(desktop.sync_pending)

    def test_cancelled_attempt_is_fenced_and_takeover_credits_one_interval(self):
        _, code = admin.issue_code(self.db, self.email, 1)
        owner = self.client.check_access(self.account, code)
        other = self.client.sign_in(self.email, self.password)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        todo = root / "active.txt"
        close = datetime.now().astimezone().replace(microsecond=0) - timedelta(minutes=1)
        todo.write_text(f"Work tid:t active:{format_timestamp(close - timedelta(minutes=5))}\n")
        store = TodoStore()
        store.load(todo)
        settings = AppConfig(last_closed_at=format_timestamp(close))
        old, _ = prepare_import(store, root / "old.sqlite3", settings, self.client, owner)
        claim = {"action": "claim", "manifest": old["manifest"]}
        self.client.sync(owner, claim, private=True)
        cancel = {"action": "cancel", "attempt": old["manifest"]["attempt"]}
        self.assertEqual(self.client.sync(owner, cancel, private=True), {"state": "absent"})
        with self.assertRaisesRegex(AccountError, "changed"):
            self.client.sync(owner, claim, private=True)
        journal, _ = prepare_import(store, root / "fresh.sqlite3", settings, self.client, owner)
        slot = publish_import(journal, self.client, owner)
        self.assertEqual(slot["state"], "published")
        self.assertIsNotNone(slot["pending_session"])
        device = open_library(join_library(root / "second.sqlite3", slot, self.client, other))
        self.assertTrue(device.waiting_for_importer)
        action = {"action": "recover", "library": device.sessions.library_id,
                  "session": device.remote_recovery}
        for _ in range(2):
            self.client.sync(other, action, private=True)
        request = prepare_sync(device, self.client, other)
        data = {"action": "sync", "library": device.sessions.library_id, "batch": request.batch}
        apply_sync(device, request, self.client.sync(other, data, private=True))
        self.assertEqual(device.get_by_id("t").time_spent_seconds, 300)
        self.assertFalse(device.waiting_for_importer)
        empty = {"operation": "e" * 32, "changes": [], "cursor": 0}
        self.assertEqual(self.client.sync(other, empty), {"cursor": 0, "batches": []})
        with self.assertRaisesRegex(AccountError, "changed"):
            self.client.sync(owner, {"action": "cancel", "attempt": journal["manifest"]["attempt"]},
                             private=True)
