"""Command line for the Node 4 -> Firebase bridge.

    cd backend
    python -m rescue_centre.bridge run            start the bridge (Ctrl+C to stop)
    python -m rescue_centre.bridge status         queue counts (works while stopped)
    python -m rescue_centre.bridge list HELD      show queued items with a status
    python -m rescue_centre.bridge malformed      show malformed packets from Node 4
    python -m rescue_centre.bridge requeue        retry DEAD + REJECTED items
    python -m rescue_centre.bridge check          config + sign-in test (read-only)
    python -m rescue_centre.bridge check-node4    one read-only GET /alerts (no queueing)

Option --env PATH selects the settings file (default backend/bridge.env).
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import sys
from datetime import datetime
from pathlib import Path

from . import queue_store as qs
from .config import ConfigError, load_config


def _setup_logging(log_path: str | None, verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=5,
                                                  encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)


def _fmt_time(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "-"


def cmd_run(cfg, args) -> int:
    missing = cfg.missing()
    if missing:
        print("Missing settings: " + ", ".join(missing))
        print("Copy backend/bridge.env.example to backend/bridge.env and fill it in.")
        return 2
    from .runner import Bridge
    logging.getLogger("resqnet.bridge").info(
        "Starting ResQNet bridge: Node 4 %s -> Firebase project %s as %s",
        cfg.node4_url, cfg.project_id, cfg.email)
    Bridge(cfg).run_forever()
    return 0


def cmd_status(cfg, args) -> int:
    store = qs.QueueStore(cfg.db_path)
    from .runner import build_status
    import time
    print(json.dumps(build_status(store, None, time.time()), indent=2, default=str))
    store.close()
    return 0


def cmd_list(cfg, args) -> int:
    status = args.status.upper() if args.status else None
    if status and status not in qs.STATUSES:
        print(f"Unknown status. Use one of: {', '.join(qs.STATUSES)}")
        return 2
    store = qs.QueueStore(cfg.db_path)
    for r in store.list(status, args.limit):
        print(f"#{r.id:<5} {r.status:<15} {r.kind:<8} session={r.session_id} "
              f"msg={r.mesh_message_id} sos={r.sos_id or '-'} seen={_fmt_time(r.observed_at)}")
        if r.raw_message is not None:
            print(f"        text: {r.raw_message!r}")
        if r.last_error:
            print(f"        note: {r.last_error}")
    store.close()
    return 0


def cmd_malformed(cfg, args) -> int:
    store = qs.QueueStore(cfg.db_path)
    for m in store.list_malformed(args.limit):
        print(f"{_fmt_time(m['first_seen'])}  x{m['seen_count']}  {m['reason']}: {m['raw'][:150]}")
    store.close()
    return 0


def cmd_requeue(cfg, args) -> int:
    store = qs.QueueStore(cfg.db_path)
    n = store.requeue((qs.DEAD, qs.REJECTED))
    store.close()
    print(f"{n} item(s) set back to PENDING. They are retried while the bridge runs.")
    return 0


def cmd_check(cfg, args) -> int:
    """Read-only: sign in as the bridge and read its own bridges/{uid} document."""
    missing = cfg.missing()
    if missing:
        print("Missing settings: " + ", ".join(missing))
        return 2
    from .auth import FirebaseAuth
    from .errors import BridgeError
    from .firestore_rest import FirestoreClient
    print(f"Project: {cfg.project_id}   Account: {cfg.email}")
    auth = FirebaseAuth(cfg.api_key, cfg.email, cfg.password, identity_url=cfg.identity_url,
                        token_url=cfg.token_url, use_proxy=cfg.use_proxy_for_firebase)
    fs = FirestoreClient(cfg.project_id, auth, base_url=cfg.firestore_base_url,
                         use_proxy=cfg.use_proxy_for_firebase)
    try:
        auth.token()
        print(f"Sign-in OK. Bridge uid: {auth.uid}")
        doc = fs.get(f"bridges/{auth.uid}")
    except BridgeError as e:
        print(f"FAILED: {type(e).__name__}: {e}")
        return 1
    if doc is None:
        print("FAILED: bridges/{uid} document does not exist. Run setup_bridge_account.")
        return 1
    if doc.fields.get("active") is not True:
        print("FAILED: bridges/{uid} exists but active is not true.")
        return 1
    print("bridges/{uid} document found and active. The bridge can write to Firestore "
          "(as allowed by the deployed rules).")
    return 0


def cmd_check_node4(cfg, args) -> int:
    from .errors import Node4Error
    from .node4_client import Node4Client
    try:
        data = Node4Client(cfg.node4_url, cfg.node4_timeout).fetch_alerts()
    except Node4Error as e:
        print(f"FAILED: {e}")
        return 1
    alerts = data.get("alerts") if isinstance(data, dict) else None
    sessions = data.get("sessions") if isinstance(data, dict) else None
    print(f"Node 4 OK at {cfg.node4_url}: {len(alerts or [])} alert(s), "
          f"{len(sessions or [])} session(s). Nothing was queued or sent.")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m rescue_centre.bridge",
                                description="ResQNet Node 4 -> Firebase bridge")
    p.add_argument("--env", help="settings file (default backend/bridge.env)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    lp = sub.add_parser("list")
    lp.add_argument("status", nargs="?")
    lp.add_argument("--limit", type=int, default=50)
    mp = sub.add_parser("malformed")
    mp.add_argument("--limit", type=int, default=50)
    sub.add_parser("requeue")
    sub.add_parser("check")
    sub.add_parser("check-node4")
    args = p.parse_args(argv)

    try:
        cfg = load_config(args.env)
    except ConfigError as e:
        print(f"Configuration error: {e}")
        return 2

    file_log = cfg.log_path if (args.cmd == "run" and not cfg.missing()) else None
    _setup_logging(file_log, args.verbose)
    handlers = {"run": cmd_run, "status": cmd_status, "list": cmd_list,
                "malformed": cmd_malformed, "requeue": cmd_requeue, "check": cmd_check,
                "check-node4": cmd_check_node4}
    return handlers[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
