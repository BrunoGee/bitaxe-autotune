"""v2.4.6 — tests permanents issus de l'audit de conformité du 31/12/2026.

Couvre les critères de ré-audit de l'arbitrage (ARBITRAGE-V245-C01-C02-ISSUE3-
2026-12-31.md, section 11) et le contrat M-01 acté par hivan le 31/12 :

- B-01 : séquences puissance et rail rejouées via le VRAI run(), le VRAI
  _check_safety() et le VRAI _backoff_freq() ; la télémétrie suit les PATCH
  réussis. Aucun PATCH ascendant ne doit annuler un recul, et un dépassement
  persistant doit produire les reculs prévus après settle_s.
- B-02 : aucun marqueur factice ni caractère de contrôle dans les journaux,
  y compris InvalidURL (urlopen réel, socket bloqué), URLError, HTTPError et
  corps tronqué, sur les vrais points d'entrée _send_text() et alert().
  Les sites webhook journalisent le type d'erreur et l'URL masquée, jamais
  le message d'exception.
- M6/M7 : une paire invalide dans la boucle ne produit aucun PATCH et laisse
  la base non initialisée (propriétés qui tuent les mutants M6/M7).
- M-01 (contrat acté) : adoption SANS écriture en climb/thermal même en zone
  thermique non nominale, bornée aux limites dures ; refus hors limites.
  Les protections restent actives pendant l'initialisation (un recul
  protecteur peut donc PATCHer ; il ne doit jamais être annulé).
- D-01 : l'état « initializing » ne s'affiche jamais « OK ».
- Issue #3 alertes #2-#6 : hostname analysé (pas netloc), Telegram exact,
  Discord exact ou *.discord.com, suffixes trompeurs et userinfo en générique.

Isolation déclarée dans les tests de boucle : sous-système ventilateur et
écritures fichiers (status/snapshot) simulés ; boucle, protections, réessai
et points d'entrée réels. Aucun réseau réel : socket.create_connection bloqué
ou urlopen simulé.
"""

import http.client
import json
import logging
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

from bitaxe_autotune.alerts import Alerter, _mask_webhook_url
from bitaxe_autotune.status import format_simple_status
from bitaxe_autotune.wizard import probe_webhook
from test_v244 import make_tuner, readings

MARKER_PATH = "DUMMY_PATH_TOKEN"
MARKER_QUERY = "DUMMY_QUERY_TOKEN"
BAD_URL = ("https://discord.com/api/webhooks/" + MARKER_PATH + "\nCTRLCHAR"
           "?wait=true&token=" + MARKER_QUERY + "\nCTRLQ")
CONFIG_START = 525.0


def loop_tuner(mode="hold"):
    """Tuner de test avec seule isolation ventilateur + écritures fichiers."""
    t = make_tuner({"mode": mode,
                    "tuning": {"sample_interval_s": 0.001, "settle_s": 90,
                               "hang_identical_reads": 3}})
    t._fan_startup_config = mock.Mock()
    t._fan_evaluate = mock.Mock()
    t._fan_flush = mock.Mock()
    t._fan_pop_pending = mock.Mock(return_value=None)
    t._write_status = mock.Mock()
    t._save_snapshot = mock.Mock()
    return t


class LoopHarness:
    """Pilote le vrai _run() avec horloge factice (+15 s/lecture) et
    télémétrie qui suit les PATCH réussis. Lecture 1 = démarrage hors ligne.
    `script(n, card)` retourne les overrides de télémétrie par lecture."""

    def __init__(self, tuner, script, card=(525.0, 1150.0), halt_at=14):
        self.t = tuner
        self.script = script
        self.clock = {"now": 1000.0}
        self.calls = {"n": 0}
        self.patches = []             # (lecture, mV, MHz)
        self.card = {"freq": float(card[0]), "volt": float(card[1])}
        self.halt_at = halt_at

    def get_info(self):
        self.calls["n"] += 1
        self.clock["now"] += 15.0
        n = self.calls["n"]
        if n == 1:
            return None               # démarrage hors ligne
        if n >= self.halt_at:
            self.t._halt.set()
        r = readings(frequency=self.card["freq"],
                     coreVoltage=self.card["volt"],
                     hashRate=1600 + (n % 7),
                     uptimeSeconds=1000 + 15 * n)
        r.update(self.script(n, self.card))
        return r

    def patch_settings(self, volt, freq, extra=None):
        self.patches.append((self.calls["n"], volt, freq))
        self.card["freq"] = float(freq)   # la télémétrie suit les PATCH
        self.card["volt"] = float(volt)
        return True

    def run(self):
        self.t.api.get_info.side_effect = self.get_info
        self.t.api.patch_settings.side_effect = self.patch_settings
        with mock.patch("time.monotonic", lambda: self.clock["now"]):
            self.t._run()
        return self.patches


