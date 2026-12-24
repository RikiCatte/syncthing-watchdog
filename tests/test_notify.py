import json
import unittest
from unittest import mock

from syncwatch import notify


class FakeResponse:
    def __init__(self, status=200, body=b""):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ConfiguredChannelsTest(unittest.TestCase):
    def test_picks_channels_with_required_env(self):
        env = {
            "DISCORD_WEBHOOK_URL": " https://discord.example/hook ",
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "42",
            "SMTP_HOST": "smtp.example",
            "SMTP_TO": "a@example.com, b@example.com ,",
            "NTFY_URL": "https://ntfy.example/topic",
        }

        channels = notify.configured_channels(env)

        by_type = {c["type"]: c for c in channels}
        self.assertEqual(set(by_type), {"discord", "telegram", "smtp", "ntfy"})
        self.assertEqual(by_type["discord"]["webhook_url"], "https://discord.example/hook")
        self.assertEqual(by_type["smtp"]["port"], 587)
        self.assertEqual(by_type["smtp"]["to_addrs"], ["a@example.com", "b@example.com"])
        self.assertEqual(by_type["ntfy"]["token"], "")

    def test_telegram_needs_both_token_and_chat_id(self):
        self.assertEqual(notify.configured_channels({"TELEGRAM_BOT_TOKEN": "tok"}), [])

    def test_empty_values_are_ignored(self):
        self.assertEqual(notify.configured_channels({"SLACK_WEBHOOK_URL": "   "}), [])


class RequireAndValidateTest(unittest.TestCase):
    def test_require_at_least_one_raises_when_empty(self):
        with self.assertRaises(ValueError):
            notify.require_at_least_one([])

    def test_require_at_least_one_passes_with_channel(self):
        notify.require_at_least_one([{"type": "webhook", "url": "https://x"}])

    def test_validate_rejects_unknown_type(self):
        with self.assertRaisesRegex(ValueError, "unknown"):
            notify.validate_channels([{"type": "carrier-pigeon"}])

    def test_validate_rejects_missing_key(self):
        with self.assertRaisesRegex(ValueError, "chat_id"):
            notify.validate_channels([{"type": "telegram", "token": "tok"}])


class FmtDurationTest(unittest.TestCase):
    def test_compact_units(self):
        self.assertEqual(notify.fmt_duration(0.0), "0m")
        self.assertEqual(notify.fmt_duration(3.0), "3d")
        self.assertEqual(notify.fmt_duration(0.5), "12h")
        self.assertEqual(notify.fmt_duration(0.5104), "12h 15m")
        self.assertEqual(notify.fmt_duration(2.2708), "2d 6h 30m")


class MessageTest(unittest.TestCase):
    def test_alert_message(self):
        subject, body = notify.alert_message("iPhone", "ID", 3.0, 3.0, "12 Nov 2026 08:41")

        self.assertEqual(subject, "[Syncthing] Device silent: iPhone")
        self.assertIn("No connection for 3d (threshold: 3d)", body)
        self.assertIn("Last seen: 12 Nov 2026 08:41", body)
        self.assertIn("Device ID: ID", body)

    def test_recovery_message(self):
        subject, body = notify.recovery_message("phone", "DEV-1", 4.04)

        self.assertEqual(subject, "[Syncthing] Device back online: phone")
        self.assertIn("phone reconnected after 4d 58m", body)
        self.assertIn("Device ID: DEV-1", body)


class SendAllTest(unittest.TestCase):
    def test_isolates_failures_per_channel(self):
        channels = [
            {"type": "discord", "webhook_url": "https://ok"},
            {"type": "slack", "webhook_url": "https://broken"},
            {"type": "webhook", "url": "https://ok2"},
        ]

        def fake_send(channel, subject, body):
            if channel["type"] == "slack":
                raise RuntimeError("HTTP 500")

        with mock.patch.object(notify, "send_channel", side_effect=fake_send):
            results = notify.send_all(channels, "subj", "body")

        self.assertEqual(results, [
            {"type": "discord", "ok": True, "error": None},
            {"type": "slack", "ok": False, "error": "HTTP 500"},
            {"type": "webhook", "ok": True, "error": None},
        ])


