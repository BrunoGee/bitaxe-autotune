"""Local J/TH optimization with measured, reversible candidate steps.

The objective is to minimise energy per terahash. With power in watts and
hashrate in GH/s, ``J/TH = power_w * 1000 / hashrate_ghs``. The controller
uses averaged windows, keeps the best stable pair, and restores that pair
after a rejected candidate. It finds a local optimum inside the configured
bounds; it does not claim a global optimum or a universal voltage curve.
"""

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

Pair = Tuple[int, int]  # frequency MHz, core voltage mV


@dataclass(frozen=True)
class Event:
    """An alert emitted by the tuner after a controller transition."""

    code: str
    message: str
    level: str = "INFO"
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Decision:
    """An optional pair to apply plus log messages and alert events."""

    apply: Optional[Pair] = None
    reason: str = ""
    message: str = ""
    events: List[Event] = field(default_factory=list)


def j_per_th(power_w: Any, hashrate_ghs: Any) -> float:
    """Return J/TH from watts and GH/s, rejecting invalid measurements."""
    if (isinstance(power_w, bool) or isinstance(hashrate_ghs, bool)
            or not isinstance(power_w, (int, float))
            or not isinstance(hashrate_ghs, (int, float))):
        raise ValueError("power and hashrate must be numeric")
    try:
        power = float(power_w)
        hashrate = float(hashrate_ghs)
    except (OverflowError, ValueError) as err:
        raise ValueError("power and hashrate must be finite") from err
    if (not math.isfinite(power) or not math.isfinite(hashrate)
            or power <= 0 or hashrate <= 0):
        raise ValueError("power and hashrate must be finite and positive")
    return power * 1000.0 / hashrate


