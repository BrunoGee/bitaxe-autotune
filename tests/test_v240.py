"""v2.4.0 feature tests.

Covers the six features accepted by hivan on 26/12/2026 plus the five
points of the 24/12 spec that landed in 2.4.0:

1. rail-limited memory (RAM only, reset on daemon/miner restart, cooldown,
   early release on rail recovery, cleared by an accepted probe, visible in
   --status);
2. VR freeze hysteresis (freeze at vr_freeze, release below vr_unfreeze);
3. fan return hysteresis (fan_return_ratio x asic_zone_low) and fan floor
   dwell (fan_min_dwell_s blocks decreases only);
4. reject watchdog smoothing (reject_confirm_cycles, outage intervals
   ignored, count in --status);
5. per-rejected-couple probe cooldown (probe_reject_cooldown_s, staircase
   not blocked);
6. opt-in voltage exploration at the frequency cap (explore_voltage_at_cap,
   gate explore_voltage_gate_v, step explore_volt_step_mv, kind "cap_volt");
7. performance_non_conform alert rate-limit (nc_gate: state change, repeat,
   worsening; verdict itself never gated; last_conformity_ratio in status);
8. sanitized public config copy for status.sh without sudo;
9. generic tools/export-history.sh (refuses without a configured remote);
10. configurable API paths on AxeOSClient.
"""

import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.api import AxeOSClient
from bitaxe_autotune.config import (build_config, load_config,
                                    public_config_copy, write_public_config)
from bitaxe_autotune.performance import HashrateController as PerformanceController
from bitaxe_autotune.tuner import MinerTuner

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_raw(miner_overrides=None, global_overrides=None):
    raw = {"status_dir": tempfile.mkdtemp(),
           "snapshot_dir": tempfile.mkdtemp(),
           "curve_dir": tempfile.mkdtemp(),
           "miners": [{
               "name": "t1",
               "ip": "10.0.0.1",
               "mode": "climb",
               "start": {"frequency": 525, "coreVoltage": 1150},
               "tuning": {"sample_interval_s": 15, "settle_s": 90,
                          "climb_interval_s": 0, "hang_identical_reads": 3},
               "corewatch": {"enabled": False},
           }]}
    raw["miners"][0].update(miner_overrides or {})
    raw.update(global_overrides or {})
    with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                     delete=False) as fh:
        dump_ini_config(raw, fh)
        path = fh.name
    try:
        return load_config(path)
    finally:
        os.unlink(path)


def make_tuner(miner_overrides=None, global_overrides=None):
    cfg = load_raw(miner_overrides, global_overrides)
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
        "frequency": 525, "coreVoltage": 1150,
        "fanspeed": 20.0, "fanrpm": 3600, "minFanSpeed": 20,
        "hashRate": 1000, "hashRate_1m": 1000, "expectedHashrate": 1071,
        "sharesAccepted": 100, "sharesRejected": 0,
    }
    values.update(overrides)
    return values


# ------------------------------------------------------------- 2. VR hysteresis

class TestVrUnfreezeHysteresis(unittest.TestCase):

    def test_freeze_at_82_holds_through_81_and_releases_below_80(self):
        t = make_tuner()
        t._update_vr_zone(82.0)
        self.assertEqual(t._vr_zone, "orange")
        self.assertTrue(t._vr_freeze_hold)
        self.assertTrue(t._vr_ascent_blocked())
        # hysteresis band [80, 82): still frozen, no flapping
        t._update_vr_zone(81.0)
        self.assertTrue(t._vr_freeze_hold)
        self.assertEqual(t._vr_zone, "orange")
        t._update_vr_zone(80.5)
        self.assertTrue(t._vr_freeze_hold)
        # below vr_unfreeze: released
        t._update_vr_zone(79.9)
        self.assertFalse(t._vr_freeze_hold)
        self.assertEqual(t._vr_zone, "green")
        self.assertFalse(t._vr_ascent_blocked())

    def test_freeze_alert_emitted_once_not_per_cycle(self):
        t = make_tuner()
        for vr in (82.0, 81.5, 82.3, 81.9):
            t._update_vr_zone(vr)
        freeze_alerts = [c for c in t.alerter.alert.call_args_list
                         if c[0][1] == "vr_freeze_zone"]
        self.assertEqual(len(freeze_alerts), 1)

    def test_unfreeze_is_visible_in_status(self):
        t = make_tuner()
        payload = t._write_status(readings(), None)
        self.assertEqual(payload["vr_regulation"]["vr_unfreeze_c"], 80.0)
        self.assertEqual(payload["vr_regulation"]["vr_freeze_c"], 82.0)


