"""v2.4.1 tests: alert levels + emojis, prefixes, i18n catalogs, hints,
welcome/startup messages, webhook health, zombie timer, 27/12 bugfix
regressions. INI symmetry lives in tests/test_ini_symmetry.py."""

import json
import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.alerts import (Alerter, assign_prefixes, get_catalog,
                                    normalize_level, read_alerts_state)
from bitaxe_autotune.status import format_simple_status
from bitaxe_autotune import messages_en, messages_fr

TG = "https://api.telegram.org/botTOKEN/sendMessage?chat_id=42"


def fire(alerter, url=TG, code="overtemp", message="chip 70C", level="WARN"):
    alerter.webhook_url = url
    with mock.patch("urllib.request.urlopen") as urlopen:
        alerter.alert("bitaxe-old", code, message, level=level)
        if not urlopen.called:
            return None, None
        req = urlopen.call_args[0][0]
        return req, json.loads(req.data.decode())


class TestLevelsAndEmoji(unittest.TestCase):
    def setUp(self):
        self.alerter = Alerter(tempfile.mkdtemp(), min_level="INFO")

    def test_level_emoji_in_head(self):
        _, body = fire(self.alerter, code="overtemp", level="WARN")
        # overtemp is reclassified CRITICAL -> 🚨 head
        self.assertTrue(body["text"].startswith("🚨"))
        self.assertIn("[overtemp]", body["text"])

    def test_freeze_zone_is_info(self):
        self.assertEqual(self.alerter.effective_level("vr_freeze_zone", "WARN"),
                         "INFO")
        self.assertEqual(self.alerter.effective_level("asic_freeze_zone", "ERROR"),
                         "INFO")
        self.assertEqual(self.alerter.effective_level("performance_baseline", "WARN"),
                         "INFO")

    def test_unknown_code_keeps_caller_level(self):
        self.assertEqual(self.alerter.effective_level("brand_new_code", "ERROR"),
                         "ERROR")
        self.assertEqual(normalize_level("ALERT"), "ERROR")
        self.assertEqual(normalize_level("WARNING"), "WARN")

    def test_hint_only_from_warn(self):
        _, body = fire(self.alerter, code="performance_non_conform",
                       message="95%", level="WARN")
        self.assertIn("💡", body["text"])  # hint present at WARN (v2.4.2 prefix)
        _, body = fire(self.alerter, code="performance_baseline",
                       message="baseline", level="WARN")
        self.assertNotIn("💡", body["text"])  # INFO: no hint

    def test_show_code_switch(self):
        self.alerter.show_code = False
        _, body = fire(self.alerter, code="overtemp", message="x", level="WARN")
        self.assertNotIn("[overtemp]", body["text"])


class TestPrefixes(unittest.TestCase):
    def test_auto_circles(self):
        miners = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
        prefixes, dups = assign_prefixes(miners)
        self.assertEqual(prefixes["a"], "🟠 a")
        self.assertEqual(prefixes["b"], "🟣 b")
        self.assertEqual(dups, [])

    def test_ini_prefix_wins_and_duplicate_detected(self):
        miners = [{"name": "Old", "alert_prefix": "🟠 bitaxe-Old"},
                  {"name": "New", "alert_prefix": "🟠 bitaxe-Old"}]
        prefixes, dups = assign_prefixes(miners)
        self.assertEqual(prefixes["Old"], "🟠 bitaxe-Old")
        self.assertEqual(dups, ["🟠 bitaxe-Old"])

    def test_prefix_in_message(self):
        alerter = Alerter(tempfile.mkdtemp(), min_level="INFO",
                          prefixes={"bitaxe-old": "🟠 bitaxe-Old"})
        _, body = fire(alerter, code="overtemp", message="x", level="WARN")
        # prefix already carries the miner name: no duplication
        self.assertIn("🟠 bitaxe-Old —", body["text"])
        self.assertNotIn("bitaxe-Old bitaxe-old", body["text"])


