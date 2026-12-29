"""v2.0 three-zone VR regulation: zones, resume and anti-oscillation."""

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


def readings(**overrides):
    values = {
        "temp": 50, "vrTemp": 50, "power": 15, "voltage": 5000,
        "frequency": 800, "coreVoltage": 1180,
        "hashRate": 1600, "hashRate_1m": 1600,
        "expectedHashrate": 1632,
        "sharesAccepted": 100, "sharesRejected": 0,
    }
    values.update(overrides)
    return values


class TestZones(unittest.TestCase):

    def test_green_below_freeze_allows_ascent(self):
        t = make_tuner()
        self.assertFalse(t._check_safety(readings(vrTemp=81)))
        self.assertEqual(t._vr_zone, "green")
        self.assertFalse(t._vr_ascent_blocked())

    def test_orange_freezes_ascent_without_backoff(self):
        t = make_tuner()
        t.freq = 800.0
        t._last_climb = time.monotonic() - 10**6
        self.assertFalse(t._check_safety(readings(vrTemp=82)))
        self.assertEqual(t._vr_zone, "orange")
        self.assertTrue(t._vr_freeze_hold)
        self.assertTrue(t._vr_ascent_blocked())
        self.assertEqual(t.freq, 800.0)
        t.api.patch_settings.assert_not_called()

    def test_orange_blocks_climb_even_with_healthy_hashrate(self):
        t = make_tuner()
        t.freq = 700.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=84, frequency=700,
                                 expectedHashrate=1430))
        t._performance_tuning(readings(vrTemp=84, frequency=700,
                          hashRate=1430, hashRate_1m=1430,
                          expectedHashrate=1430))
        self.assertEqual(t.freq, 700.0)
        t.api.patch_settings.assert_not_called()

    def test_red_backs_off_and_arms_resume(self):
        t = make_tuner()
        t.freq = 800.0
        t._last_climb = time.monotonic() - 10**6
        self.assertTrue(t._check_safety(readings(vrTemp=85)))
        self.assertEqual(t.freq, 775.0)
        self.assertTrue(t._vr_resume_pending)
        self.assertIsNone(t._vr_stable_since)
        self.assertTrue(t._vr_ascent_blocked())

    def test_red_cascade_keeps_backing_off(self):
        t = make_tuner()
        t.freq = 850.0
        t._last_climb = time.monotonic() - 10**6
        # v2.1.2: the cascade still cuts -25 MHz per step while the VR stays
        # over the ceiling, but successive steps are spaced by settle_s so
        # the temperature can stabilise between two cuts.
        # v2.4.3: the telemetry frequency must match the internal target
        # here so this test keeps exercising the cascade SPACING; the
        # divergence case (reported < internal) has its own v2.4.3 tests.
        self.assertTrue(t._check_safety(readings(vrTemp=86, frequency=850)))
        self.assertEqual(t.freq, 825.0)
        # Inside the stabilisation pause: watchdog keeps firing, no cut.
        self.assertTrue(t._check_safety(readings(vrTemp=86, frequency=825)))
        self.assertEqual(t.freq, 825.0)
        # Once the pause has elapsed: the next cascade step fires.
        t._last_hard_backoff -= 10**6
        self.assertTrue(t._check_safety(readings(vrTemp=86, frequency=825)))
        self.assertEqual(t.freq, 800.0)

    def test_red_never_raises_voltage(self):
        t = make_tuner()
        t.freq, t.volt = 850.0, 1200.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=90))
        self.assertLessEqual(t.volt, 1200.0)


