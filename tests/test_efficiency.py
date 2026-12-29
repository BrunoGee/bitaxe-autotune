"""Unit tests for measured, reversible J/TH efficiency tuning."""

import copy
import json
import math
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import build_config, load_config
from bitaxe_autotune.efficiency import Decision, EfficiencyController, j_per_th
from bitaxe_autotune.tuner import MinerTuner
from bitaxe_autotune.wizard import ask_float, build_entry


def make_controller(**overrides):
    args = {
        "min_frequency": 400,
        "max_frequency": 900,
        "min_core_voltage": 1000,
        "max_core_voltage": 1300,
        "freq_step": 25,
        "volt_step": 20,
        "gh_per_mhz": 1.0,
        "stability_ratio": 0.5,
        "settle_s": 10,
        "window_s": 30,
        "min_samples": 3,
        "min_improvement_ratio": 0.02,
        "max_evaluations": 12,
        "max_j_per_th": None,
    }
    args.update(overrides)
    return EfficiencyController(**args)


def measure(controller, start, pair, power, hashrate):
    """Fill exactly one measurement window and return its last decision."""
    interval = controller.window_s / (controller.min_samples - 1)
    decision = None
    for index in range(controller.min_samples):
        decision = controller.update(
            start + index * interval, controller.settle_s + 1,
            pair, power, hashrate)
    return decision


def next_candidate(controller, now, pair=(600, 1160)):
    return controller.update(now, controller.settle_s + 1, pair, 10, 1000)


class TestEfficiencyFormula(unittest.TestCase):

    def test_formula_uses_watts_and_ghs(self):
        self.assertAlmostEqual(j_per_th(10, 1000), 10.0)
        self.assertAlmostEqual(j_per_th(12.5, 1250), 10.0)
        self.assertAlmostEqual(j_per_th(11.2, 1236), 9.061488, places=5)

    def test_invalid_measurements_are_rejected(self):
        values = [(0, 1000), (-1, 1000), (10, 0), (10, -1),
                  (None, 1000), (10, None), (True, 1000), (10, False),
                  (float("nan"), 1000), (10, float("inf")),
                  ("10", 1000), (10, "1000"), (10 ** 1000, 1000)]
        for power, hashrate in values:
            with self.subTest(power=power, hashrate=hashrate):
                with self.assertRaises(ValueError):
                    j_per_th(power, hashrate)


