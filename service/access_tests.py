"""Offline checks for pilot authorization and Firestore commit preconditions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock
import unittest
from unittest.mock import Mock, patch

from firebase_admin import firestore
from google.api_core.exceptions import AlreadyExists, FailedPrecondition
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore_v1 import DocumentReference

from todo_sync_protocol import MAX_REQUEST_BYTES
from .access import AccessDenied, account_ref, activate, connect
from .admin import issue_code
from .api import create_app


class AccessTest(unittest.TestCase):
    def setUp(self):
        self.db = firestore.Client(project="demo-todotimertxt", credentials=AnonymousCredentials())

    def test_two_accounts_commit_one_invitation_with_both_preconditions(self):
        version = datetime.now(timezone.utc)
        barrier, lock = Barrier(2), Lock()
        grants = set()

        def read(reference):
            if reference.parent.id == "accounts":
                return Mock(exists=reference.id in grants)
            invitation = Mock(exists=True, update_time=version)
            invitation.to_dict.return_value = {
                "status": "unused", "email": None, "expires_at": version + timedelta(days=1),
            }
            return invitation

        def commit(request, **kwargs):
            invitation, account = request["writes"]
            self.assertEqual(invitation.current_document.update_time, version)
            self.assertIn("exists", account.current_document)
            self.assertFalse(account.current_document.exists)
            uid = account.update.name.split("/")[-1]
            self.assertEqual(invitation.update.fields["redeemed_by"].string_value, uid)
            self.assertEqual(account.update.fields["status"].string_value, "active")
            barrier.wait(timeout=5)
            with lock:
                if grants:
                    raise FailedPrecondition("Stale invitation")
                grants.add(uid)
            return Mock(write_results=[])

        def claim(uid):
            try:
                activate(self.db, uid, uid + "@example.test", "synthetic-invitation")
            except AccessDenied as exc:
                return str(exc)
            return "active"

        # Inspect the real SDK's atomic commit, replacing only remote operations.
        with patch.object(DocumentReference, "get", read), \
                patch.object(self.db._firestore_api, "commit", side_effect=commit), \
                ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(claim, ("one", "two")))
        self.assertCountEqual(results, ["active", "invalid_code"])
        self.assertEqual(len(grants), 1)

    def test_rejected_invitations_never_write_a_grant(self):
        now = datetime.now(timezone.utc)
        db = Mock()
        grant = Mock(exists=False)
        invitation = Mock(exists=True)
        valid = {"status": "unused", "email": None, "expires_at": now + timedelta(days=1)}
        for change in ({"status": "revoked"}, {"expires_at": now}, {"email": "other@example.test"},
                       {"status": "redeemed", "redeemed_by": "other"}):
            with self.subTest(change=change):
                invitation.to_dict.return_value = {**valid, **change}
                db.collection.return_value.document.return_value.get.side_effect = [grant, invitation]
                with self.assertRaisesRegex(AccessDenied, "invalid_code"):
                    activate(db, "one", "one@example.test", "invitation")
        db.batch.assert_not_called()

    def test_recheck_current_grant_after_concurrent_activation_on_another_device(self):
        db = Mock()
        invitation = Mock(exists=True)
        invitation.to_dict.return_value = {
            "status": "unused", "email": "one@example.test",
            "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
        }
        db.batch.return_value.commit.side_effect = AlreadyExists("Grant created elsewhere")
        grant = Mock(exists=True)
        read = db.collection.return_value.document.return_value.get
        for status in ("active", "suspended"):
            grant.get.return_value = status
            read.side_effect = [Mock(exists=False), invitation, grant]
            if status == "active":
                activate(db, "one", "ONE@example.test", "invitation")
            else:
                with self.assertRaisesRegex(AccessDenied, "suspended"):
                    activate(db, "one", "ONE@example.test", "invitation")
        self.assertEqual(db.batch.return_value.commit.call_count, 2)

    def test_reject_mixed_projects_and_invalid_operator_inputs(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "TODOTIMER_FIREBASE_PROJECT"):
                connect()
        with patch.dict("os.environ", {
            "TODOTIMER_FIREBASE_PROJECT": "live-project", "FIREBASE_AUTH_EMULATOR_HOST": "127.0.0.1:9099",
        }):
            with self.assertRaises(RuntimeError):
                connect()
        for uid in ("", "a/b/c", ".."):
            with self.assertRaises(ValueError):
                account_ref(self.db, uid)
        for email, days in [(None, 0), ("", 7), ("no email", 1)]:
            with self.assertRaises(ValueError):
                issue_code(self.db, email, days)

    def test_unverified_or_invalid_identity_cannot_read_or_redeem(self):
        db = Mock()
        with patch("service.api.connect", return_value=("app", db)):
            api = create_app().test_client()
        headers = {"Authorization": "Bearer synthetic"}
        unverified = {"uid": "user", "email": "pilot@example.test", "email_verified": False}
        with patch("service.api.auth.verify_id_token", side_effect=[ValueError(), unverified]):
            self.assertEqual(api.get("/v1/account", headers=headers).status_code, 401)
            response = api.post("/v1/activate", headers=headers, json={"code": "sample"})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json, {"error": "verify_email"})
        db.collection.return_value.document.return_value.get.assert_not_called()
        db.batch.assert_not_called()

    def test_public_endpoint_denies_anonymous_requests_and_limits_body_size(self):
        db = Mock()
        with patch("service.api.connect", return_value=("app", db)):
            api = create_app().test_client()
        self.assertEqual(api.get("/v1/account").json, {"error": "sign_in_required"})
        verified = {"uid": "actual", "email": "tester@example.test", "email_verified": True}
        with patch("service.api.auth.verify_id_token", return_value=verified):
            for route, size in (("/v1/activate", 2048), ("/v1/library", MAX_REQUEST_BYTES),
                                ("/v1/pilot/sync", MAX_REQUEST_BYTES)):
                self.assertEqual(api.post(route, json={}).status_code, 401)
                response = api.post(route, json={"data": "x" * size},
                                    headers={"Authorization": "Bearer test"})
                self.assertEqual(response.status_code, 413)
                self.assertEqual(response.json, {"error": "batch_too_large"})
        db.transaction.assert_not_called()

    def test_api_rechecks_grant_and_does_not_trust_claims_in_the_body(self):
        db = Mock()
        owner = db.collection.return_value.document.return_value
        owner.id = "actual"
        owner.get.return_value.exists = True
        owner.get.return_value.get.side_effect = ["active", "suspended"]
        with patch("service.api.connect", return_value=("app", db)):
            api = create_app().test_client()
        verified = {"uid": "actual", "email": "pilot@example.test", "email_verified": True}
        headers = {"Authorization": "Bearer synthetic"}
        with patch("service.api.auth.verify_id_token", return_value=verified) as verify:
            self.assertEqual(api.get("/v1/account", headers=headers).json["uid"], "actual")
            verify.assert_called_once_with("synthetic", app="app", check_revoked=True)
            self.assertEqual(api.get("/v1/account", headers=headers).json, {"error": "suspended"})
            self.assertEqual(api.post("/v1/activate", headers=headers, json={
                "uid": "another", "code": "sample",
            }).status_code, 400)
            self.assertEqual(api.get("/v1/account?uid=another", headers=headers).status_code, 400)
        db.collection.return_value.document.assert_called_with("actual")
        db.batch.assert_not_called()
