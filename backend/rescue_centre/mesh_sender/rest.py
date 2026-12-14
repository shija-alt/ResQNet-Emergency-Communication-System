"""Firestore REST client with queries and server timestamps.

Extends the Phase 2 bridge client (imported, not modified) with:
  * run_query()            - structured queries (equality / IN / >= filters)
  * transforms on writes   - setToServerValue REQUEST_TIME, needed where the
                             rules demand  field == request.time
"""

from __future__ import annotations

import urllib.parse
from ..bridge.firestore_rest import (Document, FirestoreClient, decode_fields, encode_value)

_OPS = {"==": "EQUAL", "in": "IN", ">=": "GREATER_THAN_OR_EQUAL", "<=": "LESS_THAN_OR_EQUAL",
        ">": "GREATER_THAN", "<": "LESS_THAN"}


class StaffFirestore(FirestoreClient):
    """Firestore over REST as a signed-in (non-admin) account; rules apply."""

    def run_query(self, collection: str, *, parent: str | None = None,
                  where: list[tuple[str, str, object]] = (), order_by: str | None = None,
                  descending: bool = False, limit: int | None = None,
                  all_descendants: bool = False) -> list[Document]:
        """Query `collection` (optionally under document `parent`)."""
        base = self.root if parent is None else self.doc_name(parent)
        filters = [{"fieldFilter": {"field": {"fieldPath": f}, "op": _OPS[op],
                                    "value": encode_value(v)}} for f, op, v in where]
        q: dict = {"from": [{"collectionId": collection, "allDescendants": all_descendants}]}
        if len(filters) == 1:
            q["where"] = filters[0]
        elif filters:
            q["where"] = {"compositeFilter": {"op": "AND", "filters": filters}}
        if order_by:
            q["orderBy"] = [{"field": {"fieldPath": order_by},
                             "direction": "DESCENDING" if descending else "ASCENDING"}]
        if limit:
            q["limit"] = int(limit)
        url = f"{self.base_url}/{urllib.parse.quote(base, safe='/()')}:runQuery"
        rows = self._call("POST", url, {"structuredQuery": q}) or []
        out = []
        prefix = self.root + "/"
        for r in rows:
            d = r.get("document") if isinstance(r, dict) else None
            if not d:
                continue
            name = d["name"]
            path = name[len(prefix):] if name.startswith(prefix) else name
            out.append(Document(path=path, fields=decode_fields(d.get("fields", {})),
                                update_time=d.get("updateTime", "")))
        return out

    # -- writes with server time ---------------------------------------------

    @staticmethod
    def with_server_time(write: dict, fields: list[str]) -> dict:
        """Add REQUEST_TIME transforms (the server sets these fields)."""
        if fields:
            write["updateTransforms"] = [{"fieldPath": f, "setToServerValue": "REQUEST_TIME"}
                                         for f in fields]
        return write

    def create_now(self, path: str, data: dict, server_time: list[str]) -> dict:
        d = {k: v for k, v in data.items() if k not in server_time}
        return self.with_server_time(self.create_write(path, d), server_time)

    def update_now(self, path: str, data: dict, mask: list[str], server_time: list[str],
                   *, update_time: str | None = None) -> dict:
        d = {k: v for k, v in data.items() if k not in server_time}
        m = [k for k in mask if k not in server_time]
        w = self.update_write(path, d, m, update_time=update_time)
        return self.with_server_time(w, server_time)

