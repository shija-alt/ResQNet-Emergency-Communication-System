# ResQNet – complete system guide

ESP32 offline emergency communication: a phone sends an SOS over Wi-Fi to an ESP32 gateway; the
message crosses an ESP-NOW mesh to a Rescue Centre receiver; a laptop server shows it on a web
dashboard, where staff accept / reject it, assign a rescue team and chat with the person. Works
with **no internet**. Firebase is an optional, free (Spark) cloud copy.

Related documents: [firebase_integration.md](firebase_integration.md) (cloud design),
[hosting_readiness.md](hosting_readiness.md) (zero-budget hosting),
[hardware_test_checklist.md](hardware_test_checklist.md), [mesh_protocol_v3.md](mesh_protocol_v3.md),
[test_report_2026-12-11.md](test_report_2026-12-11.md), firmware upload: `firmware/README_ARDUINO_UPLOAD.md`.

---------------------------------------------------------------------------------------------------

## 1. Architecture

```
 ┌────────────────┐  Wi-Fi "ResQNet_Gateway"   ┌──────────────┐  ESP-NOW ch 6  ┌────────────────┐
 │ Android phone  │ ─ HTTP 192.168.4.1 ──────► │ Node 1       │ ─────────────► │ Node 2         │
 │ ResQNet app    │   /api/sos /api/chat       │ Gateway      │ ◄── ACK ────── │ Main relay     │──┐
 │ (Flutter)      │   /api/location            │ (AP + STA)   │                └────────────────┘  │ ESP-NOW
 │                │ ◄ /api/messages (replies,  │              │  ESP-NOW ch 6  ┌────────────────┐  │ ch 6
 └────────────────┘   status lines)            │              │ ─────────────► │ Node 3         │──┤
                                               └──────────────┘ ◄── ACK ────── │ Alternative    │  │
                                                                               └────────────────┘  ▼
 ┌──────────────────────────────┐  Wi-Fi "ResQNet_Rescue"   ┌────────────────────────────────────────┐
 │ Rescue Centre laptop         │ ─ HTTP 192.168.4.1 ─────► │ Node 4 – Rescue receiver (AP + STA)   │
 │ backend/live_server.py :8010 │   GET /alerts /api/network│ ACKs every packet back via the relay  │
 │  • local SQLite (live_data/) │   POST /api/reply         │ that delivered it                      │
 │  • dashboard (browser)       │                           └────────────────────────────────────────┘
 │  • optional Firestore copy ──┼──► Firebase your-firebase-project-id (Spark, Admin SDK, RESQNET_CLOUD_SYNC=1)
 └──────────────────────────────┘
```

* **SOS ID** – 8 hex characters made by the phone, carried in every packet
  (`MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B82%`). It is the key everywhere, so
  retries, both relays and the optional internet copy always end up as ONE record.
* **Routing** – Node 1 sends to the main relay (Node 2), waits up to 2 s for Node 4's ACK, retries,
  then uses the alternative relay (Node 3). After a main-relay failure it prefers Node 3 for 60 s.
* **Duplicates** – Node 4 drops repeated packets (retries / both relays); Node 1 drops repeated
  replies; the laptop and Firestore use create-only records keyed by SOS ID / message tag.
* **Rescue workflow** – PENDING → APPROVED (or REJECTED) → TEAM_ASSIGNED → RESCUE_DISPATCHED →
  REACHED_LOCATION → RESCUE_IN_PROGRESS → RESOLVED. Every change is versioned; the phone never
  shows an older status after a newer one.

## 2. Hardware connection diagram and node configuration

Four **ESP32 DevKit (ESP32-WROOM-32)** boards, each powered by USB (5 V). No extra wiring: all
links are radio. Serial monitor **115200 baud**. Board: **ESP32 Dev Module**, core **esp32 3.3.12**.

> ⚠️ **The MAC addresses in this table (`02:00:00:00:00:0X`) are placeholders, not real devices.**
> Replace them with the actual MAC of each board in all four sketches (see the README, *Hardware configuration*).

