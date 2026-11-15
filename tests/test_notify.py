import json
import unittest
from unittest import mock

from syncwatch import notify


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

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


if __name__ == "__main__":
    unittest.main()
