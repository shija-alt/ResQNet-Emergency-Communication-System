# ResQNet – Rescue Centre web dashboard

`dashboard_web/` is the main Rescue Centre dashboard (plain HTML/CSS/JavaScript, Firebase
JS SDK 12.19.0, no build step). `dashboard.py` (Tkinter) is unchanged and stays as the
**offline fallback** that talks to Node 4 directly when there is no internet.

```
Phone ─► Node 1 ─► Node 2/3 ─► Node 4 ◄── bridge (Phase 2) ──► Firestore ◄── web dashboard (staff)
                               Node 4 ◄── mesh sender ◄──────── Firestore      (replies, status)
```

## Pages

| Page | What it shows / does |
|---|---|
| Overview | Total, Pending, Confirmed (awaiting team), Rejected, Active operations, Completed, ESP32 nodes online, Network health; 10 most recent SOS |
| Live Emergency Map | Real GPS of open SOS (packet position + live trail from the bridge), click a marker for details; SOS without GPS listed as "Location unavailable" |
| Device Network | Topology of Nodes 1–4; Node 4 status from the bridge. Nodes 1–3 and the relay route are **not reported by the firmware** and are shown as such |
| Incoming SOS Alerts | Pending + confirmed requests; View / Confirm / Reject; Assign Team after confirmation |
| Rescue Team | Personnel (add, edit, availability), teams (add, rename, activate), all assignments |
| Emergency History | Every SOS forever; search by SOS ID, filter by date, status, team; full record with timeline + conversation |
| Messages | Conversations per SOS, unread counts, replies (56-byte mesh limit), reply delivery state |

Workflow (your handwritten flow): **View → Confirm → Assign Rescue Team** (popup opens
automatically) **→ Team Dispatched → Team Reached Location → Rescue In Progress → Rescue
Completed** (option to release personnel). **Reject** asks for a reason. Every change saves who
and when (`status_history`); nothing is ever deleted. Viewers are read-only.

Battery: shown from the SOS packet; ≤15 % amber, ≤5 % red; values chosen manually on the phone
are marked **TEST** ("not a real battery reading"); missing = "Not reported".

Notifications: new SOS → red alert, sound, row highlight, sidebar count (+ browser notification
when the tab is in the background); new user message → alert + unread count.

## Honest delivery states

| Shown | Meaning |
|---|---|
| Reply "Waiting for the mesh sender" | saved in Firestore, mesh sender has not handled it yet |
| "Accepted by Node 4" | Node 4 took it (`/api/reply`), Gateway has not confirmed yet |
| "Reached the Gateway" | Node 1 sent a REPLY_ACK (protocol v3). Not proof that the phone read it |
| "Node 4 no longer holds this session" | Node 4 keeps only the last 8 sessions |
| Last status sent to user | from `user_notifications/{sosId}` |

The user's chat is cleared **on the phone** when it receives the `RESOLVED` (or `REJECTED` /
`CANCELLED`) status line; the rules also stop the user reading it from Firestore. Staff keep it.
*The Flutter app reads status lines since Phase 3 (not yet tested on a phone).*

## Live hardware mode (real Node 4 data, no internet, no Firebase)

Laptop on Wi-Fi `ResQNet_Rescue`:
```powershell
cd <project-folder>\backend
python live_server.py
```
Open http://127.0.0.1:8010/ . Read-only. Data is kept in `backend/live_data/`.

## Run it locally against the emulators (test data, no live project)

```powershell
cd <project-folder>\firebase_tests
npm run test:dashboard          # automated: 15 browser tests (Chrome), real rules
```
Manual look (two terminals):
```powershell
cd <project-folder>\firebase_tests
npx firebase emulators:start --only firestore,auth --project demo-resqnet --config ..\firebase.json
```
```powershell
cd <project-folder>\dashboard_web
python -m http.server 5500
```
Open http://127.0.0.1:5500/index.html?emulator=1 – it shows "LOCAL EMULATOR – test data only".
(You need a staff user in the emulator; the e2e test file shows how they are seeded.)

## Use it with the live project (`your-firebase-project-id`) – these steps change the live project

1. Rotate the service-account key (see the Phase 2 report) if `rescue_mesh.zip` was uploaded.
2. Deploy rules + indexes (**only after you approve**):
   ```powershell
   cd <project-folder>
   firebase_tests\node_modules\.bin\firebase.cmd login
   firebase_tests\node_modules\.bin\firebase.cmd deploy --only firestore:rules,firestore:indexes --project your-firebase-project-id
   ```
3. Create staff logins (dry run first, then `--confirm`):
   ```powershell
   cd backend
   python -m rescue_centre.setup_staff_account --email you@example.com --name "Your Name" --role operator --confirm
   ```
4. Serve the dashboard: `cd dashboard_web` → `python -m http.server 5500` → http://127.0.0.1:5500
   (laptop needs internet), **or** deploy it to Firebase Hosting:
   `firebase_tests\node_modules\.bin\firebase.cmd deploy --only hosting --project your-firebase-project-id`
   → `https://your-firebase-project-id.web.app`.
5. Add teams and personnel on the Rescue Team page.
6. Start the bridge (Phase 2) and the mesh sender on the rescue laptop:
   ```powershell
   cd backend
   python -m rescue_centre.mesh_sender.setup_sender_account --email sender@resqnet.local --confirm
   copy mesh_sender.env.example mesh_sender.env      # fill in API key + printed password
   python -m rescue_centre.mesh_sender check
   python -m rescue_centre.mesh_sender run
   ```

## Tests

| Suite | Command | Result (2026-12-02) |
|---|---|---|
| Python (parser, schema, bridge, mesh sender, consistency) | `cd backend; python -m unittest discover -s tests -t .` | 175 pass, 2 skipped (emulator-only) |
| Mesh sender vs real rules | `cd firebase_tests; npx firebase emulators:exec --only firestore --project demo-resqnet --config ../firebase.json "cd ../backend && python -m unittest tests.test_mesh_sender_emulator -v"` | 2 pass |
| Firestore rules | `cd firebase_tests; npm test` | 81 pass |
| Dashboard logic | `cd firebase_tests; npm run test:model` | 19 pass |
| Dashboard in a browser | `cd firebase_tests; npm run test:dashboard` | 15 pass |

## Known limitations

* Nodes 1–3 status, link quality and which relay carried a packet are not reported by the
  firmware (no change was made to it), so they are shown as "Not reported".
* Team-member live location is not shown (nothing shares it).
* Replies/status lines are confirmed to the Gateway, not to the phone; the Gateway keeps only the last
  20 replies for all sessions; Node 4 only the last 8 sessions.
* The Flutter app does not sync to Firestore itself (the bridge does, from the mesh).
* All SOS records are loaded into the browser; fine for hundreds, add paging for many thousands.
* Map tiles (OpenStreetMap) and the Firebase SDK load from the internet.
