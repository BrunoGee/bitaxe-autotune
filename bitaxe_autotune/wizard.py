"""Configuration wizard: scan the LAN for Bitaxes, build config.json.

Run on the machine that will host the daemon:

    python -m bitaxe_autotune.wizard                 # scan local /24
    python -m bitaxe_autotune.wizard --cidr 192.168.1.0/24
    python -m bitaxe_autotune.wizard --scan-only     # just detect miners
    python -m bitaxe_autotune.wizard --yes           # non-interactive

Scans the network, lets you pick which Bitaxes to monitor, asks the few
settings that matter per miner (mode, target temperature, optional target
hashrate, power cap, optional J/TH ceiling), then asks the global alert
webhook (v2.3: Discord/Telegram URL + minimum severity) and writes
config.json with 0600 permissions, followed by its offline --dry-run
validation. A target hashrate is translated into a
frequency ceiling (hashrate / gh_per_mhz, rounded to the frequency step).
"""

import argparse
import concurrent.futures
import ipaddress
import json
import math
import os
import socket
import sys
import urllib.request

from .config import (DEFAULT_AUTONOMY, DEFAULT_COREWATCH, DEFAULT_EFFICIENCY,
                     DEFAULT_GLOBAL, DEFAULT_HASHRATE_WATCHDOG, DEFAULT_LIMITS,
                     DEFAULT_PERFORMANCE, DEFAULT_SAFE, DEFAULT_THERMAL,
                     DEFAULT_TUNING, _deep_merge)
from .corewatcher import cores_for_model

PROBE_PATH = "/api/system/info"
PROBE_TIMEOUT = 0.8
SCAN_WORKERS = 64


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
        print("  a value is required")


def ask_int(prompt, default, lo=None, hi=None, optional=False):
    while True:
        raw = ask(prompt, "" if optional else str(default))
        if optional and raw == "":
            return None
        try:
            value = int(float(raw))
        except ValueError:
            print("  enter a whole number")
            continue
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            print(f"  must be between {lo} and {hi}")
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
            print("  enter a number")
            continue
        if not math.isfinite(value):
            print("  enter a finite number")
            continue
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            print(f"  must be between {lo} and {hi}")
            continue
        return value


def ask_choice(prompt, choices, default):
    while True:
        raw = ask(prompt, default).lower()
        if raw in choices:
            return raw
        print(f"  choose one of: {', '.join(choices)}")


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
        f"include {info.get('hostname') or 'bitaxe-' + ip} ({ip})?", "y"))
    selected = []
    for ip, info in found:
        if str(ask_fn(ip, info)).strip().lower() in ("y", "yes", ""):
            selected.append((ip, info))
        else:
            print(f"  skipped {ip}")
    return selected


def prompt_entry(ip, info):
    """Interactive questions for one selected miner."""
    print()
    print(f"--- {describe(ip, info)} ---")
    default_name = info.get("hostname") or f"bitaxe-{ip}"
    answers = {
        "name": ask("name", default_name),
        "mode": ask_choice("mode (climb / thermal / hold / efficiency)",
                           ("climb", "thermal", "hold", "efficiency"),
                           "climb"),
    }
    if answers["mode"] == "thermal":
        answers["target_temp"] = ask_int(
            "target chip temperature (°C)", 58, lo=40, hi=70)
    if answers["mode"] == "efficiency":
        answers["max_j_per_th"] = ask_float(
            "maximum J/TH (efficiency ceiling, empty = no ceiling)", None,
            lo=0.001, hi=10000, optional=True)
    answers["target_hashrate"] = ask_int(
        "target hashrate (GH/s, caps the frequency; empty = no cap)",
        None, lo=100, hi=3000, optional=True)
    answers["max_power"] = ask_int("max power (W)", 40, lo=5, hi=60)
    # v2.1: no safe pair is asked anymore.  The fallback pair is learned
    # from the tested curve at runtime (see MinerTuner._autonomy_safe_pair),
    # so it always follows the proven settings instead of a static value.

    answers["password"] = ask("AxeOS web password (empty = none)", "")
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


