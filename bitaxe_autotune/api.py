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
import http.client
import json
import logging
import math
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


def normalize_frequency_mhz(frequency_mhz, minimum=None, maximum=None):
    """Return the whole-MHz value sent to AxeOS, within optional bounds.

    The API has always truncated fractional MHz. Keep that wire behavior and
    let the tuner align its internal target instead of rounding a protective
    reduction upward. Fractional bounds use the nearest integer inside them.
    """
    lower = (int(math.ceil(float(minimum)))
             if minimum is not None else None)
    upper = (int(math.floor(float(maximum)))
             if maximum is not None else None)
    if lower is not None and upper is not None and lower > upper:
        raise ValueError("frequency bounds contain no whole-MHz value")
    normalized = int(frequency_mhz)
    if lower is not None:
        normalized = max(normalized, lower)
    if upper is not None:
        normalized = min(normalized, upper)
    return normalized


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
        self._unknown_route_warned = False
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
                    # v2.4.4 (review R2-13): the flag used to be written but
                    # never read anywhere; warn once so a path mismatch is
                    # visible in the journal instead of dying silently.
                    if not self._unknown_route_warned:
                        self._unknown_route_warned = True
                        logger.warning(
                            "%s %s: unknown route on %s (firmware/API "
                            "generation mismatch; check the global.api.*_path "
                            "settings)", method, path, self.base)
                    return None
                last_err = err
                if attempt < self.retries - 1:
                    time.sleep(self.retry_sleep)
            except (urllib.error.URLError, http.client.HTTPException,
                    OSError, ValueError) as err:
                last_err = err
                if attempt < self.retries - 1:
                    time.sleep(self.retry_sleep)
        logger.debug("%s %s failed after %d tries: %s",
                     method, path, self.retries, last_err)
        return None

    def get_info(self):
        """Return the configured info endpoint as a dict, or None.

        v2.4.4 (review R2-7/R2-8): a 200 whose body is not a JSON object
        (empty body, list, scalar) is NOT valid telemetry: return None
        so the callers treat the miner as unreachable instead of feeding
        a non-dict to the watchdogs (which used to kill the tuner thread).
        """
        body = self._request(self.info_path)
        if not isinstance(body, dict) or not body:
            return None
        return body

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
                   "frequency": normalize_frequency_mhz(frequency_mhz)}
        if extra:
            payload.update(extra)
        # v2.4.4 (review R2-7): a PATCH is only CONFIRMED by a JSON object
        # answer; anything else (empty body, scalar) is a lie, not a
        # confirmation.
        return isinstance(self._request(self.settings_path, method="PATCH",
                                        payload=payload), dict)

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
        # v2.4.4 (review R2-7): same dict-confirmation rule as
        # patch_settings.
        return isinstance(self._request(self.settings_path, method="PATCH",
                                        payload=clean), dict)

    def restart(self):
        """Ask the miner to restart. True on success.

        v2.4.4 (review R2-7): the request is only ACCEPTED when the miner
        answers with a JSON object; an empty or non-object body does not
        confirm anything.
        """
        return isinstance(self._request(self.restart_path, method="POST"),
                          dict)
