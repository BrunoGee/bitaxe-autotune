"""Chargeur de configuration INI pour bitaxe-autotune.

La 2.0 privilégie un fichier INI commenté et modifiable à la main : aucune
valeur de réglage n'est codée en dur dans les scripts. Ce module traduit le
fichier INI vers le même dictionnaire brut que le JSON historique, puis
laisse ``config.build_config`` valider et fusionner les défauts.

Format :
  [global]                       réglages généraux (journal, alertes, API...)
  [miner.<nom>]                  un mineur : ip obligatoire, mode, départ
  [miner.<nom>.limits]           plafonds du mineur
  [miner.<nom>.tuning]            cadences et pas de réglage
  [miner.<nom>.regulation]       zones VR, reprise, anti-oscillation
  [miner.<nom>.thermal]          mode thermique (cibles ASIC)
  [miner.<nom>.efficiency]        mode rendement (J/TH)
  [miner.<nom>.performance]       mode performance
  [miner.<nom>.autonomy]         autonomie (couple sûr, restauration)
  [miner.<nom>.watchdog]         surveillance hashrate (hashrate_watchdog)
  [miner.<nom>.corewatch]        surveillance des cœurs silencieux
  [miner.<nom>.safe]             preset de sécurité (opt-in)

Les types sont déduits des défauts documentés dans ``config.py`` : une clé
dont le défaut est un entier attend un entier, etc. Les booléens acceptent
true/false, oui/non et yes/no. La valeur ``null`` rétablit « non défini »
pour les clés facultatives.

Toute erreur est signalée en français en nommant la section et la clé
fautives, pour pouvoir corriger le fichier sans lire le code.
"""

import configparser
import math
import re

from .config import (
    DEFAULT_AUTONOMY,
    DEFAULT_COREWATCH,
    DEFAULT_EFFICIENCY,
    DEFAULT_HASHRATE_WATCHDOG,
    DEFAULT_LIMITS,
    DEFAULT_PERFORMANCE,
    DEFAULT_REGULATION,
    DEFAULT_SAFE,
    DEFAULT_THERMAL,
    DEFAULT_TUNING,
    build_config,
)

# Clés de la section [global] : clé INI -> (clé de destination, type).
# Les types : "s" chaîne, "i" entier, "f" nombre à virgule, "b" booléen,
# "n" nullable (null, sinon entier puis nombre puis chaîne).
_GLOBAL_KEYS = {
    "log_level": ("log_level", "s"),
    "log_file": ("log_file", "s"),
    "status_dir": ("status_dir", "s"),
    "snapshot_dir": ("snapshot_dir", "s"),
    "curve_dir": ("curve_dir", "s"),
    "history_enabled": ("history_enabled", "b"),
    "history_dir": ("history_dir", "n"),
    "history_retention_days": ("history_retention_days", "i"),
    "restore_on_start": ("restore_on_start", "b"),
    "webhook_url": (("alert", "webhook_url"), "n"),
    "alert_command": (("alert", "command"), "n"),
    "alert_repeat_s": (("alert", "repeat_alert_s"), "i"),
    "alert_min_level": (("alert", "min_level"), "s"),
    # v2.4.1: i18n + message model + startup + zombie threshold.
    "alert_language": (("alert", "language"), "s"),
    "alert_show_code": (("alert", "show_code"), "b"),
    "alert_show_hint": (("alert", "show_hint"), "b"),
    "notify_on_start": (("alert", "notify_on_start"), "b"),
    "zombie_after_s": (("alert", "zombie_after_s"), "i"),
    # v2.4.2: firmware watcher interval (s), 0 = disabled.
    "firmware_check_interval_s": (("alert", "firmware_check_interval_s"), "f"),
    "api_timeout_s": (("api", "timeout_s"), "f"),
    "api_retries": (("api", "retries"), "i"),
    "api_retry_sleep_s": (("api", "retry_sleep_s"), "f"),
    # v2.4: endpoint paths are configurable so the daemon is not tied to
    # the AxeOS/ESP-Miner route layout (other miners = other paths).
    "api_info_path": (("api", "info_path"), "s"),
    "api_settings_path": (("api", "settings_path"), "s"),
    "api_restart_path": (("api", "restart_path"), "s"),
    "api_ws_path": (("api", "ws_path"), "s"),
    # v2.4: daemon writes a secret-free config copy for passwordless status.
    "status_public_config": ("status_public_config", "b"),
    # v2.4: defaults for tools/export-history.sh (null = the tool refuses
    # to guess and requires explicit arguments).
    "export_remote": ("export_remote", "n"),
    "export_base_path": ("export_base_path", "n"),
    "envelope_max_frequency": (("hard_envelope", "max_frequency"), "i"),
    "envelope_max_core_voltage": (("hard_envelope", "max_core_voltage"), "i"),
    "envelope_max_vr_temp": (("hard_envelope", "max_vr_temp"), "i"),
}

