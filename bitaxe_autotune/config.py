"""Configuration loading and validation for bitaxe-autotune."""

import copy
import json
import logging
import math
import re

from .envelope import VALIDATED_KEYS, pair_violation

logger = logging.getLogger(__name__)

DEFAULT_GLOBAL = {
    "log_level": "INFO",
    "log_file": "bitaxe-autotune.log",
    "status_dir": "status",
    "snapshot_dir": "snapshots",
    "curve_dir": "curves",
    "history_enabled": True,
    # None keeps history beside the status files in <status_dir>/history.
    "history_dir": None,
    "history_retention_days": 30,
    "restore_on_start": False,
    # Generic BM1370 research ceilings, not targets. Each miner may narrow
    # these bounds; higher per-miner maxima are clamped with a visible warning.
    "hard_envelope": {
        "max_frequency": 900,
        "max_core_voltage": 1300,
        "max_vr_temp": 85,
    },
    "alert": {
        "webhook_url": None,
        "command": None,
        "repeat_alert_s": 3600,
        # v2.3: minimum severity sent to the webhook. "INFO" restores the
        # pre-2.3 behaviour (progress messages included); "WARN" only sends
        # warnings and errors; "ERROR" only errors. The log file and the
        # per-miner status always keep every alert.
        "min_level": "WARN",
        # v2.4.1: alerting overhaul defaults (see alerts.py, messages_*.py).
        "language": "fr",
        "show_code": True,
        "show_hint": True,
        "notify_on_start": True,
        "zombie_after_s": 600,
        # v2.4.2: interval (s) of the light firmware watcher that reads only
        # the `version` field of each miner's info endpoint and sends one
        # "ESP-Miner updated" notice per change. 0 disables the watcher.
        "firmware_check_interval_s": 300,
    },
    # HTTP client behaviour towards the miners (all configurable so a slow
    # WiFi or a loaded miner can be accommodated without touching the code).
    # v2.4: the endpoint paths themselves are configurable too, so the
    # daemon is not tied to the AxeOS/ESP-Miner route layout: another miner
    # firmware can expose its own paths in the INI.
    "api": {
        "timeout_s": 10,
        "retries": 3,
        "retry_sleep_s": 2.0,
        "info_path": "/api/system/info",
        "settings_path": "/api/system",
        "restart_path": "/api/system/restart",
        "ws_path": "/api/ws",
    },
    # v2.4: the daemon writes a secret-free copy of its effective config to
    # <status_dir>/config.public.json (mode 0644) so `status.sh` can be run
    # without sudo. Set false to disable.
    "status_public_config": True,
    # v2.4: defaults for tools/export-history.sh (remote and base path, e.g.
    # "gdrive" and "bitaxe"). null = the tool refuses to guess and requires
    # explicit arguments.
    "export_remote": None,
    "export_base_path": None,
}

# A safe preset is deliberately opt-in: a frequency/voltage pair that is
# safe on one Bitaxe is not necessarily safe on another one.  The example
# config shows how to enable it after validating the pair on each miner.
DEFAULT_SAFE = {
    "frequency": None,
    "coreVoltage": None,
    "on_exit": False,
    "on_unreachable": False,
    "unreachable_after_s": 300.0,
}

DEFAULT_LIMITS = {
    "max_frequency": 900,
    "min_frequency": 400,
    "max_core_voltage": 1300,
    "min_core_voltage": 1000,
    "max_temp": 66,
    "max_vr_temp": 85,
    "max_power_w": 40,
    # Soft margins start a gradual backoff before the hard ceilings above.
    # Set a margin to 0 to disable that soft threshold.
    "temp_margin_c": 3.0,
    "vr_temp_margin_c": 5.0,
    "power_margin_w": 2.0,
    "min_input_v": 4.8,
    "max_input_v": 5.5,
    # Optional low-rail soft margin in volts.  Zero preserves the legacy
    # behaviour; a positive value starts backing off before min_input_v.
    "input_margin_v": 0.0,
}

DEFAULT_TUNING = {
    "sample_interval_s": 15,
    "freq_step": 25,
    "volt_step": 20,
    "climb_interval_s": 0,
    # A candidate settles for 90 s before its verdict window starts.
    "settle_s": 90,
    "max_ceiling_backoffs": 3,
    "stability_ratio": 0.92,
    # Measure the actual hashrate gain after every tuner-initiated frequency
    # step. A flat/unproductive step restores the best stable pair and latches
    # a climb hold instead of raising voltage or continuing to climb.
    "climb_progress_enabled": True,
    "climb_min_gain_ratio": 0.01,
    # After a protective restart, restore start and wait for a fresh settle
    # plus consecutive healthy hashrate samples before tuning again.
    "post_restart_settle_s": 300,
    "post_restart_healthy_samples": 2,
    "gh_per_mhz": 2.06,
    "hang_identical_reads": 5,
    "hang_restart_enabled": True,
    # rapid raw-hashrate confirmation before a hang restart (10 x 2 s);
    # set hang_confirm_readings to 1 to restore the pre-1.5 behaviour
    "hang_confirm_readings": 10,
    "hang_confirm_interval_s": 2.0,
    # share-rejection watchdog: > reject_rate_warn_pct rejected shares in
    # an interval (with at least reject_min_shares shares) means the chip
    # computes invalid hashes (undervolted for the current clock)
    "reject_rate_warn_pct": 1.5,
    "reject_min_shares": 5,
    # learned voltage curve: records every confirmed-stable (freq, volt)
    # pair and reuses it (climb jumps, backoff drops, divergence fix).
    # curve_enabled false disables both learning and usage
    "curve_enabled": True,
    # voltage above the learned curve that triggers a divergence
    # correction (0 disables the correction, learning still happens)
    "curve_divergence_gap_mv": 60,
}

DEFAULT_PERFORMANCE = {
    # 2.0.1: the only supported policy is windowed (complete, equivalent
    # smoothed-hashrate windows). The old "legacy" key is ignored and forced
    # to windowed for backward compatibility with older config files.
    "policy": "windowed",
    "window_s": 600,
    # v2.0 verdict window: at the default 15 s cadence this collects
    # ~40 samples over 600 s (the manual protocol used 10 x 30 s).
    "min_samples": 40,
    # Zero accepts any strictly higher comparable mean. A positive value can
    # be used as a noise threshold, but is not a stability requirement.
    "min_gain_ratio": 0.0,
    "require_smoothed": True,
}

