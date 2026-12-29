"""Regression tests for the windowed, average-hashrate tuning policy (v1.6.4)."""

import copy
import json
import os
import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import build_config, load_config
from bitaxe_autotune.performance import HashrateController
from bitaxe_autotune.tuner import MinerTuner, pick_hashrate_sample
from bitaxe_autotune.wizard import build_entry


BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "start": {"frequency": 525, "coreVoltage": 1150},
    "tuning": {
        "sample_interval_s": 15,
        "settle_s": 0,
        "climb_interval_s": 0,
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


def make_controller(**overrides):
    args = {
        "window_s": 30,
        "min_samples": 3,
        "min_gain_ratio": 0.0,
        "sample_interval_s": 15,
        "require_smoothed": True,
    }
    args.update(overrides)
    return HashrateController(**args)


def fill_window(controller, start, pair, values, source="1m", **kwargs):
    """Fill one 30 s window at 15 s intervals and return the last decision."""
    decision = None
    for index, value in enumerate(values):
        decision = controller.update(
            start + index * 15, pair, value, source, **kwargs)
    return decision


def start_candidate(controller, now, current_pair, candidate_pair):
    decision = controller.update(
        now, current_pair, 1600, "1m", allow_probe=True,
        probe_pair=candidate_pair)
    assert decision.apply == candidate_pair, decision
    controller.note_apply(candidate_pair, "candidate", True)
    return decision


class TestHashrateSample(unittest.TestCase):

    def test_smoothed_source_is_explicit_and_instant_is_not_used(self):
        value, source = pick_hashrate_sample(
            {"hashRate": 9999, "hashRate_10m": 1700, "hashRate_1m": 1600})
        self.assertEqual((value, source), (1600.0, "1m"))
        value, source = pick_hashrate_sample(
            {"hashRate": 9999, "hashRate_10m": 1700})
        self.assertEqual((value, source), (1700.0, "10m"))
        self.assertEqual(pick_hashrate_sample({"hashRate": 9999}),
                         (None, None))

    def test_invalid_present_smoothed_value_does_not_fall_back(self):
        self.assertEqual(
            pick_hashrate_sample({"hashRate_1m": None, "hashRate_10m": 1700,
                                  "hashRate": 9999}),
            (None, None))
        value, source = pick_hashrate_sample({"hashRate": 1234},
                                             require_smoothed=False)
        self.assertEqual((value, source), (1234.0, "instant"))


class TestWindowedPerformanceController(unittest.TestCase):

    def test_baseline_requires_a_full_window_and_minimum_samples(self):
        controller = make_controller()
        pair = (825, 1260)
        controller.update(0, pair, 1600, "1m")
        controller.update(15, pair, 1700, "1m")
        self.assertIsNone(controller.best_pair)
        decision = controller.update(30, pair, 1600, "1m")
        self.assertEqual(controller.best_pair, pair)
        self.assertAlmostEqual(controller.best_average_ghs, 1633.333333,
                               places=5)
        self.assertEqual(controller.state, "ready")
        self.assertEqual(decision.result["samples"], 3)
        self.assertEqual(decision.result["duration_s"], 30.0)
        self.assertEqual(decision.result["source"], "1m")

    def test_higher_but_variable_average_wins(self):
        controller = make_controller()
        baseline = (825, 1260)
        candidate = (850, 1260)
        fill_window(controller, 0, baseline, [1500, 1700, 1600])
        start_candidate(controller, 31, baseline, candidate)
        decision = fill_window(controller, 100, candidate,
                               [1400, 1900, 1650])
        self.assertIsNone(decision.apply)
        self.assertEqual(controller.state, "ready")
        self.assertEqual(controller.best_pair, candidate)
        self.assertAlmostEqual(controller.best_average_ghs, 1650.0)
        self.assertGreater(controller.last_result["max_ghs"],
                           controller.last_result["min_ghs"])

    def test_lower_average_restores_best_then_continues(self):
        controller = make_controller()
        baseline = (825, 1260)
        candidate = (850, 1260)
        fill_window(controller, 0, baseline, [1659, 1659, 1659])
        start_candidate(controller, 31, baseline, candidate)
        decision = fill_window(controller, 100, candidate,
                               [1634, 1636, 1634])
        # v2.1.2: an ordinary probe rejection is quiet. The conform point
        # is restored and tuning simply continues: no hold, no
        # manual-restart reason, and the rejected pair goes on cooldown.
        self.assertEqual(decision.action, "restore_continue")
        self.assertEqual(decision.apply, baseline)
        self.assertAlmostEqual(decision.result["average_ghs"], 1634.666666,
                               places=5)
        self.assertFalse(controller.hold)
        self.assertTrue(controller.is_on_cooldown(candidate, 101))
        controller.note_apply(baseline, "restore_continue", True)
        restored = fill_window(controller, 200, baseline,
                               [1659, 1659, 1659])
        self.assertIsNone(restored.apply)
        self.assertFalse(controller.hold)
        self.assertEqual(controller.best_pair, baseline)

    def test_new_vr_sequence_cannot_cycle_back_off_support_climb(self):
        controller = make_controller()
        baseline = (825, 1260)
        candidate = (850, 1260)
        fill_window(controller, 0, baseline, [1634, 1659, 1636])
        start_candidate(controller, 31, baseline, candidate)
        # Real 22/12 values: three VR 81 C events, each followed by support
        # at 825/1260 and another climb towards 850/1260 in the old logs.
        cycles = (
            (100, 1634, 1546),
            (200, 1659, 1532),
            (300, 1636, 1532),
        )
        for now, climb_hashrate, support_hashrate in cycles:
            controller.update(now, candidate, climb_hashrate, "1m")
            controller.protect("soft VR thermal margin at 81.0°C")
            support = controller.update(
                now + 15, baseline, support_hashrate, "1m",
                allow_probe=True, probe_pair=candidate)
            self.assertIsNone(support.apply)
            climb = controller.update(
                now + 30, candidate, climb_hashrate, "1m",
                allow_probe=True, probe_pair=(875, 1260))
            self.assertIsNone(climb.apply)
            self.assertTrue(controller.hold)
        self.assertIn("81.0", controller.hold_reason)
        # A lower VR reading is not, by itself, a release condition.
        self.assertEqual(controller.state, "hold")

    def test_old_unstable_point_never_gets_voltage_support(self):
        controller = make_controller()
        pair = (900, 1190)
        decision = controller.update(
            0, pair, 1684, "1m", expected_hashrate=1836,
            rejects_unstable=True)
        self.assertIsNone(decision.apply)
        self.assertTrue(controller.hold)
        self.assertEqual(decision.unstable_pair, pair)
        # Even a later healthy-looking sample cannot release the latch.
        later = fill_window(controller, 100, (900, 1210),
                            [1800, 1800, 1800])
        self.assertIsNone(later.apply)
        self.assertTrue(controller.hold)

    def test_pair_mismatch_and_invalid_sample_invalidate_window(self):
        controller = make_controller()
        pair = (825, 1260)
        controller.update(0, pair, 1600, "1m")
        controller.update(15, pair, 1600, "1m", pair_applied=False)
        controller.update(30, pair, 1600, "1m")
        self.assertIsNone(controller.best_pair)
        controller.update(45, pair, None, None)
        controller.update(60, pair, 1600, "1m")
        controller.update(75, pair, 1600, "1m")
        self.assertIsNone(controller.best_pair)
        controller.update(90, pair, 1600, "1m")
        self.assertEqual(controller.best_pair, pair)

    def test_incompatible_smoothed_sources_are_not_compared(self):
        controller = make_controller()
        baseline = (825, 1260)
        candidate = (850, 1260)
        fill_window(controller, 0, baseline, [1600, 1600, 1600], source="1m")
        start_candidate(controller, 31, baseline, candidate)
        decision = fill_window(controller, 100, candidate,
                               [1700, 1700, 1700], source="10m")
        self.assertIsNone(decision.apply)
        self.assertTrue(controller.hold)
        self.assertIn("source", controller.hold_reason.lower())
        self.assertEqual(controller.best_pair, baseline)

    def test_protective_action_preserves_best_for_status_but_never_restores_it(self):
        controller = make_controller()
        pair = (825, 1260)
        fill_window(controller, 0, pair, [1600, 1600, 1600])
        controller.protect("silent domain ASIC 0 / domain 1")
        self.assertEqual(controller.best_pair, pair)
        decision = controller.update(100, pair, 1800, "1m",
                                     allow_probe=True,
                                     probe_pair=(850, 1260))
        self.assertIsNone(decision.apply)
        self.assertTrue(controller.hold)

    def test_failed_restore_latches_and_is_not_retried(self):
        controller = make_controller()
        baseline = (825, 1260)
        candidate = (850, 1260)
        fill_window(controller, 0, baseline, [1659, 1659, 1659])
        start_candidate(controller, 31, baseline, candidate)
        decision = fill_window(controller, 100, candidate,
                               [1532, 1532, 1532])
        controller.note_apply(baseline, "restore", False)
        self.assertTrue(controller.hold)
        self.assertIn("failed", controller.hold_reason.lower())
        self.assertIsNone(controller.update(200, baseline, 1659, "1m").apply)


class TestV164TunerIntegration(unittest.TestCase):

    def test_old_rejects_do_not_enter_legacy_support_path(self):
        tuner = make_tuner()
        tuner.freq, tuner.volt = 900, 1190
        tuner._rejects_unstable = True
        info = {"frequency": 900, "coreVoltage": 1190,
                "hashRate_1m": 1684, "expectedHashrate": 1836,
                "temp": 50, "vrTemp": 60, "power": 15, "voltage": 5000}
        tuner._performance_tuning(info)
        tuner.api.patch_settings.assert_not_called()
        self.assertTrue(tuner.performance.hold)
        self.assertEqual(tuner.performance.unstable_pair, (900, 1190))

    def test_vr_margin_latch_survives_cool_reading_and_restart(self):
        tuner = make_tuner()
        tuner.freq, tuner.volt = 825, 1260
        with mock.patch("bitaxe_autotune.tuner.time.monotonic", return_value=1000):
            tuner._margin_backoff(
                "vr_overtemp_margin", "VR 81 C", "soft VR thermal margin at 81.0°C")
            self.assertTrue(tuner.performance.hold)
            patches_after_backoff = tuner.api.patch_settings.call_count
            cool = {"temp": 50, "vrTemp": 60, "power": 15, "voltage": 5000,
                    "frequency": tuner.freq, "coreVoltage": tuner.volt,
                    "hashRate_1m": 1700, "expectedHashrate": 1683}
            self.assertFalse(tuner._check_safety(cool))
            tuner._performance_tuning(cool)
            self.assertEqual(tuner.api.patch_settings.call_count,
                             patches_after_backoff)
            tuner._restart()
            self.assertTrue(tuner.performance.hold)
            tuner._performance_tuning(cool)
            self.assertEqual(tuner.api.patch_settings.call_count,
                             patches_after_backoff)

    def test_status_exposes_window_average_best_and_hold_reason(self):
        tuner = make_tuner()
        tuner.performance.protect("soft VR thermal margin at 81.0°C")
        status = tuner._write_status({
            "hashRate_1m": 1600, "temp": 50, "vrTemp": 60,
            "power": 15, "voltage": 5000,
        })
        performance = status["performance"]
        self.assertEqual(performance["policy"], "windowed")
        self.assertTrue(performance["hold"])
        self.assertIn("81.0", performance["hold_reason"])
        self.assertIn("best_average_ghs", performance)
        self.assertIn("window", performance)

    def test_missing_safety_telemetry_invalidates_without_latching(self):
        tuner = make_tuner()
        info = {"frequency": 525, "coreVoltage": 1150,
                "hashRate_1m": 1600, "expectedHashrate": 1681,
                "temp": 50, "vrTemp": None, "power": 15, "voltage": 5000}
        tuner._performance_tuning(info)
        self.assertEqual(len(tuner.performance.window.samples), 0)
        self.assertFalse(tuner.performance.hold)
        tuner.api.patch_settings.assert_not_called()

    def test_legacy_policy_is_ignored_and_forced_windowed(self):
        tuner = make_tuner({"performance": {"policy": "legacy"}})
        self.assertIsNotNone(tuner.performance)
        with mock.patch.object(tuner, "_performance_tuning") as windowed:
            tuner._tuning_step({"hashRate_1m": 1600})
            windowed.assert_called_once()


class TestV164Config(unittest.TestCase):

    def test_windowed_is_default_and_legacy_is_forced_to_windowed(self):
        miner = copy.deepcopy(BASE_MINER)
        del miner["performance"]
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config({"miners": [miner]}, fh)
            path = fh.name
        try:
            cfg = load_config(path)
        finally:
            os.unlink(path)
        self.assertEqual(cfg["miners"][0]["performance"]["policy"], "windowed")
        self.assertEqual(load_raw({"performance": {"policy": "legacy"}})
                         ["miners"][0]["performance"]["policy"], "windowed")

    def test_invalid_performance_values_are_rejected(self):
        cases = [
            ({"window_s": 0}, "window_s"),
            ({"window_s": True}, "window_s"),
            ({"min_samples": 1}, "min_samples"),
            ({"min_samples": 2.5}, "min_samples"),
            ({"min_gain_ratio": -0.1}, "min_gain_ratio"),
            ({"min_gain_ratio": 1}, "min_gain_ratio"),
            ({"require_smoothed": "yes"}, "require_smoothed"),
        ]
        for override, message in cases:
            with self.subTest(override=override):
                with self.assertRaisesRegex(ValueError, message):
                    load_raw({"performance": override})

    def test_window_must_fit_sample_interval_and_count(self):
        with self.assertRaisesRegex(ValueError, "window_s is too short"):
            load_raw({"performance": {"window_s": 15, "min_samples": 3}})

    def test_exact_decimal_window_boundary_is_accepted(self):
        tuning = dict(BASE_MINER["tuning"], sample_interval_s=0.1)
        performance = {"policy": "windowed", "window_s": 0.3,
                       "min_samples": 4, "min_gain_ratio": 0.0}
        # décimaux sur clés entières : capacités de build_config, non
        # représentables en INI (le round-trip INI les refuserait avant)
        cfg = build_config({"miners": [dict(BASE_MINER, tuning=tuning,
                                           performance=performance)]})
        self.assertEqual(cfg["miners"][0]["performance"]["window_s"], 0.3)

    def test_wizard_writes_visible_windowed_defaults(self):
        entry = build_entry(
            "10.0.0.1", {"frequency": 525, "coreVoltage": 1150},
            {"mode": "climb", "name": "wizard-test"})
        self.assertEqual(entry["performance"]["policy"], "windowed")
        # v2.1.1: the verdict window grew to 600 s / 40 samples
        self.assertEqual(entry["performance"]["window_s"], 600)
        self.assertEqual(entry["performance"]["min_samples"], 40)
        self.assertTrue(entry["performance"]["require_smoothed"])

    def test_shipped_example_ini_loads(self):
        # v2.4.2: the shipped example is the INI (the JSON example was
        # removed from the repository on 27/12); it must load as-is and
        # keep the windowed performance policy on both miners.
        root = os.path.dirname(os.path.dirname(__file__))
        path = os.path.join(root, "config.example.ini")
        self.assertTrue(os.path.exists(path))
        cfg = load_config(path)
        self.assertEqual(len(cfg["miners"]), 2)
        for miner in cfg["miners"]:
            self.assertEqual(miner["performance"]["policy"], "windowed")
            self.assertTrue(miner["ip"])


if __name__ == "__main__":
    unittest.main()
