# ResQNet – Firestore data structure

Firebase is an **additional sync layer**. The ESP32 mesh (Gateway → Relays → Receiver)
works without it and is not changed. Enforced by `firestore.rules`; Python mirror in
`backend/rescue_centre/schema.py`.

## Who writes what

| Writer | How | Can write |
|---|---|---|
| Phone app (anonymous Firebase user) | client SDK, offline queue | its own `sos_reports/{sosId}`, its own messages `u_XXXX`, `users/{uid}` |
| Bridge on the rescue laptop (Phase 2) | restricted account: e-mail/password + active `bridges/{uid}`, Firestore REST, **rules apply** | new `sos_requests` (PENDING only) and mesh details on existing ones, `mesh_sessions`, `nodes/node4`, `locations`, mesh copies of user messages. Never rescue status, never deletes |
| Mesh sender on the rescue laptop | restricted account: e-mail/password + active `mesh_senders/{uid}`, REST, **rules apply** | reads records, status history and staff replies; records reply delivery (`meshDelivery`) and `user_notifications/{sosId}`. Never changes an SOS record |
| Staff – `operator` | web dashboard (`dashboard_web/`), rules | rescue status (+ history), team assignment, personnel and teams, replies `r_XXXX`, link phone reports, mark read |
| Staff – `viewer` | web dashboard, rules | read only |

Staff accounts: email/password sign-in **plus** an active `staff/{uid}` document,
created only with the Admin SDK. Anonymous accounts are never staff.
**No client can delete** SOS records, messages or status history.

## Collections

### `sos_reports/{sosId}` – the phone's own copy
`sosId`, `ownerUid`, `meshUserId`, `category`, `simulated`, `meshMessage` (≤63),
`deviceCreatedAt`, `location {lat, lon, source}`, `battery {percent, isTest}`,
`gatewayAck` (`PENDING | DELIVERED | NOT_CONFIRMED`), `sessionIds[]`, `lastLocation`, `updatedAt`.
Has **no** rescue status, so a delayed offline write can never undo a staff decision.

### `sos_requests/{sosId}` – canonical emergency record (permanent)
- Intake: `sosId`, `ownerUid` (null until the phone's report is linked), `meshUserId`,
  `category`, `simulated`, `meshMessage`, `deviceCreatedAt`, `firstSeenAt`,
  `location` (real coordinates only, or null), `battery`.
- `app`: what the phone reported (gateway ACK, sessions).
- `mesh`: `receivedAtRescue`, `firstReceivedAt`, `lastSeenAt`, `sessionIds[]`,
  `route` (null – the firmware does not report which relay was used).
- Rescue: `rescueStatus`, `statusVersion`, `statusUpdatedAt`, `statusUpdatedBy`, and per status
  `approvedAt/By`, `rejectedAt/By/rejectionReason`, `assignedAt/By` + `currentAssignmentId`,
  `assignedTeam {id, name}`, `assignedPersonnelCount`, `dispatchedAt/By`, `reachedAt/By`,
  `inProgressAt/By`, `resolvedAt/By`, `cancelledAt/By`.
- `chat`: `lastMessageAt`, `lastSenderRole`.

Sub-collections:
- `status_history/v{n}` – `version`, `previousStatus`, `newStatus`, `changedBy`,
  `changedByName`, `changedAt`, `note`. Immutable. Written in the **same batch** as the status
  change; `v{n}` makes two simultaneous staff updates fail safely instead of overwriting.
- `messages/{id}` – `u_XXXX` user, `r_XXXX` Rescue Centre, `m_<session>_<msgId>` untagged mesh
  packet. Fields: `sosId`, `text` (original, ≤56), `senderRole`, `senderUid`, `clientCreatedAt` /
  `createdAt`, `viaApp`, `viaMesh`, `meshDelivery` (replies), `readByStaff`, `readAt`, `readBy`.
- `locations/{s<session>_<fixUnix>_<hash>}` – GPS trail, real fixes only (stable ID, written once by the bridge).

### Other
- `mesh_sessions/{gatewaySessionId}` → `sosId` (CHAT/LOCATION packets only carry the session).
- `nodes/{nodeId}` – node status **as observed** by the bridge; no client can write it.
- `staff/{uid}` – `role` (`operator | viewer`), `active`, `displayName`; `fcm_tokens/`.
- `users/{uid}` – optional `displayName`, `phone`; `fcm_tokens/`.
- `bridges/{uid}` – `active`, `displayName`, `createdAt`. Created with the Admin SDK only
  (`backend/rescue_centre/bridge/setup_bridge_account.py`). Details: `docs/phase2_bridge.md`.

### Rescue teams (re-added 2026-12-02; never deleted)
- `rescue_teams/{teamId}` – `name`, `description`, `active`, created/updated stamps.
- `rescue_personnel/{personnelId}` – `name`, `phone`, `role`, `teamId`, `availability`
  (`AVAILABLE | ASSIGNED | BUSY | UNAVAILABLE`), `currentSosId`, `currentAssignmentId`, stamps.
  `ASSIGNED` can only be set by an assignment, and only from `AVAILABLE`.
- `rescue_assignments/{id}` – `sosId`, `teamId`, `teamName`, `personnelIds[]` (1–8), `personnel[]`
  (name/phone/role snapshot), `status` `ACTIVE → RELEASED`, `assignedAt/By`, `releasedAt/By`.
  Created in ONE batch with the SOS change to `TEAM_ASSIGNED` and every person's switch to `ASSIGNED`.

### Mesh sender
- `mesh_senders/{uid}` – `active` (Admin SDK only).
- `user_notifications/{sosId}` – last status line handed to Node 4: `version`, `status`, `state`
  (`ACCEPTED_BY_RECEIVER | FAILED | SESSION_UNAVAILABLE`), `at`, `note`, `sessionId`.

## Rescue status

```
PENDING ─► APPROVED ─► TEAM_ASSIGNED ─► RESCUE_DISPATCHED ─► REACHED_LOCATION ─► RESCUE_IN_PROGRESS ─► RESOLVED
(SOS        (Confirmed)                  (Team Dispatched)    (Team Reached                            (Rescue
 Received)                                                     Location)                                Completed)
   ├─► REJECTED (reason required)
   └─ any step before RESOLVED ─► CANCELLED
```
A team must be assigned after confirmation (no skipping).
`REJECTED`, `RESOLVED`, `CANCELLED` are final. They close the **user's** chat (the rules stop the
user reading or sending); staff keep the full conversation and history permanently.

