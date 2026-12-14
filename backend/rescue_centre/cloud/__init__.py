"""ResQNet cloud layer (Firebase Admin credentials, server side only).

  firestore.py  Firestore client signed in with the service account (or the local emulator)
  api_model.py  the public API shapes (alertId, priority, relayPath ...) built from stored data
  sync.py       Rescue Centre server <-> Firestore, both directions, survives no internet

Used by backend/live_server.py (laptop) and backend/cloud_api.py (internet service for phones).
The ESP32 mesh never depends on anything in here.
"""
