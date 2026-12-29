#!/usr/bin/env python3
"""End-to-end simulation: fake AxeOS server + real MinerTuner thread.

The twenty-two phases cover the safety/watchdog scenarios plus the v1.6.4/2.x
windowed-policy scenarios and one v1.7.0 autonomous-recovery scenario:
higher-average acceptance, lower-average restore/hold, the New 81 °C VR latch
after cooldown, Old rejected shares with no 1210 mV support, windowed
--no-apply, and safe-pair recovery followed by a stable automatic resume.
The earlier phases cover overtemp,
measured-gain climbs, protective restart recovery, status/history, invalid
sensors, soft margins, safe presets, validated envelopes, J/TH optimization,
silent domains and low hashrate. The fake server tracks every PATCH/restart.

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
from bitaxe_autotune.config import build_config, load_config
from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.tuner import MinerTuner

STATE = {"temp": 70.0, "hashRate": 1200.0, "patches": [], "restarts": 0,
         "gets": 0, "vary": True, "frequency": 600, "coreVoltage": 1160,
         "voltage": 5020, "track_patches": False,
         "efficiency_model": False, "climb_model": False,
         "performance_model": None, "vrTemp": 55,
         "expected_hashrate": None,
         "domains": [300, 300, 300, 300], "monitor": True,
         "domain_errors": 0, "miningPaused": False, "uptimeSeconds": 1000,
         "sharesAccepted": 100, "sharesRejected": 0,
         # v2.3 fan telemetry (the fake miner honours fan PATCHes)
         "fanspeed": 20.0, "fanrpm": 3600, "minFanSpeed": 20,
         "temptarget": 60, "autofanspeed": 1,
         "wifiRSSI": -45, "wifiStatus": "Good"}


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
            # v2.4.4 design B: uptime must ADVANCE with each read so a
            # constant uptime means "no reboot" and the restart
            # confirmation can be observed.
            STATE["uptimeSeconds"] += 1
            # Real miners fluctuate; only freeze the hashrate on demand.
            # The efficiency phase uses a deterministic synthetic model so
            # the expected local-search transitions are reproducible.
            if STATE["performance_model"] is not None:
                # Deterministic pair-specific means for the v1.6.4 windows.
                model = STATE["performance_model"]
                pair = (STATE["frequency"], STATE["coreVoltage"])
                hr = float(model.get(pair, model.get("default",
                                                     STATE["hashRate"])))
                power = 15.0
            elif STATE["climb_model"]:
                # Productive climb model: every real frequency step raises
                # measured hashrate by more than the 1% probe threshold.
                hr = (STATE["frequency"] * 2.06 * 1.05
                      + (STATE["gets"] % 5) * 0.01)
                power = 15.0
            elif STATE["efficiency_model"]:
                frequency = STATE["frequency"]
                core_voltage = STATE["coreVoltage"]
                hr = frequency * 2.06
                power = (5 + frequency * 0.01
                         + (core_voltage - 1150) * 0.02)
            else:
                hr = STATE["hashRate"]
                power = 15.0
                if STATE["vary"]:
                    hr = hr + (STATE["gets"] % 5) * 0.37
            expected = STATE["expected_hashrate"]
            if expected is None:
                expected = STATE["frequency"] * 2.06
            monitor = None
            if STATE["monitor"]:
                monitor = {"asics": [{
                    "total": sum(STATE["domains"]),
                    "domains": STATE["domains"],
                    "errorCount": STATE["domain_errors"],
                }]}
            payload = {
                "ASICModel": "BM1370", "version": "2.15.4",
                "frequency": STATE["frequency"],
                "coreVoltage": STATE["coreVoltage"],
                "hashRate": hr, "hashRate_1m": hr, "hashRate_10m": hr,
                "expectedHashrate": expected,
                "temp": STATE["temp"],
                "vrTemp": STATE["vrTemp"], "power": power,
                "voltage": STATE["voltage"],
                "bestDiff": "1.2T",
                "sharesAccepted": STATE["sharesAccepted"],
                "sharesRejected": STATE["sharesRejected"],
                "miningPaused": STATE["miningPaused"],
                "uptimeSeconds": STATE["uptimeSeconds"],
                "fanspeed": STATE["fanspeed"], "fanrpm": STATE["fanrpm"],
                "minFanSpeed": STATE["minFanSpeed"],
                "temptarget": STATE["temptarget"],
                "autofanspeed": STATE["autofanspeed"],
                "wifiRSSI": STATE["wifiRSSI"],
                "wifiStatus": STATE["wifiStatus"],
                # Deliberately present in API responses: history must never
                # copy these fields into its JSONL files.
                "stratumURL": "stratum+tcp://private.invalid:3333",
                "stratumUser": "secret-wallet.worker",
                "stratumPassword": "secret-password",
            }
            if monitor is not None:
                payload["hashrateMonitor"] = monitor
            self._json(payload)
        else:
            self._json({}, 404)

    def do_PATCH(self):
        if self.path == "/api/system":
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            # v2.2.0: timestamp every PATCH so phases can prove the
            # windowed cadence (settle + full window between probes)
            # instead of relying on wall-clock deadlines, which made
            # the check flaky across machines of different speed.
            record = dict(body)
            record["t"] = time.monotonic()
            STATE["patches"].append(record)
            if STATE["track_patches"] and "frequency" in body \
                    and "coreVoltage" in body:
                STATE["frequency"] = body["frequency"]
                STATE["coreVoltage"] = body["coreVoltage"]
            # v2.3: the fake miner also honours fan-only PATCHes
            for key in ("minFanSpeed", "temptarget", "autofanspeed",
                        "manualFanSpeed"):
                if key in body:
                    STATE[key] = body[key]
            self._json({"success": True})
        else:
            self._json({}, 404)

    def do_POST(self):
        if self.path == "/api/system/restart":
            STATE["restarts"] += 1
            # v2.4.4 design B: the POST really reboots the fake miner;
            # the next read shows the uptime drop that CONFIRMS the
            # restart request.
            STATE["uptimeSeconds"] = 5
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
        "curve_dir": tempfile.mkdtemp(),
        "history_dir": tempfile.mkdtemp(),
        "miners": [{
            "name": "sim", "ip": "127.0.0.1:18499", "mode": "climb",
            # 2.0.1: the legacy policy no longer exists; the simulation runs
            # the supported windowed policy with tiny windows for speed.
            "performance": {"policy": "windowed", "window_s": 0.6,
                            "min_samples": 4, "min_gain_ratio": 0.0,
                            "require_smoothed": True},
            "tuning": {"sample_interval_s": 0.2, "settle_s": 0.5,
                       "climb_interval_s": 0.5, "hang_identical_reads": 3,
                       "hang_confirm_readings": 3,
                       "hang_confirm_interval_s": 0.1},
            "corewatch": {"enabled": False},
            "limits": {"max_temp": 66},
            # v2.3: fan management has its own dedicated phase (21); the
            # other phases keep a PATCH stream free of fan-only records.
            "regulation": {"fan_enabled": False,
                           "fan_startup_config": False},
        }],
    }
    # the API client builds http://<ip>, so ip may carry the port
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(cfg_raw, fh)
        path = fh.name
    cfg = load_config(path)
    os.unlink(path)

    alerter = Alerter(cfg["global"]["status_dir"])
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter)
    tuner.start()
    running_tuners = [tuner]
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

        # phase 2: cool down + real hashrate scaling -> several productive
        # climbs. Use a fresh tuner so the fake API and internal pair start
        # from exactly the same settled point after phase 1.
        tuner.stop()
        tuner.join(timeout=5)
        assert not tuner.is_alive(), "phase 1 tuner did not stop"
        STATE.update({"temp": 50.0, "frequency": tuner.freq,
                      "coreVoltage": tuner.volt, "track_patches": True,
                      "climb_model": True, "efficiency_model": False,
                      "expected_hashrate": None, "vary": False})
        before = len(STATE["patches"])
        tuner = MinerTuner(cfg["miners"][0], cfg["global"],
                           Alerter(cfg["global"]["status_dir"]))
        running_tuners.append(tuner)
        tuner.start()
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            freqs2 = [p["frequency"] for p in STATE["patches"][before:]]
            if len(freqs2) >= 4:
                break
            time.sleep(0.1)
        freqs2 = [p["frequency"] for p in STATE["patches"][before:]]
        # 2.0.1: the legacy support/climb path is gone. The windowed
        # policy spaces probes by settle_s (0.5) + a full window
        # (>= 0.6 s here); a legacy climb would PATCH every cycle
        # (~0.2 s). v2.2.0: prove the cadence from PATCH timestamps
        # instead of a wall-clock deadline (machine-speed dependent).
        climb_records = STATE["patches"][before:]
        gaps = [b["t"] - a["t"]
                for a, b in zip(climb_records, climb_records[1:])]
        min_windowed_gap = 0.5 + 0.6 - 0.2   # settle + window - tolerance
        assert all(gap >= min_windowed_gap for gap in gaps), \
            f"legacy climb cadence: {freqs2} gaps={[round(g, 2) for g in gaps]}"
        print(f"phase 2 OK: windowed policy does not legacy-climb after backoff "
              f"{freqs2} gaps={[round(g, 2) for g in gaps]}")

        # phase 3: frozen hashrate -> one restart, then explicit restoration
        # of the configured 525/1150 start pair and a post-restart tuning hold.
        STATE.update({"climb_model": False, "vary": False,
                      "hashRate": 1234.56, "frequency": tuner.freq,
                      "coreVoltage": tuner.volt})
        before_restarts = STATE["restarts"]
        before = len(STATE["patches"])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            restore_patches = [p for p in STATE["patches"][before:]
                               if (p["frequency"], p["coreVoltage"])
                               == (525, 1150)]
            if (STATE["restarts"] > before_restarts and restore_patches
                    and tuner._post_restart_restored_at is not None):
                break
            time.sleep(0.05)
        assert STATE["restarts"] == before_restarts + 1, \
            "frozen hashrate did not trigger exactly one restart"
        restore_patches = [p for p in STATE["patches"][before:]
                           if (p["frequency"], p["coreVoltage"]) == (525, 1150)]
        assert restore_patches, "protective restart did not restore 525/1150"
        # v2.4.4 design B: the uptime drop caused by the restart POST
        # CONFIRMED the request; the restore and the hold are armed only
        # by that confirmation, never by the POST alone.
        assert tuner._post_restart_restored_at is not None, \
            "uptime drop never confirmed the restart (design B)"
        assert tuner._restart_requested_at is None, \
            "restart request marker not cleared after confirmation"
        assert tuner._post_restart_hold, "tuning was not held after restart"
        print(f"phase 3 OK: frozen hashrate restart and start-pair restore "
              f"(restarts={STATE['restarts']})")

        # status file written. The tuner cycle that restored the start pair
        # may still be running: its autonomy intervention diagnostic (a real
        # ping on a real host) can block the cycle for seconds before the
        # status write that publishes the hold. Poll the file until it
        # reflects the post-restart hold instead of trusting the last write,
        # which may predate the restart confirmation.
        spath = os.path.join(cfg["global"]["status_dir"], "sim.json")
        deadline = time.monotonic() + 10
        while True:
            with open(spath, encoding="utf-8") as fh:
                status = json.load(fh)
            if status["climb_progress"]["post_restart_hold"] is True:
                break
            assert time.monotonic() < deadline, \
                "status file never reported post_restart_hold"
            time.sleep(0.05)
        assert status["miner"] == "sim" and "corewatch" in status
        assert status["measured"]["chip_temp_c"] == 50.0
        assert set(status["target"]) == {"frequency_mhz", "core_voltage_mv"}
        history_files = [name for name in os.listdir(
            cfg["global"]["history_dir"]) if name.endswith(".jsonl")]
        assert history_files, "telemetry history was not written"
        raw_history = ""
        for name in history_files:
            with open(os.path.join(cfg["global"]["history_dir"], name),
                      encoding="utf-8") as fh:
                raw_history += fh.read()
        assert "private.invalid" not in raw_history
        assert "secret-wallet" not in raw_history
        assert "secret-password" not in raw_history
        print("phase 4 OK: status JSON and secret-free history written:",
              json.dumps(status["target"]))

        # phase 5: invalid chip-temp sensor -> tuning must freeze (no PATCH).
        # Explicitly release the phase-3 post-restart hold and dwell so this
        # phase cannot pass merely because another protection is active.
        tuner._post_restart_hold = False
        tuner._restart_restore_pending = False
        tuner._reset_climb_tracking()
        tuner._last_climb = time.monotonic() - 1000
        STATE.update({"vary": True, "hashRate": 2000.0,
                      "frequency": tuner.freq, "coreVoltage": tuner.volt,
                      "temp": None, "climb_model": False})
        # let the tuner observe the fault first: a climb PATCH from a
        # cycle that read the last VALID temperature may still be in
        # flight, and must not count as "acting while invalid"
        time.sleep(0.6)
        before = len(STATE["patches"])
        time.sleep(1.2)
        assert len(STATE["patches"]) == before, \
            "tuner acted while the chip-temp sensor was invalid"
        print("phase 5 OK: tuning frozen on invalid chip-temp reading")

        # phase 6: --no-apply rehearsal -> decisions logged, zero PATCH sent
        tuner.stop()
        tuner.join(timeout=5)
        STATE["temp"] = 50.0
        before = len(STATE["patches"])
        rehearsal = MinerTuner(
            cfg["miners"][0], cfg["global"],
            Alerter(cfg["global"]["status_dir"], dry_run=True),
            no_apply=True)
        running_tuners.append(rehearsal)
        rehearsal.start()
        time.sleep(1.2)
        rehearsal.stop()
        rehearsal.join(timeout=5)
        assert len(STATE["patches"]) == before, \
            "no-apply tuner sent PATCH requests to the miner"
        print("phase 6 OK: no-apply rehearsal sent zero PATCH")

        # phase 7: v2.1.2 zones. 64 C sits in the ASIC freeze band
        # (asic_zone_high 62 .. max_temp 66): NO soft-margin backoff
        # anymore, ascent frozen, point held. The only permitted action
        # is the in-zone voltage refinement (-10 mV), never a frequency
        # move in either direction.
        STATE.update({"temp": 64.0, "hashRate": 2000.0, "vary": True,
                      "frequency": 600, "coreVoltage": 1160,
                      "track_patches": True, "climb_model": False,
                      "efficiency_model": False})
        before = len(STATE["patches"])
        margin = MinerTuner(
            cfg["miners"][0], cfg["global"],
            Alerter(cfg["global"]["status_dir"]))
        running_tuners.append(margin)
        margin.start()
        time.sleep(2.0)
        margin.stop()
        margin.join(timeout=5)
        assert not margin.is_alive(), "margin tuner did not stop"
        margin_patches = STATE["patches"][before:]
        margin_freqs = [p["frequency"] for p in margin_patches]
        assert all(f == 600 for f in margin_freqs), \
            f"freeze zone must not move frequency: {margin_freqs}"
        for p in margin_patches:
            assert p["coreVoltage"] < 1160, \
                f"only the -10 mV refinement may PATCH: {margin_patches}"
        print(f"phase 7 OK: ASIC freeze zone at 64 C holds 600 MHz, "
              f"refinement-only PATCHes {margin_patches}")

        # phase 8: clean stop applies the explicit safe preset last.  The
        # fake miner reports 600 MHz, capped here so no climb adds noise.
        safe_raw = json.loads(json.dumps(cfg_raw))
        safe_raw["status_dir"] = tempfile.mkdtemp()
        safe_raw["snapshot_dir"] = tempfile.mkdtemp()
        safe_raw["miners"][0]["limits"]["max_frequency"] = 600
        safe_raw["miners"][0]["safe"] = {
            "frequency": 525, "coreVoltage": 1150,
            "on_exit": True, "on_unreachable": False,
            "unreachable_after_s": 300,
        }
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(safe_raw, fh)
            safe_path = fh.name
        try:
            safe_cfg = load_config(safe_path)
        finally:
            os.unlink(safe_path)
        STATE.update({"temp": 50.0, "hashRate": 2000.0, "vary": True,
                      "frequency": 600, "coreVoltage": 1160,
                      "track_patches": True})
        before = len(STATE["patches"])
        safe_tuner = MinerTuner(
            safe_cfg["miners"][0], safe_cfg["global"],
            Alerter(safe_cfg["global"]["status_dir"]))
        running_tuners.append(safe_tuner)
        safe_tuner.start()
        time.sleep(0.8)
        safe_tuner.stop()
        safe_tuner.join(timeout=5)
        assert not safe_tuner.is_alive(), "safe tuner did not stop"
        safe_patches = STATE["patches"][before:]
        assert safe_patches, "clean shutdown produced no safe PATCH"
        assert safe_patches[-1]["frequency"] == 525, safe_patches
        assert safe_patches[-1]["coreVoltage"] == 1150, safe_patches
        print("phase 8 OK: clean shutdown applied safe preset last",
              safe_patches[-1])

        # phase 9: a validated envelope rejects 900/1210 both at startup and
        # when an external tool applies it again while the daemon is running.
        validated_raw = json.loads(json.dumps(cfg_raw))
        validated_raw["status_dir"] = tempfile.mkdtemp()
        validated_raw["snapshot_dir"] = tempfile.mkdtemp()
        validated_raw["miners"][0]["limits"]["max_frequency"] = 900
        validated_raw["miners"][0]["limits"]["max_core_voltage"] = 1300
        validated_raw["miners"][0]["tuning"]["climb_interval_s"] = 60
        validated_raw["miners"][0]["validated"] = {
            "max_frequency": 875,
            "min_core_voltage": 1150,
            "max_core_voltage": 1210,
        }
        validated_raw["miners"][0]["safe"] = {
            "frequency": 525, "coreVoltage": 1150,
            "on_exit": False, "on_unreachable": False,
            "unreachable_after_s": 300,
        }
        # « validated » n'est pas encore exprimable en INI (sous-section
        # [miner.X.validated] prévue en v2.6.0) : la simulation valide le
        # daemon via build_config directement, sans round-trip fichier.
        validated_cfg = build_config(validated_raw)
        STATE.update({"temp": 50.0, "hashRate": 2000.0, "vary": True,
                      "frequency": 900, "coreVoltage": 1210,
                      "voltage": 5020, "track_patches": True})
        before = len(STATE["patches"])
        validated_tuner = MinerTuner(
            validated_cfg["miners"][0], validated_cfg["global"],
            Alerter(validated_cfg["global"]["status_dir"]))
        running_tuners.append(validated_tuner)
        validated_tuner.start()
        time.sleep(0.8)
        STATE["frequency"] = 900       # external benchmark/tool changes it
        STATE["coreVoltage"] = 1210
        time.sleep(0.6)
        validated_tuner.stop()
        validated_tuner.join(timeout=5)
        assert not validated_tuner.is_alive(), "validated tuner did not stop"
        validated_patches = STATE["patches"][before:]
        assert len(validated_patches) >= 2, validated_patches
        for patch in (validated_patches[0], validated_patches[-1]):
            assert patch["frequency"] == 525, validated_patches
            assert patch["coreVoltage"] == 1150, validated_patches
        print("phase 9 OK: validated envelope rejected 900/1210 at startup "
              "and after an external change")

        # phase 10: 4.85 V is above the 4.80 V hard minimum but inside the
        # configured 0.10 V soft margin -> gradual frequency backoff.
        rail_raw = json.loads(json.dumps(cfg_raw))
        rail_raw["status_dir"] = tempfile.mkdtemp()
        rail_raw["snapshot_dir"] = tempfile.mkdtemp()
        rail_raw["miners"][0]["limits"]["max_frequency"] = 600
        rail_raw["miners"][0]["limits"]["input_margin_v"] = 0.1
        rail_raw["miners"][0]["tuning"]["climb_interval_s"] = 60
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(rail_raw, fh)
            rail_path = fh.name
        try:
            rail_cfg = load_config(rail_path)
        finally:
            os.unlink(rail_path)
        STATE.update({"temp": 50.0, "hashRate": 2000.0, "vary": True,
                      "frequency": 600, "coreVoltage": 1160,
                      "voltage": 4850, "track_patches": True})
        before = len(STATE["patches"])
        rail_tuner = MinerTuner(
            rail_cfg["miners"][0], rail_cfg["global"],
            Alerter(rail_cfg["global"]["status_dir"]))
        running_tuners.append(rail_tuner)
        rail_tuner.start()
        time.sleep(1.4)
        rail_tuner.stop()
        rail_tuner.join(timeout=5)
        assert not rail_tuner.is_alive(), "rail tuner did not stop"
        rail_patches = STATE["patches"][before:]
        rail_freqs = [p["frequency"] for p in rail_patches]
        assert rail_freqs and rail_freqs[0] == 575, rail_freqs
        assert all(f < 600 for f in rail_freqs), rail_freqs
        print(f"phase 10 OK: soft 5V margin backoff {rail_freqs}")

        # phase 11: synthetic J/TH model. The first downward frequency
        # candidate is worse, so the best pair must be restored and measured
        # again. The next downward voltage candidate improves J/TH and meets
        # the optional 9.0 J/TH ceiling, then the evaluation budget stops.
        eff_raw = json.loads(json.dumps(cfg_raw))
        eff_raw["log_level"] = "WARNING"
        eff_raw["status_dir"] = tempfile.mkdtemp()
        eff_raw["snapshot_dir"] = tempfile.mkdtemp()
        eff_raw["miners"][0].update({
            "name": "eff", "mode": "efficiency",
            "start": {"frequency": 600, "coreVoltage": 1160},
            "efficiency": {
                "window_s": 0.4, "min_samples": 3,
                "min_improvement_ratio": 0.02,
                "max_evaluations": 2, "max_j_per_th": 9.0,
            },
        })
        eff_raw["miners"][0]["tuning"].update({
            "sample_interval_s": 0.1, "settle_s": 0.2,
            "climb_interval_s": 60, "hang_identical_reads": 1000,
            "hang_restart_enabled": False,
        })
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(eff_raw, fh)
            eff_path = fh.name
        try:
            eff_cfg = load_config(eff_path)
        finally:
            os.unlink(eff_path)
        STATE.update({"temp": 50.0, "hashRate": 1236.0, "vary": False,
                      "frequency": 600, "coreVoltage": 1160,
                      "voltage": 5020, "track_patches": True,
                      "efficiency_model": True})
        before = len(STATE["patches"])
        eff_tuner = MinerTuner(
            eff_cfg["miners"][0], eff_cfg["global"],
            Alerter(eff_cfg["global"]["status_dir"]))
        running_tuners.append(eff_tuner)
        eff_tuner.start()
        eff_status_path = os.path.join(eff_cfg["global"]["status_dir"],
                                       "eff.json")
        eff_status = {}
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                with open(eff_status_path, encoding="utf-8") as fh:
                    eff_status = json.load(fh)
            except (OSError, ValueError):
                eff_status = {}
            efficiency_status = eff_status.get("efficiency") or {}
            if (efficiency_status.get("state") == "hold"
                    and efficiency_status.get("evaluations") >= 2):
                break
            time.sleep(0.1)
        eff_tuner.stop()
        eff_tuner.join(timeout=5)
        assert not eff_tuner.is_alive(), "efficiency tuner did not stop"
        eff_patches = STATE["patches"][before:]
        assert [(p["frequency"], p["coreVoltage"]) for p in eff_patches] == [
            (575, 1160), (600, 1160), (600, 1140)], eff_patches
        efficiency_status = eff_status.get("efficiency") or {}
        assert efficiency_status.get("hold_reason") == "max_evaluations_reached", eff_status
        assert efficiency_status.get("best_frequency_mhz") == 600, eff_status
        assert efficiency_status.get("best_core_voltage_mv") == 1140, eff_status
        assert efficiency_status.get("ceiling_met") is True, eff_status
        assert abs(efficiency_status["best_j_per_th"] - 8.737864) < 0.001, eff_status
        print("phase 11 OK: J/TH rejection, restore, voltage improvement "
              "and ceiling", [(p["frequency"], p["coreVoltage"])
                              for p in eff_patches])

        def run_watchdog_phase(name, mode, hashrate, expected, domains,
                               domains_enabled):
            raw = json.loads(json.dumps(cfg_raw))
            raw["log_level"] = "WARNING"
            for key in ("status_dir", "snapshot_dir", "curve_dir",
                        "history_dir"):
                raw[key] = tempfile.mkdtemp()
            miner = raw["miners"][0]
            miner.update({
                "name": name, "mode": mode,
                "start": {"frequency": 600, "coreVoltage": 1160},
                "hashrate_watchdog": {
                    "enabled": True, "domains_enabled": domains_enabled,
                    "low_ratio": 0.80, "near_zero_ratio": 0.10,
                    "confirm_checks": 3, "startup_grace_s": 0,
                    "restart_cooldown_s": 60,
                },
            })
            miner["limits"]["max_frequency"] = 600
            miner["tuning"].update({
                "sample_interval_s": 0.1, "settle_s": 0.2,
                "climb_interval_s": 60, "hang_identical_reads": 1000,
                "hang_restart_enabled": False,
            })
            if mode == "efficiency":
                miner.setdefault("efficiency", {}).update({
                    "window_s": 0.3, "min_samples": 3, "max_evaluations": 2,
                })
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".ini", delete=False) as fh:
                dump_ini_config(raw, fh)
                watchdog_path = fh.name
            try:
                watchdog_cfg = load_config(watchdog_path)
            finally:
                os.unlink(watchdog_path)
            STATE.update({
                "temp": 50.0, "hashRate": hashrate, "vary": False,
                "frequency": 600, "coreVoltage": 1160, "voltage": 5020,
                "track_patches": True, "efficiency_model": False,
                "expected_hashrate": expected, "domains": domains,
                "monitor": True, "domain_errors": 0,
                "miningPaused": False, "uptimeSeconds": 1000,
            })
            before_restarts = STATE["restarts"]
            before_patches = len(STATE["patches"])
            watchdog_tuner = MinerTuner(
                watchdog_cfg["miners"][0], watchdog_cfg["global"],
                Alerter(watchdog_cfg["global"]["status_dir"]))
            running_tuners.append(watchdog_tuner)
            watchdog_tuner.start()
            deadline = time.monotonic() + 6
            while (STATE["restarts"] == before_restarts
                   and time.monotonic() < deadline):
                time.sleep(0.05)
            watchdog_tuner.stop()
            watchdog_tuner.join(timeout=5)
            assert not watchdog_tuner.is_alive(), f"{name} tuner did not stop"
            assert STATE["restarts"] == before_restarts + 1, (
                f"{name}: expected exactly one confirmed restart")
            patches = STATE["patches"][before_patches:]
            assert all((patch["frequency"], patch["coreVoltage"])
                       == (600, 1160) for patch in patches), (
                f"{name}: tuning moved despite suspect hashrate: {patches}")
            with open(os.path.join(watchdog_cfg["global"]["status_dir"],
                                   f"{name}.json"), encoding="utf-8") as fh:
                watchdog_status = json.load(fh)
            records = []
            for filename in os.listdir(watchdog_cfg["global"]["history_dir"]):
                if not filename.endswith(".jsonl"):
                    continue
                with open(os.path.join(watchdog_cfg["global"]["history_dir"],
                                       filename), encoding="utf-8") as fh:
                    records.extend(json.loads(line) for line in fh if line.strip())
            assert records, f"{name}: no history records"
            return watchdog_status, records

        # Phase 12: the issue-2004 pattern identifies ASIC 0/domain 1.  The
        # global hashrate is above 80% of expected, so only the domain
        # watchdog can explain the restart.
        domain_status, domain_records = run_watchdog_phase(
            "domains", "hold", 1100, 1224, [288, 0, 313, 289], True)
        assert any(record["hashrate_watchdog"]["silent_domain_checks"] > 0
                   for record in domain_records)
        assert all(record["hashrate_watchdog"]["low_hashrate_checks"] == 0
                   for record in domain_records)
        assert any(record["hashrate_monitor"]
                   and record["hashrate_monitor"][0]["domains"]
                   == [288, 0, 313, 289] for record in domain_records)
        print("phase 12 OK: [288,0,313,289] confirmed domain 1 and "
              "restarted once in hold mode")

        # Phase 13: low hashrate must not be ignored by hold mode.
        hold_status, hold_records = run_watchdog_phase(
            "low-hold", "hold", 700, 1000, [250, 250, 250, 250], False)
        assert any(record["hashrate_watchdog"]["low_hashrate_checks"] > 0
                   for record in hold_records)
        assert hold_status["target"] == {
            "frequency_mhz": 600.0, "core_voltage_mv": 1160.0}
        print("phase 13 OK: low hashrate restarted once in hold mode")

        # Phase 14: the same fault blocks efficiency candidates and resets
        # the search when the confirmed restart is issued.
        efficiency_status, efficiency_records = run_watchdog_phase(
            "low-eff", "efficiency", 700, 1000,
            [250, 250, 250, 250], False)
        assert any(record["hashrate_watchdog"]["low_hashrate_checks"] > 0
                   for record in efficiency_records)
        assert efficiency_status["efficiency"]["evaluations"] == 0
        assert efficiency_status["efficiency"]["best_frequency_mhz"] is None
        print("phase 14 OK: low hashrate blocked efficiency search and "
              "restarted once")

        # ---------------------------------------------------- v1.6.4 policy
        def wait_for(predicate, message, timeout=8):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if predicate():
                    return
                time.sleep(0.05)
            assert predicate(), message

        def start_performance(name, start, model, expected=None,
                              no_apply=False, safe_pair=None, autonomy=None):
            raw = json.loads(json.dumps(cfg_raw))
            raw["log_level"] = "WARNING"
            for key in ("status_dir", "snapshot_dir", "curve_dir",
                        "history_dir"):
                raw[key] = tempfile.mkdtemp()
            miner = raw["miners"][0]
            miner.update({
                "name": name, "mode": "climb", "start": {
                    "frequency": start[0], "coreVoltage": start[1]},
                "performance": {
                    "policy": "windowed", "window_s": 0.3,
                    "min_samples": 4, "min_gain_ratio": 0.0,
                    "require_smoothed": True,
                },
                "corewatch": {"enabled": False},
                "hashrate_watchdog": {
                    "enabled": False, "domains_enabled": False},
                "safe": ({"frequency": safe_pair[0],
                          "coreVoltage": safe_pair[1],
                          "on_exit": False, "on_unreachable": False}
                         if safe_pair is not None else
                         {"on_exit": False, "on_unreachable": False}),
            })
            if autonomy is not None:
                miner["autonomy"] = autonomy
            miner["limits"].update({
                "min_frequency": 400, "max_frequency": 900,
                "min_core_voltage": 1000, "max_core_voltage": 1300,
            })
            miner["tuning"].update({
                "sample_interval_s": 0.1, "settle_s": 0.2,
                "climb_interval_s": 0.2, "hang_identical_reads": 1000,
                "hang_restart_enabled": False, "hang_confirm_readings": 1,
            })
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".ini", delete=False) as fh:
                dump_ini_config(raw, fh)
                path = fh.name
            try:
                config = load_config(path)
            finally:
                os.unlink(path)
            STATE.update({
                "temp": 50.0, "vrTemp": 55, "hashRate": 1600.0,
                "vary": False, "frequency": start[0],
                "coreVoltage": start[1], "voltage": 5020,
                "track_patches": True, "performance_model": model,
                "climb_model": False, "efficiency_model": False,
                "expected_hashrate": expected, "domains": [300, 300, 300, 300],
                "monitor": True, "domain_errors": 0,
                "miningPaused": False, "uptimeSeconds": 1000,
                "sharesAccepted": 100, "sharesRejected": 0,
            })
            before = (len(STATE["patches"]), STATE["restarts"])
            tuner = MinerTuner(
                config["miners"][0], config["global"],
                Alerter(config["global"]["status_dir"], dry_run=no_apply),
                no_apply=no_apply)
            running_tuners.append(tuner)
            tuner.start()
            return tuner, config, before

        def stop_performance(tuner):
            tuner.stop()
            tuner.join(timeout=5)
            assert not tuner.is_alive(), "performance tuner did not stop"

        # Phase 15: a complete higher-average candidate window is accepted.
        # v2.0: the candidate must also pass the conformity verdict
        # (>= 98% of the firmware's expectedHashrate), not only beat the
        # baseline average: 1720/1751 = 98.2%.
        perf, perf_cfg, before = start_performance(
            "perf-accept", (825, 1260),
            {(825, 1260): 1600, (850, 1260): 1720, "default": 1600})
        wait_for(lambda: perf.performance.best_pair == (850.0, 1260.0),
                 "higher-average candidate was not accepted")
        assert not perf.performance.hold
        assert perf.performance.best_average_ghs == 1720.0
        assert perf.performance.conform_pair == (850.0, 1260.0)
        patches = STATE["patches"][before[0]:]
        assert patches and (patches[0]["frequency"],
                        patches[0]["coreVoltage"]) == (850, 1260)
        assert all(p["coreVoltage"] == 1260 for p in patches)
        stop_performance(perf)
        print("phase 15 OK: comparable higher-average window accepted")

        # Phase 16: a lower average restores the best pair, then latches.
        perf, perf_cfg, before = start_performance(
            "perf-restore", (825, 1260),
            {(825, 1260): 1659, (850, 1260): 1634, "default": 1659})
        # Phase 16: v2.2.0 a lower-average/non-conform candidate is a
        # QUIET rejection: restore to the best pair, no hold - and the
        # mrv777 staircase retries the same frequency at +20 mV until
        # the voltage ceiling, then holds the conform point.
        wait_for(lambda: any(
            (p["frequency"], p["coreVoltage"]) == (850, 1280)
            for p in STATE["patches"][before[0]:]),
            "staircase did not retry the rejected frequency at +20 mV")
        wait_for(lambda: any(
            (p["frequency"], p["coreVoltage"]) == (850, 1300)
            for p in STATE["patches"][before[0]:]),
            "staircase did not reach the 1300 mV ceiling")
        patches = STATE["patches"][before[0]:]
        assert [(p["frequency"], p["coreVoltage"]) for p in patches[:2]] == [
            (850, 1260), (825, 1260)], patches
        assert perf.performance.best_pair == (825.0, 1260.0)
        assert perf.performance.best_average_ghs == 1659.0
        assert not perf.performance.hold
        # every PATCH after the first restore is a stair or a restore
        for p in patches[1:]:
            assert (p["frequency"], p["coreVoltage"]) in (
                (825, 1260), (850, 1280), (850, 1300)), patches
        # the last stair's rejection restores the conform pair one more
        # time; wait for that final restore before checking stability
        wait_for(lambda: STATE["patches"][-1]["frequency"] == 825,
                 "final restore after the ceiling stair never landed")
        count = len(STATE["patches"])
        time.sleep(1.5)
        assert len(STATE["patches"]) == count, (
            f"staircase kept probing after the voltage ceiling: "
            f"{STATE['patches'][count:]}")
        stop_performance(perf)
        print("phase 16 OK: quiet rejection + staircase 1260->1280->1300, "
              "conform point held, no hold latch")

        # Phase 17: v2.1.2/v2.2.0 three-zone VR regulation. Orange
        # (82-84 C) freezes ascent without backing off; red (>= 85 C)
        # backs off immediately in a spaced cascade with NO hold latch
        # (fresh baseline at the new pair, resume only back in green).
        perf, perf_cfg, before = start_performance(
            "perf-vr", (825, 1260),
            {(825, 1260): 1690, (850, 1260): 1740, "default": 1690})
        wait_for(lambda: any(p["frequency"] == 850
                             for p in STATE["patches"][before[0]:]),
                 "VR phase never probed 850 MHz")
        probe_count = len(STATE["patches"])
        STATE["vrTemp"] = 83  # orange zone: the point holds
        time.sleep(0.8)
        assert all(p["frequency"] == 850
                   for p in STATE["patches"][probe_count:]), (
            "orange zone must not back off or probe further")
        STATE["vrTemp"] = 86  # red zone: immediate backoff, no latch
        wait_for(lambda: any(
            p["frequency"] == 825 for p in STATE["patches"][before[0]:]),
            "red VR zone did not back off")
        time.sleep(0.6)
        assert not perf.performance.hold, \
            "protective VR backoff must not hold (v2.1.2)"
        assert perf._vr_resume_pending
        assert all(p["coreVoltage"] <= 1260
                   for p in STATE["patches"][before[0]:])
        stop_performance(perf)
        print("phase 17 OK: orange froze, red backed off without latch, "
              "resume pending")

        # Phase 18: Old 900/1190 with rejected shares gets no 1210 support.
        perf, perf_cfg, before = start_performance(
            "perf-old", (900, 1190), {"default": 1684}, expected=1836)
        wait_for(lambda: len(perf.performance.window.samples) >= 1,
                 "Old baseline never sampled")
        # v2.4: reject_confirm_cycles=3 by default, so three consecutive
        # bad intervals are needed before the point is flagged unstable.
        STATE["sharesAccepted"] = 100
        for _ in range(3):
            STATE["sharesRejected"] += 10
            time.sleep(0.25)
        wait_for(lambda: perf.performance.hold,
                 "Old rejected-share point did not latch after 3 bad "
                 "intervals")
        time.sleep(0.3)
        patches = STATE["patches"][before[0]:]
        assert not patches, f"Old unstable point triggered PATCHes: {patches}"
        assert perf.performance.unstable_pair == (900.0, 1190.0)
        stop_performance(perf)
        print("phase 18 OK: Old 900/1190 rejection caused no 1210 mV support")

        # Phase 19: the new policy also sends nothing in --no-apply mode.
        perf, perf_cfg, before = start_performance(
            "perf-no-apply", (825, 1260), {"default": 1600}, no_apply=True)
        wait_for(lambda: perf.performance.hold,
                 "no-apply windowed rehearsal did not finish its scenario")
        assert len(STATE["patches"]) == before[0]
        assert STATE["restarts"] == before[1]
        assert perf.no_apply
        stop_performance(perf)
        print("phase 19 OK: windowed --no-apply sent zero PATCH/restart")

        # Phase 20: v2.1.2 reserves autonomy incidents for true
        # protections; a reference-window collapse (silent cores at the
        # trusted point) returns to the explicit safe pair, waits for
        # continuous valid telemetry, then resumes from a fresh baseline.
        perf, perf_cfg, before = start_performance(
            "perf-autonomy", (825, 1260),
            {(825, 1260): 1690, (850, 1260): 1740, "default": 1690},
            safe_pair=(525, 1150),
            autonomy={"enabled": True, "recovery_s": 0.6,
                      "max_incidents": 3, "incident_window_s": 3600,
                      "retry_s": 0.2})
        wait_for(lambda: any(p["frequency"] == 850
                             for p in STATE["patches"][before[0]:]),
                 "autonomy phase never probed 850 MHz")
        # the trusted point itself collapses (68% of expected, no
        # rejects): a true protection, unlike a quiet probe rejection
        STATE["performance_model"] = {"default": 1200}
        wait_for(lambda: perf.autonomy.state == "recovery"
                 and (perf.freq, perf.volt) == (525.0, 1150.0),
                 "reference collapse did not return to the safe pair")
        # Keep the resumed baseline fixed so this phase tests recovery only.
        perf.tuning["climb_interval_s"] = 3600
        safe_patches = [p for p in STATE["patches"][before[0]:]
                        if (p["frequency"], p["coreVoltage"]) == (525, 1150)]
        assert safe_patches, "safe pair was never applied during recovery"
        # healthy telemetry again at the safe pair: 525 MHz ~ 1081 GH/s
        STATE["performance_model"] = {(525, 1150): 1080, "default": 1600}
        wait_for(lambda: perf.autonomy.state == "normal"
                 and not perf.performance.hold,
                 "stable safe pair did not resume automatically", timeout=8)
        assert perf.performance.best_pair is None, (
            "resume retained the old incident baseline")
        patch_count = len(STATE["patches"])
        time.sleep(0.4)
        assert len(STATE["patches"]) == patch_count, (
            "resumed baseline unexpectedly started another probe")
        stop_performance(perf)
        print("phase 20 OK: safe-pair recovery resumed after stable telemetry")

        # Phase 21: v2.3 anticipative fan management. Startup alignment
        # (autofan on, temptarget = zone - 1, starting floor), two
        # edge-triggered boosts (1.5 x measured fanspeed, capped < 90),
        # VR-zone decay with the VR rule taking priority, then return to
        # the starting floor once the ASIC cools back down.
        raw21 = json.loads(json.dumps(cfg_raw))
        for key in ("status_dir", "snapshot_dir", "curve_dir",
                    "history_dir"):
            raw21[key] = tempfile.mkdtemp()
        m21 = raw21["miners"][0]
        m21.update({
            "name": "fan", "mode": "climb",
            "start": {"frequency": 600, "coreVoltage": 1150},
            "corewatch": {"enabled": False},
            "hashrate_watchdog": {"enabled": False,
                                  "domains_enabled": False},
            # huge verdict window: no frequency probe interferes with the
            # fan PATCH stream in this phase
            "performance": {"window_s": 3600, "min_samples": 40},
            # v2.4 fan_min_dwell_s (300 s default) would block the decay
            # and the return below; this phase tests the v2.3 mechanics,
            # the dwell itself is covered by the unit tests (test_v240).
            "regulation": {"fan_enabled": True, "fan_min_dwell_s": 0},
        })
        m21["tuning"].update({"sample_interval_s": 0.1,
                              "hang_identical_reads": 100000,
                              "hang_restart_enabled": False})
        with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                         delete=False) as fh:
            dump_ini_config(raw21, fh)
            path21 = fh.name
        fan_cfg = load_config(path21)
        os.unlink(path21)
        STATE.update({"temp": 50.0, "vrTemp": 55.0, "fanspeed": 20.0,
                      "minFanSpeed": 20, "temptarget": 60,
                      "autofanspeed": 1, "track_patches": False})
        before_fan = len(STATE["patches"])
        fan_tuner = MinerTuner(fan_cfg["miners"][0], fan_cfg["global"],
                               Alerter(fan_cfg["global"]["status_dir"]))
        running_tuners.append(fan_tuner)
        fan_tuner.start()
        # startup alignment: one PATCH with the three firmware fields
        wait_for(lambda: any(
            "minFanSpeed" in p and p.get("temptarget") == 59
            and p.get("autofanspeed") == 1
            for p in STATE["patches"][before_fan:]),
            "startup fan config PATCH (autofan/temptarget 59/floor 20) "
            "missing")
        # boost 1: first ASIC reading >= 54 with the fan at 20 -> floor 30
        STATE["temp"] = 55.0
        wait_for(lambda: any(p.get("minFanSpeed") == 30
                             for p in STATE["patches"][before_fan:]),
                 "first fan boost (1.5 x 20 = 30) missing")
        time.sleep(0.5)
        fan_only = [p for p in STATE["patches"][before_fan:]
                    if "minFanSpeed" in p and "frequency" not in p]
        assert all(p["minFanSpeed"] in (20, 30) for p in fan_only), fan_only
        # boost 2: first ASIC reading >= 57 with the fan now at 30 -> 45
        STATE["fanspeed"] = 30.0
        STATE["temp"] = 58.0
        wait_for(lambda: any(p.get("minFanSpeed") == 45
                             for p in STATE["patches"][before_fan:]),
                 "second fan boost (1.5 x 30 = 45) missing")
        n45 = len([p for p in STATE["patches"] if p.get("minFanSpeed") == 45])
        time.sleep(0.6)
        assert len([p for p in STATE["patches"]
                    if p.get("minFanSpeed") == 45]) == n45, (
            "the boost formula composed across cycles "
            f"{[p for p in STATE['patches'] if 'minFanSpeed' in p]}")
        # VR zone: the VR rule primes, the floor decays 30 % per cycle
        # while the real fan speed stays under it, then stops decaying
        STATE["vrTemp"] = 81.0
        STATE["fanspeed"] = 40.0
        wait_for(lambda: any(
            31 <= p.get("minFanSpeed", 0) <= 32
            for p in STATE["patches"][before_fan:]),
            "VR-zone decay (45 x 0.7) missing")
        time.sleep(0.6)
        decayed = [p["minFanSpeed"] for p in STATE["patches"]
                   if "minFanSpeed" in p]
        assert all(v in (20, 30, 45, 31, 32) for v in decayed), decayed
        # return: two consecutive ASIC readings back under 54 reset the
        # floor to the starting value (the LAST fan PATCH, not the
        # startup one)
        STATE["temp"] = 50.0
        STATE["vrTemp"] = 55.0
        wait_for(lambda: [p for p in STATE["patches"]
                          if "minFanSpeed" in p][-1]["minFanSpeed"] == 20,
                 "floor never returned to 20 after the ASIC cooled down")
        fan_tuner.stop()
        fan_tuner.join(timeout=5)
        assert not fan_tuner.is_alive(), "fan tuner did not stop"
        print("phase 21 OK: startup alignment + 2 bounded boosts + "
              "VR-zone decay + return to the starting floor")

        # Phase 22: v2.4 reject watchdog smoothing (reject_confirm_cycles=3
        # by default). Two consecutive bad intervals must NOT flag the
        # point, the third one must, an interval overlapping an API outage
        # is ignored (neither counted nor resetting), a clean interval
        # resets the counter, and the count is visible in the status JSON.
        perf, perf_cfg, before = start_performance(
            "perf-reject", (825, 1260), {"default": 1600})
        wait_for(lambda: len(perf.performance.window.samples) >= 2,
                 "reject phase never sampled")
        # interval 1: 10 rejected of 100 new shares (10 % >> 1.5 %)
        STATE["sharesAccepted"] += 90
        STATE["sharesRejected"] += 10
        wait_for(lambda: perf._reject_confirm_count == 1,
                 "first bad interval was not counted")
        assert not perf._rejects_unstable
        # interval 2: still bad, but below the 3-cycle threshold
        STATE["sharesAccepted"] += 90
        STATE["sharesRejected"] += 10
        wait_for(lambda: perf._reject_confirm_count == 2,
                 "second bad interval was not counted")
        time.sleep(0.35)
        assert not perf._rejects_unstable, (
            "two bad intervals flagged the point (threshold is 3)")
        # an interval overlapping an API outage is ignored: neither counted
        # nor resetting
        perf._reject_outage_pending = True
        STATE["sharesAccepted"] += 90
        STATE["sharesRejected"] += 10
        time.sleep(0.35)
        assert perf._reject_confirm_count == 2, (
            "outage-overlapping interval changed the confirmation count")
        assert not perf._rejects_unstable
        # interval 3: the threshold is reached, the point is flagged
        STATE["sharesAccepted"] += 90
        STATE["sharesRejected"] += 10
        wait_for(lambda: perf._reject_confirm_count >= 3
                 and perf._rejects_unstable,
                 "third consecutive bad interval did not flag the point")
        # the status file is rewritten slightly after the in-memory count
        # flips (observed flake: memory said 3, file still said 2), so wait
        # for the file to catch up instead of reading it immediately
        def _reject_file_count():
            with open(os.path.join(perf_cfg["global"]["status_dir"],
                                   "perf-reject.json"), encoding="utf-8") as fh:
                return (json.load(fh).get("reject_confirm") or {}).get("count")
        wait_for(lambda: (_reject_file_count() or 0) >= 3,
                 "status file did not reflect the reject confirmation count")
        with open(os.path.join(perf_cfg["global"]["status_dir"],
                               "perf-reject.json"), encoding="utf-8") as fh:
            reject_status = json.load(fh)
        assert reject_status["reject_confirm"]["cycles_required"] == 3
        assert reject_status["reject_confirm"]["count"] >= 3, reject_status
        # a clean interval resets the counter and the flag
        STATE["sharesAccepted"] += 100
        STATE["sharesRejected"] += 1
        wait_for(lambda: perf._reject_confirm_count == 0,
                 "clean interval did not reset the confirmation counter")
        time.sleep(0.2)
        assert not perf._rejects_unstable
        stop_performance(perf)
        print("phase 22 OK: reject_confirm_cycles=3, outage interval "
              "ignored, count in status, clean interval resets")
    finally:
        for item in running_tuners:
            item.stop()
            item.join(timeout=5)
        srv.shutdown()
    print("E2E SIMULATION PASSED")


if __name__ == "__main__":
    main()
