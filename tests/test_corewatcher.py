"""Unit tests for CoreWatcher, including the real-world case cores 32-95."""

import time
import unittest

from bitaxe_autotune.corewatcher import CoreWatcher, cores_for_model


class TestCoresForModel(unittest.TestCase):

    def test_known_models(self):
        self.assertEqual(cores_for_model("BM1370"), 128)
        self.assertEqual(cores_for_model("BM1366"), 112)
        self.assertEqual(cores_for_model("BM1368"), 80)
        self.assertEqual(cores_for_model("BM1397"), 168)

    def test_variations(self):
        self.assertEqual(cores_for_model("bm1370"), 128)
        self.assertEqual(cores_for_model(" BM1370 "), 128)
        self.assertEqual(cores_for_model("BM1370 rev A"), 128)

    def test_unknown(self):
        self.assertIsNone(cores_for_model("BM9999"))
        self.assertIsNone(cores_for_model(None))
        self.assertIsNone(cores_for_model(""))
        self.assertIsNone(cores_for_model(123))


def feed(watcher, cores, ts=None, dt=0.01):
    # default: base timestamps on the real monotonic clock so the events
    # are always inside the sliding window, whatever the machine uptime
    if ts is None:
        ts = time.monotonic()
    for i, core in enumerate(cores):
        watcher.add(core, timestamp=ts + i * dt)


