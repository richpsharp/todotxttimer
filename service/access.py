"""Firebase connections and access decisions for the trusted service only."""

from datetime import datetime, timezone
import hashlib
import os

import firebase_admin
from firebase_admin import firestore
from google.api_core.exceptions import Conflict, FailedPrecondition
from google.auth.credentials import AnonymousCredentials


class AccessDenied(Exception):
    """A public reason for refusing activation or access, without account details."""


def connect():
    """Connect to an explicit project, never mixing emulator and production data.

    Returns:
        A (Firebase app, Firestore client) pair for this process.

    Raises:
        RuntimeError: A demo project or an emulator is only partly configured.
    """
    project = os.environ.get("TODOTIMER_FIREBASE_PROJECT", "").strip()
    if not project:
        raise RuntimeError("Set TODOTIMER_FIREBASE_PROJECT explicitly.")
    auth_host = os.environ.get("FIREBASE_AUTH_EMULATOR_HOST")
    db_host = os.environ.get("FIRESTORE_EMULATOR_HOST")
    credential = None
    if auth_host or db_host or project.startswith("demo-"):
        if (project, auth_host, db_host) != (
            "demo-todotimertxt", "127.0.0.1:9099", "127.0.0.1:8080",
        ):
            raise RuntimeError("Use both local emulators with the demo-todotimertxt project.")
        credential = AnonymousCredentials()
    app = firebase_admin.initialize_app(credential, {"projectId": project})
    return app, firestore.client(app)


def account_ref(db, uid: str):
    """Return a single account reference, excluding nested Firestore paths."""
    if not uid or "/" in uid or uid in (".", "..") or len(uid) > 128:
        raise ValueError("Invalid Firebase account ID.")
    return db.collection("accounts").document(uid)


def require_access(account) -> None:
    """Require a current service grant for the verified account snapshot.

    Args:
        account: Firestore snapshot of accounts/{uid}. For a protected write,
            read this inside the transaction that performs the write.

    Raises:
        AccessDenied: The account has no grant or has been suspended.
    """
    if not account.exists:
        raise AccessDenied("activation_required")
    if account.get("status") != "active":
        raise AccessDenied("suspended")


def activate(db, uid: str, email: str, code: str) -> None:
    """Redeem a single-use code and grant the verified account access atomically.

    Args:
        db: Trusted Firestore client for the same project as Firebase Auth.
        uid: UID from the verified ID token, not request data.
        email: Verified token email used for optional invitation binding.
        code: Random bearer code. Only its SHA-256 verifier is stored.

    Raises:
        AccessDenied: Suspended account or invalid, expired or used code.
    """
    account = account_ref(db, uid)
    current = account.get()
    if current.exists:
        # A retry after a lost response must not consume another invitation.
        require_access(current)
        return
    verifier = hashlib.sha256(code.encode()).hexdigest()
    invitation = db.collection("activation_codes").document(verifier)
    snapshot = invitation.get()
    if not snapshot.exists:
        raise AccessDenied("invalid_code")
    record = snapshot.to_dict()
    if record["status"] == "redeemed" and record["redeemed_by"] == uid:
        require_access(account.get())
        return
    if (record["status"] != "unused"
            or record["expires_at"] <= datetime.now(timezone.utc)
            or (record["email"] is not None and record["email"] != email.casefold())):
        raise AccessDenied("invalid_code")
    # Both preconditions must hold at commit: the invitation is unchanged
    # since validation and no grant (including a suspended one) exists yet.
    batch = db.batch()
    batch.update(invitation, {
        "status": "redeemed", "redeemed_by": uid, "redeemed_at": firestore.SERVER_TIMESTAMP,
    }, option=db.write_option(last_update_time=snapshot.update_time))
    batch.create(account, {
        "status": "active", "email": email, "activated_at": firestore.SERVER_TIMESTAMP,
    })
    try:
        batch.commit()
    except (Conflict, FailedPrecondition):
        # Another device may have activated this same account in the meantime.
        current = account.get()
        if not current.exists:
            raise AccessDenied("invalid_code") from None
        require_access(current)
