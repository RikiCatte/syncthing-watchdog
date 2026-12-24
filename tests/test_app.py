import base64
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from syncwatch import db, monitor
from syncwatch.app import ago, create_app, fmt_ts, fmt_uptime, main, parse_duration, split_duration

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
CHANNELS = [{"type": "webhook", "url": "http://example.invalid"}]
OK_RESULT = [{"type": "webhook", "ok": True, "error": None}]


class FakeClient:
    def __init__(self):
        self.responses = {
            "/rest/system/status": {
                "myID": "ME-ID", "uptime": 1051200, "startTime": "2026-01-01T00:00:00Z",
                "guiAddressUsed": "127.0.0.1:8384",
            },
            "/rest/system/version": {"version": "v1.27.0", "arch": "amd64", "os": "linux"},
            "/rest/config/devices": [
                {"deviceID": "ME-ID", "name": "me", "paused": False},
                {"deviceID": "DEV-1", "name": "phone", "paused": False},
                {"deviceID": "DEV-2", "name": "laptop", "paused": False},
            ],
            "/rest/system/connections": {"connections": {"DEV-1": {"connected": True}}},
            "/rest/stats/device": {},
            "/rest/config/folders": [{"id": "docs", "label": "Docs", "paused": False}],
            "/rest/db/status": {"docs": {"state": "idle", "stateChanged": "2026-11-15T11:00:00Z"}},
        }

    def get(self, path):
        return self.responses[path]


class AppTestCase(unittest.TestCase):
    web_auth = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "watch.db")
        self.conn = db.connect(self.db_path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        db.upsert_device(self.conn, "DEV-1", "phone", 3.0, True)

        self.cfg = monitor.load_config({"SYNCTHING_API_KEY": "k"})
        self.cfg.update(state_db=self.db_path, secret_key="test-secret", web_auth=self.web_auth)
        self.client = FakeClient()
        self.state = monitor.MonitorState()
        self.state.record(monitor.poll_once(self.client, self.conn, self.cfg, CHANNELS))

        for target in ("syncwatch.app.send_all", "syncwatch.monitor.send_all"):
            patcher = mock.patch(target, return_value=OK_RESULT)
            self.addCleanup(patcher.stop)
            patcher.start()

        self.app = create_app(self.cfg, self.conn, CHANNELS, self.state, self.client)
        self.http = self.app.test_client()
        self.headers = {}
        if self.web_auth:
            creds = base64.b64encode(":".join(self.web_auth).encode()).decode()
            self.headers = {"Authorization": f"Basic {creds}"}

    def token(self):
        self.http.get("/", headers=self.headers)
        with self.http.session_transaction() as sess:
            return sess["csrf"]

    def post(self, path, data=None):
        form = {"_csrf": self.token(), **(data or {})}
        return self.http.post(path, data=form, headers=self.headers)


class DashboardTest(AppTestCase):
    def test_dashboard_renders_live_data(self):
        resp = self.http.get("/")
        body = resp.get_data(as_text=True)

        self.assertEqual(resp.status_code, 200)
        self.assertIn("syncthing-watchdog", body)
        self.assertIn("This app observes and reports only", body)
        self.assertIn("v1.27.0", body)
        self.assertIn("laptop", body)
        self.assertIn("No authentication configured", body)

    def test_connected_device_shows_current_ping(self):
        body = self.http.get("/").get_data(as_text=True)

        self.assertIn("phone", body)
        self.assertNotIn("Never", body)

    def test_dashboard_before_first_poll(self):
        app = create_app(self.cfg, self.conn, CHANNELS, monitor.MonitorState(), self.client)
        resp = app.test_client().get("/")

        self.assertEqual(resp.status_code, 200)
        self.assertIn("No data yet", resp.get_data(as_text=True))

    def test_healthz_is_plain_ok(self):
        resp = self.http.get("/healthz")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(as_text=True), "ok")
        self.assertTrue(resp.mimetype.startswith("text/plain"))


