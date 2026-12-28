"""v2.4.2 tests: localized alert bodies (catalog titles + regex extraction,
inline fallback), message order (body, hint, Setup last), probe pair
prefix, startup IP line, one-time "tuner updated" / "ESP-Miner updated"
notices, wizard webhook probe, catalog completeness, export-history USER
bugfix."""

import hashlib
import json
import logging
import os
import string
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune import messages_en, messages_fr
from bitaxe_autotune import wizard

TG = "https://api.telegram.org/botTOKEN/sendMessage?chat_id=42"


def fire(alerter, url=TG, code="overtemp", message="chip 70C",
         level="WARN", data=None):
    alerter.webhook_url = url
    with mock.patch("urllib.request.urlopen") as urlopen:
        alerter.alert("bitaxe-old", code, message, level=level, data=data)
        if not urlopen.called:
            return None, None
        req = urlopen.call_args[0][0]
        return req, json.loads(req.data.decode())


# ------------------------------------------------------- catalog completeness

class TestCatalogCompleteness(unittest.TestCase):

    def test_codes_and_levels_match_in_both_catalogs(self):
        for catalog in (messages_fr, messages_en):
            self.assertEqual(set(catalog.CODES), set(catalog.CODE_LEVEL),
                             f"{catalog.__name__}: CODES/CODE_LEVEL mismatch")
            for code, entry in catalog.CODES.items():
                self.assertTrue(entry.get("title") or entry.get("variants"),
                                f"{catalog.__name__}.{code}: no title")

    def test_extract_placeholders_cover_the_titles(self):
        fmt = string.Formatter()
        for catalog in (messages_fr, messages_en):
            for code, entry in catalog.CODES.items():
                variants = list(entry.get("variants") or [])
                if entry.get("title"):
                    variants.append(entry)
                self.assertTrue(variants, f"{code}: no title")
                for variant in variants:
                    titles = [variant["title"]] if isinstance(
                        variant["title"], str) else variant["title"]
                    for title in titles:
                        needed = {f for _, f, _, _ in fmt.parse(title)
                                  if f}
                        provided = set(variant.get("optional") or [])
                        for pattern in variant.get("extract") or []:
                            import re
                            provided |= set(
                                re.compile(pattern).groupindex)
                        missing = needed - provided
                        self.assertFalse(
                            missing,
                            f"{catalog.__name__}.{code}: placeholders "
                            f"{missing} not covered by extract/optional")


# ------------------------------------------------------- localized bodies

class TestLocalizedBodies(unittest.TestCase):

    def setUp(self):
        self.alerter = Alerter(tempfile.mkdtemp(), min_level="INFO")

    def test_non_conform_body_is_french(self):
        req, body = fire(
            self.alerter, code="performance_non_conform",
            message="900 MHz / 1290 mV: median 1766.3 GH/s is 96.2% of "
                    "expected 1836.0 GH/s (required >= 98%)",
            level="WARN")
        self.assertIn("non conforme : médiane 1766.3 GH/s = 96.2 % de "
                      "l'attendu 1836.0 GH/s (requis ≥ 98 %)", body["text"])
        self.assertNotIn("is 96.2% of expected", body["text"])

    def test_reference_window_variant_matches_too(self):
        # the same compact form is used by the reference-window verdict
        req, body = fire(
            self.alerter, code="performance_non_conform",
            message="median 1795.1 GH/s is 97.8% of expected 1836.0 GH/s "
                    "(required >= 98%)",
            level="WARN")
        self.assertIn("médiane 1795.1 GH/s", body["text"])

    def test_unknown_code_falls_back_to_the_inline_message(self):
        req, body = fire(self.alerter, code="brand_new_code",
                         message="something happened", level="WARN")
        self.assertIn("something happened", body["text"])

    def test_missing_placeholder_falls_back_to_the_inline_message(self):
        # the required ratio is absent from the inline message: the FR
        # title cannot be filled, the English inline message is used as is
        req, body = fire(
            self.alerter, code="performance_non_conform",
            message="median 1795.1 GH/s is 97.8% of expected 1836.0 GH/s",
            level="WARN")
        self.assertIn("is 97.8% of expected", body["text"])
        self.assertNotIn("non conforme", body["text"])

    def test_sensor_fault_variants(self):
        req, body = fire(
            self.alerter, code="sensor_fault",
            message="invalid chip temperature reading: -1; tuning frozen "
                    "until the sensor reads again", level="WARN")
        self.assertIn("capteur de température illisible (-1)", body["text"])
        self.alerter = Alerter(tempfile.mkdtemp(), min_level="INFO")
        req, body = fire(
            self.alerter, code="sensor_fault",
            message="invalid reading(s): temp, vrTemp; related watchdog(s) "
                    "inactive", level="WARN")
        self.assertIn("lecture(s) invalide(s) : temp, vrTemp", body["text"])

    def test_english_catalog_bodies(self):
        alerter = Alerter(tempfile.mkdtemp(), min_level="INFO", language="en")
        req, body = fire(
            alerter, code="performance_non_conform",
            message="median 1766.3 GH/s is 96.2% of expected 1836.0 GH/s "
                    "(required >= 98%)",
            level="WARN")
        self.assertIn("non-conform: median 1766.3 GH/s = 96.2% of expected "
                      "1836.0 GH/s (required >= 98%)", body["text"])

    def test_data_values_fill_placeholders(self):
        req, body = fire(
            self.alerter, code="tuner_updated",
            message="tuner updated: 2.4.1 -> 2.4.2", level="INFO",
            data={"old": "2.4.1", "new": "2.4.2"})
        self.assertIn("tuner mis à jour : 2.4.1 → 2.4.2", body["text"])


