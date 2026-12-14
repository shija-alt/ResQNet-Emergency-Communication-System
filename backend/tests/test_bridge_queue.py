"""Phase 2 bridge: persistent local queue (SQLite).

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import sqlite3
import unittest

from rescue_centre.bridge import queue_store as qs

from tests.bridge_fakes.helpers import TempDirTest


def add(store, key="pkt:1:1", status=qs.PENDING, kind="sos", session=1, **kw):
    return store.enqueue(kind=kind, dedupe_key=key, session_id=session, mesh_message_id=1,
                         sos_id=kw.get("sos_id", "A1B2C3D4"), mesh_user="U",
                         raw_message="x", payload={"a": 1}, received_at=1.0, status=status)


class QueueStoreTests(TempDirTest):
    def test_survives_restart(self):
        s = self.open_store()
        self.assertTrue(add(s, "pkt:1:1"))
        self.assertTrue(add(s, "pkt:1:2"))
        s.close()
        s2 = self.open_store()  # new process / app restart
        rows = s2.due(self.clock())
        self.assertEqual([r.dedupe_key for r in rows], ["pkt:1:1", "pkt:1:2"])
        self.assertEqual(rows[0].payload, {"a": 1})
        self.assertTrue(s2.integrity_ok())

    def test_durability_settings(self):
        s = self.open_store()
        self.assertEqual(s.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertEqual(s.conn.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL

    def test_duplicate_key_is_ignored(self):
        s = self.open_store()
        self.assertTrue(add(s, "pkt:9:9"))
        self.assertFalse(add(s, "pkt:9:9"))
        self.assertEqual(s.counts()[qs.PENDING], 1)

    def test_rows_are_never_deleted_and_synced_is_explicit(self):
        s = self.open_store()
        add(s, "k1")
        row = s.due()[0]
        s.mark_retry(row.id, qs.PENDING, "offline", 10)
        self.assertEqual(s.due(), [])                       # backing off
        self.clock.advance(11)
        self.assertEqual(len(s.due()), 1)
        s.mark_synced(row.id)
        self.assertEqual(s.get(row.id).status, qs.SYNCED)
        self.assertEqual(s.get(row.id).attempts, 2)
        self.assertEqual(s.due(), [])
        self.assertEqual(s.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)

    def test_held_rows_are_never_due_or_requeued(self):
        s = self.open_store()
        add(s, "held", status=qs.HELD, sos_id=None)
        self.assertEqual(s.due(), [])
        self.assertEqual(s.requeue((qs.DEAD, qs.REJECTED)), 0)
        with self.assertRaises(ValueError):
            s.requeue((qs.HELD,))
        self.assertEqual(s.counts()[qs.HELD], 1)

    def test_dead_and_rejected_can_be_requeued(self):
        s = self.open_store()
        add(s, "a")
        add(s, "b")
        ra, rb = s.due()
        s.mark_dead(ra.id, "bug")
        s.mark_retry(rb.id, qs.REJECTED, "rules", 600)
        self.assertEqual(s.requeue(), 2)
        self.assertEqual(len(s.due()), 2)

    def test_wake_waiting_session(self):
        s = self.open_store()
        add(s, "c", kind="chat", session=77, sos_id=None)
        r = s.due()[0]
        s.mark_retry(r.id, qs.WAITING_SESSION, "no sos", 300)
        self.assertEqual(s.due(), [])
        self.assertEqual(s.wake_waiting(77), 1)
        self.assertEqual(len(s.due()), 1)

    def test_location_marker_written_with_row(self):
        s = self.open_store()
        s.enqueue(kind="location", dedupe_key="loc:x", session_id=5, mesh_message_id=None,
                  sos_id=None, mesh_user=None, raw_message=None, payload={}, received_at=1,
                  location_state=(1.0, 2.0, 3.0))
        self.assertEqual(s.location_state(5), (1.0, 2.0, 3.0))

    def test_failed_transaction_leaves_nothing(self):
        s = self.open_store()
        with self.assertRaises(sqlite3.Error):
            with s._tx() as c:
                c.execute("INSERT INTO kv (key, value) VALUES ('x', '1')")
                c.execute("INSERT INTO nope VALUES (1)")
        self.assertIsNone(s.kv_get("x"))

    def test_invalid_values_refused(self):
        s = self.open_store()
        with self.assertRaises(ValueError):
            s.enqueue(kind="bogus", dedupe_key="z", session_id=1, mesh_message_id=1, sos_id=None,
                      mesh_user=None, raw_message=None, payload={}, received_at=1)
        add(s, "q")
        with self.assertRaises(ValueError):
            s.mark_retry(s.due()[0].id, qs.SYNCED, "x", 1)

    def test_malformed_logged_once_counted_always(self):
        s = self.open_store()
        self.assertTrue(s.add_malformed("h1", "{}", "bad"))
        self.assertFalse(s.add_malformed("h1", "{}", "bad"))
        self.assertEqual(s.list_malformed()[0]["seen_count"], 2)
        self.assertEqual(s.counts()["MALFORMED"], 1)


if __name__ == "__main__":
    unittest.main()
