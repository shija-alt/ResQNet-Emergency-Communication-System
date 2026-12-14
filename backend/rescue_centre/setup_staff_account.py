"""Create or update a Rescue Centre STAFF login for the web dashboard (Admin SDK).

CHANGES YOUR LIVE FIREBASE PROJECT. Without --confirm it only prints the plan.

    cd backend
    python -m rescue_centre.setup_staff_account --email op1@example.com --name "Op One" --role operator
    python -m rescue_centre.setup_staff_account --email op1@example.com --name "Op One" --role operator --confirm

Roles:  operator = confirm / reject / assign / update status / reply
        viewer   = read-only
Creates (or reuses) an e-mail/password user and writes staff/{uid}. For a NEW
user a random password is printed ONCE (ask the person to change it). To lock
someone out:  --email ... --deactivate --confirm   (records are kept).
"""

from __future__ import annotations

import argparse
import secrets
import string
import sys
from datetime import datetime, timezone

from . import schema


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--email", required=True)
    p.add_argument("--name", help="name shown in the dashboard and in status history")
    p.add_argument("--role", choices=schema.STAFF_ROLES, default=schema.ROLE_OPERATOR)
    p.add_argument("--deactivate", action="store_true")
    p.add_argument("--confirm", action="store_true")
    a = p.parse_args(argv)

    if a.deactivate:
        plan = [f"Set staff/<uid of {a.email}>.active = false (the account can no longer use the dashboard)"]
    else:
        plan = [f"Create Firebase Auth user {a.email} if it does not exist (existing password is kept)",
                f"Write staff/<uid> = {{role: {a.role}, active: true, displayName: {a.name or a.email!r}}}"]
    print("Planned changes:\n" + "\n".join(f"  - {x}" for x in plan))
    if not a.confirm:
        print("\nDry run only. Nothing was changed. Add --confirm to apply.")
        return 0

    from firebase_admin import auth as fb_auth
    from firebase_admin import firestore as fb_firestore

    from .firebase_admin_init import get_app
    app = get_app()
    db = fb_firestore.client(app=app)
    if a.deactivate:
        user = fb_auth.get_user_by_email(a.email, app=app)
        db.collection(schema.STAFF).document(user.uid).set({"active": False}, merge=True)
        print(f"staff/{user.uid} deactivated.")
        return 0

    password = None
    try:
        user = fb_auth.get_user_by_email(a.email, app=app)
        print(f"Existing user {a.email} (uid {user.uid}); password unchanged.")
    except fb_auth.UserNotFoundError:
        password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
        user = fb_auth.create_user(email=a.email, password=password,
                                   display_name=a.name or a.email, app=app)
        print(f"Created user {a.email} (uid {user.uid}).")
    db.collection(schema.STAFF).document(user.uid).set({
        "role": a.role, "active": True, "displayName": a.name or a.email,
        "updatedAt": datetime.now(timezone.utc)})
    print(f"staff/{user.uid} written: role={a.role}, active=true.")
    if password:
        print(f"\nTemporary password (shown only now): {password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
