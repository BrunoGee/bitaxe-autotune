"""Configuration loading and validation for bitaxe-autotune."""

import copy
import json
import logging

logger = logging.getLogger(__name__)

DEFAULT_GLOBAL = {
    "log_level": "INFO",
    "log_file": "bitaxe-autotune.log",
    "status_dir": "status",
    "snapshot_dir": "snapshots",
    "restore_on_start": False,
    "alert": {
        "webhook_url": None,
        "command": None,
        "repeat_alert_s": 3600,
    },
}

DEFAULT_LIMITS = {
    "max_frequency": 900,
    "min_frequency": 400,
    "max_core_voltage": 1300,
    "min_core_voltage": 1000,
    "max_temp": 66,
    "max_vr_temp": 86,
    "max_power_w": 40,
    "min_input_v": 4.8,
    "max_input_v": 5.5,
}

DEFAULT_TUNING = {
    "sample_interval_s": 15,
    "freq_step": 25,
    "volt_step": 20,
    "climb_interval_s": 300,
    "settle_s": 90,
    "max_ceiling_backoffs": 3,
    "stability_ratio": 0.92,
    "gh_per_mhz": 2.06,
    "hang_identical_reads": 5,
    "hang_restart_enabled": True,
}

DEFAULT_THERMAL = {
    "target_temp": 60,
    "hysteresis_c": 2,
}

DEFAULT_COREWATCH = {
    "enabled": True,
    "num_cores": 128,
    "window_s": 600,
    "min_results": 150,
    "min_silent_run": 16,
    "max_backoffs": 3,
    "backoff_freq_step": 25,
}

MODES = ("climb", "hold", "thermal")


def _deep_merge(base, override):
    """Merge dict `override` into a copy of dict `base` (nested dicts merged)."""
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return out
    for key, value in override.items():
        if (key in out and isinstance(out[key], dict)
                and isinstance(value, dict)):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path):
    """Load and validate the JSON config file.

    Returns a dict with keys: global (settings), miners (list).
    Raises ValueError on invalid content.
    """
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)

    if not isinstance(raw, dict):
        raise ValueError("config root must be a JSON object")
    miners = raw.get("miners")
    if not isinstance(miners, list) or not miners:
        raise ValueError("config must contain a non-empty 'miners' list")

    cfg = {"global": _deep_merge(
        DEFAULT_GLOBAL, {k: v for k, v in raw.items() if k != "miners"})}

    cfg["miners"] = []
    for i, miner in enumerate(miners):
        if not isinstance(miner, dict) or "ip" not in miner:
            raise ValueError(f"miners[{i}] must be an object with at least "
                             "an 'ip' field")
        entry = {
            "name": miner.get("name") or f"bitaxe-{miner['ip']}",
            "ip": miner["ip"],
            "password": miner.get("password"),
            "mode": miner.get("mode", "climb"),
            "start": {
                "frequency": int(miner.get("start", {}).get("frequency", 525)),
                "coreVoltage": int(miner.get("start", {}).get("coreVoltage", 1150)),
            },
            "limits": _deep_merge(DEFAULT_LIMITS, miner.get("limits", {})),
            "tuning": _deep_merge(DEFAULT_TUNING, miner.get("tuning", {})),
            "thermal": _deep_merge(DEFAULT_THERMAL, miner.get("thermal", {})),
            "corewatch": _deep_merge(DEFAULT_COREWATCH, miner.get("corewatch", {})),
        }
        if entry["mode"] not in MODES:
            raise ValueError(f"miners[{i}].mode must be one of "
                             f"{', '.join(MODES)}")
        lim = entry["limits"]
        if lim["min_frequency"] >= lim["max_frequency"]:
            raise ValueError(f"miners[{i}]: min_frequency must be < max_frequency")
        if lim["min_core_voltage"] >= lim["max_core_voltage"]:
            raise ValueError(f"miners[{i}]: min_core_voltage must be < max_core_voltage")
        if entry["thermal"]["target_temp"] >= lim["max_temp"]:
            raise ValueError(f"miners[{i}]: thermal.target_temp must be "
                             "< limits.max_temp")
        tun = entry["tuning"]
        # guard against configs that would make the daemon misbehave:
        # a 0 sample interval = busy loop hammering the API, a 0 gh_per_mhz
        # = ZeroDivisionError in the wizard, 1 hang read = restart on every
        # single sample
        if tun["sample_interval_s"] <= 0:
            raise ValueError(f"miners[{i}]: tuning.sample_interval_s must "
                             "be > 0")
        if tun["gh_per_mhz"] <= 0:
            raise ValueError(f"miners[{i}]: tuning.gh_per_mhz must be > 0")
        if tun["stability_ratio"] <= 0:
            raise ValueError(f"miners[{i}]: tuning.stability_ratio must be "
                             "> 0")
        if int(tun["hang_identical_reads"]) < 2:
            raise ValueError(f"miners[{i}]: tuning.hang_identical_reads must "
                             "be >= 2")
        if tun["freq_step"] <= 0 or tun["volt_step"] <= 0:
            raise ValueError(f"miners[{i}]: freq_step and volt_step must "
                             "be > 0")
        cw = entry["corewatch"]
        if int(cw["num_cores"]) < 1:
            raise ValueError(f"miners[{i}]: corewatch.num_cores must be >= 1")
        if cw["window_s"] <= 0:
            raise ValueError(f"miners[{i}]: corewatch.window_s must be > 0")
        if int(cw["min_silent_run"]) < 1:
            raise ValueError(f"miners[{i}]: corewatch.min_silent_run must be "
                             ">= 1")
        if int(cw["max_backoffs"]) < 0:
            raise ValueError(f"miners[{i}]: corewatch.max_backoffs must be "
                             ">= 0")
        cfg["miners"].append(entry)

    logger.info("Config loaded: %d miner(s): %s",
                len(cfg["miners"]),
                ", ".join(m["name"] for m in cfg["miners"]))
    return cfg
