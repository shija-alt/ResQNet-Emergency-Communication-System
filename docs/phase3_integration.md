# ResQNet Phase 3 – as integrated into this project (2026-12-02)

Source: `Downloads/rescue_mesh_phase3_changes (1).zip` (the newer of two ZIPs). The ZIP was built
before the web dashboard existed, so it was **merged**, not copied. The ZIP's own document is kept
as `phase3_integration_original.md`; where the two differ, this file is right.
Protocol: `mesh_protocol_v3.md`. Backups: `backup_before_phase3/` (incl. the v2 firmware).

**Not verified on hardware or on the live Firebase project yet.**

| Part | Result |
|---|---|
| Firmware v3 (4 boards) | `firmware/`, unmodified from the ZIP |
| Flutter | ZIP version + statuses `TEAM_ASSIGNED`, `REACHED_LOCATION`; `APPROVED` is shown as "SOS Confirmed" |
| Mesh sender | ZIP v3 engine (stable replyId, REPLY_ACK tracking, SQLite outbox), adapted to `mesh_senders/{uid}`, `user_notifications/{sosId}` and one combined Firestore query for replies |
| Rules | existing dashboard rules + `REACHED_GATEWAY`, `QUEUED`, `meshReplyId`, `replyId` |
| Web dashboard | shows "Reached the Gateway (Node 1 confirmed)" |
| Not merged | `staff_tools.py`, `teams` / `personnel` / `assignments` / `mesh_status` and their tests (the dashboard has its own team management); the Linux-only firmware simulation tests (they need `staff_tools` and g++) |
| Unchanged | Phase 2 bridge, `dashboard.py`, `backend/main.py` |

The mesh protocol document says "staff reply: plain text" and names `mesh_status`; in this project
the record is `user_notifications/{sosId}`.

## What each state proves

| State | Proven by |
|---|---|
| App "Gateway reached" | the Gateway answered HTTP |
| App "Received by the Rescue Receiver" | Node 4's ACK |
| Dashboard record exists | the bridge wrote it to Firestore |
| Reply "Accepted by Node 4" | Node 4 answered `/api/reply` |
| Reply "Reached the Gateway" | Node 1's REPLY_ACK (not proof the phone read it) |
