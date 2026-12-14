"""The running bridge: poller thread, sync thread, local status page.

  poller : GET Node 4 /alerts every poll_interval -> local queue (disk)
  syncer : local queue -> Firestore (independent of the poller, so a slow or
           missing internet connection never stops packets being saved)
  status : http://127.0.0.1:8765/status  (localhost only, read-only JSON)
"""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import queue_store as qs
from .auth import FirebaseAuth
from .config import BridgeConfig
from .errors import Node4Error
from .firestore_rest import FirestoreClient
from .ingest import Ingestor
from .node4_client import Node4Client
from .sync import Syncer

log = logging.getLogger("resqnet.bridge")


class Bridge:
    def __init__(self, cfg: BridgeConfig, *, auth=None, firestore=None, node4=None,
                 clock=time.time):
        self.cfg = cfg
        self.clock = clock
        self.auth = auth or FirebaseAuth(cfg.api_key, cfg.email, cfg.password,
                                         identity_url=cfg.identity_url, token_url=cfg.token_url,
                                         timeout=cfg.firestore_timeout,
                                         use_proxy=cfg.use_proxy_for_firebase, clock=clock)
        self.firestore = firestore or FirestoreClient(cfg.project_id, self.auth,
                                                      base_url=cfg.firestore_base_url,
                                                      timeout=cfg.firestore_timeout,
                                                      use_proxy=cfg.use_proxy_for_firebase)
        self.node4 = node4 or Node4Client(cfg.node4_url, cfg.node4_timeout)
        self._stop = threading.Event()
        self._wake_sync = threading.Event()
        self._threads: list[threading.Thread] = []
        self._status_server: ThreadingHTTPServer | None = None
        self.syncer: Syncer | None = None
        self.node4_online: bool | None = None
        self.poll_count = 0

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        # Open once in this thread to create the database and check it.
        store = qs.QueueStore(self.cfg.db_path, clock=self.clock)
        if not store.integrity_ok():
            raise RuntimeError(f"queue database {self.cfg.db_path} failed integrity check")
        counts = store.counts()
        store.close()
        log.info("Local queue %s: %d pending, %d waiting, %d held, %d rejected, %d dead, "
                 "%d synced", self.cfg.db_path, counts[qs.PENDING], counts[qs.WAITING_SESSION],
                 counts[qs.HELD], counts[qs.REJECTED], counts[qs.DEAD], counts[qs.SYNCED])

        self._threads = [threading.Thread(target=self._poll_loop, name="node4-poller", daemon=True),
                         threading.Thread(target=self._sync_loop, name="firestore-sync", daemon=True)]
        for t in self._threads:
            t.start()
        if self.cfg.status_port:
            self._start_status_server()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake_sync.set()
        for t in self._threads:
            t.join(timeout)
        if self._status_server:
            self._status_server.shutdown()
            self._status_server.server_close()
        log.info("Bridge stopped. Unsynced items stay in the local queue.")

    def run_forever(self) -> None:
        self.start()
        try:
            while not self._stop.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            log.info("Stopping (Ctrl+C)...")
        finally:
            self.stop()

    # ------------------------------------------------------------------ poller

    def _poll_loop(self) -> None:
        store = qs.QueueStore(self.cfg.db_path, clock=self.clock)
        ingestor = Ingestor(store)
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                self.poll_once(store, ingestor)
                remaining = self.cfg.poll_interval - (time.monotonic() - started)
                if remaining > 0:
                    self._stop.wait(remaining)
        finally:
            store.close()

    def poll_once(self, store: qs.QueueStore, ingestor: Ingestor) -> None:
        now = self.clock()
        status = store.kv_get("node4_status", {}) or {}
        status["last_poll_at"] = now
        try:
            data = self.node4.fetch_alerts()
            report = ingestor.ingest(data, now)
        except Node4Error as e:
            status.update(last_poll_ok=False, last_error=str(e))
            store.kv_set("node4_status", status)
            if self.node4_online is not False:
                log.warning("Node 4 NOT reachable: %s (keeps retrying every %.0fs)",
                            e, self.cfg.poll_interval)
            self.node4_online = False
            return
        except Exception as e:  # noqa: BLE001 - keep polling whatever happens
            status.update(last_poll_ok=False, last_error=f"{type(e).__name__}: {e}")
            store.kv_set("node4_status", status)
            log.exception("Unexpected error while reading Node 4")
            self.node4_online = False
            return
        status.update(last_poll_ok=True, last_seen_at=now, last_error=None)
        store.kv_set("node4_status", status)
        if self.node4_online is not True:
            log.info("Node 4 reachable at %s", self.cfg.node4_url)
        self.node4_online = True
        self.poll_count += 1
        if report.new_total or report.held:
            self._wake_sync.set()

    # ------------------------------------------------------------------ syncer

    def _sync_loop(self) -> None:
        store = qs.QueueStore(self.cfg.db_path, clock=self.clock)
        self.syncer = Syncer(store, self.firestore, clock=self.clock,
                             node_status_interval=self.cfg.node_status_interval)
        try:
            while not self._stop.is_set():
                stats = self.syncer.run_once()
                self.syncer.push_node_status()
                busy = stats["synced"] + stats["waiting"] + stats["rejected"] + stats["dead"]
                if busy and not stats["retry"]:
                    continue  # more rows may be due right away
                nxt = store.next_due_time()
                wait = 1.0
                if nxt is not None:
                    wait = max(0.2, min(5.0, nxt - self.clock()))
                wait = max(wait, min(5.0, self.syncer.state.network_backoff_until - self.clock()))
                self._wake_sync.wait(wait)
                self._wake_sync.clear()
        finally:
            store.close()

    # ------------------------------------------------------------------ status

    def status(self) -> dict:
        store = qs.QueueStore(self.cfg.db_path, clock=self.clock)
        try:
            return build_status(store, self.syncer, self.clock())
        finally:
            store.close()

    def _start_status_server(self) -> None:
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path.rstrip("/") not in ("/status", ""):
                    self.send_error(404)
                    return
                body = json.dumps(bridge.status(), indent=2, default=str).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # keep the console clean
                pass

        try:
            self._status_server = ThreadingHTTPServer(("127.0.0.1", self.cfg.status_port), Handler)
        except OSError as e:
            log.warning("Status page not started (port %s: %s)", self.cfg.status_port, e)
            return
        self.cfg.status_port = self._status_server.server_address[1]
        threading.Thread(target=self._status_server.serve_forever, name="status-http",
                         daemon=True).start()
        log.info("Bridge status page: http://127.0.0.1:%s/status", self.cfg.status_port)


