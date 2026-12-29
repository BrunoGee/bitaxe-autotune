"""v1.4.5: learned voltage curve, flatline confirmation, reject rate."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner, pick_hashrate
from bitaxe_autotune.vcurve import VoltageCurve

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
                  "snapshot_dir": tempfile.mkdtemp(),
                  "curve_dir": tempfile.mkdtemp()}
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
              "frequency": 800, "coreVoltage": 1150, "hashRate": 2000,
              "hashRate_1m": 2000, "expectedHashrate": 1600,
              "sharesAccepted": 100, "sharesRejected": 0}
    values.update(overrides)
    return values


class TestVoltageCurve(unittest.TestCase):
    """The learned curve itself (pure, file-backed)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "miner.json")

    def test_confirm_keeps_lowest_voltage(self):
        curve = VoltageCurve(self.path, "m")
        curve.confirm(600, 1200)
        curve.confirm(600, 1160)
        self.assertEqual(curve.volt_for(600), 1160)
        # a higher confirmation does not raise the learned point
        curve.confirm(600, 1200)
        self.assertEqual(curve.volt_for(600), 1160)

    def test_persistence_across_restart(self):
        curve = VoltageCurve(self.path, "m")
        curve.confirm(525, 1150)
        curve.confirm(725, 1170)
        again = VoltageCurve(self.path, "m")
        self.assertEqual(again.volt_for(525), 1150)
        self.assertEqual(again.volt_for(725), 1170)

    def test_mark_unstable_invalidates_point(self):
        curve = VoltageCurve(self.path, "m")
        curve.confirm(600, 1160)
        curve.mark_unstable(600, 1160)
        self.assertIsNone(curve.volt_for(600))
        # the failed voltage and everything BELOW it (undervolt) is
        # refused; only a voltage ABOVE the failure can be confirmed
        self.assertFalse(curve.confirm(600, 1160))
        self.assertFalse(curve.confirm(600, 1120))
        self.assertTrue(curve.confirm(600, 1200))
        self.assertEqual(curve.volt_for(600), 1200)

    def test_mark_unstable_at_or_above_point_invalidates_it(self):
        # conservative: an instability observed at or above a confirmed
        # point means the point can no longer be trusted
        curve = VoltageCurve(self.path, "m")
        curve.confirm(600, 1160)
        curve.mark_unstable(600, 1200)
        self.assertIsNone(curve.volt_for(600))

    def test_mark_unstable_below_point_keeps_it(self):
        # a failure BELOW a confirmed higher point does not invalidate
        # the point (it was proven at a safer voltage)
        curve = VoltageCurve(self.path, "m")
        curve.confirm(600, 1200)
        curve.mark_unstable(600, 1160)
        self.assertEqual(curve.volt_for(600), 1200)

    def test_fail_at_tracks_the_highest_failure(self):
        curve = VoltageCurve(self.path, "m")
        curve.mark_unstable(600, 1160)
        curve.mark_unstable(600, 1200)
        # 1180 is below the highest observed failure: refused
        self.assertFalse(curve.confirm(600, 1180))
        self.assertTrue(curve.confirm(600, 1220))

    def test_unknown_frequency_returns_none(self):
        curve = VoltageCurve(self.path, "m")
        curve.confirm(600, 1160)
        self.assertIsNone(curve.volt_for(625))  # no interpolation

    def test_corrupt_file_starts_empty(self):
        with open(self.path, "w") as fh:
            fh.write("{not json")
        curve = VoltageCurve(self.path, "m")
        self.assertIsNone(curve.volt_for(600))

    def test_divergence_mv(self):
        curve = VoltageCurve(self.path, "m")
        curve.confirm(600, 1160)
        self.assertEqual(curve.divergence_mv(600, 1300), 140)
        self.assertEqual(curve.divergence_mv(625, 1300), 0)  # unknown


