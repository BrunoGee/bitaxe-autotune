"""v1.6.2/v1.6.3 regressions: tuning safety and envelope handling."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import build_config, load_config
from bitaxe_autotune.corewatcher import CoreWatcher
from bitaxe_autotune.main import _log_config_warnings
from bitaxe_autotune.main import main as daemon_main
from bitaxe_autotune.tuner import MinerTuner


BASE_MINER = {
    "name": "t1",
    "ip": "10.0.0.1",
    "mode": "climb",
    "start": {"frequency": 525, "coreVoltage": 1150},
    "tuning": {
        "sample_interval_s": 15,
        "settle_s": 90,
        "climb_interval_s": 300,
        "climb_min_gain_ratio": 0.01,
        "post_restart_settle_s": 300,
        "post_restart_healthy_samples": 2,
        "hang_identical_reads": 3,
    },
    "corewatch": {"enabled": False},
}


def load_raw(miner_overrides=None, global_overrides=None):
    raw = {"miners": [dict(BASE_MINER, **(miner_overrides or {}))]}
    raw.update(global_overrides or {})
    if any("validated" in m for m in raw["miners"]):
        # « validated » n'est pas encore exprimable en INI (sous-section
        # [miner.X.validated] prévue en v2.6.0) : ces tests valident le
        # daemon via build_config, sans round-trip fichier.
        return build_config(raw)
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(raw, fh)
        path = fh.name
    try:
        return load_config(path)
    finally:
        os.unlink(path)


def make_tuner(miner_overrides=None, global_overrides=None):
    global_cfg = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "history_dir": tempfile.mkdtemp(),
    }
    global_cfg.update(global_overrides or {})
    cfg = load_raw(miner_overrides, global_cfg)
    alerter = mock.Mock()
    alerter.status_dir = cfg["global"]["status_dir"]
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


class PausingDeque(deque):
    """Real deque whose iterator paused inside health() for a thread test."""

    def __init__(self, items, started, release):
        super().__init__(items)
        self.started = started
        self.release = release

    def __iter__(self):
        iterator = super().__iter__()
        try:
            first = next(iterator)
        except StopIteration:
            return
        self.started.set()
        if not self.release.wait(2):
            raise RuntimeError("test did not release the iterator")
        yield first
        yield from iterator


class TestCoreWatcherConcurrency(unittest.TestCase):

    def test_add_cannot_mutate_deque_during_health_iteration(self):
        watcher = CoreWatcher(num_cores=4, window_s=600,
                              min_results=1, min_silent_run=2)
        started = threading.Event()
        release = threading.Event()
        writer_done = threading.Event()
        watcher._events = PausingDeque(
            [(1000.0, 0, 0), (1000.0, 0, 1)], started, release)
        errors = []

        def read_health():
            try:
                watcher.health(now=1001.0)
            except Exception as err:  # surfaced in the main test thread
                errors.append(err)

        def add_result():
            try:
                watcher.add(2, timestamp=1001.0, asic_id=0)
            except Exception as err:
                errors.append(err)
            finally:
                writer_done.set()

        reader = threading.Thread(target=read_health)
        writer = threading.Thread(target=add_result)
        reader.start()
        self.assertTrue(started.wait(1), "health never started iterating")
        writer.start()
        # Without a lock the writer finishes here and mutates the active
        # deque iterator. With the fix it waits until health() releases it.
        writer_done.wait(0.1)
        release.set()
        reader.join(timeout=2)
        writer.join(timeout=2)
        self.assertFalse(reader.is_alive(), "health thread deadlocked")
        self.assertFalse(writer.is_alive(), "writer thread deadlocked")
        self.assertTrue(writer_done.is_set())
        self.assertEqual(errors, [])

    def test_concurrent_add_health_and_reset_stress(self):
        watcher = CoreWatcher(num_cores=8, window_s=600,
                              min_results=1000, min_silent_run=3)
        workers = [("add", 0), ("add", 1), ("health", 0),
                   ("health", 1), ("reset", 0)]
        barrier = threading.Barrier(len(workers) + 1)
        errors = []

        def run(kind, worker_id):
            try:
                barrier.wait()
                for index in range(250):
                    if kind == "add":
                        watcher.add((index + worker_id) % 8,
                                    timestamp=1000.0 + index * 0.001)
                    elif kind == "health":
                        watcher.health(now=1001.0)
                    else:
                        watcher.reset()
            except Exception as err:
                errors.append(err)

        threads = [threading.Thread(target=run, args=item) for item in workers]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])


class TestMeasuredClimbProgress(unittest.TestCase):

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_flat_unstable_step_restores_best_and_never_raises_voltage(self):
        """Regression for the observed 1220 -> 1300 mV voltage spiral."""
        tuner = make_tuner()
        tuner.freq, tuner.volt = 875.0, 1220.0
        tuner._last_climb = time.monotonic() - 1000
        # 1650/1785 = 92.4%: stable enough to attempt the 900 MHz probe.
        tuner._performance_tuning(readings(
            frequency=875, coreVoltage=1220, hashRate=1650,
            hashRate_1m=1650, expectedHashrate=1785))
        self.assertEqual((tuner.freq, tuner.volt), (900.0, 1220.0))
        if hasattr(tuner, "_climb_probe"):
            self.assertIsNotNone(tuner._climb_probe)

        # The miner still runs, but the extra 25 MHz gives no hashrate. The
        # candidate is now below 92% of expected: v1.6.1 raised voltage here.
        tuner._last_climb = time.monotonic() - 100
        tuner._performance_tuning(readings(
            frequency=900, coreVoltage=1220, hashRate=1650,
            hashRate_1m=1650, expectedHashrate=1836))
        self.assertEqual((tuner.freq, tuner.volt), (875.0, 1220.0))
        self.assertTrue(tuner._climb_hold)
        self.assertIsNone(getattr(tuner, "_climb_probe", None))
        self.assertEqual(tuner.api.patch_settings.call_count, 2)
        for call in tuner.api.patch_settings.call_args_list:
            self.assertLessEqual(call.args[0], 1220)

        # A later healthy-looking sample must not release the latched hold or
        # start another climb/voltage cycle by itself.
        tuner._last_climb = time.monotonic() - 1000
        tuner._performance_tuning(readings(
            frequency=875, coreVoltage=1220, hashRate=1800,
            hashRate_1m=1800, expectedHashrate=1785))
        self.assertEqual((tuner.freq, tuner.volt), (875.0, 1220.0))
        self.assertEqual(tuner.api.patch_settings.call_count, 2)
        alert_codes = [call.args[1] for call in tuner.alerter.alert.call_args_list]
        self.assertIn("climb_no_progress", alert_codes)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_productive_step_is_kept_and_allows_the_next_probe(self):
        tuner = make_tuner()
        tuner.freq, tuner.volt = 800.0, 1180.0
        tuner._last_climb = time.monotonic() - 1000
        tuner._performance_tuning(readings())
        self.assertEqual((tuner.freq, tuner.volt), (825.0, 1180.0))

        # +3.75% measured gain: above the configured 1% minimum and stable.
        tuner._last_climb = time.monotonic() - 100
        tuner._performance_tuning(readings(
            frequency=825, coreVoltage=1180, hashRate=1660,
            hashRate_1m=1660, expectedHashrate=1683))
        self.assertEqual((tuner.freq, tuner.volt), (825.0, 1180.0))
        self.assertFalse(tuner._climb_hold)
        self.assertIsNone(tuner._climb_probe)
        self.assertEqual(tuner._best_climb_pair, (825.0, 1180.0))

        tuner._last_climb = time.monotonic() - 1000
        tuner._performance_tuning(readings(
            frequency=825, coreVoltage=1180, hashRate=1660,
            hashRate_1m=1660, expectedHashrate=1683))
        self.assertEqual((tuner.freq, tuner.volt), (850.0, 1180.0))
        self.assertIsNotNone(tuner._climb_probe)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_probe_waits_for_the_full_settle_window(self):
        tuner = make_tuner()
        tuner.freq, tuner.volt = 800.0, 1180.0
        tuner._last_climb = time.monotonic() - 1000
        tuner._performance_tuning(readings())
        patch_count = tuner.api.patch_settings.call_count
        tuner._last_climb = time.monotonic() - 10
        tuner._performance_tuning(readings(
            frequency=825, coreVoltage=1180, hashRate=1600,
            hashRate_1m=1600, expectedHashrate=1683))
        self.assertEqual((tuner.freq, tuner.volt), (825.0, 1180.0))
        self.assertFalse(tuner._climb_hold)
        self.assertEqual(tuner.api.patch_settings.call_count, patch_count)


class TestProtectiveRestartRecovery(unittest.TestCase):

    def test_restart_restores_start_then_waits_for_healthy_samples(self):
        tuner = make_tuner()
        tuner.freq, tuner.volt = 900.0, 1300.0
        tuner._climb_hold = True
        self.assertTrue(tuner._restart())
        # v2.4.4 (design B): the POST is only a REQUEST; the recovery is
        # armed when the uptime drop CONFIRMS the reboot.
        self.assertFalse(tuner._restart_restore_pending)
        self.assertFalse(tuner._post_restart_hold)
        tuner._confirm_restart_recovery()
        self.assertTrue(tuner._restart_restore_pending)
        self.assertTrue(tuner._post_restart_hold)
        self.assertFalse(tuner._climb_hold)

        self.assertTrue(tuner._restore_start_after_restart())
        self.assertEqual((tuner.freq, tuner.volt), (525.0, 1150.0))
        tuner.api.patch_settings.assert_called_once_with(1150, 525)
        self.assertFalse(tuner._restart_restore_pending)
        self.assertTrue(tuner._post_restart_hold)
        restored_at = tuner._post_restart_restored_at

        with mock.patch("bitaxe_autotune.tuner.time.monotonic",
                        return_value=restored_at + 299):
            self.assertTrue(tuner._post_restart_tuning_blocked(
                readings(frequency=525, coreVoltage=1150,
                             hashRate=1000, hashRate_1m=1000)))
        with mock.patch("bitaxe_autotune.tuner.time.monotonic",
                        return_value=restored_at + 300.5):
            self.assertTrue(tuner._post_restart_tuning_blocked(
                readings(frequency=525, coreVoltage=1150,
                             hashRate=1000, hashRate_1m=1000)))
            self.assertEqual(tuner._post_restart_healthy, 1)
            self.assertFalse(tuner._post_restart_tuning_blocked(
                readings(frequency=525, coreVoltage=1150,
                             hashRate=1000, hashRate_1m=1000)))
        self.assertFalse(tuner._post_restart_hold)
        self.assertEqual(tuner._best_climb_pair, (525.0, 1150.0))

    def test_failed_start_restore_keeps_tuning_blocked_and_retries(self):
        tuner = make_tuner()
        tuner.api.patch_settings.return_value = False
        self.assertTrue(tuner._restart())
        tuner._confirm_restart_recovery()
        self.assertTrue(tuner._restore_start_after_restart())
        self.assertTrue(tuner._restart_restore_pending)
        self.assertTrue(tuner._post_restart_tuning_blocked(readings()))
        tuner.api.patch_settings.return_value = True
        self.assertTrue(tuner._restore_start_after_restart())
        self.assertFalse(tuner._restart_restore_pending)
        self.assertEqual((tuner.freq, tuner.volt), (525.0, 1150.0))

    def test_post_restart_rechecks_reported_pair_and_reapplies_target(self):
        tuner = make_tuner()
        self.assertTrue(tuner._restart())
        tuner._confirm_restart_recovery()
        self.assertTrue(tuner._restore_start_after_restart())
        restored_at = tuner._post_restart_restored_at

        # The PATCH succeeded, but AxeOS still reports the old external pair.
        # Recovery must not mistake that pair for a healthy restored miner.
        with mock.patch("bitaxe_autotune.tuner.time.monotonic",
                        return_value=restored_at + 300.5):
            self.assertTrue(tuner._post_restart_tuning_blocked(readings(
                frequency=900, coreVoltage=1300,
                hashRate=1800, hashRate_1m=1800)))
        self.assertTrue(tuner._restart_restore_pending)
        self.assertTrue(tuner._post_restart_hold)
        self.assertIsNone(tuner._post_restart_restored_at)

        self.assertTrue(tuner._restore_start_after_restart())
        self.assertEqual((tuner.freq, tuner.volt), (525.0, 1150.0))
        self.assertEqual(tuner.api.patch_settings.call_count, 2)
        tuner.api.patch_settings.assert_called_with(1150, 525)

    def test_run_loop_gate_precedes_protective_restarts(self):
        tuner = make_tuner()
        tuner._initialize_base = mock.Mock()
        tuner._write_status = mock.Mock()
        tuner._check_rejects = mock.Mock()
        tuner._check_safety = mock.Mock(return_value=False)
        tuner._post_restart_tuning_blocked = mock.Mock(return_value=True)
        tuner._protective_checks = mock.Mock(return_value=True)
        tuner._check_hang = mock.Mock(return_value=False)
        tuner._climb = mock.Mock()
        tuner._post_restart_hold = True
        tuner._post_restart_restored_at = time.monotonic()
        calls = 0

        def get_info():
            nonlocal calls
            calls += 1
            if calls == 3:
                # Enter one loop iteration, then leave after that iteration.
                # v2.3: call #2 is the startup fan-config verification
                # read, so the first loop iteration is call #3.
                tuner._halt.set()
            return readings(frequency=525, coreVoltage=1150)

        tuner.api.get_info.side_effect = get_info
        tuner._run()

        tuner._check_safety.assert_called_once()
        tuner._post_restart_tuning_blocked.assert_called_once()
        tuner._protective_checks.assert_not_called()
        tuner._check_hang.assert_not_called()
        tuner._climb.assert_not_called()

    def test_post_restart_hold_suppresses_frozen_sample_restart_loop(self):
        tuner = make_tuner({"tuning": {
            "hang_identical_reads": 2, "hang_confirm_readings": 1,
        }})
        self.assertTrue(tuner._restart())
        tuner._confirm_restart_recovery()
        self.assertTrue(tuner._restore_start_after_restart())
        frozen = {"hashRate": 100.0, "hashRate_1m": 100.0}
        for _ in range(5):
            self.assertFalse(tuner._check_hang(frozen))
        # Only the original protective restart was requested, never a loop.
        self.assertEqual(tuner.api.restart.call_count, 1)
        self.assertEqual(len(tuner._hashrate_hist), 0)

    def test_failed_restart_does_not_arm_restore(self):
        tuner = make_tuner()
        tuner.api.restart.return_value = False
        self.assertFalse(tuner._restart())
        self.assertFalse(tuner._restart_restore_pending)
        self.assertFalse(tuner._post_restart_hold)


class TestGenericEnvelopeAndStatus(unittest.TestCase):

    def test_defaults_are_900_1300_vr85_with_soft_80(self):
        cfg = load_raw()
        miner = cfg["miners"][0]
        self.assertEqual(miner["limits"]["max_frequency"], 900)
        self.assertEqual(miner["limits"]["max_core_voltage"], 1300)
        self.assertEqual(miner["limits"]["max_vr_temp"], 85)
        self.assertEqual(miner["limits"]["vr_temp_margin_c"], 5)
        self.assertEqual(cfg["global"]["hard_envelope"], {
            "max_frequency": 900, "max_core_voltage": 1300,
            "max_vr_temp": 85,
        })

    def test_lower_per_miner_limits_are_accepted(self):
        cfg = load_raw({"limits": {
            "max_frequency": 875, "max_core_voltage": 1210,
            "max_vr_temp": 80,
        }})
        self.assertEqual(cfg["miners"][0]["limits"]["max_frequency"], 875)
        self.assertEqual(cfg["miners"][0]["limits"]["max_core_voltage"], 1210)
        self.assertEqual(cfg["miners"][0]["limits"]["max_vr_temp"], 80)
        # v2.0: the implicit regulation.vr_freeze default (82 °C) cannot
        # stay above a lowered max_vr_temp, so it is clamped just under the
        # ceiling with a visible warning instead of rejecting the config.
        self.assertEqual(cfg["miners"][0]["regulation"]["vr_freeze"], 79.0)
        # v2.1.2: the implicit regulation.vr_zone_low default (80 °C) is
        # likewise clamped below the adjusted freeze zone.
        self.assertEqual(cfg["miners"][0]["regulation"]["vr_zone_low"], 77.0)
        # v2.4: the implicit vr_unfreeze default (80 °C) is clamped too.
        self.assertEqual(cfg["miners"][0]["regulation"]["vr_unfreeze"], 79.0)
        self.assertEqual(len(cfg["warnings"]), 3)
        self.assertIn("regulation.vr_freeze lowered to 79 °C",
                      cfg["warnings"][0])
        self.assertIn("regulation.vr_zone_low lowered to 77 °C",
                      cfg["warnings"][1])
        self.assertIn("regulation.vr_unfreeze lowered to 79 °C",
                      cfg["warnings"][2])

    def test_per_miner_maxima_above_generic_envelope_are_clamped(self):
        cfg = load_raw({"limits": {
            "max_frequency": 925,
            "max_core_voltage": 1320,
            "max_vr_temp": 86,
        }})
        miner = cfg["miners"][0]
        self.assertEqual(miner["limits"]["max_frequency"], 900)
        self.assertEqual(miner["limits"]["max_core_voltage"], 1300)
        self.assertEqual(miner["limits"]["max_vr_temp"], 85)
        self.assertEqual(len(cfg["warnings"]), 3)
        for key, old, new, unit in (
                ("max_frequency", 925, 900, "MHz"),
                ("max_core_voltage", 1320, 1300, "mV"),
                ("max_vr_temp", 86, 85, "°C")):
            with self.subTest(key=key):
                warning = next(w for w in cfg["warnings"]
                               if f"limits.{key} " in w)
                self.assertIn("miners[0] (t1, 10.0.0.1)", warning)
                self.assertIn(
                    f"limits.{key} clamped from {old} {unit} "
                    f"to {new} {unit}", warning)
                self.assertIn(f"global.hard_envelope.{key}", warning)

    def test_clamp_leaves_other_settings_unchanged(self):
        cfg = load_raw({
            "start": {"frequency": 550, "coreVoltage": 1160},
            "limits": {
                "min_frequency": 450, "max_frequency": 950,
                "min_core_voltage": 1050, "max_core_voltage": 1350,
                "max_vr_temp": 86, "max_temp": 64, "max_power_w": 35,
                "vr_temp_margin_c": 4,
            },
            "safe": {"frequency": 525, "coreVoltage": 1150},
            "tuning": {"freq_step": 30},
        })
        miner = cfg["miners"][0]
        self.assertEqual(miner["start"],
                         {"frequency": 550, "coreVoltage": 1160})
        self.assertEqual(miner["safe"]["frequency"], 525)
        self.assertEqual(miner["safe"]["coreVoltage"], 1150)
        self.assertEqual(miner["limits"]["min_frequency"], 450)
        self.assertEqual(miner["limits"]["min_core_voltage"], 1050)
        self.assertEqual(miner["limits"]["max_temp"], 64)
        self.assertEqual(miner["limits"]["max_power_w"], 35)
        self.assertEqual(miner["limits"]["vr_temp_margin_c"], 4)
        self.assertEqual(miner["tuning"]["freq_step"], 30)
        self.assertEqual(cfg["global"]["hard_envelope"], {
            "max_frequency": 900, "max_core_voltage": 1300,
            "max_vr_temp": 85,
        })

    def test_clamp_rechecks_minima(self):
        cases = (
            ({"min_frequency": 910, "max_frequency": 925},
             "min_frequency must be < max_frequency"),
            ({"min_core_voltage": 1310, "max_core_voltage": 1320},
             "min_core_voltage must be < max_core_voltage"),
        )
        for limits, message in cases:
            with self.subTest(limits=limits):
                with self.assertRaisesRegex(ValueError, message):
                    load_raw({"limits": limits})

    def test_clamp_does_not_rewrite_start_or_safe_pairs(self):
        cases = (
            ({"start": {"frequency": 925, "coreVoltage": 1150},
              "limits": {"max_frequency": 950}}, "start.frequency"),
            ({"start": {"frequency": 525, "coreVoltage": 1320},
              "limits": {"max_core_voltage": 1350}}, "start.coreVoltage"),
            ({"safe": {"frequency": 925, "coreVoltage": 1150},
              "limits": {"max_frequency": 950}}, "safe.frequency"),
            ({"safe": {"frequency": 525, "coreVoltage": 1320},
              "limits": {"max_core_voltage": 1350}}, "safe.coreVoltage"),
        )
        for overrides, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    load_raw(overrides)

    def test_validated_envelope_inherits_clamped_limits(self):
        cfg = load_raw({
            "limits": {"max_frequency": 925, "max_core_voltage": 1320},
            "validated": {},
            "safe": {"frequency": 525, "coreVoltage": 1150},
        })
        validated = cfg["miners"][0]["validated"]
        self.assertEqual(validated["max_frequency"], 900)
        self.assertEqual(validated["max_core_voltage"], 1300)
        self.assertEqual(len(cfg["warnings"]), 2)

    def test_explicit_validated_envelope_is_not_clamped(self):
        with self.assertRaisesRegex(ValueError, "inside the hard limits"):
            load_raw({
                "limits": {"max_frequency": 925},
                "validated": {"max_frequency": 925},
                "safe": {"frequency": 525, "coreVoltage": 1150},
            })

    def test_custom_global_envelope_is_preserved_and_used(self):
        envelope = {"max_frequency": 800, "max_core_voltage": 1200,
                    "max_vr_temp": 80}
        cfg = load_raw({"limits": {"max_frequency": 925,
                                   "max_core_voltage": 1320,
                                   "max_vr_temp": 86}},
                       {"hard_envelope": envelope})
        self.assertEqual(cfg["global"]["hard_envelope"], envelope)
        self.assertEqual(cfg["miners"][0]["limits"]["max_frequency"], 800)
        self.assertEqual(cfg["miners"][0]["limits"]["max_core_voltage"], 1200)
        self.assertEqual(cfg["miners"][0]["limits"]["max_vr_temp"], 80)

    def test_dry_run_prints_clamp_warnings_and_effective_limits(self):
        raw = {"miners": [dict(BASE_MINER, name="Old", limits={
            "max_frequency": 925, "max_core_voltage": 1320,
            "max_vr_temp": 86,
        })]}
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        stdout, stderr = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = daemon_main(["-c", path, "--dry-run"])
        finally:
            os.unlink(path)
        self.assertEqual(result, 0)
        self.assertEqual(stderr.getvalue().count("config warning:"), 3)
        self.assertIn("limits.max_vr_temp clamped from 86 °C to 85 °C",
                      stderr.getvalue())
        self.assertIn("limits 400-900 MHz / 1000-1300 mV", stdout.getvalue())
        self.assertIn("VR max 85°C (freeze >= 82°C)", stdout.getvalue())

    def test_clamp_warnings_are_emitted_to_daemon_log(self):
        cfg = load_raw({"limits": {"max_vr_temp": 86}})
        with self.assertLogs("config", level="WARNING") as captured:
            _log_config_warnings(cfg)
        self.assertIn("clamped from 86 °C to 85 °C",
                      "\n".join(captured.output))

    def test_vr_soft_backoff_at_80_and_hard_backoff_at_85(self):
        # v2.0 three zones: 80°C is green (< vr_freeze 82), 82°C freezes
        # ascent without backing off, 85°C (max_vr_temp) backs off.
        green = make_tuner()
        green.freq = 800.0
        green._last_climb = time.monotonic() - 1000
        self.assertFalse(green._check_safety(readings(vrTemp=80)))
        self.assertEqual(green.freq, 800.0)
        self.assertFalse(green._vr_freeze_hold)

        orange = make_tuner()
        orange.freq = 800.0
        orange._last_climb = time.monotonic() - 1000
        self.assertFalse(orange._check_safety(readings(vrTemp=83)))
        self.assertEqual(orange.freq, 800.0)
        self.assertTrue(orange._vr_freeze_hold)
        self.assertTrue(orange._vr_ascent_blocked())

        hard = make_tuner()
        hard.freq = 800.0
        hard._last_climb = time.monotonic() - 1000
        self.assertTrue(hard._check_safety(readings(vrTemp=85)))
        self.assertEqual(hard.freq, 775.0)
        self.assertEqual(hard.alerter.alert.call_args.args[1],
                         "vr_overtemp")
        self.assertTrue(hard._vr_resume_pending)

    @unittest.skip("legacy policy removed in 2.0.1")
    def test_status_exposes_limits_probe_and_is_json_serializable(self):
        tuner = make_tuner()
        tuner.freq, tuner.volt = 800.0, 1180.0
        tuner._last_climb = time.monotonic() - 1000
        tuner._performance_tuning(readings())
        status = tuner._write_status(readings(), None)
        self.assertEqual(status["effective_limits"]["max_frequency_mhz"], 900)
        self.assertEqual(status["effective_limits"]["max_core_voltage_mv"], 1300)
        self.assertEqual(status["effective_limits"]["max_vr_temp_c"], 85)
        self.assertEqual(status["effective_limits"]["vr_freeze_c"], 82)
        self.assertIsNotNone(status["climb_progress"]["probe"])
        json.dumps(status)


if __name__ == "__main__":
    unittest.main()
