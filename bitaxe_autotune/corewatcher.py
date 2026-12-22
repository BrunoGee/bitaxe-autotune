"""Sliding-window per-core hit analysis: detects contiguous silent cores.

ESP-Miner logs every ASIC nonce result as an `asic_result` line containing
`Core: X/Y`, where X is `core_id` and Y is `small_core_id`, NOT a total.
A healthy chip hits all core IDs roughly uniformly over time. When a
contiguous block goes completely silent while traffic is sufficient, the
chip is misbehaving at the current frequency/voltage.

Events are evaluated independently per ASIC so activity on one chip cannot
mask a silent block on another chip.
"""

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Core-ID counts from ESP-Miner v2.15.4 main/device_config.h (`core_count`).
# These are not `small_core_count` and not the number of hash domains.
# The "80 cores" comment in components/asic/bm1370.c is stale: the same
# release declares BM1370 core_count=128 and extracts core_id on 7 bits.
ASIC_CORES = {
    "BM1366": 112,
    "BM1368": 80,
    "BM1370": 128,
    "BM1397": 168,
}


def cores_for_model(asic_model):
    """Return the core-ID count for an ASIC model string, or None."""
    if not isinstance(asic_model, str):
        return None
    key = asic_model.strip().upper().split()[0] if asic_model.strip() else ""
    return ASIC_CORES.get(key)


@dataclass
class CoreHealth:
    ok: bool
    total_results: int
    active_cores: int
    silent_cores: list = field(default_factory=list)
    largest_silent_run: int = 0
    largest_silent_run_start: int = -1
    reason: str = ""
    asic_id: int = 0
    asics_seen: int = 0
    conclusive: bool = True
    recovered: bool = False

    @property
    def degraded(self):
        return not self.ok


class CoreWatcher:
    """Sliding-window histogram of per-ASIC, per-core nonce hits."""

    def __init__(self, num_cores=128, window_s=600.0, min_results=150,
                 min_silent_run=16):
        self.num_cores = num_cores
        self.window_s = window_s
        self.min_results = min_results
        self.min_silent_run = min_silent_run
        self._events = deque()  # (timestamp, asic_id, core_id)
        # ASICs that were degraded and are still awaiting a conclusive clean
        # window.  An inconclusive or missing-traffic window must not erase
        # this evidence, otherwise a later real recovery is never reported.
        self._pending_degraded = set()
        # LogStream callbacks and the tuner thread access this state
        # concurrently.  An RLock protects both the deque and the pending set;
        # health() also holds it while iterating, so a deque cannot be mutated
        # during iteration (the v1.6.1 "deque mutated during iteration" crash).
        self._lock = threading.RLock()

    def set_num_cores(self, num_cores):
        """Change the core count atomically with respect to health readers."""
        with self._lock:
            self.num_cores = int(num_cores)

    def add(self, core_id, timestamp=None, asic_id=0):
        """Record one asic_result hit for `core_id` on `asic_id`.

        `timestamp` remains the second positional argument for compatibility
        with the original single-ASIC API.
        """
        if timestamp is None:
            timestamp = time.monotonic()
        event = (timestamp, int(asic_id), int(core_id))
        with self._lock:
            self._events.append(event)

    def _prune(self, now):
        with self._lock:
            horizon = now - self.window_s
            while self._events and self._events[0][0] < horizon:
                self._events.popleft()

    def reset(self):
        """Clear the window (used right after a corrective action)."""
        with self._lock:
            self._events.clear()
            self._pending_degraded = set()

    def _longest_silent_run(self, counts):
        best_run, best_start, run, run_start = 0, -1, 0, -1
        for i in range(self.num_cores * 2):
            core = i % self.num_cores
            if counts[core] == 0:
                if run == 0:
                    run_start = core
                run += 1
                if run > best_run:
                    best_run, best_start = run, run_start
            else:
                run = 0
        return min(best_run, self.num_cores), best_start

    def _asic_health(self, asic_id, counts, multiple_asics):
        total = sum(counts)
        active = sum(1 for count in counts if count > 0)
        prefix = f"ASIC {asic_id}: " if multiple_asics else ""
        if total < self.min_results:
            return CoreHealth(
                ok=True, total_results=total, active_cores=active,
                reason=f"{prefix}only {total} results in window "
                       f"(< {self.min_results}), not conclusive",
                asic_id=asic_id, conclusive=False)

        silent = [i for i, count in enumerate(counts) if count == 0]
        best_run, best_start = self._longest_silent_run(counts)
        degraded = best_run >= self.min_silent_run
        if degraded:
            reason = (f"{best_run} contiguous silent cores "
                      f"(start core {best_start})")
        elif silent:
            reason = f"{len(silent)} scattered silent cores (normal variance)"
        else:
            reason = "all cores active"
        return CoreHealth(
            ok=not degraded, total_results=total, active_cores=active,
            silent_cores=silent, largest_silent_run=best_run,
            largest_silent_run_start=best_start,
            reason=prefix + reason, asic_id=asic_id, conclusive=True)

    def health(self, now=None):
        """Evaluate every observed ASIC and return the worst health state.

        A degraded, conclusive ASIC wins over an inconclusive one, which
        wins over a clean one. Thus a busy ASIC cannot hide a dead block on
        another ASIC. Low-traffic windows remain non-degraded as before.
        """
        if now is None:
            now = time.monotonic()
        with self._lock:
            self._prune(now)

            grouped = {}
            for _, asic_id, core_id in self._events:
                if asic_id < 0 or not 0 <= core_id < self.num_cores:
                    continue
                counts = grouped.setdefault(asic_id, [0] * self.num_cores)
                counts[core_id] += 1
            asics_seen = len(grouped)
            if not grouped:
                grouped[0] = [0] * self.num_cores

            multiple = len(grouped) > 1
            candidates = [self._asic_health(asic_id, counts, multiple)
                          for asic_id, counts in sorted(grouped.items())]
            for candidate in candidates:
                candidate.asics_seen = asics_seen

            def rank(health):
                # degraded > inconclusive > clean; then worst silent block
                category = (2 if health.degraded else
                            1 if not health.conclusive else 0)
                return (category, health.largest_silent_run,
                        -health.active_cores, -health.asic_id)

            selected = max(candidates, key=rank)
            previous_pending = set(self._pending_degraded)
            current_degraded = {health.asic_id for health in candidates
                                if health.degraded}
            clean_conclusive = {health.asic_id for health in candidates
                                if health.ok and health.conclusive}
            # Only a conclusive clean window clears a pending degradation.
            # Inconclusive windows and disappeared traffic keep it pending.
            self._pending_degraded.difference_update(clean_conclusive)
            self._pending_degraded.update(current_degraded)
            # "All cores active again" is only truthful once every previously
            # degraded ASIC has produced a conclusive clean window. A clean
            # ASIC must not mask another that is inconclusive or absent.
            selected.recovered = bool(
                selected.ok and selected.conclusive
                and selected.asic_id in previous_pending
                and not self._pending_degraded)
            return selected
