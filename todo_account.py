"""Opt-in account client. No access to local storage or admin credentials."""

from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import os
from urllib.parse import quote, urlsplit

from todo_sync_protocol import MAX_REQUEST_BYTES


class AccountError(Exception):
    """A safe-to-display account failure; never contains a remote response or token."""


class SyncPaused(AccountError):
    """A rejected operation needs user intervention, not a scheduled retry."""


class SignInRequired(SyncPaused):
    """Expired or suspended access. Stop sending until the user signs in again."""


@dataclass(frozen=True, slots=True)
class Account:
    """An in-memory Firebase sign-in and its last observed service status."""

    email: str
    status: str
    token: str = field(repr=False)
    uid: str = ""


class AccountClient:
    """Send passwords to Firebase only, and ID tokens to the configured service."""

    def __init__(self, service_url: str, api_key: str):
        self.service_url = service_url.rstrip("/")
        endpoint = urlsplit(self.service_url)
        if self.service_url == "http://127.0.0.1:5000" and api_key == "demo":
            auth_host = "http://127.0.0.1:9099/identitytoolkit.googleapis.com"
        elif (endpoint.scheme == "https" and endpoint.hostname and not endpoint.username
              and not endpoint.password and not endpoint.query and not endpoint.fragment
              and api_key and api_key != "demo"):
            auth_host = "https://identitytoolkit.googleapis.com"
        else:
            raise ValueError("Check the sync service URL and Firebase web API key.")
        self.auth_url = auth_host + "/v1/accounts:{}?key=" + quote(api_key, safe="")

    @classmethod
    def from_environment(cls):
        """Return the pilot client, or None when this installation is local-only."""
        url = os.environ.get("TODOTIMER_SERVICE_URL")
        key = os.environ.get("TODOTIMER_FIREBASE_API_KEY")
        return cls(url, key) if url and key else None

    @staticmethod
    def _request(url: str, data: dict | None = None, token: str = "") -> tuple[int, dict]:
        """Send JSON without redirects and collect complete sync records.

        Args:
            url: Validated Firebase or service URL.
            data: POST body, or None for a GET.
            token: Firebase ID token for an authenticated service request.

        Returns:
            (HTTP status, decoded JSON object). Never surface remote error text.
        """
        target = urlsplit(url)
        connection = HTTPSConnection if target.scheme == "https" else HTTPConnection
        client = connection(target.hostname, target.port, timeout=12)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
            headers["Accept"] = "application/x-ndjson"
        path = target.path + ("?" + target.query if target.query else "")
        try:
            body = json.dumps(data).encode() if data is not None else None
            client.request("POST" if body else "GET", path, body, headers)
            response = client.getresponse()
            if response.status == 200 and response.headers.get_content_type() == "application/x-ndjson":
                def read_record():
                    line = response.readline(MAX_REQUEST_BYTES + 1)
                    if not line.endswith(b"\n"):
                        raise ValueError("Incomplete sync record.")
                    return json.loads(line)

                result = read_record()
                if not isinstance(result, dict) or "batches" not in result:
                    raise ValueError("Missing sync header.")
                for field in ("batches", "ancestors"):
                    if field in result:
                        count = result[field]
                        if type(count) is not int or count < 0:
                            raise ValueError("Invalid record count.")
                        result[field] = [read_record() for _ in range(count)]
                if response.read(1):
                    raise ValueError("Unexpected sync records.")
            else:
                result = json.loads(response.read(MAX_REQUEST_BYTES))
            if not isinstance(result, dict):
                raise ValueError("Invalid response")
            return response.status, result
        except (OSError, HTTPException, ValueError):
            raise AccountError("Cannot reach the account service. Local work is still available.") from None
        finally:
            client.close()

    def sign_in(self, email: str, password: str) -> Account:
        """Sign in to Firebase and check this user's grant without sending a code."""
        status, response = self._request(self.auth_url.format("signInWithPassword"), {
            "email": email, "password": password, "returnSecureToken": True,
        })
        if status != 200 or not response.get("idToken"):
            raise AccountError("Sign-in failed. Check your email and password.")
        return self.check_access(Account(response["email"], "signed_in", response["idToken"]))

    def send_verification(self, account: Account) -> None:
        """Ask Firebase to email a verification link to the current account."""
        status, _ = self._request(self.auth_url.format("sendOobCode"), {
            "requestType": "VERIFY_EMAIL", "idToken": account.token,
        })
        if status != 200:
            raise AccountError("Could not send a verification link. Sign in again and retry.")

    def check_access(self, account: Account, code: str = "") -> Account:
        """Read the caller's current grant, or redeem a one-time invitation.

        Args:
            account: Firebase sign-in for this process, never loaded from a file.
            code: Optional activation code sent only in a POST body.

        Returns:
            Account with active, suspended, verify_email or activation_required status.
            This cached status is for display only, never authorization.
        """
        path = "/v1/activate" if code else "/v1/account"
        status, data = self._request(
            self.service_url + path, {"code": code} if code else None, account.token,
        )
        if status == 200 and data.get("status") == "active":
            return Account(data["email"], "active", account.token, data["uid"])
        if status == 401:
            raise AccountError("Your sign-in expired. Sign out and sign in again.")
        if status == 403:
            reason = data.get("error")
            if reason in ("verify_email", "activation_required", "suspended"):
                return Account(account.email, reason, account.token)
            if reason == "invalid_code":
                raise AccountError("This code is unavailable for this account. Check it or request another.")
        raise AccountError("Cannot confirm access. Local work is still available.")

    def sync(self, account: Account, batch: dict, *, private: bool = False) -> dict:
        """Send one frozen private batch, never forwarding a local target UID.

        Args:
            account: Active sign-in for the connected pilot.
            batch: Frozen test batch, or a private library action with its arguments.
            private: Use the coordinated library endpoint, never the test list.

        Returns:
            Service cursor and ordered batches, validated before local application.
        """
        if account.status != "active" or not account.uid:
            raise AccountError("Sign in to an activated account first.")
        route = "/v1/library" if private else "/v1/pilot/sync"
        status, data = self._request(self.service_url + route, batch, account.token)
        if status == 200:
            return data
        if status == 401:
            raise SignInRequired("Your sign-in expired. Sign in again.")
        if status == 403:
            if data.get("error") == "upgrades_paused":
                raise SyncPaused("New upgrades are paused. Keep your local files and retry later.")
            raise SignInRequired("Sync access denied. Check your account. Local work is still available.")
        if status == 409:
            if private:
                raise SyncPaused("The private library changed or has a pending recovery. "
                                 "Check its status before retrying. Your local work is saved.")
            raise AccountError("Sync conflict. Keep both copies for review. No local work was replaced.")
        if status == 413:
            raise SyncPaused("This upload is too large. Changes are still saved locally.")
        if status == 400:
            raise SyncPaused("The service rejected the request. Check the app and service versions.")
        raise AccountError("Sync failed. Local changes are saved. Retry Sync now.")
