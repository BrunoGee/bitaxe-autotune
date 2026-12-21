"""Alerting: log + per-miner status JSON + optional webhook / command.

Every alert is throttled per (miner, event code) so a persistent problem
does not spam the webhook.
"""

import json
import logging
import subprocess
import time
import urllib.request

logger = logging.getLogger(__name__)


class Alerter:
    def __init__(self, status_dir, webhook_url=None, command=None,
                 repeat_alert_s=3600):
        self.status_dir = status_dir
        self.webhook_url = webhook_url
        self.command = command
        self.repeat_alert_s = repeat_alert_s
        self._last_alert = {}  # miner -> {code: monotonic ts}

    def update_status(self, miner_name, payload):
        """Write/refresh the per-miner status JSON (no alert)."""
        import os
        os.makedirs(self.status_dir, exist_ok=True)
        path = f"{self.status_dir}/{miner_name}.json"
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
        except OSError as err:
            logger.warning("cannot write status for %s: %s", miner_name, err)

    def alert(self, miner_name, code, message, data=None, level="ALERT"):
        """Emit an alert, throttled per (miner, code)."""
        now = time.monotonic()
        last = self._last_alert.get(miner_name, {}).get(code)
        if last is not None and now - last < self.repeat_alert_s:
            return
        self._last_alert.setdefault(miner_name, {})[code] = now

        levelno = {"INFO": logging.INFO,
                   "WARN": logging.WARNING, "WARNING": logging.WARNING,
                   "ALERT": logging.ERROR, "ERROR": logging.ERROR,
                   "CRITICAL": logging.CRITICAL}.get(str(level).upper(),
                                                     logging.WARNING)
        logger.log(levelno, "[%s] %s: %s", miner_name, code, message)

        payload = {
            "miner": miner_name,
            "code": code,
            "level": level,
            "message": message,
            "data": data or {},
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        if self.webhook_url:
            try:
                req = urllib.request.Request(
                    self.webhook_url,
                    data=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10)
            except OSError as err:
                logger.warning("webhook failed: %s", err)
        if self.command:
            try:
                subprocess.run(self.command, shell=True, timeout=30,
                               check=False)
            except (OSError, subprocess.SubprocessError) as err:
                logger.warning("alert command failed: %s", err)
