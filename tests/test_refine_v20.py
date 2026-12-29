"""v2.0 background refinement: voltage steps and near-ceiling frequency."""

import json
import os
import tempfile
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
            "mode": "climb",
            "start": {"frequency": 525, "coreVoltage": 1150},
            "tuning": {"sample_interval_s": 15, "settle_s": 90,
                       "climb_interval_s": 300, "hang_identical_reads": 3},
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


class TestVoltageRefinement(unittest.TestCase):
    # v2.1.2: in climb mode a refinement only runs once a target zone is
    # reached (VR >= vr_zone_low or ASIC >= asic_zone_low). Below the zone
    # every window is spent climbing.

    def setUp(self):
        self.t = make_tuner()
        self.t.freq, self.t.volt = 850.0, 1280.0
        self.now = 100000.0
        # VR 81 C: inside the [80, 82) VR target zone.
        self.in_zone = {"vrTemp": 81, "temp": 55}
        self.below_zone = {"vrTemp": 50, "temp": 50}

    def steady(self):
        self.t.performance.state = "ready"
        self.t.performance.best_pair = (850.0, 1280.0)
        self.t.performance.conform_pair = (850.0, 1280.0)
        self.t.performance.last_verdict = "conform"

    def test_due_refinement_lowers_voltage_at_same_frequency(self):
        self.steady()
        self.t._last_refine = self.now - 1800.0
        pair, kind = self.t._next_probe_pair(self.now, self.in_zone)
        self.assertEqual(pair, (850.0, 1270.0))
        self.assertEqual(kind, "refine")
        # v2.4.4 (R1-13): the refinement is SELECTED; the dwell
        # (_last_refine) starts only once the PATCH is confirmed.
        self.assertEqual(self.t._refine_selected, self.now)
        self.assertNotEqual(self.t._last_refine, self.now)

    def test_refinement_not_due_holds_the_zone_point(self):
        self.steady()
        self.t._last_refine = self.now - 60.0
        pair, kind = self.t._next_probe_pair(self.now, self.in_zone)
        # Zone reached but refinement not due: hold the point, no probe.
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_refinement_skipped_when_not_steady(self):
        self.t.performance.state = "baseline"
        self.t._last_refine = self.now - 10**6
        pair, kind = self.t._next_probe_pair(self.now, self.below_zone)
        self.assertEqual(pair, (875.0, 1280.0))
        self.assertEqual(kind, "coarse")

    def test_refinement_never_below_min_voltage(self):
        self.steady()
        self.t.volt = 1005.0
        self.t.performance.best_pair = (850.0, 1005.0)
        self.t.performance.conform_pair = (850.0, 1005.0)
        self.t._last_refine = self.now - 10**6
        pair, kind = self.t._next_probe_pair(self.now, self.in_zone)
        # 1005 - 10 < min 1000: no refinement possible, hold the point.
        self.assertIsNone(pair)
        self.assertIsNone(kind)


class TestNearCeilingFrequency(unittest.TestCase):

    def test_refine_step_used_near_ceiling(self):
        t = make_tuner({"limits": {"max_frequency": 890}})
        t.freq, t.volt = 875.0, 1280.0
        t._last_refine = 100000.0  # not due
        pair, kind = t._next_probe_pair(100000.0 + 60.0,
                                        {"vrTemp": 50, "temp": 50})
        # 875 + 25 > 890 but 875 + 10 <= 890: refine step
        self.assertEqual(pair, (885.0, 1280.0))
        self.assertEqual(kind, "fine")

    def test_exploration_step_used_far_from_ceiling(self):
        t = make_tuner()
        t.freq, t.volt = 850.0, 1280.0
        t._last_refine = 100000.0
        pair, kind = t._next_probe_pair(100000.0 + 60.0,
                                        {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (875.0, 1280.0))
        self.assertEqual(kind, "coarse")

    def test_curve_proven_voltage_accompanies_frequency_probe(self):
        t = make_tuner()
        t.freq, t.volt = 850.0, 1280.0
        t._last_refine = 100000.0
        t.curve.confirm(875, 1300)  # this chip needed 1300 mV at 875
        pair, kind = t._next_probe_pair(100000.0 + 60.0,
                                        {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (875.0, 1300.0))
        self.assertEqual(kind, "coarse")


if __name__ == "__main__":
    unittest.main()
