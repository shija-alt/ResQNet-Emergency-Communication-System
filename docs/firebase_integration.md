# ResQNet – Firebase integration and deployment

> **Hybrid architecture (2026-12-11).** Phones → HTTPS → Cloud API on **Cloud Run** → Firestore;
> Rescue Centre laptop ↔ Firestore. Both through the Admin SDK; client Firestore access stays closed
> (live rules = deny-all). Deployment steps: **[cloud_run_deployment.md](cloud_run_deployment.md)**.
> Real hardware tests: [hardware_test_checklist.md](hardware_test_checklist.md).

Firebase is an **optional second path**. The ESP32 mesh (Phone → Node 1 → Node 2/3 → Node 4 →
laptop) works with no internet, and nothing in it waits for Firebase. No firmware, MAC address,
channel, packet format or ESP-NOW routing was changed for this integration.

```
                 ESP-NOW mesh (always)                         Rescue Centre laptop
Phone ──Wi-Fi──► Node 1 ─► Node 2/3 ─► Node 4 ◄──GET /alerts── backend/live_server.py  (port 8010)
  │                                                               │  local SQLite = working copy
  │ internet (optional)                                           │  dashboard_web (server mode)
  └──HTTPS + Firebase ID token──► backend/cloud_api.py (Cloud Run)│
                                      │ Admin SDK                 │ CloudSync (RESQNET_CLOUD_SYNC=1)
                                      ▼                           ▼
                               Firestore project your-firebase-project-id ◄──┘   (both directions)
```

* The **SOS ID** (8 hex characters, inside every mesh packet) is the key everywhere. The mesh copy
  and the internet copy of the same SOS end up as **one** record, never two.
* The laptop's SQLite database is the working copy. When Firestore and the laptop disagree on a
  status, **the cloud wins** and the local entry is kept in `history_conflicts` (shown on the dashboard).
* Collections are the existing ones (`sos_requests`, `sos_requests/{id}/messages`,
  `sos_requests/{id}/status_history`, `rescue_teams`, `rescue_personnel`, `rescue_assignments`,
  `nodes`, `users`). The API maps the spec's field names onto them (see `backend/rescue_centre/cloud/api_model.py`).

## 1. Secrets – where they live

| Secret | Where | Never in |
|---|---|---|
| Service-account JSON (Admin SDK, laptop only) | `backend/serviceAccountKey.json` (git-ignored) **or** any path in `RESQNET_FIREBASE_CREDENTIALS` | Flutter, `dashboard_web`, git, the Cloud Run image (`.dockerignore` + build check) |
| Cloud API credentials | none – Cloud Run service identity `resqnet-cloud-api` (`roles/datastore.user` only), `RESQNET_FIREBASE_AUTH=adc` | anywhere |
| Rescue Centre staff passwords | `live_server.py` local users (scrypt hashes in `live_data/`, git-ignored) | code |
| Phone identity | Firebase **anonymous** sign-in → short-lived ID token, verified by `cloud_api.py` | – |

`lib/firebase_options.dart` and `android/app/google-services.json` contain only public client
config (API key + app id). They are not secrets; access is controlled by the deployed Firestore rules
(deny-all for clients in the hybrid architecture). Optional hardening: restrict the API key to the
Android app / required APIs in Google Cloud Console → Credentials.

> The service-account key in `backend/` has been on this laptop for the whole project. If it was ever
> copied, shared or committed anywhere, rotate it in Google Cloud Console → IAM → Service accounts → Keys.

## 2. Environment variables

**`backend/live_server.py`** (Rescue Centre laptop)

| Variable | Default | Meaning |
|---|---|---|
| `RESQNET_CLOUD_SYNC` | off | `1` = sync with Firestore. Off = fully local, Firebase never loaded |
| `RESQNET_FIREBASE_CREDENTIALS` | `backend/serviceAccountKey.json` | Admin SDK key path |
| `RESQNET_NODE4_URL` | `http://192.168.4.1` | Node 4 receiver |
| `RESQNET_LIVE_DB` | `backend/live_data/live_queue.db` | SQLite file |
| `RESQNET_HOST` / `RESQNET_PORT` | `127.0.0.1` / `8010` | Listen address |
| `RESQNET_ALLOWED_HOSTS` | `127.0.0.1,localhost` | Host header allow-list (add the LAN IP if other PCs open the dashboard) |
| `RESQNET_COOKIE_SECURE` | off | `1` when served over HTTPS |
| `RESQNET_LOG_LEVEL` | `INFO` | JSON log in `live_data/server.log` |

