# bitaxe-autotune

Auto-tuning daemon for Bitaxe miners (AxeOS / ESP-Miner). One Python process
watches **several Bitaxes** on your network and tunes each one live over its
HTTP API. Frequency/voltage changes do not reboot the miner; only confirmed
fault watchdogs can request a restart. It watches failure modes that a quick
look at the web UI can miss: **silent cores**, **silent hash domains** and
**persistently low hashrate**.

Inspired by [BitaxePID](https://github.com/kha1n3vol3/BitaxePID) (MIT) and
[Bitaxe-Hashrate-Benchmark](https://github.com/mrv777/Bitaxe-Hashrate-Benchmark)
by mrv777. No 15 W cap. Limits are configurable; v1.7.0 defaults to a
generic BM1370 research envelope of **900 MHz / 1300 mV / 85 °C VR**.
Each miner can narrow it; higher per-miner maxima are clamped with a
warning. Raising the global envelope is deliberate.

## Why this exists

A Bitaxe overclocked without enough core voltage does not throw errors or
reject shares. Whole blocks of ASIC cores silently stop producing valid
hashes: the hashrate just drops (e.g. 0.9 TH/s instead of 1.8 TH/s at
900 MHz) while the web UI looks perfectly healthy. ESP-Miner logs each
ASIC nonce result as `Core: X/Y`, where X is the `core_id` and Y is the
`small_core_id`, not a total core count. When a contiguous block of core IDs
stops appearing, the chip may be misbehaving at the current frequency/voltage.
The API's `hashrateMonitor` provides a separate, domain-level view.

bitaxe-autotune streams those logs over WebSocket, detects silent core blocks
per ASIC, backs the frequency off automatically (up to 3 times), and can
restart the miner if they do not come back. Independent API watchdogs confirm
silent domains and low hashrate before restarting, with boot guards and a
cooldown to avoid reboot loops.

## Features

- **Multi-miner**: one daemon, one config, N Bitaxes (Gamma/Ultra/Supra)
- **Live tuning over the AxeOS API** (`PATCH /api/system`): frequency and
  core voltage changes apply at runtime, mining is never interrupted
- **Four tuning modes**: `climb`, `thermal`, `hold`, `efficiency`
  (see [Tuning modes](#tuning-modes))
- **Windowed mean-hashrate probes**: every pair must hold
  for a complete smoothed-hashrate window. Comparable windows are ranked by
  mean GH/s, so a variable but higher average can win. A worse candidate
  restores the best measured pair and holds. No voltage-support branch exists
  in this policy. `performance.policy: "legacy"` explicitly retains the old
  algorithm
- **Bounded autonomous recovery (v1.7.0)**: with an explicit per-miner safe
  pair, an incident returns to that pair, requires continuous valid telemetry
  for 30 minutes, then resumes from a fresh baseline. Three incidents in one
  hour, an alert at the safe pair itself, or persistent instability requires
  human intervention instead of a retry loop. Without a safe pair, the v1.6.4
  manual latch is preserved
- **Protective restart recovery**: restore the configured start pair,
  then wait for a fresh settle and healthy samples before tuning again
- **Watchdogs** (always on, in every mode): chip/VR temperature ceilings,
  power cap, 5V input rail, frozen hashrate (restart, including a frozen
  **0 GH/s**), invalid sensor readings (a missing/null chip temp **freezes
  tuning** instead of letting the frequency rise blind; safety watchdogs
  always run before the hang restart)
- **Low-hashrate and silent-domain watchdogs**: consecutive API checks in
  every mode, near-zero/`miningPaused`/startup guards, restart cooldown,
  and no tuning changes while a fault is only suspected
- **Silent-core detection** over the WebSocket log stream, evaluated per
  ASIC, with automatic frequency backoff (3 attempts) then restart/alert;
  backoff budget rebuilds once the core window is conclusively clean
- **Secret-free daily JSONL history**: UTC-daily per-miner telemetry with
  retention, including smoothed/expected hashrate and hash domains, built
  from an explicit whitelist rather than the full API payload
- **Soft safety margins**: configurable temperature, VR-temperature and
  power margins start a gradual backoff before the hard ceilings
- **Validated operating envelope** (`validated`, optional and per miner):
  bounds the frequency/voltage search, rejects an out-of-envelope pair at
  startup and on every subsequent sample, and applies the explicit safe
  preset instead. Generic ceilings and per-miner envelopes are configuration,
  not proof that every pair is stable 24/7
- **5V rail protection**: an input voltage outside the hard range causes an
  immediate frequency backoff; `limits.input_margin_v` adds an optional soft
  low-rail margin before the minimum
- **Explicit per-miner safe preset**: optional MHz/mV fallback on clean
  shutdown and/or sustained API outage; never inferred from overclocked
  settings
- **Alerts**: log, per-miner status JSON, optional webhook (JSON POST)
  and/or shell command, throttled per event type
- **Rehearsal mode `--no-apply`**: read the miners and log every decision
  ("would set 550 MHz / 1180 mV") without sending anything - no PATCH, no
  restart, no webhook. Validate the tuning on your real hardware before
  going live
- **Automatic core count**: `corewatch.num_cores` is derived from the
  `ASICModel` reported by the miner (BM1370 → 128, BM1366 → 112, BM1368 →
  80, BM1397 → 168) unless you set it explicitly
- Pure Python stdlib core; single optional dependency
  (`websocket-client`) for core watching

## Everyday use

After the one-time installation below, normal use does not require any core
test or manual tuning command:

```bash
cd /opt/bitaxe-autotune
./status.sh    # short French status: OK, recovery or intervention needed
./start.sh     # start the installed systemd service
./stop.sh      # stop it; current Bitaxe settings are left unchanged
```

`start.sh` refuses to launch a second daemon if a manual tuner is already
running. `status.sh` only reads the last status files; it does not contact or
change the miners. The optional `--core-test IP` command is a diagnostic for
a specific suspicion, not a routine step and not proof that an overclocked
pair is stable.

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

# 3. hand the directory to the service user (it writes logs/status/state/history there)
sudo chown -R bitaxe:bitaxe /opt/bitaxe-autotune

# 4. configuration: the wizard scans the LAN, writes config.json and runs --dry-run
cd /opt/bitaxe-autotune
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.wizard --out config.json
#    alternative: sudo cp config.example.json config.json && sudo nano config.json
#    if the server is not on the miners' LAN: add --cidr 192.168.1.0/24

# 5. after any manual edit, validate the config again before starting anything
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.main -c config.json --dry-run

# 6. recommended: rehearse on the real miners before going live
#    (logs every decision, changes nothing; Ctrl+C when satisfied)
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.main -c config.json --no-apply

# 7. install + start the systemd service (the unit already points to /opt/bitaxe-autotune)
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
`bitaxe-autotune.log`, `status/`, `snapshots/`, `curves/` and `history/` in
its working directory, hence the `chown` in step 3. Bitaxe must run ESP-Miner v2.15.x (re-test after
any firmware update; the v2.16 pre-release adds optional HTTP Basic auth -
set `miners[].password` then).

## Configuration wizard

The fastest way to a working `config.json`: the wizard scans your network
for Bitaxes, lets you pick which ones to monitor, asks the few settings
that matter (mode, target temperature, optional target hashrate, power
cap, optional J/TH ceiling, and a per-miner safe preset), then writes
`config.json` and automatically runs the daemon's offline `--dry-run` check in
the same process. When a safe pair is configured, the wizard also asks whether
automatic recovery should resume after 30 minutes of continuous stability.
The check prints the config summary and returns a non-zero status on failure;
it does not contact miners or start tuner threads. After any manual edit,
rerun `python -m bitaxe_autotune.main -c config.json --dry-run`.
The non-interactive `--yes` mode leaves the safe preset and autonomous
recovery disabled because it cannot know which pair is safe on each card:

```bash
python -m bitaxe_autotune.wizard                 # scan the local /24
python -m bitaxe_autotune.wizard --scan-only     # just list detected miners
python -m bitaxe_autotune.wizard --yes            # non-interactive (all miners, defaults)
```

Options: `--cidr 192.168.1.0/24` to scan another network, `--probe-timeout 2.0`
if probes time out on a slow WiFi, `--port` if you
changed the AxeOS port, `--out` for the output file. `--scan-only` only lists
miners: it writes nothing and skips the dry-run. A target hashrate is
translated into a frequency ceiling (hashrate / `gh_per_mhz`, rounded to the
frequency step), and the wizard adopts each miner's current settings as its
starting point. The wizard does not infer a `validated` envelope: add that
section manually in `config.json` when a miner must be prevented from
adopting an external overclock.

## Tuning modes

Each miner runs in exactly one of four modes. The mode decides **how the
tuner chooses the next frequency/voltage pair**; the watchdogs (temperature,
VR temperature, power, 5V rail, frozen/low hashrate, silent domains and
silent cores) are always active in every mode, including `hold`. Pick the mode per miner in the
wizard or in `config.json` via `"mode"`.

### `climb` - maximum hashrate

**Goal**: push the hashrate as high as the chip can sustain, without
crossing any safety limit.

**How it works (default `performance.policy: "windowed"`)**:

1. “Really stable pair” means that the requested frequency/voltage is actually
   reported by AxeOS and remains unchanged for the whole measurement window,
   after `tuning.settle_s`. Safety telemetry and smoothed hashrate must be
   valid, with no tuner adjustment, protective action, restart, API outage or
   external change during that window. The instantaneous GH/s may fluctuate.
2. The starting pair gets a full baseline window. A frequency candidate is
   then tried with its current voltage or a voltage already proven by the
   learned curve. The new policy has **no voltage-support branch**.
3. Baseline and candidate windows use the same configured duration, minimum
   sample count and smoothed source (`hashRate_1m`, then `hashRate_10m`).
   Their arithmetic mean GH/s values are compared; actual durations may differ
   by at most one sample interval. A higher but variable average can win.
4. `performance.min_gain_ratio` defaults to `0.0`: any strictly higher
   comparable mean is accepted. A positive value can optionally filter noise.
5. A worse candidate restores the best measured pair, requires a fresh full
   window at that pair, then holds. A protective backoff, confirmed
   hashrate/domain fault, silent cores or rejected-share instability holds
   immediately and never automatically restores the pair that raised the alert.
6. With v1.7.0 autonomy and an explicit safe pair, the tuner returns to that
   safe pair and requires `autonomy.recovery_s` of continuous valid telemetry
   before resuming from a fresh baseline. A cool VR reading alone is not
   enough. Three incidents inside `autonomy.incident_window_s`, any new alert
   at the safe pair, or persistent instability switches to **intervention
   required** instead of retrying forever. Without a safe pair, the v1.6.4
   manual-restart latch remains. Watchdogs stay active in every state.

**Legacy compatibility**: `"performance": {"policy": "legacy"}` retains the
pre-1.6.4 single-sample probe and its outside-probe voltage-support path.
It is not the default and does not provide the new protective latch.

**When to use**: you want the highest measured **average** hashrate, not a
flat instantaneous graph, and you accept the corresponding power draw. This
does not optimise J/TH. The search is local: it does not discover new
higher-voltage operating points unless they are already curve-proven, so it
does not claim a global maximum.

**Key parameters**:

```json
{
  "mode": "climb",
  "performance": {
    "policy": "windowed",
    "window_s": 300,
    "min_samples": 5,
    "min_gain_ratio": 0.0,
    "require_smoothed": true
  },
  "safe": {"frequency": 525, "coreVoltage": 1150},
  "autonomy": {
    "enabled": true,
    "recovery_s": 1800,
    "max_incidents": 3,
    "incident_window_s": 3600,
    "retry_s": 60
  },
  "tuning": {
    "freq_step": 25,
    "gh_per_mhz": 2.06,
    "climb_interval_s": 300,
    "settle_s": 90,
    "post_restart_settle_s": 300,
    "post_restart_healthy_samples": 2
  }
}
```

With the defaults, allow at least the 90 s settle plus the 300 s measurement
window before judging a pair. Shorter windows are faster but noisier. The
525/1150 safe pair above is only an example: validate the safe pair separately
on each card and never copy an overclocked optimum from another Bitaxe.

**Typical log output**:

```
bitaxe-new: baseline 825 MHz / 1260 mV: average 1659.0 GH/s over 21 samples/300.0s (1m)
bitaxe-new: accepted 850 MHz / 1260 mV: average 1659.0 -> 1680.0 GH/s
bitaxe-new: average 1634.0 GH/s vs best 1659.0 GH/s; no voltage support
bitaxe-new: restoring best measured pair 825 MHz / 1260 mV, then hold
```

### `thermal` - regulate around a target temperature

**Goal**: keep the chip at a configured temperature by adjusting the
frequency up or down.

**How it works**:

1. The tuner climbs (same as `climb`) while the chip is **cooler** than
   `thermal.target_temp` minus `thermal.hysteresis_c`.
2. When the chip is **hotter** than `target_temp` plus `hysteresis_c`,
   the tuner backs the frequency off.
3. The frequency therefore oscillates gently around the target without
   flapping, and adapts by itself to seasons and ambient temperature.

**When to use**: you want a stable chip temperature (quiet, summer, or a
miner in a confined space) rather than the absolute maximum hashrate.

**Key parameters**:

```json
{
  "mode": "thermal",
  "thermal": {
    "target_temp": 60,
    "hysteresis_c": 3
  }
}
```

`target_temp` must stay below `limits.max_temp`.

### `hold` - fixed settings, watchdogs only

**Goal**: keep the miner at a known-good frequency/voltage pair and never
change it, while the watchdogs still protect the hardware.

**How it works**:

1. At startup, the tuner applies the configured `start.frequency` and
   `start.coreVoltage` (or the miner's current settings if no `start` pair
   is given).
2. The tuner never climbs or adjusts voltage on its own.
3. All watchdogs remain active: overtemp, VR overtemp, overpower, 5V rail,
   frozen/low hashrate, silent domains and silent cores. A watchdog backoff
   still lowers the frequency; the tuner does not climb back up. A confirmed
   low-hashrate/domain fault can restart the miner after the configured
   consecutive checks.

**When to use**: you have manually benchmarked a pair and want to lock it,
or you want pure watchdog protection without any tuning.

**Key parameters**:

```json
{
  "mode": "hold",
  "start": { "frequency": 725, "coreVoltage": 1150 }
}
```

### `efficiency` - minimise J/TH (v1.4.3)

**Goal**: minimise energy per terahash (J/TH) instead of maximising
hashrate.

**How it works**:

1. A stable starting pair is measured for `efficiency.window_s` (with at
   least `efficiency.min_samples` samples). Stability compares average
   hashrate with the API's `expectedHashrate`, falling back to the linear
   `gh_per_mhz` model only when the API value is unavailable. An unstable
   baseline stops the search with an alert instead of exploring blindly.
2. From the best retained pair, untried neighbours are tested in this
   order: frequency minus `tuning.freq_step`, voltage minus
   `tuning.volt_step`, frequency plus the step, then voltage plus the
   step. Thus both downward and upward adjustments are possible, one
   parameter at a time.
3. A candidate must be stable and improve J/TH by the configured
   `efficiency.min_improvement_ratio` (default 2%). If an optional
   `efficiency.max_j_per_th` ceiling is configured, a stable candidate that
   newly satisfies the ceiling can also be accepted.
4. After a rejection, the best pair is applied again and a fresh
   measurement window must confirm its stability before another candidate
   is tried. Search stops at `efficiency.max_evaluations` or when no
   untried neighbour remains.
5. Safety actions, API outages and external setting changes reset the
   search. A failed or uncertain PATCH is not silently reinterpreted as a
   new external baseline.

**When to use**: electricity cost matters more than raw hashrate, or you
want the miner to run cooler and quieter at a lower voltage.

**Key parameters**:

```json
{
  "mode": "efficiency",
  "efficiency": {
    "window_s": 300,
    "min_samples": 3,
    "min_improvement_ratio": 0.02,
    "max_evaluations": 12,
    "max_j_per_th": null
  }
}
```

With power in watts and hashrate in GH/s:

```text
J/TH = power_w * 1000 / hashrate_ghs
```

For example, 11.2 W at 1236 GH/s is approximately 9.061 J/TH. Lower is
better. The controller averages power and hashrate over the window first,
then calculates the ratio from those two averages (it does not average
instantaneous ratios).

The search is deliberately **local and bounded**, not a guarantee of a
global optimum. The effective bounds are the per-miner `validated`
envelope when present, otherwise the outer `limits`. Set `"mode":
"efficiency"` only after choosing appropriate bounds for that miner.

Status JSON adds `measured.j_per_th` and an `efficiency` object containing
the controller state, best pair and J/TH, ceiling state, evaluation count,
sample count and last decision. Alert codes include `efficiency_baseline`,
`efficiency_accept`, `efficiency_ceiling`, `efficiency_ceiling_ok`,
`efficiency_hold`, `efficiency_unstable`, `efficiency_sensor_fault`,
`efficiency_apply_failed` and `efficiency_range`.

### Mode comparison

| | `climb` | `thermal` | `hold` | `efficiency` |
|---|---|---|---|---|
| Adjusts frequency | up and down | up and down | never (watchdogs only) | bounded search |
| Adjusts voltage | current/curve-proven only (windowed); support in legacy | same as `climb` | never | bounded search |
| Optimises | mean hashrate | temperature | nothing (fixed) | J/TH |
| Climbs back after a watchdog backoff | only after bounded safe-pair recovery, otherwise manual | same as `climb` | no | protective latch; otherwise resets search |
| Typical use | max average hashrate | stable temperature | locked pair, protection only | min energy per TH |

In every mode, the watchdogs (chip/VR temperature, power, 5V rail, frozen
and low hashrate, silent domains and silent cores) run before any tuning
decision. A safety action always wins over the mode's optimisation. The
`efficiency` controller keeps its own J/TH windows; the v1.6.4 performance
policy adds the protective latch but does not replace that J/TH objective.

## Configuration

See `config.example.json`. Key points:

| Field | Meaning |
|---|---|
| `miners[].ip` / `name` | address and label of each Bitaxe |
| `miners[].password` | AxeOS admin password, if you set one (Basic auth `:password`) |
| `miners[].mode` | `climb`, `thermal` (target temperature), `hold` or `efficiency` (measured J/TH) |
| `miners[].validated` | optional per-miner search envelope: `min_frequency`, `max_frequency`, `min_core_voltage`, `max_core_voltage`; omitted bounds inherit `limits`; requires an in-envelope `safe` pair |
| `hard_envelope` | global generic maxima `max_frequency` 900, `max_core_voltage` 1300, `max_vr_temp` 85; higher per-miner maxima are clamped to these values with a visible warning |
| `log_level` / `log_file` | log verbosity (`INFO`, `DEBUG`...) and file path (see [Logs](#logs)) |
| `thermal.target_temp` | chip temperature the `thermal` mode regulates around (must stay below `limits.max_temp`) |
| `thermal.hysteresis_c` | dead-band around the target (no flapping) |
| `performance.policy` | `windowed` (default, v1.6.4 mean-GH/s windows and protective latch) or `legacy` (pre-1.6.4 algorithm) |
| `performance.window_s` | complete measurement window per baseline/candidate/restore (default 300 s) |
| `performance.min_samples` | minimum samples in each performance window (default 5, minimum 2) |
| `performance.min_gain_ratio` | required relative mean-GH/s gain; `0.0` accepts any strictly higher comparable mean (default `0.0`) |
| `performance.require_smoothed` | require `hashRate_1m`/`hashRate_10m`; instantaneous `hashRate` is not accepted when true (default `true`) |
| `autonomy.enabled` | allow bounded recovery using the explicit per-miner `safe` pair; requires `performance.policy: "windowed"` (default: on only when a safe pair exists) |
| `autonomy.recovery_s` | continuous valid, stable telemetry required at the safe pair before resume (default 1800 s) |
| `autonomy.max_incidents` / `incident_window_s` | incident count that requires intervention inside the sliding window (defaults 3 / 3600 s) |
| `autonomy.retry_s` | delay between failed safe-pair PATCH attempts; alerts never trigger a retry loop (default 60 s) |
| `efficiency.window_s` | measurement window per baseline/candidate/restore (default 300 s) |
| `efficiency.min_samples` | minimum samples in that window (default 3) |
| `efficiency.min_improvement_ratio` | required relative J/TH improvement (default 0.02, meaning 2%) |
| `efficiency.max_evaluations` | maximum measured candidate evaluations per search (default 12) |
| `efficiency.max_j_per_th` | optional J/TH ceiling; `null` disables it (default `null`) |
| `hashrate_watchdog.enabled` / `domains_enabled` | enable low-hashrate and `hashrateMonitor` domain checks in every mode (both default `true`) |
| `hashrate_watchdog.low_ratio` | confirmed restart threshold versus `expectedHashrate` (default `0.80`) |
| `hashrate_watchdog.near_zero_ratio` | at or below this fraction, treat the sample as pool/pause/boot-related and do not restart (default `0.10`) |
| `hashrate_watchdog.confirm_checks` | consecutive samples required for the same fault (default `5`) |
| `hashrate_watchdog.startup_grace_s` | daemon/API-recovery and miner-uptime restart grace (default `300` s) |
| `hashrate_watchdog.restart_cooldown_s` | shared delay between low-hashrate/domain restarts (default `21600` s, 6 h) |
| `history_enabled` / `history_dir` | enable daily JSONL telemetry and choose its directory (default `true`, `<status_dir>/history`) |
| `history_retention_days` | number of UTC-daily files to keep per miner (default `30`) |
| `limits.max_power_w` | per-miner power cap, **default 40 W** |
| `limits.max_core_voltage` | outer voltage ceiling for tuning, default **1300 mV**; set a lower per-miner value or `validated` envelope for normal operation |
| `limits.max_vr_temp` / `vr_temp_margin_c` | VR hard ceiling **85 °C** and soft margin **5 °C**, so gradual backoff starts at **80 °C** by default |
| `limits.temp_margin_c` / `vr_temp_margin_c` / `power_margin_w` | soft margins before the corresponding hard ceiling (defaults 3 °C / 5 °C / 2 W; `0` disables one) |
| `limits.input_margin_v` | optional low-rail soft margin in volts above `min_input_v` (default `0`, disabled); hard rail violations always back off immediately |
| `safe.frequency` / `safe.coreVoltage` | optional per-miner fallback pair; both must be set together and stay inside the configured limits; mandatory and inside `validated` when that envelope is present |
| `safe.on_exit` / `safe.on_unreachable` | enable the fallback on clean shutdown and/or after a sustained API outage (both default `false`) |
| `safe.unreachable_after_s` | outage delay before the first safe attempt and between retries (default 300 s) |
| `tuning.gh_per_mhz` | expected scaling (BM1370 ≈ 2.06 GH/s per MHz) |
| `tuning.settle_s` | minimum dwell between voltage/frequency corrections and before judging a frequency probe (default 90 s) |
| `tuning.climb_progress_enabled` | legacy single-sample probe gain measurement; not used by the windowed policy (default `true`) |
| `tuning.climb_min_gain_ratio` | legacy minimum relative hashrate gain (default `0.01`, 1%); use `performance.min_gain_ratio` in windowed mode |
| `tuning.post_restart_settle_s` / `post_restart_healthy_samples` | post-restart settle and consecutive healthy samples required before tuning (defaults 300 s / 2); AxeOS must also report the intended frequency/voltage pair |
| `tuning.max_ceiling_backoffs` | frequency drops at the voltage ceiling before alerting and holding (default 3) |
| `tuning.curve_enabled` | learn and reuse the per-chip voltage curve (default true) |
| `tuning.curve_divergence_gap_mv` | voltage above the proven curve that triggers a divergence drop, 0 disables (default 60) |
| `tuning.reject_rate_warn_pct` | interval share-rejection rate that flags instability, 0 disables (default 1.5 %) |
| `tuning.reject_min_shares` | minimum shares in an interval before judging the rejection rate (default 5) |
| `tuning.hang_confirm_readings` | rapid raw readings confirming a hang before restart, 1 disables (default 10) |
| `tuning.hang_confirm_interval_s` | gap between hang-confirmation readings (default 2 s) |
| `corewatch.num_cores` | ASIC core count; **auto-derived from `ASICModel`** if omitted (BM1370 → 128, BM1366 → 112, BM1368 → 80, BM1397 → 168) |
| `corewatch.min_silent_run` | contiguous silent cores that trigger a backoff (default 16) |
| `api.timeout_s` / `api.retries` / `api.retry_sleep_s` | HTTP client behaviour towards the miners (defaults 10 s / 3 / 2 s); raise the timeout on a slow link |
| `corewatch.max_backoffs` | backoffs before alerting and holding (default 3) |
| `corewatch.core_restart_cooldown_s` | minimum delay between two silent-core restarts (default 1800 s) |
| `alert.webhook_url` | optional POST target (JSON payload) for alerts |

### Autonomous recovery (v1.7.0)

Autonomy never chooses a frequency or voltage. It can only apply the `safe`
pair explicitly configured and validated for that miner. On a new protective
hold it returns to that pair, then requires all of the following on every
sample for `recovery_s`: the reported pair still matches `safe`, temperature,
VR, power and rail telemetry are finite, smoothed hashrate is positive, and no
watchdog action, rejected-share instability, adjustment or API outage occurs.
Any interruption restarts the stable period.

After the stable period, the old best pair and partial windows are forgotten;
the tuner resumes from a fresh baseline. The third incident inside the sliding
window, an alert while already at the safe pair, repeated failure to apply the
safe pair, or continuous instability for `recovery_s` enters `intervention`.
This state does not keep patching or restarting automatically. Inspect the
miner before deliberately restarting the tuner. Configurations without a safe
pair keep the v1.6.4 manual latch, and `autonomy.enabled: true` is rejected
with the legacy performance policy.

### Automatic clamping of outer maxima (v1.6.3)

Only `miners[].limits.max_frequency`, `max_core_voltage` and `max_vr_temp`
are clamped when they exceed `global.hard_envelope`. Each correction names
the miner and field and shows the configured and effective values, for
example:

```text
config warning: miners[0] (bitaxe-old, 192.168.1.20): limits.max_vr_temp clamped from 86 °C to 85 °C by global.hard_envelope.max_vr_temp
```

Warnings are printed by `--dry-run` and `--status`, and written to the daemon
log. The dry-run also prints the effective limits. The JSON file is **not
rewritten**, so the warning remains visible on the next load instead of
silently changing the saved configuration.

Minima, `start`/`safe` pairs, explicit `validated` bounds, other limits and
the global envelope are never rewritten automatically. Missing `validated`
bounds inherit the clamped limits. After clamping, minimum/maximum ordering
and the `start`, `safe` and `validated` relationships are checked again; an
inconsistent configuration is still rejected rather than silently corrected.

Keep the real `config.json` local: `.gitignore` excludes it together with
logs, status, snapshots, curves, history, virtualenvs and Python bytecode.
Only the credential-free `config.example.json` is intended for publication.

Without `validated`, startup preserves the legacy behaviour: the tuner
**adopts the miner's current settings** as its baseline, unless
`restore_on_start` is set. With `validated`, an actual pair outside the
envelope is never adopted: the tuner applies the configured `safe` pair and
raises `validated_range`. This check runs at startup and on every sample, so
an external benchmark or manual tool that reapplies a bad pair is corrected
repeatedly. An external pair **inside** the envelope is adopted as the new
baseline after the apply dwell, rather than being reset to the safe pair;
the normal watchdogs and selected tuning mode still apply.

`start`, `safe`, restored snapshots and every target sent by the tuner are
kept inside the envelope. The envelope is a configurable **search boundary**,
not proof that every pair in it is stable 24/7: rehearse with `--no-apply`,
then supervise a longer run with CoreWatcher and the 5V rail visible.

## Soft margins, validated envelope and safe preset (v1.4.1)

Hard limits remain immediate and take priority. Before reaching them, the
tuner can back off progressively:

- `limits.temp_margin_c` (default `3`): starts lowering frequency when the
  ASIC temperature enters the margin below `limits.max_temp`;
- `limits.vr_temp_margin_c` (default `5`): same behaviour below
  `limits.max_vr_temp`;
- `limits.power_margin_w` (default `2`): same behaviour below
  `limits.max_power_w`.
- `limits.input_margin_v` (default `0`): starts a gradual backoff when the
  5V input enters the configured band above `min_input_v` (for example,
  `0.1` with a 4.8 V minimum starts at 4.9 V). A reading outside
  `min_input_v`/`max_input_v` bypasses the dwell and backs off immediately.
  A missing or invalid rail sensor raises `sensor_fault`; its rail watchdog
  is inactive until a valid reading returns.

Set a margin to `0` to disable it. A soft margin only lowers frequency; it
never raises voltage. Between two soft backoffs, the normal `settle_s` dwell
applies: climbing is held, but hang, thermal and silent-core watchdogs keep
running. Hard ceilings bypass that dwell.

After any successful protective restart, v1.6.2 does not resume from the
failed pair. On the first API response it applies the configured `start`
pair, then blocks tuning for `post_restart_settle_s` plus the required
consecutive healthy hashrate samples. The frozen-hashrate restart detector is
also suppressed during this recovery hold so identical boot samples cannot
cause a restart loop. Thermal and other hard safety protections remain active.
A failed start-pair PATCH is retried while tuning stays blocked.

The `safe` preset is **opt-in and per miner**, except that it is mandatory
when `validated` is configured. Never infer it from current or start
settings, which may be overclocked, and never copy a pair from another Bitaxe
without validating it on the target machine. Start conservatively, check
stability and temperatures, then enable the desired triggers. In
`config.example.json`, `bitaxe-old` uses `climb`, an initial 400–875 MHz /
1150–1210 mV search envelope and a 525/1150 fallback; `bitaxe-new` keeps its
optional triggers disabled. The 875/1210 ceiling is only an initial search
boundary, **not a 24/7 validation**:

```json
{
  "miners": [
    {
      "name": "bitaxe-old",
      "ip": "192.168.1.20",
      "mode": "climb",
      "start": { "frequency": 525, "coreVoltage": 1150 },
      "validated": {
        "min_frequency": 400,
        "max_frequency": 875,
        "min_core_voltage": 1150,
        "max_core_voltage": 1210
      },
      "limits": {
        "min_frequency": 400,
        "max_frequency": 900,
        "min_core_voltage": 1000,
        "max_core_voltage": 1300,
        "max_temp": 66,
        "max_vr_temp": 85,
        "max_power_w": 40,
        "temp_margin_c": 3,
        "vr_temp_margin_c": 5,
        "power_margin_w": 2,
        "min_input_v": 4.8,
        "max_input_v": 5.5,
        "input_margin_v": 0.1
      },
      "safe": {
        "frequency": 525,
        "coreVoltage": 1150,
        "on_exit": true,
        "on_unreachable": false,
        "unreachable_after_s": 300
      }
    }
  ]
}
```

- `safe.on_exit`: on a clean stop (`SIGTERM`/`SIGINT`, including
  `systemctl stop`), the daemon tries to apply the pair before exiting. The
  supplied systemd unit allows `TimeoutStopSec=120` for this best-effort
  PATCH. A crash, `SIGKILL`, power loss or a frozen host cannot run this
  code; the ESP-Miner firmware protections remain the last line of defence.
- `safe.on_unreachable`: after `safe.unreachable_after_s` seconds without a
  valid API snapshot, the daemon tries the safe pair. If the PATCH fails, it
  retries after the same delay. This is best-effort: if the miner API is
  unreachable, the safe PATCH can fail too.
- `safe.frequency` and `safe.coreVoltage` must be set together and remain
  inside the configured frequency/voltage limits and, when present, inside
  `validated`. Enabling either trigger without a pair is rejected by config
  validation.

New alert codes: `overtemp_margin`, `vr_overtemp_margin`, `overpower_margin`,
`input_voltage`, `input_voltage_margin`, `validated_range`, `safe_mode` and
`safe_mode_failed`. Status JSON exposes `safe_configured`, `safe_mode`,
`validated_configured` and `validated_range`. With `--no-apply`, margin,
envelope and safe decisions are only logged; no PATCH, restart or webhook is
sent.

If every tuner thread dies, the main process exits non-zero so systemd's
`Restart=on-failure` can relaunch it. If only one miner thread dies, the
other miners keep running and a `tuner_died` alert is emitted.

## Low hashrate, silent domains and history (v1.6.0)

The `hashrate_watchdog` section is per miner and runs in **all four modes**.
It uses `hashRate_1m`/`hashRate_10m` and `expectedHashrate` in GH/s. The
instantaneous `hashRate` is used only when no smoothed field exists. A valid
firmware `expectedHashrate` is mandatory for either low-hashrate or domain
restart: unlike tuning/efficiency, these protective checks never substitute
the configurable `gh_per_mhz` model, so a calibration error cannot reboot a
healthy miner. Without that field, their state is `expected_unavailable`.

Each cycle runs the protective checks in a fixed order: safety, hang,
thermal-mode band, silent cores, then the low-hashrate/domain watchdog. The
targeted backoffs therefore still run while the hashrate is merely suspect
(silent cores and heat are frequent causes of a low hashrate), and the
watchdog pauses tuning on the same sample instead of masking a cheaper fix.

- A sample below `low_ratio` (default 80% of expected) pauses tuning
  immediately, but does not restart on its own. `confirm_checks` consecutive
  low samples (default 5) are required before `low_hashrate_restart`.
- `hashrateMonitor.asics[].domains` is checked separately. The same
  ASIC/domain zero signature must persist for `confirm_checks` samples before
  `silent_domains_restart`. Hash domains are not core IDs and this check does
  not replace the WebSocket CoreWatcher. An entirely zero monitor is treated
  as inconclusive rather than proof that every domain died; a dead ASIC remains
  detectable when another ASIC still has positive domains.
- Readings at or below `near_zero_ratio` (default 10% of expected), a true
  `miningPaused`, missing/invalid telemetry, daemon startup, API recovery and
  miner `uptimeSeconds` below `startup_grace_s` do not trigger these restarts.
  Pause and near-zero samples still block tuning while the situation is
  ambiguous.
- `restart_cooldown_s` (default 21600 s, 6 h) suppresses further
  low-hashrate/domain restarts. Any successful hang/core/hashrate restart also
  feeds the boot grace and cooldown used by these two watchdogs; the older
  hang and CoreWatcher restart policies keep their own confirmations and
  cooldowns. A persistent fault raises `*_persist` and asks for a manual check
  instead of reboot-looping. A restart is not proof of a hardware fault: an
  unstable overclock can produce the same telemetry.

If `hashrateMonitor` is absent or malformed, domain detection stays
inconclusive and the independent low-hashrate check still works. Set
`domains_enabled` or `enabled` to `false` to disable the corresponding check.
Status JSON exposes counts, the current domain signature, grace/cooldown
remaining and the last watchdog state under `hashrate_watchdog`.

Telemetry history is enabled by default. Each miner appends to
`history_dir/<miner>.YYYY-MM-DD.jsonl`, using UTC dates. The default directory
is `<status_dir>/history`, and `history_retention_days` defaults to 30. Records
include target/actual settings, smoothed and expected hashrate, temperatures,
power, share counters, hash domains, CoreWatcher and watchdog state. They are
built field by field from a whitelist: the full API payload is never dumped,
so `stratumURL`, `stratumUser`, passwords, pool details, wallets and tokens are
not written. Set `history_enabled` to `false` to disable history. Retention
is isolated by miner: a writer only prunes its own dated JSONL files and
cannot delete another miner's history in a shared directory. A history write
failure is logged and retried without stopping the tuner.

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
  config root; rotated automatically (5 MB × 3 backups)
- **Under systemd** (stderr is captured by journald):
  `journalctl -u bitaxe-autotune -f`
- **Live state per miner**: `./status.sh` for a short French summary,
  `python -m bitaxe_autotune.main --status-json` for full JSON, or the raw
  `status/<miner>.json` files

## Status & alerts

- `status/<miner>.json`: live snapshot (targets, measured hashrate/temps,
  instantaneous J/TH, efficiency search state, core health, backoff count).
  `--status` renders a short French summary; `--status-json` retains the full
  JSON. v1.6.2 adds `effective_limits` and `climb_progress`. v1.6.4 adds
  `performance` windows, best pair and protective hold. v1.7.0 adds
  `autonomy`: `normal`, `recovery`, `intervention` or `disabled`, incident
  count, safe-pair state and approximate recovery time remaining.
- `snapshots/<miner>.json`: last-known-good settings.
- Alerts (throttled per event type): unreachable API (the status file then
  shows `"state": "unreachable"` instead of stale values), overtemp,
  overvoltage, frozen hashrate, **silent cores**, silent cores persisting,
  cores recovered, not scaling at the voltage ceiling, invalid sensor
  readings (`sensor_fault`), soft-margin backoffs, 5V rail violations,
  out-of-envelope settings (`validated_range`), safe-preset success or
  failure, no-progress climb holds (`climb_no_progress`), post-restart restore
  and recovery (`post_restart_restore`, `post_restart_restore_failed`,
  `post_restart_healthy`), tuner thread died (the other miners keep running). Efficiency
  mode adds baseline, acceptance, ceiling, hold, instability, sensor, range
  and PATCH-failure events. Windowed performance adds `performance_baseline`,
  `performance_accept`, `performance_reject`, `performance_unstable`,
  `performance_incomparable`, `performance_restored_hold`,
  `performance_pair_mismatch` and `performance_apply_failed`. Autonomous
  recovery adds `autonomy_safe`, `autonomy_safe_failed`, `autonomy_resumed`
  and `autonomy_intervention`. Status and snapshot files are written
  atomically.

### Webhook formats (Discord, Telegram, generic)

One single `alert.webhook_url` setting; the payload format adapts to the
target automatically:

- **Discord**: paste your channel webhook URL
  (`https://discord.com/api/webhooks/...` - created in *Channel Settings →
  Integrations → Webhooks*). Alerts arrive as readable messages with an
  emoji per event type, e.g. `🔥 bitaxe-old - chip 70°C, backing off
  frequency [overtemp]`.
- **Telegram**: `https://api.telegram.org/bot<TOKEN>/sendMessage?chat_id=<CHAT_ID>`
  (token from @BotFather, chat id from `getUpdates`). The `chat_id` query
  parameter is moved into the request body automatically.
- **Anything else**: the generic JSON payload (`miner`, `code`, `level`,
  `message`, `data`, `ts`), e.g. for your own receiver or a service like
  healthchecks.io.

No webhook is sent in `--no-apply` mode, so a rehearsal never spams your
channel.

## Offline analyzer

`tools/parse_log.py` performs the same silent-core analysis on a raw log
extract (no daemon needed):

```bash
python3 tools/parse_log.py bitaxe-log.txt --num-cores 128
```

Prints an independent report for each observed ASIC: usable result count,
active cores, busiest cores, largest contiguous silent run and a DEGRADED /
OK / INCONCLUSIVE verdict. Activity on one ASIC cannot mask a silent block
on another. Low-traffic captures stay inconclusive. Exit codes are 0 when
all observed ASICs are OK, 1 for a degraded ASIC, and 2 when no usable
result exists or any observed ASIC is inconclusive.

For a one-shot live diagnostic only when a core problem is suspected:

```bash
python3 -m bitaxe_autotune.main --core-test 192.168.1.21 --test-duration 300
```

This listens for 300 s and reports active/silent core IDs. It is optional, is
not part of normal startup, and a HEALTHY result does not validate an
overclocked frequency/voltage pair for continuous use.

## Tests

```bash
python3 -m unittest discover -s tests -v     # 335 unit tests
python3 tools/sim_e2e.py                    # 20 end-to-end phases
```

Unit tests cover the core watcher (including a real-world 64-silent-core
case), deterministic multithreaded `add`/`health`/`reset` regression tests,
real single-line `Core: core_id/small_core_id` log parsing, per-ASIC
attribution, coretest bounds, low-traffic/no-result inconclusive exits and
proof that an expired window cannot be reported as a recovery. They also
cover thermal-mode decisions, hang detection (frozen hashrate,
frozen 0 GH/s), sensor fail-safe, `--no-apply`, core-count autodetection,
config validation, soft margins, safe presets, validated envelopes, external
setting changes, input-rail protection and daemon exit behaviour. v1.6.2 tests
prove flat-hashrate revert without a voltage spiral, productive-probe
continuation, post-restart restore/healthy holds and reported-pair mismatch
recovery, generic envelope limits, and VR backoff at 80/85 °C. v1.6.3 tests
prove clamping of all three outer maxima, nominative dry-run/log warnings,
unchanged unrelated settings, custom global envelopes and post-clamp
consistency checks. The v1.6.4 suite covers full-window eligibility, explicit
smoothed sources, invalid/pair-mismatched samples, comparable durations,
higher-but-variable averages, lower-average restore/hold, the real New 81 °C
VR sequence, Old 900/1190 rejected shares without 1210 mV support, protective
latches surviving cool readings and restarts, failed restores, status fields,
configuration validation and explicit legacy dispatch. The v1.7.0 suite covers
safe-pair opt-in, legacy incompatibility, continuous-stability reset, bounded
PATCH retries, third-incident intervention, alerts at the safe pair, persistent
invalid telemetry, fresh-baseline resume, French/JSON status and zero-I/O
`--no-apply`. The efficiency suite covers the J/TH formula and units, averaged windows,
`expectedHashrate` priority and fallback, stable/unstable baselines,
downward frequency and voltage candidates, acceptance, rejection and restore,
optional ceilings, invalid measurements, bounds, evaluation limits, reset
behaviour, uncertain PATCHes, status and configuration validation. Watchdog
tests cover all four modes, consecutive confirmations, startup/API/pause and
near-zero guards, domain signatures, restart cooldowns and persistence,
mandatory firmware `expectedHashrate` for protective restarts, and
all-zero/stale monitor handling. Offline-analyzer tests prove per-ASIC
isolation and inconclusive exit codes. History tests cover UTC rollover,
per-miner retention isolation, write failures and proof that
pool/wallet/token fields are not persisted. Wizard tests cover the automatic
dry-run, custom output paths, failure propagation, `--scan-only`, defaults and
proof that no daemon tuner is started.

`tools/sim_e2e.py` runs a real `MinerTuner` thread against a fake AxeOS HTTP
server: overtemp backoff, four measured-gain climbs on cooldown, one restart
on frozen hashrate followed by explicit 525/1150 restoration and recovery
hold, status file, tuning freeze on an invalid chip-temp sensor, a `--no-apply`
rehearsal that sends zero PATCH, a soft-margin backoff at 64 °C, a clean
shutdown whose last PATCH is the configured safe preset, rejection of
900/1210 at startup and after an external change, a soft 5V-margin backoff,
a synthetic J/TH reject/restore/accept run, secret-free history, the real
`[288,0,313,289]` domain signature, and confirmed low-hashrate restarts in
both `hold` and `efficiency` modes. Phases 15-19 run the default windowed
policy against pair-specific synthetic means: higher-average acceptance,
lower-average restore/hold, New's 81 °C VR backoff remaining latched after
cooldown, Old's rejected-share point producing no 1210 mV support PATCH, and
a windowed `--no-apply` run producing zero PATCH/restart requests. Phase 20
runs a real tuner thread through a VR incident, explicit 525/1150 safe-pair
recovery, continuous valid telemetry and automatic resume from a fresh
baseline.

## Changelog

### 1.7.0
- **Simple autonomous recovery**: an explicit per-miner `safe` pair enables a
  bounded return to safety after a protective hold. Continuous valid telemetry
  for 1800 s is required before automatic resume; any interruption restarts
  that period
- **No retry loop**: the third incident in 3600 s, an alert at the safe pair,
  repeated safe-PATCH failure or persistent instability enters `intervention`.
  The old best pair is forgotten on resume, so the incident point is never
  blindly restored. Without a safe pair, the v1.6.4 manual latch remains;
  legacy performance policy cannot enable autonomy
- **Everyday commands**: `start.sh`, `stop.sh` and `status.sh` cover normal
  use. `--status` now prints a short French summary and `--status-json`
  preserves the full JSON. Core tests remain optional diagnostics
- **Verification**: 335 unit tests and 20 offline E2E phases pass, including
  safe-pair recovery and fresh-baseline resume. These are simulated results,
  not validation on physical BM1370 hardware

### 1.6.4
- **Default windowed mean-hashrate policy**: `climb` and `thermal` now compare
  complete, equivalent `hashRate_1m`/`hashRate_10m` windows by arithmetic mean
  GH/s. A pair must remain actually applied after settle, with valid safety
  telemetry and no adjustment, outage, restart or protective action during
  the window. Instantaneous hashrate may vary; a higher average can win
- **No support spiral**: the new path has no voltage-support branch. Frequency
  candidates use the current voltage or a curve-proven voltage. A worse mean
  restores the best measured pair, re-measures it, then latches
- **Protective latch**: thermal/VR/power/rail backoffs, silent cores, confirmed
  low-hashrate/domain faults, rejected-share instability and protective
  restarts block automatic climb/support. Cool readings do not release the
  latch; manual tuner restart after inspection is required. Watchdogs remain
  active. The alerting pair is never automatically restored
- **Explicit compatibility**: `performance.policy: "legacy"` preserves the
  pre-1.6.4 algorithm. Windowed is the default when the section is omitted.
  The configuration wizard and example now write the section explicitly
- **Observable measurements**: logs and status expose window source, duration,
  sample count, mean/min/max, best pair/mean, candidate, unstable pair, hold
  and reason. Best measurements are process-local, not blindly persisted
- **Verification**: 314 unit tests and 19 offline E2E phases pass, including
  the real New 81 °C sequence, Old 900/1190 without 1210 mV support, failed
  restore, incompatible sources, invalid telemetry and zero-I/O `--no-apply`.
  These are offline results, not BM1370 hardware validation or a guarantee of
  bug-free operation. Rehearse with `--no-apply`, then use a supervised active
  test before leaving the daemon unattended

### 1.6.3
- **Automatic outer-maximum clamping**: per-miner `max_frequency`,
  `max_core_voltage` and `max_vr_temp` above `global.hard_envelope` are
  reduced to the applicable ceiling instead of preventing the daemon from
  loading. Defaults remain 900 MHz / 1300 mV / VR 85 °C, with soft VR
  backoff at 80 °C
- **Visible, non-silent corrections**: every clamp identifies the miner,
  field, configured value and effective value. Warnings appear in dry-run,
  status and daemon logs; the saved JSON is not rewritten
- **Post-clamp consistency**: minima, start/safe pairs and validated
  envelopes are checked against the effective limits. Only the three outer
  maxima are clamped; explicit validated bounds and all other settings are
  left unchanged, and inconsistent configurations are still rejected
- **Verification**: 292 unit tests and 14 offline E2E phases pass, including
  dry-run/log warning visibility and post-clamp inconsistency cases. These
  are offline results, not BM1370 hardware validation or a claim of
  bug-free operation

### 1.6.2
- **Measured climb progress replaces blind climbing**: each tuner-initiated
  frequency step gets a full settle window and is compared with the previous
  settled hashrate. A stable gain of at least 1% is kept; a flat, regressing
  or unstable probe restores the best stable pair and latches `climb_no_progress`.
  Voltage support cannot rescue that unproductive probe
- **Protective restart recovery**: the configured start pair is restored on
  the first API response, then tuning waits for a fresh settle and two healthy
  samples. External-pair adoption is suspended during the hold and AxeOS must
  report the intended pair; a mismatch rearms restoration. Adoption, hang
  handling and protective restart checks are gated during the hold to prevent
  boot-sample restart loops, while hard safety protections remain active and
  can lower the recovery target
- **CoreWatcher thread safety**: an `RLock` now protects the event deque,
  pending degraded set and core-count updates across LogStream and tuner
  threads. A deterministic real-thread regression reproduces the old
  `deque mutated during iteration` failure on v1.6.1
- **Generic BM1370 envelope**: defaults are 900 MHz, 1300 mV and VR 85 °C,
  with the existing 5 °C soft margin starting at 80 °C. Per-miner maxima can
  be lower; higher values are rejected unless `global.hard_envelope` is
  deliberately changed. Dry-run and status now show voltage/VR limits and
  climb-progress state
- **Verification**: 284 unit tests and 14 offline E2E phases pass. The E2E
  productive phase requires four real-gain climbs and the restart phase
  requires exactly one restart plus 525/1150 restoration. Regression tests
  fail on v1.6.1 with the original deque race and a 900 MHz / 1240 mV
  no-gain voltage bump. These are offline results, not BM1370 hardware
  validation or a claim of bug-free operation

### 1.6.1
- **CoreWatcher recovery evidence preserved across a quiet window**: a
  degraded ASIC is now kept pending until it produces a conclusive clean
  window. An expired, low-traffic or missing-traffic interval no longer
  erases the incident, so a later real recovery is still reported and the
  silent-core backoff budget can be reset. A clean ASIC cannot mask another
  ASIC that remains pending, inconclusive or absent
- **Protective checks no longer starved by a hashrate suspicion**: a
  silent-core or thermal-mode backoff is evaluated **before** the
  low-hashrate watchdog. The suspicion used to return early and skip both,
  so the cheap targeted fix was blocked for as long as the hashrate stayed
  low, even though silent cores or heat are often its cause. The hashrate
  watchdog still runs on the same sample, still pauses tuning and still
  restarts on confirmed faults; only the ordering changed
- **Monotonic timers no longer start at 0.0**: `time.monotonic()` counts
  from boot, so a freshly booted host looked like it had just climbed and
  just restarted. The first climb (up to `climb_interval_s`) and a
  silent-core restart (up to `core_restart_cooldown_s`) were suppressed for
  no reason after a reboot. Initialised to a sentinel that is always in the
  past, and the tests no longer rely on `_last_climb = 0`, which passed only
  when the host uptime was already above the interval
- **Validation**: 268 unit tests and 14 offline end-to-end phases; the
  example configuration and dry-run remain unchanged

### 1.6.0
- **Real ESP-Miner core-log format fixed**: `Core: X/Y` means
  `core_id/small_core_id`; Y is not a total core count. Core reporting is
  isolated per ASIC and invalid/out-of-range coretest hits are ignored.
  BM1370 remains at 128 core IDs. Hash domains from `hashrateMonitor` are a
  separate detection level and are never substituted for core IDs
- **Low-hashrate and silent-domain watchdogs**: active in all four modes,
  with 80% low / 10% near-zero ratios, five consecutive confirmations,
  startup/API/`miningPaused` guards and a 6 h restart cooldown. Suspicion
  blocks tuning; persistent faults alert instead of reboot-looping. Successful
  hang/core/hashrate restarts feed the new watchdogs' grace and cooldown,
  while the older hang/CoreWatcher policies retain their own timing
- **Protective restart safeguards**: low-hashrate/domain restarts require
  the firmware's raw, valid `expectedHashrate`; the linear tuning model can
  no longer trigger them alone. An entirely zero monitor is inconclusive
  rather than proof that every domain died
- **Diagnostic correctness**: the offline analyzer reports and judges each
  ASIC independently. Low-traffic/no-result core tests return INCONCLUSIVE
  instead of a suspicious verdict, one healthy ASIC cannot hide an
  inconclusive one, and an expired/low-traffic CoreWatcher window cannot be
  announced as a recovery or reset the backoff budget
- **Secret-free persistent history**: per-miner UTC-daily JSONL files,
  isolated 30-day retention and an explicit telemetry whitelist. Full API
  payloads, stratum URLs, pool credentials, wallets and tokens are never
  written; one miner's retention cannot prune another miner's files
- **Efficiency stability**: uses averaged API `expectedHashrate` when
  available, with the historical linear `gh_per_mhz` fallback
- **Validation**: 260 unit tests and 14 offline end-to-end phases; example
  configuration, wizard defaults, status/alerts and documentation synchronized

### 1.5.0
- **Full code review after the 1.4.5 feature drop** (learned curve,
  flatline confirmation, rejection watchdog, `--core-test`). Five bugs
  found and fixed, with regression tests:
  - **Inverted failure semantics in the learned curve (major)**: after a
    failure at V, the curve refused confirmations ABOVE V (which can be
    stable) and accepted confirmations BELOW V (undervolted). Physics is
    the other way round: `confirm` now rejects `volt <= fail_at`,
    `mark_unstable` tracks the HIGHEST failed voltage and invalidates
    points at or below a failure, `volt_for` ignores points at or below
    `fail_at`
  - **Divergence correction could PATCH the same pair every cycle
    forever** when the start-voltage floor sat above the curve point:
    the gap is now measured against the voltage actually applied, and
    no action is taken when the floor prevents a sufficient drop
  - **`mark_unstable` in the silent-core path ran after the voltage
    revert**, marking the wrong pair: it now marks the pair actually
    running when the cores died
  - **An unwritable curve directory crashed the daemon at startup**:
    curve init is now defensive (OSError → curve disabled, daemon
    starts)
  - **`--core-test` core-count calculation reviewed**: superseded in 1.6.0
    after source verification showed that the log's Y field is
    `small_core_id`, not a total; the earlier `max(Y, highest core + 1)`
    heuristic was therefore incorrect
- **API field names fixed (critical)**: ESP-Miner's `/api/system/info`
  exposes the smoothed hashrates as `hashRate_1m` / `hashRate_10m` (with an
  underscore) and the chip model as `ASICModel`. The tuner previously read
  `hashRate1m` / `asicModel`, which do not exist: it silently fell back to
  the very noisy instantaneous `hashRate` and never auto-detected the core
  count. This caused false instability detections and endless frequency
  backoffs down to the configured minimum. Both spellings are now accepted,
  with the real ESP-Miner names preferred
- **Core counts corrected** (from the ESP-Miner source): BM1366 = 112,
  BM1368 = 80, BM1370 = 128, BM1397 = 168. The previous wrong values caused
  false silent-core alerts on Supra (BM1368) and missed detection on
  BM1366/BM1397
- **Voltage follows frequency on backoff**: every frequency backoff now also
  reduces the core voltage by one `volt_step` toward the start voltage.
  Previously the voltage only ever went up in climb/thermal modes, which
  wasted power at reduced frequencies (the "400 MHz / 1300 mV" state)
- **Miner restart on persistent silent cores**: when a contiguous block of
  cores stays silent after `max_backoffs` frequency backoffs, the tuner now
  restarts the miner (field reports show only a reboot recovers such cores).
  Rate-limited by `corewatch.core_restart_cooldown_s` (default 1800 s) to
  avoid restart loops; a `silent_cores_restart` alert is emitted, and the
  legacy `silent_cores_persist` alert fires only inside the cooldown
- **`expectedHashrate` from the API**: the stability check now prefers the
  miner's own `expectedHashrate` field (it knows the real core count and
  architecture) over the configured linear `gh_per_mhz` model
- **Learned per-chip voltage curve** (`tuning.curve_enabled`, default on):
  every (frequency, voltage) pair that proves stable over a settle window is
  recorded in `curves/<miner>.json` and reused: a climb jumps straight to
  the proven voltage for the new frequency (one adjustment instead of three
  20 mV steps), a backoff drops straight to it (immediate power/heat cut),
  and a divergence correction drops inherited overvolts (voltage more than
  `curve_divergence_gap_mv` above the proven value while stable). Failed
  pairs are marked unstable and never suggested again. Only exact proven
  frequencies are used, no interpolation. The curve densifies over time and
  survives restarts
- **Flatline confirmation before hang restart**: after `hang_identical_reads`
  identical smoothed readings, the tuner takes `hang_confirm_readings` raw
  instantaneous samples (`hang_confirm_interval_s` apart) and only restarts
  if every sample is identical: a healthy miner's instantaneous hashrate
  always fluctuates, so identical raw values across ~20 s mean the miner is
  truly stuck, while any variation means it is merely very stable
- **Share-rejection watchdog**: more than `reject_rate_warn_pct` (default
  1.5 %) rejected shares in an interval (with at least `reject_min_shares`
  shares) means the chip computes invalid hashes, typically undervolted for
  the current clock. Emits a `reject_rate` alert and feeds the same
  voltage-support logic as the hashrate check
- **`--core-test IP` one-shot diagnostic**: listens to a miner's log stream
  for a fixed duration and reports which cores produced shares, without
  needing a config file (exit 0 healthy, 1 suspicious contiguous block,
  2 inconclusive). `python -m bitaxe_autotune.coretest 192.168.1.21`

### 1.4.4
- **Climb floor**: in `climb` mode, the tuner never backs off below the
  starting frequency (`start.frequency`, default 525 MHz for Bitaxe). At the
  floor, it reduces the core voltage toward the start voltage instead of
  raising it: an inherited overvolt can itself cause instability, and
  max voltage at minimum frequency is wasteful. A new `climb_floor` alert
  fires when the tuner cannot improve further at the floor
- **Ceiling backoff oscillation fix**: `_ceiling_backoffs` is no longer reset
  by a clean core window in `_check_cores()` (that caused an infinite
  backoff/climb loop when the hashrate hovered around the stability
  threshold). The counter now only resets on a successful frequency climb
- **Voltage support at the floor**: when the hashrate is unstable at the
  climb floor, the tuner no longer raises voltage (the start pair is
  known-good, so undervolt is not the cause). It reduces voltage or holds
- **Validation**: 155 unit tests (5 new climb-floor tests) and 11
  end-to-end simulation phases

### 1.4.3
- **Measured efficiency mode**: new `efficiency` mode minimises J/TH using
  averaged power/hashrate windows and bounded, reversible frequency/voltage
  neighbours. Downward and upward steps are supported, with an optional
  floating-point J/TH ceiling and a configurable evaluation budget
- **Safe local search**: unstable baselines hold with an alert; rejected
  candidates restore the best pair and require a fresh stability window.
  Safety actions, outages and external changes reset the search, while
  invalid samples and uncertain PATCHes cannot create a false baseline
- **Operability**: wizard mode and ceiling prompt, dry-run summary, status
  J/TH and efficiency fields, alert emoji/codes, example configuration and
  README documentation are synchronized. `--no-apply` still sends no PATCH,
  restart, webhook or snapshot
- **Validation**: 150 unit tests and 11 end-to-end simulation phases,
  including a synthetic reject/restore/accept J/TH scenario

### 1.4.2
- **Automatic wizard dry-run**: after writing `config.json`, the wizard now
  executes the daemon's offline `--dry-run` path directly in the same process,
  prints its summary and propagates any failure. It honors `--out`; the dry-run
  itself starts no subprocess, API client or tuner thread and contacts no miner.
  The preceding LAN scan is unchanged. `--scan-only` still writes nothing and
  skips validation. After manual edits, rerun the documented `--dry-run` command
- **Validation**: 112 unit tests and 10 end-to-end simulation phases

### 1.4.1
- **General validated operating envelope** (`validated`): optional per-miner
  frequency/voltage bounds, inherited from hard limits when omitted, with
  validated `start`/`safe` pairs and no hardcoded Bitaxe setting. Out-of-range
  actual settings are rejected at startup and on every sample, including
  repeated external changes; in-range external settings become the baseline
  after the apply dwell instead of being overwritten by a stale target
- **Hashrate-first climbing stays inside the envelope**: `_apply`, frequency
  backoffs, voltage support and frequency climbs use the validated bounds.
  There is no efficiency/J/TH optimization criterion
- **5V rail hardening**: hard input-voltage violations now back off
  immediately; optional `limits.input_margin_v` adds a gradual low-rail
  margin. Invalid numeric sensor values are handled without crashing or
  tuning on non-finite data
- **Validation**: 108 unit tests and 10 end-to-end simulation phases

### 1.4.0
- **Progressive soft margins** before the hard temperature, VR-temperature
  and power ceilings (defaults 3 °C / 5 °C / 2 W; `0` disables one). Hard
  ceilings remain immediate; the dwell between soft backoffs no longer
  suppresses the other watchdogs
- **Explicit per-miner safe preset** (`safe.frequency` / `safe.coreVoltage`),
  opt-in on clean shutdown and/or sustained API outage, with validation,
  retry, status fields and alerts; never inferred from overclocked settings.
  The wizard rejects incomplete pairs, and a successful fallback becomes the
  voltage baseline if tuning resumes
- **Daemon supervision**: non-zero exit when all tuner threads die so
  `Restart=on-failure` can relaunch the service; `TimeoutStopSec=120` for the
  best-effort safe PATCH during a clean systemd stop
- **Validation**: 83 unit tests and 8 end-to-end simulation phases

### 1.3.0
- **Native Discord and Telegram webhook formats**: one `webhook_url`, format
  auto-detected, readable messages with a per-event emoji
- **`--no-apply` rehearsal mode**: log every decision without sending
  anything (no PATCH, restart, webhook or snapshot)
- **`corewatch.num_cores` auto-derived** from the reported `asicModel`
  (the wizard fills it too); explicit values always win
- **Configurable API timeouts** (`api.timeout_s` / `retries` /
  `retry_sleep_s`) and wizard `--probe-timeout`
- Bugfixes: invalid chip-temp reading now **freezes tuning** instead of
  climbing blind; safety watchdogs run before the hang restart; `unreachable`
  state published in the status file during outages; a dead tuner thread no
  longer stops the other miners; real `active_cores` on inconclusive windows;
  atomic status/snapshot writes and a robust `--status`; log file rotation;
  AxeOS password forwarded to the WebSocket; frozen **0 GH/s** detected as a
  hang; config validation (no more busy-loop or division-by-zero configs);
  CIDR scan size guard; explicit HTTP 401/403 logging
- Install section rewritten: `git clone`, dedicated `bitaxe` user, wizard run
  on the server, `--dry-run` then optional `--no-apply`, no unit editing

### 1.2.0
- Configuration wizard (LAN scan, per-miner selection, validated config)
- Logs documentation, timing-robust tests

### 1.1.0
- Initial public release: multi-miner daemon, climb/thermal/hold modes,
  silent-core detection over the WebSocket log stream

## Known limitations

- Every automated result in this repository comes from offline unit tests and
  the simulated end-to-end harness. The real WebSocket line format, the
  firmware `expectedHashrate`, `hashrateMonitor` domains and the restart
  behaviour still have to be confirmed on a real BM1370 before running in
  active mode. Use `--dry-run` or `--no-apply` first.
- Autonomous recovery is only as safe as the explicitly configured `safe`
  pair. The software cannot prove that a pair is stable on a particular card;
  validate it separately and recheck after firmware, cooling or hardware
  changes. Recovery from an incident is not a guarantee against a later one.
- A degraded ASIC that disappears completely from a CoreWatcher window stays
  **pending**: the incident is never silently closed and no false "all cores
  active again" is announced, but its recovery cannot be reported either. This
  only matters on multi-ASIC cards; a BM1370 Gamma is single-ASIC.
- Core IDs are read from the ESP-Miner log stream. If the log level or format
  changes in a future firmware, core detection becomes inconclusive (it fails
  safe by pausing) until the parser is updated.

## Credits & license

- [BitaxePID](https://github.com/kha1n3vol3/BitaxePID) (MIT) by kha1n3vol3:
  API patterns and PID tuning inspiration
- [Bitaxe-Hashrate-Benchmark](https://github.com/mrv777/Bitaxe-Hashrate-Benchmark)
  by mrv777: benchmark/safety-limit ideas
- [ESP-Miner](https://github.com/skot/ESP-Miner) / Bitaxe by skot and
  contributors
- [bitaxe-tuner-discord](https://github.com/maximevaulch/bitaxe-tuner-discord)
  by maximevaulch (Lanfeust on Discord): API field names (`hashRate_1m`,
  `ASICModel`), ESP-Miner core counts, reboot-on-silent-cores field
  evidence, the voltage-follows-frequency principle, conservative low-hashrate
  thresholds and persistent JSONL history. Its miner-specific calibration and
  unit conversions are not reused

MIT license, see [LICENSE](LICENSE).
