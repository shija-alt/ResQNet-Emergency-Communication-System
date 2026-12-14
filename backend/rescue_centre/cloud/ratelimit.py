"""Rate limits for the phone-facing Cloud API.

Two layers, both answering HTTP 429:

* MemoryLimiter   - sliding window inside ONE server process. Cheap, used for
                    every request (also reads). On Cloud Run each instance has
                    its own copy, so the effective limit is limit x instances;
                    deploy with --max-instances to bound that.
* FirestoreLimiter - fixed window counted in Firestore (collection
                    rate_limits), shared by ALL Cloud Run instances. Used only
                    for writes (SOS, messages, profile) so polling for status
                    does not cost Firestore reads/writes.

Keys (uid / client IP) are stored only as a salted SHA-256 hash, never raw.
Documents carry `expireAt` so a Firestore TTL policy can delete old windows.

Emergency rule: if Firestore cannot be reached to COUNT, the request is let
through (fail open) - the limiter must never be the reason an SOS is lost.
The memory layer still applies.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from ..bridge.errors import AlreadyExists, NotFound, PreconditionFailed, TransientError

log = logging.getLogger("resqnet.cloud.ratelimit")

COLLECTION = "rate_limits"
MAX_KEYS = 20000            # memory guard: many different uids/IPs cannot grow memory without bound


class RateLimited(Exception):
    """Too many requests for this key. retry_after in seconds."""

    def __init__(self, retry_after: int):
        super().__init__(f"rate limited, retry after {retry_after}s")
        self.retry_after = max(1, int(retry_after))


def hash_key(key: str) -> str:
    salt = os.environ.get("RESQNET_RATE_LIMIT_SALT", "resqnet")
    return hashlib.sha256(f"{salt}:{key}".encode()).hexdigest()[:40]


class MemoryLimiter:
    """At most `limit` hits per `seconds` (sliding window) per key, in this process."""

    def __init__(self, limit: int, seconds: float, *, clock=time.monotonic):
        self.limit, self.seconds, self.clock = limit, seconds, clock
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, key: str) -> None:
        now = self.clock()
        with self.lock:
            if len(self.hits) > MAX_KEYS:
                self._prune(now)
            q = self.hits[key]
            while q and now - q[0] > self.seconds:
                q.popleft()
            if len(q) >= self.limit:
                raise RateLimited(self.seconds - (now - q[0]))
            q.append(now)

    def _prune(self, now: float) -> None:
        for k in [k for k, q in self.hits.items() if not q or now - q[-1] > self.seconds]:
            del self.hits[k]
        if len(self.hits) > MAX_KEYS:          # still too many live keys: forget the oldest half
            for k in sorted(self.hits, key=lambda k: self.hits[k][-1])[: len(self.hits) // 2]:
                del self.hits[k]


class FirestoreLimiter:
    """At most `limit` hits per fixed window of `seconds` per key, across all instances."""

    def __init__(self, fs_fn, name: str, limit: int, seconds: int, *, clock=time.time, attempts: int = 4):
        self.fs_fn, self.name, self.limit, self.seconds = fs_fn, name, limit, int(seconds)
        self.clock, self.attempts = clock, attempts

    def check(self, key: str) -> None:
        now = self.clock()
        window = int(now // self.seconds)
        path = f"{COLLECTION}/{self.name}_{hash_key(key)}_{window}"
        expire = datetime.fromtimestamp((window + 2) * self.seconds, tz=timezone.utc)
        try:
            fs = self.fs_fn()
            for _ in range(self.attempts):
                cur = fs.get(path)
                if cur is None:
                    try:
                        fs.commit([fs.create_write(path, {"count": 1, "limiter": self.name,
                                                          "window": window, "expireAt": expire})])
                        return
                    except AlreadyExists:
                        continue            # another instance created it first: count again
                count = cur.fields.get("count") if isinstance(cur.fields.get("count"), int) else 0
                if count >= self.limit:
                    raise RateLimited((window + 1) * self.seconds - now)
                try:
                    fs.commit([fs.update_write(path, {"count": count + 1}, ["count"],
                                               update_time=cur.update_time)])
                    return
                except (PreconditionFailed, NotFound):
                    continue                # changed by another request: read again
            log.warning("rate limiter %s: busy counter, request allowed", self.name)
        except RateLimited:
            raise
        except TransientError as e:
            log.warning("rate limiter %s: Firestore not reachable (%s), request allowed", self.name, e)
        except Exception as e:  # noqa: BLE001 - never lose an SOS because of the limiter
            log.error("rate limiter %s failed (%s), request allowed", self.name, type(e).__name__)


class Limits:
    """Named limit set: check(name, key) applies every limiter registered for that name."""

    def __init__(self):
        self._by_name: dict[str, list] = defaultdict(list)

    def add(self, name: str, limiter) -> "Limits":
        self._by_name[name].append(limiter)
        return self

    def check(self, name: str, key: str) -> None:
        for limiter in self._by_name[name]:
            limiter.check(key)