def assert_no_ascent(testcase, harness):
    """Invariants B-01 : jamais de PATCH au-dessus du couple que la carte
    rapporte, et aucun PATCH ascendant après le premier recul."""
    card = harness.card  # état final ; on rejoue l'historique depuis le début
    # reconstruire l'historique carte : initiale puis chaque PATCH
    # (le harnais ne conserve que l'état final ; on vérifie via les PATCH)
    freqs = [f for (_, _, f) in harness.patches]
    if not freqs:
        return
    first_backoff = next((i for i, f in enumerate(freqs)
                         if f < CONFIG_START), None)
    if first_backoff is None:
        return
    level = freqs[first_backoff]
    for f in freqs[first_backoff:]:
        testcase.assertLessEqual(f, level,
                                 "le réessai a annulé un recul (B-01)")


def power_script(n, card):
    """Séquence puissance de l'arbitrage : 41 W, 37 W, puis 41 W persistant."""
    return {"power": 41 if (n == 2 or n >= 4) else 37, "voltage": 5000}


def rail_script(n, card):
    """Séquence rail de l'arbitrage : 4,7 V, 5,0 V, puis 4,7 V persistant."""
    return {"power": 15,
            "voltage": 4700 if (n == 2 or n >= 4) else 5000}


def hot_script(n, card):
    """Zone thermique non nominale persistante (63 °C, zone freeze)."""
    return {"temp": 63, "vrTemp": 50, "power": 15, "voltage": 5000}


def overtemp_script(n, card):
    return {"temp": 90, "vrTemp": 50, "power": 15, "voltage": 5000}


class TestB01ProtectiveBackoffNeverCancelled(unittest.TestCase):
    """B-01 : aucun PATCH ascendant après un recul ; cascade après settle_s."""

    def _run_sequence(self, script):
        t = loop_tuner("hold")
        h = LoopHarness(t, script)
        patches = h.run()
        return t, h, patches

    def _assert_invariants(self, h, patches):
        freqs = [f for (_, _, f) in patches]
        self.assertTrue(freqs, "au moins un PATCH attendu")
        # 1) aucun PATCH ascendant après le premier recul sous la cible
        first_backoff = next(i for i, f in enumerate(freqs)
                             if f < CONFIG_START)
        level = freqs[first_backoff]
        for f in freqs[first_backoff:]:
            self.assertLessEqual(f, level,
                                 "le réessai hold a annulé un recul (B-01)")
        # 2) jamais de PATCH au-dessus du couple que la carte rapporte :
        # la télémétrie suit les PATCH, donc chaque PATCH doit être <=
        # au dernier couple appliqué (ou à la paire initiale 525).
        card = CONFIG_START
        for (_, _, f) in patches:
            self.assertLessEqual(f, card,
                                 "PATCH au-dessus du couple rapporté")
            card = f
        # 3) le dépassement persistant produit la cascade après settle_s :
        # recul à ~L2, puis ~L8 et ~L14 (90 s = 6 lectures de 15 s)
        self.assertLessEqual(freqs[-1], 450.0)
        strict_drops = sum(1 for a, b in zip(freqs, freqs[1:]) if b < a)
        self.assertGreaterEqual(strict_drops, 2)

    def test_power_sequence_no_ascent_and_cascade(self):
        t, h, patches = self._run_sequence(power_script)
        self._assert_invariants(h, patches)
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertIn("overpower", codes)

    def test_rail_sequence_no_ascent_and_cascade(self):
        t, h, patches = self._run_sequence(rail_script)
        self._assert_invariants(h, patches)
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertIn("input_voltage", codes)


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