class TestEfficiencyController(unittest.TestCase):

    def test_baseline_is_measured_before_any_candidate(self):
        controller = make_controller()
        decision = measure(controller, 0, (600, 1160), 10, 1000)
        self.assertEqual(controller.best_pair, (600, 1160))
        self.assertAlmostEqual(controller.best_jth, 10.0)
        self.assertEqual(controller.state, "explore")
        self.assertIsNone(decision.apply)
        self.assertIn("baseline", decision.message)
        self.assertEqual(decision.events[0].code, "efficiency_baseline")

    def test_settle_time_prevents_early_samples(self):
        controller = make_controller()
        decision = controller.update(0, 0, (600, 1160), 10, 1000)
        self.assertIsNone(decision.apply)
        self.assertEqual(controller.samples, [])
        controller.update(1, 10, (600, 1160), 10, 1000)
        self.assertEqual(len(controller.samples), 1)

    def test_unstable_baseline_holds_without_blind_search(self):
        controller = make_controller()
        decision = measure(controller, 0, (600, 1160), 10, 100)
        self.assertEqual(controller.state, "hold")
        self.assertEqual(controller.hold_reason, "unstable_baseline")
        self.assertIsNone(controller.best_pair)
        self.assertEqual(decision.events[0].code, "efficiency_unstable")
        self.assertIsNone(next_candidate(controller, 100).apply)

    def test_window_averages_power_and_hashrate_before_ratio(self):
        controller = make_controller()
        pair = (500, 1160)
        controller.update(0, 100, pair, 10, 1000)
        controller.update(15, 100, pair, 20, 2000)
        decision = controller.update(30, 100, pair, 30, 1000)
        # avg power = 20 W, avg hashrate = 1333.33 GH/s -> 15 J/TH.
        # Averaging the three instantaneous ratios would give 16.67 J/TH.
        self.assertAlmostEqual(controller.best_jth, 15.0)
        self.assertIn("15.000", decision.message)

    def test_invalid_sample_clears_window_and_pauses_candidate(self):
        controller = make_controller()
        pair = (600, 1160)
        controller.update(0, 100, pair, 10, 1000)
        controller.update(15, 100, pair, 10, 1000)
        decision = controller.update(30, 100, pair, None, 1000)
        self.assertEqual(decision.events[0].code, "efficiency_sensor_fault")
        self.assertEqual(controller.samples, [])
        repeated = controller.update(45, 100, pair, float("nan"), 1000)
        self.assertEqual(repeated.events, [])
        controller.update(60, 100, pair, 10, 1000)
        controller.update(75, 100, pair, 10, 1000)
        self.assertIsNone(controller.best_pair)
        decision = controller.update(90, 100, pair, 10, 1000)
        self.assertIsNotNone(controller.best_pair)
        self.assertIn("baseline", decision.message)

    def test_frequency_decrease_can_be_accepted(self):
        controller = make_controller()
        measure(controller, 0, (600, 1160), 10, 1000)
        decision = next_candidate(controller, 100)
        self.assertEqual(decision.apply, (575, 1160))
        decision = measure(controller, 200, decision.apply, 8, 1000)
        self.assertEqual(controller.best_pair, (575, 1160))
        self.assertAlmostEqual(controller.best_jth, 8.0)
        self.assertEqual(controller.last_decision, "accepted")
        self.assertEqual(decision.events[0].code, "efficiency_accept")

    def test_voltage_decrease_can_be_accepted(self):
        controller = make_controller()
        measure(controller, 0, (600, 1160), 10, 1000)
        controller.neighbors = [(600, 1140)]
        decision = next_candidate(controller, 100)
        self.assertEqual(decision.apply, (600, 1140))
        measure(controller, 200, decision.apply, 8, 1000)
        self.assertEqual(controller.best_pair, (600, 1140))
        self.assertAlmostEqual(controller.best_jth, 8.0)

    def test_rejected_candidate_restores_and_remeasures_best(self):
        controller = make_controller()
        measure(controller, 0, (600, 1160), 10, 1000)
        candidate = next_candidate(controller, 100).apply
        decision = measure(controller, 200, candidate, 12, 1000)
        self.assertEqual(decision.apply, (600, 1160))
        self.assertEqual(controller.state, "restore")
        self.assertEqual(controller.last_decision, "reject_no_improvement")
        restored = measure(controller, 300, decision.apply, 10, 1000)
        self.assertEqual(controller.state, "explore")
        self.assertEqual(controller.last_decision, "restored")
        self.assertIn("restored and stable", restored.message)
        following = next_candidate(controller, 400)
        self.assertEqual(following.apply, (600, 1140))
        self.assertNotEqual(following.apply, candidate)

    def test_unstable_candidate_is_rejected_and_restored(self):
        controller = make_controller()
        measure(controller, 0, (600, 1160), 10, 1000)
        candidate = next_candidate(controller, 100).apply
        decision = measure(controller, 200, candidate, 8, 100)
        self.assertEqual(decision.apply, (600, 1160))
        self.assertEqual(controller.last_decision, "reject_unstable")

    def test_newly_meeting_ceiling_can_accept_small_improvement(self):
        controller = make_controller(min_improvement_ratio=0.20,
                                     max_j_per_th=9.5)
        measure(controller, 0, (600, 1160), 10, 1000)
        controller.neighbors = [(600, 1140)]
        candidate = next_candidate(controller, 100).apply
        decision = measure(controller, 200, candidate, 9.5, 1000)
        self.assertEqual(controller.best_pair, candidate)
        self.assertEqual(controller.last_decision, "accepted")
        self.assertTrue(controller.ceiling_met)
        self.assertIn("efficiency_ceiling_ok",
                      [event.code for event in decision.events])

    def test_candidate_above_ceiling_is_rejected(self):
        controller = make_controller(max_j_per_th=9.0)
        measure(controller, 0, (600, 1160), 8, 1000)
        candidate = next_candidate(controller, 100).apply
        decision = measure(controller, 200, candidate, 9.5, 1000)
        self.assertEqual(decision.apply, (600, 1160))
        self.assertEqual(controller.last_decision, "reject_ceiling")

    def test_max_evaluations_stops_after_restore(self):
        controller = make_controller(max_evaluations=1)
        measure(controller, 0, (600, 1160), 10, 1000)
        candidate = next_candidate(controller, 100).apply
        decision = measure(controller, 200, candidate, 12, 1000)
        self.assertEqual(decision.apply, (600, 1160))
        measure(controller, 300, decision.apply, 10, 1000)
        held = next_candidate(controller, 400)
        self.assertEqual(controller.state, "hold")
        self.assertEqual(controller.hold_reason, "max_evaluations_reached")
        self.assertIsNone(held.apply)

    def test_neighbors_are_bounded_and_ordered(self):
        controller = make_controller()
        self.assertEqual(controller._neighbors((400, 1000)),
                         [(425, 1000), (400, 1020)])
        self.assertEqual(controller._neighbors((900, 1300)),
                         [(875, 1300), (900, 1280)])

    def test_fixed_bounds_hold_at_local_optimum(self):
        controller = make_controller(min_frequency=600, max_frequency=600,
                                     min_core_voltage=1160,
                                     max_core_voltage=1160)
        measure(controller, 0, (600, 1160), 10, 1000)
        decision = next_candidate(controller, 100)
        self.assertEqual(controller.state, "hold")
        self.assertEqual(controller.hold_reason, "local_optimum")
        self.assertIsNone(decision.apply)

    def test_failed_candidate_is_not_retried(self):
        controller = make_controller()
        measure(controller, 0, (600, 1160), 10, 1000)
        failed = next_candidate(controller, 100).apply
        controller.on_apply_failed()
        self.assertIn(failed, controller.visited)
        following = next_candidate(controller, 200)
        self.assertNotEqual(following.apply, failed)

    def test_failed_restore_holds(self):
        controller = make_controller()
        measure(controller, 0, (600, 1160), 10, 1000)
        candidate = next_candidate(controller, 100).apply
        measure(controller, 200, candidate, 12, 1000)
        controller.on_apply_failed()
        self.assertEqual(controller.state, "hold")
        self.assertEqual(controller.hold_reason, "restore_apply_failed")

    def test_external_target_change_resets_window(self):
        controller = make_controller()
        controller.update(0, 100, (600, 1160), 10, 1000)
        controller.update(15, 100, (575, 1160), 10, 1000)
        self.assertIsNone(controller.best_pair)
        self.assertEqual(controller.evaluation_pair, (575, 1160))
        self.assertEqual(len(controller.samples), 1)

    def test_reset_and_status_are_json_serializable(self):
        controller = make_controller()
        measure(controller, 0, (600, 1160), 10, 1000)
        status = controller.status()
        self.assertEqual(status["best_frequency_mhz"], 600)
        self.assertEqual(status["best_core_voltage_mv"], 1160)
        self.assertEqual(status["evaluations"], 0)
        json.dumps(status)
        controller.reset()
        self.assertEqual(controller.state, "baseline")
        self.assertIsNone(controller.best_pair)
        self.assertEqual(controller.evaluations, 0)
        self.assertEqual(controller.visited, set())


