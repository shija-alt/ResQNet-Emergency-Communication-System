"""Mesh sender command line.

    cd backend
    python -m rescue_centre.mesh_sender run           start (Ctrl+C to stop)
    python -m rescue_centre.mesh_sender status        local queue counts
    python -m rescue_centre.mesh_sender list          recent items with their state
    python -m rescue_centre.mesh_sender check         sign-in + account check (read-only)
    python -m rescue_centre.mesh_sender check-node4   Node 4 firmware version (read-only)

Option --env PATH selects the settings file (default backend/mesh_sender.env).
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import sys
import time
from pathlib import Path

from .config import ConfigError, load_config


def _firestore(cfg):
    from ..bridge.auth import FirebaseAuth
    from .rest import StaffFirestore
    auth = FirebaseAuth(cfg.api_key, cfg.email, cfg.password, identity_url=cfg.identity_url,
                        token_url=cfg.token_url, timeout=cfg.firestore_timeout,
                        use_proxy=cfg.use_proxy_for_firebase)
    return StaffFirestore(cfg.project_id, auth, base_url=cfg.firestore_base_url,
                          timeout=cfg.firestore_timeout, use_proxy=cfg.use_proxy_for_firebase)


def build(cfg):
    from .node4 import Node4Replies
    from .sender import MeshSender
    from .store import SenderStore
    return MeshSender(SenderStore(cfg.db_path), _firestore(cfg),
                      Node4Replies(cfg.node4_url, cfg.node4_timeout),
                      discover_interval=cfg.discover_interval, min_gap=cfg.min_gap)


def _local(cfg, cmd) -> int:
    from .store import SenderStore
    if not Path(cfg.db_path).is_file():
        print("No local queue yet (the mesh sender has not been started).")
        return 0
    s = SenderStore(cfg.db_path)
    if cmd == "status":
        print(json.dumps(s.counts(), indent=2))
    else:
        for it in s.list():
            print(f"{it.key:<45} {it.node_state:<10} firestore={it.fs_state or '-':<22} "
                  f"session={it.session_id or '-'} {it.detail or ''}")
    s.close()
    return 0


def _check_node4(cfg) -> int:
    from ..bridge import httpclient
    from ..bridge.errors import TransientError
    try:
        r = httpclient.request("GET", f"{cfg.node4_url.rstrip('/')}/api/version",
                               timeout=cfg.node4_timeout, use_proxy=False)
    except TransientError as e:
        print(f"FAILED: Node 4 not reachable: {e}")
        return 1
    d = r.json() if r.status == 200 else None
    d = d if isinstance(d, dict) else {}
    if d.get("node") == "gateway":
        print("FAILED: this is Node 1 (Gateway). Join Wi-Fi ResQNet_Rescue for Node 4.")
        return 1
    if d.get("node") != "receiver" or d.get("protocol") != 3:
        print(f"FAILED: HTTP {r.status}, not a protocol 3 receiver (old firmware?): {d or r.text[:80]}")
        return 1
    print("Node 4 answers: node=receiver protocol=3")
    return 0


def _check(cfg) -> int:
    from ..bridge.errors import BridgeError
    fs = _firestore(cfg)
    try:
        fs.auth.token()
        print(f"Sign-in OK. Sender uid: {fs.auth.uid}")
        doc = fs.get(f"mesh_senders/{fs.auth.uid}")
    except BridgeError as e:
        print(f"FAILED: {type(e).__name__}: {e}")
        return 1
    if doc is None or doc.fields.get("active") is not True:
        print("FAILED: mesh_senders/{uid} missing or not active. Run setup_sender_account.")
        return 1
    print("mesh_senders/{uid} found and active.")
    return 0


def _run(cfg) -> int:
    log = logging.getLogger("resqnet.mesh_sender")
    sender = build(cfg)
    log.info("Mesh sender started: Firebase %s -> Node 4 %s as %s", cfg.project_id,
             cfg.node4_url, cfg.email)
    try:
        while True:
            try:
                sender.run_once()
            except Exception:  # noqa: BLE001 - keep running, the queue is on disk
                log.exception("cycle failed")
            time.sleep(cfg.interval)
    except KeyboardInterrupt:
        log.info("Stopped. Queue kept in %s", cfg.db_path)
    finally:
        sender.store.close()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m rescue_centre.mesh_sender")
    p.add_argument("--env")
    p.add_argument("cmd", choices=["run", "status", "list", "check", "check-node4"])
    a = p.parse_args(argv)
    try:
        cfg = load_config(a.env)
    except ConfigError as e:
        print(f"Configuration error: {e}")
        return 2
    if a.cmd in ("status", "list"):
        return _local(cfg, a.cmd)
    if a.cmd == "check-node4":
        return _check_node4(cfg)
    if cfg.missing():
        print("Missing settings: " + ", ".join(cfg.missing()))
        print("Copy backend/mesh_sender.env.example to backend/mesh_sender.env and fill it in.")
        return 2
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(fmt)
    root.addHandler(h)
    if a.cmd == "check":
        return _check(cfg)
    Path(cfg.log_path).parent.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(cfg.log_path, maxBytes=2_000_000, backupCount=5,
                                              encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    return _run(cfg)


if __name__ == "__main__":
    sys.exit(main())
