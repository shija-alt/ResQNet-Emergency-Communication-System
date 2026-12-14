"""Tiny HTTP helper on the Python standard library (no extra packages).

Node 4 is a local Wi-Fi device (192.168.4.1), so requests to it never go
through a system proxy. Firebase requests use the normal system settings.
"""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .errors import TransientError

_OPENERS: dict[bool, urllib.request.OpenerDirector] = {}


def _opener(use_proxy: bool) -> urllib.request.OpenerDirector:
    if use_proxy not in _OPENERS:
        if use_proxy:
            _OPENERS[use_proxy] = urllib.request.build_opener()
        else:
            _OPENERS[use_proxy] = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _OPENERS[use_proxy]


@dataclass
class HttpResponse:
    status: int
    body: bytes

    @property
    def text(self) -> str:
        # The firmware copies bytes with strncpy, so a multi-byte character can
        # be cut in half. Replace broken bytes instead of failing the whole poll.
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        try:
            return json.loads(self.text)
        except ValueError:
            return None


def request(method: str, url: str, *, json_body=None, form: dict | None = None,
            headers: dict | None = None, timeout: float = 10.0,
            use_proxy: bool = True) -> HttpResponse:
    """Send a request. HTTP error codes are returned, not raised.

    Raises TransientError for anything that means "could not talk to the
    server at all": DNS failure, refused connection, reset, timeout.
    """
    data = None
    hdrs = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with _opener(use_proxy).open(req, timeout=timeout) as resp:
            return HttpResponse(resp.status, resp.read())
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:  # noqa: BLE001 - body is optional
            body = b""
        return HttpResponse(e.code, body)
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
            http.client.HTTPException, OSError) as e:
        reason = getattr(e, "reason", None) or e
        raise TransientError(f"{type(e).__name__}: {reason}") from None
