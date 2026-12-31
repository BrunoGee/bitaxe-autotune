"""v2.4.4 regression tests: one functional test per reviewed finding.

Covers the multi-model review lots accepted for 2.4.4:
- R1-2/R2-2 design B: a restart is a REQUEST, confirmed by an uptime drop
  (restart_not_confirmed after restart_confirm_s).
- R1-3/R1-4/R1-5: protective backoff bases (reported pair, both axes,
  below-floor allowed, refusal without any reading).
- R1-6: the VR anti-oscillation guard counts only REAL backoffs.
- R1-7/R1-8/R1-9/R2-5: silent-core backoff/restart budgets consumed only
  on confirmed writes; alerts before the POST.
- R1-10: autonomy safe-pair failure restores the baseline voltage.
- R1-11/R1-12: efficiency transport failures keep the candidate eligible
  and never adopt a rejected pair.
- R1-13: a refinement's dwell starts only once its PATCH is confirmed.
- R1-15: measurement state is invalidated only on confirmed writes.
- R1-16: fan startup alignment retries after transport failures.
- R2-3: pair-mismatch streak/hold and its release.
- R2-4: hang restart failure keeps the detector armed.
- R2-9: zombie tracking re-arms after note_reachable.
- R2-10: flatline confirmation aborts on the stop request.
- R2-11: a zero fanspeed boost falls back to the floor.
- R2-12: the rail cap is exclusive.
- R2-13: unknown-route warning is emitted once.
- R2-7/R2-8: non-dict API bodies are refused.
- R1-16/R2-6/R3-2/R2-1/R2-14: alerts hardening (retry, private writes,
  webhook masking, persisted-state snapshot, shared webhook limit).
- R3-5/R3-11: wizard getpass and the "critical" min level.
- R3-12/R3-13/R3-14/R3-15/R3-16/R2-6(config)/R3-1: config validation and
  the public config copy.
"""

import json
import os
import re
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
import bitaxe_autotune
from bitaxe_autotune import messages_en, messages_fr
from bitaxe_autotune.alerts import Alerter, _mask_webhook_url
from bitaxe_autotune.api import AxeOSClient
from bitaxe_autotune.config import (build_config, load_config,
                                        public_config_copy)
from bitaxe_autotune.efficiency import EfficiencyController
from bitaxe_autotune.performance import Decision
from bitaxe_autotune.tuner import MinerTuner
from bitaxe_autotune.wizard import prompt_entry, prompt_global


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
        # v2.4.4 (purge du JSON) : round-trip INI réel à chaque tuner de test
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


def alert_codes(t):
    return [c.args[1] for c in t.alerter.alert.call_args_list]


def run_cycles(t, infos):
    """Run the real _run loop over the given per-cycle readings.

    Call #1 is the startup read, call #2 the fan-config verification read
    (patch_fields is a Mock that answers True), then one call per loop
    iteration. The halt is set on the last loop call so _run returns.
    """
    infos = [dict(x) for x in infos]
    calls = {"n": 0}

    def get_info():
        calls["n"] += 1
        if calls["n"] <= 2:
            info = infos[0]
        else:
            info = infos[calls["n"] - 3]
        if calls["n"] >= 2 + len(infos):
            t._halt.set()
        return dict(info)

    t.api.get_info.side_effect = get_info
    t._run()


def mock_performance(t, apply_pair):
    """Replace the performance controller with a refinement-ready Mock."""
    perf = mock.Mock()
    perf.state = "ready"
    perf.best_pair = (525.0, 1150.0)
    perf.conform_pair = (525.0, 1150.0)
    perf.last_verdict = "conform"
    perf.hold = False
    perf.require_smoothed = True
    perf.is_on_cooldown.return_value = False
    perf.stair_pairs = {}
    perf.probe_retry_s = 1800
    selected = []

    def update(*args, **kwargs):
        selected.append(t._refine_selected)
        return Decision(apply=apply_pair, action="candidate")

    perf.update.side_effect = update
    t.performance = perf
    return selected


def raw_config(miner_overrides=None, global_overrides=None):
    raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "miners": [dict(BASE_MINER, **(miner_overrides or {}))],
    }
    if global_overrides:
        # Global keys live at the TOP level of the raw mapping; build_config
        # merges everything except "miners" into cfg["global"].
        raw.update(global_overrides)
    return raw


def degraded_health():
    health = mock.Mock()
    health.degraded = True
    health.ok = False
    health.reason = "32 contiguous silent cores (start core 32)"
    health.silent_cores = list(range(32, 64))
    return health


def make_core_tuner(**cw):
    cfg = {"enabled": True, "num_cores": 128,
           "min_results": 10, "window_s": 600,
           "min_silent_run": 4, "max_backoffs": 2}
    cfg.update(cw)
    t = make_tuner({"corewatch": cfg})
    t.watcher = mock.Mock()
    t.watcher.health.return_value = degraded_health()
    return t