# ------------------------------------------------------- 1. rail-limited memory

class TestRailLimitedMemory(unittest.TestCase):

    def test_note_and_cap_during_cooldown(self):
        t = make_tuner()
        t.freq, t.volt = 900.0, 1190.0
        t._prev_input_v = 4.95
        now = time.monotonic()
        t._note_rail_limit(4.79)
        self.assertIn(900.0, t._rail_limited)
        self.assertAlmostEqual(t._rail_limited[900.0]["chute"], 0.16,
                               places=3)
        self.assertEqual(t._rail_cap(now + 10), 900.0)

    def test_cap_expires_after_cooldown(self):
        t = make_tuner()
        t.freq = 900.0
        t._note_rail_limit(4.79)
        now = time.monotonic()
        t._rail_limited[900.0]["ts"] = now - 3601  # rail_cooldown_s = 3600
        self.assertIsNone(t._rail_cap(now))
        self.assertNotIn(900.0, t._rail_limited)  # entry dropped

    def test_early_release_when_rail_window_recovers(self):
        t = make_tuner()
        t.freq = 900.0
        t._prev_input_v = 4.95
        t._note_rail_limit(4.80)  # chute = 0.15
        now = time.monotonic()
        self.assertEqual(t._rail_cap(now), 900.0)
        # window min recovered above min_input_v + chute + 0.02 = 4.97
        t._rail_window_min = 4.97
        self.assertIsNone(t._rail_cap(now))
        self.assertNotIn(900.0, t._rail_limited)

    def test_window_min_is_tracked(self):
        t = make_tuner()
        t._track_rail_window(5.00)
        t._track_rail_window(4.81)
        t._track_rail_window(4.90)
        self.assertAlmostEqual(t._rail_window_min, 4.81)
        self.assertAlmostEqual(t._prev_input_v, 4.90)

    def test_hard_rail_backoff_records_the_limit(self):
        t = make_tuner()
        t.freq, t.volt = 900.0, 1190.0
        t._track_rail_window(4.95)
        acted = t._check_safety(readings(voltage=4790, temp=50, vrTemp=50))
        self.assertTrue(acted)
        self.assertIn(900.0, t._rail_limited)

    def test_status_exposes_rail_memory(self):
        t = make_tuner()
        t.freq = 900.0
        t._note_rail_limit(4.79)
        t._track_rail_window(4.85)
        payload = t._write_status(readings(), None)
        self.assertEqual(len(payload["rail_limited"]), 1)
        self.assertEqual(payload["rail_limited"][0]["frequency_mhz"], 900.0)
        self.assertAlmostEqual(payload["rail_window_min_v"], 4.85)

    def test_climb_is_clamped_to_the_rail_cap(self):
        t = make_tuner({"limits": {"max_frequency": 1000,
                                    "min_input_v": 4.8, "max_input_v": 5.5}})
        t.freq, t.volt = 850.0, 1200.0
        t._note_rail_limit(4.79)  # limits 850 MHz
        now = time.monotonic()
        pair, kind = t._next_probe_pair(now, readings(temp=50, vrTemp=50))
        # the climb cannot propose anything above the rail-limited 850 MHz
        self.assertIsNone(pair)
        self.assertIsNone(kind)


# ------------------------------------------- 3. fan return hysteresis + dwell