class TestCurveIntegration(unittest.TestCase):
    """The tuner using the curve: jump, drop, divergence, confirm."""

    def test_start_pair_seeds_the_curve(self):
        t = make_tuner()
        self.assertIsNotNone(t.curve)
        self.assertEqual(t.curve.volt_for(t.cfg["start"]["frequency"]),
                         t.cfg["start"]["coreVoltage"])

    def test_curve_disabled(self):
        t = make_tuner({"tuning": {"curve_enabled": False}})
        self.assertIsNone(t.curve)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_climb_jumps_to_proven_voltage(self):
        t = make_tuner()
        t.freq, t.volt = 600, 1160
        t.curve.confirm(625, 1190)
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236))
        # climbed 600 -> 625 and jumped straight to the proven 1190 mV
        self.assertEqual((t.freq, t.volt), (625, 1190))

    def test_fresh_tuner_timers_are_in_the_past(self):
        # time.monotonic() counts from boot: initialising these timers to
        # 0.0 made a freshly booted host look like it had just climbed and
        # just restarted, delaying the first climb (climb_interval_s) and a
        # silent-core restart (core_restart_cooldown_s) for no reason.
        t = make_tuner()
        now = time.monotonic()
        self.assertLess(t._last_climb, now - 86400)
        self.assertLess(t._last_core_restart, now - 86400)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_climb_is_allowed_on_a_freshly_booted_host(self):
        # Host uptime below climb_interval_s: the very first climb must not
        # be suppressed by the settle/interval gates.
        t = make_tuner()
        t.freq, t.volt = 600, 1160
        t.curve.confirm(625, 1190)
        with mock.patch("bitaxe_autotune.tuner.time.monotonic",
                        return_value=50.0):
            t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236))
        self.assertEqual((t.freq, t.volt), (625, 1190))

    def test_backoff_drops_to_proven_voltage(self):
        t = make_tuner()
        t.freq, t.volt = 650, 1250
        t.curve.confirm(625, 1190)
        t._backoff_freq("test", info={"frequency": 650,
                                      "coreVoltage": 1250})
        self.assertEqual((t.freq, t.volt), (625, 1190))

    def test_backoff_without_curve_point_still_steps(self):
        t = make_tuner()
        t.freq, t.volt = 650, 1250
        t._backoff_freq("test", info={"frequency": 650,
                                      "coreVoltage": 1250})
        self.assertEqual((t.freq, t.volt), (625, 1230))  # -25 MHz, -20 mV

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_divergence_drops_inherited_overvolt(self):
        t = make_tuner()
        t.freq, t.volt = 600, 1300
        t.curve.confirm(600, 1160)  # proven stable far lower
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236))
        self.assertEqual((t.freq, t.volt), (600, 1160))

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_divergence_respects_start_voltage_floor(self):
        t = make_tuner()
        t.freq, t.volt = 600, 1300
        # start voltage is 1150: even a curve point below it is floored
        t.curve.points[600] = {"volt": 1000, "hits": 1,
                                "confirmed_at": time.time()}
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236))
        self.assertEqual(t.volt, 1150)

    def test_divergence_never_loops_when_floored(self):
        # regression: with the start floor above the curve point, the
        # divergence must not re-PATCH the same pair every cycle.
        # _last_climb = now isolates the divergence path (no climb, no
        # confirm) so only a divergence PATCH could fire.
        t = make_tuner()
        t.freq, t.volt = 600, 1150  # already AT the start floor
        t.curve.points[600] = {"volt": 1000, "hits": 1,
                                "confirmed_at": time.time()}
        for _ in range(5):
            t._last_climb = time.monotonic()
            t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236))
        self.assertEqual(t.volt, 1150)
        t.api.patch_settings.assert_not_called()

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_divergence_fires_once_then_stops(self):
        # a real divergence drops once, then the gap is gone
        t = make_tuner()
        t.freq, t.volt = 600, 1300
        t.curve.confirm(600, 1160)
        for _ in range(5):
            t._last_climb = time.monotonic()
            t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236))
        self.assertEqual(t.volt, 1160)
        self.assertEqual(t.api.patch_settings.call_count, 1)

    def test_unwritable_curve_dir_disables_curve_without_crashing(self):
        # regression: an OSError on the curve dir must not kill the daemon
        blocker = tempfile.NamedTemporaryFile(delete=False)
        blocker.close()
        try:
            t = make_tuner(global_overrides={"curve_dir": blocker.name})
            self.assertIsNone(t.curve)
        finally:
            os.unlink(blocker.name)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_stable_dwell_confirms_the_pair(self):
        t = make_tuner()
        t.freq, t.volt = 600, 1160
        t._last_climb = time.monotonic() - 200  # settle window elapsed
        t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236))
        self.assertEqual(t.curve.volt_for(600), 1160)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_instability_marks_the_pair_unstable(self):
        t = make_tuner()
        t.freq, t.volt = 600, 1160
        t.curve.confirm(600, 1160)
        t._last_climb = time.monotonic() - 10**6
        # hashrate 900 << 0.92 * 1236 expected -> unstable
        t._performance_tuning(readings(hashRate_1m=900, expectedHashrate=1236))
        self.assertIsNone(t.curve.volt_for(600))

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_divergence_skipped_while_unstable(self):
        t = make_tuner()
        t.freq, t.volt = 600, 1200  # below the 1300 mV ceiling
        t.curve.confirm(600, 1160)
        t._last_climb = time.monotonic() - 10**6
        # unstable: support raises voltage, divergence must NOT fire
        t._performance_tuning(readings(hashRate_1m=900, expectedHashrate=1236))
        self.assertEqual(t.volt, 1220)  # support bump, not a curve drop