# ------------------------------------------------------------- version/catalog

class TestVersionCatalog(unittest.TestCase):

    def test_package_version_is_245(self):
        self.assertEqual(bitaxe_autotune.__version__, "2.4.5")

    def test_new_codes_exist_in_both_catalogs_with_levels(self):
        expected = {"restart_not_confirmed": "WARN",
                    "hang_restart_failed": "ERROR",
                    "silent_cores_backoff_failed": "ERROR",
                    "silent_cores_restart_failed": "ERROR",
                    "performance_pair_hold": "ERROR",
                    "performance_pair_resumed": "INFO",
                    "efficiency_recovery_unconfirmed": "ERROR"}
        for code, level in expected.items():
            self.assertIn(code, messages_fr.CODES)
            self.assertIn(code, messages_en.CODES)
            self.assertEqual(messages_fr.CODE_LEVEL[code], level)
            self.assertEqual(messages_en.CODE_LEVEL[code], level)

    def test_fr_and_en_catalogs_are_identical(self):
        self.assertEqual(set(messages_fr.CODES), set(messages_en.CODES))
        self.assertEqual(messages_fr.CODE_LEVEL, messages_en.CODE_LEVEL)
        self.assertEqual(len(messages_fr.CODES), 79)

    def test_all_levels_are_normalized(self):
        for catalog in (messages_fr, messages_en):
            for level in catalog.CODE_LEVEL.values():
                self.assertIn(level, ("INFO", "WARN", "ERROR", "CRITICAL"))

    def test_sensor_fault_covers_the_backoff_refusal(self):
        variants = messages_fr.CODES["sensor_fault"]["variants"]
        self.assertGreaterEqual(len(variants), 4)
        self.assertIn("no usable frequency reading: protective backoff "
                      "skipped", variants[-1]["extract"])


# --------------------------------------------------------- restart design B

class TestRestartConfirmation(unittest.TestCase):

    def test_restart_is_only_a_request(self):
        t = make_tuner()
        self.assertTrue(t._restart())
        t.api.restart.assert_called_once_with()
        # The recovery is NOT armed by the POST alone (design B).
        self.assertIsNotNone(t._restart_requested_at)
        self.assertFalse(t._restart_restore_pending)
        self.assertFalse(t._post_restart_hold)

    def test_failed_request_keeps_the_marker(self):
        t = make_tuner()
        t.api.restart.return_value = False
        self.assertFalse(t._restart())
        self.assertIsNotNone(t._restart_requested_at)
        self.assertFalse(t._restart_restore_pending)

    def test_confirmation_arms_the_recovery(self):
        t = make_tuner()
        t._restart()
        t._confirm_restart_recovery()
        self.assertIsNone(t._restart_requested_at)
        self.assertTrue(t._restart_restore_pending)
        self.assertTrue(t._post_restart_hold)
        self.assertEqual(t._post_restart_target, (525.0, 1150.0))

    def test_no_apply_rehearsal_arms_immediately(self):
        t = make_tuner()
        t.no_apply = True
        self.assertTrue(t._restart())
        self.assertTrue(t._restart_restore_pending)
        self.assertTrue(t._post_restart_hold)

    def test_uptime_drop_confirms_the_restart(self):
        t = make_tuner()
        t.tuning["sample_interval_s"] = 0.05  # fast loop for the test
        self.assertTrue(t._restart())
        run_cycles(t, [readings(uptimeSeconds=1000),
                       readings(uptimeSeconds=5)])
        # The uptime drop confirmed the reboot: marker cleared, recovery
        # armed, then the start pair restored in the same iteration.
        self.assertIsNone(t._restart_requested_at)
        self.assertTrue(t._post_restart_hold)
        self.assertIsNotNone(t._post_restart_restored_at)
        t.api.patch_settings.assert_called_with(1150, 525)

    def test_unconfirmed_request_alerts_and_continues(self):
        t = make_tuner()
        t.tuning["sample_interval_s"] = 0.05  # fast loop for the test
        self.assertTrue(t._restart())
        t._restart_requested_at -= 400  # restart_confirm_s defaults to 300
        run_cycles(t, [readings(uptimeSeconds=1000),
                       readings(uptimeSeconds=1000)])
        codes = alert_codes(t)
        self.assertEqual(codes.count("restart_not_confirmed"), 1)
        message = [c.args[2] for c in t.alerter.alert.call_args_list
                   if c.args[1] == "restart_not_confirmed"][0]
        self.assertIn("never restarted", message)
        self.assertIn("uptime unchanged", message)
        # The marker is cleared: tuning continues, nothing stays pending.
        self.assertIsNone(t._restart_requested_at)
        self.assertFalse(t._restart_restore_pending)
        self.assertFalse(t._post_restart_hold)


