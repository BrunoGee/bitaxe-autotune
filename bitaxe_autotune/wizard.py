"""Configuration wizard: scan the LAN for Bitaxes, build a config file.

Bilingual since v2.4.1: asks the language at startup (fr/en, English by
default); --lang fr|en only preselects the default answer.

Run on the machine that will host the daemon:

    python -m bitaxe_autotune.wizard                 # scan local /24
    python -m bitaxe_autotune.wizard --lang en       # English prompts
    python -m bitaxe_autotune.wizard --cidr 192.168.1.0/24
    python -m bitaxe_autotune.wizard --scan-only     # just detect miners
    python -m bitaxe_autotune.wizard --yes           # non-interactive

Scans the network, lets you pick which Bitaxes to monitor, asks the few
settings that matter per miner (mode, target temperature, optional target
hashrate, power cap, optional J/TH ceiling), then asks the global alert
webhook (v2.3: Discord/Telegram URL + minimum severity) and writes
config.ini with 0600 permissions (INI is the daemon's only config
format since the v2.4.4 JSON purge), followed by its offline --dry-run
validation. A target hashrate is translated into a
frequency ceiling (hashrate / gh_per_mhz, rounded to the frequency step).
"""

import argparse
import concurrent.futures
import getpass
import ipaddress
import json
import math
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

from .alerts import _mask_webhook_url
from .config import (DEFAULT_AUTONOMY, DEFAULT_COREWATCH, DEFAULT_EFFICIENCY,
                     DEFAULT_GLOBAL, DEFAULT_HASHRATE_WATCHDOG, DEFAULT_LIMITS,
                     DEFAULT_PERFORMANCE, DEFAULT_SAFE, DEFAULT_THERMAL,
                     DEFAULT_TUNING, _deep_merge)
from .corewatcher import cores_for_model
from .iniconfig import dump_ini_config

PROBE_PATH = "/api/system/info"
PROBE_TIMEOUT = 0.8
SCAN_WORKERS = 64

LANG = "en"

