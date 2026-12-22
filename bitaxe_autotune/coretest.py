"""One-shot per-core health test against a Bitaxe.

The diagnostic listens to the AxeOS log stream for a fixed duration and
reports which core IDs produced at least one logged nonce result. In ESP-Miner
logs, `Core: X/Y` means `core_id/small_core_id`; Y is never a core total.

Usage:
    python -m bitaxe_autotune.coretest 192.168.1.21
    python -m bitaxe_autotune.coretest 192.168.1.21 -d 600 -m 16
    python -m bitaxe_autotune.coretest 192.168.1.21 --num-cores 128

Exit codes: 0 = healthy, 1 = suspicious contiguous silent block,
2 = inconclusive (insufficient usable nonce results).
"""

import argparse
import collections
import json
import sys
import threading
import time
import urllib.request

from .corewatcher import cores_for_model
from .logstream import RESULT_RE


def fetch_info(ip, timeout=10.0):
    """GET /api/system/info, or {} when the miner is unreachable."""
    try:
        with urllib.request.urlopen(f"http://{ip}/api/system/info",
                                    timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - a diagnostic must not crash
        return {}


def contiguous_silent_runs(silent, num_cores):
    """Contiguous silent runs, circular (core n-1 neighbours core 0)."""
    silent_set = set(silent)
    runs = []
    start = None
    for core in range(num_cores):
        if core in silent_set:
            if start is None:
                start = core
        elif start is not None:
            runs.append([start, core - start])
            start = None
    if start is not None:
        runs.append([start, num_cores - start])
    if (len(runs) >= 2 and runs[0][0] == 0
            and runs[-1][0] + runs[-1][1] == num_cores):
        first, last = runs[0], runs.pop()
        runs[0] = [last[0], last[1] + first[1]]
    return [(s, length) for s, length in runs]


def build_report(hits, num_cores, min_silent_run=8):
    """Build a pure single-ASIC report from a core-ID -> result-count map.

    At least one usable result per core ID is required before absent cores
    can be called suspicious. A short capture must stay inconclusive rather
    than turning statistical silence into a reboot recommendation.
    """
    valid_hits = {core: count for core, count in hits.items()
                  if 0 <= core < num_cores and count > 0}
    total = sum(valid_hits.values())
    active = len(valid_hits)
    min_results = max(1, num_cores)
    conclusive = total >= min_results
    silent = [c for c in range(num_cores) if valid_hits.get(c, 0) == 0]
    runs = contiguous_silent_runs(silent, num_cores)
    suspicious = ([(s, length) for s, length in runs
                   if length >= min_silent_run] if conclusive else [])
    return {
        "num_cores": num_cores,
        "total_shares": total,
        "min_results": min_results,
        "active_cores": active,
        "silent_cores": silent,
        "silent_runs": runs,
        "suspicious_runs": suspicious,
        "conclusive": conclusive,
        "healthy": conclusive and not suspicious,
    }


def core_count_for_info(info, hits_by_asic, explicit=None):
    """Return the core-ID count without ever reading log field Y.

    Preference: explicit CLI value, then ASICModel from the API. For an
    unknown model, highest observed core ID + 1 is only a lower-bound
    estimate; the caller prints a warning because higher silent cores
    cannot be detected in that case.
    """
    if explicit is not None:
        if (isinstance(explicit, bool) or not isinstance(explicit, int)
                or explicit < 1):
            raise ValueError("num_cores must be an integer >= 1")
        return explicit
    detected = cores_for_model(
        info.get("ASICModel") or info.get("asicModel"))
    if detected is not None:
        return detected
    highest = max((core for hits in hits_by_asic.values() for core in hits),
                  default=-1)
    return max(1, highest + 1)


def format_report(report, min_silent_run):
    """Human-readable report text (unit-tested)."""
    lines = [
        f"core IDs monitored:      {report['num_cores']}",
        f"results captured:         {report['total_shares']}",
        f"active cores:             "
        f"{report['active_cores']}/{report['num_cores']}",
    ]
    if report.get("core_count_estimated"):
        lines.append("WARNING: unknown ASIC model; count estimated from "
                     "observed core IDs, higher silent cores may be missed")
    if not report["conclusive"]:
        lines.append(
            f"RESULT: INCONCLUSIVE - {report['total_shares']} usable "
            f"result(s), at least {report['min_results']} required; "
            "lengthen the capture or check pool/log-stream health")
        return "\n".join(lines)
    if report["silent_cores"]:
        lines.append(f"silent cores:             "
                     f"{len(report['silent_cores'])} -> "
                     f"{report['silent_cores']}")
    else:
        lines.append("silent cores:             0 -> all cores hit")
    for start, length in report["silent_runs"]:
        marker = "!!" if length >= min_silent_run else "  "
        lines.append(f"  {marker} {length} contiguous silent cores "
                     f"from core {start}")
    if report["suspicious_runs"]:
        lines.append(f"RESULT: SUSPICIOUS - contiguous silent block "
                     f">= {min_silent_run} cores. Reboot once and re-run at "
                     f"known-good settings; if it persists, investigate "
                     f"firmware/hardware.")
    else:
        lines.append(f"RESULT: HEALTHY - no contiguous silent block "
                     f">= {min_silent_run} cores")
    return "\n".join(lines)


def run(ip, duration=300.0, min_silent_run=8, progress_s=30.0,
        num_cores=None):
    """Listen to the log stream for `duration` seconds, then report."""
    try:
        import websocket  # websocket-client, same dependency as logstream
    except ImportError:
        print("websocket-client is not installed "
              "(pip install websocket-client)", file=sys.stderr)
        return 2

    info = fetch_info(ip)
    model = info.get("ASICModel") or info.get("asicModel") or "Bitaxe"
    hr = info.get("hashRate_1m")
    expected = info.get("expectedHashrate")
    print(f"{ip}: {model}, {info.get('frequency', '?')} MHz / "
          f"{info.get('coreVoltage', '?')} mV, "
          f"hashRate_1m {hr if hr is not None else '?'} GH/s "
          f"(expected {expected if expected is not None else '?'})")

    hits_by_asic = collections.defaultdict(collections.Counter)

    def on_message(_ws, message):
        if isinstance(message, bytes):
            message = message.decode("utf-8", "replace")
        if not isinstance(message, str):
            return
        for match in RESULT_RE.finditer(message):
            try:
                asic_id = int(match.group(1))
                core_id = int(match.group(2))
            except (ValueError, TypeError):
                continue
            # group 3 is small_core_id, deliberately ignored here.
            hits_by_asic[asic_id][core_id] += 1

    ws = websocket.WebSocketApp(f"ws://{ip}/api/ws",
                                on_message=on_message,
                                on_error=lambda w, e: print(
                                    f"  ws error: {e}", file=sys.stderr))
    threading.Thread(target=ws.run_forever, daemon=True).start()
    print(f"listening on ws://{ip}/api/ws for {duration:g}s "
          f"(ctrl-c to stop early)")

    start = time.monotonic()
    next_progress = start + progress_s
    try:
        while time.monotonic() - start < duration:
            time.sleep(0.5)
            now = time.monotonic()
            if now >= next_progress:
                next_progress = now + progress_s
                total = sum(sum(hits.values())
                            for hits in hits_by_asic.values())
                distinct = sum(len(hits) for hits in hits_by_asic.values())
                print(f"  {now - start:4.0f}s: {total} results, "
                      f"{distinct} distinct ASIC/core pairs seen")
    except KeyboardInterrupt:
        pass
    finally:
        ws.close()

    try:
        count = core_count_for_info(info, hits_by_asic, num_cores)
    except ValueError as err:
        print(f"config error: {err}", file=sys.stderr)
        return 2
    estimated = (num_cores is None and cores_for_model(model) is None)
    if not hits_by_asic:
        hits_by_asic[0] = collections.Counter()

    reports = []
    for asic_id, hits in sorted(hits_by_asic.items()):
        report = build_report(hits, count, min_silent_run)
        report["asic_id"] = asic_id
        report["core_count_estimated"] = estimated
        reports.append(report)

    print()
    for report in reports:
        if len(reports) > 1:
            print(f"--- ASIC {report['asic_id']} ---")
        print(format_report(report, min_silent_run))
        print()
    if any(report["suspicious_runs"] for report in reports):
        return 1
    # One healthy ASIC must not hide an inconclusive capture on another.
    if any(not report["conclusive"] for report in reports):
        return 2
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="bitaxe-autotune-coretest",
        description="One-shot per-core health test via the AxeOS log "
                    "stream. Exit 0 healthy, 1 suspicious block, "
                    "2 inconclusive (insufficient results).")
    parser.add_argument("ip", help="Bitaxe IP address")
    parser.add_argument("-d", "--duration", type=float, default=300.0,
                        help="listening duration in seconds (default 300)")
    parser.add_argument("-m", "--min-silent-run", type=int, default=8,
                        help="contiguous silent block size to flag "
                             "(default 8)")
    parser.add_argument("-n", "--num-cores", type=int, default=None,
                        help="core-ID count override for an unknown ASIC")
    args = parser.parse_args(argv)
    return run(args.ip, duration=args.duration,
               min_silent_run=args.min_silent_run,
               num_cores=args.num_cores)


if __name__ == "__main__":
    sys.exit(main())