# --------------------------------------------------------- backoff bases

class TestBackoffBases(unittest.TestCase):

    def test_no_known_pair_refuses_and_alerts(self):
        t = make_tuner()
        t.freq = 850.0
        t._last_climb = time.monotonic() - 10**6
        acted = t._check_safety(
            readings(vrTemp=86, frequency=None, coreVoltage=None))
        self.assertTrue(acted)  # the red-zone alert still fires
        self.assertEqual(t.freq, 850.0)
        self.assertIn("sensor_fault", alert_codes(t))

    def test_falls_back_to_last_reported_pair(self):
        t = make_tuner()
        t.freq, t.volt = 850.0, 1300.0
        t._last_reported_pair = (775.0, 1180.0)
        t._backoff_freq("test", info={"frequency": None})
        # 775 - 25 = 750 (never 825 from the stale internal target), and
        # the voltage converges from the memorized 1180, not from 1300.
        self.assertEqual((t.freq, t.volt), (750.0, 1160.0))

    def test_reported_pair_lower_on_both_axes_wins(self):
        t = make_tuner()
        t.freq, t.volt = 850.0, 1300.0
        t._backoff_freq("test", info={"frequency": 600,
                                      "coreVoltage": 1100})
        self.assertEqual((t.freq, t.volt), (575.0, 1100.0))

    def test_internal_lower_than_reported_wins(self):
        t = make_tuner()
        t.freq, t.volt = 600.0, 1100.0
        t._backoff_freq("test", info={"frequency": 850,
                                      "coreVoltage": 1300})
        self.assertEqual(t.freq, 575.0)  # never 825 (an increase)

    def test_backoff_may_drop_below_the_frequency_floor(self):
        t = make_tuner()
        t.freq, t.volt = 410.0, 1150.0
        t._backoff_freq("test", info={"frequency": 410,
                                      "coreVoltage": 1150})
        # min_frequency is 400: a protective backoff may go under it.
        self.assertEqual(t.freq, 385.0)


# ----------------------------------------------------- VR anti-oscillation

class TestVrAntiOsc(unittest.TestCase):

    def test_failed_backoff_does_not_feed_the_guard(self):
        t = make_tuner()
        t.api.patch_settings.return_value = False
        for _ in range(4):
            t._check_safety(readings(vrTemp=86))
        self.assertEqual(len(t._vr_backoff_log), 0)
        self.assertLess(t._vr_cooldown_until, time.monotonic())
        self.assertNotIn("vr_anti_oscillation", alert_codes(t))

    def test_successful_backoff_records_the_start_pair(self):
        t = make_tuner()
        t.freq, t.volt = 800.0, 1180.0
        t._check_safety(readings(vrTemp=86))
        # The recorded pair is the one the backoff STARTED from, not the
        # post-backoff pair.
        self.assertEqual(t._vr_backoff_log[-1][1], (800.0, 1180.0))
        self.assertEqual((t.freq, t.volt), (775.0, 1160.0))


# ---------------------------------------------------------- silent cores

class TestCores(unittest.TestCase):

    def test_failed_backoff_keeps_budget_and_restores_pair(self):
        t = make_core_tuner()
        t.api.patch_settings.return_value = False
        t._base_volt = 1180.0
        t.freq, t.volt = 800.0, 1200.0
        t._check_cores(readings(frequency=800, coreVoltage=1200))
        self.assertEqual(t._backoffs, 0)
        t.watcher.reset.assert_not_called()
        self.assertEqual((t.freq, t.volt), (800.0, 1200.0))
        self.assertIn("silent_cores_backoff_failed", alert_codes(t))
        self.assertNotIn("silent_cores", alert_codes(t))

    def test_confirmed_backoff_consumes_budget(self):
        t = make_core_tuner()
        t._base_volt = 1180.0
        t.freq, t.volt = 800.0, 1200.0
        t._check_cores(readings(frequency=800, coreVoltage=1200))
        self.assertEqual(t._backoffs, 1)
        t.watcher.reset.assert_called_once()
        self.assertIn("silent_cores", alert_codes(t))
        self.assertEqual(t.freq, 775.0)

    def test_restart_alert_fires_before_the_post(self):
        t = make_core_tuner()
        t._backoffs = 2
        t._last_core_restart = -10**6
        order = []
        t.alerter.alert.side_effect = (
            lambda *a, **k: order.append(("alert", a[1])))
        t.api.restart.side_effect = (
            lambda *a, **k: order.append(("restart",)) or True)
        t._check_cores(readings(frequency=800, coreVoltage=1180))
        self.assertEqual(order[0], ("alert", "silent_cores_restart"))
        self.assertEqual(order[1], ("restart",))

    def test_refused_restart_does_not_arm_the_cooldown(self):
        t = make_core_tuner()
        t.api.restart.return_value = False
        t._backoffs = 2
        t._last_core_restart = -10**6
        t._check_cores(readings(frequency=800, coreVoltage=1180))
        self.assertEqual(t._last_core_restart, -10**6)
        self.assertEqual(t._backoffs, 2)
        self.assertIn("silent_cores_restart_failed", alert_codes(t))

    def test_accepted_restart_arms_the_cooldown(self):
        t = make_core_tuner()
        t._backoffs = 2
        t._last_core_restart = -10**6
        t._check_cores(readings(frequency=800, coreVoltage=1180))
        self.assertGreater(t._last_core_restart, -10**6)
        self.assertEqual(t._backoffs, 0)
        self.assertIn("silent_cores_restart", alert_codes(t))