class TestI18n(unittest.TestCase):
    def test_french_catalog(self):
        a = Alerter(tempfile.mkdtemp(), language="fr", min_level="INFO")
        _, body = fire(a, code="miner_zombie", message="x", level="ERROR")
        self.assertIn("Power-cycle PHYSIQUE requis", body["text"])

    def test_english_catalog(self):
        a = Alerter(tempfile.mkdtemp(), language="en", min_level="INFO")
        _, body = fire(a, code="miner_zombie", message="x", level="ERROR")
        self.assertIn("PHYSICAL power-cycle required", body["text"])

    def test_missing_code_falls_back_to_english(self):
        # a code only in the EN catalog must not crash under fr
        self.assertNotIn("some_en_only_code", messages_fr.CODES)
        a = Alerter(tempfile.mkdtemp(), language="fr", min_level="INFO")
        lvl = a.effective_level("some_en_only_code", "WARN")
        self.assertEqual(lvl, "WARN")

    def test_unknown_language_defaults_fr(self):
        a = Alerter(tempfile.mkdtemp(), language="xx")
        self.assertEqual(a.lang, "fr")

    def test_catalogs_have_same_code_levels(self):
        self.assertEqual(messages_fr.CODE_LEVEL, messages_en.CODE_LEVEL)


class TestWelcomeStartup(unittest.TestCase):
    def test_welcome_sent_once_per_url(self):
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO")
        miners = [{"name": "bitaxe-Old", "ip": "192.168.1.20"},
                  {"name": "bitaxe-New", "ip": "192.168.1.21"}]
        with mock.patch("urllib.request.urlopen") as u:
            a.maybe_send_welcome(miners, "2.4.1", {"repeat_alert_s": 3600,
                                                    "notify_on_start": True})
            self.assertTrue(u.called)
            body = json.loads(u.call_args[0][0].data.decode())
            self.assertIn("webhook opérationnel", body["text"])
            self.assertIn("bitaxe-Old", body["text"])
            self.assertIn("alert_language", body["text"])
            u.reset_mock()
            a.maybe_send_welcome(miners, "2.4.1", {"repeat_alert_s": 3600})
            self.assertFalse(u.called)  # not sent twice for the same URL

    def test_startup_throttle_and_content(self):
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO",
                    prefixes={"bitaxe-Old": "🟠 bitaxe-Old"})
        miners = [{"name": "bitaxe-Old", "ip": "192.168.1.20",
                   "freq": 900, "volt": 1220, "mode": "climb"}]
        with mock.patch("urllib.request.urlopen") as u:
            self.assertTrue(a.send_startup(miners, "2.4.1", {"notify_on_start": True}))
            body = json.loads(u.call_args[0][0].data.decode())
            self.assertIn("2.4.1 démarré", body["text"])
            self.assertIn("🟠 bitaxe-Old : http://192.168.1.20 — "
                          "900 MHz / 1220 mV, mode climb", body["text"])
            self.assertNotIn("bitaxe-Old bitaxe-Old", body["text"])
            u.reset_mock()
            self.assertFalse(a.send_startup(miners, "2.4.1", {"notify_on_start": True}))  # throttled
            self.assertTrue(a.send_startup(miners, "2.4.1", {"notify_on_start": True}, force=True))

    def test_startup_disabled(self):
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG)
        with mock.patch("urllib.request.urlopen") as u:
            self.assertFalse(a.send_startup([], "2.4.1", {"notify_on_start": False}))
            self.assertFalse(u.called)


class TestWebhookHealthAndZombie(unittest.TestCase):
    def test_fail_streak_marks_unhealthy(self):
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("boom")):
            for i in range(5):
                # distinct codes: the per-(miner, code) throttle must not
                # eat the failures we are counting
                a.alert("m1", f"overtemp_{i}", "x", level="WARN")
        state = read_alerts_state(d)
        self.assertEqual(state["webhook"]["fail_streak"], 5)
        self.assertFalse(state["webhook"]["healthy"])

    def test_success_resets_streak(self):
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("boom")):
            a.alert("m1", "overtemp", "x")
        with mock.patch("urllib.request.urlopen") as u:
            a.alert("m1", "overtemp_2", "x")
            self.assertTrue(u.called)
        state = read_alerts_state(d)
        self.assertEqual(state["webhook"]["fail_streak"], 0)
        self.assertIsNotNone(state["webhook"]["last_success_ts"])

    def test_zombie_raised_after_threshold(self):
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO", zombie_after_s=600)
        t0 = 1000.0
        a.alert("m1", "unreachable", "down", level="ERROR")
        a._zombies["m1"] = t0
        with mock.patch("urllib.request.urlopen") as u:
            a.check_zombies(now=t0 + 599)
            self.assertFalse(u.called)
            a.check_zombies(now=t0 + 601)
            self.assertTrue(u.called)
            body = json.loads(u.call_args[0][0].data.decode())
            self.assertIn("[miner_zombie]", body["text"])
            self.assertTrue(body["text"].startswith("🚨"))
        # recovery clears the zombie
        a.alert("m1", "cores_recovered", "back", level="INFO")
        self.assertNotIn("m1", a._zombies)