| Node | Sketch | Role | Own MAC (as configured in peers) | Talks to (ESP-NOW peers) | Wi-Fi AP | HTTP |
|---|---|---|---|---|---|---|
| 1 | `firmware/node1_gateway` | Gateway | `02:00:00:00:00:01` | Node 2 `02:00:00:00:00:02`, Node 3 `02:00:00:00:00:03` | `ResQNet_Gateway` (ch 6), 192.168.4.1 | `/`, `/sos`, `/api/sos`, `/api/chat`, `/api/location`, `/api/messages`, `/api/version` |
| 2 | `firmware/node2_main_relay` | Main relay | `02:00:00:00:00:02` | Node 1, Node 4 | – (STA, ch 6) | – |
| 3 | `firmware/node3_alt_relay` | Alternative relay | `02:00:00:00:00:03` | Node 1, Node 4 | – (STA, ch 6) | – |
| 4 | `firmware/node4_receiver` | Rescue receiver | `02:00:00:00:00:04` | Node 2, Node 3 | `ResQNet_Rescue` (ch 6), 192.168.4.1 | `/`, `/alerts`, `/api/reply`, `/api/replies`, `/api/network`, `/api/version` |

* All four: `WIFI_CHANNEL 6`, protocol v3, identical 97-byte packed `ResQPacket`
  (`type`, `sessionId`, `messageId`, `userId[24]`, `message[64]`), packet types
  SOS 1, ACK 2, CHAT 3, CHAT_REPLY 4, LOCATION 5, REPLY_ACK 6 (+ PROBE 7 for link quality).
* Wi-Fi passwords are set in the two sketches (`password` constant) – not repeated here.
* MAC addresses are fixed in the sketches. **If a board is replaced, update the peer arrays in every
  sketch that lists it** (and re-flash all four, see `firmware/README_ARDUINO_UPLOAD.md`).

Placement for a demo: Node 1 near the phone, Node 4 near the laptop, Node 2 and Node 3 between
them (2–10 m apart indoors). To demonstrate failover, unplug Node 2.

## 3. Prerequisites (this laptop already has them)

| Tool | Version used | Needed for |
|---|---|---|
| Python | 3.14 (`pip install -r backend/requirements.txt`) | backend, tests |
| Flutter | 3.44.4 stable | app build / tests |
| Android SDK | platforms 34–36.1, build-tools 37 | APK |
| Arduino IDE 2 (bundled `arduino-cli` 1.6.0) + esp32 core 3.3.12 | – | firmware |
| Node.js + `firebase_tests/node_modules` (`npm install`) | – | Firestore emulator / rules / dashboard tests |
| Google Cloud SDK 595 | – | optional, read-only checks |

## 4. Firebase (Spark plan, optional)

* Project `your-firebase-project-id`. Billing **off**. Live Firestore rules: deny-all for clients (all access
  goes through the Admin SDK on the laptop). Live database is currently **empty**.
* Admin key: **outside the project** at `%USERPROFILE%\resqnet-secrets\resqnet-admin-new.json`
  (found automatically; override with `RESQNET_FIREBASE_CREDENTIALS`). Never copy it into the project.
* Cloud copy is **off by default**. Turning it on (`RESQNET_CLOUD_SYNC=1`) uploads the queued SOS –
  only do this when you intend to (see §8).
* Check the key without writing anything:
  ```
  cd <project-folder>\backend
  python -c "from rescue_centre.cloud.firestore import make_client; print(len(make_client().run_query('sos_requests', limit=5)), 'cloud SOS docs')"
  ```

## 5. Backend (Rescue Centre laptop)

```
cd <project-folder>\backend
python -m pip install -r requirements.txt                       # once
python -m rescue_centre.local.users add op1 --name "Duty officer" --role operator   # once, asks for a password
python -m rescue_centre.local.users list
```
Start (local only, no Firebase):
```
python live_server.py
```
Check: `http://127.0.0.1:8010/health` → `{"status":"ok",...}`. Logs: `backend\live_data\server.log`.

| Variable | Default | Purpose |
|---|---|---|
| `RESQNET_NODE4_URL` | `http://192.168.4.1` | Node 4 address (laptop on Wi-Fi `ResQNet_Rescue`) |
| `RESQNET_HOST` / `RESQNET_PORT` | `127.0.0.1` / `8010` | listen address (keep 127.0.0.1 unless other PCs need it) |
| `RESQNET_ALLOWED_HOSTS` | `127.0.0.1,localhost` | add the laptop LAN IP if `RESQNET_HOST=0.0.0.0` |
| `RESQNET_CLOUD_SYNC` | off | `1` = Firestore copy |
| `RESQNET_FIREBASE_CREDENTIALS` | external key | override key path |
| `RESQNET_COOKIE_SECURE` | off | `1` only behind HTTPS |
| `RESQNET_LOG_LEVEL` | `INFO` | log detail |

API (cookie login, JSON): `/api/sos`, `/api/sos/{id}`, `PATCH /api/sos/{id}/status`,
`/api/messages`, `/api/rescue-teams`, `/api/personnel`, `/api/devices`, `/api/history`,
`/api/dashboard/stats`, `/api/cloud/status`, `/health`. No CORS headers (same-origin dashboard only).

