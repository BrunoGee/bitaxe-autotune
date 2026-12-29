"""v2.5.0 step 0e: characterization tests for known imperfections.

These tests DOCUMENT the current behaviour of main @ 213560a (v2.4.4),
including three known imperfections identified during the multi-AI plan
review (PLAN-V250-CONSOLIDE, addendum 5.3, debts T19/T20/T21). A
characterization test freezes what the code DOES today; it does not
approve it as desirable. The planned fixes live in v2.6.0: when a fix
lands, the matching test must be updated in the same commit, never
silently deleted here.

T19: alert.zombie_after_s = 0 is accepted by validation (>= 0) but the
     Alerter constructor silently replaces 0 with 600
     (``float(zombie_after_s or 600)``, alerts.py).

T20: an EMPTY HTTP body is accepted as a confirmation of PATCH
     settings and restart (empty body -> {} -> isinstance dict -> True)
     although the v2.4.4 review comments claim the opposite, and
     although get_info correctly rejects an empty body as telemetry.

T21: alert.firmware_check_interval_s is lost by the public config copy:
     the key lives inside global.alert, _PUBLIC_GLOBAL_KEYS lists it at
     the wrong level, and _PUBLIC_ALERT_KEYS does not contain it. The
     effective value never leaks, but the whitelist entry is dead.
"""

import copy
import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.api import AxeOSClient
from bitaxe_autotune.config import build_config, public_config_copy

BASE_MINER = {
    "name": "carac",
    "ip": "10.0.0.1",
    "mode": "hold",
    "start": {"frequency": 525, "coreVoltage": 1150},
    "corewatch": {"enabled": False},
}


def _ok(body=""):
    """Context manager faking a successful HTTP response with `body`."""
    resp = mock.Mock()
    resp.read = mock.Mock(return_value=body.encode())
    ctx = mock.Mock()
    ctx.__enter__ = mock.Mock(return_value=resp)
    ctx.__exit__ = mock.Mock(return_value=False)
    return ctx


class ZombieZeroCharacterization(unittest.TestCase):
    """T19: zombie_after_s=0 silently becomes 600 in the Alerter."""

    def setUp(self):
        # v2.5.0: temporary status dir so the Alerter never
        # writes alerts_state.json into the working tree.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.status_dir = tmp.name

    def test_validation_accepts_zero(self):
        # The config validation explicitly allows >= 0 ("0 stays allowed"
        # comment in config.py), so a zero reaches the Alerter constructor.
        raw = {"miners": [copy.deepcopy(BASE_MINER)],
               "alert": {"zombie_after_s": 0}}
        cfg = build_config(raw)
        self.assertEqual(cfg["global"]["alert"]["zombie_after_s"], 0)

    def test_constructor_replaces_zero_with_600(self):
        # CHARACTERIZED BUG (debt T19): `float(value or 600)` is falsy-zero
        # prone: an explicit 0 becomes the default 600. v2.4.4 semantics.
        alerter = Alerter(self.status_dir, zombie_after_s=0)
        self.assertEqual(alerter.zombie_after_s, 600.0)

    def test_constructor_keeps_positive_values(self):
        alerter = Alerter(self.status_dir, zombie_after_s=120)
        self.assertEqual(alerter.zombie_after_s, 120.0)


class EmptyBodyConfirmationCharacterization(unittest.TestCase):
    """T20: an empty HTTP body confirms PATCH and restart today."""

    def test_empty_body_confirms_patch(self):
        # CHARACTERIZED BUG (debt T20): the R2-7 comment says an empty body
        # "is a lie, not a confirmation", but _request turns an empty body
        # into {} and isinstance({}, dict) is True.
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok("")):
            self.assertTrue(client.patch_settings(1150, 525))

    def test_empty_body_confirms_restart(self):
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok("")):
            self.assertTrue(client.restart())

    def test_scalar_body_does_not_confirm(self):
        # A non-empty, non-object body is still rejected: the issue is
        # limited to the empty-body -> {} path.
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok("42")):
            self.assertFalse(client.patch_settings(1150, 525))
            self.assertFalse(client.restart())

    def test_empty_body_is_not_valid_telemetry(self):
        # get_info (R2-7/R2-8) correctly rejects an empty body: the
        # inconsistency is between get_info and patch/restart.
        client = AxeOSClient("1.2.3.4", retries=1)
        with mock.patch("urllib.request.urlopen", return_value=_ok("")):
            self.assertIsNone(client.get_info())


class PublicCopyFirmwareIntervalCharacterization(unittest.TestCase):
    """T21: firmware_check_interval_s is dropped by the public copy."""

    def test_firmware_interval_lost_in_public_copy(self):
        raw = {"miners": [copy.deepcopy(BASE_MINER)],
               "alert": {"firmware_check_interval_s": 123}}
        cfg = build_config(raw)
        # The effective value lives inside global.alert...
        self.assertEqual(
            cfg["global"]["alert"]["firmware_check_interval_s"], 123)
        public = public_config_copy(cfg)
        # ...so the top-level whitelist entry is dead: the key is absent
        # from the public global section...
        self.assertNotIn("firmware_check_interval_s", public["global"])
        # ...and _PUBLIC_ALERT_KEYS does not contain it either: the value
        # is silently lost in config.public.ini (debt T21).
        self.assertNotIn(
            "firmware_check_interval_s", public["global"]["alert"])
        # The rest of the alert section survives, proving the loss is
        # specific to this key.
        self.assertIn("repeat_alert_s", public["global"]["alert"])

    def test_default_value_also_lost(self):
        # Even without an explicit INI key, the built-in default (300)
        # disappears from the public copy.
        cfg = build_config({"miners": [copy.deepcopy(BASE_MINER)]})
        self.assertEqual(
            cfg["global"]["alert"]["firmware_check_interval_s"], 300)
        public = public_config_copy(cfg)
        self.assertNotIn(
            "firmware_check_interval_s", public["global"]["alert"])


if __name__ == "__main__":
    unittest.main()
