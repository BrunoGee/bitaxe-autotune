"""Per-miner learned voltage/frequency curve.

Each Bitaxe chip is its own silicon lottery: the minimum core voltage at
which a given frequency stays valid differs from chip to chip. Instead of
a static table, the tuner learns each miner's own curve from observation:

- every time the miner runs at (frequency, voltage) and everything checks
  out (hashrate at expected, low rejection rate, no silent cores, settle
  window elapsed), the pair is CONFIRMED and recorded
- every time instability is observed at a pair, that voltage is marked
  UNSTABLE for that frequency and never suggested again
- the curve persists to a JSON file per miner, so it keeps densifying
  across restarts: after a few days of climb/thermal cycles every
  visited frequency has its own measured stable voltage

Only exact confirmed frequency matches are used (no interpolation): a
voltage is only ever applied if this specific chip has already proven it
at this specific frequency, which keeps the feature conservative.

Inspired by the measured CSV curve of bitaxe-tuner-discord
(https://github.com/maximevaulch/bitaxe-tuner-discord), generalized into
a per-chip self-learning table.
"""

import json
import logging
import os
import time

logger = logging.getLogger(__name__)


def read_curve_mac(path):
    """Return the MAC stored inside a curve file, or None."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data.get("mac")
    except (OSError, ValueError):
        pass
    return None


def find_curve_by_mac(curve_dir, mac):
    """Path of the curve file bound to this MAC, or None.

    Scans the curve directory: the learned data follows the CARD (MAC),
    not the file name, so a renamed miner keeps its curve.
    """
    if not mac or not os.path.isdir(curve_dir):
        return None
    for filename in sorted(os.listdir(curve_dir)):
        if not filename.endswith(".json"):
            continue
        candidate = os.path.join(curve_dir, filename)
        if read_curve_mac(candidate) == mac:
            return candidate
    return None


class VoltageCurve:
    """Learned minimum-stable-voltage table for one miner."""

    def __init__(self, path, name=None, autosave=True):
        self.path = path
        self.name = name or os.path.basename(path)
        self.autosave = autosave
        # v2.0: the card's MAC address is the identity key, stored INSIDE
        # the file. The file NAME is only the user-chosen label and may
        # change without losing the learned curve.
        self.mac = None
        self.points = {}    # freq(int) -> {"volt": int, "hits": int,
        #                              "confirmed_at": epoch}
        self.unstable = {}   # freq(int) -> lowest voltage known unstable
        self._dirty = False
        self.load()

    # ------------------------------------------------------------ storage

    def load(self):
        """Read the curve file; a missing or corrupt file starts empty."""
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return
            self.mac = data.get("mac")
            pts = data.get("points", {})
            self.points = {int(f): dict(v)
                           for f, v in pts.items()
                           if isinstance(v, dict) and "volt" in v}
            uns = data.get("unstable", {})
            self.unstable = {int(f): float(v)
                             for f, v in uns.items()
                             if isinstance(v, (int, float))}
        except (OSError, ValueError) as err:
            logger.warning("vcurve %s: unreadable curve file (%s), "
                           "starting empty", self.name, err)
            self.points = {}
            self.unstable = {}

    def save(self):
        """Persist the curve; best-effort (a lost save is only a delay)."""
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            # v2.4.2 review: atomic tmp+replace like every other state
            # file: a power cut mid-write must not corrupt the learned
            # curve (a corrupted file silently restarts the curve empty).
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"name": self.name,
                           "mac": self.mac,
                           "points": {str(f): v
                                      for f, v in self.points.items()},
                           "unstable": {str(f): v
                                        for f, v in self.unstable.items()}},
                          fh, indent=2)
                fh.write("\n")
            os.replace(tmp, self.path)
            self._dirty = False
        except OSError as err:
            logger.warning("vcurve %s: cannot save curve file (%s)",
                           self.name, err)

    def _maybe_save(self):
        if self.autosave and self._dirty:
            self.save()

    # ------------------------------------------------------------ learning

    def confirm(self, freq, volt):
        """Record that (freq, volt) just proved stable.

        The curve keeps the LOWEST confirmed voltage per frequency: a
        higher confirmation at a frequency that already has a lower
        proven point only bumps the hit counter.

        Failure semantics (physics): if the chip failed at V_fail, every
        voltage AT OR BELOW V_fail is suspect (undervolted), while a
        voltage ABOVE V_fail may well be stable. So a confirmation is
        rejected when volt <= fail_at, accepted when volt > fail_at.
        """
        freq, volt = int(round(freq)), int(round(volt))
        fail_at = self.unstable.get(freq)
        if fail_at is not None and volt <= fail_at:
            return False  # at or below a voltage that already failed
        changed = False
        entry = self.points.get(freq)
        if entry is None:
            self.points[freq] = {"volt": volt, "hits": 1,
                                 "confirmed_at": time.time()}
            changed = True
        elif volt < entry["volt"]:
            logger.info("vcurve %s: %d MHz stable at %d mV (was %d mV)",
                        self.name, freq, volt, entry["volt"])
            self.points[freq] = {"volt": volt, "hits": 1,
                                 "confirmed_at": time.time()}
            changed = True
        else:
            entry["hits"] = int(entry.get("hits", 0)) + 1
        if changed:
            self._dirty = True
            self._maybe_save()
        return changed

    def mark_unstable(self, freq, volt):
        """Record that (freq, volt) just proved unstable.

        fail_at tracks the HIGHEST voltage observed failing (the
        strongest constraint). A stored point is invalidated when it sits
        AT OR BELOW the failed voltage: an instability observed at or
        above a confirmed point means that point can no longer be
        trusted. A point strictly above the failure survives (it was
        confirmed at a higher, safer voltage).
        """
        freq, volt = int(round(freq)), int(round(volt))
        changed = False
        entry = self.points.get(freq)
        if entry is not None and entry["volt"] <= volt:
            logger.info("vcurve %s: %d MHz unstable at %d mV, dropping "
                        "recorded point (%d mV)", self.name, freq, volt,
                        entry["volt"])
            del self.points[freq]
            changed = True
        fail_at = self.unstable.get(freq)
        if fail_at is None or volt > fail_at:
            self.unstable[freq] = volt
            changed = True
        if changed:
            self._dirty = True
            self._maybe_save()
        return changed

    # ------------------------------------------------------------ lookup

    def volt_for(self, freq):
        """Confirmed-stable voltage for this exact frequency, or None.

        Only exact matches are returned: no interpolation, no
        extrapolation. A frequency the chip has never proven stays
        unknown so callers keep their historic behaviour.
        """
        entry = self.points.get(int(round(freq)))
        if entry is None:
            return None
        fail_at = self.unstable.get(int(round(freq)))
        if fail_at is not None and entry["volt"] <= fail_at:
            return None  # point at or below a later failure: ignore
        return int(entry["volt"])

    def divergence_mv(self, freq, volt):
        """How far above the curve the current voltage is (0 if unknown)."""
        target = self.volt_for(freq)
        if target is None:
            return 0
        return int(round(volt)) - target

    def summary(self):
        """Small dict for the status JSON."""
        return {
            "points": {str(f): v["volt"] for f, v in
                       sorted(self.points.items())},
            "unstable_floors": {str(f): v for f, v in
                                sorted(self.unstable.items())},
        }
