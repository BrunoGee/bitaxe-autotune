"""Alerting: log + per-miner status JSON + optional webhook / command.

Every alert is throttled per (miner, event code) so a persistent problem
does not spam the webhook.
"""

import json
import logging
import subprocess
import time
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

# v2.3 webhook severity ranking. The log file and the per-miner status
# always receive every alert; only the webhook delivery is filtered by
# alert.min_level (info / warn / error / critical).
LEVEL_ORDER = {"INFO": 0, "WARN": 1, "WARNING": 1,
               "ALERT": 2, "ERROR": 2, "CRITICAL": 3}

# Emoji per alert code, used for chat webhooks (Discord / Telegram) so an
# alert is readable at a glance on a phone
CODE_EMOJI = {
    "overtemp": "🔥", "vr_overtemp": "🔥", "overpower": "⚡",
    "silent_cores": "⚠️", "silent_cores_persist": "🚨",
    "silent_cores_restart": "🚨", "reject_rate": "📉",
    "curve_divergence": "🗺️",
    "cores_recovered": "✅", "hang": "🧊", "unreachable": "🔌",
    "low_hashrate_restart": "🚨", "low_hashrate_persist": "🚨",
    "silent_domains_restart": "🚨", "silent_domains_persist": "🚨",
    "hashrate_restart_failed": "🚨",
    "input_voltage": "🔌", "sensor_fault": "🌡️", "unstable_floor": "📉",
    "climb_floor": "🛑", "tuner_died": "💀", "overtemp_margin": "🌡️",
    "vr_overtemp_margin": "🌡️", "overpower_margin": "⚡",
    "safe_mode": "🛡️", "safe_mode_failed": "🚨",
    "efficiency_baseline": "📊", "efficiency_accept": "✅",
    "efficiency_ceiling": "⚠️", "efficiency_ceiling_ok": "✅",
    "efficiency_hold": "⏸️", "efficiency_unstable": "📉",
    "efficiency_sensor_fault": "🌡️", "efficiency_apply_failed": "🚨",
    "efficiency_range": "⚠️",
}


class Alerter:
    def __init__(self, status_dir, webhook_url=None, command=None,
                 repeat_alert_s=3600, dry_run=False, min_level="WARN"):
        self.status_dir = status_dir
        self.webhook_url = webhook_url
        self.command = command
        self.repeat_alert_s = repeat_alert_s
        # dry_run (--no-apply): alerts are logged but nothing is sent out,
        # so a rehearsal never spams your webhook with unapplied decisions
        self.dry_run = dry_run
        # v2.3: minimum severity delivered to the webhook. "INFO" restores
        # the pre-2.3 all-or-nothing behaviour. Invalid values fall back
        # to WARN with a log line (config.py already rejects bad values).
        raw = str(min_level or "WARN").strip().upper()
        if raw == "WARNING":
            raw = "WARN"
        if raw not in LEVEL_ORDER:
            logger.warning("unknown alert min_level %r, using WARN",
                           min_level)
            raw = "WARN"
        self.min_level = raw
        self._last_alert = {}  # miner -> {code: monotonic ts}

    def update_status(self, miner_name, payload):
        """Write/refresh the per-miner status JSON (no alert)."""
        import os
        os.makedirs(self.status_dir, exist_ok=True)
        path = f"{self.status_dir}/{miner_name}.json"
        tmp = path + ".tmp"
        try:
            # atomic write so a concurrent `--status` never reads a
            # half-written file
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as err:
            logger.warning("cannot write status for %s: %s", miner_name, err)

    def _webhook_request(self, miner_name, code, message, data, level):
        """Build (url, payload) for the configured webhook.

        The format adapts to the target so you only ever configure ONE
        `webhook_url`:
          - Discord webhook (discord.com/api/webhooks/...): {"content": ...}
          - Telegram bot API (api.telegram.org/bot<token>/sendMessage?chat_id=..):
            {"chat_id": ..., "text": ...}
          - anything else: the generic JSON payload (miner, code, message...)
        Returns (None, None) when the alert cannot be delivered (e.g. a
        Telegram URL without ?chat_id=...).
        """
        url = self.webhook_url
        generic = {
            "miner": miner_name,
            "code": code,
            "level": level,
            "message": message,
            "data": data or {},
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        host = urllib.parse.urlparse(url).netloc.lower()
        if "discord.com" not in host and "discordapp.com" not in host \
                and "api.telegram.org" not in host:
            return url, generic

        emoji = CODE_EMOJI.get(code, "ℹ️" if level == "INFO" else "⚠️")
        text = f"{emoji} {miner_name} — {message} [{code}]"

        if "api.telegram.org" in host:
            parsed = urllib.parse.urlparse(url)
            chat_id = (urllib.parse.parse_qs(parsed.query).get("chat_id")
                       or [None])[0]
            if not chat_id:
                logger.warning("telegram webhook URL has no ?chat_id=...: "
                               "cannot deliver [%s] %s", miner_name, code)
                return None, None
            target = urllib.parse.urlunparse(parsed._replace(query=""))
            return target, {"chat_id": chat_id, "text": text[:4000]}
        # Discord: single "content" field, 2000 character limit
        return url, {"content": text[:1900]}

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
        logger.log(levelno, "[%s]%s %s: %s", miner_name,
                   " [no-apply]" if self.dry_run else "", code, message)
        if self.dry_run:
            return

        if self.webhook_url:
            # v2.3 severity filter: below the configured minimum the alert
            # is still logged and throttled above, but never delivered to
            # the webhook (progress messages stay out of the phone).
            below_min = (LEVEL_ORDER.get(str(level).upper(), 1)
                         < LEVEL_ORDER.get(self.min_level, 1))
            if not below_min:
                try:
                    url, payload = self._webhook_request(miner_name, code,
                                                         message, data,
                                                         level)
                    if url is not None:
                        req = urllib.request.Request(
                            url,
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