BASE_MINER = {
    "name": "eff",
    "ip": "10.0.0.1",
    "mode": "efficiency",
    "start": {"frequency": 600, "coreVoltage": 1160},
    "tuning": {
        "sample_interval_s": 1,
        "settle_s": 0,
        "freq_step": 25,
        "volt_step": 20,
        "gh_per_mhz": 2.06,
        "stability_ratio": 0.92,
        "hang_identical_reads": 100,
    },
    "efficiency": {
        "window_s": 2,
        "min_samples": 2,
        "min_improvement_ratio": 0.02,
        "max_evaluations": 4,
        "max_j_per_th": None,
    },
    "corewatch": {"enabled": False},
}


def load_raw(miner_overrides=None, global_overrides=None):
    miner = copy.deepcopy(BASE_MINER)
    miner.update(miner_overrides or {})
    raw = {"miners": [miner]}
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


def build_raw(miner_overrides=None, global_overrides=None):
    """Validation directe par build_config (valeurs non INI-représentables :
    booléens, chaînes, NaN, décimaux sur clés entières...)."""
    miner = copy.deepcopy(BASE_MINER)
    miner.update(copy.deepcopy(miner_overrides or {}))
    raw = {"miners": [miner]}
    raw.update(global_overrides or {})
    return build_config(raw)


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
    tuner._save_snapshot = mock.Mock()
    return tuner