# ------------------------------------------------------- order + probe pair

class TestMessageOrderAndProbePair(unittest.TestCase):

    def setUp(self):
        self.alerter = Alerter(tempfile.mkdtemp(), min_level="INFO",
                               prefixes={"bitaxe-old": "🟠 bitaxe-Old"})
        self.alerter.update_status("bitaxe-old", {
            "miner": "bitaxe-old", "state": "running",
            "target": {"frequency_mhz": 900, "core_voltage_mv": 1300},
            "measured": {"hashrate_ghs": 1790, "chip_temp_c": 59,
                         "vr_temp_c": 82, "power_w": 31.6,
                         "input_v": 5.05, "rejected_shares": 33},
        })

    def test_order_body_hint_setup_last(self):
        req, body = fire(
            self.alerter, code="performance_non_conform",
            message="median 1795.1 GH/s is 97.8% of expected 1836.0 GH/s "
                    "(required >= 98%)",
            level="WARN")
        text = body["text"]
        self.assertIn("💡", text)
        self.assertIn("⚙️", text)
        self.assertLess(text.index("non conforme"), text.index("💡"))
        self.assertLess(text.index("💡"), text.index("⚙️"))

    def test_probe_pair_prefix_only_when_different(self):
        # during a probe the window pair differs from the applied pair:
        # the body is prefixed with the probed pair
        req, body = fire(
            self.alerter, code="performance_non_conform",
            message="900 MHz / 1290 mV: median 1766.3 GH/s is 96.2% of "
                    "expected 1836.0 GH/s (required >= 98%)",
            level="WARN",
            data={"window_frequency_mhz": 900,
                  "window_core_voltage_mv": 1290})
        self.assertIn("sonde 900 MHz / 1290 mV : non conforme", body["text"])

    def test_no_probe_prefix_when_pairs_match(self):
        # outside a probe the pair stays out of the body (the Setup line
        # already shows it): no duplication
        req, body = fire(
            self.alerter, code="performance_non_conform",
            message="median 1795.1 GH/s is 97.8% of expected 1836.0 GH/s "
                    "(required >= 98%)",
            level="WARN",
            data={"window_frequency_mhz": 900,
                  "window_core_voltage_mv": 1300})
        self.assertNotIn("sonde", body["text"])


# ------------------------------------------------------- one-time notices