class TestFanReturnHysteresisAndDwell(unittest.TestCase):

    def _boosted(self, t):
        t._fan_startup_done = True
        t._fan_floor = 45.0
        t._fan_boosts_done = 2
        t._fan_below_reads = 0

    def test_return_threshold_is_ratio_x_zone_not_boost_threshold(self):
        t = make_tuner()
        self._boosted(t)
        # 53 C is under the old 54 C boost threshold but above the v2.4
        # return threshold 0.85 x 60 = 51 C: no return.
        t._fan_evaluate(readings(temp=53.0, fanspeed=40.0))
        t._fan_evaluate(readings(temp=53.0, fanspeed=40.0))
        self.assertEqual(t._fan_floor, 45.0)
        # 50 C is under 51 C: two reads return the floor to the start value.
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))
        self.assertEqual(t._fan_floor, 45.0)
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))
        self.assertEqual(t._fan_floor, 20.0)

    def test_dwell_blocks_decreases_but_not_boosts(self):
        t = make_tuner({"regulation": {"fan_min_dwell_s": 300}})
        self._boosted(t)
        now = time.monotonic()
        t._fan_floor_since = now  # the floor just changed: dwell active
        # a return (decrease) is blocked by the dwell
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))
        self.assertEqual(t._fan_floor, 45.0)
        # a boost (increase) is exempt from the dwell
        t._fan_boosts_done = 0
        t._fan_boost_armed_low = False
        t._fan_boost_armed_high = False
        t._fan_evaluate(readings(temp=57.5, fanspeed=40.0))  # >= 0.95 x 60
        self.assertGreater(t._fan_floor, 45.0)
        # after the dwell expires the return goes through
        t._fan_boosts_done = 2
        t._fan_floor_since = now - 301
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))
        self.assertEqual(t._fan_floor, 20.0)

    def test_status_exposes_fan_v24_fields(self):
        t = make_tuner()
        payload = t._write_status(readings(), None)
        fan = payload["fan_v23"]
        self.assertEqual(fan["return_ratio"], 0.85)
        self.assertEqual(fan["min_dwell_s"], 300)
        self.assertIn("floor_age_s", fan)


# ------------------------------------------------------- 4. reject confirmation

class TestRejectConfirmCycles(unittest.TestCase):

    def _bad(self, t, acc, rej):
        t._check_rejects(readings(sharesAccepted=acc, sharesRejected=rej))

    def test_three_consecutive_bad_intervals_are_required(self):
        t = make_tuner()  # reject_confirm_cycles = 3 by default
        self._bad(t, 100, 0)
        self._bad(t, 190, 10)   # 10 % -> count 1
        self.assertFalse(t._rejects_unstable)
        self.assertEqual(t._reject_confirm_count, 1)
        self._bad(t, 290, 20)   # 9.1 % -> count 2
        self.assertFalse(t._rejects_unstable)
        self._bad(t, 390, 30)   # count 3 -> flagged
        self.assertTrue(t._rejects_unstable)
        self.assertEqual(t._reject_confirm_count, 3)

    def test_clean_interval_resets_the_counter(self):
        t = make_tuner()
        self._bad(t, 100, 0)
        self._bad(t, 190, 10)
        self._bad(t, 290, 20)
        self._bad(t, 390, 21)   # ~1 % -> reset
        self.assertFalse(t._rejects_unstable)
        self.assertEqual(t._reject_confirm_count, 0)
        self._bad(t, 490, 40)   # count restarts from 1
        self.assertFalse(t._rejects_unstable)
        self.assertEqual(t._reject_confirm_count, 1)

    def test_outage_overlapping_interval_is_ignored(self):
        t = make_tuner()
        self._bad(t, 100, 0)
        self._bad(t, 190, 10)
        self.assertEqual(t._reject_confirm_count, 1)
        # an API outage happened during the next interval: ignored, neither
        # counted nor resetting
        t._reject_outage_pending = True
        self._bad(t, 290, 30)
        self.assertEqual(t._reject_confirm_count, 1)
        self.assertFalse(t._rejects_unstable)
        self.assertFalse(t._reject_outage_pending)  # consumed
        self._bad(t, 390, 40)   # count 2
        self._bad(t, 490, 50)   # count 3 -> flagged
        self.assertTrue(t._rejects_unstable)

    def test_status_exposes_reject_confirm(self):
        t = make_tuner()
        self._bad(t, 100, 0)
        self._bad(t, 190, 10)
        payload = t._write_status(readings(), None)
        self.assertEqual(payload["reject_confirm"]["count"], 1)
        self.assertEqual(payload["reject_confirm"]["cycles_required"], 3)


# ---------------------------------------------------- 5. probe reject cooldown

