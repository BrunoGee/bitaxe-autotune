"""Concise French status rendering for non-technical users."""


def _value(value, suffix="", digits=0):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "?"
    return f"{value:.{digits}f}{suffix}"


def _cause(reason):
    text = str(reason or "").lower()
    if "reject" in text:
        return "parts rejetées"
    if "vr" in text or "temp" in text or "thermal" in text:
        return "température"
    if "core" in text or "domain" in text:
        return "cores ou domaines"
    if "hashrate" in text or "hang" in text:
        return "hashrate"
    if "sensor" in text or "telemetry" in text:
        return "mesure invalide"
    return "protection automatique"


def format_simple_status(payload):
    """Render one status JSON payload without exposing technical JSON."""
    name = payload.get("miner") or "Bitaxe"
    state = payload.get("state") or "unknown"
    autonomy = payload.get("autonomy") or {}
    performance = payload.get("performance") or {}
    autonomy_state = autonomy.get("state", "disabled")

    if autonomy_state == "intervention":
        label = "INTERVENTION NÉCESSAIRE"
    elif state == "stopped":
        label = "ARRÊTÉ"
    elif state == "unreachable":
        label = "HORS LIGNE"
    elif autonomy_state == "recovery":
        label = "RÉCUPÉRATION AUTOMATIQUE"
    elif performance.get("hold"):
        label = "EN PAUSE"
    else:
        label = "OK"

    lines = [f"{name} : {label}"]
    target = payload.get("target") or {}
    if target:
        lines.append(
            "  Réglage : "
            f"{_value(target.get('frequency_mhz'), ' MHz')} / "
            f"{_value(target.get('core_voltage_mv', target.get('coreVoltage')), ' mV')}")
    measured = payload.get("measured") or {}
    if measured:
        lines.append(
            "  Mesures : "
            f"{_value(measured.get('hashrate_ghs'), ' GH/s', 1)} | "
            f"ASIC {_value(measured.get('chip_temp_c'), ' °C', 1)} | "
            f"VR {_value(measured.get('vr_temp_c'), ' °C', 1)} | "
            f"{_value(measured.get('power_w'), ' W', 1)}")

    reason = autonomy.get("reason") or performance.get("hold_reason") or ""
    if autonomy_state == "recovery":
        lines.append(
            f"  Cause : {_cause(reason)}. Retour au réglage sûr validé.")
        remaining = autonomy.get("recovery_remaining_s")
        if isinstance(remaining, (int, float)):
            minutes = int((remaining + 59) // 60)
            lines.append(
                f"  Reprise automatique dans environ {minutes} min si tout reste stable.")
        else:
            lines.append("  En attente de mesures stables avant la reprise.")
    elif autonomy_state == "intervention":
        lines.append(
            f"  Cause : {_cause(reason)}. Le tuning reste bloqué pour éviter une boucle.")
        lines.append("  Action : inspection nécessaire avant tout redémarrage.")
    elif performance.get("hold"):
        lines.append("  Action : redémarrage manuel requis après inspection.")
    elif state == "running" and autonomy.get("enabled"):
        lines.append("  Mode : autonome, protections actives.")
    return "\n".join(lines)
