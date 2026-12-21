"""Sliding-window per-core hit analysis: detects contiguous silent cores.

ESP-Miner logs every accepted share as an `asic_result` line mentioning the
core that produced it (`Core: X/Y`). A healthy chip hits all cores roughly
uniformly over time. When a contiguous block of cores goes completely silent
while traffic is sufficient, the chip is misbehaving at the current
frequency/voltage (typically undervolted for that clock): hashes are computed
but invalid, so the hashrate drops WITHOUT any share rejection showing up.
"""

import time
import logging
from collections import deque
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Core count per ASIC model, as reported by /api/system/info (asicModel).
# Used to auto-fill corewatch.num_cores when the user did not set it.
ASIC_CORES = {
    "BM1366": 80,
    "BM1368": 120,
    "BM1370": 128,
    "BM1397": 128,
}


def cores_for_model(asic_model):
    """Return the core count for an ASIC model string, or None if unknown.

    Accepts small variations ('BM1370', 'bm1370', 'BM1370 rev A').
    """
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

    @property
    def degraded(self):
        return not self.ok


class CoreWatcher:
    """Sliding-window histogram of per-core nonce hits."""

    def __init__(self, num_cores=128, window_s=600.0, min_results=150,
                 min_silent_run=16):
        self.num_cores = num_cores
        self.window_s = window_s
        self.min_results = min_results
        self.min_silent_run = min_silent_run
        self._events = deque()  # (timestamp, core_id)
        self._last_degraded = False

    def add(self, core_id, timestamp=None):
        """Record one asic_result hit for `core_id`."""
        if timestamp is None:
            timestamp = time.monotonic()
        self._events.append((timestamp, int(core_id)))

    def _prune(self, now):
        horizon = now - self.window_s
        while self._events and self._events[0][0] < horizon:
            self._events.popleft()

    def reset(self):
        """Clear the window (used right after a corrective action)."""
        self._events.clear()
        self._last_degraded = False

    def health(self, now=None):
        """Evaluate core health over the current window.

        Returns CoreHealth. `ok=False` means a contiguous block of at least
        `min_silent_run` cores produced zero hits while the window contains
        at least `min_results` hits overall (guard against low traffic).
        """
        if now is None:
            now = time.monotonic()
        self._prune(now)

        counts = [0] * self.num_cores
        total = 0
        for _, core_id in self._events:
            if 0 <= core_id < self.num_cores:
                counts[core_id] += 1
                total += 1

        if total < self.min_results:
            self._last_degraded = False
            # report the cores actually seen, not num_cores: the status JSON
            # must not claim all cores are active on an inconclusive window
            active = sum(1 for c in counts if c > 0)
            return CoreHealth(ok=True, total_results=total,
                              active_cores=active,
                              reason=f"only {total} results in window "
                                     f"(< {self.min_results}), not conclusive")

        silent = [i for i in range(self.num_cores) if counts[i] == 0]
        active = self.num_cores - len(silent)

        # longest contiguous silent run (circular: last and 0 are neighbours)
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
        if best_run > self.num_cores:
            best_run = self.num_cores

        degraded = best_run >= self.min_silent_run
        if degraded:
            reason = (f"{best_run} contiguous silent cores "
                      f"(start core {best_start})")
        elif silent:
            reason = f"{len(silent)} scattered silent cores (normal variance)"
        else:
            reason = "all cores active"

        was_degraded = self._last_degraded
        self._last_degraded = degraded
        health = CoreHealth(ok=not degraded, total_results=total,
                            active_cores=active, silent_cores=silent,
                            largest_silent_run=best_run,
                            largest_silent_run_start=best_start,
                            reason=reason)
        health.recovered = was_degraded and not degraded
        return health
