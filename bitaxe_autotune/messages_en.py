"""English message catalog (v2.4.2).

Fallback catalog: any code missing from the selected language falls back to
English, never to a crash. Entries mirror messages_fr.py: "title" is the
localized alert body (placeholders filled from the alert `data` then from
regex extraction of the inline message via "extract"), "optional" lists
placeholders that default to "", "variants" are tried before the main title.
"""

import re

LANG = "en"

LEVEL_EMOJI = {"INFO": "ℹ️", "WARN": "⚠️", "ERROR": "❌", "CRITICAL": "🚨"}
LEVEL_NAME = {"INFO": "INFO", "WARN": "WARN", "ERROR": "ERROR", "CRITICAL": "CRITICAL"}

# Effective level per code (v2.4.1 reclassification, authoritative over the
# caller's level for known codes). Every key must have a CODES entry
# (completeness test).
CODE_LEVEL = {
    "overtemp": "CRITICAL", "vr_overtemp": "CRITICAL",
    "performance_collapse": "CRITICAL", "miner_zombie": "CRITICAL",
    "silent_cores_persist": "CRITICAL", "silent_cores_restart": "CRITICAL",
    "low_hashrate_persist": "CRITICAL", "silent_domains_persist": "CRITICAL",
    "hashrate_restart_failed": "CRITICAL", "safe_mode_failed": "CRITICAL",
    "unreachable": "ERROR", "input_voltage": "ERROR", "sensor_fault": "ERROR",
    "hang": "ERROR", "overpower": "ERROR", "climb_floor": "ERROR",
    "tuner_died": "ERROR", "low_hashrate_restart": "ERROR",
    "silent_domains_restart": "ERROR", "efficiency_apply_failed": "ERROR",
    "efficiency_recovery_unconfirmed": "ERROR",
    "webhook_unhealthy": "ERROR", "autonomy_intervention": "ERROR",
    "autonomy_safe_failed": "ERROR", "performance_apply_failed": "ERROR",
    "post_restart_restore_failed": "ERROR", "curve_mac_conflict": "ERROR",
    "silent_cores": "WARN", "reject_rate": "WARN", "curve_divergence": "WARN",
    "unstable_floor": "WARN", "overtemp_margin": "WARN",
    "vr_overtemp_margin": "WARN", "overpower_margin": "WARN",
    "safe_mode": "WARN", "efficiency_ceiling": "WARN",
    "efficiency_unstable": "WARN", "efficiency_range": "WARN",
    "performance_non_conform": "WARN", "rail_limited": "WARN",
    "prefix_duplicate": "WARN", "autonomy_safe": "WARN",
    "performance_restored_hold": "WARN", "performance_unstable": "WARN",
    "performance_incomparable": "WARN", "vr_anti_oscillation": "WARN",
    "input_voltage_margin": "WARN", "validated_range": "WARN",
    "post_restart_pair_invalid": "WARN", "post_restart_pair_mismatch": "WARN",
    "performance_pair_mismatch": "WARN",
    "restart_not_confirmed": "WARN",
    "hang_restart_failed": "ERROR",
    "silent_cores_backoff_failed": "ERROR",
    "silent_cores_restart_failed": "ERROR",
    "performance_pair_hold": "ERROR",
    "performance_pair_resumed": "INFO",
    "cores_recovered": "INFO", "efficiency_baseline": "INFO",
    "efficiency_accept": "INFO", "efficiency_ceiling_ok": "INFO",
    "efficiency_hold": "INFO", "efficiency_sensor_fault": "INFO",
    "vr_freeze_zone": "INFO", "asic_freeze_zone": "INFO",
    "performance_baseline": "INFO", "performance_accept": "INFO",
    "performance_reject": "INFO", "daemon_started": "INFO",
    "welcome": "INFO", "autonomy_resumed": "INFO",
    "post_restart_restore": "INFO", "post_restart_healthy": "INFO",
    "vr_resume": "INFO", "curve_renamed": "INFO",
    "tuner_updated": "INFO", "firmware_updated": "INFO",
    "low_hashrate": "WARN", "silent_domains": "WARN",
}

