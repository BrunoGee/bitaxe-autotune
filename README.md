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
- **Confirmed protective writes** (v2.4.3): a failed PATCH is treated as
  unconfirmed (target restored, cooldown not armed, retry on the next
  reading), backoffs are computed from the frequency the miner REPORTS, and
  fan boosts are never consumed by a write that did not land.
- **Confirmed restarts and hardened watchdogs** (v2.4.4): a restart is a
  REQUEST confirmed by the uptime drop; without one after `restart_confirm_s`
  the tuner alerts and continues instead of waiting forever. Protective
  backoffs use the reported pair on both axes (and may go below the
  configured floor), the anti-oscillation guard counts only confirmed
  backoffs, silent-core budgets are consumed only on confirmed writes, a
  pair mismatch over `pair_mismatch_hold_cycles` HELDS the automatic tuning
  (firmware overheat backoff detection), and the fan alignment retries
  after a transport failure.
- **Webhook alerts**: Telegram, Discord, Slack, ntfy, Gotify... any service
  accepting an HTTP POST. Levels ℹ️ INFO / ⚠️ WARN / ❌ ERROR / 🚨 CRITICAL,
  one emoji per level, per-miner prefix, actionable hints.
- **Bilingual**: English and French (`alert_language`), full message catalog.
- **15 s history** per miner, exportable to the cloud (rclone).
- `--status`: whole-fleet state at a glance, including active alerts.

## Installation

One-shot install on an Ubuntu server (a Raspberry Pi works too). Requires
Python 3.9+, `git`, and network access from the server to the miners
(default port 80):

```bash
# 1. dedicated unprivileged user + clone the public repository
sudo apt install -y git python3-venv
sudo useradd --system --shell /usr/sbin/nologin bitaxe
sudo git clone https://github.com/BrunoGee/bitaxe-autotune.git /opt/bitaxe-autotune

# 2. virtualenv + the single optional dependency (websocket-client)
sudo python3 -m venv /opt/bitaxe-autotune/venv
sudo /opt/bitaxe-autotune/venv/bin/pip install -r /opt/bitaxe-autotune/requirements.txt

# 3. hand the directory to the service user (it writes log/status/curves/history there)
sudo chown -R bitaxe:bitaxe /opt/bitaxe-autotune

# 4. configuration: scan the LAN and generate a config, or copy the example
cd /opt/bitaxe-autotune
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.wizard --lang en --out config.ini
#    or start from the documented example:
#    sudo cp config.example.ini config.ini    # then edit it (Old/New examples inside)
#    the service unit below points at /opt/bitaxe-autotune/config.ini

# 5. install + start the systemd service
sudo cp systemd/bitaxe-autotune.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bitaxe-autotune
journalctl -u bitaxe-autotune -f
```

Updating later:

```bash
sudo -u bitaxe git -C /opt/bitaxe-autotune pull
sudo systemctl restart bitaxe-autotune
```

The daemon runs as the unprivileged `bitaxe` user and writes
`bitaxe-autotune.log`, `status/`, `snapshots/`, `curves/` and `history/` in
its working directory, hence the `chown` in step 3. Those runtime files
are gitignored: never commit them. Settings are applied with
`PATCH /api/system` on ESP-Miner v2.15.x; re-test after any firmware update.
The config file can hold pool or wallet credentials: keep it out of git
(`config.ini` is gitignored) and never paste it with its secrets.

### The three usage modes

1. **`--dry-run`, offline validation**:
   `python3 -m bitaxe_autotune.main -c config.ini --dry-run`
   Loads and validates the config, prints every effective value with its
   origin (file, default, clamped) plus the effective limits. It never
   contacts the miners. Rerun it after every manual edit, before anything
   else.
2. **`--no-apply`, rehearsal on the real miners**:
   `python3 -m bitaxe_autotune.main -c config.ini --no-apply`
   Reads the real miners and logs every decision, but sends no PATCH, no
   restart, no webhook and no snapshot. Nothing is changed. Ctrl+C to stop.
