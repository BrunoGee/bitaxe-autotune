"""Status rendering, i18n since v2.4.1 (follows `alert_language`).

`format_simple_status(payload)` keeps its v2.4.0 signature (defaults to
French) so existing callers keep working; v2.4.1 adds optional `lang`,
`alerts_state` (active alerts with hints) and shows the webhook health.
"""

import time

from .alerts import (LEVEL_ORDER, WEBHOOK_FAIL_STREAK_LIMIT,
                  get_catalog, normalize_level)
from . import messages_en


def _value(value, suffix="", digits=0):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "?"
    return f"{value:.{digits}f}{suffix}"


def _cause(reason, ui):
    text = str(reason or "").lower()
    causes = ui.get("causes", {})
    if "reject" in text:
        return causes.get("reject", "rejected shares")
    if "vr" in text or "temp" in text or "thermal" in text:
        return causes.get("temp", "temperature")
    if "core" in text or "domain" in text:
        return causes.get("core", "cores or domains")
    if "hashrate" in text or "hang" in text:
        return causes.get("hashrate", "hashrate")
    if "sensor" in text or "telemetry" in text:
        return causes.get("sensor", "invalid reading")
    return causes.get("default", "automatic protection")


def _fmt_age(seconds):
    """Age with its unit: '42 s', '12 min', '3 h 07 min'.

    v2.4.2 hotfix: --status used to print the raw second count without a
    unit ('dernier envoi réussi il y a 158')."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {(seconds % 3600) // 60:02d} min"


def format_simple_status(payload, lang="fr", alerts_state=None):
    """Render one status JSON payload without exposing technical JSON."""
    catalog = get_catalog(lang)
    ui = catalog.UI
    en_ui = messages_en.UI
    labels = ui.get("labels", en_ui.get("labels", {}))
    name = payload.get("miner") or "Bitaxe"
    state = payload.get("state") or "unknown"
    autonomy = payload.get("autonomy") or {}
    performance = payload.get("performance") or {}
    autonomy_state = autonomy.get("state", "disabled")

    if autonomy_state == "intervention":
        label = labels.get("intervention", "INTERVENTION NÉCESSAIRE")
    elif state == "stopped":
        label = labels.get("stopped", "ARRÊTÉ")
    elif state == "unreachable":
        label = labels.get("unreachable", "HORS LIGNE")
    elif state == "initializing":
        # v2.4.6 (audit 31/12, D-01) : l'attente d'initialisation ne doit
        # jamais être présentée comme « OK ».
        label = labels.get("initializing", "INITIALISATION EN ATTENTE")
    elif autonomy_state == "recovery":
        label = labels.get("recovery", "RÉCUPÉRATION AUTOMATIQUE")
    elif performance.get("hold"):
        label = labels.get("hold", "EN PAUSE")
    else:
        label = labels.get("ok", "OK")

    lines = [f"{name} : {label}"]
    target = payload.get("target") or {}
    if target:
        lines.append(
            "  " + ui.get("setting_line", "Réglage : ")
            + f"{_value(target.get('frequency_mhz'), ' MHz')} / "
            + f"{_value(target.get('core_voltage_mv', target.get('coreVoltage')), ' mV')}")
    measured = payload.get("measured") or {}
    if measured:
        lines.append(
            "  " + ui.get("measured_line", "Mesures : ")
            + f"{_value(measured.get('hashrate_ghs'), ' GH/s', 1)} | "
            + f"ASIC {_value(measured.get('chip_temp_c'), ' °C', 1)} | "
            + f"VR {_value(measured.get('vr_temp_c'), ' °C', 1)} | "
            + f"{_value(measured.get('power_w'), ' W', 1)}")

    reason = autonomy.get("reason") or performance.get("hold_reason") or ""
    if autonomy_state == "recovery":
        lines.append("  " + ui.get("cause", "Cause : ") + _cause(reason, ui)
                     + ". " + ui.get("recovery_txt", "Retour au réglage sûr validé."))
        remaining = autonomy.get("recovery_remaining_s")
        if isinstance(remaining, (int, float)):
            minutes = int((remaining + 59) // 60)
            lines.append("  " + ui.get("resume_txt", "Reprise automatique dans environ {m} min si tout reste stable.").format(m=minutes))
        else:
            lines.append("  " + ui.get("resume_wait", "En attente de mesures stables avant la reprise."))
    elif autonomy_state == "intervention":
        lines.append("  " + ui.get("cause", "Cause : ") + _cause(reason, ui)
                     + ". " + ui.get("intervention_txt", "Le tuning reste bloqué pour éviter une boucle."))
        lines.append("  " + ui.get("action", "Action : inspection nécessaire avant tout redémarrage."))
    elif performance.get("hold"):
        lines.append("  " + ui.get("action_hold",
                                   "Action : redémarrage manuel requis après inspection."))
    elif state == "running" and autonomy.get("enabled"):
        lines.append("  " + ui.get("mode", "Mode : autonome, protections actives."))

    # v2.4.1: active alerts with hints + webhook health
    if alerts_state:
        active = (alerts_state.get("active") or {}).get(name) or {}
        if active:
            lines.append("  " + ui.get("status_active_alerts", "Alertes actives :"))
            for code, lvl in sorted(active.items(),
                                    key=lambda kv: -LEVEL_ORDER.get(normalize_level(kv[1]), 1)):
                entry = catalog.CODES.get(code) or messages_en.CODES.get(code) or {}
                hint = entry.get("hint", "")
                line = f"    {catalog.LEVEL_EMOJI.get(normalize_level(lvl), '⚠️')} [{code}]"
                if hint:
                    line += f" → {hint}"
                lines.append(line)
        wh = (alerts_state.get("webhook") or {})
        if wh:
            fails = wh.get("fail_streak", 0)
            last_ok = wh.get("last_success_ts")
            if fails >= WEBHOOK_FAIL_STREAK_LIMIT:
                lines.append("  " + ui.get("status_webhook_bad", "Webhook : DÉFAILLANT ({fails} échecs consécutifs)").format(fails=fails))
            elif last_ok:
                age = _fmt_age(time.time() - last_ok)
                lines.append("  " + ui.get("status_webhook_ok", "Webhook : OK (dernier envoi réussi il y a {age})").format(age=age))
            else:
                lines.append("  " + ui.get("status_webhook_never", "Webhook : aucun envoi réussi pour l'instant"))
    return "\n".join(lines)