class TestProbeRejectCooldown(unittest.TestCase):

    def test_cooldown_uses_probe_reject_cooldown_s(self):
        pc = PerformanceController(probe_retry_s=1800,
                                   probe_reject_cooldown_s=3600)
        now = time.monotonic()
        pc.rejected_pairs[(725.0, 1200.0)] = now - 1801
        # 1801 s > probe_retry_s (1800) but < probe_reject_cooldown_s (3600)
        self.assertTrue(pc.is_on_cooldown((725.0, 1200.0), now))
        pc.rejected_pairs[(725.0, 1200.0)] = now - 3601
        self.assertFalse(pc.is_on_cooldown((725.0, 1200.0), now))

    def test_fallback_to_probe_retry_s_when_unset(self):
        pc = PerformanceController(probe_retry_s=1800,
                                   probe_reject_cooldown_s=None)
        now = time.monotonic()
        pc.rejected_pairs[(725.0, 1200.0)] = now - 1801
        self.assertFalse(pc.is_on_cooldown((725.0, 1200.0), now))

    def test_staircase_couple_is_not_blocked(self):
        # the +20 mV staircase moves to a DIFFERENT couple: allowed even
        # while the rejected one is on cooldown
        pc = PerformanceController(probe_retry_s=1800,
                                   probe_reject_cooldown_s=3600)
        now = time.monotonic()
        pc.rejected_pairs[(725.0, 1200.0)] = now - 60
        self.assertTrue(pc.is_on_cooldown((725.0, 1200.0), now))
        self.assertFalse(pc.is_on_cooldown((725.0, 1220.0), now))

    def test_default_comes_from_the_ini(self):
        t = make_tuner()
        self.assertEqual(t.performance.probe_reject_cooldown_s, 3600)


# ------------------------------------------- 6. voltage exploration at the cap

class TestExploreVoltageAtCap(unittest.TestCase):

    LIMITS = {"max_frequency": 900, "max_core_voltage": 1300,
              "min_core_voltage": 1000, "min_input_v": 4.8,
              "max_input_v": 5.5}

    def _capped(self, regulation=None):
        t = make_tuner({"limits": dict(self.LIMITS),
                        "regulation": regulation or {}})
        t.freq, t.volt = 900.0, 1200.0
        return t

    def test_code_default_is_off(self):
        cfg = load_raw({"limits": dict(self.LIMITS)})
        self.assertFalse(
            cfg["miners"][0]["regulation"]["explore_voltage_at_cap"])

    def test_cap_volt_probe_when_gate_satisfied(self):
        t = self._capped({"explore_voltage_at_cap": True,
                          "explore_voltage_gate_v": 4.90,
                          "explore_volt_step_mv": 10})
        t._rail_window_min = 5.00
        now = time.monotonic()
        pair, kind = t._next_probe_pair(now, readings(temp=50, vrTemp=50))
        self.assertEqual(kind, "cap_volt")
        self.assertEqual(pair, (900.0, 1210.0))

    def test_no_probe_when_rail_gate_not_met(self):
        t = self._capped({"explore_voltage_at_cap": True,
                          "explore_voltage_gate_v": 4.90,
                          "explore_volt_step_mv": 10})
        t._rail_window_min = 4.85  # bureau rail: below the 4.90 V gate
        now = time.monotonic()
        pair, kind = t._next_probe_pair(now, readings(temp=50, vrTemp=50))
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_no_probe_when_disabled(self):
        t = self._capped()  # explore_voltage_at_cap False by default
        t._rail_window_min = 5.00
        now = time.monotonic()
        pair, kind = t._next_probe_pair(now, readings(temp=50, vrTemp=50))
        self.assertIsNone(pair)

    def test_never_above_max_core_voltage(self):
        t = self._capped({"explore_voltage_at_cap": True,
                          "explore_voltage_gate_v": 4.90,
                          "explore_volt_step_mv": 10})
        t.volt = 1300.0  # already at the ceiling
        t._rail_window_min = 5.00
        now = time.monotonic()
        pair, kind = t._next_probe_pair(now, readings(temp=50, vrTemp=50))
        self.assertIsNone(pair)

    def test_not_probed_while_vr_frozen(self):
        t = self._capped({"explore_voltage_at_cap": True,
                          "explore_voltage_gate_v": 4.90,
                          "explore_volt_step_mv": 10})
        t._rail_window_min = 5.00
        t._update_vr_zone(82.0)  # freeze engaged
        now = time.monotonic()
        pair, kind = t._next_probe_pair(now, readings(temp=50, vrTemp=82))
        self.assertIsNone(pair)


# ------------------------------------------------ 7. non-conform alert gating