class SendChannelTest(unittest.TestCase):
    def test_ntfy_title_header_is_ascii_and_token_sent(self):
        channel = {"type": "ntfy", "url": "https://ntfy.example/t", "token": "secret"}
        with mock.patch.object(notify.urllib.request, "urlopen", return_value=FakeResponse()) as urlopen:
            notify.send_channel(channel, "[Syncthing] Device silent: phòne", "body")

        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_header("Title"), "[Syncthing] Device silent: ph?ne")
        self.assertEqual(req.get_header("Authorization"), "Bearer secret")
        self.assertEqual(req.get_header("User-agent"), notify.USER_AGENT)
        self.assertEqual(req.data, b"body")

    def test_non_2xx_raises(self):
        channel = {"type": "webhook", "url": "https://x"}
        with mock.patch.object(notify.urllib.request, "urlopen", return_value=FakeResponse(503)):
            with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
                notify.send_channel(channel, "s", "b")

    def test_discord_payload(self):
        channel = {"type": "discord", "webhook_url": "https://discord.example"}
        with mock.patch.object(notify.urllib.request, "urlopen", return_value=FakeResponse()) as urlopen:
            notify.send_channel(channel, "subj", "body")

        req = urlopen.call_args.args[0]
        self.assertEqual(json.loads(req.data), {"content": "subj\n\nbody"})
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(req.get_header("User-agent"), notify.USER_AGENT)


