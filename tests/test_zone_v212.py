"""v2.1.2 zone regulation: coarse/fine climb, in-zone refinement, quiet
rejections with cooldown, spaced protective backoffs, ASIC freeze zone."""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import load_config
from bitaxe_autotune.performance import HashrateController
from bitaxe_autotune.tuner import MinerTuner


def make_tuner(miner_overrides=None):
    cfg_raw = {
        "status_dir": tempfile.mkdtemp(),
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
        }],
    }
    cfg_raw["miners"][0].update(miner_overrides or {})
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
    tuner.api.restart.return_value = True
    return tuner


def make_controller(**overrides):
    args = {
        "window_s": 30,
        "min_samples": 3,
        "min_gain_ratio": 0.01,
        "sample_interval_s": 15,
        "require_smoothed": True,
        "refine_tolerance": 0.01,
        "probe_retry_s": 1800,
    }
    args.update(overrides)
    return HashrateController(**args)


def fill_window(controller, start, pair, values, source="1m", **kwargs):
    decision = None
    for index, value in enumerate(values):
        decision = controller.update(
            start + index * 15, pair, value, source, **kwargs)
    return decision


def start_candidate(controller, now, current_pair, candidate_pair,
                     probe_kind="coarse"):
    decision = controller.update(
        now, current_pair, 1600, "1m", allow_probe=True,
        probe_pair=candidate_pair, probe_kind=probe_kind)
    assert decision.apply == candidate_pair, decision
    controller.note_apply(candidate_pair, "candidate", True)
    return decision


class TestZoneDrivenClimb(unittest.TestCase):
    """Climb gating and step sizes from the v2.1.2 regulation table."""

    def setUp(self):
        self.t = make_tuner()
        self.t.freq, self.t.volt = 700.0, 1200.0
        self.now = 100000.0
        self.t.performance.state = "ready"
        self.t.performance.best_pair = (700.0, 1200.0)
        self.t.performance.conform_pair = (700.0, 1200.0)
        self.t.performance.last_verdict = "conform"

    def test_coarse_step_below_zone(self):
        # VR < 76 and ASIC < 57: coarse +25 MHz.
        pair, kind = self.t._next_probe_pair(
            self.now, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (725.0, 1200.0))
        self.assertEqual(kind, "coarse")

    def test_fine_step_once_vr_reaches_95pct_of_zone(self):
        # VR 76 = 95% of 80: fine +10 MHz.
        pair, kind = self.t._next_probe_pair(
            self.now, {"vrTemp": 76, "temp": 50})
        self.assertEqual(pair, (710.0, 1200.0))
        self.assertEqual(kind, "fine")

    def test_fine_step_once_asic_reaches_95pct_of_zone(self):
        # ASIC 57 = 95% of 60: fine +10 MHz.
        pair, kind = self.t._next_probe_pair(
            self.now, {"vrTemp": 50, "temp": 57})
        self.assertEqual(pair, (710.0, 1200.0))
        self.assertEqual(kind, "fine")

    def test_vr_in_zone_blocks_frequency_probe(self):
        # VR 81 in [80, 82): hold the point, no climb, and no refinement
        # either when it just ran.
        self.t._last_refine = self.now
        pair, kind = self.t._next_probe_pair(
            self.now, {"vrTemp": 81, "temp": 50})
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_asic_in_zone_blocks_frequency_probe(self):
        # ASIC 60 in [60, 62): hold the point, no climb.
        self.t._last_refine = self.now
        pair, kind = self.t._next_probe_pair(
            self.now, {"vrTemp": 50, "temp": 60})
        self.assertIsNone(pair)
        self.assertIsNone(kind)

    def test_asic_zone_lands_old_card_in_zone(self):
        # Realistic landed point: 900 MHz / 1210 mV with ASIC 60.
        self.t.freq, self.t.volt = 900.0, 1210.0
        self.t.performance.best_pair = (900.0, 1210.0)
        self.t.performance.conform_pair = (900.0, 1210.0)
        self.t._last_refine = self.now - 10**6
        pair, kind = self.t._next_probe_pair(
            self.now, {"vrTemp": 70, "temp": 60})
        self.assertEqual(pair, (900.0, 1200.0))
        self.assertEqual(kind, "refine")

    def test_vr_zone_lands_new_card_in_zone(self):
        # Realistic landed point: 850 MHz / 1280 mV with VR 81.
        self.t.freq, self.t.volt = 850.0, 1280.0
        self.t.performance.best_pair = (850.0, 1280.0)
        self.t.performance.conform_pair = (850.0, 1280.0)
        self.t._last_refine = self.now - 10**6
        pair, kind = self.t._next_probe_pair(
            self.now, {"vrTemp": 81, "temp": 55})
        self.assertEqual(pair, (850.0, 1270.0))
        self.assertEqual(kind, "refine")