class TestNotifyOnce(unittest.TestCase):

    def _alerter(self, d):
        return Alerter(d, webhook_url=TG, min_level="WARN")

    def test_notice_bypasses_min_level_and_persists(self):
        d = tempfile.mkdtemp()
        a = self._alerter(d)
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertTrue(a.notify_once(
                "bitaxe-old", "firmware_bitaxe-old", "v2.16.0",
                "firmware_updated",
                "ESP-Miner firmware updated: v2.15.4 -> v2.16.0"))
            req = urlopen.call_args[0][0]
            body = json.loads(req.data.decode())
            self.assertIn("ESP-Miner mis à jour : v2.15.4 → v2.16.0",
                          body["text"])
            # second call with the same value: not sent again
            urlopen.reset_mock()
            self.assertFalse(a.notify_once(
                "bitaxe-old", "firmware_bitaxe-old", "v2.16.0",
                "firmware_updated",
                "ESP-Miner firmware updated: v2.15.4 -> v2.16.0"))
            self.assertFalse(urlopen.called)
            # a new change sends again
            self.assertTrue(a.notify_once(
                "bitaxe-old", "firmware_bitaxe-old", "v2.16.1",
                "firmware_updated",
                "ESP-Miner firmware updated: v2.16.0 -> v2.16.1"))

    def test_state_survives_a_restart(self):
        d = tempfile.mkdtemp()
        a = self._alerter(d)
        with mock.patch("urllib.request.urlopen"):
            a.notify_once("bitaxe-old", "k", "v1", "firmware_updated",
                          "ESP-Miner firmware updated: a -> v1")
        b = self._alerter(d)
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertFalse(b.notify_once(
                "bitaxe-old", "k", "v1", "firmware_updated",
                "ESP-Miner firmware updated: a -> v1"))
            self.assertFalse(urlopen.called)

    def test_check_tuner_updated(self):
        from bitaxe_autotune.main import _check_tuner_updated
        d = tempfile.mkdtemp()
        a = self._alerter(d)
        # first run: recorded silently, nothing sent
        with mock.patch("urllib.request.urlopen") as urlopen:
            _check_tuner_updated(a, "2.4.2")
            self.assertFalse(urlopen.called)
        # same version: still nothing
        with mock.patch("urllib.request.urlopen") as urlopen:
            _check_tuner_updated(a, "2.4.2")
            self.assertFalse(urlopen.called)
        # new version: one notice
        with mock.patch("urllib.request.urlopen") as urlopen:
            _check_tuner_updated(a, "2.4.3")
            self.assertTrue(urlopen.called)
            body = json.loads(urlopen.call_args[0][0].data.decode())
            self.assertIn("tuner mis à jour : 2.4.2 → 2.4.3", body["text"])
        # ...and only once
        with mock.patch("urllib.request.urlopen") as urlopen:
            _check_tuner_updated(a, "2.4.3")
            self.assertFalse(urlopen.called)

    def test_firmware_watcher(self):
        from bitaxe_autotune.main import _firmware_watcher
        d = tempfile.mkdtemp()
        a = self._alerter(d)
        stop = threading.Event()
        versions = iter(["v2.15.4", "v2.16.0", "v2.16.0"])

        client = mock.Mock()
        client.get_info.side_effect = (
            lambda: {"version": next(versions)}
            if not stop.is_set() else (_ for _ in ()).throw(
                threading.ThreadError("done")))
        # stop the watcher from the third fetch on
        real_get_info = client.get_info

        def get_info():
            info = real_get_info()
            return info

        with mock.patch("bitaxe_autotune.api.AxeOSClient",
                        return_value=client):
            with mock.patch("urllib.request.urlopen") as urlopen:
                # run the watcher until the version source is exhausted
                def blow_up():
                    raise threading.ThreadError("done")
                client.get_info.side_effect = None
                seq = [{"version": "v2.15.4"}, {"version": "v2.16.0"}]

                def side_effect():
                    if seq:
                        return seq.pop(0)
                    stop.set()
                    return {"version": "v2.16.0"}
                client.get_info.side_effect = side_effect
                _firmware_watcher(a, [{"name": "bitaxe-old",
                                       "ip": "10.0.0.1"}], {},
                                  0.01, stop)
                # first sight recorded silently, change noticed once
                calls = [json.loads(c[0][0].data.decode())
                          for c in urlopen.call_args_list]
                notices = [c for c in calls
                           if "ESP-Miner mis à jour" in c.get("text", "")]
                self.assertEqual(len(notices), 1)
                self.assertIn("ESP-Miner mis à jour : v2.15.4 → v2.16.0",
                              notices[0]["text"])


# ------------------------------------------------------- wizard webhook probe

class TestProbeWebhook(unittest.TestCase):

    def _ok(self, payload=b'{"ok": true, "result": {}}'):
        resp = mock.Mock()
        resp.read = mock.Mock(return_value=payload)
        ctx = mock.Mock()
        ctx.__enter__ = mock.Mock(return_value=resp)
        ctx.__exit__ = mock.Mock(return_value=False)
        return ctx

    def test_telegram_ok(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._ok()) as up:
            ok, detail = wizard.probe_webhook(TG)
        self.assertTrue(ok)
        req = up.call_args[0][0]
        body = json.loads(req.data.decode())
        self.assertEqual(body["chat_id"], "42")
        self.assertIn("webhook test OK", body["text"])

    def test_telegram_without_chat_id(self):
        ok, detail = wizard.probe_webhook(
            "https://api.telegram.org/botTOKEN/sendMessage")
        self.assertFalse(ok)
        self.assertIn("chat_id", detail)

    def test_telegram_answers_not_ok(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._ok(b'{"ok": false}')):
            ok, detail = wizard.probe_webhook(TG)
        self.assertFalse(ok)

    def test_discord_ok(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._ok(b"")) as up:
            ok, detail = wizard.probe_webhook(
                "https://discord.com/api/webhooks/1/a")
        self.assertTrue(ok)
        body = json.loads(up.call_args[0][0].data.decode())
        self.assertIn("content", body)

    def test_generic_ok(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=self._ok()) as up:
            ok, detail = wizard.probe_webhook(
                "https://ntfy.example/mytopic")
        self.assertTrue(ok)

    def test_http_error_is_a_failure_not_a_crash(self):
        import urllib.error
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.HTTPError(
                            "url", 404, "nope", None, None)):
            ok, detail = wizard.probe_webhook(TG)
        self.assertFalse(ok)
        self.assertIn("404", detail)

    def test_network_error_is_a_failure_not_a_crash(self):
        import socket
        with mock.patch("urllib.request.urlopen",
                        side_effect=OSError("refused")):
            ok, detail = wizard.probe_webhook(TG)
        self.assertFalse(ok)

    def test_prompt_global_retries_then_leaves_empty(self):
        answers = iter(["https://discord.com/api/webhooks/1/a", ""])
        with mock.patch("bitaxe_autotune.wizard.probe_webhook",
                        return_value=(False, "HTTP 404")):
            got = wizard.prompt_global(
                ask_fn=lambda prompt, default=None: next(answers))
        self.assertIsNone(got["webhook_url"])
        self.assertEqual(got["min_level"], "warn")


# ------------------------------------------------------- startup line + misc

