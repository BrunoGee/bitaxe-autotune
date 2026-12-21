"""Per-miner tuning thread.

Three modes:
  climb   - raise frequency while the hashrate scales, bump voltage when it
            does not, back off on any safety limit.
  thermal - regulate the frequency around a target chip temperature
            (climb when cooler than target - hysteresis, back off when
            hotter than target + hysteresis). Adapts by itself to ambient
            temperature (seasons, night/day).
  hold    - keep fixed settings, watchdogs only.

In every mode the watchdogs stay active: chip/VR temperature ceilings,
power cap, 5V input rail, frozen hashrate (restart), and silent-core
detection via the WebSocket log stream (auto frequency backoff, then alert).
"""

import json
import logging
import os
import threading
import time
from collections import deque

from .api import AxeOSClient
from .corewatcher import CoreWatcher
from .logstream import LogStream

logger = logging.getLogger(__name__)


def pick_hashrate(info):
    """Best available hashrate estimate (GH/s)."""
    for key in ("hashRate1m", "hashRate", "hashRate10m"):
        value = info.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
    return None


class MinerTuner(threading.Thread):
    def __init__(self, miner_cfg, global_cfg, alerter):
        super().__init__(name=f"tuner-{miner_cfg['name']}", daemon=True)
        self.cfg = miner_cfg
        self.global_cfg = global_cfg
        self.alerter = alerter
        self.api = AxeOSClient(miner_cfg["ip"],
                               password=miner_cfg.get("password"))
        self.limits = miner_cfg["limits"]
        self.tuning = miner_cfg["tuning"]
        self.thermal = miner_cfg["thermal"]
        self.cw_cfg = miner_cfg["corewatch"]

        self.watcher = None
        self.stream = None
        if self.cw_cfg.get("enabled", True):
            self.watcher = CoreWatcher(
                num_cores=int(self.cw_cfg["num_cores"]),
                window_s=float(self.cw_cfg["window_s"]),
                min_results=int(self.cw_cfg["min_results"]),
                min_silent_run=int(self.cw_cfg["min_silent_run"]))

        # NOTE: named _halt, not _stop: threading.Thread already defines
        # an internal _stop() and overriding it breaks join().
        self._halt = threading.Event()
        self._state = "init"
        self.freq = float(miner_cfg["start"]["frequency"])
        self.volt = float(miner_cfg["start"]["coreVoltage"])
        self._api_failures = 0
        self._hashrate_hist = deque(maxlen=int(self.tuning["hang_identical_reads"]))
        self._ever_positive_hashrate = False
        self._last_climb = 0.0
        self._backoffs = 0
        self._ceiling_backoffs = 0
        self._clean_cycles = 0
        self._base_volt = float(miner_cfg["start"]["coreVoltage"])
        self._last_status = {}

    # ------------------------------------------------------------- helpers

    def stop(self):
        self._halt.set()
        if self.stream:
            self.stream.stop()

    def _snapshot_path(self):
        snap_dir = self.global_cfg.get("snapshot_dir", "snapshots")
        return os.path.join(snap_dir, f"{self.cfg['name']}.json")

    def _save_snapshot(self):
        try:
            os.makedirs(self.global_cfg.get("snapshot_dir", "snapshots"),
                        exist_ok=True)
            with open(self._snapshot_path(), "w", encoding="utf-8") as fh:
                json.dump({"frequency": self.freq, "coreVoltage": self.volt,
                           "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")},
                          fh, indent=2)
        except OSError as err:
            logger.warning("cannot save snapshot: %s", err)

    def _restore_snapshot(self):
        try:
            with open(self._snapshot_path(), encoding="utf-8") as fh:
                snap = json.load(fh)
            self.freq = float(snap["frequency"])
            self.volt = float(snap["coreVoltage"])
            return True
        except (OSError, ValueError, KeyError):
            return False

    def _apply(self, reason):
        """Apply current freq/volt targets (live, no reboot)."""
        self.freq = min(max(self.freq, self.limits["min_frequency"]),
                        self.limits["max_frequency"])
        self.volt = min(max(self.volt, self.limits["min_core_voltage"]),
                        self.limits["max_core_voltage"])
        if self.api.patch_settings(self.volt, self.freq):
            self._save_snapshot()
            self._last_climb = time.monotonic()
            logger.info("%s: %.0f MHz / %.0f mV (%s)",
                        self.cfg["name"], self.freq, self.volt, reason)
            return True
        return False

    def _backoff_freq(self, reason):
        step = float(self.cw_cfg.get("backoff_freq_step",
                                     self.tuning["freq_step"]))
        self.freq = max(self.limits["min_frequency"], self.freq - step)
        return self._apply(reason)

    # ------------------------------------------------------------- checks

    def _check_safety(self, info):
        """Hard safety ceilings. Returns True if a corrective action ran."""
        temp = info.get("temp") or 0
        vr_temp = info.get("vrTemp") or 0
        power = info.get("power") or 0
        voltage_in = (info.get("voltage") or 0) / 1000.0  # mV -> V

        if voltage_in and (voltage_in < self.limits["min_input_v"] or
                           voltage_in > self.limits["max_input_v"]):
            self.alerter.alert(self.cfg["name"], "input_voltage",
                               f"5V rail out of range: {voltage_in:.2f} V",
                               level="WARN")

        if temp >= self.limits["max_temp"]:
            self._backoff_freq(f"chip {temp}°C >= {self.limits['max_temp']}°C")
            self.alerter.alert(self.cfg["name"], "overtemp",
                               f"chip {temp}°C, backing off frequency",
                               level="WARN")
            return True
        if vr_temp >= self.limits["max_vr_temp"]:
            self._backoff_freq(f"VR {vr_temp}°C >= {self.limits['max_vr_temp']}°C")
            self.alerter.alert(self.cfg["name"], "vr_overtemp",
                               f"VR {vr_temp}°C, backing off frequency",
                               level="WARN")
            return True
        if power >= self.limits["max_power_w"]:
            self._backoff_freq(f"{power} W >= {self.limits['max_power_w']} W")
            self.alerter.alert(self.cfg["name"], "overpower",
                               f"{power} W, backing off frequency", level="WARN")
            return True
        return False

    def _check_hang(self, info):
        # raw value including 0: a miner whose API still answers but whose
        # hashrate is stuck at 0 GH/s is hung too (pick_hashrate ignores 0,
        # so handle the zero case explicitly here)
        raw = None
        for key in ("hashRate1m", "hashRate", "hashRate10m"):
            value = info.get(key)
            if isinstance(value, (int, float)) and value >= 0:
                raw = float(value)
                break
        if raw is None:
            return False
        if raw > 0:
            self._ever_positive_hashrate = True
        self._hashrate_hist.append(round(raw, 2))
        hist = list(self._hashrate_hist)
        # a frozen 0 is only conclusive if this miner was seen hashing
        # before (otherwise a booting miner would be restarted in a loop)
        frozen_zero = hist[0] == 0 and self._ever_positive_hashrate
        if (len(hist) == int(self.tuning["hang_identical_reads"])
                and len(set(hist)) == 1 and (hist[0] > 0 or frozen_zero)
                and self.tuning.get("hang_restart_enabled", True)):
            self._hashrate_hist.clear()
            # require seeing hashrate > 0 again before another zero-hang
            # can fire (avoids a restart loop while the miner reboots)
            self._ever_positive_hashrate = False
            self.alerter.alert(self.cfg["name"], "hang",
                               f"hashrate frozen at {hist[0]} GH/s, "
                               f"restarting miner", level="WARN")
            self.api.restart()
            return True
        return False

    def _check_thermal(self, info):
        """Thermal mode: back off when hotter than target + hysteresis.

        Climbing back up is handled by _climb (only below target -
        hysteresis), so the frequency settles around the target.
        """
        if self.cfg["mode"] != "thermal":
            return False
        temp = info.get("temp") or 0
        if not temp:
            return False
        if temp >= self.thermal["target_temp"] + self.thermal["hysteresis_c"]:
            if (time.monotonic() - self._last_climb
                    < float(self.tuning.get("settle_s", 90))):
                return False
            self._backoff_freq(
                f"thermal: {temp}°C above target "
                f"{self.thermal['target_temp']}°C")
            return True
        return False

    def _check_cores(self):
        if not self.watcher:
            return False
        health = self.watcher.health()
        if health.degraded:
            if self._backoffs < int(self.cw_cfg["max_backoffs"]):
                self._backoffs += 1
                # revert any speculative voltage bump: dead cores are not
                # an undervolt problem, and pushing voltage higher while
                # cores are dying is counterproductive
                self.volt = self._base_volt
                self._ceiling_backoffs = 0
                self._backoff_freq(
                    f"silent cores: {health.reason}")
                self.watcher.reset()
                self.alerter.alert(
                    self.cfg["name"], "silent_cores",
                    f"{health.reason} -> frequency backoff "
                    f"({self._backoffs}/{self.cw_cfg['max_backoffs']})",
                    data={"silent_cores": health.silent_cores[:80]},
                    level="WARN")
            else:
                self.alerter.alert(
                    self.cfg["name"], "silent_cores_persist",
                    f"{health.reason} after "
                    f"{self.cw_cfg['max_backoffs']} backoffs, holding at "
                    f"{self.freq:.0f} MHz. Manual check needed.",
                    data={"silent_cores": health.silent_cores[:80]})
            return True
        if getattr(health, "recovered", False):
            self._backoffs = 0
            self._ceiling_backoffs = 0
            self._clean_cycles = 0
            self.alerter.alert(self.cfg["name"], "cores_recovered",
                               f"all cores active again ({health.reason})",
                               level="INFO")
        elif health.ok and health.total_results >= int(
                self.cw_cfg["min_results"]):
            # conclusive, fully clean window: rebuild the backoff budget
            # (a reset() right after a backoff clears the watcher's
            # degraded flag, so the recovered path above cannot fire)
            self._clean_cycles += 1
            if self._clean_cycles >= 2 and (self._backoffs or
                                            self._ceiling_backoffs):
                logger.info("%s: core window clean, backoff budget reset",
                            self.cfg["name"])
                self._backoffs = 0
                self._ceiling_backoffs = 0
                self._clean_cycles = 0
        else:
            self._clean_cycles = 0
        return False

    def _climb(self, info):
        if self.cfg["mode"] == "hold":
            return
        hashrate = pick_hashrate(info)
        if hashrate is None:
            return
        expected = self.freq * float(self.tuning["gh_per_mhz"])
        if hashrate < expected * float(self.tuning["stability_ratio"]):
            # Not scaling with frequency: undervolted for this clock.
            # Wait at least settle_s between adjustments so the miner
            # has time to stabilise (and the core watcher to gather data)
            # before judging again.
            if (time.monotonic() - self._last_climb
                    < float(self.tuning.get("settle_s", 90))):
                return
            if self.volt < self.limits["max_core_voltage"]:
                self.volt += int(self.tuning["volt_step"])
                self._apply(f"support: {hashrate:.0f} GH/s < "
                            f"{expected:.0f} expected")
            else:
                # at the voltage ceiling and still not scaling: the
                # frequency is too high for this chip. Back off, but
                # stop descending (and alert) after too many attempts.
                self._ceiling_backoffs += 1
                if self._ceiling_backoffs > int(self.tuning.get(
                        "max_ceiling_backoffs", 3)):
                    self.alerter.alert(
                        self.cfg["name"], "unstable_floor",
                        f"not scaling at {self.freq:.0f} MHz even at "
                        f"voltage ceiling, holding (manual check "
                        f"advised)",
                        data={"hashrate_ghs": hashrate})
                    return
                self._backoff_freq(f"unstable at voltage ceiling "
                                   f"({hashrate:.0f} GH/s)")
            return
        self._ceiling_backoffs = 0
        if self.cfg["mode"] == "thermal":
            # only climb when clearly cooler than the target band
            temp = info.get("temp") or 0
            if not temp or temp > (self.thermal["target_temp"]
                                   - self.thermal["hysteresis_c"]):
                return
        if (time.monotonic() - self._last_climb
                >= float(self.tuning["climb_interval_s"])
                and self.freq < self.limits["max_frequency"]):
            self.freq += int(self.tuning["freq_step"])
            self._apply(f"stable at {hashrate:.0f} GH/s, climbing")

    # ------------------------------------------------------------- status

    def _write_status(self, info, health=None):
        payload = {
            "miner": self.cfg["name"],
            "ip": self.cfg["ip"],
            "mode": self.cfg["mode"],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "state": self._state,
            "target": {"frequency_mhz": self.freq,
                       "core_voltage_mv": self.volt},
            "measured": {
                "hashrate_ghs": pick_hashrate(info),
                "chip_temp_c": info.get("temp"),
                "vr_temp_c": info.get("vrTemp"),
                "power_w": info.get("power"),
                "input_v": (info.get("voltage") or 0) / 1000.0,
                "best_session_diff": info.get("bestDiff"),
                "accepted_shares": info.get("sharesAccepted"),
                "rejected_shares": info.get("sharesRejected"),
            },
            "corewatch": (None if health is None else {
                "ok": health.ok,
                "total_results": health.total_results,
                "active_cores": health.active_cores,
                "largest_silent_run": health.largest_silent_run,
                "reason": health.reason,
            }),
            "backoffs": self._backoffs,
            "log_stream_connected": bool(
                self.stream and self.stream.connected_at),
        }
        self._last_status = payload
        self.alerter.update_status(self.cfg["name"], payload)

    # ------------------------------------------------------------- main loop

    def run(self):
        logger.info("%s: tuner starting (%s mode)",
                    self.cfg["name"], self.cfg["mode"])

        if self.watcher:
            self.stream = LogStream(
                self.cfg["ip"], password=self.cfg.get("password"),
                on_result=lambda asic, core, sub: self.watcher.add(core),
                name=f"log-{self.cfg['name']}")
            self.stream.start()

        if self.global_cfg.get("restore_on_start") and self._restore_snapshot():
            # baseline voltage follows the restored value, not the config
            self._base_volt = self.volt
            self._apply("restored snapshot")
        else:
            # adopt the miner's current settings as baseline (do not fight
            # manual changes), unless they are out of bounds
            info = self.api.get_info()
            if info and isinstance(info.get("frequency"), (int, float)) \
                    and info.get("frequency") > 0:
                self.freq = float(info["frequency"])
                self.volt = float(info.get("coreVoltage") or self.volt)
            # baseline voltage: speculative "support" bumps are reverted to
            # this value whenever a core-related backoff fires
            self._base_volt = self.volt
        if self.cfg["mode"] == "hold":
            self.freq = float(self.cfg["start"]["frequency"])
            self.volt = float(self.cfg["start"]["coreVoltage"])
            self._base_volt = self.volt
            self._apply("hold mode baseline")

        sample_s = float(self.tuning.get("sample_interval_s", 15))
        self._state = "running"
        while not self._halt.is_set():
            info = self.api.get_info()
            if info is None:
                self._api_failures += 1
                # every 10 consecutive failures (the alerter throttles the
                # repetition, so this stays quiet but keeps reminding)
                if self._api_failures % 10 == 0:
                    self.alerter.alert(self.cfg["name"], "unreachable",
                                       f"API unreachable ({self._api_failures} "
                                       "consecutive failures)")
            else:
                self._api_failures = 0
                acted = self._check_hang(info)
                if not acted:
                    acted = self._check_safety(info)
                if not acted:
                    acted = self._check_thermal(info)
                if not acted:
                    acted = self._check_cores()
                if not acted:
                    self._climb(info)
                health = self.watcher.health() if self.watcher else None
                self._write_status(info, health)
            self._halt.wait(sample_s)

        self._state = "stopped"
        logger.info("%s: tuner stopped", self.cfg["name"])