STRINGS = {
    "required": {"en": "a value is required",
                 "fr": "une valeur est requise"},
    "whole_number": {"en": "enter a whole number",
                     "fr": "entrez un nombre entier"},
    "between": {"en": "must be between {lo} and {hi}",
                "fr": "doit être entre {lo} et {hi}"},
    "number": {"en": "enter a number",
               "fr": "entrez un nombre"},
    "finite": {"en": "enter a finite number",
               "fr": "entrez un nombre fini"},
    "choose_one_of": {"en": "choose one of: {choices}",
                      "fr": "choisissez parmi : {choices}"},
    "include": {"en": "include {name} ({ip})?",
                "fr": "inclure {name} ({ip}) ?"},
    "skipped": {"en": "skipped {ip}",
                "fr": "{ip} ignoré"},
    "scan_header": {"en": "scanning {cidr} (port {port}) for Bitaxes ...",
                    "fr": "scan de {cidr} (port {port}) à la recherche de Bitaxe ..."},
    "found": {"en": "found: {desc}",
              "fr": "trouvé : {desc}"},
    "none_found": {"en": "no Bitaxe found. Check they are powered on and on "
                         "the same network, or pass --cidr.",
                   "fr": "aucune Bitaxe trouvée. Vérifiez qu'elles sont "
                         "allumées et sur le même réseau, ou passez --cidr."},
    "detected": {"en": "{count} miner(s) detected:",
                 "fr": "{count} mineur(s) détecté(s) :"},
    "select_miners": {"en": "select the miners to monitor:",
                      "fr": "sélectionnez les mineurs à surveiller :"},
    "none_selected": {"en": "no miner selected, nothing to write.",
                      "fr": "aucun mineur sélectionné, rien à écrire."},
    "invalid_settings": {"en": "invalid settings for {ip}: {err}",
                         "fr": "réglages invalides pour {ip} : {err}"},
    "wrote": {"en": "wrote {out} ({count} miner(s), permissions 0600)",
              "fr": "{out} écrit ({count} mineur(s), permissions 0600)"},
    "dry_warn": {"en": "WARNING: generated config failed validation; "
                       "see the dry-run error above.",
                 "fr": "ATTENTION : la config générée a échoué la validation ; "
                       "voir l'erreur ci-dessus."},
    "validated": {"en": "config validated. Next steps:",
                  "fr": "config validée. Prochaines étapes :"},
    "step1": {"en": "1. review/edit {out} if needed",
              "fr": "1. relisez/éditez {out} si besoin"},
    "step2": {"en": "2. pip install -r requirements.txt (websocket-client)",
              "fr": "2. pip install -r requirements.txt (websocket-client)"},
    "step3": {"en": "3. after any edit, rerun: python -m bitaxe_autotune.main "
                      "-c {out} --dry-run",
              "fr": "3. après toute édition, relancez : python -m "
                    "bitaxe_autotune.main -c {out} --dry-run"},
    "step4": {"en": "4. rehearse without changes: python -m "
                      "bitaxe_autotune.main -c {out} --no-apply",
              "fr": "4. répétition sans appliquer : python -m "
                    "bitaxe_autotune.main -c {out} --no-apply"},
    "step5": {"en": "5. install the systemd unit (see README) and start the "
                      "daemon",
              "fr": "5. installez l'unité systemd (voir README) et démarrez "
                    "le démon"},
    "miner_header": {"en": "--- {desc} ---",
                     "fr": "--- {desc} ---"},
    "name": {"en": "name",
             "fr": "nom"},
    "mode": {"en": "mode (climb / thermal / hold / efficiency)",
             "fr": "mode (climb / thermal / hold / efficiency)"},
    "target_temp": {"en": "target chip temperature (°C)",
                    "fr": "température cible de la puce (°C)"},
    "max_j_per_th": {"en": "maximum J/TH (efficiency ceiling, empty = no "
                             "ceiling)",
                     "fr": "J/TH max (plafond d'efficacité, vide = aucun "
                           "plafond)"},
    "target_hashrate": {"en": "target hashrate (GH/s, caps the frequency; "
                                "empty = no cap)",
                        "fr": "hashrate cible (GH/s, plafonne la fréquence ; "
                              "vide = aucun plafond)"},
    "max_power": {"en": "max power (W)",
                  "fr": "puissance max (W)"},
    "password": {"en": "AxeOS web password (empty = none)",
                 "fr": "mot de passe web AxeOS (vide = aucun)"},
    "webhook": {"en": "alert webhook URL (Discord/Telegram, empty = none)",
                "fr": "URL du webhook d'alertes (Discord/Telegram, vide = "
                      "aucune)"},
    "url_scheme": {"en": "the URL must start with http:// or https://",
                   "fr": "l'URL doit commencer par http:// ou https://"},
    "webhook_testing": {"en": "testing the webhook (one test message)...",
                        "fr": "test du webhook (un message de test)..."},
    "webhook_test_ok": {"en": "webhook OK: test message delivered.",
                         "fr": "webhook OK : message de test livré."},
    "webhook_test_fail": {"en": "webhook test failed: {err}",
                          "fr": "échec du test webhook : {err}"},
    "webhook_retry_hint": {"en": "paste a corrected URL to test again, or "
                                 "press Enter to leave the webhook unset",
                           "fr": "collez une URL corrigée pour retester, ou "
                                 "Entrée pour laisser le webhook vide"},
    "min_level": {"en": "minimum severity sent to the webhook "
                          "(info / warn / error / critical)",
                  "fr": "sévérité minimale envoyée au webhook "
                        "(info / warn / error / critical)"},
    "choose_level": {"en": "choose one of: info, warn, error, critical",
                     "fr": "choisissez parmi : info, warn, error, critical"},
    "lang_prompt": {"en": "wizard language (fr / en)",
                    "fr": "langue de l'assistant (fr / en)"},
    "parser_desc": {"en": "Scan the LAN for Bitaxes and build a config file.",
                    "fr": "Scanne le LAN à la recherche de Bitaxe et génère "
                          "un fichier de config."},
    "help_cidr": {"en": "network to scan (default: local /24)",
                  "fr": "réseau à scanner (défaut : /24 local)"},
    "help_port": {"en": "AxeOS port (default 80)",
                  "fr": "port AxeOS (défaut 80)"},
    "help_probe_timeout": {"en": "seconds to wait for each probe (default "
                                   "{d}); raise it on a slow/loaded WiFi so "
                                   "miners are not missed",
                           "fr": "secondes d'attente par sonde (défaut {d}) ; "
                                 "augmentez sur un WiFi lent ou chargé pour "
                                 "ne rien manquer"},
    "help_scan_only": {"en": "only list detected miners, write nothing",
                       "fr": "liste seulement les mineurs détectés, n'écrit "
                             "rien"},
    "help_out": {"en": "output config file (default config.ini)",
                 "fr": "fichier de config de sortie (défaut config.ini)"},
    "help_yes": {"en": "non-interactive: include all miners, accept all "
                         "defaults",
                 "fr": "non interactif : inclut tous les mineurs, accepte "
                       "tous les défauts"},
    "help_lang": {"en": "preselect the language asked at startup: fr or en (default en)",
                  "fr": "pré-sélectionne la langue demandée au démarrage : fr ou en (défaut en)"},
}


