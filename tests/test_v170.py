"""Regression tests for simple, bounded autonomous recovery (v1.7.0)."""

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.autonomy import AutonomyController
from bitaxe_autotune.config import load_config
from bitaxe_autotune.main import main
from bitaxe_autotune.status import format_simple_status
from bitaxe_autotune.tuner import MinerTuner
from bitaxe_autotune.wizard import build_entry


BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "start": {"frequency": 525, "coreVoltage": 1150},
    "tuning": {
        "sample_interval_s": 15,
        "settle_s": 0,
        "climb_interval_s": 3600,
        "hang_identical_reads": 3,
        "hang_confirm_readings": 1,
    },
    "performance": {
        "policy": "windowed",
        "window_s": 30,
        "min_samples": 3,
        "min_gain_ratio": 0.0,
    },
    "corewatch": {"enabled": False},
    "hashrate_watchdog": {"enabled": False},
}

SAFE = {"frequency": 525, "coreVoltage": 1150,
        "on_exit": False, "on_unreachable": False}
AUTONOMY = {"enabled": True, "recovery_s": 100, "max_incidents": 3,
            "incident_window_s": 3600, "retry_s": 10}


def load_raw(miner_overrides=None, global_overrides=None):
    miner = copy.deepcopy(BASE_MINER)
    miner.update(copy.deepcopy(miner_overrides or {}))
    raw = {"miners": [miner]}
    raw.update(global_overrides or {})
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(raw, fh)
        path = fh.name
    try:
        return load_config(path)
    finally:
        os.unlink(path)


def make_tuner(miner_overrides=None, no_apply=False):
    global_cfg = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "history_dir": tempfile.mkdtemp(),
        "history_enabled": False,
    }
    cfg = load_raw(miner_overrides, global_cfg)
    alerter = mock.Mock()
    alerter.status_dir = cfg["global"]["status_dir"]
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter,
                       no_apply=no_apply)
    tuner.api = mock.Mock()
    tuner.api.patch_settings.return_value = True
    tuner.api.restart.return_value = True
    tuner._save_snapshot = mock.Mock()
    return tuner


def info(frequency=525, voltage=1150, hashrate=1070, **overrides):
    payload = {
        "frequency": frequency,
        "coreVoltage": voltage,
        "hashRate_1m": hashrate,
        "temp": 50,
        "vrTemp": 55,
        "power": 16,
        "voltage": 5000,
    }
    payload.update(overrides)
    return payload


def autonomous_tuner(no_apply=False):
    return make_tuner({"safe": SAFE, "autonomy": AUTONOMY},
                      no_apply=no_apply)


def begin_candidate_incident(tuner, now=0):
    tuner.freq, tuner.volt = 850.0, 1260.0
    tuner.performance.protect("soft VR thermal margin at 81.0°C")
    return tuner._autonomy_update(info(850, 1260), False, now)


class TestAutonomyConfig(unittest.TestCase):

    def test_safe_pair_enables_autonomy_even_with_ignored_legacy_key(self):
        cfg = load_raw({"safe": SAFE})
        self.assertTrue(cfg["miners"][0]["autonomy"]["enabled"])
        legacy = load_raw({"safe": SAFE,
                           "performance": {"policy": "legacy"}})
        self.assertEqual(
            legacy["miners"][0]["performance"]["policy"], "windowed")
        self.assertTrue(legacy["miners"][0]["autonomy"]["enabled"])

    def test_no_safe_pair_enables_autonomy_by_default(self):
        cfg = load_raw()
        self.assertTrue(cfg["miners"][0]["autonomy"]["enabled"])
        explicit = load_raw({"autonomy": {"enabled": True}})
        self.assertTrue(explicit["miners"][0]["autonomy"]["enabled"])
        off = load_raw({"autonomy": {"enabled": False}})
        self.assertFalse(off["miners"][0]["autonomy"]["enabled"])

    def test_explicit_autonomy_loads_with_ignored_legacy_key(self):
        cfg = load_raw({"safe": SAFE, "autonomy": {"enabled": True},
                        "performance": {"policy": "legacy"}})
        self.assertTrue(cfg["miners"][0]["autonomy"]["enabled"])
        self.assertEqual(
            cfg["miners"][0]["performance"]["policy"], "windowed")

    def test_wizard_writes_simple_autonomy_choice(self):
        entry = build_entry(
            "10.0.0.1", {"frequency": 525, "coreVoltage": 1150},
            {"mode": "climb", "safe_frequency": 525, "safe_voltage": 1150,
             "autonomy_enabled": True, "autonomy_recovery_s": 1800})
        self.assertTrue(entry["autonomy"]["enabled"])
        self.assertEqual(entry["autonomy"]["recovery_s"], 1800)
        entry = build_entry(
            "10.0.0.1", {"frequency": 525, "coreVoltage": 1150},
            {"mode": "climb", "autonomy_enabled": True})
        self.assertTrue(entry["autonomy"]["enabled"])

    def test_invalid_autonomy_values_are_rejected(self):
        cases = [
            ({"recovery_s": 0}, "recovery_s"),
            ({"incident_window_s": -1}, "incident_window_s"),
            ({"retry_s": -1}, "retry_s"),
            ({"max_incidents": 0}, "max_incidents"),
            ({"max_incidents": 2.5}, "max_incidents"),
            ({"enabled": "yes"}, "enabled"),
        ]
        for override, message in cases:
            with self.subTest(override=override):
                with self.assertRaisesRegex(ValueError, message):
                    load_raw({"safe": SAFE, "autonomy": override})