# ------------------------------------------------------------- autonomy

class TestAutonomy(unittest.TestCase):

    def test_failed_safe_patch_restores_the_baseline_voltage(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150}})
        t.api.patch_settings.return_value = False
        t._base_volt = 1200.0
        t.freq, t.volt = 800.0, 1200.0
        self.assertFalse(t._autonomy_apply_safe(time.monotonic()))
        self.assertEqual((t.freq, t.volt), (800.0, 1200.0))
        self.assertEqual(t._base_volt, 1200.0)

    def test_successful_safe_patch_applies_the_validated_pair(self):
        t = make_tuner({"safe": {"frequency": 525, "coreVoltage": 1150}})
        t._base_volt = 1200.0
        t.freq, t.volt = 800.0, 1200.0
        self.assertTrue(t._autonomy_apply_safe(time.monotonic()))
        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))
        self.assertEqual(t._base_volt, 1150.0)


# --------------------------------------------------------- _apply commit

class TestApplyCommit(unittest.TestCase):

    def test_failed_patch_keeps_measurement_state(self):
        t = make_tuner()
        t.api.patch_settings.return_value = False
        t._climb_probe = "sentinel"
        t._rail_window_min = 4.9
        self.assertFalse(t._apply("test"))
        self.assertEqual(t._climb_probe, "sentinel")
        self.assertEqual(t._rail_window_min, 4.9)

    def test_confirmed_patch_invalidates_measurement_state(self):
        t = make_tuner()
        t._climb_probe = "sentinel"
        t._rail_window_min = 4.9
        self.assertTrue(t._apply("test"))
        self.assertIsNone(t._climb_probe)
        self.assertIsNone(t._rail_window_min)

    def test_no_apply_rehearsal_commits_like_a_real_write(self):
        t = make_tuner()
        t.no_apply = True
        t._climb_probe = "sentinel"
        t._rail_window_min = 4.9
        self.assertTrue(t._apply("test"))
        self.assertIsNone(t._climb_probe)
        self.assertIsNone(t._rail_window_min)

    def test_envelope_floor_false_skips_the_frequency_floor(self):
        t = make_tuner()
        t.freq, t.volt = 385.0, 1150.0
        self.assertTrue(t._apply("test", envelope_floor=False))
        self.assertEqual(t.freq, 385.0)

    def test_envelope_floor_true_clamps_back(self):
        t = make_tuner()
        t.freq, t.volt = 385.0, 1150.0
        self.assertTrue(t._apply("test"))
        self.assertEqual(t.freq, 400.0)


# ---------------------------------------------------------------- hang

class TestHang(unittest.TestCase):

    def _frozen(self):
        return readings(hashRate_1m=0, hashRate=0)

    def test_refused_restart_keeps_the_detector_armed(self):
        t = make_tuner()
        t._ever_positive_hashrate = True
        t._confirm_flatline = mock.Mock(return_value=True)
        t.api.restart.return_value = False
        for _ in range(3):
            t._check_hang(self._frozen())
        self.assertIn("hang_restart_failed", alert_codes(t))
        self.assertTrue(t._ever_positive_hashrate)

    def test_accepted_restart_disarms_the_zero_hang_latch(self):
        t = make_tuner()
        t._ever_positive_hashrate = True
        t._confirm_flatline = mock.Mock(return_value=True)
        for _ in range(3):
            t._check_hang(self._frozen())
        self.assertIn("hang", alert_codes(t))
        self.assertNotIn("hang_restart_failed", alert_codes(t))
        self.assertFalse(t._ever_positive_hashrate)


# ------------------------------------------------------------- flatline

