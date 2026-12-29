"""Efficiency stability must use the firmware's expected hashrate."""

import json
import os
import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import load_config
from bitaxe_autotune.efficiency import Decision, EfficiencyController
from bitaxe_autotune.tuner import MinerTuner


def controller():
    return EfficiencyController(
        min_frequency=400, max_frequency=900,
        min_core_voltage=1000, max_core_voltage=1300,
        freq_step=25, volt_step=20, gh_per_mhz=1.0,
        stability_ratio=0.90, settle_s=10, window_s=30,
        min_samples=3, min_improvement_ratio=0.02,
        max_evaluations=12, max_j_per_th=None)


def measure(target, hashrate, expected=None):
    decision = None
    for now in (0, 15, 30):
        decision = target.update(
            now, 100, (600, 1160), 10, hashrate, expected)
    return decision


class TestExpectedHashrateStability(unittest.TestCase):

    def test_api_expected_overrides_linear_model(self):
        target = controller()
        # Linear expectation is 600 GH/s, so 850 would look stable.  The
        # firmware expects 1000 GH/s and 850 < 90% of that: unstable.
        decision = measure(target, 850, expected=1000)
        self.assertEqual(target.state, "hold")
        self.assertEqual(target.hold_reason, "unstable_baseline")
        self.assertEqual(target.last_expected_hashrate_ghs, 1000)
        self.assertEqual(decision.events[0].code, "efficiency_unstable")

    def test_omitted_expected_preserves_linear_fallback(self):
        target = controller()
        measure(target, 850)
        self.assertEqual(target.state, "explore")
        self.assertEqual(target.best_pair, (600, 1160))
        self.assertEqual(target.last_expected_hashrate_ghs, 600)

    def test_invalid_expected_clears_the_window(self):
        target = controller()
        first = target.update(0, 100, (600, 1160), 10, 850, float("nan"))
        self.assertEqual(first.events[0].code, "efficiency_sensor_fault")
        measure(target, 850, expected=float("nan"))
        self.assertEqual(target.samples, [])
        self.assertEqual(target.last_decision, "invalid_measurement")


class TestTunerPassesExpectedHashrate(unittest.TestCase):

    def test_efficiency_update_receives_api_value(self):
        raw = {
            "status_dir": tempfile.mkdtemp(),
            "snapshot_dir": tempfile.mkdtemp(),
            "curve_dir": tempfile.mkdtemp(),
            "history_dir": tempfile.mkdtemp(),
            "miners": [{
                "name": "eff", "ip": "10.0.0.1", "mode": "efficiency",
                "corewatch": {"enabled": False},
            }],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            cfg = load_config(path)
        finally:
            os.unlink(path)
        tuner = MinerTuner(cfg["miners"][0], cfg["global"],
                           Alerter(cfg["global"]["status_dir"]))
        tuner.efficiency = mock.Mock()
        tuner.efficiency.best_pair = None
        tuner.efficiency.update.return_value = Decision()
        tuner._efficiency({
            "power": 15, "hashRate_1m": 1100,
            "expectedHashrate": 1236, "frequency": 600,
            "coreVoltage": 1160,
        })
        args = tuner.efficiency.update.call_args.args
        self.assertEqual(args[4], 1100)
        self.assertEqual(args[5], 1236)


if __name__ == "__main__":
    unittest.main()