**`backend/cloud_api.py`** (phone-facing, needs a public HTTPS address)

Full list (credentials mode, rate limits, proxy hops, timeouts): [cloud_run_deployment.md – Environment variables](cloud_run_deployment.md#environment-variables).
`FIRESTORE_EMULATOR_HOST` + `RESQNET_FIREBASE_PROJECT_ID=demo-resqnet` = tests only.

**Flutter** – one build flag: `--dart-define=RESQNET_CLOUD_URL=https://<cloud_api address>`.
Without it the app is mesh-only, exactly as before.

## 3. Firebase configuration for the hybrid architecture

1. Anonymous sign-in: **enabled** (done by you, confirmed on live 2026-12-11).
2. **Rules: keep the live deny-all rules. Do not deploy `firestore.rules`.** Nothing in the hybrid
   architecture reads or writes Firestore from a client. The local `firestore.rules` (81 tests) is kept
   for the optional direct-Firestore dashboard / Phase-2 bridge / standalone mesh sender. Enable one of
   those only after: (a) the `createdBy` fix below, (b) your approval to deploy rules + indexes.
   * Known issue for that optional path (verified in the emulator, not fixed – not needed now):
     team/personnel records created on the laptop have no `createdBy`, so the Firebase-mode dashboard
     cannot edit them. Fix: in `firestore.rules` lines 492 and 521 use
     `request.resource.data.get('createdBy', null) == resource.data.get('createdBy', null)`
     (passes all 81 rules tests + 3 new ones).
3. **Indexes: none needed.** Every Cloud API / laptop query works without a composite index (checked on
   live). `firestore.indexes.json` is only for the optional paths (the standalone mesh sender needs
   the `messages (senderRole, meshDelivery)` collection-group index).
4. New collection `rate_limits` (Cloud API counters, hashed keys, `expireAt` for a TTL policy).
5. Never run a bare `firebase deploy` – always `--only …`.

## 4. Running on the Rescue Centre laptop

```
python -m pip install -r backend/requirements.txt
cd backend
set RESQNET_CLOUD_SYNC=1            (PowerShell: $env:RESQNET_CLOUD_SYNC="1")
python live_server.py
```
Open `http://127.0.0.1:8010` → log in → dashboard in **server mode** (badge "RESCUE CENTRE SERVER –
real ESP32 data"). The top bar shows the cloud state: online / offline + how much is waiting.
With no internet the laptop keeps working; everything waiting is sent when the internet returns.

Laptop REST API (cookie login, JSON only): `GET /api/sos`, `GET /api/sos/{id}`,
`PATCH /api/sos/{id}/status` (`{"status":"APPROVED|REJECTED|TEAM_ASSIGNED|…|RESOLVED","expectedVersion":n,…}`;
aliases ACCEPT/REJECT/RESOLVE), `GET|POST /api/messages`, `GET|POST /api/rescue-teams`,
`PATCH /api/rescue-teams/{id}`, `POST|PATCH /api/personnel[/{id}]`, `GET /api/devices`,
`GET /api/history[?all=1]`, `GET /api/dashboard/stats`, `GET /api/cloud/status`, `GET /health`.

## 5. Running the phone-facing Cloud API

Local try-out:
```
cd backend
python -m uvicorn cloud_api:app --host 0.0.0.0 --port 8080
```
Endpoints (all need `Authorization: Bearer <Firebase ID token>`; a phone only ever sees its own SOS):
`POST /api/sos` (create-only, same SOS ID twice = one record), `GET /api/sos`, `GET /api/sos/{id}`,
`POST /api/messages`, `GET /api/messages?alertId=`, `PUT|GET /api/users/me`, `GET /health`.
Validation and protection:
* GPS in range (0,0 and one-coordinate-only refused), plausible timestamps, no control characters,
  phone `^\+?[0-9 ()-]{6,20}$`, chat ≤ 56 UTF-8 bytes (the mesh limit), bodies ≤ 16 KiB (413).
* `meshMessage` (the packed SOS text) is **required** and must carry the same SOS ID. A mesh-only SOS
  (no owner yet) is linked to a phone only if the text matches the radio packet exactly; another
  phone, or a wrong text, gets 409 "This SOS ID cannot be linked to this phone."
* If an internet copy arrives with the right ID but a different text, the laptop shows the radio
  packet's data only and a **Warning** in the SOS details (`appCopyMismatch` in the API).
* Rate limits per user **and** per IP (429 + `Retry-After`), in memory plus a Firestore counter shared
  by all Cloud Run instances for writes. If Firestore cannot be reached to count, the SOS is let
  through – the limiter is never the reason an SOS is lost.
* No `/docs`, `/redoc` or `/openapi.json`. Only `/health` is public.

Cloud Run: `backend/Dockerfile`, `backend/.dockerignore`, `backend/requirements-cloud.txt` and the
step-by-step guide [cloud_run_deployment.md](cloud_run_deployment.md) (no key file; service identity
via Application Default Credentials).

## 6. Building the app

```
flutter build apk --release --dart-define=RESQNET_CLOUD_URL=https://<cloud_api address>
```
What the app does with it:
* Every SOS attempt (delivered over the mesh **or not**) is also put in an outbox on the phone and
  sent to `POST /api/sos` when there is internet. Nothing leaves the outbox until the server answers 2xx.
* Chat messages go the same way (same `[TAG]` as the mesh copy, so they are never doubled).
* Rescue status is fetched from the cloud every 30 s and on app resume, and applied through the same
  ordered `applyStatus` path as mesh status lines – the two can never contradict or go backwards.
* Profile (person icon, top right): name, phone, emergency contact – saved on the phone, copied to `users/{uid}`.
* Screens show one honest line: "Internet copy: sent / N waiting / no internet – saved on this phone…".

## 7. Tests

| Command | What | Result (2026-12-11, hybrid preparation) |
|---|---|---|
| `cd firebase_tests && npx firebase emulators:exec --only firestore,auth --project demo-resqnet --config ../firebase.json "cd ../backend && python -m unittest discover -s tests"` | All Python tests incl. 18 API, 16 Cloud API security, 17 emulator cloud tests | 268 OK |
| `cd firebase_tests && npm test` | Firestore rules | 81/81 |
| `npm run test:dashboard` | Firebase-mode dashboard e2e | 15/15 |
| `npm run test:model` | Dashboard model | 19/19 |
| `flutter analyze && flutter test` | App incl. 10 CloudSync tests | no issues, 62/62 |

All of these use the **emulator or fakes**, never `your-firebase-project-id`. In addition (scratch scripts, not
part of the suites): the Cloud Run image contents were staged per `.dockerignore`, installed from
`requirements-cloud.txt` in a fresh venv and run with the production settings against the Firestore +
Auth emulators (real anonymous-sign-in tokens through `verify_id_token`): 14/14 checks. The
server-mode dashboard was driven in headless Chrome (login, devices, map, teams, reject, accept →
assign → messages → resolve, history): 12/12.

**Not tested yet:** Docker build (no Docker on this laptop), Cloud Run, the service identity's IAM,
the live Firebase project, real ESP32 nodes, a real phone.

### Manual end-to-end checklist (after §3–§6)
1. Phone with internet sends SOS → one record on the dashboard marked mesh + app.
2. Nodes off, phone with internet → SOS arrives via app only.
3. Laptop offline → Accept/Assign/Resolve still work; after reconnecting Firestore shows the same history.
4. Phone offline → SOS shows "saved on this phone"; reconnect → it is sent once.
5. Same SOS sent twice (Try Again) → still one record.
6. Status changes appear on the phone (from the cloud and the mesh) in order.
