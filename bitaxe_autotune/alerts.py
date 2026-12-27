"""Alerting v2.4.1: log + per-miner status JSON + webhook / command.

v2.4.1 changes:
  - one emoji per message, by LEVEL (INFO ℹ️ / WARN ⚠️ / ERROR ❌ / CRITICAL 🚨),
    plus a per-miner prefix (auto-assigned colored circles, overridable in INI);
  - authoritative level reclassification per code (CODE_LEVEL in the catalogs):
    freeze zones and baselines are INFO, protective backoffs ERROR, etc.;
  - i18n: message catalogs fr/en (`alert_language`), missing code -> English;
  - CODE_HINT: actionable hint appended from WARN up, and shown in --status;
  - fixed message format with `alert_show_code` / `alert_show_hint` switches;
  - welcome message (first successful webhook send, or when the URL changes)
    and startup message (`notify_on_start`, throttled 1/h);
  - webhook health counters (5 consecutive failures = unhealthy, logged ERROR
    and shown in --status);
  - zombie detection: `unreachable` persisting past `zombie_after_s` raises a
    CRITICAL `miner_zombie` alert (physical power-cycle required).

Every alert is still throttled per (miner, event code) so a persistent problem
does not spam the webhook.
"""

import json
import logging
import os
import subprocess
import time
import urllib.parse
import urllib.request

from . import messages_en, messages_fr

logger = logging.getLogger(__name__)

# v2.3 webhook severity ranking. The log file and the per-miner status
# always receive every alert; only the webhook delivery is filtered by
# alert.min_level (info / warn / error / critical).
LEVEL_ORDER = {"INFO": 0, "WARN": 1, "WARNING": 1,
               "ALERT": 2, "ERROR": 2, "CRITICAL": 3}

# Auto-assigned prefixes when `alert_prefix` is not set in the INI: colored
# circles in this order, then the miner name as fallback.
PREFIX_CIRCLES = ["🟠", "🟣", "🔴", "🟡", "🟢", "🔵", "🟤", "⚫", "⚪"]

WEBHOOK_FAIL_STREAK_LIMIT = 5

# Active alerts older than this are pruned from the persisted state, so
# --status never shows entries frozen forever (TTL 2 h).
ACTIVE_ALERT_TTL_S = 7200

_CATALOGS = {"fr": messages_fr, "en": messages_en}


def get_catalog(language):
    """Return the message catalog for `language`, falling back to English."""
    return _CATALOGS.get(str(language or "fr").strip().lower(), messages_en)


def normalize_level(level):
    raw = str(level or "WARN").strip().upper()
    return {"WARNING": "WARN", "ALERT": "ERROR"}.get(raw, raw)


def read_alerts_state(status_dir):
    """Read the persisted alert state without instantiating an Alerter
    (safe for the read-only --status process)."""
    try:
        with open(os.path.join(status_dir, "alerts_state.json"),
                  encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"webhook": {}, "active": {}, "zombies": {}}


def assign_prefixes(miners):
    """Compute the alert prefix of each miner.

    `alert_prefix` from the config wins; otherwise a colored circle is
    auto-assigned in fleet order. Returns (prefixes, duplicates) where
    duplicates is the list of prefixes used by more than one miner.
    """
    prefixes = {}
    circle_idx = 0
    for m in miners:
        name = m["name"] if isinstance(m, dict) else str(m)
        pref = m.get("alert_prefix") if isinstance(m, dict) else None
        if not pref:
            pref = PREFIX_CIRCLES[circle_idx % len(PREFIX_CIRCLES)] + " " + name \
                if circle_idx < len(PREFIX_CIRCLES) else name
            circle_idx += 1
        prefixes[name] = str(pref)
    counts = {}
    for p in prefixes.values():
        counts[p] = counts.get(p, 0) + 1
    duplicates = sorted(p for p, n in counts.items() if n > 1)
    return prefixes, duplicates