class TestRefinementVerdict(unittest.TestCase):
    """A refinement is judged on conformity + noise, never strict gain."""

    def setUp(self):
        self.controller = make_controller()
        self.baseline = (850, 1280)
        fill_window(self.controller, 0, self.baseline,
                    [1122, 1122, 1122], expected_hashrate=1120)

    def test_slight_loss_within_tolerance_is_accepted(self):
        candidate = (850, 1270)
        start_candidate(self.controller, 31, self.baseline, candidate,
                        probe_kind="refine")
        decision = fill_window(self.controller, 100, candidate,
                               [1115, 1116, 1115],
                               expected_hashrate=1120)
        # -0.6% hashrate for -10 mV: accepted (within refine_tolerance).
        self.assertEqual(self.controller.best_pair, candidate)
        self.assertEqual(self.controller.state, "ready")
        self.assertFalse(self.controller.hold)
        self.assertIsNone(decision.apply)

    def test_loss_beyond_tolerance_is_quietly_rejected(self):
        candidate = (850, 1270)
        start_candidate(self.controller, 31, self.baseline, candidate,
                        probe_kind="refine")
        decision = fill_window(self.controller, 100, candidate,
                               [1080, 1082, 1080],
                               expected_hashrate=1120)
        # -3.7%: too much, quiet restore, no hold.
        self.assertEqual(decision.action, "restore_continue")
        self.assertEqual(decision.apply, self.baseline)
        self.assertFalse(self.controller.hold)
        # Rejected at the end of the candidate window (now=130): on
        # cooldown for probe_retry_s, then probed again.
        self.assertTrue(self.controller.is_on_cooldown(candidate, 131))
        self.assertFalse(self.controller.is_on_cooldown(
            candidate, 130 + 1800 + 1))

    def test_non_conform_refinement_is_quietly_rejected(self):
        candidate = (850, 1270)
        start_candidate(self.controller, 31, self.baseline, candidate,
                        probe_kind="refine")
        decision = fill_window(self.controller, 100, candidate,
                               [1000, 1002, 1000],
                               expected_hashrate=1120)
        self.assertEqual(decision.action, "restore_continue")
        self.assertEqual(decision.apply, self.baseline)
        self.assertFalse(self.controller.hold)


class TestQuietRejections(unittest.TestCase):
    """Ordinary probe rejections never escalate to a hold or incident."""

    def setUp(self):
        self.controller = make_controller()
        self.baseline = (700, 1200)
        fill_window(self.controller, 0, self.baseline,
                    [1000, 1000, 1000], expected_hashrate=1000)

    def test_fine_probe_with_any_gain_is_accepted(self):
        candidate = (710, 1200)
        start_candidate(self.controller, 31, self.baseline, candidate,
                        probe_kind="fine")
        fill_window(self.controller, 100, candidate,
                    [1001, 1002, 1001], expected_hashrate=1000)
        # +0.13% only: a fine step needs any positive gain, not 1%.
        self.assertEqual(self.controller.best_pair, candidate)

    def test_fine_probe_without_gain_is_quietly_rejected(self):
        candidate = (710, 1200)
        start_candidate(self.controller, 31, self.baseline, candidate,
                        probe_kind="fine")
        decision = fill_window(self.controller, 100, candidate,
                               [999, 1000, 999],
                               expected_hashrate=1000)
        self.assertEqual(decision.action, "restore_continue")
        self.assertEqual(decision.apply, self.baseline)
        self.assertFalse(self.controller.hold)
        self.assertTrue(self.controller.is_on_cooldown(candidate, 101))

    def test_coarse_probe_still_requires_min_gain(self):
        candidate = (725, 1200)
        start_candidate(self.controller, 31, self.baseline, candidate,
                        probe_kind="coarse")
        decision = fill_window(self.controller, 100, candidate,
                               [1005, 1006, 1005],
                               expected_hashrate=1000)
        # +0.53% < min_gain_ratio 1%: rejected (quietly).
        self.assertEqual(decision.action, "restore_continue")
        self.assertFalse(self.controller.hold)

    def test_tuner_staircases_rejected_frequency_probe(self):
        t = make_tuner()
        t.freq, t.volt = 700.0, 1200.0
        t.performance.state = "ready"
        t.performance.best_pair = (700.0, 1200.0)
        t.performance.conform_pair = (700.0, 1200.0)
        t.performance.last_verdict = "conform"
        now = 100000.0
        # (725, 1200) was rejected 60 s ago for under-voltage: on
        # cooldown with the stairs armed. v2.2.0: the same frequency
        # is retried at +climb_volt_step, no 30 min wait.
        t.performance.rejected_pairs[(725.0, 1200.0)] = now - 60.0
        t.performance.stair_pairs[(725.0, 1200.0)] = now - 60.0
        pair, kind = t._next_probe_pair(
            now, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (725.0, 1220.0))
        self.assertEqual(kind, "coarse")
        # Every already rejected stair is skipped: 1200 and 1220 on
        # cooldown -> the walk lands on 1240.
        t.performance.rejected_pairs[(725.0, 1220.0)] = now - 30.0
        t.performance.stair_pairs[(725.0, 1220.0)] = now - 30.0
        pair, kind = t._next_probe_pair(
            now, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (725.0, 1240.0))
        # After probe_reject_cooldown_s (v2.4 default 3600, fallback
        # probe_retry_s) the original pair may be probed again.
        t.performance.rejected_pairs[(725.0, 1200.0)] = (
            now - 3600.0 - 1.0)
        t.performance.rejected_pairs.pop((725.0, 1220.0), None)
        t.performance.rejected_pairs.pop((725.0, 1240.0), None)
        t.performance.stair_pairs.pop((725.0, 1220.0), None)
        t.performance.stair_pairs.pop((725.0, 1240.0), None)
        pair, kind = t._next_probe_pair(
            now, {"vrTemp": 50, "temp": 50})
        self.assertEqual(pair, (725.0, 1200.0))
        self.assertEqual(kind, "coarse")


