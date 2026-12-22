"""Confirmed low-hashrate and silent-domain watchdogs.

The checks are deliberately independent from the tuning mode.  They use the
API's smoothed GH/s values and ``expectedHashrate``; hash domains from
``hashrateMonitor`` are a different signal from per-core WebSocket hits.

A suspect sample pauses tuning but does not restart anything.  Restart requires
several consecutive checks for the same fault, and all restart sources share
this object's startup grace and cooldown when the tuner calls ``note_restart``.
"""

import math
import time


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def hashrate_readings(info):
    """Return non-negative smoothed GH/s readings, or None if invalid.

    A present but invalid smoothed field invalidates the sample instead of
    silently falling back to a noisier instantaneous value.  Instantaneous
    ``hashRate`` is used only when no smoothed field exists.
    """
    groups = (("hashRate_1m", "hashRate_10m"),
              ("hashRate1m", "hashRate10m"),
              ("hashRate",))
    for keys in groups:
        present = [key for key in keys if key in info]
        if not present:
            continue
        readings = []
        for key in present:
            value = info.get(key)
            if not _finite_number(value) or value < 0:
                return None
            readings.append(float(value))
        return readings or None
    return None


def silent_domains(info):
    """Return ``[(asic_id, domain_id), ...]`` for a valid monitor sample.

    None means that the field is absent, malformed or wholly zero, so no
    domain conclusion is possible. An empty list is a valid, healthy monitor
    sample. An all-zero monitor is inconclusive rather than proof that every
    domain died: global near-zero/hang checks handle total loss, and positive
    global hashrate makes a zero monitor suspect/stale. Domain values are
    compared to zero only; their units are not needed here.
    """
    monitor = info.get("hashrateMonitor")
    if not isinstance(monitor, dict):
        return None
    asics = monitor.get("asics")
    if not isinstance(asics, list) or not asics:
        return None
    dead = []
    positive_domain_seen = False
    for asic_id, asic in enumerate(asics):
        if not isinstance(asic, dict):
            return None
        total = asic.get("total")
        domains = asic.get("domains")
        if not _finite_number(total) or total < 0:
            return None
        if not isinstance(domains, list) or not domains:
            return None
        for domain_id, value in enumerate(domains):
            if not _finite_number(value) or value < 0:
                return None
            if value == 0:
                dead.append((asic_id, domain_id))
            else:
                positive_domain_seen = True
    if not positive_domain_seen:
        return None
    return dead


def _decision(code, message, data=None, *, alert=False, restart=False,
              confirmed=False, level="WARN"):
    return {
        "code": code,
        "message": message,
        "data": data or {},
        "alert": alert,
        "restart": restart,
        "confirmed": confirmed,
        "level": level,
    }