class Alerter:
    def __init__(self, status_dir, webhook_url=None, command=None,
                 repeat_alert_s=3600, dry_run=False, min_level="WARN",
                 language="fr", show_code=True, show_hint=True,
                 prefixes=None, zombie_after_s=600):
        self.status_dir = status_dir
        self.webhook_url = webhook_url
        self.command = command
        self.repeat_alert_s = repeat_alert_s
        # dry_run (--no-apply): alerts are logged but nothing is sent out,
        # so a rehearsal never spams your webhook with unapplied decisions
        self.dry_run = dry_run
        raw = normalize_level(min_level)
        if raw not in LEVEL_ORDER:
            logger.warning("unknown alert min_level %r, using WARN", min_level)
            raw = "WARN"
        self.min_level = raw
        self.lang = str(language or "fr").strip().lower()
        if self.lang not in _CATALOGS:
            logger.warning("unknown alert_language %r, using fr", language)
            self.lang = "fr"
        self.catalog = get_catalog(self.lang)
        self.show_code = bool(show_code)
        self.show_hint = bool(show_hint)
        self.prefixes = dict(prefixes or {})
        self.zombie_after_s = float(zombie_after_s or 600)
        self._last_payload = {}      # miner -> last status payload (for the Setup line)
        self._last_alert = {}       # miner -> {code: monotonic ts}
        self._active = {}           # miner -> {code: level}
        self._active_since = {}     # miner -> {code: monotonic ts}
        self._zombies = {}          # miner -> monotonic ts of first unreachable
        self._zombie_alerted = set()
        self._webhook_fail_streak = 0
        self._webhook_success_streak = 0
        self._last_webhook_ok = None   # wall ts of last successful delivery
        self._welcome_state_path = os.path.join(status_dir, ".webhook_welcome.json")
        self._startup_state_path = os.path.join(status_dir, ".startup_last.json")
        self._state_path = os.path.join(status_dir, "alerts_state.json")
        self._state_dirty = True    # persist once at startup, then on change only
        self.welcome_args = None    # (miners, version, alert_cfg) set by main:
                                    # welcome retried on each successful send
        self._persist_state(force=True)

    # ------------------------------------------------------------------ state
    def _persist_state(self, force=False):
        """Write alerts_state.json only when something changed since the last
        write (or when `force` is set, e.g. at shutdown)."""
        if not force and not self._state_dirty:
            return
        self._state_dirty = False
        os.makedirs(self.status_dir, exist_ok=True)
        state = {
            "webhook": {
                "url": self.webhook_url,
                "healthy": self._webhook_fail_streak < WEBHOOK_FAIL_STREAK_LIMIT,
                "fail_streak": self._webhook_fail_streak,
                "last_success_ts": self._last_webhook_ok,
            },
            "active": self._active,
            "zombies": {m: t for m, t in self._zombies.items()},
        }
        tmp = self._state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, self._state_path)
        except OSError as err:
            logger.warning("cannot write alerts state: %s", err)

    def flush_state(self):
        """Public force-write, used at daemon shutdown."""
        self._persist_state(force=True)

    def read_state(self):
        """Read the persisted alert state (used by --status in another process)."""
        return read_alerts_state(self.status_dir)

    def update_status(self, miner_name, payload):
        """Write/refresh the per-miner status JSON (no alert)."""
        os.makedirs(self.status_dir, exist_ok=True)
        path = f"{self.status_dir}/{miner_name}.json"
        tmp = path + ".tmp"
        self._last_payload[miner_name] = payload
        try:
            # atomic write so a concurrent `--status` never reads a
            # half-written file
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError as err:
            logger.warning("cannot write status for %s: %s", miner_name, err)

    # ------------------------------------------------------------- formatting
    def _prefix(self, miner_name):
        return self.prefixes.get(miner_name, miner_name)

    def _setup_line(self, miner_name):
        """Spec v2.4.1 line 2: live card state at alert time (applied pair,
        1-min hashrate, ASIC/VR temps, power, input rail, rejected shares),
        from the last status payload. Missing values render as '?'."""
        payload = self._last_payload.get(miner_name) or {}
        target = payload.get("target") or {}
        measured = payload.get("measured") or {}
        def num(v, digits=1):
            return (f"{v:.{digits}f}"
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                    else "?")
        values = {
            "freq": num(target.get("frequency_mhz"), 0),
            "volt": num(target.get("core_voltage_mv", target.get("coreVoltage")), 0),
            "ghs": num(measured.get("hashrate_ghs"), 0),
            "asic": num(measured.get("chip_temp_c"), 0),
            "vr": num(measured.get("vr_temp_c"), 0),
            "power": num(measured.get("power_w")),
            "vin": num(measured.get("input_v"), 2),
            "rej": num(measured.get("rejected_shares"), 0),
        }
        if all(v == "?" for v in values.values()):
            return ""
        return self.catalog.UI.get(
            "alert_setup",
            "⚙️ Setup: {freq} MHz / {volt} mV | {ghs} GH/s | ASIC {asic} °C | VR {vr} °C | {power} W | rail {vin} V | {rej} rejected",
        ).format(**values)

    def _hint(self, code):
        entry = self.catalog.CODES.get(code) or messages_en.CODES.get(code) or {}
        return entry.get("hint", "")

    def effective_level(self, code, level):
        """v2.4.1 reclassification: known codes get their catalog level."""
        cat_level = getattr(self.catalog, "CODE_LEVEL", {}).get(code)
        if cat_level is None:
            cat_level = messages_en.CODE_LEVEL.get(code)
        if cat_level:
            return cat_level
        return normalize_level(level)

    def format_text(self, miner_name, code, message, level):
        """Fixed v2.4.1 format: `{emoji} {prefix} — {message} [{code}]`
        plus `→ {hint}` from WARN up. The level is reclassified through
        CODE_LEVEL here too, so direct callers get the same emoji as the
        alert pipeline."""
        lvl = self.effective_level(code, level)
        emoji = self.catalog.LEVEL_EMOJI.get(lvl, "⚠️")
        text = f"{emoji} {self._prefix(miner_name)} — {message}"
        if self.show_code:
            text += f" [{code}]"
        setup = self._setup_line(miner_name)
        if setup:
            text += "\n" + setup
        if self.show_hint and LEVEL_ORDER.get(lvl, 1) >= LEVEL_ORDER["WARN"]:
            hint = self._hint(code)
            if hint:
                text += f"\n💡 {hint}"
        return text

    # --------------------------------------------------------------- webhook
    def _webhook_request(self, miner_name, code, message, text, level, data):
        """Build (url, payload) for the configured webhook.

        The format adapts to the target so you only ever configure ONE
        `webhook_url`:
          - Discord webhook (discord.com/api/webhooks/...): {"content": text}
          - Telegram bot API (api.telegram.org/bot<token>/sendMessage?chat_id=..):
            {"chat_id": ..., "text": text}
          - anything else: the generic JSON payload, with both the raw
            `message` (machine-readable) and the formatted `text`.
        Returns (None, None) when the alert cannot be delivered (e.g. a
        Telegram URL without ?chat_id=...).
        """
        url = self.webhook_url
        generic = {
            "miner": miner_name,
            "prefix": self._prefix(miner_name),
            "code": code,
            "level": normalize_level(level),
            "message": message,
            "text": text,
            "data": data or {},
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        host = urllib.parse.urlparse(url).netloc.lower()
        if "discord.com" not in host and "discordapp.com" not in host \
                and "api.telegram.org" not in host:
            return url, generic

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

    def _deliver(self, miner_name, code, text, level, data, raw_message=None):
        """POST the webhook; track health; returns True on success."""
        url, payload = self._webhook_request(miner_name, code,
                                             raw_message if raw_message is not None else text,
                                             text, level, data)
        if url is None:
            return False
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)
        return True

    def _note_webhook_result(self, ok):
        if ok:
            self._webhook_fail_streak = 0
            self._webhook_success_streak += 1
            self._last_webhook_ok = time.time()
        else:
            self._webhook_fail_streak += 1
            if self._webhook_fail_streak == WEBHOOK_FAIL_STREAK_LIMIT:
                logger.error("webhook unhealthy: %d consecutive failures "
                             "(url=%s)", self._webhook_fail_streak,
                             self.webhook_url)
        self._state_dirty = True
        self._persist_state()

    # -------------------------------------------------------- special messages
    def _send_text(self, text, code, level="INFO", miner_name="bitaxe-autotune",
                   force=True):
        """Send a raw text message (welcome / startup), bypassing min_level."""
        if self.dry_run or not self.webhook_url:
            return False
        try:
            ok = self._deliver(miner_name, code, text, level, None)
        except OSError as err:
            logger.warning("webhook failed: %s", err)
            ok = False
        self._note_webhook_result(ok)
        return ok

    def build_welcome(self, miners, version, alert_cfg):
        """Welcome message: miners + prefixes, format example, settings help."""
        ui = self.catalog.UI
        en = messages_en.UI
        lines = [ui["welcome_title"].format(version=version), ui["welcome_once"], ""]
        lines.append(ui["welcome_miners"])
        for m in miners:
            name = m["name"] if isinstance(m, dict) else str(m)
            ip = m.get("ip", "") if isinstance(m, dict) else ""
            lines.append(f"{self._prefix(name)} {name} — {ip}")
        lines += ["", ui["welcome_example"],
                  "⚠️ 🟠 bitaxe-Old — non conforme persistante : médiane 1723,7 GH/s "
                  "= 95,5 % de l'attendu (requis ≥ 98 %) [performance_non_conform]",
                  "→ Hashrate stable mais sous la référence.", ""]
        lines.append(ui["welcome_settings"])
        on_off = lambda b: ui["on"] if b else ui["off"]  # noqa: E731
        lines.append("• " + ui["setting_language"].format(value=self.lang))
        lines.append("• " + ui["setting_min_level"].format(value=self.min_level.lower()))
        lines.append("• " + ui["setting_show_code"].format(on_off=on_off(self.show_code)))
        lines.append("• " + ui["setting_show_hint"].format(on_off=on_off(self.show_hint)))
        lines.append("• " + ui["setting_notify_on_start"].format(
            on_off=ui["enabled"] if alert_cfg.get("notify_on_start", True) else ui["disabled"]))
        for m in miners:
            if isinstance(m, dict):
                lines.append("• " + ui["setting_prefix"].format(
                    miner=m["name"], prefix=self._prefix(m["name"])))
        lines.append("• " + ui["setting_repeat"].format(value=alert_cfg.get("repeat_alert_s", 3600)))
        lines.append("• " + ui["setting_zombie"].format(value=int(self.zombie_after_s)))
        return "\n".join(lines)

    def maybe_send_welcome(self, miners, version, alert_cfg):
        """Send the welcome message once per webhook_url (first success)."""
        if self.dry_run or not self.webhook_url:
            return
        try:
            with open(self._welcome_state_path, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = {}
        if state.get("url") == self.webhook_url and state.get("sent"):
            return
        text = self.build_welcome(miners, version, alert_cfg)
        if self._send_text(text, "welcome", "INFO"):
            try:
                os.makedirs(self.status_dir, exist_ok=True)
                with open(self._welcome_state_path, "w", encoding="utf-8") as fh:
                    json.dump({"url": self.webhook_url, "sent": True,
                               "ts": time.time()}, fh)
            except OSError as err:
                logger.warning("cannot write welcome state: %s", err)

    def send_startup(self, miners, version, alert_cfg, duplicates=(), force=False):
        """Startup message, throttled 1/h. `miners` entries may carry
        freq/volt/mode for the per-miner line."""
        if not alert_cfg.get("notify_on_start", True):
            return False
        now = time.time()
        if not force:
            try:
                with open(self._startup_state_path, encoding="utf-8") as fh:
                    last = json.load(fh).get("ts", 0)
                if now - last < 3600:
                    return False
            except (OSError, ValueError):
                pass
        ui = self.catalog.UI
        lines = [f"{self.catalog.LEVEL_EMOJI['INFO']} "
                 + ui["startup_line"].format(version=version, count=len(miners))]
        for m in miners:
            if isinstance(m, dict):
                lines.append(ui["startup_miner"].format(
                    prefix=self._prefix(m["name"]), name=m["name"],
                    freq=m.get("freq", "?"), volt=m.get("volt", "?"),
                    mode=m.get("mode", "?")))
            else:
                lines.append(f"{self._prefix(str(m))} {m}")
        for dup in duplicates:
            hint = self._hint("prefix_duplicate")
            lines.append(f"{self.catalog.LEVEL_EMOJI['WARN']} {dup} [prefix_duplicate]")
            if hint:
                lines.append(f"→ {hint}")
        ok = self._send_text("\n".join(lines), "daemon_started", "INFO")
        if ok:
            try:
                os.makedirs(self.status_dir, exist_ok=True)
                with open(self._startup_state_path, "w", encoding="utf-8") as fh:
                    json.dump({"ts": now}, fh)
            except OSError:
                pass
        return ok

    # ------------------------------------------------------------- zombie
    def check_zombies(self, now=None):
        """Raise miner_zombie (CRITICAL) for miners unreachable past the
        threshold. Call regularly from the main loop."""
        now = now if now is not None else time.monotonic()
        changed = False
        for miner, since in list(self._zombies.items()):
            if miner in self._zombie_alerted:
                continue
            if now - since >= self.zombie_after_s:
                self._zombie_alerted.add(miner)
                self.alert(miner, "miner_zombie",
                           f"unreachable for {int(now - since)} s",
                           level="CRITICAL", bypass_level=True)
                changed = True
        # active alerts expire: --status must not show stale entries forever
        for miner, codes in list(self._active.items()):
            for code in list(codes):
                since = self._active_since.get(miner, {}).get(code)
                if since is not None and now - since > ACTIVE_ALERT_TTL_S:
                    codes.pop(code, None)
                    self._active_since.get(miner, {}).pop(code, None)
                    changed = True
        if changed:
            self._state_dirty = True
        self._persist_state()

    # ---------------------------------------------------------------- alert
    def alert(self, miner_name, code, message, data=None, level="ALERT",
              bypass_level=False):
        """Emit an alert, throttled per (miner, code)."""
        now = time.monotonic()
        last = self._last_alert.get(miner_name, {}).get(code)
        if last is not None and now - last < self.repeat_alert_s:
            return
        self._last_alert.setdefault(miner_name, {})[code] = now

        lvl = self.effective_level(code, level) if not bypass_level \
            else normalize_level(level)
        # zombie bookkeeping: any alert other than "unreachable" clears it,
        # EXCEPT miner_zombie itself, which must not clear its own tracking
        if code == "unreachable":
            self._zombies.setdefault(miner_name, now)
        elif code != "miner_zombie":
            self._zombies.pop(miner_name, None)
            self._zombie_alerted.discard(miner_name)
        self._active.setdefault(miner_name, {})[code] = lvl
        self._active_since.setdefault(miner_name, {})[code] = now
        if code in ("cores_recovered", "reachable"):
            self._active.get(miner_name, {}).pop(code, None)
            self._active_since.get(miner_name, {}).pop(code, None)
        self._state_dirty = True
        self._persist_state()

        levelno = {"INFO": logging.INFO, "WARN": logging.WARNING,
                   "ERROR": logging.ERROR,
                   "CRITICAL": logging.CRITICAL}.get(lvl, logging.WARNING)
        logger.log(levelno, "[%s]%s %s (%s): %s", miner_name,
                   " [no-apply]" if self.dry_run else "", code, lvl, message)
        if self.dry_run:
            return

        if self.webhook_url:
            below_min = (LEVEL_ORDER.get(lvl, 1)
                         < LEVEL_ORDER.get(self.min_level, 1))
            if not below_min:
                text = self.format_text(miner_name, code, message, lvl)
                try:
                    ok = self._deliver(miner_name, code, text, lvl, data,
                                       raw_message=message)
                except OSError as err:
                    logger.warning("webhook failed: %s", err)
                    ok = False
                self._note_webhook_result(ok)
                if ok and self.welcome_args:
                    # the webhook was down at startup: retry the welcome
                    # message now that a delivery succeeded
                    self.maybe_send_welcome(*self.welcome_args)
        if self.command:
            try:
                subprocess.run(self.command, shell=True, timeout=30,
                               check=False)
            except (OSError, subprocess.SubprocessError) as err:
                logger.warning("alert command failed: %s", err)
