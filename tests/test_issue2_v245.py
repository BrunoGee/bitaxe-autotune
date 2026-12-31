"""Regression tests for GitHub issue #2, fixed in v2.4.5.

Each finding is reproduced before its fix. The lots cover findings 1 to 12:
HTTP and startup failures, safety gates, rail and efficiency recovery,
share accumulation, incomparable windows, zombie re-arming, sanitized
public status copies, whole-MHz targets, and distinct backoff results.
"""

import http.client
import http.server
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.api import AxeOSClient
from bitaxe_autotune.config import (
    build_config, load_config, public_config_copy, write_public_config)
from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.performance import (
    Decision, HashrateController, WindowResult)
from bitaxe_autotune.status import format_simple_status
from bitaxe_autotune.tuner import MinerTuner

from test_safety_v141 import make_tuner as make_validated_tuner
from test_safety_v141 import old_validated
from test_v244 import make_core_tuner, make_tuner, raw_config, readings


class _TruncatedHandler(http.server.BaseHTTPRequestHandler):
    """Announce a large JSON body, send only a prefix, then disconnect."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "500")
        self.end_headers()
        self.wfile.write(b'{"frequency":')
        self.wfile.flush()
        self.close_connection = True

    def log_message(self, *args):
        pass


class TestIssue2Finding1TruncatedHTTP(unittest.TestCase):
    def test_incomplete_read_is_retried_and_returns_none(self):
        server = http.server.HTTPServer(
            ("127.0.0.1", 0), _TruncatedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = AxeOSClient(
                f"127.0.0.1:{server.server_port}", timeout=1,
                retries=2, retry_sleep=0)
            self.assertIsNone(client.get_info())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_bad_status_line_is_retried_and_returns_none(self):
        client = AxeOSClient("127.0.0.1:1", retries=2, retry_sleep=0)
        with mock.patch(
                "urllib.request.urlopen",
                side_effect=http.client.BadStatusLine("broken")) as urlopen:
            self.assertIsNone(client.get_info())
        self.assertEqual(urlopen.call_count, 2)

    def test_webhook_http_exceptions_do_not_escape(self):
        for method in ("_send_text", "alert"):
            for error in (http.client.IncompleteRead(b"{"),
                          http.client.BadStatusLine("broken")):
                with self.subTest(method=method, error=type(error).__name__):
                    with tempfile.TemporaryDirectory() as status_dir:
                        alerter = Alerter(
                            status_dir,
                            webhook_url="http://127.0.0.1:1/webhook")
                        with mock.patch.object(
                                alerter, "_deliver", side_effect=error):
                            if method == "_send_text":
                                result = alerter._send_text(
                                    "test", "test", miner_name="t1")
                                self.assertFalse(result)
                            else:
                                alerter.alert(
                                    "t1", "unreachable", "test outage",
                                    level="ERROR")


class TestIssue2Finding2OfflineStartup(unittest.TestCase):
    def _loop_tuner(self, mode="climb"):
        t = make_tuner({
            "mode": mode,
            "tuning": {"sample_interval_s": 0.001, "settle_s": 90,
                       "hang_identical_reads": 3},
        })
        # Isolate startup baseline behavior from fan and tuning decisions.
        t._fan_startup_config = mock.Mock()
        t._check_safety = mock.Mock(return_value=False)
        t._check_hang = mock.Mock(return_value=False)
        t._protective_checks = mock.Mock(return_value=False)
        t._tuning_step = mock.Mock()
        t._autonomy_update = mock.Mock(return_value=False)
        t._write_status = mock.Mock()
        return t

    def test_first_valid_read_after_offline_startup_is_adopted(self):
        t = self._loop_tuner("climb")
        actual = readings(frequency=600, coreVoltage=1180)
        calls = {"n": 0}
        patch_calls = []

        def get_info():
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            # Stop after the first loop read. The current iteration still
            # runs, which is exactly the first successful read after startup.
            t._halt.set()
            return dict(actual)

        def patch_settings(*args, **kwargs):
            patch_calls.append(calls["n"])
            return True

        t.api.get_info.side_effect = get_info
        t.api.patch_settings.side_effect = patch_settings
        t._run()

        self.assertTrue(t._base_initialized)
        self.assertEqual((t.freq, t.volt), (600.0, 1180.0))
        self.assertEqual(t._base_volt, 1180.0)
        self.assertEqual(t._last_reported_pair, (600.0, 1180.0))
        self.assertEqual(patch_calls, [])
        self.assertFalse(t._pair_mismatch_hold)

    def test_hold_patch_is_retried_until_confirmed(self):
        t = self._loop_tuner("hold")
        actual = readings(frequency=600, coreVoltage=1180)
        calls = {"n": 0}
        patch_calls = []

        def get_info():
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            if calls["n"] >= 3:
                t._halt.set()
            return dict(actual)

        def patch_settings(*args, **kwargs):
            patch_calls.append(calls["n"])
            return len(patch_calls) >= 2

        t.api.get_info.side_effect = get_info
        t.api.patch_settings.side_effect = patch_settings
        t._run()

        # No PATCH on the offline startup read. One failed attempt on the
        # first valid loop read, then a confirmed retry on the second.
        self.assertEqual(patch_calls, [2, 3])
        self.assertTrue(t._base_initialized)
        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))

    def test_invalid_startup_pair_never_patches_hold(self):
        t = self._loop_tuner("hold")
        t._halt.set()
        t.api.get_info.return_value = readings(
            frequency=None, coreVoltage=None)

        t._run()

        self.assertFalse(t._base_initialized)
        t.api.patch_settings.assert_not_called()


class TestIssue2C01InitializationProtection(unittest.TestCase):
    """Safety and watchdogs stay active while the baseline is pending."""

    def _loop_tuner(self):
        t = make_tuner({
            "mode": "hold",
            "tuning": {"sample_interval_s": 0.001, "settle_s": 90,
                       "hang_identical_reads": 3},
        })
        t._fan_startup_config = mock.Mock()
        t._check_hang = mock.Mock(return_value=False)
        t._protective_checks = mock.Mock(return_value=False)
        t._tuning_step = mock.Mock()
        # The real autonomy hook preserves a watchdog action and may only
        # add its own; do not let a Mock erase the protection being tested.
        t._autonomy_update = mock.Mock(
            side_effect=lambda info, acted, now: acted)
        t._write_status = mock.Mock()
        t._bind_curve_identity = mock.Mock()
        # Keep the real safety decisions and alerts, but isolate the write.
        t._backoff_freq = mock.Mock(return_value=False)
        t._check_safety = mock.Mock(wraps=t._check_safety)
        return t

    def test_invalid_pair_keeps_safety_active_over_three_cycles(self):
        t = self._loop_tuner()
        hot_invalid = readings(frequency=None, coreVoltage=None, temp=90)
        calls = {"n": 0}

        def get_info():
            calls["n"] += 1
            if calls["n"] >= 4:
                t._halt.set()
            return dict(hot_invalid)

        t.api.get_info.side_effect = get_info
        t._run()

        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertEqual(t._check_safety.call_count, 3)
        self.assertEqual(codes.count("overtemp"), 3)
        t.api.patch_settings.assert_not_called()
        t._tuning_step.assert_not_called()

    def test_hot_initialization_never_sends_hold_patch(self):
        t = self._loop_tuner()
        t.api.patch_settings.return_value = False
        hot = readings(frequency=525, coreVoltage=1150, temp=90)
        calls = {"n": 0}

        def get_info():
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            if calls["n"] >= 4:
                t._halt.set()
            return dict(hot)

        t.api.get_info.side_effect = get_info
        t._run()

        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertEqual(t._check_safety.call_count, 3)
        self.assertEqual(codes.count("overtemp"), 3)
        t.api.patch_settings.assert_not_called()
        t._tuning_step.assert_not_called()

    def test_hold_retry_resumes_after_the_hot_cycle_clears(self):
        t = self._loop_tuner()
        t.api.patch_settings.side_effect = [False, True]
        normal = readings(frequency=525, coreVoltage=1150, temp=50)
        hot = dict(normal, temp=90)
        calls = {"n": 0}

        def get_info():
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            if calls["n"] >= 5:
                t._halt.set()
            # Fail one normal hold PATCH, protect two hot cycles without any
            # write, then retry and confirm the baseline on the next safe read.
            return dict(hot if calls["n"] in (3, 4) else normal)

        t.api.get_info.side_effect = get_info
        t._run()

        self.assertEqual(t._check_safety.call_count, 4)
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertEqual(codes.count("overtemp"), 2)
        self.assertEqual(t.api.patch_settings.call_args_list, [
            mock.call(1150.0, 525.0), mock.call(1150.0, 525.0)])
        self.assertTrue(t._base_initialized)
        t._tuning_step.assert_not_called()

    def test_restart_recovery_and_autonomy_continue_while_initializing(self):
        t = self._loop_tuner()
        t._save_snapshot = mock.Mock()
        loop_reads = {"n": 0}

        def protective(info):
            # Simulate a protective watchdog requesting a real restart. The
            # following uptime drop must confirm it through the common loop.
            if loop_reads["n"] == 1:
                self.assertTrue(t._restart())
                return True
            return False

        t._protective_checks = mock.Mock(side_effect=protective)
        t.api.patch_settings.return_value = True
        t.api.restart.return_value = True
        calls = {"n": 0}

        def get_info():
            calls["n"] += 1
            if calls["n"] == 1:
                return None  # offline startup: baseline remains pending
            loop_reads["n"] += 1
            if loop_reads["n"] == 1:
                info = readings(frequency=525, coreVoltage=1150,
                                uptimeSeconds=100)
            elif loop_reads["n"] == 2:
                info = readings(frequency=525, coreVoltage=1150,
                                uptimeSeconds=10)  # confirmed reboot
            else:
                if loop_reads["n"] >= 3:
                    t._halt.set()
                info = readings(frequency=525, coreVoltage=1150,
                                uptimeSeconds=20)
            return info

        t.api.get_info.side_effect = get_info
        t._run()

        t.api.restart.assert_called_once_with()
        # The confirmed reboot restores the start pair even though the
        # baseline never initialized; the recovery gate then blocks adoption.
        t.api.patch_settings.assert_called_once_with(1150.0, 525.0)
        self.assertFalse(t._restart_restore_pending)
        self.assertTrue(t._post_restart_hold)
        self.assertFalse(t._base_initialized)
        self.assertEqual(t._autonomy_update.call_count, 3)
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertEqual(codes.count("post_restart_restore"), 1)
        t._tuning_step.assert_not_called()


class TestIssue2Finding3ValidatedBackoff(unittest.TestCase):
    def _tuner(self):
        overrides = old_validated()
        overrides["validated"]["min_frequency"] = 500
        t = make_validated_tuner(overrides)
        t.alerter = mock.Mock()
        t._save_snapshot = mock.Mock()
        t.freq, t.volt = 505.0, 1150.0
        return t

    def test_own_below_floor_backoff_is_not_an_external_violation(self):
        t = self._tuner()
        hot = readings(frequency=505, coreVoltage=1150, temp=67,
                       vrTemp=50, power=15, voltage=5000)
        self.assertTrue(t._check_safety(hot))
        self.assertEqual((t.freq, t.volt), (480.0, 1150.0))
        t.api.patch_settings.reset_mock()

        self.assertFalse(t._check_validated(dict(hot, frequency=480)))

        self.assertEqual((t.freq, t.volt), (480.0, 1150.0))
        t.api.patch_settings.assert_not_called()

    def test_external_below_floor_pair_is_still_corrected(self):
        t = self._tuner()
        external = readings(frequency=480, coreVoltage=1150, temp=50,
                            vrTemp=50, power=15, voltage=5000)

        self.assertTrue(t._check_validated(external))

        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))
        t.api.patch_settings.assert_called_once_with(1150.0, 525.0)

    def test_hot_second_cycle_never_raises_to_safe_preset(self):
        t = self._tuner()
        t.tuning["sample_interval_s"] = 0.001
        t._initialize_base = mock.Mock()
        t._fan_startup_config = mock.Mock()
        t._check_hang = mock.Mock(return_value=False)
        t._protective_checks = mock.Mock(return_value=False)
        t._tuning_step = mock.Mock()
        t._autonomy_update = mock.Mock(return_value=False)
        t._write_status = mock.Mock()
        t._bind_curve_identity = mock.Mock()
        hot_505 = readings(frequency=505, coreVoltage=1150, temp=67,
                           vrTemp=50, power=15, voltage=5000)
        hot_480 = dict(hot_505, frequency=480)
        calls = {"n": 0}

        def get_info():
            calls["n"] += 1
            if calls["n"] <= 2:
                return dict(hot_505)
            t._halt.set()
            return dict(hot_480)

        t.api.get_info.side_effect = get_info
        t._run()

        sent_frequencies = [call.args[1]
                            for call in t.api.patch_settings.call_args_list]
        self.assertEqual((t.freq, t.volt), (480.0, 1150.0))
        self.assertTrue(sent_frequencies)
        self.assertLessEqual(max(sent_frequencies), 480.0)


class TestIssue2Finding4ThermalAscentGates(unittest.TestCase):
    def _tuner(self):
        t = make_tuner({
            "mode": "thermal",
            "thermal": {"target_temp": 60, "hysteresis_c": 2},
        })
        t.alerter = mock.Mock()
        t._save_snapshot = mock.Mock()
        t.freq, t.volt = 800.0, 1150.0
        t._last_climb = time.monotonic() - 10000
        return t

    def test_vr_freeze_blocks_thermal_frequency_probe(self):
        t = self._tuner()
        t._vr_freeze_hold = True

        pair, kind = t._next_probe_pair(
            time.monotonic(),
            readings(frequency=800, coreVoltage=1150, temp=50, vrTemp=83))

        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_reject_cooldown_blocks_thermal_frequency_probe(self):
        t = self._tuner()
        t.performance.is_on_cooldown = mock.Mock(return_value=True)

        pair, kind = t._next_probe_pair(
            time.monotonic(),
            readings(frequency=800, coreVoltage=1150, temp=50, vrTemp=50))

        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_rail_cap_blocks_thermal_frequency_probe(self):
        t = self._tuner()
        now = time.monotonic()
        t._rail_window_min = 4.79
        t._rail_limited[825.0] = {
            "ts": now, "chute": 0.16, "rail_v": 4.79,
        }

        pair, kind = t._next_probe_pair(
            now, readings(frequency=800, coreVoltage=1150,
                          temp=50, vrTemp=50))

        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_protective_refinement_remains_allowed_during_vr_freeze(self):
        t = self._tuner()
        pair = (t.freq, t.volt)
        t.performance.state = "ready"
        t.performance.best_pair = pair
        t.performance.conform_pair = pair
        t.performance.last_verdict = "conform"
        t._last_refine = time.monotonic() - 10000
        t._vr_freeze_hold = True

        candidate, kind = t._next_probe_pair(
            time.monotonic(),
            readings(frequency=800, coreVoltage=1150, temp=50, vrTemp=83))

        self.assertEqual(candidate, (800.0, 1140.0))
        self.assertEqual(kind, "refine")

    def test_thermal_tuning_does_not_offer_probe_during_vr_freeze(self):
        t = self._tuner()
        t._vr_freeze_hold = True
        t.performance.update = mock.Mock(return_value=Decision(apply=None))
        info = readings(frequency=800, coreVoltage=1150, temp=50,
                        vrTemp=83, hashRate_1m=1600, expectedHashrate=1648)

        t._performance_tuning(info)

        kwargs = t.performance.update.call_args.kwargs
        self.assertFalse(kwargs["allow_probe"])
        self.assertIsNone(kwargs["probe_pair"])


class TestIssue2Finding5RailDrop(unittest.TestCase):
    def _hard_rail_tuner(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t._save_snapshot = mock.Mock()
        t.freq, t.volt = 900.0, 1190.0
        t._track_rail_window(4.95)
        acted = t._check_safety(readings(
            frequency=900, coreVoltage=1190, voltage=4790,
            temp=50, vrTemp=50, power=15))
        self.assertTrue(acted)
        self.assertIn(900.0, t._rail_limited)
        return t

    def test_check_safety_records_the_real_rail_drop(self):
        t = self._hard_rail_tuner()

        record = t._rail_limited[900.0]
        self.assertAlmostEqual(record["chute"], 0.16, places=3)
        self.assertAlmostEqual(record["rail_v"], 4.79, places=3)
        self.assertAlmostEqual(t._prev_input_v, 4.79, places=3)

    def test_early_release_uses_the_real_drop_margin(self):
        t = self._hard_rail_tuner()
        now = time.monotonic()

        # 4.80 + 0.16 + 0.02 = 4.98 V: 4.97 V is not enough.
        t._rail_window_min = 4.97
        self.assertEqual(t._rail_cap(now), 900.0)
        t._rail_window_min = 4.98
        self.assertIsNone(t._rail_cap(now))
        self.assertNotIn(900.0, t._rail_limited)

    def test_soft_margin_also_records_the_previous_rail(self):
        t = make_tuner({"limits": {"input_margin_v": 0.1}})
        t.alerter = mock.Mock()
        t._save_snapshot = mock.Mock()
        t.freq, t.volt = 800.0, 1150.0
        t._last_climb = time.monotonic() - 1000
        t._track_rail_window(4.95)

        acted = t._check_safety(readings(
            frequency=800, coreVoltage=1150, voltage=4850,
            temp=50, vrTemp=50, power=15))

        self.assertTrue(acted)
        self.assertAlmostEqual(
            t._rail_limited[800.0]["chute"], 0.10, places=3)


class TestIssue2Finding6EfficiencyFloorRecovery(unittest.TestCase):
    def _tuner(self, patch_result=True):
        t = make_tuner({"mode": "efficiency"})
        t.alerter = mock.Mock()
        t._save_snapshot = mock.Mock()
        t.freq, t.volt = 385.0, 1175.0
        t._own_below_floor_pair = (385.0, 1175.0)
        t._last_climb = time.monotonic() - 1000
        t._last_hard_backoff = time.monotonic() - 1000
        t.api.patch_settings.return_value = patch_result
        return t

    def _info(self, **overrides):
        values = dict(frequency=385, coreVoltage=1175, temp=50,
                      vrTemp=50, power=15, voltage=5000)
        values.update(overrides)
        return readings(**values)

    def test_confirmed_own_backoff_recovers_to_floor_without_voltage_rise(self):
        t = self._tuner()

        blocked = t._sync_efficiency_pair(self._info())

        self.assertTrue(blocked)  # this cycle ends with the recovery PATCH
        self.assertEqual((t.freq, t.volt), (400.0, 1175.0))
        t.api.patch_settings.assert_called_once_with(1175.0, 400.0)
        # Keep the old marker until telemetry confirms the recovered pair.
        self.assertEqual(t._own_below_floor_pair, (385.0, 1175.0))
        self.assertEqual(t.efficiency.state, "baseline")

    def test_recovery_waits_for_settle_without_adopting_the_old_pair(self):
        t = self._tuner()
        t.freq, t.volt = 400.0, 1175.0
        t._last_climb = time.monotonic()
        t.api.patch_settings.reset_mock()

        blocked = t._sync_efficiency_pair(self._info())

        self.assertTrue(blocked)
        self.assertEqual((t.freq, t.volt), (400.0, 1175.0))
        self.assertEqual(t._own_below_floor_pair, (385.0, 1175.0))
        t.api.patch_settings.assert_not_called()

    def test_unconfirmed_recovery_alerts_once_without_blind_retries(self):
        t = self._tuner()
        info = self._info()

        # The first call performs the single automatic recovery PATCH.
        self.assertTrue(t._sync_efficiency_pair(info))
        self.assertEqual((t.freq, t.volt), (400.0, 1175.0))
        t.api.patch_settings.reset_mock()
        t._last_climb = time.monotonic() - 1000

        # The old pair persists after the dwell for three full cycles.
        for _ in range(3):
            self.assertTrue(t._sync_efficiency_pair(info))

        t.api.patch_settings.assert_not_called()
        self.assertEqual((t.freq, t.volt), (400.0, 1175.0))
        self.assertEqual(t._own_below_floor_pair, (385.0, 1175.0))
        self.assertTrue(t._efficiency_recovery_unconfirmed)
        alerts = [call for call in t.alerter.alert.call_args_list
                  if call.args[1] == "efficiency_recovery_unconfirmed"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].kwargs["data"], {
            "frequency_mhz": 400.0,
            "core_voltage_mv": 1175.0,
            "reported_frequency_mhz": 385.0,
            "reported_core_voltage_mv": 1175.0,
        })

        # Actual telemetry, not the PATCH return value, releases the pause.
        self.assertFalse(t._sync_efficiency_pair(self._info(frequency=400)))
        self.assertIsNone(t._own_below_floor_pair)
        self.assertFalse(t._efficiency_recovery_unconfirmed)
        self.assertEqual(t.efficiency.state, "baseline")

    def test_unconfirmed_recovery_full_loop_alerts_once_without_retries(self):
        t = self._tuner()
        t.tuning["sample_interval_s"] = 0.001
        t.tuning["settle_s"] = 0
        t._base_initialized = True
        t._fan_startup_config = mock.Mock()
        t._check_hang = mock.Mock(return_value=False)
        t._protective_checks = mock.Mock(return_value=False)
        t._tuning_step = mock.Mock()
        t._autonomy_update = mock.Mock(
            side_effect=lambda info, acted, now: acted)
        t._write_status = mock.Mock()
        t._bind_curve_identity = mock.Mock()
        t._save_snapshot = mock.Mock()
        calls = {"n": 0}

        def get_info():
            calls["n"] += 1
            if calls["n"] == 1:
                return None  # keep the prepared recovery state at startup
            if calls["n"] >= 5:
                t._halt.set()
            return self._info()  # old 385 MHz pair persists for four cycles

        t.api.get_info.side_effect = get_info
        t._run()

        # Cycle 1 sends the only automatic recovery PATCH. Cycles 2 to 4
        # keep the pause, emit one visible alert and never write blindly.
        t.api.patch_settings.assert_called_once_with(1175.0, 400.0)
        codes = [c.args[1] for c in t.alerter.alert.call_args_list]
        self.assertEqual(codes.count("efficiency_floor_recovery"), 1)
        self.assertEqual(codes.count("efficiency_recovery_unconfirmed"), 1)
        self.assertTrue(t._efficiency_recovery_unconfirmed)
        self.assertEqual(t._own_below_floor_pair, (385.0, 1175.0))
        self.assertEqual((t.freq, t.volt), (400.0, 1175.0))
        t._tuning_step.assert_not_called()

    def test_telemetry_confirmation_clears_marker_and_starts_baseline(self):
        t = self._tuner()
        t.freq, t.volt = 400.0, 1175.0
        t.efficiency.state = "explore"
        t.efficiency.best_pair = (425, 1175)
        t.efficiency.best_jth = 9.0

        blocked = t._sync_efficiency_pair(self._info(frequency=400))

        self.assertFalse(blocked)
        self.assertIsNone(t._own_below_floor_pair)
        self.assertEqual(t.efficiency.state, "baseline")
        self.assertIsNone(t.efficiency.best_pair)

    def test_failed_recovery_restores_target_and_reports_real_failure(self):
        t = self._tuner(patch_result=False)

        blocked = t._sync_efficiency_pair(self._info())

        self.assertTrue(blocked)
        self.assertEqual((t.freq, t.volt), (385.0, 1175.0))
        self.assertEqual(t._own_below_floor_pair, (385.0, 1175.0))
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("efficiency_apply_failed", codes)
        self.assertNotIn("efficiency_range", codes)

    def test_own_pair_during_settle_has_no_external_range_alert(self):
        t = self._tuner()
        t._last_climb = time.monotonic()

        blocked = t._sync_efficiency_pair(self._info())

        self.assertTrue(blocked)
        self.assertEqual((t.freq, t.volt), (385.0, 1175.0))
        t.api.patch_settings.assert_not_called()
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertNotIn("efficiency_range", codes)

    def test_recovery_stays_blocked_by_every_active_protection(self):
        protections = (
            "asic_zone", "power_margin", "low_rail", "soft_margin",
            "vr_freeze", "rail_cap", "rejects", "performance_hold",
            "performance_cooldown",
        )
        for protection in protections:
            with self.subTest(protection=protection):
                t = self._tuner()
                info = self._info()
                now = time.monotonic()
                if protection == "asic_zone":
                    info["temp"] = 60
                elif protection == "power_margin":
                    info["power"] = 39
                elif protection == "low_rail":
                    info["voltage"] = 4790
                elif protection == "soft_margin":
                    t._margin_hold = True
                elif protection == "vr_freeze":
                    t._vr_freeze_hold = True
                elif protection == "rail_cap":
                    t._rail_window_min = 4.79
                    t._rail_limited[400.0] = {
                        "ts": now, "chute": 0.16, "rail_v": 4.79,
                    }
                elif protection == "rejects":
                    t._rejects_unstable = True
                elif protection == "performance_hold":
                    t.performance.hold = True
                    t.performance.hold_reason = "test hold"
                elif protection == "performance_cooldown":
                    t.performance.rejected_pairs[(400.0, 1175.0)] = now

                blocked = t._sync_efficiency_pair(info)

                self.assertTrue(blocked)
                self.assertEqual((t.freq, t.volt), (385.0, 1175.0))
                t.api.patch_settings.assert_not_called()

    def test_external_below_floor_pair_is_still_paused(self):
        t = self._tuner()
        t._own_below_floor_pair = None
        t.freq, t.volt = 400.0, 1175.0

        blocked = t._sync_efficiency_pair(self._info())

        self.assertTrue(blocked)
        self.assertEqual((t.freq, t.volt), (400.0, 1175.0))
        t.api.patch_settings.assert_not_called()
        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("efficiency_range", codes)


class TestIssue2Finding7RejectAccumulation(unittest.TestCase):
    def test_low_share_intervals_accumulate_until_minimum(self):
        t = make_tuner()
        t.alerter = mock.Mock()

        def sample(accepted, rejected):
            t._check_rejects(readings(
                sharesAccepted=accepted, sharesRejected=rejected))

        sample(100, 0)
        sample(102, 1)  # 3 shares: retain the old reference
        self.assertEqual(t._reject_confirm_count, 0)
        self.assertEqual(t._last_shares, (100, 0))

        sample(104, 2)  # 6 accumulated shares, 33% rejected: count 1
        self.assertEqual(t._reject_confirm_count, 1)
        self.assertEqual(t._last_shares, (104, 2))
        sample(109, 3)  # count 2
        self.assertEqual(t._reject_confirm_count, 2)
        sample(114, 4)  # count 3: confirmed unstable
        self.assertEqual(t._reject_confirm_count, 3)
        self.assertTrue(t._rejects_unstable)

    def test_outage_resets_reference_without_resetting_confirmation(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t._check_rejects(readings(sharesAccepted=100, sharesRejected=0))
        t._check_rejects(readings(sharesAccepted=190, sharesRejected=10))
        self.assertEqual(t._reject_confirm_count, 1)

        t._reject_outage_pending = True
        t._check_rejects(readings(sharesAccepted=195, sharesRejected=11))

        self.assertEqual(t._last_shares, (195, 11))
        self.assertEqual(t._reject_confirm_count, 1)
        self.assertFalse(t._reject_outage_pending)
        t._check_rejects(readings(sharesAccepted=200, sharesRejected=12))
        self.assertEqual(t._reject_confirm_count, 2)

    def test_rejected_counter_rollback_rebaselines_and_resets_confirmation(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t._check_rejects(readings(sharesAccepted=100, sharesRejected=0))
        t._check_rejects(readings(sharesAccepted=190, sharesRejected=10))
        self.assertEqual(t._reject_confirm_count, 1)

        # Only the rejected counter goes backwards. A negative delta must
        # never be accumulated into a later window or hide a counter reset.
        t._check_rejects(readings(sharesAccepted=195, sharesRejected=0))
        self.assertEqual(t._last_shares, (195, 0))
        self.assertEqual(t._reject_confirm_count, 0)
        self.assertFalse(t._rejects_unstable)

        t._check_rejects(readings(sharesAccepted=200, sharesRejected=1))
        self.assertEqual(t._last_shares, (200, 1))
        self.assertEqual(t._reject_confirm_count, 1)

    def test_outage_rebaseline_precedes_counter_rollback(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t._check_rejects(readings(sharesAccepted=100, sharesRejected=0))
        t._check_rejects(readings(sharesAccepted=190, sharesRejected=10))
        self.assertEqual(t._reject_confirm_count, 1)

        # The whole interval overlaps an outage, even if a reboot made the
        # cumulative counters go backwards. Ignore its deltas, consume the
        # outage marker, and preserve earlier clean confirmation intervals.
        t._reject_outage_pending = True
        t._check_rejects(readings(sharesAccepted=5, sharesRejected=0))
        self.assertEqual(t._last_shares, (5, 0))
        self.assertFalse(t._reject_outage_pending)
        self.assertEqual(t._reject_confirm_count, 1)

        t._check_rejects(readings(sharesAccepted=10, sharesRejected=1))
        self.assertEqual(t._last_shares, (10, 1))
        self.assertEqual(t._reject_confirm_count, 2)


class TestIssue2Finding8IncomparableWindow(unittest.TestCase):
    @staticmethod
    def _result(pair, duration=60.0, source="1m", average=1600.0):
        pair = (float(pair[0]), float(pair[1]))
        return WindowResult(
            pair=pair, average_ghs=float(average),
            minimum_ghs=float(average), maximum_ghs=float(average),
            expected_average_ghs=1632.0, samples=5,
            duration_s=float(duration), configured_window_s=60.0,
            source=source, median_ghs=float(average))

    def _candidate_controller(self):
        controller = HashrateController(
            window_s=60, min_samples=3, sample_interval_s=15)
        baseline = (800.0, 1150.0)
        candidate = (825.0, 1150.0)
        best = self._result(baseline)
        controller.best_pair = baseline
        controller.best_result = best
        controller.conform_pair = baseline
        controller.conform_result = best
        controller.state = "candidate"
        controller.evaluation_pair = candidate
        controller.evaluation_kind = "coarse"
        return controller, baseline, candidate

    def test_retry_lengthened_candidate_restores_best_without_hold_or_reject(self):
        controller, baseline, candidate = self._candidate_controller()
        # Two HTTP retries can lengthen an otherwise normal candidate window.
        result = self._result(candidate, duration=76.0, source="1m")
        with mock.patch.object(
                controller, "protect", wraps=controller.protect) as protect:
            decision = controller._finish_candidate(result, now=1000)

        protect.assert_not_called()
        self.assertFalse(controller.hold)
        self.assertEqual(decision.action, "restore_continue")
        self.assertEqual(decision.apply, baseline)
        self.assertEqual(decision.events, [])
        self.assertNotIn(candidate, controller.rejected_pairs)
        self.assertIsNone(decision.unstable_pair)

    def test_different_smoothed_sources_keep_the_protective_hold(self):
        controller, baseline, candidate = self._candidate_controller()
        result = self._result(candidate, duration=60.0, source="10m")

        decision = controller._finish_candidate(result, now=1000)

        self.assertTrue(controller.hold)
        self.assertIn("source", controller.hold_reason.lower())
        self.assertIsNone(decision.apply)
        self.assertEqual(controller.best_pair, baseline)
        self.assertEqual([event.code for event in decision.events],
                         ["performance_incomparable"])

    def test_comparable_candidate_is_still_evaluated_normally(self):
        controller, baseline, candidate = self._candidate_controller()
        result = self._result(candidate, average=1700.0)

        decision = controller._finish_candidate(result, now=1000)

        self.assertFalse(controller.hold)
        self.assertEqual(controller.best_pair, candidate)
        self.assertEqual(decision.confirm_pair, candidate)
        self.assertIsNone(decision.apply)


class TestIssue2Finding9ZombieBookkeeping(unittest.TestCase):
    def test_second_outage_is_tracked_despite_unreachable_throttle(self):
        alerter = Alerter(
            tempfile.mkdtemp(), repeat_alert_s=3600, dry_run=True,
            zombie_after_s=100)
        with mock.patch("bitaxe_autotune.alerts.time.monotonic",
                        return_value=1000.0):
            alerter.alert("m1", "unreachable", "down", level="ERROR")
            alerter.check_zombies(now=1101.0)
        self.assertIn("m1", alerter._zombie_alerted)
        alerter.note_reachable("m1")

        with mock.patch("bitaxe_autotune.alerts.time.monotonic",
                        return_value=1200.0):
            # Only 200 s after the first unreachable alert: throttled.
            alerter.alert("m1", "unreachable", "down again", level="ERROR")
            self.assertIn("m1", alerter._zombies)
            self.assertEqual(alerter._zombies["m1"], 1200.0)
            alerter.check_zombies(now=1301.0)

        self.assertIn("m1", alerter._zombie_alerted)

    def test_other_alert_does_not_clear_tracking_only_reachable_does(self):
        alerter = Alerter(
            tempfile.mkdtemp(), repeat_alert_s=0, dry_run=True,
            zombie_after_s=100)
        with mock.patch("bitaxe_autotune.alerts.time.monotonic",
                        return_value=1000.0):
            alerter.alert("m1", "unreachable", "down", level="ERROR")
        with mock.patch("bitaxe_autotune.alerts.time.monotonic",
                        return_value=1001.0):
            alerter.alert("m1", "safe_mode_failed", "still down",
                          level="ERROR")

        self.assertIn("m1", alerter._zombies)
        self.assertEqual(alerter._zombies["m1"], 1000.0)
        alerter.note_reachable("m1")
        self.assertNotIn("m1", alerter._zombies)


class TestIssue2Finding10PublicStatus(unittest.TestCase):
    """Private state stays owner-only; status.sh gets a sanitized copy."""

    def _cfg(self, status_dir):
        raw = raw_config(
            {"password": "s3cret"},
            {"status_dir": status_dir,
             "log_level": "DEBUG",
             "alert": {
                 "language": "en",
                 "webhook_url": "https://hooks.example/secret-token",
                 "command": "curl https://hooks.example/secret-token",
             }})
        return build_config(raw)

    def test_built_public_copy_preserves_global_settings(self):
        with tempfile.TemporaryDirectory() as status_dir:
            cfg = self._cfg(status_dir)
            rebuilt = build_config(public_config_copy(cfg))

            self.assertEqual(rebuilt["global"]["alert"]["language"], "en")
            self.assertEqual(rebuilt["global"]["log_level"], "DEBUG")
            self.assertEqual(rebuilt["global"]["status_dir"], status_dir)

    def test_ini_round_trip_preserves_global_settings_already(self):
        # The INI serializer already unwraps the built ``global`` mapping.
        # Keep this passing control separate from the failing build_config
        # path above so the review finding is not overstated.
        with tempfile.TemporaryDirectory() as status_dir:
            cfg = self._cfg(status_dir)
            path = os.path.join(status_dir, "public.ini")
            with open(path, "w", encoding="utf-8") as fh:
                dump_ini_config(public_config_copy(cfg), fh)
            rebuilt = load_config(path)

            self.assertEqual(rebuilt["global"]["alert"]["language"], "en")
            self.assertEqual(rebuilt["global"]["log_level"], "DEBUG")
            self.assertEqual(rebuilt["global"]["status_dir"], status_dir)

    def test_public_config_uses_a_separate_public_status_directory(self):
        with tempfile.TemporaryDirectory() as root:
            private = os.path.join(root, "private-status")
            os.mkdir(private, 0o700)
            os.chmod(private, 0o700)
            cfg = self._cfg(private)

            path = write_public_config(cfg, private)

            public = os.path.join(private, "public")
            self.assertEqual(path, os.path.join(public, "config.public.ini"))
            self.assertEqual(stat.S_IMODE(os.stat(private).st_mode), 0o711)
            self.assertEqual(stat.S_IMODE(os.stat(public).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            self.assertNotIn("s3cret", text)
            self.assertNotIn("secret-token", text)
            rebuilt = load_config(path)
            self.assertEqual(rebuilt["global"]["status_dir"], public)
            self.assertEqual(rebuilt["global"]["alert"]["language"], "en")

    def test_alerter_publishes_only_sanitized_public_copies(self):
        with tempfile.TemporaryDirectory() as root:
            private = os.path.join(root, "private-status")
            os.mkdir(private, 0o700)
            os.chmod(private, 0o700)
            secret = "https://api.telegram.org/botSECRET/sendMessage?chat_id=42"
            alerter = Alerter(
                private, webhook_url=secret, language="en",
                public_status=True)
            payload = {
                "miner": "t1", "state": "running", "mode": "climb",
                "target": {"frequency_mhz": 525, "core_voltage_mv": 1150,
                           "password": "s3cret"},
                "measured": {"hashrate_ghs": 1000, "chip_temp_c": 50,
                             "vr_temp_c": 60, "power_w": 15,
                             "webhook_url": secret},
                "autonomy": {"enabled": True, "state": "idle"},
                "performance": {"hold": False, "hold_reason": ""},
                "password": "s3cret",
                "webhook_url": secret,
            }
            alerter.update_status("t1", payload)

            public = os.path.join(private, "public")
            private_status = os.path.join(private, "t1.json")
            public_status = os.path.join(public, "t1.json")
            private_state = os.path.join(private, "alerts_state.json")
            public_state = os.path.join(public, "alerts_state.json")
            self.assertEqual(
                stat.S_IMODE(os.stat(private_status).st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE(os.stat(private_state).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(private).st_mode), 0o711)
            self.assertEqual(stat.S_IMODE(os.stat(public).st_mode), 0o755)
            self.assertEqual(
                stat.S_IMODE(os.stat(public_status).st_mode), 0o644)
            self.assertEqual(
                stat.S_IMODE(os.stat(public_state).st_mode), 0o644)

            with open(public_status, encoding="utf-8") as fh:
                public_text = fh.read()
            with open(public_state, encoding="utf-8") as fh:
                state_text = fh.read()
            for text in (public_text, state_text):
                self.assertNotIn("s3cret", text)
                self.assertNotIn("SECRET", text)
                self.assertNotIn("chat_id", text)
                self.assertNotIn("url_fp", text)
                self.assertNotIn("webhook_url", text)
                self.assertNotIn("password", text)
            public_payload = json.loads(public_text)
            self.assertEqual(public_payload["target"]["frequency_mhz"], 525)
            rendered = format_simple_status(
                public_payload, lang="en", alerts_state=json.loads(state_text))
            self.assertIn("t1", rendered)

    def test_status_sh_honors_custom_status_dir_for_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            script = os.path.join(root, "status.sh")
            shutil.copy2(
                os.path.join(os.path.dirname(__file__), "..", "status.sh"),
                script)
            fake_python = os.path.join(root, "venv", "bin", "python")
            os.makedirs(os.path.dirname(fake_python))
            with open(fake_python, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n")
            os.chmod(fake_python, 0o755)
            custom = os.path.join(root, "custom-status")
            public = os.path.join(custom, "public")
            os.makedirs(public)
            fallback = os.path.join(public, "config.public.ini")
            with open(fallback, "w", encoding="utf-8") as fh:
                fh.write("[global]\n")

            result = subprocess.run(
                ["bash", script, "missing.ini"], cwd=root,
                env=dict(os.environ, BITAXE_STATUS_DIR=custom),
                capture_output=True, text=True, timeout=10)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(fallback, result.stdout)
            self.assertIn("--status", result.stdout)
            self.assertNotIn("missing.ini\n--status", result.stdout)


class TestIssue2Finding11FractionalFrequency(unittest.TestCase):
    def _json_tuner(self, limits):
        cfg = build_config(raw_config({"limits": limits}))
        t = MinerTuner(cfg["miners"][0], cfg["global"], mock.Mock())
        t.api = mock.Mock()
        t.api.patch_settings.return_value = True
        t.api.patch_fields.return_value = True
        t.api.restart.return_value = True
        t._save_snapshot = mock.Mock()
        return t

    def test_apply_aligns_target_with_the_real_api_payload(self):
        t = make_tuner()
        client = AxeOSClient("127.0.0.1", retries=1)
        client._request = mock.Mock(return_value={"ok": True})
        t.api = client
        t._save_snapshot = mock.Mock()
        t.freq, t.volt = 515.625, 1150.0

        self.assertTrue(t._apply("fractional frequency reproduction"))

        payload = client._request.call_args.kwargs["payload"]
        self.assertEqual(payload["frequency"], 515)
        self.assertEqual(t.freq, 515.0)
        self.assertLessEqual(abs(t.freq - payload["frequency"]), 0.5)

    def test_performance_records_the_normalized_applied_pair(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t._save_snapshot = mock.Mock()
        t.performance = mock.Mock()
        t.performance.hold = False
        t.performance.require_smoothed = False
        t.performance.update.return_value = Decision(
            apply=(515.625, 1150.0), action="candidate",
            reason="fractional candidate")
        t._next_probe_pair = mock.Mock(return_value=(None, None))
        t.freq, t.volt = 490.625, 1150.0
        t._last_climb = time.monotonic() - 10000
        info = readings(frequency=490.625, coreVoltage=1150,
                        hashRate_1m=1600)

        t._performance_tuning(info)

        self.assertEqual(t.freq, 515.0)
        noted_pair = t.performance.note_apply.call_args.args[0]
        self.assertEqual(noted_pair, (515.0, 1150.0))

    def test_no_apply_rehearsal_uses_the_same_whole_mhz_target(self):
        t = make_tuner()
        t.no_apply = True
        t.freq, t.volt = 515.625, 1150.0

        self.assertTrue(t._apply("dry-run fractional frequency"))

        self.assertEqual(t.freq, 515.0)
        t.api.patch_settings.assert_not_called()

    def test_normalization_never_crosses_a_fractional_minimum(self):
        t = self._json_tuner({"min_frequency": 400.25})
        t.freq, t.volt = 400.25, 1150.0

        self.assertTrue(t._apply("fractional minimum"))

        sent = t.api.patch_settings.call_args.args[1]
        self.assertEqual(t.freq, 401.0)
        self.assertEqual(sent, 401.0)
        self.assertGreaterEqual(t.freq, t._limit("min_frequency"))

    def test_normalization_never_crosses_a_fractional_maximum(self):
        t = self._json_tuner({"max_frequency": 800.75})
        t.freq, t.volt = 800.75, 1150.0

        self.assertTrue(t._apply("fractional maximum"))

        sent = t.api.patch_settings.call_args.args[1]
        self.assertEqual(t.freq, 800.0)
        self.assertEqual(sent, 800.0)
        self.assertLessEqual(t.freq, t._limit("max_frequency"))

    def test_protective_backoff_still_may_go_below_the_configured_floor(self):
        t = make_tuner()
        t.freq, t.volt = 385.625, 1150.0

        self.assertTrue(t._apply("protective fractional backoff",
                                 envelope_floor=False))

        self.assertEqual(t.freq, 385.0)
        self.assertLess(t.freq, t._limit("min_frequency"))
        t.api.patch_settings.assert_called_once_with(1150.0, 385.0)


class TestIssue2Finding12BackoffResults(unittest.TestCase):
    def _tuner(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t._save_snapshot = mock.Mock()
        t.freq, t.volt = 800.0, 1180.0
        t._last_hard_backoff = time.monotonic() - 10000
        t._last_reported_pair = None
        return t

    def test_waiting_has_a_distinct_false_result(self):
        t = self._tuner()
        t._last_hard_backoff = time.monotonic()

        result = t._backoff_freq(
            "waiting", info=readings(frequency=800, coreVoltage=1180))

        self.assertEqual(getattr(result, "name", None), "WAITING")
        self.assertFalse(result)
        t.api.patch_settings.assert_not_called()

    def test_refused_has_a_distinct_false_result(self):
        t = self._tuner()

        result = t._backoff_freq(
            "refused", info={"frequency": None, "coreVoltage": None})

        self.assertEqual(getattr(result, "name", None), "REFUSED")
        self.assertFalse(result)
        t.api.patch_settings.assert_not_called()

    def test_failed_has_a_distinct_false_result(self):
        t = self._tuner()
        t.api.patch_settings.return_value = False

        result = t._backoff_freq(
            "failed", info=readings(frequency=800, coreVoltage=1180))

        self.assertEqual(getattr(result, "name", None), "FAILED")
        self.assertFalse(result)
        self.assertEqual((t.freq, t.volt), (800.0, 1180.0))

    def test_applied_is_the_only_true_result(self):
        t = self._tuner()

        result = t._backoff_freq(
            "applied", info=readings(frequency=800, coreVoltage=1180))

        self.assertEqual(getattr(result, "name", None), "APPLIED")
        self.assertTrue(result)
        self.assertEqual(t.freq, 775.0)

    def test_silent_cores_waiting_does_not_report_a_failed_patch(self):
        t = make_core_tuner()
        t.alerter = mock.Mock()
        t.freq, t.volt = 800.0, 1200.0
        t._base_volt = 1180.0
        t._last_hard_backoff = time.monotonic()

        t._check_cores(readings(frequency=800, coreVoltage=1200))

        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertNotIn("silent_cores_backoff_failed", codes)
        self.assertNotIn("silent_cores", codes)
        self.assertEqual(t._backoffs, 0)
        self.assertEqual((t.freq, t.volt), (800.0, 1200.0))
        t.api.patch_settings.assert_not_called()
        t.watcher.reset.assert_not_called()

    def test_silent_cores_refusal_does_not_report_a_failed_patch(self):
        t = make_core_tuner()
        t.alerter = mock.Mock()
        t.freq, t.volt = 800.0, 1200.0
        t._base_volt = 1180.0
        t._last_hard_backoff = time.monotonic() - 10000
        t._last_reported_pair = None

        t._check_cores(readings(frequency=None, coreVoltage=None))

        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("sensor_fault", codes)
        self.assertNotIn("silent_cores_backoff_failed", codes)
        self.assertEqual(t._backoffs, 0)
        self.assertEqual((t.freq, t.volt), (800.0, 1200.0))
        t.api.patch_settings.assert_not_called()

    def test_silent_cores_real_patch_failure_still_reports_an_error(self):
        t = make_core_tuner()
        t.alerter = mock.Mock()
        t.api.patch_settings.return_value = False
        t.freq, t.volt = 800.0, 1200.0
        t._base_volt = 1180.0
        t._last_hard_backoff = time.monotonic() - 10000

        t._check_cores(readings(frequency=800, coreVoltage=1200))

        codes = [call.args[1] for call in t.alerter.alert.call_args_list]
        self.assertIn("silent_cores_backoff_failed", codes)
        self.assertEqual(t._backoffs, 0)
        self.assertEqual((t.freq, t.volt), (800.0, 1200.0))


if __name__ == "__main__":
    unittest.main()