class TestNcGate(unittest.TestCase):

    def _pc(self):
        return PerformanceController(conform_min_ratio=0.98,
                                     alert_repeat_s=3600,
                                     alert_worsen_pts=3.0)

    def test_state_change_then_repeat_then_worsening(self):
        pc = self._pc()
        self.assertTrue(pc.nc_gate(0.95, 1000.0))    # enters non-conform
        self.assertFalse(pc.nc_gate(0.95, 1100.0))   # within the hour
        self.assertTrue(pc.nc_gate(0.95, 1000.0 + 3601))  # hourly repeat
        self.assertTrue(pc.nc_gate(0.90, 1000.0 + 3701))  # -5 pts: immediate
        self.assertFalse(pc.nc_gate(0.90, 1000.0 + 3702))  # no new worsening

    def test_conform_resets_the_state(self):
        pc = self._pc()
        self.assertTrue(pc.nc_gate(0.95, 1000.0))
        self.assertFalse(pc.nc_gate(0.99, 1001.0))   # back to conform
        self.assertTrue(pc.nc_gate(0.95, 1002.0))    # new state change

    def test_verdict_not_gated_and_ratio_in_status(self):
        pc = self._pc()
        pc.last_conformity_ratio = 0.93
        st = pc.status()
        self.assertEqual(st["last_conformity_ratio"], 0.93)
        self.assertEqual(st["conform_min_ratio"], 0.98)
        # nc_gate only decides whether to ALERT; a 93 % window is
        # non-conform whatever the gate says
        self.assertLess(0.93, pc.conform_min_ratio)


# ------------------------------------------------------- 8. public config copy

class TestPublicConfigCopy(unittest.TestCase):

    def _cfg(self, global_overrides=None):
        g = {"alert": {"webhook_url": "https://hooks.example/secret",
                       "command": "curl -d @- https://hooks.example/secret"},
             "webhook_url": "https://hooks.example/top-level",
             "export_remote": "gdrive", "export_base_path": "bitaxe"}
        g.update(global_overrides or {})
        # webhook_url au premier niveau = forme historique non INI :
        # construction directe, la copie publique reste testée telle quelle
        raw = {"miners": [{
            "name": "t1", "ip": "10.0.0.1", "mode": "climb",
            "password": "s3cret",
            "start": {"frequency": 525, "coreVoltage": 1150},
            "tuning": {"sample_interval_s": 15, "settle_s": 90,
                       "climb_interval_s": 0, "hang_identical_reads": 3},
            "corewatch": {"enabled": False},
        }]}
        raw.update(g)
        return build_config(raw)

    def test_secret_keys_are_stripped(self):
        cfg = self._cfg()
        pub = public_config_copy(cfg)
        self.assertNotIn("webhook_url", pub["global"])
        self.assertNotIn("webhook_url", pub["global"]["alert"])
        self.assertNotIn("command", pub["global"]["alert"])
        self.assertNotIn("password", pub["miners"][0])
        # non-secret keys survive
        self.assertEqual(pub["global"]["export_remote"], "gdrive")
        self.assertEqual(pub["miners"][0]["ip"], "10.0.0.1")

    def test_public_copy_reloads_as_a_valid_config(self):
        cfg = self._cfg()
        rebuilt = build_config(public_config_copy(cfg))
        self.assertEqual(rebuilt["miners"][0]["ip"], "10.0.0.1")
        self.assertIsNone(rebuilt["global"].get("webhook_url"))

    def test_write_public_config_file_mode_0644(self):
        cfg = self._cfg()
        status_dir = tempfile.mkdtemp()
        path = write_public_config(cfg, status_dir)
        self.assertTrue(os.path.exists(path))
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o644)
        # v2.4.4 (purge du JSON) : copie publique en INI, sans secrets
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn("webhook_url", text)
        self.assertNotIn("s3cret", text)
        reloaded = load_config(path)  # ce que fait status.sh via main -c
        self.assertEqual(reloaded["miners"][0]["ip"], "10.0.0.1")

    def test_write_public_config_can_be_disabled(self):
        cfg = self._cfg({"status_public_config": False})
        self.assertIsNone(write_public_config(cfg, tempfile.mkdtemp()))


# ---------------------------------------------------------- 9. export script