class BasicAuthTest(AppTestCase):
    web_auth = ("u", "p")

    def get_with(self, header):
        headers = {"Authorization": header} if header else {}
        return self.http.get("/", headers=headers)

    def test_missing_or_wrong_credentials_are_rejected(self):
        wrong = "Basic " + base64.b64encode(b"u:nope").decode()
        for header in (None, wrong, "Bearer abc", "Basic !!!"):
            with self.subTest(header=header):
                resp = self.get_with(header)
                self.assertEqual(resp.status_code, 401)
                self.assertEqual(resp.headers["WWW-Authenticate"],
                                 'Basic realm="syncthing-watchdog", charset="UTF-8"')

    def test_correct_credentials_pass(self):
        ok = "Basic " + base64.b64encode(b"u:p").decode()
        self.assertEqual(self.get_with(ok).status_code, 200)

    def test_healthz_skips_auth(self):
        resp = self.http.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(as_text=True), "ok")

    def test_banner_absent_when_auth_set(self):
        ok = "Basic " + base64.b64encode(b"u:p").decode()
        body = self.http.get("/", headers={"Authorization": ok}).get_data(as_text=True)
        self.assertNotIn("No authentication configured", body)


class CsrfTest(AppTestCase):
    def test_post_without_token_is_rejected(self):
        self.assertEqual(self.http.post("/poll").status_code, 400)

    def test_post_with_wrong_token_is_rejected(self):
        self.token()
        resp = self.http.post("/poll", data={"_csrf": "forged"})
        self.assertEqual(resp.status_code, 400)

    def test_post_with_session_token_is_accepted(self):
        self.assertEqual(self.post("/poll").status_code, 302)

    def test_cross_origin_post_is_rejected(self):
        token = self.token()
        resp = self.http.post("/poll", data={"_csrf": token},
                              headers={"Origin": "http://evil.example"})
        self.assertEqual(resp.status_code, 400)


class DeviceActionsTest(AppTestCase):
    def test_add_device(self):
        resp = self.post("/devices", {"device_id": "DEV-2", "days": "5", "hours": "0", "minutes": "0"})

        self.assertEqual(resp.status_code, 302)
        row = db.get_device(self.conn, "DEV-2")
        self.assertEqual((row["name"], row["threshold_days"], row["enabled"]), ("laptop", 5.0, 1))

    def test_add_device_rejects_bad_threshold(self):
        resp = self.post("/devices", {"device_id": "DEV-2", "days": "1", "hours": "99", "minutes": "0"})

        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(db.get_device(self.conn, "DEV-2"))

    def test_add_device_rejects_unknown_device(self):
        resp = self.post("/devices", {"device_id": "NOT-SEEN", "days": "5", "hours": "0", "minutes": "0"})

        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(db.get_device(self.conn, "NOT-SEEN"))

    def test_update_device_sets_threshold_and_disables(self):
        resp = self.post("/devices/DEV-1", {"days": "7", "hours": "0", "minutes": "0"})

        self.assertEqual(resp.status_code, 302)
        row = db.get_device(self.conn, "DEV-1")
        self.assertEqual((row["threshold_days"], row["enabled"]), (7.0, 0))

    def test_update_device_stores_days_hours_minutes_as_fractional_days(self):
        self.post("/devices/DEV-1", {"days": "1", "hours": "12", "minutes": "30", "enabled": "1"})

        row = db.get_device(self.conn, "DEV-1")
        self.assertAlmostEqual(row["threshold_days"], 1.5208, places=4)
        self.assertEqual(row["enabled"], 1)

    def test_update_unknown_device_is_404(self):
        self.assertEqual(
            self.post("/devices/NOPE", {"days": "7", "hours": "0", "minutes": "0"}).status_code, 404)

    def test_delete_device(self):
        resp = self.post("/devices/DEV-1/delete")

        self.assertEqual(resp.status_code, 302)
        self.assertIsNone(db.get_device(self.conn, "DEV-1"))


class ActionsTest(AppTestCase):
    def test_test_notify_sends_once(self):
        with mock.patch("syncwatch.app.send_all", return_value=OK_RESULT) as send:
            resp = self.post("/test-notify")

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(send.call_count, 1)

    def test_poll_records_success(self):
        self.state.last_success = None
        resp = self.post("/poll")

        self.assertEqual(resp.status_code, 302)
        self.assertIsNotNone(self.state.last_success)


