# Fine-tuning an LRS-200-5 PSU (reference procedure)

<!-- Version française : [power-trim-fr.md](power-trim-fr.md) -->

Validated procedure (2026-12-27, bitaxe-Old / bitaxe-New, Gamma 601 BM1370).

## Safety

- The adjustment screw ("+V ADJ.") sits next to a 230 V terminal block:
  **insulated screwdriver, one hand only**, board powered off for any wiring
  work.
- Never exceed 5.5 V at the board side, whatever the PSU terminals read.

## Procedure

1. Measure before: read the 5 V rail via the API
   (`GET /api/system/info` → `inputVoltage`), and at the PSU terminals with a
   multimeter.
2. Target: **5.00–5.10 V measured at the board**, typically ≈ 5.20–5.25 V at
   the PSU terminals (cable drop ≈ 0.15 V at load).
3. Adjust in **1/8-turn increments maximum**, wait for the reading to settle
   between steps.
4. Measure after via the API, and confirm the tuner's own margin
   (`explore_voltage_gate_v`, default 4.90 V) now opens in a cool room.

## Why

A rail that sags (e.g. ~4.81 V) makes the tuner apply silent rail backoffs
and blocks the voltage-exploration probes at the frequency cap. A correctly
trimmed rail removes both.
