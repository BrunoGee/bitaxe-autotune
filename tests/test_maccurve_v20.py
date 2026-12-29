"""v2.0 MAC-indexed curve persistence: binding, rename, conflict."""

import json
import os
import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import load_config
from bitaxe_autotune.tuner import MinerTuner
from bitaxe_autotune.vcurve import VoltageCurve, find_curve_by_mac


MAC_A = "AA:BB:CC:11:22:33"
MAC_B = "AA:BB:CC:44:55:66"


def make_tuner(name="bitaxe-Old", curve_dir=None):
    curve_dir = curve_dir or tempfile.mkdtemp()
    cfg_raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": curve_dir,
        "miners": [{
            "name": name,
            "ip": "10.0.0.1",
            "mode": "climb",
            "start": {"frequency": 525, "coreVoltage": 1150},
            "tuning": {"sample_interval_s": 15, "settle_s": 90,
                       "hang_identical_reads": 3},
            "corewatch": {"enabled": False},
        }],
    }
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        dump_ini_config(cfg_raw, fh)
        path = fh.name
    try:
        cfg = load_config(path)
    finally:
        os.unlink(path)
    alerter = mock.Mock()
    tuner = MinerTuner(cfg["miners"][0], cfg["global"], alerter)
    tuner.api = mock.Mock()
    tuner.api.patch_settings.return_value = True
    tuner.api.restart.return_value = True
    return tuner


def readings(**overrides):
    values = {
        "temp": 50, "vrTemp": 50, "power": 15, "voltage": 5000,
        "frequency": 525, "coreVoltage": 1150,
        "hashRate": 1000, "hashRate_1m": 1000,
        "expectedHashrate": 1071,
        "sharesAccepted": 100, "sharesRejected": 0,
    }
    values.update(overrides)
    return values


class TestCurveMacStorage(unittest.TestCase):

    def test_mac_roundtrips_through_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "c.json")
            curve = VoltageCurve(path, name="c")
            self.assertIsNone(curve.mac)
            curve.mac = MAC_A
            curve.confirm(850, 1280)
            curve.save()
            reloaded = VoltageCurve(path, name="c")
            self.assertEqual(reloaded.mac, MAC_A)
            self.assertEqual(reloaded.volt_for(850), 1280)

    def test_find_curve_by_mac_scans_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            other = VoltageCurve(os.path.join(tmp, "bitaxe-Old.json"))
            other.mac = MAC_A
            other.confirm(900, 1210)
            other.save()
            decoy = VoltageCurve(os.path.join(tmp, "bitaxe-New.json"))
            decoy.mac = MAC_B
            decoy.save()
            self.assertEqual(
                find_curve_by_mac(tmp, MAC_A),
                os.path.join(tmp, "bitaxe-Old.json"))
            self.assertIsNone(find_curve_by_mac(tmp, "AA:00:00:00:00:00"))
            self.assertIsNone(find_curve_by_mac(tmp, None))


class TestBinding(unittest.TestCase):

    def test_first_read_binds_mac_into_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tuner = make_tuner(curve_dir=tmp)
            self.assertIsNone(tuner.curve.mac)
            tuner._bind_curve_identity(readings(macAddr=MAC_A))
            self.assertEqual(tuner.curve.mac, MAC_A)
            on_disk = json.load(open(tuner.curve.path))
            self.assertEqual(on_disk["mac"], MAC_A)
            # second call is a no-op, same MAC
            tuner._bind_curve_identity(readings(macAddr=MAC_A))
            self.assertEqual(tuner.curve.mac, MAC_A)

    def test_missing_mac_does_not_bind(self):
        with tempfile.TemporaryDirectory() as tmp:
            tuner = make_tuner(curve_dir=tmp)
            tuner._bind_curve_identity(readings())
            self.assertFalse(tuner._curve_identity_bound)
            self.assertIsNone(tuner.curve.mac)

    def test_renamed_miner_recovers_its_curve(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = make_tuner(name="bitaxe-Old", curve_dir=tmp)
            old._bind_curve_identity(readings(macAddr=MAC_A))
            old.curve.confirm(900, 1210)
            old.curve.save()
            self.assertTrue(os.path.exists(
                os.path.join(tmp, "bitaxe-Old.json")))
            # The miner is renamed in the config; same card (same MAC).
            renamed = make_tuner(name="bitaxe-LivingRoom", curve_dir=tmp)
            renamed._bind_curve_identity(readings(macAddr=MAC_A))
            self.assertEqual(renamed.curve.mac, MAC_A)
            self.assertEqual(renamed.curve.volt_for(900), 1210)
            self.assertFalse(os.path.exists(
                os.path.join(tmp, "bitaxe-Old.json")))
            self.assertTrue(os.path.exists(
                os.path.join(tmp, "bitaxe-LivingRoom.json")))
            codes = [c.args[1] for c in renamed.alerter.alert.call_args_list]
            self.assertIn("curve_renamed", codes)

    def test_conflicting_mac_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            holder = make_tuner(name="bitaxe-Old", curve_dir=tmp)
            holder._bind_curve_identity(readings(macAddr=MAC_B))
            holder.curve.confirm(900, 1210)
            holder.curve.save()
            before = open(holder.curve.path).read()
            # A different card answers under the same name.
            stranger = make_tuner(name="bitaxe-Old", curve_dir=tmp)
            stranger._bind_curve_identity(readings(macAddr=MAC_A))
            codes = [c.args[1]
                     for c in stranger.alerter.alert.call_args_list]
            self.assertIn("curve_mac_conflict", codes)
            self.assertEqual(stranger.curve.points, {})
            self.assertFalse(stranger.curve.autosave)
            # The other card's file is untouched on disk.
            self.assertEqual(open(holder.curve.path).read(), before)

    def test_alerts_show_only_last_four_hex(self):
        with tempfile.TemporaryDirectory() as tmp:
            holder = make_tuner(name="bitaxe-Old", curve_dir=tmp)
            holder._bind_curve_identity(readings(macAddr=MAC_B))
            holder.curve.save()
            stranger = make_tuner(name="bitaxe-Old", curve_dir=tmp)
            stranger._bind_curve_identity(readings(macAddr=MAC_A))
            messages = [str(c.args[2])
                        for c in stranger.alerter.alert.call_args_list]
            joined = " ".join(messages)
            self.assertNotIn(MAC_A, joined)
            self.assertNotIn(MAC_B, joined)
            self.assertIn("…" + MAC_A[-4:].upper(), joined)

    def test_unknown_mac_starts_fresh_exploration(self):
        with tempfile.TemporaryDirectory() as tmp:
            tuner = make_tuner(curve_dir=tmp)
            tuner._bind_curve_identity(readings(macAddr=MAC_A))
            self.assertEqual(tuner.curve.mac, MAC_A)
            # only the start pair is known: exploration from scratch
            self.assertEqual(sorted(tuner.curve.points), [525])


if __name__ == "__main__":
    unittest.main()
