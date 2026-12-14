# ResQNet Phase 2 – Node 4 → Firebase bridge

The bridge runs on the Rescue Centre laptop. It reads the **existing** Node 4
endpoint `GET http://192.168.4.1/alerts`, saves every packet in a local queue on
disk, and then syncs it to Cloud Firestore. No ESP32 firmware, Flutter code or
`dashboard.py` was changed. `dashboard.py` keeps working alongside the bridge.

```
Phone ─Wi-Fi─► Node 1 ─ESP-NOW─► Node 2/3 ─ESP-NOW─► Node 4 ◄─Wi-Fi (GET /alerts)─ Bridge
                       ACK ◄──────────────────────── Node 4          │ local SQLite queue
                                                                     ▼ (internet)
                                                               Cloud Firestore (rules apply)
```

## 1. What it syncs

| Mesh data (Node 4 `/alerts`) | Firestore | Duplicate key |
|---|---|---|
| SOS packet in app format | `sos_requests/{SOS ID}` (built by Phase 1 `schema.new_sos_request_from_mesh`) + `mesh_sessions/{session}` | SOS ID. A retried SOS on a new Gateway session merges into the same record (`mesh.sessionIds`). |
| SOS without SOS ID (`HELP` from the Gateway web form) or broken text | **nothing**: HELD in the local queue | — |
| CHAT `[TAG] text` / untagged | `sos_requests/{id}/messages/u_TAG` or `m_<session>_<msgId>` | message ID; merges with the phone's own `u_TAG` copy |
| Session location (from `LOCATION` packets) | `sos_requests/{id}/locations/s<session>_<fixUnix>_<hash>` | session + fix time + coordinates |
| Bridge's own observation of Node 4 | `nodes/node4` (`lastSeenAt`, `lastPollOk`, `lastError`) | latest state |

Kept exactly as sent: GPS (5 decimals), `@NOGPS` (→ `location: null`, **never**
filled from the trail or anywhere else), phone time `T…` (→ `deviceCreatedAt`),
battery `B15%` / `B5%T` (→ `battery {percent, isTest}`), category, DEMO
(→ `simulated: true`), the full original packet text (`meshMessage`).

Node 4 has no clock (`receivedAt` is uptime). `mesh.firstReceivedAt` /
`lastSeenAt` are **estimated** as bridge time − `seconds_ago` (±2 s).

## 2. How offline sync works

1. **Save first.** Each poll, new packets are written to
   `backend/bridge_data/bridge_queue.db` (SQLite, WAL, `synchronous=FULL`) and
   committed to disk **before** any internet call. Seeing the same packet on
   the next poll is a no-op (key = Gateway session + message ID).
2. **Send separately.** A second thread sends queued rows to Firestore. Polling
   never waits for the internet, so Node 4 is still read every 2 s while offline.
3. **Synced means confirmed.** A row becomes `SYNCED` only after Firestore
   answered the commit with success. If the answer is lost (timeout) the row
   stays `PENDING`; on retry the create-only write finds the document already
   there and the row is then marked `SYNCED` – no duplicate is created.
4. **Retry.** No internet / 5xx / 429 / timeout → retry with backoff (1 s … 60 s,
   forever). Chat/location whose SOS is not in Firestore yet → `WAITING_SESSION`,
   released as soon as its SOS syncs. Refused by rules → `REJECTED`, kept,
   retried every 10 min. Unexpected error → `DEAD`, kept, `requeue` command.
   Rows are **never deleted**.
5. **Restart.** Stopping the bridge (Ctrl+C, crash, laptop off) loses nothing
   that was already polled; the next start continues from the queue file.
6. **Staff decisions are safe.** On an existing record the bridge only changes
   `mesh`, `updatedAt` and **empty** intake fields, with an optimistic lock on
   the document version. A staff status change at the same moment wins; the
   bridge re-reads and retries.

