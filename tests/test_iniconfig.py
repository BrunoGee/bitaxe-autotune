"""v2.0 INI configuration loader: parsing, typing and French errors."""

import os
import tempfile
import unittest

from bitaxe_autotune.config import load_config
from bitaxe_autotune.iniconfig import load_ini_config

EXAMPLE = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "config.example.ini")

MINIMAL = """
[miner.t1]
ip = 10.0.0.1
"""


def write_ini(content):
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False,
                                      encoding="utf-8") as fh:
        fh.write(content)
        path = fh.name
    try:
        return load_ini_config(path)
    finally:
        os.unlink(path)


class TestExampleIniLoads(unittest.TestCase):

    def test_shipped_example_loads_with_both_miners(self):
        cfg = load_ini_config(EXAMPLE)
        miners = cfg["miners"]
        self.assertEqual(len(miners), 2)
        self.assertEqual(miners[0]["name"], "bitaxe-Old")
        self.assertEqual(miners[0]["ip"], "192.168.1.20")
        self.assertEqual(miners[1]["name"], "bitaxe-New")
        self.assertEqual(miners[1]["ip"], "192.168.1.21")

    def test_example_start_pairs_are_the_validated_ones(self):
        cfg = load_ini_config(EXAMPLE)
        self.assertEqual(cfg["miners"][0]["start"],
                         {"frequency": 900, "coreVoltage": 1210})
        self.assertEqual(cfg["miners"][1]["start"],
                         {"frequency": 850, "coreVoltage": 1280})

    def test_example_sets_regulation_zones(self):
        cfg = load_ini_config(EXAMPLE)
        reg = cfg["miners"][0]["regulation"]
        self.assertEqual(reg["vr_freeze"], 82)
        self.assertEqual(reg["resume_stability_s"], 90)
        self.assertEqual(reg["refine_freq_step"], 10)
        self.assertEqual(reg["conform_min_ratio"], 0.98)
        # v2.4 keys shipped in the example (hivan's real values)
        self.assertEqual(reg["vr_unfreeze"], 80)
        self.assertEqual(reg["fan_return_ratio"], 0.85)
        self.assertEqual(reg["fan_min_dwell_s"], 300)
        self.assertEqual(reg["rail_cooldown_s"], 3600)
        self.assertEqual(reg["reject_confirm_cycles"], 3)
        self.assertEqual(reg["probe_reject_cooldown_s"], 3600)
        self.assertEqual(reg["performance_alert_repeat_s"], 3600)
        self.assertEqual(reg["performance_alert_worsen_pts"], 3)
        self.assertTrue(reg["explore_voltage_at_cap"])
        self.assertEqual(reg["explore_voltage_gate_v"], 4.90)
        self.assertEqual(reg["explore_volt_step_mv"], 10)

    def test_example_has_no_warnings(self):
        cfg = load_ini_config(EXAMPLE)
        self.assertEqual(cfg["warnings"], [])


class TestDefaultsAndTyping(unittest.TestCase):

    def test_minimal_ini_uses_defaults_everywhere(self):
        cfg = write_ini(MINIMAL)
        miner = cfg["miners"][0]
        self.assertEqual(miner["name"], "t1")
        self.assertEqual(miner["mode"], "climb")
        self.assertEqual(miner["start"], {"frequency": 525,
                                          "coreVoltage": 1150})
        self.assertEqual(miner["limits"]["max_frequency"], 900)
        self.assertEqual(miner["regulation"]["vr_freeze"], 82)
        self.assertIsNone(cfg["global"]["alert"]["webhook_url"])

    def test_boolean_accepts_oui_non(self):
        cfg = write_ini("""
[global]
history_enabled = oui
restore_on_start = non

[miner.t1]
ip = 10.0.0.1

[miner.t1.corewatch]
enabled = oui
""")
        self.assertTrue(cfg["global"]["history_enabled"])
        self.assertFalse(cfg["global"]["restore_on_start"])
        self.assertTrue(cfg["miners"][0]["corewatch"]["enabled"])

    def test_null_restores_undefined_and_numbers_coerce(self):
        cfg = write_ini("""
[miner.t1]
ip = 10.0.0.1

[miner.t1.safe]
frequency = 525
coreVoltage = 1150
on_exit = false

[miner.t1.efficiency]
max_j_per_th = null
""")
        safe = cfg["miners"][0]["safe"]
        self.assertEqual(safe["frequency"], 525)
        self.assertEqual(safe["coreVoltage"], 1150)
        self.assertIsNone(cfg["miners"][0]["efficiency"]["max_j_per_th"])

    def test_keys_are_case_insensitive(self):
        cfg = write_ini("""
[miner.t1]
IP = 10.0.0.1
START_FREQUENCY = 600
START_COREVOLTAGE = 1180
""")
        self.assertEqual(cfg["miners"][0]["start"],
                         {"frequency": 600, "coreVoltage": 1180})

    def test_inline_comments_are_stripped(self):
        cfg = write_ini("""
[miner.t1]
ip = 10.0.0.1  ; adresse du Bitaxe

[miner.t1.limits]
max_frequency = 875  # plafond abaissé
""")
        self.assertEqual(cfg["miners"][0]["limits"]["max_frequency"], 875)

    def test_global_mappings_reach_nested_settings(self):
        cfg = write_ini("""
[global]
webhook_url = https://example/hook
alert_repeat_s = 1800
api_timeout_s = 12.5
api_retries = 2
envelope_max_frequency = 875
envelope_max_vr_temp = 84

[miner.t1]
ip = 10.0.0.1
""")
        alert = cfg["global"]["alert"]
        self.assertEqual(alert["webhook_url"], "https://example/hook")
        self.assertEqual(alert["repeat_alert_s"], 1800)
        self.assertEqual(cfg["global"]["api"]["timeout_s"], 12.5)
        self.assertEqual(cfg["global"]["api"]["retries"], 2)
        envelope = cfg["global"]["hard_envelope"]
        self.assertEqual(envelope["max_frequency"], 875)
        self.assertEqual(envelope["max_vr_temp"], 84)

    def test_watchdog_subsection_maps_to_hashrate_watchdog(self):
        cfg = write_ini("""
[miner.t1]
ip = 10.0.0.1

[miner.t1.watchdog]
low_ratio = 0.75
""")
        self.assertEqual(cfg["miners"][0]["hashrate_watchdog"]["low_ratio"],
                         0.75)