class CheckChannelsTest(unittest.TestCase):
    def urlopen_mock(self, response):
        patcher = mock.patch.object(notify.urllib.request, "urlopen", return_value=response)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_discord_ok(self):
        channel = {"type": "discord", "webhook_url": "https://discord.example/hook"}
        self.urlopen_mock(FakeResponse(body=json.dumps({"id": "1"}).encode()))

        notify.check_channels([channel])

    def test_discord_http_error(self):
        channel = {"type": "discord", "webhook_url": "https://discord.example/hook"}
        self.urlopen_mock(FakeResponse(404))

        with self.assertRaisesRegex(RuntimeError, "discord: HTTP 404"):
            notify.check_channels([channel])

    def test_discord_json_without_id(self):
        channel = {"type": "discord", "webhook_url": "https://discord.example/hook"}
        self.urlopen_mock(FakeResponse(body=b'{"name": "Catcher of the hook"}'))

        with self.assertRaisesRegex(RuntimeError, "discord: unexpected"):
            notify.check_channels([channel])

    def test_telegram_ok_checks_getme_and_getchat(self):
        channel = {"type": "telegram", "token": "tok", "chat_id": "42"}
        with mock.patch.object(
            notify.urllib.request, "urlopen",
            return_value=FakeResponse(body=b'{"ok": true}'),
        ) as urlopen:
            notify.check_channels([channel])

        self.assertEqual(urlopen.call_count, 2)
        urls = [call.args[0].full_url for call in urlopen.call_args_list]
        self.assertEqual(urls[0], "https://api.telegram.org/bottok/getMe")
        self.assertEqual(urls[1], "https://api.telegram.org/bottok/getChat?chat_id=42")
        self.assertEqual(urlopen.call_args.args[0].get_header("User-agent"), notify.USER_AGENT)

    def test_telegram_http_error(self):
        channel = {"type": "telegram", "token": "tok", "chat_id": "42"}
        self.urlopen_mock(FakeResponse(401))

        with self.assertRaisesRegex(RuntimeError, "telegram: HTTP 401"):
            notify.check_channels([channel])

    def test_telegram_not_ok(self):
        channel = {"type": "telegram", "token": "tok", "chat_id": "42"}
        self.urlopen_mock(FakeResponse(body=b'{"ok": false}'))

        with self.assertRaisesRegex(RuntimeError, "telegram: unexpected"):
            notify.check_channels([channel])

    def test_ntfy_adds_poll_and_token_header(self):
        channel = {"type": "ntfy", "url": "https://ntfy.example/topic?q=1", "token": "secret"}
        with mock.patch.object(
            notify.urllib.request, "urlopen", return_value=FakeResponse(body=b"[]")
        ) as urlopen:
            notify.check_channels([channel])

        req = urlopen.call_args.args[0]
        self.assertIn("poll=1", req.full_url)
        self.assertIn("q=1", req.full_url)
        self.assertEqual(req.get_header("Authorization"), "Bearer secret")
        self.assertEqual(req.get_header("User-agent"), notify.USER_AGENT)

    def test_ntfy_http_error(self):
        channel = {"type": "ntfy", "url": "https://ntfy.example/topic"}
        self.urlopen_mock(FakeResponse(403))

        with self.assertRaisesRegex(RuntimeError, "ntfy: HTTP 403"):
            notify.check_channels([channel])

    def test_smtp_587_uses_starttls_and_never_sends(self):
        channel = {
            "type": "smtp", "host": "smtp.example", "port": 587,
            "username": "u", "password": "p",
            "from_addr": "f@example.com", "to_addrs": ["t@example.com"],
        }
        with mock.patch.object(notify.smtplib, "SMTP") as smtp_cls:
            notify.check_channels([channel])

        server = smtp_cls.return_value.__enter__.return_value
        smtp_cls.assert_called_once_with("smtp.example", 587, timeout=notify.SMTP_TIMEOUT)
        server.starttls.assert_called_once()
        server.login.assert_called_once_with("u", "p")
        server.send_message.assert_not_called()

    def test_smtp_465_uses_smtp_ssl_without_starttls(self):
        channel = {
            "type": "smtp", "host": "smtp.example", "port": 465,
            "username": "u", "password": "p",
            "from_addr": "f@example.com", "to_addrs": ["t@example.com"],
        }
        with mock.patch.object(notify.smtplib, "SMTP") as smtp_cls, \
             mock.patch.object(notify.smtplib, "SMTP_SSL") as ssl_cls:
            notify.check_channels([channel])

        smtp_cls.assert_not_called()
        ssl_cls.assert_called_once_with("smtp.example", 465, timeout=notify.SMTP_TIMEOUT)
        ssl_cls.return_value.__enter__.return_value.starttls.assert_not_called()

    def test_smtp_login_error(self):
        channel = {
            "type": "smtp", "host": "smtp.example", "port": 587,
            "username": "u", "password": "p",
            "from_addr": "f@example.com", "to_addrs": ["t@example.com"],
        }
        with mock.patch.object(notify.smtplib, "SMTP") as smtp_cls:
            server = smtp_cls.return_value.__enter__.return_value
            server.login.side_effect = notify.smtplib.SMTPException("auth failed")
            with self.assertRaisesRegex(RuntimeError, "smtp: auth failed"):
                notify.check_channels([channel])

    def test_bad_scheme_fails_without_socket(self):
        channel = {"type": "slack", "webhook_url": "ftp://example.com/hook"}
        with mock.patch.object(notify.socket, "create_connection") as create:
            with self.assertRaisesRegex(RuntimeError, "slack: URL must be http"):
                notify.check_channels([channel])

        create.assert_not_called()

    def test_https_webhook_connects_on_443(self):
        channel = {"type": "webhook", "url": "https://example.invalid/hook"}
        with mock.patch.object(notify.socket, "create_connection") as create:
            notify.check_channels([channel])

        create.assert_called_once_with(("example.invalid", 443), timeout=notify.HTTP_TIMEOUT)

    def test_http_webhook_connects_on_80(self):
        channel = {"type": "slack", "webhook_url": "http://example.invalid/hook"}
        with mock.patch.object(notify.socket, "create_connection") as create:
            notify.check_channels([channel])

        create.assert_called_once_with(("example.invalid", 80), timeout=notify.HTTP_TIMEOUT)

    def test_unknown_type_fails(self):
        with self.assertRaisesRegex(RuntimeError, "pigeon: unknown channel type"):
            notify.check_channels([{"type": "carrier-pigeon"}])

    def test_collects_all_failures_without_secrets(self):
        channels = [
            {"type": "discord", "webhook_url": "https://discord.example/hook-secret"},
            {"type": "telegram", "token": "supersecret", "chat_id": "42"},
            {"type": "ntfy", "url": "https://ntfy.example/topic", "token": "toksecret"},
        ]
        self.urlopen_mock(FakeResponse(500))

        with self.assertRaises(RuntimeError) as ctx:
            notify.check_channels(channels)

        message = str(ctx.exception)
        self.assertIn("discord", message)
        self.assertIn("telegram", message)
        self.assertIn("ntfy", message)
        self.assertNotIn("hook-secret", message)
        self.assertNotIn("supersecret", message)
        self.assertNotIn("toksecret", message)

    def test_all_ok_does_not_raise(self):
        channels = [
            {"type": "discord", "webhook_url": "https://discord.example/h"},
            {"type": "webhook", "url": "https://example.invalid/h"},
        ]
        self.urlopen_mock(FakeResponse(body=b'{"id": "1"}'))
        with mock.patch.object(notify.socket, "create_connection"):
            notify.check_channels(channels)


if __name__ == "__main__":
    unittest.main()