def t(key, **kw):
    """Translate a wizard string into the current LANG and format it."""
    s = STRINGS[key][LANG]
    return s.format(**kw) if kw else s


def _lang_from_argv(argv):
    """Peek --lang before argparse so --help is already localized."""
    argv = sys.argv[1:] if argv is None else argv
    for i, a in enumerate(argv):
        if a == "--lang" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--lang="):
            return a.split("=", 1)[1]
    return None


# ------------------------------------------------------------------ scanning

def local_cidr():
    """Guess the local /24 (UDP socket trick: no traffic is sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        sock.close()
    return f"{ip.rsplit('.', 1)[0]}.0/24"


def probe(ip, port=80, timeout=PROBE_TIMEOUT):
    """Return /api/system/info as a dict if a Bitaxe answers, else None."""
    url = f"http://{ip}:{port}{PROBE_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - any network/parse failure = not found
        return None
    if not isinstance(data, dict):
        return None
    if ("ASICModel" in data or "asicModel" in data
            or ("frequency" in data and "version" in data)):
        return data
    return None


def scan(cidr, port=80, timeout=PROBE_TIMEOUT, workers=SCAN_WORKERS,
         on_found=None):
    """Scan a CIDR for Bitaxes. Returns a sorted list of (ip, info)."""
    network = ipaddress.ip_network(cidr, strict=False)
    if network.num_addresses > 65536:  # /16 max: a /8 would exhaust memory
        raise ValueError(f"CIDR {cidr} is too large to scan "
                         f"({network.num_addresses} addresses); "
                         "use a /16 or smaller")
    hosts = [str(h) for h in network.hosts()]
    found = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(probe, h, port, timeout): h for h in hosts}
        for fut in concurrent.futures.as_completed(futures):
            ip = futures[fut]
            try:
                info = fut.result()
            except Exception:  # noqa: BLE001
                info = None
            if info:
                found.append((ip, info))
                if on_found:
                    on_found(ip, info)
    found.sort(key=lambda pair: ipaddress.ip_address(pair[0]))
    return found


def describe(ip, info):
    """One-line human summary of a detected miner."""
    hashrate = info.get("hashRate")
    return (f"{ip}: {info.get('ASICModel') or info.get('asicModel') or 'Bitaxe'} "
            f"(fw {info.get('version') or '?'}), "
            f"{info.get('frequency', '?')} MHz / "
            f"{info.get('coreVoltage', '?')} mV, "
            f"{hashrate if hashrate is not None else '?'} GH/s, "
            f"{info.get('temp', '?')}°C, {info.get('power', '?')} W")


# ------------------------------------------------------------------ prompts

def ask(prompt, default=None):
    suffix = f" [{default}]" if default is not None else ""
    while True:
        try:
            raw = input(f"{prompt}{suffix}: ").strip()
        except EOFError:
            raw = ""
        if raw:
            return raw
        if default is not None:
            return str(default)
        print("  " + t("required"))


def ask_int(prompt, default, lo=None, hi=None, optional=False):
    while True:
        raw = ask(prompt, "" if optional else str(default))
        if optional and raw == "":
            return None
        try:
            # v2.4.2: parse as float first so "inf"/"nan" are caught by the
            # finite check instead of raising OverflowError in int(), and a
            # fractional input ("58.9") is rejected as promised by the
            # "whole number" message instead of being silently truncated
            # (int(float(raw)) used to accept it as 58).
            value = float(raw)
        except ValueError:
            print("  " + t("whole_number"))
            continue
        if not math.isfinite(value):
            print("  " + t("finite"))
            continue
        if int(value) != value:
            print("  " + t("whole_number"))
            continue
        value = int(value)
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            print("  " + t("between", lo=lo, hi=hi))
            continue
        return value


def ask_float(prompt, default, lo=None, hi=None, optional=False):
    while True:
        raw = ask(prompt, "" if optional else str(default))
        if optional and raw == "":
            return None
        try:
            value = float(raw)
        except ValueError:
            print("  " + t("number"))
            continue
        if not math.isfinite(value):
            print("  " + t("finite"))
            continue
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            print("  " + t("between", lo=lo, hi=hi))
            continue
        return value


def ask_choice(prompt, choices, default):
    while True:
        raw = ask(prompt, default).lower()
        if raw in choices:
            return raw
        print("  " + t("choose_one_of", choices=", ".join(choices)))


# ------------------------------------------------------------------ building

def hashrate_to_max_frequency(target_ghs, gh_per_mhz, step=25,
                              lo=400, hi=900):
    """Translate a target hashrate (GH/s) into a frequency ceiling (MHz)."""
    freq = target_ghs / gh_per_mhz
    freq = int(round(freq / step)) * step
    return max(lo, min(hi, freq))


def build_entry(ip, info, answers):
    """Build one miner config entry from wizard answers."""
    limits = _deep_merge(DEFAULT_LIMITS, {})
    tuning = _deep_merge(DEFAULT_TUNING, {})
    thermal = _deep_merge(DEFAULT_THERMAL, {})
    efficiency = _deep_merge(DEFAULT_EFFICIENCY, {})
    performance = _deep_merge(DEFAULT_PERFORMANCE, {})
    autonomy = _deep_merge(DEFAULT_AUTONOMY, {})
    hashrate_watchdog = _deep_merge(DEFAULT_HASHRATE_WATCHDOG, {})
    corewatch = _deep_merge(DEFAULT_COREWATCH, {})
    safe = _deep_merge(DEFAULT_SAFE, {})
    safe_frequency = answers.get("safe_frequency")
    safe_voltage = answers.get("safe_voltage")
    if (safe_frequency is None) != (safe_voltage is None):
        raise ValueError("safe frequency and voltage must be set together")
    if safe_frequency is not None:
        safe.update({
            "frequency": safe_frequency,
            "coreVoltage": safe_voltage,
            "on_exit": bool(answers.get("safe_on_exit", True)),
            "on_unreachable": bool(answers.get("safe_on_unreachable", False)),
            "unreachable_after_s": answers.get(
                "safe_unreachable_after_s", 300),
        })
    autonomy.update({
        "enabled": bool(answers.get("autonomy_enabled", True)),
        "recovery_s": answers.get("autonomy_recovery_s", 90),
    })
    # fill the core count from the detected ASIC model when known, so the
    # user never has to look it up (BM1370 -> 128, BM1366 -> 112, ...)
    detected_cores = cores_for_model(
        info.get("ASICModel") or info.get("asicModel"))
    if detected_cores:
        corewatch["num_cores"] = detected_cores

    if answers.get("target_hashrate"):
        limits["max_frequency"] = hashrate_to_max_frequency(
            answers["target_hashrate"], tuning["gh_per_mhz"])
    if answers.get("max_power"):
        limits["max_power_w"] = answers["max_power"]
    if answers.get("target_temp"):
        thermal["target_temp"] = answers["target_temp"]
        # keep the hard ceiling above the target
        limits["max_temp"] = max(limits["max_temp"],
                                 thermal["target_temp"] + 4)

    # adopt the miner's current settings as the start point
    start = {"frequency": 525, "coreVoltage": 1150}
    if isinstance(info.get("frequency"), (int, float)) and info["frequency"] > 0:
        start["frequency"] = int(info["frequency"])
    if isinstance(info.get("coreVoltage"), (int, float)) and info["coreVoltage"] > 0:
        start["coreVoltage"] = int(info["coreVoltage"])
    start["frequency"] = min(start["frequency"], limits["max_frequency"])
    if answers.get("max_j_per_th") is not None:
        efficiency["max_j_per_th"] = float(answers["max_j_per_th"])

    return {
        "name": answers.get("name") or f"bitaxe-{ip}",
        "ip": ip,
        "password": answers.get("password") or None,
        "mode": answers.get("mode") or "climb",
        "start": start,
        "thermal": thermal,
        "efficiency": efficiency,
        "performance": performance,
        "autonomy": autonomy,
        "hashrate_watchdog": hashrate_watchdog,
        "limits": limits,
        "tuning": tuning,
        "corewatch": corewatch,
        "safe": safe,
    }


def select_miners(found, interactive=True, answer_fn=None):
    """Ask which detected miners to include. Returns a filtered list.

    `answer_fn` overrides the prompt (for tests): takes (ip, info) and
    returns "y" or "n".
    """
    if not interactive:
        return found
    ask_fn = answer_fn or (lambda ip, info: ask(
        t("include", name=info.get("hostname") or "bitaxe-" + ip, ip=ip), "y"))
    selected = []
    for ip, info in found:
        if str(ask_fn(ip, info)).strip().lower() in ("y", "yes", "o", "oui", ""):
            selected.append((ip, info))
        else:
            print("  " + t("skipped", ip=ip))
    return selected


def prompt_entry(ip, info):
    """Interactive questions for one selected miner."""
    print()
    print(t("miner_header", desc=describe(ip, info)))
    default_name = info.get("hostname") or f"bitaxe-{ip}"
    answers = {
        "name": ask(t("name"), default_name),
        "mode": ask_choice(t("mode"),
                           ("climb", "thermal", "hold", "efficiency"),
                           "climb"),
    }
    if answers["mode"] == "thermal":
        answers["target_temp"] = ask_int(
            t("target_temp"), 58, lo=40, hi=70)
    if answers["mode"] == "efficiency":
        answers["max_j_per_th"] = ask_float(
            t("max_j_per_th"), None,
            lo=0.001, hi=10000, optional=True)
    answers["target_hashrate"] = ask_int(
        t("target_hashrate"), None, lo=100, hi=3000, optional=True)
    answers["max_power"] = ask_int(t("max_power"), 40, lo=5, hi=60)
    # v2.1: no safe pair is asked anymore.  The fallback pair is learned
    # from the tested curve at runtime (see MinerTuner._autonomy_safe_pair),
    # so it always follows the proven settings instead of a static value.

    # v2.4.4 (review R3-5): the AxeOS password is a credential; type it
    # with getpass so it never lands in the terminal scrollback.
    answers["password"] = getpass.getpass(t("password") + ": ") or ""
    return answers


def default_entry_answers(ip, info):
    """Non-interactive defaults (--yes)."""
    return {
        "name": info.get("hostname") or f"bitaxe-{ip}",
        "mode": "climb",
        "target_temp": 58,
        "max_j_per_th": None,
        "target_hashrate": None,
        "max_power": 40,
        "safe_frequency": None,
        "safe_voltage": None,
        "safe_on_exit": False,
        "safe_on_unreachable": False,
        "safe_unreachable_after_s": 300,
        "autonomy_enabled": True,
        "autonomy_recovery_s": 90,
        "password": "",
    }


def probe_webhook(url, timeout=10):
    """v2.4.2: test a webhook URL exactly like the daemon sends alerts.

    Replicates the daemon's delivery: Telegram (chat_id + text, expects
    {"ok": true}), Discord ({"content": ...}, expects 2xx), anything else
    (generic JSON payload, expects 2xx). Returns (True, "") on success,
    (False, "reason") on failure - a network error is a failure, never a
    crash.
    """
    # Issue #3 (alertes #2-#6), complété en v2.4.6 (audit 31/12) : hostname
    # analysé (sans userinfo ni port), jamais netloc ni sous-chaîne.
    # Telegram : hôte exact ; Discord : hôte exact ou *.discord.com.
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    is_telegram = host == "api.telegram.org"
    is_discord = (host in ("discord.com", "discordapp.com")
                  or host.endswith(".discord.com"))
    text = "bitaxe-autotune wizard: webhook test OK"
    if is_telegram:
        parsed = urllib.parse.urlparse(url)
        chat_id = (urllib.parse.parse_qs(parsed.query)
                   .get("chat_id") or [None])[0]
        if not chat_id:
            return False, "the Telegram URL has no ?chat_id=..."
        target = urllib.parse.urlunparse(parsed._replace(query=""))
        payload = {"chat_id": chat_id, "text": text}
    elif is_discord:
        target, payload = url, {"content": text}
    else:
        target, payload = url, {"text": text,
                                "source": "bitaxe-autotune-wizard"}
    try:
        req = urllib.request.Request(
            target, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return False, f"HTTP {err.code} from the webhook"
    except (OSError, ValueError) as err:
        # v2.4.6 (audit 31/12, B-02) : ne jamais retourner err brut, il
        # peut contenir l'URL webhook secrète et des caractères de contrôle.
        return False, f"{type(err).__name__}: {_mask_webhook_url(err)}"
    if is_telegram:
        try:
            if json.loads(body).get("ok"):
                return True, ""
        except ValueError:
            pass
        return False, "Telegram answered but not {\"ok\": true}"
    return True, ""


def prompt_global(ask_fn=None):
    """Global questions asked once, after the per-miner ones (v2.3).

    The alert webhook is where the tuner sends its alerts (a Discord or
    Telegram address); without it there are no phone notifications. The
    minimum severity keeps progress messages (accepted steps) out of the
    phone when only warnings/errors are wanted.

    v2.4.2: the URL is TESTED before being accepted (probe_webhook sends
    one test message the same way the daemon does). On failure the prompt
    loops: paste a corrected URL to test again, or press Enter to leave
    the webhook unset - never a crash.
    """
    ask_fn = ask_fn or ask
    webhook = None
    while True:
        raw = ask_fn(t("webhook"), "").strip()
        if not raw:
            break
        if not raw.lower().startswith(("http://", "https://")):
            print("  " + t("url_scheme"))
            continue
        print("  " + t("webhook_testing"))
        ok, detail = probe_webhook(raw)
        if ok:
            print("  " + t("webhook_test_ok"))
            webhook = raw
            break
        print("  " + t("webhook_test_fail", err=detail))
        print("  " + t("webhook_retry_hint"))
    min_level = "warn"
    if webhook:
        while True:
            raw = ask_fn(t("min_level"), "warn").strip().lower()
            if raw in ("info", "warn", "error", "critical"):
                min_level = raw
                break
            print("  " + t("choose_level"))
    return {"webhook_url": webhook, "min_level": min_level}


def apply_global_answers(config, answers):
    """Merge the global prompt answers into the generated config."""
    if answers.get("webhook_url"):
        config.setdefault("alert", {})["webhook_url"] = answers[
            "webhook_url"]
    if answers.get("min_level"):
        config.setdefault("alert", {})["min_level"] = answers["min_level"]
    return config


# ------------------------------------------------------------------ main

def _write_config(path, config):
    """Write the generated config owner-only (v2.2.0).

    The config may embed an AxeOS password (Basic auth needs it in clear
    text), so the file is created with 0600 permissions; an existing file
    with wider permissions is also tightened.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        # v2.4.4 (purge du JSON) : l'INI est le seul format de config.
        dump_ini_config(config, fh)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def run_dry_run(path):
    """Execute the daemon's offline config check in the current process."""
    # Lazy import keeps --scan-only independent from the daemon stack.
    from .main import main as daemon_main
    return daemon_main(["-c", path, "--dry-run"])


