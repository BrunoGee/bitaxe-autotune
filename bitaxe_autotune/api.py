"""Minimal AxeOS (ESP-Miner) HTTP API client, stdlib only.

Endpoints used:
  GET   /api/system/info     live telemetry (all firmware generations)
  PATCH /api/system          live settings change on ESP-Miner v2.15.x
                             ("Unified" AxeOS): {"coreVoltage": mV,
                             "frequency": MHz}, applied without reboot and
                             without interrupting mining.
  PATCH /api/system/info     legacy settings route of older firmware
                             generations; tried automatically when the
                             device answers {"error":"unknown route"}.
  POST  /api/system/restart  explicit restart (used on frozen hashrate).

The settings route is auto-detected once per miner and remembered: the
first PATCH that works wins, so a mixed fleet works without configuration.

When a web password is set, AxeOS expects HTTP Basic auth with an empty
username: base64(":password").
"""

import base64
import json
import logging
import time
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

SETTINGS_PATH = "/api/system"
LEGACY_SETTINGS_PATH = "/api/system/info"


class AxeOSClient:
    """Small retrying HTTP client for one Bitaxe."""

    def __init__(self, ip, password=None, timeout=10, retries=3,
                 retry_sleep=2.0):
        self.base = f"http://{ip}"
        self.timeout = timeout
        self.retries = retries
        self.retry_sleep = retry_sleep
        self.headers = {"Content-Type": "application/json"}
        self._settings_path = None
        self._last_unknown_route = False
        if password:
            token = base64.b64encode(f":{password}".encode()).decode()
            self.headers["Authorization"] = f"Basic {token}"

    def _request(self, path, method="GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        last_err = None
        self._last_unknown_route = False
        for attempt in range(self.retries):
            req = urllib.request.Request(self.base + path, data=data,
                                         headers=self.headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read().decode("utf-8", "replace")
                    return json.loads(body) if body.strip() else {}
            except urllib.error.HTTPError as err:
                body = ""
                try:
                    body = err.read().decode("utf-8", "replace")
                except Exception:  # pragma: no cover - defensive
                    pass
                if err.code in (401, 403):
                    logger.warning("%s %s: HTTP %d, check the AxeOS "
                                   "password for %s", method, path, err.code,
                                   self.base)
                    return None
                if err.code == 404 or "unknown route" in body:
                    # Wrong route for this firmware generation: retrying
                    # the same route is useless.
                    self._last_unknown_route = True
                    logger.debug("%s %s: unknown route on %s", method, path,
                                 self.base)
                    return None
                last_err = err
                if attempt < self.retries - 1:
                    time.sleep(self.retry_sleep)
            except (urllib.error.URLError, OSError, ValueError) as err:
                last_err = err
                if attempt < self.retries - 1:
                    time.sleep(self.retry_sleep)
        logger.debug("%s %s failed after %d tries: %s",
                     method, path, self.retries, last_err)
        return None

    def get_info(self):
        """Return /api/system/info as a dict, or None on failure."""
        return self._request("/api/system/info")

    def patch_settings(self, core_voltage_mv, frequency_mhz):
        """Apply frequency/coreVoltage live (no reboot). True on success.

        Tries the v2.15.x route first, then the legacy route, and remembers
        the route that worked so later PATCHes go straight to it.
        """
        payload = {"coreVoltage": int(core_voltage_mv),
                   "frequency": int(frequency_mhz)}
        if self._settings_path is not None:
            paths = [self._settings_path]
        else:
            paths = [SETTINGS_PATH, LEGACY_SETTINGS_PATH]
        for path in paths:
            if self._request(path, method="PATCH", payload=payload) is not None:
                if self._settings_path != path:
                    logger.info("settings route for %s: %s", self.base, path)
                    self._settings_path = path
                return True
            if not self._last_unknown_route:
                # Network or auth failure: the legacy route will not help.
                break
        return False

    def restart(self):
        """Ask the miner to restart. True on success."""
        return self._request("/api/system/restart", method="POST") is not None
