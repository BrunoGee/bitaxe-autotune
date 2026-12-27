"""English message catalog (v2.4.1).

Fallback catalog: any code missing from the selected language falls back to
English, never to a crash.
"""

LANG = "en"

LEVEL_EMOJI = {"INFO": "ℹ️", "WARN": "⚠️", "ERROR": "❌", "CRITICAL": "🚨"}
LEVEL_NAME = {"INFO": "INFO", "WARN": "WARN", "ERROR": "ERROR", "CRITICAL": "CRITICAL"}

# Effective level per code (v2.4.1 reclassification, authoritative over the
# caller's level for known codes).
CODE_LEVEL = {
    "overtemp": "CRITICAL", "vr_overtemp": "CRITICAL",
    "performance_collapse": "CRITICAL", "miner_zombie": "CRITICAL",
    "silent_cores_persist": "CRITICAL", "silent_cores_restart": "CRITICAL",
    "low_hashrate_persist": "CRITICAL", "silent_domains_persist": "CRITICAL",
    "hashrate_restart_failed": "CRITICAL", "safe_mode_failed": "CRITICAL",
    "unreachable": "ERROR", "input_voltage": "ERROR", "sensor_fault": "ERROR",
    "hang": "ERROR", "overpower": "ERROR", "climb_floor": "ERROR",
    "tuner_died": "ERROR", "low_hashrate_restart": "ERROR",
    "silent_domains_restart": "ERROR", "efficiency_apply_failed": "ERROR",
    "webhook_unhealthy": "ERROR",
    "silent_cores": "WARN", "reject_rate": "WARN", "curve_divergence": "WARN",
    "unstable_floor": "WARN", "overtemp_margin": "WARN",
    "vr_overtemp_margin": "WARN", "overpower_margin": "WARN",
    "safe_mode": "WARN", "efficiency_ceiling": "WARN",
    "efficiency_unstable": "WARN", "efficiency_range": "WARN",
    "performance_non_conform": "WARN", "rail_limited": "WARN",
    "prefix_duplicate": "WARN",
    "cores_recovered": "INFO", "efficiency_baseline": "INFO",
    "efficiency_accept": "INFO", "efficiency_ceiling_ok": "INFO",
    "efficiency_hold": "INFO", "efficiency_sensor_fault": "INFO",
    "vr_freeze_zone": "INFO", "asic_freeze_zone": "INFO",
    "performance_baseline": "INFO", "performance_accept": "INFO",
    "daemon_started": "INFO", "welcome": "INFO",
}

CODES = {
    "performance_non_conform": {
        "title": "persistent non-conformity",
        "hint": "Hashrate stable but below baseline. No action if stable; check "
                "--status and the 15 s history if it worsens.",
    },
    "performance_collapse": {
        "title": "hashrate collapse",
        "hint": "Emergency: check the miner is hashing (AxeOS), cooling and PSU; "
                "physical power-cycle if unreachable.",
    },
    "performance_baseline": {"title": "baseline established", "hint": ""},
    "performance_accept": {"title": "probe accepted", "hint": ""},
    "vr_freeze_zone": {"title": "VR freeze zone reached: climb frozen, point held", "hint": ""},
    "asic_freeze_zone": {"title": "ASIC freeze zone reached: climb frozen, point held", "hint": ""},
    "input_voltage": {
        "title": "5 V rail out of range: protective backoff applied",
        "hint": "The tuner already backed off. Check PSU terminal/wiring and measure "
                "voltage with a multimeter; power-cycle only if it repeats.",
    },
    "rail_limited": {
        "title": "rail-limited memory active",
        "hint": "After a rail backoff, high frequencies are blocked for "
                "rail_cooldown_s. Let the rail recover before forcing.",
    },
    "unreachable": {
        "title": "miner unreachable",
        "hint": "Check PSU, Wi-Fi and the AxeOS page. If it persists, see the "
                "miner_zombie alert (physical power-cycle).",
    },
    "miner_zombie": {
        "title": "unreachable continuously: API restarts exhausted",
        "hint": "PHYSICAL power-cycle required: unplug the USB-C PSU for 10 s, "
                "replug, ~1 min boot.",
    },
    "sensor_fault": {
        "title": "persistent invalid sensor reading (-1)",
        "hint": "Temperature sensor unreadable. Check probe and wiring; do not raise "
                "frequency while the reading is wrong.",
    },
    "overtemp": {"title": "ASIC hard limit exceeded", "hint": "Cascading backoff applied. Check fan and airflow."},
    "vr_overtemp": {"title": "VR hard limit exceeded", "hint": "Immediate cascading backoff. Check the VR regulator and its cooling."},
    "overpower": {"title": "power limit exceeded", "hint": "Backoff applied. Check the PSU (5 V rail) and the power setting."},
    "reject_rate": {"title": "confirmed high reject rate", "hint": "Unstable pair: the tuner follows the anti-reject procedure. Watch conformity."},
    "silent_cores": {"title": "silent cores detected", "hint": "Frequency backoff applied. If persistent, inspect the board."},
    "hang": {"title": "miner hung (identical readings)", "hint": "Watchdog requested a restart. If repeated, check PSU and temperature."},
    "tuner_died": {"title": "tuner thread died", "hint": "The daemon still runs for the other miners. Restart the service after diagnosis."},
    "webhook_unhealthy": {"title": "webhook unhealthy (5 consecutive failures)", "hint": "Alerts are not being delivered. Check the URL, the bot and connectivity; see --status."},
    "prefix_duplicate": {"title": "duplicate prefix in the fleet", "hint": "Two miners share the same alert_prefix: fix it in config.ini so alerts are not attributed to the wrong card."},
    "welcome": {"title": "webhook operational", "hint": ""},
    "daemon_started": {"title": "started", "hint": ""},
}

