# bitaxe-autotune

Auto-tuning daemon for Bitaxe miners (AxeOS / ESP-Miner). One Python process
watches **several Bitaxes** on your network, tunes each one live over its HTTP
API (no reboot, mining never stops), and watches the one failure mode the
hashrate alone does not show: **silent cores**.

Inspired by [BitaxePID](https://github.com/kha1n3vol3/BitaxePID) (MIT) and
[Bitaxe-Hashrate-Benchmark](https://github.com/mrv777/Bitaxe-Hashrate-Benchmark)
by mrv777. No 15 W cap, no hardcoded limits: everything is configurable.

## Why this exists

A Bitaxe overclocked without enough core voltage does not throw errors or
reject shares. Whole blocks of ASIC cores silently stop producing valid
hashes: the hashrate just drops (e.g. 0.9 TH/s instead of 1.8 TH/s at
900 MHz) while the web UI looks perfectly healthy. ESP-Miner logs each
accepted share with the core that produced it (`Core: X/Y`): when a
contiguous block of cores stops appearing, the chip is misbehaving at the
current frequency/voltage.

bitaxe-autotune streams those logs over WebSocket, detects the silent
blocks, backs the frequency off automatically (up to 3 times), and alerts
you if the cores do not come back.

## Features

- **Multi-miner**: one daemon, one config, N Bitaxes (Gamma/Ultra/Supra)
- **Live tuning over the AxeOS API** (`PATCH /api/system`): frequency and
  core voltage changes apply at runtime, mining is never interrupted
- **Three modes**:
  - `climb`: raise frequency while the hashrate scales, bump voltage when
    it does not, back off on any safety limit
  - `thermal`: regulate frequency around a **target chip temperature**
    (climbs when the chip is cooler than target, backs off when hotter;
    adapts by itself to seasons and ambient temperature)
  - `hold`: fixed settings, watchdogs only
- **Watchdogs** (always on): chip/VR temperature ceilings, power cap, 5V
  input rail, frozen hashrate (restart, including a frozen **0 GH/s**)
- **Silent-core detection** over the WebSocket log stream, with automatic
  frequency backoff (3 attempts) then alert; backoff budget rebuilds once
  the core window is conclusively clean
- **Alerts**: log, per-miner status JSON, optional webhook (JSON POST)
  and/or shell command, throttled per event type
- Pure Python stdlib core; single optional dependency
  (`websocket-client`) for core watching

## Install (Ubuntu server)

One-shot install from the public repository. Requires Python 3.9+, `git`, and
network access from the server to the miners (default port 80):

```bash
# 1. dedicated unprivileged user + clone the repo
sudo apt install -y git python3-venv
sudo useradd --system --shell /usr/sbin/nologin bitaxe
sudo git clone https://github.com/BrunoGee/bitaxe-autotune.git /opt/bitaxe-autotune

# 2. virtualenv + the single dependency (websocket-client)
sudo python3 -m venv /opt/bitaxe-autotune/venv
sudo /opt/bitaxe-autotune/venv/bin/pip install -r /opt/bitaxe-autotune/requirements.txt

# 3. hand the directory to the service user (it writes log/status/snapshots there)
sudo chown -R bitaxe:bitaxe /opt/bitaxe-autotune

# 4. configuration: the wizard scans the server's LAN and finds your Bitaxes
cd /opt/bitaxe-autotune
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.wizard --out config.json
#    alternative: sudo cp config.example.json config.json && sudo nano config.json
#    if the server is not on the miners' LAN: add --cidr 192.168.1.0/24

# 5. validate the config before starting anything
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.main -c config.json --dry-run

# 6. install + start the systemd service (the unit already points to /opt/bitaxe-autotune)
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

The daemon runs as the unprivileged `bitaxe` user and expects to write
`bitaxe-autotune.log`, `status/` and `snapshots/` in its working directory,
hence the `chown` in step 3. Bitaxe must run ESP-Miner v2.15.x (re-test after
any firmware update; the v2.16 pre-release adds optional HTTP Basic auth —
set `miners[].password` then).

## Configuration wizard

The fastest way to a working `config.json`: the wizard scans your network
for Bitaxes, lets you pick which ones to monitor, asks the few settings
that matter (mode, target temperature, optional target hashrate, power
cap), then writes a validated config:

```bash
python -m bitaxe_autotune.wizard                 # scan the local /24
python -m bitaxe_autotune.wizard --scan-only     # just list detected miners
python -m bitaxe_autotune.wizard --yes            # non-interactive (all miners, defaults)
```

Options: `--cidr 192.168.1.0/24` to scan another network, `--port` if you
changed the AxeOS port, `--out` for the output file. A target hashrate is
translated into a frequency ceiling (hashrate / `gh_per_mhz`, rounded to the
frequency step), and the wizard adopts each miner's current settings as its
starting point.

## Configuration

See `config.example.json`. Key points:

| Field | Meaning |
|---|---|
| `miners[].ip` / `name` | address and label of each Bitaxe |
| `miners[].password` | AxeOS admin password, if you set one (Basic auth `:password`) |
| `miners[].mode` | `climb`, `thermal` (target temperature) or `hold` |
| `log_level` / `log_file` | log verbosity (`INFO`, `DEBUG`...) and file path (see [Logs](#logs)) |
| `thermal.target_temp` | chip temperature the `thermal` mode regulates around (must stay below `limits.max_temp`) |
| `thermal.hysteresis_c` | dead-band around the target (no flapping) |
| `limits.max_power_w` | per-miner power cap, **default 40 W** |
| `limits.max_core_voltage` | voltage ceiling for tuning, default **1300 mV** (24/7 safe max for BM13xx) |
| `tuning.gh_per_mhz` | expected scaling (BM1370 ≈ 2.06 GH/s per MHz) |
| `tuning.settle_s` | minimum dwell between voltage/frequency corrections (default 90 s) |
| `tuning.max_ceiling_backoffs` | frequency drops at the voltage ceiling before alerting and holding (default 3) |
| `corewatch.min_silent_run` | contiguous silent cores that trigger a backoff (default 16) |
| `corewatch.max_backoffs` | backoffs before alerting and holding (default 3) |
| `alert.webhook_url` | optional POST target (JSON payload) for alerts |

At startup the tuner **adopts the miner's current settings** as its baseline
(it never fights a manual change), unless `restore_on_start` is set.

## Logs

Everything the daemon does is logged, each action with its reason
(climb, voltage support, thermal backoff, silent cores...):

```
2026-12-21 14:02:53 INFO    tuner: bitaxe-old: 875 MHz / 1205 mV (silent cores: 96 contiguous silent cores (start core 32))
2026-12-21 14:02:54 WARNING alerts: [bitaxe-old] silent_cores: ... -> frequency backoff (1/3)
2026-12-21 14:02:55 ERROR   alerts: [bitaxe-old] silent_cores_persist: ... after 3 backoffs, holding at 825 MHz. Manual check needed.
```

- **INFO**: every applied setting and why, tuner start/stop
- **WARNING**: alerts (silent cores, overtemp, frozen hashrate, 5V rail...)
- **ERROR**: alerts needing a manual check (cores still silent after the
  backoffs, API unreachable)
- **DEBUG**: add API failure details and WebSocket errors
  (`"log_level": "DEBUG"` in the config)

Where to read them:

- **File**: `bitaxe-autotune.log` in the working directory, configurable
  via `log_file` (set `null` to disable the file) and `log_level` in the
  config root
- **Under systemd** (stderr is captured by journald):
  `journalctl -u bitaxe-autotune -f`
- **Live state per miner**: `status/<miner>.json` or
  `python -m bitaxe_autotune.main --status`

## Status & alerts

- `status/<miner>.json`: live snapshot (targets, measured hashrate/temps,
  core health, backoff count), also shown by `--status`.
- `snapshots/<miner>.json`: last-known-good settings.
- Alerts (throttled per event type): unreachable API, overtemp, overvoltage,
  frozen hashrate, **silent cores**, silent cores persisting, cores recovered,
  not scaling at the voltage ceiling.

## Offline analyzer

`tools/parse_log.py` performs the same silent-core analysis on a raw log
extract (no daemon needed):

```bash
python3 tools/parse_log.py bitaxe-log.txt --num-cores 128
```

Prints the per-core histogram, the largest contiguous silent run and a
DEGRADED / OK / INCONCLUSIVE verdict.

## Tests

```bash
python3 -m unittest discover -s tests        # unit tests (35)
python3 tools/sim_e2e.py                    # end-to-end simulation
```

Unit tests cover the core watcher (including a real-world 64-silent-core
case), the thermal-mode decisions, hang detection (frozen hashrate, frozen
0 GH/s) and config validation. `tools/sim_e2e.py` runs a real `MinerTuner`
thread against a fake AxeOS HTTP server: overtemp backoff, climb on cooldown,
restart on frozen hashrate, status file.

## Credits & license

- [BitaxePID](https://github.com/kha1n3vol3/BitaxePID) (MIT) by kha1n3vol3:
  API patterns and PID tuning inspiration
- [Bitaxe-Hashrate-Benchmark](https://github.com/mrv777/Bitaxe-Hashrate-Benchmark)
  by mrv777: benchmark/safety-limit ideas
- [ESP-Miner](https://github.com/skot/ESP-Miner) / Bitaxe by skot and
  contributors

MIT license, see [LICENSE](LICENSE).
