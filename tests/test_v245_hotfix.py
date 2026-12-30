"""Characterisation and regression tests for the v2.4.5 hotfix.

Run against main @ 76464bc before the fix: the two reject/mismatch actions
and the unrequested-reboot resync fail, while the safety boundaries pass.
"""

import time
import unittest
from unittest import mock

from bitaxe_autotune.performance import WindowResult

from test_v244 import make_tuner, readings, run_cycles, alert_codes


def _result(pair, average=1600.0):
    return WindowResult(
        pair=(float(pair[0]), float(pair[1])),
        average_ghs=float(average), minimum_ghs=float(average),
        maximum_ghs=float(average), expected_average_ghs=float(average),
        samples=4, duration_s=60.0, configured_window_s=60.0,
        source="1m", median_ghs=float(average))


def _seed_conform_pair(t, pair=(775.0, 1150.0)):
    """Give the real controller a known-good restore target."""
    t.performance.conform_pair = (float(pair[0]), float(pair[1]))
    t.performance.conform_result = _result(pair)
    t.performance.best_pair = (float(pair[0]), float(pair[1]))
    t.performance.best_result = _result(pair)
    t.performance.state = "ready"


def _confirmed_rejects(t, info):
    """Drive the real watchdog through its configured confirmation cycles."""
    t._check_rejects(dict(info, sharesAccepted=100, sharesRejected=0))
    for accepted, rejected in ((190, 10), (290, 20), (390, 30)):
        t._check_rejects(dict(info, sharesAccepted=accepted,
                              sharesRejected=rejected))
    if not t._rejects_unstable:
        raise AssertionError("the reject watchdog did not confirm the fault")


def _prepare_loop(t):
    """Keep the real uptime/restart path, with a fast and isolated loop."""
    t.tuning["sample_interval_s"] = 0.01
    t._initialize_base = mock.Mock()
    t._check_safety = mock.Mock(return_value=False)
    t._check_hang = mock.Mock(return_value=False)
    t._protective_checks = mock.Mock(return_value=False)
    t._post_restart_tuning_blocked = mock.Mock(return_value=True)
    t._tuning_step = mock.Mock()
    t._autonomy_update = mock.Mock(return_value=False)
    t._write_status = mock.Mock()


class TestV245RejectMismatch(unittest.TestCase):
    """Confirmed rejects must act without weakening the other holds."""

    def _mismatched(self, t, hold):
        t.freq, t.volt = 795.0, 1150.0
        _seed_conform_pair(t, (775.0, 1150.0))
        t._pair_mismatch_hold = hold
        t._pair_mismatch_streak = 9 if hold else 3
        t._last_climb = time.monotonic() - 10**6
        info = readings(frequency=525, coreVoltage=1150,
                        hashRate_1m=1200, expectedHashrate=1637)
        _confirmed_rejects(t, info)
        return info

    def test_confirmed_rejects_backoff_during_hold_then_release_on_match(self):
        t = make_tuner()
        info = self._mismatched(t, hold=True)

        t._performance_tuning(info)

        # The reported 525 MHz wins over the stale 795 MHz target. The
        # existing 25 MHz protective step gives 500 MHz, never a restore to
        # 775 MHz that could raise a genuinely external 525 MHz setting.
        self.assertEqual((t.freq, t.volt), (500.0, 1150.0))
        t.api.patch_settings.assert_called_once_with(1150.0, 500.0)
        self.assertTrue(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 0)
        self.assertEqual(t.performance.unstable_pair, (795.0, 1150.0))

        # The hold is released only when AxeOS confirms the new target.
        clean = dict(info, frequency=500, sharesAccepted=490,
                     sharesRejected=30)
        t._check_rejects(clean)
        t._performance_tuning(clean)
        self.assertFalse(t._pair_mismatch_hold)
        self.assertIn("performance_pair_resumed", alert_codes(t))
        t.api.patch_settings.assert_called_once_with(1150.0, 500.0)

    def test_confirmed_rejects_act_before_hold_latches(self):
        t = make_tuner()
        info = self._mismatched(t, hold=False)

        t._performance_tuning(info)

        self.assertEqual((t.freq, t.volt), (500.0, 1150.0))
        t.api.patch_settings.assert_called_once_with(1150.0, 500.0)
        self.assertFalse(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 0)

    def test_unconfirmed_rejects_do_not_override_pair_hold(self):
        t = make_tuner()
        t.freq, t.volt = 795.0, 1150.0
        t._pair_mismatch_hold = True
        t._pair_mismatch_streak = 9
        t._last_climb = time.monotonic() - 10**6
        info = readings(frequency=525, coreVoltage=1150)
        t._check_rejects(dict(info, sharesAccepted=100, sharesRejected=0))
        t._check_rejects(dict(info, sharesAccepted=190, sharesRejected=10))
        self.assertEqual(t._reject_confirm_count, 1)
        self.assertFalse(t._rejects_unstable)

        t._performance_tuning(info)

        t.api.patch_settings.assert_not_called()
        self.assertTrue(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 9)

    def test_failed_backoff_restores_target_and_preserves_hold(self):
        t = make_tuner()
        info = self._mismatched(t, hold=True)
        t.api.patch_settings.return_value = False

        t._performance_tuning(info)

        self.assertEqual((t.freq, t.volt), (795.0, 1150.0))
        t.api.patch_settings.assert_called_once_with(1150.0, 500.0)
        self.assertTrue(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 9)

    def test_existing_performance_hold_still_has_priority(self):
        t = make_tuner()
        info = self._mismatched(t, hold=True)
        t.performance.hold = True
        t.performance.hold_reason = "existing protective hold"

        t._performance_tuning(info)

        t.api.patch_settings.assert_not_called()
        self.assertEqual(t.performance.hold_reason,
                         "existing protective hold")

    def test_invalid_safety_telemetry_still_blocks_backoff(self):
        t = make_tuner()
        info = self._mismatched(t, hold=True)
        info["temp"] = None

        t._performance_tuning(info)

        t.api.patch_settings.assert_not_called()
        self.assertTrue(t._pair_mismatch_hold)

    def test_matching_pair_keeps_existing_conform_restore(self):
        t = make_tuner()
        t.freq, t.volt = 795.0, 1150.0
        _seed_conform_pair(t, (775.0, 1150.0))
        t._last_climb = time.monotonic() - 10**6
        info = readings(frequency=795, coreVoltage=1150,
                        hashRate_1m=1200, expectedHashrate=1637)
        _confirmed_rejects(t, info)

        t._performance_tuning(info)

        self.assertEqual((t.freq, t.volt), (775.0, 1150.0))
        t.api.patch_settings.assert_called_once_with(1150.0, 775.0)
        self.assertEqual(t.performance.unstable_pair, (795.0, 1150.0))


