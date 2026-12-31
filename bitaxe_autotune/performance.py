"""Windowed hashrate-maximising policy introduced in v1.6.4.

A pair is eligible only after its frequency and voltage have remained applied
for a complete measurement window. The objective is the highest arithmetic
mean of smoothed GH/s over comparable windows, not a flat instantaneous
hashrate. Protective actions latch tuning until a deliberate tuner restart or
bounded autonomous recovery; watchdogs remain independent and continue to run
in the tuner thread.
"""

import math
import statistics
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

Pair = Tuple[float, float]


def _finite_positive(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (OverflowError, ValueError):
        return False


def pick_hashrate_sample(info: Dict[str, Any], require_smoothed: bool = True):
    """Return ``(GH/s, source)`` without silently mixing measurement sources.

    A present but invalid 1-minute field invalidates the sample rather than
    falling back to a noisier or different window. Instantaneous hashrate is
    available only when ``require_smoothed`` is explicitly false.
    """
    groups = (
        (("hashRate_1m", "hashRate1m"), "1m"),
        (("hashRate_10m", "hashRate10m"), "10m"),
    )
    for keys, source in groups:
        present = [key for key in keys if key in info]
        if not present:
            continue
        value = info.get(present[0])
        if _finite_positive(value):
            return float(value), source
        return None, None
    if not require_smoothed and _finite_positive(info.get("hashRate")):
        return float(info["hashRate"]), "instant"
    return None, None


@dataclass(frozen=True)
class Event:
    code: str
    message: str
    level: str = "INFO"
    data: Dict[str, Any] = field(default_factory=dict)


def event_data(pair: Pair, result=None) -> Dict[str, Any]:
    """v2.4.2: event payload for the alerting layer.

    Keeps the window measurement (when given) and adds the WINDOW pair the
    verdict belongs to, so alerts.py can prefix the pair to the alert body
    only when it differs from the applied pair (during a probe). The pair
    is removed from the message bodies themselves: the Setup line already
    shows the applied pair, no duplication.
    """
    data = dict(result.to_dict()) if result is not None else {}
    data["window_frequency_mhz"] = float(pair[0])
    data["window_core_voltage_mv"] = float(pair[1])
    return data


@dataclass
class Decision:
    apply: Optional[Pair] = None
    action: str = ""
    reason: str = ""
    message: str = ""
    events: List[Event] = field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    confirm_pair: Optional[Pair] = None
    unstable_pair: Optional[Pair] = None


@dataclass(frozen=True)
class WindowResult:
    pair: Pair
    average_ghs: float
    minimum_ghs: float
    maximum_ghs: float
    expected_average_ghs: Optional[float]
    samples: int
    duration_s: float
    configured_window_s: float
    source: str
    median_ghs: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "frequency_mhz": self.pair[0],
            "core_voltage_mv": self.pair[1],
            "average_ghs": self.average_ghs,
            "min_ghs": self.minimum_ghs,
            "max_ghs": self.maximum_ghs,
            "expected_average_ghs": self.expected_average_ghs,
            "median_ghs": self.median_ghs,
            "samples": self.samples,
            "duration_s": self.duration_s,
            "configured_window_s": self.configured_window_s,
            "source": self.source,
        }


