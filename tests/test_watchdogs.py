"""Tests for confirmed low-hashrate and silent-domain watchdogs."""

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
from bitaxe_autotune.watchdogs import HashrateWatchdog, silent_domains
from bitaxe_autotune.wizard import build_entry


def config(**overrides):
    values = {
        "enabled": True,
        "domains_enabled": False,
        "low_ratio": 0.80,
        "near_zero_ratio": 0.10,
        "confirm_checks": 5,
        "startup_grace_s": 0,
        "restart_cooldown_s": 21600,
    }
    values.update(overrides)
    return values


def info(hash_1m=1000, hash_10m=1000, expected=1000, domains=None,
         **overrides):
    value = {
        "hashRate_1m": hash_1m,
        "hashRate_10m": hash_10m,
        "expectedHashrate": expected,
        "uptimeSeconds": 1000,
        "miningPaused": False,
    }
    if domains is not None:
        value["hashrateMonitor"] = {"asics": [{
            "total": sum(domains), "domains": domains, "errorCount": 0,
        }]}
    value.update(overrides)
    return value


class TestHashrateWatchdog(unittest.TestCase):

    def test_low_hashrate_requires_consecutive_checks(self):
        watchdog = HashrateWatchdog(config(confirm_checks=3))
        low = info(hash_1m=700, hash_10m=720)
        first = watchdog.update(low, 1000, 1000)
        second = watchdog.update(low, 1001, 1000)
        third = watchdog.update(low, 1002, 1000)
        self.assertTrue(first["confirmed"] is False)
        self.assertFalse(first["restart"])
        self.assertFalse(second["restart"])
        self.assertTrue(third["restart"])
        self.assertEqual(third["code"], "low_hashrate_restart")

    def test_healthy_sample_resets_consecutive_count(self):
        watchdog = HashrateWatchdog(config(confirm_checks=2))
        low = info(hash_1m=700, hash_10m=700)
        watchdog.update(low, 1000, 1000)
        self.assertIsNone(watchdog.update(info(), 1001, 1000))
        self.assertEqual(watchdog.low_count, 0)
        decision = watchdog.update(low, 1002, 1000)
        self.assertFalse(decision["restart"])
        self.assertEqual(watchdog.low_count, 1)

    def test_near_zero_and_mining_paused_never_restart(self):
        watchdog = HashrateWatchdog(config(confirm_checks=1))
        near_zero = watchdog.update(
            info(hash_1m=50, hash_10m=60), 1000, 1000)
        self.assertEqual(near_zero["code"], "hashrate_near_zero")
        self.assertFalse(near_zero["restart"])
        paused = watchdog.update(
            info(hash_1m=500, hash_10m=500, miningPaused=True), 1001, 1000)
        self.assertEqual(paused["code"], "mining_paused")
        self.assertFalse(paused["restart"])

    def test_startup_grace_blocks_restart(self):
        watchdog = HashrateWatchdog(config(
            confirm_checks=1, startup_grace_s=100))
        low = info(hash_1m=500, hash_10m=500)
        self.assertIsNone(watchdog.update(low, 0, 1000))
        self.assertIsNone(watchdog.update(low, 99, 1000))
        self.assertTrue(watchdog.update(low, 100, 1000)["restart"])

    def test_uptime_guard_covers_external_reboot(self):
        watchdog = HashrateWatchdog(config(
            confirm_checks=1, startup_grace_s=100))
        watchdog.update(info(), 0, 1000)
        low = info(hash_1m=500, hash_10m=500, uptimeSeconds=50)
        self.assertIsNone(watchdog.update(low, 200, 1000))
        low["uptimeSeconds"] = 150
        self.assertTrue(watchdog.update(low, 201, 1000)["restart"])

    def test_restart_cooldown_suppresses_reboot_loop(self):
        watchdog = HashrateWatchdog(config(
            confirm_checks=1, restart_cooldown_s=600))
        low = info(hash_1m=500, hash_10m=500)
        self.assertTrue(watchdog.update(low, 0, 1000)["restart"])
        watchdog.note_restart(0)
        held = watchdog.update(low, 1, 1000)
        self.assertEqual(held["code"], "low_hashrate_persist")
        self.assertFalse(held["restart"])
        self.assertGreater(watchdog.status(1)["restart_cooldown_remaining_s"], 0)
        self.assertTrue(watchdog.update(low, 601, 1000)["restart"])

    def test_real_domain_failure_is_confirmed_per_domain(self):
        watchdog = HashrateWatchdog(config(
            domains_enabled=True, confirm_checks=5, low_ratio=0.50))
        sample = info(hash_1m=1100, hash_10m=1100, expected=1224,
                      domains=[288, 0, 313, 289])
        decisions = [watchdog.update(sample, 1000 + index, 1224)
                     for index in range(5)]
        self.assertTrue(all(not item["restart"] for item in decisions[:4]))
        self.assertTrue(decisions[-1]["restart"])
        self.assertEqual(decisions[-1]["code"], "silent_domains_restart")
        self.assertEqual(decisions[-1]["data"]["domains"],
                         [{"asic_id": 0, "domain_id": 1}])

    def test_changing_domain_signature_restarts_confirmation(self):
        watchdog = HashrateWatchdog(config(
            domains_enabled=True, confirm_checks=2, low_ratio=0.50))
        first = info(domains=[0, 250, 250, 250])
        second = info(domains=[250, 0, 250, 250])
        watchdog.update(first, 1000, 1000)
        decision = watchdog.update(second, 1001, 1000)
        self.assertFalse(decision["restart"])
        self.assertEqual(watchdog.domain_count, 1)
        self.assertTrue(watchdog.update(second, 1002, 1000)["restart"])

    def test_invalid_monitor_and_near_zero_domains_are_not_actionable(self):
        watchdog = HashrateWatchdog(config(
            domains_enabled=True, confirm_checks=1))
        invalid = info(domains=[250, -1, 250, 250])
        self.assertIsNone(silent_domains(invalid))
        self.assertIsNone(watchdog.update(invalid, 1000, 1000))
        near_zero = info(hash_1m=50, hash_10m=50,
                         domains=[0, 0, 0, 0])
        decision = watchdog.update(near_zero, 1001, 1000)
        self.assertEqual(decision["code"], "hashrate_near_zero")
        self.assertFalse(decision["restart"])

    def test_all_zero_monitor_with_positive_global_hashrate_is_inconclusive(self):
        watchdog = HashrateWatchdog(config(
            domains_enabled=True, confirm_checks=1, low_ratio=0.50))
        sample = info(hash_1m=1000, hash_10m=1000, expected=1000,
                      domains=[0, 0, 0, 0])
        # A stale/zero monitor must not override healthy global telemetry and
        # cause a restart. Total loss is handled by near-zero/hang checks.
        self.assertIsNone(silent_domains(sample))
        self.assertIsNone(watchdog.update(sample, 1000, 1000))
        multi = info(domains=[250, 250, 250, 250])
        multi["hashrateMonitor"]["asics"].append({
            "total": 0, "domains": [0, 0, 0, 0], "errorCount": 0,
        })
        self.assertEqual(silent_domains(multi),
                         [(1, 0), (1, 1), (1, 2), (1, 3)])

    def test_low_watchdog_still_works_without_monitor(self):
        watchdog = HashrateWatchdog(config(
            domains_enabled=True, confirm_checks=1))
        sample = info(hash_1m=700, hash_10m=700)
        self.assertNotIn("hashrateMonitor", sample)
        self.assertTrue(watchdog.update(sample, 1000, 1000)["restart"])

    def test_status_is_json_serializable(self):
        watchdog = HashrateWatchdog(config())
        watchdog.update(info(hash_1m=700, hash_10m=700), 1000, 1000)
        json.dumps(watchdog.status(1001), allow_nan=False)


