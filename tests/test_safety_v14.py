"""Tests for the v1.4.0 soft margins and explicit safe presets."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner
from bitaxe_autotune.wizard import build_entry


BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "tuning": {"sample_interval_s": 15, "hang_identical_reads": 3,
               "settle_s": 90},
    "corewatch": {"enabled": False},
}


def make_tuner(miner_overrides=None, no_apply=False, global_overrides=None):
    cfg_raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "miners": [dict(BASE_MINER, **(miner_overrides or {}))],
    }
    cfg_raw.update(global_overrides or {})
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(cfg_raw, fh)
        path = fh.name
    try:
        cfg = load_config(path)
    finally:
        os.unlink(path)
    alerter = Alerter(cfg["global"]["status_dir"], dry_run=no_apply)
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter,
                       no_apply=no_apply)
    tuner.api = mock.Mock()
    tuner.api.patch_settings.return_value = True
    tuner.api.restart.return_value = True
    return tuner


def readings(**overrides):
    # v2.4.4 (R1-5): the backoff base is the pair the miner REPORTS, so
    # the safety readings carry a reported pair by default.
    values = {"temp": 50, "vrTemp": 50, "power": 10, "voltage": 5000,
              "frequency": 800, "coreVoltage": 1150}
    values.update(overrides)
    return values


class TestSoftMargins(unittest.TestCase):

    def test_asic_freeze_zone_holds_without_backoff(self):
        # v2.1.2: the old temp_margin_c soft backoff (63 C) is replaced by
        # the explicit ASIC zone: 62-66 C freezes the ascent and holds the
        # point (no backoff, no incident); the hard ceiling still backs
        # off immediately at max_temp.
        t = make_tuner()
        t.alerter = mock.Mock()
        t.freq = 800
        t._last_climb = time.monotonic() - 10**6
        self.assertFalse(t._check_safety(readings(temp=64)))
        self.assertEqual(t.freq, 800)
        self.assertEqual(t.alerter.alert.call_args.args[1],
                         "asic_freeze_zone")
        self.assertTrue(t._check_safety(readings(temp=66)))
        self.assertEqual(t.freq, 775)
        self.assertEqual(t.alerter.alert.call_args.args[1], "overtemp")

    def test_margin_dwell_holds_climb_without_patch(self):
        t = make_tuner()
        t.freq = 800
        t._last_climb = time.monotonic()
        info = readings(temp=50, power=39, hashRate=2000)
        self.assertFalse(t._check_safety(info))
        self.assertTrue(t._margin_hold)
        self.assertEqual(t.freq, 800)
        t.api.patch_settings.assert_not_called()
        # The hold blocks only climbing, not the other watchdogs.
        t._performance_tuning(info)
        self.assertEqual(t.freq, 800)

    def test_margin_dwell_does_not_hide_hang_watchdog(self):
        t = make_tuner({"tuning": {"hang_identical_reads": 2,
                                   "hang_confirm_readings": 1,
                                   "settle_s": 90}})
        t.freq = 800
        t._last_climb = time.monotonic()
        info = readings(temp=64, hashRate=500)
        self.assertFalse(t._check_safety(info))
        self.assertFalse(t._check_hang(info))
        self.assertTrue(t._check_hang(info))
        t.api.restart.assert_called_once()

    def test_hard_ceiling_bypasses_margin_dwell(self):
        t = make_tuner()
        t.freq = 800
        t._last_climb = time.monotonic()
        self.assertTrue(t._check_safety(readings(temp=66)))
        self.assertEqual(t.freq, 775)
        t.api.patch_settings.assert_called_once()

    def test_vr_margin_backs_off(self):
        # v2.0: VR 82°C is the orange freeze zone (vr_freeze), not a
        # backoff. The point holds, ascent is frozen, no PATCH happens.
        t = make_tuner()
        t.freq = 800
        t._last_climb = time.monotonic() - 10**6
        self.assertFalse(t._check_safety(readings(vrTemp=82)))
        self.assertEqual(t.freq, 800)
        self.assertTrue(t._vr_freeze_hold)
        self.assertTrue(t._vr_ascent_blocked())
        t.api.patch_settings.assert_not_called()

    def test_power_margin_backs_off(self):
        t = make_tuner()
        t.freq = 800
        t._last_climb = time.monotonic() - 10**6
        self.assertTrue(t._check_safety(readings(power=39)))
        self.assertEqual(t.freq, 775)

    def test_zero_margin_disables_soft_threshold(self):
        t = make_tuner({"limits": {"temp_margin_c": 0}})
        t.freq = 800
        self.assertFalse(t._check_safety(readings(temp=64)))
        self.assertEqual(t.freq, 800)


class TestSafePreset(unittest.TestCase):

    def test_safe_preset_is_opt_in(self):
        t = make_tuner()
        self.assertFalse(t._apply_safe("test"))
        t.api.patch_settings.assert_not_called()

    def test_clean_exit_applies_configured_safe_preset(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150,
                                 "on_exit": True}})
        t.freq, t.volt = 800, 1250
        t._run = mock.Mock(return_value=None)
        t.run()
        t.api.patch_settings.assert_called_once_with(1150, 525)
        self.assertEqual(t.freq, 525)
        self.assertEqual(t.volt, 1150)
        self.assertEqual(t._state, "stopped")

    def test_clean_exit_does_nothing_when_disabled(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150,
                                 "on_exit": False}})
        t._run = mock.Mock(return_value=None)
        t.run()
        t.api.patch_settings.assert_not_called()

    def test_failed_safe_patch_restores_previous_target(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150}})
        t.alerter = mock.Mock()
        t.freq, t.volt = 800, 1250
        t.api.patch_settings.return_value = False
        self.assertFalse(t._apply_safe("outage"))
        self.assertEqual((t.freq, t.volt), (800, 1250))
        self.assertEqual(t.alerter.alert.call_args.args[1],
                         "safe_mode_failed")

    def test_no_apply_never_patches_safe_preset(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150}},
                       no_apply=True)
        t.alerter = mock.Mock()
        self.assertTrue(t._apply_safe("rehearsal"))
        t.api.patch_settings.assert_not_called()
        self.assertEqual(t.freq, 525)
        self.assertIn("would apply", t.alerter.alert.call_args.args[2])

    def test_safe_preset_becomes_voltage_baseline(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150}})
        t.freq, t.volt = 800, 1250
        t._base_volt = 1250
        self.assertTrue(t._apply_safe("outage"))
        self.assertEqual(t._base_volt, 1150)

    def test_unreachable_waits_then_applies_once(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150,
                                 "on_unreachable": True,
                                 "unreachable_after_s": 300}})
        t.alerter = mock.Mock()
        t._unreachable_since = 100.0
        with mock.patch("bitaxe_autotune.tuner.time.monotonic",
                        return_value=200.0):
            t._maybe_apply_safe_unreachable()
        t.api.patch_settings.assert_not_called()
        with mock.patch("bitaxe_autotune.tuner.time.monotonic",
                        return_value=400.0):
            t._maybe_apply_safe_unreachable()
            t._maybe_apply_safe_unreachable()
        t.api.patch_settings.assert_called_once_with(1150, 525)

    def test_safe_values_are_exposed_in_status(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150}})
        t._write_status({}, None)
        path = os.path.join(t.alerter.status_dir, "t1.json")
        with open(path, encoding="utf-8") as fh:
            status = json.load(fh)
        self.assertTrue(status["safe_configured"])
        self.assertFalse(status["safe_mode"])


class TestV14ConfigValidation(unittest.TestCase):

    def _load(self, miner_overrides):
        raw = {"miners": [dict(BASE_MINER, **miner_overrides)]}
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            return load_config(path)
        finally:
            os.unlink(path)

    def test_safe_pair_is_required(self):
        with self.assertRaises(ValueError):
            self._load({"safe": {"frequency": 525}})

    def test_safe_enable_requires_pair(self):
        with self.assertRaises(ValueError):
            self._load({"safe": {"on_exit": True}})

    def test_safe_pair_must_be_inside_limits(self):
        with self.assertRaises(ValueError):
            self._load({"safe": {"frequency": 1000, "coreVoltage": 1150}})

    def test_negative_margin_is_rejected(self):
        with self.assertRaises(ValueError):
            self._load({"limits": {"temp_margin_c": -1}})

    def test_wizard_can_build_an_explicit_safe_preset(self):
        entry = build_entry("10.0.0.5", {"frequency": 700,
                                         "coreVoltage": 1200}, {
            "name": "safe-one", "mode": "climb", "target_temp": None,
            "target_hashrate": None, "max_power": 40, "password": None,
            "safe_frequency": 525, "safe_voltage": 1150,
            "safe_on_exit": True, "safe_on_unreachable": True,
            "safe_unreachable_after_s": 120,
        })
        self.assertEqual(entry["safe"]["frequency"], 525)
        self.assertEqual(entry["safe"]["coreVoltage"], 1150)
        self.assertTrue(entry["safe"]["on_exit"])
        self.assertTrue(entry["safe"]["on_unreachable"])
        self.assertEqual(entry["safe"]["unreachable_after_s"], 120)

    def test_wizard_rejects_incomplete_safe_pair(self):
        with self.assertRaisesRegex(ValueError, "set together"):
            build_entry("10.0.0.5", {}, {
                "safe_frequency": 525, "safe_voltage": None})


class TestMainExitStatus(unittest.TestCase):

    def test_all_threads_dead_returns_failure_for_systemd(self):
        import bitaxe_autotune.main as main_module

        raw = {"miners": [dict(BASE_MINER)]}
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        fake = mock.Mock()
        fake.cfg = {"name": "t1"}
        fake.is_alive.return_value = False
        try:
            # v2.4.6 (audit 31/12, flake CI) : patcher aussi _firmware_watcher.
            # Sans cela, main() démarre le vrai thread « firmware-watcher »,
            # retourne sans le joindre (main.py ne fait que firmware_stop.set()),
            # et son poll en cours (3 retries x timeout 10 s, jusqu'à ~34 s sur
            # CI) polluait le urlopen mocké globalement de tests sans rapport
            # (AttributeError: 'NoneType' object has no attribute 'decode').
            with mock.patch.object(main_module, "MinerTuner",
                                   return_value=fake), \
                    mock.patch.object(main_module, "_firmware_watcher"):
                result = main_module.main(["-c", path])
        finally:
            os.unlink(path)
        self.assertEqual(result, 1)


if __name__ == "__main__":
    unittest.main()