def build_status(store: qs.QueueStore, syncer: Syncer | None, now: float) -> dict:
    counts = store.counts()
    node = store.kv_get("node4_status", {}) or {}
    st = syncer.state if syncer else None
    age = store.oldest_unsynced_age()
    return {
        "queue": counts,
        "oldestUnsyncedSeconds": None if age is None else round(age),
        "firebase": None if st is None else {
            "online": st.online, "authOk": st.auth_ok,
            "lastSuccessAgoSeconds": None if st.last_success_at is None
            else round(now - st.last_success_at),
            "lastError": st.last_error,
        },
        "node4": {
            "lastPollOk": node.get("last_poll_ok"),
            "lastSeenAgoSeconds": None if not node.get("last_seen_at")
            else round(now - node["last_seen_at"]),
            "lastError": node.get("last_error"),
        },
        "meaning": {
            "SYNCED": "confirmed written to Firestore",
            "PENDING": "saved locally, not yet in Firestore",
            "HELD": "saved locally only (e.g. SOS without SOS ID) - not sent",
            "WAITING_SESSION": "chat/location whose SOS is not in Firestore yet",
            "REJECTED": "refused by Firestore rules - kept, retried every 10 min",
            "DEAD": "unexpected error - kept, re-queue with the CLI",
            "node4": "Node 4 ACK = packet reached Node 4; it says nothing about Firebase",
        },
    }