class TestStartupIp(unittest.TestCase):

    def test_startup_line_contains_the_ip(self):
        a = Alerter(tempfile.mkdtemp(), webhook_url=TG, min_level="INFO",
                    prefixes={"bitaxe-old": "🟠 bitaxe-Old"})
        miners = [{"name": "bitaxe-old", "ip": "192.168.1.20",
                   "freq": 500, "volt": 1150, "mode": "climb"}]
        with mock.patch("urllib.request.urlopen") as up:
            a.send_startup(miners, "2.4.2", {"notify_on_start": True},
                           force=True)
            body = json.loads(up.call_args[0][0].data.decode())
        self.assertIn("http://192.168.1.20", body["text"])
        self.assertIn("500 MHz / 1150 mV", body["text"])


class TestExportHistoryUserBug(unittest.TestCase):
    """v2.4.2: $USER unbound under set -u crashed the rclone guard (line
    152) when USER was not exported; the script now falls back to id -un."""

    SCRIPT = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "tools", "export-history.sh")

    def test_no_unbound_user_without_env(self):
        env = {"PATH": os.environ["PATH"], "HOME": tempfile.mkdtemp()}
        r = subprocess.run(["bash", self.SCRIPT, "/nonexistent", "X",
                            "gd:bitaxe"],
                           capture_output=True, text=True, env=env)
        self.assertNotIn("unbound variable", r.stderr)


# ------------------------------------------------- review regression tests

