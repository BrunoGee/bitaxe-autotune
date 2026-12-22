# bitaxe-autotune v1.7.0

## Summary

This release adds bounded autonomous recovery after protective events while preserving the v1.6.4 safety watchdogs. It also introduces simpler status reporting and prevents repeated automatic retries after persistent faults.

## Changes

- **Automatic safe-preset recovery**: after a protective hold, the tuner can return to the explicit `safe` frequency/voltage pair configured for each miner.
- **Continuous stability requirement**: automatic recovery requires 1,800 consecutive seconds with the actual pair confirmed, valid safety telemetry, positive smoothed hashrate and no watchdog action, rejected-share instability or API outage. Any interruption restarts the stable period.
- **Fresh baseline after recovery**: the previous best pair and interrupted measurement windows are discarded instead of being blindly restored.
- **Manual intervention instead of retry loops**: three incidents within 3,600 seconds, an alert at the safe preset itself, repeated safe-preset PATCH failures or persistent instability stop automatic tuning.
- **Backward-compatible behavior**: configurations without a `safe` pair retain the v1.6.4 manual latch. Autonomy requires the `windowed` performance policy and is rejected with `legacy`.
- **Simpler operation**: added `start.sh`, `stop.sh` and `status.sh`, plus concise `--status` output while retaining full `--status-json` output.
- **Optional diagnostics**: core tests remain available when a core problem is suspected, but are not part of normal operation.

## Compatibility

Existing protections, measurement-window comparisons and watchdog behavior are preserved. Autonomy is opt-in through a per-miner safe preset; the software does not infer a universally safe frequency or voltage.

## Verification

Validated after extracting a fresh copy of the archive:

- 335 unit tests passed;
- 20 end-to-end simulation scenarios passed;
- Python compilation, configuration dry-run, shell-script checks and ZIP CRC validation passed.

## Hardware validation

These results come from offline tests and simulation. They do not validate long-term stability on physical BM1370 hardware, and automatic recovery does not guarantee that a frequency/voltage pair is safe for a particular board.