class TestFlatlineConfirmation(unittest.TestCase):

    def test_identical_raw_confirms_and_restarts(self):
        t = make_tuner({"tuning": {"hang_identical_reads": 2,
                                   "hang_confirm_readings": 3,
                                   "hang_confirm_interval_s": 0}})
        t._ever_positive_hashrate = True
        t.api.get_info.return_value = {"hashRate": 100.0}
        info = {"hashRate_1m": 100.0}
        t._check_hang(info)
        t._check_hang(info)
        t.api.restart.assert_called_once()

    def test_varying_raw_cancels_the_restart(self):
        t = make_tuner({"tuning": {"hang_identical_reads": 2,
                                   "hang_confirm_readings": 3,
                                   "hang_confirm_interval_s": 0}})
        t._ever_positive_hashrate = True
        t.api.get_info.side_effect = [
            {"hashRate": 100.0}, {"hashRate": 100.0}, {"hashRate": 137.5}]
        info = {"hashRate_1m": 100.0}
        t._check_hang(info)
        t._check_hang(info)
        t.api.restart.assert_not_called()
        # the smoothed value just looked frozen: the miner is healthy

    def test_unreachable_during_confirmation_cancels(self):
        t = make_tuner({"tuning": {"hang_identical_reads": 2,
                                   "hang_confirm_readings": 3,
                                   "hang_confirm_interval_s": 0}})
        t._ever_positive_hashrate = True
        t.api.get_info.return_value = None
        info = {"hashRate_1m": 100.0}
        t._check_hang(info)
        t._check_hang(info)
        t.api.restart.assert_not_called()

    def test_confirmation_disabled_restores_old_behaviour(self):
        t = make_tuner({"tuning": {"hang_identical_reads": 2,
                                   "hang_confirm_readings": 1}})
        t._ever_positive_hashrate = True
        info = {"hashRate_1m": 100.0}
        t._check_hang(info)
        t._check_hang(info)
        t.api.restart.assert_called_once()
        t.api.get_info.assert_not_called()


class TestRejectRate(unittest.TestCase):

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_high_rejection_rate_flags_and_supports(self):
        t = make_tuner()
        t._check_rejects(readings(sharesAccepted=100, sharesRejected=0))
        # 10 rejected out of 100 new shares = 10% >> 1.5%
        t._check_rejects(readings(sharesAccepted=190, sharesRejected=10))
        self.assertTrue(t._rejects_unstable)
        # _climb must treat it as instability even with a good hashrate
        t.freq, t.volt = 600, 1160
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(hashRate_1m=2000, expectedHashrate=1236,
                          sharesAccepted=190, sharesRejected=10))
        self.assertEqual(t.volt, 1180)  # support bump

    def test_healthy_rate_clears_the_flag(self):
        # reject_confirm_cycles=1 : sémantique legacy "1 intervalle suffit"
        # (le défaut v2.4 = 3 est couvert dans test_v240.py)
        t = make_tuner({"regulation": {"reject_confirm_cycles": 1}})
        t._check_rejects(readings(sharesAccepted=100, sharesRejected=0))
        t._check_rejects(readings(sharesAccepted=190, sharesRejected=10))
        self.assertTrue(t._rejects_unstable)
        t._check_rejects(readings(sharesAccepted=290, sharesRejected=11))
        self.assertFalse(t._rejects_unstable)

    def test_counter_reset_rebaselines_silently(self):
        t = make_tuner()
        t._check_rejects(readings(sharesAccepted=1000, sharesRejected=50))
        # miner reboot: counters went backwards
        t._check_rejects(readings(sharesAccepted=5, sharesRejected=0))
        self.assertFalse(t._rejects_unstable)

    def test_too_few_shares_is_ignored(self):
        t = make_tuner()
        t._check_rejects(readings(sharesAccepted=100, sharesRejected=0))
        # only 2 shares in the interval: not conclusive
        t._check_rejects(readings(sharesAccepted=101, sharesRejected=1))
        self.assertFalse(t._rejects_unstable)

    def test_disabled_by_zero_threshold(self):
        t = make_tuner({"tuning": {"reject_rate_warn_pct": 0}})
        t._check_rejects(readings(sharesAccepted=100, sharesRejected=0))
        t._check_rejects(readings(sharesAccepted=190, sharesRejected=10))
        self.assertFalse(t._rejects_unstable)


if __name__ == "__main__":
    unittest.main()