class TestB02NoSecretInLogs(unittest.TestCase):
    """B-02 : marqueurs factices et caractères de contrôle absents des logs."""

    def _capture(self):
        handler = LogCapture()
        root = logging.getLogger()
        root.setLevel(logging.DEBUG)
        root.addHandler(handler)
        for name in ("bitaxe_autotune.alerts", "bitaxe_autotune.wizard"):
            lg = logging.getLogger(name)
            lg.addHandler(handler)
            lg.setLevel(logging.DEBUG)
        return handler, root

    def _assert_clean(self, handler):
        for record in handler.records:
            self.assertNotIn(MARKER_PATH, record)
            self.assertNotIn(MARKER_QUERY, record)
            for ch in record:
                self.assertFalse(ord(ch) < 32 and ch != "\t",
                                 "caractère de contrôle dans le journal")

    def _run_vector(self, entry, exc=None, real_urlopen=False):
        alerter = Alerter(tempfile.mkdtemp(), webhook_url=BAD_URL,
                          repeat_alert_s=0, min_level="INFO")
        handler, root = self._capture()
        try:
            with mock.patch.object(socket, "create_connection",
                                   side_effect=RuntimeError("NETWORK BLOCKED")):
                if real_urlopen:
                    entry(alerter)
                else:
                    with mock.patch.object(urllib.request, "urlopen",
                                           side_effect=exc):
                        entry(alerter)
        finally:
            root.removeHandler(handler)
        self._assert_clean(handler)

    def test_mask_webhook_url_sanitizes_control_chars(self):
        masked = _mask_webhook_url(BAD_URL)
        self.assertNotIn(MARKER_PATH, masked)
        self.assertNotIn(MARKER_QUERY, masked)
        for ch in masked:
            self.assertFalse(ord(ch) < 32 and ch != "\t")

    def test_send_text_and_alert_invalid_url_real(self):
        # urlopen RÉEL : InvalidURL est levée avant toute connexion
        for entry in (lambda a: a._send_text("texte", "code_test"),
                      lambda a: a.alert("t1", "code_test", "message",
                                        level="ERROR")):
            self._run_vector(entry, real_urlopen=True)

    def test_send_text_and_alert_simulated_vectors(self):
        vectors = [
            http.client.InvalidURL(
                "URL can't contain control characters. '/api/webhooks/"
                + MARKER_PATH + "\nCTRLCHAR?token=" + MARKER_QUERY + "'"),
            urllib.error.URLError("<urlopen error: " + BAD_URL + ">"),
            # pire cas : le marqueur dans la phrase de raison HTTP, hors
            # toute forme URL — le message d'exception n'est jamais journalisé
            urllib.error.HTTPError(BAD_URL, 403,
                                   "Forbidden " + MARKER_PATH, {}, None),
            http.client.IncompleteRead(b"partiel " + MARKER_PATH.encode()),
        ]
        for exc in vectors:
            for entry in (lambda a: a._send_text("texte", "code_test"),
                          lambda a: a.alert("t1", "code_test", "message",
                                            level="ERROR")):
                with self.subTest(exc=type(exc).__name__):
                    self._run_vector(entry, exc=exc)

    def test_wizard_error_reason_is_masked(self):
        def raising(req, timeout=10):
            raise ValueError("URL invalide : " + BAD_URL)
        with mock.patch.object(urllib.request, "urlopen", raising):
            ok, reason = probe_webhook(BAD_URL)
        self.assertFalse(ok)
        self.assertNotIn(MARKER_PATH, reason)
        self.assertNotIn(MARKER_QUERY, reason)
        for ch in reason:
            self.assertFalse(ord(ch) < 32 and ch != "\t")