def main(argv=None):
    global LANG
    LANG = _lang_from_argv(argv) or "en"
    if LANG not in ("fr", "en"):
        LANG = "en"
    parser = argparse.ArgumentParser(
        prog="bitaxe-autotune-wizard",
        description=t("parser_desc"))
    parser.add_argument("--cidr", default=None,
                        help=t("help_cidr"))
    parser.add_argument("--port", type=int, default=80,
                        help=t("help_port"))
    parser.add_argument("--probe-timeout", type=float, default=PROBE_TIMEOUT,
                        help=t("help_probe_timeout", d=PROBE_TIMEOUT))
    parser.add_argument("--scan-only", action="store_true",
                        help=t("help_scan_only"))
    parser.add_argument("--out", default="config.ini",
                        help=t("help_out"))
    parser.add_argument("--yes", action="store_true",
                        help=t("help_yes"))
    parser.add_argument("--lang", choices=("fr", "en"), default=None,
                        help=t("help_lang"))
    args = parser.parse_args(argv)

    if args.lang:
        # --lang preselects the default answer of the language question
        # below; it does not skip it, so the README commands stay testable.
        LANG = args.lang
    if not args.yes and sys.stdin.isatty():
        # v2.4.1: interactive language choice (fr/en), English by default,
        # or the --lang value when given.
        LANG = ask_choice(t("lang_prompt"), ("fr", "en"), LANG)

    cidr = args.cidr or local_cidr()
    print(t("scan_header", cidr=cidr, port=args.port))
    found = scan(cidr, port=args.port, timeout=args.probe_timeout,
                 on_found=lambda ip, info: print(
                     "  " + t("found", desc=describe(ip, info))))

    if not found:
        print(t("none_found"))
        return 1

    print(f"\n{t('detected', count=len(found))}")
    for ip, info in found:
        print(f"  {describe(ip, info)}")

    if args.scan_only:
        return 0

    if not args.yes:
        print("\n" + t("select_miners"))
        found = select_miners(found, interactive=True)
        if not found:
            print(t("none_selected"))
            return 1

    miners = []
    for ip, info in found:
        answers = (default_entry_answers(ip, info) if args.yes
                   else prompt_entry(ip, info))
        try:
            miners.append(build_entry(ip, info, answers))
        except ValueError as err:
            print(t("invalid_settings", ip=ip, err=err), file=sys.stderr)
            return 2

    config = _deep_merge(DEFAULT_GLOBAL, {})
    config.pop("miners", None)
    config["miners"] = miners
    if not args.yes:
        # v2.3: one global prompt round (alert webhook + severity).
        apply_global_answers(config, prompt_global())

    _write_config(args.out, config)
    print(f"\n{t('wrote', out=args.out, count=len(miners))}")

    # Run the same offline check as `python -m bitaxe_autotune.main ...`.
    # --dry-run returns before any API client or tuner thread is created.
    dry_run_status = run_dry_run(args.out)
    if dry_run_status != 0:
        print(t("dry_warn"), file=sys.stderr)
        return dry_run_status

    print(t("validated"))
    print("  " + t("step1", out=args.out))
    print("  " + t("step2"))
    print("  " + t("step3", out=args.out))
    print("  " + t("step4", out=args.out))
    print("  " + t("step5"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
