"""Catalogue de messages français (v2.4.2).

Chaque code d'alerte a :
  - "title" : le CORPS localisé de l'alerte (v2.4.2), avec des placeholders
    {nom} remplis soit par la clé du même nom dans le `data` de l'alerte,
    soit par extraction regex depuis le message inline anglais ("extract",
    liste de motifs, le premier qui matche gagne ; groupes nommés) ;
  - "optional" : placeholders remplacés par "" s'ils manquent ;
  - "variants" : liste de {title, extract} essayées avant le title principal
    (plusieurs formes de message pour un même code) ;
  - "hint" : l'indice actionnable affiché dès WARN.

Si un placeholder obligatoire manque, alerts.py retombe sur le message inline
anglais : jamais de valeur brute cassée. Un code absent du catalogue retombe
sur l'anglais. Les clés UI couvrent bienvenue, démarrage, --status, webhook.
"""

import re

LANG = "fr"

LEVEL_EMOJI = {"INFO": "ℹ️", "WARN": "⚠️", "ERROR": "❌", "CRITICAL": "🚨"}
LEVEL_NAME = {"INFO": "INFO", "WARN": "WARN", "ERROR": "ERROR", "CRITICAL": "CRITICAL"}

# Niveau effectif par code (reclassement v2.4.1, prioritaire sur le niveau
# passé par l'appelant pour les codes connus). Chaque clé doit avoir une
# entrée dans CODES (test de complétude).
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
    "efficiency_recovery_unconfirmed": "ERROR",
    "webhook_unhealthy": "ERROR", "autonomy_intervention": "ERROR",
    "autonomy_safe_failed": "ERROR", "performance_apply_failed": "ERROR",
    "post_restart_restore_failed": "ERROR", "curve_mac_conflict": "ERROR",
    "silent_cores": "WARN", "reject_rate": "WARN", "curve_divergence": "WARN",
    "unstable_floor": "WARN", "overtemp_margin": "WARN",
    "vr_overtemp_margin": "WARN", "overpower_margin": "WARN",
    "safe_mode": "WARN", "efficiency_ceiling": "WARN",
    "efficiency_unstable": "WARN", "efficiency_range": "WARN",
    "performance_non_conform": "WARN", "rail_limited": "WARN",
    "prefix_duplicate": "WARN", "autonomy_safe": "WARN",
    "performance_restored_hold": "WARN", "performance_unstable": "WARN",
    "performance_incomparable": "WARN", "vr_anti_oscillation": "WARN",
    "input_voltage_margin": "WARN", "validated_range": "WARN",
    "post_restart_pair_invalid": "WARN", "post_restart_pair_mismatch": "WARN",
    "performance_pair_mismatch": "WARN",
    "restart_not_confirmed": "WARN",
    "hang_restart_failed": "ERROR",
    "silent_cores_backoff_failed": "ERROR",
    "silent_cores_restart_failed": "ERROR",
    "performance_pair_hold": "ERROR",
    "performance_pair_resumed": "INFO",
    "cores_recovered": "INFO", "efficiency_baseline": "INFO",
    "efficiency_accept": "INFO", "efficiency_ceiling_ok": "INFO",
    "efficiency_hold": "INFO", "efficiency_sensor_fault": "INFO",
    "vr_freeze_zone": "INFO", "asic_freeze_zone": "INFO",
    "performance_baseline": "INFO", "performance_accept": "INFO",
    "performance_reject": "INFO", "daemon_started": "INFO",
    "welcome": "INFO", "autonomy_resumed": "INFO",
    "post_restart_restore": "INFO", "post_restart_healthy": "INFO",
    "vr_resume": "INFO", "curve_renamed": "INFO",
    "tuner_updated": "INFO", "firmware_updated": "INFO",
    "low_hashrate": "WARN", "silent_domains": "WARN",
}