def prompt_global(ask_fn=None):
    """Global questions asked once, after the per-miner ones (v2.3).

    The alert webhook is where the tuner sends its alerts (a Discord or
    Telegram address); without it there are no phone notifications. The
    minimum severity keeps progress messages (accepted steps) out of
    the phone when only warnings/errors are wanted.
    """
    ask_fn = ask_fn or ask
    webhook = None
    while True:
        raw = ask_fn("alert webhook URL (Discord/Telegram, empty = none)",
                     "").strip()
        if not raw:
            break
        if raw.lower().startswith(("http://", "https://")):
            webhook = raw
            break
        print("  the URL must start with http:// or https://")
    min_level = "warn"
    if webhook:
        while True:
            raw = ask_fn(
                "minimum severity sent to the webhook "
                "(info / warn / error)", "warn").strip().lower()
            if raw in ("info", "warn", "error"):
                min_level = raw
                break
            print("  choose one of: info, warn, error")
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
        json.dump(config, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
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
    parser = argparse.ArgumentParser(
        prog="bitaxe-autotune-wizard",
        description="Scan the LAN for Bitaxes and build a config.json.")
    parser.add_argument("--cidr", default=None,
                        help="network to scan (default: local /24)")
    parser.add_argument("--port", type=int, default=80,
                        help="AxeOS port (default 80)")
    parser.add_argument("--probe-timeout", type=float, default=PROBE_TIMEOUT,
                        help=f"seconds to wait for each probe (default "
                             f"{PROBE_TIMEOUT}); raise it on a slow/loaded "
                             "WiFi so miners are not missed")
    parser.add_argument("--scan-only", action="store_true",
                        help="only list detected miners, write nothing")
    parser.add_argument("--out", default="config.json",
                        help="output config file (default config.json)")
    parser.add_argument("--yes", action="store_true",
                        help="non-interactive: include all miners, "
                             "accept all defaults")
    args = parser.parse_args(argv)

    cidr = args.cidr or local_cidr()
    print(f"scanning {cidr} (port {args.port}) for Bitaxes ...")
    found = scan(cidr, port=args.port, timeout=args.probe_timeout,
                 on_found=lambda ip, info: print(f"  found: {describe(ip, info)}"))

    if not found:
        print("no Bitaxe found. Check they are powered on and on the same "
              "network, or pass --cidr.")
        return 1

    print(f"\n{len(found)} miner(s) detected:")
    for ip, info in found:
        print(f"  {describe(ip, info)}")

    if args.scan_only:
        return 0

    if not args.yes:
        print("\nselect the miners to monitor:")
        found = select_miners(found, interactive=True)
        if not found:
            print("no miner selected, nothing to write.")
            return 1

    miners = []
    for ip, info in found:
        answers = (default_entry_answers(ip, info) if args.yes
                   else prompt_entry(ip, info))
        try:
            miners.append(build_entry(ip, info, answers))
        except ValueError as err:
            print(f"invalid settings for {ip}: {err}", file=sys.stderr)
            return 2

    config = _deep_merge(DEFAULT_GLOBAL, {})
    config.pop("miners", None)
    config["miners"] = miners
    if not args.yes:
        # v2.3: one global prompt round (alert webhook + severity).
        apply_global_answers(config, prompt_global())

    _write_config(args.out, config)
    print(f"\nwrote {args.out} ({len(miners)} miner(s), permissions 0600)")

    # Run the same offline check as `python -m bitaxe_autotune.main ...`.
    # --dry-run returns before any API client or tuner thread is created.
    dry_run_status = run_dry_run(args.out)
    if dry_run_status != 0:
        print("WARNING: generated config failed validation; "
              "see the dry-run error above.", file=sys.stderr)
        return dry_run_status

    print("config validated. Next steps:")
    print(f"  1. review/edit {args.out} if needed")
    print("  2. pip install -r requirements.txt (websocket-client)")
    print("  3. after any edit, rerun: python -m bitaxe_autotune.main -c "
          f"{args.out} --dry-run")
    print("  4. rehearse without changes: python -m bitaxe_autotune.main -c "
          f"{args.out} --no-apply")
    print("  5. install the systemd unit (see README) and start the daemon")
    return 0


if __name__ == "__main__":
    sys.exit(main())
