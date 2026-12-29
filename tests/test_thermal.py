"""Unit tests for the thermal (target temperature) mode of MinerTuner."""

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

CONFIG = {
    "miners": [
        {
            "name": "t1",
            "ip": "10.0.0.1",
            "mode": "thermal",
            "thermal": {"target_temp": 60, "hysteresis_c": 2},
            "tuning": {"sample_interval_s": 15, "settle_s": 90,
                       "climb_interval_s": 300},
            "corewatch": {"enabled": False},
        }
    ]
}


def make_tuner():
    with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                     delete=False) as fh:
        dump_ini_config(CONFIG, fh)
        path = fh.name
    try:
        cfg = load_config(path)
    finally:
        os.unlink(path)
    alerter = Alerter(tempfile.mkdtemp())
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter)
    tuner.api = mock.Mock()
    tuner.api.patch_settings.return_value = True
    tuner._last_climb = time.monotonic() - 10000  # bypass dwell gates
    return tuner


class TestThermalMode(unittest.TestCase):

    def test_hot_above_band_backs_off(self):
        t = make_tuner()
        t.freq = 800
        # v2.4.4 (R1-5): the backoff base is the reported pair.
        acted = t._check_thermal({"temp": 63,  # 63 >= 60+2
                                  "frequency": 800, "coreVoltage": 1150})
        self.assertTrue(acted)
        self.assertEqual(t.freq, 775)

    def test_within_band_no_action(self):
        t = make_tuner()
        t.freq = 800
        self.assertFalse(t._check_thermal({"temp": 61}))
        self.assertEqual(t.freq, 800)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_below_band_climbs_when_stable(self):
        t = make_tuner()
        t.freq = 700
        # 57 <= 60-2 and hashrate scales with frequency
        t._performance_tuning({"temp": 57, "hashRate": 1440})  # 700*2.06*0.92 = 1326
        self.assertEqual(t.freq, 725)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_below_band_but_unstable_no_climb(self):
        t = make_tuner()
        t.freq = 700
        # hashrate does not scale: support path, no frequency climb
        t._performance_tuning({"temp": 57, "hashRate": 900})
        self.assertEqual(t.freq, 700)
        self.assertGreater(t.volt, 1150)  # voltage support bump instead

    def test_in_band_no_climb_even_if_stable(self):
        t = make_tuner()
        t.freq = 700
        t._performance_tuning({"temp": 59, "hashRate": 1440})
        self.assertEqual(t.freq, 700)  # 59 > 60-2: hold in the band

    def test_safety_ceiling_still_applies(self):
        t = make_tuner()
        t.freq = 800
        # 70 °C >= limits.max_temp (66): hard safety backoff wins
        acted = t._check_safety({"temp": 70, "vrTemp": 50, "power": 10,
                                 "voltage": 5000,
                                 "frequency": 800, "coreVoltage": 1150})
        self.assertTrue(acted)
        self.assertEqual(t.freq, 775)

    def test_settle_gate_blocks_rapid_backoffs(self):
        t = make_tuner()
        t._last_climb = time.monotonic()  # just acted
        t.freq = 800
        self.assertFalse(t._check_thermal({"temp": 63}))
        self.assertEqual(t.freq, 800)


if __name__ == "__main__":
    unittest.main()
