# Release notes v2.4.1

<!-- Version française : voir le résumé en bas / README.fr.md -->

Alerting overhaul (all decisions tracked in the project notes, 2026-12-27).

## Alerts

- **One emoji per message, by level**: ℹ️ INFO / ⚠️ WARN / ❌ ERROR / 🚨 CRITICAL
  (replaces the per-code emoji map).
- **Level reclassification per code** (`CODE_LEVEL` in the catalogs): zone
  freezes (`vr_freeze_zone`, `asic_freeze_zone`), baselines and accepted probes
  are now INFO; protective backoffs, prolonged unreachable and bad sensors are
  ERROR; hard limits, hashrate collapse and zombie are CRITICAL.
- **Per-miner prefix** (`alert_prefix` in `[miner.<name>]`): colored circles
  auto-assigned 🔴🟠🟡🟢🔵🟣🟤⚫⚪ when unset. A duplicate prefix is a
  non-blocking WARN shown in the startup message.
- **i18n**: full fr/en message catalogs (`messages_fr.py` / `messages_en.py`),
  `alert_language` in `[global]` (default `fr`), English fallback for a missing
  code. The CLI (`--status`, `--dry-run`) follows the same language.
- **Hints**: actionable hint per code, appended from WARN up
  (`alert_show_hint`), and shown in `--status` under "active alerts".
- **Fixed message format** `{emoji} {prefix} — {message} [{code}]` with
  `alert_show_code` / `alert_show_hint` switches (both `true` by default).
- **Welcome message**: once per `webhook_url`, on first successful send; lists
  miners + prefixes, a format example, and every webhook setting with how to
  change it.
- **Startup message** (`notify_on_start`, throttled 1/h): one line per miner
  (prefix, name, current setting, mode).
- **Webhook health**: success/failure counters persisted in
  `status/alerts_state.json`; 5 consecutive failures = "failing" in `--status`
  and an ERROR in the log.
- **Zombie detection**: `unreachable` persisting past `zombie_after_s`
  (default 600 s, overridable) raises a CRITICAL `miner_zombie` alert with the
  physical power-cycle hint.

## Config & tooling

- `config.example.ini`: new `[global]` alert keys; `alert_prefix` per miner;
  miner sections are now **symmetric** (same keys, same order) and a test
  (`tests/test_ini_symmetry.py`) enforces it. Fixes the 2026-12-27 regression where
  bitaxe-New ran `resume_stability_s = 1800` instead of 90.
- `tools/export-history.sh`: explicit French refusals with the action to take,
  `--force` to bypass the daemon guard on purpose, rclone guards (config owned
  by the invoking user, remote exists and answers), exit codes 0/1/2.
- `README.md` (EN) + `README.fr.md` (FR), cross-linked; power-supply trim moved
  to `docs/power-trim-{en,fr}.md`.

## Bugfixes (found by the 2026-12-27 bug hunt, after the first test run)

- `format_text` applies the CODE_LEVEL reclassification itself, so a direct
  call can no longer show an emoji that does not match the effective level.
- `miner_zombie` no longer clears its own zombie bookkeeping.
- Message format de-duplicated: the prefix already carries the miner name.
- Active alerts expire after 2 h (`ACTIVE_ALERT_TTL_S`), pruned in
  `check_zombies`, so `--status` never shows stale entries forever.
- The welcome message is retried on the first successful webhook delivery if
  the webhook was down at startup.
- `alerts_state.json` is written only when the state changed (plus a forced
  write at shutdown), instead of every 5 s.
- `export-history.sh`: `usage()` prints the full header (2,40p).
- Generic webhook payload keeps the raw `message` and adds the formatted
  `text`.

## Tests

- New `tests/test_v241.py` (27 tests): levels/emojis, prefixes, i18n + fallback,
  hints, welcome/startup, webhook health, zombie, plus regression tests for
  the bugfixes above.
- New `tests/test_ini_symmetry.py`: miner subsections of `config.example.ini`
  must stay symmetric, `resume_stability_s = 90` everywhere.
- `tests/test_alerts.py` updated for the level-emoji format; generic webhook
  payload keeps the raw `message` and adds the formatted `text`.
- **35 tests, all green** (`python3 -m unittest discover -s tests`).
