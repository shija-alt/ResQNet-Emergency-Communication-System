"""Read-only client for the Node 4 receiver's existing HTTP API.

Only GET /alerts is used. The bridge never sends anything to Node 4, so the
ESP-NOW path, ACKs and replies are untouched. (Node 4's web server is
single-threaded; one small GET every 2 s is the same load as dashboard.py.)
"""

from __future__ import annotations

from . import httpclient
from .errors import Node4BadResponse, Node4Unreachable, TransientError


class Node4Client:
    def __init__(self, base_url: str = "http://192.168.4.1", timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def fetch_alerts(self):
        try:
            resp = httpclient.request("GET", f"{self.base_url}/alerts", timeout=self.timeout,
                                      use_proxy=False)
        except TransientError as e:
            raise Node4Unreachable(f"Node 4 not reachable at {self.base_url}: {e}") from None
        if resp.status != 200:
            raise Node4BadResponse(f"Node 4 answered HTTP {resp.status}")
        data = resp.json()
        if data is None:
            raise Node4BadResponse("Node 4 answer is not valid JSON")
        return data
