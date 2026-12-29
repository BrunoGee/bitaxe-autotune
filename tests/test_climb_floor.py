"""Verification of the climb floor fix (v1.4.4).

Simulates the exact scenario the user hit: miner inherited at 525 MHz /
1300 mV (overvolted), hashrate unstable. The tuner must:
1. never back off below 525 MHz (the start frequency = climb floor)
2. reduce the voltage toward the start voltage instead of staying stuck
3. alert climb_floor when it cannot improve further
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner

BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "start": {"frequency": 525, "coreVoltage": 1150},
    "limits": {
        "min_frequency": 400, "max_frequency": 900,
        "min_core_voltage": 1000, "max_core_voltage": 1300,
        "max_temp": 66, "max_vr_temp": 85, "max_power_w": 40,
        "temp_margin_c": 3, "vr_temp_margin_c": 5,
        "power_margin_w": 2,
        "min_input_v": 4.8, "max_input_v": 5.5,
        "input_margin_v": 0,
    },
    "tuning": {
        "freq_step": 25, "volt_step": 10, "gh_per_mhz": 2.06,
        "climb_interval_s": 300, "settle_s": 0,
        "stability_ratio": 0.85, "hang_identical_reads": 3,
        "hang_restart_enabled": False,
        "max_ceiling_backoffs": 3,
    },
    "thermal": {"target_temp": 60, "hysteresis_c": 3},
    "efficiency": {
        "window_s": 300, "min_samples": 3,
        "min_improvement_ratio": 0.02,
        "max_evaluations": 12, "max_j_per_th": None,
    },
    "corewatch": {
        "enabled": False, "num_cores": 128, "window_s": 300,
        "min_results": 10, "min_silent_run": 16,
        "max_backoffs": 3,
        "backoff_freq_step": 25,
    },
}


def make_tuner(miner_overrides=None):
    cfg_raw = {"miners": [dict(BASE_MINER, **(miner_overrides or {}))]}
    with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                     delete=False) as fh:
        dump_ini_config(cfg_raw, fh)
        path = fh.name
    try:
        cfg = load_config(path)
    finally:
        os.unlink(path)
    alerter = MagicMock()
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter,
                       no_apply=True)
    return tuner, alerter


def _info(freq, volt, hashrate, temp=60):
    return {"frequency": freq, "coreVoltage": volt,
            "hashRate": hashrate, "temp": temp, "vrTemp": 70,
            "power": 20, "voltage": 5000}


class TestClimbFloor(unittest.TestCase):

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_never_below_climb_floor(self):
        """The tuner must never back off below start.frequency (525)."""
        tuner, _ = make_tuner()
        tuner.freq = 525.0
        tuner.volt = 1300.0  # at voltage ceiling
        tuner._last_climb = time.monotonic() - 10**6  # dwell elapsed
        # unstable: expected = 525*2.06 = 1081.5, threshold = 919.3
        info = _info(525, 1300, 800)
        tuner._performance_tuning(info)
        self.assertEqual(tuner.freq, 525.0)
        self.assertLess(tuner.volt, 1300.0)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_voltage_reduces_to_start(self):
        """At the climb floor, voltage steps down toward start voltage."""
        tuner, _ = make_tuner()
        tuner.freq = 525.0
        tuner.volt = 1300.0
        for _ in range(20):
            tuner._last_climb = time.monotonic() - 10**6  # skip dwell
            info = _info(525, tuner.volt, 800)
            tuner._performance_tuning(info)
        self.assertEqual(tuner.freq, 525.0)
        self.assertEqual(tuner.volt, 1150.0)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_climb_floor_alerts_when_stuck(self):
        """At floor + start voltage + unstable -> climb_floor alert."""
        tuner, alerter = make_tuner()
        tuner.freq = 525.0
        tuner.volt = 1150.0
        tuner._last_climb = time.monotonic() - 10**6
        info = _info(525, 1150, 800)
        tuner._performance_tuning(info)
        self.assertEqual(tuner.freq, 525.0)
        self.assertEqual(tuner.volt, 1150.0)
        codes = [c[0][1] for c in alerter.alert.call_args_list]
        self.assertIn("climb_floor", codes)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_backoff_above_floor_still_works(self):
        """Above the climb floor, normal backoff still happens."""
        tuner, _ = make_tuner()
        tuner.freq = 700.0
        tuner.volt = 1300.0
        tuner._last_climb = time.monotonic() - 10**6
        info = _info(700, 1300, 800)
        tuner._performance_tuning(info)
        self.assertEqual(tuner.freq, 675.0)

    def test_ceiling_backoffs_only_reset_on_climb(self):
        """ceiling_backoffs must not reset on a single stable sample."""
        tuner, _ = make_tuner()
        tuner._ceiling_backoffs = 2
        tuner.freq = 525.0
        tuner.volt = 1150.0
        # set _last_climb to now so the climb interval (300s) blocks
        # the actual climb: a stable sample alone must not reset the
        # counter
        tuner._last_climb = time.monotonic()
        info = _info(525, 1150, 1200)  # stable
        tuner._performance_tuning(info)
        # ceiling_backoffs must still be 2 (not reset by stable sample
        # alone; only a successful climb resets it)
        self.assertEqual(tuner._ceiling_backoffs, 2)


if __name__ == "__main__":
    unittest.main()
