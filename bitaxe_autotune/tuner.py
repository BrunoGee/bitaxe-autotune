"""Per-miner tuning thread.

Four modes:
  climb      - default windowed policy compares complete smoothed-hashrate
               windows by mean GH/s and restores the best measured pair after
               a worse candidate. v1.7.0 autonomy can recover through an
               explicit safe pair; otherwise protective events keep the
               v1.6.4 manual latch. performance.policy="legacy" keeps the
               pre-1.6.4 algorithm.
  thermal    - regulate frequency around a target chip temperature.
  hold       - keep fixed settings, watchdogs only.
  efficiency - minimise measured J/TH with reversible frequency/voltage steps
               and an optional J/TH ceiling.

In every mode the watchdogs stay active: chip/VR temperature ceilings,
power cap, 5V input rail, frozen/low hashrate, silent hash domains and
silent-core detection via the WebSocket log stream. Low-hashrate/domain
restarts use boot/cooldown suppression fed by every successful restart; the
legacy hang/CoreWatcher policies keep their own timing. Daily JSONL history
uses an explicit secret-free whitelist. An optional per-miner ``validated``
envelope bounds every target and rejects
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
        self.hashrate_watchdog = HashrateWatchdog(
            miner_cfg.get("hashrate_watchdog"))
        self.history = HistoryWriter(global_cfg, miner_cfg["name"])
        self.efficiency = None
        self.performance_cfg = miner_cfg.get("performance", {})
        self.regulation = miner_cfg.get("regulation") or {}
        self.performance = None
        if self.performance_cfg.get("policy", "windowed") == "windowed":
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
                    self.regulation.get("collapse_ratio", 0.85)))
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
        self._vr_cooldown_until = _NEVER
        # v2.0 background refinement (affinage): one candidate at a time.
        self._last_refine = _NEVER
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
        if frequency is None or voltage is None:
            return None
        return float(frequency), float(voltage)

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
        self.freq, self.volt = previous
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

    def _autonomy_intervene(self, reason):
        self.autonomy.require_intervention(reason)
        if self.performance.hold:
            self.performance.hold_reason = f"intervention required: {reason}"
            self._performance_invalidate(reason)
        else:
            self.performance.protect(f"intervention required: {reason}")
            self.performance.hold_reason = f"intervention required: {reason}"
        logger.error("%s: INTERVENTION REQUIRED: %s", self.cfg["name"], reason)
        self.alerter.alert(self.cfg["name"], "autonomy_intervention", reason,
                           level="ERROR")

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

    def _remember_best_climb(self, hashrate):
        """Remember the highest-hashrate settled, stable pair this run."""
        if not self.tuning.get("climb_progress_enabled", True):
            return
        pair = (float(self.freq), float(self.volt))
        if (self._best_climb_pair is None
                or hashrate > self._best_climb_hashrate):
            self._best_climb_pair = pair
            self._best_climb_hashrate = float(hashrate)

    def _apply(self, reason, from_efficiency=False):
        """Apply current freq/volt targets (live, no reboot)."""
        # Every adjustment invalidates partial legacy and windowed measurements.
        # The controller records the new candidate/restore state after the PATCH.
        self._climb_probe = None
        self._performance_invalidate("frequency/voltage adjustment")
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
            if self._post_restart_hold:
                self._post_restart_target = (self.freq, self.volt)
            logger.info("%s: [no-apply] would set %.0f MHz / %.0f mV (%s)",
                        self.cfg["name"], self.freq, self.volt, reason)
            return True
        if self.api.patch_settings(self.volt, self.freq):
            self._save_snapshot()
            self._last_climb = time.monotonic()
            if self._post_restart_hold:
                # A safety backoff during the hold lowers the recovery target;
                # a later mismatch must reapply this safe pair, not raise the
                # miner back to the original start pair.
                self._post_restart_target = (self.freq, self.volt)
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
        self._climb_probe = None
        self._performance_reset()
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
        """Restart the miner, unless rehearsing; share restart suppression."""
        if self.efficiency is not None:
            self._reset_efficiency()
        # A protective restart is not a release condition for the v1.6.4 latch.
        self._performance_protect("protective miner restart requested")
        if self.no_apply:
            logger.info("%s: [no-apply] would restart miner",
                        self.cfg["name"])
            result = True
        else:
            result = self.api.restart()
        if result:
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
        return result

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

    def _backoff_freq(self, reason):
        # Any protective backoff latches the new policy before changing pair.
        # The best historical pair is retained for status, never auto-restored.
        self._performance_protect(f"protective backoff: {reason}")
        step = float(self.cw_cfg.get("backoff_freq_step",
                                     self.tuning["freq_step"]))
        new_freq = max(self._limit("min_frequency"), self.freq - step)
        # Bring the voltage down with the frequency: an inherited overvolt
        # at a reduced frequency is wasteful and can itself destabilise
        # the chip. If the curve has a confirmed-stable voltage for the
        # new frequency, drop straight to it (immediate power/heat cut);
        # otherwise converge toward the start voltage step by step.
        start_volt = float(self.cfg["start"]["coreVoltage"])
        curve_volt = (self.curve.volt_for(new_freq)
                      if self.curve is not None else None)
        if curve_volt is not None and curve_volt < self.volt:
            self.volt = max(curve_volt, start_volt)
        elif self.volt > start_volt:
            self.volt = max(self.volt - int(self.tuning["volt_step"]),
                            start_volt)
        self.freq = new_freq
        return self._apply(reason)

    def _vr_ascent_blocked(self):
        """v2.0: true while the VR regulation freezes any ascent.

        Orange zone, post-red resume wait and anti-oscillation cooldown all
        hold the current pair; descents and other watchdogs stay active.
        """
        return (self._vr_freeze_hold or self._vr_resume_pending
                or time.monotonic() < self._vr_cooldown_until)

    def _note_vr_backoff(self):
        """Record a red-zone backoff for the anti-oscillation guard.

        Counts backoffs from the same (freq, volt) pair inside the window;
        reaching anti_osc_reculs latches a long cooldown at the lower step.
        """
        now = time.monotonic()
        window = float(self.regulation.get("anti_osc_window_s", 3600))
        limit = int(self.regulation.get("anti_osc_reculs", 3))
        cooldown = float(self.regulation.get("anti_osc_cooldown_s", 21600))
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
        """
        freeze = float(self.regulation.get("vr_freeze", 82))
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
        self._vr_zone = "green"
        self._vr_freeze_hold = False
        if not self._vr_resume_pending:
            return
        now = time.monotonic()
        required = float(self.regulation.get("resume_stability_s", 1800))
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

    def _margin_backoff(self, code, message, reason):
        """Back off in a soft margin, at most once per settle_s.

        The margin hold blocks climbing and efficiency candidates. During
        the dwell this method returns False so hang, thermal and silent-core
        watchdogs still run.
        """
        self._margin_hold = True
        # Latch on detection, not only when the dwell later permits the PATCH.
        self._performance_protect(reason)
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
            # Red zone: immediate cascade backoff. Voltage is never raised
            # by _backoff_freq; it only drops toward proven curve values.
            self._vr_resume_pending = True
            self._vr_stable_since = None
            self._note_vr_backoff()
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
                f"soft power margin at {power} W")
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
            # require seeing hashrate > 0 again before another zero-hang
            # can fire (avoids a restart loop while the miner reboots)
            self._ever_positive_hashrate = False
            self.alerter.alert(self.cfg["name"], "hang",
                               f"hashrate frozen at {hist[0]} GH/s, "
                               f"restarting miner", level="WARN")
            self._restart()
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
        if self._check_cores():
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
            info = self.api.get_info()
            if not info:
                # unreachable during confirmation: do not restart on
                # missing data, the "hang" may have been a network blip
                return False
            raw = info.get("hashRate")
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return False
            values.append(round(float(raw), 3))
            time.sleep(gap)
        flat = len(set(values)) == 1
        if not flat:
            logger.info("%s: raw hashrate varies %s: miner is stable, "
                        "not hung, holding", self.cfg["name"], values[:3])
        return flat

    def _check_rejects(self, info):
        """Watch the interval share-rejection rate.

        A high rejection rate means the chip computes invalid hashes at
        the current frequency/voltage (typically undervolted for that
        clock): shares are submitted but refused by the pool. The flag
        feeds _climb's voltage-support logic alongside the hashrate
        check; a `reject_rate` alert is emitted (deduplicated by the
        alerter). Returns False: this is a signal, not an action.
        """
        self._rejects_unstable = False
        threshold = float(self.tuning.get("reject_rate_warn_pct", 1.5))
        if threshold <= 0:
            return False
        accepted = info.get("sharesAccepted")
        rejected = info.get("sharesRejected")
        if (isinstance(accepted, bool) or isinstance(rejected, bool)
                or not isinstance(accepted, (int, float))
                or not isinstance(rejected, (int, float))):
            return False
        accepted, rejected = int(accepted), int(rejected)
        if self._last_shares is None or accepted < self._last_shares[0]:
            # first sample, or the cumulative counter went backwards
            # (miner reboot): re-baseline silently
            self._last_shares = (accepted, rejected)
            return False
        d_acc = accepted - self._last_shares[0]
        d_rej = rejected - self._last_shares[1]
        self._last_shares = (accepted, rejected)
        total = d_acc + d_rej
        if total < max(int(self.tuning.get("reject_min_shares", 5)), 1):
            return False  # too few shares in the interval to judge
        rate = d_rej * 100.0 / total
        if rate <= threshold:
            return False
        self._rejects_unstable = True
        if (self.performance is not None
                and self.cfg["mode"] not in ("climb", "thermal")):
            self._performance_protect(
                f"high share-rejection rate at {self.freq:.0f} MHz / "
                f"{self.volt:.0f} mV")
        self.alerter.alert(
            self.cfg["name"], "reject_rate",
            f"{rate:.1f}% of shares rejected in the last interval "
            f"({d_rej}/{total}), chip likely undervolted for "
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
                f"{self.thermal['target_temp']}°C")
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
                f"{vr_target:.0f}°C")
            return True
        return False

    def _check_cores(self):
        if not self.watcher:
            return False
        health = self.watcher.health()
        if health.degraded:
            if self._backoffs < int(self.cw_cfg["max_backoffs"]):
                self._backoffs += 1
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
                    self._last_core_restart = now
                    self._backoffs = 0
                    # _restart() clears the core window for every protective
                    # restart, so do not reset it a second time here.
                    self.alerter.alert(
                        self.cfg["name"], "silent_cores_restart",
                        f"{health.reason} after "
                        f"{self.cw_cfg['max_backoffs']} backoffs, "
                        f"restarting miner", level="WARN")
                    self._restart()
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

    def _evaluate_climb_probe(self, info, hashrate, expected):
        """Judge a frequency step by its measured gain, not by expectation.

        Returns True when the probe is still settling or was just resolved;
        in both cases the caller must not run the legacy support/climb path.
        """
        probe = self._climb_probe
        if probe is None:
            return False
        now = time.monotonic()
        settle = float(self.tuning.get("settle_s", 90))
        if now - self._last_climb < settle:
            return True

        previous_hashrate = float(probe["previous_hashrate"])
        gain_ratio = ((hashrate - previous_hashrate) / previous_hashrate
                      if previous_hashrate > 0 else 0.0)
        min_gain = float(self.tuning.get("climb_min_gain_ratio", 0.01))
        stable = (hashrate >= expected * float(self.tuning["stability_ratio"])
                  and not self._rejects_unstable)
        candidate_pair = (float(self.freq), float(self.volt))
        if stable and gain_ratio >= min_gain:
            # Productive step: keep it and make it the new reference. No new
            # climb happens in this same cycle; the normal dwell still applies.
            self._climb_probe = None
            self._remember_best_climb(hashrate)
            if self.curve is not None:
                self.curve.confirm(self.freq, self.volt)
            logger.info(
                "%s: frequency probe gained %.2f%% (%.1f -> %.1f GH/s), "
                "keeping %.0f MHz / %.0f mV",
                self.cfg["name"], gain_ratio * 100.0, previous_hashrate,
                hashrate, self.freq, self.volt)
            return True

        # Flat, regressing or unstable candidate: never add voltage to rescue
        # it. Restore the best settled pair seen during this tuning run.
        if not stable and self.curve is not None:
            self.curve.mark_unstable(self.freq, self.volt)
        best_pair = probe.get("best_pair") or probe["previous_pair"]
        best_hashrate = probe.get("best_hashrate")
        self.freq, self.volt = float(best_pair[0]), float(best_pair[1])
        self._base_volt = self.volt
        reason = (f"no hashrate gain ({gain_ratio * 100:.2f}% vs required "
                  f"{min_gain * 100:.2f}%), restoring best stable pair")
        applied = self._apply(reason)
        self._climb_hold = True
        self._climb_hold_reason = (
            f"probe {candidate_pair[0]:.0f} MHz / {candidate_pair[1]:.0f} mV "
            f"gave {hashrate:.1f} GH/s vs {previous_hashrate:.1f} GH/s "
            f"previously; restored {self.freq:.0f} MHz / "
            f"{self.volt:.0f} mV")
        self.alerter.alert(
            self.cfg["name"], "climb_no_progress", self._climb_hold_reason
            + ("; climbing held" if applied else
               "; restore PATCH failed, climbing held"),
            data={
                "previous_hashrate_ghs": previous_hashrate,
                "candidate_hashrate_ghs": hashrate,
                "gain_ratio": gain_ratio,
                "required_gain_ratio": min_gain,
                "candidate_pair": candidate_pair,
                "restored_pair": (self.freq, self.volt),
                "best_hashrate_ghs": best_hashrate,
                "restore_applied": applied,
            }, level="WARN" if applied else "ERROR")
        return True

    def _climb(self, info):
        if (self.cfg["mode"] == "hold" or self._margin_hold
                or self._climb_hold or self._vr_ascent_blocked()):
            return
        hashrate = pick_hashrate(info)
        if hashrate is None:
            return
        expected = self._expected_hashrate(info)
        if (self._climb_probe is not None
                and self.tuning.get("climb_progress_enabled", True)):
            self._evaluate_climb_probe(info, hashrate, expected)
            return
        hashrate_unstable = (hashrate
                             < expected * float(self.tuning["stability_ratio"]))
        if hashrate_unstable or self._rejects_unstable:
            # Not scaling with frequency (or hashing invalid shares).
            # Wait at least settle_s between adjustments so the miner has
            # time to stabilise (and the core watcher to gather data)
            # before judging.
            if (time.monotonic() - self._last_climb
                    < float(self.tuning.get("settle_s", 90))):
                return
            # this pair just failed: invalidate any curve point that
            # claimed this frequency stable at or above this voltage
            if self.curve is not None:
                self.curve.mark_unstable(self.freq, self.volt)
            # Climb floor: in climb mode, never descend below the
            # starting frequency (the miner's default or configured
            # start). At the floor, the hashrate being unstable is not
            # an undervolt problem (the start pair is known-good), so
            # do NOT raise voltage. Instead, reduce the voltage toward
            # the start value: an inherited overvolt can itself cause
            # instability, and staying at max voltage at minimum
            # frequency is both wasteful and counterproductive.
            climb_floor = max(
                self._limit("min_frequency"),
                float(self.tuning.get(
                    "climb_floor_frequency",
                    self.cfg["start"]["frequency"])))
            if self.freq <= climb_floor:
                start_volt = float(self.cfg["start"]["coreVoltage"])
                if self.volt > start_volt:
                    self.volt = max(
                        self.volt - int(self.tuning["volt_step"]),
                        start_volt)
                    self._apply(
                        f"at climb floor {climb_floor:.0f} MHz, "
                        f"reducing voltage to {self.volt:.0f} mV "
                        f"(overvolt suspected)")
                else:
                    self.alerter.alert(
                        self.cfg["name"], "climb_floor",
                        f"unstable at climb floor {climb_floor:.0f} "
                        f"MHz / {self.volt:.0f} mV, holding "
                        f"(manual check advised)",
                        data={"hashrate_ghs": hashrate},
                        level="ERROR")
                return
            # above the climb floor: normal support/backoff logic
            cause = (f"{hashrate:.0f} GH/s < {expected:.0f} expected"
                     if hashrate_unstable
                     else "high share-rejection rate")
            if self.volt < self._limit("max_core_voltage"):
                self.volt += int(self.tuning["volt_step"])
                self._apply(f"support: {cause}")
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
                                   f"({cause})")
            return
        # Stable at the current pair. Once the settle window has
        # elapsed the pair has proven itself: feed the learned curve
        # (confirm keeps the LOWEST proven voltage per frequency).
        now = time.monotonic()
        settle_s = float(self.tuning.get("settle_s", 90))
        settled = now - self._last_climb >= settle_s
        if settled:
            if self.curve is not None:
                self.curve.confirm(self.freq, self.volt)
            self._remember_best_climb(hashrate)
        # Divergence correction: stable, but the voltage sits far above
        # the curve's proven value for this exact frequency -> inherited
        # overvolt (e.g. a previous tuning session left 1300 mV at a
        # frequency proven stable at 1150 mV). Drop straight to the
        # proven voltage; instability can never happen because this
        # chip already held this exact pair.
        if self.curve is not None:
            gap_mv = float(self.tuning.get("curve_divergence_gap_mv", 60))
            if gap_mv > 0:
                target = self.curve.volt_for(self.freq)
                if target is not None:
                    # measure the gap against the voltage we would
                    # actually apply (start-voltage floor included):
                    # if the floor prevents a sufficient drop, do
                    # nothing rather than re-PATCHing the same pair
                    # every cycle forever
                    new_volt = max(
                        target, float(self.cfg["start"]["coreVoltage"]))
                    if self.volt - new_volt >= gap_mv:
                        old_volt = self.volt
                        self.volt = new_volt
                        if self._apply(
                                f"curve divergence: {self.freq:.0f} MHz "
                                f"proven stable at {target:.0f} mV, "
                                f"dropping from {old_volt:.0f} mV"):
                            # The lower voltage is curve-proven at this exact
                            # frequency; do not later restore the overvolt.
                            self._best_climb_pair = (float(self.freq),
                                                     float(self.volt))
                            self._best_climb_hashrate = float(hashrate)
                        return
        if self.cfg["mode"] == "thermal":
            # only climb when clearly cooler than the target band
            temp = info.get("temp") or 0
            if not temp or temp > (self.thermal["target_temp"]
                                   - self.thermal["hysteresis_c"]):
                return
            vr_target = self._thermal_vr_target()
            vr_temp = info.get("vrTemp")
            if (vr_target is not None
                    and (not _finite_number(vr_temp)
                         or float(vr_temp) > vr_target
                         - float(self.thermal["hysteresis_c"]))):
                return
        climb_delay = float(self.tuning["climb_interval_s"])
        if self.tuning.get("climb_progress_enabled", True):
            # A probe always gets a full measurement window, even if the user
            # configured a shorter climb interval.
            climb_delay = max(climb_delay, settle_s)
        if (now - self._last_climb >= climb_delay
                and self.freq < self._limit("max_frequency")):
            previous_pair = (float(self.freq), float(self.volt))
            self._remember_best_climb(hashrate)
            self.freq = min(self.freq + int(self.tuning["freq_step"]),
                            self._limit("max_frequency"))
            # jump straight to the curve's proven voltage for the new
            # frequency instead of stepping up 20 mV per cycle: one
            # adjustment instead of three, and no unstable intermediate
            if self.curve is not None:
                target = self.curve.volt_for(self.freq)
                if target is not None and target > self.volt:
                    self.volt = min(
                        target, self._limit("max_core_voltage"))
            applied = self._apply(
                f"stable at {hashrate:.0f} GH/s, climbing from "
                f"{previous_pair[0]:.0f} MHz")
            if not applied:
                self.freq, self.volt = previous_pair
                return
            # Only a successful climb resets the ceiling backoff counter.
            self._ceiling_backoffs = 0
            if self.tuning.get("climb_progress_enabled", True):
                self._climb_probe = {
                    "previous_pair": previous_pair,
                    "previous_hashrate": float(hashrate),
                    "candidate_pair": (float(self.freq), float(self.volt)),
                    "best_pair": (self._best_climb_pair or previous_pair),
                    "best_hashrate": (self._best_climb_hashrate
                                      if self._best_climb_hashrate is not None
                                      else float(hashrate)),
                }

    def _performance_tuning(self, info):
        """Run the v1.6.4 comparable-window, mean-hashrate policy.

        There is deliberately no voltage-support branch here. Candidates use
        the current voltage or a voltage already proven by the learned curve.
        """
        if self.performance is None:
            self._climb(info)
            return
        if (self.cfg["mode"] not in ("climb", "thermal")
                or self._margin_hold or self._post_restart_hold
                or self._vr_ascent_blocked()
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
        if not pair_applied:
            self._performance_invalidate(
                "actual frequency/voltage do not match target")
            self.alerter.alert(
                self.cfg["name"], "performance_pair_mismatch",
                f"AxeOS reports {info.get('frequency')!r} MHz / "
                f"{info.get('coreVoltage')!r} mV instead of target "
                f"{pair[0]:.0f} / {pair[1]:.0f}; measurement window "
                "invalidated and automatic tuning paused",
                level="WARN")
            return
        hashrate, source = pick_hashrate_sample(
            info, require_smoothed=self.performance.require_smoothed)
        expected = self._expected_hashrate(info)
        allow_probe = False
        probe_pair = None
        climb_delay = float(self.tuning.get("climb_interval_s", 300))
        if (now - self._last_climb >= climb_delay
                and self.freq < self._limit("max_frequency")):
            allow_probe = True
            if self.cfg["mode"] == "thermal":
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
                probe_pair = self._next_probe_pair(now)
        decision = self.performance.update(
            now, pair, hashrate, source,
            expected_hashrate=expected,
            pair_applied=True,
            rejects_unstable=self._rejects_unstable,
            allow_probe=allow_probe,
            probe_pair=probe_pair)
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
        applied = self._apply(decision.reason)
        if applied:
            self.performance.note_apply(
                requested_pair, decision.action, True)
            if decision.action == "candidate":
                self._ceiling_backoffs = 0
            return
        self.freq, self.volt = previous_pair
        self.performance.note_apply(
            requested_pair, decision.action, False)
        self.alerter.alert(
            self.cfg["name"], "performance_apply_failed",
            f"could not apply {requested_pair[0]:.0f} MHz / "
            f"{requested_pair[1]:.0f} mV during {decision.action}; "
            "automatic tuning held", level="ERROR")

    def _next_probe_pair(self, now):
        """v2.0: choose the next candidate pair.

        Priority: a due background voltage refinement (lower voltage at
        the same frequency, J/TH gain) runs INSTEAD of a frequency probe;
        near the frequency ceiling the refinement step (10 MHz) replaces
        the exploration step (25 MHz). Voltage is never raised except to
        a curve-proven value for a higher frequency (unchanged v1.7
        behaviour); refinement only goes down, and every candidate still
        faces a full conformity-verdict window before being kept.
        """
        max_freq = self._limit("max_frequency")
        explore_step = int(self.tuning["freq_step"])
        refine_step = int(self.regulation.get("refine_freq_step", 10))
        volt_step = int(self.regulation.get("refine_volt_step", 10))
        interval = float(self.regulation.get("refine_interval_s", 1800))
        pair = (float(self.freq), float(self.volt))
        steady = (self.performance.state == "ready"
                  and self.performance.best_pair == pair
                  and (self.performance.conform_pair in (None, pair)))
        min_volt = self._limit("min_core_voltage")
        if (steady and now - self._last_refine >= interval
                and self.volt - volt_step >= min_volt):
            self._last_refine = now
            return (pair[0], pair[1] - volt_step)
        if (self.freq + explore_step > max_freq
                and refine_step < explore_step
                and self.freq + refine_step <= max_freq):
            step = refine_step
        else:
            step = explore_step
        new_freq = min(self.freq + step, max_freq)
        new_volt = self.volt
        if self.curve is not None:
            # Only a curve-proven voltage may accompany a frequency
            # probe. No speculative support bump is permitted.
            target = self.curve.volt_for(new_freq)
            if target is not None and target > new_volt:
                new_volt = min(
                    float(target), self._limit("max_core_voltage"))
        return (float(new_freq), float(new_volt))

    def _tuning_step(self, info):
        """Dispatch to the explicit legacy or default windowed policy."""
        if self.cfg["mode"] == "efficiency":
            self._efficiency(info)
        elif self.performance is not None and self.cfg["mode"] in (
                "climb", "thermal"):
            self._performance_tuning(info)
        else:
            self._climb(info)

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
                "asic_id": health.asic_id,
                "asics_seen": health.asics_seen,
                "conclusive": health.conclusive,
            }),
            "backoffs": self._backoffs,
            "no_apply": self.no_apply,
            "vr_regulation": {
                "zone": self._vr_zone,
                "vr_freeze_c": float(self.regulation.get("vr_freeze", 82)),
                "ascent_blocked": self._vr_ascent_blocked(),
                "resume_pending": self._vr_resume_pending,
                "stability_s": (
                    None if self._vr_stable_since is None
                    else round(time.monotonic() - self._vr_stable_since)),
                "cooldown_remaining_s": max(
                    0, int(self._vr_cooldown_until - time.monotonic())),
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
                on_result=lambda asic, core, sub: self.watcher.add(
                    core, asic_id=asic),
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
                # Reject external/out-of-envelope settings before any tuning,
                # but never adopt an old external pair during recovery.
                if (not acted and not post_restart_blocked
                        and not self._post_restart_hold):
                    acted = self._check_validated(info)
                efficiency_blocked = False
                if (not acted and not post_restart_blocked
                        and not self._post_restart_hold):
                    if self.cfg["mode"] == "efficiency":
                        # Efficiency has its own external-pair synchronizer:
                        # running the legacy synchronizer first could erase
                        # the uncertain-PATCH marker after the settle dwell.
                        efficiency_blocked = self._sync_efficiency_pair(info)
                    else:
                        self._sync_validated_pair(info)
                if not acted and not post_restart_blocked and not safety_checked:
                    acted = self._check_safety(info)
                if not acted and not post_restart_blocked:
                    acted = self._check_hang(info)
                # share-rejection watchdog: pure signal, feeds _climb
                self._check_rejects(info)
                if not acted and not post_restart_blocked:
                    acted = self._protective_checks(info)
                if (not acted and not post_restart_blocked
                        and not efficiency_blocked):
                    self._tuning_step(info)
                elif acted and self.efficiency is not None:
                    # Any watchdog action, including a sensor freeze or a
                    # failed backoff/restart, invalidates the current search.
                    # An efficiency_blocked pause has already been handled by
                    # _sync_efficiency_pair and must retain its PATCH marker.
                    self._reset_efficiency()
                acted = self._autonomy_update(info, acted, time.monotonic())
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
