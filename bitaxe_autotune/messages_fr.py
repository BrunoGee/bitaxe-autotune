"""Catalogue de messages français (v2.4.1).

Chaque code d'alerte a un titre et un indice actionnable (hint). Les clés UI
couvrent le message de bienvenue, le message de démarrage, le --status et la
santé du webhook. Un code absent d'une langue retombe sur l'anglais.
"""

LANG = "fr"

LEVEL_EMOJI = {"INFO": "ℹ️", "WARN": "⚠️", "ERROR": "❌", "CRITICAL": "🚨"}
LEVEL_NAME = {"INFO": "INFO", "WARN": "WARN", "ERROR": "ERROR", "CRITICAL": "CRITICAL"}

# Niveau effectif par code (reclassement v2.4.1, prioritaire sur le niveau
# passé par l'appelant pour les codes connus).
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
        "title": "non conforme persistante",
        "hint": "Hashrate stable mais sous la référence. Aucune action si stable ; "
                "consulter --status et l'historique 15 s si ça s'aggrave.",
    },
    "performance_collapse": {
        "title": "effondrement du hashrate",
        "hint": "Urgence : vérifier que la carte mine (AxeOS), le refroidissement "
                "et l'alimentation ; power-cycle physique si injoignable.",
    },
    "performance_baseline": {
        "title": "référence (baseline) établie",
        "hint": "",
    },
    "performance_accept": {
        "title": "sonde acceptée",
        "hint": "",
    },
    "vr_freeze_zone": {
        "title": "zone de gel VR atteinte : montée gelée, point tenu",
        "hint": "",
    },
    "asic_freeze_zone": {
        "title": "zone de gel ASIC atteinte : montée gelée, point tenu",
        "hint": "",
    },
    "input_voltage": {
        "title": "rail 5 V hors plage : recul protecteur appliqué",
        "hint": "Le tuner a déjà reculé. Vérifier bornier/câble d'alim et tension "
                "au multimètre ; power-cycle seulement si ça se répète.",
    },
    "rail_limited": {
        "title": "mémoire rail-limited active",
        "hint": "Après un recul rail, les hautes fréquences sont bloquées pendant "
                "rail_cooldown_s. Laissez le rail remonter avant de forcer.",
    },
    "unreachable": {
        "title": "carte injoignable",
        "hint": "Vérifier alimentation, Wi-Fi et page AxeOS. Si ça dure, voir "
                "l'alerte miner_zombie (power-cycle physique).",
    },
    "miner_zombie": {
        "title": "injoignable en continu : redémarrages API épuisés",
        "hint": "Power-cycle PHYSIQUE requis : débrancher l'alim USB-C 10 s, "
                "rebrancher, ~1 min de boot.",
    },
    "sensor_fault": {
        "title": "capteur invalide (-1) persistant",
        "hint": "Capteur de température illisible. Vérifier la sonde et le câblage ; "
                "ne pas monter en fréquence tant que la mesure est fausse.",
    },
    "overtemp": {"title": "plafond dur ASIC dépassé", "hint": "Recul en cascade appliqué. Vérifier ventilateur et flux d'air."},
    "vr_overtemp": {"title": "plafond dur VR dépassé", "hint": "Recul immédiat en cascade. Vérifier le régulateur et le refroidissement du VR."},
    "overpower": {"title": "plafond de puissance dépassé", "hint": "Recul appliqué. Vérifier l'alimentation (rail 5 V) et le réglage de puissance."},
    "reject_rate": {"title": "taux de rejets élevés confirmé", "hint": "Couple instable : le tuner suit la procédure anti-rejets. Surveiller la conformité."},
    "silent_cores": {"title": "cœurs silencieux détectés", "hint": "Backoff de fréquence appliqué. Si persistant, inspecter la carte."},
    "hang": {"title": "carte figée (lectures identiques)", "hint": "Redémarrage demandé par le watchdog. Si ça se répète, vérifier alimentation et température."},
    "tuner_died": {"title": "fil de tuning mort", "hint": "Le daemon tourne encore pour les autres mineurs. Redémarrer le service après diagnostic."},
    "webhook_unhealthy": {"title": "webhook défaillant (5 échecs consécutifs)", "hint": "Les alertes ne partent plus. Vérifier l'URL, le bot et la connectivité ; voir --status."},
    "prefix_duplicate": {"title": "préfixe dupliqué dans la flotte", "hint": "Deux mineurs partagent le même alert_prefix : corrigez-le dans config.ini pour éviter les alertes attribuées à la mauvaise carte."},
    "welcome": {"title": "webhook opérationnel", "hint": ""},
    "daemon_started": {"title": "démarré", "hint": ""},
}

UI = {
    "welcome_title": "bitaxe-autotune {version} — webhook opérationnel",
    "welcome_once": "Ce message n'est envoyé qu'une fois (et si l'URL change).",
    "welcome_miners": "Mineurs surveillés :",
    "welcome_example": "Exemple de format :",
    "welcome_settings": "Vos réglages et comment les modifier (fichier config.ini, puis sudo systemctl restart bitaxe-autotune) :",
    "setting_language": "Langue des messages : {value} — clé `alert_language` dans [global] (`fr` ou `en`)",
    "setting_min_level": "Niveau minimum envoyé : {value} — clé `alert_min_level` (`info`, `warn`, `error`, `critical`)",
    "setting_show_code": "Codes [entre crochets] : {on_off} — clé `alert_show_code` (`true`/`false`)",
    "setting_show_hint": "Indices « → » : {on_off} — clé `alert_show_hint` (`true`/`false`)",
    "setting_notify_on_start": "Message de démarrage : {on_off} — clé `notify_on_start` (`true`/`false`)",
    "setting_prefix": "Préfixe de {miner} : {prefix} — clé `alert_prefix` dans [miner.{miner}]",
    "setting_repeat": "Anti-spam : répétition minimale d'une même alerte : {value} s — clé `alert_repeat_s`",
    "setting_zombie": "Seuil carte zombie : {value} s — clé `zombie_after_s`",
    "alert_setup": "⚙️ Setup : {freq} MHz / {volt} mV | {ghs} GH/s | ASIC {asic} °C | VR {vr} °C | {power} W | rail {vin} V | {rej} rejet(s)",
    "startup_line": "bitaxe-autotune {version} démarré — {count} mineurs surveillés",
    "startup_miner": "{prefix} : {freq} MHz / {volt} mV, mode {mode}",
    "on": "affichés", "off": "masqués", "enabled": "activé", "disabled": "désactivé",
    "status_no_status": "AUCUN STATUT DISPONIBLE",
    "status_unreadable": "fichier de statut illisible ({err})",
    "status_active_alerts": "Alertes actives :",
    "status_webhook_ok": "Webhook : OK (dernier envoi réussi il y a {age})",
    "status_webhook_bad": "Webhook : DÉFAILLANT ({fails} échecs consécutifs)",
    "status_webhook_never": "Webhook : aucun envoi réussi pour l'instant",
    "status_zombie": "Zombie depuis {mins} min",
    "labels": {
        "ok": "OK", "stopped": "ARRÊTÉ", "unreachable": "HORS LIGNE",
        "recovery": "RÉCUPÉRATION AUTOMATIQUE", "intervention": "INTERVENTION NÉCESSAIRE",
        "hold": "EN PAUSE",
    },
    "causes": {
        "reject": "parts rejetées", "temp": "température",
        "core": "cores ou domaines", "hashrate": "hashrate",
        "sensor": "mesure invalide", "default": "protection automatique",
    },
}