CODES = {
    # ------------------------------------------------ performance (tuning)
    "performance_non_conform": {
        "title": "non conforme : médiane {median} GH/s = {pct} % de l'attendu "
                 "{expected} GH/s (requis ≥ {required} %)",
        "extract": [r"median (?P<median>[\d.]+) GH/s is (?P<pct>[\d.]+)% "
                    r"of expected (?P<expected>[\d.]+) GH/s "
                    r"\(required >= (?P<required>\d+)%\)"],
        "hint": "Hashrate stable mais sous la référence. Aucune action si "
                "stable ; consulter --status et l'historique 15 s si ça "
                "s'aggrave.",
    },
    "performance_collapse": {
        "title": "effondrement : médiane {median} GH/s = {pct} % de l'attendu "
                 "{expected} GH/s sans rejets (cœurs silencieux ou undervolt "
                 "suspectés)",
        "extract": [r"median (?P<median>[\d.]+) GH/s is (?P<pct>[\d.]+)% "
                    r"of expected (?P<expected>[\d.]+) GH/s"],
        "hint": "Urgence : vérifier que la carte mine (AxeOS), le "
                "refroidissement et l'alimentation ; power-cycle physique si "
                "injoignable.",
    },
    "performance_reject": {
        "title": "sonde rejetée : moyenne {avg} GH/s contre le meilleur "
                 "{best} GH/s (requis ≥ {required} GH/s)",
        "extract": [r"average (?P<avg>[\d.]+) GH/s vs best "
                    r"(?P<best>[\d.]+) GH/s.*?required *[>=]+ *"
                    r"(?P<required>[\d.]+) GH/s"],
        "hint": "La sonde n'apporte rien : le tuner revient au dernier couple "
                "conforme. Aucune action.",
    },
    "performance_accept": {
        "title": "sonde acceptée : {avg} GH/s de moyenne sur {samples} "
                 "échantillons ({source})",
        "extract": [r"average (?:[\d.]+ -> )?(?P<avg>[\d.]+) GH/s over "
                    r"(?P<samples>\d+) samples/[\d.]+s \((?P<source>[^)]+)\)"],
        "hint": "",
    },
    "performance_baseline": {
        "title": "référence établie : {avg} GH/s de moyenne sur {samples} "
                 "échantillons ({source})",
        "extract": [r"average (?:[\d.]+ -> )?(?P<avg>[\d.]+) GH/s over "
                    r"(?P<samples>\d+) samples/[\d.]+s \((?P<source>[^)]+)\)"],
        "hint": "",
    },
    "performance_incomparable": {
        "title": "mesures incomparables (source ou durée) : candidat {cand} "
                 "contre référence {best}, montée bloquée en attente de "
                 "récupération",
        "extract": [r"candidate (?P<cand>[^;\s]+) vs best (?P<best>[^;\s]+)"],
        "hint": "La fenêtre mesurée n'est pas comparable à la référence. Le "
                "tuner attend une fenêtre saine avant de reprendre.",
    },
    "performance_unstable": {
        "title": "point instable : {reason}, montée bloquée",
        "extract": [r"mV: (?P<reason>.+?); automatic"],
        "hint": "Le couple tenu n'est pas stable : le tuner bloque la montée "
                "le temps du diagnostic.",
    },
    "performance_restored_hold": {
        "title": "meilleur couple re-mesuré à {avg} GH/s : {reason}",
        "extract": [r"re-measured at (?P<avg>[\d.]+) GH/s; "
                    r"(?P<reason>.+?)(?:; automatic|$)"],
        "hint": "Retour au dernier couple conforme vérifié. Le tuning "
                "reprend après stabilisation.",
    },
    "performance_pair_mismatch": {
        "title": "AxeOS rapporte {freq} MHz / {volt} mV au lieu de la cible "
                 "{tfreq} / {tvolt} : fenêtre invalidée, tuning en pause",
        "extract": [r"AxeOS reports (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"instead of target (?P<tfreq>\d+) / (?P<tvolt>\d+)"],
        "hint": "La carte n'a pas enregistré le couple demandé : vérifier la "
                "page AxeOS (réglages appliqués) avant de reprendre.",
    },
    "performance_pair_hold": {
        "title": "AxeOS rapporte {freq} MHz / {volt} mV au lieu de {tfreq} / "
                 "{tvolt} depuis {cycles} lectures consécutives : tuning "
                 "automatique SUSPENDU jusqu'à ce que la carte revienne au "
                 "couple cible (ou qu'une enveloppe validée adopte le couple "
                 "externe)",
        "extract": [r"AxeOS reports (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"instead of target (?P<tfreq>\d+) / (?P<tvolt>\d+) "
                    r"for (?P<cycles>\d+) consecutive readings"],
        "hint": "La carte n'enregistre pas le couple demandé (firmware en "
                "surchauffe, point réduit persisté ?) : inspection "
                "recommandée.",
    },
    "performance_pair_resumed": {
        "title": "AxeOS roule à nouveau le couple cible ({freq} MHz / "
                 "{volt} mV) : tuning automatique repris",
        "extract": [r"AxeOS runs the target pair again \("
                    r"(?P<freq>\d+) MHz / (?P<volt>\d+) mV\); automatic "
                    r"tuning resumed"],
        "hint": "Le couple demandé est de nouveau appliqué : le tuning "
                "reprend normalement.",
    },
    "performance_apply_failed": {
        "title": "échec d'application de {freq} MHz / {volt} mV ({action}) : "
                 "tuning automatique bloqué",
        "extract": [r"could not apply (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"during (?P<action>[\w ]+)"],
        "hint": "Le PATCH a échoué : vérifier la carte (page AxeOS, réseau) "
                "puis redémarrer le service après inspection.",
    },
    # ------------------------------------------------------- watchdogs
    "low_hashrate": {
        "title": "hashrate bas : {ghs} GH/s contre {expected} GH/s attendus "
                 "({pct} %) depuis {count} vérifications, tuning en pause",
        "extract": [r"(?P<ghs>[\d.]+) GH/s versus (?P<expected>[\d.]+) "
                    r"expected \((?P<pct>[\d.]+)%\) for (?P<count>\d+) "
                    r"consecutive"],
        "hint": "Le hashrate est sous le seuil : le tuner attend la "
                "confirmation avant d'agir.",
    },
    "low_hashrate_restart": {
        "title": "hashrate {ghs} GH/s contre {expected} GH/s attendus "
                 "({pct} %) depuis {count} vérifications : redémarrage du "
                 "mineur",
        "extract": [r"(?P<ghs>[\d.]+) GH/s versus (?P<expected>[\d.]+) "
                    r"expected \((?P<pct>[\d.]+)%\) for (?P<count>\d+) "
                    r"consecutive checks?; restarting miner"],
        "hint": "Panne confirmée : le daemon redémarre la carte via l'API. "
                "Surveiller la reprise (post_restart_restore).",
    },
    "low_hashrate_persist": {
        "title": "hashrate {ghs} GH/s contre {expected} GH/s attendus "
                 "({pct} %) depuis {count} vérifications : redémarrage "
                 "suspendu ({wait} s restants), inspection conseillée",
        "extract": [r"(?P<ghs>[\d.]+) GH/s versus (?P<expected>[\d.]+) "
                    r"expected \((?P<pct>[\d.]+)%\) for (?P<count>\d+) "
                    r"consecutive checks?; restart suppressed for "
                    r"(?P<wait>\d+)s"],
        "hint": "Le redémarrage automatique est en cooldown : inspecter la "
                "carte (AxeOS, alimentation, température).",
    },
    "silent_domains": {
        "title": "domaine(s) ASIC à zéro depuis {count} vérifications, "
                 "tuning en pause",
        "extract": [r"at zero for (?P<count>\d+) consecutive"],
        "hint": "Un domaine de l'ASIC ne hashe plus : le tuner attend la "
                "confirmation avant d'agir.",
    },
    "silent_domains_restart": {
        "title": "domaine(s) ASIC à zéro depuis {count} vérifications : "
                 "redémarrage du mineur",
        "extract": [r"at zero for (?P<count>\d+) consecutive checks?; "
                    r"restarting miner"],
        "hint": "Bug connu des domaines BM1370 silencieux (AxeOS) : le daemon "
                "redémarre la carte via l'API.",
    },
    "silent_domains_persist": {
        "title": "domaine(s) ASIC à zéro depuis {count} vérifications : "
                 "redémarrage suspendu ({wait} s restants), inspection "
                 "conseillée",
        "extract": [r"at zero for (?P<count>\d+) consecutive checks?; "
                    r"restart suppressed for (?P<wait>\d+)s"],
        "hint": "Le redémarrage automatique est en cooldown : inspecter la "
                "carte (AxeOS, alimentation).",
    },
    "silent_cores": {
        "title": "cœurs silencieux : {reason}, recul de fréquence "
                 "({idx}/{max})",
        "extract": [r"(?P<reason>.+) -> frequency backoff "
                    r"\((?P<idx>\d+)/(?P<max>\d+)\)"],
        "hint": "Backoff de fréquence appliqué. Si persistant, inspecter la "
                "carte.",
    },
    "silent_cores_backoff_failed": {
        "title": "{reason} : le PATCH de recul de fréquence a échoué ; "
                 "preuves et budget conservés, nouvel essai à la prochaine "
                 "lecture",
        "extract": [r"(?P<reason>.+): frequency backoff PATCH failed"],
        "hint": "Le recul protecteur n'a pas pu être appliqué : vérifier la "
                "page AxeOS ; le watcher réessaiera sans consommer de "
                "budget.",
    },
    "silent_cores_restart_failed": {
        "title": "{reason} : la demande de redémarrage a échoué ; cooldown "
                 "non armé, nouvel essai quand l'API répondra",
        "extract": [r"(?P<reason>.+): restart request failed"],
        "hint": "Le POST de redémarrage a échoué : vérifier la page AxeOS et "
                "le réseau ; aucun cooldown n'a été armé.",
    },
    "silent_cores_restart": {
        "title": "{reason} après {max} reculs : redémarrage du mineur",
        "extract": [r"(?P<reason>.+) after (?P<max>\d+) backoffs, "
                    r"restarting miner"],
        "hint": "Les reculs de fréquence n'ont pas suffi : redémarrage API de "
                "la carte.",
    },
    "silent_cores_persist": {
        "title": "{reason} après {max} reculs : maintien à {freq} MHz, "
                 "inspection nécessaire",
        "extract": [r"(?P<reason>.+) after (?P<max>\d+) backoffs, holding at "
                    r"(?P<freq>\d+) MHz"],
        "hint": "Cœurs silencieux persistants : inspection matérielle "
                "conseillée (refroidissement, alimentation, carte).",
    },
    "cores_recovered": {
        "title": "tous les cœurs minent à nouveau ({reason})",
        "extract": [r"all cores active again \((?P<reason>.+)\)"],
        "hint": "",
    },
    # ------------------------------------------------------- protections
    "overtemp": {
        "title": "plafond dur ASIC dépassé ({temp} °C) : recul en cascade "
                 "appliqué",
        "extract": [r"chip (?P<temp>[\d.]+)°C"],
        "hint": "Recul en cascade appliqué. Vérifier ventilateur et flux "
                "d'air.",
    },
    "vr_overtemp": {
        "title": "plafond dur VR dépassé ({temp} °C) : recul immédiat",
        "extract": [r"VR (?P<temp>[\d.]+)°C"],
        "hint": "Recul immédiat en cascade. Vérifier le régulateur et son "
                "refroidissement.",
    },
    "overpower": {
        "title": "plafond de puissance dépassé ({power} W) : recul de "
                 "fréquence",
        "extract": [r"(?P<power>[\d.]+) W,"],
        "hint": "Recul appliqué. Vérifier l'alimentation (rail 5 V) et le "
                "réglage de puissance.",
    },
    "overpower_margin": {
        "title": "puissance {power} W, à {margin} W du plafond {cap} W : "
                 "recul de fréquence",
        "extract": [r"(?P<power>[\d.]+) W within (?P<margin>[\d.]+) W of "
                    r"(?P<cap>[\d.]+) W ceiling"],
        "hint": "Marge douce de puissance : le tuner recule avant le plafond "
                "dur. Surveiller l'alimentation.",
    },
    "input_voltage": {
        "title": "rail 5 V hors plage ({volt} V) : recul protecteur appliqué",
        "extract": [r"5V rail out of range: (?P<volt>[\d.]+) V"],
        "hint": "Le tuner a déjà reculé. Vérifier bornier/câble d'alim et "
                "tension au multimètre ; power-cycle seulement si ça se "
                "répète.",
    },
    "input_voltage_margin": {
        "title": "rail 5 V à {volt} V, à {margin} V du minimum {min} V : "
                 "recul silencieux",
        "extract": [r"5V rail (?P<volt>[\d.]+) V within (?P<margin>[\d.]+) "
                    r"V of the (?P<min>[\d.]+) V minimum"],
        "hint": "Marge douce du rail : le tuner recule avant le plafond dur. "
                "Vérifier l'alimentation si ça se répète.",
    },
    "sensor_fault": {
        "variants": [
            {"title": "capteur de température illisible ({value}) : tuning "
                      "gelé jusqu'à ce que le capteur réponde",
             "extract": [r"invalid chip temperature reading: (?P<value>[^;]+);"]},
            {"title": "lecture(s) invalide(s) : {value} ; watchdog(s) "
                      "concernés inactifs",
             "extract": [r"invalid reading\(s\): (?P<value>[^;]+);"]},
            {"title": "lecture fréquence/tension invalide ({value}) : tuning "
                      "gelé jusqu'à ce que le couple réponde",
             "extract": [r"invalid frequency/coreVoltage reading: "
                         r"(?P<value>[^;]+);"]},
            {"title": "aucune lecture de fréquence exploitable : recul "
                      "protecteur annulé, impossible de garantir une "
                      "baisse de la fréquence RÉELLE",
             "extract": [r"no usable frequency reading: protective backoff "
                         r"skipped"]},
        ],
        "hint": "Capteur illisible. Vérifier la sonde et le câblage ; ne pas "
                "monter en fréquence tant que la mesure est fausse.",
    },
    "hang": {
        "title": "carte figée : hashrate bloqué à {ghs} GH/s, redémarrage du "
                 "mineur",
        "extract": [r"hashrate frozen at (?P<ghs>[\d.]+) GH/s"],
        "hint": "Redémarrage demandé par le watchdog. Si ça se répète, "
                "vérifier alimentation et température.",
    },
    "hashrate_restart_failed": {
        "title": "panne de hashrate confirmée mais le redémarrage a échoué : "
                 "de nouvelles confirmations seront requises avant une "
                 "nouvelle tentative",
        "hint": "La demande de redémarrage API a échoué : vérifier la page "
                "AxeOS et le réseau ; power-cycle si la carte est bloquée.",
    },
    "restart_not_confirmed": {
        "title": "redémarrage demandé il y a {delay} s mais jamais observé "
                 "(uptime inchangé) : reprise du tuning sans attente de "
                 "restauration",
        "extract": [r"restart requested (?P<delay>\d+)s ago but the miner "
                    r"never restarted \(uptime unchanged\)"],
        "hint": "Le firmware n'a pas redémarré malgré un POST accepté : "
                "vérifier la page AxeOS ; le tuner ne reste pas bloqué "
                "pour autant.",
    },
    "hang_restart_failed": {
        "title": "carte figée à {ghs} GH/s mais la demande de redémarrage a "
                 "échoué : le détecteur reste armé et réessaiera",
        "extract": [r"hashrate frozen at (?P<ghs>[\d.]+) GH/s, but the "
                    r"restart request failed"],
        "hint": "Le POST de redémarrage a échoué : vérifier la page AxeOS et "
                "le réseau ; le détecteur de gel réessaiera au prochain "
                "cycle.",
    },
    "reject_rate": {
        "title": "{rate} % de parts rejetées sur {count} intervalles "
                 "consécutifs (dernier {rej}/{total}) : undervolt probable à "
                 "{freq} MHz",
        "extract": [r"(?P<rate>[\d.]+)% of shares rejected over "
                    r"(?P<count>\d+) consecutive intervals \(last "
                    r"(?P<rej>\d+)/(?P<total>\d+)\), chip likely undervolted "
                    r"for (?P<freq>\d+) MHz"],
        "hint": "Couple instable : le tuner suit la procédure anti-rejets. "
                "Surveiller la conformité.",
    },
    "unreachable": {
        "title": "carte injoignable ({fails} échecs API consécutifs)",
        "extract": [r"API unreachable \((?P<fails>\d+) consecutive"],
        "hint": "Vérifier alimentation, Wi-Fi et page AxeOS. Si ça dure, "
                "voir l'alerte miner_zombie (power-cycle physique).",
    },
    "miner_zombie": {
        "title": "injoignable depuis {secs} s : redémarrages API épuisés, "
                 "power-cycle physique requis",
        "extract": [r"unreachable for (?P<secs>\d+) s"],
        "hint": "Power-cycle PHYSIQUE requis : débrancher l'alim USB-C 10 s, "
                "rebrancher, ~1 min de boot.",
    },
    # ------------------------------------------------------- régulation
    "asic_freeze_zone": {
        "title": "ASIC {temp} °C : zone de gel atteinte (≥ {zone} °C), "
                 "montée gelée, point tenu",
        "extract": [r"chip (?P<temp>[\d.]+)°C reached the ASIC freeze zone "
                    r"\(>= (?P<zone>[\d.]+)°C\)"],
        "hint": "",
    },
    "vr_freeze_zone": {
        "title": "VR {temp} °C : zone de gel atteinte (≥ {zone} °C), montée "
                 "gelée, point tenu",
        "extract": [r"VR (?P<temp>[\d.]+)°C reached the freeze zone "
                    r"\(>= (?P<zone>[\d.]+)°C\)"],
        "hint": "",
    },
    "vr_anti_oscillation": {
        "title": "{count} reculs VR depuis {freq} MHz / {volt} mV en "
                 "{window} min : palier bas maintenu {cooldown} h "
                 "(anti-oscillation)",
        "extract": [r"(?P<count>\d+) VR backoffs from (?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV within (?P<window>[\d.]+) min; "
                    r"holding the lower step for a (?P<cooldown>[\d.]+) h"],
        "hint": "Le VR oscille entre deux paliers : le tuner tient le palier "
                "bas le temps du cooldown.",
    },
    "vr_resume": {
        "title": "VR redescendu sous {zone} °C depuis {mins} min : la montée "
                 "reprend sur une nouvelle référence",
        "extract": [r"VR back under (?P<zone>[\d.]+)°C for (?P<mins>[\d.]+) "
                    r"min"],
        "hint": "",
    },
    "rail_limited": {
        "title": "mémoire rail-limited active",
        "hint": "Après un recul rail, les hautes fréquences sont bloquées "
                "pendant rail_cooldown_s. Laissez le rail remonter avant de "
                "forcer.",
    },
    # ------------------------------------------------------- autonomie
    "autonomy_safe": {
        "title": "récupération autonome : retour au couple sûr validé "
                 "{freq} MHz / {volt} mV",
        "extract": [r"safe pair (?P<freq>\d+) MHz / (?P<volt>\d+) mV"],
        "hint": "Retour protecteur au couple validé. Le tuning reprend après "
                "stabilité.",
    },
    "autonomy_safe_failed": {
        "title": "échec : couple sûr validé {freq} MHz / {volt} mV non "
                 "appliqué",
        "extract": [r"safe pair (?P<freq>\d+) MHz / (?P<volt>\d+) mV"],
        "hint": "Le PATCH du couple sûr a échoué : vérifier la carte (AxeOS, "
                "réseau) ; intervention avant reprise.",
    },
    "autonomy_intervention": {
        "variants": [
            {"title": "intervention requise : protection ou shares instables "
                      "au couple sûr ; réseau sain (ping {ping}, WiFi "
                      "{wifi} dBm, uptime {uptime} s)",
             "extract": [r"\(network diagnostic: ping (?P<ping>[^,]+), avg "
                         r"[\d.]+ ms, WiFi (?P<wifi>[-\d]+) dBm \([^)]+\), "
                         r"uptime (?P<uptime>\d+) s\)"]},
            {"title": "intervention requise : panne confirmée ({code}) au "
                      "couple sûr ; tuning bloqué pour éviter une boucle",
             "extract": [r"confirmed hashrate/domain fault: "
                         r"(?P<code>[a-z_]+):"]},
            {"title": "intervention requise : {reason}",
             "extract": [r"(?P<reason>.+)"]},
        ],
        "hint": "Le tuning reste bloqué pour éviter une boucle. Inspecter "
                "(--status, journal, AxeOS) puis redémarrer le service.",
    },
    "autonomy_resumed": {
        "title": "récupération terminée : le tuning reprend sur une nouvelle "
                 "référence",
        "hint": "",
    },
    "safe_mode": {
        "title": "couple sûr appliqué : {freq} MHz / {volt} mV ({reason})",
        "extract": [r"(?P<reason>.+): (?:would apply )?(?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV"],
        "hint": "Le tuner est revenu à un couple sûr. Voir le motif entre "
                "parenthèses.",
    },
    "safe_mode_failed": {
        "variants": [
            {"title": "échec : couple sûr {freq} MHz / {volt} mV non appliqué "
                      "({reason})",
             "extract": [r"(?P<reason>.+): could not apply (?P<freq>\d+) MHz "
                         r"/ (?P<volt>\d+) mV"]},
            {"title": "erreur du preset sûr : {err}",
             "extract": [r"safe preset error: (?P<err>.*)"]},
        ],
        "hint": "Le retour au couple sûr a échoué : vérifier la carte puis "
                "redémarrer le service après inspection.",
    },
    "validated_range": {
        "variants": [
            {"title": "plage validée : preset sûr appliqué ({reason})",
             "extract": [r"(?P<reason>.+); safe preset applied"]},
            {"title": "plage validée : preset sûr à appliquer ({reason})",
             "extract": [r"(?P<reason>.+); safe preset would be applied"]},
            {"title": "plage validée : échec du preset sûr ({reason})",
             "extract": [r"(?P<reason>.+); safe preset failed"]},
        ],
        "hint": "La carte est revenue dans sa plage validée. Vérifier le "
                "preset appliqué dans AxeOS.",
    },
    # ------------------------------------------------- redémarrages carte
    "post_restart_restore": {
        "title": "couple de départ restauré ({freq} MHz / {volt} mV) : "
                 "attente de mesures saines",
        "extract": [r"start pair restored \((?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV\)"],
        "hint": "",
    },
    "post_restart_restore_failed": {
        "title": "échec de restauration du couple {freq} MHz / {volt} mV "
                 "après redémarrage : nouvelle tentative, tuning bloqué",
        "extract": [r"could not restore (?P<freq>\d+) MHz / (?P<volt>\d+) "
                    r"mV"],
        "hint": "Le couple de départ n'a pas pu être réappliqué : vérifier "
                "la page AxeOS.",
    },
    "post_restart_pair_invalid": {
        "title": "AxeOS ne rapporte aucun couple valide après redémarrage : "
                 "tuning toujours bloqué",
        "hint": "Attendre que la carte finisse de booter ; si ça persiste, "
                "inspecter la page AxeOS.",
    },
    "post_restart_pair_mismatch": {
        "title": "AxeOS rapporte {freq} MHz / {volt} mV au lieu de {tfreq} / "
                 "{tvolt} : restauration et tuning bloqué",
        "extract": [r"AxeOS reports (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"instead of target (?P<tfreq>\d+) / (?P<tvolt>\d+)"],
        "hint": "La carte n'a pas enregistré le couple demandé : le tuner "
                "restaure et garde le tuning bloqué.",
    },
    "post_restart_healthy": {
        "title": "{count} mesures saines après redémarrage à {ghs} GH/s : "
                 "reprise possible après l'intervalle de montée",
        "extract": [r"(?P<count>\d+) healthy post-restart samples at "
                    r"(?P<ghs>[\d.]+) GH/s"],
        "hint": "",
    },
    # ------------------------------------------------------- efficacité
    "efficiency_baseline": {
        "title": "référence d'efficacité : {jth} J/TH à {freq} MHz / "
                 "{volt} mV",
        "extract": [r"baseline (?P<jth>[\d.]+) J/TH at (?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV"],
        "hint": "",
    },
    "efficiency_accept": {
        "title": "point d'efficacité accepté : {old} → {new} J/TH",
        "extract": [r"accepted \d+ MHz / \d+ mV: (?P<old>[\d.]+) -> "
                    r"(?P<new>[\d.]+) J/TH"],
        "hint": "",
    },
    "efficiency_ceiling": {
        "title": "plafond d'efficacité dépassé : {jth} J/TH > {ceiling} J/TH",
        "extract": [r"ceiling exceeded: (?P<jth>[\d.]+) J/TH > "
                    r"(?P<ceiling>[\d.]+) J/TH"],
        "hint": "Le point dépasse le plafond J/TH configuré : le tuner "
                "revient au meilleur point.",
    },
    "efficiency_ceiling_ok": {
        "title": "plafond d'efficacité atteint : {jth} J/TH ≤ {ceiling} J/TH",
        "extract": [r"ceiling met: (?P<jth>[\d.]+) J/TH <= "
                    r"(?P<ceiling>[\d.]+) J/TH"],
        "hint": "",
    },
    "efficiency_hold": {
        "variants": [
            {"title": "recherche d'efficacité en pause à {freq} MHz / "
                      "{volt} mV ({jth} J/TH) : {reason}",
             "extract": [r"held at (?P<freq>\d+) MHz / (?P<volt>\d+) mV, "
                         r"(?P<jth>[\d.]+) J/TH: (?P<reason>.*)"]},
            {"title": "recherche d'efficacité en pause : {reason}, pas de "
                      "référence stable",
             "extract": [r"held: (?P<reason>.+); no stable baseline"]},
        ],
        "hint": "",
    },
    "efficiency_unstable": {
        "variants": [
            {"title": "référence d'efficacité instable à {freq} MHz / "
                      "{volt} mV : repartir d'un couple stable",
             "extract": [r"baseline is unstable at (?P<freq>\d+) MHz / "
                         r"(?P<volt>\d+) mV"]},
            {"title": "meilleur couple {freq} MHz / {volt} mV instable après "
                      "restauration : recherche en pause",
             "extract": [r"best pair (?P<freq>\d+) MHz / (?P<volt>\d+) mV is "
                         r"unstable after restore"]},
        ],
        "hint": "Le point mesuré n'est pas stable : le tuner marque le couple "
                "instable et attend.",
    },
    "efficiency_range": {
        "title": "couple hors bornes d'efficacité ({reason}) : optimisation "
                 "en pause",
        "extract": [r"actual pair outside efficiency bounds: (?P<reason>[^;]+);"],
        "hint": "Le couple appliqué sort des bornes configurées : vérifier "
                "les limites dans config.ini.",
    },
    "efficiency_apply_failed": {
        "title": "échec d'application de {freq} MHz / {volt} mV : {reason}",
        "extract": [r"could not apply (?P<freq>\d+) MHz / (?P<volt>\d+) mV; "
                    r"(?P<reason>.*)"],
        "hint": "Le PATCH a échoué : vérifier la carte puis redémarrer le "
                "service après inspection.",
    },
    "efficiency_recovery_unconfirmed": {
        "title": "récupération non confirmée à {frequency_mhz} MHz / "
                 "{core_voltage_mv} mV (lu {reported_frequency_mhz} MHz / "
                 "{reported_core_voltage_mv} mV) : récupération automatique "
                 "en pause",
        "extract": [
            r"recovery PATCH accepted for (?P<frequency_mhz>\d+) MHz / "
            r"(?P<core_voltage_mv>\d+) mV, but AxeOS still reports "
            r"(?P<reported_frequency_mhz>\d+) MHz / "
            r"(?P<reported_core_voltage_mv>\d+) mV after settle;"],
        "hint": "Le PATCH a été accepté mais la télémétrie ne le confirme "
                "pas. Aucun retry aveugle n'est envoyé ; inspecter la carte "
                "et intervenir si le couple reste inchangé.",
    },
    "efficiency_sensor_fault": {
        "title": "mesure d'efficacité invalide ({err}) : tuning en pause",
        "extract": [r"efficiency measurement invalid: (?P<err>[^;]+);"],
        "hint": "Lecture invalide : le tuner attend une mesure exploitable.",
    },
    # ------------------------------------------------------- courbe/vcurve
    "curve_renamed": {
        "title": "courbe apprise renommée de {old} vers {new} (mineur "
                 "renommé), données conservées",
        "extract": [r"renamed from (?P<old>\S+) to (?P<new>\S+)"],
        "hint": "",
    },
    "curve_mac_conflict": {
        "title": "conflit de courbe : {file} est liée à la carte …{mac} mais "
                 "ce mineur est …{tail} ; rien n'a été écrasé, courbe "
                 "désactivée pour la session (renommer le mineur ou le "
                 "fichier)",
        "extract": [r"curve file (?P<file>\S+) is bound to another card "
                    r"\(…(?P<mac>\w+)\) but this miner is …(?P<tail>\w+)"],
        "hint": "Deux cartes partagent un nom de courbe : renommer le mineur "
                "ou le fichier de courbe pour les séparer.",
    },
    "curve_divergence": {
        "title": "divergence de courbe apprise",
        "hint": "La courbe apprise s'écarte des mesures : elle sera "
                "réapprise. Surveiller le tuning.",
    },
    # ------------------------------------------------------- daemon
    "tuner_died": {
        "title": "fil de tuning mort : le daemon continue pour les autres "
                 "mineurs",
        "hint": "Le daemon tourne encore pour les autres mineurs. "
                "Redémarrer le service après diagnostic.",
    },
    "webhook_unhealthy": {
        "title": "webhook défaillant (5 échecs consécutifs)",
        "hint": "Les alertes ne partent plus. Vérifier l'URL, le bot et la "
                "connectivité ; voir --status.",
    },
    "prefix_duplicate": {
        "title": "préfixe dupliqué dans la flotte",
        "hint": "Deux mineurs partagent le même alert_prefix : corrigez-le "
                "dans config.ini pour éviter les alertes attribuées à la "
                "mauvaise carte.",
    },
    "tuner_updated": {
        "title": "tuner mis à jour : {old} → {new}",
        "extract": [r"tuner updated: (?P<old>\S+) -> (?P<new>\S+)"],
        "hint": "Nouvelle version du daemon détectée au démarrage. Voir les "
                "release notes sur GitHub.",
    },
    "firmware_updated": {
        "title": "ESP-Miner mis à jour : {old} → {new}",
        "extract": [r"firmware updated: (?P<old>\S+) -> (?P<new>\S+)"],
        "hint": "Le firmware de la carte a changé. Vérifier la page AxeOS et "
                "laisser le tuner réapprendre.",
    },
    "welcome": {"title": "webhook opérationnel", "hint": ""},
    "daemon_started": {"title": "démarré", "hint": ""},
    # --------------------------------------------- codes hérités (niveaux)
    "climb_floor": {
        "title": "plancher de montée atteint",
        "hint": "Le tuner ne trouve pas mieux au-dessus : il tient le point. "
                "Normal en fin de montée.",
    },
    "unstable_floor": {
        "title": "plancher instable",
        "hint": "Le point bas n'est pas stable : le tuner reste au plancher "
                "le temps du diagnostic.",
    },
    "overtemp_margin": {
        "title": "marge de température ASIC atteinte",
        "hint": "Le tuner recule avant le plafond dur. Vérifier le "
                "refroidissement.",
    },
    "vr_overtemp_margin": {
        "title": "marge de température VR atteinte",
        "hint": "Le tuner recule avant le plafond dur. Vérifier le "
                "refroidissement du VR.",
    },
}

# Le test de complétude vérifie que les regex compilent et que les
# placeholders des titres sont couverts (extraction ou data).
for _entry in CODES.values():
    for _rx in _entry.get("extract") or []:
        re.compile(_rx)
    for _variant in _entry.get("variants") or []:
        for _rx in _variant.get("extract") or []:
            re.compile(_rx)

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
    "startup_miner": "{prefix} : http://{ip} — {freq} MHz / {volt} mV, mode {mode}",
    "probe_prefix": "sonde {freq} MHz / {volt} mV : ",
    "on": "affichés", "off": "masqués", "enabled": "activé", "disabled": "désactivé",
    "status_no_status": "AUCUN STATUT DISPONIBLE",
    "status_unreadable": "fichier de statut illisible ({err})",
    "status_active_alerts": "Alertes actives :",
    "status_webhook_ok": "Webhook : OK (dernier envoi réussi il y a {age})",
    "status_webhook_bad": "Webhook : DÉFAILLANT ({fails} échecs consécutifs)",
    "status_webhook_never": "Webhook : aucun envoi réussi pour l'instant",
    "status_zombie": "Zombie depuis {mins} min",
    # v2.4.2 review (symétrie des catalogues) : ces clés vivaient uniquement
    # dans le catalogue EN, le FR reposait sur les défauts codés en dur de
    # status.py. Elles y sont désormais, mêmes textes.
    "setting_line": "Réglage : ",
    "measured_line": "Mesures : ",
    "cause": "Cause : ",
    "recovery_txt": "Retour au réglage sûr validé.",
    "resume_txt": "Reprise automatique dans environ {m} min si tout reste stable.",
    "resume_wait": "En attente de mesures stables avant la reprise.",
    "intervention_txt": "Le tuning reste bloqué pour éviter une boucle.",
    "action": "Action : inspection nécessaire avant tout redémarrage.",
    "action_hold": "Action : redémarrage manuel requis après inspection.",
    "mode": "Mode : autonome, protections actives.",
    "labels": {
        "ok": "OK", "stopped": "ARRÊTÉ", "unreachable": "HORS LIGNE",
        "recovery": "RÉCUPÉRATION AUTOMATIQUE", "intervention": "INTERVENTION NÉCESSAIRE",
        "hold": "EN PAUSE",
        "initializing": "INITIALISATION EN ATTENTE",
    },
    "causes": {
        "reject": "parts rejetées", "temp": "température",
        "core": "cores ou domaines", "hashrate": "hashrate",
        "sensor": "mesure invalide", "default": "protection automatique",
    },
}
