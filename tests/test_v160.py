"""v1.6.0 regressions: real ESP-Miner core logs and per-ASIC isolation."""

import collections
import contextlib
import io
import sys
import types
import unittest
from unittest import mock

from bitaxe_autotune import coretest
from bitaxe_autotune.corewatcher import CoreWatcher
from bitaxe_autotune.coretest import build_report, core_count_for_info
from bitaxe_autotune.logstream import LogStream, RESULT_RE


REAL_LOG = ("I (590528459) asic_result: ID: 15, ASIC nr: 0, "
            "Core: 97/14, ver: 2003C000 "
            "Nonce 295CA3C3 diff 838.5 of 2048.")


class TestRealCoreLogFormat(unittest.TestCase):

    def test_second_number_is_small_core_id_not_a_total(self):
        match = RESULT_RE.search(REAL_LOG)
        self.assertIsNotNone(match)
        self.assertEqual(match.groups(), ("0", "97", "14"))
        hits = {0: collections.Counter({97: 1})}
        self.assertEqual(core_count_for_info({"ASICModel": "BM1370"}, hits),
                         128)
        self.assertNotEqual(core_count_for_info({}, hits), 14)

    def test_logstream_callback_preserves_asic_and_core_ids(self):
        callback = mock.Mock()
        stream = LogStream("127.0.0.1", on_result=callback)
        stream._on_message(None, REAL_LOG)
        callback.assert_called_once_with(0, 97, REAL_LOG)

    def test_unknown_model_uses_observed_lower_bound_and_explicit_override(self):
        hits = {0: collections.Counter({97: 2})}
        self.assertEqual(core_count_for_info({"ASICModel": "BM9999"}, hits),
                         98)
        self.assertEqual(core_count_for_info(
            {"ASICModel": "BM9999"}, hits, explicit=128), 128)
        with self.assertRaises(ValueError):
            core_count_for_info({}, hits, explicit=0)


class TestPerAsicCoreWatching(unittest.TestCase):

    def test_busy_asic_does_not_mask_silent_block_on_other_asic(self):
        watcher = CoreWatcher(num_cores=8, window_s=600, min_results=4,
                              min_silent_run=3)
        now = 1000.0
        for core in range(8):
            for repeat in range(3):
                watcher.add(core, timestamp=now + repeat * 0.01, asic_id=0)
        for core in range(5):
            for repeat in range(3):
                watcher.add(core, timestamp=now + repeat * 0.01, asic_id=1)
        health = watcher.health(now=now + 1)
        self.assertTrue(health.degraded)
        self.assertEqual(health.asic_id, 1)
        self.assertEqual(health.asics_seen, 2)
        self.assertEqual(health.largest_silent_run, 3)
        self.assertEqual(health.largest_silent_run_start, 5)
        self.assertIn("ASIC 1", health.reason)

    def test_inconclusive_asic_is_not_reported_as_clean(self):
        watcher = CoreWatcher(num_cores=8, window_s=600, min_results=20,
                              min_silent_run=3)
        for core in range(8):
            for repeat in range(3):
                watcher.add(core, timestamp=1000 + repeat * 0.01, asic_id=0)
        watcher.add(0, timestamp=1000, asic_id=1)
        health = watcher.health(now=1001)
        self.assertFalse(health.degraded)
        self.assertFalse(health.conclusive)
        self.assertEqual(health.asic_id, 1)


class TestCoreTestPerAsicReport(unittest.TestCase):

    def test_out_of_range_or_zero_hits_are_not_counted_as_activity(self):
        report = build_report({0: 2, 999: 50, 1: 0}, 128)
        self.assertEqual(report["total_shares"], 2)
        self.assertEqual(report["active_cores"], 1)
        only_invalid = build_report({999: 50}, 128)
        self.assertFalse(only_invalid["conclusive"])

    def test_run_reports_each_asic_with_model_core_count(self):
        messages = []
        for asic_id in (0, 1):
            for core_id in range(128):
                messages.append(
                    f"asic_result: ASIC nr: {asic_id}, "
                    f"Core: {core_id}/{core_id % 17}")

        class FakeWebSocketApp:
            def __init__(self, _url, on_message, on_error):
                self.on_message = on_message
                self.on_error = on_error

            def run_forever(self):
                for message in messages:
                    self.on_message(self, message)

            def close(self):
                pass

        fake_websocket = types.SimpleNamespace(WebSocketApp=FakeWebSocketApp)
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {"websocket": fake_websocket}), \
                mock.patch.object(coretest, "fetch_info",
                                  return_value={"ASICModel": "BM1370"}), \
                contextlib.redirect_stdout(output):
            result = coretest.run("127.0.0.1", duration=0.01,
                                  progress_s=60)
        text = output.getvalue()
        self.assertEqual(result, 0, text)
        self.assertIn("--- ASIC 0 ---", text)
        self.assertIn("--- ASIC 1 ---", text)
        self.assertEqual(text.count("core IDs monitored:      128"), 2)
        self.assertNotIn("core IDs monitored:      14", text)


class TestCoreTestConclusiveness(unittest.TestCase):

    def run_with_messages(self, messages):
        class FakeWebSocketApp:
            def __init__(self, _url, on_message, on_error):
                self.on_message = on_message
                self.on_error = on_error

            def run_forever(self):
                for message in messages:
                    self.on_message(self, message)

            def close(self):
                pass

        fake_websocket = types.SimpleNamespace(WebSocketApp=FakeWebSocketApp)
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {"websocket": fake_websocket}), \
                mock.patch.object(coretest, "fetch_info",
                                  return_value={"ASICModel": "BM1370"}), \
                contextlib.redirect_stdout(output):
            result = coretest.run("127.0.0.1", duration=0.01,
                                  progress_s=60)
        return result, output.getvalue()

    def test_low_traffic_is_inconclusive_not_suspicious(self):
        report = build_report({0: 1}, 128)
        self.assertFalse(report["conclusive"])
        self.assertFalse(report["healthy"])
        self.assertEqual(report["suspicious_runs"], [])
        self.assertIn("INCONCLUSIVE", coretest.format_report(report, 8))

    def test_no_results_returns_inconclusive_exit_code(self):
        result, text = self.run_with_messages([])
        self.assertEqual(result, 2, text)
        self.assertIn("INCONCLUSIVE", text)
        self.assertNotIn("RESULT: SUSPICIOUS", text)

    def test_healthy_asic_does_not_hide_inconclusive_asic(self):
        messages = [
            f"asic_result: ASIC nr: 0, Core: {core}/0"
            for core in range(128)
        ]
        messages.append("asic_result: ASIC nr: 1, Core: 0/0")
        result, text = self.run_with_messages(messages)
        self.assertEqual(result, 2, text)
        self.assertIn("--- ASIC 0 ---", text)
        self.assertIn("--- ASIC 1 ---", text)
        self.assertIn("RESULT: HEALTHY", text)
        self.assertIn("RESULT: INCONCLUSIVE", text)


if __name__ == "__main__":
    unittest.main()