class TestFlatline(unittest.TestCase):

    def test_halt_aborts_immediately_without_api_calls(self):
        t = make_tuner({"tuning": {"hang_confirm_readings": 3,
                                   "hang_confirm_interval_s": 0}})
        t._halt.set()
        t.api.get_info.side_effect = AssertionError("must not be called")
        self.assertFalse(t._confirm_flatline())
        t.api.get_info.assert_not_called()

    def test_identical_raw_readings_confirm(self):
        t = make_tuner({"tuning": {"hang_confirm_readings": 3,
                                   "hang_confirm_interval_s": 0}})
        t.api.get_info.return_value = readings(hashRate=100)
        self.assertTrue(t._confirm_flatline())

    def test_varying_raw_readings_refuse(self):
        t = make_tuner({"tuning": {"hang_confirm_readings": 3,
                                   "hang_confirm_interval_s": 0}})
        t.api.get_info.side_effect = [readings(hashRate=100),
                                      readings(hashRate=100),
                                      readings(hashRate=101)]
        self.assertFalse(t._confirm_flatline())


# ----------------------------------------------------------------- fan

class TestFan(unittest.TestCase):

    def test_transport_failure_schedules_a_retry(self):
        t = make_tuner({"regulation": {"fan_startup_retry_s": 60}})
        t.api.patch_fields.return_value = False
        before = time.monotonic()
        t._fan_startup_config()
        self.assertTrue(t._fan_active)
        delay = t._fan_startup_retry_at - before
        self.assertGreaterEqual(delay, 59.0)
        self.assertLessEqual(delay, 60.5)

    def test_unreadable_verification_schedules_a_retry(self):
        t = make_tuner({"regulation": {"fan_startup_retry_s": 60}})
        t.api.get_info.return_value = None
        t._fan_startup_config()
        self.assertTrue(t._fan_active)
        self.assertIsNotNone(t._fan_startup_retry_at)

    def test_coherent_wrong_reread_disarms_the_boosts(self):
        t = make_tuner()
        t.api.get_info.return_value = readings(temptarget=60)
        t._fan_startup_config()
        self.assertFalse(t._fan_active)
        self.assertIsNone(t._fan_startup_retry_at)

    def test_zero_fanspeed_boost_falls_back_to_the_floor(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=0.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 30})

    def test_measured_fanspeed_still_drives_the_boost(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=40.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 60})


# -------------------------------------------------------------- rail cap

class TestRailCap(unittest.TestCase):

    def _rail_limited(self, t):
        t._rail_limited[600.0] = {"ts": time.monotonic(), "chute": 0.1,
                                  "rail_v": 4.7}
        t._rail_window_min = None

    def test_probe_at_the_rail_cap_is_exclusive(self):
        t = make_tuner()
        self._rail_limited(t)
        t.freq = 575.0
        pair, kind = t._next_probe_pair(time.monotonic(),
                                        readings(vrTemp=50, temp=50))
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_probe_below_the_rail_cap_still_climbs(self):
        t = make_tuner()
        self._rail_limited(t)
        t.freq = 550.0
        pair, kind = t._next_probe_pair(time.monotonic(),
                                        readings(vrTemp=50, temp=50))
        self.assertEqual(pair, (575.0, 1150.0))
        self.assertEqual(kind, "coarse")


# -------------------------------------------------------- pair mismatch

class TestPairMismatch(unittest.TestCase):

    def _mismatch(self, t):
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(frequency=775, coreVoltage=1180))

    def test_mismatches_warn_while_below_the_threshold(self):
        t = make_tuner()
        for _ in range(3):
            self._mismatch(t)
        codes = alert_codes(t)
        self.assertEqual(codes.count("performance_pair_mismatch"), 3)
        self.assertNotIn("performance_pair_hold", codes)
        self.assertFalse(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 3)

    def test_hold_latches_at_the_configured_cycles(self):
        t = make_tuner()
        for _ in range(4):
            self._mismatch(t)
        self.assertTrue(t._pair_mismatch_hold)
        self.assertIn("performance_pair_hold", alert_codes(t))

    def test_hold_gates_the_automatic_tuning(self):
        t = make_tuner()
        t._pair_mismatch_hold = True
        t._pair_mismatch_streak = 9
        t.performance = mock.Mock()
        t.performance.hold = False
        self._mismatch(t)
        t.performance.update.assert_not_called()

    def test_matching_pair_releases_the_hold(self):
        t = make_tuner()
        t._pair_mismatch_hold = True
        t._pair_mismatch_streak = 9
        t._last_climb = time.monotonic() - 10**6
        t._performance_tuning(readings(frequency=525, coreVoltage=1150))
        self.assertFalse(t._pair_mismatch_hold)
        self.assertEqual(t._pair_mismatch_streak, 0)
        self.assertIn("performance_pair_resumed", alert_codes(t))

    def test_custom_cycle_count_is_honoured(self):
        t = make_tuner({"tuning": {"pair_mismatch_hold_cycles": 2}})
        for _ in range(2):
            self._mismatch(t)
        self.assertTrue(t._pair_mismatch_hold)


# --------------------------------------------------------------- refine

