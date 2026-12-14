# ResQNet – test report (2026-12-11)

Legend: **TESTED** = automated test passed on this laptop · **SIMULATED** = passed with fakes /
emulator / a fake Node 4 · **PENDING HARDWARE TEST** = needs the four ESP32 boards and a phone ·
**PENDING USER APPROVAL** = would change live data.

No physical ESP32 test was performed in this phase. Earlier the user reported a successful real DEMO
SOS (phone → Node 1 → mesh → Node 4 → dashboard); that observation is the user's, not re-tested here.

## 1. Automated suites (all run on 2026-12-11, final run)

| Suite | Command | Result |
|---|---|---|
| Python backend (incl. Cloud API, sync, security, emulator) | `npx firebase emulators:exec --only firestore,auth … "python -m unittest discover -s tests"` | **270/270 OK** |
| Firestore security rules | `npm test` (firebase_tests) | **81/81** |
| Dashboard, Firebase mode (headless Chrome + emulator) | `npm run test:dashboard` | **15/15** |
| Dashboard model | `npm run test:model` | **19/19** |
| Flutter analyze | `flutter analyze` | **no issues** |
| Flutter tests | `flutter test` | **78/78** |
| Android testing APK | `flutter build apk --release` | **built**: `build\app\outputs\flutter-apk\app-release.apk`, 54.6 MB, 23:23, label ResQNet, targetSdk 36, debug-signed (testing only) |
| Firmware compile (arduino-cli 1.6.0, esp32 3.3.12, ESP32 Dev Module) | `arduino-cli compile --fqbn esp32:esp32:esp32` | **4/4 compile** (flash 73 / 67 / 67 / 72 %, RAM 15 / 13 / 13 / 16 %; only `-Wvolatile` deprecation warnings) |

During the Python run the live Firebase key was blocked (`RESQNET_FIREBASE_CREDENTIALS` pointed to a
non-existent file): no test can reach the live project.

## 2. Additional checks (scratch scripts, not part of the suites)

| Check | Result | Type |
|---|---|---|
| New server code on a **copy** of the real `live_data` (20 queued SOS) | starts, upgrades the DB copy, shows all 20 SOS (10 pending, 10 accepted); real files byte-identical before/after; copy queue still 20 pending / 0 attempts | TESTED (real data copy) |
| Server-mode dashboard, headless Chrome, fake Node 4 | 13/13: login (wrong password refused), no banner, Diagnostics, device status, map, invalid phone refused, team + personnel, reject with reason, accept → assign, messages both ways, dispatched → resolved, history, personnel released | SIMULATED |
| Dashboard live behaviour | new radio SOS appears without refresh; map markers + latest location fix; 7 pages on a 390 px phone screen; backend stopped → red "backend not answering" | SIMULATED |
| Live Firebase (read-only) | new external key authenticates (token issued, signs with new key id `<key-id>`); Firestore reads OK; live DB empty | TESTED (read-only) |
| Firestore writes | only against the emulator (`demo-resqnet`) | SIMULATED |

## 3. End-to-end test plan and status

| # | Path / scenario | How it is covered | Status |
|---|---|---|---|
| 1 | Flutter app → Node 1 (`POST /api/sos`, ACK wait, Try Again same ID) | widget + phase-3 tests with a fake Gateway | SIMULATED · PENDING HARDWARE TEST |
| 2 | Node 1 → Node 2 (main relay) | firmware logic reviewed; compiles | PENDING HARDWARE TEST |
| 3 | Node 1 → Node 3 (alternative route after main fails, 60 s route memory) | firmware logic reviewed; compiles | PENDING HARDWARE TEST |
| 4 | Relay → Node 4, ACK back to Node 1 | firmware logic reviewed; compiles | PENDING HARDWARE TEST |
| 5 | Node 4 → backend (`/alerts`, `/api/network`, `/api/reply`) | backend tests with fake Node 4 | SIMULATED · PENDING HARDWARE TEST |
| 6 | Backend → dashboard (live, no refresh) | headless Chrome | SIMULATED |
| 7 | Dashboard → accept / reject / assign / resolve, status saved | backend tests + headless Chrome | SIMULATED |
| 8 | Backend → Firebase (create-only, duplicates, offline queue, conflict "cloud wins") | emulator tests | SIMULATED · PENDING USER APPROVAL (live) |
| 9 | Firebase → dashboard (cloud decision imported) | emulator tests | SIMULATED · PENDING USER APPROVAL (live) |
| – | Duplicate SOS prevention (retries, both relays, app + mesh copy) | backend + emulator tests | SIMULATED |
| – | Location updates | backend tests + dashboard map check | SIMULATED · PENDING HARDWARE TEST |
| – | Chat messages both ways (56-byte limit, tags) | backend, Flutter, dashboard tests | SIMULATED · PENDING HARDWARE TEST |
| – | Offline operation / recovery after reconnection | sync tests with internet switched off | SIMULATED |
| – | Main relay failure, node disconnection | – | PENDING HARDWARE TEST (see hardware_test_checklist.md) |
| – | Battery: real reading, 15 % / 5 % notifications, no repeats, re-arm > 20 % | Flutter tests with a fake battery | SIMULATED · PENDING HARDWARE TEST (on a phone) |
| – | Gateway connection line on the phone | Flutter tests | SIMULATED · PENDING HARDWARE TEST |

## 4. Known issues found during testing

* One Python test errored once while the APK build loaded the CPU (run took 383 s); the immediate
  re-run and all later runs passed. Treat as a timing-sensitive test under heavy load.
* A Gradle build was killed once by memory pressure (8 GB daemon + emulator + tests). Building alone works.
