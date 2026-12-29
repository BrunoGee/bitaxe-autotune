"""v2.2.0 mrv777 voltage staircase: a rejected frequency probe is retried
at the same frequency with the voltage raised by climb_volt_step, with no
probe_retry_s wait. The cooldown only paces the terminal case (voltage at
the ceiling) and refinement rejections."""

import json
import os
import tempfile
import unittest

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner

from tests.test_zone_v212 import (make_controller, make_tuner,
                                  fill_window, start_candidate)


class TestStaircaseWalk(unittest.TestCase):
    """_next_probe_pair walks the voltage up past rejected pairs."""

    @staticmethod
    def _arm(t, pair, now, stair=True):
        t.performance.rejected_pairs[pair] = now - 5.0
        if stair:
            t.performance.stair_pairs[pair] = now - 5.0

    def _ready(self, freq, volt):
        t = make_tuner()
        t.freq, t.volt = float(freq), float(volt)
        t.performance.state = "ready"
        t.performance.best_pair = (float(freq), float(volt))
        t.performance.conform_pair = (float(freq), float(volt))
        t.performance.last_verdict = "conform"
        return t

    def test_first_rejection_steps_voltage_up(self):
        # 800/1150 collapsed: the next probe is 800/1170, immediately.
        t = self._ready(775, 1150)
        now = 100000.0
        self._arm(t, (800.0, 1150.0), now)
        pair, kind = t._next_probe_pair(now, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (800.0, 1170.0))
        self.assertEqual(kind, "coarse")

    def test_walk_skips_every_rejected_stair(self):
        # mrv777 example: 1150 and 1170 both failed -> retry at 1190.
        t = self._ready(775, 1150)
        now = 100000.0
        self._arm(t, (800.0, 1150.0), now)
        self._arm(t, (800.0, 1170.0), now)
        pair, kind = t._next_probe_pair(now, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (800.0, 1190.0))

    def test_walk_clamps_to_max_core_voltage(self):
        t = self._ready(775, 1290)
        now = 100000.0
        self._arm(t, (800.0, 1290.0), now)
        pair, kind = t._next_probe_pair(now, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (800.0, 1300.0))

    def test_terminal_case_holds_when_voltage_ceiling_exhausted(self):
        # Every stair up to 1300 already rejected: hold, no probe.
        t = self._ready(775, 1150)
        now = 100000.0
        for volt in (1150, 1170, 1190, 1210, 1230, 1250, 1270, 1290, 1300):
            self._arm(t, (800.0, float(volt)), now)
        pair, kind = t._next_probe_pair(now, {"vrTemp": 50, "temp": 50})
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_conform_climb_keeps_same_voltage(self):
        # No rejection: the candidate keeps the current voltage.
        t = self._ready(775, 1170)
        pair, kind = t._next_probe_pair(
            100000.0, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (800.0, 1170.0))
        self.assertEqual(kind, "coarse")

    def test_fine_probe_staircases_too(self):
        # Near the zone (fine +10 MHz steps), a rejected fine probe is
        # retried at +20 mV with the fine kind preserved.
        t = self._ready(775, 1170)
        now = 100000.0
        self._arm(t, (785.0, 1170.0), now)
        pair, kind = t._next_probe_pair(
            now, {"vrTemp": 78.5, "temp": 50})   # VR >= 95% of 80 -> fine
        self.assertEqual(pair, (785.0, 1190.0))
        self.assertEqual(kind, "fine")

    def test_gain_only_rejection_keeps_plain_cooldown(self):
        # A conform candidate that is simply not faster was NOT
        # rejected for under-voltage: no stair, plain cooldown hold.
        t = self._ready(775, 1150)
        now = 100000.0
        self._arm(t, (800.0, 1150.0), now, stair=False)
        pair, kind = t._next_probe_pair(now, {"vrTemp": 50, "temp": 50})
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_refine_rejection_keeps_cooldown_no_staircase(self):
        # In-zone refinement: a rejected -10 mV candidate is NOT retried
        # at a higher voltage; the point holds until the cooldown ends.
        t = self._ready(800, 1200)
        t.performance.state = "ready"
        t.performance.best_pair = (800.0, 1200.0)
        t.performance.conform_pair = (800.0, 1200.0)
        t.performance.last_verdict = "conform"
        now = 100000.0
        t._last_refine = 0.0
        t.performance.rejected_pairs[(800.0, 1190.0)] = now - 5.0
        pair, kind = t._next_probe_pair(
            now, {"vrTemp": 81, "temp": 60})   # in zone
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_staircase_respects_zone_gates(self):
        # A rejected probe is not retried while the ascent is blocked:
        # in-zone (and no refinement due) there is no candidate at all.
        t = self._ready(775, 1150)
        now = 100000.0
        t._last_refine = now
        self._arm(t, (800.0, 1150.0), now)
        pair, kind = t._next_probe_pair(
            now, {"vrTemp": 83, "temp": 50})   # above vr_zone_low: freeze
        self.assertIsNone(pair)
        self.assertIsNone(kind)


