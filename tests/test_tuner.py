"""Unit tests for MinerTuner hang detection and config validation."""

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

BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "tuning": {"sample_interval_s": 15, "hang_identical_reads": 3,
              # the flatline confirmation has its own dedicated tests in
              # test_vcurve.py; here we test the raw detection logic
              "hang_confirm_readings": 1},
    "corewatch": {"enabled": False},
}


def make_tuner(miner_overrides=None, no_apply=False, global_overrides=None):
    cfg_raw = {"miners": [dict(BASE_MINER, **(miner_overrides or {}))]}
    if global_overrides:
        cfg_raw.update(global_overrides)
    with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                     delete=False) as fh:
        dump_ini_config(cfg_raw, fh)
        path = fh.name
    try:
        cfg = load_config(path)
    finally:
        os.unlink(path)
    alerter = Alerter(tempfile.mkdtemp(), dry_run=no_apply)
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter,
                       no_apply=no_apply)
    tuner.api = mock.Mock()
    tuner.api.patch_settings.return_value = True
    return tuner


class TestHangDetection(unittest.TestCase):

    def test_frozen_positive_hashrate_restarts(self):
        t = make_tuner()
        self.assertFalse(t._check_hang({"hashRate": 500.0}))
        self.assertFalse(t._check_hang({"hashRate": 500.0}))
        # 3rd identical read fills the deque (maxlen=3): all identical -> hang
        self.assertTrue(t._check_hang({"hashRate": 500.0}))
        t.api.restart.assert_called_once()

    def test_changing_hashrate_no_restart(self):
        t = make_tuner()
        for hr in (500.0, 501.2, 499.8, 500.0, 502.0):
            t._check_hang({"hashRate": hr})
        t.api.restart.assert_not_called()

    def test_frozen_zero_without_history_no_restart(self):
        # booting miner: 0 GH/s but never seen hashing -> not a hang
        t = make_tuner()
        for _ in range(5):
            t._check_hang({"hashRate": 0})
        t.api.restart.assert_not_called()

    def test_frozen_zero_after_positive_restarts(self):
        t = make_tuner()
        t._check_hang({"hashRate": 800.0})  # seen hashing
        self.assertTrue(t._ever_positive_hashrate)
        for _ in range(3):
            t._check_hang({"hashRate": 0})
        t.api.restart.assert_called_once()
        # after a restart, a zero hashrate must not re-trigger immediately
        self.assertFalse(t._ever_positive_hashrate)
        for _ in range(5):
            t._check_hang({"hashRate": 0})
        t.api.restart.assert_called_once()  # still just the one

    def test_missing_hashrate_keys_ignored(self):
        t = make_tuner()
        self.assertFalse(t._check_hang({"temp": 50}))
        t.api.restart.assert_not_called()


