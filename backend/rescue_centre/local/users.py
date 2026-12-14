"""Local logins for the Rescue Centre screen (no Firebase).

    cd backend
    python -m rescue_centre.local.users add op1 --name "Your Name"                  operator
    python -m rescue_centre.local.users add view1 --name "Guest" --role viewer      read-only
    python -m rescue_centre.local.users list
    python -m rescue_centre.local.users disable op1

The password is typed (not shown) and only a salted scrypt hash is stored.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path

OPERATOR, VIEWER = "operator", "viewer"
DEFAULT_DB = Path(__file__).resolve().parents[2] / "live_data" / "users.db"
MIN_PASSWORD = 8
SESSION_SECONDS = 12 * 3600
_NAME = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)


class Users:
    def __init__(self, path=DEFAULT_DB, *, clock=time.time):
        self.clock = clock
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY, name TEXT NOT NULL,
                role TEXT NOT NULL, salt BLOB NOT NULL, hash BLOB NOT NULL, active INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, username TEXT NOT NULL,
                expires REAL NOT NULL);""")

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def add(self, username, name, role, password):
        if not _NAME.match(username or ""):
            raise ValueError("Username: 2-32 letters, digits, . _ or -")
        if role not in (OPERATOR, VIEWER):
            raise ValueError("Role must be operator or viewer")
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"Password needs at least {MIN_PASSWORD} characters")
        salt = os.urandom(16)
        self.conn.execute("DELETE FROM sessions WHERE username=?", (username,))
        self.conn.execute("INSERT OR REPLACE INTO users VALUES (?,?,?,?,?,1)",
                          (username, (name or username).strip()[:60], role, salt, _hash(password, salt)))

    def disable(self, username) -> bool:
        self.conn.execute("DELETE FROM sessions WHERE username=?", (username,))
        return self.conn.execute("UPDATE users SET active=0 WHERE username=?", (username,)).rowcount == 1

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM users WHERE active=1").fetchone()[0]

    def login(self, username, password) -> str | None:
        u = self.conn.execute("SELECT * FROM users WHERE username=? AND active=1", (username,)).fetchone()
        salt = u["salt"] if u else b"0" * 16             # same work for unknown users
        ok = hmac.compare_digest(_hash(password, salt), u["hash"] if u else b"")
        if not (u and ok):
            return None
        token = secrets.token_urlsafe(32)
        self.conn.execute("DELETE FROM sessions WHERE expires<?", (self.clock(),))
        self.conn.execute("INSERT INTO sessions VALUES (?,?,?)",
                          (self._th(token), username, self.clock() + SESSION_SECONDS))
        return token

    def who(self, token: str | None) -> dict | None:
        if not token:
            return None
        r = self.conn.execute("SELECT u.username, u.name, u.role FROM sessions s JOIN users u"
                              " ON u.username=s.username WHERE s.token_hash=? AND s.expires>? AND u.active=1",
                              (self._th(token), self.clock())).fetchone()
        return dict(r) if r else None

    def logout(self, token: str | None) -> None:
        if token:
            self.conn.execute("DELETE FROM sessions WHERE token_hash=?", (self._th(token),))

    @staticmethod
    def _th(token):
        return hashlib.sha256(token.encode()).hexdigest()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m rescue_centre.local.users")
    p.add_argument("--db", default=str(DEFAULT_DB))
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("username")
    a.add_argument("--name", default="")
    a.add_argument("--role", choices=(OPERATOR, VIEWER), default=OPERATOR)
    sub.add_parser("list")
    sub.add_parser("disable").add_argument("username")
    args = p.parse_args(argv)
    with Users(args.db) as u:
        if args.cmd == "list":
            for r in u.conn.execute("SELECT * FROM users"):
                print(f"{r['username']:<20} {r['role']:<9} {'active' if r['active'] else 'DISABLED':<9} {r['name']}")
            return 0
        if args.cmd == "disable":
            print("Disabled." if u.disable(args.username) else "No such user.")
            return 0
        pw = getpass.getpass("Password (not shown while typing): ")
        if pw != getpass.getpass("Same password again: "):
            print("The two passwords are different. Nothing was saved.")
            return 1
        try:
            u.add(args.username, args.name, args.role, pw)
        except ValueError as e:
            print(f"Not saved: {e}")
            return 1
        print(f"Saved {args.role} account '{args.username}'.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