class TestV245RebootResync(unittest.TestCase):
    """An unrequested reboot adopts the actual pair, not a stale target."""

    def test_unrequested_uptime_drop_resyncs_target_and_measurements(self):
        t = make_tuner()
        _prepare_loop(t)
        t.freq, t.volt = 795.0, 1190.0
        t._base_volt = 1190.0
        t._pair_mismatch_hold = True
        t._pair_mismatch_streak = 8
        t._reject_confirm_count = 2
        t._rejects_unstable = True
        t._last_shares = (1000, 50)
        t._hashrate_hist.append(1234.0)
        t._best_climb_pair = (795.0, 1190.0)
        t.performance.best_pair = (795.0, 1190.0)
        first = readings(frequency=795, coreVoltage=1190,
                         uptimeSeconds=50000)
        rebooted = readings(frequency=525, coreVoltage=1150,
                            uptimeSeconds=5, sharesAccepted=5,
                            sharesRejected=0)

        run_cycles(t, [first, rebooted])

        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))
        self.assertEqual(t._base_volt, 1150.0)
        self.assertEqual(t._last_reported_pair, (525.0, 1150.0))
        self.assertFalse(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 0)
        self.assertFalse(t._post_restart_hold)
        self.assertFalse(t._restart_restore_pending)
        self.assertIsNone(t.performance.best_pair)
        self.assertIsNone(t._best_climb_pair)
        self.assertEqual(t._reject_confirm_count, 0)
        self.assertFalse(t._rejects_unstable)
        self.assertEqual(t._last_shares, (5, 0))
        t.api.patch_settings.assert_not_called()

    def test_requested_restart_still_restores_configured_start_pair(self):
        t = make_tuner()
        _prepare_loop(t)
        t.freq, t.volt = 795.0, 1190.0
        t._restart_requested_at = time.monotonic()
        t._resync_reported_pair_after_reboot = mock.Mock()
        first = readings(frequency=795, coreVoltage=1190,
                         uptimeSeconds=50000)
        rebooted = readings(frequency=600, coreVoltage=1200,
                            uptimeSeconds=5)

        run_cycles(t, [first, rebooted])

        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))
        self.assertTrue(t._post_restart_hold)
        self.assertIsNotNone(t._post_restart_restored_at)
        self.assertIsNone(t._restart_requested_at)
        t._resync_reported_pair_after_reboot.assert_not_called()
        t.api.patch_settings.assert_called_once_with(1150.0, 525.0)

    def test_invalid_reported_pair_does_not_resync(self):
        t = make_tuner()
        _prepare_loop(t)
        t.freq, t.volt = 795.0, 1190.0
        t._base_volt = 1190.0
        t._pair_mismatch_hold = True
        t._pair_mismatch_streak = 8
        first = readings(frequency=795, coreVoltage=1190,
                         uptimeSeconds=50000)
        rebooted = readings(frequency=None, coreVoltage=None,
                            uptimeSeconds=5)

        run_cycles(t, [first, rebooted])

        self.assertEqual((t.freq, t.volt, t._base_volt),
                         (795.0, 1190.0, 1190.0))
        self.assertTrue(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 8)
        t.api.patch_settings.assert_not_called()

    def test_pair_change_without_uptime_drop_does_not_resync(self):
        t = make_tuner()
        _prepare_loop(t)
        t.freq, t.volt = 795.0, 1190.0
        first = readings(frequency=795, coreVoltage=1190,
                         uptimeSeconds=50000)
        changed = readings(frequency=525, coreVoltage=1150,
                           uptimeSeconds=50001)

        run_cycles(t, [first, changed])

        self.assertEqual((t.freq, t.volt), (795.0, 1190.0))
        t.api.patch_settings.assert_not_called()

    def test_active_post_restart_recovery_is_not_replaced_by_resync(self):
        t = make_tuner()
        _prepare_loop(t)
        t.freq, t.volt = 795.0, 1190.0
        t._post_restart_hold = True
        t._post_restart_restored_at = time.monotonic()
        t._resync_reported_pair_after_reboot = mock.Mock()
        first = readings(frequency=795, coreVoltage=1190,
                         uptimeSeconds=50000)
        rebooted = readings(frequency=525, coreVoltage=1150,
                            uptimeSeconds=5)

        run_cycles(t, [first, rebooted])

        t._resync_reported_pair_after_reboot.assert_not_called()
        self.assertEqual((t.freq, t.volt), (795.0, 1190.0))
        self.assertTrue(t._post_restart_hold)
        t.api.patch_settings.assert_not_called()


if __name__ == "__main__":
    unittest.main()
