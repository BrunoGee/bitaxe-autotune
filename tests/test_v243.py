"""v2.4.3 tests (issue #1, reported by maximevaulch): protective backoff
write confirmation, telemetry-based backoff base, backoff_freq_step
validation, fan write rollback and dwell-preserving boost budget."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner


BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "start": {"frequency": 525, "coreVoltage": 1150},
    "tuning": {"sample_interval_s": 15, "settle_s": 90,
               "hang_identical_reads": 3},
    "corewatch": {"enabled": False},
}


def make_tuner(miner_overrides=None):
    cfg_raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "miners": [dict(BASE_MINER, **(miner_overrides or {}))],
    }
    with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                     delete=False) as fh:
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
    tuner.api.patch_fields.return_value = True
    tuner.api.restart.return_value = True
    return tuner


def readings(**overrides):
    values = {
        "temp": 50, "vrTemp": 50, "power": 15, "voltage": 5000,
        "frequency": 800, "coreVoltage": 1180,
        "fanspeed": 20.0, "fanrpm": 3600, "minFanSpeed": 20,
        "temptarget": 59, "autofanspeed": 1,
        "hashRate": 1600, "hashRate_1m": 1600,
        "expectedHashrate": 1632,
        "sharesAccepted": 100, "sharesRejected": 0,
    }
    values.update(overrides)
    return values


class TestBackoffWriteConfirmation(unittest.TestCase):
    """Issue #1 point 1: a rejected protective write is unconfirmed."""

    def test_failed_backoff_restores_target_and_retries(self):
        t = make_tuner()
        t.freq = 825.0
        t._last_climb = time.monotonic() - 10**6
        t.api.patch_settings.return_value = False
        # Hot VR reading: the protective PATCH is rejected by the API.
        t._check_safety(readings(vrTemp=85, frequency=825))
        # The miner still runs 825: the internal target must be restored,
        # not shifted to 800 as if the write had succeeded.
        self.assertEqual(t.freq, 825.0)
        # The cooldown must NOT be armed: the next hot reading retries.
        before = t.api.patch_settings.call_count
        t._check_safety(readings(vrTemp=85, frequency=825))
        self.assertEqual(t.api.patch_settings.call_count, before + 1)
        self.assertEqual(t.freq, 825.0)

    def test_successful_backoff_still_arms_the_cooldown(self):
        t = make_tuner()
        t.freq = 825.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=85, frequency=825))
        self.assertEqual(t.freq, 800.0)
        # Inside the stabilisation pause the cascade holds the line.
        calls = t.api.patch_settings.call_count
        t._check_safety(readings(vrTemp=85, frequency=800))
        self.assertEqual(t.api.patch_settings.call_count, calls)
        self.assertEqual(t.freq, 800.0)


class TestBackoffUsesReportedFrequency(unittest.TestCase):
    """Issue #1 point 2: a stale internal target can never raise the
    actual frequency through a protective reduction."""

    def test_backoff_based_on_reported_not_stale_target(self):
        t = make_tuner()
        # Diverged state: internal target 850, miner actually reports 600
        # (e.g. after failed writes or an external change in climb mode).
        t.freq = 850.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=85, frequency=600))
        # 600 - 25 = 575: a real reduction, never 825 (an increase).
        self.assertEqual(t.freq, 575.0)
        sent = t.api.patch_settings.call_args[0]
        self.assertEqual(sent[1], 575.0)

    def test_backoff_without_any_known_frequency_refuses(self):
        """v2.4.4 (R1-5): no reported pair and no memorized pair: a
        protective backoff from a guessed frequency could RAISE the real
        one, so the backoff is refused with a sensor_fault alert."""
        t = make_tuner()
        t.freq = 850.0
        t._last_climb = time.monotonic() - 10**6
        backed = t._backoff_freq("test backoff", info={"frequency": None})
        self.assertFalse(backed)
        self.assertEqual(t.freq, 850.0)
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertIn("sensor_fault", codes)

    def test_backoff_falls_back_to_last_reported_pair(self):
        """v2.4.4 (R1-5): without a current reading, the backoff is
        computed from the last pair the run loop memorized."""
        t = make_tuner()
        t.freq = 850.0
        t._last_climb = time.monotonic() - 10**6
        t._last_reported_pair = (775.0, 1180.0)
        backed = t._backoff_freq("test backoff", info={"frequency": None})
        self.assertTrue(backed)
        # 775 - 25 = 750, never 825 (an increase from the stale target).
        self.assertEqual(t.freq, 750.0)


