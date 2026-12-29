"""Tests for the v1.4.1 validated envelope and input-rail safety."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import build_config, load_config
from bitaxe_autotune.envelope import pair_violation
from bitaxe_autotune.tuner import MinerTuner


BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "tuning": {"sample_interval_s": 15, "hang_identical_reads": 3,
               "settle_s": 90},
    "corewatch": {"enabled": False},
}


def old_validated():
    """Generic envelope example: 900/1210 is outside, 875/1210 inside."""
    return {
        "validated": {"max_frequency": 875,
                      "min_core_voltage": 1150,
                      "max_core_voltage": 1210},
        "safe": {"frequency": 525, "coreVoltage": 1150},
    }


def load_raw(miner_overrides=None, global_overrides=None):
    raw = {"miners": [dict(BASE_MINER, **(miner_overrides or {}))]}
    raw.update(global_overrides or {})
    if any("validated" in m for m in raw["miners"]):
        # « validated » n'est pas encore exprimable en INI (sous-section
        # [miner.X.validated] prévue en v2.6.0) : ces tests valident le
        # daemon via build_config, sans round-trip fichier.
        return build_config(raw)
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(raw, fh)
        path = fh.name
    try:
        return load_config(path)
    finally:
        os.unlink(path)


def make_tuner(miner_overrides=None, no_apply=False, global_overrides=None):
    global_cfg = {"status_dir": tempfile.mkdtemp(),
                  "snapshot_dir": tempfile.mkdtemp()}
    global_cfg.update(global_overrides or {})
    cfg = load_raw(miner_overrides, global_cfg)
    alerter = Alerter(cfg["global"]["status_dir"], dry_run=no_apply)
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter,
                       no_apply=no_apply)
    tuner.api = mock.Mock()
    tuner.api.patch_settings.return_value = True
    tuner.api.restart.return_value = True
    return tuner


def readings(**overrides):
    values = {"temp": 50, "vrTemp": 50, "power": 10, "voltage": 5000,
              "frequency": 800, "coreVoltage": 1150, "hashRate": 2000}
    values.update(overrides)
    return values


class TestValidatedConfig(unittest.TestCase):

    def test_validated_envelope_inherits_hard_bounds(self):
        cfg = load_raw(old_validated())
        validated = cfg["miners"][0]["validated"]
        self.assertEqual(validated["min_frequency"], 400)
        self.assertEqual(validated["max_frequency"], 875)
        self.assertEqual(validated["min_core_voltage"], 1150)
        self.assertEqual(validated["max_core_voltage"], 1210)

    def test_validated_envelope_requires_safe_pair(self):
        with self.assertRaisesRegex(ValueError, "requires safe.frequency"):
            load_raw({"validated": {"max_frequency": 875}})

    def test_safe_pair_must_be_inside_validated(self):
        overrides = old_validated()
        overrides["safe"]["frequency"] = 900
        with self.assertRaisesRegex(ValueError, "safe pair is outside"):
            load_raw(overrides)

    def test_start_must_be_inside_validated(self):
        overrides = old_validated()
        overrides["start"] = {"frequency": 900, "coreVoltage": 1210}
        with self.assertRaisesRegex(ValueError, "start is outside"):
            load_raw(overrides)

    def test_validated_bounds_must_stay_inside_hard_limits(self):
        overrides = old_validated()
        overrides["validated"]["max_frequency"] = 1000
        with self.assertRaisesRegex(ValueError, "inside the hard limits"):
            load_raw(overrides)

    def test_fixed_validated_voltage_is_allowed(self):
        overrides = old_validated()
        overrides["validated"]["min_core_voltage"] = 1150
        overrides["validated"]["max_core_voltage"] = 1150
        cfg = load_raw(overrides)
        self.assertEqual(cfg["miners"][0]["validated"]["max_core_voltage"],
                         1150)

    def test_negative_input_margin_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "input_margin_v"):
            load_raw({"limits": {"input_margin_v": -0.1}})


class TestValidatedBehaviour(unittest.TestCase):

    def test_pair_violation_is_generic(self):
        validated = load_raw(old_validated())["miners"][0]["validated"]
        self.assertIsNone(pair_violation(875, 1210, validated))
        self.assertIn("above validated maximum",
                      pair_violation(900, 1210, validated))
        self.assertIn("below validated minimum",
                      pair_violation(800, 1100, validated))
        self.assertIn("above validated maximum",
                      pair_violation(875, 1220, validated))

    def test_startup_rejects_external_900_1210(self):
        t = make_tuner(old_validated())
        t.alerter = mock.Mock()
        t._initialize_base({"frequency": 900, "coreVoltage": 1210})
        t.api.patch_settings.assert_called_once_with(1150, 525)
        self.assertEqual((t.freq, t.volt), (525, 1150))
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("validated_range", codes)

    def test_legacy_startup_still_adopts_without_validated(self):
        t = make_tuner()
        t._initialize_base({"frequency": 900, "coreVoltage": 1210})
        self.assertEqual((t.freq, t.volt), (900, 1210))
        t.api.patch_settings.assert_not_called()

    def test_external_bad_pair_is_corrected_repeatedly(self):
        t = make_tuner(old_validated())
        t.alerter = mock.Mock()
        info = {"frequency": 900, "coreVoltage": 1210}
        self.assertTrue(t._check_validated(info))
        self.assertTrue(t._check_validated(info))
        self.assertEqual(t.api.patch_settings.call_count, 2)
        t.api.patch_settings.assert_called_with(1150, 525)

    def test_pair_inside_envelope_is_not_fought(self):
        t = make_tuner(old_validated())
        t.freq, t.volt = 800, 1190
        self.assertFalse(t._check_validated(
            {"frequency": 875, "coreVoltage": 1210}))
        self.assertEqual((t.freq, t.volt), (800, 1190))
        t.api.patch_settings.assert_not_called()

    def test_external_pair_inside_envelope_becomes_baseline_after_dwell(self):
        t = make_tuner(old_validated())
        t.freq, t.volt = 800, 1150
        t._last_climb = time.monotonic() - 10**6
        t._sync_validated_pair({"frequency": 875, "coreVoltage": 1210})
        self.assertEqual((t.freq, t.volt), (875, 1210))
        self.assertEqual(t._base_volt, 1210)
        t.api.patch_settings.assert_not_called()
        # The adoption starts a fresh dwell: no immediate overwrite by climb.
        t._performance_tuning(readings(frequency=875, coreVoltage=1210, hashRate=5000))
        t.api.patch_settings.assert_not_called()
        self.assertEqual(t.freq, 875)

    def test_recent_apply_mismatch_is_not_adopted(self):
        t = make_tuner(old_validated())
        t.freq, t.volt = 800, 1150
        t._last_climb = time.monotonic()
        t._sync_validated_pair({"frequency": 875, "coreVoltage": 1210})
        self.assertEqual((t.freq, t.volt), (800, 1150))

    def test_invalid_validated_pair_freezes_tuning(self):
        t = make_tuner(old_validated())
        t.alerter = mock.Mock()
        self.assertTrue(t._check_validated(
            {"frequency": "900", "coreVoltage": 1210}))
        t.api.patch_settings.assert_not_called()
        self.assertEqual(t.alerter.alert.call_args.args[1], "sensor_fault")

    def test_apply_clamps_to_validated_not_hard_limits(self):
        t = make_tuner(old_validated())
        t.freq, t.volt = 900, 1250
        self.assertTrue(t._apply("test"))
        self.assertEqual((t.freq, t.volt), (875, 1210))
        t.api.patch_settings.assert_called_once_with(1210, 875)

    def test_climb_stops_at_validated_frequency(self):
        t = make_tuner(old_validated())
        t.freq, t.volt = 875, 1210
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(frequency=875, coreVoltage=1210, hashRate=5000))
        self.assertEqual(t.freq, 875)
        t.api.patch_settings.assert_not_called()

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_voltage_support_stops_at_validated_ceiling(self):
        t = make_tuner(old_validated())
        t.freq, t.volt = 850, 1210
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(frequency=850, coreVoltage=1210, hashRate=100))
        # backoff reduces frequency and brings the voltage down with it
        # (start coreVoltage 1150, volt_step 20: 1210 -> 1190)
        self.assertEqual((t.freq, t.volt), (825, 1190))
        t.api.patch_settings.assert_called_once_with(1190, 825)

    def test_no_apply_validated_fallback_sends_no_patch(self):
        t = make_tuner(old_validated(), no_apply=True)
        t.alerter = mock.Mock()
        self.assertTrue(t._check_validated(
            {"frequency": 900, "coreVoltage": 1210}))
        t.api.patch_settings.assert_not_called()
        self.assertEqual((t.freq, t.volt), (525, 1150))

    def test_status_exposes_validated_range(self):
        t = make_tuner(old_validated())
        t._write_status({}, None)
        path = os.path.join(t.alerter.status_dir, "t1.json")
        with open(path, encoding="utf-8") as fh:
            status = json.load(fh)
        self.assertTrue(status["validated_configured"])
        self.assertEqual(status["validated_range"]["max_frequency"], 875)


class TestInputVoltageSafety(unittest.TestCase):

    def test_hard_low_rail_backs_off_during_settle(self):
        t = make_tuner({"limits": {"input_margin_v": 0.1}})
        t.alerter = mock.Mock()
        t.freq = 800
        t._last_climb = time.monotonic()
        self.assertTrue(t._check_safety(readings(voltage=4700)))
        self.assertEqual(t.freq, 775)
        self.assertEqual(t.alerter.alert.call_args.args[1], "input_voltage")

    def test_soft_low_rail_margin_backs_off(self):
        t = make_tuner({"limits": {"input_margin_v": 0.1}})
        t.alerter = mock.Mock()
        t.freq = 800
        t._last_climb = time.monotonic() - 10**6
        self.assertTrue(t._check_safety(readings(voltage=4850)))
        self.assertEqual(t.freq, 775)
        self.assertEqual(t.alerter.alert.call_args.args[1],
                         "input_voltage_margin")

    def test_soft_low_rail_margin_holds_climb_during_dwell(self):
        t = make_tuner({"limits": {"input_margin_v": 0.1}})
        t.freq = 800
        t._last_climb = time.monotonic()
        info = readings(voltage=4850, hashRate=5000)
        self.assertFalse(t._check_safety(info))
        self.assertTrue(t._margin_hold)
        t._performance_tuning(info)
        self.assertEqual(t.freq, 800)
        t.api.patch_settings.assert_not_called()

    def test_missing_input_voltage_raises_sensor_fault(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        self.assertFalse(t._check_safety(readings(voltage=None)))
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("sensor_fault", codes)

    def test_invalid_input_voltage_type_does_not_crash(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        self.assertFalse(t._check_safety(readings(voltage="invalid")))
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("sensor_fault", codes)


if __name__ == "__main__":
    unittest.main()