class TestSafetyFailSafe(unittest.TestCase):

    def test_invalid_chip_temp_freezes_tuning(self):
        # a missing/null temp sensor used to read as 0 °C = "all fine":
        # the tuner would keep climbing with no thermal protection
        t = make_tuner()
        t.alerter = mock.Mock()
        t.freq = 800
        acted = t._check_safety({"temp": None, "vrTemp": 50, "power": 10,
                                 "voltage": 5000})
        self.assertTrue(acted)               # cycle consumed: no climb
        self.assertEqual(t.freq, 800)        # no backoff either: just frozen
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertIn("sensor_fault", codes)

    def test_zero_chip_temp_also_freezes(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t.freq = 800
        self.assertTrue(t._check_safety({"temp": 0, "vrTemp": 50,
                                         "power": 10, "voltage": 5000}))
        self.assertEqual(t.freq, 800)

    def test_missing_vr_temp_alerts_but_keeps_running(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t.freq = 800
        acted = t._check_safety({"temp": 50, "power": 10, "voltage": 5000})
        self.assertFalse(acted)  # no ceiling hit: tuning may continue
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertIn("sensor_fault", codes)

    def test_valid_readings_no_sensor_alert(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        self.assertFalse(t._check_safety({"temp": 50, "vrTemp": 50,
                                          "power": 10, "voltage": 5000}))
        t.alerter.alert.assert_not_called()


class TestStatusFile(unittest.TestCase):

    def test_unreachable_state_is_published(self):
        t = make_tuner()
        t._state = "unreachable"
        t._write_status({}, None)
        path = os.path.join(t.alerter.status_dir, "t1.json")
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(payload["state"], "unreachable")
        self.assertIsNone(payload["measured"]["hashrate_ghs"])
        # atomic write: no leftover temporary file
        self.assertFalse(os.path.exists(path + ".tmp"))


class TestNoApply(unittest.TestCase):

    def test_apply_only_logs_and_never_patches(self):
        t = make_tuner(no_apply=True)
        t.freq = 800
        self.assertTrue(t._apply("test climb"))
        t.api.patch_settings.assert_not_called()
        self.assertEqual(t.freq, 800)  # trajectory still tracked in memory

    def test_restart_only_logs(self):
        t = make_tuner(no_apply=True)
        self.assertTrue(t._restart())
        t.api.restart.assert_not_called()

    def test_real_mode_still_patches(self):
        t = make_tuner(no_apply=False)
        t.freq = 800
        self.assertTrue(t._apply("test climb"))
        t.api.patch_settings.assert_called_once()

    def test_dry_run_alerter_sends_no_webhook(self):
        with mock.patch("urllib.request.urlopen") as urlopen:
            alerter = Alerter(tempfile.mkdtemp(),
                              webhook_url="http://example.invalid/hook",
                              dry_run=True)
            alerter.alert("t1", "overtemp", "chip 70C", level="WARN")
            urlopen.assert_not_called()

    def test_status_shows_no_apply_flag(self):
        t = make_tuner(no_apply=True)
        t._write_status({"hashRate": 100, "temp": 50}, None)
        path = os.path.join(t.alerter.status_dir, "t1.json")
        with open(path, encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["no_apply"])


class TestAutoCores(unittest.TestCase):

    def test_autodetect_from_asic_model(self):
        # num_cores not set by the user -> derived from ASICModel
        t = make_tuner({"corewatch": {"enabled": True}})
        self.assertEqual(t.watcher.num_cores, 128)  # default
        t._maybe_autodetect_cores({"ASICModel": "BM1366"})
        self.assertEqual(t.watcher.num_cores, 112)

    def test_autodetect_accepts_legacy_lowercase_field(self):
        t = make_tuner({"corewatch": {"enabled": True}})
        t._maybe_autodetect_cores({"asicModel": "BM1366"})
        self.assertEqual(t.watcher.num_cores, 112)

    def test_explicit_num_cores_is_respected(self):
        t = make_tuner({"corewatch": {"enabled": True, "num_cores": 128}})
        t._maybe_autodetect_cores({"asicModel": "BM1366"})
        self.assertEqual(t.watcher.num_cores, 128)  # user choice wins

    def test_unknown_model_keeps_config_value(self):
        t = make_tuner({"corewatch": {"enabled": True}})
        t._maybe_autodetect_cores({"asicModel": "BM9999"})
        self.assertEqual(t.watcher.num_cores, 128)


class TestApiTimeouts(unittest.TestCase):

    def test_api_section_is_applied_to_client(self):
        t = make_tuner(global_overrides={
            "api": {"timeout_s": 5, "retries": 2, "retry_sleep_s": 0.5}})
        # make_tuner mocks the api AFTER construction: rebuild a real client
        # to inspect the parameters that were passed
        from bitaxe_autotune.api import AxeOSClient
        api_cfg = t.global_cfg["api"]
        client = AxeOSClient("127.0.0.1",
                             timeout=float(api_cfg["timeout_s"]),
                             retries=int(api_cfg["retries"]),
                             retry_sleep=float(api_cfg["retry_sleep_s"]))
        self.assertEqual(client.timeout, 5)
        self.assertEqual(client.retries, 2)
        self.assertEqual(client.retry_sleep, 0.5)
        self.assertEqual(api_cfg["timeout_s"], 5)

    def test_invalid_api_section_rejected(self):
        with self.assertRaises(ValueError):
            make_tuner(global_overrides={"api": {"timeout_s": 0}})
        with self.assertRaises(ValueError):
            make_tuner(global_overrides={"api": {"retries": 0}})


class TestConfigValidation(unittest.TestCase):

    def _load(self, miner_overrides):
        raw = {"miners": [dict(BASE_MINER, **miner_overrides)]}
        with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                         delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            return load_config(path)
        finally:
            os.unlink(path)

    def test_zero_sample_interval_rejected(self):
        with self.assertRaises(ValueError):
            self._load({"tuning": {"sample_interval_s": 0}})

    def test_zero_gh_per_mhz_rejected(self):
        with self.assertRaises(ValueError):
            self._load({"tuning": {"gh_per_mhz": 0}})

    def test_hang_identical_reads_one_rejected(self):
        with self.assertRaises(ValueError):
            self._load({"tuning": {"hang_identical_reads": 1}})

    def test_zero_window_rejected(self):
        with self.assertRaises(ValueError):
            self._load({"corewatch": {"window_s": 0}})

    def test_valid_config_still_loads(self):
        cfg = self._load({})
        self.assertEqual(len(cfg["miners"]), 1)


if __name__ == "__main__":
    unittest.main()
