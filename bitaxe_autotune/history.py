"""Daily, secret-free JSONL telemetry history.

Records are built from an explicit whitelist, never by dumping the AxeOS API
payload.  In particular stratum URLs/users/passwords, pool data, wallets and
tokens cannot leak into history through a new firmware field.
"""

import datetime as dt
import json
import logging
import math
import os
import re

logger = logging.getLogger(__name__)

def _number(value):
    """Return a finite JSON number, or None for missing/invalid telemetry."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(float(value)):
            return None
    except (OverflowError, ValueError):
        return None
    return value


def _safe_miner_name(name):
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name)).strip("._")
    return safe[:80] or "miner"


def _monitor_whitelist(info):
    monitor = info.get("hashrateMonitor")
    if not isinstance(monitor, dict) or not isinstance(monitor.get("asics"), list):
        return []
    result = []
    for asic_id, asic in enumerate(monitor["asics"]):
        if not isinstance(asic, dict):
            continue
        domains = asic.get("domains")
        result.append({
            "asic_id": asic_id,
            "total": _number(asic.get("total")),
            "domains": ([_number(value) for value in domains]
                        if isinstance(domains, list) else None),
            "errorCount": _number(asic.get("errorCount")),
        })
    return result


def build_record(info, status, now):
    """Build one JSON-serializable record exclusively from allowed fields."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    measured = status.get("measured") or {}
    target = status.get("target") or {}
    corewatch = status.get("corewatch") or {}
    watchdog = status.get("hashrate_watchdog") or {}
    efficiency = status.get("efficiency") or {}
    return {
        "schema": 1,
        "ts": now.isoformat().replace("+00:00", "Z"),
        "miner": str(status.get("miner") or "miner"),
        "mode": status.get("mode"),
        "state": status.get("state"),
        "no_apply": bool(status.get("no_apply")),
        "target": {
            "frequency_mhz": _number(target.get("frequency_mhz")),
            "core_voltage_mv": _number(target.get("core_voltage_mv")),
        },
        "actual": {
            "frequency_mhz": _number(info.get("frequency")),
            "core_voltage_mv": _number(info.get("coreVoltage")),
        },
        "measured": {
            "hashrate_ghs": _number(measured.get("hashrate_ghs")),
            "hashrate_1m_ghs": _number(info.get("hashRate_1m")),
            "hashrate_10m_ghs": _number(info.get("hashRate_10m")),
            "expected_hashrate_ghs": _number(info.get("expectedHashrate")),
            "chip_temp_c": _number(measured.get("chip_temp_c")),
            "vr_temp_c": _number(measured.get("vr_temp_c")),
            "power_w": _number(measured.get("power_w")),
            "input_v": _number(measured.get("input_v")),
            "j_per_th": _number(measured.get("j_per_th")),
            "accepted_shares": _number(measured.get("accepted_shares")),
            "rejected_shares": _number(measured.get("rejected_shares")),
            "mining_paused": (info.get("miningPaused")
                              if isinstance(info.get("miningPaused"), bool)
                              else None),
        },
        "fan": {
            "fanspeed_pct": _number(info.get("fanspeed")),
            "fanrpm": _number(info.get("fanrpm")),
            "min_fan_speed_pct": _number(info.get("minFanSpeed")),
            "temptarget_c": _number(info.get("temptarget")),
        },
        "hashrate_monitor": _monitor_whitelist(info),
        "corewatch": {
            "ok": corewatch.get("ok"),
            "conclusive": corewatch.get("conclusive"),
            "total_results": _number(corewatch.get("total_results")),
            "active_cores": _number(corewatch.get("active_cores")),
            "largest_silent_run": _number(corewatch.get("largest_silent_run")),
            "asic_id": _number(corewatch.get("asic_id")),
            "asics_seen": _number(corewatch.get("asics_seen")),
            "reason": corewatch.get("reason"),
        },
        "hashrate_watchdog": {
            "state": watchdog.get("state"),
            "low_hashrate_checks": _number(
                watchdog.get("low_hashrate_checks")),
            "silent_domain_checks": _number(
                watchdog.get("silent_domain_checks")),
            "silent_domains": watchdog.get("silent_domains") or [],
            "restart_cooldown_remaining_s": _number(
                watchdog.get("restart_cooldown_remaining_s")),
        },
        "efficiency": {
            "state": efficiency.get("state"),
            "best_frequency_mhz": _number(
                efficiency.get("best_frequency_mhz")),
            "best_core_voltage_mv": _number(
                efficiency.get("best_core_voltage_mv")),
            "best_j_per_th": _number(efficiency.get("best_j_per_th")),
            "hold_reason": efficiency.get("hold_reason"),
        },
    }


class HistoryWriter:
    """Append one miner's records to UTC-daily JSONL files with retention."""

    def __init__(self, global_cfg, miner_name):
        self.enabled = bool(global_cfg.get("history_enabled", True))
        configured_dir = global_cfg.get("history_dir")
        self.directory = (configured_dir or os.path.join(
            global_cfg.get("status_dir", "status"), "history"))
        self.retention_days = int(global_cfg.get("history_retention_days", 30))
        self.miner_name = _safe_miner_name(miner_name)
        self._write_failed = False

    def _path(self, day):
        return os.path.join(
            self.directory, f"{self.miner_name}.{day.isoformat()}.jsonl")

    def _apply_retention(self, today):
        cutoff = today - dt.timedelta(days=self.retention_days - 1)
        try:
            names = os.listdir(self.directory)
        except OSError:
            return
        prefix = self.miner_name + "."
        suffix = ".jsonl"
        for name in names:
            # Retention is per miner: never prune another miner's files just
            # because they share the same history directory.
            if not name.startswith(prefix) or not name.endswith(suffix):
                continue
            day_text = name[len(prefix):-len(suffix)]
            try:
                day = dt.date.fromisoformat(day_text)
            except ValueError:
                continue
            if day >= cutoff:
                continue
            path = os.path.join(self.directory, name)
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError as err:
                logger.warning("cannot prune history file %s: %s", path, err)

    def write(self, info, status, now=None):
        """Append one record; history failures never stop the tuner."""
        if not self.enabled:
            return False
        if now is None:
            now = dt.datetime.now(dt.timezone.utc)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=dt.timezone.utc)
        else:
            now = now.astimezone(dt.timezone.utc)
        today = now.date()
        try:
            record = build_record(info, status, now)
            os.makedirs(self.directory, exist_ok=True)
            with open(self._path(today), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False,
                                    allow_nan=False,
                                    separators=(",", ":")) + "\n")
            self._apply_retention(today)
            self._write_failed = False
            return True
        except (OSError, TypeError, ValueError) as err:
            if not self._write_failed:
                logger.warning("%s: telemetry history write failed; will "
                               "retry on the next sample: %s",
                               self.miner_name, err)
                self._write_failed = True
            return False