## Mesh text formats (inside the existing 63-byte packet field, no firmware change)

| Purpose | Example |
|---|---|
| SOS (app) | `MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%` |
| Chat with message ID | `[K7Q2] Water is rising` → stored as text `Water is rising`, id `u_K7Q2` |
| Staff reply (mesh sender) | `[R7X2] Team Alpha is coming` |
| Status line (rescue → user) | `#A1B2C3D4 ST2 TEAM_ASSIGNED Alpha Team` |

Limits are UTF-8 **bytes** (the firmware copies bytes): chat text ≤ 56 bytes.

## Duplicate prevention
- SOS: document ID = SOS ID, so phone sync and mesh ingest land in the same record.
- Messages: document ID from the `[TAG]`, so the phone's copy and the mesh copy merge.
- Status lines: `ST<version>` lets the app ignore repeats and out-of-order lines.

## mesh_delivery/{sosId} (added 2026-12-14 – mesh sender least privilege)

Minimal per-SOS document read by the **mesh sender** instead of the full `sos_requests` record
(Firestore rules cannot hide individual fields of a readable document, so a separate document is
the only real field-level restriction).

| Field | Type | Written by | Rule check |
|---|---|---|---|
| `sosId` | string | all writers | equals the document ID |
| `rescueStatus` | string | operator (status batch), Admin SDK (laptop sync) | equals `sos_requests/{id}.rescueStatus` after the batch |
| `statusVersion` | int ≥ 1 | operator, Admin SDK | equals `sos_requests/{id}.statusVersion` after the batch |
| `statusNote` | string \| null | operator, Admin SDK | equals `status_history/v{statusVersion}.note` (team name / rejection reason) |
| `meshSessionIds` | int[] | bridge, Admin SDK | equals `sos_requests/{id}.mesh.sessionIds` after the commit |
| `appSessionIds` | int[] | Admin SDK (phone Cloud API) | – |
| `updatedAt` | timestamp | all | timestamp |

Read: staff and active mesh senders. Never deleted. No owner, location, phone, names or text.

Writers: `dashboard_web/js/actions.js` (`addStatusChange`), `backend/rescue_centre/bridge/sync.py`,
`backend/rescue_centre/cloud/sync.py` (`_push_status`), `backend/cloud_api.py` (`post_sos`).
Reader: `backend/rescue_centre/mesh_sender/sender.py`; the laptop's local adapter
`backend/rescue_centre/local/mesh.py` serves the same shape from SQLite.
