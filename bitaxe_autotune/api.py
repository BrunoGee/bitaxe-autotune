"""Minimal AxeOS (ESP-Miner) HTTP API client, stdlib only.

Endpoints used:
  GET   /api/system/info     live telemetry (all firmware generations)
  PATCH /api/system          live settings change on ESP-Miner v2.x
                             ("Unified" AxeOS): {"coreVoltage": mV,
                             "frequency": MHz}, applied without reboot and
                             without interrupting mining.
  POST  /api/system/restart  explicit restart (used on frozen hashrate).

Only PATCH /api/system is used for settings. The old PATCH
/api/system/info fallback was removed in 2.0.1: all inspected official
ESP-Miner v2.x firmwares already use /api/system.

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

# v2.4: default AxeOS paths; every instance can override them from the
# config (global.api.*_path) so other miner firmwares are supported.
DEFAULT_INFO_PATH = "/api/system/info"
DEFAULT_SETTINGS_PATH = "/api/system"
DEFAULT_RESTART_PATH = "/api/system/restart"
# backward-compatible alias (tests and older scripts import it)
SETTINGS_PATH = DEFAULT_SETTINGS_PATH


class AxeOSClient:
    """Small retrying HTTP client for one miner."""

    def __init__(self, ip, password=None, timeout=10, retries=3,
                 retry_sleep=2.0, info_path=DEFAULT_INFO_PATH,
                 settings_path=DEFAULT_SETTINGS_PATH,
                 restart_path=DEFAULT_RESTART_PATH):
        self.base = f"http://{ip}"
        self.timeout = timeout
        self.retries = retries
        self.retry_sleep = retry_sleep
        self.info_path = info_path
        self.settings_path = settings_path
        self.restart_path = restart_path
        self.headers = {"Content-Type": "application/json"}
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
        """Return the configured info endpoint as a dict, or None."""
        return self._request(self.info_path)

    def patch_settings(self, core_voltage_mv, frequency_mhz, extra=None):
        """Apply frequency/coreVoltage live (no reboot). True on success.

        2.0.1: only PATCH /api/system is attempted. A 404 or
        {"error":"unknown route"} is a firmware mismatch and fails loudly;
        there is no legacy-route fallback.

        2.3: `extra` merges additional fields into the SAME request (e.g.
        the anticipative fan floor bundled with a climb probe), so the
        miner never sees two PATCHes where one suffices.
        """
        payload = {"coreVoltage": int(core_voltage_mv),
                   "frequency": int(frequency_mhz)}
        if extra:
            payload.update(extra)
        return self._request(self.settings_path, method="PATCH",
                             payload=payload) is not None

    def patch_fields(self, payload):
        """PATCH arbitrary settings fields (v2.3 fan management).

        Used for fields that must NOT be confused with a tuning change:
        unlike patch_settings this never touches frequency/coreVoltage and
        the caller is responsible for building the payload (fan keys only:
        autofanspeed, temptarget, minFanSpeed, ...). True on success.
        """
        clean = {k: v for k, v in (payload or {}).items()
                 if k not in ("frequency", "coreVoltage")}
        if not clean:
            return False
        return self._request(self.settings_path, method="PATCH",
                             payload=clean) is not None

    def restart(self):
        """Ask the miner to restart. True on success."""
        return self._request(self.restart_path, method="POST") is not None
