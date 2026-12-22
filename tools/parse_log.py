#!/usr/bin/env python3
"""Offline analyzer for ESP-Miner logs: silent-core detection.

Feed it a raw log extract (the AxeOS "Logs" tab, or a serial capture):

    python3 tools/parse_log.py log.txt [--num-cores 128]

It rebuilds the per-ASIC, per-core hit histograms, finds contiguous silent
blocks (circular), sums logged nonce difficulty as a rough work indicator,
and prints an independent verdict for each ASIC: DEGRADED when a silent run
is at least max(8, num_cores // 8) long with enough traffic, otherwise
INCONCLUSIVE/OK. Exit codes: 0 = all observed ASICs OK, 1 = degraded,
2 = no usable result or at least one inconclusive ASIC.
"""

import argparse
import re
import sys
from collections import Counter, defaultdict

# real ESP-Miner v2.15.4 format (one log line):
#   I (590528459) asic_result: ID: 15, ASIC nr: 0, Core: 97/14, ver: 2003C000 Nonce 295CA3C3 diff 838.5 of 2048.
# Core: 97/14 = core_id 97 / small_core_id 14, not 14 total cores.
RESULT_RE = re.compile(
    r"asic_result.*?ASIC\s*nr:?\s*(\d+).*?[Cc]ore:?\s*(\d+)\s*/\s*(\d+)",
    re.IGNORECASE)
# rough implicit work estimate: logged nonce results x their difficulty
DIFF_RE = re.compile(r"asic_result.*?diff\s+([\d.]+)", re.IGNORECASE)


def largest_silent_run(counts, num_cores):
    """Longest contiguous run of zero-hit cores (circular)."""
    best_run, best_start, run, run_start = 0, -1, 0, -1
    for i in range(num_cores * 2):
        core = i % num_cores
        if counts[core] == 0:
            if run == 0:
                run_start = core
            run += 1
            if run > best_run:
                best_run, best_start = run, run_start
        else:
            run = 0
    return min(best_run, num_cores), best_start


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Detect silent cores in an ESP-Miner log extract.")
    parser.add_argument("logfile")
    parser.add_argument("--num-cores", type=int, default=128,
                        help="ASIC core-ID count (BM1370: 128, "
                             "BM1366: 112, BM1368: 80, BM1397: 168)")
    args = parser.parse_args(argv)

    with open(args.logfile, encoding="utf-8", errors="replace") as fh:
        text = fh.read()

    hits = defaultdict(Counter)
    num_cores = args.num_cores
    diffs = []
    for match in RESULT_RE.finditer(text):
        asic_id = int(match.group(1))
        core = int(match.group(2))
        # Keep the ASIC even when its core ID is invalid: it must remain
        # visible as inconclusive instead of disappearing from the report.
        counts = hits[asic_id]
        # group 3 is small_core_id, never a total core count.
        if 0 <= core < num_cores:
            counts[core] += 1
    for match in DIFF_RE.finditer(text):
        try:
            diffs.append(float(match.group(1)))
        except ValueError:
            pass

    total = sum(sum(counts.values()) for counts in hits.values())
    print(f"cores per ASIC: {num_cores}, asic_result hits: {total} "
          f"across {len(hits)} ASIC(s)")
    if total == 0:
        print("no usable asic_result lines found: nothing to analyse")
        return 2

    # Rough global work estimate over the capture window. Verdicts below are
    # nevertheless computed independently for each ASIC and its own traffic.
    if diffs:
        work = sum(diffs)
        print(f"logged work in capture: {work:.1f} diff units "
              f"({len(diffs)} results, avg diff "
              f"{work / len(diffs):.2f})")

    threshold = max(8, num_cores // 8)
    any_degraded = False
    any_inconclusive = False
    for asic_id, counts in sorted(hits.items()):
        asic_total = sum(counts.values())
        best_run, best_start = largest_silent_run(counts, num_cores)
        active = len(counts)
        print(f"\nASIC {asic_id}: asic_result hits: {asic_total}")
        print(f"active cores: {active}/{num_cores} "
              f"({100 * active / num_cores:.1f}%)")
        print(f"largest contiguous silent run: {best_run} "
              f"(start core {best_start})")
        top = counts.most_common(5)
        print("busiest cores: " + ", ".join(f"{c}:{n}" for c, n in top))
        if asic_total < threshold * 4:
            any_inconclusive = True
            print(f"verdict: INCONCLUSIVE (only {asic_total} hits, "
                  f"at least {threshold * 4} required)")
            continue
        if best_run >= threshold:
            any_degraded = True
            print(f"verdict: DEGRADED - {best_run} contiguous silent cores "
                  f">= threshold {threshold}. The chip is losing cores at "
                  "the current frequency/voltage; investigate settings, "
                  "firmware and hardware.")
        else:
            print(f"verdict: OK (no silent run >= {threshold})")
    if any_degraded:
        return 1
    return 2 if any_inconclusive else 0


if __name__ == "__main__":
    sys.exit(main())
