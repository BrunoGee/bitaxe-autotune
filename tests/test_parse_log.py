"""Offline log analysis must preserve ASIC isolation."""

import contextlib
import io
import os
import tempfile
import unittest

from tools import parse_log


class TestParseLogPerAsic(unittest.TestCase):

    def test_busy_asic_does_not_mask_silent_block_on_other_asic(self):
        lines = []
        # ASIC 0 hits every core. ASIC 1 hits only cores 0..7, leaving the
        # contiguous silent block 8..15. Each ASIC has enough results on its
        # own, so aggregate traffic must not hide ASIC 1's failure.
        for _ in range(2):
            for core in range(16):
                lines.append(
                    f"asic_result: ASIC nr: 0, Core: {core}/{core % 16}")
        for _ in range(4):
            for core in range(8):
                lines.append(
                    f"asic_result: ASIC nr: 1, Core: {core}/{core % 16}")
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write("\n".join(lines) + "\n")
            path = fh.name
        try:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = parse_log.main([path, "--num-cores", "16"])
        finally:
            os.unlink(path)
        text = output.getvalue()
        self.assertEqual(result, 1, text)
        self.assertIn("ASIC 0", text)
        self.assertIn("ASIC 1", text)
        self.assertIn("verdict: DEGRADED", text)
        self.assertIn("start core 8", text)


class TestParseLogConclusiveness(unittest.TestCase):

    def run_text(self, text, num_cores=16):
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write(text)
            path = fh.name
        try:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = parse_log.main(
                    [path, "--num-cores", str(num_cores)])
        finally:
            os.unlink(path)
        return result, output.getvalue()

    def test_real_single_line_format_and_difficulty_are_parsed(self):
        lines = [
            "I (590528459) asic_result: ID: job, ASIC nr: 0, "
            f"Core: {core}/14, ver: 2003C000 "
            "Nonce 295CA3C3 diff 1.5 of 2048."
            for core in range(16)
        ] * 2
        result, text = self.run_text("\n".join(lines) + "\n")
        self.assertEqual(result, 0, text)
        self.assertIn("logged work in capture: 48.0 diff units", text)
        self.assertIn("verdict: OK", text)

    def test_invalid_core_keeps_its_asic_visible_as_inconclusive(self):
        healthy = [
            f"asic_result: ASIC nr: 0, Core: {core}/0"
            for core in range(16)
        ] * 2
        healthy.append("asic_result: ASIC nr: 1, Core: 999/0")
        result, text = self.run_text("\n".join(healthy) + "\n")
        self.assertEqual(result, 2, text)
        self.assertIn("ASIC 0", text)
        self.assertIn("ASIC 1", text)
        self.assertIn("verdict: INCONCLUSIVE", text)

    def test_no_usable_result_returns_inconclusive_exit_code(self):
        result, text = self.run_text("unrelated log line\n")
        self.assertEqual(result, 2, text)
        self.assertIn("no usable asic_result lines", text)


if __name__ == "__main__":
    unittest.main()