class TestRefine(unittest.TestCase):

    def test_refinement_is_selected_not_dwelled(self):
        t = make_tuner()
        t.performance.state = "ready"
        t.performance.best_pair = (525.0, 1150.0)
        t.performance.conform_pair = (525.0, 1150.0)
        t.performance.last_verdict = "conform"
        old_refine = time.monotonic() - 10**6
        t._last_refine = old_refine
        now = time.monotonic()
        pair, kind = t._next_probe_pair(now, readings(vrTemp=81))
        self.assertEqual(pair, (525.0, 1140.0))
        self.assertEqual(kind, "refine")
        self.assertEqual(t._refine_selected, now)
        self.assertEqual(t._last_refine, old_refine)

    def test_confirmed_patch_starts_the_dwell(self):
        t = make_tuner()
        selected = mock_performance(t, (525.0, 1140.0))
        t._last_climb = time.monotonic() - 10**6
        t._last_refine = time.monotonic() - 10**6
        t._performance_tuning(
            readings(vrTemp=81, frequency=525, coreVoltage=1150))
        self.assertIsNotNone(selected[0])
        self.assertEqual(t._last_refine, selected[0])
        self.assertIsNone(t._refine_selected)

    def test_failed_patch_leaves_the_selection_pending(self):
        t = make_tuner()
        t.api.patch_settings.return_value = False
        old_refine = time.monotonic() - 10**6
        selected = mock_performance(t, (525.0, 1140.0))
        t._last_climb = time.monotonic() - 10**6
        t._last_refine = old_refine
        t._performance_tuning(
            readings(vrTemp=81, frequency=525, coreVoltage=1150))
        self.assertIsNotNone(selected[0])
        self.assertEqual(t._refine_selected, selected[0])
        self.assertEqual(t._last_refine, old_refine)
        self.assertIn("performance_apply_failed", alert_codes(t))


# ------------------------------------------------- efficiency controller

class TestEfficiencyController(unittest.TestCase):

    def make_controller(self):
        return EfficiencyController(
            min_frequency=400, max_frequency=900,
            min_core_voltage=1000, max_core_voltage=1300,
            freq_step=25, volt_step=20, gh_per_mhz=1.0,
            stability_ratio=0.5, settle_s=10, window_s=30,
            min_samples=3, min_improvement_ratio=0.02,
            max_evaluations=12, max_j_per_th=None)

    def test_transport_failure_keeps_the_candidate_eligible(self):
        c = self.make_controller()
        c.state = "candidate"
        c.evaluation_pair = (575, 1160)
        c.on_apply_failed(confirmed=False)
        self.assertNotIn((575, 1160), c.visited)
        self.assertIsNone(c.evaluation_pair)

    def test_confirmed_failure_marks_the_candidate_visited(self):
        c = self.make_controller()
        c.state = "candidate"
        c.evaluation_pair = (575, 1160)
        c.on_apply_failed(confirmed=True)
        self.assertIn((575, 1160), c.visited)

    def test_restore_failure_holds_in_both_cases(self):
        for confirmed in (False, True):
            c = self.make_controller()
            c.state = "restore"
            c.on_apply_failed(confirmed=confirmed)
            self.assertEqual(c.state, "hold")
            self.assertEqual(c.hold_reason, "restore_apply_failed")


# ---------------------------------------------------------------- alerts

class TestAlerts(unittest.TestCase):

    def test_zombie_tracking_rearms_after_reachable(self):
        a = Alerter(tempfile.mkdtemp(), repeat_alert_s=0, dry_run=True,
                    zombie_after_s=100)
        a.alert("m1", "unreachable", "api down")
        a.check_zombies(time.monotonic() + 200)
        self.assertIn("m1", a._zombie_alerted)
        # Reachable again: the tracking is re-armed...
        a.note_reachable("m1")
        self.assertNotIn("m1", a._zombie_alerted)
        self.assertNotIn("m1", a._zombies)
        # ...so a SECOND outage can raise miner_zombie again.
        a._last_alert.clear()
        a.alert("m1", "unreachable", "api down again")
        a.check_zombies(time.monotonic() + 200)
        self.assertIn("m1", a._zombie_alerted)

    def test_persist_state_serializes_a_snapshot(self):
        a = Alerter(tempfile.mkdtemp(), dry_run=True)
        a.alert("m1", "unreachable", "x")
        with mock.patch("bitaxe_autotune.alerts._dump_json_private") as dump:
            a._persist_state(force=True)
            payload = dump.call_args[0][1]
        self.assertIsNot(payload["active"], a._active)
        self.assertIsNot(payload["active"]["m1"], a._active["m1"])
        payload["active"]["m1"]["zzz"] = 1
        self.assertNotIn("zzz", a._active["m1"])

    def test_webhook_masking_hides_the_whole_query(self):
        masked = _mask_webhook_url(
            "https://hooks.example/x/y?token=abc123&key=zzz")
        self.assertEqual(masked, "https://hooks.example/x/y?***")
        self.assertNotIn("abc123", masked)

    def test_webhook_masking_still_masks_telegram_tokens(self):
        masked = _mask_webhook_url(
            "https://api.telegram.org/bot123:AAff/send?chat_id=42")
        self.assertNotIn("bot123", masked)
        self.assertNotIn("42", masked.split("?")[0])
        self.assertIn("api.telegram.org", masked)