class HashrateWatchdog:
    """Consecutive-sample detector with shared restart suppression."""

    def __init__(self, config=None):
        cfg = config or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.domains_enabled = bool(cfg.get("domains_enabled", True))
        self.low_ratio = float(cfg.get("low_ratio", 0.80))
        self.near_zero_ratio = float(cfg.get("near_zero_ratio", 0.10))
        self.confirm_checks = max(1, int(cfg.get("confirm_checks", 5)))
        self.startup_grace_s = float(cfg.get("startup_grace_s", 300))
        self.restart_cooldown_s = float(cfg.get("restart_cooldown_s", 21600))
        self.low_count = 0
        self.domain_count = 0
        self._domain_signature = None
        self._dead_domains = []
        self._last_decision = "init"
        self._last_restart = None
        self._grace_until = None
        self._last_readings = []
        self._last_expected = None

    def reset_counts(self):
        self.low_count = 0
        self.domain_count = 0
        self._domain_signature = None
        self._dead_domains = []

    def reset(self, now=None, grace=False):
        """Clear pending evidence, optionally adding a post-outage grace."""
        self.reset_counts()
        if grace:
            if now is None:
                now = time.monotonic()
            self._grace_until = now + self.startup_grace_s
        self._last_decision = "reset"

    def note_restart(self, now=None):
        """Record any successful restart, including hang/core restarts."""
        if now is None:
            now = time.monotonic()
        self._last_restart = now
        self._grace_until = now + self.startup_grace_s
        self.reset_counts()
        self._last_decision = "restart"

    def _cooldown_remaining(self, now):
        if self._last_restart is None:
            return 0.0
        return max(0.0, self.restart_cooldown_s - (now - self._last_restart))

    def _fault_decision(self, kind, now, readings, expected):
        is_domain = kind == "domains"
        count = self.domain_count if is_domain else self.low_count
        prefix = "silent_domains" if is_domain else "low_hashrate"
        check_label = "check" if count == 1 else "checks"
        if is_domain:
            domains = [{"asic_id": asic, "domain_id": domain}
                       for asic, domain in self._dead_domains]
            detail = (f"ASIC/domain(s) {domains} at zero for "
                      f"{count} consecutive {check_label}")
            data = {"domains": domains, "expected_hashrate_ghs": expected,
                    "hashrate_readings_ghs": readings}
        else:
            ratio = max(readings) / expected
            detail = (f"{max(readings):.1f} GH/s versus {expected:.1f} "
                      f"expected ({ratio:.1%}) for {count} consecutive "
                      f"{check_label}")
            data = {"ratio": ratio, "expected_hashrate_ghs": expected,
                    "hashrate_readings_ghs": readings}
        if count < self.confirm_checks:
            self._last_decision = prefix + "_candidate"
            return _decision(prefix, detail + "; tuning paused", data)
        cooldown = self._cooldown_remaining(now)
        if cooldown > 0:
            self._last_decision = prefix + "_cooldown"
            return _decision(
                prefix + "_persist",
                detail + f"; restart suppressed for {cooldown:.0f}s more, "
                "manual check advised", data, alert=True, confirmed=True,
                level="ERROR")
        self._last_decision = prefix + "_confirmed"
        return _decision(prefix + "_restart", detail + "; restarting miner",
                         data, alert=True, restart=True, confirmed=True)

    def update(self, info, now, expected_hashrate):
        """Consume one API sample and return a tuning-blocking decision.

        The returned decision never itself performs I/O.  ``restart=True``
        asks the tuner to restart; candidate and cooldown decisions only pause
        tuning.  None means that this watchdog has no objection this cycle.
        """
        if not self.enabled:
            return None
        if self._grace_until is None:
            self._grace_until = now + self.startup_grace_s
        if info.get("miningPaused") is True:
            self.reset_counts()
            self._last_decision = "mining_paused"
            return _decision("mining_paused", "mining paused; tuning paused")
        uptime = info.get("uptimeSeconds")
        if (_finite_number(uptime) and 0 <= uptime < self.startup_grace_s):
            self.reset_counts()
            self._last_decision = "startup_grace"
            return None
        if now < self._grace_until:
            self.reset_counts()
            self._last_decision = "startup_grace"
            return None
        if not _finite_number(expected_hashrate) or expected_hashrate <= 0:
            self.reset_counts()
            self._last_decision = "expected_unavailable"
            return None
        expected = float(expected_hashrate)
        readings = hashrate_readings(info)
        if not readings:
            self.reset_counts()
            self._last_decision = "hashrate_unavailable"
            return None
        self._last_readings = readings
        self._last_expected = expected
        if min(readings) <= expected * self.near_zero_ratio:
            self.reset_counts()
            self._last_decision = "near_zero"
            return _decision(
                "hashrate_near_zero",
                "hashrate near zero; pool/pause fault not restarted",
                {"expected_hashrate_ghs": expected,
                 "hashrate_readings_ghs": readings})

        low = max(readings) < expected * self.low_ratio
        self.low_count = self.low_count + 1 if low else 0

        dead = silent_domains(info) if self.domains_enabled else None
        if dead:
            signature = tuple(dead)
            if signature == self._domain_signature:
                self.domain_count += 1
            else:
                self._domain_signature = signature
                self.domain_count = 1
            self._dead_domains = list(dead)
        else:
            self.domain_count = 0
            self._domain_signature = None
            self._dead_domains = []

        domain_ready = self.domain_count >= self.confirm_checks
        low_ready = self.low_count >= self.confirm_checks
        if domain_ready:
            return self._fault_decision("domains", now, readings, expected)
        if low_ready:
            return self._fault_decision("low", now, readings, expected)
        if self.domain_count:
            return self._fault_decision("domains", now, readings, expected)
        if self.low_count:
            return self._fault_decision("low", now, readings, expected)
        self._last_decision = "ok"
        return None

    def status(self, now=None):
        if now is None:
            now = time.monotonic()
        grace_remaining = (0.0 if self._grace_until is None
                           else max(0.0, self._grace_until - now))
        return {
            "enabled": self.enabled,
            "domains_enabled": self.domains_enabled,
            "state": self._last_decision,
            "low_hashrate_checks": self.low_count,
            "silent_domain_checks": self.domain_count,
            "silent_domains": [
                {"asic_id": asic, "domain_id": domain}
                for asic, domain in self._dead_domains],
            "confirm_checks": self.confirm_checks,
            "low_ratio": self.low_ratio,
            "near_zero_ratio": self.near_zero_ratio,
            "startup_grace_remaining_s": grace_remaining,
            "restart_cooldown_remaining_s": self._cooldown_remaining(now),
            "restart_cooldown_s": self.restart_cooldown_s,
            "last_hashrate_readings_ghs": list(self._last_readings),
            "last_expected_hashrate_ghs": self._last_expected,
        }