class TestExportHistoryScript(unittest.TestCase):

    SCRIPT = os.path.join(REPO, "tools", "export-history.sh")

    def test_bash_syntax_is_valid(self):
        r = subprocess.run(["bash", "-n", self.SCRIPT],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_refuses_without_remote(self):
        src = tempfile.mkdtemp()
        with open(os.path.join(src, "h.jsonl"), "w") as fh:
            fh.write("{}\n")
        # no 3rd arg and no config file next to the script dir root:
        # run from a temp cwd with -c pointing at an empty config
        cfg = os.path.join(src, "empty.ini")
        with open(cfg, "w") as fh:
            fh.write("[global]\n")
        r = subprocess.run(
            ["bash", self.SCRIPT, src, "Test", "-c", cfg],
            capture_output=True, text=True, cwd=src)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("aucun remote configuré", r.stderr)

    def test_remote_from_3rd_arg_with_fake_rclone(self):
        src = tempfile.mkdtemp()
        with open(os.path.join(src, "h.jsonl"), "w") as fh:
            fh.write('{"a":1}\n')
        bin_dir = tempfile.mkdtemp()
        log = os.path.join(bin_dir, "rclone.log")
        fake = os.path.join(bin_dir, "rclone")
        with open(fake, "w") as fh:
            fh.write("#!/usr/bin/env bash\n"
                     "echo \"$@\" >> \"%s\"\n"
                     "case \"$1\" in\n"
                     "  listremotes) echo 'gd:' ;;\n"
                     "  ls) echo '1  h.jsonl' ;;\n"
                     "esac\n" % log)
        os.chmod(fake, 0o755)
        rconf = os.path.join(bin_dir, "rclone.conf")
        with open(rconf, "w") as fh:
            fh.write("[gd]\ntype = drive\n")
        env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"],
                   RCLONE_CONFIG=rconf)
        r = subprocess.run(
            ["bash", self.SCRIPT, src, "Hist-2026-12-26", "gd:bitaxe"],
            capture_output=True, text=True, cwd=src, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("gd:bitaxe/Hist-2026-12-26", r.stdout)
        with open(log) as fh:
            calls = fh.read()
        self.assertIn("copy", calls)
        self.assertIn("ls", calls)

    def test_remote_from_ini_config(self):
        src = tempfile.mkdtemp()
        with open(os.path.join(src, "h.jsonl"), "w") as fh:
            fh.write("{}\n")
        cfg = os.path.join(src, "config.ini")
        with open(cfg, "w") as fh:
            fh.write("[global]\nexport_remote = myremote\n"
                     "export_base_path = backups/miners\n")
        bin_dir = tempfile.mkdtemp()
        log = os.path.join(bin_dir, "rclone.log")
        fake = os.path.join(bin_dir, "rclone")
        with open(fake, "w") as fh:
            fh.write("#!/usr/bin/env bash\n"
                     "echo \"$@\" >> \"%s\"\n"
                     "case \"$1\" in\n"
                     "  listremotes) echo 'myremote:' ;;\n"
                     "  ls) echo '1  h.jsonl' ;;\n"
                     "esac\n" % log)
        os.chmod(fake, 0o755)
        rconf = os.path.join(bin_dir, "rclone.conf")
        with open(rconf, "w") as fh:
            fh.write("[myremote]\ntype = drive\n")
        env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"],
                   RCLONE_CONFIG=rconf)
        r = subprocess.run(
            ["bash", self.SCRIPT, src, "Out", "-c", cfg],
            capture_output=True, text=True, cwd=src, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        # destination built from INI values, in ONE variable
        self.assertIn("myremote:backups/miners/Out", r.stdout)


# ------------------------------------------------------------- 10. API paths

class TestApiPathsConfigurable(unittest.TestCase):

    def _ok(self):
        resp = mock.Mock()
        resp.read = mock.Mock(return_value=b"{}")
        ctx = mock.Mock()
        ctx.__enter__ = mock.Mock(return_value=resp)
        ctx.__exit__ = mock.Mock(return_value=False)
        return ctx

    def test_custom_paths_are_used(self):
        client = AxeOSClient("1.2.3.4", retries=1,
                             info_path="/fw/info",
                             settings_path="/fw/settings",
                             restart_path="/fw/reboot")
        with mock.patch("urllib.request.urlopen",
                        return_value=self._ok()) as up:
            client.get_info()
            self.assertIn("/fw/info", up.call_args[0][0].full_url)
            client.patch_settings(850, 1300)
            self.assertIn("/fw/settings", up.call_args[0][0].full_url)
            client.restart()
            self.assertIn("/fw/reboot", up.call_args[0][0].full_url)

    def test_defaults_unchanged(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("urllib.request.urlopen",
                        return_value=self._ok()) as up:
            client.get_info()
            self.assertIn("/api/system/info", up.call_args[0][0].full_url)
            client.patch_settings(850, 1300)
            self.assertIn("/api/system", up.call_args[0][0].full_url)
            self.assertNotIn("/api/system/info",
                             up.call_args[0][0].full_url)


if __name__ == "__main__":
    unittest.main()