class TestProtectiveBackoffs(unittest.TestCase):
    """Backoffs stay in-region: fresh baseline, spaced cascade, no hold."""

    def test_backoff_resets_measurement_without_hold(self):
        t = make_tuner()
        t.freq, t.volt = 800.0, 1200.0
        t.performance.state = "ready"
        t.performance.best_pair = (800.0, 1200.0)
        t.performance.conform_pair = (800.0, 1200.0)
        # v2.4.4 (R1-5): the backoff base is the reported pair.
        t._backoff_freq("VR 86°C", info={"frequency": 800,
                                         "coreVoltage": 1200})
        # The card stays in-region: no hold, no manual reason, fresh
        # baseline at the new pair.
        self.assertEqual(t.freq, 775.0)
        self.assertFalse(t.performance.hold)
        self.assertEqual(t.performance.state, "baseline")
        self.assertIsNone(t.performance.best_pair)

    def test_hard_backoff_steps_are_spaced_by_settle_s(self):
        t = make_tuner()
        t.freq, t.volt = 800.0, 1200.0
        t._last_climb = time.monotonic() - 10**6
        self.assertTrue(t._check_safety(
            {"temp": 70, "vrTemp": 50, "power": 10, "voltage": 5000,
             "frequency": 800, "coreVoltage": 1200}))
        self.assertEqual(t.freq, 775.0)
        # Still over the ceiling but inside the stabilisation pause:
        # the watchdog fires, the frequency does not move again.
        self.assertTrue(t._check_safety(
            {"temp": 70, "vrTemp": 50, "power": 10, "voltage": 5000,
             "frequency": 775, "coreVoltage": 1180}))
        self.assertEqual(t.freq, 775.0)
        # After the pause: the next cascade step fires.
        t._last_hard_backoff -= 10**6
        self.assertTrue(t._check_safety(
            {"temp": 70, "vrTemp": 50, "power": 10, "voltage": 5000,
             "frequency": 775, "coreVoltage": 1180}))
        self.assertEqual(t.freq, 750.0)

    def test_asic_freeze_zone_holds_between_62_and_ceiling(self):
        t = make_tuner()
        t.alerter = mock.Mock()
        t.freq, t.volt = 800.0, 1200.0
        t._last_climb = time.monotonic() - 10**6
        info = {"temp": 64, "vrTemp": 50, "power": 10, "voltage": 5000}
        self.assertFalse(t._check_safety(info))
        self.assertEqual(t.freq, 800.0)
        self.assertEqual(t._asic_zone, "freeze")
        self.assertEqual(t.alerter.alert.call_args.args[1],
                         "asic_freeze_zone")
        # Back under the freeze zone: state clears silently.
        t._check_safety(
            {"temp": 55, "vrTemp": 50, "power": 10, "voltage": 5000})
        self.assertEqual(t._asic_zone, "ok")


class TestZoneStatus(unittest.TestCase):

    def test_status_exposes_zone_geometry(self):
        t = make_tuner()
        payload = t._write_status({
            "hashRate": 1000, "power": 10, "temp": 50, "vrTemp": 50,
            "voltage": 5000, "frequency": 700, "coreVoltage": 1200,
        })
        zones = payload["zones_v212"]
        self.assertEqual(zones["vr_zone_c"], [80.0, 82.0])
        self.assertEqual(zones["asic_zone_c"], [60.0, 62.0])
        self.assertEqual(zones["fine_approach_ratio"], 0.95)
        self.assertEqual(zones["asic_zone_state"], "ok")
        self.assertEqual(zones["rejected_pairs"], [])


if __name__ == "__main__":
    unittest.main()
