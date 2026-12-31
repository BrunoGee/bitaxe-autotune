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

v2.4.2 changes:
  - localized alert BODIES: the catalog title becomes the message body
    (placeholders from the alert data + regex extraction of the inline
    message), English inline fallback when a code or a placeholder is
    missing, so alerts read 100% French without touching the frozen tuner;
  - message order fixed: (1) body, (2) 💡 hint, (3) ⚙️ Setup line last;
  - the pair is prefixed to the body only during a probe (window pair
    different from the applied pair shown in Setup): no duplication;
  - notify_once(): one-time notices ("tuner updated", "ESP-Miner updated")
    that bypass alert_min_level, persisted per value.
"""

import hashlib
import http.client
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from . import messages_en, messages_fr
from .config import ensure_public_status_dir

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


def _mask_webhook_url(url):
    """v2.4.2: mask webhook secrets before any log line.

    The Telegram URL embeds the bot token in the path and the chat id in
    the query; Discord/ntfy embed an opaque token in the path. The journal
    is readable more widely than the config file, so no log line may ever
    carry the raw URL: mask the token-bearing path segments and the
    chat_id value, keep scheme + host for diagnostics.
    """
    s = str(url or "")
    # v2.4.6 (audit 31/12, B-02) : assainir les caractères de contrôle
    # injectés (saut de ligne, retour chariot, etc.) qui permettraient de
    # forger des lignes de journal ; remplacés par une espace pour garder
    # la séparation des jetons.
    s = re.sub(r"[\x00-\x1f\x7f]", " ", s)
    s = re.sub(r"bot[^/?&\s]*", "bot***", s)            # Telegram bot<token>
    s = re.sub(r"(?<=/)[^/?&\s.]{16,}", "***", s)      # opaque tokens (Discord, ntfy); hosts keep their dots
    s = re.sub(r"([?&]chat_id=)[^&\s]*", r"\1***", s)   # chat id
    # v2.4.4 (review R3-2): any query parameter can carry a credential
    # (?auth=, ?token=, ?key=...), not only Telegram's chat_id. The whole
    # query string is masked so no log line can leak it.
    q = s.find("?")
    if q != -1:
        s = s[:q] + "?***"
    return s


def _webhook_fingerprint(url):
    """v2.4.2: stable non-reversible id of a webhook URL (sha256, 16 hex).

    A Telegram URL embeds the bot token and the chat id; state files on
    disk must never carry the raw URL. The fingerprint is enough to detect
    "the webhook changed" (welcome re-send) without storing the secret.
    """
    return hashlib.sha256(str(url or "").encode("utf-8")).hexdigest()[:16]


def _dump_json_atomic(path, payload, mode):
    """Atomically write JSON with an explicit mode and a per-thread tmp."""
    tmp = f"{path}.tmp.{threading.get_ident()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
        os.chmod(tmp, mode)   # O_CREAT mode is umask-masked; force it
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)      # no-op after a successful replace
        except OSError:
            pass


def _dump_json_private(path, payload):
    """Write an owner-only (0600) private state file atomically."""
    _dump_json_atomic(path, payload, 0o600)


def _dump_json_public(path, payload):
    """Write a sanitized public (0644) status copy atomically."""
    _dump_json_atomic(path, payload, 0o644)


_PUBLIC_STATUS_SCALARS = ("miner", "mode", "ts", "state")
_PUBLIC_STATUS_GROUPS = {
    "target": ("frequency_mhz", "core_voltage_mv", "coreVoltage"),
    "measured": ("hashrate_ghs", "chip_temp_c", "vr_temp_c", "power_w"),
    "autonomy": ("enabled", "state", "reason", "recovery_remaining_s"),
    "performance": ("hold", "hold_reason"),
}


def _public_status_copy(payload):
    """Whitelist only the fields consumed by the simple status renderer."""
    if not isinstance(payload, dict):
        return {}
    public = {key: payload[key] for key in _PUBLIC_STATUS_SCALARS
              if key in payload}
    for group, keys in _PUBLIC_STATUS_GROUPS.items():
        values = payload.get(group)
        if isinstance(values, dict):
            public[group] = {key: values[key] for key in keys
                             if key in values}
    return public


def _public_alerts_state_copy(state):
    """Remove webhook fingerprints and unknown keys from public alert state."""
    public = {"webhook": {}, "active": {}, "zombies": {}}
    webhook = state.get("webhook") or {}
    public["webhook"] = {
        key: webhook[key]
        for key in ("healthy", "fail_streak", "last_success_ts")
        if key in webhook
    }
    active = state.get("active") or {}
    for miner, codes in active.items():
        if not isinstance(codes, dict):
            continue
        known = {code: level for code, level in codes.items()
                 if code in messages_en.CODES
                 and normalize_level(level) in LEVEL_ORDER}
        if known:
            public["active"][miner] = known
    return public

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
                 prefixes=None, zombie_after_s=600, public_status=False):
        self.status_dir = status_dir
        self.public_status_dir = None
        if public_status:
            try:
                self.public_status_dir = ensure_public_status_dir(status_dir)
            except OSError as err:
                logger.warning("cannot prepare public status directory: %s", err)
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
        self._webhook_warned = False   # bad-scheme URL already reported (once)
        self._last_webhook_ok = None   # wall ts of last successful delivery
        self._welcome_state_path = os.path.join(status_dir, ".webhook_welcome.json")
        self._startup_state_path = os.path.join(status_dir, ".startup_last.json")
        self._state_path = os.path.join(status_dir, "alerts_state.json")
        # v2.4.2 hotfix: alerts_state.json and .notify_once.json are shared
        # by every tuner thread; a lock + per-thread tmp file prevent two
        # simultaneous writes from consuming each other's tmp file (the
        # second os.replace then failed with ENOENT and its update was
        # lost; seen in production when both miners alert in the same
        # second).
        self._state_lock = threading.Lock()
        self._state_dirty = True    # persist once at startup, then on change only
        self.welcome_args = None    # (miners, version, alert_cfg) set by main:
                                    # welcome retried on each successful send
        self._persist_state(force=True)

    # ------------------------------------------------------------------ state
    def _publish_public(self, filename, payload):
        """Best-effort public copy; private state remains authoritative."""
        if self.public_status_dir is None:
            return
        path = os.path.join(self.public_status_dir, filename)
        try:
            _dump_json_public(path, payload)
        except OSError as err:
            logger.warning("cannot write public status %s: %s", filename, err)

    def _persist_state(self, force=False):
        """Write alerts_state.json only when something changed since the last
        write (or when `force` is set, e.g. at shutdown)."""
        if not force and not self._state_dirty:
            return
        self._state_dirty = False
        with self._state_lock:
            os.makedirs(self.status_dir, exist_ok=True)
            # v2.4.4 (review R2-1): serialize a private SNAPSHOT, never the
            # live dicts. alert() and check_zombies() mutate _active and
            # _zombies without holding this lock; json.dump(indent=2) uses
            # the pure-Python encoder which can interleave with those
            # mutations and raise "dictionary changed size during
            # iteration", killing the caller's thread. dict(d) is a single
            # atomic C-level copy, so the snapshot is race-free.
            active = dict(self._active)
            state = {
                "webhook": {
                    # v2.4.2: fingerprint, never the raw URL (the URL embeds
                    # the bot token + chat id; the file used to carry it in
                    # plain text). Nothing reads the URL back: --status only
                    # shows the health fields.
                    "url_fp": _webhook_fingerprint(self.webhook_url),
                    "healthy": self._webhook_fail_streak < WEBHOOK_FAIL_STREAK_LIMIT,
                    "fail_streak": self._webhook_fail_streak,
                    "last_success_ts": self._last_webhook_ok,
                },
                "active": {m: dict(c) for m, c in active.items()},
                "zombies": {m: t for m, t in self._zombies.items()},
            }
            # v2.4.2 hotfix: unique tmp per thread (the lock already
            # serializes, this is defense in depth against any future
            # caller outside the lock). v2.4.2: written 0600 (private).
            try:
                _dump_json_private(self._state_path, state)
            except OSError as err:
                logger.warning("cannot write alerts state: %s", err)
            self._publish_public(
                "alerts_state.json", _public_alerts_state_copy(state))

    def flush_state(self):
        """Public force-write, used at daemon shutdown."""
        self._persist_state(force=True)

    def read_state(self):
        """Read the persisted alert state (used by --status in another process)."""
        return read_alerts_state(self.status_dir)

    def update_status(self, miner_name, payload):
        """Write/refresh the per-miner status JSON (no alert).

        v2.4.4 (review R2-6/R3-4): the write goes through
        _dump_json_private (per-thread tmp file, mode 0600): two miners
        with colliding names used to corrupt each other's file through a
        shared "path + '.tmp'", and the status could be world-readable.
        """
        os.makedirs(self.status_dir, exist_ok=True)
        path = f"{self.status_dir}/{miner_name}.json"
        self._last_payload[miner_name] = payload
        try:
            _dump_json_private(path, payload)
        except OSError as err:
            logger.warning("cannot write status for %s: %s", miner_name, err)
        self._publish_public(
            f"{miner_name}.json", _public_status_copy(payload))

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

    def _local_body(self, code, message, data):
        """v2.4.2: localized alert body from the message catalog.

        The catalog entry "title" is the body; its {placeholders} are filled
        from (a) the alert `data` dict (flat str/int/float values), then
        (b) named groups of the "extract" regexes run on the inline message.
        "variants" ([{title, extract}, ...]) are tried before the main
        title; "optional" placeholders default to "". If a required
        placeholder is still missing, fall back to the inline message:
        never a broken raw value.
        """
        entry = self.catalog.CODES.get(code) or messages_en.CODES.get(code) or {}
        variants = list(entry.get("variants") or [])
        if entry.get("title"):
            variants.append({"title": entry["title"],
                             "extract": entry.get("extract"),
                             "optional": entry.get("optional")})
        base = {}
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, (str, int, float)) \
                        and not isinstance(value, bool):
                    base[key] = value
        for variant in variants:
            values = dict(base)
            matched = False
            for pattern in variant.get("extract") or []:
                found = re.search(pattern, message)
                if found:
                    values.update({k: g for k, g in found.groupdict().items()
                                   if g is not None})
                    matched = True
                    break
            if not matched and variant.get("extract"):
                continue  # this variant does not apply to this message
            for name in variant.get("optional") or []:
                values.setdefault(name, "")
            try:
                return str(variant["title"]).format(**values)
            except (KeyError, IndexError, ValueError):
                continue
        return message

    def _probe_prefix(self, miner_name, data):
        """v2.4.2: during a probe, the window pair differs from the applied
        pair: prefix the body with it so the reader knows which pair the
        verdict is about. Outside a probe the pair stays out of the body
        (the Setup line already shows the applied pair: no duplication)."""
        if not isinstance(data, dict):
            return ""
        wf = data.get("window_frequency_mhz")
        wv = data.get("window_core_voltage_mv")
        if not isinstance(wf, (int, float)) or not isinstance(wv, (int, float)):
            return ""
        payload = self._last_payload.get(miner_name) or {}
        target = payload.get("target") or {}
        tf = target.get("frequency_mhz")
        tv = target.get("core_voltage_mv", target.get("coreVoltage"))
        if not isinstance(tf, (int, float)) or not isinstance(tv, (int, float)):
            return ""
        if (abs(float(wf) - float(tf)) <= 0.5
                and abs(float(wv) - float(tv)) <= 0.5):
            return ""
        return self.catalog.UI.get(
            "probe_prefix", "sonde {freq} MHz / {volt} mV : ",
        ).format(freq=f"{float(wf):.0f}", volt=f"{float(wv):.0f}")

    def effective_level(self, code, level):
        """v2.4.1 reclassification: known codes get their catalog level."""
        cat_level = getattr(self.catalog, "CODE_LEVEL", {}).get(code)
        if cat_level is None:
            cat_level = messages_en.CODE_LEVEL.get(code)
        if cat_level:
            return cat_level
        return normalize_level(level)

    def format_text(self, miner_name, code, message, level, data=None):
        """v2.4.2 format: `{emoji} {prefix} — {corps}` then, on their own
        lines and in this order: (1) the localized body (catalog title,
        inline fallback), (2) the 💡 hint from WARN up, (3) the ⚙️ Setup
        line LAST. The level is reclassified through CODE_LEVEL here too,
        so direct callers get the same emoji as the alert pipeline."""
        lvl = self.effective_level(code, level)
        emoji = self.catalog.LEVEL_EMOJI.get(lvl, "⚠️")
        body = self._local_body(code, message, data)
        prefix = self._probe_prefix(miner_name, data)
        if prefix:
            body = prefix + body
        text = f"{emoji} {self._prefix(miner_name)} — {body}"
        if self.show_code:
            text += f" [{code}]"
        if self.show_hint and LEVEL_ORDER.get(lvl, 1) >= LEVEL_ORDER["WARN"]:
            hint = self._hint(code)
            if hint:
                text += f"\n💡 {hint}"
        setup = self._setup_line(miner_name)
        if setup:
            text += "\n" + setup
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
        # Issue #3 (alertes #2-#6), complété en v2.4.6 (audit 31/12) :
        # comparer le hostname analysé (sans userinfo ni port), jamais
        # netloc ni une sous-chaîne. Telegram : hôte exact. Discord : hôte
        # exact ou sous-domaine explicitement autorisé (*.discord.com).
        # Suffixes trompeurs (api.telegram.org.evil.example) et informations
        # utilisateur (api.telegram.org@evil.example) => cas générique.
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        is_telegram = host == "api.telegram.org"
        is_discord = (host in ("discord.com", "discordapp.com")
                      or host.endswith(".discord.com"))
        if not is_telegram and not is_discord:
            return url, generic

        if is_telegram:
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
                             _mask_webhook_url(self.webhook_url))
        self._state_dirty = True
        self._persist_state()

    def _webhook_unusable(self):
        """True when `webhook_url` cannot be delivered (bad or missing scheme).

        v2.4.2 review: a scheme-less URL (very common paste error, e.g.
        "api.telegram.org/bot...") makes urllib raise ValueError, which used
        to escape alert() and kill the tuner thread (then the daemon, since
        the tuner_died alert itself re-raised). Warn once, skip delivery,
        never raise: a typo must never stop the tuning.
        """
        url = str(self.webhook_url or "").strip()
        if url.lower().startswith(("http://", "https://")):
            return False
        if not self._webhook_warned:
            self._webhook_warned = True
            logger.error("webhook URL invalid (must start with http:// or "
                         "https://): %r; deliveries skipped",
                         _mask_webhook_url(url))
        return True

    # -------------------------------------------------------- special messages
    def _send_text(self, text, code, level="INFO", miner_name="bitaxe-autotune",
                   force=True):
        """Send a raw text message (welcome / startup), bypassing min_level."""
        if self.dry_run or not self.webhook_url or self._webhook_unusable():
            return False
        try:
            ok = self._deliver(miner_name, code, text, level, None)
        except (http.client.HTTPException, OSError, ValueError) as err:
            # v2.4.6 (audit 31/12, B-02) : type d'erreur + URL masquée,
            # jamais le message d'exception (cf. alert()).
            logger.warning("webhook failed (%s): %s", type(err).__name__,
                           _mask_webhook_url(self.webhook_url))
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
                  "⚠️ 🟠 bitaxe-Old — non conforme : médiane 1723,7 GH/s = 95,5 % "
                  "de l'attendu 1836,0 GH/s (requis ≥ 98 %) [performance_non_conform]",
                  "💡 Hashrate stable mais sous la référence. Aucune action si "
                  "stable ; consulter --status et l'historique 15 s si ça "
                  "s'aggrave.",
                  "⚙️ Setup : 875 MHz / 1200 mV | 1723 GH/s | ASIC 57 °C | VR "
                  "61 °C | 27,4 W | rail 5,12 V | 12 rejet(s)", ""]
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
        fp = _webhook_fingerprint(self.webhook_url)
        try:
            with open(self._welcome_state_path, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = {}
        # v2.4.2: legacy files stored the raw URL (bot token + chat id in
        # plain text). Scrub them to the fingerprint form immediately, even
        # when the webhook is down and no rewrite would happen otherwise.
        if "url" in state:
            try:
                _dump_json_private(self._welcome_state_path, {
                    "url_fp": _webhook_fingerprint(state.get("url")),
                    "sent": bool(state.get("sent")),
                    "ts": state.get("ts"),
                })
                state = {"url_fp": _webhook_fingerprint(state.get("url")),
                         "sent": bool(state.get("sent")),
                         "ts": state.get("ts")}
            except OSError as err:
                logger.warning("cannot scrub welcome state: %s", err)
        if state.get("url_fp") == fp and state.get("sent"):
            return
        text = self.build_welcome(miners, version, alert_cfg)
        if self._send_text(text, "welcome", "INFO"):
            try:
                os.makedirs(self.status_dir, exist_ok=True)
                # v2.4.2: fingerprint + 0600, never the raw URL.
                _dump_json_private(self._welcome_state_path, {
                    "url_fp": fp, "sent": True, "ts": time.time()})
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
                    ip=m.get("ip", "?"),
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
                # v2.4.2: state files are written owner-only (0600).
                _dump_json_private(self._startup_state_path, {"ts": now})
            except OSError:
                pass
        return ok

    # ------------------------------------------------------ one-time notices
    _NOTIFY_ONCE_PATH = ".notify_once.json"

    def _read_once_state(self):
        path = os.path.join(self.status_dir, self._NOTIFY_ONCE_PATH)
        try:
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def _write_once_state(self, state):
        path = os.path.join(self.status_dir, self._NOTIFY_ONCE_PATH)
        # v2.4.2: state files are written owner-only (0600), like every
        # other persisted state of the daemon.
        _dump_json_private(path, state)

    def get_once(self, key):
        """Last recorded value for `key` (None when never recorded)."""
        return self._read_once_state().get(key)

    def record_once(self, key, value):
        """Record `key` = `value` without sending anything (first sight).

        v2.4.2 review: no persistent side effect in --no-apply mode, like
        every other rehearsal path. Otherwise a rehearsal could swallow a
        one-time notice (e.g. a firmware change seen during the rehearsal).
        """
        if self.dry_run:
            return
        try:
            os.makedirs(self.status_dir, exist_ok=True)
            with self._state_lock:
                # v2.4.2 hotfix: read-modify-write under the lock; two
                # threads recording different keys at the same instant
                # used to lose one of them (last write won).
                state = self._read_once_state()
                state[key] = value
                self._write_once_state(state)
        except OSError as err:
            logger.warning("cannot write notify-once state: %s", err)

    def notify_once(self, miner_name, key, value, code, inline_message):
        """Send a one-time notice, once per `key` = `value` (v2.4.2).

        Used by the "tuner updated" and "ESP-Miner updated" notices: they
        are INFO-level but must reach the phone even with
        alert_min_level = warn, so they bypass min_level like the startup
        message. The body is localized through the normal catalog (title
        "tuner mis à jour : {old} → {new}"). The state is persisted only
        on success: a webhook down at startup means the notice is retried
        at the next opportunity, never lost nor spammed.
        """
        if self.dry_run or not self.webhook_url:
            return False
        if self.get_once(key) == value:
            return False
        text = self.format_text(miner_name, code, inline_message, "INFO")
        if self._send_text(text, code, "INFO",
                           miner_name=miner_name, force=True):
            self.record_once(key, value)
            return True
        return False

    # ------------------------------------------------------------- zombie
    def note_reachable(self, miner_name):
        """v2.4.4 (review R2-9): re-arm the zombie tracking of a miner.

        The tuner calls this when the API answers again. Without it,
        _zombie_alerted kept the miner forever after one miner_zombie
        alert (no "reachable" alert exists to clear it), so a second
        outage in the same run could never raise miner_zombie again.
        """
        if miner_name in self._zombies or miner_name in self._zombie_alerted:
            logger.info("%s: reachable again: zombie tracking re-armed",
                        miner_name)
            self._zombies.pop(miner_name, None)
            self._zombie_alerted.discard(miner_name)
            self._state_dirty = True
            self._persist_state()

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
        # Issue #2 finding 9: start zombie tracking before the alert
        # throttle. A second outage must be timed even when its unreachable
        # notification is suppressed. Only note_reachable() may clear this
        # tracking; unrelated alerts must not erase an ongoing outage.
        zombie_started = False
        if code == "unreachable" and miner_name not in self._zombies:
            self._zombies[miner_name] = now
            zombie_started = True
            self._state_dirty = True
        last = self._last_alert.get(miner_name, {}).get(code)
        if last is not None and now - last < self.repeat_alert_s:
            if zombie_started:
                self._persist_state()
            return
        self._last_alert.setdefault(miner_name, {})[code] = now

        lvl = self.effective_level(code, level) if not bypass_level \
            else normalize_level(level)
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

        if self.webhook_url and not self._webhook_unusable():
            below_min = (LEVEL_ORDER.get(lvl, 1)
                         < LEVEL_ORDER.get(self.min_level, 1))
            if not below_min:
                text = self.format_text(miner_name, code, message, lvl,
                                        data=data)
                try:
                    ok = self._deliver(miner_name, code, text, lvl, data,
                                       raw_message=message)
                except (http.client.HTTPException, OSError,
                        ValueError) as err:
                    # v2.4.6 (audit 31/12, B-02) : ne jamais journaliser le
                    # message d'exception (il peut contenir l'URL webhook
                    # secrète sous toute forme, y compris hors forme URL) ;
                    # on journalise le type d'erreur et l'URL masquée,
                    # comme prescrit par l'arbitrage du 31/12.
                    logger.warning("webhook failed (%s): %s",
                                   type(err).__name__,
                                   _mask_webhook_url(self.webhook_url))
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
                logger.warning("alert command failed: %s",
                               _mask_webhook_url(err))
