"""Desktop account checks that need neither Firebase nor a network connection."""

from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

from todo_account import Account, AccountClient, AccountError


class AccountClientTest(TestCase):
    def setUp(self):
        self.client = AccountClient("https://pilot.example.test", "public-api-key")
        self.email = "tester@example.test"

    def test_no_configuration_is_local_and_http_is_only_for_the_demo_pair(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(AccountClient.from_environment())
        for url, key in (("http://host", "key"), ("http://127.0.0.1:5000", "live"),
                         ("https://live", "demo"), ("https://user:secret@host", "key")):
            with self.assertRaises(ValueError):
                AccountClient(url, key)
        demo = AccountClient("http://127.0.0.1:5000", "demo")
        self.assertTrue(demo.auth_url.startswith("http://127.0.0.1:9099/"))

    def test_password_goes_only_to_firebase_and_code_only_to_service(self):
        with patch.object(self.client, "_request", side_effect=[
            (200, {"email": self.email, "idToken": "identity-token", "refreshToken": "unused"}),
            (403, {"error": "activation_required"}),
            (200, {"email": self.email, "uid": "tester", "status": "active"}),
        ]) as request:
            account = self.client.sign_in(self.email, "private-password")
            self.assertEqual(account.status, "activation_required")
            account = self.client.check_access(account, "one-time-code")
        sign_in, check, redeem = request.call_args_list
        self.assertTrue(sign_in.args[0].startswith("https://identitytoolkit.googleapis.com/"))
        self.assertEqual(sign_in.args[1]["password"], "private-password")
        self.assertEqual(check.args, ("https://pilot.example.test/v1/account", None, "identity-token"))
        self.assertEqual(redeem.args, ("https://pilot.example.test/v1/activate",
                                       {"code": "one-time-code"}, "identity-token"))
        self.assertEqual(account.status, "active")
        self.assertNotIn("identity-token", repr(account))

    def test_verification_and_failures_do_not_display_tokens_or_remote_messages(self):
        account = Account(self.email, "verify_email", "token")
        with patch.object(self.client, "_request", return_value=(200, {})) as request:
            self.client.send_verification(account)
        self.assertIn("accounts:sendOobCode", request.call_args.args[0])
        self.assertEqual(request.call_args.args[1], {"requestType": "VERIFY_EMAIL", "idToken": "token"})
        for status in (401, 403, 503):
            with patch.object(self.client, "_request", return_value=(status, {"error": "secret"})):
                with self.assertRaises(AccountError) as caught:
                    self.client.check_access(account)
                self.assertNotIn("secret", str(caught.exception))

    def test_redirect_and_offline_errors_never_resend_a_token(self):
        account = Account(self.email, "active", "token")
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 307
        response.read.return_value = b""
        with patch("todo_account.HTTPSConnection", return_value=connection):
            with self.assertRaises(AccountError):
                self.client.check_access(account)
            connection.request.assert_called_once()
            connection.request.side_effect = TimeoutError("secret")
            with self.assertRaisesRegex(AccountError, "Local work"):
                self.client.check_access(account)
        self.assertEqual(connection.close.call_count, 2)

    def test_never_accept_truncated_or_extra_streamed_changes(self):
        account = Account(self.email, "active", "token", "owner")
        header = b'{"cursor":1,"batches":1,"ancestors":1}\n'
        for payload in (b"", header, header + b"{}\n", header + b"{}\n{}",
                        header + b"{}\n{}\n{}\n", b'{"batches":-1}\n'):
            response = BytesIO(payload)
            response.status = 200
            response.headers = Mock()
            response.headers.get_content_type.return_value = "application/x-ndjson"
            with patch("todo_account.HTTPSConnection") as connection:
                connection.return_value.getresponse.return_value = response
                with self.assertRaises(AccountError):
                    self.client.sync(account, {}, private=True)
