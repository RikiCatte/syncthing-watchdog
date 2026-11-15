import os
import tempfile
import unittest

from syncwatch import db


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self._tmp.name, "nested", "watch.db"))
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()


class InitTest(DbTestCase):
    def test_connect_enables_wal(self):
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_creates_tables(self):
        names = {r["name"] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"meta", "devices", "state", "events"} <= names)

    def test_init_is_idempotent(self):
        db.init_db(self.conn)
        self.assertEqual(db.list_devices(self.conn), [])


class DeviceTest(DbTestCase):
    def test_upsert_get_list_roundtrip(self):
        db.upsert_device(self.conn, "DEV-A", "laptop", 2.5, True)
        db.upsert_device(self.conn, "DEV-B", "phone", 1.0, False)
        db.upsert_device(self.conn, "DEV-A", "laptop-renamed", 4.0, True)

        device = db.get_device(self.conn, "DEV-A")
        self.assertEqual(device["name"], "laptop-renamed")
        self.assertEqual(device["threshold_days"], 4.0)
        self.assertEqual(device["enabled"], 1)
        self.assertEqual([d["device_id"] for d in db.list_devices(self.conn)], ["DEV-A", "DEV-B"])
        self.assertIsNone(db.get_device(self.conn, "missing"))

    def test_delete_removes_device_and_state(self):
        db.upsert_device(self.conn, "DEV-A", "laptop", 2.0, True)
        db.set_state(self.conn, "DEV-A", last_online_at="2026-01-01T00:00:00+00:00")

        db.delete_device(self.conn, "DEV-A")

        self.assertIsNone(db.get_device(self.conn, "DEV-A"))
        self.assertIsNone(db.get_state(self.conn, "DEV-A"))


class StateTest(DbTestCase):
    def test_set_state_upserts_known_fields_and_ignores_unknown(self):
        db.set_state(self.conn, "DEV-A", last_online_at="t1", bogus="x")
        db.set_state(self.conn, "DEV-A", down_since="t2")

        state = db.get_state(self.conn, "DEV-A")
        self.assertEqual(state["last_online_at"], "t1")
        self.assertEqual(state["down_since"], "t2")
        self.assertNotIn("bogus", state)

    def test_get_all_states_keyed_by_device(self):
        db.set_state(self.conn, "DEV-A", last_alert_at="t1")
        db.set_state(self.conn, "DEV-B", last_alert_at="t2")

        states = db.get_all_states(self.conn)
        self.assertEqual(set(states), {"DEV-A", "DEV-B"})
        self.assertEqual(states["DEV-B"]["last_alert_at"], "t2")


class MetaTest(DbTestCase):
    def test_get_or_create_secret_is_stable(self):
        first = db.get_or_create_secret(self.conn)
        second = db.get_or_create_secret(self.conn)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)
        self.assertEqual(db.get_meta(self.conn, "secret_key"), first)


class EventsTest(DbTestCase):
    def test_add_event_prunes_to_500_newest(self):
        for i in range(510):
            db.add_event(self.conn, "DEV-A", "alert", f"n={i}")

        count = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(count, db.EVENTS_KEEP)
        events = db.recent_events(self.conn, limit=1)
        self.assertEqual(events[0]["detail"], "n=509")

    def test_recent_events_newest_first(self):
        db.add_event(self.conn, None, "api_error", "first")
        db.add_event(self.conn, "DEV-A", "alert", "second")

        events = db.recent_events(self.conn)
        self.assertEqual([e["detail"] for e in events], ["second", "first"])


if __name__ == "__main__":
    unittest.main()