# Sous-sections [miner.<nom>.<sous>] : nom INI -> (clé JSON, défauts).
_MINER_SUBSECTIONS = {
    "limits": ("limits", DEFAULT_LIMITS),
    "tuning": ("tuning", DEFAULT_TUNING),
    "regulation": ("regulation", DEFAULT_REGULATION),
    "thermal": ("thermal", DEFAULT_THERMAL),
    "efficiency": ("efficiency", DEFAULT_EFFICIENCY),
    "performance": ("performance", DEFAULT_PERFORMANCE),
    "autonomy": ("autonomy", DEFAULT_AUTONOMY),
    "watchdog": ("hashrate_watchdog", DEFAULT_HASHRATE_WATCHDOG),
    "corewatch": ("corewatch", DEFAULT_COREWATCH),
    "safe": ("safe", DEFAULT_SAFE),
}

# Clés directes de [miner.<nom>] : clé INI -> (clé JSON, type).
_MINER_KEYS = {
    "ip": ("ip", "s"),
    "password": ("password", "n"),
    "mode": ("mode", "s"),
    "start_frequency": (("start", "frequency"), "i"),
    "start_coreVoltage": (("start", "coreVoltage"), "i"),
    "start_core_voltage": (("start", "coreVoltage"), "i"),
    # v2.4.1: per-miner alert prefix (emoji + label); auto colored circle
    # when absent (see alerts.assign_prefixes).
    "alert_prefix": ("alert_prefix", "n"),
}

_TRUE_WORDS = {"true", "yes", "oui", "vrai", "1"}
_FALSE_WORDS = {"false", "no", "non", "faux", "0"}
_NULL_WORDS = {"null", "none", ""}


def _type_of_default(default):
    """Type INI attendu pour une clé, déduit de sa valeur par défaut."""
    if isinstance(default, bool):
        return "b"
    if isinstance(default, int):
        return "i"
    if isinstance(default, float):
        return "f"
    return "n"  # None ou chaîne : nullable, coercion douce


def _convert(raw, kind, section, key):
    """Convertit une valeur texte selon le type attendu, en français."""
    text = raw.strip()
    if kind == "n":
        if text.lower() in _NULL_WORDS:
            return None
        for caster in (int, float):
            try:
                return caster(text)
            except ValueError:
                pass
        return text
    if text.lower() in _NULL_WORDS:
        raise ValueError(
            f"section [{section}] : la clé « {key} » ne peut pas être null")
    if kind == "b":
        word = text.lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
        raise ValueError(
            f"section [{section}] : la clé « {key} » attend true ou false "
            f"(oui/non acceptés), reçu « {raw} »")
    if kind == "i":
        try:
            value = float(text)
        except ValueError:
            value = None
        # v2.4.2 review: "inf"/"nan" must fail cleanly in French, not raise
        # OverflowError out of int() (which crashed the daemon with a
        # traceback instead of a config error).
        if (value is None or not math.isfinite(value)
                or value != int(value)):
            raise ValueError(
                f"section [{section}] : la clé « {key} » attend un nombre "
                f"entier, reçu « {raw} »")
        return int(value)
    if kind == "f":
        try:
            value = float(text)
        except ValueError:
            raise ValueError(
                f"section [{section}] : la clé « {key} » attend un nombre, "
                f"reçu « {raw} »")
        # v2.4.2 review: inf/nan would silently poison intervals and
        # thresholds (e.g. a firmware watcher sleeping forever).
        if not math.isfinite(value):
            raise ValueError(
                f"section [{section}] : la clé « {key} » attend un nombre "
                f"fini, reçu « {raw} »")
        return value
    return text