class TestCoreWatcher(unittest.TestCase):

    def test_all_cores_active_ok(self):
        w = CoreWatcher(num_cores=128, window_s=600, min_results=50,
                        min_silent_run=16)
        feed(w, [i % 128 for i in range(256)])
        h = w.health()
        self.assertTrue(h.ok)
        self.assertFalse(h.degraded)
        self.assertEqual(h.active_cores, 128)
        self.assertEqual(h.reason, "all cores active")

    def test_below_min_results_is_inconclusive(self):
        w = CoreWatcher(num_cores=128, window_s=600, min_results=150,
                        min_silent_run=16)
        feed(w, [0, 1, 2])  # only 3 hits, all on 3 cores
        h = w.health()
        self.assertTrue(h.ok)
        self.assertIn("not conclusive", h.reason)
        # must report the cores actually seen, not claim all 128 are active
        self.assertEqual(h.active_cores, 3)

    def test_min_results_guard_with_dead_cores(self):
        # dead cores present but traffic too low to conclude: must NOT
        # report degraded (avoids false positives at low vardiff)
        w = CoreWatcher(num_cores=128, window_s=600, min_results=150,
                        min_silent_run=16)
        feed(w, [i % 32 for i in range(100)])  # cores 32..127 silent
        h = w.health()
        self.assertTrue(h.ok)
        self.assertIn("not conclusive", h.reason)

    def test_real_case_cores_32_to_95_degraded(self):
        # actual bitaxe-old failure: cores 32..95 produced zero hits
        # while 0..31 and 96..127 kept working
        w = CoreWatcher(num_cores=128, window_s=600, min_results=150,
                        min_silent_run=16)
        alive = list(range(0, 32)) + list(range(96, 128))
        feed(w, [c for _ in range(4) for c in alive])
        h = w.health()
        self.assertFalse(h.ok)
        self.assertTrue(h.degraded)
        self.assertEqual(h.largest_silent_run, 64)
        self.assertEqual(h.largest_silent_run_start, 32)
        self.assertIn("64 contiguous silent cores", h.reason)
        self.assertIn(32, h.silent_cores)
        self.assertIn(95, h.silent_cores)
        self.assertNotIn(31, h.silent_cores)
        self.assertNotIn(96, h.silent_cores)

    def test_circular_wraparound_detected(self):
        # silent block wrapping over the last/first core boundary
        w = CoreWatcher(num_cores=128, window_s=600, min_results=150,
                        min_silent_run=16)
        alive = [c for c in range(128) if not (120 <= c or c <= 7)]
        feed(w, [c for _ in range(6) for c in alive])
        h = w.health()
        self.assertFalse(h.ok)
        self.assertEqual(h.largest_silent_run, 16)
        self.assertEqual(h.largest_silent_run_start, 120)

    def test_scattered_silent_cores_is_normal(self):
        # a few isolated silent cores: normal variance, not degraded
        w = CoreWatcher(num_cores=128, window_s=600, min_results=150,
                        min_silent_run=16)
        alive = [c for c in range(128) if c % 17 != 0]
        feed(w, [c for _ in range(4) for c in alive])
        h = w.health()
        self.assertTrue(h.ok)
        self.assertIn("scattered", h.reason)

    def test_reset_clears_window(self):
        w = CoreWatcher(num_cores=128, window_s=600, min_results=150,
                        min_silent_run=16)
        feed(w, [i % 32 for _ in range(8) for i in range(32)])
        self.assertFalse(w.health().ok)
        w.reset()
        h = w.health()
        self.assertTrue(h.ok)
        self.assertEqual(h.total_results, 0)

    def test_recovered_flag_after_healing(self):
        w = CoreWatcher(num_cores=128, window_s=600, min_results=150,
                        min_silent_run=16)
        feed(w, [i % 32 for _ in range(8) for i in range(32)])
        self.assertFalse(w.health().ok)
        # all cores come back
        w.reset()
        feed(w, [i % 128 for _ in range(4) for i in range(128)])
        h = w.health()
        self.assertTrue(h.ok)
        self.assertFalse(getattr(h, "recovered", False))  # reset cleared flag

    def test_conclusive_clean_window_can_confirm_recovery(self):
        w = CoreWatcher(num_cores=8, window_s=10.0, min_results=8,
                        min_silent_run=3)
        feed(w, [core for _ in range(2) for core in range(5)], ts=1000.0)
        self.assertTrue(w.health(now=1001.0).degraded)
        feed(w, [core for _ in range(2) for core in range(8)], ts=1012.0)
        healed = w.health(now=1013.0)
        self.assertTrue(healed.ok)
        self.assertTrue(healed.conclusive)
        self.assertTrue(healed.recovered)

    def test_inconclusive_gap_keeps_recovery_pending(self):
        w = CoreWatcher(num_cores=8, window_s=10.0, min_results=8,
                        min_silent_run=3)
        feed(w, [core for _ in range(2) for core in range(5)], ts=1000.0)
        self.assertTrue(w.health(now=1001.0).degraded)
        # The old events expire: no traffic is not proof of recovery.
        gap = w.health(now=1200.0)
        self.assertFalse(gap.conclusive)
        self.assertFalse(gap.recovered)
        # A later conclusive clean window must still report the recovery.
        feed(w, [core for _ in range(2) for core in range(8)], ts=1210.0)
        healed = w.health(now=1211.0)
        self.assertTrue(healed.ok)
        self.assertTrue(healed.conclusive)
        self.assertTrue(healed.recovered)

    def test_clean_asic_does_not_mask_pending_degraded_asic(self):
        w = CoreWatcher(num_cores=8, window_s=10.0, min_results=8,
                        min_silent_run=3)
        feed(w, [core for _ in range(2) for core in range(5)],
             ts=1000.0)
        self.assertTrue(w.health(now=1001.0).degraded)
        # ASIC 0 disappears; ASIC 1 is healthy and conclusive. That is not
        # an all-clear for the card.
        w.add(1, timestamp=1012.0, asic_id=1)
        for core in range(8):
            w.add(core, timestamp=1012.0, asic_id=1)
        partial = w.health(now=1013.0)
        self.assertFalse(partial.degraded)
        self.assertTrue(partial.conclusive)
        self.assertFalse(partial.recovered)
        # Only a conclusive clean window from ASIC 0 closes the incident.
        for core in range(8):
            w.add(core, timestamp=1014.0, asic_id=0)
        healed = w.health(now=1015.0)
        self.assertTrue(healed.recovered)

    def test_window_expiry_prunes_old_events(self):
        w = CoreWatcher(num_cores=128, window_s=10.0, min_results=150,
                        min_silent_run=16)
        feed(w, [i % 32 for _ in range(8) for i in range(32)], ts=1000.0)
        self.assertFalse(w.health(now=1005.0).ok)
        # same events, evaluated long after the window: pruned away
        h = w.health(now=1200.0)
        self.assertTrue(h.ok)
        self.assertFalse(h.conclusive)
        self.assertFalse(h.recovered,
                         "expired traffic must not look like a recovery")
        self.assertIn("not conclusive", h.reason)


if __name__ == "__main__":
    unittest.main()