UI = {
    "welcome_title": "bitaxe-autotune {version} — webhook operational",
    "welcome_once": "This message is sent only once (and if the URL changes).",
    "welcome_miners": "Monitored miners:",
    "welcome_example": "Message format example:",
    "welcome_settings": "Your settings and how to change them (edit config.ini, then sudo systemctl restart bitaxe-autotune):",
    "setting_language": "Message language: {value} — key `alert_language` in [global] (`fr` or `en`)",
    "setting_min_level": "Minimum level sent: {value} — key `alert_min_level` (`info`, `warn`, `error`, `critical`)",
    "setting_show_code": "[codes] shown: {on_off} — key `alert_show_code` (`true`/`false`)",
    "setting_show_hint": "Hints (\"→\"): {on_off} — key `alert_show_hint` (`true`/`false`)",
    "setting_notify_on_start": "Startup message: {on_off} — key `notify_on_start` (`true`/`false`)",
    "setting_prefix": "{miner} prefix: {prefix} — key `alert_prefix` in [miner.{miner}]",
    "setting_repeat": "Anti-spam: minimum repeat of the same alert: {value} s — key `alert_repeat_s`",
    "setting_zombie": "Zombie threshold: {value} s — key `zombie_after_s`",
    "alert_setup": "⚙️ Setup: {freq} MHz / {volt} mV | {ghs} GH/s | ASIC {asic} °C | VR {vr} °C | {power} W | rail {vin} V | {rej} rejected",
    "startup_line": "bitaxe-autotune {version} started — {count} miners monitored",
    "startup_miner": "{prefix} : {freq} MHz / {volt} mV, mode {mode}",
    "on": "shown", "off": "hidden", "enabled": "enabled", "disabled": "disabled",
    "status_no_status": "NO STATUS AVAILABLE",
    "status_unreadable": "unreadable status file ({err})",
    "status_active_alerts": "Active alerts:",
    "status_webhook_ok": "Webhook: OK (last successful send {age} ago)",
    "status_webhook_bad": "Webhook: FAILING ({fails} consecutive failures)",
    "status_webhook_never": "Webhook: no successful send yet",
    "status_zombie": "Zombie for {mins} min",
    "labels": {
        "ok": "OK", "stopped": "STOPPED", "unreachable": "OFFLINE",
        "recovery": "AUTOMATIC RECOVERY", "intervention": "INTERVENTION REQUIRED",
        "hold": "ON HOLD",
    },
    "causes": {
        "reject": "rejected shares", "temp": "temperature",
        "core": "cores or domains", "hashrate": "hashrate",
        "sensor": "invalid reading", "default": "automatic protection",
    },
    "setting_line": "Setting: ",
    "measured_line": "Measured: ",
    "cause": "Cause: ",
    "recovery_txt": "Back to the validated safe setting.",
    "resume_txt": "Automatic resume in about {m} min if everything stays stable.",
    "resume_wait": "Waiting for stable readings before resuming.",
    "intervention_txt": "Tuning stays blocked to avoid a loop.",
    "action": "Action: inspection required before any restart.",
    "mode": "Mode: autonomous, protections active.",
}
