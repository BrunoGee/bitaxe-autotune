"""v2.0 conformity verdict: median vs expectedHashrate, collapse, restore."""

import unittest

from bitaxe_autotune.performance import HashrateController


def make_controller(**overrides):
    args = {
        "window_s": 30,
        "min_samples": 3,
        "min_gain_ratio": 0.0,
        "sample_interval_s": 15,
        "require_smoothed": True,
        "conform_min_ratio": 0.98,
        "collapse_ratio": 0.85,
    }
    args.update(overrides)
    return HashrateController(**args)


def fill_window(controller, start, pair, values, source="1m", **kwargs):
    decision = None
    for index, value in enumerate(values):
        decision = controller.update(
            start + index * 15, pair, value, source, **kwargs)
    return decision


def start_candidate(controller, now, current_pair, candidate_pair):
    decision = controller.update(
        now, current_pair, 1700, "1m", allow_probe=True,
        probe_pair=candidate_pair)
    assert decision.apply == candidate_pair, decision
    controller.note_apply(candidate_pair, "candidate", True)
    return decision


def codes(decision):
    return [event.code for event in decision.events]


class TestConformBaseline(unittest.TestCase):

    def test_conform_baseline_is_certified(self):
        controller = make_controller()
        pair = (850, 1280)
        decision = fill_window(controller, 0, pair, [1720, 1725, 1718],
                               expected_hashrate=1734)
        self.assertEqual(controller.last_verdict, "conform")
        self.assertEqual(controller.conform_pair, pair)
        self.assertEqual(codes(decision), ["performance_baseline"])

    def test_non_conform_baseline_warns_and_is_not_certified(self):
        controller = make_controller()
        pair = (875, 1250)
        # 95% of expected: neither collapse nor conform.
        decision = fill_window(controller, 0, pair, [1600, 1610, 1605],
                               expected_hashrate=1683)
        self.assertEqual(controller.last_verdict, "non_conform")
        self.assertIsNone(controller.conform_pair)
        # The baseline still arms probing: the tuner must keep searching.
        self.assertEqual(controller.state, "ready")
        self.assertIn("performance_non_conform", codes(decision))

    def test_missing_expected_hashrate_keeps_pre_2_0_behaviour(self):
        controller = make_controller()
        pair = (850, 1280)
        decision = fill_window(controller, 0, pair, [1000, 1000, 1000])
        self.assertIsNone(controller.last_verdict)
        self.assertIsNone(controller.conform_pair)
        self.assertEqual(codes(decision), ["performance_baseline"])
        self.assertEqual(controller.state, "ready")


class TestCollapse(unittest.TestCase):

    def test_collapse_without_rejects_restores_last_conform_point(self):
        controller = make_controller()
        conform = (850, 1280)
        fill_window(controller, 0, conform, [1720, 1725, 1718],
                    expected_hashrate=1734)
        self.assertEqual(controller.conform_pair, conform)
        # 875/1250 on the real card: stable ASIC temps, zero rejects,
        # but only ~81% of the expected hashrate = silent cores.
        suspect = (875, 1250)
        controller.note_apply(suspect, "candidate", True)
        decision = fill_window(controller, 100, suspect,
                               [1450, 1455, 1448],
                               expected_hashrate=1785)
        self.assertEqual(controller.last_verdict, "collapse")
        # v2.2.0: a CANDIDATE collapse is the mrv777 staircase trigger:
        # quiet rejection (restore_continue + cooldown), never a hold.
        self.assertEqual(decision.action, "restore_continue")
        self.assertEqual(decision.apply, conform)
        self.assertFalse(controller.hold)
        self.assertIn("performance_collapse", codes(decision))
        self.assertEqual(decision.unstable_pair, suspect)
        self.assertTrue(controller.is_on_cooldown(suspect, 400))

    def test_collapse_with_no_conform_point_protects(self):
        controller = make_controller()
        pair = (875, 1250)
        decision = fill_window(controller, 0, pair, [1450, 1455, 1448],
                               expected_hashrate=1785)
        self.assertEqual(controller.last_verdict, "collapse")
        self.assertTrue(controller.hold)
        self.assertIsNone(decision.apply)
        self.assertIn("performance_collapse", codes(decision))


class TestNonConformCandidate(unittest.TestCase):

    def test_faster_but_non_conform_candidate_is_rejected(self):
        controller = make_controller()
        baseline = (825, 1260)
        fill_window(controller, 0, baseline, [1650, 1655, 1648],
                    expected_hashrate=1683)
        candidate = (850, 1280)
        start_candidate(controller, 31, baseline, candidate)
        # Higher average than the baseline, but only 95% of expected.
        decision = fill_window(controller, 100, candidate,
                               [1590, 1600, 1592],
                               expected_hashrate=1683)
        self.assertEqual(controller.last_verdict, "non_conform")
        # v2.1.2: a non-conform candidate is quietly rejected: restore to
        # the conform point and continue, no hold, cooldown on the pair.
        self.assertEqual(decision.action, "restore_continue")
        self.assertEqual(decision.apply, baseline)
        self.assertIn("performance_non_conform", codes(decision))
        self.assertFalse(controller.hold)
        self.assertTrue(controller.is_on_cooldown(candidate, 101))
        self.assertNotEqual(controller.best_pair, candidate)

    def test_conform_candidate_with_gain_is_accepted(self):
        controller = make_controller()
        baseline = (825, 1260)
        fill_window(controller, 0, baseline, [1650, 1655, 1648],
                    expected_hashrate=1683)
        candidate = (850, 1280)
        start_candidate(controller, 31, baseline, candidate)
        decision = fill_window(controller, 100, candidate,
                               [1700, 1705, 1698],
                               expected_hashrate=1734)
        self.assertEqual(controller.last_verdict, "conform")
        self.assertEqual(controller.best_pair, candidate)
        self.assertEqual(controller.conform_pair, candidate)
        self.assertEqual(decision.action, "")


class TestMedianRobustness(unittest.TestCase):

    def test_verdict_uses_median_not_average(self):
        controller = make_controller()
        pair = (850, 1280)
        # One startup dip to 100 GH/s: the average (1549) would fail the
        # 98% bar, the median (1710) passes it.
        decision = fill_window(controller, 0, pair,
                               [1710, 1710, 100, 1710, 1710],
                               expected_hashrate=1734)
        self.assertEqual(controller.last_verdict, "conform")
        self.assertEqual(controller.conform_pair, pair)
        self.assertNotIn("performance_non_conform", codes(decision))


if __name__ == "__main__":
    unittest.main()
