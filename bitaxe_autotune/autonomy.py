"""Small autonomous-recovery state machine used by the per-miner tuner.

The controller never chooses a frequency or voltage. The per-miner validated
``safe`` preset remains the only pair that can be applied during recovery.
"""

from collections import deque


class AutonomyController:
    """Track incidents, continuous stable recovery and manual intervention."""

    def __init__(self, config):
        self.enabled = bool(config.get("enabled", False))
        self.recovery_s = float(config.get("recovery_s", 1800))
        self.max_incidents = int(config.get("max_incidents", 3))
        self.incident_window_s = float(config.get("incident_window_s", 3600))
        self.retry_s = float(config.get("retry_s", 60))
        self.state = "normal" if self.enabled else "disabled"
        self.reason = ""
        self.incidents = deque()
        self.recovery_since = None
        self.last_safe_attempt = None
        self.safe_applied = False
        self.safe_attempts = 0

    def _prune(self, now):
        cutoff = now - self.incident_window_s
        while self.incidents and self.incidents[0] < cutoff:
            self.incidents.popleft()

    def begin_incident(self, reason, now):
        """Register a new protective hold and return the required action."""
        if not self.enabled:
            return "disabled"
        if self.state == "intervention":
            return "intervention"
        self._prune(now)
        self.incidents.append(float(now))
        self.reason = str(reason)
        self.recovery_since = None
        self.last_safe_attempt = None
        self.safe_applied = False
        self.safe_attempts = 0
        if len(self.incidents) >= self.max_incidents:
            self.state = "intervention"
        else:
            self.state = "recovery"
        return self.state

    def mark_safe_attempt(self, now):
        self.last_safe_attempt = float(now)
        self.safe_attempts += 1

    def mark_safe_applied(self, now):
        if self.state == "recovery":
            self.safe_applied = True
            self.recovery_since = None
            self.last_safe_attempt = float(now)
            self.safe_attempts = 0

    def require_intervention(self, reason):
        self.state = "intervention"
        self.reason = str(reason)
        self.recovery_since = None

    def update(self, now, stable):
        """Return ``retry`` or ``resume`` when the tuner must act."""
        if self.state != "recovery":
            return None
        if not stable:
            self.recovery_since = None
        if not self.safe_applied:
            if (self.last_safe_attempt is None
                    or now - self.last_safe_attempt >= self.retry_s):
                return "retry"
            return None
        if not stable:
            return None
        if self.recovery_since is None:
            self.recovery_since = float(now)
        if now - self.recovery_since >= self.recovery_s:
            self.state = "normal"
            self.reason = ""
            self.recovery_since = None
            self.last_safe_attempt = None
            self.safe_applied = False
            self.safe_attempts = 0
            return "resume"
        return None

    def status(self, now):
        self._prune(now)
        remaining = None
        if (self.state == "recovery" and self.safe_applied
                and self.recovery_since is not None):
            remaining = max(0.0, self.recovery_s - (now - self.recovery_since))
        return {
            "enabled": self.enabled,
            "state": self.state,
            "reason": self.reason,
            "incidents_in_window": len(self.incidents),
            "max_incidents": self.max_incidents,
            "incident_window_s": self.incident_window_s,
            "recovery_s": self.recovery_s,
            "recovery_remaining_s": remaining,
            "safe_applied": self.safe_applied,
            "safe_attempts": self.safe_attempts,
        }