class TestM6M7InvalidPairInLoop(unittest.TestCase):
    """M6/M7 : paire invalide dans la boucle => aucun PATCH, base en attente."""

    def _run_invalid(self, freq, volt):
        t = loop_tuner("hold")

        def script(n, card):
            return {"frequency": freq, "coreVoltage": volt, "temp": 50,
                    "power": 15, "voltage": 5000}

        h = LoopHarness(t, script, halt_at=5)
        patches = h.run()
        return t, patches

    def test_none_pair_never_patches(self):
        t, patches = self._run_invalid(None, None)
        self.assertEqual(patches, [])
        self.assertFalse(t._base_initialized)

    def test_zero_pair_never_patches(self):
        t, patches = self._run_invalid(0, 0)
        self.assertEqual(patches, [])
        self.assertFalse(t._base_initialized)


class TestM01BoundedWriteFreeAdoption(unittest.TestCase):
    """Contrat M-01 acté le 31/12 : adoption sans écriture bornée aux limites
    dures, autorisée même en zone thermique non nominale (climb/thermal).
    Les protections restent actives pendant l'initialisation."""

    def test_climb_hot_zone_adopts_within_hard_limits_without_patch(self):
        t = loop_tuner("climb")
        h = LoopHarness(t, hot_script, card=(800.0, 1150.0), halt_at=6)
        patches = h.run()
        self.assertEqual(patches, [], "l'adoption sans écriture ne patche pas")
        self.assertTrue(t._base_initialized)
        self.assertEqual((t.freq, t.volt), (800.0, 1150.0))
        self.assertEqual(t._asic_zone, "freeze")  # zone non nominale réelle

    def test_thermal_hot_zone_adopts_reported_pair_without_ascent(self):
        # En thermal, la régulation peut PATCHer un recul pendant
        # l'initialisation (protection active) : ce recul est légitime ;
        # l'adoption sans écriture aligne ensuite la cible sur le couple
        # rapporté, sans jamais remonter au-dessus.
        t = loop_tuner("thermal")
        h = LoopHarness(t, hot_script, card=(800.0, 1150.0), halt_at=8)
        patches = h.run()
        assert_no_ascent(self, h)
        card = 800.0
        for (_, _, f) in patches:
            self.assertLessEqual(f, card, "PATCH au-dessus du couple réel")
            card = f
        self.assertTrue(t._base_initialized)
        # la cible interne est alignée sur le couple que la carte rapporte
        self.assertEqual((t.freq, t.volt),
                         (h.card["freq"], h.card["volt"]))

    def test_above_hard_limits_is_not_adopted(self):
        # 1000 MHz / 1400 mV au-dessus des limites dures par défaut
        # (900 MHz / 1300 mV) : garde-fou D-02, reste en attente sans PATCH.
        t = loop_tuner("climb")
        h = LoopHarness(t, hot_script, card=(1000.0, 1400.0), halt_at=6)
        patches = h.run()
        self.assertEqual(patches, [])
        self.assertFalse(t._base_initialized)
        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))

    def test_nominal_zone_above_hard_limits_is_not_adopted(self):
        # Garde-fou D-02 aussi en zone nominale : avant v2.4.6, un couple
        # externe au-dessus des limites dures était adopté sans alerte
        # (D-02 « plausible non résolu » dans l'arbitrage).
        t = loop_tuner("climb")
        h = LoopHarness(t, lambda n, card: {"temp": 50, "vrTemp": 50,
                                           "power": 15, "voltage": 5000},
                        card=(1000.0, 1400.0), halt_at=6)
        patches = h.run()
        self.assertEqual(patches, [])
        self.assertFalse(t._base_initialized)
        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))

    def test_hold_mode_hot_zone_never_retries_baseline_patch(self):
        # A-02 préservé : en hold sous overtemp, seul le recul protecteur
        # patche ; le PATCH de baseline hold (cible config 525) n'est jamais
        # retenté pendant le verrou, et rien ne remonte après le recul.
        t = loop_tuner("hold")
        h = LoopHarness(t, overtemp_script, card=(525.0, 1150.0), halt_at=6)
        patches = h.run()
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertIn("overtemp", codes)
        self.assertTrue(patches, "le recul protecteur overtemp doit PATCHer")
        for (_, _, f) in patches:
            self.assertLessEqual(f, 500.0,
                                 "aucun PATCH au-dessus du niveau de recul")
            self.assertNotEqual(f, CONFIG_START,
                                "le PATCH de baseline hold ne doit pas être "
                                "retenté pendant le verrou")
        self.assertFalse(t._base_initialized)