**ACK honesty.** The Gateway's "delivered" still means *Node 4 received it*
(ESP-NOW ACK, unchanged). Whether it reached Firebase is shown only by the
bridge: log lines, `python -m rescue_centre.bridge status`, and
`http://127.0.0.1:8765/status`. Nothing reports "synced" before Firestore
confirmed the write.

## 3. Security (Option A)

* The bridge signs in with its **own e-mail/password account**, not the Admin
  service-account key. Firestore REST + ID token → **every write is checked by
  `firestore.rules`**.
* An account is a bridge only while `bridges/{uid}.active == true`. That
  document can be created/changed only with the Admin SDK.
* The bridge **can**: create `sos_requests` as `PENDING`/version 0/no owner; add
  mesh details and fill empty location/battery/time; create mesh copies of
  user messages; mark a phone message `viaMesh`; create GPS points,
  `mesh_sessions`, and write `nodes/node4` as itself; read `sos_requests`,
  `mesh_sessions` and its own `bridges` doc.
* It **cannot**: change rescue status/stamps/owner/chat/app fields, remove
  session IDs, overwrite an existing location, write replies, read
  `sos_reports`/`users`/`staff`/messages, edit `bridges`, or delete anything.
* Deactivate it instantly: `setup_bridge_account --email … --deactivate --confirm`.

## 4. Run the tests (no Firebase, no hardware needed)

```powershell
cd <project-folder>\backend
python -m unittest discover -s tests -t . -v      # 155 tests: 46 Phase 1 + 109 bridge
```

Rules tests (local emulator, never the real project; needs Java):
```powershell
cd <project-folder>\firebase_tests
npm test                                          # expected: 60 tests (48 Phase 1 + 12 bridge)
```

## 5. Connect the bridge to Firebase (do these in order – they change your live project)

1. **Rules tests pass** in the emulator (`npm test` above, all 60).
2. **Deploy the rules** (only after you decide to):
   ```powershell
   cd <project-folder>
   firebase_tests\node_modules\.bin\firebase.cmd login
   firebase_tests\node_modules\.bin\firebase.cmd deploy --only firestore:rules --project your-firebase-project-id
   ```
3. **Enable e-mail/password sign-in** (if not already, staff use it too):
   Firebase Console → Authentication → Sign-in method → Email/Password → Enable.
4. **Create the bridge account** (Admin SDK, uses `backend/serviceAccountKey.json`):
   ```powershell
   cd <project-folder>\backend
   python -m pip install -r requirements.txt
   python -m rescue_centre.bridge.setup_bridge_account --email bridge@resqnet.local
   python -m rescue_centre.bridge.setup_bridge_account --email bridge@resqnet.local --confirm
   ```
   The first command is a dry run. The second prints the password **once**.
5. **Settings:** copy `backend\bridge.env.example` to `backend\bridge.env`, fill in
   the Web API key (Console → Project settings → General) and the e-mail/password.
6. **Check (read-only):**
   ```powershell
   python -m rescue_centre.bridge check
   ```
   Expected: `Sign-in OK` and `bridges/{uid} document found and active`.

## 6. Connect Node 4

The laptop needs **two** connections at once:
* **Wi-Fi → `ResQNet_Rescue`** (password `rescue12345`) – Node 4, no internet.
* **Internet** via Ethernet or USB tethering from a phone.

Windows may try to reach the internet through the Node 4 Wi-Fi. Make the
internet adapter preferred (PowerShell **as Administrator**; adapter names from
`Get-NetIPInterface`):
```powershell
Set-NetIPInterface -InterfaceAlias "Wi-Fi" -InterfaceMetric 50
Set-NetIPInterface -InterfaceAlias "Ethernet" -InterfaceMetric 10   # or the USB tethering adapter
```
Verify both paths:
```powershell
curl.exe http://192.168.4.1/alerts
Test-NetConnection firestore.googleapis.com -Port 443
cd <project-folder>\backend
python -m rescue_centre.bridge check-node4     # read-only, queues nothing
```