class TestWatchdogConfig(unittest.TestCase):

    def load_raw(self, miner_overrides=None, global_overrides=None):
        miner = {"name": "t1", "ip": "10.0.0.1", "mode": "hold",
                 "corewatch": {"enabled": False}}
        miner.update(miner_overrides or {})
        raw = {"miners": [miner]}
        raw.update(global_overrides or {})
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            return load_config(path)
        finally:
            os.unlink(path)

    def test_defaults(self):
        cfg = self.load_raw()
        watchdog = cfg["miners"][0]["hashrate_watchdog"]
        self.assertEqual(watchdog["low_ratio"], 0.80)
        self.assertEqual(watchdog["confirm_checks"], 5)
        self.assertEqual(watchdog["restart_cooldown_s"], 21600)
        self.assertTrue(cfg["global"]["history_enabled"])

    def test_wizard_includes_watchdog_defaults(self):
        entry = build_entry("10.0.0.1", {
            "ASICModel": "BM1370", "frequency": 600, "coreVoltage": 1160,
        }, {"name": "t1", "mode": "hold"})
        self.assertEqual(entry["hashrate_watchdog"]["confirm_checks"], 5)
        self.assertEqual(entry["hashrate_watchdog"]["low_ratio"], 0.80)
        self.assertEqual(entry["corewatch"]["num_cores"], 128)

    def test_invalid_values_are_rejected(self):
        cases = [
            ("low_ratio", 0), ("low_ratio", 1.1),
            ("near_zero_ratio", -0.1), ("near_zero_ratio", 0.9),
            ("confirm_checks", 0), ("confirm_checks", 2.5),
            ("startup_grace_s", -1), ("restart_cooldown_s", -1),
            ("enabled", "yes"), ("domains_enabled", 1),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    self.load_raw({"hashrate_watchdog": {key: value}})
        with self.assertRaises(ValueError):
            self.load_raw({"hashrate_watchdog": []})


class TestTunerWatchdogIntegration(unittest.TestCase):

    def make_tuner(self, mode="hold", watchdog=None, no_apply=False,
                   corewatch=None):
        miner = {
            "name": "t1", "ip": "10.0.0.1", "mode": mode,
            "corewatch": corewatch or {"enabled": False},
            "hashrate_watchdog": watchdog or config(confirm_checks=1),
        }
        global_cfg = {
            "status_dir": tempfile.mkdtemp(),
            "snapshot_dir": tempfile.mkdtemp(),
            "curve_dir": tempfile.mkdtemp(),
            "history_dir": tempfile.mkdtemp(),
        }
        raw = dict(global_cfg)
        raw["miners"] = [miner]
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            cfg = load_config(path)
        finally:
            os.unlink(path)
        tuner = MinerTuner(
            cfg["miners"][0], cfg["global"],
            Alerter(cfg["global"]["status_dir"], dry_run=no_apply),
            no_apply=no_apply)
        tuner.api = mock.Mock()
        tuner.api.restart.return_value = True
        return tuner

    def test_restart_requires_valid_firmware_expected_hashrate(self):
        for invalid in ("missing", None, float("nan"), 0, -1):
            with self.subTest(invalid=invalid):
                tuner = self.make_tuner(watchdog=config(confirm_checks=1))
                tuner.freq = 600
                sample = info(hash_1m=700, hash_10m=700)
                if invalid == "missing":
                    sample.pop("expectedHashrate")
                else:
                    sample["expectedHashrate"] = invalid
                # The linear fallback would expect 1236 GH/s and incorrectly
                # confirm 700 GH/s as low. A protective restart must instead
                # wait for a valid expectation from the firmware.
                self.assertFalse(tuner._check_hashrate_watchdog(sample))
                tuner.api.restart.assert_not_called()
                self.assertEqual(
                    tuner.hashrate_watchdog.status()["state"],
                    "expected_unavailable")
        domain_tuner = self.make_tuner(watchdog=config(
            confirm_checks=1, domains_enabled=True))
        domain_sample = info(hash_1m=1100, hash_10m=1100, expected=None,
                             domains=[288, 0, 313, 289])
        self.assertFalse(domain_tuner._check_hashrate_watchdog(domain_sample))
        domain_tuner.api.restart.assert_not_called()
        self.assertEqual(domain_tuner.hashrate_watchdog.status()["state"],
                         "expected_unavailable")

    def test_firmware_expected_overrides_linear_for_watchdog(self):
        tuner = self.make_tuner(watchdog=config(confirm_checks=1))
        tuner.freq = 600
        sample = info(hash_1m=850, hash_10m=850, expected=1000)
        # 850 GH/s is healthy versus the firmware's 1000 GH/s expectation,
        # although the linear 600*2.06 model would wrongly call it low.
        self.assertFalse(tuner._check_hashrate_watchdog(sample))
        tuner.api.restart.assert_not_called()
        sample["expectedHashrate"] = 1200
        self.assertTrue(tuner._check_hashrate_watchdog(sample))
        tuner.api.restart.assert_called_once_with()

    def test_restart_works_in_every_mode(self):
        for mode in ("climb", "hold", "thermal", "efficiency"):
            with self.subTest(mode=mode):
                tuner = self.make_tuner(mode=mode)
                acted = tuner._check_hashrate_watchdog(
                    info(hash_1m=700, hash_10m=700))
                self.assertTrue(acted)
                tuner.api.restart.assert_called_once_with()

    def test_candidate_pauses_tuning_before_confirmed_restart(self):
        tuner = self.make_tuner(watchdog=config(confirm_checks=2))
        sample = info(hash_1m=700, hash_10m=700)
        self.assertTrue(tuner._check_hashrate_watchdog(sample))
        tuner.api.restart.assert_not_called()
        self.assertTrue(tuner._check_hashrate_watchdog(sample))
        tuner.api.restart.assert_called_once_with()

    def test_no_apply_never_calls_restart_endpoint(self):
        tuner = self.make_tuner(no_apply=True)
        self.assertTrue(tuner._check_hashrate_watchdog(
            info(hash_1m=700, hash_10m=700)))
        tuner.api.restart.assert_not_called()

    def test_any_successful_restart_activates_shared_grace(self):
        tuner = self.make_tuner(watchdog=config(
            confirm_checks=1, startup_grace_s=300))
        self.assertTrue(tuner._restart())
        tuner.api.restart.reset_mock()
        self.assertFalse(tuner._check_hashrate_watchdog(
            info(hash_1m=700, hash_10m=700)))
        tuner.api.restart.assert_not_called()

    def test_status_history_is_written_without_api_secrets(self):
        tuner = self.make_tuner()
        sample = info(hash_1m=1100, hash_10m=1100, expected=1236,
                      domains=[288, 0, 313, 289])
        sample.update({
            "power": 15, "temp": 50, "vrTemp": 55, "voltage": 5000,
            "stratumURL": "stratum+tcp://private.example",
            "stratumUser": "secret-wallet.worker",
            "stratumPassword": "secret-password",
        })
        tuner._write_status(sample)
        files = os.listdir(tuner.global_cfg["history_dir"])
        self.assertEqual(len(files), 1)
        path = os.path.join(tuner.global_cfg["history_dir"], files[0])
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("private.example", raw)
        self.assertNotIn("secret-wallet", raw)
        self.assertNotIn("secret-password", raw)
        record = json.loads(raw)
        self.assertEqual(record["hashrate_monitor"][0]["domains"],
                         [288, 0, 313, 289])

    def test_failed_restart_requires_new_confirmations(self):
        tuner = self.make_tuner(watchdog=config(confirm_checks=2))
        tuner.api.restart.return_value = False
        sample = info(hash_1m=700, hash_10m=700)
        tuner._check_hashrate_watchdog(sample)
        tuner._check_hashrate_watchdog(sample)
        self.assertEqual(tuner.api.restart.call_count, 1)
        tuner._check_hashrate_watchdog(sample)
        self.assertEqual(tuner.api.restart.call_count, 1)
        tuner._check_hashrate_watchdog(sample)
        self.assertEqual(tuner.api.restart.call_count, 2)


class TestProtectiveCheckOrder(unittest.TestCase):
    """A hashrate suspicion must never starve a targeted backoff.

    Silent cores and overheating are frequent CAUSES of a low hashrate, so
    the cheap corrective action has to run before the low-hashrate watchdog
    merely pauses tuning. Regression for the previous order, where a
    candidate decision returned True and skipped the core and thermal
    backoffs for as long as the hashrate stayed suspect.
    """

    def make_tuner(self, mode="hold", corewatch=None, thermal=None,
                   watchdog=None):
        miner = {
            "name": "t1", "ip": "10.0.0.1", "mode": mode,
            "corewatch": corewatch or {"enabled": False},
            "hashrate_watchdog": watchdog or config(confirm_checks=5),
        }
        if thermal:
            miner["thermal"] = thermal
        raw = {
            "status_dir": tempfile.mkdtemp(),
            "snapshot_dir": tempfile.mkdtemp(),
            "curve_dir": tempfile.mkdtemp(),
            "history_dir": tempfile.mkdtemp(),
            "miners": [miner],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                         delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            cfg = load_config(path)
        finally:
            os.unlink(path)
        tuner = MinerTuner(cfg["miners"][0], cfg["global"],
                           Alerter(cfg["global"]["status_dir"]))
        tuner.api = mock.Mock()
        tuner.api.restart.return_value = True
        return tuner

    def test_core_backoff_beats_low_hashrate_suspicion(self):
        tuner = self.make_tuner(corewatch={
            "enabled": True, "num_cores": 8, "window_s": 60.0,
            "min_results": 8, "min_silent_run": 3})
        tuner.freq = 600
        for _ in range(2):
            for core in range(5):  # cores 5..7 never report
                tuner.watcher.add(core, asic_id=0)
        self.assertTrue(tuner.watcher.health().degraded)
        # v2.4.4 (R1-5): the backoff needs the reported pair.
        sample = info(hash_1m=700, hash_10m=700, expected=1000,
                      frequency=600, coreVoltage=1150)
        self.assertTrue(tuner._protective_checks(sample))
        self.assertLess(tuner.freq, 600)  # the targeted backoff did run
        tuner.api.restart.assert_not_called()

    def test_thermal_backoff_beats_low_hashrate_suspicion(self):
        tuner = self.make_tuner(
            mode="thermal",
            thermal={"target_temp": 60, "hysteresis_c": 2})
        tuner.freq = 600
        tuner._last_climb = time.monotonic() - 10**6  # bypass the settle dwell
        sample = info(hash_1m=700, hash_10m=700, expected=1000,
                      frequency=600, coreVoltage=1150)
        sample["temp"] = 66
        self.assertTrue(tuner._protective_checks(sample))
        self.assertLess(tuner.freq, 600)
        tuner.api.restart.assert_not_called()

    def test_hashrate_watchdog_still_runs_last_and_restarts(self):
        tuner = self.make_tuner(watchdog=config(confirm_checks=1))
        sample = info(hash_1m=700, hash_10m=700, expected=1000)
        self.assertTrue(tuner._protective_checks(sample))
        tuner.api.restart.assert_called_once_with()

    def test_candidate_still_pauses_tuning_without_other_fault(self):
        tuner = self.make_tuner()
        sample = info(hash_1m=700, hash_10m=700, expected=1000)
        self.assertTrue(tuner._protective_checks(sample))
        tuner.api.restart.assert_not_called()
        self.assertEqual(tuner.hashrate_watchdog.status()["low_hashrate_checks"],
                         1)


if __name__ == "__main__":
    unittest.main()
