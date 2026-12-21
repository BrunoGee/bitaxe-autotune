"""Unit tests for MinerTuner hang detection and config validation."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner

BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "tuning": {"sample_interval_s": 15, "hang_identical_reads": 3},
    "corewatch": {"enabled": False},
}


def make_tuner(miner_overrides=None):
    cfg_raw = {"miners": [dict(BASE_MINER, **(miner_overrides or {}))]}
    with tempfile.NamedTemporaryFile("w", suffix=".json",
                                     delete=False) as fh:
        json.dump(cfg_raw, fh)
        path = fh.name
    try:
        cfg = load_config(path)
    finally:
        os.unlink(path)
    alerter = Alerter(tempfile.mkdtemp())
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter)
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


class TestConfigValidation(unittest.TestCase):

    def _load(self, miner_overrides):
        raw = {"miners": [dict(BASE_MINER, **miner_overrides)]}
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False) as fh:
            json.dump(raw, fh)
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