class TestStatusI18n(unittest.TestCase):
    def test_status_french(self):
        payload = {"miner": "bitaxe-Old", "state": "running",
                   "autonomy": {"enabled": True, "state": "ok"}}
        out = format_simple_status(payload, lang="fr")
        self.assertIn("bitaxe-Old : OK", out)
        self.assertIn("Mode : autonome", out)

    def test_status_english(self):
        payload = {"miner": "bitaxe-Old", "state": "running",
                   "autonomy": {"enabled": True, "state": "ok"}}
        out = format_simple_status(payload, lang="en")
        self.assertIn("bitaxe-Old : OK", out)
        self.assertIn("autonomous", out)

    def test_status_active_alerts_with_hint(self):
        payload = {"miner": "bitaxe-Old", "state": "running",
                   "autonomy": {"enabled": True}}
        state = {"active": {"bitaxe-Old": {"performance_non_conform": "WARN"}},
                 "webhook": {"fail_streak": 0, "last_success_ts": None}}
        out = format_simple_status(payload, lang="fr", alerts_state=state)
        self.assertIn("Alertes actives", out)
        self.assertIn("[performance_non_conform]", out)
        self.assertIn("→", out)


class TestBugfixes241(unittest.TestCase):
    """Regressions for the 27/12 bug-hunt fixes."""

    def test_format_text_reclassifies_level(self):
        # direct format_text call must apply CODE_LEVEL too (bug: emoji/level
        # mismatch when called with a raw level)
        a = Alerter(tempfile.mkdtemp(), min_level="INFO")
        self.assertTrue(a.format_text("m", "overtemp", "x", "WARN").startswith("🚨"))
        self.assertTrue(a.format_text("m", "vr_freeze_zone", "x", "ERROR").startswith("ℹ️"))

    def test_zombie_alert_does_not_clear_itself(self):
        # miner_zombie must not wipe its own zombie bookkeeping
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO", zombie_after_s=600)
        a.alert("m1", "unreachable", "down", level="ERROR")
        self.assertIn("m1", a._zombies)
        with mock.patch("urllib.request.urlopen"):
            a.alert("m1", "miner_zombie", "still down", level="CRITICAL",
                    bypass_level=True)
        self.assertIn("m1", a._zombies)
        a.alert("m1", "cores_recovered", "back", level="INFO")
        self.assertNotIn("m1", a._zombies)

    def test_active_alerts_expire(self):
        # active alerts older than ACTIVE_ALERT_TTL_S are pruned in
        # check_zombies, so --status never freezes on stale entries
        from bitaxe_autotune.alerts import ACTIVE_ALERT_TTL_S
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO")
        t0 = 1000.0
        a.alert("m1", "overtemp", "x", level="WARN")
        a._active_since["m1"]["overtemp"] = t0
        a.check_zombies(now=t0 + ACTIVE_ALERT_TTL_S - 10)
        self.assertIn("overtemp", a._active["m1"])
        a.check_zombies(now=t0 + ACTIVE_ALERT_TTL_S + 10)
        self.assertNotIn("overtemp", a._active.get("m1", {}))

    def test_welcome_retried_on_first_success(self):
        # webhook down at startup: welcome not sent, but retried as soon as
        # one alert delivery succeeds
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO")
        miners = [{"name": "bitaxe-Old", "ip": "192.168.1.20"}]
        a.welcome_args = (miners, "2.4.1", {"notify_on_start": True})
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            a.maybe_send_welcome(miners, "2.4.1", {"notify_on_start": True})
        with mock.patch("urllib.request.urlopen") as u:
            a.alert("m1", "overtemp", "x", level="WARN")
            self.assertTrue(u.called)
            texts = [json.loads(c[0][0].data.decode())["text"] for c in u.call_args_list]
            self.assertTrue(any("webhook opérationnel" in t for t in texts))

    def test_persist_only_on_change(self):
        # _persist_state writes only when the state changed (or force=True)
        d = tempfile.mkdtemp()
        a = Alerter(d, webhook_url=TG, min_level="INFO")
        with mock.patch("os.replace") as rep:
            a._persist_state()
            self.assertFalse(rep.called)          # clean: no write
            a._state_dirty = True
            a._persist_state()
            self.assertTrue(rep.called)            # dirty: written
            rep.reset_mock()
            a._persist_state(force=True)
            self.assertTrue(rep.called)            # forced: written


if __name__ == "__main__":
    unittest.main()