DEFAULT_AUTONOMY = {
    # Autonomy is on by default: after a protective hold the tuner resumes
    # climbing by itself once the miner has been stable for recovery_s,
    # bounded by max_incidents per incident_window_s. A per-miner safe pair
    # stays optional; without one the last applied pair is simply kept.
    "enabled": True,
    # v2.1.1: recovery_s defaults to the settle dwell (90 s), NOT a 30 min wait
    "recovery_s": 90.0,
    "max_incidents": 3,
    "incident_window_s": 3600.0,
    "retry_s": 60.0,
}

DEFAULT_THERMAL = {
    # Thermal profile: the tuner regulates around these user-chosen targets
    # instead of only enforcing ceilings. vr_target_temp is optional
    # (null = the VR is only limited by the safety zones/ceiling).
    "target_temp": 60,
    "hysteresis_c": 2,
    "vr_target_temp": None,
}

DEFAULT_EFFICIENCY = {
    "window_s": 300,
    "min_samples": 3,
    "min_improvement_ratio": 0.02,
    "max_evaluations": 12,
    "max_j_per_th": None,
}

DEFAULT_HASHRATE_WATCHDOG = {
    # Active in every tuning mode.  Near-zero readings are pool/pause/boot
    # symptoms, not evidence for this partial-hashrate failure.
    "enabled": True,
    "domains_enabled": True,
    "low_ratio": 0.80,
    "near_zero_ratio": 0.10,
    "confirm_checks": 5,
    "startup_grace_s": 300,
    "restart_cooldown_s": 21600,
}

DEFAULT_COREWATCH = {
    "enabled": True,
    "num_cores": 128,
    "window_s": 600,
    "min_results": 150,
    "min_silent_run": 16,
    "max_backoffs": 3,
    "backoff_freq_step": 25,
    # after max_backoffs failed backoffs, try one miner restart; this is
    # the minimum delay between two such restarts (avoids restart loops)
    "core_restart_cooldown_s": 1800,
}

# 2.0 continuous regulation: VR zones, resume, anti-oscillation and the
# conformity verdict of the windowed policy. vr_freeze is the orange-zone
# threshold: at or above it, climbing is frozen while the point is held;
# the red threshold is limits.max_vr_temp (protective backoff). All these
# values are user-editable in the INI file and documented there.
DEFAULT_REGULATION = {
    "vr_freeze": 82,
    # v2.1.2 target zones. The tuner climbs while BOTH sensors sit below
    # their zone floor, holds in the zone, and refines (voltage) only once
    # a zone is reached. VR zone is [vr_zone_low, vr_freeze); ASIC zone is
    # [asic_zone_low, asic_zone_high). Above the zone: freeze (no climb);
    # above limits.max_vr_temp / limits.max_temp: protective backoff.
    "vr_zone_low": 80,
    "asic_zone_low": 60,
    "asic_zone_high": 62,
    # Fine approach: switch from the coarse frequency step to fine_freq_step
    # once either sensor reaches this ratio of its zone floor (0.95 -> VR
    # 76 C / ASIC 57 C), so the zone is entered without overshooting it.
    "fine_approach_ratio": 0.95,
    "fine_freq_step": 10,
    # v2.1.2 refinement verdict: a voltage refinement is accepted when the
    # candidate stays conform and loses no more than refine_tolerance of
    # hashrate (measurement noise), instead of requiring a strict gain.
    "refine_tolerance": 0.01,
    # Quiet rejections: a rejected probe pair goes on cooldown for this
    # long before it may be probed again.
    "probe_retry_s": 1800,
    # v2.2.0 mrv777 staircase: a frequency probe rejected for a hashrate
    # collapse/non-conformity is retried at the SAME frequency with the
    # voltage raised by climb_volt_step (no probe_retry_s wait), capped
    # by max_core_voltage. 20 mV mirrors the mrv777 benchmark loop.
    "climb_volt_step": 20,
    # Resume climbing only back in the green zone, after this much
    # uninterrupted stability (any violation resets the timer).
    # v2.1.1: resume after a red/protection needs only the settle dwell
    "resume_stability_s": 90,
    # Anti-oscillation: this many backoffs of the same pair inside the
    # window trigger a long cooldown at the lower step.
    "anti_osc_reculs": 3,
    "anti_osc_window_s": 3600,
    "anti_osc_cooldown_s": 21600,
    # Refinement steps near the ceiling (affinage). A due voltage
    # refinement runs as a background candidate instead of a frequency
    # probe, at most once per refine_interval_s.
    "refine_freq_step": 10,
    "refine_volt_step": 10,
    "refine_interval_s": 1800,
    # Conformity verdict of a candidate window vs expectedHashrate:
    # below conform_min_ratio the pair is not trusted; at or below
    # collapse_ratio the hashrate collapse flags silent cores.
    "conform_min_ratio": 0.98,
    "collapse_ratio": 0.85,
    # v2.3 anticipative fan management. The firmware autofan defends the
    # ASIC on its own (temptarget); these keys only add a rising floor
    # (minFanSpeed) so the fan leads the climb instead of trailing it.
    #   fan_enabled        master switch for every fan PATCH below
    #   fan_floor_pct      starting floor applied at startup (minFanSpeed)
    #   fan_boost_ratio    boost formula: floor = fan_boost_ratio x the
    #                      MEASURED fanspeed (never pulls the fan down)
    #   fan_max_pct        hard cap of any floor (< 90: the firmware's own
    #                      100% overheat mode stays in reserve)
    #   fan_boost_ratio_low / _high: ASIC thresholds as a ratio of
    #                      asic_zone_low (0.90 -> 54 C, 0.95 -> 57 C by
    #                      default); each fires once per climb episode
    #   fan_vr_decay       while VR sits in its target zone the floor is
    #                      reduced by this ratio per cycle until the
    #                      measured fanspeed is above it again (the
    #                      firmware autofan takes back control)
    #   fan_return_reads   consecutive ASIC readings back below the first
    #                      threshold that reset the floor to fan_floor_pct
    #   fan_startup_config PATCH autofanspeed=1, temptarget=
    #                      asic_zone_low - 1 and minFanSpeed=fan_floor_pct
    #                      once at tuner startup
    "fan_enabled": True,
    "fan_floor_pct": 20,
    "fan_boost_ratio": 1.5,
    "fan_max_pct": 89,
    "fan_boost_ratio_low": 0.90,
    "fan_boost_ratio_high": 0.95,
    "fan_vr_decay": 0.30,
    "fan_return_reads": 2,
    "fan_startup_config": True,
    # v2.4 hysteresis on the fan floor return: the floor goes back to
    # fan_floor_pct only when ASIC < fan_return_ratio x asic_zone_low
    # (0.85 x 60 = 51 C by default), so a reading hovering at the boost
    # threshold no longer flaps the floor up and down every cycle.
    "fan_return_ratio": 0.85,
    # v2.4 minimum dwell of the floor: a DECREASE of the floor is blocked
    # while it was last changed less than fan_min_dwell_s ago (a boost may
    # still raise it if the conditions demand it).
    "fan_min_dwell_s": 300,
    # v2.4 VR freeze hysteresis: the ascent freeze engages at vr_freeze
    # (82 C) and only releases below vr_unfreeze (80 C), so a VR hovering
    # at 81-83 C does not flap the freeze every cycle.
    "vr_unfreeze": 80.0,
    # v2.4 rail-limited memory (RAM only, reset on daemon restart and on
    # miner restart): after a 5V-rail backoff (hard min_input_v or soft
    # input_margin_v) the probed frequency is remembered with its rail
    # drop; no frequency above it is probed while the entry is active.
    # An entry expires after rail_cooldown_s, or early when the window
    # minimum input voltage is back above min_input_v + drop + 0.02 V.
    # A probe accepted at that frequency clears the entry.
    "rail_cooldown_s": 3600,
    # v2.4 share-rejection watchdog smoothing: reject_confirm_cycles
    # consecutive intervals above reject_rate_warn_pct (min reject_min_shares
    # shares) are required before the point is flagged unstable. An
    # interval overlapping API failures is ignored: neither counted nor
    # resetting.
    "reject_confirm_cycles": 3,
    # v2.4 per-couple probe backoff: a quietly rejected (freq, volt) pair
    # is not probed again before this long (default 3600 s = 1 h). It does
    # NOT block the v2.2.0 voltage staircase (+climb_volt_step on a
    # frequency-probe rejection), which targets a different pair.
    "probe_reject_cooldown_s": 3600,
    # v2.4 performance_non_conform alert rate-limit: emitted on entering
    # the non-conform state, at most once per performance_alert_repeat_s
    # while it persists, and immediately if the conformity ratio worsens
    # by at least performance_alert_worsen_pts points since the last alert.
    # The current ratio is always visible in --status (last_conformity_ratio).
    "performance_alert_repeat_s": 3600,
    "performance_alert_worsen_pts": 3.0,
    # v2.4 opt-in voltage exploration at the frequency cap (default OFF):
    # when the miner sits at max_frequency, probe +explore_volt_step_mv mV
    # (same 98% certification), but only if the window minimum input
    # voltage is >= explore_voltage_gate_v (rail margin actually measured,
    # e.g. a cold room). The hard min_input_v ceiling is unchanged.
    "explore_voltage_at_cap": False,
    "explore_voltage_gate_v": 4.90,
    "explore_volt_step_mv": 10,
}

