"""Trusted HTTP boundary for the TodoTimerTXT account and private sync pilots."""

import json

from firebase_admin import auth, exceptions, firestore
from flask import Flask, g, request
from google.api_core.exceptions import GoogleAPICallError

from todo_sync_protocol import MAX_HISTORY_BYTES, SyncConflict, exchange, validate_batch
from .access import AccessDenied, account_ref, activate, connect, require_access


def _sync_private(transaction, owner, batch: dict) -> dict:
    """Check the current grant and commit the ordered pilot log and receipts together.

    Args:
        transaction: A fresh Firestore transaction for this exchange.
        owner: Account reference derived solely from the verified Firebase token.
        batch: Validated cursor, operation and changes for this account.

    Returns:
        The accepted cursor and batches since the caller's cursor.
    """
    require_access(owner.get(transaction=transaction))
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
    firebase, db = connect()

    @server.after_request
    def no_cache(response):
        response.headers["Cache-Control"] = "no-store"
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
        if request.endpoint == "sync":
            request.max_content_length = MAX_HISTORY_BYTES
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

    @server.post("/v1/pilot/sync")
    def sync():
        """Accept one bounded operation or pull without a write."""
        try:
            batch = request.get_json(silent=True)
            validate_batch(batch)
        except (ValueError, OSError, OverflowError, RecursionError):
            return {"error": "invalid_request"}, 400
        try:
            return firestore.transactional(_sync_private)(db.transaction(), g.owner, batch)
        except SyncConflict:
            return {"error": "conflict"}, 409
        except OverflowError:
            return {"error": "pilot_full"}, 413

    return server
