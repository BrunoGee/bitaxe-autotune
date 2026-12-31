"""Unit tests for the wizard, including its automatic offline dry-run."""

import contextlib
import io
import json
import os
import socketserver
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from unittest import mock

from bitaxe_autotune import wizard
from bitaxe_autotune.wizard import (build_entry, hashrate_to_max_frequency,
                                    local_cidr, probe, scan,
                                    select_miners)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/api/system/info":
            body = {"asicModel": "BM1370", "version": "2.15.4",
                    "frequency": 525, "coreVoltage": 1150,
                    "hashRate": 1050, "temp": 45, "power": 12.5,
                    "hostname": "bitaxe-old"}
            raw = json.dumps(body).encode()
        else:
            raw = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def serve_once(port):
    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.TCPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def detected_miner():
    return ("127.0.0.1", {
        "asicModel": "BM1370", "version": "2.15.4",
        "frequency": 525, "coreVoltage": 1150, "hashRate": 1050,
        "temp": 45, "power": 12.5, "hostname": "bitaxe-old"})


class TestWizard(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.srv = serve_once(18450)
        cls.port = 18450

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_probe_detects_bitaxe(self):
        info = probe("127.0.0.1", port=self.port)
        self.assertIsNotNone(info)
        self.assertEqual(info["asicModel"], "BM1370")

    def test_scan_finds_fake_miner(self):
        found = scan("127.0.0.0/29", port=self.port, timeout=2.0)
        ips = [ip for ip, _ in found]
        self.assertIn("127.0.0.1", ips)

    def test_local_cidr_format(self):
        cidr = local_cidr()
        self.assertTrue(cidr.endswith(".0/24"))
        parts = cidr.split("/")[0].split(".")
        self.assertEqual(len(parts), 4)

    def test_hashrate_to_max_frequency(self):
        # 1.2 TH/s on BM1370 (2.06 GH/s per MHz): 1200/2.06 = 582.5 -> 575
        self.assertEqual(hashrate_to_max_frequency(1200, 2.06), 575)
        # 1.8 TH/s -> 873.8 -> 875
        self.assertEqual(hashrate_to_max_frequency(1800, 2.06), 875)
        # clamped to [400, 900]
        self.assertEqual(hashrate_to_max_frequency(500, 2.06), 400)
        self.assertEqual(hashrate_to_max_frequency(5000, 2.06), 900)

    def test_build_entry_defaults(self):
        info = {"asicModel": "BM1370", "version": "2.15.4",
                "frequency": 525, "coreVoltage": 1150, "hashRate": 1050}
        entry = build_entry("10.0.0.5", info, {
            "name": "my-bitaxe", "mode": "thermal", "target_temp": 58,
            "target_hashrate": None, "max_power": 40, "password": ""})
        self.assertEqual(entry["name"], "my-bitaxe")
        self.assertEqual(entry["mode"], "thermal")
        self.assertEqual(entry["thermal"]["target_temp"], 58)
        self.assertEqual(entry["limits"]["max_frequency"], 900)  # no cap
        self.assertEqual(entry["limits"]["max_power_w"], 40)
        self.assertEqual(entry["start"]["frequency"], 525)
        self.assertIsNone(entry["password"])

    def test_build_entry_hashrate_cap(self):
        info = {"frequency": 700, "coreVoltage": 1150}
        entry = build_entry("10.0.0.5", info, {
            "name": "capped", "mode": "climb", "target_temp": None,
            "target_hashrate": 1200, "max_power": 30, "password": None})
        self.assertEqual(entry["limits"]["max_frequency"], 575)
        # start frequency adopted from the miner but capped
        self.assertEqual(entry["start"]["frequency"], 575)
        self.assertEqual(entry["limits"]["max_power_w"], 30)

    def test_build_entry_temp_raises_ceiling(self):
        info = {"frequency": 525, "coreVoltage": 1150}
        entry = build_entry("10.0.0.5", info, {
            "name": "hot", "mode": "thermal", "target_temp": 65,
            "target_hashrate": None, "max_power": 40, "password": None})
        # target 65 -> hard ceiling max(66, 65+4) = 69
        self.assertEqual(entry["limits"]["max_temp"], 69)

    def test_build_entry_autofills_core_count(self):
        info = {"ASICModel": "BM1366", "frequency": 525, "coreVoltage": 1150}
        entry = build_entry("10.0.0.5", info, {
            "name": "x", "mode": "thermal", "target_temp": 58,
            "target_hashrate": None, "max_power": 40, "password": ""})
        self.assertEqual(entry["corewatch"]["num_cores"], 112)

    def test_select_miners_keeps_confirmed(self):
        found = [("10.0.0.1", {"hostname": "a"}),
                 ("10.0.0.2", {"hostname": "b"}),
                 ("10.0.0.3", {"hostname": "c"})]
        # keep the 1st and 3rd, skip the 2nd
        answers = {"10.0.0.1": "y", "10.0.0.2": "n", "10.0.0.3": ""}
        selected = select_miners(
            found, interactive=True,
            answer_fn=lambda ip, info: answers[ip])
        self.assertEqual([ip for ip, _ in selected],
                         ["10.0.0.1", "10.0.0.3"])

    def test_select_miners_non_interactive_keeps_all(self):
        found = [("10.0.0.1", {}), ("10.0.0.2", {})]
        self.assertEqual(select_miners(found, interactive=False), found)

    def test_run_dry_run_delegates_to_daemon_main(self):
        with mock.patch("bitaxe_autotune.main.main",
                        return_value=0) as daemon_main:
            self.assertEqual(wizard.run_dry_run("custom.ini"), 0)
        daemon_main.assert_called_once_with(
            ["-c", "custom.ini", "--dry-run"])

    def test_main_runs_dry_run_without_starting_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "custom.ini")
            stdout = io.StringIO()
            with mock.patch.object(wizard, "scan",
                                   return_value=[detected_miner()]), \
                    mock.patch("bitaxe_autotune.main.MinerTuner",
                               side_effect=AssertionError("daemon started")), \
                    contextlib.redirect_stdout(stdout):
                status = wizard.main([
                    "--yes", "--cidr", "127.0.0.0/29", "--out", out])
            self.assertEqual(status, 0)
            self.assertTrue(os.path.isfile(out))
            self.assertIn("config OK: 1 miner(s)", stdout.getvalue())
            # v2.4.4 (purge du JSON) : le wizard écrit de l'INI
            from bitaxe_autotune.iniconfig import load_ini_config
            config = load_ini_config(out)
            self.assertEqual(config["miners"][0]["ip"], "127.0.0.1")

    def test_main_propagates_dry_run_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "config.ini")
            with mock.patch.object(wizard, "scan",
                                   return_value=[detected_miner()]), \
                    mock.patch.object(wizard, "run_dry_run",
                                      return_value=2) as dry_run, \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                status = wizard.main([
                    "--yes", "--cidr", "127.0.0.0/29", "--out", out])
            self.assertEqual(status, 2)
            dry_run.assert_called_once_with(out)
            self.assertTrue(os.path.isfile(out))

    def test_scan_only_skips_dry_run_and_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "config.ini")
            # v2.5.0: without --yes the wizard asks the language question
            # as soon as stdin is a terminal (wizard.main isatty gate), and
            # redirect_stdout swallows the prompt: on an interactive run
            # the suite would silently wait for a keypress. Force a
            # non-tty stdin so the test is hermetic on a real terminal.
            with mock.patch("sys.stdin", io.StringIO("")), \
                    mock.patch.object(wizard, "scan",
                                      return_value=[detected_miner()]), \
                    mock.patch.object(wizard, "run_dry_run") as dry_run, \
                    contextlib.redirect_stdout(io.StringIO()):
                status = wizard.main([
                    "--yes", "--scan-only", "--cidr", "127.0.0.0/29",
                    "--out", out])
            self.assertEqual(status, 0)
            dry_run.assert_not_called()
            self.assertFalse(os.path.exists(out))


if __name__ == "__main__":
    unittest.main()