class TestFrenchErrors(unittest.TestCase):

    def assert_error_contains(self, content, *fragments):
        with self.assertRaises(ValueError) as ctx:
            write_ini(content)
        message = str(ctx.exception)
        for fragment in fragments:
            self.assertIn(fragment, message)

    def test_unknown_global_key(self):
        self.assert_error_contains(
            "[global]\nfoo = 1\n\n[miner.t1]\nip = 10.0.0.1\n",
            "[global]", "foo", "clé inconnue")

    def test_unknown_miner_key(self):
        self.assert_error_contains(
            "[miner.t1]\nip = 10.0.0.1\nfoo = 1\n",
            "[miner.t1]", "foo", "clé inconnue")

    def test_unknown_subsection(self):
        self.assert_error_contains(
            "[miner.t1]\nip = 10.0.0.1\n\n[miner.t1.bogus]\nfoo = 1\n",
            "sous-section inconnue", "bogus")

    def test_missing_ip(self):
        self.assert_error_contains(
            "[miner.t1]\nmode = climb\n",
            "ip", "obligatoire")

    def test_subsection_before_miner_section(self):
        self.assert_error_contains(
            "[miner.t1.limits]\nmax_frequency = 800\n",
            "doit être défini", "miner.t1")

    def test_duplicate_miner(self):
        self.assert_error_contains(
            "[miner.t1]\nip = 10.0.0.1\n\n[miner.t1]\nip = 10.0.0.2\n",
            "plusieurs fois")

    def test_bad_integer(self):
        self.assert_error_contains(
            "[miner.t1]\nip = 10.0.0.1\nstart_frequency = abc\n",
            "start_frequency", "nombre entier", "abc")

    def test_bad_boolean(self):
        self.assert_error_contains(
            "[global]\nhistory_enabled = peutetre\n\n[miner.t1]\nip = 10.0.0.1\n",
            "history_enabled", "true ou false", "peutetre")

    def test_non_nullable_key_rejects_null(self):
        self.assert_error_contains(
            "[miner.t1]\nip = 10.0.0.1\n\n[miner.t1.limits]\nmax_frequency = null\n",
            "max_frequency", "null")

    def test_unknown_top_level_section(self):
        self.assert_error_contains(
            "[miner.t1]\nip = 10.0.0.1\n\n[other]\nfoo = 1\n",
            "section INI inconnue", "other")

    def test_no_miners_at_all(self):
        self.assert_error_contains("[global]\nlog_level = INFO\n",
                                   "au moins un mineur")

    def test_explicit_vr_freeze_above_max_vr_temp_is_rejected(self):
        self.assert_error_contains(
            "[miner.t1]\nip = 10.0.0.1\n\n"
            "[miner.t1.limits]\nmax_vr_temp = 80\n\n"
            "[miner.t1.regulation]\nvr_freeze = 82\n",
            "vr_freeze", "max_vr_temp")

    def test_implicit_vr_freeze_is_clamped_with_warning(self):
        cfg = write_ini("""
[miner.t1]
ip = 10.0.0.1

[miner.t1.limits]
max_vr_temp = 80
""")
        self.assertEqual(cfg["miners"][0]["regulation"]["vr_freeze"], 79.0)
        self.assertTrue(any("vr_freeze" in w for w in cfg["warnings"]))

    def test_missing_file(self):
        with self.assertRaises(ValueError) as ctx:
            load_ini_config("/nonexistent/config.ini")
        self.assertIn("introuvable", str(ctx.exception))


class TestLoadConfigDispatch(unittest.TestCase):

    def test_load_config_routes_ini_files(self):
        cfg = load_config(EXAMPLE)
        self.assertEqual(len(cfg["miners"]), 2)
        self.assertEqual(cfg["miners"][0]["ip"], "192.168.1.20")


if __name__ == "__main__":
    unittest.main()