CODES = {
    # ------------------------------------------------ performance (tuning)
    "performance_non_conform": {
        "title": "non-conform: median {median} GH/s = {pct}% of expected "
                 "{expected} GH/s (required >= {required}%)",
        "extract": [r"median (?P<median>[\d.]+) GH/s is (?P<pct>[\d.]+)% "
                    r"of expected (?P<expected>[\d.]+) GH/s "
                    r"\(required >= (?P<required>\d+)%\)"],
        "hint": "Hashrate stable but below baseline. No action if stable; "
                "check --status and the 15 s history if it worsens.",
    },
    "performance_collapse": {
        "title": "collapse: median {median} GH/s = {pct}% of expected "
                 "{expected} GH/s without rejects (silent cores or "
                 "undervolt suspected)",
        "extract": [r"median (?P<median>[\d.]+) GH/s is (?P<pct>[\d.]+)% "
                    r"of expected (?P<expected>[\d.]+) GH/s"],
        "hint": "Emergency: check the miner is hashing (AxeOS), cooling and "
                "PSU; physical power-cycle if unreachable.",
    },
    "performance_reject": {
        "title": "probe rejected: average {avg} GH/s vs best {best} GH/s "
                 "(required >= {required} GH/s)",
        "extract": [r"average (?P<avg>[\d.]+) GH/s vs best "
                    r"(?P<best>[\d.]+) GH/s.*?required *[>=]+ *"
                    r"(?P<required>[\d.]+) GH/s"],
        "hint": "The probe brings nothing: the tuner restores the last "
                "conform pair. No action.",
    },
    "performance_accept": {
        "title": "probe accepted: {avg} GH/s average over {samples} "
                 "samples ({source})",
        "extract": [r"average (?:[\d.]+ -> )?(?P<avg>[\d.]+) GH/s over "
                    r"(?P<samples>\d+) samples/[\d.]+s \((?P<source>[^)]+)\)"],
        "hint": "",
    },
    "performance_baseline": {
        "title": "baseline established: {avg} GH/s average over {samples} "
                 "samples ({source})",
        "extract": [r"average (?:[\d.]+ -> )?(?P<avg>[\d.]+) GH/s over "
                    r"(?P<samples>\d+) samples/[\d.]+s \((?P<source>[^)]+)\)"],
        "hint": "",
    },
    "performance_incomparable": {
        "title": "incomparable measurement (source or duration): candidate "
                 "{cand} vs best {best}, climb locked pending recovery",
        "extract": [r"candidate (?P<cand>[^;\s]+) vs best (?P<best>[^;\s]+)"],
        "hint": "The measured window is not comparable to the baseline. The "
                "tuner waits for a healthy window before resuming.",
    },
    "performance_unstable": {
        "title": "unstable point: {reason}, climb locked",
        "extract": [r"mV: (?P<reason>.+?); automatic"],
        "hint": "The held pair is not stable: the tuner locks the climb "
                "while diagnosing.",
    },
    "performance_restored_hold": {
        "title": "best pair re-measured at {avg} GH/s: {reason}",
        "extract": [r"re-measured at (?P<avg>[\d.]+) GH/s; "
                    r"(?P<reason>.+?)(?:; automatic|$)"],
        "hint": "Back to the last verified conform pair. Tuning resumes "
                "after stabilization.",
    },
    "performance_pair_mismatch": {
        "title": "AxeOS reports {freq} MHz / {volt} mV instead of target "
                 "{tfreq} / {tvolt}: window invalidated, tuning paused",
        "extract": [r"AxeOS reports (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"instead of target (?P<tfreq>\d+) / (?P<tvolt>\d+)"],
        "hint": "The miner did not record the requested pair: check the "
                "AxeOS page (applied settings) before resuming.",
    },
    "performance_pair_hold": {
        "title": "AxeOS reports {freq} MHz / {volt} mV instead of target "
                 "{tfreq} / {tvolt} for {cycles} consecutive readings: "
                 "automatic tuning HELD until the miner runs the target "
                 "pair again (or a validated envelope adopts the external "
                 "pair)",
        "extract": [r"AxeOS reports (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"instead of target (?P<tfreq>\d+) / (?P<tvolt>\d+) "
                    r"for (?P<cycles>\d+) consecutive readings"],
        "hint": "The miner does not record the requested pair (overheating "
                "firmware, persisted reduced point?): inspection "
                "recommended.",
    },
    "performance_pair_resumed": {
        "title": "AxeOS runs the target pair again ({freq} MHz / "
                 "{volt} mV): automatic tuning resumed",
        "extract": [r"AxeOS runs the target pair again \("
                    r"(?P<freq>\d+) MHz / (?P<volt>\d+) mV\); automatic "
                    r"tuning resumed"],
        "hint": "The requested pair is applied again: tuning resumes "
                "normally.",
    },
    "performance_apply_failed": {
        "title": "could not apply {freq} MHz / {volt} mV ({action}): "
                 "automatic tuning held",
        "extract": [r"could not apply (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"during (?P<action>[\w ]+)"],
        "hint": "The PATCH failed: check the miner (AxeOS page, network) "
                "then restart the service after inspection.",
    },
    # ------------------------------------------------------- watchdogs
    "low_hashrate": {
        "title": "low hashrate: {ghs} GH/s vs {expected} GH/s expected "
                 "({pct}%) for {count} checks, tuning paused",
        "extract": [r"(?P<ghs>[\d.]+) GH/s versus (?P<expected>[\d.]+) "
                    r"expected \((?P<pct>[\d.]+)%\) for (?P<count>\d+) "
                    r"consecutive"],
        "hint": "Hashrate is under the threshold: the tuner waits for "
                "confirmation before acting.",
    },
    "low_hashrate_restart": {
        "title": "hashrate {ghs} GH/s vs {expected} GH/s expected ({pct}%) "
                 "for {count} checks: restarting miner",
        "extract": [r"(?P<ghs>[\d.]+) GH/s versus (?P<expected>[\d.]+) "
                    r"expected \((?P<pct>[\d.]+)%\) for (?P<count>\d+) "
                    r"consecutive checks?; restarting miner"],
        "hint": "Confirmed fault: the daemon restarts the miner via the "
                "API. Watch the recovery (post_restart_restore).",
    },
    "low_hashrate_persist": {
        "title": "hashrate {ghs} GH/s vs {expected} GH/s expected ({pct}%) "
                 "for {count} checks: restart suppressed ({wait} s left), "
                 "manual check advised",
        "extract": [r"(?P<ghs>[\d.]+) GH/s versus (?P<expected>[\d.]+) "
                    r"expected \((?P<pct>[\d.]+)%\) for (?P<count>\d+) "
                    r"consecutive checks?; restart suppressed for "
                    r"(?P<wait>\d+)s"],
        "hint": "The automatic restart is in cooldown: inspect the miner "
                "(AxeOS, PSU, temperature).",
    },
    "silent_domains": {
        "title": "ASIC domain(s) at zero for {count} checks, tuning paused",
        "extract": [r"at zero for (?P<count>\d+) consecutive"],
        "hint": "An ASIC domain stopped hashing: the tuner waits for "
                "confirmation before acting.",
    },
    "silent_domains_restart": {
        "title": "ASIC domain(s) at zero for {count} checks: restarting "
                 "miner",
        "extract": [r"at zero for (?P<count>\d+) consecutive checks?; "
                    r"restarting miner"],
        "hint": "Known silent-domain BM1370 bug (AxeOS): the daemon "
                "restarts the miner via the API.",
    },
    "silent_domains_persist": {
        "title": "ASIC domain(s) at zero for {count} checks: restart "
                 "suppressed ({wait} s left), manual check advised",
        "extract": [r"at zero for (?P<count>\d+) consecutive checks?; "
                    r"restart suppressed for (?P<wait>\d+)s"],
        "hint": "The automatic restart is in cooldown: inspect the miner "
                "(AxeOS, PSU).",
    },
    "silent_cores": {
        "title": "silent cores: {reason}, frequency backoff ({idx}/{max})",
        "extract": [r"(?P<reason>.+) -> frequency backoff "
                    r"\((?P<idx>\d+)/(?P<max>\d+)\)"],
        "hint": "Frequency backoff applied. If persistent, inspect the "
                "board.",
    },
    "silent_cores_backoff_failed": {
        "title": "{reason}: frequency backoff PATCH failed; evidence and "
                 "budget kept, retrying on the next reading",
        "extract": [r"(?P<reason>.+): frequency backoff PATCH failed"],
        "hint": "The protective backoff could not be applied: check the "
                "AxeOS page; the watcher will retry without consuming "
                "the budget.",
    },
    "silent_cores_restart_failed": {
        "title": "{reason}: restart request failed; cooldown not armed, "
                 "retrying when the API answers",
        "extract": [r"(?P<reason>.+): restart request failed"],
        "hint": "The restart POST failed: check the AxeOS page and the "
                "network; no cooldown was armed.",
    },
    "silent_cores_restart": {
        "title": "{reason} after {max} backoffs: restarting miner",
        "extract": [r"(?P<reason>.+) after (?P<max>\d+) backoffs, "
                    r"restarting miner"],
        "hint": "Frequency backoffs were not enough: API restart of the "
                "miner.",
    },
    "silent_cores_persist": {
        "title": "{reason} after {max} backoffs: holding at {freq} MHz, "
                 "manual check needed",
        "extract": [r"(?P<reason>.+) after (?P<max>\d+) backoffs, holding at "
                    r"(?P<freq>\d+) MHz"],
        "hint": "Persistent silent cores: hardware inspection advised "
                "(cooling, PSU, board).",
    },
    "cores_recovered": {
        "title": "all cores active again ({reason})",
        "extract": [r"all cores active again \((?P<reason>.+)\)"],
        "hint": "",
    },
    # ------------------------------------------------------- protections
    "overtemp": {
        "title": "ASIC hard limit exceeded ({temp} °C): cascading backoff "
                 "applied",
        "extract": [r"chip (?P<temp>[\d.]+)°C"],
        "hint": "Cascading backoff applied. Check fan and airflow.",
    },
    "vr_overtemp": {
        "title": "VR hard limit exceeded ({temp} °C): immediate backoff",
        "extract": [r"VR (?P<temp>[\d.]+)°C"],
        "hint": "Immediate cascading backoff. Check the VR regulator and "
                "its cooling.",
    },
    "overpower": {
        "title": "power limit exceeded ({power} W): frequency backoff",
        "extract": [r"(?P<power>[\d.]+) W,"],
        "hint": "Backoff applied. Check the PSU (5 V rail) and the power "
                "setting.",
    },
    "overpower_margin": {
        "title": "power {power} W, within {margin} W of the {cap} W "
                 "ceiling: frequency backoff",
        "extract": [r"(?P<power>[\d.]+) W within (?P<margin>[\d.]+) W of "
                    r"(?P<cap>[\d.]+) W ceiling"],
        "hint": "Soft power margin: the tuner backs off before the hard "
                "ceiling. Watch the PSU.",
    },
    "input_voltage": {
        "title": "5 V rail out of range ({volt} V): protective backoff "
                 "applied",
        "extract": [r"5V rail out of range: (?P<volt>[\d.]+) V"],
        "hint": "The tuner already backed off. Check PSU terminal/wiring and "
                "measure voltage with a multimeter; power-cycle only if it "
                "repeats.",
    },
    "input_voltage_margin": {
        "title": "5 V rail at {volt} V, within {margin} V of the {min} V "
                 "minimum: silent backoff",
        "extract": [r"5V rail (?P<volt>[\d.]+) V within (?P<margin>[\d.]+) "
                    r"V of the (?P<min>[\d.]+) V minimum"],
        "hint": "Soft rail margin: the tuner backs off before the hard "
                "floor. Check the PSU if it repeats.",
    },
    "sensor_fault": {
        "variants": [
            {"title": "temperature sensor unreadable ({value}): tuning "
                      "frozen until the sensor reads again",
             "extract": [r"invalid chip temperature reading: (?P<value>[^;]+);"]},
            {"title": "invalid reading(s): {value}; related watchdog(s) "
                      "inactive",
             "extract": [r"invalid reading\(s\): (?P<value>[^;]+);"]},
            {"title": "invalid frequency/coreVoltage reading ({value}): "
                      "tuning frozen until the pair reads again",
             "extract": [r"invalid frequency/coreVoltage reading: "
                         r"(?P<value>[^;]+);"]},
            {"title": "no usable frequency reading: protective backoff "
                      "skipped, cannot guarantee a REAL frequency "
                      "decrease",
             "extract": [r"no usable frequency reading: protective backoff "
                         r"skipped"]},
        ],
        "hint": "Temperature sensor unreadable. Check probe and wiring; do "
                "not raise frequency while the reading is wrong.",
    },
    "hang": {
        "title": "miner hung: hashrate frozen at {ghs} GH/s, restarting "
                 "miner",
        "extract": [r"hashrate frozen at (?P<ghs>[\d.]+) GH/s"],
        "hint": "Watchdog requested a restart. If repeated, check PSU and "
                "temperature.",
    },
    "hashrate_restart_failed": {
        "title": "confirmed hashrate fault, but the miner restart request "
                 "failed; new consecutive confirmations are required before "
                 "another attempt",
        "hint": "The API restart request failed: check the AxeOS page and "
                "the network; power-cycle if the miner is stuck.",
    },
    "restart_not_confirmed": {
        "title": "restart requested {delay} s ago but never observed "
                 "(uptime unchanged): tuning resumes without waiting for "
                 "a restore",
        "extract": [r"restart requested (?P<delay>\d+)s ago but the miner "
                    r"never restarted \(uptime unchanged\)"],
        "hint": "The firmware did not restart despite an accepted POST: "
                "check the AxeOS page; the tuner does not stay blocked "
                "either.",
    },
    "hang_restart_failed": {
        "title": "miner hung at {ghs} GH/s but the restart request failed: "
                 "the detector stays armed and will retry",
        "extract": [r"hashrate frozen at (?P<ghs>[\d.]+) GH/s, but the "
                    r"restart request failed"],
        "hint": "The restart POST failed: check the AxeOS page and the "
                "network; the hang detector will retry on the next "
                "cycle.",
    },
    "reject_rate": {
        "title": "{rate}% of shares rejected over {count} consecutive "
                 "intervals (last {rej}/{total}): chip likely undervolted "
                 "at {freq} MHz",
        "extract": [r"(?P<rate>[\d.]+)% of shares rejected over "
                    r"(?P<count>\d+) consecutive intervals \(last "
                    r"(?P<rej>\d+)/(?P<total>\d+)\), chip likely undervolted "
                    r"for (?P<freq>\d+) MHz"],
        "hint": "Unstable pair: the tuner follows the anti-reject "
                "procedure. Watch conformity.",
    },
    "unreachable": {
        "title": "miner unreachable ({fails} consecutive API failures)",
        "extract": [r"API unreachable \((?P<fails>\d+) consecutive"],
        "hint": "Check PSU, Wi-Fi and the AxeOS page. If it persists, see "
                "the miner_zombie alert (physical power-cycle).",
    },
    "miner_zombie": {
        "title": "unreachable for {secs} s: API restarts exhausted, physical "
                 "power-cycle required",
        "extract": [r"unreachable for (?P<secs>\d+) s"],
        "hint": "PHYSICAL power-cycle required: unplug the USB-C PSU for "
                "10 s, replug, ~1 min boot.",
    },
    # ------------------------------------------------------- regulation
    "asic_freeze_zone": {
        "title": "ASIC {temp} °C: freeze zone reached (>= {zone} °C), "
                 "ascent frozen, point held",
        "extract": [r"chip (?P<temp>[\d.]+)°C reached the ASIC freeze zone "
                    r"\(>= (?P<zone>[\d.]+)°C\)"],
        "hint": "",
    },
    "vr_freeze_zone": {
        "title": "VR {temp} °C: freeze zone reached (>= {zone} °C), ascent "
                 "frozen, point held",
        "extract": [r"VR (?P<temp>[\d.]+)°C reached the freeze zone "
                    r"\(>= (?P<zone>[\d.]+)°C\)"],
        "hint": "",
    },
    "vr_anti_oscillation": {
        "title": "{count} VR backoffs from {freq} MHz / {volt} mV within "
                 "{window} min: holding the lower step for {cooldown} h "
                 "(anti-oscillation)",
        "extract": [r"(?P<count>\d+) VR backoffs from (?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV within (?P<window>[\d.]+) min; "
                    r"holding the lower step for a (?P<cooldown>[\d.]+) h"],
        "hint": "The VR oscillates between two steps: the tuner holds the "
                "lower step for the cooldown.",
    },
    "vr_resume": {
        "title": "VR back under {zone} °C for {mins} min: climbing resumes "
                 "from a fresh baseline",
        "extract": [r"VR back under (?P<zone>[\d.]+)°C for (?P<mins>[\d.]+) "
                    r"min"],
        "hint": "",
    },
    "rail_limited": {
        "title": "rail-limited memory active",
        "hint": "After a rail backoff, high frequencies are blocked for "
                "rail_cooldown_s. Let the rail recover before forcing.",
    },
    # ------------------------------------------------------- autonomy
    "autonomy_safe": {
        "title": "autonomous recovery: back to the validated safe pair "
                 "{freq} MHz / {volt} mV",
        "extract": [r"safe pair (?P<freq>\d+) MHz / (?P<volt>\d+) mV"],
        "hint": "Protective return to the validated pair. Tuning resumes "
                "after stability.",
    },
    "autonomy_safe_failed": {
        "title": "failed: validated safe pair {freq} MHz / {volt} mV not "
                 "applied",
        "extract": [r"safe pair (?P<freq>\d+) MHz / (?P<volt>\d+) mV"],
        "hint": "The safe-pair PATCH failed: check the miner (AxeOS, "
                "network); inspect before resuming.",
    },
    "autonomy_intervention": {
        "variants": [
            {"title": "intervention required: protection or unstable shares "
                      "at the safe pair; network healthy (ping {ping}, "
                      "WiFi {wifi} dBm, uptime {uptime} s)",
             "extract": [r"\(network diagnostic: ping (?P<ping>[^,]+), avg "
                         r"[\d.]+ ms, WiFi (?P<wifi>[-\d]+) dBm \([^)]+\), "
                         r"uptime (?P<uptime>\d+) s\)"]},
            {"title": "intervention required: confirmed fault ({code}) at "
                      "the safe pair; tuning blocked to avoid a loop",
             "extract": [r"confirmed hashrate/domain fault: "
                         r"(?P<code>[a-z_]+):"]},
            {"title": "intervention required: {reason}",
             "extract": [r"(?P<reason>.+)"]},
        ],
        "hint": "Tuning stays blocked to avoid a loop. Inspect (--status, "
                "journal, AxeOS) then restart the service.",
    },
    "autonomy_resumed": {
        "title": "recovery complete: tuning resumes from a fresh baseline",
        "hint": "",
    },
    "safe_mode": {
        "title": "safe pair applied: {freq} MHz / {volt} mV ({reason})",
        "extract": [r"(?P<reason>.+): (?:would apply )?(?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV"],
        "hint": "The tuner returned to a safe pair. See the reason in "
                "parentheses.",
    },
    "safe_mode_failed": {
        "variants": [
            {"title": "failed: safe pair {freq} MHz / {volt} mV not applied "
                      "({reason})",
             "extract": [r"(?P<reason>.+): could not apply (?P<freq>\d+) MHz "
                         r"/ (?P<volt>\d+) mV"]},
            {"title": "safe preset error: {err}",
             "extract": [r"safe preset error: (?P<err>.*)"]},
        ],
        "hint": "The return to the safe pair failed: check the miner then "
                "restart the service after inspection.",
    },
    "validated_range": {
        "variants": [
            {"title": "validated range: safe preset applied ({reason})",
             "extract": [r"(?P<reason>.+); safe preset applied"]},
            {"title": "validated range: safe preset would be applied "
                      "({reason})",
             "extract": [r"(?P<reason>.+); safe preset would be applied"]},
            {"title": "validated range: safe preset failed ({reason})",
             "extract": [r"(?P<reason>.+); safe preset failed"]},
        ],
        "hint": "The miner is back in its validated range. Check the applied "
                "preset in AxeOS.",
    },
    # ------------------------------------------------- miner restarts
    "post_restart_restore": {
        "title": "start pair restored ({freq} MHz / {volt} mV): waiting "
                 "for healthy measurements",
        "extract": [r"start pair restored \((?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV\)"],
        "hint": "",
    },
    "post_restart_restore_failed": {
        "title": "could not restore the {freq} MHz / {volt} mV pair after "
                 "restart: retrying and holding tuning",
        "extract": [r"could not restore (?P<freq>\d+) MHz / (?P<volt>\d+) "
                    r"mV"],
        "hint": "The start pair could not be re-applied: check the AxeOS "
                "page.",
    },
    "post_restart_pair_invalid": {
        "title": "AxeOS reports no valid frequency/coreVoltage after "
                 "restart: tuning remains held",
        "hint": "Wait for the miner to finish booting; if it persists, "
                "inspect the AxeOS page.",
    },
    "post_restart_pair_mismatch": {
        "title": "AxeOS reports {freq} MHz / {volt} mV instead of {tfreq} / "
                 "{tvolt}: restoring and holding tuning",
        "extract": [r"AxeOS reports (?P<freq>\d+) MHz / (?P<volt>\d+) mV "
                    r"instead of target (?P<tfreq>\d+) / (?P<tvolt>\d+)"],
        "hint": "The miner did not record the requested pair: the tuner "
                "restores and keeps tuning held.",
    },
    "post_restart_healthy": {
        "title": "{count} healthy post-restart samples at {ghs} GH/s: "
                 "tuning may resume after the climb interval",
        "extract": [r"(?P<count>\d+) healthy post-restart samples at "
                    r"(?P<ghs>[\d.]+) GH/s"],
        "hint": "",
    },
    # ------------------------------------------------------- efficiency
    "efficiency_baseline": {
        "title": "efficiency baseline: {jth} J/TH at {freq} MHz / {volt} mV",
        "extract": [r"baseline (?P<jth>[\d.]+) J/TH at (?P<freq>\d+) MHz / "
                    r"(?P<volt>\d+) mV"],
        "hint": "",
    },
    "efficiency_accept": {
        "title": "efficiency point accepted: {old} -> {new} J/TH",
        "extract": [r"accepted \d+ MHz / \d+ mV: (?P<old>[\d.]+) -> "
                    r"(?P<new>[\d.]+) J/TH"],
        "hint": "",
    },
    "efficiency_ceiling": {
        "title": "efficiency ceiling exceeded: {jth} J/TH > {ceiling} J/TH",
        "extract": [r"ceiling exceeded: (?P<jth>[\d.]+) J/TH > "
                    r"(?P<ceiling>[\d.]+) J/TH"],
        "hint": "The point exceeds the configured J/TH ceiling: the tuner "
                "returns to the best point.",
    },
    "efficiency_ceiling_ok": {
        "title": "efficiency ceiling met: {jth} J/TH <= {ceiling} J/TH",
        "extract": [r"ceiling met: (?P<jth>[\d.]+) J/TH <= "
                    r"(?P<ceiling>[\d.]+) J/TH"],
        "hint": "",
    },
    "efficiency_hold": {
        "variants": [
            {"title": "efficiency search held at {freq} MHz / {volt} mV "
                      "({jth} J/TH): {reason}",
             "extract": [r"held at (?P<freq>\d+) MHz / (?P<volt>\d+) mV, "
                         r"(?P<jth>[\d.]+) J/TH: (?P<reason>.*)"]},
            {"title": "efficiency search held: {reason}, no stable "
                      "baseline",
             "extract": [r"held: (?P<reason>.+); no stable baseline"]},
        ],
        "hint": "",
    },
    "efficiency_unstable": {
        "variants": [
            {"title": "efficiency baseline unstable at {freq} MHz / "
                      "{volt} mV: start from a stable pair",
             "extract": [r"baseline is unstable at (?P<freq>\d+) MHz / "
                         r"(?P<volt>\d+) mV"]},
            {"title": "best pair {freq} MHz / {volt} mV unstable after "
                      "restore: efficiency search held",
             "extract": [r"best pair (?P<freq>\d+) MHz / (?P<volt>\d+) mV is "
                         r"unstable after restore"]},
        ],
        "hint": "The measured point is not stable: the tuner marks the pair "
                "unstable and waits.",
    },
    "efficiency_range": {
        "title": "pair outside efficiency bounds ({reason}): optimization "
                 "paused",
        "extract": [r"actual pair outside efficiency bounds: (?P<reason>[^;]+);"],
        "hint": "The applied pair leaves the configured bounds: check the "
                "limits in config.ini.",
    },
    "efficiency_apply_failed": {
        "title": "could not apply {freq} MHz / {volt} mV: {reason}",
        "extract": [r"could not apply (?P<freq>\d+) MHz / (?P<volt>\d+) mV; "
                    r"(?P<reason>.*)"],
        "hint": "The PATCH failed: check the miner then restart the service "
                "after inspection.",
    },
    "efficiency_recovery_unconfirmed": {
        "title": "recovery not confirmed at {frequency_mhz} MHz / "
                 "{core_voltage_mv} mV (reported {reported_frequency_mhz} "
                 "MHz / {reported_core_voltage_mv} mV): automatic recovery "
                 "paused",
        "extract": [
            r"recovery PATCH accepted for (?P<frequency_mhz>\d+) MHz / "
            r"(?P<core_voltage_mv>\d+) mV, but AxeOS still reports "
            r"(?P<reported_frequency_mhz>\d+) MHz / "
            r"(?P<reported_core_voltage_mv>\d+) mV after settle;"],
        "hint": "The PATCH was accepted but telemetry did not confirm it. "
                "No blind retry is sent; inspect the miner and intervene if "
                "the pair remains unchanged.",
    },
    "efficiency_sensor_fault": {
        "title": "efficiency measurement invalid ({err}): tuning paused",
        "extract": [r"efficiency measurement invalid: (?P<err>[^;]+);"],
        "hint": "Invalid reading: the tuner waits for a usable measurement.",
    },
    # ------------------------------------------------------- curve/vcurve
    "curve_renamed": {
        "title": "learned curve renamed from {old} to {new} (miner "
                 "renamed), data preserved",
        "extract": [r"renamed from (?P<old>\S+) to (?P<new>\S+)"],
        "hint": "",
    },
    "curve_mac_conflict": {
        "title": "curve conflict: {file} is bound to another card (…{mac}) "
                 "but this miner is …{tail}; nothing was overwritten, the "
                 "curve is disabled for this session (rename the miner or "
                 "the file)",
        "extract": [r"curve file (?P<file>\S+) is bound to another card "
                    r"\(…(?P<mac>\w+)\) but this miner is …(?P<tail>\w+)"],
        "hint": "Two cards share a curve name: rename the miner or the "
                "curve file to separate them.",
    },
    "curve_divergence": {
        "title": "learned curve divergence",
        "hint": "The learned curve drifts from the measurements: it will be "
                "relearned. Watch the tuning.",
    },
    # ------------------------------------------------------- daemon
    "tuner_died": {
        "title": "tuner thread died: the daemon keeps running for the other "
                 "miners",
        "hint": "The daemon still runs for the other miners. Restart the "
                "service after diagnosis.",
    },
    "webhook_unhealthy": {
        "title": "webhook unhealthy (5 consecutive failures)",
        "hint": "Alerts are not being delivered. Check the URL, the bot and "
                "connectivity; see --status.",
    },
    "prefix_duplicate": {
        "title": "duplicate prefix in the fleet",
        "hint": "Two miners share the same alert_prefix: fix it in "
                "config.ini so alerts are not attributed to the wrong card.",
    },
    "tuner_updated": {
        "title": "tuner updated: {old} -> {new}",
        "extract": [r"tuner updated: (?P<old>\S+) -> (?P<new>\S+)"],
        "hint": "New daemon version detected at startup. See the release "
                "notes on GitHub.",
    },
    "firmware_updated": {
        "title": "ESP-Miner firmware updated: {old} -> {new}",
        "extract": [r"firmware updated: (?P<old>\S+) -> (?P<new>\S+)"],
        "hint": "The miner firmware changed. Check the AxeOS page and let "
                "the tuner relearn.",
    },
    "welcome": {"title": "webhook operational", "hint": ""},
    "daemon_started": {"title": "started", "hint": ""},
    # --------------------------------------------- legacy codes (levels)
    "climb_floor": {
        "title": "climb floor reached",
        "hint": "The tuner cannot find anything better above: it holds the "
                "point. Normal at the end of a climb.",
    },
    "unstable_floor": {
        "title": "unstable floor",
        "hint": "The low point is not stable: the tuner stays at the floor "
                "while diagnosing.",
    },
    "overtemp_margin": {
        "title": "ASIC temperature margin reached",
        "hint": "The tuner backs off before the hard limit. Check the "
                "cooling.",
    },
    "vr_overtemp_margin": {
        "title": "VR temperature margin reached",
        "hint": "The tuner backs off before the hard limit. Check the VR "
                "cooling.",
    },
}

# Completeness guard: every extract regex must compile at import time.
for _entry in CODES.values():
    for _rx in _entry.get("extract") or []:
        re.compile(_rx)
    for _variant in _entry.get("variants") or []:
        for _rx in _variant.get("extract") or []:
            re.compile(_rx)

UI = {
    "welcome_title": "bitaxe-autotune {version} — webhook operational",
    "welcome_once": "This message is sent only once (and if the URL changes).",
    "welcome_miners": "Monitored miners:",
    "welcome_example": "Message format example:",
    "welcome_settings": "Your settings and how to change them (edit config.ini, then sudo systemctl restart bitaxe-autotune):",
    "setting_language": "Message language: {value} — key `alert_language` in [global] (`fr` or `en`)",
    "setting_min_level": "Minimum level sent: {value} — key `alert_min_level` (`info`, `warn`, `error`, `critical`)",
    "setting_show_code": "[codes] shown: {on_off} — key `alert_show_code` (`true`/`false`)",
    "setting_show_hint": "Hints (\"→\"): {on_off} — key `alert_show_hint` (`true`/`false`)",
    "setting_notify_on_start": "Startup message: {on_off} — key `notify_on_start` (`true`/`false`)",
    "setting_prefix": "{miner} prefix: {prefix} — key `alert_prefix` in [miner.{miner}]",
    "setting_repeat": "Anti-spam: minimum repeat of the same alert: {value} s — key `alert_repeat_s`",
    "setting_zombie": "Zombie threshold: {value} s — key `zombie_after_s`",
    "alert_setup": "⚙️ Setup: {freq} MHz / {volt} mV | {ghs} GH/s | ASIC {asic} °C | VR {vr} °C | {power} W | rail {vin} V | {rej} rejected",
    "startup_line": "bitaxe-autotune {version} started — {count} miners monitored",
    "startup_miner": "{prefix}: http://{ip} — {freq} MHz / {volt} mV, mode {mode}",
    "probe_prefix": "probe {freq} MHz / {volt} mV: ",
    "on": "shown", "off": "hidden", "enabled": "enabled", "disabled": "disabled",
    "status_no_status": "NO STATUS AVAILABLE",
    "status_unreadable": "unreadable status file ({err})",
    "status_active_alerts": "Active alerts:",
    "status_webhook_ok": "Webhook: OK (last successful send {age} ago)",
    "status_webhook_bad": "Webhook: FAILING ({fails} consecutive failures)",
    "status_webhook_never": "Webhook: no successful send yet",
    "status_zombie": "Zombie for {mins} min",
    "labels": {
        "ok": "OK", "stopped": "STOPPED", "unreachable": "OFFLINE",
        "recovery": "AUTOMATIC RECOVERY", "intervention": "INTERVENTION REQUIRED",
        "hold": "ON HOLD",
        "initializing": "INITIALIZATION PENDING",
    },
    "causes": {
        "reject": "rejected shares", "temp": "temperature",
        "core": "cores or domains", "hashrate": "hashrate",
        "sensor": "invalid reading", "default": "automatic protection",
    },
    "setting_line": "Setting: ",
    "measured_line": "Measured: ",
    "cause": "Cause: ",
    "recovery_txt": "Back to the validated safe setting.",
    "resume_txt": "Automatic resume in about {m} min if everything stays stable.",
    "resume_wait": "Waiting for stable readings before resuming.",
    "intervention_txt": "Tuning stays blocked to avoid a loop.",
    "action": "Action: inspection required before any restart.",
    # v2.4.2 review: the performance-hold line used the intervention
    # wording; it has its own key now.
    "action_hold": "Action: manual restart required after inspection.",
    "mode": "Mode: autonomous, protections active.",
}
