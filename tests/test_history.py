"""Daily JSONL history, retention and explicit secret whitelist tests."""

import datetime as dt
import json
import os
import tempfile
import unittest

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import load_config
from bitaxe_autotune.history import HistoryWriter, build_record


UTC = dt.timezone.utc


def telemetry():
    return {
        "frequency": 600,
        "coreVoltage": 1160,
        "hashRate_1m": 1100.0,
        "hashRate_10m": 1150.0,
        "expectedHashrate": 1236.0,
        "miningPaused": False,
        "hashrateMonitor": {"asics": [{
            "total": 890, "domains": [288, 0, 313, 289], "errorCount": 2,
        }]},
        "stratumURL": "stratum+tcp://private.example:3333",
        "stratumUser": "secret-wallet.worker",
        "stratumPassword": "secret-password",
        "pools": [{"url": "stratum+tcp://other-private.example"}],
        "wallet": "secret-wallet",
        "token": "secret-token",
    }


def status():
    return {
        "miner": "bitaxe-old",
        "mode": "hold",
        "state": "running",
        "no_apply": False,
        "target": {"frequency_mhz": 600, "core_voltage_mv": 1160},
        "measured": {
            "hashrate_ghs": 1100.0, "chip_temp_c": 55.0,
            "vr_temp_c": 60.0, "power_w": 15.0, "input_v": 5.01,
            "j_per_th": 13.636, "accepted_shares": 100,
            "rejected_shares": 1,
            "wallet": "must-not-be-copied",
        },
        "corewatch": {
            "ok": True, "conclusive": True, "total_results": 200,
            "active_cores": 128, "largest_silent_run": 0,
            "asic_id": 0, "asics_seen": 1, "reason": "all cores active",
        },
        "hashrate_watchdog": {
            "state": "ok", "low_hashrate_checks": 0,
            "silent_domain_checks": 0, "silent_domains": [],
            "restart_cooldown_remaining_s": 0,
        },
        "efficiency": None,
        "stratumURL": "must-not-be-copied",
    }


class TestHistoryRecord(unittest.TestCase):

    def test_explicit_whitelist_preserves_diagnostics_but_not_secrets(self):
        record = build_record(
            telemetry(), status(), dt.datetime(2026, 12, 22, 12, tzinfo=UTC))
        serialized = json.dumps(record, allow_nan=False)
        for secret in ("private.example", "secret-wallet", "secret-password",
                       "other-private", "secret-token", "must-not-be-copied",
                       "stratumURL", "stratumUser", "pools", "wallet", "token"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(record["ts"], "2026-12-22T12:00:00Z")
        self.assertEqual(record["measured"]["expected_hashrate_ghs"], 1236.0)
        self.assertEqual(record["hashrate_monitor"][0]["domains"],
                         [288, 0, 313, 289])
        self.assertEqual(record["hashrate_monitor"][0]["errorCount"], 2)

    def test_non_finite_values_become_null(self):
        info = telemetry()
        info["hashRate_1m"] = float("nan")
        info["power"] = float("inf")
        state = status()
        state["measured"]["power_w"] = float("inf")
        record = build_record(info, state, dt.datetime(2026, 12, 22, tzinfo=UTC))
        self.assertIsNone(record["measured"]["hashrate_1m_ghs"])
        self.assertIsNone(record["measured"]["power_w"])
        json.dumps(record, allow_nan=False)


class TestHistoryWriter(unittest.TestCase):

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.cfg = {
            "status_dir": tempfile.mkdtemp(),
            "history_dir": self.directory,
            "history_enabled": True,
            "history_retention_days": 30,
        }

    def writer(self, **overrides):
        cfg = dict(self.cfg)
        cfg.update(overrides)
        return HistoryWriter(cfg, "bitaxe-old")

    def test_daily_rollover_and_jsonl(self):
        writer = self.writer()
        self.assertTrue(writer.write(
            telemetry(), status(), dt.datetime(2026, 12, 22, 23, 59, tzinfo=UTC)))
        self.assertTrue(writer.write(
            telemetry(), status(), dt.datetime(2026, 12, 23, 0, 1, tzinfo=UTC)))
        for day in ("2026-12-22", "2026-12-23"):
            path = os.path.join(self.directory, f"bitaxe-old.{day}.jsonl")
            with open(path, encoding="utf-8") as fh:
                lines = fh.readlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["miner"], "bitaxe-old")

    def test_retention_deletes_only_old_dated_jsonl_files(self):
        old = os.path.join(self.directory, "bitaxe-old.2026-12-20.jsonl")
        recent = os.path.join(self.directory, "bitaxe-old.2026-12-21.jsonl")
        other_miner_old = os.path.join(
            self.directory, "bitaxe-new.2026-12-20.jsonl")
        unrelated = os.path.join(self.directory, "notes.txt")
        invalid_date = os.path.join(
            self.directory, "bitaxe-old.2026-99-99.jsonl")
        for path in (old, recent, other_miner_old, unrelated, invalid_date):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("keep-or-prune\n")
        writer = self.writer(history_retention_days=2)
        writer.write(telemetry(), status(),
                     dt.datetime(2026, 12, 22, tzinfo=UTC))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(recent))
        self.assertTrue(os.path.exists(other_miner_old),
                        "one miner's retention must not prune another miner")
        self.assertTrue(os.path.exists(unrelated))
        self.assertTrue(os.path.exists(invalid_date))

    def test_default_directory_is_beside_status(self):
        cfg = dict(self.cfg)
        cfg["history_dir"] = None
        writer = HistoryWriter(cfg, "bitaxe-old")
        self.assertEqual(writer.directory,
                         os.path.join(cfg["status_dir"], "history"))

    def test_disabled_history_creates_nothing(self):
        path = os.path.join(self.directory, "disabled")
        writer = self.writer(history_enabled=False, history_dir=path)
        self.assertFalse(writer.write(telemetry(), status()))
        self.assertFalse(os.path.exists(path))

    def test_write_failure_does_not_raise(self):
        with tempfile.NamedTemporaryFile() as fh:
            writer = self.writer(history_dir=fh.name)
            self.assertFalse(writer.write(telemetry(), status()))

    def test_miner_name_cannot_escape_history_directory(self):
        writer = HistoryWriter(self.cfg, "../../outside")
        writer.write(telemetry(), status(),
                     dt.datetime(2026, 12, 22, tzinfo=UTC))
        self.assertEqual(os.listdir(self.directory),
                         ["outside.2026-12-22.jsonl"])


class TestHistoryConfig(unittest.TestCase):

    def load_raw(self, **overrides):
        raw = {"miners": [{"ip": "10.0.0.1"}]}
        raw.update(overrides)
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            return load_config(path)
        finally:
            os.unlink(path)

    def test_invalid_global_values_are_rejected(self):
        cases = ({"history_enabled": "yes"},
                 {"history_retention_days": 0},
                 {"history_retention_days": 1.5},
                 {"history_retention_days": True},
                 {"history_dir": ""},
                 {"history_dir": 123})
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self.load_raw(**overrides)


if __name__ == "__main__":
    unittest.main()
