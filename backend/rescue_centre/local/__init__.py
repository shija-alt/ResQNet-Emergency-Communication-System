"""ResQNet local Rescue Centre (no Firebase, no internet).

  db.py       approval workflow, replies, activity log (SQLite on this laptop)
  mesh.py     lets the existing v3 mesh sender work from the local database
  network.py  status of the four ESP32 nodes, from real measurements only
  users.py    operator / viewer logins    (python -m rescue_centre.local.users)

Used by backend/live_server.py.
"""