class TestAutonomyController(unittest.TestCase):

    def test_resume_requires_continuous_stability(self):
        controller = AutonomyController(AUTONOMY)
        self.assertEqual(controller.begin_incident("VR", 0), "recovery")
        controller.mark_safe_applied(0)
        self.assertIsNone(controller.update(0, True))
        self.assertIsNone(controller.update(50, True))
        self.assertIsNone(controller.update(60, False))
        self.assertIsNone(controller.update(70, True))
        self.assertIsNone(controller.update(169, True))
        self.assertEqual(controller.update(170, True), "resume")
        self.assertEqual(controller.state, "normal")

    def test_third_incident_requires_intervention(self):
        controller = AutonomyController(AUTONOMY)
        self.assertEqual(controller.begin_incident("one", 0), "recovery")
        self.assertEqual(controller.begin_incident("two", 10), "recovery")
        self.assertEqual(controller.begin_incident("three", 20), "intervention")
        self.assertEqual(controller.update(1000, True), None)

    def test_old_incidents_expire_outside_window(self):
        controller = AutonomyController(AUTONOMY)
        controller.begin_incident("one", 0)
        controller.begin_incident("two", 10)
        self.assertEqual(controller.begin_incident("three", 4000), "recovery")
        self.assertEqual(len(controller.incidents), 1)

    def test_failed_safe_patch_uses_retry_delay(self):
        controller = AutonomyController(AUTONOMY)
        controller.begin_incident("VR", 0)
        controller.mark_safe_attempt(0)
        self.assertIsNone(controller.update(9, False))
        self.assertEqual(controller.update(10, False), "retry")
        self.assertEqual(controller.safe_attempts, 1)


