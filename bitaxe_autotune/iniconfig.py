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

# v2.4.4 (purge du JSON) : ces clés « secondes / fenêtre » acceptent des
# DÉCIMAUX dans build_config depuis la v1.6.4 (test « exact decimal window
# boundary » ; la simulation E2E s'appuie dessus). Le type INI déduit des
# défauts entiers les refuserait : la purge ne doit pas retirer une
# capacité réelle du daemon, l'INI sait donc les écrire et les relire.
_KIND_OVERRIDES = {
    ("tuning", "sample_interval_s"): "f",
    ("tuning", "settle_s"): "f",
    ("tuning", "climb_interval_s"): "f",
    ("performance", "window_s"): "f",
    ("efficiency", "window_s"): "f",
}


def _ini_kind(subsection, key, default):
    """Type INI d'une clé de sous-section, override inclus."""
    return _KIND_OVERRIDES.get((subsection, key),
                               _type_of_default(default))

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
            keymap = {k: (k, _ini_kind(sub, k, v))
                      for k, v in defaults.items()}
            values = _read_section(parser, section, keymap)
            miners_by_name[name][json_key] = values

    if not raw["miners"]:
        raise ValueError(
            "le fichier INI doit définir au moins un mineur "
            "([miner.<nom>] avec une clé ip)")

    return build_config(raw)


# ---------------------------------------------------------------------------
# Écriture (v2.4.4, purge du JSON) : sérialiseur inverse de load_ini_config.
# ---------------------------------------------------------------------------

# Clé INI canonique pour chaque destination (première occurrence : les
# alias comme start_core_voltage ne sont jamais écrits, seul
# start_coreVoltage l'est, pour éviter l'erreur « même valeur deux fois »).
_MINER_DEST_TO_INI = {}
for _ini_key, (_dst, _kind) in _MINER_KEYS.items():
    _MINER_DEST_TO_INI.setdefault(_dst, (_ini_key, _kind))

# Parents des destinations imbriquées de [global] : alert, api, hard_envelope.
_GLOBAL_PARENTS = {}
for _ini_key, (_dst, _kind) in _GLOBAL_KEYS.items():
    if isinstance(_dst, tuple):
        _GLOBAL_PARENTS.setdefault(_dst[0], {})[_dst[1]] = (_ini_key, _kind)


def _format_ini_value(value, kind, section, key):
    """Convertit une valeur Python en texte INI selon le type attendu.

    Miroir de ``_convert`` : toute valeur non représentable est refusée
    avec une erreur française plutôt que silencieusement dénaturée.
    """
    if isinstance(value, bool):
        if kind != "b":
            raise ValueError(
                f"section [{section}] : la clé « {key} » n'attend pas un "
                f"booléen, reçu {value!r}")
        return "true" if value else "false"
    if kind == "b":
        raise ValueError(
            f"section [{section}] : la clé « {key} » attend true ou false, "
            f"reçu {value!r}")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(
                f"section [{section}] : la clé « {key} » attend un nombre "
                f"fini, reçu {value!r}")
        if kind == "i":
            if value != int(value):
                raise ValueError(
                    f"section [{section}] : la clé « {key} » attend un "
                    f"nombre entier, reçu {value!r}")
            return str(int(value))
        return repr(value)
    if kind in ("i", "f"):
        raise ValueError(
            f"section [{section}] : la clé « {key} » attend un nombre "
            f"({kind}), reçu {value!r}")
    # Chaîne (kinds "s" et "n")
    text = value if isinstance(value, str) else str(value)
    if "\n" in text or "\r" in text:
        raise ValueError(
            f"section [{section}] : la clé « {key} » ne peut pas contenir "
            f"de saut de ligne")
    if " #" in text or " ;" in text:
        raise ValueError(
            f"section [{section}] : la clé « {key} » contient « # » ou "
            f"« ; » précédé d'un espace ; la relecture INI tronquerait la "
            f"valeur. Retirez l'espace ou le caractère.")
    return text


def _dump_global(raw, lines):
    """Écrit la section [global] à partir des réglages de ``raw``."""
    known = set()
    for ini_key, (dst, kind) in _GLOBAL_KEYS.items():
        known.add(dst)
    known.update(_GLOBAL_PARENTS)
    for key in raw:
        if key in ("miners",):
            continue
        if key not in known:
            raise ValueError(
                f"réglage global inconnu « {key} » : aucune clé INI ne "
                f"correspond dans [global]")
        if key in _GLOBAL_PARENTS and isinstance(raw[key], dict):
            for leaf in raw[key]:
                if leaf not in _GLOBAL_PARENTS[key]:
                    raise ValueError(
                        f"réglage inconnu « {key}.{leaf} » : aucune clé "
                        f"INI ne correspond dans [global]")
    section_lines = []
    for ini_key, (dst, kind) in _GLOBAL_KEYS.items():
        if isinstance(dst, tuple):
            parent, leaf = dst
            container = raw.get(parent)
            if container is None:
                continue
            if not isinstance(container, dict):
                raise ValueError(
                    f"le réglage global « {parent} » doit être une section "
                    f"(dictionnaire), reçu {container!r}")
            if leaf not in container:
                continue
            value = container[leaf]
        else:
            if dst not in raw:
                continue
            value = raw[dst]
        if value is None:
            continue  # clé facultative : absente = null à la relecture
        section_lines.append(
            f"{ini_key} = {_format_ini_value(value, kind, 'global', ini_key)}")
    if section_lines:
        lines.append("[global]")
        lines.extend(section_lines)
        lines.append("")