class TestReviewRegressions(unittest.TestCase):
    """Revue v2.4.2 : verrouille les correctifs du banc systématique.

    Chaque cas reproduit le message inline EXACT émis par le code (f-strings
    réels de performance.py / tuner.py), sans data : le corps FR doit être
    produit depuis le catalogue, jamais un repli involontaire.
    """

    def setUp(self):
        self.alerter = Alerter(tempfile.mkdtemp(), min_level="INFO")

    def test_accept_with_arrow_form(self):
        # "average 1801.2 -> 1810.5 GH/s": l'ancien regex capturait
        # "1801.2 -> 1810.5" comme valeur brute ou échouait.
        req, body = fire(
            self.alerter, code="performance_accept",
            message="accepted 550 MHz / 1300 mV: average 1801.2 -> 1810.5 "
                    "GH/s over 41 samples/604.0s (1m); range 1790.2-1830.7",
            level="INFO")
        self.assertIn("sonde acceptée : 1810.5 GH/s de moyenne sur 41 "
                      "échantillons (1m)", body["text"])

    def test_accept_plain_form_still_matches(self):
        req, body = fire(
            self.alerter, code="performance_accept",
            message="accepted 550 MHz / 1300 mV: average 1810.5 GH/s over "
                    "41 samples/604.0s (1m); range 1790.2-1830.7",
            level="INFO")
        self.assertIn("sonde acceptée : 1810.5 GH/s", body["text"])

    def test_incomparable_does_not_capture_the_semicolon(self):
        # l'event porte hold_reason (après protect), pas le reason direct
        req, body = fire(
            self.alerter, code="performance_incomparable",
            message="incomparable measurement source or duration; candidate "
                    "1m/604.0s vs best 1m/605.4s; automatic climb/support "
                    "locked; autonomous recovery pending",
            level="WARN")
        self.assertIn("candidat 1m/604.0s contre référence 1m/605.4s",
                      body["text"])
        self.assertNotIn("605.4s;", body["text"])

    def test_restored_hold_reason_is_trimmed(self):
        req, body = fire(
            self.alerter, code="performance_restored_hold",
            message="best pair 525 MHz / 1250 mV re-measured at 1798.8 "
                    "GH/s; best pair restored; automatic tuning held; "
                    "automatic climb/support locked; autonomous recovery "
                    "pending",
            level="WARN")
        self.assertIn("re-mesuré à 1798.8 GH/s : best pair restored",
                      body["text"])
        self.assertNotIn("automatic climb/support", body["text"])

    def test_post_restart_pair_mismatch_matches_target_word(self):
        # l'inline contient "instead of target 525 / 1250": l'ancien regex
        # oubliait le mot "target" et repliait sur l'anglais.
        req, body = fire(
            self.alerter, code="post_restart_pair_mismatch",
            message="AxeOS reports 500 MHz / 1200 mV instead of target "
                    "525 / 1250; restoring and holding tuning",
            level="WARN")
        self.assertIn("AxeOS rapporte 500 MHz / 1200 mV au lieu de 525 / "
                      "1250", body["text"])

    def test_validated_range_no_apply_variant(self):
        # --no-apply: outcome = "safe preset would be applied"
        req, body = fire(
            self.alerter, code="validated_range",
            message="outside validated envelope: frequency 625 MHz above "
                    "max 600 MHz; safe preset would be applied",
            level="WARN")
        self.assertIn("preset sûr à appliquer", body["text"])

    def test_bad_scheme_url_never_raises(self):
        # revue v2.4.2 : une URL sans schéma ("api.telegram.org/bot...")
        # faisait lever ValueError depuis urllib, hors du try/except OSError
        # d'alert() : le thread tuner mourait, puis le démon (l'alerte
        # tuner_died elle-même relançait). La livraison doit être sautée.
        alerter = Alerter(tempfile.mkdtemp(), min_level="INFO",
                          webhook_url="api.telegram.org/botTOKEN/sendMessage")
        with mock.patch("urllib.request.urlopen") as urlopen:
            alerter.alert("bitaxe-old", "overtemp", "chip 70C", level="WARN")
            self.assertFalse(urlopen.called)
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertFalse(alerter.notify_once(
                "bitaxe-old", "tuner_version", "2.4.2", "tuner_updated",
                "tuner updated: 2.4.1 -> 2.4.2"))
            self.assertFalse(urlopen.called)
        with mock.patch("urllib.request.urlopen") as urlopen:
            self.assertFalse(alerter._send_text("hello", "welcome", "INFO"))
            self.assertFalse(urlopen.called)

    def test_firmware_watcher_survives_a_raising_alerter(self):
        # le watcher doit continuer même si la couche alerte lève (disque
        # plein, URL invalide...) : jamais de thread mort silencieux.
        from bitaxe_autotune.main import _firmware_watcher
        alerter = mock.Mock()
        alerter.get_once.side_effect = RuntimeError("boom")
        client = mock.Mock()
        calls = []

        def side_effect():
            calls.append(1)
            if len(calls) >= 3:
                stop.set()
            return {"version": "v2.16.0"}
        client.get_info.side_effect = side_effect
        stop = threading.Event()
        with mock.patch("bitaxe_autotune.api.AxeOSClient",
                        return_value=client):
            _firmware_watcher(alerter, [{"name": "m", "ip": "10.0.0.1"}],
                              {}, 0.01, stop)
        self.assertGreaterEqual(len(calls), 3)

    def test_status_json_without_status_file_stays_json(self):
        # --status-json est documenté comme du JSON : un fichier de statut
        # absent (installation fraîche) doit produire un objet JSON, pas la
        # ligne humaine « AUCUN STATUT DISPONIBLE ».
        from bitaxe_autotune.main import main as run_main
        import io
        from contextlib import redirect_stdout
        d = tempfile.mkdtemp()
        ini = os.path.join(d, "c.ini")
        with open(ini, "w", encoding="utf-8") as fh:
            fh.write("[global]\nstatus_dir = %s\n[miner.m1]\nip = 10.0.0.1\n" % d)
        out = io.StringIO()
        with redirect_stdout(out):
            run_main(["-c", ini, "--status-json"])
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["name"], "m1")
        self.assertFalse(doc["available"])

    def test_status_no_file_follows_the_language(self):
        # revue v2.4.2 : la ligne « aucun statut » était un texte français
        # codé en dur (clé « ui_no_status » qui n'existe jamais) : en mode
        # anglais elle restait française.
        from bitaxe_autotune.main import main as run_main
        import io
        from contextlib import redirect_stdout
        d = tempfile.mkdtemp()
        ini = os.path.join(d, "c.ini")
        with open(ini, "w", encoding="utf-8") as fh:
            fh.write("[global]\nstatus_dir = %s\nalert_language = en\n"
                     "[miner.m1]\nip = 10.0.0.1\n" % d)
        out = io.StringIO()
        with redirect_stdout(out):
            run_main(["-c", ini, "--status"])
        self.assertIn("NO STATUS AVAILABLE", out.getvalue())
        self.assertNotIn("AUCUN STATUT", out.getvalue())

    def test_record_once_has_no_effect_in_dry_run(self):
        # une répétition --no-apply ne doit rien persister (sinon elle
        # pourrait avaliser une notice one-time, ex. un changement de
        # firmware vu pendant la répétition).
        self.alerter.dry_run = True
        self.alerter.record_once("tuner_version", "2.4.2")
        self.assertIsNone(self.alerter.get_once("tuner_version"))
        self.alerter.dry_run = False
        self.alerter.record_once("tuner_version", "2.4.2")
        self.assertEqual(self.alerter.get_once("tuner_version"), "2.4.2")


