"""v2.5.0 step 0a: AxeOS v2.15.x fixture replay tests (safety net).

Fixtures live in tests/fixtures/axeos/ (see manifest.json):
- 'real' fixtures are live captures of the two Bitaxe Gamma (BM1370,
  ESP-Miner v2.15.4, AxeOS Unified), sanitized at capture time by a
  whitelist script (no credentials, no mining destinations, truncated
  MAC, documentation IPs in tests);
- 'derived' fixtures are documented mutations, used to freeze the three
  hashrate policies on identical inputs (plan addendum M6).

Every test here must stay GREEN on the current code @ 213560a: the
safety net describes what IS, not what should be.
"""

import io
import json
import os
import re
import unittest
import urllib.error
from unittest import mock

from bitaxe_autotune.api import AxeOSClient
from bitaxe_autotune.performance import pick_hashrate_sample
from bitaxe_autotune.tuner import pick_hashrate
from bitaxe_autotune.watchdogs import hashrate_readings, silent_domains

FIXTURE_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "axeos")
MANIFEST = os.path.join(FIXTURE_DIR, "manifest.json")

# Exact whitelist of telemetry keys allowed in a 'body' fixture. The
# capture script kept only these fields: anything else in a captured body
# would be a leak by construction, so the whitelist is enforced here.
ALLOWED_BODY_KEYS = {
    "ASICModel", "asicModel", "autofanspeed", "axeOSVersion", "bestDiff",
    "boardVersion", "coreVoltage", "deviceModel", "expectedHashrate",
    "fanrpm", "fanspeed", "frequency", "hashRate", "hashRate_10m",
    "hashRate_1m", "hashrateMonitor", "hostname", "macAddr", "minFanSpeed",
    "miningPaused", "power", "sharesAccepted", "sharesRejected", "temp",
    "temptarget", "uptimeSeconds", "version", "voltage", "vrTemp",
    "wifiRSSI",
}


