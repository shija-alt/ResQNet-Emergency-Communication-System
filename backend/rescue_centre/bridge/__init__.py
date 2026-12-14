"""ResQNet Phase 2 - Node 4 -> Firebase bridge.

Runs on the Rescue Centre laptop. Polls the Node 4 receiver's existing
GET /alerts endpoint (no firmware change), stores every packet in a local
SQLite queue FIRST, then syncs it to Cloud Firestore.

Security: the bridge signs in with its own restricted Firebase Auth account
(email/password + an active bridges/{uid} document) and talks to Firestore
through the REST API with that account's ID token, so every write is checked
by firestore.rules. It never uses the Admin service account key.

Start:   cd backend  &&  python -m rescue_centre.bridge run
Docs:    docs/phase2_bridge.md
"""