def readings(**overrides):
    values = {"temp": 50, "vrTemp": 50, "power": 11.2, "voltage": 5020,
              "frequency": 600, "coreVoltage": 1160, "hashRate": 1236}
    values.update(overrides)
    return values


class TestEfficiencyConfig(unittest.TestCase):

    def test_defaults_and_ceiling_are_loaded(self):
        efficiency_override = copy.deepcopy(BASE_MINER["efficiency"])
        efficiency_override["max_j_per_th"] = 9.5
        cfg = load_raw({"efficiency": efficiency_override})
        efficiency = cfg["miners"][0]["efficiency"]
        self.assertEqual(efficiency["window_s"], 2)
        self.assertEqual(efficiency["min_samples"], 2)
        self.assertEqual(efficiency["max_j_per_th"], 9.5)
        self.assertIsInstance(efficiency["max_j_per_th"], float)

    def test_invalid_efficiency_values_are_rejected(self):
        cases = [
            ("window_s", 0), ("window_s", True), ("window_s", "30"),
            ("window_s", float("nan")), ("min_samples", 1),
            ("min_samples", 2.5), ("min_samples", True),
            ("max_evaluations", 0), ("max_evaluations", 1.5),
            ("min_improvement_ratio", -0.1),
            ("min_improvement_ratio", 1),
            ("min_improvement_ratio", float("inf")),
            ("max_j_per_th", 0), ("max_j_per_th", -2),
            ("max_j_per_th", True), ("max_j_per_th", "9"),
            ("max_j_per_th", float("nan")),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    build_raw({"efficiency": {key: value}})

    def test_efficiency_section_must_be_an_object(self):
        with self.assertRaisesRegex(ValueError, "efficiency must be an object"):
            build_raw({"efficiency": []})

    def test_window_must_fit_sample_count(self):
        with self.assertRaisesRegex(ValueError, "window_s is too short"):
            build_raw({"efficiency": {"window_s": 0.5, "min_samples": 2}})

    def test_validated_bounds_are_used_by_controller(self):
        tuner = make_tuner({
            "validated": {"min_frequency": 500, "max_frequency": 700,
                          "min_core_voltage": 1100, "max_core_voltage": 1200},
            "safe": {"frequency": 600, "coreVoltage": 1160},
        })
        self.assertEqual(tuner.efficiency.min_frequency, 500)
        self.assertEqual(tuner.efficiency.max_frequency, 700)
        self.assertEqual(tuner.efficiency.min_core_voltage, 1100)
        self.assertEqual(tuner.efficiency.max_core_voltage, 1200)


class TestEfficiencyTunerIntegration(unittest.TestCase):

    def test_status_exposes_instant_and_controller_jth(self):
        tuner = make_tuner()
        tuner._write_status(readings())
        status = tuner._last_status
        self.assertAlmostEqual(status["measured"]["j_per_th"],
                               11.2 * 1000 / 1236)
        self.assertEqual(status["efficiency"]["state"], "baseline")
        self.assertIsNone(status["efficiency"]["best_j_per_th"])
        path = os.path.join(tuner.global_cfg["status_dir"], "eff.json")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["mode"], "efficiency")

    def test_status_handles_invalid_telemetry_without_crashing(self):
        tuner = make_tuner()
        tuner._write_status(readings(power=None, hashRate=0,
                                     voltage="invalid"))
        self.assertIsNone(tuner._last_status["measured"]["j_per_th"])
        self.assertEqual(tuner._last_status["measured"]["input_v"], 0.0)

    def test_no_apply_sends_no_patch_restart_or_snapshot(self):
        tuner = make_tuner(no_apply=True)
        tuner.efficiency = mock.Mock()
        tuner.efficiency.best_pair = (600, 1160)
        tuner.efficiency.update.return_value = Decision(
            apply=(575, 1160), reason="test candidate")
        tuner._efficiency(readings())
        tuner._restart()
        tuner.api.patch_settings.assert_not_called()
        tuner.api.restart.assert_not_called()
        tuner._save_snapshot.assert_not_called()

    def test_failed_patch_pair_is_not_reinterpreted_as_external(self):
        tuner = make_tuner()
        tuner.efficiency = mock.Mock()
        tuner.efficiency.best_pair = (600, 1160)
        tuner.efficiency.update.return_value = Decision(
            apply=(575, 1160), reason="test candidate")
        tuner.api.patch_settings.return_value = False
        tuner._efficiency(readings())
        self.assertEqual((tuner.freq, tuner.volt), (600, 1160))
        blocked = tuner._sync_efficiency_pair(
            readings(frequency=575, coreVoltage=1160))
        self.assertTrue(blocked)
        self.assertEqual((tuner.freq, tuner.volt), (600, 1160))
        blocked = tuner._sync_efficiency_pair(readings())
        self.assertFalse(blocked)
        self.assertIsNone(tuner._efficiency_failed_apply)

    def test_validated_sync_preserves_uncertain_patch_marker(self):
        tuner = make_tuner({
            "validated": {"min_frequency": 500, "max_frequency": 700,
                          "min_core_voltage": 1100, "max_core_voltage": 1200},
            "safe": {"frequency": 600, "coreVoltage": 1160},
        })
        attempted = (575, 1160)
        best = (600, 1160)
        tuner.freq, tuner.volt = best
        tuner.efficiency.best_pair = best
        tuner.efficiency.best_jth = 9.0
        tuner.efficiency.state = "explore"
        tuner._efficiency_failed_apply = (attempted, best)
        tuner._last_climb = time.monotonic() - 1000
        tuner._initialize_base = mock.Mock()
        calls = 0

        def get_info():
            nonlocal calls
            calls += 1
            if calls >= 2:
                tuner._halt.set()
            return readings(frequency=attempted[0], coreVoltage=attempted[1])

        tuner.api.get_info.side_effect = get_info
        tuner._run()
        self.assertEqual(tuner._efficiency_failed_apply, (attempted, best))
        self.assertEqual((tuner.freq, tuner.volt), best)
        self.assertEqual(tuner.efficiency.best_pair, best)

    def test_failed_restore_does_not_adopt_rejected_pair(self):
        tuner = make_tuner()
        tuner.freq, tuner.volt = 575, 1160
        tuner.efficiency = mock.Mock()
        tuner.efficiency.best_pair = (600, 1160)
        tuner.efficiency.update.return_value = Decision(
            apply=(600, 1160), reason="restore best")
        tuner.api.patch_settings.return_value = False
        tuner._efficiency(readings(frequency=575, coreVoltage=1160))
        # v2.4.4 (R1-12): the PATCH never landed, so the miner still runs
        # (575, 1160); the rejected (600, 1160) must NOT be adopted.
        self.assertEqual((tuner.freq, tuner.volt), (575, 1160))
        self.assertEqual(tuner._base_volt, 1160)
        self.assertEqual(tuner._efficiency_failed_apply,
                         ((600, 1160), (575, 1160)))
        # The real reading clears the failed-apply marker without blocking.
        blocked = tuner._sync_efficiency_pair(
            readings(frequency=575, coreVoltage=1160))
        self.assertFalse(blocked)
        self.assertIsNone(tuner._efficiency_failed_apply)

    def test_safety_action_resets_search(self):
        tuner = make_tuner()
        tuner.efficiency.best_pair = (600, 1160)
        tuner.efficiency.best_jth = 9.0
        tuner.efficiency.state = "candidate"
        acted = tuner._check_safety(readings(temp=70))
        self.assertTrue(acted)
        self.assertEqual(tuner.efficiency.state, "baseline")
        self.assertIsNone(tuner.efficiency.best_pair)

    def test_external_pair_is_adopted_and_resets_search(self):
        tuner = make_tuner()
        tuner.efficiency.best_pair = (600, 1160)
        blocked = tuner._sync_efficiency_pair(
            readings(frequency=625, coreVoltage=1160))
        self.assertFalse(blocked)
        self.assertEqual((tuner.freq, tuner.volt), (625, 1160))
        self.assertEqual(tuner.efficiency.state, "baseline")
        self.assertIsNone(tuner.efficiency.best_pair)

    def test_out_of_bounds_or_invalid_actual_pair_blocks_efficiency(self):
        tuner = make_tuner()
        self.assertTrue(tuner._sync_efficiency_pair(
            readings(frequency=1000, coreVoltage=1160)))
        self.assertTrue(tuner._sync_efficiency_pair(
            readings(frequency=None, coreVoltage=1160)))
        self.assertEqual((tuner.freq, tuner.volt), (600, 1160))

    def test_startup_pair_is_clamped_to_effective_bounds(self):
        tuner = make_tuner()
        tuner._initialize_base(readings(frequency=1000, coreVoltage=1400))
        self.assertEqual((tuner.freq, tuner.volt), (900, 1300))
        tuner.api.patch_settings.assert_called_once_with(1300, 900)

    def test_failed_efficiency_patch_marks_controller(self):
        tuner = make_tuner()
        tuner.efficiency = mock.Mock()
        tuner.efficiency.best_pair = (600, 1160)
        tuner.efficiency.update.return_value = Decision(
            apply=(575, 1160), reason="test candidate")
        tuner.api.patch_settings.return_value = False
        tuner.alerter.alert = mock.Mock()
        tuner._efficiency(readings())
        # v2.4.4 (R1-11): a transport failure is not a measured rejection:
        # the candidate stays eligible (confirmed=False).
        tuner.efficiency.on_apply_failed.assert_called_once_with(
            confirmed=False)
        # v2.4.4 (R1-12): the miner still runs the previous pair.
        self.assertEqual((tuner.freq, tuner.volt), (600, 1160))
        self.assertEqual(tuner.alerter.alert.call_args[0][1],
                         "efficiency_apply_failed")


class TestEfficiencyWizard(unittest.TestCase):

    def test_build_entry_includes_efficiency_defaults_and_ceiling(self):
        entry = build_entry("10.0.0.5", {
            "frequency": 600, "coreVoltage": 1160,
        }, {"name": "eff", "mode": "efficiency", "max_j_per_th": 9.0,
            "target_hashrate": None, "max_power": 40, "password": ""})
        self.assertEqual(entry["mode"], "efficiency")
        self.assertEqual(entry["efficiency"]["max_j_per_th"], 9.0)
        self.assertEqual(entry["efficiency"]["window_s"], 300)
        self.assertEqual(entry["efficiency"]["min_samples"], 3)

    def test_optional_float_prompt(self):
        with mock.patch("builtins.input", return_value=""):
            self.assertIsNone(ask_float("ceiling", None, optional=True))
        with mock.patch("builtins.input", side_effect=["bad", "9.5"]):
            self.assertEqual(ask_float("ceiling", None, optional=True), 9.5)


if __name__ == "__main__":
    unittest.main()
