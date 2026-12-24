"""Trusted HTTP boundary for the TodoTimerTXT account and private sync pilots."""

from collections import Counter
import json
import os

from firebase_admin import auth, exceptions, firestore
from flask import Flask, current_app, g, request
from google.api_core.exceptions import AlreadyExists, GoogleAPICallError

from todo_sync_protocol import MAX_HISTORY_BYTES, SyncConflict, exchange, validate_batch
from .access import AccessDenied, account_ref, activate, connect, require_access
from .library import library_request, validate_library_request


def _sync_private(transaction, owner, batch: dict, *, private: bool) -> dict:
    """Check the current grant and commit the ordered pilot log and receipts together.

    Args:
        transaction: A fresh Firestore transaction for this exchange.
        owner: Account reference derived solely from the verified Firebase token.
        batch: Validated cursor, operation and changes for this account.
        private: Dispatch to the coordinated library instead of disposable sync.

    Returns:
        The accepted cursor and batches since the caller's cursor.
    """
    if private:
        # A retry performs more reads, but only the final transaction commits.
        g.usage["read_attempts"] += 1
        g.usage["writes"] = g.usage["deletes"] = 0
    require_access(owner.get(transaction=transaction))
    if private:
        if current_app.config["PAUSE_IMPORTS"] and batch["action"] == "claim":
            slot = library_request(transaction, owner, {"action": "status"}, usage=g.usage)
            if slot.get("manifest") != batch["manifest"]:
                raise AccessDenied("upgrades_paused")
            return slot
        return library_request(transaction, owner, batch, usage=g.usage)
    pilot = owner.collection("pilots").document("manual-v1")
    snapshot = pilot.get(transaction=transaction)
    history = json.loads(snapshot.get("history")) if snapshot.exists else []
    before = len(history)
    result = exchange(history, batch)
    if len(history) != before:
        transaction.set(pilot, {"history": json.dumps(history)})
    return result


def create_app() -> Flask:
    """Build the account service with a single Firebase project per process.

    Returns:
        A Flask application. Only the authenticated caller's account and
        private pilot are exposed. No route accepts a target user ID.
    """
    server = Flask(__name__)
    server.config["MAX_CONTENT_LENGTH"] = 2048
    server.config["PAUSE_IMPORTS"] = os.environ.get("TODOTIMER_UPGRADE_MODE") == "paused"
    server.config["PILOT_USAGE"] = os.environ.get("TODOTIMER_PILOT_USAGE") == "1"
    if server.config["PILOT_USAGE"]:
        server.logger.setLevel("INFO")
    firebase, db = connect()

    @server.after_request
    def no_cache(response):
        response.headers["Cache-Control"] = "no-store"
        if server.config["PILOT_USAGE"] and "library_action" in g:
            # Only enum labels and counters, never URLs, headers or record data.
            server.logger.info("private_usage %s", json.dumps({
                "action": g.library_action, "status": response.status_code,
                "request_bytes": request.content_length or 0,
                "response_bytes": response.calculate_content_length(),
                "read_attempts": g.usage["read_attempts"],
                "writes": g.usage["writes"] if response.status_code == 200 else 0,
                "deletes": g.usage["deletes"] if response.status_code == 200 else 0,
            }))
        return response

    @server.errorhandler(exceptions.FirebaseError)
    @server.errorhandler(GoogleAPICallError)
    def service_unavailable(_error):
        return {"error": "service_unavailable"}, 503

    @server.errorhandler(AccessDenied)
    def denied(error):
        return {"error": str(error)}, 403

    @server.before_request
    def identify_caller():
        """Verify identity before any account or sync request."""
        if request.endpoint is None:
            return
        if request.endpoint in ("sync", "library"):
            request.max_content_length = MAX_HISTORY_BYTES + 1024
        if request.args or (request.method != "POST" and request.get_data()):
            return {"error": "invalid_request"}, 400
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return {"error": "sign_in_required"}, 401
        try:
            claims = auth.verify_id_token(token, app=firebase, check_revoked=True)
            uid = claims["uid"]
            g.owner = account_ref(db, uid)
        except (ValueError, auth.InvalidIdTokenError, auth.UserDisabledError, auth.UserNotFoundError):
            return {"error": "sign_in_required"}, 401
        if claims.get("email_verified") is not True or not claims.get("email"):
            return {"error": "verify_email"}, 403
        g.email = claims["email"]

    @server.get("/v1/account")
    @server.post("/v1/activate")
    def account():
        """Authorize only the caller's own account, including on a second device."""
        if request.method == "POST":
            data = request.get_json(silent=True)
            if (not isinstance(data, dict) or set(data) != {"code"}
                    or not isinstance(data["code"], str) or not data["code"].isascii()):
                return {"error": "invalid_request"}, 400
            activate(db, g.owner.id, g.email, data["code"].strip())
        else:
            require_access(g.owner.get())
        return {"uid": g.owner.id, "email": g.email, "status": "active"}

    @server.post("/v1/library", endpoint="library")
    @server.post("/v1/pilot/sync")
    def sync():
        """Keep the disposable pilot and coordinated account library isolated."""
        private = request.endpoint == "library"
        validate = validate_library_request if private else validate_batch
        try:
            batch = request.get_json(silent=True)
            validate(batch)
        except (ValueError, OSError, OverflowError, RecursionError):
            return {"error": "invalid_request"}, 400
        if private:
            g.library_action = batch["action"]
            g.usage = Counter()
        try:
            process = firestore.transactional(_sync_private)
            try:
                return process(db.transaction(), g.owner, batch, private=private)
            except AlreadyExists:
                if not private or batch["action"] != "claim":
                    raise
                slot = process(db.transaction(), g.owner, {"action": "status"}, private=True)
                if slot.get("manifest") != batch["manifest"]:
                    raise SyncConflict("Another installation owns this slot.") from None
                return slot
        except SyncConflict:
            return {"error": "conflict"}, 409
        except OverflowError:
            return {"error": "pilot_full"}, 413

    return server