class TestStaircaseEndToEnd(unittest.TestCase):
    """A real non-conform verdict arms the staircase on the next probe."""

    def test_non_conform_then_staircase(self):
        controller = make_controller()
        now = 1000.0
        # Conforming baseline at 775/1150.
        fill_window(controller, now, (775.0, 1150.0),
                    [1581, 1582, 1583], expected_hashrate=1581)
        self.assertEqual(controller.state, "ready")
        # Probe 800/1150 collapses (silent cores, no rejects).
        start_candidate(controller, now + 100, (775.0, 1150.0),
                        (800.0, 1150.0), probe_kind="coarse")
        decision = fill_window(
            controller, now + 200, (800.0, 1150.0),
            [1240, 1241, 1242], expected_hashrate=1632)
        # v2.2.0: a candidate collapse is a QUIET rejection that arms the
        # staircase - no hold, no protect.
        self.assertEqual(decision.action, "restore_continue")
        self.assertFalse(controller.hold)
        self.assertTrue(controller.is_on_cooldown((800.0, 1150.0),
                                                  now + 300))
        self.assertEqual(decision.unstable_pair, (800.0, 1150.0))
        # The tuner applies the restore (note_apply -> fresh baseline)...
        controller.note_apply(decision.apply, decision.action, True)
        self.assertEqual(controller.state, "baseline")
        # ...the baseline window completes conform at the restored pair...
        fill_window(controller, now + 400, (775.0, 1150.0),
                    [1581, 1582, 1583], expected_hashrate=1581)
        self.assertEqual(controller.state, "ready")
        # ...and the next probe is the same frequency at +20 mV.
        t = make_tuner()
        t.freq, t.volt = 775.0, 1150.0
        t.performance = controller
        pair, kind = t._next_probe_pair(
            now + 500, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (800.0, 1170.0))
        self.assertEqual(kind, "coarse")


class TestWizardPermissions(unittest.TestCase):
    """The wizard writes config.ini owner-only (0600)."""

    MINIMAL = {"miners": [{"name": "t1", "ip": "10.0.0.1"}]}

    def test_write_config_creates_0600(self):
        from bitaxe_autotune.wizard import _write_config
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.ini")
            _write_config(path, self.MINIMAL)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            # v2.4.4 (purge du JSON) : sortie INI relisible par le daemon
            from bitaxe_autotune.iniconfig import load_ini_config
            cfg = load_ini_config(path)
            self.assertEqual(cfg["miners"][0]["ip"], "10.0.0.1")

    def test_write_config_tightens_existing_wide_file(self):
        from bitaxe_autotune.wizard import _write_config
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.ini")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("[global]\n")
            os.chmod(path, 0o664)
            _write_config(path, self.MINIMAL)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class TestConfigKey(unittest.TestCase):
    """climb_volt_step: default 20, injected, validated."""

    def test_default_injected(self):
        t = make_tuner()
        self.assertEqual(
            float(t.regulation.get("climb_volt_step")), 20.0)

    def test_invalid_value_rejected(self):
        cfg_raw = {
            "status_dir": tempfile.mkdtemp(),
            "snapshot_dir": tempfile.mkdtemp(),
            "curve_dir": tempfile.mkdtemp(),
            "miners": [{
                "name": "t1", "ip": "10.0.0.1", "mode": "climb",
                "start": {"frequency": 525, "coreVoltage": 1150},
                "regulation": {"climb_volt_step": 0},
            }],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                         delete=False) as fh:
            dump_ini_config(cfg_raw, fh)
            path = fh.name
        try:
            with self.assertRaises(ValueError):
                load_config(path)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
