"""ONE-TIME setup of the restricted bridge account (uses the Admin SDK).

CHANGES YOUR LIVE FIREBASE PROJECT. Without --confirm it only prints what it
would do. Run it yourself, only after deploying the Phase 2 rules:

    cd backend
    python -m rescue_centre.bridge.setup_bridge_account --email bridge@resqnet.local
    python -m rescue_centre.bridge.setup_bridge_account --email bridge@resqnet.local --confirm

It (1) creates an e-mail/password Firebase Auth user, or reuses an existing
one with that e-mail, and (2) writes bridges/{uid} = {active: true, ...}.
The generated password is printed ONCE; put it in backend/bridge.env.

To disable the bridge later:  --email ... --deactivate --confirm
(sets active=false; the bridge then can no longer write anything).
"""

from __future__ import annotations

import argparse
import secrets
import string
import sys
from datetime import datetime, timezone


def _password() -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(32))


def plan(email: str, deactivate: bool) -> list[str]:
    if deactivate:
        return [f"Set bridges/<uid of {email}>.active = false (account is kept)."]
    return [f"Create Firebase Auth user {email} (e-mail/password) if it does not exist.",
            "If it exists: keep it and set a NEW random password (printed once).",
            "Write bridges/<uid> = {active: true, displayName, createdAt}.",
            "No other data is read or changed."]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--email", required=True)
    p.add_argument("--name", default="Rescue Centre bridge (Node 4)")
    p.add_argument("--deactivate", action="store_true")
    p.add_argument("--confirm", action="store_true",
                   help="actually change the live Firebase project")
    args = p.parse_args(argv)

    print("Planned changes:")
    for line in plan(args.email, args.deactivate):
        print(f"  - {line}")
    if not args.confirm:
        print("\nDry run only. Nothing was changed. Add --confirm to apply.")
        return 0

    # Imported only when really applying (needs firebase-admin + service key).
    from firebase_admin import auth as fb_auth
    from firebase_admin import firestore as fb_firestore

    from ..firebase_admin_init import get_app

    app = get_app()
    db = fb_firestore.client(app=app)

    if args.deactivate:
        user = fb_auth.get_user_by_email(args.email, app=app)
        db.collection("bridges").document(user.uid).set({"active": False}, merge=True)
        print(f"bridges/{user.uid} deactivated.")
        return 0

    password = _password()
    try:
        user = fb_auth.get_user_by_email(args.email, app=app)
        fb_auth.update_user(user.uid, password=password, disabled=False, app=app)
        print(f"Existing user {args.email} (uid {user.uid}): new password set.")
    except fb_auth.UserNotFoundError:
        user = fb_auth.create_user(email=args.email, password=password,
                                   display_name=args.name, app=app)
        print(f"Created user {args.email} (uid {user.uid}).")

    db.collection("bridges").document(user.uid).set({
        "active": True,
        "displayName": args.name,
        "createdAt": datetime.now(timezone.utc),
    })
    print(f"bridges/{user.uid} written (active).")
    print("\nPut these lines in backend/bridge.env (shown only now):")
    print(f"RESQNET_BRIDGE_EMAIL={args.email}")
    print(f"RESQNET_BRIDGE_PASSWORD={password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