def _dump_miner(miner, index, lines):
    """Écrit les sections [miner.<nom>] et ses sous-sections."""
    if not isinstance(miner, dict):
        raise ValueError(f"le mineur n°{index} doit être un dictionnaire")
    ip = miner.get("ip")
    if not ip or not isinstance(ip, str):
        raise ValueError(
            f"le mineur n°{index} : la clé « ip » est obligatoire "
            f"(adresse du Bitaxe, ex. 192.168.1.20)")
    # même défaut que config.build_config : bitaxe-<ip>
    name = miner.get("name") or f"bitaxe-{ip}"
    if not isinstance(name, str):
        raise ValueError(
            f"le mineur « {ip} » : le nom doit être une chaîne, "
            f"reçu {name!r}")
    if any(ch in name for ch in ".[]\n\r") or name != name.strip():
        raise ValueError(
            f"nom de mineur « {name} » invalide : pas de point, crochets, "
            f"espace aux bords ni saut de ligne (le nom devient une "
            f"section INI)")
    known_top = set(_MINER_DEST_TO_INI)
    known_top.add("name")
    # parents des destinations imbriquées (start.frequency, ...)
    known_top.update(dst[0] for dst in _MINER_DEST_TO_INI if isinstance(dst, tuple))
    known_top.update(sub[0] for sub in _MINER_SUBSECTIONS.values())
    for key in miner:
        if key not in known_top:
            raise ValueError(
                f"mineur « {name} » : clé inconnue « {key} », aucune "
                f"section INI ne correspond")

    miner_lines = [f"ip = {ip}"]
    for dst, (ini_key, kind) in _MINER_DEST_TO_INI.items():
        if dst == "ip":
            continue
        if isinstance(dst, tuple):
            parent, leaf = dst
            container = miner.get(parent)
            if not isinstance(container, dict) or leaf not in container:
                continue
            value = container[leaf]
        else:
            if dst not in miner:
                continue
            value = miner[dst]
        if value is None:
            continue
        miner_lines.append(
            f"{ini_key} = "
            f"{_format_ini_value(value, kind, f'miner.{name}', ini_key)}")
    lines.append(f"[miner.{name}]")
    lines.extend(miner_lines)
    lines.append("")

    for sub, (json_key, defaults) in _MINER_SUBSECTIONS.items():
        if json_key not in miner:
            continue
        values = miner[json_key]
        if values is None:
            continue
        if not isinstance(values, dict):
            raise ValueError(
                f"mineur « {name} » : la sous-section « {json_key} » doit "
                f"être un dictionnaire, reçu {values!r}")
        for key in values:
            if key not in defaults:
                raise ValueError(
                    f"section [miner.{name}.{sub}] : clé inconnue "
                    f"« {key} » (absente des réglages connus)")
        sub_lines = []
        for key, default in defaults.items():
            if key not in values:
                continue
            value = values[key]
            if value is None:
                if default is None:
                    continue  # facultatif : absent = null à la relecture
                raise ValueError(
                    f"section [miner.{name}.{sub}] : la clé « {key} » ne "
                    f"peut pas être null (valeur par défaut "
                    f"{default!r})")
            sub_lines.append(
                f"{key} = {_format_ini_value(value, _ini_kind(sub, key, default), f'miner.{name}.{sub}', key)}")
        if sub_lines:
            lines.append(f"[miner.{name}.{sub}]")
            lines.extend(sub_lines)
            lines.append("")


def dump_ini_config(raw, dest):
    """Sérialise une configuration au format INI (inverse de load_ini_config).

    ``raw`` suit la forme dict acceptée par ``config.build_config`` :
    réglages généraux au premier niveau (ou imbriqués dans alert / api /
    hard_envelope) et liste ``miners``. La forme CONSTRUITE par
    ``build_config`` (``{"global": {...}, "miners": [...]}``, celle de la
    copie publique) est aussi acceptée. ``dest`` est un chemin de fichier
    ou un objet fichier ouvert en écriture. Renvoie le texte INI écrit.

    Toute clé inconnue ou valeur non représentable lève une ValueError en
    français : le sérialiseur ne perd jamais un réglage en silence.
    """
    if not isinstance(raw, dict):
        raise ValueError("la configuration doit être un dictionnaire")
    built = (isinstance(raw.get("global"), dict)
             and isinstance(raw.get("miners"), list))
    if built:
        global_src = raw["global"]
        miners_src = list(raw["miners"])
    else:
        global_src = raw
        miners_src = raw.get("miners")
    lines = []
    _dump_global(global_src, lines)
    if not isinstance(miners_src, list) or not miners_src:
        raise ValueError(
            "la configuration doit contenir une liste « miners » non vide")
    for index, miner in enumerate(miners_src, 1):
        if built:
            miner = dict(miner)
            # clé calculée par build_config à la relecture : jamais écrite
            if isinstance(miner.get("corewatch"), dict):
                miner["corewatch"] = {k: v for k, v in
                                      miner["corewatch"].items()
                                      if k != "num_cores_auto"}
            if miner.get("validated") is not None:
                raise ValueError(
                    f"mineur « {miner.get('name', index)} » : l'enveloppe "
                    f"« validated » n'est pas représentable en INI "
                    f"(sous-section [miner.X.validated] prévue en v2.6.0)")
            miner.pop("validated", None)
        _dump_miner(miner, index, lines)
    text = "\n".join(lines).rstrip("\n") + "\n"
    if hasattr(dest, "write"):
        dest.write(text)
    else:
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(text)
    return text
