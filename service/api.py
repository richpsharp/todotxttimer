"""Trusted HTTP boundary for the TodoTimerTXT account pilot."""

from firebase_admin import auth, exceptions
from flask import Flask, request
from google.api_core.exceptions import GoogleAPICallError

from .access import AccessDenied, account_ref, activate, connect, require_access


def create_app() -> Flask:
    """Build the account service with a single Firebase project per process.

    Returns:
        A Flask application. Clients supply a Firebase bearer token. The only
        accepted JSON field is the code on POST /v1/activate.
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

    @server.get("/v1/account")
    @server.post("/v1/activate")
    def account():
        """Authorize only the caller's own account, including on a second device."""
        if request.args or (request.method != "POST" and request.get_data()):
            return {"error": "invalid_request"}, 400
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return {"error": "sign_in_required"}, 401
        try:
            claims = auth.verify_id_token(token, app=firebase, check_revoked=True)
            uid = claims["uid"]
            owner = account_ref(db, uid)
        except (ValueError, auth.InvalidIdTokenError, auth.UserDisabledError, auth.UserNotFoundError):
            return {"error": "sign_in_required"}, 401
        if claims.get("email_verified") is not True or not claims.get("email"):
            return {"error": "verify_email"}, 403

        try:
            if request.method == "POST":
                data = request.get_json(silent=True)
                if (not isinstance(data, dict) or set(data) != {"code"}
                        or not isinstance(data["code"], str) or not data["code"].isascii()):
                    return {"error": "invalid_request"}, 400
                activate(db, uid, claims["email"], data["code"].strip())
            else:
                require_access(owner.get())
        except AccessDenied as exc:
            return {"error": str(exc)}, 403
        return {"uid": uid, "email": claims["email"], "status": "active"}

    return server
