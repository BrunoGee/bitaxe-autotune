"""Per-miner tuning thread.

Four modes:
  climb      - raise frequency while the hashrate scales, bump voltage when
               it does not, back off on any safety limit.
  thermal    - regulate frequency around a target chip temperature.
  hold       - keep fixed settings, watchdogs only.
  efficiency - minimise measured J/TH with reversible frequency/voltage steps
               and an optional J/TH ceiling.

In every mode the watchdogs stay active: chip/VR temperature ceilings,
power cap, 5V input rail, frozen hashrate (restart), and silent-core
detection via the WebSocket log stream (auto frequency backoff, then alert).
An optional per-miner ``validated`` envelope bounds every target and rejects
external out-of-envelope settings without hardcoding a particular Bitaxe.
"""

import json
import logging
import math
import os
import threading
import time
from collections import deque

from .api import AxeOSClient
from .corewatcher import CoreWatcher, cores_for_model
from .efficiency import EfficiencyController, j_per_th
from .envelope import pair_violation
from .logstream import LogStream

logger = logging.getLogger(__name__)


def pick_hashrate(info):
    """Best available hashrate estimate (GH/s)."""
    for key in ("hashRate1m", "hashRate", "hashRate10m"):
        value = info.get(key)
        if _finite_number(value) and value > 0:
            return float(value)
    return None


