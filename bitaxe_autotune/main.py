"""Entry point: python -m bitaxe_autotune.main -c config.json"""

import argparse
import logging
import os
import signal
import sys
import threading
import time

from . import __version__
from .alerts import Alerter
from .config import load_config
from .tuner import MinerTuner


def _setup_logging(global_cfg):
    level = getattr(logging, str(global_cfg.get("log_level", "INFO")).upper(),
                    logging.INFO)
    handlers = [logging.StreamHandler(sys.stderr)]
    if global_cfg.get("log_file"):
        handlers.append(logging.FileHandler(global_cfg["log_file"],
                                            encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="bitaxe-autotune",
        description="Multi-Bitaxe auto-tuning daemon with silent-core "
                    "detection (AxeOS / ESP-Miner).")
    parser.add_argument("-c", "--config", default="config.json",
                        help="path to the JSON config (default: config.json)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate the config and exit")
    parser.add_argument("--status", action="store_true",
                        help="print the last known status of each miner "
                             "and exit")
    parser.add_argument("--version", action="version",
                        version=f"bitaxe-autotune {__version__}")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as err:
        print(f"config error: {err}", file=sys.stderr)
        return 2

    if args.dry_run:
        print(f"config OK: {len(cfg['miners'])} miner(s): "
              + ", ".join(m["name"] for m in cfg["miners"]))
        for m in cfg["miners"]:
            print(f"  - {m['name']} ({m['ip']}): mode={m['mode']}, "
                  f"limits {m['limits']['min_frequency']}-"
                  f"{m['limits']['max_frequency']} MHz, "
                  f"max {m['limits']['max_temp']}°C, "
                  f"max {m['limits']['max_power_w']} W")
        return 0

    if args.status:
        status_dir = cfg["global"]["status_dir"]
        import json
        for m in cfg["miners"]:
            path = os.path.join(status_dir, f"{m['name']}.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    print(json.dumps(json.load(fh), indent=2, ensure_ascii=False))
            else:
                print(f"{m['name']}: no status yet")
        return 0

    _setup_logging(cfg["global"])
    logger = logging.getLogger("main")

    alert_cfg = cfg["global"].get("alert", {})
    alerter = Alerter(cfg["global"]["status_dir"],
                      webhook_url=alert_cfg.get("webhook_url"),
                      command=alert_cfg.get("command"),
                      repeat_alert_s=alert_cfg.get("repeat_alert_s", 3600))

    tuners = [MinerTuner(m, cfg["global"], alerter) for m in cfg["miners"]]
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
    while not stop.is_set():
        for tuner in tuners:
            if not tuner.is_alive():
                logger.error("%s: tuner thread died, stopping",
                             tuner.cfg["name"])
                stop.set()
        stop.wait(5)

    for tuner in tuners:
        tuner.stop()
    for tuner in tuners:
        tuner.join(timeout=15)
    logger.info("bye")
    return 0


if __name__ == "__main__":
    sys.exit(main())
