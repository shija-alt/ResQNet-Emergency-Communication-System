"""Check that the Firebase Admin SDK starts and can reach Firestore.

Run from the backend folder:
    cd backend
    python -m rescue_centre.check_firebase

Read-only: it lists at most one collection name and writes nothing.
Never prints the private key.
"""

from __future__ import annotations

import sys

from .firebase_admin_init import FirebaseConfigError, credentials_path, get_firestore, init_firebase


def main() -> int:
    print(f"Credentials file: {credentials_path()}")
    try:
        app = init_firebase()
    except FirebaseConfigError as e:
        print(f"FAILED: {e}")
        return 1
    print(f"Admin SDK initialised. Project: {app.project_id}")

    try:
        db = get_firestore()
        first = next(iter(db.collections(timeout=15)), None)
    except Exception as e:  # report the error type and message, never the key
        print(f"Firestore check FAILED: {type(e).__name__}: {e}")
        print("If the message says the database does not exist, create it in "
              "Firebase Console > Build > Firestore Database.")
        return 2

    if first is None:
        print("Firestore reachable. Database is empty (no collections yet).")
    else:
        print(f"Firestore reachable. Found collection: {first.id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