class TestResume(unittest.TestCase):

    def test_resume_requires_continuous_green_stability(self):
        t = make_tuner()
        t.freq = 800.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=85))
        self.assertTrue(t._vr_resume_pending)

        # Green again: the stability timer starts but climbing stays frozen.
        with mock.patch("bitaxe_autotune.tuner.time.monotonic") as now:
            now.return_value = 1000.0
            self.assertFalse(t._check_safety(readings(vrTemp=79)))
            self.assertEqual(t._vr_stable_since, 1000.0)
            self.assertTrue(t._vr_ascent_blocked())

            # v2.1.1: the default resume wait is the settle dwell
            # (resume_stability_s = 90 s), not the 30 min of v2.0.
            # 89 s: still pending.
            now.return_value = 1000.0 + 89
            t._check_safety(readings(vrTemp=79))
            self.assertTrue(t._vr_resume_pending)

            # 90 s: resume with a fresh baseline.
            t._best_climb_pair = (800.0, 1180.0)
            now.return_value = 1000.0 + 90
            t._check_safety(readings(vrTemp=79))
            self.assertFalse(t._vr_resume_pending)
            self.assertFalse(t._vr_ascent_blocked())
            self.assertIsNone(t._best_climb_pair)

    def test_any_orange_reading_resets_the_timer(self):
        t = make_tuner()
        t.freq = 800.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=85))
        with mock.patch("bitaxe_autotune.tuner.time.monotonic") as now:
            now.return_value = 1000.0
            t._check_safety(readings(vrTemp=79))
            self.assertEqual(t._vr_stable_since, 1000.0)
            now.return_value = 1000.0 + 50
            t._check_safety(readings(vrTemp=79))
            # One orange reading restarts the whole wait.
            t._check_safety(readings(vrTemp=83))
            self.assertIsNone(t._vr_stable_since)
            self.assertTrue(t._vr_resume_pending)
            # Green again: the timer starts over from scratch and the
            # full 90 s must elapse uninterrupted.
            now.return_value = 1000.0 + 60
            t._check_safety(readings(vrTemp=79))
            self.assertEqual(t._vr_stable_since, 1000.0 + 60)
            now.return_value = 1000.0 + 60 + 89
            t._check_safety(readings(vrTemp=79))
            self.assertTrue(t._vr_resume_pending)
            now.return_value = 1000.0 + 60 + 90
            t._check_safety(readings(vrTemp=79))
            self.assertFalse(t._vr_resume_pending)

    def test_invalid_vr_reading_does_not_count_as_green(self):
        t = make_tuner()
        t.freq = 800.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=85))
        with mock.patch("bitaxe_autotune.tuner.time.monotonic") as now:
            now.return_value = 1000.0
            t._check_safety(readings(vrTemp=79))
            self.assertEqual(t._vr_stable_since, 1000.0)
            t._check_safety(readings(vrTemp=None))
            self.assertIsNone(t._vr_stable_since)


class TestAntiOscillation(unittest.TestCase):

    def test_repeated_backoffs_from_same_pair_trigger_cooldown(self):
        t = make_tuner()
        t._last_climb = time.monotonic() - 10**6
        for _ in range(3):
            t.freq, t.volt = 800.0, 1180.0
            # v2.4.4 (R1-6): the anti-oscillation guard counts only REAL
            # backoffs; bypass the hard-backoff dwell each iteration.
            t._last_hard_backoff = -10**6
            t._check_safety(readings(vrTemp=86))
        self.assertGreater(t._vr_cooldown_until, time.monotonic())
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("vr_anti_oscillation", codes)
        # Even back in the green zone, the cooldown holds the lower step.
        self.assertFalse(t._check_safety(readings(vrTemp=70)))
        self.assertTrue(t._vr_ascent_blocked())

    def test_cooldown_expires(self):
        t = make_tuner()
        t._last_climb = time.monotonic() - 10**6
        for _ in range(3):
            t.freq, t.volt = 800.0, 1180.0
            # v2.4.4 (R1-6): the anti-oscillation guard counts only REAL
            # backoffs; bypass the hard-backoff dwell each iteration.
            t._last_hard_backoff = -10**6
            t._check_safety(readings(vrTemp=86))
        t._vr_resume_pending = False  # isolate the cooldown effect
        with mock.patch("bitaxe_autotune.tuner.time.monotonic") as now:
            now.return_value = t._vr_cooldown_until - 1
            self.assertTrue(t._vr_ascent_blocked())
            now.return_value = t._vr_cooldown_until + 1
            self.assertFalse(t._vr_ascent_blocked())

    def test_different_pairs_do_not_trigger_cooldown(self):
        t = make_tuner()
        t._last_climb = time.monotonic() - 10**6
        # Cascade from red readings: each backoff starts from a new pair.
        t.freq, t.volt = 850.0, 1180.0
        for _ in range(3):
            t._last_hard_backoff = -10**6
            t._check_safety(readings(vrTemp=86))
        self.assertLessEqual(t._vr_cooldown_until, time.monotonic())
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertNotIn("vr_anti_oscillation", codes)


class TestStatus(unittest.TestCase):

    def test_status_exposes_vr_regulation_block(self):
        t = make_tuner()
        t.freq = 800.0
        t._last_climb = time.monotonic() - 10**6
        t._check_safety(readings(vrTemp=83))
        status = t._write_status(readings(vrTemp=83), None)
        block = status["vr_regulation"]
        self.assertEqual(block["zone"], "orange")
        self.assertEqual(block["vr_freeze_c"], 82)
        self.assertTrue(block["ascent_blocked"])
        json.dumps(status)


if __name__ == "__main__":
    unittest.main()
