# ResQNet – ESP32 Offline Emergency Communication System

> Send an SOS **without mobile network or internet**: an Android app hands the alert to an ESP32 mesh,
> which carries it to a Rescue Centre dashboard where staff confirm it, assign a team and chat with the
> person in distress – with every status update travelling back over the same mesh.

![Platform](https://img.shields.io/badge/platform-Android%20%7C%20ESP32%20%7C%20Web-informational)
![Flutter](https://img.shields.io/badge/Flutter-3.x-02569B?logo=flutter)
![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python)
![FastAPI](https://img.shields.io/badge/FastAPI-backend-009688?logo=fastapi)
![ESP32](https://img.shields.io/badge/ESP32-ESP--NOW-E7352C?logo=espressif)
![Firebase](https://img.shields.io/badge/Firebase-Firestore%20(optional)-FFCA28?logo=firebase)

## Live Demo

**ResQNet Rescue Centre Dashboard:** https://resqnet-rescue-centre.onrender.com

> This is a deployed prototype hosted on **Render Free**. The service sleeps when it is not in use, so
> the first visit may take a little time (up to about a minute) to wake up – please wait and refresh if
> the page does not load immediately. The dashboard is protected by a Rescue Centre staff sign-in.

---

## Screenshots

**Rescue Centre dashboard** (generated with *fake test data* – no real people or locations)

| Overview | Incoming SOS alerts |
|---|---|
| ![Dashboard overview](docs/screenshots/dashboard_overview.png) | ![Incoming SOS alerts](docs/screenshots/dashboard_incoming.png) |

| Live emergency map | Device network & diagnostics |
|---|---|
| ![Live emergency map](docs/screenshots/dashboard_map.png) | ![Device network](docs/screenshots/dashboard_devices.png) |

<!-- Add these images to docs/screenshots/, then replace the placeholder cells below. -->

| Android app – SOS screen | Android app – ResQ Connect chat | ESP32 hardware set-up |
|---|---|---|
| 📷 *placeholder* `docs/screenshots/app_sos.png` | 📷 *placeholder* `docs/screenshots/app_chat.png` | 📷 *placeholder* `docs/screenshots/hardware.jpg` |

See [docs/screenshots/README.md](docs/screenshots/README.md) for what each image should show.

---|---|---|
| 📷 *placeholder* `docs/screenshots/app_sos.png` | 📷 *placeholder* `docs/screenshots/app_chat.png` | 📷 *placeholder* `docs/screenshots/dashboard_overview.png` |

| Live emergency map | Incoming SOS + accept / reject | ESP32 hardware set-up |
|---|---|---|
| 📷 *placeholder* `docs/screenshots/dashboard_map.png` | 📷 *placeholder* `docs/screenshots/dashboard_incoming.png` | 📷 *placeholder* `docs/screenshots/hardware.jpg` |

See [docs/screenshots/README.md](docs/screenshots/README.md) for what each image should show.

---

## Why

In floods, landslides or remote areas the mobile network is often the first thing to fail. ResQNet keeps
a minimal but reliable emergency channel alive with low-cost ESP32 boards: no SIM, no internet, no
cloud required – and when internet *is* available, the data is mirrored to the cloud automatically.

## Architecture

```mermaid
flowchart LR
  A[Android app<br/>Flutter] -- Wi-Fi HTTP --> N1[Node 1<br/>Gateway]
  N1 -- ESP-NOW --> N2[Node 2<br/>Main relay]
  N1 -. ESP-NOW failover .-> N3[Node 3<br/>Alternative relay]
  N2 -- ESP-NOW --> N4[Node 4<br/>Rescue receiver]
  N3 -.-> N4
  N4 -- Wi-Fi HTTP --> S[Rescue Centre server<br/>FastAPI + SQLite]
  S --> D[Web dashboard]
  S <-. optional, when online .-> F[(Cloud Firestore)]
  F <-.-> R[Hosted dashboard<br/>Render free tier]
```

* **Offline-first** – the full SOS → accept → assign → resolve workflow runs on the local mesh and a
  laptop; the cloud is an optional mirror.
* **One ID everywhere** – the phone creates an 8-hex SOS ID carried in every packet, so retries, both
  relays and the internet copy always merge into **one** record.
* **Reliable delivery** – Node 1 waits for Node 4's ACK, retries, fails over to the alternative relay
  and remembers the working route; duplicates are dropped at every hop.
* **Honest status** – the app shows "Delivered" only after an end-to-end ACK; status versions never go
  backwards; the dashboard never shows "connected" without a real measurement.

## Features

| Area | Highlights |
|---|---|
| **Android app** (`lib/`) | SOS with category + GPS, delivery confirmation, Try Again with the same SOS ID, live location every 5 s, chat with the Rescue Centre (56-byte mesh messages), rescue status timeline, real battery monitoring with low (15 %) / critical (5 %) notifications, Gateway connection indicator, profile & emergency contact, optional cloud outbox |
| **ESP32 firmware** (`firmware/`) | 4 nodes on ESP-NOW channel 6, 97-byte packed protocol v3 (SOS, ACK, CHAT, REPLY, LOCATION, REPLY_ACK, PROBE), ACK + retry + failover, route memory, duplicate suppression, link-quality probes, HTTP APIs on the gateway and receiver |
| **Rescue Centre server** (`backend/live_server.py`) | Polls Node 4, stores everything in SQLite, rescue workflow state machine with versioned history, teams & personnel, replies over the mesh, local operator/viewer accounts (scrypt), optional Firestore sync with offline queue and conflict handling |
| **Dashboard** (`dashboard_web/`) | Overview, live map (Leaflet), incoming alerts, accept / reject / assign / resolve, history, messages, device network & diagnostics; desktop and mobile layouts |
| **Cloud** (optional) | Firestore with deny-all client rules, Admin-SDK-only servers, least-privilege service accounts, phone Cloud API with Firebase ID tokens, rate limiting and input validation |

## Technology stack

* **Mobile:** Flutter / Dart, `http`, `geolocator`, `battery_plus`, `flutter_local_notifications`, `workmanager`, Firebase Auth (anonymous)
* **Embedded:** ESP32 DevKit (ESP32-WROOM-32), Arduino-ESP32 core 3.x, ESP-NOW, `WebServer`, FreeRTOS queues
* **Backend:** Python, FastAPI, Uvicorn, Pydantic, SQLite, Firebase Admin SDK
* **Frontend:** vanilla JavaScript modules, Leaflet, Firebase JS SDK (optional mode)
* **Cloud / DevOps:** Cloud Firestore + security rules, Firebase Emulator Suite, Render (free web service), Docker / Cloud Run (prepared)
* **Testing:** Python `unittest`, `flutter_test`, `@firebase/rules-unit-testing`, Playwright (headless Chrome), `arduino-cli` compile checks

## Repository structure

```
lib/                 Flutter app (SOS flow, mesh protocol, chat, battery, cloud outbox)
test/                Flutter unit & widget tests
android/             Android project (launcher icons, splash, notifications)
firmware/            ESP32 sketches: node1_gateway, node2_main_relay, node3_alt_relay, node4_receiver
backend/
  live_server.py     Rescue Centre server + dashboard host
  cloud_api.py       Optional phone-facing Cloud API
  rescue_centre/     bridge, mesh sender, local DB, cloud sync, schema, packet parser
  tests/             backend tests (incl. Firestore emulator tests)
dashboard_web/       Rescue Centre web dashboard
firebase_tests/      Firestore security-rules and dashboard end-to-end tests
firestore.rules      Firestore security rules
render.yaml          Free hosting blueprint (Render)
docs/                Architecture, protocol, setup, testing and deployment guides
```

## Hardware configuration (required before running)

The firmware in this repository contains **placeholders** instead of the author's device details.
It compiles as is, but the mesh **will not work** until you configure it for your own boards.

**1. Board MAC addresses – placeholders that must be replaced.**
The addresses `02:00:00:00:00:01` … `02:00:00:00:00:04` are *examples, not real devices* (marked
`PLACEHOLDER` in the code). ESP-NOW only talks to the exact MAC addresses listed, so read the real
STA MAC of each board (flash any sketch and look at the Serial Monitor at 115200 baud, or run
`WiFi.mode(WIFI_STA); Serial.println(WiFi.macAddress());`) and enter it everywhere it is used:

| Placeholder | Board | Replace in |
|---|---|---|
| `02:00:00:00:00:01` | Node 1 – Gateway | `node2_main_relay.ino` (`gatewayMAC`), `node3_alt_relay.ino` (`gatewayMAC`) |
| `02:00:00:00:00:02` | Node 2 – Main relay | `node1_gateway.ino` (`mainRelay`), `node4_receiver.ino` (`mainRelayMAC`), `node2_main_relay.ino` (`expectedMac`) |
| `02:00:00:00:00:03` | Node 3 – Alternative relay | `node1_gateway.ino` (`alternateRelay`), `node4_receiver.ino` (`alternativeRelayMAC`), `node3_alt_relay.ino` (`expectedMac`) |
| `02:00:00:00:00:04` | Node 4 – Rescue receiver | `node2_main_relay.ino` (`receiverMAC`), `node3_alt_relay.ino` (`receiverMAC`) |

**2. Wi-Fi passwords – placeholders.** Replace `CHANGE_ME_8plus_chars` (8–63 characters) in
`node1_gateway.ino` (access point `ResQNet_Gateway`, joined by the phone) and `node4_receiver.ino`
(access point `ResQNet_Rescue`, joined by the Rescue Centre laptop). Do not commit your real passwords.

**3. Keep these consistent (already set, change only together):**
* `WIFI_CHANNEL 6` in all four sketches – ESP-NOW peers must share the channel of the access points.
* Protocol v3 on **all four boards** – flash them together (`firmware/README_ARDUINO_UPLOAD.md`).
* Both access points use `192.168.4.1` (separate networks): the app's gateway address is
  `espBaseUrl` in `lib/config.dart`; the laptop server's Node 4 address is `RESQNET_NODE4_URL`
  (default `http://192.168.4.1`).

**4. Build tools:** Arduino IDE 2 with the **esp32** board package 3.x, board *ESP32 Dev Module*; the
sketches use only libraries bundled with that package. After flashing, each board prints its role,
its MAC and "protocol 3" on the Serial Monitor – check the MACs match your configuration.

**5. Placement for a first test:** Node 1 next to the phone, Node 4 next to the laptop, Nodes 2 and 3
between them (a few metres apart). Unplug Node 2 to see the automatic failover to Node 3.

## Getting started

### 1. Firmware (4 × ESP32)
Configure the boards as described in [Hardware configuration](#hardware-configuration-required-before-running),
then flash all four (`firmware/README_ARDUINO_UPLOAD.md`). Node table and diagram:
[docs/system_guide.md](docs/system_guide.md#2-hardware-connection-diagram-and-node-configuration).

### 2. Rescue Centre server + dashboard
```bash
cd backend
pip install -r requirements.txt
python -m rescue_centre.local.users add op1 --name "Duty officer" --role operator   # asks for a password
python live_server.py            # http://127.0.0.1:8010  (laptop on Wi-Fi "ResQNet_Rescue")
```

### 3. Android app
```bash
flutter pub get
flutter test
flutter build apk --release      # build/app/outputs/flutter-apk/app-release.apk
```
Connect the phone to Wi-Fi **ResQNet_Gateway** and press **SEND SOS**.

### 4. Firebase (optional)
Firebase is **not required** for the offline system. To enable the cloud mirror, create your own
Firebase project and replace the placeholders (`your-firebase-project-id`, `YOUR_FIREBASE_…`) –
e.g. with `flutterfire configure` for `lib/firebase_options.dart` and `android/app/google-services.json`,
and `dashboard_web/js/firebase-config.js`. Keep the Admin SDK key **outside** the repository and point
`RESQNET_FIREBASE_CREDENTIALS` to it. Then start the server with `RESQNET_CLOUD_SYNC=1`.

## Testing

| Suite | Command | Result at publication |
|---|---|---|
| Backend (incl. Firestore emulator) | `cd firebase_tests && npx firebase emulators:exec --only firestore,auth --project demo-resqnet --config ../firebase.json "cd ../backend && python -m unittest discover -s tests"` | 279 passed |
| Firestore security rules | `cd firebase_tests && npm install && npm test` | 87 passed |
| Dashboard (end-to-end, emulator) | `npm run test:dashboard` / `npm run test:model` | 15 + 19 passed |
| Flutter | `flutter analyze && flutter test` | no issues, 78 passed |
| Firmware | `arduino-cli compile --fqbn esp32:esp32:esp32 firmware/<node>` | 4 / 4 compile |

Automated tests use fakes and the Firebase **emulator** (`demo-resqnet`), never a live project.
End-to-end hardware tests follow [docs/hardware_test_checklist.md](docs/hardware_test_checklist.md).

## Deployment

* **Local / field (zero cost):** laptop server + dashboard next to Node 4 – the primary architecture.
* **Free cloud dashboard:** [render.yaml](render.yaml) deploys the Rescue Centre server in *cloud mode*
  on Render's free tier, fed through Firestore (Spark plan) – see [docs/free_hosting_render.md](docs/free_hosting_render.md).
  Free tiers sleep when idle and have usage limits.
* **Phone Cloud API:** containerised (`backend/Dockerfile`) for Cloud Run or Render –
  [docs/cloud_run_deployment.md](docs/cloud_run_deployment.md).

## Security design

* No credentials in the repository; the Admin SDK key is loaded from outside the project or from a
  host secret (`RESQNET_FIREBASE_CREDENTIALS` / `RESQNET_FIREBASE_CREDENTIALS_JSON`).
* Firestore clients are denied by default; operator / viewer / bridge / mesh-sender roles are enforced
  in [firestore.rules](firestore.rules) with versioned, immutable status history.
* The mesh sender reads only a minimal `mesh_delivery` document (no personal data).
* Local accounts use scrypt hashes, HttpOnly SameSite cookies and a host allow-list.
* Input validation (GPS ranges, message byte limits, body size limits) and rate limiting on public APIs.

## Documentation

[System guide](docs/system_guide.md) · [Mesh protocol v3](docs/mesh_protocol_v3.md) ·
[Firebase integration](docs/firebase_integration.md) · [Firestore schema](docs/firestore_schema.md) ·
[Dashboard](docs/rescue_dashboard.md) · [Test report](docs/test_report_2026-12-11.md) ·
[Hardware checklist](docs/hardware_test_checklist.md) · [Free hosting](docs/free_hosting_render.md)

## Limitations

* Radio range and timing depend on the environment; ESP-NOW traffic is not encrypted (planned).
* Free hosting tiers sleep when idle; the offline mesh does not depend on them.
* The Android build uses a placeholder application ID (`com.example.rescue_mesh`).

## Author

**Shija KJ**  
Electronics & Communication Engineering

- **LinkedIn:** https://www.linkedin.com/in/shija-kj-a91558335/
- **Email:** shijaelizabeth070@gmail.com

## License

_To be chosen (e.g. MIT) – add a `LICENSE` file before publishing._