# ------------------------------------------------------------------- api

def _ok(body="{}"):
    resp = mock.Mock()
    resp.read = mock.Mock(return_value=body.encode())
    ctx = mock.Mock()
    ctx.__enter__ = mock.Mock(return_value=resp)
    ctx.__exit__ = mock.Mock(return_value=False)
    return ctx


class TestApi(unittest.TestCase):

    def test_get_info_rejects_non_dict_bodies(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("bitaxe_autotune.api.urllib.request.urlopen",
                        return_value=_ok("[]")):
            self.assertIsNone(client.get_info())
        with mock.patch("bitaxe_autotune.api.urllib.request.urlopen",
                        return_value=_ok("")):
            self.assertIsNone(client.get_info())

    def test_patch_settings_rejects_non_dict_bodies(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("bitaxe_autotune.api.urllib.request.urlopen",
                        return_value=_ok('"ok"')):
            self.assertFalse(client.patch_settings(1150, 525))

    def test_patch_fields_rejects_non_dict_bodies(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("bitaxe_autotune.api.urllib.request.urlopen",
                        return_value=_ok("42")):
            self.assertFalse(client.patch_fields({"minFanSpeed": 30}))

    def test_restart_rejects_non_dict_bodies(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("bitaxe_autotune.api.urllib.request.urlopen",
                        return_value=_ok("null")):
            self.assertFalse(client.restart())

    def test_patch_fields_without_fan_keys_makes_no_request(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        client._request = mock.Mock(return_value=True)
        self.assertFalse(client.patch_fields({}))
        self.assertFalse(client.patch_fields({"frequency": 525,
                                              "coreVoltage": 1150}))
        client._request.assert_not_called()

    def test_unknown_route_warns_once(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        err = urllib.error.HTTPError("http://x", 404, "Not Found", {}, None)
        with mock.patch("bitaxe_autotune.api.urllib.request.urlopen",
                        side_effect=[err, err]), \
                mock.patch("bitaxe_autotune.api.logger") as log:
            self.assertIsNone(client.get_info())
            self.assertIsNone(client.get_info())
        self.assertEqual(log.warning.call_count, 1)


# ---------------------------------------------------------------- config

class TestConfig(unittest.TestCase):

    def test_nan_is_rejected_everywhere(self):
        raw = raw_config({"limits": {"max_temp": float("nan")}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_infinity_is_rejected(self):
        raw = raw_config({"limits": {"max_power_w": float("inf")}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_negative_climb_interval_is_rejected(self):
        raw = raw_config({"tuning": {"climb_interval_s": -1}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_fractional_pair_mismatch_cycles_are_rejected(self):
        raw = raw_config({"tuning": {"pair_mismatch_hold_cycles": 2.5}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_zero_refine_freq_step_is_rejected(self):
        raw = raw_config({"regulation": {"refine_freq_step": 0}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_zero_hysteresis_is_rejected(self):
        raw = raw_config({"thermal": {"hysteresis_c": 0}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_zero_corewatch_min_results_is_rejected(self):
        raw = raw_config({"corewatch": {"enabled": True, "num_cores": 128,
                                        "min_results": 0}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_input_v_bounds_must_be_ordered(self):
        raw = raw_config({"limits": {"min_input_v": 5.5}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_fractional_start_frequency_is_rejected(self):
        raw = raw_config({"start": {"frequency": 525.5,
                                    "coreVoltage": 1150}})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_url_or_credentials_in_ip_are_rejected(self):
        raw = raw_config({"ip": "http://user@10.0.0.1"})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_duplicate_miner_names_are_rejected(self):
        raw = raw_config()
        raw["miners"].append(dict(BASE_MINER, ip="10.0.0.2"))
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_duplicate_miner_ips_are_rejected(self):
        raw = raw_config()
        raw["miners"].append(dict(BASE_MINER, name="t2"))
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_unknown_log_level_is_rejected(self):
        raw = raw_config(global_overrides={"log_level": "bogus"})
        with self.assertRaises(ValueError):
            build_config(raw)

    def test_log_level_is_normalized(self):
        raw = raw_config(global_overrides={"log_level": "Debug"})
        cfg = build_config(raw)
        self.assertEqual(cfg["global"]["log_level"], "DEBUG")

    def test_v244_defaults_are_present(self):
        cfg = build_config(raw_config())
        miner = cfg["miners"][0]
        self.assertEqual(miner["tuning"]["restart_confirm_s"], 300)
        self.assertEqual(miner["tuning"]["pair_mismatch_hold_cycles"], 4)
        self.assertEqual(miner["regulation"]["fan_startup_retry_s"], 300)

    def test_public_config_copy_strips_secrets(self):
        raw = raw_config({"password": "s3cret"},
                         {"alert": {"webhook_url": "https://hook.example/x",
                                    "alert_repeat_s": 3600}})
        cfg = build_config(raw)
        copy = public_config_copy(cfg)
        self.assertNotIn("webhook_url", copy["global"]["alert"])
        self.assertNotIn("password", copy["miners"][0])
        # The public copy must still build into a valid config.
        build_config(copy)


# ---------------------------------------------------------------- wizard

class TestWizard(unittest.TestCase):

    def test_password_is_read_via_getpass(self):
        with mock.patch("bitaxe_autotune.wizard.ask",
                        return_value="b1"), \
                mock.patch("bitaxe_autotune.wizard.ask_choice",
                           return_value="climb"), \
                mock.patch("bitaxe_autotune.wizard.ask_int",
                           return_value=40), \
                mock.patch("bitaxe_autotune.wizard.getpass.getpass",
                           return_value="pw123") as getpass:
            answers = prompt_entry("10.0.0.1", {"hostname": "b1"})
        self.assertEqual(answers["password"], "pw123")
        getpass.assert_called_once()

    def test_min_level_accepts_critical(self):
        ask_fn = mock.Mock(side_effect=["https://hook.example/x",
                                        "critical"])
        with mock.patch("bitaxe_autotune.wizard.probe_webhook",
                        return_value=(True, "")):
            answers = prompt_global(ask_fn=ask_fn)
        self.assertEqual(answers["min_level"], "critical")


# ------------------------------------------------------------------ misc

class TestMisc(unittest.TestCase):

    def test_status_module_shares_the_webhook_limit(self):
        from bitaxe_autotune import alerts, status
        self.assertIs(status.WEBHOOK_FAIL_STREAK_LIMIT,
                      alerts.WEBHOOK_FAIL_STREAK_LIMIT)

    def test_status_exposes_the_pair_mismatch_block(self):
        t = make_tuner()
        t._pair_mismatch_hold = True
        t._pair_mismatch_streak = 4
        payload = t._write_status(readings(), None)
        self.assertTrue(payload["pair_mismatch"]["hold"])
        self.assertEqual(payload["pair_mismatch"]["streak"], 4)
        self.assertEqual(payload["pair_mismatch"]["cycles_required"], 4)

    def test_gitignore_hides_local_configs(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, ".gitignore"), encoding="utf-8") as fh:
            gitignore = fh.read()
        self.assertIn("config.ini", gitignore)
        self.assertIn("*.ini.local", gitignore)

    def test_example_ini_documents_the_v244_keys(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "config.example.ini"),
                  encoding="utf-8") as fh:
            example = fh.read()
        self.assertIn("2.4.4", example)
        for key in ("restart_confirm_s", "pair_mismatch_hold_cycles",
                    "fan_startup_retry_s", "climb_progress_enabled"):
            self.assertIn(key, example)
        self.assertIn("[miner.bitaxe-Old.performance]", example)
        self.assertIn("[miner.bitaxe-New.performance]", example)
        self.assertIn("[miner.bitaxe-Old.autonomy]", example)
        self.assertIn("[miner.bitaxe-New.autonomy]", example)

    def test_new_alert_messages_match_the_catalog_extracts(self):
        messages = {
            "restart_not_confirmed":
                "restart requested 400s ago but the miner never restarted "
                "(uptime unchanged); tuning continues without waiting "
                "for a restore",
            "hang_restart_failed":
                "hashrate frozen at 0.0 GH/s, but the restart request "
                "failed; the hang detector stays armed and will retry",
            "silent_cores_backoff_failed":
                "32 contiguous silent cores (start core 32): frequency "
                "backoff PATCH failed; target restored, retrying on the "
                "next reading",
            "silent_cores_restart_failed":
                "32 contiguous silent cores (start core 32): restart "
                "request failed; cooldown not armed, retrying when the "
                "API answers",
            "performance_pair_hold":
                "AxeOS reports 775 MHz / 1180 mV instead of target 525 / "
                "1150 for 4 consecutive readings; automatic tuning HELD "
                "until the miner runs the target pair again (or a "
                "validated envelope adopts the external pair)",
            "performance_pair_resumed":
                "AxeOS runs the target pair again (525 MHz / 1150 mV); "
                "automatic tuning resumed",
        }
        for code, message in messages.items():
            for catalog in (messages_fr, messages_en):
                extracts = catalog.CODES[code]["extract"]
                self.assertTrue(any(re.search(x, message)
                                    for x in extracts),
                                f"{code} extract does not match the "
                                f"tuner message")


if __name__ == "__main__":
    unittest.main()