3. **Active run**: `python3 -m bitaxe_autotune.main -c config.ini`, or the
   installed service via `./start.sh` (it refuses to start a second daemon
   while a manual one runs). This is the only mode that changes the miners.

The commands above assume you run them from `/opt/bitaxe-autotune` with
the virtualenv active (`source venv/bin/activate`); otherwise prefix
them with `venv/bin/python` like the installation section does. The
systemd service always uses the venv interpreter.

Read-only, safe at any time: `--status` (short summary built from
the last status files, no miner contact), `--status-json` (JSON, sanitized
when the public fallback is used), `./status.sh`. `./start.sh` and
`./stop.sh` manage only the systemd service; stopping leaves the current
Bitaxe settings unchanged.
`--core-test IP` is a one-off diagnostic for a specific suspicion, not a
routine step.

### Tests

```bash
python3 -m unittest discover -s tests -q   # 639 unit tests
python3 tools/sim_e2e.py                   # 22 end-to-end simulation phases
```

All of these are offline/simulated validations, not a validation on a real
BM1370.

## Configuration

Copy `config.example.ini` to `config.ini`, then adapt it (the copy is
gitignored, as is any `*.ini.local`, so local credentials never reach the
repository). `[global]` defines
the fleet and the webhook; each `[miner.<name>]` defines one board (address,
curve profile, probe bands). The miner sections of the example are symmetric:
keep them symmetric, an automated test enforces it.


Alternative: the wizard `python -m bitaxe_autotune.wizard` scans the
network, detects your Bitaxes, asks the language (fr/en, English by
default; `--lang fr` preselects French) and writes `config.ini`.

**The INI (`config.example.ini` → `config.ini`) is the only config
format** (v2.4.4 removed the legacy JSON config entirely: the daemon,
the wizard and the tools all read and write INI). Note: the
wizard language above only sets its own prompts; the daemon's alert
messages follow `alert_language` (default `fr`).

| Parameter | Default | Description |
|---|---|---|
| `min_input_v` / `max_input_v` | 4.8 / 5.5 V | **Hard** 5 V rail range, out of range = immediate backoff |
| ASIC zone (`asic_zone_low`/`asic_zone_high`) | 60–62 °C | ASIC target zone, climb frozen above |
| `max_temp` | 66 °C | ASIC hard limit, cascading backoff |
| VR zone (`vr_zone_low`/`vr_freeze`) | 80 / 82 °C | VR (voltage regulator) target zone, climb freeze |
| `max_vr_temp` | 85 °C | VR hard limit, cascading backoff |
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
| `alert_min_level` | `warn` | Minimum level sent (`info`/`warn`/`error`/`critical`) |
| `alert_show_code` | `true` | Shows the `[code]` in alerts |
| `alert_show_hint` | `true` | Shows the actionable hint (from WARN up) |
| `alert_prefix` | auto | Per-miner prefix: colored circles 🟠🟣🔴🟡🟢🔵🟤⚫⚪ if unset |
| `notify_on_start` | `true` | Message at every daemon start (throttled 1/h) |
| `zombie_after_s` | `600` | Unreachable duration before the `miner_zombie` CRITICAL alert |
| `firmware_check_interval_s` | `300` | v2.4.2: reads only the ESP-Miner `version` field of each miner; each change sends ONE `ESP-Miner updated` notice. `0` disables |

Two special messages: the **welcome** message (once, on first successful
webhook send or when the URL changes: miners, prefixes, format, and how to
change every setting) and the **startup** message (one line per miner:
prefix, clickable `http://<ip>` link, current setting, mode). `--status`
shows the webhook health; 5 consecutive failures = failing state. A
duplicate prefix in the fleet produces a non-blocking warning in the
startup message. Two one-time notices (v2.4.2) also bypass the severity
filter: **tuner updated** (daemon version change detected at startup) and
**ESP-Miner updated** (firmware `version` change per miner).

