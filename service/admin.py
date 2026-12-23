"""Operator-only tools. Run from the repository root with python -m service.admin."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import re
import secrets

from firebase_admin import firestore
from google.api_core.exceptions import NotFound

from .access import account_ref, connect


def issue_code(db, email: str | None, days: int) -> tuple[str, str]:
    """Create an invitation and return its reference and one-time display value.

    Args:
        db: Firestore client with operator credentials.
        email: Optional verified email restriction, compared case-insensitively.
        days: Invitation lifetime, in whole days from issuance.

    Returns:
        (reference, code). Only the reference is stored. Never log the code.
    """
    if not 1 <= days <= 365:
        raise ValueError("Choose an expiry between 1 and 365 days.")
    if email is not None and not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise ValueError("Enter an email address or omit --email.")
    code = secrets.token_urlsafe(32)
    reference = hashlib.sha256(code.encode()).hexdigest()
    db.collection("activation_codes").document(reference).create({
        "status": "unused", "email": email.casefold() if email else None,
        "issued_at": firestore.SERVER_TIMESTAMP,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=days),
    })
    return reference, code


@firestore.transactional
def revoke_code(transaction, db, reference: str) -> None:
    """Revoke an unused invitation by its reference, racing redemption safely."""
    if not re.fullmatch("[a-f0-9]{64}", reference):
        raise ValueError("Use the invitation reference, not the activation code.")
    invitation = db.collection("activation_codes").document(reference)
    current = invitation.get(transaction=transaction)
    if not current.exists or current.get("status") != "unused":
        raise ValueError("No unused invitation with that reference.")
    transaction.update(invitation, {"status": "revoked", "revoked_at": firestore.SERVER_TIMESTAMP})


def main() -> None:
    """Manage invitations and grants using trusted credentials, not a desktop token."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    issue = commands.add_parser("issue", help="Display one new code exactly once")
    issue.add_argument("--email")
    issue.add_argument("--days", type=int, default=7)
    commands.add_parser("revoke").add_argument("reference")
    commands.add_parser("list", help="List activated and suspended accounts")
    for command in ("suspend", "reactivate"):
        commands.add_parser(command).add_argument("uid")
    args = parser.parse_args()
    _, db = connect()
    try:
        if args.action == "issue":
            reference, code = issue_code(db, args.email, args.days)
            print(f"Reference: {reference}\nActivation code (shown once): {code}")
        elif args.action == "revoke":
            revoke_code(db.transaction(), db, args.reference)
        elif args.action == "list":
            for account in db.collection("accounts").stream():
                print(account.id, account.get("email"), account.get("status"), sep="\t")
        else:
            status = "suspended" if args.action == "suspend" else "active"
            account_ref(db, args.uid).update({"status": status, "updated_at": firestore.SERVER_TIMESTAMP})
    except NotFound:
        parser.error("No account grant found for that UID.")
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
