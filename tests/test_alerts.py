"""Unit tests for alert webhooks: Discord, Telegram and generic formats."""

import json
import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.alerts import Alerter


def send(alerter, url, code="overtemp", message="chip 70C, backing off"):
    """Fire one alert with urlopen mocked; return (request, payload)."""
    alerter.webhook_url = url
    with mock.patch("urllib.request.urlopen") as urlopen:
        alerter.alert("bitaxe-old", code, message, level="WARN")
        if not urlopen.called:
            return None, None
        req = urlopen.call_args[0][0]
        return req, json.loads(req.data.decode())


class TestDiscordWebhook(unittest.TestCase):

    def setUp(self):
        self.alerter = Alerter(tempfile.mkdtemp())

    def test_discord_gets_content_field(self):
        req, body = send(self.alerter,
                         "https://discord.com/api/webhooks/123/abc")
        self.assertEqual(req.full_url,
                         "https://discord.com/api/webhooks/123/abc")
        self.assertIn("content", body)
        self.assertNotIn("miner", body)  # not the generic schema
        self.assertIn("bitaxe-old", body["content"])
        self.assertIn("chip 70C", body["content"])
        self.assertIn("overtemp", body["content"])
        # v2.4.1: one emoji per LEVEL; overtemp is CRITICAL -> 🚨
        self.assertTrue(body["content"].startswith("🚨"))

    def test_discord_info_emoji(self):
        # v2.4.1: cores_recovered is reclassified INFO -> ℹ️, needs min_level=INFO
        alerter = Alerter(tempfile.mkdtemp(), min_level="INFO")
        _, body = send(alerter,
                       "https://discord.com/api/webhooks/123/abc",
                       code="cores_recovered", message="all cores active")
        self.assertTrue(body["content"].startswith("ℹ️"))

    def test_discordapp_domain_also_supported(self):
        req, body = send(self.alerter,
                         "https://discordapp.com/api/webhooks/123/abc")
        self.assertIn("content", body)


class TestTelegramWebhook(unittest.TestCase):

    def setUp(self):
        self.alerter = Alerter(tempfile.mkdtemp())

    def test_telegram_gets_chat_id_and_text(self):
        req, body = send(
            self.alerter,
            "https://api.telegram.org/botTOKEN/sendMessage?chat_id=42")
        # query string is moved into the body, not left in the target URL
        self.assertEqual(req.full_url,
                         "https://api.telegram.org/botTOKEN/sendMessage")
        self.assertEqual(body["chat_id"], "42")
        self.assertIn("bitaxe-old", body["text"])
        self.assertIn("chip 70C", body["text"])

    def test_telegram_without_chat_id_delivers_nothing(self):
        req, body = send(self.alerter,
                         "https://api.telegram.org/botTOKEN/sendMessage")
        self.assertIsNone(req)
        self.assertIsNone(body)


class TestGenericWebhook(unittest.TestCase):

    def test_generic_url_keeps_full_json_schema(self):
        alerter = Alerter(tempfile.mkdtemp())
        req, body = send(alerter, "https://example.com/hook")
        self.assertEqual(req.full_url, "https://example.com/hook")
        self.assertEqual(body["miner"], "bitaxe-old")
        self.assertEqual(body["code"], "overtemp")
        self.assertEqual(body["message"], "chip 70C, backing off")
        self.assertIn("ts", body)

    def test_dry_run_sends_nothing(self):
        alerter = Alerter(tempfile.mkdtemp(), dry_run=True)
        req, body = send(alerter, "https://discord.com/api/webhooks/1/a")
        self.assertIsNone(req)


if __name__ == "__main__":
    unittest.main()