### Setting up the Telegram webhook

The alerts are delivered by a Telegram bot to a private chat. Total setup
time: about 5 minutes, no server needed.

1. **Create the bot**: in Telegram, talk to [@BotFather](https://t.me/BotFather),
   send `/newbot`, choose a display name (e.g. `Bitaxe Tuner`) and a
   username ending in `bot` (e.g. `bitaxe_tuner_bot`). BotFather replies
   with the **token** (`123456789:AA...`): it is the bot's password, keep
   it private (it can be revoked anytime with `/revoke` in BotFather).
2. **Get your chat_id**: send any message to your new bot (press Start in
   its chat), then open in a browser:
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and look for
   `"chat":{"id":123456789,...}`. That number is your **chat_id** (a
   private chat: only you receive the alerts).
3. **Build the URL** and put it in `[global]` of `config.ini`:
   `webhook_url = https://api.telegram.org/bot<TOKEN>/sendMessage?chat_id=<CHAT_ID>`
4. **Test it**: the wizard (`python -m bitaxe_autotune.wizard`) sends a
   test message as soon as you enter the URL; the daemon also sends the
   welcome message on the first successful delivery. If nothing arrives,
   check the token, the chat_id and that you pressed Start in the bot chat.

The same steps work for a Discord webhook (Server Settings → Integrations
→ Webhooks → Copy URL) or any service accepting an HTTP POST (ntfy,
Gotify...). Discord note: press Backspace in the wizard prompt to paste,
the terminal does not support Ctrl+V.

### Levels and examples

| Level | Emoji | Content |
|---|---|---|
| CRITICAL | 🚨 | Hardware danger: hashrate collapse, rail out of 4.8–5.5 V, hard limits |
| ERROR | ❌ | The tuner acted: backoffs, watchdog, prolonged unreachable, bad sensor |
| WARN | ⚠️ | Watch: persistent non-conformity, high rejects, duplicate prefix |
| INFO | ℹ️ | Normal regulation: baseline, probes, zone freezes, startup |

```text
⚠️ 🟠 bitaxe-Old — non conforme : médiane 1723.7 GH/s = 95.5 % de l'attendu
1836.0 GH/s (requis ≥ 98 %) [performance_non_conform]
💡 Hashrate stable mais sous la référence. Aucune action si stable ; consulter
--status et l'historique 15 s si ça s'aggrave.
⚙️ Setup : 875 MHz / 1200 mV | 1723 GH/s | ASIC 57 °C | VR 61 °C | 27.4 W | rail 5.12 V | 12 rejet(s)
```

## Modes

Each miner runs in one of four modes (`mode = ...` under `[miner.<name>]`,
default `climb`):

- **`climb`** (default): continuous climb toward the best stable pair. The
  most complete and the only thoroughly validated mode: VR/ASIC zones,
  +20 mV voltage staircase on a rejected probe, -10 mV refinement probes,
  resume after a stability window.
- **`hold`**: keep the current pair, no exploration. Watchdogs and
  protections still run.
- **`thermal`**: target temperatures instead of maximum hashrate
  (`target_temp` for the ASIC, optional `vr_target_temp`, section
  `[miner.<name>.thermal]`).
- **`efficiency`**: optimize efficiency in J/TH (section
  `[miner.<name>.efficiency]`, optional `max_j_per_th` ceiling).

Protections (backoffs, safe pair, watchdogs, alerts) stay active in every
mode, including initialization and its retries. An unknown mode is rejected
at config load.

In `efficiency` mode, a floor-recovery PATCH must be confirmed by telemetry
after `settle_s`. If the old pair persists, `efficiency_recovery_unconfirmed`
alerts once and the tuner stays paused without repeated blind PATCHes.
Confirming the target pair or resetting the search rearms recovery.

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

## Security assumptions

The AxeOS/ESP-Miner firmware serves its API over plain HTTP only (no TLS on
the device). When a miner password is set, it travels as HTTP Basic auth,
i.e. base64-encoded, not encrypted. bitaxe-autotune therefore assumes a
**trusted LAN**: run it on a network you control, and prefer a dedicated
miner password over reusing a sensitive one. The webhook URL (which embeds
its own secret) is sent over HTTPS by Telegram/Discord/ntfy, but never
leaves the Pi otherwise; the daemon also writes a secret-free config copy
and strictly whitelisted status copies in `status/public/` (`0644`), so
read-only tools need no secrets. Private originals stay in `status/` as
`0600`; that parent is traverse-only (`0711`), not listable. For a custom
`status_dir`, run `BITAXE_STATUS_DIR=/that/path ./status.sh`. Log lines
always mask the webhook URL (token and chat id replaced with `***`), so
the system journal never carries the secret. Private state files never
store the raw webhook URL either: they keep a non-reversible fingerprint
(sha256) to detect a webhook change. Public alert copies omit that
fingerprint, and the systemd unit sets `UMask=0077` so every daemon-created
private file stays private.

## Firmware overheat behaviour (ESP-Miner v2.15.4)

The firmware protects the hardware on its own, independently of the tuner:

- **ASIC 75 °C / VR 105 °C**: the firmware stops hashing and runs the fan at
  100 % until the chip cools down.
- **Persistent protective point**: on that overheat the firmware also writes
  a point ~100 MHz / ~100 mV LOWER into NVS, and it never comes back up on
  its own after a reboot.
- **Detection**: the tuner sees this as a pair mismatch. After
  `pair_mismatch_hold_cycles` consecutive readings where AxeOS reports
  another pair than the target, it raises `performance_pair_hold` (ERROR)
  and HELDS the automatic tuning until the miner runs the target pair again
  (or a validated envelope adopts the external pair). The telemetry is
  re-read every cycle, so a manual correction in AxeOS resumes the tuning in
  the same cycle (`performance_pair_resumed`, INFO). Since v2.4.5, confirmed
  share rejections also trigger the protective backoff during this hold. It
  uses min(internal, reported) on both axes, and the hold is released only
  when AxeOS reports the new target pair.
- **Confirmed restarts**: a protective restart is a REQUEST; it is confirmed
  by the uptime drop (design B). Without a drop after `restart_confirm_s`
  the tuner raises `restart_not_confirmed` and continues tuning. Since
  v2.4.5, an uptime drop without a requested restart adopts the valid
  reported pair as the internal target, without a PATCH, and resets the
  measurements. Requested-restart recovery keeps priority.
- **Firmware support**: ESP-Miner v2.16.0rc0 already supports Basic auth,
  IPv6 and OTA BOOT, so the tuner's HTTP client keeps working with it.

## Sources and credits

Inspired by the Bitaxe community work, in particular:

- [mrv777](https://github.com/mrv777) — the original project and its tuning approach
- [maxencevaulch](https://github.com/maxencevaulch) — bitaxe-tuner
- [skot](https://github.com/skot) / the **Bitaxe** project — hardware and AxeOS/ESP-Miner

Useful references:

- [bitaxe.org](https://bitaxe.org) / [github.com/bitaxeorg/ESP-Miner](https://github.com/bitaxeorg/ESP-Miner) — the Bitaxe hardware and the AxeOS/ESP-Miner firmware
- [osmu.wiki](https://osmu.wiki) — community documentation for the Bitaxe ecosystem
- [braiins.com](https://braiins.com) — mining firmware and pool references
- [findmyblock.xyz](https://findmyblock.xyz) — solo-mining pool browser

## License

MIT — see [LICENSE](LICENSE).

**Warning**: this project drives real hardware (voltages, temperatures, mains
PSU). Default thresholds are validated on Bitaxe BM1370 in real conditions;
check yours before raising frequencies. Use at your own risk.

