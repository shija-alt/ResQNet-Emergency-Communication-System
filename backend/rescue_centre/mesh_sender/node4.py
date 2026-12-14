"""Node 4 reply API (protocol v3): POST /api/reply, GET /api/replies.

Node 4 is on the local ResQNet_Rescue Wi-Fi: requests never use a proxy.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..bridge import httpclient
from ..bridge.errors import TransientError


class Node4Unavailable(TransientError):
    pass


@dataclass
class PostResult:
    http_status: int
    state: str | None        # PENDING / ACKED / FAILED (Node 4 reply state)
    reply_id: int | None
    error: str | None = None


class Node4Replies:
    def __init__(self, base_url: str = "http://192.168.4.1", timeout: float = 5.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def post_reply(self, session_id: int, message: str, reply_id: int, *,
                   allow_unknown_session: bool = True) -> PostResult:
        form = {"sessionId": str(int(session_id)), "message": message,
                "replyId": str(int(reply_id))}
        if allow_unknown_session:
            form["allowUnknownSession"] = "1"
        try:
            r = httpclient.request("POST", f"{self.base_url}/api/reply", form=form,
                                   timeout=self.timeout, use_proxy=False)
        except TransientError as e:
            raise Node4Unavailable(f"Node 4 not reachable: {e}") from None
        data = r.json() if r.body else None
        data = data if isinstance(data, dict) else {}
        return PostResult(http_status=r.status, state=data.get("state"),
                          reply_id=data.get("replyId"), error=data.get("error"))

    def replies(self) -> dict[tuple[int, int], dict]:
        """{(sessionId, replyId): entry} for the replies Node 4 still remembers."""
        try:
            r = httpclient.request("GET", f"{self.base_url}/api/replies", timeout=self.timeout,
                                   use_proxy=False)
        except TransientError as e:
            raise Node4Unavailable(f"Node 4 not reachable: {e}") from None
        data = r.json() if r.status == 200 else None
        if not isinstance(data, dict) or not isinstance(data.get("replies"), list):
            raise Node4Unavailable(f"Node 4 /api/replies answered HTTP {r.status} "
                                   "(firmware older than protocol v3?)")
        out = {}
        for e in data["replies"]:
            if isinstance(e, dict) and isinstance(e.get("sessionId"), int) \
                    and isinstance(e.get("replyId"), int):
                out[(e["sessionId"], e["replyId"])] = e
        return out
