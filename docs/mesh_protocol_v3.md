# ResQNet mesh protocol v3 (Phase 3)

All four boards must run v3 together (`GET /api/version` → `"protocol":3`
on Node 1 and Node 4; relays print `protocol 3` on Serial at boot).

## ESP-NOW packet (unchanged, 93 bytes, identical on all boards)

```c
typedef struct __attribute__((packed)) {
  uint8_t type; uint32_t sessionId; uint32_t messageId;
  char userId[24]; char message[64];
} ResQPacket;
```

| type | name | direction | notes |
|---|---|---|---|
| 1 | SOS | Gateway → relay → Node 4 | Node 4 ACKs (type 2) |
| 2 | ACK | Node 4 → relay → Gateway | end-to-end confirmation |
| 3 | CHAT | Gateway → relay → Node 4 | Node 4 ACKs |
| 4 | CHAT_REPLY | Node 4 → both relays → Gateway | staff reply or status line |
| 5 | LOCATION | Gateway → both relays → Node 4 | no ACK |
| **6** | **REPLY_ACK** | Gateway → relay → Node 4 | **new**: `messageId` = reply ID; Gateway sends it for every CHAT_REPLY it receives (also duplicates) |

MAC addresses, Wi-Fi channel 6, SSIDs, passwords and IPs are unchanged.

## Node 1 Gateway HTTP (`ResQNet_Gateway`, 192.168.4.1)

| Endpoint | Request | Response |
|---|---|---|
| `POST /api/sos` | `user`, `message`, optional `mid` (1…4294967295), optional `session` | `{"delivered":bool,"sessionId":N,"messageId":M,"route":"main"\|"alt"\|"none","protocol":3}`. **`sessionId` is now also returned when `delivered:false`.** |
| `POST /api/chat` | `user`, `session`, `message`, optional `mid` | `{"delivered":bool,"sessionId":N,"messageId":M,"route":…}` |
| `POST /api/location` | unchanged | unchanged (`{"sent":…}` = radio accepted only) |
| `GET /api/messages` | `since`, `session` (both optional) | unchanged |
| `GET /api/version` | – | `{"node":"gateway","protocol":3,"mainRelayAvoidedForSeconds":S}` |

* `mid`: the app's own message ID. The Gateway uses it as the packet's
  `messageId`, so an app retry of the same SOS/CHAT carries the **same**
  `(session, messageId)` and Node 4 drops the duplicate (but still ACKs it).
  Without `mid` the Gateway numbers packets itself (old behaviour).
* `session` on `/api/sos`: an SOS retry reuses the session of the first
  attempt, so replies for that SOS keep arriving on one session.
* Route memory: when the main relay fails, the Gateway uses the alternative
  relay **first** for 60 s (the main relay is still tried if the alternative
  fails), then returns to the main relay.

## Node 4 Receiver HTTP (`ResQNet_Rescue`, 192.168.4.1)

| Endpoint | Request | Response |
|---|---|---|
| `GET /alerts` | – | **unchanged** (Phase 2 bridge compatible) |
| `POST /api/reply` | `sessionId`, `message`, optional `replyId`, optional `allowUnknownSession=1` | `{"sent":true,"replyId":R,"state":"PENDING"\|"ACKED"\|"FAILED","duplicate":bool}`; 404 unknown session; 500 `{"sent":false}` radio failure |
| `GET /api/replies` | optional `session` | `{"replies":[{"replyId","sessionId","state","sends","ageSeconds","ackedAgoSeconds"}]}` (last 16) |
| `GET /api/version` | – | `{"node":"receiver","protocol":3}` |

Reply delivery on Node 4: sent to both relays, re-sent every 3 s until a
REPLY_ACK arrives, at most 5 sends → `FAILED`. Posting the same
`(sessionId, replyId)` again returns the current state (no second packet),
or restarts sending if it had `FAILED`.

`allowUnknownSession=1` lets the laptop mesh sender reply on a session that
Node 4 forgot after a reboot (the session is known from Firestore).

## Meaning of each confirmation (never claim more)

| Shown | Proven by |
|---|---|
| SOS/CHAT "Gateway reached" | the Gateway answered the HTTP request |
| SOS/CHAT "Received by Rescue Receiver (Node 4)" | `delivered:true` = ACK from Node 4 |
| Reply/status `ACCEPTED_BY_RECEIVER` | Node 4 accepted `/api/reply` |
| Reply/status `REACHED_GATEWAY` | REPLY_ACK from Node 1 (stored for the phone; **not** proof the phone read it) |
| Firebase | the phone shows "Firebase status not confirmed over mesh." |

## Text formats inside `message` (≤ 63 bytes)

* SOS: `MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%[T]` (unchanged)
* User chat: `[K7Q2] text` (text ≤ 56 bytes). The tag is reused on retry.
* Status line (CHAT_REPLY): `#A1B2C3D4 ST3 RESCUE_IN_PROGRESS Team reached location`
* Staff reply (CHAT_REPLY): plain text.