class TestTunerAutonomy(unittest.TestCase):

    def test_incident_returns_to_safe_then_resumes_with_fresh_baseline(self):
        tuner = autonomous_tuner()
        begin_candidate_incident(tuner, 0)
        self.assertEqual(tuner.autonomy.state, "recovery")
        self.assertEqual((tuner.freq, tuner.volt), (525.0, 1150.0))
        self.assertTrue(tuner.performance.hold)
        self.assertIn("autonomous recovery", tuner.performance.hold_reason)
        self.assertNotIn("manual tuner restart", tuner.performance.hold_reason)
        self.assertTrue(tuner.performance.status()["automatic_recovery_pending"])
        self.assertFalse(tuner.performance.status()["manual_restart_required"])
        tuner.api.patch_settings.assert_called_once_with(1150.0, 525.0)
        tuner.performance.best_pair = (850.0, 1260.0)

        tuner._autonomy_update(info(), False, 1)
        tuner._autonomy_update(info(hashrate=None), False, 50)
        self.assertIsNone(tuner.autonomy.recovery_since)
        tuner._autonomy_update(info(), False, 60)
        tuner._autonomy_update(info(), False, 159)
        self.assertTrue(tuner.performance.hold)
        tuner._autonomy_update(info(), False, 160)
        self.assertEqual(tuner.autonomy.state, "normal")
        self.assertFalse(tuner.performance.hold)
        self.assertIsNone(tuner.performance.best_pair)
        self.assertEqual(tuner.performance.last_decision, "autonomous_resume")

    def test_safe_pair_alert_requires_intervention_without_patch_loop(self):
        tuner = autonomous_tuner()
        begin_candidate_incident(tuner, 0)
        tuner._autonomy_update(info(), True, 1)
        self.assertEqual(tuner.autonomy.state, "intervention")
        self.assertTrue(tuner.performance.hold)
        tuner._autonomy_update(info(), True, 2)
        self.assertEqual(tuner.api.patch_settings.call_count, 1)

    def test_incident_already_at_safe_pair_requires_intervention(self):
        tuner = autonomous_tuner()
        tuner.freq, tuner.volt = 525.0, 1150.0
        tuner.performance.protect("reject rate at safe pair")
        tuner._rejects_unstable = True
        tuner._autonomy_update(info(), False, 0)
        self.assertEqual(tuner.autonomy.state, "intervention")
        tuner.api.patch_settings.assert_not_called()

    def test_restore_hold_already_at_safe_pair_recovers_without_patch(self):
        tuner = autonomous_tuner()
        tuner.freq, tuner.volt = 525.0, 1150.0
        tuner.performance.protect("best pair restored; automatic tuning held")
        tuner._autonomy_update(info(), False, 0)
        self.assertEqual(tuner.autonomy.state, "recovery")
        self.assertTrue(tuner.autonomy.safe_applied)
        tuner.api.patch_settings.assert_not_called()
        tuner._autonomy_update(info(), False, 1)
        tuner._autonomy_update(info(), False, 101)
        self.assertEqual(tuner.autonomy.state, "normal")
        self.assertFalse(tuner.performance.hold)

    def test_third_incident_applies_safe_once_then_stops(self):
        tuner = autonomous_tuner()
        for now in (0, 10, 20):
            tuner.autonomy.state = "normal"
            tuner.performance.resume()
            tuner._autonomy_was_holding = False
            begin_candidate_incident(tuner, now)
        self.assertEqual(tuner.autonomy.state, "intervention")
        self.assertEqual(len(tuner.autonomy.incidents), 3)
        self.assertEqual(tuner.api.patch_settings.call_count, 3)
        tuner._autonomy_update(info(), True, 30)
        self.assertEqual(tuner.api.patch_settings.call_count, 3)

    def test_persistent_invalid_telemetry_requires_intervention(self):
        tuner = autonomous_tuner()
        begin_candidate_incident(tuner, 0)
        tuner._autonomy_update(info(vrTemp=None), False, 1)
        tuner._autonomy_update(info(vrTemp=None), False, 100)
        self.assertEqual(tuner.autonomy.state, "recovery")
        tuner._autonomy_update(info(vrTemp=None), False, 101)
        self.assertEqual(tuner.autonomy.state, "intervention")

    def test_failed_safe_patch_stops_after_bounded_attempts(self):
        tuner = autonomous_tuner()
        tuner.api.patch_settings.return_value = False
        begin_candidate_incident(tuner, 0)
        tuner._autonomy_update(info(850, 1260), False, 10)
        self.assertEqual(tuner.autonomy.state, "recovery")
        tuner._autonomy_update(info(850, 1260), False, 20)
        self.assertEqual(tuner.autonomy.state, "intervention")
        self.assertEqual(tuner.api.patch_settings.call_count, 3)

    def test_no_safe_pair_recovers_without_safe_preset(self):
        tuner = make_tuner()
        tuner.performance.protect("VR")
        tuner._autonomy_update(info(850, 1260), False, 0)
        self.assertEqual(tuner.autonomy.state, "recovery")
        self.assertTrue(tuner.performance.hold)
        # v2.1.1: without a static safe pair the fallback is derived at
        # runtime from the learned curve (lowest confirmed frequency and
        # its voltage). The curve is seeded with the start pair, so the
        # recovery applies 525 MHz / 1150 mV exactly once.
        tuner.api.patch_settings.assert_called_once_with(1150.0, 525.0)

    def test_no_apply_never_patches_during_recovery(self):
        tuner = autonomous_tuner(no_apply=True)
        begin_candidate_incident(tuner, 0)
        tuner._autonomy_update(info(), False, 1)
        tuner._autonomy_update(info(), False, 101)
        self.assertEqual(tuner.autonomy.state, "normal")
        tuner.api.patch_settings.assert_not_called()
        tuner.api.restart.assert_not_called()

    def test_status_contains_autonomy_state(self):
        tuner = autonomous_tuner()
        begin_candidate_incident(tuner, 0)
        payload = tuner._write_status(info(), None)
        self.assertEqual(payload["autonomy"]["state"], "recovery")
        self.assertTrue(payload["autonomy"]["safe_applied"])


class TestSimpleStatus(unittest.TestCase):

    def test_recovery_and_intervention_are_human_readable(self):
        payload = {
            "miner": "bitaxe-New", "state": "running",
            "target": {"frequency_mhz": 525, "core_voltage_mv": 1150},
            "measured": {"hashrate_ghs": 1070, "chip_temp_c": 50,
                         "vr_temp_c": 55, "power_w": 16},
            "performance": {"hold": True, "hold_reason": "VR"},
            "autonomy": {"state": "recovery", "enabled": True,
                         "reason": "VR margin", "recovery_remaining_s": 120},
        }
        text = format_simple_status(payload)
        self.assertIn("RÉCUPÉRATION AUTOMATIQUE", text)
        self.assertIn("525 MHz / 1150 mV", text)
        self.assertIn("2 min", text)
        payload["autonomy"]["state"] = "intervention"
        self.assertIn("INTERVENTION NÉCESSAIRE",
                      format_simple_status(payload))

    def test_main_status_is_french_and_json_remains_available(self):
        root = tempfile.mkdtemp()
        status_dir = os.path.join(root, "status")
        os.makedirs(status_dir)
        raw = {"status_dir": status_dir, "history_enabled": False,
               "miners": [BASE_MINER]}
        config_path = os.path.join(root, "config.ini")
        dump_ini_config(raw, config_path)
        payload = {"miner": "t1", "state": "stopped", "target": {},
                   "measured": {}, "performance": {},
                   "autonomy": {"state": "disabled", "enabled": False}}
        with open(os.path.join(status_dir, "t1.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(payload, fh)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["-c", config_path, "--status"]), 0)
        self.assertIn("t1 : ARRÊTÉ", output.getvalue())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["-c", config_path, "--status-json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["miner"], "t1")


if __name__ == "__main__":
    unittest.main()