class HashrateWindow:
    """Collect one uninterrupted, fixed-pair, fixed-source sample window."""

    def __init__(self, window_s: float, min_samples: int,
                 max_gap_s: Optional[float] = None):
        self.window_s = float(window_s)
        self.min_samples = int(min_samples)
        if max_gap_s is None:
            max_gap_s = max(2.0, 2.0 * self.window_s /
                            max(1, self.min_samples - 1))
        self.max_gap_s = float(max_gap_s)
        self.reset()

    def reset(self, reason: str = "") -> None:
        self.pair: Optional[Pair] = None
        self.source: Optional[str] = None
        self.started: Optional[float] = None
        self.samples: List[Tuple[float, float, Optional[float]]] = []
        self.last_invalid_reason = reason

    def add(self, now: float, pair: Pair, hashrate: float, source: str,
            expected_hashrate: Optional[float] = None) -> Optional[WindowResult]:
        pair = (float(pair[0]), float(pair[1]))
        if self.pair != pair or self.source != source:
            self.reset()
            self.pair = pair
            self.source = source
            self.started = float(now)
        if self.started is None or now < self.started:
            self.reset("non-monotonic sample time")
            return None
        # 2.0.1: a window is only valid if samples are contiguous. Elapsed time
        # alone is not enough: any gap larger than max_gap_s restarts the
        # window from zero (test repro: 3 samples over 1015 s must not pass
        # as a 30 s window).
        if self.samples:
            gap = float(now) - float(self.samples[-1][0])
            if gap > self.max_gap_s:
                self.reset(f"measurement gap {gap:.1f}s > "
                           f"{self.max_gap_s:.1f}s")
                self.pair = pair
                self.source = source
                self.started = float(now)
        expected = (float(expected_hashrate)
                    if _finite_positive(expected_hashrate) else None)
        self.samples.append((float(now), float(hashrate), expected))
        duration = float(now) - self.started
        if (duration < self.window_s or len(self.samples) < self.min_samples):
            return None
        values = [sample[1] for sample in self.samples]
        expected_values = [sample[2] for sample in self.samples
                           if sample[2] is not None]
        expected_average = (sum(expected_values) / len(expected_values)
                            if len(expected_values) == len(self.samples)
                            else None)
        return WindowResult(
            pair=pair,
            average_ghs=sum(values) / len(values),
            minimum_ghs=min(values),
            maximum_ghs=max(values),
            median_ghs=statistics.median(values),
            expected_average_ghs=expected_average,
            samples=len(values),
            duration_s=duration,
            configured_window_s=self.window_s,
            source=source,
        )

    def status(self) -> Dict[str, Any]:
        values = [sample[1] for sample in self.samples]
        return {
            "frequency_mhz": self.pair[0] if self.pair else None,
            "core_voltage_mv": self.pair[1] if self.pair else None,
            "source": self.source,
            "started_monotonic": self.started,
            "samples": len(values),
            "min_samples": self.min_samples,
            "configured_window_s": self.window_s,
            "max_gap_s": self.max_gap_s,
            "average_ghs": sum(values) / len(values) if values else None,
            "last_invalid_reason": self.last_invalid_reason,
        }


