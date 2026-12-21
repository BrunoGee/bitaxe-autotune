#!/usr/bin/env python3
"""Offline analyzer for ESP-Miner logs: silent-core detection.

Feed it a raw log extract (the AxeOS "Logs" tab, or a serial capture):

    python3 tools/parse_log.py log.txt [--num-cores 128]

It rebuilds the per-core hit histogram, finds contiguous silent blocks
(circular), estimates the effective hashrate, and prints a verdict:
DEGRADED when a silent run is at least max(8, num_cores // 8) long with
enough traffic, otherwise inconclusive/OK.
"""

import argparse
import re
import sys
from collections import Counter

# real ESP-Miner format:
#   I (590528459) asic_result: ID: 15, ASIC nr: 0, Core: 97/14, ver: 2003C000
#   Nonce 295CA3C3 diff 838.5 of 2048.
RESULT_RE = re.compile(
    r"asic_result.*?[Cc]ore:?\s*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
# implicit hashrate estimate: accepted shares x their difficulty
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
                        help="ASIC core count (BM1370: 128, BM1366: 80, "
                             "BM1368: 120)")
    args = parser.parse_args(argv)

    with open(args.logfile, encoding="utf-8", errors="replace") as fh:
        text = fh.read()

    hits = Counter()
    num_cores = args.num_cores
    diffs = []
    for match in RESULT_RE.finditer(text):
        core = int(match.group(1))
        if 0 <= core < num_cores:
            hits[core] += 1
    for match in DIFF_RE.finditer(text):
        try:
            diffs.append(float(match.group(1)))
        except ValueError:
            pass

    total = sum(hits.values())
    print(f"cores: {num_cores}, asic_result hits: {total}")
    if total == 0:
        print("no asic_result lines found: nothing to analyse")
        return 1

    # implicit hashrate estimate over the capture window: shares x diff
    # (weighted by vardiff; rough but catches the "half the chip" cases)
    if diffs:
        work = sum(diffs)
        print(f"accepted work in capture: {work:.1f} diff units "
              f"({len(diffs)} shares, avg diff "
              f"{work / len(diffs):.2f})")

    best_run, best_start = largest_silent_run(hits, num_cores)
    active = len(hits)
    silent = num_cores - active
    print(f"active cores: {active}/{num_cores} "
          f"({100 * active / num_cores:.1f}%)")
    print(f"largest contiguous silent run: {best_run} "
          f"(start core {best_start})")

    # histogram summary (compact)
    top = hits.most_common(5)
    print("busiest cores: " + ", ".join(f"{c}:{n}" for c, n in top))

    threshold = max(8, num_cores // 8)
    if total < threshold * 4:
        print(f"verdict: INCONCLUSIVE (only {total} hits, low traffic)")
        return 0
    if best_run >= threshold:
        print(f"verdict: DEGRADED - {best_run} contiguous silent cores "
              f">= threshold {threshold}. The chip is losing cores at the "
              f"current frequency/voltage (typically undervolted).")
        return 1
    print(f"verdict: OK (no silent run >= {threshold})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
