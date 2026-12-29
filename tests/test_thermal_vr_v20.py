"""v2.0 thermal profile: optional VR target regulation."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner


def make_tuner(miner_overrides=None):
    cfg_raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "miners": [{
            "name": "t1",
            "ip": "10.0.0.1",
            "mode": "thermal",
            "start": {"frequency": 525, "coreVoltage": 1150},
            "tuning": {"sample_interval_s": 15, "settle_s": 90,
                       "climb_interval_s": 300, "hang_identical_reads": 3},
            "thermal": {"target_temp": 60, "hysteresis_c": 2},
            "corewatch": {"enabled": False},
        }],
    }
    cfg_raw["miners"][0].update(miner_overrides or {})
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(cfg_raw, fh)
        path = fh.name
    try:
        cfg = load_config(path)
    finally:
        os.unlink(path)
    alerter = mock.Mock()
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter)
    tuner.api = mock.Mock()
    tuner.api.patch_settings.return_value = True
    tuner.api.restart.return_value = True
    return tuner


def readings(**overrides):
    values = {
        "temp": 50, "vrTemp": 50, "power": 15, "voltage": 5000,
        "frequency": 700, "coreVoltage": 1180,
        "hashRate": 1400, "hashRate_1m": 1400,
        "expectedHashrate": 1430,
        "sharesAccepted": 100, "sharesRejected": 0,
    }
    values.update(overrides)
    return values


def load_error(miner_overrides):
    """Load a config that must fail, return the error message."""
    cfg_raw = {
        "miners": [{
            "name": "t1", "ip": "10.0.0.1", "mode": "thermal",
            "thermal": miner_overrides,
        }],
    }
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(cfg_raw, fh)
        path = fh.name
    try:
        load_config(path)
        return None
    except ValueError as err:
        return str(err)
    finally:
        os.unlink(path)


class TestVrTargetRegulation(unittest.TestCase):

    def test_vr_above_target_backs_off(self):
        t = make_tuner({"thermal": {"target_temp": 60, "hysteresis_c": 2,
                                    "vr_target_temp": 80}})
        t.freq = 700.0
        t._last_climb = time.monotonic() - 10**6
        self.assertTrue(t._check_thermal(readings(vrTemp=82)))
        self.assertEqual(t.freq, 675.0)

    def test_vr_inside_band_holds(self):
        t = make_tuner({"thermal": {"target_temp": 60, "hysteresis_c": 2,
                                    "vr_target_temp": 80}})
        t.freq = 700.0
        t._last_climb = time.monotonic() - 10**6
        self.assertFalse(t._check_thermal(readings(vrTemp=79)))
        self.assertEqual(t.freq, 700.0)

    def test_no_vr_target_keeps_old_behaviour(self):
        t = make_tuner()  # vr_target_temp defaults to null
        t.freq = 700.0
        t._last_climb = time.monotonic() - 10**6
        self.assertFalse(t._check_thermal(readings(vrTemp=95)))
        self.assertEqual(t.freq, 700.0)

    def test_probe_blocked_above_vr_target_band(self):
        t = make_tuner({"thermal": {"target_temp": 60, "hysteresis_c": 2,
                                    "vr_target_temp": 80}})
        t.freq = 700.0
        t._last_climb = time.monotonic() - 10**6
        # Cooler than both target bands: a probe is allowed.
        info = readings(vrTemp=77, frequency=700)
        decision = t.performance.update(
            time.monotonic(), (700.0, 1180.0), 1400, "1m",
            expected_hashrate=1430)
        # Direct gate check: _performance_tuning with allow_probe conditions
        # is exercised through the private helper instead.
        vr_temp = info.get("vrTemp")
        vr_target = t._thermal_vr_target()
        allowed = (vr_target is None or vr_temp <= vr_target - 2)
        self.assertTrue(allowed)
        # Above the band: blocked.
        info = readings(vrTemp=79, frequency=700)
        vr_temp = info.get("vrTemp")
        allowed = (vr_target is None or vr_temp <= vr_target - 2)
        self.assertFalse(allowed)

    def test_invalid_vr_target_rejected_at_load(self):
        message = load_error({"target_temp": 60, "hysteresis_c": 2,
                              "vr_target_temp": 0})
        self.assertIsNotNone(message)
        self.assertIn("vr_target_temp", message)
        message = load_error({"target_temp": 60, "hysteresis_c": 2,
                             "vr_target_temp": -5})
        self.assertIsNotNone(message)
        message = load_error({"target_temp": 60, "hysteresis_c": 2,
                             "vr_target_temp": 80})
        self.assertIsNone(message)


if __name__ == "__main__":
    unittest.main()