class HashrateController:
    """Compare complete windows and retain the highest measured mean GH/s."""

    def __init__(self, window_s: float = 300, min_samples: int = 5,
                 min_gain_ratio: float = 0.0, sample_interval_s: float = 15,
                 require_smoothed: bool = True,
                 conform_min_ratio: float = 0.98,
                 collapse_ratio: float = 0.85,
                 refine_tolerance: float = 0.01,
                 probe_retry_s: float = 1800,
                 probe_reject_cooldown_s: Optional[float] = None,
                 alert_repeat_s: float = 3600,
                 alert_worsen_pts: float = 3.0):
        self.window_s = float(window_s)
        self.min_samples = int(min_samples)
        self.min_gain_ratio = float(min_gain_ratio)
        self.sample_interval_s = float(sample_interval_s)
        self.require_smoothed = bool(require_smoothed)
        # v2.0 conformity verdict vs the firmware's expectedHashrate:
        # a window whose median is below conform_min_ratio of the expected
        # hashrate is never certified; at or below collapse_ratio without
        # share rejects the chip is suspected of silent cores/undervolt and
        # the last conform point is restored.
        self.conform_min_ratio = float(conform_min_ratio)
        self.collapse_ratio = float(collapse_ratio)
        # v2.1.2: a refinement is accepted when it stays conform and loses
        # no more than refine_tolerance of hashrate (measurement noise).
        self.refine_tolerance = float(refine_tolerance)
        # v2.1.2: quietly rejected probe pairs wait out this cooldown
        # before they may be probed again.
        self.probe_retry_s = float(probe_retry_s)
        # v2.4: dedicated per-rejected-couple cooldown (probe_reject_cooldown_s);
        # when null, probe_retry_s is used (backward compatible).
        self.probe_reject_cooldown_s = (None if probe_reject_cooldown_s is None
                                        else float(probe_reject_cooldown_s))
        # v2.4: performance_non_conform alert rate-limit state
        self.alert_repeat_s = float(alert_repeat_s)
        self.alert_worsen_pts = float(alert_worsen_pts)
        self._nc_was_non_conform = False
        self._nc_last_alert_ratio: Optional[float] = None
        self._nc_last_alert_ts: Optional[float] = None
        self.last_conformity_ratio: Optional[float] = None
        self.rejected_pairs: Dict[Pair, float] = {}
        # v2.2.0: pairs rejected for under-voltage (collapse or
        # non-conformity) arm the mrv777 voltage staircase; gain-only
        # and refinement rejections do not.
        self.stair_pairs: Dict[Pair, float] = {}
        self.evaluation_kind: Optional[str] = None
        self.conform_pair: Optional[Pair] = None
        self.conform_result: Optional[WindowResult] = None
        self.last_verdict: Optional[str] = None
        self.window = HashrateWindow(
            self.window_s, self.min_samples,
            max_gap_s=max(2.0 * self.sample_interval_s,
                          2.0 * self.window_s / max(1, self.min_samples - 1)))
        self.state = "baseline"
        self.best_pair: Optional[Pair] = None
        self.best_result: Optional[WindowResult] = None
        self.evaluation_pair: Optional[Pair] = None
        self.last_result: Optional[Dict[str, Any]] = None
        self.last_decision = "init"
        self.hold = False
        self.hold_reason = ""
        # The tuner enables this only when a validated safe pair and the
        # v1.7.0 autonomy controller are configured.
        self.automatic_recovery = False
        self.unstable_pair: Optional[Pair] = None
        self._restore_hold_reason = ""

    @property
    def best_average_ghs(self) -> Optional[float]:
        return self.best_result.average_ghs if self.best_result else None

    def _manual_reason(self, reason: str) -> str:
        if self.automatic_recovery:
            suffix = ("automatic climb/support locked; autonomous recovery "
                      "pending")
        else:
            suffix = ("automatic climb/support locked; manual tuner restart "
                      "required after inspection")
        if "manual tuner restart" in reason or "autonomous recovery" in reason:
            return reason
        return f"{reason}; {suffix}"

    def invalidate_window(self, reason: str = "measurement interrupted") -> None:
        """Invalidate partial samples without clearing a protective latch."""
        self.window.reset(reason)
        self.last_decision = reason

    def reset_measurement(self) -> None:
        """Forget incomparable measurements after an outage/external change."""
        self.window.reset("measurement reset")
        self.best_pair = None
        self.best_result = None
        self.evaluation_pair = None
        self.last_result = None
        self.unstable_pair = None
        # 2.0.1: a reset also drops the sticky conformance target, so a later
        # restore can never aim at a point that was only previously certified.
        self.conform_pair = None
        self.conform_result = None
        self._restore_hold_reason = ""
        self.evaluation_kind = None
        if not self.hold:
            self.state = "baseline"
        self.last_decision = "measurement_reset"

    def is_on_cooldown(self, pair: Pair, now: float) -> bool:
        """v2.1.2: a quietly rejected pair is not probed again until its
        cooldown expires. v2.4: the cooldown duration is
        probe_reject_cooldown_s when set, else probe_retry_s."""
        pair = (float(pair[0]), float(pair[1]))
        t = self.rejected_pairs.get(pair)
        if t is None:
            return False
        cooldown = (self.probe_reject_cooldown_s
                    if self.probe_reject_cooldown_s is not None
                    else self.probe_retry_s)
        return (now - t) < cooldown

    def nc_gate(self, ratio: float, now: float) -> bool:
        """v2.4: should a performance_non_conform alert be emitted now?

        Emitted on entering the non-conform state, at most once per
        alert_repeat_s while it persists, and immediately when the ratio
        worsens by at least alert_worsen_pts points since the last alert.
        The verdict itself is NOT gated: non-conform windows are never
        certified, whatever the alert policy.
        """
        non_conform = ratio < self.conform_min_ratio
        emit = False
        if non_conform:
            if not self._nc_was_non_conform:
                emit = True  # state change: conform -> non_conform
            elif (self._nc_last_alert_ts is None
                    or now - self._nc_last_alert_ts >= self.alert_repeat_s):
                emit = True  # periodic reminder while it persists
            elif (self._nc_last_alert_ratio is not None
                    and ratio <= self._nc_last_alert_ratio
                    - self.alert_worsen_pts / 100.0):
                emit = True  # significant worsening since the last alert
        if emit:
            self._nc_last_alert_ratio = ratio
            self._nc_last_alert_ts = now
        self._nc_was_non_conform = non_conform
        return emit

    def resume(self) -> None:
        """Release an autonomous hold and start a fresh baseline.

        The previous best pair is deliberately forgotten: it may be the point
        that caused the incident and must never be restored blindly.
        """
        self.hold = False
        self.hold_reason = ""
        self.reset_measurement()
        self.state = "baseline"
        self.last_decision = "autonomous_resume"

    def protect(self, reason: str) -> None:
        """Latch all automatic tuning; never auto-restore the alerting pair."""
        self.window.reset(reason)
        self.evaluation_pair = None
        self.evaluation_kind = None
        self.state = "hold"
        self.hold = True
        self.hold_reason = self._manual_reason(reason)
        self.last_decision = "protective_hold"

    def note_apply(self, pair: Pair, action: str, success: bool) -> None:
        """Record the result of a controller-requested PATCH."""
        pair = (float(pair[0]), float(pair[1]))
        self.window.reset("pair applied" if success else "pair apply failed")
        if not success:
            self.protect(f"{action} PATCH failed for {pair[0]:.0f} MHz / "
                         f"{pair[1]:.0f} mV")
            return
        self.evaluation_pair = pair
        if action == "candidate":
            self.state = "candidate"
        elif action == "restore":
            self.state = "restore"
        else:
            self.state = "baseline"
            self.evaluation_pair = None
        self.last_decision = f"{action}_applied"

    def _conformity(self, result: WindowResult):
        """v2.0 verdict of a completed window against expectedHashrate.

        Returns (verdict, ratio): "collapse", "non_conform" or "conform",
        or (None, None) when the firmware does not report an expected
        hashrate (the pre-2.0 behaviour is then preserved).
        """
        expected = result.expected_average_ghs
        if (not _finite_positive(expected)
                or not _finite_positive(result.median_ghs)):
            return None, None
        ratio = result.median_ghs / float(expected)
        if ratio <= self.collapse_ratio:
            return "collapse", ratio
        if ratio < self.conform_min_ratio:
            return "non_conform", ratio
        return "conform", ratio

    def _note_conform(self, pair: Pair, result: WindowResult) -> None:
        """Certify a conform window as the last trusted point."""
        self.conform_pair = (float(pair[0]), float(pair[1]))
        self.conform_result = result

    def _comparable(self, result: WindowResult) -> bool:
        best = self.best_result
        if best is None or result.source != best.source:
            return False
        # Fixed sample intervals can make the first-to-last timestamp differ
        # by one interval. Never compare windows with a larger time mismatch.
        return abs(result.duration_s - best.duration_s) <= (
            self.sample_interval_s + 1e-6)

    def _probe(self, pair: Pair, probe_pair: Optional[Pair],
               allow_probe: bool,
               probe_kind: Optional[str] = None) -> Optional[Decision]:
        if (not allow_probe or probe_pair is None
                or self.best_pair is None or pair != self.best_pair):
            return None
        candidate = (float(probe_pair[0]), float(probe_pair[1]))
        if candidate == pair:
            return None
        self.state = "candidate_pending"
        self.evaluation_pair = candidate
        self.evaluation_kind = probe_kind
        self.last_decision = "candidate_requested"
        reason = (f"windowed baseline {self.best_average_ghs:.1f} GH/s; "
                  f"probing {candidate[0]:.0f} MHz / {candidate[1]:.0f} mV")
        return Decision(apply=candidate, action="candidate", reason=reason,
                        message=reason)

    def _restore_or_hold(self, pair: Pair, reason: str, result: WindowResult,
                         unstable: bool, event_code: Optional[str] = None,
                         event_level: Optional[str] = None,
                         quiet: bool = False,
                         now: Optional[float] = None,
                         stair: bool = False,
                         nc_ratio: Optional[float] = None) -> Decision:
        pair = (float(pair[0]), float(pair[1]))
        if unstable:
            self.unstable_pair = pair
        # v2.4: rate-limit the performance_non_conform alert (state change,
        # 1/h, worsening >= alert_worsen_pts). The verdict is unchanged.
        if (event_code == "performance_non_conform" and nc_ratio is not None
                and not self.nc_gate(nc_ratio, now if now is not None else 0.0)):
            event_code = None
        # v2.1.2 quiet path: an ordinary probe rejection is not an
        # incident. The rejected pair goes on cooldown, the conform point
        # is restored and tuning simply continues - no hold, no autonomy
        # escalation, no safe-pair reset.
        if quiet:
            if now is not None:
                self.rejected_pairs[pair] = float(now)
                if stair:
                    self.stair_pairs[pair] = float(now)
            self.evaluation_kind = None
            event = None if event_code is None else Event(
                event_code,
                f"{pair[0]:.0f} MHz / {pair[1]:.0f} mV: {reason}",
                event_level or "INFO",
                {"result": result.to_dict(),
                 "best_average_ghs": self.best_average_ghs,
                 "window_frequency_mhz": float(pair[0]),
                 "window_core_voltage_mv": float(pair[1])})
            if self.conform_pair is not None:
                target, target_result = self.conform_pair, self.conform_result
            else:
                target, target_result = self.best_pair, self.best_result
            if (target is not None and target_result is not None
                    and target != pair):
                self.last_decision = "restore_requested"
                message = (f"{reason}; restoring last conform pair "
                           f"{target[0]:.0f} MHz / {target[1]:.0f} mV "
                           f"({target_result.average_ghs:.1f} GH/s), "
                           "continuing")
                return Decision(
                    apply=target, action="restore_continue",
                    reason=f"restore last conform pair after {reason}",
                    message=message,
                    events=[event] if event is not None else [],
                    result=result.to_dict(),
                    unstable_pair=pair if unstable else None)
            # Nothing better to restore to: stay on the measured pair and
            # keep tuning from it.
            self.state = "ready"
            self.evaluation_pair = None
            return Decision(message=f"{pair[0]:.0f} MHz / {pair[1]:.0f} mV: "
                                     f"{reason}; continuing at measured pair",
                            events=[event] if event is not None else [],
                            result=result.to_dict(),
                            unstable_pair=pair if unstable else None)
        full_reason = self._manual_reason(
            f"{pair[0]:.0f} MHz / {pair[1]:.0f} mV: {reason}")
        event = Event(
            event_code or ("performance_unstable" if unstable
                           else "performance_reject"),
            full_reason, event_level or ("WARN" if unstable else "INFO"),
            {"result": result.to_dict(), "best_average_ghs": self.best_average_ghs,
             "window_frequency_mhz": float(pair[0]),
             "window_core_voltage_mv": float(pair[1])})
        # v2.0: a protective restore returns to the last conform point when
        # one exists; the best measured pair is only a fallback.
        if self.conform_pair is not None:
            target, target_result = self.conform_pair, self.conform_result
        else:
            target, target_result = self.best_pair, self.best_result
        if (target is not None and target_result is not None
                and target != pair):
            self.state = "restore"
            self.evaluation_pair = target
            self._restore_hold_reason = full_reason
            self.last_decision = "restore_requested"
            message = (f"{reason}; restoring last conform pair "
                       f"{target[0]:.0f} MHz / {target[1]:.0f} mV "
                       f"({target_result.average_ghs:.1f} GH/s), then hold")
            return Decision(
                apply=target, action="restore",
                reason=f"restore last conform pair after {reason}",
                message=message, events=[event], result=result.to_dict(),
                unstable_pair=pair if unstable else None)
        self.protect(full_reason)
        return Decision(message=full_reason, events=[event],
                        result=result.to_dict(),
                        unstable_pair=pair if unstable else None)

    def _finish_candidate(self, result: WindowResult,
                          now: Optional[float] = None) -> Decision:
        pair = result.pair
        if self.evaluation_pair != pair or self.best_result is None:
            self.protect("candidate identity changed during its measurement window")
            return Decision(message=self.hold_reason, result=result.to_dict())
        if not self._comparable(result):
            reason = ("incomparable measurement source or duration; "
                      f"candidate {result.source}/{result.duration_s:.1f}s vs "
                      f"best {self.best_result.source}/"
                      f"{self.best_result.duration_s:.1f}s")
            if result.source == self.best_result.source:
                # Issue #2 finding 8: HTTP retries can change only the window
                # duration. This is not a measured rejection and must not
                # latch a protective hold. Restore the trusted pair for a
                # fresh window; now=None deliberately avoids putting the
                # candidate on a measured-rejection cooldown and emits no
                # alert event. Different smoothed sources remain a protective
                # mismatch: their averages must never be compared or restored
                # as if they were equivalent measurements.
                return self._restore_or_hold(
                    pair, reason, result, unstable=False, quiet=True, now=None)
            self.protect(reason)
            return Decision(message=self.hold_reason,
                            events=[Event("performance_incomparable",
                                          self.hold_reason, "WARN",
                                          event_data(result.pair))],
                            result=result.to_dict())
        verdict, ratio = self._conformity(result)
        if verdict == "non_conform":
            reason = (
                f"median {result.median_ghs:.1f} GH/s is "
                f"{ratio * 100:.1f}% of expected "
                f"{result.expected_average_ghs:.1f} GH/s (required >= "
                f"{self.conform_min_ratio * 100:.0f}%)")
            return self._restore_or_hold(
                pair, reason, result, unstable=False,
                event_code="performance_non_conform", event_level="WARN",
                quiet=True, now=now, stair=True, nc_ratio=ratio)
        previous = self.best_average_ghs
        kind = self.evaluation_kind or "coarse"
        # v2.1.2 verdicts by probe kind:
        #  - coarse (+25 MHz): requires min_gain_ratio over the best;
        #  - fine (+10 MHz approach): any positive gain;
        #  - refine (-10 mV): conform and within refine_tolerance of the
        #    best hashrate - a refinement trades a sliver of hashrate for
        #    voltage/heat and must never be judged on a strict gain.
        if kind == "refine":
            required = previous * (1.0 - self.refine_tolerance)
            if verdict == "conform" and result.average_ghs >= required:
                self.best_pair = pair
                self.best_result = result
                self._note_conform(pair, result)
                self.state = "ready"
                self.evaluation_pair = None
                self.evaluation_kind = None
                self.last_decision = "candidate_accepted"
                message = (f"accepted refinement {pair[0]:.0f} MHz / "
                           f"{pair[1]:.0f} mV: average {previous:.1f} -> "
                           f"{result.average_ghs:.1f} GH/s over "
                           f"{result.samples} samples/"
                           f"{result.duration_s:.1f}s ({result.source}); "
                           f"range {result.minimum_ghs:.1f}-"
                           f"{result.maximum_ghs:.1f}")
                return Decision(
                    message=message, result=result.to_dict(),
                    confirm_pair=pair,
                    events=[Event("performance_accept", message, "INFO",
                                  event_data(pair, result))])
            reason = (f"refinement average {result.average_ghs:.1f} GH/s vs "
                      f"best {previous:.1f} GH/s (required >= "
                      f"{required:.1f} GH/s within refine_tolerance"
                      f"{self.refine_tolerance * 100:.0f}%"
                      + ("; not conform" if verdict != "conform" else "")
                      + "); no voltage support")
            return self._restore_or_hold(
                pair, reason, result, unstable=False,
                event_code="performance_reject", event_level="INFO",
                quiet=True, now=now)
        required = previous * (1.0 + self.min_gain_ratio)
        if kind == "fine":
            required = previous
        if result.average_ghs > required:
            self.best_pair = pair
            self.best_result = result
            if verdict == "conform":
                self._note_conform(pair, result)
            self.state = "ready"
            self.evaluation_pair = None
            self.evaluation_kind = None
            self.last_decision = "candidate_accepted"
            message = (f"accepted {pair[0]:.0f} MHz / {pair[1]:.0f} mV: "
                       f"average {previous:.1f} -> {result.average_ghs:.1f} "
                       f"GH/s over {result.samples} samples/"
                       f"{result.duration_s:.1f}s ({result.source}); "
                       f"range {result.minimum_ghs:.1f}-{result.maximum_ghs:.1f}")
            return Decision(
                message=message, result=result.to_dict(), confirm_pair=pair,
                events=[Event("performance_accept", message, "INFO",
                              event_data(pair, result))])
        gain = ((result.average_ghs - previous) / previous
                if previous and previous > 0 else 0.0)
        reason = (f"average {result.average_ghs:.1f} GH/s vs best "
                  f"{previous:.1f} GH/s ({gain * 100:.2f}%), required > "
                  f"{required:.1f} GH/s; no voltage support")
        return self._restore_or_hold(
            pair, reason, result, unstable=False,
            event_code="performance_reject", event_level="INFO",
            quiet=True, now=now)

    def update(self, now: float, pair: Pair, hashrate: Optional[float],
               source: Optional[str], *, expected_hashrate: Optional[float] = None,
               pair_applied: bool = True, rejects_unstable: bool = False,
               allow_probe: bool = False,
               probe_pair: Optional[Pair] = None,
               probe_kind: Optional[str] = None) -> Decision:
        """Consume one telemetry sample and return an optional pair action."""
        if self.hold:
            return Decision()
        pair = (float(pair[0]), float(pair[1]))
        if self.state == "candidate_pending":
            return Decision(message="waiting for candidate PATCH result")
        if not pair_applied:
            self.invalidate_window("actual frequency/voltage do not match target")
            return Decision(message=self.window.last_invalid_reason)
        if rejects_unstable:
            # Share rejections are interval evidence, not a noisy instantaneous
            # GH/s reading. Do not wait for a full window or add voltage.
            result = WindowResult(
                pair=pair, average_ghs=(float(hashrate)
                                        if _finite_positive(hashrate) else 0.0),
                minimum_ghs=(float(hashrate)
                             if _finite_positive(hashrate) else 0.0),
                maximum_ghs=(float(hashrate)
                             if _finite_positive(hashrate) else 0.0),
                expected_average_ghs=(float(expected_hashrate)
                                      if _finite_positive(expected_hashrate)
                                      else None),
                samples=1, duration_s=0.0,
                configured_window_s=self.window_s,
                source=source or "unknown")
            return self._restore_or_hold(
                pair, "high share-rejection rate; point unstable", result,
                unstable=True)
        if not _finite_positive(hashrate) or not source:
            self.invalidate_window("invalid or unsmoothed hashrate sample")
            return Decision(message=self.window.last_invalid_reason)
        if self.state == "ready":
            probe = self._probe(pair, probe_pair, allow_probe, probe_kind)
            if probe is not None:
                return probe
        result = self.window.add(now, pair, float(hashrate), source,
                                 expected_hashrate)
        if result is None:
            return Decision()
        self.last_result = result.to_dict()
        self.window.reset()
        # v2.0 conformity verdict against the firmware's expectedHashrate.
        verdict, ratio = self._conformity(result)
        self.last_verdict = verdict
        # v2.4: always tracked, shown in --status even when no alert fires
        self.last_conformity_ratio = ratio
        # 2.0.1: certification is not sticky. If the point that was trusted
        # just measured non_conform/collapse, drop it as a restore target.
        if (verdict in ("non_conform", "collapse")
                and self.conform_pair == pair):
            self.conform_pair = None
            self.conform_result = None
        if verdict == "collapse":
            reason = (
                f"median {result.median_ghs:.1f} GH/s is {ratio * 100:.0f}% "
                f"of expected {result.expected_average_ghs:.1f} GH/s without "
                "share rejects (silent cores or undervolt suspected)")
            # v2.2.0: a CANDIDATE window that collapses is the mrv777
            # staircase trigger - the probed frequency is undervolted.
            # It is a quiet probe rejection (pair on cooldown, voltage
            # stair on the next probe), never a hold. Reference and
            # baseline window collapses keep the protective path.
            if self.state == "candidate" and self.evaluation_pair == pair:
                return self._restore_or_hold(
                    pair, reason, result, unstable=True,
                    event_code="performance_collapse", event_level="INFO",
                    quiet=True, now=now, stair=True)
            return self._restore_or_hold(
                pair, reason, result, unstable=True,
                event_code="performance_collapse", event_level="WARN")
        if self.state == "baseline":
            self.best_pair = pair
            self.best_result = result
            self.state = "ready"
            self.last_decision = "baseline_measured"
            message = (f"baseline {pair[0]:.0f} MHz / {pair[1]:.0f} mV: "
                       f"average {result.average_ghs:.1f} GH/s over "
                       f"{result.samples} samples/{result.duration_s:.1f}s "
                       f"({result.source}); range "
                       f"{result.minimum_ghs:.1f}-{result.maximum_ghs:.1f}")
            events = [Event("performance_baseline", message, "INFO",
                             event_data(pair, result))]
            if verdict == "conform":
                self._note_conform(pair, result)
            elif verdict == "non_conform" and self.nc_gate(ratio, now):
                events.append(Event(
                    "performance_non_conform",
                    f"median {result.median_ghs:.1f} GH/s is "
                    f"{ratio * 100:.1f}% of expected "
                    f"{result.expected_average_ghs:.1f} GH/s "
                    f"(required >= {self.conform_min_ratio * 100:.0f}%)",
                    "WARN", event_data(pair, result)))
            decision = Decision(
                message=message, result=result.to_dict(), confirm_pair=pair,
                events=events)
            probe = self._probe(pair, probe_pair, allow_probe, probe_kind)
            if probe is not None:
                probe.events = decision.events + probe.events
                probe.result = decision.result
                probe.confirm_pair = pair
                probe.message = decision.message + "; " + probe.message
                return probe
            return decision
        if self.state == "ready":
            if pair != self.best_pair:
                self.reset_measurement()
                return Decision(message="external pair change; new baseline required")
            if self._comparable(result) and result.average_ghs > self.best_average_ghs:
                self.best_result = result
            self.last_decision = "reference_window_measured"
            events: List[Event] = []
            if verdict == "conform":
                self._note_conform(pair, result)
            elif verdict == "non_conform" and self.nc_gate(ratio, now):
                events.append(Event(
                    "performance_non_conform",
                    f"median {result.median_ghs:.1f} GH/s is "
                    f"{ratio * 100:.1f}% of expected "
                    f"{result.expected_average_ghs:.1f} GH/s "
                    f"(required >= {self.conform_min_ratio * 100:.0f}%)",
                    "WARN", event_data(pair, result)))
            return Decision(
                message=(f"reference window {pair[0]:.0f} MHz / "
                         f"{pair[1]:.0f} mV: {result.average_ghs:.1f} GH/s "
                         f"average over {result.samples} samples"),
                result=result.to_dict(), confirm_pair=pair, events=events)
        if self.state == "candidate":
            return self._finish_candidate(result, now=now)
        if self.state == "restore":
            self.state = "hold"
            self.hold = True
            self.hold_reason = self._restore_hold_reason or self._manual_reason(
                "best pair restored; automatic tuning held")
            self.evaluation_pair = None
            self.last_decision = "restored_and_held"
            message = (f"best pair {pair[0]:.0f} MHz / {pair[1]:.0f} mV "
                       f"re-measured at {result.average_ghs:.1f} GH/s; "
                       f"{self.hold_reason}")
            return Decision(
                message=message, result=result.to_dict(), confirm_pair=pair,
                events=[Event("performance_restored_hold", message, "WARN",
                              event_data(pair, result))])
        self.protect(f"unexpected performance state {self.state}")
        return Decision(message=self.hold_reason)

    def status(self) -> Dict[str, Any]:
        return {
            "policy": "windowed",
            "state": self.state,
            "hold": self.hold,
            "hold_reason": self.hold_reason,
            "conform_min_ratio": self.conform_min_ratio,
            "collapse_ratio": self.collapse_ratio,
            "last_verdict": self.last_verdict,
            # v2.4: current conformity ratio, always visible in --status
            "last_conformity_ratio": self.last_conformity_ratio,
            "conform_pair": self.conform_pair,
            "manual_restart_required": (
                self.hold and (not self.automatic_recovery
                               or self.hold_reason.startswith(
                                   "intervention required"))),
            "automatic_recovery_pending": (
                self.hold and self.automatic_recovery
                and not self.hold_reason.startswith("intervention required")),
            "window_s": self.window_s,
            "min_samples": self.min_samples,
            "min_gain_ratio": self.min_gain_ratio,
            "sample_interval_s": self.sample_interval_s,
            "require_smoothed": self.require_smoothed,
            "best_pair": self.best_pair,
            "best_average_ghs": self.best_average_ghs,
            "best_window": (self.best_result.to_dict()
                            if self.best_result else None),
            "evaluation_pair": self.evaluation_pair,
            "evaluation_kind": self.evaluation_kind,
            "rejected_pairs": sorted(self.rejected_pairs),
            "stair_pairs": sorted(self.stair_pairs),
            "probe_retry_s": self.probe_retry_s,
            "probe_reject_cooldown_s": self.probe_reject_cooldown_s,
            "refine_tolerance": self.refine_tolerance,
            "unstable_pair": self.unstable_pair,
            "last_result": self.last_result,
            "last_decision": self.last_decision,
            "window": self.window.status(),
        }
