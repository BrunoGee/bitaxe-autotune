"""v2.5.0 step 0d: golden test of the FR/EN alert texts (decision D5).

For every alert code of the catalogs, the full rendered text is
generated with a FIXED dataset and stored byte-for-byte in reference
files under tests/golden/. The test regenerates the exact same
rendering and compares it byte by byte: any change in a title, a
hint, an emoji, the Setup line, the block order or the fallback
behaviour is a text change and must be deliberate.

How the fixed dataset is built (deterministic, derived from the
catalogs themselves):
- the inline message of each code is SYNTHESIZED from the code's own
  "extract" regexes in the active catalog (named groups replaced by
  fixed sample values), so the rendering goes through the real
  localization path instead of the inline fallback;
- when no extract pattern can be satisfied, a fixed inline message is
  used and the golden freezes today's fallback behaviour;
- title placeholders are filled from a fixed sample table, passed as
  alert `data`.

Scope: format_text() for the 78 catalog codes (the renderer used by
the whole alert pipeline), plus the probe-prefix path, the welcome
message (build_welcome) and the startup banner (send_startup with a
captured _send_text). The golden files are regenerated with:

    python3 tests/test_messages_golden_v250.py --regenerate
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tempfile  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402

from bitaxe_autotune import messages_en, messages_fr  # noqa: E402
from bitaxe_autotune.alerts import Alerter  # noqa: E402

GOLDEN_DIR = os.path.join(os.path.dirname(__file__), "golden")

# Fixed samples for extract groups and title placeholders.
SAMPLES = {
    "asic": "0", "backoffs": "3", "budget": "2", "clean": "2",
    "core": "32", "cores": "64", "count": "3", "cycles": "3",
    "db": "-51", "diff": "13377588644", "domain": "1", "expected": "1836",
    "fan": "5630", "file": "gold.json", "floor": "40", "freq": "800",
    "frequency": "800", "gh": "1600", "ghs": "1600", "hashrate": "1600",
    "hold": "5", "hours": "6", "interval": "15", "ip": "192.0.2.20",
    "jth": "17.1", "loss": "0", "mac": "7A10", "margin": "0.02",
    "max": "900", "median": "1723.7", "min": "4.8", "minutes": "5",
    "mode": "climb", "n": "3", "name": "gold", "new": "2.5.0",
    "old": "2.4.4", "pair": "800/1200", "path": "curves/gold.json",
    "pct": "95.5", "power": "40", "ratio": "95.5", "reason": "sensor fault",
    "reported": "795/1160", "required": "98", "rssi": "-51",
    "rpm": "5630", "seconds": "27", "speed": "51.8", "step": "25",
    "streak": "3", "target": "800/1200", "temp": "66", "uptime": "27",
    "version": "v2.15.4", "vin": "4.797", "volt": "1200",
    "voltage": "1200", "vr": "85", "vr_temp": "85", "wait": "90",
    "watts": "40",
}

GROUP_RE = re.compile(r"\(\?P<([a-zA-Z_][a-zA-Z_0-9]*)>((?:[^()\\]|\\.)*)\)")
PLACEHOLDER_RE = re.compile(r"{([a-zA-Z_][a-zA-Z_0-9]*)(?::[^}]+)?}")

# Fixed status payload: the Setup line is part of the rendered text.
FIXED_PAYLOAD = {
    "target": {"frequency_mhz": 800, "core_voltage_mv": 1200},
    "measured": {
        "hashrate_ghs": 1600.0, "chip_temp_c": 60.75, "vr_temp_c": 71.0,
        "power_w": 27.7, "input_v": 4.9, "rejected_shares": 6,
    },
}

MINERS = [{"name": "gold", "ip": "192.0.2.20"}]


def _sample_typed(name):
    raw = SAMPLES.get(name, "1")
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


try:  # Python >= 3.11
    import re._parser as _sre_parse
    import re._constants as _sre_const
except ImportError:  # pragma: no cover - Python 3.9/3.10
    import sre_parse as _sre_parse  # type: ignore
    import sre_constants as _sre_const  # type: ignore


def _emit(item, out, group_names):
    """Walk a parsed regex tree and emit literal text that matches it."""
    op, av = item
    if op is _sre_const.LITERAL:
        out.append(chr(av))
    elif op in (_sre_const.NOT_LITERAL, _sre_const.ANY):
        out.append("x")
    elif op is _sre_const.CATEGORY:
        out.append("3" if av in (_sre_const.CATEGORY_DIGIT,
                                 _sre_const.CATEGORY_UNI_DIGIT) else "x")
    elif op is _sre_const.IN:
        for sub in av:
            if sub[0] is _sre_const.NEGATE:
                continue
            if sub[0] is _sre_const.LITERAL:
                out.append(chr(sub[1]))
            elif sub[0] is _sre_const.RANGE:
                out.append(chr(sub[1][0]))
            elif sub[0] is _sre_const.CATEGORY:
                out.append("3" if sub[1] in (
                    _sre_const.CATEGORY_DIGIT,
                    _sre_const.CATEGORY_UNI_DIGIT) else "a")
            else:  # pragma: no cover - defensive
                out.append("x")
            break
        else:
            out.append("x")
    elif op in (_sre_const.MAX_REPEAT, _sre_const.MIN_REPEAT):
        minimum, _maximum, subitems = av
        if minimum >= 1 or op is _sre_const.MAX_REPEAT:
            # one copy of the content; for a lazy min=0 (.*?) emit nothing
            if not (minimum == 0 and op is _sre_const.MIN_REPEAT):
                for sub in subitems:
                    _emit(sub, out, group_names)
    elif op is _sre_const.SUBPATTERN:
        group = av[0]
        if isinstance(group, int) and group in group_names:
            # named group: fixed sample value by group name
            out.append(str(SAMPLES.get(group_names[group], "1")))
        else:
            for sub in av[-1]:
                _emit(sub, out, group_names)
    elif op is _sre_const.BRANCH:
        for sub in av[1][0]:  # first branch, all its items
            _emit(sub, out, group_names)
    elif op in (_sre_const.AT, _sre_const.ASSERT,
                _sre_const.ASSERT_NOT):
        pass
    else:  # pragma: no cover - defensive
        raise ValueError(f"unsupported regex opcode: {op}")


def _synth_from_pattern(pattern):
    """Turn an extract pattern into a message that matches it."""
    try:
        compiled = re.compile(pattern)
        group_names = {number: name for name, number
                       in compiled.groupindex.items()}
        parsed = _sre_parse.parse(pattern)
    except re.error:
        return None
    out = []
    try:
        for item in parsed:
            _emit(item, out, group_names)
    except ValueError:
        return None
    candidate = "".join(out)
    try:
        if re.search(pattern, candidate):
            return candidate
    except re.error:
        return None
    return None


def _dataset_for(code, catalog):
    """Fixed (message, data) for one code, from its catalog entry."""
    entry = catalog.CODES.get(code) or {}
    variants = list(entry.get("variants") or [])
    if entry.get("title"):
        variants.append({"title": entry["title"],
                        "extract": entry.get("extract"),
                        "optional": entry.get("optional")})
    data = {}
    for variant in variants:
        for name in PLACEHOLDER_RE.findall(str(variant.get("title", ""))):
            value = _sample_typed(name)
            if not isinstance(value, bool):
                data[name] = value
    for variant in variants:
        for pattern in variant.get("extract") or []:
            message = _synth_from_pattern(pattern)
            if message is not None:
                return message, data
    return f"golden inline body for {code}", data


def _make_alerter(lang, status_dir):
    alerter = Alerter(status_dir, language=lang, show_code=True,
                      show_hint=True, prefixes={"gold": "🟠"})
    alerter.update_status("gold", FIXED_PAYLOAD)
    return alerter


def render_golden(lang):
    """Render every golden block for one language, deterministically."""
    catalog = messages_fr if lang == "fr" else messages_en
    with tempfile.TemporaryDirectory() as status_dir:
        alerter = _make_alerter(lang, status_dir)
        blocks = []
        localized = 0
        for code in sorted(catalog.CODES):
            message, data = _dataset_for(code, catalog)
            text = alerter.format_text("gold", code, message, "WARN",
                                       data=data)
            if alerter._local_body(code, message, data) != message:
                localized += 1
            blocks.append(f"=== {code} ===\n{text}")
        # Probe-prefix path: window pair differs from the applied pair.
        message, data = _dataset_for("performance_non_conform", catalog)
        data = dict(data)
        data["window_frequency_mhz"] = 825
        data["window_core_voltage_mv"] = 1200
        text = alerter.format_text("gold", "performance_non_conform",
                                   message, "WARN", data=data)
        blocks.append(f"=== performance_non_conform@probe ===\n{text}")
        # Welcome message (pure builder).
        welcome = alerter.build_welcome(
            MINERS, "2.4.4",
            {"notify_on_start": True, "repeat_alert_s": 3600})
        blocks.append(f"=== welcome ===\n{welcome}")
        # Startup banner, captured instead of delivered.
        captured = []

        def fake_send(text, code, level="INFO", **_kwargs):
            captured.append((code, text))
            return True

        with mock.patch.object(alerter, "_send_text",
                               side_effect=fake_send):
            alerter.send_startup(
                [{"name": "gold", "ip": "192.0.2.20", "freq": 800,
                  "volt": 1200, "mode": "climb"}],
                "2.4.4", {"notify_on_start": True},
                duplicates=("🟠 gold",), force=True)
        blocks.append(f"=== startup_banner ===\n{captured[0][1]}")
    body = "\n\n".join(blocks) + "\n"
    return body, localized, len(catalog.CODES)


class GoldenMessagesTests(unittest.TestCase):
    """Byte-for-byte comparison against the stored reference files."""

    def _assert_golden(self, lang):
        path = os.path.join(GOLDEN_DIR, f"messages_{lang}.txt")
        if not os.path.isfile(path):
            self.fail(f"golden file missing: {path}; regenerate with "
                      f"python3 tests/test_messages_golden_v250.py "
                      f"--regenerate")
        with open(path, encoding="utf-8") as fh:
            expected = fh.read()
        rendered, _localized, _total = render_golden(lang)
        self.assertEqual(rendered, expected,
                         "the FR/EN alert texts changed; if the change is "
                         "deliberate, regenerate the golden files in the "
                         "same commit")

    def test_golden_fr(self):
        self._assert_golden("fr")

    def test_golden_en(self):
        self._assert_golden("en")

    def test_localization_coverage(self):
        # Guard against a silent collapse of the localization path: most
        # codes must render a localized body, not the inline fallback.
        _, localized_fr, total = render_golden("fr")
        _, localized_en, _ = render_golden("en")
        self.assertGreaterEqual(localized_fr, 50,
                                f"only {localized_fr}/{total} FR codes use "
                                "the localized body")
        self.assertGreaterEqual(localized_en, 50,
                                f"only {localized_en}/{total} EN codes use "
                                "the localized body")


def regenerate():
    os.makedirs(GOLDEN_DIR, exist_ok=True)
    for lang in ("fr", "en"):
        rendered, localized, total = render_golden(lang)
        path = os.path.join(GOLDEN_DIR, f"messages_{lang}.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        print(f"{path}: {total} codes, {localized} localized bodies")


if __name__ == "__main__":
    if "--regenerate" in sys.argv:
        regenerate()
    else:
        unittest.main()
