"""Error types used by the bridge.

The sync worker decides what to do with a queued item purely from the error
class, so the classification here is what makes retries safe:

  TransientError     network down, timeout, 5xx, 429      -> keep, retry with backoff
  AuthConfigError    wrong bridge e-mail/password/API key -> keep, retry slowly, log loudly
  PermissionDenied   firestore.rules refused the write    -> keep as REJECTED, retry slowly
  InvalidRequest     malformed request (bridge bug)       -> keep as DEAD (re-queue manually)
  AlreadyExists / NotFound / PreconditionFailed            -> handled by the sync logic
"""

from __future__ import annotations


class BridgeError(Exception):
    """Base class for all bridge errors."""


class TransientError(BridgeError):
    """Temporary problem (no internet, Node 4 or Firebase unreachable, timeout)."""


class AuthConfigError(BridgeError):
    """The bridge account cannot sign in (credentials, disabled account, API key).

    This is a configuration problem, not a problem with the queued data, so
    queued items are never dead-lettered because of it.
    """


class FirestoreError(BridgeError):
    def __init__(self, status: str, message: str = "", http_code: int | None = None):
        self.status = status or "UNKNOWN"
        self.message = (message or "")[:300]
        self.http_code = http_code
        super().__init__(f"{self.status} ({http_code}): {self.message}")


class FirestoreTransient(FirestoreError, TransientError):
    pass


class AlreadyExists(FirestoreError):
    pass


class NotFound(FirestoreError):
    pass


class PreconditionFailed(FirestoreError):
    """The document changed since it was read (optimistic lock)."""


class PermissionDenied(FirestoreError):
    """firestore.rules refused the request."""


class Unauthenticated(FirestoreError):
    pass


class InvalidRequest(FirestoreError):
    pass


class Node4Error(BridgeError):
    pass


class Node4Unreachable(Node4Error, TransientError):
    pass


class Node4BadResponse(Node4Error):
    """Node 4 answered, but not with the expected /alerts JSON."""
