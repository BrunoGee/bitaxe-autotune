"""Entry point: python -m bitaxe_autotune.main -c config.ini"""

import argparse
import json
import logging
import os
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler

from . import __version__
from .alerts import (Alerter, assign_prefixes, get_catalog,
                     read_alerts_state, _mask_webhook_url)
from .config import load_config, write_public_config
from .status import format_simple_status
from .tuner import MinerTuner


def _setup_logging(global_cfg):
    level = getattr(logging, str(global_cfg.get("log_level", "INFO")).upper(),
                    logging.INFO)
    handlers = [logging.StreamHandler(sys.stderr)]
    if global_cfg.get("log_file"):
        # rotate: 5 MB x 3 backups, so the file cannot grow forever
        handlers.append(RotatingFileHandler(global_cfg["log_file"],
                                            maxBytes=5 * 1024 * 1024,
                                            backupCount=3, encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers)


def _log_config_warnings(cfg):
    logger = logging.getLogger("config")
    for warning in cfg["warnings"]:
        logger.warning("%s", _mask_webhook_url(warning))


def _check_tuner_updated(alerter, version):
    """v2.4.2: one-time "tuner updated" notice, local constat at startup.

    Compares the running version to the last one seen (persisted in the
    alerter's notify-once state). Nothing is sent on the very first run:
    the version is just recorded. On change, ONE localized notice is sent
    (bypassing alert_min_level); if the webhook is down, nothing is
    persisted and the notice is retried at the next start.
    """
    previous = alerter.get_once("tuner_version")
    if previous is None:
        alerter.record_once("tuner_version", str(version))
    elif str(previous) != str(version):
        alerter.notify_once(
            "bitaxe-autotune", "tuner_version", str(version), "tuner_updated",
            f"tuner updated: {previous} -> {version}")


def _firmware_watcher(alerter, miners_cfg, api_cfg, interval, stop):
    """v2.4.2: watch the AxeOS/ESP-Miner `version` field of each miner.

    One GET of the configured info path per interval (default 300 s,
    configurable via `firmware_check_interval_s`, 0 disables the watcher).
    Only the `version` field is read; the first observation of a miner is
    recorded silently, then each change sends ONE localized
    "ESP-Miner updated" notice (persisted per miner, so a daemon restart
    never repeats it). Network errors are logged and retried next round:
    the watcher never crashes the daemon.
    """
    from .api import AxeOSClient
    logger = logging.getLogger("firmware")
    clients = {}
    for m in miners_cfg:
        clients[m["name"]] = (m, AxeOSClient(
            m["ip"], password=m.get("password"),
            timeout=float(api_cfg.get("timeout_s", 10)),
            retries=int(api_cfg.get("retries", 3)),
            retry_sleep=float(api_cfg.get("retry_sleep_s", 2.0)),
            info_path=str(api_cfg.get("info_path", "/api/system/info")),
        ))
    while not stop.is_set():
        for name, (m, client) in clients.items():
            try:
                info = client.get_info()
            except Exception as err:  # noqa: BLE001 - never crash the daemon
                logger.debug("%s: firmware check failed: %s", name, err)
                continue
            version = info.get("version") if isinstance(info, dict) else None
            if not version:
                continue
            key = f"firmware_{name}"
            try:
                previous = alerter.get_once(key)
                if previous is None:
                    alerter.record_once(key, str(version))
                elif str(previous) != str(version):
                    alerter.notify_once(
                        name, key, str(version), "firmware_updated",
                        f"ESP-Miner firmware updated: {previous} -> {version}")
            except Exception as err:  # noqa: BLE001 - never crash the watcher
                logger.debug("%s: firmware notice failed: %s", name, err)
        stop.wait(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="bitaxe-autotune",
        description="Multi-Bitaxe auto-tuning daemon with silent-core "
                    "detection (AxeOS / ESP-Miner).")
    parser.add_argument("-c", "--config", default="config.ini",
                        help="path to the INI config file "
                             "(default: config.ini)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate the config and exit")
    parser.add_argument("--no-apply", action="store_true",
                        help="rehearsal mode: read the miners and log every "
                             "decision, but send nothing (no PATCH, no "
                             "restart, no webhook)")
    parser.add_argument("--status", action="store_true",
                        help="print a short French status for each miner "
                             "and exit")
    parser.add_argument("--status-json", action="store_true",
                        help="print the full status JSON and exit")
    parser.add_argument("--core-test", metavar="IP",
                        help="run a one-shot per-core health test against "
                             "the Bitaxe at IP (no config needed) and exit")
    parser.add_argument("--test-duration", type=float, default=300.0,
                        help="listening duration for --core-test, in "
                             "seconds (default 300)")
    parser.add_argument("--test-min-silent-run", type=int, default=8,
                        help="contiguous silent block size flagged by "
                             "--core-test (default 8)")
    parser.add_argument("--test-num-cores", type=int, default=None,
                        help="core-ID count override for --core-test "
                             "(default: detect from ASICModel)")
    parser.add_argument("--version", action="version",
                        version=f"bitaxe-autotune {__version__}")
    args = parser.parse_args(argv)
    if args.status and args.status_json:
        parser.error("--status and --status-json are mutually exclusive")

    if args.core_test:
        from .coretest import run as run_core_test
        return run_core_test(args.core_test,
                             duration=args.test_duration,
                             min_silent_run=args.test_min_silent_run,
                             num_cores=args.test_num_cores)

    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as err:
        print(f"config error: {err}", file=sys.stderr)
        return 2

    if args.dry_run or args.status or args.status_json:
        for warning in cfg["warnings"]:
            print(f"config warning: {warning}", file=sys.stderr)

    if args.dry_run:
        print(f"config OK: {len(cfg['miners'])} miner(s): "
              + ", ".join(m["name"] for m in cfg["miners"]))
        for m in cfg["miners"]:
            print(f"  - {m['name']} ({m['ip']}): mode={m['mode']}, "
                  f"limits {m['limits']['min_frequency']}-"
                  f"{m['limits']['max_frequency']} MHz / "
                  f"{m['limits']['min_core_voltage']}-"
                  f"{m['limits']['max_core_voltage']} mV, "
                  f"ASIC max {m['limits']['max_temp']}°C, "
                  f"VR max {m['limits']['max_vr_temp']}°C "
                  f"(freeze >= {m['regulation']['vr_freeze']:g}°C), "
                  f"max {m['limits']['max_power_w']} W")
            perf = m["performance"]
            autonomy = m["autonomy"]
            has_safe = m["safe"].get("frequency") is not None
            latch = ("autonomous safe-pair recovery" if has_safe
                     else "autonomous recovery (keeps last pair)"
                     if autonomy["enabled"] else "manual restart")
            print(f"    performance: windowed mean GH/s, "
                  f"window {perf['window_s']:g}s, "
                  f"min samples {perf['min_samples']}, "
                  f"minimum gain {perf['min_gain_ratio'] * 100:g}%, "
                  f"smoothed source required={perf['require_smoothed']}, "
                  f"protective latch={latch}")
            if autonomy["enabled"]:
                safe_pair = m["safe"]
                safe_txt = (
                    f"validated safe {safe_pair['frequency']:g} MHz / "
                    f"{safe_pair['coreVoltage']:g} mV, "
                    if safe_pair.get("frequency") is not None else "")
                print(f"    autonomy: ON, {safe_txt}stable for "
                      f"{autonomy['recovery_s']:g}s before resume, "
                      f"intervention after {autonomy['max_incidents']} "
                      f"incidents/{autonomy['incident_window_s']:g}s")
            else:
                print("    autonomy: OFF, manual restart after a protective hold")
            print(f"    hashrate-gain control: "
                  f"{'on' if m['tuning']['climb_progress_enabled'] else 'off'}, "
                  f"minimum gain {m['tuning']['climb_min_gain_ratio'] * 100:g}%, "
                  f"post-restart settle {m['tuning']['post_restart_settle_s']:g}s + "
                  f"{m['tuning']['post_restart_healthy_samples']} healthy samples")
            if m["mode"] == "efficiency":
                eff = m["efficiency"]
                ceiling = ("none" if eff["max_j_per_th"] is None
                           else f"{eff['max_j_per_th']:g} J/TH")
                print(f"    efficiency: window {eff['window_s']:g}s, "
                      f"min samples {eff['min_samples']}, "
                      f"improvement {eff['min_improvement_ratio'] * 100:g}%, "
                      f"max evaluations {eff['max_evaluations']}, "
                      f"ceiling {ceiling}")
            validated = m.get("validated")
            if validated:
                print(f"    validated envelope: "
                      f"{validated['min_frequency']}-"
                      f"{validated['max_frequency']} MHz / "
                      f"{validated['min_core_voltage']}-"
                      f"{validated['max_core_voltage']} mV; "
                      f"safe {m['safe']['frequency']} MHz / "
                      f"{m['safe']['coreVoltage']} mV")
        return 0

    if args.status or args.status_json:
        status_dir = cfg["global"]["status_dir"]
        lang = cfg["global"].get("alert", {}).get("language", "fr")
        catalog_ui = get_catalog(lang).UI
        alerts_state = read_alerts_state(status_dir)
        for m in cfg["miners"]:
            path = os.path.join(status_dir, f"{m['name']}.json")
            payload = None
            if os.path.exists(path):
                try:
                    with open(path, encoding="utf-8") as fh:
                        payload = json.load(fh)
                except (OSError, ValueError) as err:
                    print(f"{m['name']}: unreadable status file ({err})",
                          file=sys.stderr)
            if payload is None:
                if args.status_json:
                    # v2.4.2 review: --status-json is documented as JSON;
                    # a missing status file (fresh install, reset) must not
                    # emit human text that breaks JSON parsers.
                    print(json.dumps(
                        {"name": m["name"], "available": False,
                         "reason": "no status file yet"},
                        indent=2, ensure_ascii=False))
                else:
                    print(f"{m['name']} : " + (
                        catalog_ui.get("status_no_status")
                        or alerts_state.get("ui_no_status")
                        or "AUCUN STATUT DISPONIBLE"))
            elif args.status_json:
                print(json.dumps(payload, indent=2, ensure_ascii=False))
            else:
                print(format_simple_status(payload, lang=lang, alerts_state=alerts_state))
        return 0

    _setup_logging(cfg["global"])
    logger = logging.getLogger("main")
    _log_config_warnings(cfg)

    # v2.4.5: write the secret-free config copy in status/public (0644)
    # so `status.sh` can run without sudo; regenerated at every daemon
    # start. The Alerter publishes only whitelisted public status fields.
    public_path = write_public_config(cfg, cfg["global"]["status_dir"])
    if public_path:
        logger.info("public config copy (no secrets): %s", public_path)

    alert_cfg = cfg["global"].get("alert", {})
    prefixes, dup_prefixes = assign_prefixes(cfg["miners"])
    for name, pref in prefixes.items():
        logger.info("alert prefix %s: %s", name, pref)
    if dup_prefixes:
        logger.warning("duplicate alert prefixes (non-blocking): %s",
                       ", ".join(dup_prefixes))
    alerter = Alerter(cfg["global"]["status_dir"],
                      webhook_url=alert_cfg.get("webhook_url"),
                      command=alert_cfg.get("command"),
                      repeat_alert_s=alert_cfg.get("repeat_alert_s", 3600),
                      min_level=alert_cfg.get("min_level", "WARN"),
                      dry_run=args.no_apply,
                      language=alert_cfg.get("language", "fr"),
                      show_code=alert_cfg.get("show_code", True),
                      show_hint=alert_cfg.get("show_hint", True),
                      prefixes=prefixes,
                      zombie_after_s=alert_cfg.get("zombie_after_s", 600),
                      public_status=cfg["global"].get(
                          "status_public_config", True))
    # if the webhook is down at startup, the welcome message is retried on
    # the first successful delivery (see Alerter.alert)
    alerter.welcome_args = (cfg["miners"], __version__, alert_cfg)

    tuners = [MinerTuner(m, cfg["global"], alerter,
                         no_apply=args.no_apply) for m in cfg["miners"]]
    if args.no_apply:
        logger.info("NO-APPLY mode: observing only, nothing will be sent "
                    "to the miners")
    for tuner in tuners:
        tuner.start()

    stop = threading.Event()

    def _handle_signal(_signum, _frame):
        logger.info("signal received, shutting down")
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("bitaxe-autotune %s running: %d miner(s)",
                __version__, len(tuners))
    # v2.4.2: one-time "tuner updated" notice, local constat at startup
    # (compares __version__ to the last version seen; nothing is sent on
    # the very first run, the version is just recorded).
    _check_tuner_updated(alerter, __version__)
    # v2.4.2: light firmware watcher (default every 300 s, 0 = off): reads
    # ONLY the `version` field of /api/system/info per miner and sends one
    # "ESP-Miner updated" notice per change.
    firmware_interval = float(alert_cfg.get("firmware_check_interval_s", 300)
                              or 0)
    if firmware_interval < 0:
        logger.warning("firmware_check_interval_s is negative (%s): "
                       "firmware watcher disabled", firmware_interval)
    firmware_stop = threading.Event()
    firmware_thread = None
    if firmware_interval > 0:
        firmware_thread = threading.Thread(
            target=_firmware_watcher,
            args=(alerter, cfg["miners"], cfg["global"].get("api", {}),
                  firmware_interval, firmware_stop),
            daemon=True, name="firmware-watcher")
        firmware_thread.start()
    startup_miners = []
    for m in cfg["miners"]:
        startup_miners.append({
            "name": m["name"],
            "ip": m.get("ip", "?"),
            "freq": m.get("start", {}).get("frequency", "?"),
            "volt": m.get("start", {}).get("coreVoltage", "?"),
            "mode": m.get("mode", "?"),
        })
    alerter.send_startup(startup_miners, __version__, alert_cfg,
                         duplicates=dup_prefixes)
    alerter.maybe_send_welcome(cfg["miners"], __version__, alert_cfg)
    dead_reported = set()
    exit_code = 0
    while not stop.is_set():
        alive = 0
        for tuner in tuners:
            if tuner.is_alive():
                alive += 1
            elif tuner.cfg["name"] not in dead_reported:
                # one dead miner must not take the others down with it
                dead_reported.add(tuner.cfg["name"])
                logger.error("%s: tuner thread died; other miners keep "
                             "running", tuner.cfg["name"])
                alerter.alert(tuner.cfg["name"], "tuner_died",
                              "tuner thread died; daemon keeps running for "
                              "the other miners")
        if alive == 0:
            # Non-zero exit lets systemd's Restart=on-failure bring the
            # daemon back instead of treating a total tuner loss as a clean
            # administrative stop.
            logger.error("all tuner threads dead, stopping")
            exit_code = 1
            stop.set()
        alerter.check_zombies()
        stop.wait(5)

    for tuner in tuners:
        tuner.stop()
    firmware_stop.set()
    for tuner in tuners:
        # Leave enough time for a best-effort safe PATCH during a clean
        # shutdown, even with the default HTTP retries.
        tuner.join(timeout=45)
        if tuner.is_alive():
            logger.error("%s: tuner did not stop within 45s",
                         tuner.cfg["name"])
            exit_code = 1
    alerter.flush_state()
    logger.info("bye")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
