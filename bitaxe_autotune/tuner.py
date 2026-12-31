"""Per-miner tuning thread.

Four modes:
  climb      - default windowed policy compares complete smoothed-hashrate
               windows by mean GH/s and restores the best measured pair after
               a worse candidate. v1.7.0 autonomy can recover through an
               explicit safe pair; otherwise protective events keep the
               v1.6.4 manual latch. The pre-1.6.4 "legacy" policy was removed in 2.0.1.
  thermal    - regulate frequency around a target chip temperature.
  hold       - keep fixed settings, watchdogs only.
  efficiency - minimise measured J/TH with reversible frequency/voltage steps
               and an optional J/TH ceiling.

In every mode the watchdogs stay active: chip/VR temperature ceilings,
power cap, 5V input rail, frozen/low hashrate, silent hash domains and
silent-core detection via the WebSocket log stream. Low-hashrate/domain
restarts use boot/cooldown suppression fed by every successful restart; the
hang/CoreWatcher policies keep their own timing. Daily JSONL history
uses an explicit secret-free whitelist. An optional per-miner ``validated``
envelope bounds every target and rejects
external out-of-envelope settings without hardcoding a particular Bitaxe.
"""

import json
import logging
import math
import os
import re
import subprocess
import threading
import time
from collections import deque
from enum import Enum

from .alerts import _mask_webhook_url
from .api import AxeOSClient, normalize_frequency_mhz
from .autonomy import AutonomyController
from .corewatcher import CoreWatcher, cores_for_model
from .efficiency import EfficiencyController, j_per_th
from .envelope import pair_violation
from .history import HistoryWriter
from .logstream import LogStream
from .performance import HashrateController, pick_hashrate_sample
from .vcurve import VoltageCurve, find_curve_by_mac
from .watchdogs import HashrateWatchdog

logger = logging.getLogger(__name__)

# A `time.monotonic()` timestamp that is always in the past. Never 0.0:
# monotonic() counts from boot, so on a freshly booted host an initial 0.0
# looks like "just happened" and delays the first climb (climb_interval_s)
# or a silent-core restart (core_restart_cooldown_s) for no reason.
# Kept finite so it stays valid JSON if it ever reaches a status payload.
_NEVER = -1e9


class BackoffResult(Enum):
    """Distinct protective-backoff outcomes with legacy boolean behavior."""

    APPLIED = "applied"
    WAITING = "waiting"
    REFUSED = "refused"
    FAILED = "failed"

    def __bool__(self):
        # Existing watchdogs only consume a backoff when it really landed.
        return self is BackoffResult.APPLIED


def pick_hashrate(info):
    """Best available hashrate estimate (GH/s).

    ESP-Miner's /api/system/info exposes smoothed values as `hashRate_1m`
    and `hashRate_10m` (with an underscore). The instantaneous `hashRate`
    is very noisy and is only used as a last resort: reading it by default
    caused false instability detections and endless frequency backoffs.
    """
    for key in ("hashRate_1m", "hashRate1m",
                "hashRate_10m", "hashRate10m", "hashRate"):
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