class HelperTest(unittest.TestCase):
    def test_split_duration(self):
        self.assertEqual(split_duration(3.0), (3, 0, 0))
        self.assertEqual(split_duration(2.2708), (2, 6, 30))

    def test_parse_duration(self):
        self.assertAlmostEqual(parse_duration("1", "12", "30"), 1.5208, places=4)
        self.assertIsNone(parse_duration("0", "0", "0"))
        self.assertIsNone(parse_duration("0", "24", "0"))
        self.assertIsNone(parse_duration("-1", "0", "0"))
        self.assertIsNone(parse_duration("abc", "0", "0"))
        self.assertIsNone(parse_duration("3651", "0", "0"))
        self.assertEqual(parse_duration("", None, "30"), 30 / 1440)

    def test_ago(self):
        def iso(**delta):
            return (NOW - timedelta(**delta)).isoformat()

        self.assertEqual(ago(iso(days=3.4), NOW), "3d 9h ago")
        self.assertEqual(ago(iso(hours=5, minutes=12), NOW), "5h 12m ago")
        self.assertEqual(ago(iso(minutes=3), NOW), "3m ago")
        self.assertEqual(ago(iso(seconds=20), NOW), "just now")
        self.assertEqual(ago(None, NOW), "")

    def test_fmt_ts_localizes_and_falls_back(self):
        iso = "2026-11-12T08:41:00+00:00"
        self.assertEqual(fmt_ts(iso, "Europe/Rome"), "12 Nov 2026 09:41")
        self.assertEqual(fmt_ts(iso, "UTC"), "12 Nov 2026 08:41")
        self.assertEqual(fmt_ts(iso, "Not/AZone"), "12 Nov 2026 08:41")
        self.assertEqual(fmt_ts(None, "UTC"), "")

    def test_fmt_uptime(self):
        self.assertEqual(fmt_uptime(12 * 86400 + 4 * 3600), "12d 4h")
        self.assertEqual(fmt_uptime(5 * 3600 + 12 * 60), "5h 12m")


class WebConfigTest(unittest.TestCase):
    def test_web_auth_parsing(self):
        base = {"SYNCTHING_API_KEY": "k"}
        self.assertIsNone(monitor.load_config(base)["web_auth"])
        self.assertIsNone(monitor.load_config({**base, "WEB_AUTH": "  "})["web_auth"])
        self.assertEqual(monitor.load_config({**base, "WEB_AUTH": "u:p:x"})["web_auth"], ("u", "p:x"))

    def test_web_auth_invalid_raises(self):
        base = {"SYNCTHING_API_KEY": "k"}
        with self.assertRaisesRegex(ValueError, "WEB_AUTH must be user:pass"):
            monitor.load_config({**base, "WEB_AUTH": "nocolon"})
        with self.assertRaisesRegex(ValueError, "WEB_AUTH"):
            monitor.load_config({**base, "WEB_AUTH": ":pass"})

    def test_web_bind_default(self):
        cfg = monitor.load_config({"SYNCTHING_API_KEY": "k"})
        self.assertEqual(cfg["web_bind"], "0.0.0.0:8099")


class MainTest(unittest.TestCase):
    def run_main(self, poll_result, check_side_effect=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {
            "SYNCTHING_API_KEY": "k",
            "GENERIC_WEBHOOK_URL": "https://example.invalid/hook",
            "STATE_DB": os.path.join(tmp.name, "watch.db"),
        }
        with mock.patch.dict(os.environ, env), \
             mock.patch("syncwatch.app.check_channels", side_effect=check_side_effect) as check, \
             mock.patch("syncwatch.app.poll_once", return_value=poll_result) as poll, \
             mock.patch("syncwatch.app.serve") as serve, \
             mock.patch("syncwatch.app.threading.Thread") as thread:
            with self.assertRaises(SystemExit) as ctx:
                main()
        return ctx.exception.code, check, poll, serve, thread

    def test_exits_when_channels_not_ready(self):
        code, check, poll, serve, thread = self.run_main(
            {"ok": True}, check_side_effect=RuntimeError("channel down"))

        self.assertEqual(code, 1)
        self.assertEqual(check.call_count, 1)
        poll.assert_not_called()
        serve.assert_not_called()
        thread.assert_not_called()

    def test_exits_when_syncthing_not_ready(self):
        result = {"ok": False, "error": "down", "myID": None, "server": None,
                  "folders": [], "devices": []}
        code, check, poll, serve, thread = self.run_main(result)

        self.assertEqual(code, 1)
        check.assert_called_once()
        self.assertEqual(poll.call_count, 1)
        serve.assert_not_called()
        thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