## 7. Run the bridge

```powershell
cd <project-folder>\backend
python -m rescue_centre.bridge run             # Ctrl+C to stop
```
Other commands (work while it is stopped too):
```powershell
python -m rescue_centre.bridge status          # queue counts, Node 4 last seen
python -m rescue_centre.bridge list PENDING    # or HELD / WAITING_SESSION / REJECTED / DEAD / SYNCED
python -m rescue_centre.bridge malformed       # malformed packets seen from Node 4
python -m rescue_centre.bridge requeue         # retry DEAD + REJECTED (never HELD)
```
Live status page: <http://127.0.0.1:8765/status> (this laptop only).
Log file: `backend\bridge_data\bridge.log` (rotated, 5 × 2 MB).

## 8. Test with the real ESP32 Node 4

Do one step at a time and compare with the expected result.

| # | Do | Expected |
|---|---|---|
| 1 | All 4 boards on, bridge running, phone sends MEDICAL SOS with GPS | App shows delivered; bridge log `SOS #… queued` then `synced`; Firestore `sos_requests/{id}` with same lat/lon/battery/category, `rescueStatus PENDING`; `mesh_sessions/{session}` |
| 2 | Phone sends an SOS with GPS off (`@NOGPS`) | Record `location: null`; no coordinates anywhere |
| 3 | Send chat from ResQ Connect | `messages/u_TAG` with the text; app's own copy (if online) merges into the same doc |
| 4 | Keep GPS sharing on 30 s | Points in `locations/` every ~5 s, no repeats of the same fix |
| 5 | Unplug laptop internet, send 3 SOS + chats | App still says delivered (Node 4 ACK). Bridge: `Firebase NOT reachable … kept in the local queue`; `status` shows PENDING, **not** SYNCED |
| 6 | Ctrl+C the bridge, start it again (still offline) | Same PENDING count after restart |
| 7 | Reconnect internet | `Firebase reachable again`; all rows SYNCED; each SOS once in Firestore |
| 8 | "Try Again" on the phone for the same SOS | Still one record; `mesh.sessionIds` has both sessions |
| 9 | Gateway web form (`http://192.168.4.1`, `HELP`) | Log `HELD locally`; `list HELD` shows it; nothing in Firestore |
| 10 | Power-cycle Node 4 | Log warns Node 4 restarted; `nodes/node4.lastPollOk` false then true |
| 11 | In the Console, approve an SOS, then resend that SOS from the phone | Status stays APPROVED; only `mesh` changes |

## 9. Known limitations

* **Not yet run against real Firebase or real hardware.** Tested with fakes
  (fake Node 4 that copies the firmware's behaviour, fake Firestore/Auth with
  real precondition semantics and a Python copy of the bridge rules).
* **Rules emulator tests were written but not executed here** (the emulator
  cannot be downloaded in the environment where this was built). Run `npm test`.
* **Node 4 keeps only 40 alerts and 8 sessions in RAM.** Packets that arrive
  and get pushed out (or are lost in a Node 4 reboot) before the bridge polls
  them cannot be recovered. The bridge warns when it detects this.
* **GPS trail resolution** = what Node 4 still holds at poll time (latest fix
  per session). While Node 4 is unreachable, intermediate fixes are lost.
* **Times are estimates** (Node 4 has no clock), about ±2 s.
* **The phone cannot see Firebase sync status** – ACK means Node 4 received it.
  Reporting it back needs a firmware change (Phase 3 candidate).
* **SOS without SOS ID stay HELD.** A safe unique ID strategy is still open
  (e.g. Gateway-assigned ID in firmware, Phase 3).
* A Gateway session number reused for a *different* SOS (32-bit random,
  very unlikely) is marked DEAD with a clear message instead of being merged.
* If a phone message and a mesh message share a `[TAG]` but differ in text, the
  bridge only marks the phone copy `viaMesh` (it may not read messages).
* The bridge does not update `sos_requests.chat` (last message summary).