def _finite_number(value):
    """Return whether *value* is a finite, non-boolean API number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


class MinerTuner(threading.Thread):
    def __init__(self, miner_cfg, global_cfg, alerter, no_apply=False):
        super().__init__(name=f"tuner-{miner_cfg['name']}", daemon=True)
        self.cfg = miner_cfg
        self.global_cfg = global_cfg
        self.alerter = alerter
        # --no-apply: rehearse only. Decisions are computed and logged, but
        # nothing is sent to the miner (no PATCH, no restart, no snapshot)
        self.no_apply = bool(no_apply)
        api_cfg = global_cfg.get("api", {})
        self.api = AxeOSClient(miner_cfg["ip"],
                               password=miner_cfg.get("password"),
                               timeout=float(api_cfg.get("timeout_s", 10)),
                               retries=int(api_cfg.get("retries", 3)),
                               retry_sleep=float(
                                   api_cfg.get("retry_sleep_s", 2.0)))
        self.limits = miner_cfg["limits"]
        self.validated = miner_cfg.get("validated")
        self.tuning = miner_cfg["tuning"]
        self.thermal = miner_cfg["thermal"]
        self.efficiency_cfg = miner_cfg["efficiency"]
        self.cw_cfg = miner_cfg["corewatch"]
        self.efficiency = None
        # (attempted pair, previous pair) after a failed efficiency PATCH.
        # It prevents a lost/uncertain PATCH from being mistaken for an
        # external adjustment on the next telemetry read.
        self._efficiency_failed_apply = None
        if self.cfg["mode"] == "efficiency":
            self.efficiency = EfficiencyController(
                min_frequency=self._limit("min_frequency"),
                max_frequency=self._limit("max_frequency"),
                min_core_voltage=self._limit("min_core_voltage"),
                max_core_voltage=self._limit("max_core_voltage"),
                freq_step=self.tuning["freq_step"],
                volt_step=self.tuning["volt_step"],
                gh_per_mhz=self.tuning["gh_per_mhz"],
                stability_ratio=self.tuning["stability_ratio"],
                settle_s=self.tuning.get("settle_s", 90),
                window_s=self.efficiency_cfg["window_s"],
                min_samples=self.efficiency_cfg["min_samples"],
                min_improvement_ratio=self.efficiency_cfg[
                    "min_improvement_ratio"],
                max_evaluations=self.efficiency_cfg["max_evaluations"],
                max_j_per_th=self.efficiency_cfg["max_j_per_th"])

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
        self._unreachable_since = None
        self._safe_mode_active = False
        self._last_safe_attempt = None
        self._hashrate_hist = deque(maxlen=int(self.tuning["hang_identical_reads"]))
        self._ever_positive_hashrate = False
        self._last_climb = 0.0
        self._backoffs = 0
        self._ceiling_backoffs = 0
        self._clean_cycles = 0
        self._base_volt = float(miner_cfg["start"]["coreVoltage"])
        self._cores_autodetected = False
        self._last_status = {}
        # A soft margin blocks climbing and efficiency candidates, but must
        # not hide the other watchdogs while waiting for the next backoff.
        self._margin_hold = False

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
            # atomic write: a kill mid-write must not leave a corrupt file
            tmp = self._snapshot_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"frequency": self.freq, "coreVoltage": self.volt,
                           "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")},
                          fh, indent=2)
            os.replace(tmp, self._snapshot_path())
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

    def _limit(self, key):
        """Return the validated bound when configured, else the hard bound."""
        if self.validated and key in self.validated:
            return self.validated[key]
        return self.limits[key]

    def _efficiency_bounds(self):
        return {key: self._limit(key) for key in (
            "min_frequency", "max_frequency",
            "min_core_voltage", "max_core_voltage")}

    def _reset_efficiency(self):
        """Reset search state and any uncertain efficiency PATCH marker."""
        self._efficiency_failed_apply = None
        if self.efficiency is not None:
            self.efficiency.reset()

    def _apply(self, reason, from_efficiency=False):
        """Apply current freq/volt targets (live, no reboot)."""
        if self.efficiency is not None and not from_efficiency:
            # Safety actions, safe presets and legacy tuning invalidate the
            # current efficiency baseline and all of its measurement windows.
            self._reset_efficiency()
        self.freq = min(max(self.freq, self._limit("min_frequency")),
                        self._limit("max_frequency"))
        self.volt = min(max(self.volt, self._limit("min_core_voltage")),
                        self._limit("max_core_voltage"))
        if self.no_apply:
            # rehearsal: track the simulated trajectory in memory so the
            # decision logic stays realistic, but touch nothing on the miner
            self._last_climb = time.monotonic()
            logger.info("%s: [no-apply] would set %.0f MHz / %.0f mV (%s)",
                        self.cfg["name"], self.freq, self.volt, reason)
            return True
        if self.api.patch_settings(self.volt, self.freq):
            self._save_snapshot()
            self._last_climb = time.monotonic()
            logger.info("%s: %.0f MHz / %.0f mV (%s)",
                        self.cfg["name"], self.freq, self.volt, reason)
            return True
        return False

    def _apply_safe(self, reason, level="WARN"):
        """Apply the explicitly configured per-miner safe preset.

        This is best-effort: if the API is down, the PATCH can fail too.  A
        failed attempt restores the previous in-memory target so a later
        recovery does not mistake an unapplied safe value for the real one.
        """
        safe = self.cfg.get("safe", {})
        freq = safe.get("frequency")
        volt = safe.get("coreVoltage")
        if freq is None or volt is None:
            return False
        freq, volt = float(freq), float(volt)
        if (self._safe_mode_active and self.freq == freq
                and self.volt == volt):
            return True
        previous = (self.freq, self.volt)
        self._safe_mode_active = False
        self.freq, self.volt = freq, volt
        if self._apply(reason):
            self._safe_mode_active = True
            # If tuning resumes from this preset, core backoffs must revert
            # to its voltage, not to the pre-outage overclocked baseline.
            self._base_volt = volt
            message = (f"{reason}: would apply {freq:.0f} MHz / "
                       f"{volt:.0f} mV" if self.no_apply else
                       f"{reason}: {freq:.0f} MHz / {volt:.0f} mV applied")
            self.alerter.alert(
                self.cfg["name"], "safe_mode", message, level=level)
            return True
        self.freq, self.volt = previous
        self.alerter.alert(
            self.cfg["name"], "safe_mode_failed",
            f"{reason}: could not apply {freq:.0f} MHz / {volt:.0f} mV",
            level="ERROR")
        return False

    def _validated_fallback(self, violation):
        """Leave an out-of-envelope pair for the explicit safe preset.

        This is deliberately not latched in ``_safe_mode_active``: if an
        external tool applies another bad pair, the next sample must be able
        to correct it again.  The normal climb dwell still applies after a
        successful PATCH.
        """
        reason = f"outside validated envelope: {violation}"
        self._safe_mode_active = False
        applied = self._apply_safe(reason, level="WARN")
        self._safe_mode_active = False
        if self.no_apply:
            outcome = "safe preset would be applied"
        else:
            outcome = ("safe preset applied" if applied else
                       "safe preset failed")
        self.alerter.alert(
            self.cfg["name"], "validated_range",
            f"{reason}; {outcome}",
            level="WARN" if applied else "ERROR")
        return applied

    def _check_validated(self, info):
        """Reject an actual pair outside the optional validated envelope."""
        if not self.validated:
            return False
        frequency = info.get("frequency")
        voltage = info.get("coreVoltage")
        if frequency is None and voltage is None:
            return False  # no pair to evaluate yet (for example at boot)
        if not _finite_number(frequency) or not _finite_number(voltage):
            self.alerter.alert(
                self.cfg["name"], "sensor_fault",
                f"invalid frequency/coreVoltage reading: {frequency!r}/"
                f"{voltage!r}; tuning frozen until the pair reads again",
                level="WARN")
            return True
        violation = pair_violation(float(frequency), float(voltage),
                                   self.validated)
        if not violation:
            return False
        self._validated_fallback(violation)
        # Even a failed PATCH must inhibit tuning while the actual pair is
        # known to be outside the validated envelope.
        return True

    def _sync_validated_pair(self, info):
        """Adopt an external in-envelope pair after the apply dwell.

        A mismatch just after our PATCH can be the miner catching up, so it
        is ignored during ``settle_s``.  After that dwell, the actual pair
        becomes the baseline instead of being overwritten by a stale internal
        target.  Out-of-envelope pairs are rejected earlier by
        ``_check_validated``; rehearsal mode keeps its simulated trajectory.
        """
        if not self.validated or self.no_apply:
            return
        frequency = info.get("frequency")
        voltage = info.get("coreVoltage")
        if not _finite_number(frequency) or not _finite_number(voltage):
            return
        pair = (float(frequency), float(voltage))
        if pair == (self.freq, self.volt):
            return
        now = time.monotonic()
        if (now - self._last_climb
                < float(self.tuning.get("settle_s", 90))):
            return
        self.freq, self.volt = pair
        self._base_volt = self.volt
        self._last_climb = now
        if self.efficiency is not None:
            self._reset_efficiency()
        logger.info("%s: adopted external settings inside validated "
                    "envelope: %.0f MHz / %.0f mV",
                    self.cfg["name"], self.freq, self.volt)

    def _sync_efficiency_pair(self, info):
        """Adopt a valid external pair; block invalid/out-of-bounds ones.

        Returns True when efficiency tuning must pause for this cycle.  Safety
        watchdogs still run.  A mismatch just after our PATCH is ignored during
        ``settle_s`` because the firmware may still be catching up.
        """
        if (self.cfg["mode"] != "efficiency" or self.no_apply
                or self.efficiency is None):
            return False
        frequency = info.get("frequency")
        voltage = info.get("coreVoltage")
        if (not _finite_number(frequency) or not _finite_number(voltage)
                or frequency <= 0 or voltage <= 0):
            self._reset_efficiency()
            self.alerter.alert(
                self.cfg["name"], "sensor_fault",
                f"invalid frequency/coreVoltage reading: {frequency!r}/"
                f"{voltage!r}; efficiency tuning paused", level="WARN")
            return True
        pair = (float(frequency), float(voltage))
        now = time.monotonic()
        if (pair != (self.freq, self.volt)
                and now - self._last_climb
                < float(self.tuning.get("settle_s", 90))):
            return False
        violation = pair_violation(pair[0], pair[1],
                                   self._efficiency_bounds())
        if violation:
            self._reset_efficiency()
            self.alerter.alert(
                self.cfg["name"], "efficiency_range",
                f"actual pair outside efficiency bounds: {violation}; "
                "optimization paused", data={
                    "frequency_mhz": pair[0], "core_voltage_mv": pair[1]},
                level="WARN")
            return True
        failed = self._efficiency_failed_apply
        if failed is not None:
            attempted, previous = failed
            if pair == (self.freq, self.volt):
                # Telemetry confirms the intended restored/best pair.
                self._efficiency_failed_apply = None
            elif pair == attempted or pair == previous:
                # The miner still reports a pair involved in the failed
                # PATCH. Do not reinterpret it as a new external baseline.
                return True
            else:
                # A third pair is a genuine external adjustment.
                self._efficiency_failed_apply = None
        if pair == (self.freq, self.volt):
            return False
        self.freq, self.volt = pair
        self._base_volt = self.volt
        self._last_climb = now
        self._reset_efficiency()
        logger.info("%s: adopted external settings for efficiency mode: "
                    "%.0f MHz / %.0f mV",
                    self.cfg["name"], self.freq, self.volt)
        return False

    def _maybe_apply_safe_unreachable(self):
        """Best-effort safe preset after a sustained API outage.

        The first attempt happens after `unreachable_after_s`; a failed
        attempt is retried after the same delay.  A successful attempt is
        not repeated during the same outage.
        """
        safe = self.cfg.get("safe", {})
        if (not safe.get("on_unreachable") or self._unreachable_since is None
                or self._safe_mode_active):
            return
        now = time.monotonic()
        delay = float(safe.get("unreachable_after_s", 300))
        elapsed = now - self._unreachable_since
        if elapsed < delay:
            return
        if (self._last_safe_attempt is not None
                and now - self._last_safe_attempt < delay):
            return
        self._last_safe_attempt = now
        self._apply_safe(f"API unreachable for {elapsed:.0f}s")

    def _restart(self):
        """Restart the miner (hang watchdog), unless rehearsing."""
        if self.efficiency is not None:
            self._reset_efficiency()
        if self.no_apply:
            logger.info("%s: [no-apply] would restart miner",
                        self.cfg["name"])
            return True
        return self.api.restart()

    def _maybe_autodetect_cores(self, info):
        """Derive corewatch.num_cores from the reported ASIC model when the
        user did not set it explicitly: a wrong core count would silently
        skew silent-core detection."""
        if not self.watcher or not self.cw_cfg.get("num_cores_auto") \
                or self._cores_autodetected:
            return
        self._cores_autodetected = True
        model = info.get("asicModel")
        detected = cores_for_model(model)
        if detected is None:
            logger.warning("%s: unknown asicModel %r, keeping num_cores=%d "
                           "from config (set corewatch.num_cores explicitly "
                           "if it is wrong)", self.cfg["name"], model,
                           self.watcher.num_cores)
        elif detected != self.watcher.num_cores:
            logger.info("%s: asicModel=%s -> %d cores (config said %d)",
                        self.cfg["name"], model, detected,
                        self.watcher.num_cores)
            self.watcher.num_cores = detected
            self.watcher.reset()

    def _backoff_freq(self, reason):
        step = float(self.cw_cfg.get("backoff_freq_step",
                                     self.tuning["freq_step"]))
        self.freq = max(self._limit("min_frequency"), self.freq - step)
        return self._apply(reason)

    # ------------------------------------------------------------- checks

    def _margin_backoff(self, code, message, reason):
        """Back off in a soft margin, at most once per settle_s.

        The margin hold blocks climbing and efficiency candidates. During
        the dwell this method returns False so hang, thermal and silent-core
        watchdogs still run.
        """
        self._margin_hold = True
        if self.efficiency is not None:
            # Do not combine samples from before and after a thermal/rail/
            # power margin, even when the actual backoff is still dwelling.
            self._reset_efficiency()
        if (time.monotonic() - self._last_climb
                >= float(self.tuning.get("settle_s", 90))):
            self._backoff_freq(reason)
            self.alerter.alert(self.cfg["name"], code, message, level="WARN")
            return True
        return False

    def _check_safety(self, info):
        """Apply hard ceilings first, then configurable soft margins."""
        self._margin_hold = False
        temp = info.get("temp")
        vr_temp = info.get("vrTemp")
        power = info.get("power")
        # fail-safe: never tune blind. An invalid chip-temp reading freezes
        # tuning for this cycle (no climb, no backoff) and raises a throttled
        # alert, instead of letting the frequency rise with no thermal
        # protection (a missing sensor used to read as 0 °C = "all fine")
        if not _finite_number(temp) or temp <= 0:
            self.alerter.alert(self.cfg["name"], "sensor_fault",
                               f"invalid chip temperature reading: {temp!r}; "
                               "tuning frozen until the sensor reads again",
                               level="WARN")
            return True
        # VR temp / power / input voltage are secondary: alert but keep
        # running.  Their related watchdogs are inactive while invalid.
        voltage_raw = info.get("voltage")
        missing = [k for k, v in (("vrTemp", vr_temp), ("power", power),
                                  ("voltage", voltage_raw))
                   if not _finite_number(v)]
        if missing:
            self.alerter.alert(self.cfg["name"], "sensor_fault",
                               f"invalid reading(s): {', '.join(missing)}; "
                               "related watchdog(s) inactive", level="WARN")
        temp = float(temp)
        vr_temp = float(vr_temp) if _finite_number(vr_temp) else 0.0
        power = float(power) if _finite_number(power) else 0.0
        voltage_in = (float(voltage_raw) / 1000.0  # mV -> V
                      if _finite_number(voltage_raw) else 0.0)

        if voltage_in and (voltage_in < self.limits["min_input_v"] or
                           voltage_in > self.limits["max_input_v"]):
            self._backoff_freq(
                f"5V rail {voltage_in:.3f} V outside "
                f"{self.limits['min_input_v']:g}-{self.limits['max_input_v']:g} V")
            self.alerter.alert(self.cfg["name"], "input_voltage",
                               f"5V rail out of range: {voltage_in:.3f} V, "
                               "backing off frequency",
                               level="WARN")
            return True

        # Hard ceilings remain immediate and take priority over every soft
        # margin, regardless of the settle dwell.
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

        # Soft margins back off gradually, at most once per settle_s.  During
        # the dwell, _margin_hold prevents climbing while the other watchdogs
        # remain active.
        input_margin = float(self.limits.get("input_margin_v", 0))
        if (input_margin > 0 and voltage_in and
                voltage_in < self.limits["min_input_v"] + input_margin):
            return self._margin_backoff(
                "input_voltage_margin",
                f"5V rail {voltage_in:.3f} V within {input_margin:g} V of "
                f"the {self.limits['min_input_v']:g} V minimum",
                f"soft input-voltage margin at {voltage_in:.3f} V")
        temp_margin = float(self.limits.get("temp_margin_c", 0))
        if (temp_margin > 0 and
                temp >= self.limits["max_temp"] - temp_margin):
            return self._margin_backoff(
                "overtemp_margin",
                f"chip {temp}°C within {temp_margin:g}°C of "
                f"{self.limits['max_temp']}°C ceiling",
                f"soft thermal margin at {temp}°C")
        vr_margin = float(self.limits.get("vr_temp_margin_c", 0))
        if (vr_margin > 0 and
                vr_temp >= self.limits["max_vr_temp"] - vr_margin):
            return self._margin_backoff(
                "vr_overtemp_margin",
                f"VR {vr_temp}°C within {vr_margin:g}°C of "
                f"{self.limits['max_vr_temp']}°C ceiling",
                f"soft VR thermal margin at {vr_temp}°C")
        power_margin = float(self.limits.get("power_margin_w", 0))
        if (power_margin > 0 and
                power >= self.limits["max_power_w"] - power_margin):
            return self._margin_backoff(
                "overpower_margin",
                f"{power} W within {power_margin:g} W of "
                f"{self.limits['max_power_w']} W ceiling",
                f"soft power margin at {power} W")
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
            self._restart()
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
        if self.cfg["mode"] == "hold" or self._margin_hold:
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
            if self.volt < self._limit("max_core_voltage"):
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
                and self.freq < self._limit("max_frequency")):
            self.freq += int(self.tuning["freq_step"])
            self._apply(f"stable at {hashrate:.0f} GH/s, climbing")

    def _efficiency(self, info):
        """Run one efficiency controller step after all watchdogs passed."""
        if self._margin_hold or self.efficiency is None:
            return
        now = time.monotonic()
        decision = self.efficiency.update(
            now, now - self._last_climb, (self.freq, self.volt),
            info.get("power"), pick_hashrate(info))
        if decision.message and not decision.apply:
            logger.info("%s: %s", self.cfg["name"], decision.message)
        for event in decision.events:
            self.alerter.alert(self.cfg["name"], event.code, event.message,
                               data=event.data, level=event.level)
        if decision.apply is None:
            return
        pair = decision.apply
        previous_pair = (self.freq, self.volt)
        best = self.efficiency.best_pair
        if best is not None:
            # Silent-core backoff must revert to the best confirmed voltage,
            # not to a speculative candidate voltage.
            self._base_volt = float(best[1])
        self.freq, self.volt = float(pair[0]), float(pair[1])
        if self._apply(decision.reason, from_efficiency=True):
            self._efficiency_failed_apply = None
            return
        self._efficiency_failed_apply = (pair, previous_pair)
        if best is not None:
            self.freq, self.volt = float(best[0]), float(best[1])
        # A failed PATCH gets the same dwell as a successful one, avoiding a
        # tight retry loop against an unresponsive miner.
        self._last_climb = time.monotonic()
        self.efficiency.on_apply_failed()
        self.alerter.alert(
            self.cfg["name"], "efficiency_apply_failed",
            f"could not apply {pair[0]} MHz / {pair[1]} mV; "
            f"{decision.reason}",
            data={"frequency_mhz": pair[0], "core_voltage_mv": pair[1]},
            level="ERROR")

    # ------------------------------------------------------------- status

    def _write_status(self, info, health=None):
        try:
            measured_jth = j_per_th(info.get("power"), pick_hashrate(info))
        except ValueError:
            measured_jth = None
        raw_input_voltage = info.get("voltage")
        input_voltage = (float(raw_input_voltage) / 1000.0
                         if _finite_number(raw_input_voltage) else 0.0)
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
                "j_per_th": measured_jth,
                "input_v": input_voltage,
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
            "no_apply": self.no_apply,
            "safe_mode": self._safe_mode_active,
            "safe_configured": bool(
                self.cfg.get("safe", {}).get("frequency") is not None
                and self.cfg.get("safe", {}).get("coreVoltage") is not None),
            "validated_configured": bool(self.validated),
            "validated_range": self.validated,
            "efficiency": (None if self.efficiency is None
                           else self.efficiency.status()),
            "log_stream_connected": bool(
                self.stream and self.stream.connected_at),
        }
        self._last_status = payload
        self.alerter.update_status(self.cfg["name"], payload)

    # ------------------------------------------------------------- main loop

    def _initialize_base(self, info):
        """Choose the startup baseline without adopting an unsafe pair."""
        # An actual pair outside the validated envelope always wins over
        # adoption, snapshot restoration and hold-mode startup.
        if self._check_validated(info):
            return
        restored = False
        if self.global_cfg.get("restore_on_start"):
            restored = self._restore_snapshot()
            if restored:
                violation = pair_violation(self.freq, self.volt,
                                           self.validated)
                if violation:
                    self._validated_fallback(f"snapshot {violation}")
                    return
                # baseline voltage follows the restored value, not the config
                self._base_volt = self.volt
                self._apply("restored snapshot")
        if not restored:
            # Without a validated envelope this preserves the legacy behaviour:
            # adopt the miner's current settings instead of fighting them.
            if info and _finite_number(info.get("frequency")) \
                    and info.get("frequency") > 0:
                self.freq = float(info["frequency"])
                voltage = info.get("coreVoltage")
                if _finite_number(voltage) and voltage > 0:
                    self.volt = float(voltage)
            # baseline voltage: speculative "support" bumps are reverted to
            # this value whenever a core-related backoff fires
            self._base_volt = self.volt
        if self.cfg["mode"] == "hold":
            self.freq = float(self.cfg["start"]["frequency"])
            self.volt = float(self.cfg["start"]["coreVoltage"])
            self._base_volt = self.volt
            self._apply("hold mode baseline")
        if self.cfg["mode"] == "efficiency":
            # Legacy startup adopts the miner's actual pair.  Efficiency mode
            # must instead begin inside its effective (validated or hard)
            # bounds, otherwise the first "baseline" could be an unsafe or
            # unmeasurable out-of-range pair.
            bounds = self._efficiency_bounds()
            frequency = min(max(self.freq, bounds["min_frequency"]),
                            bounds["max_frequency"])
            voltage = min(max(self.volt, bounds["min_core_voltage"]),
                          bounds["max_core_voltage"])
            if (frequency, voltage) != (self.freq, self.volt):
                self.freq, self.volt = float(frequency), float(voltage)
                self._base_volt = self.volt
                self._apply("efficiency startup clamped to configured bounds")

    def _run(self):
        logger.info("%s: tuner starting (%s mode%s)",
                    self.cfg["name"], self.cfg["mode"],
                    ", NO-APPLY: decisions logged, nothing sent"
                    if self.no_apply else "")

        if self.watcher:
            self.stream = LogStream(
                self.cfg["ip"], password=self.cfg.get("password"),
                on_result=lambda asic, core, sub: self.watcher.add(core),
                name=f"log-{self.cfg['name']}")
            self.stream.start()

        startup_info = self.api.get_info() or {}
        self._initialize_base(startup_info)

        sample_s = float(self.tuning.get("sample_interval_s", 15))
        self._state = "running"
        while not self._halt.is_set():
            info = self.api.get_info()
            if info is None:
                self._api_failures += 1
                now = time.monotonic()
                if self.efficiency is not None:
                    # Never average samples across an API outage.
                    self._reset_efficiency()
                if self._unreachable_since is None:
                    self._unreachable_since = now
                # every 10 consecutive failures (the alerter throttles the
                # repetition, so this stays quiet but keeps reminding)
                if self._api_failures % 10 == 0:
                    self.alerter.alert(self.cfg["name"], "unreachable",
                                       f"API unreachable ({self._api_failures} "
                                       "consecutive failures)")
                self._maybe_apply_safe_unreachable()
                # do not leave a stale "running" status behind during an
                # outage: publish the down state so --status shows it
                self._state = "unreachable"
                self._write_status({}, None)
            else:
                was_safe = self._safe_mode_active
                if self._unreachable_since is not None:
                    logger.info("%s: API reachable again", self.cfg["name"])
                    if self.efficiency is not None:
                        # Require a fresh post-outage settle and measurement
                        # window before considering another candidate.
                        self._last_climb = time.monotonic()
                        self._reset_efficiency()
                self._unreachable_since = None
                self._last_safe_attempt = None
                self._safe_mode_active = False
                if was_safe:
                    logger.info("%s: tuning resumes from the safe preset",
                                self.cfg["name"])
                self._state = "running"
                self._api_failures = 0
                self._maybe_autodetect_cores(info)
                # Reject external/out-of-envelope settings before any tuning.
                # Safety still wins over a hang restart.
                acted = self._check_validated(info)
                efficiency_blocked = False
                if not acted:
                    if self.cfg["mode"] == "efficiency":
                        # Efficiency has its own external-pair synchronizer:
                        # running the legacy synchronizer first could erase
                        # the uncertain-PATCH marker after the settle dwell.
                        efficiency_blocked = self._sync_efficiency_pair(info)
                    else:
                        self._sync_validated_pair(info)
                if not acted:
                    acted = self._check_safety(info)
                if not acted:
                    acted = self._check_hang(info)
                if not acted:
                    acted = self._check_thermal(info)
                if not acted:
                    acted = self._check_cores()
                if not acted and not efficiency_blocked:
                    if self.cfg["mode"] == "efficiency":
                        self._efficiency(info)
                    else:
                        self._climb(info)
                elif acted and self.efficiency is not None:
                    # Any watchdog action, including a sensor freeze or a
                    # failed backoff/restart, invalidates the current search.
                    # An efficiency_blocked pause has already been handled by
                    # _sync_efficiency_pair and must retain its PATCH marker.
                    self._reset_efficiency()
                health = self.watcher.health() if self.watcher else None
                self._write_status(info, health)
            self._halt.wait(sample_s)

    def run(self):
        """Run the tuner and make a clean exit as safe as possible.

        A process kill or a whole-host crash cannot execute this wrapper;
        the firmware's independent overheat protection remains the last
        resort in that case.
        """
        try:
            self._run()
        finally:
            self._state = "stopped"
            try:
                if self.cfg.get("safe", {}).get("on_exit"):
                    self._apply_safe("tuner stopped", level="INFO")
            except Exception as err:  # keep the original thread error visible
                logger.exception("%s: safe preset raised an exception",
                                 self.cfg["name"])
                self.alerter.alert(self.cfg["name"], "safe_mode_failed",
                                   f"safe preset error: {err}", level="ERROR")
            try:
                self._write_status({}, None)
            except Exception:
                logger.exception("%s: could not publish stopped status",
                                 self.cfg["name"])
            logger.info("%s: tuner stopped", self.cfg["name"])