class TestBackoffStepValidation(unittest.TestCase):
    """Issue #1 point 3: backoff_freq_step must be strictly positive."""

    def test_zero_step_is_rejected(self):
        with self.assertRaises(ValueError):
            make_tuner({"corewatch": {"enabled": False,
                                      "backoff_freq_step": 0}})

    def test_negative_step_is_rejected(self):
        with self.assertRaises(ValueError):
            make_tuner({"corewatch": {"enabled": False,
                                      "backoff_freq_step": -25}})

    def test_positive_step_is_accepted(self):
        t = make_tuner({"corewatch": {"enabled": False,
                                      "backoff_freq_step": 25}})
        self.assertEqual(
            t.cw_cfg["backoff_freq_step"], 25.0)


class TestFanWriteConfirmation(unittest.TestCase):
    """Issue #1 point 4: a failed fan PATCH must not consume the boost."""

    def test_failed_fan_patch_rolls_back_and_retries(self):
        t = make_tuner()
        t._fan_startup_done = True
        t.api.patch_fields.return_value = False
        # Hot reading stages boost 1/2 (floor 20 -> 30).
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 30})
        t._fan_flush()
        # The write failed: the miner still runs a 20% floor, so the
        # internal floor and the boost budget must be restored.
        self.assertEqual(t._fan_floor, 20.0)
        self.assertEqual(t._fan_boosts_done, 0)
        self.assertIsNone(t._fan_undo)
        # The next hot reading can boost again (retry).
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 30})
        self.assertEqual(t._fan_boosts_done, 1)

    def test_failed_probe_patch_rolls_back_bundled_fan(self):
        t = make_tuner()
        t._fan_startup_done = True
        t.api.patch_settings.return_value = False
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 30})
        # A protective backoff bundles the staged floor in its PATCH.
        t.freq = 825.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=85, frequency=825))
        # Both the frequency target and the fan floor are unconfirmed.
        self.assertEqual(t.freq, 825.0)
        self.assertEqual(t._fan_floor, 20.0)
        self.assertEqual(t._fan_boosts_done, 0)

    def test_successful_fan_patch_clears_the_undo(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        t._fan_flush()
        self.assertEqual(t._fan_floor, 30.0)
        self.assertEqual(t._fan_boosts_done, 1)
        self.assertIsNone(t._fan_undo)


class TestFanDwellBudget(unittest.TestCase):
    """Issue #1 point 5: a dwell-blocked decrease keeps the boost budget."""

    def test_dwell_blocked_return_preserves_boost_budget(self):
        t = make_tuner()
        t._fan_startup_done = True
        # Boost 1: 20 -> 30.
        t._fan_evaluate(readings(temp=55.0, fanspeed=20.0))
        t._fan_flush()
        self.assertEqual(t._fan_floor, 30.0)
        # Boost 2: 30 -> 45.
        t._fan_evaluate(readings(temp=58.0, fanspeed=30.0))
        t._fan_flush()
        self.assertEqual(t._fan_floor, 45.0)
        self.assertEqual(t._fan_boosts_done, 2)
        # Two cool readings arm the return to baseline...
        t._fan_evaluate(readings(temp=50.0, fanspeed=45.0))
        t._fan_evaluate(readings(temp=50.0, fanspeed=45.0))
        # ...but the dwell blocks the decrease: the floor stays 45 and,
        # v2.4.3, the boost budget is NOT reset (no third boost later).
        self.assertEqual(t._fan_floor, 45.0)
        self.assertEqual(t._fan_boosts_done, 2)
        self.assertIsNone(t._fan_pending)
        # A hot reading inside the dwell cannot buy a third boost.
        t._fan_evaluate(readings(temp=58.0, fanspeed=45.0))
        self.assertEqual(t._fan_floor, 45.0)
        self.assertEqual(t._fan_boosts_done, 2)
        self.assertIsNone(t._fan_pending)

    def test_return_after_dwell_resets_the_budget(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=55.0, fanspeed=20.0))
        t._fan_flush()
        t._fan_evaluate(readings(temp=58.0, fanspeed=30.0))
        t._fan_flush()
        self.assertEqual(t._fan_boosts_done, 2)
        # The dwell elapses: the return to baseline now commits and the
        # boost budget resets, so a later hot episode can boost again.
        t._fan_floor_since -= 400
        t._fan_evaluate(readings(temp=50.0, fanspeed=45.0))
        t._fan_evaluate(readings(temp=50.0, fanspeed=45.0))
        self.assertEqual(t._fan_floor, 20.0)
        self.assertEqual(t._fan_boosts_done, 0)
        t._fan_evaluate(readings(temp=55.0, fanspeed=20.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 30})
        self.assertEqual(t._fan_boosts_done, 1)


if __name__ == "__main__":
    unittest.main()