class EfficiencyController:
    """Bounded local search around the best measured frequency/voltage pair."""

    def __init__(self, min_frequency: int, max_frequency: int,
                 min_core_voltage: int, max_core_voltage: int,
                 freq_step: int, volt_step: int, gh_per_mhz: float,
                 stability_ratio: float, settle_s: float, window_s: float,
                 min_samples: int = 3, min_improvement_ratio: float = 0.02,
                 max_evaluations: int = 12,
                 max_j_per_th: Optional[float] = None):
        self.min_frequency = int(min_frequency)
        self.max_frequency = int(max_frequency)
        self.min_core_voltage = int(min_core_voltage)
        self.max_core_voltage = int(max_core_voltage)
        self.freq_step = int(freq_step)
        self.volt_step = int(volt_step)
        self.gh_per_mhz = float(gh_per_mhz)
        self.stability_ratio = float(stability_ratio)
        self.settle_s = float(settle_s)
        self.window_s = float(window_s)
        self.min_samples = int(min_samples)
        self.min_improvement_ratio = float(min_improvement_ratio)
        self.max_evaluations = int(max_evaluations)
        self.max_j_per_th = (None if max_j_per_th is None
                             else float(max_j_per_th))
        self.reset()

    def reset(self) -> None:
        """Forget the search after a safety action or external adjustment."""
        self.state = "baseline"
        self.best_pair: Optional[Pair] = None
        self.best_jth: Optional[float] = None
        self.evaluation_pair: Optional[Pair] = None
        # (timestamp, power W, hashrate GH/s, expected hashrate GH/s)
        self.samples: List[Tuple[float, float, float, float]] = []
        self.window_started: Optional[float] = None
        self.neighbors: List[Pair] = []
        self.visited = set()
        self.evaluations = 0
        self.last_evaluated_jth: Optional[float] = None
        self.last_expected_hashrate_ghs: Optional[float] = None
        self.last_decision = "init"
        self.ceiling_met: Optional[bool] = None
        self.hold_reason = ""

    def status(self) -> Dict[str, Any]:
        """Return JSON-serializable controller state for the status file."""
        return {
            "state": self.state,
            "window_s": self.window_s,
            "min_samples": self.min_samples,
            "samples": len(self.samples),
            "min_improvement_ratio": self.min_improvement_ratio,
            "best_j_per_th": self.best_jth,
            "best_frequency_mhz": (self.best_pair[0]
                                   if self.best_pair else None),
            "best_core_voltage_mv": (self.best_pair[1]
                                     if self.best_pair else None),
            "max_j_per_th": self.max_j_per_th,
            "ceiling_met": self.ceiling_met,
            "evaluations": self.evaluations,
            "max_evaluations": self.max_evaluations,
            "last_evaluated_j_per_th": self.last_evaluated_jth,
            "last_expected_hashrate_ghs": self.last_expected_hashrate_ghs,
            "last_decision": self.last_decision,
            "hold_reason": self.hold_reason,
        }

    def _data(self, pair: Pair, value: float) -> Dict[str, Any]:
        return {
            "frequency_mhz": pair[0],
            "core_voltage_mv": pair[1],
            "j_per_th": value,
            "max_j_per_th": self.max_j_per_th,
        }

    def _ceiling_events(self, pair: Pair, value: float) -> List[Event]:
        if self.max_j_per_th is None:
            self.ceiling_met = None
            return []
        met = value <= self.max_j_per_th
        previous = self.ceiling_met
        self.ceiling_met = met
        if previous is met:
            return []
        if met:
            message = (f"efficiency ceiling met: {value:.3f} J/TH <= "
                       f"{self.max_j_per_th:.3f} J/TH at "
                       f"{pair[0]} MHz / {pair[1]} mV")
            return [Event("efficiency_ceiling_ok", message, "INFO",
                          self._data(pair, value))]
        message = (f"efficiency ceiling exceeded: {value:.3f} J/TH > "
                   f"{self.max_j_per_th:.3f} J/TH at "
                   f"{pair[0]} MHz / {pair[1]} mV")
        return [Event("efficiency_ceiling", message, "WARN",
                      self._data(pair, value))]

    def _neighbors(self, pair: Pair) -> List[Pair]:
        """Return untried neighbors, safest/most useful direction first."""
        freq, volt = pair
        candidates = [
            (freq - self.freq_step, volt),
            (freq, volt - self.volt_step),
            (freq + self.freq_step, volt),
            (freq, volt + self.volt_step),
        ]
        result: List[Pair] = []
        for candidate in candidates:
            cf, cv = candidate
            if not (self.min_frequency <= cf <= self.max_frequency
                    and self.min_core_voltage <= cv <= self.max_core_voltage):
                continue
            if candidate == pair or candidate in self.visited \
                    or candidate in result:
                continue
            result.append(candidate)
        return result

    def _hold(self, reason: str) -> Decision:
        self.state = "hold"
        self.hold_reason = reason
        self.evaluation_pair = None
        self.samples = []
        self.window_started = None
        self.last_decision = reason
        if self.best_pair is None or self.best_jth is None:
            message = f"efficiency search held: {reason}; no stable baseline"
            return Decision(message=message, events=[Event(
                "efficiency_hold", message, "WARN")])
        message = (f"efficiency search held at {self.best_pair[0]} MHz / "
                   f"{self.best_pair[1]} mV, {self.best_jth:.3f} J/TH: "
                   f"{reason}")
        events = [Event("efficiency_hold", message, "INFO",
                        self._data(self.best_pair, self.best_jth))]
        events.extend(self._ceiling_events(self.best_pair, self.best_jth))
        return Decision(message=message, events=events)

    def _next_candidate(self) -> Decision:
        self.evaluation_pair = None
        self.samples = []
        self.window_started = None
        if self.best_pair is None:
            self.state = "baseline"
            return Decision()
        if self.evaluations >= self.max_evaluations:
            return self._hold("max_evaluations_reached")
        while self.neighbors:
            pair = self.neighbors.pop(0)
            if pair in self.visited or pair == self.best_pair:
                continue
            self.state = "candidate"
            self.evaluation_pair = pair
            self.last_decision = "candidate"
            reason = (f"efficiency candidate {pair[0]} MHz / {pair[1]} mV "
                      f"(evaluation {self.evaluations + 1}/"
                      f"{self.max_evaluations})")
            return Decision(apply=pair, reason=reason)
        return self._hold("local_optimum")

    def _finish_baseline(self, pair: Pair, value: float,
                         stable: bool) -> Decision:
        self.visited.add(pair)
        if not stable:
            self.state = "hold"
            self.hold_reason = "unstable_baseline"
            self.last_decision = "unstable_baseline"
            message = (f"efficiency baseline is unstable at {pair[0]} MHz / "
                       f"{pair[1]} mV; start from a stable pair")
            return Decision(message=message, events=[Event(
                "efficiency_unstable", message, "WARN",
                self._data(pair, value))])
        self.best_pair = pair
        self.best_jth = value
        self.state = "explore"
        self.neighbors = self._neighbors(pair)
        self.last_decision = "baseline"
        message = (f"efficiency baseline {value:.3f} J/TH at "
                   f"{pair[0]} MHz / {pair[1]} mV")
        events = [Event("efficiency_baseline", message, "INFO",
                        self._data(pair, value))]
        events.extend(self._ceiling_events(pair, value))
        return Decision(message=message, events=events)

    def _finish_candidate(self, pair: Pair, value: float,
                          stable: bool) -> Decision:
        self.visited.add(pair)
        self.evaluations += 1
        assert self.best_pair is not None and self.best_jth is not None
        previous = self.best_jth
        ceiling = self.max_j_per_th
        improved = value < previous * (1.0 - self.min_improvement_ratio)
        newly_meets_ceiling = (ceiling is not None and previous > ceiling
                               and value <= ceiling)
        ceiling_allowed = (ceiling is None or previous > ceiling
                           or value <= ceiling)
        accepted = (stable and ceiling_allowed
                    and (improved or newly_meets_ceiling))
        if accepted:
            self.best_pair = pair
            self.best_jth = value
            self.state = "explore"
            self.neighbors = self._neighbors(pair)
            self.last_decision = "accepted"
            message = (f"efficiency accepted {pair[0]} MHz / {pair[1]} mV: "
                       f"{previous:.3f} -> {value:.3f} J/TH")
            events = [Event("efficiency_accept", message, "INFO",
                            self._data(pair, value))]
            events.extend(self._ceiling_events(pair, value))
            return Decision(message=message, events=events)

        if not stable:
            reason = "unstable"
        elif not ceiling_allowed:
            reason = "ceiling"
        else:
            reason = "no_improvement"
        best = self.best_pair
        self.state = "restore"
        self.evaluation_pair = best
        self.last_decision = f"reject_{reason}"
        message = (f"efficiency rejected {pair[0]} MHz / {pair[1]} mV "
                   f"({value:.3f} J/TH, {reason}); restore best "
                   f"{best[0]} MHz / {best[1]} mV")
        return Decision(apply=best, reason=message, message=message)

    def _finish_restore(self, pair: Pair, value: float,
                        stable: bool) -> Decision:
        if not stable:
            self.state = "hold"
            self.hold_reason = "restore_unstable"
            self.last_decision = "restore_unstable"
            message = (f"best pair {pair[0]} MHz / {pair[1]} mV is unstable "
                       "after restore; efficiency search held")
            return Decision(message=message, events=[Event(
                "efficiency_unstable", message, "WARN",
                self._data(pair, value))])
        self.state = "explore"
        self.neighbors = self._neighbors(pair)
        self.last_decision = "restored"
        message = (f"best pair restored and stable at {pair[0]} MHz / "
                   f"{pair[1]} mV ({value:.3f} J/TH)")
        events = self._ceiling_events(pair, value)
        return Decision(message=message, events=events)

    def on_apply_failed(self, confirmed: bool = True) -> None:
        """Skip a failed candidate, or hold if the best restore failed.

        v2.4.4 (review R1-11): ``confirmed`` separates a MEASURED rejection
        from a transport-level failure. ``confirmed=True`` (the default)
        means the pair was really applied on the miner and the failure is a
        measured verdict: the candidate is marked visited and never
        retried. ``confirmed=False`` means the PATCH never landed (network
        error, unresponsive miner): the candidate stays eligible and will
        be probed again once the miner answers, instead of silently
        shrinking the search space on evidence that was never measured.
        The restore hold is armed in both cases: the controller must not
        keep tuning on top of an unknown pair.
        """
        self.last_decision = "apply_failed"
        self.samples = []
        self.window_started = None
        if self.state == "restore":
            self.state = "hold"
            self.hold_reason = "restore_apply_failed"
            self.evaluation_pair = None
            return
        if (self.state == "candidate" and self.evaluation_pair is not None
                and confirmed):
            self.visited.add(self.evaluation_pair)
        self.evaluation_pair = None
        if self.best_pair is None:
            self.state = "baseline"
            self.neighbors = []
        else:
            self.state = "explore"
            self.neighbors = self._neighbors(self.best_pair)

    def update(self, now: float, elapsed_s: float, target_pair: Pair,
               power_w: Any, hashrate_ghs: Any,
               expected_hashrate_ghs: Any = None) -> Decision:
        """Consume one sample and return at most one tuning decision.

        ``expected_hashrate_ghs`` is the firmware's expectation for the
        current pair.  Omitting it preserves the legacy linear fallback.
        """
        if self.state == "hold":
            return Decision()
        pair = (int(round(float(target_pair[0]))),
                int(round(float(target_pair[1]))))
        if self.evaluation_pair is not None and pair != self.evaluation_pair:
            # A target changed outside this controller invalidates its window.
            self.reset()
        if elapsed_s < self.settle_s:
            return Decision()
        try:
            j_per_th(power_w, hashrate_ghs)
            if expected_hashrate_ghs is None:
                expected = pair[0] * self.gh_per_mhz
            else:
                if (isinstance(expected_hashrate_ghs, bool)
                        or not isinstance(expected_hashrate_ghs, (int, float))):
                    raise ValueError("expected hashrate must be numeric")
                expected = float(expected_hashrate_ghs)
                if not math.isfinite(expected) or expected <= 0:
                    raise ValueError("expected hashrate must be finite and positive")
        except (OverflowError, ValueError) as err:
            # Do not mix samples from before and after an invalid reading.
            self.samples = []
            self.window_started = None
            first_invalid = self.last_decision != "invalid_measurement"
            self.last_decision = "invalid_measurement"
            message = f"efficiency measurement invalid: {err}; tuning paused"
            return Decision(
                message=message if first_invalid else "",
                events=[Event("efficiency_sensor_fault", message, "WARN")]
                if first_invalid else [])
        if self.state == "explore":
            return self._next_candidate()

        if self.evaluation_pair is None:
            self.evaluation_pair = pair
            self.samples = []
            self.window_started = now
        if self.window_started is None:
            self.window_started = now
        if self.samples and now <= self.samples[-1][0]:
            return Decision()
        self.samples.append((now, float(power_w), float(hashrate_ghs),
                             float(expected)))
        self.last_decision = f"sampling_{self.state}"
        if (now - self.window_started < self.window_s
                or len(self.samples) < self.min_samples):
            return Decision()

        count = len(self.samples)
        avg_power = sum(sample[1] for sample in self.samples) / count
        avg_hashrate = sum(sample[2] for sample in self.samples) / count
        avg_expected = sum(sample[3] for sample in self.samples) / count
        value = j_per_th(avg_power, avg_hashrate)
        stable = avg_hashrate >= avg_expected * self.stability_ratio
        phase = self.state
        self.last_evaluated_jth = value
        self.last_expected_hashrate_ghs = avg_expected
        self.evaluation_pair = None
        self.samples = []
        self.window_started = None
        if phase == "baseline":
            return self._finish_baseline(pair, value, stable)
        if phase == "candidate":
            return self._finish_candidate(pair, value, stable)
        if phase == "restore":
            return self._finish_restore(pair, value, stable)
        self.reset()
        return Decision()
