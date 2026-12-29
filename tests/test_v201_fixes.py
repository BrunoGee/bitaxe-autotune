"""Regression tests for the 2.0.1 review fixes."""

import unittest
from unittest import mock

from bitaxe_autotune.performance import HashrateController, HashrateWindow

try:
    from test_refine_v20 import make_tuner
except Exception:  # pragma: no cover - direct execution fallback
    make_tuner = None


class TestWindowGap(unittest.TestCase):

    def test_long_gap_does_not_certify_elapsed_window(self):
        w = HashrateWindow(30, 3, max_gap_s=30)
        pair = (850.0, 1280.0)
        self.assertIsNone(w.add(0, pair, 1700, "1m", 1734))
        self.assertIsNone(w.add(1000, pair, 1700, "1m", 1734))
        self.assertIsNone(w.add(1015, pair, 1700, "1m", 1734))
        self.assertEqual(len(w.samples), 2)
        self.assertIn("gap", w.last_invalid_reason)

    def test_contiguous_samples_still_complete(self):
        w = HashrateWindow(30, 3, max_gap_s=30)
        pair = (850.0, 1280.0)
        self.assertIsNone(w.add(0, pair, 1700, "1m", 1734))
        self.assertIsNone(w.add(15, pair, 1710, "1m", 1734))
        result = w.add(30, pair, 1720, "1m", 1734)
        self.assertIsNotNone(result)
        self.assertEqual(result.samples, 3)


class TestStickyCertification(unittest.TestCase):

    def test_non_conform_drops_current_conform_target(self):
        c = HashrateController(window_s=1, min_samples=2,
                              sample_interval_s=0.5,
                              conform_min_ratio=0.98, collapse_ratio=0.85)
        c.conform_pair = (850.0, 1280.0)
        c.conform_result = mock.Mock()
        pair = (850.0, 1280.0)
        c.update(0, pair, 900, "1m", expected_hashrate=1000)
        c.update(1, pair, 900, "1m", expected_hashrate=1000)
        self.assertEqual(c.last_verdict, "non_conform")
        self.assertIsNone(c.conform_pair)
        self.assertIsNone(c.conform_result)

    def test_reset_clears_conform_target(self):
        c = HashrateController(window_s=1, min_samples=2,
                              sample_interval_s=0.5)
        c.conform_pair = (850.0, 1280.0)
        c.conform_result = mock.Mock()
        c.reset_measurement()
        self.assertIsNone(c.conform_pair)


@unittest.skipIf(make_tuner is None, "tuner fixture unavailable")
class TestBackoffAndRefine(unittest.TestCase):

    def test_backoff_never_raises_voltage_even_if_curve_is_higher(self):
        t = make_tuner()
        t.freq, t.volt = 850.0, 1270.0
        t.curve = mock.Mock()
        t.curve.volt_for.return_value = 1280  # higher than current: must be ignored
        # v2.4.4 (R1-5): the backoff base is the reported pair.
        t._backoff_freq("VR 86°C", info={"frequency": 850,
                                         "coreVoltage": 1270})
        self.assertEqual(t.freq, 825.0)
        self.assertLessEqual(t.volt, 1270.0)

    def test_refine_not_allowed_from_non_conform(self):
        t = make_tuner()
        t.freq, t.volt = 850.0, 1280.0
        t._last_refine = 0.0
        t.performance.state = "ready"
        t.performance.best_pair = (850.0, 1280.0)
        t.performance.conform_pair = None
        t.performance.last_verdict = "non_conform"
        # v2.1.2: even in-zone, a refinement never starts from a
        # non-conform point; the zone point is held instead of climbing.
        pair, kind = t._next_probe_pair(100000.0, {"vrTemp": 81, "temp": 55})
        self.assertIsNone(pair)
        self.assertIsNone(kind)


if __name__ == "__main__":
    unittest.main()