class TestReviewPass3(unittest.TestCase):
    """Troisième passe de revue : INI edge cases, vcurve atomique,
    validations de config manquantes."""

    def _ini(self, extra_global="", extra_miner=""):
        d = tempfile.mkdtemp()
        ini = os.path.join(d, "c.ini")
        with open(ini, "w", encoding="utf-8") as fh:
            fh.write(f"[global]\nstatus_dir = {d}\n{extra_global}"
                     f"\n[miner.m1]\nip = 10.0.0.1\n{extra_miner}")
        return ini

    def test_integer_inf_is_a_clean_french_error(self):
        # « inf » levait OverflowError hors du try : traceback du daemon.
        from bitaxe_autotune.iniconfig import load_ini_config
        with self.assertRaises(ValueError) as ctx:
            load_ini_config(self._ini("history_retention_days = inf"))
        self.assertIn("attend un nombre entier", str(ctx.exception))
        self.assertNotIn("OverflowError", str(ctx.exception))

    def test_integer_nan_is_a_clean_french_error(self):
        from bitaxe_autotune.iniconfig import load_ini_config
        with self.assertRaises(ValueError) as ctx:
            load_ini_config(self._ini("history_retention_days = nan"))
        self.assertIn("attend un nombre entier", str(ctx.exception))

    def test_float_inf_is_rejected(self):
        # inf sur une clé « f » empoisonnait les intervalles (veille
        # firmware endormie pour toujours).
        from bitaxe_autotune.iniconfig import load_ini_config
        with self.assertRaises(ValueError) as ctx:
            load_ini_config(self._ini("firmware_check_interval_s = inf"))
        self.assertIn("nombre fini", str(ctx.exception))

    def test_duplicate_alias_is_an_error(self):
        # start_coreVoltage ET start_core_voltage se surchargeaient en
        # silence ; désormais erreur française visible.
        from bitaxe_autotune.iniconfig import load_ini_config
        with self.assertRaises(ValueError) as ctx:
            load_ini_config(self._ini(
                extra_miner="start_coreVoltage = 1200\n"
                            "start_core_voltage = 1150"))
        self.assertIn("n'en gardez qu'une", str(ctx.exception))

    def test_vcurve_save_is_atomic(self):
        # un crash pendant la sauvegarde ne doit plus pouvoir corrompre
        # la courbe apprise (tmp + replace, comme partout ailleurs).
        from bitaxe_autotune.vcurve import VoltageCurve
        d = tempfile.mkdtemp()
        path = os.path.join(d, "curve.json")
        c = VoltageCurve(path, autosave=False)
        c.mac = "AA:BB:CC:DD:EE:FF"
        c.confirm(525, 1200)
        c.save()
        self.assertFalse(os.path.exists(path + ".tmp"))
        c2 = VoltageCurve(path)
        self.assertEqual(c2.mac, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(c2.volt_for(525), 1200)

    def test_negative_alert_timings_are_rejected(self):
        # repeat_alert_s négatif désactivait l'anti-spam, zombie_after_s
        # négatif déclenchait l'alerte immédiate : refusés au chargement.
        from bitaxe_autotune.config import load_config
        with self.assertRaises(ValueError):
            load_config(self._ini("alert_repeat_s = -5"))
        with self.assertRaises(ValueError):
            load_config(self._ini("zombie_after_s = -1"))
        # 0 reste légal (répéter chaque alerte, par design)
        cfg = load_config(self._ini("alert_repeat_s = 0"))
        self.assertEqual(cfg["global"]["alert"]["repeat_alert_s"], 0)


class TestConcurrencyHotfix(unittest.TestCase):
    """v2.4.2 hotfix (vu en production sur le Pi le 28/12) : les fichiers
    d'état partagés alerts_state.json / .notify_once.json sont écrits par les
    threads des DEUX mineurs. Le tmp à nom fixe faisait échouer le second
    os.replace avec ENOENT (perte d'une mise à jour d'état), et record_once
    en lecture-modification-écriture sans verrou pouvait avaler une clé.
    Au passage : l'âge du webhook dans --status affichait un nombre nu
    (« il y a 158 ») au lieu d'une durée avec son unité."""

    def test_concurrent_persist_state_is_lossless(self):
        alerter = Alerter(tempfile.mkdtemp())
        warnings = []

        class _Grab(logging.Handler):
            def emit(self, record):
                warnings.append(record.getMessage())

        grab = _Grab(level=logging.WARNING)
        logger = logging.getLogger("bitaxe_autotune.alerts")
        logger.addHandler(grab)
        try:
            def hammer():
                for _ in range(30):
                    alerter._persist_state(force=True)
            threads = [threading.Thread(target=hammer) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            logger.removeHandler(grab)
        self.assertEqual(
            [m for m in warnings if "cannot write alerts state" in m], [])
        with open(os.path.join(alerter.status_dir, "alerts_state.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertIn("webhook", state)
        self.assertIn("active", state)

    def test_concurrent_record_once_keeps_every_key(self):
        alerter = Alerter(tempfile.mkdtemp())
        barrier = threading.Barrier(8)

        def put(i):
            barrier.wait()
            alerter.record_once(f"key{i}", i)

        threads = [threading.Thread(target=put, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        with open(os.path.join(alerter.status_dir, ".notify_once.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        for i in range(8):
            self.assertEqual(state.get(f"key{i}"), i)

    def test_status_webhook_age_carries_its_unit(self):
        from bitaxe_autotune.status import format_simple_status
        payload = {"miner": "t1", "ip": "10.0.0.7", "mode": "climb",
                   "state": "running",
                   "target": {"frequency_mhz": 525, "core_voltage_mv": 1150},
                   "measured": {"hashrate_ghs": 1000.0, "chip_temp_c": 50,
                                "vr_temp_c": 60, "power_w": 10.0}}
        now = 1_000_000.0
        for age_s, expected in ((42, r"il y a 42 s"),
                                (158, r"il y a 2 min"),
                                (3720, r"il y a 1 h 02 min")):
            alerts_state = {"webhook": {"fail_streak": 0,
                                        "last_success_ts": now - age_s}}
            with mock.patch("time.time", return_value=now):
                out = format_simple_status(payload, lang="fr",
                                           alerts_state=alerts_state)
            self.assertRegex(out, expected)


# ------------------------------------------------- webhook URL log masking
# v2.4.2 external review (Claude, pass 2): the "webhook unhealthy" and
# "webhook URL invalid" ERROR lines logged the raw webhook URL, leaking
# the Telegram bot token (and chat id) into the system journal.

class TestWebhookLogMasking(unittest.TestCase):

    def setUp(self):
        self.alerter = Alerter(tempfile.mkdtemp(), min_level="INFO")
        self.token = "1234567890:AAFfakenotarealtokenXYZ"
        self.chat = "424242"
        self.url = (f"https://api.telegram.org/bot{self.token}/sendMessage"
                    f"?chat_id={self.chat}")

    def test_mask_function_hides_token_and_chat_id(self):
        from bitaxe_autotune.alerts import _mask_webhook_url
        masked = _mask_webhook_url(self.url)
        self.assertNotIn(self.token, masked)
        self.assertNotIn(self.chat, masked)
        self.assertIn("api.telegram.org", masked)   # host kept for diagnosis
        self.assertIn("bot***", masked)
        # Discord-style opaque path tokens are masked too
        d = "https://discord.com/api/webhooks/9911/verylongopaquetokenvalue"
        dm = _mask_webhook_url(d)
        self.assertNotIn("verylongopaquetokenvalue", dm)
        self.assertIn("discord.com", dm)
        # scheme-less paste error: still masked, never the raw secret
        s = _mask_webhook_url(f"api.telegram.org/bot{self.token}")
        self.assertNotIn(self.token, s)

    def test_unhealthy_log_line_masks_the_url(self):
        self.alerter.webhook_url = self.url
        with self.assertLogs("bitaxe_autotune.alerts", level="ERROR") as lg:
            for _ in range(5):                    # WEBHOOK_FAIL_STREAK_LIMIT
                self.alerter._note_webhook_result(False)
        joined = "\n".join(lg.output)
        self.assertIn("webhook unhealthy", joined)
        self.assertNotIn(self.token, joined)
        self.assertNotIn(self.chat, joined)

    def test_invalid_url_log_line_masks_the_url(self):
        self.alerter.webhook_url = f"api.telegram.org/bot{self.token}"
        with self.assertLogs("bitaxe_autotune.alerts", level="ERROR") as lg:
            self.assertTrue(self.alerter._webhook_unusable())
        joined = "\n".join(lg.output)
        self.assertIn("webhook URL invalid", joined)
        self.assertNotIn(self.token, joined)


# ------------------------------------------------ Gemini pass 2 hardening
# v2.4.2 external review (Gemini, pass 2): the error messages of
# reject_confirm_cycles / explore_volt_step_mv promised "a whole number"
# but int() silently truncated a JSON float (2.5 -> 2); global.api was
# validated once per miner instead of once; the UI catalogs had no
# parity guard.

class TestGeminiPass2Validation(unittest.TestCase):

    def test_reject_confirm_cycles_must_be_a_whole_number(self):
        from bitaxe_autotune.config import build_config
        with self.assertRaises(ValueError) as ctx:
            build_config({"miners": [{"ip": "10.0.0.1",
                                     "regulation": {
                                         "reject_confirm_cycles": 2.5}}]})
        self.assertIn("whole number", str(ctx.exception))
        # a whole float is accepted and normalized to an int
        cfg = build_config({"miners": [{"ip": "10.0.0.1",
                                        "regulation": {
                                            "reject_confirm_cycles": 4.0}}]})
        reg = cfg["miners"][0]["regulation"]
        self.assertEqual(reg["reject_confirm_cycles"], 4)
        self.assertIsInstance(reg["reject_confirm_cycles"], int)

    def test_explore_volt_step_mv_must_be_a_whole_number(self):
        from bitaxe_autotune.config import build_config
        with self.assertRaises(ValueError) as ctx:
            build_config({"miners": [{"ip": "10.0.0.1",
                                     "regulation": {
                                         "explore_volt_step_mv": 10.5}}]})
        self.assertIn("whole number", str(ctx.exception))

    def test_ui_keys_and_placeholders_match_in_both_catalogs(self):
        fmt = string.Formatter()

        def _placeholders(value):
            """Sorted placeholder names of a format string, or a dict
            mapping sub-keys to their placeholder lists (labels/causes)."""
            if isinstance(value, dict):
                return {k: _placeholders(v) for k, v in sorted(value.items())}
            return sorted({f for _, f, _, _ in fmt.parse(value) if f})

        self.assertEqual(set(messages_fr.UI), set(messages_en.UI))
        for key in messages_fr.UI:
            self.assertEqual(_placeholders(messages_fr.UI[key]),
                             _placeholders(messages_en.UI[key]),
                             f"UI.{key}: structure/placeholder mismatch")

    def test_global_api_validation_rejects_bad_retries(self):
        from bitaxe_autotune.config import build_config
        with self.assertRaises(ValueError) as ctx:
            build_config({"miners": [{"ip": "10.0.0.1"}],
                          "api": {"retries": 0}})
        self.assertIn("global.api.retries", str(ctx.exception))


# ---------------------------------------------- ChatGPT pass: state privacy
# v2.4.2 external review (ChatGPT): the alert state files stored the raw
# webhook URL (Telegram bot token + chat id) in plain text, with default
# 0644 permissions and no UMask in the systemd unit. The wizard's ask_int
# silently truncated "58.9" and crashed on "inf" (uncaught OverflowError).

class TestWebhookStatePrivacy(unittest.TestCase):

    def setUp(self):
        self.token = "1234567890:AAFfakenotarealtokenXYZ"
        self.chat = "424242"
        self.url = (f"https://api.telegram.org/bot{self.token}/sendMessage"
                    f"?chat_id={self.chat}")
        self.status_dir = tempfile.mkdtemp()
        self.alerter = Alerter(self.status_dir, webhook_url=self.url,
                               min_level="INFO")

    def _read_raw(self, name):
        with open(os.path.join(self.status_dir, name),
                  encoding="utf-8") as fh:
            return fh.read()

    def test_state_file_never_contains_the_url(self):
        # __init__ persists once at startup: the file must carry the
        # fingerprint, never the raw URL (token + chat id).
        raw = self._read_raw("alerts_state.json")
        self.assertNotIn(self.token, raw)
        self.assertNotIn(self.chat, raw)
        self.assertNotIn("api.telegram.org", raw)
        state = json.loads(raw)
        self.assertNotIn("url", state["webhook"])
        self.assertEqual(state["webhook"]["url_fp"],
                         hashlib.sha256(
                             self.url.encode()).hexdigest()[:16])

    def test_state_file_is_owner_only(self):
        mode = os.stat(os.path.join(self.status_dir,
                                   "alerts_state.json")).st_mode
        self.assertEqual(mode & 0o777, 0o600)

    def test_welcome_scrubs_legacy_url_file(self):
        # Simulate a pre-v2.4.2 welcome file: raw URL, world-readable.
        legacy = os.path.join(self.status_dir, ".webhook_welcome.json")
        with open(legacy, "w", encoding="utf-8") as fh:
            json.dump({"url": self.url, "sent": True, "ts": 1.0}, fh)
        os.chmod(legacy, 0o644)
        with mock.patch.object(self.alerter, "_send_text",
                               return_value=True) as send:
            self.alerter.maybe_send_welcome([], "2.4.2", {})
        raw = self._read_raw(".webhook_welcome.json")
        self.assertNotIn(self.token, raw)
        self.assertNotIn("api.telegram.org", raw)
        state = json.loads(raw)
        self.assertIn("url_fp", state)
        self.assertNotIn("url", state)
        self.assertEqual(os.stat(legacy).st_mode & 0o777, 0o600)
        # same webhook + already sent: no duplicate welcome after scrub
        self.assertFalse(send.called)

    def test_welcome_resends_only_when_fingerprint_changes(self):
        calls = []
        with mock.patch.object(self.alerter, "_send_text",
                               side_effect=lambda *a, **k: calls.append(a)
                               or True):
            self.alerter.maybe_send_welcome([], "2.4.2", {})
            self.alerter.maybe_send_welcome([], "2.4.2", {})   # same URL
            self.assertEqual(len(calls), 1)
            self.alerter.webhook_url = self.url.replace(self.chat, "999")
            self.alerter.maybe_send_welcome([], "2.4.2", {})   # new URL
            self.assertEqual(len(calls), 2)
        raw = self._read_raw(".webhook_welcome.json")
        self.assertNotIn(self.token, raw)

    def test_notify_once_and_startup_files_are_owner_only(self):
        self.alerter.record_once("firmware", "2.15.4")
        path = os.path.join(self.status_dir, ".notify_once.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with mock.patch.object(self.alerter, "_send_text",
                               return_value=True):
            self.alerter.send_startup([], "2.4.2", {}, force=True)
        path = os.path.join(self.status_dir, ".startup_last.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class TestWizardAskIntRegression(unittest.TestCase):
    """ask_int must reject fractions and inf/nan instead of truncating
    or crashing (int(float("inf")) raises an uncaught OverflowError)."""

    def _ask(self, inputs, lo=None, hi=None):
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=inputs), \
                contextlib.redirect_stdout(out):
            value = wizard.ask_int("value", 60, lo=lo, hi=hi)
        return value, out.getvalue()

    def test_fraction_is_rejected_not_truncated(self):
        value, out = self._ask(["58.9", "59"])
        self.assertEqual(value, 59)
        self.assertIn("whole number", out)

    def test_inf_does_not_crash(self):
        value, out = self._ask(["inf", "60"])
        self.assertEqual(value, 60)   # no OverflowError escaped ask_int

    def test_nan_is_rejected(self):
        value, out = self._ask(["nan", "60"])
        self.assertEqual(value, 60)

    def test_whole_float_is_accepted(self):
        value, out = self._ask(["58.0"])
        self.assertEqual(value, 58)
        self.assertNotIn("whole number", out)

    def test_range_still_enforced(self):
        value, out = self._ask(["99", "70"], lo=40, hi=70)
        self.assertEqual(value, 70)
        self.assertIn("between", out)


if __name__ == "__main__":
    unittest.main()
