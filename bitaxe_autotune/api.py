"""Minimal AxeOS (ESP-Miner) HTTP API client, stdlib only.

Endpoints used (ESP-Miner v2.15.x):
  GET   /api/system/info     live telemetry (hashRate, temp, vrTemp, power,
                             voltage in mV, frequency, coreVoltage, ...)
  PATCH /api/system          live settings change: {"coreVoltage": mV,
                             "frequency": MHz}. Applied WITHOUT reboot and
                             without interrupting mining.
  POST  /api/system/restart  explicit restart (used on frozen hashrate).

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


class AxeOSClient:
    """Small retrying HTTP client for one Bitaxe."""

    def __init__(self, ip, password=None, timeout=10, retries=3,
                 retry_sleep=2.0):
        self.base = f"http://{ip}"
        self.timeout = timeout
        self.retries = retries
        self.retry_sleep = retry_sleep
        self.headers = {"Content-Type": "application/json"}
        if password:
            token = base64.b64encode(f":{password}".encode()).decode()
            self.headers["Authorization"] = f"Basic {token}"

    def _request(self, path, method="GET", payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        last_err = None
        for attempt in range(self.retries):
            req = urllib.request.Request(self.base + path, data=data,
                                         headers=self.headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read().decode("utf-8", "replace")
                    return json.loads(body) if body.strip() else {}
            except urllib.error.HTTPError as err:
                # auth/config errors will not fix themselves with a retry
                if err.code in (401, 403):
                    logger.warning("%s %s: HTTP %d, check the AxeOS "
                                   "password for %s", method, path, err.code,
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
        """Apply frequency/coreVoltage live (no reboot). True on success."""
        payload = {"coreVoltage": int(core_voltage_mv),
                   "frequency": int(frequency_mhz)}
        return self._request("/api/system", method="PATCH",
                             payload=payload) is not None

    def restart(self):
        """Ask the miner to restart. True on success."""
        return self._request("/api/system/restart", method="POST") is not None