MODES = ("climb", "hold", "thermal", "efficiency")


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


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

    Returns a dict with keys: global (settings), miners (list), warnings
    (human-readable automatic limit corrections). Raises ValueError on
    invalid content.
    """
    if str(path).lower().endswith((".ini", ".conf", ".cfg")):
        from .iniconfig import load_ini_config
        return load_ini_config(path)
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    return build_config(raw)


def build_config(raw):
    """Validate a raw config mapping (same shape as the JSON file).

    Returns a dict with keys: global (settings), miners (list), warnings
    (human-readable automatic limit corrections). Raises ValueError on
    invalid content.
    """
    if not isinstance(raw, dict):
        raise ValueError("config root must be a JSON object")
    miners = raw.get("miners")
    if not isinstance(miners, list) or not miners:
        raise ValueError("config must contain a non-empty 'miners' list")

    cfg = {"global": _deep_merge(
        DEFAULT_GLOBAL, {k: v for k, v in raw.items() if k != "miners"}),
        "warnings": []}
    envelope = cfg["global"]["hard_envelope"]
    # v2.3: normalize the webhook severity filter once at load time so the
    # Alerter never has to guess. Accepted values (case-insensitive):
    # info, warn/warning, error, critical.
    alert_cfg = cfg["global"]["alert"]
    raw_level = str(alert_cfg.get("min_level", "WARN")).strip().upper()
    if raw_level == "WARNING":
        raw_level = "WARN"
    if raw_level not in ("INFO", "WARN", "ERROR", "CRITICAL"):
        raise ValueError(
            "alert.min_level must be one of: info, warn, error, critical "
            f"(got {alert_cfg.get('min_level')!r})")
    alert_cfg["min_level"] = raw_level
    # v2.4.2 review: reject nonsense alert timings instead of silently
    # changing behavior (a negative repeat_alert_s disables the anti-spam
    # throttle, a negative zombie_after_s fires the zombie alert at once).
    # 0 stays allowed: repeat_alert_s = 0 sends every alert, by design.
    for key, minimum in (("repeat_alert_s", 0), ("zombie_after_s", 0)):
        value = alert_cfg.get(key)
        if (value is not None and (not _finite_number(value)
                                   or value < minimum)):
            raise ValueError(
                f"alert.{key} must be a number >= {minimum} "
                f"(got {value!r})")
    if not isinstance(envelope, dict):
        raise ValueError("global.hard_envelope must be an object")
    for key in ("max_frequency", "max_core_voltage", "max_vr_temp"):
        value = envelope.get(key)
        if (not _finite_number(value) or value <= 0
                or int(value) != value):
            raise ValueError(
                f"global.hard_envelope.{key} must be a positive whole number")
        envelope[key] = int(value)

    cfg["miners"] = []
    for i, miner in enumerate(miners):
        if not isinstance(miner, dict) or "ip" not in miner:
            raise ValueError(f"miners[{i}] must be an object with at least "
                             "an 'ip' field")
        efficiency_override = miner.get("efficiency")
        if efficiency_override is None:
            efficiency_override = {}
        if not isinstance(efficiency_override, dict):
            raise ValueError(f"miners[{i}].efficiency must be an object")
        watchdog_override = miner.get("hashrate_watchdog")
        if watchdog_override is None:
            watchdog_override = {}
        if not isinstance(watchdog_override, dict):
            raise ValueError(
                f"miners[{i}].hashrate_watchdog must be an object")
        performance_override = miner.get("performance")
        if performance_override is None:
            performance_override = {}
        if not isinstance(performance_override, dict):
            raise ValueError(f"miners[{i}].performance must be an object")
        autonomy_explicit = "autonomy" in miner
        autonomy_override = miner.get("autonomy")
        if autonomy_override is None:
            autonomy_override = {}
        if not isinstance(autonomy_override, dict):
            raise ValueError(f"miners[{i}].autonomy must be an object")
        entry = {
            "name": miner.get("name") or f"bitaxe-{miner['ip']}",
            "ip": miner["ip"],
            "password": miner.get("password"),
            "mode": miner.get("mode", "climb"),
            "alert_prefix": miner.get("alert_prefix"),
            "start": {
                "frequency": int(miner.get("start", {}).get("frequency", 525)),
                "coreVoltage": int(miner.get("start", {}).get("coreVoltage", 1150)),
            },
            "limits": _deep_merge(DEFAULT_LIMITS, miner.get("limits", {})),
            "tuning": _deep_merge(DEFAULT_TUNING, miner.get("tuning", {})),
            "thermal": _deep_merge(DEFAULT_THERMAL, miner.get("thermal", {})),
            "efficiency": _deep_merge(DEFAULT_EFFICIENCY,
                                      efficiency_override),
            "performance": _deep_merge(DEFAULT_PERFORMANCE,
                                       performance_override),
            "autonomy": _deep_merge(DEFAULT_AUTONOMY, autonomy_override),
            "hashrate_watchdog": _deep_merge(DEFAULT_HASHRATE_WATCHDOG,
                                               watchdog_override),
            "corewatch": _deep_merge(DEFAULT_COREWATCH, miner.get("corewatch", {})),
            "safe": _deep_merge(DEFAULT_SAFE, miner.get("safe") or {}),
            "regulation": _deep_merge(DEFAULT_REGULATION,
                                      miner.get("regulation", {})),
        }
        lim = entry["limits"]
        # Clamp only the three outer maxima. Never rewrite minima, start/safe
        # pairs, explicit validated bounds or the global envelope automatically.
        for key, unit in (("max_frequency", "MHz"),
                          ("max_core_voltage", "mV"),
                          ("max_vr_temp", "°C")):
            configured = lim[key]
            if configured > envelope[key]:
                lim[key] = envelope[key]
                cfg["warnings"].append(
                    f"miners[{i}] ({entry['name']}, {entry['ip']}): "
                    f"limits.{key} clamped from {configured:g} {unit} "
                    f"to {envelope[key]} {unit} by "
                    f"global.hard_envelope.{key}")

        # Clamping can make a previously accepted configuration inconsistent.
        # Recheck all dependent bounds instead of silently rewriting them.
        if lim["min_frequency"] >= lim["max_frequency"]:
            raise ValueError(f"miners[{i}]: min_frequency must be < max_frequency")
        if lim["min_core_voltage"] >= lim["max_core_voltage"]:
            raise ValueError(f"miners[{i}]: min_core_voltage must be < max_core_voltage")
        start = entry["start"]
        if not (lim["min_frequency"] <= start["frequency"]
                <= lim["max_frequency"]):
            raise ValueError(f"miners[{i}]: start.frequency must be within "
                             "the configured frequency limits")
        if not (lim["min_core_voltage"] <= start["coreVoltage"]
                <= lim["max_core_voltage"]):
            raise ValueError(f"miners[{i}]: start.coreVoltage must be within "
                             "the configured voltage limits")

        reg = entry["regulation"]
        # An implicit vr_freeze must never reject an otherwise valid config
        # that simply lowers limits.max_vr_temp below the default freeze
        # zone: clamp it just under the ceiling and warn, exactly like the
        # envelope clamp above. An explicitly set value stays authoritative.
        user_regulation = miner.get("regulation") or {}
        if not (0 < reg["vr_freeze"] < lim["max_vr_temp"]):
            if "vr_freeze" in user_regulation:
                raise ValueError(
                    f"miners[{i}]: regulation.vr_freeze must lie strictly "
                    f"between 0 and limits.max_vr_temp "
                    f"({lim['max_vr_temp']})")
            reg["vr_freeze"] = float(lim["max_vr_temp"]) - 1.0
            cfg["warnings"].append(
                f"miners[{i}] ({entry['name']}, {entry['ip']}): "
                f"regulation.vr_freeze lowered to {reg['vr_freeze']:g} °C "
                f"to stay below limits.max_vr_temp "
                f"({lim['max_vr_temp']} °C)")
        # v2.1.2: implicit zone defaults must never reject a config that
        # simply lowers the hard ceilings; clamp them exactly like
        # vr_freeze above. Explicitly set values stay authoritative and
        # are validated strictly below.
        if not (0 < reg["vr_zone_low"] < reg["vr_freeze"]):
            if "vr_zone_low" in user_regulation:
                raise ValueError(
                    f"miners[{i}]: regulation.vr_zone_low must lie "
                    "strictly between 0 and regulation.vr_freeze "
                    f"({reg['vr_freeze']:g} C)")
            reg["vr_zone_low"] = max(1.0, reg["vr_freeze"] - 2.0)
            cfg["warnings"].append(
                f"miners[{i}] ({entry['name']}, {entry['ip']}): "
                f"regulation.vr_zone_low lowered to {reg['vr_zone_low']:g} °C "
                f"to stay below regulation.vr_freeze "
                f"({reg['vr_freeze']:g} °C)")
        if not (0 < reg["asic_zone_low"] < reg["asic_zone_high"]
                <= lim["max_temp"]):
            if ("asic_zone_low" in user_regulation
                    or "asic_zone_high" in user_regulation):
                raise ValueError(
                    f"miners[{i}]: regulation ASIC zone must satisfy "
                    "0 < asic_zone_low < asic_zone_high <= "
                    f"limits.max_temp ({lim['max_temp']} C)")
            reg["asic_zone_high"] = min(
                reg["asic_zone_high"], float(lim["max_temp"]))
            if reg["asic_zone_low"] >= reg["asic_zone_high"]:
                reg["asic_zone_low"] = max(
                    1.0, reg["asic_zone_high"] - 2.0)
            cfg["warnings"].append(
                f"miners[{i}] ({entry['name']}, {entry['ip']}): "
                "regulation ASIC zone adjusted to "
                f"[{reg['asic_zone_low']:g}, {reg['asic_zone_high']:g}] °C "
                f"to stay below limits.max_temp ({lim['max_temp']} °C)")
        if not (0 < reg["collapse_ratio"] <= reg["conform_min_ratio"] < 1):
            raise ValueError(
                f"miners[{i}]: regulation ratios must satisfy "
                "0 < collapse_ratio <= conform_min_ratio < 1")
        # v2.1.2 remaining regulation checks (zone geometry itself is
        # handled by the clamp block above).
        if not (0.5 <= reg["fine_approach_ratio"] <= 1):
            raise ValueError(
                f"miners[{i}]: regulation.fine_approach_ratio must lie "
                "between 0.5 and 1")
        if reg["fine_freq_step"] < 1:
            raise ValueError(
                f"miners[{i}]: regulation.fine_freq_step must be >= 1")
        if not (0 <= reg["refine_tolerance"] <= 0.05):
            raise ValueError(
                f"miners[{i}]: regulation.refine_tolerance must lie "
                "between 0 and 0.05")
        if reg["probe_retry_s"] < 0:
            raise ValueError(
                f"miners[{i}]: regulation.probe_retry_s must be >= 0")
        if reg["climb_volt_step"] < 1:
            raise ValueError(
                f"miners[{i}]: regulation.climb_volt_step must be >= 1")
        # v2.3 anticipative fan keys.
        if not (0 <= reg["fan_floor_pct"] <= 99):
            raise ValueError(
                f"miners[{i}]: regulation.fan_floor_pct must lie "
                "between 0 and 99")
        if reg["fan_boost_ratio"] < 1:
            raise ValueError(
                f"miners[{i}]: regulation.fan_boost_ratio must be >= 1 "
                "(a boost never pulls the fan down)")
        if not (reg["fan_floor_pct"] <= reg["fan_max_pct"] <= 99):
            raise ValueError(
                f"miners[{i}]: regulation.fan_max_pct must lie between "
                "fan_floor_pct and 99 (< 90 recommended so the firmware "
                "keeps its 100% overheat mode in reserve)")
        if not (0 < reg["fan_boost_ratio_low"]
                <= reg["fan_boost_ratio_high"] < 1):
            raise ValueError(
                f"miners[{i}]: regulation fan boost ratios must satisfy "
                "0 < fan_boost_ratio_low <= fan_boost_ratio_high < 1")
        if not (0 < reg["fan_vr_decay"] < 1):
            raise ValueError(
                f"miners[{i}]: regulation.fan_vr_decay must lie strictly "
                "between 0 and 1")
        if reg["fan_return_reads"] < 1:
            raise ValueError(
                f"miners[{i}]: regulation.fan_return_reads must be >= 1")
        # v2.4 new regulation keys.
        if not (0 < reg["vr_unfreeze"] <= reg["vr_freeze"]):
            if "vr_unfreeze" in user_regulation:
                raise ValueError(
                    f"miners[{i}]: regulation.vr_unfreeze must lie in "
                    f"(0, regulation.vr_freeze] ({reg['vr_freeze']:g} C)")
            reg["vr_unfreeze"] = reg["vr_freeze"]
            cfg["warnings"].append(
                f"miners[{i}] ({entry['name']}, {entry['ip']}): "
                f"regulation.vr_unfreeze lowered to "
                f"{reg['vr_unfreeze']:g} °C to stay below "
                f"regulation.vr_freeze ({reg['vr_freeze']:g} C)")
        if not (0 < reg["fan_return_ratio"] <= 1):
            raise ValueError(
                f"miners[{i}]: regulation.fan_return_ratio must lie "
                "in (0, 1]")
        if not _finite_number(reg["fan_min_dwell_s"]) or \
                reg["fan_min_dwell_s"] < 0:
            raise ValueError(
                f"miners[{i}]: regulation.fan_min_dwell_s must be a "
                "finite number >= 0")
        if not _finite_number(reg["rail_cooldown_s"]) or \
                reg["rail_cooldown_s"] < 0:
            raise ValueError(
                f"miners[{i}]: regulation.rail_cooldown_s must be a "
                "finite number >= 0")
        # v2.4.2 review: enforce the whole number the error message promises
        # (a JSON float like 2.5 used to be silently truncated by int()).
        rcc = reg["reject_confirm_cycles"]
        if (not _finite_number(rcc) or int(rcc) != rcc or rcc < 1):
            raise ValueError(
                f"miners[{i}]: regulation.reject_confirm_cycles must be "
                "a whole number >= 1")
        reg["reject_confirm_cycles"] = int(rcc)
        if not _finite_number(reg["probe_reject_cooldown_s"]) or \
                reg["probe_reject_cooldown_s"] < 0:
            raise ValueError(
                f"miners[{i}]: regulation.probe_reject_cooldown_s must be "
                "a finite number >= 0")
        if not _finite_number(reg["performance_alert_repeat_s"]) or \
                reg["performance_alert_repeat_s"] < 0:
            raise ValueError(
                f"miners[{i}]: regulation.performance_alert_repeat_s must "
                "be a finite number >= 0")
        if not _finite_number(reg["performance_alert_worsen_pts"]) or \
                not 0 < reg["performance_alert_worsen_pts"] <= 50:
            raise ValueError(
                f"miners[{i}]: regulation.performance_alert_worsen_pts "
                "must lie in (0, 50]")
        if not isinstance(reg["explore_voltage_at_cap"], bool):
            raise ValueError(
                f"miners[{i}]: regulation.explore_voltage_at_cap must be "
                "true or false")
        if not _finite_number(reg["explore_voltage_gate_v"]) or \
                not 0 < reg["explore_voltage_gate_v"] < 6:
            raise ValueError(
                f"miners[{i}]: regulation.explore_voltage_gate_v must be "
                "a number in (0, 6) V")
        evs = reg["explore_volt_step_mv"]
        if (not _finite_number(evs) or int(evs) != evs or evs < 1):
            raise ValueError(
                f"miners[{i}]: regulation.explore_volt_step_mv must be "
                "a whole number >= 1")
        reg["explore_volt_step_mv"] = int(evs)
        api_paths = cfg["global"]["api"]
        for key in ("info_path", "settings_path", "restart_path",
                    "ws_path"):
            value = api_paths.get(key)
            if (not isinstance(value, str) or not value.startswith("/")):
                raise ValueError(
                    f"global.api.{key} must be an absolute path "
                    f"(starting with /), got {value!r}")
        vr_target = entry["thermal"].get("vr_target_temp")
        if vr_target is not None and (not _finite_number(vr_target)
                                      or vr_target <= 0):
            raise ValueError(
                f"miners[{i}]: thermal.vr_target_temp must be a positive "
                "number or null")

        # Optional validated operating envelope. Missing bounds inherit the
        # already-clamped hard limits; explicit bounds are never rewritten.
        validated_override = miner.get("validated")
        if validated_override is not None:
            if not isinstance(validated_override, dict):
                raise ValueError(f"miners[{i}].validated must be an object")
            validated_base = {key: lim[key] for key in VALIDATED_KEYS}
            entry["validated"] = _deep_merge(validated_base,
                                             validated_override)
        else:
            entry["validated"] = None
        # whether num_cores was explicitly set by the user: if not, the
        # tuner derives it from the asicModel reported by the miner
        entry["corewatch"]["num_cores_auto"] = \
            "num_cores" not in (miner.get("corewatch") or {})
        if entry["mode"] not in MODES:
            raise ValueError(f"miners[{i}].mode must be one of "
                             f"{', '.join(MODES)}")
        validated = entry["validated"]
        if validated is not None:
            for key in VALIDATED_KEYS:
                value = validated[key]
                if (isinstance(value, bool) or
                        not isinstance(value, (int, float)) or
                        not math.isfinite(value) or value <= 0 or
                        int(value) != value):
                    raise ValueError(f"miners[{i}]: validated.{key} must be "
                                     "a positive whole number")
                validated[key] = int(value)
            if (validated["min_frequency"] >
                    validated["max_frequency"]):
                raise ValueError(f"miners[{i}]: validated.min_frequency must "
                                 "be <= validated.max_frequency")
            if (validated["min_core_voltage"] >
                    validated["max_core_voltage"]):
                raise ValueError(f"miners[{i}]: validated.min_core_voltage "
                                 "must be <= validated.max_core_voltage")
            if (validated["min_frequency"] < lim["min_frequency"] or
                    validated["max_frequency"] > lim["max_frequency"]):
                raise ValueError(f"miners[{i}]: validated frequency bounds "
                                 "must stay inside the hard limits")
            if (validated["min_core_voltage"] < lim["min_core_voltage"] or
                    validated["max_core_voltage"] > lim["max_core_voltage"]):
                raise ValueError(f"miners[{i}]: validated voltage bounds "
                                 "must stay inside the hard limits")
            start_violation = pair_violation(
                entry["start"]["frequency"],
                entry["start"]["coreVoltage"], validated)
            if start_violation:
                raise ValueError(f"miners[{i}]: start is outside the "
                                 f"validated envelope: {start_violation}")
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
        if not isinstance(tun["climb_progress_enabled"], bool):
            raise ValueError(
                f"miners[{i}]: tuning.climb_progress_enabled must be "
                "true or false")
        min_gain = tun["climb_min_gain_ratio"]
        if not _finite_number(min_gain) or not 0 <= min_gain < 1:
            raise ValueError(
                f"miners[{i}]: tuning.climb_min_gain_ratio must be in "
                "[0, 1[")
        post_settle = tun["post_restart_settle_s"]
        if not _finite_number(post_settle) or post_settle < 0:
            raise ValueError(
                f"miners[{i}]: tuning.post_restart_settle_s must be a "
                "finite number >= 0")
        healthy_samples = tun["post_restart_healthy_samples"]
        if (not _finite_number(healthy_samples)
                or int(healthy_samples) != healthy_samples
                or healthy_samples < 1):
            raise ValueError(
                f"miners[{i}]: tuning.post_restart_healthy_samples must "
                "be a whole number >= 1")
        tun["post_restart_healthy_samples"] = int(healthy_samples)
        if int(tun["hang_identical_reads"]) < 2:
            raise ValueError(f"miners[{i}]: tuning.hang_identical_reads must "
                             "be >= 2")
        if int(tun.get("hang_confirm_readings", 10)) < 1:
            raise ValueError(f"miners[{i}]: tuning.hang_confirm_readings "
                             "must be >= 1")
        if float(tun.get("hang_confirm_interval_s", 2.0)) < 0:
            raise ValueError(f"miners[{i}]: tuning.hang_confirm_interval_s "
                             "must be >= 0")
        if float(tun.get("reject_rate_warn_pct", 1.5)) < 0:
            raise ValueError(f"miners[{i}]: tuning.reject_rate_warn_pct "
                             "must be >= 0")
        if int(tun.get("reject_min_shares", 5)) < 0:
            raise ValueError(f"miners[{i}]: tuning.reject_min_shares "
                             "must be >= 0")
        if float(tun.get("curve_divergence_gap_mv", 60)) < 0:
            raise ValueError(f"miners[{i}]: tuning.curve_divergence_gap_mv "
                             "must be >= 0")
        if tun["freq_step"] <= 0 or tun["volt_step"] <= 0:
            raise ValueError(f"miners[{i}]: freq_step and volt_step must "
                             "be > 0")
        perf = entry["performance"]
        requested_policy = perf.get("policy", "windowed")
        if requested_policy != "windowed":
            logger.warning(
                "miners[%d]: performance.policy=%r is ignored in 2.0.1; "
                "forcing 'windowed'", i, requested_policy)
        perf["policy"] = "windowed"
        perf_window = perf["window_s"]
        if not _finite_number(perf_window) or perf_window <= 0:
            raise ValueError(f"miners[{i}]: performance.window_s must be "
                             "a finite number > 0")
        perf_samples = perf["min_samples"]
        if (not _finite_number(perf_samples)
                or int(perf_samples) != perf_samples or perf_samples < 2):
            raise ValueError(f"miners[{i}]: performance.min_samples must be "
                             "a whole number >= 2")
        perf["min_samples"] = int(perf_samples)
        perf_gain = perf["min_gain_ratio"]
        if not _finite_number(perf_gain) or not 0 <= perf_gain < 1:
            raise ValueError(f"miners[{i}]: performance.min_gain_ratio must "
                             "be in [0, 1[")
        if not isinstance(perf["require_smoothed"], bool):
            raise ValueError(f"miners[{i}]: performance.require_smoothed must "
                             "be true or false")
        settle_s = tun["settle_s"]
        if not _finite_number(settle_s) or settle_s < 0:
            raise ValueError(f"miners[{i}]: tuning.settle_s must be a "
                             "finite number >= 0")
        min_window = tun["sample_interval_s"] * (perf["min_samples"] - 1)
        if perf_window + 1e-9 < min_window:
            raise ValueError(f"miners[{i}]: performance.window_s is too short "
                             "for sample_interval_s and min_samples")
        eff = entry["efficiency"]
        window_s = eff["window_s"]
        if not _finite_number(window_s) or window_s <= 0:
            raise ValueError(f"miners[{i}]: efficiency.window_s must be "
                             "a finite number > 0")
        ratio = eff["min_improvement_ratio"]
        if not _finite_number(ratio) or not 0 <= ratio < 1:
            raise ValueError(f"miners[{i}]: efficiency.min_improvement_ratio "
                             "must be in [0, 1[")
        for key, minimum in (("min_samples", 2), ("max_evaluations", 1)):
            value = eff[key]
            if (not _finite_number(value) or int(value) != value
                    or value < minimum):
                raise ValueError(f"miners[{i}]: efficiency.{key} must be a "
                                 f"whole number >= {minimum}")
            eff[key] = int(value)
        ceiling = eff["max_j_per_th"]
        if ceiling is not None:
            if not _finite_number(ceiling) or ceiling <= 0:
                raise ValueError(f"miners[{i}]: efficiency.max_j_per_th must "
                                 "be null or a finite number > 0")
            eff["max_j_per_th"] = float(ceiling)
        if entry["mode"] == "efficiency":
            settle_s = tun["settle_s"]
            if not _finite_number(settle_s) or settle_s < 0:
                raise ValueError(f"miners[{i}]: tuning.settle_s must be "
                                 "a finite number >= 0 in efficiency mode")
            min_window = (tun["sample_interval_s"]
                          * (eff["min_samples"] - 1))
            if window_s < min_window:
                raise ValueError(f"miners[{i}]: efficiency.window_s is too "
                                 "short for sample_interval_s and min_samples")
        wd = entry["hashrate_watchdog"]
        for key in ("enabled", "domains_enabled"):
            if not isinstance(wd[key], bool):
                raise ValueError(f"miners[{i}]: hashrate_watchdog.{key} "
                                 "must be true or false")
        for key in ("low_ratio", "near_zero_ratio", "startup_grace_s",
                    "restart_cooldown_s"):
            value = wd[key]
            if not _finite_number(value):
                raise ValueError(f"miners[{i}]: hashrate_watchdog.{key} "
                                 "must be a finite number")
        if not 0 < float(wd["low_ratio"]) <= 1:
            raise ValueError(f"miners[{i}]: hashrate_watchdog.low_ratio "
                             "must be in ]0, 1]")
        if not 0 <= float(wd["near_zero_ratio"]) < float(wd["low_ratio"]):
            raise ValueError(f"miners[{i}]: hashrate_watchdog.near_zero_ratio "
                             "must be >= 0 and < low_ratio")
        if (float(wd["startup_grace_s"]) < 0
                or float(wd["restart_cooldown_s"]) < 0):
            raise ValueError(f"miners[{i}]: hashrate_watchdog grace/cooldown "
                             "must be >= 0")
        checks = wd["confirm_checks"]
        if (not _finite_number(checks) or int(checks) != checks
                or checks < 1):
            raise ValueError(f"miners[{i}]: hashrate_watchdog.confirm_checks "
                             "must be a whole number >= 1")
        wd["confirm_checks"] = int(checks)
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
        # v2.4.3 (issue #1): a protective backoff subtracts this step from
        # the current frequency; zero would make every backoff a no-op and
        # a negative value would RAISE the frequency during a protection.
        bfs = cw["backoff_freq_step"]
        if (not _finite_number(bfs) or float(bfs) <= 0):
            raise ValueError(f"miners[{i}]: corewatch.backoff_freq_step "
                             "must be > 0")
        cw["backoff_freq_step"] = float(bfs)
        # Soft safety margins are numeric and must leave a positive band
        # between the soft threshold and zero.  A zero margin disables it.
        for key in ("temp_margin_c", "vr_temp_margin_c", "power_margin_w",
                    "input_margin_v"):
            value = lim[key]
            if (isinstance(value, bool) or
                    not isinstance(value, (int, float)) or
                    not math.isfinite(value) or value < 0):
                raise ValueError(f"miners[{i}]: limits.{key} must be a "
                                 "finite number >= 0")
        for margin_key, ceiling_key in (
                ("temp_margin_c", "max_temp"),
                ("vr_temp_margin_c", "max_vr_temp"),
                ("power_margin_w", "max_power_w"),
                ("input_margin_v", "min_input_v")):
            if lim[margin_key] >= lim[ceiling_key]:
                raise ValueError(f"miners[{i}]: limits.{margin_key} must be "
                                 f"< limits.{ceiling_key}")

        # The safe preset is per miner and opt-in.  Never infer it from the
        # current/start settings: those may be overclocked and unstable.
        safe = entry["safe"]
        for key in ("on_exit", "on_unreachable"):
            if not isinstance(safe[key], bool):
                raise ValueError(f"miners[{i}]: safe.{key} must be true or false")
        delay = safe["unreachable_after_s"]
        if (isinstance(delay, bool) or
                not isinstance(delay, (int, float)) or
                not math.isfinite(delay) or delay <= 0):
            raise ValueError(f"miners[{i}]: safe.unreachable_after_s must be "
                             "a finite number > 0")
        safe_freq = safe.get("frequency")
        safe_volt = safe.get("coreVoltage")
        if (safe_freq is None) != (safe_volt is None):
            raise ValueError(f"miners[{i}]: safe.frequency and "
                             "safe.coreVoltage must be set together")
        if safe_freq is not None:
            for key, value in (("frequency", safe_freq),
                               ("coreVoltage", safe_volt)):
                if (isinstance(value, bool) or
                        not isinstance(value, (int, float)) or
                        not math.isfinite(value) or value <= 0 or
                        int(value) != value):
                    raise ValueError(f"miners[{i}]: safe.{key} must be a "
                                     "positive whole number")
            safe["frequency"] = int(safe_freq)
            safe["coreVoltage"] = int(safe_volt)
            if not lim["min_frequency"] <= safe["frequency"] <= lim["max_frequency"]:
                raise ValueError(f"miners[{i}]: safe.frequency must be within "
                                 "the configured frequency limits")
            if not lim["min_core_voltage"] <= safe["coreVoltage"] <= lim["max_core_voltage"]:
                raise ValueError(f"miners[{i}]: safe.coreVoltage must be within "
                                 "the configured voltage limits")
        if validated is not None:
            if safe_freq is None:
                raise ValueError(f"miners[{i}]: a validated envelope requires "
                                 "safe.frequency and safe.coreVoltage")
            safe_violation = pair_violation(safe_freq, safe_volt, validated)
            if safe_violation:
                raise ValueError(f"miners[{i}]: safe pair is outside the "
                                 f"validated envelope: {safe_violation}")
        if (safe["on_exit"] or safe["on_unreachable"]) and safe_freq is None:
            raise ValueError(f"miners[{i}]: safe.on_exit/on_unreachable "
                             "require safe.frequency and safe.coreVoltage")

        autonomy = entry["autonomy"]
        if not autonomy_explicit:
            autonomy["enabled"] = True
        if not isinstance(autonomy["enabled"], bool):
            raise ValueError(f"miners[{i}]: autonomy.enabled must be true or false")
        for key in ("recovery_s", "incident_window_s"):
            value = autonomy[key]
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f"miners[{i}]: autonomy.{key} must be > 0")
        retry_s = autonomy["retry_s"]
        if (isinstance(retry_s, bool)
                or not isinstance(retry_s, (int, float))
                or not math.isfinite(retry_s) or retry_s < 0):
            raise ValueError(f"miners[{i}]: autonomy.retry_s must be >= 0")
        max_incidents = autonomy["max_incidents"]
        if (isinstance(max_incidents, bool)
                or not isinstance(max_incidents, int) or max_incidents < 1):
            raise ValueError(
                f"miners[{i}]: autonomy.max_incidents must be an integer >= 1")
        # v2.1: no static safe pair required; the fallback pair is
        # derived from the learned curve at runtime.
        cfg["miners"].append(entry)

    # v2.4.2 review: global.api is fleet-wide, validate it once after the
    # per-miner loop instead of redundantly inside every iteration.
    api = cfg["global"].get("api", {})
    if api.get("timeout_s", 10) <= 0:
        raise ValueError("global.api.timeout_s must be > 0")
    if int(api.get("retries", 3)) < 1:
        raise ValueError("global.api.retries must be >= 1")
    if api.get("retry_sleep_s", 2.0) < 0:
        raise ValueError("global.api.retry_sleep_s must be >= 0")

    history_enabled = cfg["global"].get("history_enabled", True)
    if not isinstance(history_enabled, bool):
        raise ValueError("global.history_enabled must be true or false")
    retention = cfg["global"].get("history_retention_days", 30)
    if (isinstance(retention, bool) or not isinstance(retention, int)
            or retention < 1):
        raise ValueError("global.history_retention_days must be an integer >= 1")
    history_dir = cfg["global"].get("history_dir")
    if history_dir is not None and (
            not isinstance(history_dir, str) or not history_dir.strip()):
        raise ValueError("global.history_dir must be null or a non-empty path")

    logger.info("Config loaded: %d miner(s): %s",
                len(cfg["miners"]),
                ", ".join(m["name"] for m in cfg["miners"]))
    return cfg


# v2.4: keys that must never land in the public status copy of the config.
# Matched case-insensitively on the key name; anything looking like a
# credential is stripped, never renamed or masked.
_SECRET_KEY_RE = re.compile(
    r"(password|passwd|secret|token|wallet|credential|api[_-]?key"
    r"|webhook|command)",
    re.IGNORECASE)


def _strip_secrets(node):
    """Recursively remove every key whose name looks like a credential."""
    if isinstance(node, dict):
        return {k: _strip_secrets(v) for k, v in node.items()
                if not _SECRET_KEY_RE.search(str(k))}
    if isinstance(node, list):
        return [_strip_secrets(v) for v in node]
    return node


def public_config_copy(cfg):
    """Return a secret-free copy of a built config, writable as JSON.

    Used for <status_dir>/config.public.json so `status.sh` can run without
    sudo: the copy is a fully valid config (all defaults merged), minus
    every credential-looking key (webhook_url, command, password, ...).
    """
    return {
        "global": _strip_secrets(cfg["global"]),
        "miners": [_strip_secrets(m) for m in cfg["miners"]],
    }


def write_public_config(cfg, status_dir, filename="config.public.json"):
    """Write the sanitized config copy (mode 0644) next to the status files.

    Returns the path written, or None when disabled/too risky. The copy is
    regenerated by the daemon at every start, so it never goes stale.
    """
    import json as _json
    import os as _os
    if not cfg["global"].get("status_public_config", True):
        return None
    try:
        _os.makedirs(status_dir, exist_ok=True)
        path = _os.path.join(status_dir, filename)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            _json.dump(public_config_copy(cfg), fh, indent=2,
                       ensure_ascii=False)
        _os.chmod(tmp, 0o644)
        _os.replace(tmp, path)
        return path
    except OSError as err:
        logger.warning("cannot write public config copy: %s", err)
        return None
