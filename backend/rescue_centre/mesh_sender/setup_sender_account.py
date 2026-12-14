"""ONE-TIME setup of the restricted mesh-sender account (uses the Admin SDK).

CHANGES YOUR LIVE FIREBASE PROJECT. Without --confirm it only prints the plan.
Run it yourself, only after deploying the rules:

    cd backend
    python -m rescue_centre.mesh_sender.setup_sender_account --email sender@resqnet.local
    python -m rescue_centre.mesh_sender.setup_sender_account --email sender@resqnet.local --confirm

Creates (or reuses) an e-mail/password user and writes mesh_senders/{uid}
= {active: true}. The password is printed ONCE -> backend/mesh_sender.env.
Disable later with --deactivate --confirm.
"""

from __future__ import annotations

import argparse
import secrets
import string
import sys
from datetime import datetime, timezone


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--email", required=True)
    p.add_argument("--name", default="Rescue Centre mesh sender (Node 4 replies)")
    p.add_argument("--deactivate", action="store_true")
    p.add_argument("--confirm", action="store_true")
    a = p.parse_args(argv)

    plan = ([f"Set mesh_senders/<uid of {a.email}>.active = false"] if a.deactivate else
            [f"Create Firebase Auth user {a.email} (or reuse it with a NEW password)",
             "Write mesh_senders/<uid> = {active: true, displayName, createdAt}"])
    print("Planned changes:\n" + "\n".join(f"  - {x}" for x in plan))
    if not a.confirm:
        print("\nDry run only. Nothing was changed. Add --confirm to apply.")
        return 0

    from firebase_admin import auth as fb_auth
    from firebase_admin import firestore as fb_firestore

    from ..firebase_admin_init import get_app
    app = get_app()
    db = fb_firestore.client(app=app)
    if a.deactivate:
        user = fb_auth.get_user_by_email(a.email, app=app)
        db.collection("mesh_senders").document(user.uid).set({"active": False}, merge=True)
        print(f"mesh_senders/{user.uid} deactivated.")
        return 0
    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    try:
        user = fb_auth.get_user_by_email(a.email, app=app)
        fb_auth.update_user(user.uid, password=password, disabled=False, app=app)
    except fb_auth.UserNotFoundError:
        user = fb_auth.create_user(email=a.email, password=password, display_name=a.name, app=app)
    db.collection("mesh_senders").document(user.uid).set(
        {"active": True, "displayName": a.name, "createdAt": datetime.now(timezone.utc)})
    print(f"mesh_senders/{user.uid} written (active).")
    print("\nPut these lines in backend/mesh_sender.env (shown only now):")
    print(f"RESQNET_SENDER_EMAIL={a.email}")
    print(f"RESQNET_SENDER_PASSWORD={password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