def _valid_reported_pair(info):
    """Return a positive finite (frequency, voltage) pair, or None."""
    if not isinstance(info, dict):
        return None
    frequency = info.get("frequency")
    voltage = info.get("coreVoltage")
    if (not _finite_number(frequency) or float(frequency) <= 0
            or not _finite_number(voltage) or float(voltage) <= 0):
        return None
    return float(frequency), float(voltage)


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
        # v2.4: endpoint paths come from the config, not from the code, so
        # the daemon is not tied to one miner firmware's route layout.
        self.api = AxeOSClient(miner_cfg["ip"],
                               password=miner_cfg.get("password"),
                               timeout=float(api_cfg.get("timeout_s", 10)),
                               retries=int(api_cfg.get("retries", 3)),
                               retry_sleep=float(
                                   api_cfg.get("retry_sleep_s", 2.0)),
                               info_path=str(api_cfg.get(
                                   "info_path", "/api/system/info")),
                               settings_path=str(api_cfg.get(
                                   "settings_path", "/api/system")),
                               restart_path=str(api_cfg.get(
                                   "restart_path", "/api/system/restart")))
        self.limits = miner_cfg["limits"]
        self.validated = miner_cfg.get("validated")
        self.tuning = miner_cfg["tuning"]
        self.thermal = miner_cfg["thermal"]
        self.efficiency_cfg = miner_cfg["efficiency"]
        self.cw_cfg = miner_cfg["corewatch"]
        self.hashrate_watchdog = HashrateWatchdog(
            miner_cfg.get("hashrate_watchdog"))
        self.history = HistoryWriter(global_cfg, miner_cfg["name"])
        self.efficiency = None
        self.performance_cfg = miner_cfg.get("performance", {})
        self.regulation = miner_cfg.get("regulation") or {}
        # 2.0.1: legacy policy removed; windowed is always used. A config
        # file still containing policy="legacy" is ignored by config.py and
        # forced to windowed with a warning.
        self.performance = HashrateController(
            window_s=float(self.performance_cfg.get("window_s", 300)),
            min_samples=int(self.performance_cfg.get("min_samples", 5)),
            min_gain_ratio=float(
                self.performance_cfg.get("min_gain_ratio", 0.0)),
            sample_interval_s=float(
                self.tuning.get("sample_interval_s", 15)),
            require_smoothed=bool(
                self.performance_cfg.get("require_smoothed", True)),
            conform_min_ratio=float(
                self.regulation.get("conform_min_ratio", 0.98)),
            collapse_ratio=float(
                self.regulation.get("collapse_ratio", 0.85)),
            refine_tolerance=float(
                self.regulation.get("refine_tolerance", 0.01)),
            probe_retry_s=float(
                self.regulation.get("probe_retry_s", 1800)),
            probe_reject_cooldown_s=(
                None if self.regulation.get("probe_reject_cooldown_s") is None
                else float(self.regulation["probe_reject_cooldown_s"])),
            alert_repeat_s=float(
                self.regulation.get("performance_alert_repeat_s", 3600)),
            alert_worsen_pts=float(
                self.regulation.get("performance_alert_worsen_pts", 3.0)))
        self.autonomy = AutonomyController(miner_cfg.get("autonomy", {}))
        if self.performance is not None:
            self.performance.automatic_recovery = self.autonomy.enabled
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
        # v2.4.5 (issue #2): startup baseline is initialized only from the
        # first valid frequency/voltage reading, never from an offline {}.
        self._base_initialized = False
        self._api_failures = 0
        self._unreachable_since = None
        self._safe_mode_active = False
        self._last_safe_attempt = None
        self._hashrate_hist = deque(maxlen=int(self.tuning["hang_identical_reads"]))
        self._ever_positive_hashrate = False
        self._last_climb = _NEVER
        self._backoffs = 0
        self._ceiling_backoffs = 0
        self._clean_cycles = 0
        self._last_core_restart = _NEVER
        self._last_shares = None
        self._rejects_unstable = False
        # Learned voltage curve: records confirmed-stable (freq, volt)
        # pairs and reuses them for climb jumps, backoff drops and
        # divergence corrections. The start pair is known-good (the
        # wizard captured a working miner), so seed the curve with it.
        self.curve = None
        self._curve_dir = None
        self._curve_identity_bound = False
        if self.tuning.get("curve_enabled", True):
            try:
                curve_dir = global_cfg.get("curve_dir", "curves")
                self._curve_dir = curve_dir
                os.makedirs(curve_dir, exist_ok=True)
                self.curve = VoltageCurve(
                    os.path.join(curve_dir, f"{self.cfg['name']}.json"),
                    name=self.cfg["name"])
                self.curve.confirm(self.cfg["start"]["frequency"],
                                   self.cfg["start"]["coreVoltage"])
            except OSError as err:
                # an unwritable curve dir must never prevent the daemon
                # from starting: the curve is an optimization, not a
                # safety mechanism
                logger.warning("%s: voltage curve disabled (%s)",
                               self.cfg["name"], err)
                self.curve = None
        self._base_volt = float(miner_cfg["start"]["coreVoltage"])
        self._cores_autodetected = False
        self._last_status = {}
        # A soft margin blocks climbing and efficiency candidates, but must
        # not hide the other watchdogs while waiting for the next backoff.
        self._margin_hold = False
        # v2.0 three-zone VR regulation around regulation.vr_freeze:
        #   green  : VR < vr_freeze         exploration and refinement allowed
        #   orange : vr_freeze <= VR < max  ascent frozen, the point holds
        #   red    : VR >= limits.max_vr_temp  immediate backoff, cascade
        # After a red episode, climbing only resumes once VR has stayed in
        # the green zone for resume_stability_s without interruption, and
        # then from a fresh baseline. Repeated backoffs from the same pair
        # trigger a long anti-oscillation cooldown at the lower step.
        self._vr_zone = "green"
        self._vr_freeze_hold = False
        self._vr_stable_since = None
        self._vr_resume_pending = False
        self._vr_backoff_log = deque()
        # v2.1.2: ASIC freeze zone state (>= asic_zone_high).
        self._asic_zone = "ok"
        self._vr_cooldown_until = _NEVER
        # v2.0 background refinement (affinage): one candidate at a time.
        self._last_refine = _NEVER
        # v2.1.2: protective backoff cascade steps are spaced by settle_s.
        self._last_hard_backoff = _NEVER
        # v2.4.5 (issue #2): actual pair lowered below the effective floor
        # by our own confirmed protective backoff, not by an external tool.
        self._own_below_floor_pair = None
        # C02: an accepted recovery PATCH still needs telemetry confirmation.
        # Once the dwell expires, alert once and do not send blind retries.
        self._efficiency_recovery_unconfirmed = False
        # v1.6.2: measure the real gain of each frequency probe. The best
        # stable pair is retained so an unproductive step can be reverted
        # instead of being "rescued" with more voltage.
        self._climb_probe = None
        self._best_climb_pair = None
        self._best_climb_hashrate = None
        self._climb_hold = False
        self._climb_hold_reason = ""
        # A successful protective restart restores the configured start pair
        # on the first API read, then holds tuning until fresh healthy samples.
        self._restart_restore_pending = False
        self._post_restart_hold = False
        self._post_restart_restored_at = None
        self._post_restart_healthy = 0
        self._post_restart_target = None
        # v1.7.0 autonomous recovery: only a configured, per-miner safe pair
        # can be applied. No frequency/voltage is invented by this controller.
        self._autonomy_was_holding = False
        self._autonomy_unstable_since = None
        # v2.3 anticipative fan management. The firmware autofan keeps
        # defending the ASIC on its own; the tuner only raises the
        # minFanSpeed floor so the fan leads the climb instead of
        # trailing it, and hands control back once the VR zone holds.
        self._fan_active = bool(self.regulation.get("fan_enabled", True))
        self._fan_floor = float(self.regulation.get("fan_floor_pct", 20))
        self._fan_boosts_done = 0
        self._fan_boost_armed_low = False
        self._fan_boost_armed_high = False
        self._fan_below_reads = 0
        self._fan_pending = None      # staged floor awaiting a PATCH
        # v2.4.3 (issue #1): snapshot of the pre-change fan state, used to
        # roll back a floor whose PATCH failed so the boost is not consumed.
        self._fan_undo = None
        self._fan_startup_done = False
        # v2.4: floor dwell timer for fan_min_dwell_s (blocks decreases only)
        self._fan_floor_since = _NEVER
        # v2.4 rail-limited memory (RAM only): freq -> {"ts":, "chute":}.
        # Reset on daemon restart (in-memory) and on miner restart (detected
        # by a drop in uptimeSeconds in the run loop).
        self._rail_limited = {}
        self._prev_input_v = None
        self._rail_window_min = None   # min input_v of the current window
        self._last_uptime = None
        # v2.4 reject-confirmation state (reject_confirm_cycles)
        self._reject_confirm_count = 0
        self._reject_outage_pending = False
        # v2.4.4 (review R1-13): the refinement SELECTED this cycle; its
        # dwell (_last_refine) starts only once the PATCH is confirmed.
        self._refine_selected = None
        # v2.4.4 (review R2-3): consecutive AxeOS pair mismatches before
        # the automatic tuning is HELD.
        self._pair_mismatch_streak = 0
        self._pair_mismatch_hold = False
        # v2.4.4 (review R1-5): last pair the miner REPORTED; a protective
        # backoff without a current reading falls back to it.
        self._last_reported_pair = None
        # v2.4.4 (review R1-16): retry time of the startup fan alignment.
        self._fan_startup_retry_at = None
        # v2.4.4 (review R1-2/R2-2): a restart request is pending until
        # the uptime drop CONFIRMS the reboot (design B).
        self._restart_requested_at = None

    # ------------------------------------------------------------- helpers

    def stop(self):
        self._halt.set()
        if self.stream:
            self.stream.stop()

    def _snapshot_path(self):
        snap_dir = self.global_cfg.get("snapshot_dir", "snapshots")
        return os.path.join(snap_dir, f"{self.cfg['name']}.json")

    def _save_snapshot(self):
        # v2.4.4 (review R2-6): per-thread tmp name and mode 0600. Two
        # tuners with colliding names (or a restore racing a save) used
        # to corrupt the snapshot through the shared "<path>.tmp", and
        # the file was world-readable.
        path = self._snapshot_path()
        tmp = f"{path}.tmp.{threading.get_ident()}"
        try:
            os.makedirs(self.global_cfg.get("snapshot_dir", "snapshots"),
                        exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"frequency": self.freq,
                               "coreVoltage": self.volt,
                               "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")},
                              fh, indent=2)
                os.chmod(tmp, 0o600)
                # atomic publish: a kill mid-write cannot corrupt the file
                os.replace(tmp, path)
            except OSError:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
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
        self._efficiency_recovery_unconfirmed = False
        if self.efficiency is not None:
            self.efficiency.reset()

    def _reset_climb_tracking(self):
        """Forget probes/best pair and release the no-progress climb hold."""
        self._climb_probe = None
        self._best_climb_pair = None
        self._best_climb_hashrate = None
        self._climb_hold = False
        self._climb_hold_reason = ""

    def _autonomy_safe_pair(self):
        safe = self.cfg.get("safe", {})
        frequency = safe.get("frequency")
        voltage = safe.get("coreVoltage")
        if frequency is not None and voltage is not None:
            return float(frequency), float(voltage)
        # v2.1: no static safe pair configured -> derive it from the
        # learned curve so the fallback always follows the tested settings:
        # the lowest confirmed frequency with its voltage.
        if self.curve is not None and self.curve.points:
            freq = min(self.curve.points)
            return float(freq), float(self.curve.points[freq]["volt"])
        return None

    @staticmethod
    def _autonomy_actual_pair(info):
        frequency = info.get("frequency")
        voltage = info.get("coreVoltage")
        if not _finite_number(frequency) or not _finite_number(voltage):
            return None
        return float(frequency), float(voltage)

    @staticmethod
    def _autonomy_pair_matches(actual, expected):
        return (actual is not None and expected is not None
                and abs(actual[0] - expected[0]) <= 0.5
                and abs(actual[1] - expected[1]) <= 0.5)

    def _autonomy_apply_safe(self, now):
        """Apply only the explicitly validated pair; never invent a setting."""
        safe = self._autonomy_safe_pair()
        if safe is None:
            return False
        previous = (self.freq, self.volt)
        previous_base_volt = self._base_volt
        self.freq, self.volt = safe
        self._base_volt = safe[1]
        self._reset_climb_tracking()
        self._performance_reset()
        reason = (f"autonomous recovery: return to validated safe pair "
                  f"{safe[0]:.0f} MHz / {safe[1]:.0f} mV")
        if self._apply(reason):
            self.autonomy.mark_safe_applied(now)
            self.alerter.alert(self.cfg["name"], "autonomy_safe", reason,
                               level="WARN")
            return True
        # v2.4.4 (review R1-10): a failed PATCH restores the baseline
        # voltage too: the miner still runs the old pair, so a later core
        # backoff must revert to the voltage that is actually running.
        self.freq, self.volt = previous
        self._base_volt = previous_base_volt
        self.autonomy.mark_safe_attempt(now)
        self.alerter.alert(
            self.cfg["name"], "autonomy_safe_failed",
            f"could not apply the validated safe pair {safe[0]:.0f} MHz / "
            f"{safe[1]:.0f} mV", level="ERROR")
        return False

    def _autonomy_stable(self, info, acted):
        """Continuous recovery evidence, all required on every sample."""
        if acted or self._rejects_unstable:
            return False
        if not self._autonomy_pair_matches(
                self._autonomy_actual_pair(info), self._autonomy_safe_pair()):
            return False
        if any(not _finite_number(info.get(key))
               for key in ("temp", "vrTemp", "power", "voltage")):
            return False
        hashrate, _source = pick_hashrate_sample(
            info, require_smoothed=self.performance.require_smoothed)
        return hashrate is not None and hashrate > 0

    def _network_diagnostic(self):
        """One-shot network diagnostic at the intervention point (v2.3).

        Ping the miner and try a single API read. When the miner answers,
        the WiFi quality (wifiRSSI / wifiStatus), latency and uptime join
        the intervention alert and the logs, so a network root cause is
        obvious immediately: the 24/12 cave incident looked like a dead
        hash domain while the miner was simply sitting at -78 dBm. When
        the miner stays silent, the alert says how many consecutive API
        failures were seen. Read-only and deliberately NOT part of the
        15 s loop; filtered fields only, never the full JSON.
        """
        parts = []
        try:
            proc = subprocess.run(
                ["ping", "-n", "-c", "4", "-W", "2", str(self.cfg["ip"])],
                capture_output=True, text=True, timeout=15)
            out = proc.stdout + proc.stderr
            loss = re.search(r"(\d+(?:[.,]\d+)?)\s*%", out)
            avg = re.search(r"=\s*[\d.]+/([\d.]+)/", out)
            if loss:
                latency = f", avg {avg.group(1)} ms" if avg else ""
                parts.append(f"ping {loss.group(1)}% loss{latency}")
            else:
                parts.append("ping failed (no answer)")
        except FileNotFoundError:
            pass  # no ping binary on this host: skip, say nothing
        except (OSError, subprocess.SubprocessError) as err:
            parts.append(f"ping failed ({err})")
        try:
            info = self.api.get_info()
        except Exception:  # noqa: BLE001 - a diagnostic must never raise
            info = None
        if info:
            rssi = info.get("wifiRSSI")
            if _finite_number(rssi):
                parts.append(f"WiFi {rssi} dBm ({info.get('wifiStatus')})")
            uptime = info.get("uptimeSeconds")
            if _finite_number(uptime):
                parts.append(f"uptime {int(uptime)} s")
        else:
            outage = ""
            if self._unreachable_since is not None:
                seconds = int(time.monotonic() - self._unreachable_since)
                outage = f", outage ~{seconds} s"
            parts.append(f"API not answering "
                         f"({self._api_failures} consecutive failures"
                         f"{outage})")
        return "network diagnostic: " + ", ".join(parts)

    def _autonomy_intervene(self, reason):
        self.autonomy.require_intervention(reason)
        if self.performance.hold:
            self.performance.hold_reason = f"intervention required: {reason}"
            self._performance_invalidate(reason)
        else:
            self.performance.protect(f"intervention required: {reason}")
            self.performance.hold_reason = f"intervention required: {reason}"
        # v2.3: the intervention alert carries the network diagnostic so
        # the first thing read on the phone is whether the miner was even
        # reachable (WiFi) or genuinely unstable.
        try:
            diag = self._network_diagnostic()
        except Exception:  # noqa: BLE001 - never mask the intervention
            logger.exception("%s: network diagnostic raised",
                             self.cfg["name"])
            diag = "network diagnostic: unavailable"
        logger.error("%s: INTERVENTION REQUIRED: %s (%s)",
                     self.cfg["name"], reason, _mask_webhook_url(diag))
        self.alerter.alert(self.cfg["name"], "autonomy_intervention",
                           f"{reason} ({diag})", level="ERROR")

    def _autonomy_update(self, info, acted, now):
        """Recover from a protective hold, or stop after repeated incidents."""
        if self.performance is None or not self.autonomy.enabled:
            return acted
        holding = bool(self.performance.hold)
        new_hold = holding and not self._autonomy_was_holding
        safe_applied_now = False
        safe = self._autonomy_safe_pair()
        actual = self._autonomy_actual_pair(info)

        if new_hold:
            reason = self.performance.hold_reason or "protective hold"
            state = self.autonomy.begin_incident(reason, now)
            logger.warning("%s: autonomy incident %d/%d: %s",
                           self.cfg["name"],
                           len(self.autonomy.incidents),
                           self.autonomy.max_incidents, reason)
            if (state == "recovery"
                    and self._autonomy_pair_matches(actual, safe)):
                if acted or self._rejects_unstable:
                    # A protection triggered while already at the validated
                    # safe pair is not something to retry automatically.
                    self._autonomy_intervene(
                        "the validated safe pair itself triggered a protection")
                else:
                    # A worse candidate may have been restored to the safe
                    # pair before its confirmation hold. That is recovery, not
                    # a new alert at the safe pair, and needs no extra PATCH.
                    self.freq, self.volt = safe
                    self._base_volt = safe[1]
                    self._reset_climb_tracking()
                    self.autonomy.mark_safe_applied(now)
                    safe_applied_now = True
            elif safe is not None and not self._autonomy_pair_matches(
                    actual, safe):
                # One deliberate return to safety, including on the final
                # incident. Later alerts at this pair never cause a PATCH loop.
                safe_applied_now = self._autonomy_apply_safe(now)
                acted = acted or safe_applied_now
                if (not safe_applied_now
                        and self.autonomy.safe_attempts
                        >= self.autonomy.max_incidents):
                    self._autonomy_intervene(
                        "the validated safe pair could not be applied")

        self._autonomy_was_holding = holding
        if self.autonomy.state == "intervention":
            if not holding:
                self.performance.protect(
                    "intervention required: " + self.autonomy.reason)
                self.performance.hold_reason = (
                    "intervention required: " + self.autonomy.reason)
            self._autonomy_unstable_since = None
            return acted
        if self.autonomy.state != "recovery":
            self._autonomy_unstable_since = None
            return acted

        # A hold must remain in force throughout recovery. This also protects
        # against an accidental external release of the performance controller.
        if not holding:
            self.performance.protect("autonomous recovery in progress")
            self._autonomy_was_holding = True

        if not new_hold and not safe_applied_now and (acted or self._rejects_unstable):
            self._autonomy_intervene(
                "a protection or unstable shares occurred at the safe pair")
            return acted

        stable = (self._autonomy_stable(info, acted)
                  if not safe_applied_now else False)
        if safe_applied_now or stable:
            # The sample that requested the PATCH predates that PATCH. It must
            # not count as either stable evidence or persistent instability.
            self._autonomy_unstable_since = None
        elif self._autonomy_unstable_since is None:
            self._autonomy_unstable_since = now

        if (self.autonomy.safe_applied and not stable
                and self._autonomy_unstable_since is not None
                and now - self._autonomy_unstable_since
                >= self.autonomy.recovery_s):
            self._autonomy_intervene(
                "continuous stability could not be confirmed at the safe pair")
            return acted

        action = self.autonomy.update(now, stable)
        if action == "retry" and not safe_applied_now:
            # Retry only a failed safe PATCH, never an alerting safe pair.
            safe_applied_now = self._autonomy_apply_safe(now)
            acted = acted or safe_applied_now
            if (not safe_applied_now
                    and self.autonomy.safe_attempts
                    >= self.autonomy.max_incidents):
                self._autonomy_intervene(
                    "the validated safe pair could not be applied")
        elif action == "resume":
            self.performance.resume()
            self._reset_climb_tracking()
            self._post_restart_hold = False
            self._post_restart_target = None
            self._post_restart_healthy = 0
            self._last_climb = now
            self._autonomy_was_holding = False
            self._autonomy_unstable_since = None
            message = ("stable recovery complete; automatic tuning resumes "
                       "from a fresh baseline")
            logger.info("%s: %s", self.cfg["name"], message)
            self.alerter.alert(self.cfg["name"], "autonomy_resumed", message,
                               level="INFO")
        return acted

    def _performance_protect(self, reason):
        """Latch the v1.6.4 policy without disabling any watchdog."""
        if self.performance is not None:
            if self.performance.hold:
                # Keep the first cause visible; later watchdogs still act.
                self.performance.invalidate_window(reason)
            else:
                self.performance.protect(reason)

    def _performance_invalidate(self, reason):
        if self.performance is not None:
            self.performance.invalidate_window(reason)

    def _performance_reset(self):
        if self.performance is not None:
            self.performance.reset_measurement()
        # v2.4: a fresh measurement window restarts the rail-window minimum
        self._rail_window_min = None

    def _remember_best_climb(self, hashrate):
        """Remember the highest-hashrate settled, stable pair this run."""
        if not self.tuning.get("climb_progress_enabled", True):
            return
        pair = (float(self.freq), float(self.volt))
        if (self._best_climb_pair is None
                or hashrate > self._best_climb_hashrate):
            self._best_climb_pair = pair
            self._best_climb_hashrate = float(hashrate)

    def _apply(self, reason, from_efficiency=False, extra=None,
               envelope_floor=True):
        """Apply current freq/volt targets (live, no reboot).

        v2.3: `extra` merges fan fields into the SAME PATCH (a staged
        anticipative floor bundled with a climb probe), so the miner
        never sees two requests where one suffices.

        v2.4.4 (review R1-4): `envelope_floor=False` (protective backoffs)
        lets the frequency drop below the configured floor; only the hard
        ceiling still applies. v2.4.4 (review R1-15): the measurement
        state is invalidated only on a CONFIRMED write (PATCH ok, or a
        rehearsal), see _apply_commit_state: a failed PATCH leaves the
        miner running the old pair, so the running windows stay valid.
        """
        # Issue #2 finding 11: store the same whole-MHz target that
        # patch_settings sends. Never round a protective reduction upward,
        # and keep fractional configured bounds inside their integer limits.
        minimum = self._limit("min_frequency") if envelope_floor else None
        try:
            self.freq = float(normalize_frequency_mhz(
                self.freq, minimum=minimum,
                maximum=self._limit("max_frequency")))
        except (ValueError, OverflowError) as err:
            logger.error(
                "%s: cannot normalize frequency target %r within the "
                "configured whole-MHz bounds: %s",
                self.cfg["name"], self.freq, err)
            return False
        self.volt = min(max(self.volt, self._limit("min_core_voltage")),
                        self._limit("max_core_voltage"))
        if self.no_apply:
            # rehearsal: track the simulated trajectory in memory so the
            # decision logic stays realistic, but touch nothing on the miner
            self._apply_commit_state(from_efficiency)
            self._last_climb = time.monotonic()
            if self._post_restart_hold:
                self._post_restart_target = (self.freq, self.volt)
            suffix = f" + {extra}" if extra else ""
            logger.info("%s: [no-apply] would set %.0f MHz / %.0f mV%s (%s)",
                        self.cfg["name"], self.freq, self.volt, suffix,
                        reason)
            return True
        # v2.3: a staged fan floor rides along in the same PATCH when a
        # probe and a boost land in the same cycle (frequency + fan, one
        # request). extra is only passed when actually staged so the
        # classic frequency/voltage call signature stays identical.
        pending = extra if extra else self._fan_pop_pending()
        if pending:
            applied = self.api.patch_settings(self.volt, self.freq,
                                              extra=pending)
        else:
            applied = self.api.patch_settings(self.volt, self.freq)
        if applied:
            self._apply_commit_state(from_efficiency)
            self._save_snapshot()
            self._last_climb = time.monotonic()
            if pending:
                # v2.4.3 (issue #1): the bundled fan floor is confirmed.
                self._fan_undo = None
            if self._post_restart_hold:
                # A safety backoff during the hold lowers the recovery target;
                # a later mismatch must reapply this safe pair, not raise the
                # miner back to the original start pair.
                self._post_restart_target = (self.freq, self.volt)
            logger.info("%s: %.0f MHz / %.0f mV (%s)",
                        self.cfg["name"], self.freq, self.volt, reason)
            return True
        if pending:
            # v2.4.3 (issue #1): the bundled fan change died with the probe
            # PATCH: roll the floor back so the boost is not consumed.
            self._fan_rollback()
        return False

    def _apply_commit_state(self, from_efficiency):
        """v2.4.4 (review R1-15): invalidate measurements on CONFIRMED writes.

        Every confirmed adjustment invalidates the partial legacy and
        windowed measurements; the controller records the new
        candidate/restore state after the PATCH. A failed PATCH must not
        throw away a still-valid measurement window.
        """
        self._climb_probe = None
        self._performance_invalidate("frequency/voltage adjustment")
        # v2.4: the rail-window minimum restarts with the new pair
        self._rail_window_min = None
        if self.efficiency is not None and not from_efficiency:
            # Safety actions, safe presets and legacy tuning invalidate the
            # current efficiency baseline and all of its measurement windows.
            self._reset_efficiency()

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

    def _is_own_below_floor_pair(self, frequency, voltage, bounds):
        """True only for our confirmed backoff and no other violation."""
        marker = self._own_below_floor_pair
        if (marker is None or not _finite_number(frequency)
                or not _finite_number(voltage)):
            return False
        frequency, voltage = float(frequency), float(voltage)
        if (abs(frequency - marker[0]) > 0.5
                or abs(voltage - marker[1]) > 0.5
                or frequency >= float(bounds["min_frequency"])):
            return False
        # Ignore only the floor crossing we caused ourselves. An excessive
        # frequency/voltage or a second out-of-envelope axis still wins.
        adjusted = dict(bounds)
        adjusted["min_frequency"] = frequency
        return pair_violation(frequency, voltage, adjusted) is None

    def _check_validated(self, info):
        """Reject an actual pair outside the optional validated envelope."""
        if not self.validated:
            return False
        frequency = info.get("frequency")
        voltage = info.get("coreVoltage")
        if frequency is None and voltage is None:
            return False  # no pair to evaluate yet (for example at boot)
        if not _finite_number(frequency) or not _finite_number(voltage):
            self._performance_invalidate("invalid actual frequency/voltage")
            self.alerter.alert(
                self.cfg["name"], "sensor_fault",
                f"invalid frequency/coreVoltage reading: {frequency!r}/"
                f"{voltage!r}; tuning frozen until the pair reads again",
                level="WARN")
            return True
        violation = pair_violation(float(frequency), float(voltage),
                                   self.validated)
        if not violation:
            # A confirmed return inside the envelope ends the marker.
            self._own_below_floor_pair = None
            self._efficiency_recovery_unconfirmed = False
            return False
        if self._is_own_below_floor_pair(frequency, voltage, self.validated):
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
        self._own_below_floor_pair = None
        self._efficiency_recovery_unconfirmed = False
        self._last_climb = now
        self._climb_probe = None
        self._performance_reset()
        if self.efficiency is not None:
            self._reset_efficiency()
        logger.info("%s: adopted external settings inside validated "
                    "envelope: %.0f MHz / %.0f mV",
                    self.cfg["name"], self.freq, self.volt)

    def _efficiency_recovery_blocked(self, info, now, target):
        """Return True unless an upward floor recovery is safe right now.

        Recovery is an ascent, so it inherits every ascent gate and also
        requires valid current telemetry. A clean previous cycle is not
        enough: the caller evaluates the current reject interval first.
        """
        if (self._margin_hold or self._vr_ascent_blocked()
                or self._asic_zone != "ok" or self._rejects_unstable
                or self._reject_confirm_count or self._pair_mismatch_hold
                or (self.performance is not None and self.performance.hold)):
            return True
        keys = ("temp", "vrTemp", "power", "voltage")
        if any(not _finite_number(info.get(key)) or float(info[key]) <= 0
               for key in keys):
            return True
        temp = float(info["temp"])
        vr_temp = float(info["vrTemp"])
        power = float(info["power"])
        voltage_in = float(info["voltage"]) / 1000.0
        if (temp >= float(self.regulation.get("asic_zone_low", 60))
                or vr_temp >= float(self.regulation.get("vr_zone_low", 80))):
            return True
        power_margin = float(self.limits.get("power_margin_w", 0))
        if power >= float(self.limits["max_power_w"]) - power_margin:
            return True
        input_margin = float(self.limits.get("input_margin_v", 0))
        if voltage_in < float(self.limits["min_input_v"]) + input_margin:
            return True
        if self._rail_limited and self._rail_cap(now) is not None:
            return True
        return (self.performance is not None
                and self.performance.is_on_cooldown(target, now))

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
        target = (float(self.freq), float(self.volt))
        settle_s = float(self.tuning.get("settle_s", 90))
        bounds = self._efficiency_bounds()

        def close(left, right):
            return (abs(left[0] - right[0]) <= 0.5
                    and abs(left[1] - right[1]) <= 0.5)

        marker = self._own_below_floor_pair
        if marker is not None:
            marker = (float(marker[0]), float(marker[1]))
            at_marker = close(pair, marker)
            at_target = close(pair, target)
            if (at_target and not at_marker
                    and pair_violation(pair[0], pair[1], bounds) is None):
                # Telemetry, not the PATCH return value, confirms recovery.
                self._own_below_floor_pair = None
                self._base_volt = self.volt
                self._reset_efficiency()
                self._performance_reset()
                return False
            if now - self._last_climb < settle_s:
                # Never reinterpret the old pair as external while the
                # firmware may still be catching up with our PATCH.
                return True
            if at_marker:
                if not close(target, marker):
                    # The accepted recovery PATCH is not confirmation. After
                    # the dwell, make the uncertain state visible once and
                    # keep the bounded policy: no blind repeated writes.
                    # Telemetry confirmation or a fresh reset rearms it.
                    if not self._efficiency_recovery_unconfirmed:
                        self._efficiency_recovery_unconfirmed = True
                        self.alerter.alert(
                            self.cfg["name"],
                            "efficiency_recovery_unconfirmed",
                            f"recovery PATCH accepted for "
                            f"{target[0]:.0f} MHz / {target[1]:.0f} mV, but "
                            f"AxeOS still reports {pair[0]:.0f} MHz / "
                            f"{pair[1]:.0f} mV after settle; automatic "
                            "recovery paused pending telemetry confirmation "
                            "or manual intervention",
                            data={
                                "frequency_mhz": target[0],
                                "core_voltage_mv": target[1],
                                "reported_frequency_mhz": pair[0],
                                "reported_core_voltage_mv": pair[1],
                            },
                            level="ERROR")
                    return True
                recovery = (
                    float(bounds["min_frequency"]),
                    min(pair[1], float(bounds["max_core_voltage"])),
                )
                # A lower voltage cannot be clamped upward by _apply: this
                # recovery must never raise voltage to leave the floor.
                if recovery[1] < float(bounds["min_core_voltage"]):
                    return True
                if self._efficiency_recovery_blocked(info, now, recovery):
                    return True
                previous = target
                self.freq, self.volt = recovery
                if self._apply(
                        "efficiency floor recovery after protective backoff"):
                    # Keep marker until the actual recovered pair is read.
                    self._reset_efficiency()
                    self._performance_reset()
                    self.alerter.alert(
                        self.cfg["name"], "efficiency_floor_recovery",
                        f"protective backoff settled; returned to "
                        f"{recovery[0]:.0f} MHz / {recovery[1]:.0f} mV "
                        "for a fresh efficiency baseline",
                        data={"frequency_mhz": recovery[0],
                              "core_voltage_mv": recovery[1]},
                        level="INFO")
                    return True
                self.freq, self.volt = previous
                # An upward recovery is retried only after a fresh dwell.
                self._last_climb = now
                self.alerter.alert(
                    self.cfg["name"], "efficiency_apply_failed",
                    f"could not restore efficiency floor "
                    f"{recovery[0]:.0f} MHz / {recovery[1]:.0f} mV; "
                    "previous target restored",
                    data={"frequency_mhz": recovery[0],
                          "core_voltage_mv": recovery[1]},
                    level="ERROR")
                return True

        if pair != target and now - self._last_climb < settle_s:
            return False
        violation = pair_violation(pair[0], pair[1], bounds)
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
        self._own_below_floor_pair = None
        self._efficiency_recovery_unconfirmed = False
        self._last_climb = now
        self._reset_efficiency()
        self._performance_reset()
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
        """Restart the miner; the recovery waits for the CONFIRMED reboot.

        v2.4.4 (review R1-2/R2-2): the POST is only a REQUEST. The
        recovery (restore the start pair, hold tuning) is armed when the
        run loop sees the uptime drop, and a request that never reboots
        the miner alerts restart_not_confirmed after restart_confirm_s
        instead of leaving the tuner waiting forever.
        """
        if self.efficiency is not None:
            self._reset_efficiency()
        # A protective restart is not a release condition for the v1.6.4 latch.
        self._performance_protect("protective miner restart requested")
        self._restart_requested_at = time.monotonic()
        if self.no_apply:
            logger.info("%s: [no-apply] would restart miner",
                        self.cfg["name"])
            # rehearsal: no real reboot will ever confirm the request,
            # so arm the recovery immediately to exercise the same path.
            self._arm_restart_recovery()
            return True
        return self.api.restart()

    def _arm_restart_recovery(self):
        """Arm the post-restart recovery (v2.4.4, review R1-2/R2-2).

        Called when the restart is CONFIRMED (uptime drop), or at once in
        rehearsal mode: restore the configured start pair on the next API
        read, then hold tuning until fresh healthy samples arrive.
        """
        now = time.monotonic()
        # Hang, silent-core and hashrate/domain restarts all suppress a
        # new low-hashrate restart during boot and the configured cooldown.
        self.hashrate_watchdog.note_restart(now)
        # Never resume from the failed/overclocked pair. The actual PATCH
        # is deferred until the API answers again after the reboot.
        self._reset_climb_tracking()
        self._restart_restore_pending = True
        self._post_restart_hold = True
        self._post_restart_restored_at = None
        self._post_restart_healthy = 0
        self._post_restart_target = (
            float(self.cfg["start"]["frequency"]),
            float(self.cfg["start"]["coreVoltage"]),
        )
        self._last_climb = now
        self._hashrate_hist.clear()
        self._last_shares = None
        if self.watcher:
            self.watcher.reset()

    def _confirm_restart_recovery(self):
        """v2.4.4 (review R1-2/R2-2): the uptime drop CONFIRMED the reboot.

        Clears the request marker and arms the recovery: the miner just
        rebooted NOW, so the restore and the settle window start now,
        not at request time.
        """
        logger.info("%s: restart confirmed by the uptime drop; "
                    "restoring the configured start pair",
                    self.cfg["name"])
        self._restart_requested_at = None
        self._arm_restart_recovery()

    def _resync_reported_pair_after_reboot(self, info, previous_uptime,
                                           uptime):
        """Adopt the actual pair after an unrequested miner reboot.

        No PATCH is sent: the card already runs the reported pair. A fresh
        settle and measurement baseline are required before tuning resumes.
        Requested-restart recovery is handled separately and never calls this
        helper, so its configured start-pair restore keeps priority.
        """
        reported_f = info.get("frequency")
        reported_v = info.get("coreVoltage")
        if (not _finite_number(reported_f) or float(reported_f) <= 0
                or not _finite_number(reported_v)
                or float(reported_v) <= 0):
            logger.warning(
                "%s: miner rebooted (uptime %.0f s < %.0f s) but reported "
                "no valid frequency/coreVoltage; internal target unchanged",
                self.cfg["name"], uptime, previous_uptime)
            return False
        previous_pair = (self.freq, self.volt)
        pair = (float(reported_f), float(reported_v))
        now = time.monotonic()
        self.freq, self.volt = pair
        self._base_volt = pair[1]
        self._own_below_floor_pair = None
        self._last_reported_pair = pair
        self._last_climb = now
        self._pair_mismatch_hold = False
        self._pair_mismatch_streak = 0
        self._reset_climb_tracking()
        self._performance_reset()
        self._reset_efficiency()
        self.hashrate_watchdog.note_restart(now)
        self._hashrate_hist.clear()
        self._last_shares = None
        self._reject_confirm_count = 0
        self._rejects_unstable = False
        self._reject_outage_pending = False
        if self.watcher:
            self.watcher.reset()
        logger.info(
            "%s: unrequested miner reboot (uptime %.0f s < %.0f s); "
            "adopted reported pair %.0f MHz / %.0f mV instead of %.0f / "
            "%.0f, measurements reset",
            self.cfg["name"], uptime, previous_uptime, pair[0], pair[1],
            previous_pair[0], previous_pair[1])
        return True

    def _restore_start_after_restart(self):
        """Restore the configured start pair after a protective restart.

        Returns True for this cycle whether the PATCH succeeded or must be
        retried; no tuning or other corrective action runs during the attempt.
        """
        if not self._restart_restore_pending:
            return False
        target = self._post_restart_target or (
            float(self.cfg["start"]["frequency"]),
            float(self.cfg["start"]["coreVoltage"]),
        )
        self.freq, self.volt = target
        self._base_volt = self.volt
        reason = "protective restart: restoring configured start pair"
        if not self._apply(reason):
            self.alerter.alert(
                self.cfg["name"], "post_restart_restore_failed",
                f"could not restore {self.freq:.0f} MHz / "
                f"{self.volt:.0f} mV after restart; retrying and holding "
                "tuning", level="ERROR")
            return True
        now = time.monotonic()
        self._restart_restore_pending = False
        self._post_restart_restored_at = now
        self._post_restart_healthy = 0
        self._last_climb = now
        self.alerter.alert(
            self.cfg["name"], "post_restart_restore",
            f"start pair restored ({self.freq:.0f} MHz / "
            f"{self.volt:.0f} mV); waiting for healthy measurements",
            level="INFO")
        return True

    def _post_restart_tuning_blocked(self, info):
        """Hold all tuning until the restored miner produces healthy data."""
        if not self._post_restart_hold:
            return False
        if (self._restart_restore_pending
                or self._post_restart_restored_at is None):
            return True
        now = time.monotonic()
        settle = float(self.tuning.get("post_restart_settle_s", 300))
        if now - self._post_restart_restored_at < settle:
            return True
        if not self.no_apply:
            # A successful PATCH is not enough: after boot, AxeOS must report
            # the pair we actually intend to run. Otherwise an old external
            # setting could be adopted as soon as the hold ends.
            try:
                reported = (float(info.get("frequency")),
                            float(info.get("coreVoltage")))
            except (TypeError, ValueError):
                reported = None
            if (reported is None
                    or not all(math.isfinite(v) and v > 0 for v in reported)):
                self._post_restart_healthy = 0
                self.alerter.alert(
                    self.cfg["name"], "post_restart_pair_invalid",
                    "AxeOS reports no valid frequency/coreVoltage after "
                    "restart; tuning remains held", level="WARN")
                return True
            target = (float(self.freq), float(self.volt))
            if any(abs(a - b) > 0.5 for a, b in zip(reported, target)):
                self._restart_restore_pending = True
                self._post_restart_restored_at = None
                self._post_restart_healthy = 0
                self.alerter.alert(
                    self.cfg["name"], "post_restart_pair_mismatch",
                    f"AxeOS reports {reported[0]:.0f} MHz / "
                    f"{reported[1]:.0f} mV instead of {target[0]:.0f} / "
                    f"{target[1]:.0f}; restoring and holding tuning",
                    level="WARN")
                return True
        hashrate = pick_hashrate(info)
        if hashrate is None:
            self._post_restart_healthy = 0
            return True
        self._post_restart_healthy += 1
        required = int(self.tuning.get("post_restart_healthy_samples", 2))
        if self._post_restart_healthy < required:
            return True
        self._post_restart_hold = False
        self._post_restart_target = None
        self._reset_climb_tracking()
        self._remember_best_climb(hashrate)
        # Start a full climb interval only now, not at the reboot request.
        self._last_climb = now
        self.alerter.alert(
            self.cfg["name"], "post_restart_healthy",
            f"{self._post_restart_healthy} healthy post-restart samples at "
            f"{hashrate:.0f} GH/s; tuning may resume after the climb interval",
            level="INFO")
        return False

    def _bind_curve_identity(self, info):
        """v2.0: bind the learned curve to the card's MAC address.

        The MAC (from /api/system/info) is the identity key stored inside
        the curve file; the file name is only the user-chosen label. On
        the first successful telemetry read:
        - file already bound to this MAC: nothing to do;
        - unbound file (fresh or pre-2.0): adopt this MAC, or recover the
          data from a previous file name (rename, data preserved);
        - file bound to ANOTHER MAC: alert without overwriting anything
          (the user decides); the curve stays empty and read-only for
          this session.
        The MAC never appears in full in alerts, only its last 4 hex.
        """
        if self.curve is None or self._curve_identity_bound:
            return
        mac = info.get("macAddr")
        if not mac or not isinstance(mac, str) or not mac.strip():
            return
        mac = mac.strip()
        self._curve_identity_bound = True
        if self.curve.mac == mac:
            return
        tail = mac[-4:].upper()
        if self.curve.mac is None:
            previous = find_curve_by_mac(self._curve_dir, mac)
            if previous and os.path.abspath(previous) != os.path.abspath(
                    self.curve.path):
                try:
                    os.replace(previous, self.curve.path)
                    self.curve.load()
                    self.curve.mac = mac
                    self.curve.save()
                    self.alerter.alert(
                        self.cfg["name"], "curve_renamed",
                        f"learned curve renamed from {os.path.basename(previous)} "
                        f"to {os.path.basename(self.curve.path)} after the "
                        f"miner was renamed (card …{tail}); data preserved",
                        level="INFO")
                except OSError as err:
                    logger.warning("%s: could not rename curve file (%s)",
                                   self.cfg["name"], err)
                return
            # Fresh or pre-2.0 file with no MAC: adopt this card.
            self.curve.mac = mac
            self.curve.save()
            logger.info("%s: curve file bound to card …%s",
                        self.cfg["name"], tail)
            return
        # The file under this name belongs to a different card.
        self.curve.points = {}
        self.curve.unstable = {}
        self.curve.autosave = False
        self.alerter.alert(
            self.cfg["name"], "curve_mac_conflict",
            f"curve file {os.path.basename(self.curve.path)} is bound to "
            f"another card (…{self.curve.mac[-4:].upper()}) but this miner "
            f"is …{tail}; nothing was overwritten, the learned curve is "
            "disabled for this session - rename the miner or the file to "
            "separate the two cards", level="ERROR")

    def _maybe_autodetect_cores(self, info):
        """Derive corewatch.num_cores from the reported ASIC model when the
        user did not set it explicitly: a wrong core count would silently
        skew silent-core detection."""
        if not self.watcher or not self.cw_cfg.get("num_cores_auto") \
                or self._cores_autodetected:
            return
        self._cores_autodetected = True
        # ESP-Miner's API exposes the model as `ASICModel` (capital
        # letters); accept the lowercase spelling as a fallback.
        model = info.get("ASICModel") or info.get("asicModel")
        detected = cores_for_model(model)
        if detected is None:
            logger.warning("%s: unknown ASICModel %r, keeping num_cores=%d "
                           "from config (set corewatch.num_cores explicitly "
                           "if it is wrong)", self.cfg["name"], model,
                           self.watcher.num_cores)
        elif detected != self.watcher.num_cores:
            logger.info("%s: ASICModel=%s -> %d cores (config said %d)",
                        self.cfg["name"], model, detected,
                        self.watcher.num_cores)
            self.watcher.set_num_cores(detected)
            self.watcher.reset()

    def _backoff_freq(self, reason, info=None):
        # v2.1.2: a protective backoff is no longer a tuning incident: no
        # hold, no autonomy escalation, no safe-pair reset. The card stays
        # in its region and the measurement is reset so the new pair gets a
        # fresh baseline. Successive cascade steps are spaced by settle_s
        # so the temperature has time to react to each frequency cut.
        now = time.monotonic()
        settle_s = float(self.tuning.get("settle_s", 90))
        if now - self._last_hard_backoff < settle_s:
            # Still inside the stabilisation pause of a previous step:
            # hold the line, the ceiling watchdog re-fires afterwards.
            return BackoffResult.WAITING
        # v2.4.4 (review R1-5): the reduction base is the pair the miner
        # REPORTS (frequency/coreVoltage), falling back to the last pair
        # the run loop memorized. With neither, refuse: backing off from a
        # guessed frequency could raise the real one.
        base_freq = base_volt = None
        if info is not None:
            reported_f = info.get("frequency")
            reported_v = info.get("coreVoltage")
            if (_finite_number(reported_f) and float(reported_f) > 0
                    and _finite_number(reported_v)
                    and float(reported_v) > 0):
                base_freq, base_volt = float(reported_f), float(reported_v)
        if base_freq is None and self._last_reported_pair is not None:
            base_freq, base_volt = self._last_reported_pair
        if base_freq is None:
            self.alerter.alert(
                self.cfg["name"], "sensor_fault",
                "no usable frequency reading: protective backoff skipped",
                level="WARN")
            return BackoffResult.REFUSED
        # v2.4.4 (review R1-3): min(internal, reported) on BOTH axes, so a
        # backoff can never raise the setting the miner actually runs.
        base_freq = min(base_freq, self.freq)
        base_volt = min(base_volt, self.volt)
        step = float(self.cw_cfg.get("backoff_freq_step",
                                     self.tuning["freq_step"]))
        # v2.4.4 (review R1-4): a protective backoff may drop below the
        # configured floor (never below 50 MHz); _apply is called with
        # envelope_floor=False so the floor is not re-applied.
        new_freq = max(50.0, base_freq - step)
        # Bring the voltage down with the frequency: an inherited overvolt
        # at a reduced frequency is wasteful and can itself destabilise
        # the chip. If the curve has a confirmed-stable voltage for the
        # new frequency, drop straight to it (immediate power/heat cut);
        # otherwise converge toward the start voltage step by step.
        start_volt = float(self.cfg["start"]["coreVoltage"])
        # v2.4.4 (review R1-3): the voltage converges from the lowest of
        # (internal, reported), never from the internal target alone.
        old_volt = base_volt
        curve_volt = (self.curve.volt_for(new_freq)
                      if self.curve is not None else None)
        if curve_volt is not None and curve_volt < old_volt:
            # 2.0.1 decision: during a protective backoff the voltage may only
            # follow the learned curve downward, never increase.
            new_volt = max(curve_volt, start_volt)
        elif old_volt > start_volt:
            new_volt = max(old_volt - int(self.tuning["volt_step"]),
                           start_volt)
        else:
            new_volt = old_volt
        if new_volt > old_volt:
            new_volt = old_volt
        old_pair = (self.freq, self.volt)
        self.freq, self.volt = new_freq, new_volt
        applied = self._apply(reason, envelope_floor=False)
        if not applied:
            # v2.4.3 (issue #1): the write is UNCONFIRMED. The miner still
            # runs the old settings: restore the previous target and do NOT
            # arm the cooldown, so the next hot reading retries instead of
            # sitting on a reduction that never happened.
            self.freq, self.volt = old_pair
            logger.warning("%s: protective backoff PATCH failed; target "
                           "restored to %.0f MHz / %.0f mV, will retry on "
                           "the next reading",
                           self.cfg["name"], self.freq, self.volt)
            return BackoffResult.FAILED
        # A new protective episode starts with a fresh recovery policy.
        self._efficiency_recovery_unconfirmed = False
        if self.freq < float(self._limit("min_frequency")):
            self._own_below_floor_pair = (float(self.freq), float(self.volt))
        else:
            self._own_below_floor_pair = None
        self._last_hard_backoff = now
        self._performance_reset()
        return BackoffResult.APPLIED

    def _vr_ascent_blocked(self):
        """v2.0: true while the VR regulation freezes any ascent.

        Orange zone, post-red resume wait and anti-oscillation cooldown all
        hold the current pair; descents and other watchdogs stay active.
        """
        return (self._vr_freeze_hold or self._vr_resume_pending
                or time.monotonic() < self._vr_cooldown_until)

    def _note_vr_backoff(self, pair=None):
        """Record a red-zone backoff for the anti-oscillation guard.

        Counts backoffs from the same (freq, volt) pair inside the window;
        reaching anti_osc_reculs latches a long cooldown at the lower step.
        v2.4.4 (review R1-6): `pair` is the pair the backoff STARTED from;
        _check_safety passes it and calls this only when the backoff
        actually happened, so a failed PATCH no longer feeds the
        anti-oscillation counter.
        """
        now = time.monotonic()
        window = float(self.regulation.get("anti_osc_window_s", 3600))
        limit = int(self.regulation.get("anti_osc_reculs", 3))
        cooldown = float(self.regulation.get("anti_osc_cooldown_s", 21600))
        if pair is None:
            pair = (self.freq, self.volt)
        self._vr_backoff_log.append((now, pair))
        while self._vr_backoff_log and now - self._vr_backoff_log[0][0] > window:
            self._vr_backoff_log.popleft()
        same = [p for _, p in self._vr_backoff_log if p == pair]
        if len(same) >= limit:
            self._vr_backoff_log.clear()
            self._vr_cooldown_until = now + cooldown
            self.alerter.alert(
                self.cfg["name"], "vr_anti_oscillation",
                f"{len(same)} VR backoffs from {pair[0]:.0f} MHz / "
                f"{pair[1]:.0f} mV within {window / 60:.0f} min; "
                f"holding the lower step for a {cooldown / 3600:.0f} h "
                "cooldown", level="WARN")

    def _update_vr_zone(self, vr_temp):
        """Track the green/orange boundary and the post-red resume timer.

        Called once per safety cycle with a valid VR reading (0 = unknown).
        v2.4 hysteresis: the freeze engages at vr_freeze and only releases
        below vr_unfreeze, so a VR hovering at the boundary (81-83 °C)
        does not flap the freeze and its alert every cycle.
        """
        freeze = float(self.regulation.get("vr_freeze", 82))
        unfreeze = float(self.regulation.get("vr_unfreeze", 80))
        if vr_temp <= 0:
            # Unknown VR reading: never let it count as stable green.
            self._vr_stable_since = None
            return
        if vr_temp >= freeze:
            if self._vr_zone != "orange":
                self._vr_zone = "orange"
                self.alerter.alert(
                    self.cfg["name"], "vr_freeze_zone",
                    f"VR {vr_temp:.0f}°C reached the freeze zone "
                    f"(>= {freeze:.0f}°C): ascent frozen, holding "
                    f"{self.freq:.0f} MHz / {self.volt:.0f} mV",
                    level="WARN")
            self._vr_freeze_hold = True
            # Any orange or red reading restarts the resume timer.
            self._vr_stable_since = None
            return
        if self._vr_freeze_hold and vr_temp >= unfreeze:
            # v2.4 hysteresis band [vr_unfreeze, vr_freeze): the freeze
            # stays engaged; no alert, no resume-timer progress.
            self._vr_stable_since = None
            return
        self._vr_zone = "green"
        self._vr_freeze_hold = False
        if not self._vr_resume_pending:
            return
        now = time.monotonic()
        required = float(self.regulation.get("resume_stability_s", 90))
        if self._vr_stable_since is None:
            self._vr_stable_since = now
        elif now - self._vr_stable_since >= required:
            self._vr_resume_pending = False
            self._vr_stable_since = None
            # Fresh baseline before any ascent: forget the old climb state.
            self._reset_climb_tracking()
            self._last_climb = now
            self.alerter.alert(
                self.cfg["name"], "vr_resume",
                f"VR back under {freeze:.0f}°C for {required / 60:.0f} min: "
                "climbing resumes from a fresh baseline",
                level="INFO")

    # ------------------------------------------------------------- checks

    def _track_rail_window(self, voltage_in):
        """v2.4: maintain the min input voltage of the current window and
        the previous-cycle reading (for the rail-drop measurement)."""
        if voltage_in > 0:
            if self._rail_window_min is None:
                self._rail_window_min = voltage_in
            else:
                self._rail_window_min = min(self._rail_window_min, voltage_in)
            self._prev_input_v = voltage_in

    def _note_rail_limit(self, voltage_in, previous_input_v=None):
        """v2.4: record the current frequency as rail-limited (RAM only).

        The stored drop is the difference between the previous cycle's
        rail and the current one, so the early-release test knows how much
        margin the rail needs to recover. The caller passes the previous
        sample explicitly because tracking the window updates _prev_input_v.
        Direct callers may still provide it through _prev_input_v.
        """
        previous = (self._prev_input_v if previous_input_v is None
                    else previous_input_v)
        if not voltage_in or not previous:
            chute = 0.0
        else:
            chute = max(0.0, previous - voltage_in)
        prev = self._rail_limited.get(float(self.freq))
        if prev is not None:
            chute = max(prev["chute"], chute)
        self._rail_limited[float(self.freq)] = {
            "ts": time.monotonic(), "chute": chute,
            "rail_v": voltage_in,
        }
        logger.info(
            "%s: rail-limited memory: %.0f MHz limited (drop %.3f V, "
            "rail %.3f V), cooldown %.0f s",
            self.cfg["name"], self.freq, chute, voltage_in,
            float(self.regulation.get("rail_cooldown_s", 3600)))

    def _rail_cap(self, now):
        """v2.4: highest frequency still rail-limited, or None.

        An entry is active while its cooldown runs, unless the window
        minimum input voltage has recovered above min_input_v + drop + 0.02 V
        (early release). Expired/released entries are dropped here.
        """
        min_v = float(self.limits["min_input_v"])
        cooldown = float(self.regulation.get("rail_cooldown_s", 3600))
        cap = None
        for freq in sorted(self._rail_limited):
            rec = self._rail_limited[freq]
            recovered = (self._rail_window_min is not None
                         and self._rail_window_min
                         >= min_v + rec["chute"] + 0.02)
            if recovered or now - rec["ts"] >= cooldown:
                del self._rail_limited[freq]
                if recovered:
                    logger.info(
                        "%s: rail-limited entry for %.0f MHz released "
                        "early (window min rail %.3f V)",
                        self.cfg["name"], freq, self._rail_window_min)
                continue
            if cap is None or freq > cap:
                cap = freq
        return cap

    def _margin_backoff(self, code, message, reason, info=None):
        """Back off in a soft margin, at most once per settle_s.

        The margin hold blocks climbing and efficiency candidates. During
        the dwell this method returns False so hang, thermal and silent-core
        watchdogs still run.
        """
        self._margin_hold = True
        # v2.1: soft margins are judged on the stabilized system, not on the
        # transient right after a change.  During the settle dwell we only
        # hold climbing (no incident, no efficiency reset); the protection is
        # latched and the backoff applied once the pair has settled.
        if (time.monotonic() - self._last_climb
                >= float(self.tuning.get("settle_s", 90))):
            self._performance_protect(reason)
            if self.efficiency is not None:
                self._reset_efficiency()
            self._backoff_freq(reason, info=info)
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
            self._performance_invalidate("invalid chip temperature reading")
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
            if self.performance is not None:
                # Do not certify a window while a safety input is invalid.
                # The historical return value remains unchanged for compatibility;
                # _performance_tuning independently refuses the measurement.
                self._performance_invalidate(
                    "invalid safety telemetry: " + ", ".join(missing))
        temp = float(temp)
        vr_temp = float(vr_temp) if _finite_number(vr_temp) else 0.0
        power = float(power) if _finite_number(power) else 0.0
        voltage_in = (float(voltage_raw) / 1000.0  # mV -> V
                      if _finite_number(voltage_raw) else 0.0)
        # Issue #2 finding 5: preserve the previous sample before tracking
        # overwrites it, otherwise every recorded rail drop is zero.
        previous_input_v = self._prev_input_v
        self._track_rail_window(voltage_in)

        if voltage_in and (voltage_in < self.limits["min_input_v"] or
                           voltage_in > self.limits["max_input_v"]):
            if voltage_in < self.limits["min_input_v"]:
                # v2.4: remember this frequency as rail-limited (RAM only).
                self._note_rail_limit(voltage_in, previous_input_v)
            self._backoff_freq(
                f"5V rail {voltage_in:.3f} V outside "
                f"{self.limits['min_input_v']:g}-{self.limits['max_input_v']:g} V",
                info=info)
            self.alerter.alert(self.cfg["name"], "input_voltage",
                               f"5V rail out of range: {voltage_in:.3f} V, "
                               "backing off frequency",
                               level="WARN")
            return True

        # Hard ceilings remain immediate and take priority over every soft
        # margin, regardless of the settle dwell.
        if temp >= self.limits["max_temp"]:
            self._backoff_freq(f"chip {temp}°C >= {self.limits['max_temp']}°C",
                               info=info)
            self.alerter.alert(self.cfg["name"], "overtemp",
                               f"chip {temp}°C, backing off frequency",
                               level="WARN")
            return True
        if vr_temp >= self.limits["max_vr_temp"]:
            # Red zone: immediate cascade backoff. Voltage is never raised
            # by _backoff_freq; it only drops toward proven curve values.
            self._vr_resume_pending = True
            self._vr_stable_since = None
            # v2.4.4 (review R1-6): capture the pair the backoff starts
            # from, and feed the anti-oscillation guard only when the
            # backoff actually happened.
            backoff_pair = (self.freq, self.volt)
            backed_off = self._backoff_freq(f"VR {vr_temp}°C >= {self.limits['max_vr_temp']}°C",
                                            info=info)
            if backed_off:
                self._note_vr_backoff(backoff_pair)
            self.alerter.alert(self.cfg["name"], "vr_overtemp",
                               f"VR {vr_temp}°C, backing off frequency",
                               level="WARN")
            return True
        if power >= self.limits["max_power_w"]:
            self._backoff_freq(f"{power} W >= {self.limits['max_power_w']} W",
                               info=info)
            self.alerter.alert(self.cfg["name"], "overpower",
                               f"{power} W, backing off frequency", level="WARN")
            return True

        # Soft margins back off gradually, at most once per settle_s.  During
        # the dwell, _margin_hold prevents climbing while the other watchdogs
        # remain active.
        input_margin = float(self.limits.get("input_margin_v", 0))
        if (input_margin > 0 and voltage_in and
                voltage_in < self.limits["min_input_v"] + input_margin):
            # v2.4 (décision 24/12, point 4): the soft input margin is a
            # SILENT protective backoff - restore the last conform pair and
            # re-baseline, no lock, no incident - exactly like a hard-rail
            # backoff, plus the rail-limited memory. PIÈGE documenté dans
            # config.example.ini : une marge élevée (ex. 5 V) fait reculer
            # silencieusement sans alerte de verrou ; le plafond dur
            # min_input_v reste le vrai seuil de protection.
            self._note_rail_limit(voltage_in, previous_input_v)
            if (time.monotonic() - self._last_climb
                    >= float(self.tuning.get("settle_s", 90))):
                self._performance_reset()
                self._backoff_freq(
                    f"soft 5V rail margin at {voltage_in:.3f} V",
                    info=info)
                self.alerter.alert(
                    self.cfg["name"], "input_voltage_margin",
                    f"5V rail {voltage_in:.3f} V within {input_margin:g} V "
                    f"of the {self.limits['min_input_v']:g} V minimum, "
                    "backing off frequency (silent margin)",
                    level="WARN")
                return True
            self._margin_hold = True
            return False
        # v2.1.2: the old ASIC soft margin (temp_margin_c -> backoff at
        # max_temp - 3 C) is REPLACED by the explicit target zone. Between
        # asic_zone_low and asic_zone_high the point is held (no climb,
        # see _next_probe_pair); between asic_zone_high and max_temp the
        # ascent stays frozen with an informational alert; at max_temp the
        # hard ceiling above still backs off immediately.
        asic_zone_high = float(self.regulation.get("asic_zone_high", 62))
        if temp >= asic_zone_high:
            if self._asic_zone != "freeze":
                self._asic_zone = "freeze"
                self.alerter.alert(
                    self.cfg["name"], "asic_freeze_zone",
                    f"chip {temp:.0f}°C reached the ASIC freeze zone "
                    f"(>= {asic_zone_high:.0f}°C): ascent frozen, holding "
                    f"{self.freq:.0f} MHz / {self.volt:.0f} mV",
                    level="WARN")
        else:
            self._asic_zone = "ok"
        # v2.0 three-zone VR regulation: the old soft margin
        # (max_vr_temp - vr_temp_margin_c) is replaced by explicit zones
        # around regulation.vr_freeze. Orange freezes ascent without
        # backing off; red was already handled above; green may resume
        # climbing after resume_stability_s of uninterrupted stability.
        self._update_vr_zone(vr_temp)
        power_margin = float(self.limits.get("power_margin_w", 0))
        if (power_margin > 0 and
                power >= self.limits["max_power_w"] - power_margin):
            return self._margin_backoff(
                "overpower_margin",
                f"{power} W within {power_margin:g} W of "
                f"{self.limits['max_power_w']} W ceiling",
                f"soft power margin at {power} W",
                info=info)
        return False

    def _check_hang(self, info):
        # Boot samples can be identical while the miner starts. They are not
        # evidence for another restart during the explicit recovery hold.
        if self._post_restart_hold:
            self._hashrate_hist.clear()
            self._ever_positive_hashrate = False
            return False
        # raw value including 0: a miner whose API still answers but whose
        # hashrate is stuck at 0 GH/s is hung too (pick_hashrate ignores 0,
        # so handle the zero case explicitly here)
        raw = None
        for key in ("hashRate_1m", "hashRate1m", "hashRate",
                    "hashRate_10m", "hashRate10m"):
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
            # Confirm with rapid RAW readings before restarting: a healthy
            # miner's instantaneous hashrate always fluctuates a little,
            # so identical raw values across ~20 s mean the miner is truly
            # stuck, while any variation means it is merely very stable
            # (field-proven confirmation protocol from bitaxe-tuner-discord)
            if not self._confirm_flatline():
                if hist[0] > 0:
                    self._ever_positive_hashrate = True
                return False
            self.alerter.alert(self.cfg["name"], "hang",
                               f"hashrate frozen at {hist[0]} GH/s, "
                               f"restarting miner", level="WARN")
            # v2.4.4 (review R2-4): the zero-hang latch is disarmed only
            # when the restart request was accepted; a miner stuck at
            # 0 GH/s whose POST failed must be retried, not ignored.
            if self._restart():
                # require seeing hashrate > 0 again before another
                # zero-hang can fire (avoids a restart loop while the
                # miner reboots)
                self._ever_positive_hashrate = False
            else:
                self.alerter.alert(
                    self.cfg["name"], "hang_restart_failed",
                    f"hashrate frozen at {hist[0]} GH/s, but the restart "
                    "request failed; the hang detector stays armed and "
                    "will retry", level="ERROR")
            return True
        return False

    def _protective_checks(self, info):
        """Run the protective checks in priority order.

        A silent core block or an overheating chip is often the CAUSE of a
        low hashrate, so the targeted backoff (cheap, no reboot) must be
        tried before the hashrate watchdog, whose sample-level suspicion
        merely pauses tuning. Evaluating the hashrate watchdog last also
        keeps its consecutive counters fed by the sample already collected
        this cycle instead of a later, fresher one.

        Returns True when an action was taken or tuning must be paused.
        """
        if self._check_thermal(info):
            return True
        if self._check_cores(info):
            return True
        return self._check_hashrate_watchdog(info)

    def _check_hashrate_watchdog(self, info):
        """Block tuning on suspect hashrate; restart only confirmed faults."""
        # A protective restart requires the firmware's own expectation.
        # _expected_hashrate() intentionally falls back to gh_per_mhz for
        # tuning/efficiency, but a calibration error must never reboot a
        # healthy miner when expectedHashrate is missing or invalid.
        decision = self.hashrate_watchdog.update(
            info, time.monotonic(), info.get("expectedHashrate"))
        if decision is None:
            return False
        if self.performance is not None:
            if decision.get("confirmed"):
                self._performance_protect(
                    f"confirmed hashrate/domain fault: {decision['code']}: "
                    f"{decision['message']}")
            else:
                # Candidate, pause, near-zero and cooldown samples cannot be
                # part of a certified window; only confirmed faults latch.
                self._performance_invalidate(
                    f"hashrate watchdog: {decision['code']}")
        if not decision["alert"]:
            logger.debug("%s: hashrate watchdog: %s",
                         self.cfg["name"], decision["message"])
        else:
            self.alerter.alert(
                self.cfg["name"], decision["code"], decision["message"],
                data=decision["data"], level=decision["level"])
        if decision["restart"] and not self._restart():
            # A failed request must not turn into a tight restart loop.
            self.hashrate_watchdog.reset_counts()
            self.alerter.alert(
                self.cfg["name"], "hashrate_restart_failed",
                "confirmed hashrate fault, but miner restart request failed; "
                "new consecutive confirmations are required before another "
                "attempt",
                level="ERROR")
        # Candidates, near-zero/paused guards and cooldown holds all prevent
        # voltage/frequency changes while the evidence is ambiguous or bad.
        return True

    def _confirm_flatline(self):
        """Rapid raw-hashrate confirmation of a suspected hang.

        Takes `hang_confirm_readings` instantaneous `hashRate` samples
        `hang_confirm_interval_s` apart. Returns True only when every
        sample is identical (true flatline). A miner that answers with
        varying values, or does not answer at all, is NOT confirmed.
        """
        count = int(self.tuning.get("hang_confirm_readings", 10))
        if count <= 1:
            return True  # confirmation disabled: historic behaviour
        gap = float(self.tuning.get("hang_confirm_interval_s", 2.0))
        values = []
        for _ in range(count):
            # v2.4.4 (review R2-10): a stop request aborts the confirmation
            # at once instead of blocking the join for up to count x gap s.
            if self._halt.is_set():
                return False
            info = self.api.get_info()
            if not info:
                # unreachable during confirmation: do not restart on
                # missing data, the "hang" may have been a network blip
                return False
            raw = info.get("hashRate")
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return False
            values.append(round(float(raw), 3))
            self._halt.wait(gap)
        flat = len(set(values)) == 1
        if not flat:
            logger.info("%s: raw hashrate varies %s: miner is stable, "
                        "not hung, holding", self.cfg["name"], values[:3])
        return flat

    def _check_rejects(self, info):
        """Watch the interval share-rejection rate (v2.4 lissé).

        A high rejection rate means the chip computes invalid hashes at
        the current frequency/voltage (typically undervolted for that
        clock). v2.4: reject_confirm_cycles consecutive qualifying
        intervals are required before the point is flagged unstable, so a
        single noisy interval cannot trip the watchdog. Samples below
        reject_min_shares keep the old reference and accumulate into the
        next window. An interval overlapping API failures is ignored and
        re-baselined without resetting the confirmation counter. The flag
        is a protective
        signal only: it makes candidate windows untrusted
        (rejects_unstable), can latch the performance controller in
        non-climb modes, and lets _performance_tuning back off a mismatched
        pair. A `reject_rate` alert is emitted once the count reaches the
        threshold (deduplicated by the alerter). The current count is visible
        in --status (reject_confirm.count).
        Returns False: detection itself never applies a PATCH.
        """
        self._rejects_unstable = False
        threshold = float(self.tuning.get("reject_rate_warn_pct", 1.5))
        if threshold <= 0:
            self._reject_confirm_count = 0
            return False
        accepted = info.get("sharesAccepted")
        rejected = info.get("sharesRejected")
        if (isinstance(accepted, bool) or isinstance(rejected, bool)
                or not isinstance(accepted, (int, float))
                or not isinstance(rejected, (int, float))):
            return False
        accepted, rejected = int(accepted), int(rejected)
        if self._last_shares is None:
            # First readable sample: there is no interval to evaluate. It
            # also consumes any outage marker left before the first baseline.
            self._last_shares = (accepted, rejected)
            self._reject_confirm_count = 0
            self._reject_outage_pending = False
            return False
        if self._reject_outage_pending:
            # Interval overlapping an API outage: ignore all of its deltas,
            # even if a reboot made either counter go backwards. Re-baseline
            # at the first readable counters and preserve the confirmation
            # counter built from earlier clean intervals.
            self._last_shares = (accepted, rejected)
            self._reject_outage_pending = False
            return False
        if (accepted < self._last_shares[0]
                or rejected < self._last_shares[1]):
            # Either cumulative counter went backwards (miner reboot):
            # re-baseline silently instead of accumulating a negative delta.
            self._last_shares = (accepted, rejected)
            self._reject_confirm_count = 0
            return False
        d_acc = accepted - self._last_shares[0]
        d_rej = rejected - self._last_shares[1]
        total = d_acc + d_rej
        if total < max(int(self.tuning.get("reject_min_shares", 5)), 1):
            # Keep the old reference so low-share intervals accumulate
            # instead of being discarded one by one.
            return False
        self._last_shares = (accepted, rejected)
        rate = d_rej * 100.0 / total
        if rate <= threshold:
            self._reject_confirm_count = 0
            return False
        self._reject_confirm_count += 1
        if self._reject_confirm_count < int(self.regulation.get(
                "reject_confirm_cycles", 3)):
            return False
        self._rejects_unstable = True
        if (self.performance is not None
                and self.cfg["mode"] not in ("climb", "thermal")):
            self._performance_protect(
                f"high share-rejection rate at {self.freq:.0f} MHz / "
                f"{self.volt:.0f} mV")
        self.alerter.alert(
            self.cfg["name"], "reject_rate",
            f"{rate:.1f}% of shares rejected over "
            f"{self._reject_confirm_count} consecutive intervals "
            f"(last {d_rej}/{total}), chip likely undervolted for "
            f"{self.freq:.0f} MHz", level="WARN")
        return False

    def _thermal_vr_target(self):
        """Configured VR target for thermal mode (None = not used)."""
        target = self.thermal.get("vr_target_temp")
        if target is None:
            return None
        target = float(target)
        return target if target > 0 else None

    def _check_thermal(self, info):
        """Thermal mode: back off when hotter than target + hysteresis.

        Climbing back up is handled by _climb (only below target -
        hysteresis), so the frequency settles around the target. The
        optional VR target (v2.0 thermal profile) regulates the same way
        around the regulator temperature the user chose.
        """
        if self.cfg["mode"] != "thermal":
            return False
        temp = info.get("temp") or 0
        if temp and temp >= (self.thermal["target_temp"]
                             + self.thermal["hysteresis_c"]):
            if (time.monotonic() - self._last_climb
                    < float(self.tuning.get("settle_s", 90))):
                return False
            self._backoff_freq(
                f"thermal: {temp}°C above target "
                f"{self.thermal['target_temp']}°C",
                info=info)
            return True
        vr_target = self._thermal_vr_target()
        vr_temp = info.get("vrTemp")
        if (vr_target is not None and _finite_number(vr_temp)
                and float(vr_temp) >= vr_target
                + float(self.thermal["hysteresis_c"])):
            if (time.monotonic() - self._last_climb
                    < float(self.tuning.get("settle_s", 90))):
                return False
            self._backoff_freq(
                f"thermal: VR {vr_temp}°C above VR target "
                f"{vr_target:.0f}°C",
                info=info)
            return True
        return False

    def _check_cores(self, info=None):
        if not self.watcher:
            return False
        health = self.watcher.health()
        if health.degraded:
            if self._backoffs < int(self.cw_cfg["max_backoffs"]):
                self._backoffs += 1
                # v2.4.4 (review R1-8): capture the running pair BEFORE
                # the voltage revert, so a failed backoff PATCH restores
                # exactly what the miner still runs.
                old_pair = (self.freq, self.volt)
                # a dying core block invalidates the curve claim for the
                # pair that is ACTUALLY running (before any voltage
                # revert): the chip is NOT stable here
                if self.curve is not None:
                    self.curve.mark_unstable(self.freq, self.volt)
                # revert any speculative voltage bump: dead cores are not
                # an undervolt problem, and pushing voltage higher while
                # cores are dying is counterproductive
                self.volt = self._base_volt
                self._ceiling_backoffs = 0
                backed_off = self._backoff_freq(
                    f"silent cores: {health.reason}",
                    info=info)
                if backed_off:
                    # v2.4.4 (review R1-7/R2-5): the budget, the core
                    # window and the alert are consumed only when the
                    # backoff really happened.
                    self.watcher.reset()
                    self.alerter.alert(
                        self.cfg["name"], "silent_cores",
                        f"{health.reason} -> frequency backoff "
                        f"({self._backoffs}/{self.cw_cfg['max_backoffs']})",
                        data={"silent_cores": health.silent_cores[:80]},
                        level="WARN")
                else:
                    self._backoffs -= 1
                    self.freq, self.volt = old_pair
                    # Issue #2 finding 12: WAITING and REFUSED are not
                    # transport failures. Only a real unconfirmed PATCH may
                    # emit the ERROR alert; existing bool callers still see
                    # False for every non-applied result.
                    if backed_off is BackoffResult.FAILED:
                        self.alerter.alert(
                            self.cfg["name"], "silent_cores_backoff_failed",
                            f"{health.reason}: frequency backoff PATCH "
                            "failed; target restored, retrying on the next "
                            "reading",
                            data={"silent_cores": health.silent_cores[:80]},
                            level="ERROR")
            else:
                # Silent cores survived all frequency backoffs. Field
                # reports show that neither voltage bumps nor frequency
                # drops recover such cores: only a reboot does. Try one
                # restart, rate-limited to avoid a restart loop (the
                # miner needs several minutes to boot and refill the
                # core-watch window).
                now = time.monotonic()
                cooldown = float(self.cw_cfg.get(
                    "core_restart_cooldown_s", 1800))
                if now - self._last_core_restart >= cooldown:
                    # v2.4.4 (review R1-9): the alert fires BEFORE the
                    # POST; the cooldown and the backoff budget are
                    # consumed only if the restart request was accepted.
                    self.alerter.alert(
                        self.cfg["name"], "silent_cores_restart",
                        f"{health.reason} after "
                        f"{self.cw_cfg['max_backoffs']} backoffs, "
                        f"restarting miner", level="WARN")
                    if self._restart():
                        self._last_core_restart = now
                        self._backoffs = 0
                    else:
                        self.alerter.alert(
                            self.cfg["name"], "silent_cores_restart_failed",
                            f"{health.reason}: restart request failed; "
                            "cooldown not armed, retrying when the API "
                            "answers",
                            data={"silent_cores":
                                  health.silent_cores[:80]},
                            level="ERROR")
                else:
                    self.alerter.alert(
                        self.cfg["name"], "silent_cores_persist",
                        f"{health.reason} after "
                        f"{self.cw_cfg['max_backoffs']} backoffs, holding at "
                        f"{self.freq:.0f} MHz. Manual check needed.",
                        data={"silent_cores": health.silent_cores[:80],
                          "asic_id": health.asic_id})
            return True
        if getattr(health, "recovered", False):
            self._backoffs = 0
            self._clean_cycles = 0
            self.alerter.alert(self.cfg["name"], "cores_recovered",
                               f"all cores active again ({health.reason})",
                               level="INFO")
        elif health.ok and health.total_results >= int(
                self.cw_cfg["min_results"]):
            # conclusive, fully clean window: rebuild the silent-core
            # backoff budget only. The ceiling backoff counter tracks
            # hashrate scaling failures and must only be reset by a
            # successful climb in _climb(), not by core health: resetting
            # it here caused an infinite backoff/climb oscillation loop
            # when the hashrate hovered around the stability threshold.
            self._clean_cycles += 1
            if self._clean_cycles >= 2 and self._backoffs:
                logger.info("%s: core window clean, silent-core backoff "
                            "budget reset", self.cfg["name"])
                self._backoffs = 0
                self._clean_cycles = 0
        else:
            self._clean_cycles = 0
        return False

    def _expected_hashrate(self, info):
        """Expected hashrate at the current frequency (GH/s).

        Prefer the miner's own `expectedHashrate` from the API: it knows
        the real core count and architecture. Fall back to the configured
        linear model (frequency * gh_per_mhz) when the field is absent.
        """
        api_expected = info.get("expectedHashrate")
        if _finite_number(api_expected) and api_expected > 0:
            return float(api_expected)
        return self.freq * float(self.tuning["gh_per_mhz"])



    def _performance_tuning(self, info):
        """Run the v1.6.4 comparable-window, mean-hashrate policy.

        There is deliberately no speculative voltage-support branch here.
        Candidates use the current voltage or a voltage already proven by
        the learned curve; the only upward voltage move is the v2.2.0
        staircase, applied by _next_probe_pair AFTER a measured rejection.
        """
        # v2.4.4 (review R2-3): release the pair-mismatch hold BEFORE
        # the gate, so a miner back on the target pair resumes tuning in
        # the same cycle, with a visible INFO alert.
        if self._pair_mismatch_hold:
            reported_f = info.get("frequency")
            reported_v = info.get("coreVoltage")
            if (_finite_number(reported_f)
                    and _finite_number(reported_v)
                    and abs(float(reported_f) - float(self.freq)) <= 0.5
                    and abs(float(reported_v) - float(self.volt)) <= 0.5):
                self._pair_mismatch_hold = False
                self._pair_mismatch_streak = 0
                self.alerter.alert(
                    self.cfg["name"], "performance_pair_resumed",
                    f"AxeOS runs the target pair again "
                    f"({self.freq:.0f} MHz / {self.volt:.0f} mV); "
                    "automatic tuning resumed", level="INFO")
        # v2.4.5: confirmed rejects may cross only the pair-mismatch gate.
        # Safety, restart, margin and performance holds keep their priority.
        if (self.cfg["mode"] not in ("climb", "thermal")
                or self._margin_hold or self._post_restart_hold
                or (self._pair_mismatch_hold
                    and not self._rejects_unstable)
                or self.performance.hold):
            return
        missing_safety = [key for key in ("temp", "vrTemp", "power", "voltage")
                          if not _finite_number(info.get(key))]
        if missing_safety:
            self._performance_invalidate(
                "invalid safety telemetry: " + ", ".join(missing_safety))
            return
        now = time.monotonic()
        settle_s = float(self.tuning.get("settle_s", 90))
        if now - self._last_climb < settle_s:
            self._performance_invalidate("waiting for pair to settle")
            return
        pair = (float(self.freq), float(self.volt))
        pair_applied = self.no_apply
        if not pair_applied:
            reported_freq = info.get("frequency")
            reported_volt = info.get("coreVoltage")
            pair_applied = (
                _finite_number(reported_freq)
                and _finite_number(reported_volt)
                and abs(float(reported_freq) - pair[0]) <= 0.5
                and abs(float(reported_volt) - pair[1]) <= 0.5)
        else:
            # Dry-run: no PATCH was sent, so attribute the window to the
            # pair the miner actually runs (reported by AxeOS) instead of
            # blindly trusting the internal target.
            reported_freq = info.get("frequency")
            reported_volt = info.get("coreVoltage")
            if (_finite_number(reported_freq)
                    and _finite_number(reported_volt)
                    and float(reported_freq) > 0
                    and float(reported_volt) > 0):
                pair = (float(reported_freq), float(reported_volt))
        if not pair_applied and self._rejects_unstable:
            # v2.4.5: a restore could raise a genuinely external pair. Use
            # the v2.4.4 protective backoff instead: its reduction base is
            # min(internal, reported) on BOTH axes, so this action cannot
            # raise either reported setting. Confirmed reject evidence stays
            # visible even when the PATCH fails or the cooldown refuses it.
            self._performance_invalidate(
                "high share-rejection rate at mismatched pair")
            self.performance.unstable_pair = pair
            if self.curve is not None:
                self.curve.mark_unstable(*pair)
            reason = ("confirmed high share-rejection rate while AxeOS "
                      "reports a pair different from the target; "
                      "protective backoff")
            applied = self._backoff_freq(reason, info=info)
            if applied:
                # The protective reset cleared the evidence; restore its
                # status marker and forget only the stale mismatch streak.
                # An already latched hold remains until the NEW target is
                # actually reported by AxeOS.
                self.performance.unstable_pair = pair
                self._pair_mismatch_streak = 0
                logger.info(
                    "%s: reject-rate backoff applied despite pair mismatch; "
                    "target %.0f MHz / %.0f mV, mismatch streak reset",
                    self.cfg["name"], self.freq, self.volt)
            if applied or self._pair_mismatch_hold:
                return
        if not pair_applied:
            self._performance_invalidate(
                "actual frequency/voltage do not match target")
            # v2.4.4 (review R2-3): count the consecutive mismatches; at
            # pair_mismatch_hold_cycles the automatic tuning is HELD with
            # an ERROR until the miner runs the target pair again
            # (typical cause: the firmware's own overheat backoff
            # persisting a lower pair in NVS).
            self._pair_mismatch_streak += 1
            required = int(self.tuning.get("pair_mismatch_hold_cycles", 4))
            if (required and self._pair_mismatch_streak >= required
                    and not self._pair_mismatch_hold):
                self._pair_mismatch_hold = True
                self.alerter.alert(
                    self.cfg["name"], "performance_pair_hold",
                    f"AxeOS reports {info.get('frequency')!r} MHz / "
                    f"{info.get('coreVoltage')!r} mV instead of target "
                    f"{pair[0]:.0f} / {pair[1]:.0f} for "
                    f"{self._pair_mismatch_streak} consecutive readings; "
                    "automatic tuning HELD until the miner runs the "
                    "target pair again (or a validated envelope adopts "
                    "the external pair)", level="ERROR")
            else:
                self.alerter.alert(
                    self.cfg["name"], "performance_pair_mismatch",
                    f"AxeOS reports {info.get('frequency')!r} MHz / "
                    f"{info.get('coreVoltage')!r} mV instead of target "
                    f"{pair[0]:.0f} / {pair[1]:.0f}; measurement window "
                    "invalidated and automatic tuning paused",
                    level="WARN")
            return
        self._pair_mismatch_streak = 0
        hashrate, source = pick_hashrate_sample(
            info, require_smoothed=self.performance.require_smoothed)
        expected = self._expected_hashrate(info)
        allow_probe = False
        probe_pair = None
        probe_kind = None
        climb_delay = float(self.tuning.get("climb_interval_s", 300))
        if (now - self._last_climb >= climb_delay
                and (self.freq < self._limit("max_frequency")
                     or self.cfg["mode"] != "thermal")):
            if self.cfg["mode"] == "thermal":
                allow_probe = True
                temp = info.get("temp")
                allow_probe = (
                    _finite_number(temp) and float(temp) <=
                    float(self.thermal["target_temp"])
                    - float(self.thermal["hysteresis_c"]))
                vr_target = self._thermal_vr_target()
                if allow_probe and vr_target is not None:
                    vr_temp = info.get("vrTemp")
                    allow_probe = (
                        _finite_number(vr_temp) and float(vr_temp) <=
                        vr_target - float(self.thermal["hysteresis_c"]))
                if allow_probe:
                    probe_pair, probe_kind = self._next_probe_pair(now, info)
                    if probe_pair is None:
                        allow_probe = False
            else:
                # v2.1.2 climb mode: _next_probe_pair applies the zone
                # gates (frequency probes only below both zone floors,
                # refinement only once a zone is reached). The VR
                # freeze/resume watchdog still gates any frequency
                # ascent; an in-zone voltage refinement is always safe
                # because it can only cool the chip.
                probe_pair, probe_kind = self._next_probe_pair(now, info)
                if probe_pair is None:
                    allow_probe = False
                elif probe_kind == "refine":
                    allow_probe = True
                else:
                    allow_probe = not self._vr_ascent_blocked()
                    if not allow_probe:
                        probe_pair = None
        decision = self.performance.update(
            now, pair, hashrate, source,
            expected_hashrate=expected,
            pair_applied=True,
            rejects_unstable=self._rejects_unstable,
            allow_probe=allow_probe,
            probe_pair=probe_pair,
            probe_kind=probe_kind)
        if decision.message:
            logger.info("%s: %s", self.cfg["name"], decision.message)
        for event in decision.events:
            self.alerter.alert(self.cfg["name"], event.code, event.message,
                               data=event.data, level=event.level)
        if decision.unstable_pair is not None and self.curve is not None:
            self.curve.mark_unstable(*decision.unstable_pair)
        if decision.confirm_pair is not None and self.curve is not None:
            self.curve.confirm(*decision.confirm_pair)
        if decision.apply is None:
            return
        previous_pair = pair
        requested_pair = (float(decision.apply[0]), float(decision.apply[1]))
        self.freq, self.volt = requested_pair
        # v2.3: _apply bundles any fan floor staged this cycle into the
        # same PATCH (frequency + fan, one request).
        applied = self._apply(decision.reason)
        if applied:
            # Issue #2 finding 11: the measurement controller must track the
            # normalized pair actually sent, not the fractional request.
            requested_pair = (float(self.freq), float(self.volt))
            self.performance.note_apply(
                requested_pair, decision.action, True)
            if decision.action == "candidate":
                self._ceiling_backoffs = 0
                # v2.4: a probe ACCEPTED at a rail-limited frequency clears
                # the rail-limited entry for that frequency.
                self._rail_limited.pop(float(requested_pair[0]), None)
            # v2.4.4 (review R1-13): a refinement's dwell (_last_refine)
            # starts only once its PATCH is CONFIRMED; a failed PATCH
            # leaves the selection pending so the next cycle retries it.
            if (probe_kind == "refine"
                    and self._refine_selected is not None):
                self._last_refine = self._refine_selected
                self._refine_selected = None
            return
        self.freq, self.volt = previous_pair
        self.performance.note_apply(
            requested_pair, decision.action, False)
        self.alerter.alert(
            self.cfg["name"], "performance_apply_failed",
            f"could not apply {requested_pair[0]:.0f} MHz / "
            f"{requested_pair[1]:.0f} mV during {decision.action}; "
            "automatic tuning held", level="ERROR")

    def _next_probe_pair(self, now, info=None):
        """v2.1.2: choose the next candidate pair and its probe kind.

        Climb mode is driven by the target zones. While BOTH sensors sit
        below their zone floor (VR < vr_zone_low, ASIC < asic_zone_low)
        the tuner climbs: coarse +freq_step MHz far from the zone, fine
        +fine_freq_step MHz once either sensor reaches
        fine_approach_ratio of its floor, so the zone is entered without
        overshooting it. Once a zone is reached (either sensor at or
        above its floor) climbing stops and the periodic voltage
        refinement (-refine_volt_step mV at the same frequency) takes
        over: it trades a sliver of hashrate for heat and is judged on
        conformity and measurement noise, never on a strict gain.

        Thermal mode keeps the v2.0 behaviour: a due refinement runs
        instead of a frequency probe; near the frequency ceiling the
        refinement step (10 MHz) replaces the exploration step.

        Quietly rejected pairs wait out probe_retry_s before they may be
        probed again at the SAME voltage; in climb mode a rejected
        frequency probe instead steps the voltage up (v2.2.0 staircase),
        and only when no voltage is left does the point hold while
        reference windows continue.

        Returns (pair, kind) with kind in ("coarse", "fine", "refine"),
        or (None, None) when no probe should run this cycle. Voltage is
        never raised speculatively: a frequency probe keeps the current
        voltage (or a curve-proven value for that frequency), and the
        ONLY upward voltage move is the v2.2.0 mrv777 staircase - a
        retry at +climb_volt_step after a measured collapse. Refinement
        only goes down.
        """
        max_freq = self._limit("max_frequency")
        explore_step = int(self.tuning["freq_step"])
        refine_step = int(self.regulation.get("refine_freq_step", 10))
        fine_step = int(self.regulation.get("fine_freq_step", 10))
        volt_step = int(self.regulation.get("refine_volt_step", 10))
        interval = float(self.regulation.get("refine_interval_s", 1800))
        pair = (float(self.freq), float(self.volt))
        # 2.0.1: a voltage refinement (-10 mV) may only start from a point
        # that is currently certified conform. Never chain a new undervolt
        # after a non_conform verdict.
        steady = (self.performance.state == "ready"
                  and self.performance.best_pair == pair
                  and self.performance.conform_pair == pair
                  and self.performance.last_verdict == "conform")
        min_volt = self._limit("min_core_voltage")

        def _refine_due():
            return (steady and now - self._last_refine >= interval
                    and self.volt - volt_step >= min_volt)

        if self.cfg["mode"] == "thermal":
            if _refine_due():
                # v2.4.4 (review R1-13): SELECT the refinement; the dwell
                # timer starts only once the PATCH is confirmed.
                self._refine_selected = now
                return (pair[0], pair[1] - volt_step), "refine"
            if (self.freq + explore_step > max_freq
                    and refine_step < explore_step
                    and self.freq + refine_step <= max_freq):
                step = refine_step
            else:
                step = explore_step
            new_freq = min(self.freq + step, max_freq)
            new_volt = self.volt
            if self.curve is not None:
                target = self.curve.volt_for(new_freq)
                if target is not None and target > new_volt:
                    new_volt = min(
                        float(target), self._limit("max_core_voltage"))
            candidate = (float(new_freq), float(new_volt))
            # Issue #2 finding 4: thermal frequency ascents obey the same
            # VR, rail and measured-rejection gates as climb mode. The
            # protective voltage refinement above returns before these gates.
            if self._vr_ascent_blocked():
                return None, None
            rail_cap = self._rail_cap(now)
            if rail_cap is not None and new_freq >= rail_cap:
                return None, None
            if self.performance.is_on_cooldown(candidate, now):
                return None, None
            kind = "coarse" if step >= explore_step else "fine"
            return candidate, kind

        # v2.1.2 climb mode: zone-driven candidate selection.
        vr = (float(info.get("vrTemp"))
              if info is not None and _finite_number(info.get("vrTemp"))
              else None)
        asic = (float(info.get("temp"))
                if info is not None and _finite_number(info.get("temp"))
                else None)
        vr_zone = float(self.regulation.get("vr_zone_low", 80))
        asic_zone = float(self.regulation.get("asic_zone_low", 60))
        fine_ratio = float(self.regulation.get("fine_approach_ratio", 0.95))
        zone_reached = ((vr is not None and vr >= vr_zone)
                        or (asic is not None and asic >= asic_zone))
        if zone_reached:
            # Target zone: hold point, refine the voltage periodically.
            if not _refine_due():
                return None, None
            candidate = (pair[0], pair[1] - volt_step)
            if self.performance.is_on_cooldown(candidate, now):
                return None, None
            # v2.4.4 (review R1-13): SELECT the refinement; the dwell
            # timer starts only once the PATCH is confirmed.
            self._refine_selected = now
            return candidate, "refine"
        # Below the zone: climb. Fine steps once either sensor gets close
        # to its zone floor, coarse steps otherwise.
        near_zone = ((vr is not None and vr >= vr_zone * fine_ratio)
                     or (asic is not None and asic >= asic_zone * fine_ratio))
        if (self.freq + explore_step > max_freq
                and refine_step < explore_step
                and self.freq + refine_step <= max_freq):
            step = refine_step
        elif near_zone and fine_step < explore_step:
            step = fine_step
        else:
            step = explore_step
        new_freq = min(self.freq + step, max_freq)
        # v2.4 rail-limited memory: while a frequency is rail-limited, no
        # probe above it is proposed and the voltage staircase is not armed.
        rail_cap = self._rail_cap(now)
        if rail_cap is not None and new_freq >= rail_cap:
            # v2.4.4 (review R2-12): the rail cap is EXCLUSIVE: probing AT
            # the rail-limited frequency re-drops the rail. Hold the
            # current frequency (no probe) instead.
            new_freq = self.freq
        if new_freq <= self.freq:
            # v2.4 opt-in: at the frequency cap, explore the voltage upward
            # (+explore_volt_step_mv) but only with a measured rail margin
            # (window min input_v >= explore_voltage_gate_v) and never
            # above max_core_voltage. Same 98% certification as any probe.
            if (bool(self.regulation.get("explore_voltage_at_cap", False))
                    and self.cfg["mode"] == "climb"
                    and not self._vr_ascent_blocked()
                    and self.volt + int(self.regulation.get(
                        "explore_volt_step_mv", 10))
                    <= self._limit("max_core_voltage")
                    and self._rail_window_min is not None
                    and self._rail_window_min >= float(self.regulation.get(
                        "explore_voltage_gate_v", 4.90))):
                cap_pair = (float(self.freq),
                            float(self.volt + int(self.regulation.get(
                                "explore_volt_step_mv", 10))))
                if not self.performance.is_on_cooldown(cap_pair, now):
                    return cap_pair, "cap_volt"
            return None, None
        new_volt = self.volt
        if self.curve is not None:
            # Only a curve-proven voltage may accompany a frequency
            # probe. No speculative support bump is permitted.
            target = self.curve.volt_for(new_freq)
            if target is not None and target > new_volt:
                new_volt = min(
                    float(target), self._limit("max_core_voltage"))
        candidate = (float(new_freq), float(new_volt))
        if self.performance.is_on_cooldown(candidate, now):
            # v2.2.0 mrv777 staircase: a frequency probe rejected for a
            # hashrate collapse / non-conformity (under-voltage) is
            # retried at the SAME frequency with the voltage raised by
            # climb_volt_step, instead of idling out probe_retry_s.
            # Already rejected (freq, volt) pairs are skipped so each
            # retry steps one stair higher (1150 -> 1170 -> 1190...).
            # Gain-only and refinement rejections do not arm the stairs:
            # more voltage would not make a stable-but-slower point any
            # faster, so they keep the plain cooldown.
            # v2.4: while the current frequency is rail-limited the
            # staircase stays disarmed (raising voltage on a starved rail
            # would only deepen the drop).
            if (self._stair_armed(candidate, now)
                    and not (rail_cap is not None and self.freq >= rail_cap)):
                candidate = self._staircase_candidate(new_freq, new_volt,
                                                       now)
                if candidate is None:
                    return None, None
            else:
                return None, None
        kind = "coarse" if step >= explore_step else "fine"
        return candidate, kind

    def _stair_armed(self, pair, now):
        """v2.2.0: true while a quietly rejected pair was rejected for
        under-voltage (collapse / non-conformity) and its cooldown still
        runs - i.e. the voltage staircase may step over it."""
        t = self.performance.stair_pairs.get(
            (float(pair[0]), float(pair[1])))
        return (t is not None
                and (now - t) < self.performance.probe_retry_s)

    def _staircase_candidate(self, freq, volt, now):
        """v2.2.0: walk the voltage up past quietly rejected attempts.

        Mirrors the mrv777 benchmark staircase: a frequency that collapsed
        at the current voltage is retried at volt + climb_volt_step. The
        walk skips (freq, volt) pairs still on their rejection cooldown
        and stops at max_core_voltage; when no voltage is left the caller
        simply holds the conform point (the cooldown then paces the rare
        retries at the ceiling).
        """
        step_v = float(self.regulation.get("climb_volt_step", 20))
        if step_v < 1:
            return None
        max_volt = float(self._limit("max_core_voltage"))
        v = float(volt)
        while v < max_volt - 1e-9:
            v = min(v + step_v, max_volt)
            candidate = (float(freq), float(v))
            if not self.performance.is_on_cooldown(candidate, now):
                return candidate
        return None

    def _tuning_step(self, info):
        """Dispatch to the only supported tuning policy (windowed)."""
        if self.cfg["mode"] == "efficiency":
            self._efficiency(info)
        else:
            self._performance_tuning(info)

    def _efficiency(self, info):
        """Run one efficiency controller step after all watchdogs passed."""
        if (self._margin_hold or self._vr_ascent_blocked()
                or self.efficiency is None
                or (self.performance is not None and self.performance.hold)):
            return
        now = time.monotonic()
        decision = self.efficiency.update(
            now, now - self._last_climb, (self.freq, self.volt),
            info.get("power"), pick_hashrate(info),
            self._expected_hashrate(info))
        if decision.message and not decision.apply:
            logger.info("%s: %s", self.cfg["name"], decision.message)
        for event in decision.events:
            self.alerter.alert(self.cfg["name"], event.code, event.message,
                               data=event.data, level=event.level)
        if decision.apply is None:
            return
        pair = decision.apply
        previous_pair = (self.freq, self.volt)
        previous_base_volt = self._base_volt
        best = self.efficiency.best_pair
        if best is not None:
            # Silent-core backoff must revert to the best confirmed voltage,
            # not to a speculative candidate voltage.
            self._base_volt = float(best[1])
            # the efficiency controller confirmed this pair over a full
            # measurement window: it is curve-grade evidence
            if self.curve is not None:
                self.curve.confirm(best[0], best[1])
        self.freq, self.volt = float(pair[0]), float(pair[1])
        if self._apply(decision.reason, from_efficiency=True):
            self._efficiency_failed_apply = None
            return
        self._efficiency_failed_apply = (pair, previous_pair)
        # v2.4.4 (review R1-12): the miner still runs the previous pair;
        # restore it (and the baseline voltage) instead of jumping to the
        # best pair, which was never re-applied.
        self.freq, self.volt = previous_pair
        self._base_volt = previous_base_volt
        # A failed PATCH gets the same dwell as a successful one, avoiding a
        # tight retry loop against an unresponsive miner.
        self._last_climb = time.monotonic()
        # v2.4.4 (review R1-11): the PATCH never landed (transport), not a
        # measured rejection: the candidate stays eligible.
        self.efficiency.on_apply_failed(confirmed=False)
        self.alerter.alert(
            self.cfg["name"], "efficiency_apply_failed",
            f"could not apply {pair[0]} MHz / {pair[1]} mV; "
            f"{decision.reason}",
            data={"frequency_mhz": pair[0], "core_voltage_mv": pair[1]},
            level="ERROR")

    # ------------------------------------------------------------- status

    # ---------------------------------------------- v2.3 fan management

    def _fan_thresholds(self):
        """ASIC temperatures (C) arming the first and second floor boost."""
        zone = float(self.regulation.get("asic_zone_low", 60))
        return (zone * float(self.regulation.get("fan_boost_ratio_low",
                                                0.90)),
                zone * float(self.regulation.get("fan_boost_ratio_high",
                                                0.95)))

    def _fan_startup_config(self):
        """One-shot firmware fan alignment at tuner startup (v2.3).

        PATCH autofanspeed=1, temptarget=asic_zone_low-1 and
        minFanSpeed=fan_floor_pct so the firmware autofan defends the ASIC
        one degree under the tuner's zone, then verify by re-reading.

        v2.4.4 (review R1-16): a transport-level PATCH failure (or an
        unreadable verification) says nothing about the fan: the
        alignment retries after fan_startup_retry_s instead of disabling
        the floor boosts for the whole run. Only a COHERENT re-read
        showing different values proves the fan fields are not writable
        and disarms the boosts.
        """
        if self._fan_startup_done and self._fan_startup_retry_at is None:
            return
        self._fan_startup_done = True
        self._fan_startup_retry_at = None
        if (not self._fan_active
                or not self.regulation.get("fan_startup_config", True)):
            return
        zone = float(self.regulation.get("asic_zone_low", 60))
        floor = int(round(self._fan_floor))
        # AxeOS exposes temptarget on a 35-66 C slider
        target = int(max(35, min(66, round(zone - 1))))
        fields = {"autofanspeed": 1, "temptarget": target,
                  "minFanSpeed": floor}
        if self.no_apply:
            logger.info("%s: [no-apply] would set fan config %s",
                        self.cfg["name"], fields)
            return
        retry_s = float(self.regulation.get("fan_startup_retry_s", 300))
        if not self.api.patch_fields(fields):
            # v2.4.4 (review R1-16): the PATCH never reached the miner:
            # retry later; the floor boosts stay enabled meanwhile.
            self._fan_startup_retry_at = time.monotonic() + retry_s
            logger.warning("%s: fan config PATCH failed; retrying in "
                           "%.0f s", self.cfg["name"], retry_s)
            return
        check = self.api.get_info()
        if not check:
            # v2.4.4 (review R1-16): unreadable verification (transport):
            # retry, do not disarm the boosts on missing data.
            self._fan_startup_retry_at = time.monotonic() + retry_s
            logger.warning("%s: fan config verification unreadable; "
                           "retrying in %.0f s", self.cfg["name"], retry_s)
            return
        ok = (check.get("autofanspeed") == 1
              and _finite_number(check.get("temptarget"))
              and abs(float(check["temptarget"]) - target) < 0.5
              and _finite_number(check.get("minFanSpeed"))
              and abs(float(check["minFanSpeed"]) - floor) < 0.5)
        if ok:
            logger.info("%s: fan config applied: autofan on, temptarget "
                        "%d C, minFanSpeed %d%% (verified by re-read)",
                        self.cfg["name"], target, floor)
        else:
            logger.warning("%s: fan config not confirmed by the miner "
                           "(read back autofanspeed=%r temptarget=%r "
                           "minFanSpeed=%r); floor boosts disabled this "
                           "run", self.cfg["name"], check.get("autofanspeed"),
                           check.get("temptarget"), check.get("minFanSpeed"))
            self._fan_active = False

    def _fan_evaluate(self, info):
        """Compute the anticipative fan floor for this cycle (v2.3).

        Spec of 24/12/2026:
        - boost: on the FIRST ASIC reading >= 0.90 x asic_zone_low, then
          on the first >= 0.95 x, floor = fan_boost_ratio x the MEASURED
          fanspeed, capped at fan_max_pct. Edge-triggered only (repeating
          it every cycle would compose 20 -> 30 -> 45 -> 67 -> 89), at
          most 2 boosts per climb episode.
        - VR zone: while VR sits in [vr_zone_low, vr_freeze) the VR rule
          PRIMES (validated by hivan): no new ASIC boost is armed and the
          floor decays by fan_vr_decay per cycle until the measured
          fanspeed rises above it again (the firmware autofan takes back
          control), never below the starting floor.
        - return: fan_return_reads consecutive ASIC readings back under
          the first threshold reset the floor to the starting floor and
          re-arm the boosts (new episode).

        The staged floor lands in _fan_pending; a climb probe PATCH in
        the same cycle bundles it (one request), else _fan_flush sends it
        alone after the tuning step.
        """
        if not self._fan_active or self.cfg["mode"] not in ("climb",
                                                            "thermal"):
            return
        temp = info.get("temp")
        vr_raw = info.get("vrTemp")
        if not _finite_number(temp) or temp <= 0:
            return  # never act on a blind sensor
        temp = float(temp)
        vr = float(vr_raw) if _finite_number(vr_raw) else None
        fanspeed_raw = info.get("fanspeed")
        fanspeed = (float(fanspeed_raw) if _finite_number(fanspeed_raw)
                    else None)
        start_floor = float(self.regulation.get("fan_floor_pct", 20))
        max_pct = float(self.regulation.get("fan_max_pct", 89))
        ratio = float(self.regulation.get("fan_boost_ratio", 1.5))
        decay = float(self.regulation.get("fan_vr_decay", 0.30))
        th_low, th_high = self._fan_thresholds()
        vr_zone_low = float(self.regulation.get("vr_zone_low", 80))
        vr_freeze = float(self.regulation.get("vr_freeze", 82))
        in_vr_zone = vr is not None and vr_zone_low <= vr < vr_freeze
        # v2.4: the floor returns to start only when ASIC < fan_return_ratio
        # x asic_zone_low (0.85 x 60 = 51 C), not at the boost threshold
        # (54 C): hysteresis so a hovering ASIC does not flap the floor.
        zone_low = float(self.regulation.get("asic_zone_low", 60))
        ret_th = (float(self.regulation.get("fan_return_ratio", 0.85))
                  * zone_low)
        # v2.4: fan_min_dwell_s blocks DECREASES of the floor for this long
        # after the last change (a boost can still raise it meanwhile).
        dwell = float(self.regulation.get("fan_min_dwell_s", 300))
        now = time.monotonic()

        # v2.4.3 (issue #1): pre-evaluation state, restored by
        # _fan_rollback() when the staged PATCH fails so a boost that
        # never reached the miner is not consumed.
        undo = (self._fan_floor, self._fan_boosts_done,
                self._fan_boost_armed_low, self._fan_boost_armed_high,
                self._fan_below_reads, self._fan_floor_since)
        new_floor = self._fan_floor
        reason = ""
        if in_vr_zone:
            # VR rule primes: ASIC is ignored for the floor while the VR
            # holds its zone; decay until the real fan speed overtakes
            # the floor again, never below the starting floor.
            if fanspeed is None or fanspeed <= self._fan_floor:
                candidate = max(self._fan_floor * (1.0 - decay),
                                start_floor)
                if candidate < self._fan_floor - 0.5:
                    new_floor = candidate
                    reason = (f"VR {vr:.0f}C in target zone: floor "
                              f"decays to {new_floor:.0f}%")
        else:
            armed = False
            if (temp >= th_high and not self._fan_boost_armed_high
                    and self._fan_boosts_done < 2):
                threshold, armed = th_high, True
                self._fan_boost_armed_high = True
                self._fan_boost_armed_low = True
            elif (temp >= th_low and not self._fan_boost_armed_low
                    and self._fan_boosts_done < 2):
                threshold, armed = th_low, True
                self._fan_boost_armed_low = True
            if armed:
                # v2.4.4 (review R2-11): a zero fanspeed reading (fan off
                # or field absent) must not pin the boost at the current
                # floor: fall back to the floor so ratio x floor still
                # raises the fan.
                base = (fanspeed if fanspeed is not None and fanspeed > 0
                        else self._fan_floor)
                boosted = min(max(ratio * base, self._fan_floor), max_pct)
                if boosted > self._fan_floor + 0.5:
                    new_floor = boosted
                    self._fan_boosts_done += 1
                    reason = (f"ASIC {temp:.1f}C >= {threshold:.0f}C: boost "
                              f"{self._fan_boosts_done}/2, floor "
                              f"{new_floor:.0f}%")
            if temp < ret_th:
                self._fan_below_reads += 1
                if (self._fan_below_reads >= int(self.regulation.get(
                        "fan_return_reads", 2))
                        and self._fan_floor > start_floor + 0.5):
                    new_floor = start_floor
                    reason = (f"ASIC back under {ret_th:.0f}C: floor "
                              f"returns to {start_floor:.0f}%")
            else:
                self._fan_below_reads = 0

        # v2.4 fan_min_dwell_s: a floor decrease is blocked while the last
        # change is younger than the dwell; increases (boosts) are exempt.
        if (new_floor < self._fan_floor - 0.5
                and now - self._fan_floor_since < dwell):
            new_floor = self._fan_floor
            reason = ""

        if reason:
            # v2.4.3 (issue #1): keep the pre-evaluation snapshot so a
            # failed PATCH can roll the floor back without consuming the
            # boost.
            self._fan_undo = undo
            # v2.4.3 (issue #1): the boost budget is reset only when the
            # floor really returns to baseline; a dwell-blocked decrease
            # keeps it, so a hovering ASIC cannot buy a third boost.
            if new_floor <= start_floor + 0.5:
                self._fan_boosts_done = 0
                self._fan_boost_armed_low = False
                self._fan_boost_armed_high = False
                self._fan_below_reads = 0
            self._fan_floor = new_floor
            self._fan_floor_since = now
            self._fan_pending = {"minFanSpeed": int(round(new_floor))}
            logger.info("%s: fan floor -> %.0f%% (%s; VR %s C, measured "
                        "fanspeed %.1f%%, fanrpm %s, minFanSpeed %s)",
                        self.cfg["name"], new_floor, reason,
                        f"{vr:.0f}" if vr is not None else "?",
                        fanspeed if fanspeed is not None else -1,
                        info.get("fanrpm"), info.get("minFanSpeed"))

    def _fan_pop_pending(self):
        """Hand the staged fan floor to a probe PATCH (bundled request)."""
        pending = self._fan_pending
        self._fan_pending = None
        return pending

    def _fan_rollback(self):
        """v2.4.3 (issue #1): a failed fan PATCH is unconfirmed.

        The staged floor never reached the miner: restore the previous
        floor and boost budget so the regulation retries on the next
        reading instead of believing a boost that never happened.
        """
        undo = self._fan_undo
        self._fan_undo = None
        if undo is None:
            return
        (self._fan_floor, self._fan_boosts_done,
         self._fan_boost_armed_low, self._fan_boost_armed_high,
         self._fan_below_reads, self._fan_floor_since) = undo
        logger.warning("%s: fan PATCH failed: floor restored to %.0f%% "
                       "(boost not consumed), retrying next cycle",
                       self.cfg["name"], self._fan_floor)

    def _fan_flush(self):
        """Send a staged floor that no probe PATCH absorbed (v2.3)."""
        pending = self._fan_pop_pending()
        if not pending:
            return
        if self.no_apply:
            self._fan_undo = None
            logger.info("%s: [no-apply] would set %s", self.cfg["name"],
                        pending)
            return
        if self.api.patch_fields(pending):
            self._fan_undo = None
            logger.info("%s: fan PATCH applied: %s", self.cfg["name"],
                        pending)
        else:
            self._fan_rollback()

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
                "asic_id": health.asic_id,
                "asics_seen": health.asics_seen,
                "conclusive": health.conclusive,
            }),
            "backoffs": self._backoffs,
            "no_apply": self.no_apply,
            "vr_regulation": {
                "zone": self._vr_zone,
                "vr_freeze_c": float(self.regulation.get("vr_freeze", 82)),
                "vr_unfreeze_c": float(
                    self.regulation.get("vr_unfreeze", 80)),
                "ascent_blocked": self._vr_ascent_blocked(),
                "resume_pending": self._vr_resume_pending,
                "stability_s": (
                    None if self._vr_stable_since is None
                    else round(time.monotonic() - self._vr_stable_since)),
                "cooldown_remaining_s": max(
                    0, int(self._vr_cooldown_until - time.monotonic())),
            },
            # v2.4: rail-limited memory (RAM only) and reject confirmation
            "rail_limited": [
                {"frequency_mhz": freq,
                 "since_s": round(time.monotonic() - rec["ts"]),
                 "rail_drop_v": round(rec["chute"], 3),
                 "rail_v": round(rec["rail_v"], 3)}
                for freq, rec in sorted(self._rail_limited.items())
            ],
            "rail_window_min_v": self._rail_window_min,
            "reject_confirm": {
                "count": self._reject_confirm_count,
                "cycles_required": int(
                    self.regulation.get("reject_confirm_cycles", 3)),
            },
            # v2.4.4 (review R2-3): pair-mismatch hold state, so --status
            # explains why the automatic tuning is paused.
            "pair_mismatch": {
                "hold": self._pair_mismatch_hold,
                "streak": self._pair_mismatch_streak,
                "cycles_required": int(
                    self.tuning.get("pair_mismatch_hold_cycles", 4)),
            },
            "zones_v212": {
                "vr_zone_c": [
                    float(self.regulation.get("vr_zone_low", 80)),
                    float(self.regulation.get("vr_freeze", 82)),
                ],
                "asic_zone_c": [
                    float(self.regulation.get("asic_zone_low", 60)),
                    float(self.regulation.get("asic_zone_high", 62)),
                ],
                "fine_approach_ratio": float(
                    self.regulation.get("fine_approach_ratio", 0.95)),
                "asic_zone_state": self._asic_zone,
                "rejected_pairs": (
                    None if self.performance is None
                    else sorted(self.performance.rejected_pairs)),
            },
            "fan_v23": {
                "enabled": self._fan_active,
                "floor_pct": int(round(self._fan_floor)),
                "boosts_done": self._fan_boosts_done,
                "fanspeed_pct": info.get("fanspeed"),
                "fanrpm": info.get("fanrpm"),
                "min_fan_speed": info.get("minFanSpeed"),
                "temptarget": info.get("temptarget"),
                # v2.4
                "return_ratio": float(
                    self.regulation.get("fan_return_ratio", 0.85)),
                "min_dwell_s": float(
                    self.regulation.get("fan_min_dwell_s", 300)),
                "floor_age_s": (None if self._fan_floor_since == _NEVER
                                else round(time.monotonic()
                                           - self._fan_floor_since)),
            },
            "safe_mode": self._safe_mode_active,
            "safe_configured": bool(
                self.cfg.get("safe", {}).get("frequency") is not None
                and self.cfg.get("safe", {}).get("coreVoltage") is not None),
            "validated_configured": bool(self.validated),
            "validated_range": self.validated,
            "effective_limits": {
                "max_frequency_mhz": self._limit("max_frequency"),
                "max_core_voltage_mv": self._limit("max_core_voltage"),
                "max_vr_temp_c": self.limits["max_vr_temp"],
                "vr_freeze_c": float(
                    self.regulation.get("vr_freeze", 82)),
            },
            "climb_progress": {
                "enabled": bool(self.tuning.get(
                    "climb_progress_enabled", True)),
                "min_gain_ratio": float(self.tuning.get(
                    "climb_min_gain_ratio", 0.01)),
                "hold": self._climb_hold,
                "hold_reason": self._climb_hold_reason,
                "probe": self._climb_probe,
                "best_pair": self._best_climb_pair,
                "best_hashrate_ghs": self._best_climb_hashrate,
                "post_restart_hold": self._post_restart_hold,
                "post_restart_restore_pending": self._restart_restore_pending,
                "post_restart_healthy_samples": self._post_restart_healthy,
            },
            "efficiency": (None if self.efficiency is None
                           else self.efficiency.status()),
            "performance": (None if self.performance is None
                            else self.performance.status()),
            "autonomy": self.autonomy.status(time.monotonic()),
            "hashrate_watchdog": self.hashrate_watchdog.status(),
            "vcurve": (None if self.curve is None
                       else self.curve.summary()),
            "log_stream_connected": bool(
                self.stream and self.stream.connected_at),
        }
        self._last_status = payload
        self.alerter.update_status(self.cfg["name"], payload)
        self.history.write(info, payload)
        return payload

    # ------------------------------------------------------------- main loop

    def _pair_within_hard_limits(self, freq, volt):
        """v2.4.6 (garde-fou D-02, contrat M-01 acté par hivan le 31/12) :
        le couple rapporté est-il dans les limites dures configurées
        (bornes matérielles, pas l'enveloppe validée optionnelle) ?"""
        return (float(self.limits["min_frequency"]) <= freq
                <= float(self.limits["max_frequency"])
                and float(self.limits["min_core_voltage"]) <= volt
                <= float(self.limits["max_core_voltage"]))

    def _initialize_base(self, info):
        """Choose the startup baseline without adopting an unsafe pair.

        Return False only when a required hold-mode PATCH is unconfirmed.
        The caller keeps the baseline pending and retries on a later valid
        reading. Other early returns complete initialization deliberately.
        """
        # An actual pair outside the validated envelope always wins over
        # adoption, snapshot restoration and hold-mode startup.
        if self._check_validated(info):
            self._base_initialized = True
            return True
        restored = False
        if self.global_cfg.get("restore_on_start"):
            restored = self._restore_snapshot()
            if restored:
                violation = pair_violation(self.freq, self.volt,
                                           self.validated)
                if violation:
                    self._validated_fallback(f"snapshot {violation}")
                    self._base_initialized = True
                    return True
                # baseline voltage follows the restored value, not the config
                self._base_volt = self.volt
                self._apply("restored snapshot")
        if not restored:
            # v2.4.6 (contrat M-01 et garde-fou D-02 actés par hivan le
            # 31/12) : en climb/thermal, un couple rapporté hors limites
            # dures configurées n'est pas adopté ; l'initialisation reste
            # en attente (return False) au lieu d'adopter une paire externe
            # au-dessus des limites.
            pair = _valid_reported_pair(info)
            if (pair is not None
                    and self.cfg["mode"] in ("climb", "thermal")
                    and not self._pair_within_hard_limits(*pair)):
                return False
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
            target_f = float(self.cfg["start"]["frequency"])
            target_v = float(self.cfg["start"]["coreVoltage"])
            if not restored:
                # v2.4.6 (audit 31/12, B-01) : le réessai de la baseline
                # hold ne doit jamais remonter le couple après un recul
                # protecteur. Sans instantané, self.freq/self.volt reflètent
                # à ce stade la paire rapportée (déjà abaissée par un
                # backoff le cas échéant) : la cible de config est bornée à
                # ce niveau sur les deux axes, aucun PATCH ascendant ne peut
                # annuler un recul. Avec instantané, comportement inchangé.
                target_f = min(target_f, self.freq)
                target_v = min(target_v, self.volt)
            self.freq, self.volt = target_f, target_v
            self._base_volt = self.volt
            self._base_initialized = self._apply("hold mode baseline")
            return self._base_initialized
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
        self._base_initialized = True
        return True

    def _run(self):
        logger.info("%s: tuner starting (%s mode%s)",
                    self.cfg["name"], self.cfg["mode"],
                    ", NO-APPLY: decisions logged, nothing sent"
                    if self.no_apply else "")

        if self.watcher:
            self.stream = LogStream(
                self.cfg["ip"], password=self.cfg.get("password"),
                on_result=lambda asic, core, sub: self.watcher.add(
                    core, asic_id=asic),
                name=f"log-{self.cfg['name']}",
                ws_path=str(self.global_cfg.get("api", {}).get(
                    "ws_path", "/api/ws")))
            self.stream.start()

        # Keep the configured values as inert targets until a valid pair is
        # readable. The first valid loop reading initializes an offline base.
        startup_info = self.api.get_info()
        if _valid_reported_pair(startup_info) is not None:
            self._base_initialized = \
                self._initialize_base(startup_info) is not False
        # v2.3: align the firmware fan once (autofan on, temptarget just
        # under the ASIC zone, starting floor) before the loop starts.
        self._fan_startup_config()

        sample_s = float(self.tuning.get("sample_interval_s", 15))
        self._state = "running"
        while not self._halt.is_set():
            info = self.api.get_info()
            if info is None:
                self._api_failures += 1
                # v2.4: the next reject interval overlaps this outage and
                # must be ignored by the reject-confirmation counter
                self._reject_outage_pending = True
                now = time.monotonic()
                if self.efficiency is not None:
                    # Never average samples across an API outage.
                    self._reset_efficiency()
                self._performance_reset()
                if (self.autonomy.enabled
                        and self.autonomy.state == "recovery"):
                    # An outage breaks the required continuous stable period.
                    self.autonomy.update(now, False)
                    self._autonomy_unstable_since = now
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
                    # v2.4.4 (review R2-9): re-arm the zombie tracking so
                    # a later outage can raise miner_zombie again.
                    self.alerter.note_reachable(self.cfg["name"])
                    self.hashrate_watchdog.reset(
                        now=time.monotonic(), grace=True)
                    if self.efficiency is not None:
                        # Require a fresh post-outage settle and measurement
                        # window before considering another candidate.
                        self._last_climb = time.monotonic()
                        self._reset_efficiency()
                    if self.performance is not None:
                        self._last_climb = time.monotonic()
                        self._performance_reset()
                self._unreachable_since = None
                self._last_safe_attempt = None
                self._safe_mode_active = False
                if was_safe:
                    logger.info("%s: tuning resumes from the safe preset",
                                self.cfg["name"])
                self._state = "running"
                self._api_failures = 0
                # Issue #2: initialization shares the normal protection and
                # recovery pipeline. Only baseline adoption/synchronization
                # and tuning are gated below; watchdogs, post-restart recovery
                # and autonomy must keep running while initialization retries.
                initializing = not self._base_initialized
                pair = None
                if initializing:
                    pair = _valid_reported_pair(info)
                    if pair is not None:
                        self._last_reported_pair = pair
                # v2.4: a drop in uptimeSeconds means the miner rebooted;
                # RAM-only memories (rail-limited) reset with it
                uptime = info.get("uptimeSeconds")
                if _finite_number(uptime):
                    uptime = float(uptime)
                    if (self._last_uptime is not None
                            and uptime < self._last_uptime):
                        if self._rail_limited:
                            logger.info(
                                "%s: miner restarted (uptime %.0f s < "
                                "%.0f s): rail-limited memory cleared",
                                self.cfg["name"], uptime, self._last_uptime)
                        self._rail_limited.clear()
                        # v2.4.4 (review R1-2/R2-2): the uptime drop
                        # CONFIRMS a requested restart; arm the recovery
                        # (restore start pair + hold) only now.
                        if self._restart_requested_at is not None:
                            self._confirm_restart_recovery()
                        elif not (self._restart_restore_pending
                                  or self._post_restart_hold):
                            # v2.4.5: any other reboot adopts the pair the
                            # card actually runs before tuning resumes. An
                            # active protective recovery is never replaced.
                            self._resync_reported_pair_after_reboot(
                                info, self._last_uptime, uptime)
                    self._last_uptime = uptime
                # v2.4.4 (review R1-2/R2-2): a restart request that never
                # rebooted the miner is not a restart: after
                # restart_confirm_s without an uptime drop, alert and let
                # tuning continue instead of waiting for a restore that
                # will never come.
                if (self._restart_requested_at is not None
                        and not self._restart_restore_pending):
                    confirm_s = float(self.tuning.get("restart_confirm_s",
                                                      300))
                    if (time.monotonic() - self._restart_requested_at
                            >= confirm_s):
                        elapsed = int(time.monotonic()
                                      - self._restart_requested_at)
                        self._restart_requested_at = None
                        self.alerter.alert(
                            self.cfg["name"], "restart_not_confirmed",
                            f"restart requested {elapsed}s ago but the "
                            "miner never restarted (uptime unchanged); "
                            "tuning continues without waiting for a "
                            "restore", level="WARN")
                # v2.4.4 (review R1-5): remember the last pair the miner
                # REPORTED; a protective backoff without a current reading
                # falls back to it instead of refusing.
                reported_f = info.get("frequency")
                reported_v = info.get("coreVoltage")
                if (_finite_number(reported_f)
                        and float(reported_f) > 0
                        and _finite_number(reported_v)
                        and float(reported_v) > 0):
                    self._last_reported_pair = (float(reported_f),
                                               float(reported_v))
                # v2.4.4 (review R1-16): retry the startup fan alignment
                # once its retry timer expires (a transport failure or an
                # unreadable verification disabled nothing).
                if (self._fan_startup_retry_at is not None
                        and time.monotonic() >= self._fan_startup_retry_at):
                    self._fan_startup_config()
                self._maybe_autodetect_cores(info)
                self._bind_curve_identity(info)
                # A protective restart always returns to the configured start
                # pair before any adoption, safety tuning or climb decision.
                acted = self._restore_start_after_restart()
                post_restart_blocked = False
                safety_checked = False
                if not acted and self._post_restart_hold:
                    # Recovery gate comes before adoption, hang handling and
                    # protective restarts. Only thermal/electrical safety may
                    # act while the gate is closed; a safety backoff also
                    # lowers the target that the gate will verify.
                    acted = self._check_safety(info)
                    safety_checked = True
                    if not acted:
                        post_restart_blocked = \
                            self._post_restart_tuning_blocked(info)
                # Hard safety always wins over envelope fallback: a safe
                # preset must never raise a pair while the chip is still hot.
                if (not acted and not post_restart_blocked
                        and not safety_checked):
                    acted = self._check_safety(info)
                    safety_checked = True
                # Reject external/out-of-envelope settings before any tuning,
                # but never adopt an old external pair during recovery.
                if (not acted and not post_restart_blocked
                        and not self._post_restart_hold):
                    acted = self._check_validated(info)
                efficiency_blocked = False
                rejects_checked = False
                if (not acted and not post_restart_blocked
                        and not self._post_restart_hold and not initializing):
                    if self.cfg["mode"] == "efficiency":
                        # Current reject evidence must be known before an
                        # upward floor recovery. Other modes keep their
                        # historical watchdog ordering below.
                        self._check_rejects(info)
                        rejects_checked = True
                        # Efficiency has its own external-pair synchronizer:
                        # running the legacy synchronizer first could erase
                        # the uncertain-PATCH marker after the settle dwell.
                        efficiency_blocked = self._sync_efficiency_pair(info)
                    else:
                        self._sync_validated_pair(info)
                if not acted and not post_restart_blocked:
                    acted = self._check_hang(info)
                # share-rejection watchdog: pure signal, feeds _climb
                if not rejects_checked:
                    self._check_rejects(info)
                if not acted and not post_restart_blocked:
                    acted = self._protective_checks(info)
                if (not acted and not post_restart_blocked
                        and not efficiency_blocked and not initializing):
                    # v2.3: evaluate the anticipative fan floor first so
                    # a probe PATCH in this same cycle can bundle it.
                    self._fan_evaluate(info)
                    self._tuning_step(info)
                elif acted and self.efficiency is not None:
                    # Any watchdog action, including a sensor freeze or a
                    # failed backoff/restart, invalidates the current search.
                    # An efficiency_blocked pause has already been handled by
                    # _sync_efficiency_pair and must retain its PATCH marker.
                    self._reset_efficiency()
                if (not acted and not post_restart_blocked
                        and not initializing):
                    # A staged floor that no probe PATCH absorbed is sent
                    # as its own small PATCH (fan fields only).
                    self._fan_flush()
                acted = self._autonomy_update(info, acted, time.monotonic())
                if initializing:
                    # A watchdog action, recovery gate or protective hold wins
                    # over baseline adoption for this cycle. Initialization
                    # remains pending and is retried on a later safe cycle.
                    protected_hold = (
                        self._margin_hold or self._vr_ascent_blocked()
                        or self._asic_zone != "ok" or self._rejects_unstable
                        or self._pair_mismatch_hold
                        or (self.performance is not None
                            and self.performance.hold))
                    if not acted and not post_restart_blocked \
                            and pair is not None:
                        # v2.4.6 (contrat M-01 acté par hivan le 31/12) :
                        # en climb/thermal sans restore_on_start ni enveloppe
                        # validée, _initialize_base n'envoie aucun PATCH ;
                        # l'adoption sans écriture est donc autorisée même
                        # sous verrou thermique (bornée aux limites dures
                        # dans _initialize_base). Avec instantané ou
                        # enveloppe, et en hold/efficiency, les PATCH
                        # restent subordonnés aux verrous (protected_hold).
                        write_free = (
                            self.cfg["mode"] in ("climb", "thermal")
                            and not self.global_cfg.get("restore_on_start")
                            and not self.validated)
                        if write_free or not protected_hold:
                            self._base_initialized = \
                                self._initialize_base(info) is not False
                    self._state = "initializing"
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
