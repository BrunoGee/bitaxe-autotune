#!/usr/bin/env python3
"""End-to-end simulation: fake AxeOS server + real MinerTuner thread.

Scenario: the miner reports 70 C (above the 66 C ceiling) at 600 MHz.
Expected: the tuner adopts the current settings, then backs the frequency
off every cycle (PATCH calls with decreasing frequency) and emits throttled
overtemp alerts. Then the temp drops to 50 C and mode=climb should raise
the frequency again.

Run: python3 tools/sim_e2e.py
"""

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner

STATE = {"temp": 70.0, "hashRate": 1200.0, "patches": [], "restarts": 0,
         "gets": 0, "vary": True}


class FakeAxeOS(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/api/system/info":
            STATE["gets"] += 1
            # real miners fluctuate; only freeze the hashrate on demand
            hr = STATE["hashRate"]
            if STATE["vary"]:
                hr = hr + (STATE["gets"] % 5) * 0.37
            self._json({
                "asicModel": "BM1370", "version": "2.15.4",
                "frequency": 600, "coreVoltage": 1160,
                "hashRate": hr, "temp": STATE["temp"],
                "vrTemp": 55, "power": 15.0, "voltage": 5020,
                "bestDiff": "1.2T", "sharesAccepted": 100,
                "sharesRejected": 0,
            })
        else:
            self._json({}, 404)

    def do_PATCH(self):
        if self.path == "/api/system":
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            STATE["patches"].append(body)
            self._json({"success": True})
        else:
            self._json({}, 404)

    def do_POST(self):
        if self.path == "/api/system/restart":
            STATE["restarts"] += 1
            self._json({})
        else:
            self._json({}, 404)


def main():
    srv = HTTPServer(("127.0.0.1", 18499), FakeAxeOS)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    cfg_raw = {
        "log_level": "DEBUG",
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "miners": [{
            "name": "sim", "ip": "127.0.0.1:18499", "mode": "climb",
            "tuning": {"sample_interval_s": 0.2, "settle_s": 0.5,
                       "climb_interval_s": 0.5, "hang_identical_reads": 3},
            "corewatch": {"enabled": False},
            "limits": {"max_temp": 66},
        }],
    }
    # the API client builds http://<ip>, so ip may carry the port
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(cfg_raw, fh)
        path = fh.name
    cfg = load_config(path)
    os.unlink(path)

    alerter = Alerter(cfg["global"]["status_dir"])
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter)
    tuner.start()
    try:
        # phase 1: 70 C -> safety backoffs (600 adopted from the API, then
        # the first PATCH is already the backoff 600 -> 575)
        time.sleep(1.6)
        assert STATE["patches"], "no PATCH issued during overtemp phase"
        freqs = [p["frequency"] for p in STATE["patches"]]
        assert freqs[0] == 575, f"expected first backoff from adopted 600: {freqs}"
        assert freqs == sorted(freqs, reverse=True) and freqs[-1] < freqs[0], \
            f"frequency did not back off: {freqs}"
        print(f"phase 1 OK: overtemp backoff {freqs}")

        # phase 2: cool down + hashrate scales -> climb back up
        STATE["temp"] = 50.0
        STATE["hashRate"] = 2000.0  # above expected*freq*0.92 -> climb
        before = len(STATE["patches"])
        time.sleep(2.0)
        freqs2 = [p["frequency"] for p in STATE["patches"][before:]]
        assert any(f > freqs[-1] for f in freqs2), \
            f"did not climb back up: {freqs2}"
        print(f"phase 2 OK: climb after cooldown {freqs2}")

        # phase 3: frozen hashrate -> restart
        STATE["vary"] = False
        STATE["hashRate"] = 1234.56
        time.sleep(1.5)
        assert STATE["restarts"] >= 1, "frozen hashrate did not trigger restart"
        print(f"phase 3 OK: restart on frozen hashrate (restarts={STATE['restarts']})")

        # status file written
        spath = os.path.join(cfg["global"]["status_dir"], "sim.json")
        with open(spath, encoding="utf-8") as fh:
            status = json.load(fh)
        assert status["miner"] == "sim" and "corewatch" in status
        assert status["measured"]["chip_temp_c"] == 50.0
        print("phase 4 OK: status JSON written:", json.dumps(status["target"]))
    finally:
        tuner.stop()
        tuner.join(timeout=5)
        srv.shutdown()
    print("E2E SIMULATION PASSED")


if __name__ == "__main__":
    main()
