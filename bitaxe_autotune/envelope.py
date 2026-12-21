"""Validated operating-envelope helpers.

The hard ``limits`` describe the outermost values the daemon may ever use.
An optional per-miner ``validated`` envelope is narrower: it describes the
frequency/voltage rectangle in which this particular miner may be tuned.
Keeping the two concepts separate lets a daemon search for maximum hashrate
without adopting an arbitrary external overclock as its new baseline.
"""

VALIDATED_KEYS = (
    "min_frequency",
    "max_frequency",
    "min_core_voltage",
    "max_core_voltage",
)


def pair_violation(frequency, core_voltage, validated):
    """Return a human-readable reason when a pair is outside ``validated``.

    ``None`` means that the pair is inside the envelope, or that no validated
    envelope is configured.  Callers must provide numeric frequency/voltage
    values; missing API fields are handled by the caller as inconclusive.
    """
    if not validated:
        return None
    if frequency < validated["min_frequency"]:
        return (f"frequency {frequency:g} MHz below validated minimum "
                f"{validated['min_frequency']:g} MHz")
    if frequency > validated["max_frequency"]:
        return (f"frequency {frequency:g} MHz above validated maximum "
                f"{validated['max_frequency']:g} MHz")
    if core_voltage < validated["min_core_voltage"]:
        return (f"core voltage {core_voltage:g} mV below validated minimum "
                f"{validated['min_core_voltage']:g} mV")
    if core_voltage > validated["max_core_voltage"]:
        return (f"core voltage {core_voltage:g} mV above validated maximum "
                f"{validated['max_core_voltage']:g} mV")
    return None