def _read(name):
    with open(os.path.join(FIXTURE_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def _load(name):
    return json.loads(_read(name))


def _ok(body=""):
    """Context manager faking a successful HTTP response with `body`."""
    resp = mock.Mock()
    resp.read = mock.Mock(return_value=body.encode())
    ctx = mock.Mock()
    ctx.__enter__ = mock.Mock(return_value=resp)
    ctx.__exit__ = mock.Mock(return_value=False)
    return ctx


def _http_error(code, body=""):
    return urllib.error.HTTPError(url="http://x", code=code, msg="m",
                                  hdrs={}, fp=io.BytesIO(body.encode()))


class ManifestTests(unittest.TestCase):
    """The manifest describes every fixture file (addendum M13)."""

    def setUp(self):
        self.manifest = _load("manifest.json")
        self.entries = self.manifest["fixtures"]

    def test_every_fixture_file_is_listed(self):
        on_disk = {name for name in os.listdir(FIXTURE_DIR)
                   if name != "manifest.json"}
        listed = {entry["file"] for entry in self.entries}
        self.assertEqual(on_disk, listed)

    def test_every_listed_file_exists(self):
        for entry in self.entries:
            self.assertTrue(
                os.path.isfile(os.path.join(FIXTURE_DIR, entry["file"])),
                f"manifest lists a missing file: {entry['file']}")

    def test_entries_have_required_metadata(self):
        for entry in self.entries:
            self.assertIn(entry["format"], ("body", "envelope"),
                          entry["file"])
            self.assertIn(entry["kind"], ("real", "derived"), entry["file"])
            self.assertTrue(entry.get("source"), entry["file"])
            self.assertTrue(entry.get("miner"), entry["file"])
            if entry["kind"] == "real":
                self.assertTrue(entry.get("captured_at"), entry["file"])
            else:
                self.assertTrue(entry.get("derived_from"), entry["file"])
                self.assertTrue(entry.get("mutation"), entry["file"])


class NoSecretsTests(unittest.TestCase):
    """Anti-secrets scan, locked into the suite itself (plan 0a)."""

    def _every_file(self):
        for name in sorted(os.listdir(FIXTURE_DIR)):
            with open(os.path.join(FIXTURE_DIR, name),
                      encoding="utf-8") as fh:
                yield name, fh.read()

    def test_no_full_mac_address(self):
        # MACs are truncated at capture time (XX groups): a complete
        # 6-group hex MAC must never appear in any fixture file.
        pattern = re.compile(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}")
        for name, text in self._every_file():
            self.assertIsNone(pattern.search(text), name)

    def test_no_lan_addresses(self):
        # Real LAN addresses never appear; tests use 192.0.2.x.
        for name, text in self._every_file():
            self.assertNotIn("192.168.", text, name)

    def test_no_credential_like_keys(self):
        # No credential-like JSON key may exist in any fixture file.
        pattern = re.compile(
            r'"(pool|pools|wallet|ssid|stratum|password|user|pass|token)"'
            r"\s*:", re.IGNORECASE)
        for name, text in self._every_file():
            self.assertIsNone(pattern.search(text), name)

    def test_body_fixture_keys_are_whitelisted(self):
        manifest = _load("manifest.json")
        for entry in manifest["fixtures"]:
            if entry["format"] != "body":
                continue
            data = _load(entry["file"])
            extra = set(data) - ALLOWED_BODY_KEYS
            self.assertEqual(extra, set(), entry["file"])

    def test_mac_addresses_are_truncated(self):
        for name in ("old_get_info_real.json", "new_get_info_real.json"):
            mac = _load(name)["macAddr"]
            groups = mac.split(":")
            self.assertEqual(len(groups), 6, name)
            self.assertIn("XX", groups, name)


class ReplayRealInfoTests(unittest.TestCase):
    """Each real capture replays through the current parser with the
    decoded values exactly equal to the captured ones (plan 0a)."""

    def test_old_replay(self):
        text = _read("old_get_info_real.json")
        client = AxeOSClient("192.0.2.20", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok(text)):
            info = client.get_info()
        self.assertIsNotNone(info)
        self.assertEqual(info["frequency"], 795)
        self.assertEqual(info["coreVoltage"], 1160)
        self.assertEqual(info["temp"], 60.75)
        self.assertEqual(info["vrTemp"], 71)
        self.assertEqual(info["power"], 27.6867676)
        self.assertEqual(info["uptimeSeconds"], 31139)
        self.assertEqual(info["fanrpm"], 7040)
        self.assertEqual(info["fanspeed"], 98.97894287109375)
        self.assertEqual(info["expectedHashrate"], 1621.8000488)
        self.assertEqual(info["sharesAccepted"], 2934)
        self.assertEqual(info["sharesRejected"], 6)
        self.assertEqual(info["minFanSpeed"], 89)
        self.assertEqual(info["temptarget"], 59)
        self.assertEqual(info["voltage"], 5085.9375)
        self.assertEqual(info["wifiRSSI"], -51)
        self.assertEqual(info["hostname"], "bitaxe-Old")
        self.assertEqual(info["ASICModel"], "BM1370")
        self.assertEqual(info["version"], "v2.15.4")
        # Healthy 4-domain monitor sample: no silent domain.
        self.assertEqual(silent_domains(info), [])

    def test_new_replay(self):
        text = _read("new_get_info_real.json")
        client = AxeOSClient("192.0.2.21", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok(text)):
            info = client.get_info()
        self.assertIsNotNone(info)
        self.assertEqual(info["frequency"], 900)
        self.assertEqual(info["coreVoltage"], 1300)
        self.assertEqual(info["temp"], 58.625)
        self.assertEqual(info["vrTemp"], 79)
        self.assertEqual(info["power"], 31.4658203)
        self.assertEqual(info["uptimeSeconds"], 250974)
        self.assertEqual(info["fanrpm"], 6931)
        self.assertEqual(info["fanspeed"], 89.27245330810547)
        self.assertEqual(info["expectedHashrate"], 1836)
        self.assertEqual(info["sharesAccepted"], 9018)
        self.assertEqual(info["sharesRejected"], 11)
        self.assertEqual(info["minFanSpeed"], 89)
        self.assertEqual(info["temptarget"], 59)
        self.assertEqual(info["voltage"], 5039.0625)
        self.assertEqual(info["wifiRSSI"], -61)
        self.assertEqual(info["hostname"], "bitaxe-New")
        self.assertEqual(info["ASICModel"], "BM1370")
        self.assertEqual(info["version"], "v2.15.4")
        self.assertEqual(silent_domains(info), [])


class HashratePolicyTests(unittest.TestCase):
    """The three hashrate policies on the SAME fixtures, keeping their
    different results where they diverge (addendum M6). Never merge."""

    def test_policies_on_old_real(self):
        info = _load("old_get_info_real.json")
        self.assertEqual(pick_hashrate(info), 1614.6226807)
        self.assertEqual(pick_hashrate_sample(info), (1614.6226807, "1m"))
        self.assertEqual(hashrate_readings(info),
                         [1614.6226807, 1615.4927979])

    def test_policies_on_new_real(self):
        info = _load("new_get_info_real.json")
        self.assertEqual(pick_hashrate(info), 1801.402832)
        self.assertEqual(pick_hashrate_sample(info), (1801.402832, "1m"))
        self.assertEqual(hashrate_readings(info),
                         [1801.402832, 1798.2034912])

    def test_divergence_invalid_1m_field(self):
        # tuner: alias-ordered fallback reaches the 10m value;
        # performance: a present-but-invalid 1m field invalidates the
        # sample; watchdogs: a present-but-invalid field invalidates too.
        info = _load("old_info_1m_null_derived.json")
        self.assertEqual(pick_hashrate(info), 1615.4927979)
        self.assertEqual(pick_hashrate_sample(info), (None, None))
        self.assertIsNone(hashrate_readings(info))

    def test_divergence_instantaneous_only(self):
        # tuner: instant value as a last resort;
        # performance: refuses the instant value while smoothed is
        # required; watchdogs: accepts it (non-negative, grouped).
        info = _load("old_info_instant_only_derived.json")
        self.assertEqual(pick_hashrate(info), 1623.439209)
        self.assertEqual(pick_hashrate_sample(info), (None, None))
        self.assertEqual(hashrate_readings(info), [1623.439209])

    def test_divergence_negative_1m_field(self):
        info = _load("old_info_negative_1m_derived.json")
        self.assertEqual(pick_hashrate(info), 1615.4927979)
        self.assertEqual(pick_hashrate_sample(info), (None, None))
        self.assertIsNone(hashrate_readings(info))


class PatchAndErrorReplayTests(unittest.TestCase):
    """Real PATCH answers and error bodies replayed through the client."""

    def test_old_patch_noop_confirmed_with_empty_body(self):
        # Real capture: HTTP 200 with an EMPTY body. The current client
        # accepts it as a confirmation (characterized debt T20, see
        # test_characterization_v250).
        envelope = _load("old_patch_noop_real.json")
        self.assertEqual(envelope["response"]["status"], 200)
        self.assertEqual(envelope["response"]["body"], "")
        client = AxeOSClient("192.0.2.20", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok("")):
            self.assertTrue(client.patch_settings(1160, 795))

    def test_new_patch_noop_confirmed_with_empty_body(self):
        envelope = _load("new_patch_noop_real.json")
        self.assertEqual(envelope["response"]["status"], 200)
        client = AxeOSClient("192.0.2.21", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok("")):
            self.assertTrue(client.patch_settings(1300, 900))

    def test_noop_patches_changed_nothing(self):
        # The no-op payload re-applied the pair read just before, and the
        # re-read confirms it: same pair, same uptime (no restart).
        for name in ("old_patch_noop_real.json", "new_patch_noop_real.json"):
            envelope = _load(name)
            before = envelope["before"]
            self.assertEqual(envelope["request"]["payload"]["frequency"],
                             before["frequency"], name)
            self.assertEqual(envelope["request"]["payload"]["coreVoltage"],
                             before["coreVoltage"], name)
            self.assertEqual(envelope["reread"]["frequency"],
                             before["frequency"], name)
            self.assertEqual(envelope["reread"]["coreVoltage"],
                             before["coreVoltage"], name)
            self.assertEqual(envelope["reread"]["uptimeSeconds"],
                             before["uptimeSeconds"], name)

    def test_unknown_route_replay(self):
        # Real capture: PATCH on a route this firmware generation does
        # not have. The client must fail loudly without retrying the same
        # route and raise the unknown-route flag.
        envelope = _load("unknown_route_404_real.json")
        self.assertEqual(envelope["response"]["status"], 404)
        body = envelope["response"]["body"]
        client = AxeOSClient("192.0.2.20", retries=3)
        with mock.patch("urllib.request.urlopen",
                        side_effect=_http_error(404, body)) as up:
            self.assertFalse(client.patch_settings(1160, 795))
            self.assertEqual(up.call_count, 1)  # no retry on unknown route
        self.assertTrue(client._last_unknown_route)

    def test_restart_derived_empty_body_confirms(self):
        # Derived fixture (no live restart was performed): the current
        # client accepts an empty restart body as a confirmation
        # (characterized debt T20).
        envelope = _load("restart_response_derived.json")
        self.assertEqual(envelope["response"]["body"], "")
        client = AxeOSClient("192.0.2.20", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok("")):
            self.assertTrue(client.restart())

    def test_non_dict_body_rejected_by_get_info(self):
        # Derived fixture: a 200 whose body is a JSON list is not valid
        # telemetry (R2-7/R2-8): get_info returns None.
        envelope = _load("non_dict_body_derived.json")
        client = AxeOSClient("192.0.2.20", retries=1)
        with mock.patch("urllib.request.urlopen",
                        return_value=_ok(envelope["response"]["body"])):
            self.assertIsNone(client.get_info())


if __name__ == "__main__":
    unittest.main()
