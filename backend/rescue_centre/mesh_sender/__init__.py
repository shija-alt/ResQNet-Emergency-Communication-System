"""ResQNet mesh sender: Rescue Centre -> phone over the existing ESP32 mesh.

Reads from Firestore (as its own restricted account, rules apply):
  * staff replies   sos_requests/{id}/messages/r_TAG  with meshDelivery == QUEUED
  * status changes  sos_requests/{id}/status_history/v{n}
and hands them to Node 4's EXISTING endpoint POST /api/reply (sessionId,
message), which sends a CHAT_REPLY packet through both relays to the Gateway,
where the app polls GET /api/messages. No firmware change.

Text formats (Phase 1 packet_parser, always <= 63 bytes):
  reply        Help is on the way            (no duplicates: replyId, protocol v3)
  status line  #A1B2C3D4 ST3 TEAM_ASSIGNED Alpha Team

Honesty: ACCEPTED_BY_RECEIVER = Node 4 took it; REACHED_GATEWAY = Node 1 sent a
REPLY_ACK (needs protocol v3 firmware on all four boards). Neither proves that
the phone fetched or read it, so nothing is ever called "delivered to the user".

Separate from the Phase 2 bridge (which is read-only towards Node 4 and is
not modified); it only imports the bridge's auth / REST helpers.

Start:  cd backend  &&  python -m rescue_centre.mesh_sender run
"""
