import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from syncwatch import db, monitor

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)


def ago(days=0, hours=0):
    return (NOW - timedelta(days=days, hours=hours)).isoformat()


class ParseIntervalTest(unittest.TestCase):
    def test_units(self):
        self.assertEqual(monitor.parse_interval("1m"), 60)
        self.assertEqual(monitor.parse_interval("2d"), 172800)
        self.assertEqual(monitor.parse_interval("5h"), 18000)
        self.assertEqual(monitor.parse_interval("45"), 45)

    def test_clamps_to_minimum(self):
        self.assertEqual(monitor.parse_interval("3s"), 10)

    def test_invalid_raises(self):
        for bad in ("", "soon", "1w", "-5m"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                monitor.parse_interval(bad)


class ParseDurationTest(unittest.TestCase):
    def test_units(self):
        self.assertEqual(monitor.parse_duration_str("3d"), 3.0)
        self.assertEqual(monitor.parse_duration_str("12h"), 0.5)
        self.assertAlmostEqual(monitor.parse_duration_str("45m"), 45 / 1440)
        self.assertAlmostEqual(monitor.parse_duration_str("6h30m"), 6.5 / 24)

    def test_combined(self):
        expected = 2.0 + 0.25 + 30 / 1440
        self.assertAlmostEqual(monitor.parse_duration_str("2d6h30m"), expected)
        self.assertAlmostEqual(monitor.parse_duration_str("2d 6h 30m"), expected)
        self.assertAlmostEqual(monitor.parse_duration_str("2D6H30M"), expected)

    def test_bare_integer_is_days(self):
        self.assertEqual(monitor.parse_duration_str("3"), 3.0)

    def test_invalid_returns_none(self):
        for bad in ("0d", "", None, "abc", "2.5d", "2x", "   ", "d"):
            with self.subTest(bad=bad):
                self.assertIsNone(monitor.parse_duration_str(bad))


class ParseBoolAndOverridesTest(unittest.TestCase):
    def test_parse_bool(self):
        self.assertTrue(monitor.parse_bool("YES"))
        self.assertFalse(monitor.parse_bool("0"))
        with self.assertRaises(ValueError):
            monitor.parse_bool("maybe")

    def test_parse_overrides(self):
        self.assertEqual(monitor.parse_overrides(None), {})
        overrides = monitor.parse_overrides('{"iPhone": "1d12h30m"}')
        self.assertAlmostEqual(overrides["iPhone"], 1.5 + 30 / 1440)

    def test_parse_overrides_bare_number_is_days(self):
        self.assertEqual(monitor.parse_overrides('{"x": 2}'), {"x": 2.0})

    def test_parse_overrides_rejects_bad_input(self):
        for bad in ("{not json", "[1, 2]", '{"x": "zzz"}', '{"x": 0}', '{"x": "0d"}', '{"x": true}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                monitor.parse_overrides(bad)


class LoadConfigTest(unittest.TestCase):
    def test_defaults(self):
        cfg = monitor.load_config({"SYNCTHING_API_KEY": "k"})

        self.assertEqual(cfg["url"], "http://127.0.0.1:8384")
        self.assertEqual(cfg["max_silence_days"], 3.0)
        self.assertEqual(cfg["check_interval"], 60)
        self.assertEqual(cfg["re_alert_hours"], 24.0)
        self.assertTrue(cfg["skip_paused"])
        self.assertEqual(cfg["state_db"], "/data/watchdog.db")
        self.assertIsNone(cfg["watch_devices"])
        self.assertIsNone(cfg["secret_key"])

    def test_api_key_required(self):
        with self.assertRaisesRegex(ValueError, "SYNCTHING_API_KEY"):
            monitor.load_config({"SYNCTHING_API_KEY": "  "})

    def test_max_silence_duration(self):
        cfg = monitor.load_config({"SYNCTHING_API_KEY": "k", "MAX_SILENCE": "2d6h30m"})
        self.assertAlmostEqual(cfg["max_silence_days"], 2.0 + 0.25 + 30 / 1440)
        self.assertEqual(monitor.load_config({"SYNCTHING_API_KEY": "k", "MAX_SILENCE": "5"})["max_silence_days"], 5.0)

    def test_numeric_errors_raise(self):
        with self.assertRaisesRegex(ValueError, "MAX_SILENCE must be a duration"):
            monitor.load_config({"SYNCTHING_API_KEY": "k", "MAX_SILENCE": "nope"})

    def test_watch_devices_parsed(self):
        cfg = monitor.load_config({"SYNCTHING_API_KEY": "k", "WATCH_DEVICES": "phone, laptop ,"})
        self.assertEqual(cfg["watch_devices"], ["phone", "laptop"])


class ThresholdTest(unittest.TestCase):
    def test_override_by_device_id_beats_name(self):
        overrides = {"DEV-1": 1.0, "phone": 5.0}
        self.assertEqual(monitor.threshold_for("DEV-1", "phone", {"threshold_days": 9.0}, overrides, 3.0), 1.0)

    def test_override_by_name(self):
        overrides = {"phone": 5.0}
        self.assertEqual(monitor.threshold_for("DEV-1", "phone", None, overrides, 3.0), 5.0)

    def test_falls_back_to_row_then_default(self):
        self.assertEqual(monitor.threshold_for("DEV-1", "phone", {"threshold_days": 2.5}, {}, 3.0), 2.5)
        self.assertEqual(monitor.threshold_for("DEV-1", "phone", None, {}, 3.0), 3.0)


class EvaluateDeviceTest(unittest.TestCase):
    def evaluate(self, **kwargs):
        args = dict(now=NOW, connected=False, last_online_at=None, stats_last_seen=None,
                    threshold_days=3.0, last_alert_at=None, re_alert_hours=24.0)
        args.update(kwargs)
        return monitor.evaluate_device(**args)

    def test_connected_after_alert_is_recovery(self):
        action, _ = self.evaluate(connected=True, last_alert_at=ago(days=1))
        self.assertEqual(action, "recovery")

    def test_connected_without_alert_is_none(self):
        action, _ = self.evaluate(connected=True)
        self.assertEqual(action, "none")

    def test_disconnected_under_threshold_is_none(self):
        action, detail = self.evaluate(last_online_at=ago(days=1))
        self.assertEqual(action, "none")
        self.assertAlmostEqual(detail["age_days"], 1.0)

    def test_over_threshold_first_alert(self):
        action, detail = self.evaluate(last_online_at=ago(days=4), stats_last_seen=ago(days=5))
        self.assertEqual(action, "alert")
        self.assertAlmostEqual(detail["age_days"], 4.0)

    def test_latest_of_state_and_stats_is_used(self):
        action, _ = self.evaluate(last_online_at=ago(days=5), stats_last_seen=ago(days=1))
        self.assertEqual(action, "none")

    def test_over_threshold_within_re_alert_window_is_none(self):
        action, _ = self.evaluate(last_online_at=ago(days=4), last_alert_at=ago(hours=2))
        self.assertEqual(action, "none")

    def test_over_threshold_after_re_alert_window_alerts_again(self):
        action, _ = self.evaluate(last_online_at=ago(days=4), last_alert_at=ago(hours=30))
        self.assertEqual(action, "alert")

    def test_never_seen_is_seed(self):
        action, _ = self.evaluate()
        self.assertEqual(action, "seed")

    def test_unparseable_dates_count_as_never_seen(self):
        action, _ = self.evaluate(last_online_at="0001-01-01T00:00:00Z", stats_last_seen="garbage")
        self.assertEqual(action, "seed")


class ParseIsoTest(unittest.TestCase):
    def test_naive_is_utc_and_nanoseconds_are_truncated(self):
        dt = monitor.parse_iso("2026-03-10T11:00:00.123456789")
        self.assertEqual(dt, datetime(2026, 3, 10, 11, 0, 0, 123456, tzinfo=timezone.utc))

    def test_zero_value_and_bad_input_are_none(self):
        self.assertIsNone(monitor.parse_iso("0001-01-01T00:00:00Z"))
        self.assertIsNone(monitor.parse_iso("yesterday"))
        self.assertIsNone(monitor.parse_iso(""))


class DeviceStatusTest(unittest.TestCase):
    def status(self, **kwargs):
        args = dict(now=NOW, connected=False, paused=False, last_online_at=None,
                    stats_last_seen=None, threshold_days=3.0)
        args.update(kwargs)
        return monitor.device_status(**args)

    def test_labels(self):
        self.assertEqual(self.status(paused=True, connected=True), "paused")
        self.assertEqual(self.status(connected=True), "online")
        self.assertEqual(self.status(), "never_seen")
        self.assertEqual(self.status(last_online_at=ago(days=4)), "stale")
        self.assertEqual(self.status(last_online_at=ago(days=1)), "offline")


class FakeClient:
    def __init__(self, devices, connections, stats, folders=(), db_status=None):
        self.responses = {
            "/rest/system/status": {"myID": "ME", "uptime": 90061, "startTime": "2026-03-09T00:00:00Z",
                                    "guiAddressUsed": "0.0.0.0:8384", "tilde": "x"},
            "/rest/system/version": {"version": "v1.27.0", "arch": "amd64", "os": "linux"},
            "/rest/config/devices": devices,
            "/rest/system/connections": {"connections": connections},
            "/rest/stats/device": stats,
            "/rest/config/folders": list(folders),
            "/rest/db/status": {} if db_status is None else db_status,
        }

    def get(self, path):
        return self.responses[path]


class PollOnceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self._tmp.name, "watch.db"))
        db.init_db(self.conn)
        db.upsert_device(self.conn, "DEV-1", "phone", 3.0, True)
        self.cfg = monitor.load_config({"SYNCTHING_API_KEY": "k"})

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()

    def test_silent_device_alerts_then_recovers(self):
        devices = [{"deviceID": "DEV-1", "name": "phone", "paused": False}]
        db.set_state(self.conn, "DEV-1", last_online_at=ago(days=5))
        offline = FakeClient(devices, {}, {"DEV-1": {"lastSeen": ago(days=5)}})
        online = FakeClient(devices, {"DEV-1": {"connected": True}}, {})
        channels = [{"type": "webhook", "url": "https://x"}]
        ok = [{"type": "webhook", "ok": True, "error": None}]

        with mock.patch.object(monitor, "send_all", return_value=ok) as send_all:
            summary = monitor.poll_once(offline, self.conn, self.cfg, channels)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["devices"][0]["status"], "stale")
            self.assertEqual(send_all.call_count, 1)
            self.assertIn("Device silent: phone", send_all.call_args.args[1])
            self.assertIsNotNone(db.get_state(self.conn, "DEV-1")["last_alert_at"])

            monitor.poll_once(online, self.conn, self.cfg, channels)
            self.assertEqual(send_all.call_count, 2)
            self.assertIn("back online: phone", send_all.call_args.args[1])

        state = db.get_state(self.conn, "DEV-1")
        self.assertIsNone(state["last_alert_at"])
        self.assertIsNone(state["down_since"])
        self.assertEqual([e["kind"] for e in db.recent_events(self.conn)], ["recovery", "alert"])

    def test_failed_alert_is_retried_not_recorded(self):
        devices = [{"deviceID": "DEV-1", "name": "phone", "paused": False}]
        db.set_state(self.conn, "DEV-1", last_online_at=ago(days=5))
        offline = FakeClient(devices, {}, {})
        failed = [{"type": "webhook", "ok": False, "error": "down"}]

        with mock.patch.object(monitor, "send_all", return_value=failed):
            monitor.poll_once(offline, self.conn, self.cfg, [{"type": "webhook", "url": "https://x"}])

        self.assertIsNone(db.get_state(self.conn, "DEV-1")["last_alert_at"])
        self.assertEqual(db.recent_events(self.conn, limit=1)[0]["kind"], "notify_error")

    def test_poll_once_reports_server_and_folders(self):
        folders = [{"id": "docs", "label": "Docs", "paused": False}]
        db_status = {"docs": {"state": "syncing", "stateChanged": "2026-03-10T11:00:00Z"}}
        client = FakeClient([], {}, {}, folders, db_status)

        summary = monitor.poll_once(client, self.conn, self.cfg, [])

        self.assertEqual(summary["server"]["version"], "v1.27.0")
        self.assertEqual(summary["server"]["arch"], "amd64")
        self.assertEqual(summary["server"]["os"], "linux")
        self.assertEqual(summary["server"]["myID"], "ME")
        self.assertNotIn("tilde", summary["server"])
        self.assertEqual(summary["folders"], [{"id": "docs", "label": "Docs", "paused": False,
                                               "state": "syncing", "last_scan": "2026-03-10T11:00:00Z"}])

    def test_version_endpoint_failure_does_not_fail_poll(self):
        client = FakeClient([], {}, {})
        base_get = client.get

        def get(path):
            if path == "/rest/system/version":
                raise RuntimeError("boom")
            return base_get(path)

        client.get = get
        summary = monitor.poll_once(client, self.conn, self.cfg, [])

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["server"]["myID"], "ME")
        self.assertNotIn("version", summary["server"])

    def test_folder_status_falls_back_per_folder_and_never_fails_poll(self):
        folders = [{"id": "a/b", "paused": True}, {"id": "c"}]
        client = FakeClient([], {}, {}, folders)
        base_get = client.get

        def get(path):
            if path == "/rest/db/status":
                raise RuntimeError("folder must be specified")
            if path == "/rest/db/status?folder=c":
                return {"state": "idle"}
            if path.startswith("/rest/db/status?folder="):
                raise RuntimeError("boom")
            return base_get(path)

        client.get = get
        summary = monitor.poll_once(client, self.conn, self.cfg, [])

        self.assertTrue(summary["ok"])
        self.assertEqual([(f["id"], f["state"]) for f in summary["folders"]],
                         [("a/b", "unknown"), ("c", "idle")])
        self.assertTrue(summary["folders"][0]["paused"])

    def test_monitor_state_keeps_last_good_summary(self):
        state = monitor.MonitorState()
        state.record({"ok": True, "error": None, "devices": []})
        good = state.summary
        state.record({"ok": False, "error": "down"})

        self.assertIs(state.summary, good)
        self.assertEqual(state.last_error, "down")
        self.assertIsNotNone(state.last_attempt)
        self.assertNotEqual(state.last_attempt, state.last_success)

    def test_run_loop_records_state_and_stops(self):
        class OneShot(threading.Event):
            def wait(self, timeout=None):
                self.set()
                return True

        state = monitor.MonitorState()
        client = FakeClient([], {}, {})
        monitor.run_loop(client, self.conn, self.cfg, [], OneShot(), state)

        self.assertIsNotNone(state.summary)
        self.assertIsNotNone(state.last_success)
        self.assertIsNone(state.last_error)


if __name__ == "__main__":
    unittest.main()
