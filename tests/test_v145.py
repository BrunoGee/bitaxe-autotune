"""v1.4.5: API field names, core counts, backoff voltage, core restart."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import load_config
from bitaxe_autotune.coretest import (build_report, contiguous_silent_runs,
                                      format_report)
from bitaxe_autotune.corewatcher import CoreWatcher, cores_for_model
from bitaxe_autotune.tuner import MinerTuner, pick_hashrate

BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "tuning": {"sample_interval_s": 15, "hang_identical_reads": 3},
    "corewatch": {"enabled": False},
}


def load_raw(miner_overrides=None, global_overrides=None):
    raw = {"miners": [dict(BASE_MINER, **(miner_overrides or {}))]}
    raw.update(global_overrides or {})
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


class TestPickHashrate(unittest.TestCase):

    def test_prefers_hashrate_1m_with_underscore(self):
        # ESP-Miner's real field names: hashRate_1m / hashRate_10m
        info = {"hashRate_1m": 1200.0, "hashRate": 900.0,
                "hashRate_10m": 1150.0}
        self.assertEqual(pick_hashrate(info), 1200.0)

    def test_falls_back_to_10m_then_instantaneous(self):
        self.assertEqual(pick_hashrate(
            {"hashRate_10m": 1150.0, "hashRate": 900.0}), 1150.0)
        self.assertEqual(pick_hashrate({"hashRate": 900.0}), 900.0)

    def test_accepts_legacy_field_without_underscore(self):
        self.assertEqual(pick_hashrate(
            {"hashRate1m": 1200.0, "hashRate": 900.0}), 1200.0)

    def test_ignores_zero_and_invalid(self):
        self.assertIsNone(pick_hashrate({"hashRate_1m": 0, "hashRate": 0}))
        self.assertIsNone(pick_hashrate({"hashRate_1m": None}))


class TestCoreCounts(unittest.TestCase):
    """Core counts must match the ESP-Miner source (v1.4.5 fix)."""

    def test_esp_miner_core_counts(self):
        self.assertEqual(cores_for_model("BM1366"), 112)
        self.assertEqual(cores_for_model("BM1368"), 80)
        self.assertEqual(cores_for_model("BM1370"), 128)
        self.assertEqual(cores_for_model("BM1397"), 168)


class TestBackoffReducesVoltage(unittest.TestCase):

    def test_backoff_brings_voltage_down_toward_start(self):
        t = make_tuner()
        t.freq, t.volt = 800, 1300
        # v2.4.4 (R1-5): the backoff base is the pair the miner REPORTS.
        t._backoff_freq("test", info={"frequency": 800,
                                      "coreVoltage": 1300})
        # frequency -25, voltage -20 but never below start (1150)
        self.assertEqual((t.freq, t.volt), (775, 1280))

    def test_backoff_never_goes_below_start_voltage(self):
        t = make_tuner()
        t.freq, t.volt = 800, 1160
        t._backoff_freq("test", info={"frequency": 800,
                                      "coreVoltage": 1160})
        self.assertEqual(t.volt, 1150)

    def test_backoff_at_start_voltage_keeps_it(self):
        t = make_tuner()
        t.freq, t.volt = 800, 1150
        t._backoff_freq("test", info={"frequency": 800,
                                      "coreVoltage": 1150})
        self.assertEqual(t.volt, 1150)


class TestSilentCoresRestart(unittest.TestCase):

    def make_tuner_with_watcher(self, **cw):
        cfg = {"enabled": True, "num_cores": 128,
               "min_results": 10, "window_s": 600,
               "min_silent_run": 4, "max_backoffs": 2}
        cfg.update(cw)
        return make_tuner({"corewatch": cfg})

    def degraded_health(self):
        health = mock.Mock()
        health.degraded = True
        health.ok = False
        health.reason = "32 contiguous silent cores (start core 32)"
        health.silent_cores = list(range(32, 64))
        return health

    def ready_for_persist(self, t):
        """Put the tuner one degraded window past max_backoffs."""
        t._backoffs = 2  # already at max_backoffs
        t._last_core_restart = -1e9  # cooldown always elapsed
        t.watcher = mock.Mock()
        t.watcher.health.return_value = self.degraded_health()

    def test_persist_triggers_restart(self):
        t = self.make_tuner_with_watcher()
        self.ready_for_persist(t)
        t._check_cores()
        t.api.restart.assert_called_once()

    def test_restart_resets_backoff_budget(self):
        t = self.make_tuner_with_watcher()
        self.ready_for_persist(t)
        t._check_cores()
        self.assertEqual(t._backoffs, 0)
        # v2.4.4 (design B): the recovery (core window reset) starts when
        # the uptime drop CONFIRMS the reboot, not on the POST alone.
        t.watcher.reset.assert_not_called()
        t._confirm_restart_recovery()
        t.watcher.reset.assert_called_once()

    def test_restart_rate_limited_by_cooldown(self):
        t = self.make_tuner_with_watcher(
            core_restart_cooldown_s=1800)
        self.ready_for_persist(t)
        t._check_cores()
        self.assertEqual(t.api.restart.call_count, 1)
        # second degraded window within the cooldown: alert only, no loop
        t._backoffs = 2
        t._check_cores()
        self.assertEqual(t.api.restart.call_count, 1)

    def test_cooldown_elapsed_allows_new_restart(self):
        t = self.make_tuner_with_watcher(
            core_restart_cooldown_s=0)
        self.ready_for_persist(t)
        t._check_cores()
        t._backoffs = 2
        t._last_core_restart = -1e9
        t._check_cores()
        self.assertEqual(t.api.restart.call_count, 2)


class TestExpectedHashrate(unittest.TestCase):

    def test_prefers_api_expected_hashrate(self):
        t = make_tuner()
        info = {"expectedHashrate": 1900.0}
        self.assertEqual(t._expected_hashrate(info), 1900.0)

    def test_falls_back_to_linear_model(self):
        t = make_tuner()
        info = {"expectedHashrate": 0}
        expected = t.freq * 2.06
        self.assertEqual(t._expected_hashrate(info), expected)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_climb_uses_api_expected_for_stability_check(self):
        t = make_tuner()
        t.freq, t.volt = 600, 1150
        t._last_climb = time.monotonic() - 10**6
        # API says 1236 GH/s expected at 600 MHz; actual 1m average is
        # 1100 GH/s -> below 0.92 * 1236 = 1137 -> support voltage raise
        t._performance_tuning(readings(hashRate_1m=1100, expectedHashrate=1236))
        self.assertEqual(t.volt, 1170)  # volt_step 20 bump


class TestCoreTestReport(unittest.TestCase):
    """--core-test report builder: pure functions, no network."""

    def test_all_cores_hit_is_healthy(self):
        hits = {c: 3 for c in range(128)}
        report = build_report(hits, 128)
        self.assertTrue(report["healthy"])
        self.assertEqual(report["active_cores"], 128)
        self.assertEqual(report["silent_cores"], [])

    def test_contiguous_block_is_suspicious(self):
        hits = {c: 3 for c in range(128) if not 40 <= c <= 59}
        report = build_report(hits, 128, min_silent_run=8)
        self.assertFalse(report["healthy"])
        self.assertEqual(report["suspicious_runs"], [(40, 20)])
        text = format_report(report, 8)
        self.assertIn("SUSPICIOUS", text)
        self.assertIn("20 contiguous silent cores from core 40", text)

    def test_isolated_silent_cores_are_not_suspicious(self):
        # a few isolated misses over 5 minutes are statistical noise
        hits = {c: 3 for c in range(128) if c not in (5, 50, 51, 99)}
        report = build_report(hits, 128, min_silent_run=8)
        self.assertTrue(report["healthy"])
        self.assertEqual(len(report["silent_cores"]), 4)

    def test_circular_run_wraps_around(self):
        # cores 124..127 and 0..3 silent = one run of 8 across the wrap
        hits = {c: 2 for c in range(128) if not (c >= 124 or c <= 3)}
        report = build_report(hits, 128, min_silent_run=8)
        self.assertFalse(report["healthy"])
        self.assertEqual(report["suspicious_runs"], [(124, 8)])

    def test_no_hits_is_inconclusive(self):
        report = build_report({}, 128)
        self.assertFalse(report["conclusive"])
        self.assertFalse(report["healthy"])
        self.assertIn("INCONCLUSIVE", format_report(report, 8))

    def test_runs_helper_matches_corewatcher_semantics(self):
        runs = contiguous_silent_runs(list(range(10, 20)) + [0], 128)
        # core 0 alone is a run of 1; the block 10-19 a run of 10
        self.assertIn((10, 10), runs)
        self.assertTrue(all(l < 8 for s, l in runs if s != 10))


class TestHangDetectionFields(unittest.TestCase):

    def test_hang_reads_hashrate_1m(self):
        t = make_tuner({"tuning": {"hang_identical_reads": 2,
                                   "hang_confirm_readings": 1,
                                   "sample_interval_s": 15}})
        t._ever_positive_hashrate = True
        # frozen at the same 1m-average value twice -> hang restart
        info = {"hashRate_1m": 0.0, "hashRate": 0.0}
        t._check_hang(info)
        t._check_hang(info)
        t.api.restart.assert_called_once()


if __name__ == "__main__":
    unittest.main()