## 6. Dashboard

Served by the backend: open **http://127.0.0.1:8010** → sign in with the account from §5.
Pages: Overview, Live Emergency Map, Incoming SOS Alerts, Rescue Team, Emergency History,
Messages, Device Network (node status + Diagnostics: Firebase cloud copy state, measured, never
assumed). Updates arrive automatically (the dashboard asks the server every 2 s); if the backend stops, the top bar turns red
("backend not answering"). Works on desktop and phone-size screens.

Never serve the project folder with `python -m http.server` – it would expose every file.

## 7. Flutter app

```
cd <project-folder>
flutter pub get
flutter analyze
flutter test
flutter build apk --release                      # mesh-only testing APK
```
Output: `build\app\outputs\flutter-apk\app-release.apk`. Install: copy to the phone and open it
(allow "install unknown apps"), or `adb install -r build\app\outputs\flutter-apk\app-release.apk`.

The app: SEND SOS → category → Confirm → delivered only after Node 4's ACK; ResQ Connect chat;
live location every 5 s after delivery; rescue status from the mesh; real battery level;
low (15 %) / critical (5 %) battery notifications; Gateway (Node 1) connection line.
Optional internet copy only if built with `--dart-define=RESQNET_CLOUD_URL=https://…` (needs a
public HTTPS Cloud API – not available on the zero budget, see hosting_readiness.md).

## 8. Running the whole demo

1. Power Node 2, Node 3, Node 4, then Node 1 (USB). Wait ~5 s.
2. Laptop: join Wi-Fi **ResQNet_Rescue**. Then:
   ```
   cd <project-folder>\backend
   python live_server.py
   ```
   Open http://127.0.0.1:8010, sign in. Top bar: **Node 4 connected · live**.
3. Phone: join Wi-Fi **ResQNet_Gateway** (stay connected even though it has no internet), open
   ResQNet. Main screen: **Gateway (Node 1): connected**.
4. Tap **SEND SOS** → choose a category → **Confirm and Send**. The phone shows "Delivered" and opens
   ResQ Connect; the dashboard shows the SOS under Incoming SOS Alerts within seconds.
5. Dashboard: **Confirm** → assign a team → Messages: reply → the phone receives the reply and the
   status ("Rescue Team Assigned" …).
6. Failover: unplug Node 2, send another SOS → still delivered (via Node 3).
7. Finish: Dispatched → Reached → In progress → Completed; the phone shows the final status.
8. Optional cloud copy (uploads queued SOS – only with your decision):
   ```
   $env:RESQNET_CLOUD_SYNC = "1"; python live_server.py
   ```
   Device Network → Diagnostics shows "Firebase cloud copy: Connected" after the first real sync.

## 9. Troubleshooting

| Symptom | Check / fix |
|---|---|
| Phone: "Gateway (Node 1): not reachable" | Phone on Wi-Fi `ResQNet_Gateway`? Android may switch to mobile data on a Wi-Fi "without internet" – choose "stay connected". Node 1 powered? |
| SOS "NOT delivered" | Node 4 powered and within range of Node 2 or 3? Serial monitor of Node 1 shows attempts / route. Try again (same SOS ID, no duplicate). |
| Dashboard top bar red "Node 4 not reachable" | Laptop on Wi-Fi `ResQNet_Rescue`? `RESQNET_NODE4_URL` correct? Open http://192.168.4.1/api/version |
| Dashboard "backend not answering" | Start `python live_server.py`; port 8010 free? (`Get-NetTCPConnection -LocalPort 8010`) |
| Port 8010 already in use | Another server (old live_server or `http.server`) – stop it: `Stop-Process -Id <pid>` |
| Accept / Assign buttons fail | An old live_server version is running – restart it with the current code |
| Sign-in fails | Create / list accounts with `python -m rescue_centre.local.users` |
| Firebase "Not connected" in Diagnostics | Internet? Key at `%USERPROFILE%\resqnet-secrets\resqnet-admin-new.json`? Error text shown there and in `live_data\server.log` |
| No battery notification | Android 13+: allow notifications for ResQNet. Battery saver / "restricted" app setting delays background checks (about every 15 min at best) |
| Firmware will not compile | Board "ESP32 Dev Module", esp32 core 3.x; do not install extra ESP-NOW/WebServer libraries |
| Relay not forwarding | All four boards flashed with protocol v3; same channel 6; MACs in peer lists match the boards |