def _canonical_keys(known):
    """Mappe chaque clé connue en minuscules vers sa forme canonique."""
    return {str(k).lower(): k for k in known}


def _store(container, dest, value):
    """Range une valeur, éventuellement dans une sous-section (tuple)."""
    if isinstance(dest, tuple):
        parent, leaf = dest
        container.setdefault(parent, {})[leaf] = value
    else:
        container[dest] = value


def _read_section(parser, section, keymap):
    """Lit une section : clé canonique -> (destination, type).

    Les clés sont reconnues sans tenir compte de la casse ; une clé
    inconnue est une erreur française qui nomme la section et la clé.
    """
    canon = {str(k).lower(): k for k in keymap}
    out = {}
    seen_dests = set()
    for raw_key, raw_value in parser.items(section):
        key = canon.get(raw_key.lower())
        if key is None:
            raise ValueError(
                f"section [{section}] : clé inconnue « {raw_key} »")
        dest, kind = keymap[key]
        # v2.4.2 review: two aliases of the same key in one section
        # (e.g. start_coreVoltage AND start_core_voltage) used to silently
        # overwrite each other; make it a visible French error.
        marker = dest if isinstance(dest, str) else ".".join(dest)
        if marker in seen_dests:
            raise ValueError(
                f"section [{section}] : « {raw_key} » et une autre clé "
                f"définissent la même valeur ({marker}) ; n'en gardez "
                f"qu'une")
        seen_dests.add(marker)
        _store(out, dest, _convert(raw_value, kind, section, key))
    return out


def load_ini_config(path):
    """Charge un fichier INI et renvoie la configuration validée.

    Même contrat que ``config.load_config`` : dict global/miners/warnings,
    ValueError en français sur contenu invalide.
    """
    parser = configparser.ConfigParser(interpolation=None,
                                       inline_comment_prefixes=("#", ";"))
    parser.optionxform = str  # préserver la casse (start_coreVoltage...)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            parser.read_file(fh)
    except FileNotFoundError:
        raise ValueError(f"fichier de configuration introuvable : {path}")
    except configparser.Error as err:
        match = re.search(r"section '([^']+)' already exists", str(err))
        if match:
            raise ValueError(
                f"la section [{match.group(1)}] est définie plusieurs fois")
        raise ValueError(f"erreur de syntaxe INI dans {path} : {err}")

    raw = {"miners": []}

    # ---- [global] ------------------------------------------------------
    if parser.has_section("global"):
        raw.update(_read_section(parser, "global", _GLOBAL_KEYS))

    # ---- mineurs -------------------------------------------------------
    miners_by_name = {}
    for section in parser.sections():
        if section == "global":
            continue
        if not section.startswith("miner."):
            raise ValueError(f"section INI inconnue « [{section}] »")
        remainder = section[len("miner."):]
        if "." in remainder:
            name, sub = remainder.rsplit(".", 1)
        else:
            name, sub = remainder, None
        if sub is None:
            if name in miners_by_name:
                raise ValueError(
                    f"mineur « {name} » défini plusieurs fois")
            miner = _read_section(parser, section, _MINER_KEYS)
            if "ip" not in miner or not miner["ip"]:
                raise ValueError(
                    f"section [{section}] : la clé « ip » est obligatoire "
                    "(adresse du Bitaxe, ex. 192.168.1.20)")
            miner["name"] = name
            raw["miners"].append(miner)
            miners_by_name[name] = miner
        else:
            if name not in miners_by_name:
                raise ValueError(
                    f"section [{section}] : le mineur « {name} » doit être "
                    f"défini dans [miner.{name}] avant ses sous-sections")
            if sub not in _MINER_SUBSECTIONS:
                valid = ", ".join(sorted(_MINER_SUBSECTIONS))
                raise ValueError(
                    f"section [{section}] : sous-section inconnue "
                    f"« {sub} » (valides : {valid})")
            json_key, defaults = _MINER_SUBSECTIONS[sub]
            keymap = {k: (k, _type_of_default(v))
                      for k, v in defaults.items()}
            values = _read_section(parser, section, keymap)
            miners_by_name[name][json_key] = values

    if not raw["miners"]:
        raise ValueError(
            "le fichier INI doit définir au moins un mineur "
            "([miner.<nom>] avec une clé ip)")

    return build_config(raw)