class TestD01InitializingStatus(unittest.TestCase):
    """D-01 : l'état « initializing » ne s'affiche jamais « OK »."""

    def _payload(self):
        return {"miner": "t1", "state": "initializing",
                "target": {"frequency_mhz": 525, "core_voltage_mv": 1150},
                "autonomy": {"state": "disabled"}, "performance": {}}

    def test_fr_label(self):
        first = format_simple_status(self._payload(), lang="fr").splitlines()[0]
        self.assertIn("INITIALISATION", first)
        self.assertNotEqual(first, "t1 : OK")

    def test_en_label(self):
        first = format_simple_status(self._payload(), lang="en").splitlines()[0]
        self.assertIn("INITIALIZATION", first)
        self.assertNotEqual(first, "t1 : OK")


class TestHostClassificationIssue3(unittest.TestCase):
    """Issue #3 alertes #2-#6 : hostname analysé, comparaisons exactes,
    sous-domaines Discord explicitement autorisés."""

    CASES = [
        # (nom, url, forme attendue du corps)
        ("telegram_exact",
         "https://api.telegram.org/botDUMMY/sendMessage?chat_id=42", "telegram"),
        ("telegram_port",
         "https://api.telegram.org:443/botDUMMY/sendMessage?chat_id=42",
         "telegram"),
        ("telegram_scheme_http",
         "http://api.telegram.org/botDUMMY/sendMessage?chat_id=42", "telegram"),
        ("telegram_suffixe_trompeur",
         "https://api.telegram.org.evil.example/botDUMMY/sendMessage?chat_id=42",
         "generique"),
        ("telegram_userinfo",
         "https://api.telegram.org@evil.example/botDUMMY/sendMessage?chat_id=42",
         "generique"),
        ("discord_exact", "https://discord.com/api/webhooks/DUMMY", "discord"),
        ("discordapp_exact",
         "https://discordapp.com/api/webhooks/DUMMY", "discord"),
        ("discord_sous_domaine",
         "https://sub.discord.com/api/webhooks/DUMMY", "discord"),
        ("discord_suffixe_trompeur",
         "https://discord.com.evil.example/api/webhooks/DUMMY", "generique"),
        ("notdiscord", "https://notdiscord.com/api/webhooks/DUMMY", "generique"),
    ]

    @staticmethod
    def _shape(payload):
        if "chat_id" in payload:
            return "telegram"
        if "content" in payload:
            return "discord"
        return "generique"

    def test_alerter_deliver_target_and_body(self):
        captured = []

        def fake_urlopen(req, timeout=10):
            captured.append((req.full_url, json.loads(req.data.decode())))
            return mock.Mock()

        for name, url, expected in self.CASES:
            with self.subTest(cas=name):
                alerter = Alerter(tempfile.mkdtemp(), webhook_url=url,
                                  min_level="INFO")
                captured.clear()
                with mock.patch.object(urllib.request, "urlopen",
                                       fake_urlopen):
                    alerter._deliver("t1", "code_test", "texte", "WARN",
                                     None, raw_message="message")
                self.assertEqual(len(captured), 1)
                target, payload = captured[0]
                self.assertEqual(self._shape(payload), expected)
                if expected == "telegram":
                    self.assertNotIn("?", target,
                                     "la query (chat_id) doit être retirée "
                                     "de la cible Telegram")

    def test_wizard_probe_webhook(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        captured = []

        def fake_urlopen(req, timeout=10):
            captured.append((req.full_url, json.loads(req.data.decode())))
            return FakeResp()

        for name, url, expected in self.CASES:
            with self.subTest(cas=name):
                captured.clear()
                with mock.patch.object(urllib.request, "urlopen",
                                       fake_urlopen):
                    ok, reason = probe_webhook(url)
                self.assertTrue(ok, reason)
                self.assertEqual(len(captured), 1)
                _, payload = captured[0]
                self.assertEqual(self._shape(payload), expected)


if __name__ == "__main__":
    unittest.main()
