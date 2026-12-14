"""Status of the four nodes, from real measurements only.

Node 4  answers the laptop's requests (or not)
Node 2/3  Node 4 probes them every 10 s, and sees every packet they forward
Node 1  its heartbeat (firmware v3.1) or any real packet arriving at Node 4;
        it is two radio hops away and cannot be asked directly

No measurement -> "unknown". Online needs contact in the last 30 seconds.
"""

from __future__ import annotations

FRESH = 30.0            # contact this recent = online
NODE4_FRESH = 15.0
PROBE_FAILS = 2

NAMES = {"node1": ("Node 1", "Gateway"), "node2": ("Node 2", "Main Relay"),
         "node3": ("Node 3", "Alternative Relay"), "node4": ("Node 4", "Rescue Receiver")}


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def compute(now: float, node4: dict, net: dict | None, net_at: float | None,
            remembered: dict, last_packet_at: float | None) -> list[dict]:
    """node4: last_poll_ok/last_seen_at/last_error of the poller. net: last
    /api/network answer. remembered: {node: last_seen} from the database."""
    seen4 = node4.get("last_seen_at")
    up4 = bool(node4.get("last_poll_ok")) and seen4 is not None and now - seen4 <= NODE4_FRESH
    nodes = {"node4": {
        "state": "online" if up4 else "offline" if node4.get("last_poll_at") else "unknown",
        "lastSeen": seen4, "rssi": None,
        "detail": "Answers this laptop" if up4 else (node4.get("last_error") or "Not contacted yet")}}

    live = up4 and net is not None and net_at is not None and now - net_at <= FRESH
    for node, key in (("node2", "main"), ("node3", "alt")):
        d = {"state": "unknown", "lastSeen": remembered.get(node), "rssi": None, "detail":
             "Node 4 firmware does not report this yet (upload v3.1)" if up4 else "Node 4 is not reachable"}
        link = net.get(key) if live and isinstance(net.get(key), dict) else None
        if link is not None:
            ages = [_num(link.get("probeOkAgo")), _num(link.get("forwardedAgo"))]
            ages = [a + (now - net_at) for a in ages if a is not None]
            if ages:
                d["lastSeen"] = max(net_at - (min(ages) - (now - net_at)), d["lastSeen"] or 0)
            fails = _num(link.get("probeFails")) or 0
            if ages and min(ages) <= FRESH:
                d["state"], d["detail"] = "online", "Answers Node 4's radio probe or forwards packets"
                rssi = link.get("rssi")
                if isinstance(rssi, (int, float)) and _num(link.get("forwardedAgo")) is not None \
                        and link["forwardedAgo"] <= FRESH:
                    d["rssi"] = rssi
            elif fails >= PROBE_FAILS:
                d["state"], d["detail"] = "offline", f"No answer to the last {int(fails)} radio probes"
            else:
                d["detail"] = "Waiting for the first probe result"
        nodes[node] = d

    g = {"state": "unknown", "lastSeen": max(filter(None, (remembered.get("node1"), last_packet_at)),
                                             default=None),
         "rssi": None, "detail": "Cannot be asked directly; shown when a packet last arrived from it"}
    gw = net.get("gateway") if live and isinstance(net.get("gateway"), dict) else None
    if gw is not None:
        heard = _num(gw.get("heardAgo"))
        if heard is not None:
            g["lastSeen"] = max(net_at - heard, g["lastSeen"] or 0)
            age = now - g["lastSeen"]
            via = {"main": "Node 2", "alt": "Node 3"}.get(gw.get("via"), "a relay")
            if age <= FRESH:
                g["state"], g["detail"] = "online", f"Packet received through {via}"
            elif gw.get("heartbeat") is True and "online" in (nodes["node2"]["state"], nodes["node3"]["state"]):
                g["state"], g["detail"] = "offline", "Heartbeat stopped although a relay is online"
    nodes["node1"] = g
    return [{"id": n, "name": NAMES[n][0], "role": NAMES[n][1], **nodes[n]}
            for n in ("node1", "node2", "node3", "node4")]


def remember(db, nodes: list[dict]) -> None:
    """Save last-seen times and log real state changes."""
    for n in nodes:
        old = db.one("SELECT state, last_seen FROM devices WHERE node=?", n["id"])
        db.conn.execute("INSERT OR REPLACE INTO devices VALUES (?,?,?,?)",
                        (n["id"], n["state"], n["lastSeen"] or (old or {}).get("last_seen"), n["detail"]))
        if (old or {}).get("state", "unknown") != n["state"]:
            db.log("device", f"{n['name']} ({n['role']}) is now {n['state']}", actor=n["name"])
