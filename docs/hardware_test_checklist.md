# ResQNet – real hardware test checklist

Run this when the four ESP32 DevKit boards are available. **Nothing here has been run yet**: all tests
so far used a fake Node 4, emulators and simulators. Record date, tester and result for every line.

Firmware is used **as flashed** (`firmware/node1_gateway`, `node2_main_relay`, `node3_alt_relay`,
`node4_receiver`): ESP-NOW channel 6, `PACKET_SOS = 1`, `PACKET_ACK = 2`, unchanged MACs and routing.
Do not edit firmware to make a test pass. If something fails, write down what was observed.

Setup:
* Phone with the release APK (built with `RESQNET_CLOUD_URL` for the cloud steps), GPS on.
* Laptop with `python live_server.py` (§9 of [cloud_run_deployment.md](cloud_run_deployment.md)),
  connected to Node 4's Wi-Fi `ResQNet_Rescue`. Dashboard at http://127.0.0.1:8010.
* Phone joins Node 1's Wi-Fi `ResQNet_Gateway` for the mesh path.
* Serial monitors (115200) on all four boards if possible.

| # | Test | Steps | Pass when | Result |
|---|---|---|---|---|
| 1 | Node 1 Gateway | Power Node 1, join `ResQNet_Gateway`, open the app | App shows Gateway reachable; serial shows AP up on channel 6 | |
| 2 | Node 2 Main Relay | Power Node 2 | Serial shows ESP-NOW ready; Devices page (`#devices`) shows Node 2 state once it has relayed | |
| 3 | Node 3 Alternative Relay | Power Node 3 | Same as 2 for Node 3 | |
| 4 | Node 4 Rescue Receiver | Power Node 4, laptop on `ResQNet_Rescue` | Dashboard top bar "Node 4 connected"; Devices: Node 4 ONLINE | |
| 5 | ESP-NOW link | All nodes on, boards 2–5 m apart | Serial shows packets passing Node 1 → 2 → 4 | |
| 6 | SOS transmission | App: SEND SOS → category → Confirm | Incoming SOS Alerts shows the SOS with the same `#SOS ID`, category, GPS, battery | |
| 7 | ACK reception | Same SOS | App shows "Delivered to Gateway" only after the ACK (never before) | |
| 8 | Alternative route | Power off Node 2, send a new SOS | Arrives via Node 3; route shown only if Node 4 reported it | |
| 9 | Laptop dashboard | Accept → Assign team → Dispatched → Reached → In progress → Resolved | Each step on the phone (mesh status line) in order, never backwards; history complete; personnel released | |
| 10 | Firebase sync | Laptop with `RESQNET_CLOUD_SYNC=1` and internet | Top bar "Cloud copy" online; `sos_requests/<ID>` in Firestore with the same status/version | |
| 11 | Phone SOS over internet | Phone with mobile data (and Gateway Wi-Fi) | One record marked mesh + app, not two | |
| 12 | Phone GPS upload | SOS with a GPS fix | Location on the map matches the phone; `@NOGPS` packets get the phone's fix only from the app copy | |
| 13 | Offline SOS storage | Phone: mobile data off, send SOS | App: "no internet – saved on this phone"; mesh path still delivers | |
| 14 | Internet restoration | Turn mobile data back on / reopen app | Saved SOS uploaded once within ~30 s; outbox empty | |
| 15 | Duplicate prevention | Try Again on a failed SOS; send the same SOS over mesh and internet | Still one record, same SOS ID; one chat message per `[TAG]` | |
| 16 | Rescue Centre status updates | Change status on the dashboard | Phone receives it over the mesh AND (with internet) from the cloud; never moves backwards | |

## Failure modes – the mesh must keep working

| Condition | How | Expected |
|---|---|---|
| Wi-Fi unavailable (no router) | Only the ESP32 APs exist | SOS → Node 4 → dashboard works |
| Internet unavailable | Laptop and phone without internet | Full workflow on the laptop; cloud items wait in the queue |
| Firebase unavailable | Laptop `RESQNET_CLOUD_SYNC=1` but internet cut mid-rescue | Dashboard keeps working; "Cloud copy: offline"; sync resumes on reconnect, no duplicates |
| Cloud API unavailable | Phone has internet but the API is down/stopped | App: "saved on this phone"; SOS still delivered over the mesh |
| Laptop restarted | Stop/start `live_server.py` | All SOS, history, teams still there (SQLite) |

## Also record
* Distance between boards, obstacles, and the time from SOS tap to dashboard row.
* Battery readings shown vs. the phone's real battery (manual test values carry `T`).
* Any packet the dashboard shows as invalid (exact raw text from the details popup).
