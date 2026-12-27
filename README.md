# bitaxe-autotune

🇫🇷 **[Version française](README.fr.md)**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Autonomous tuner for Bitaxe running AxeOS/ESP-Miner: continuous regulation of
core frequency and voltage to hold the best stable mining point, while
respecting strict hardware limits (temperatures, 5 V rail, power).

Works with any hardware exposing the AxeOS API: Bitaxe (official ESP-Miner)
and forked compatibles such as the NerdAxe family (Nerd*OS, an ESP-Miner
fork). **Default settings are validated on BM1370 only**: for any other
hashboard (BM1366, BM1368...) or derived hardware, check API compatibility and
review the thresholds before climbing.

## Features

- **Continuous regulation**: probes → sliding-window verdict → fine adjustment,
  with a baseline and restore-to-last-conform behavior.
- **Cascading protections**: immediate backoff on temperature or rail breach,
  never above the hard limits.
- **Webhook alerts**: Telegram, Discord, Slack, ntfy, Gotify... any service
  accepting an HTTP POST. Levels ℹ️ INFO / ⚠️ WARN / ❌ ERROR / 🚨 CRITICAL,
  one emoji per level, per-miner prefix, actionable hints.
- **Bilingual**: English and French (`alert_language`), full message catalog.
- **15 s history** per miner, exportable to the cloud (rclone).
- `--status`: whole-fleet state at a glance, including active alerts.

## Installation

```bash
git clone https://github.com/BrunoGee/bitaxe-autotune.git
cd bitaxe-autotune
python3 -m venv venv && venv/bin/pip install -r requirements.txt
sudo cp systemd/bitaxe-autotune.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bitaxe-autotune
```

## Configuration

Copy `config.example.ini` to `config.ini`, then adapt it. `[global]` defines
the fleet and the webhook; each `[miner.<name>]` defines one board (address,
curve profile, probe bands). The miner sections of the example are symmetric:
keep them symmetric, an automated test enforces it.


Alternative: the bilingual wizard `python -m bitaxe_autotune.wizard --lang en` (or `--lang fr`) scans the network, detects your Bitaxes and writes `config.json` (the daemon also accepts JSON).

### Thresholds and protections

| Parameter | Default | Description |
|---|---|---|
| `min_input_v` / `max_input_v` | 4.8 / 5.5 V | **Hard** 5 V rail range, out of range = immediate backoff |
| `asic_temp_limit` zone | 60–62 °C | ASIC target zone, climb frozen above |
| `asic_temp_red` (`max_temp`) | 66 °C | ASIC hard limit, cascading backoff |
| `vr_temp_yellow` | 79–80 °C | VR (voltage regulator) target zone |
| `vr_temp_freeze` | 82 °C | VR climb freeze |
| `vr_temp_red` (`max_vr_temp`) | 85 °C | VR hard limit, cascading backoff |
| Conformity | ≥ 98 % | Median hashrate vs baseline, sliding window |
| `unreachable_after_s` | 300 s | Miner unreachable → ERROR alert |
| `zombie_after_s` | 600 s | Continuously unreachable → CRITICAL, physical power-cycle required |
| `resume_stability_s` | 90 s | Stability required before resuming a probe |
| `alert_repeat_s` | 3600 s | Anti-spam: minimum repeat of the same alert |

Every key can be overridden per miner: set in `[miner.<name>]`, it replaces
the `[global]` value for that board only.

### Webhook alerts

| Key | Default | Role |
|---|---|---|
| `webhook_url` | — | Target service URL (Telegram, Discord, ntfy, ...) |
| `alert_language` | `fr` | Message language (`en` / `fr`), English fallback if missing |
| `alert_min_level` | `info` | Minimum level sent (`info`/`warn`/`error`/`critical`) |
| `alert_show_code` | `true` | Shows the `[code]` in alerts |
| `alert_show_hint` | `true` | Shows the actionable hint (from WARN up) |
| `alert_prefix` | auto | Per-miner prefix: colored circles 🔴🟠🟡🟢🔵🟣🟤⚫⚪ if unset |
| `notify_on_start` | `true` | Message at every daemon start (throttled 1/h) |
| `zombie_after_s` | `600` | Unreachable duration before the `miner_zombie` CRITICAL alert |

Two special messages: the **welcome** message (once, on first successful
webhook send or when the URL changes: miners, prefixes, format, and how to
change every setting) and the **startup** message (one line per miner:
prefix, name, current setting, mode). `--status` shows the webhook health;
5 consecutive failures = failing state. A duplicate prefix in the fleet
produces a non-blocking warning in the startup message.

### Levels and examples

| Level | Emoji | Content |
|---|---|---|
| CRITICAL | 🚨 | Hardware danger: hashrate collapse, rail out of 4.8–5.5 V, hard limits |
| ERROR | ❌ | The tuner acted: backoffs, watchdog, prolonged unreachable, bad sensor |
| WARN | ⚠️ | Watch: persistent non-conformity, high rejects, duplicate prefix |
| INFO | ℹ️ | Normal regulation: baseline, probes, zone freezes, startup |

```text
⚠️ 🟠 bitaxe-Old — persistent non-conformity: median 1723.7 GH/s = 95.5 % of
baseline (required ≥ 98 %) [performance_non_conform]
→ Hashrate stable but below baseline. No action if stable; check --status and
the 15 s history if it worsens.
```

## Usage

```bash
venv/bin/python -m bitaxe_autotune.main -c config.ini --status   # fleet state
venv/bin/python -m bitaxe_autotune.main -c config.ini --dry-run  # validate config
sudo journalctl -u bitaxe-autotune -f                            # daemon log
```

## History export (rclone)

`tools/export-history.sh` archives the 15 s history and the log to the cloud.
**Run it as the user who owns the rclone config** (the config is per user:
`~/.config/rclone/rclone.conf`). Any rclone-supported provider works (Google
Drive, Dropbox, pCloud...): only the remote name changes.

The script refuses to run if the daemon is running (history being written) or
if the remote is missing/unreachable — every refusal explains the cause and
the action; `--force` bypasses the daemon guard on purpose. Exit codes:
0 OK, 1 safety guard refused, 2 tool/config error.

## Power supply

The 5 V rail is monitored continuously (hard range 4.8–5.5 V). Any work on
the PSU (adjustment, wiring) must be done with the board powered off; for
fine-tuning an LRS-200-5 supply, see [docs/power-trim-en.md](docs/power-trim-en.md).

## Sources and credits

Inspired by the Bitaxe community work, in particular:

- [mrv777](https://github.com/mrv777) — the original project and its tuning approach
- [maxencevaulch](https://github.com/maxencevaulch) — bitaxe-tuner
- [skot](https://github.com/skot) / the **Bitaxe** project — hardware and AxeOS/ESP-Miner

## License

MIT — see [LICENSE](LICENSE).

**Warning**: this project drives real hardware (voltages, temperatures, mains
PSU). Default thresholds are validated on Bitaxe BM1370 in real conditions;
check yours before raising frequencies. Use at your own risk.

