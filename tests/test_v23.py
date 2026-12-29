"""v2.3: anticipative fan management, intervention network diagnostic,
webhook severity filter and wizard webhook prompt."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.alerts import Alerter
from bitaxe_autotune.config import DEFAULT_GLOBAL, build_config, load_config
from bitaxe_autotune.tuner import MinerTuner
from bitaxe_autotune.wizard import apply_global_answers, prompt_global


# --------------------------------------------------------------- helpers

def make_tuner(miner_overrides=None, global_overrides=None):
    cfg_raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "miners": [{
            "name": "t1",
            "ip": "10.0.0.1",
            "mode": "climb",
            "start": {"frequency": 525, "coreVoltage": 1150},
            "tuning": {"sample_interval_s": 15, "settle_s": 90,
                       "climb_interval_s": 0, "hang_identical_reads": 3},
            "corewatch": {"enabled": False},
        }],
    }
    cfg_raw["miners"][0].update(miner_overrides or {})
    cfg_raw.update(global_overrides or {})
    with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                     delete=False) as fh:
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
    tuner.api.patch_fields.return_value = True
    tuner.api.restart.return_value = True
    return tuner


def readings(**overrides):
    values = {
        "temp": 50, "vrTemp": 50, "power": 15, "voltage": 5000,
        "frequency": 525, "coreVoltage": 1150,
        "fanspeed": 20.0, "fanrpm": 3600, "minFanSpeed": 20,
        "temptarget": 59, "autofanspeed": 1,
        "hashRate": 1000, "hashRate_1m": 1000, "hashRate_10m": 1000,
        "expectedHashrate": 1071,
        "sharesAccepted": 100, "sharesRejected": 0,
    }
    values.update(overrides)
    return values


# ------------------------------------------------- fan startup alignment

class TestFanStartupConfig(unittest.TestCase):

    def test_startup_patch_payload_and_verification(self):
        t = make_tuner()
        t.api.get_info.return_value = readings(autofanspeed=1,
                                               temptarget=59,
                                               minFanSpeed=20)
        t._fan_startup_config()
        t.api.patch_fields.assert_called_once_with(
            {"autofanspeed": 1, "temptarget": 59, "minFanSpeed": 20})
        self.assertTrue(t._fan_active)

    def test_startup_transport_failure_schedules_retry(self):
        t = make_tuner()
        t.api.patch_fields.return_value = False
        t._fan_startup_config()
        # v2.4.4 (R1-16): a transport-level PATCH failure says nothing
        # about the fan: the boosts stay enabled and the alignment
        # retries after fan_startup_retry_s.
        self.assertTrue(t._fan_active)
        self.assertIsNotNone(t._fan_startup_retry_at)

    def test_startup_unreadable_verification_schedules_retry(self):
        t = make_tuner()
        t.api.get_info.return_value = None
        t._fan_startup_config()
        # v2.4.4 (R1-16): an unreadable verification is missing data, not
        # a proof the fan fields are not writable: retry, stay enabled.
        self.assertTrue(t._fan_active)
        self.assertIsNotNone(t._fan_startup_retry_at)

    def test_startup_retry_realigns_the_fan(self):
        t = make_tuner()
        # First attempt: transport failure schedules a retry.
        t.api.patch_fields.return_value = False
        t._fan_startup_config()
        self.assertIsNotNone(t._fan_startup_retry_at)
        # The retry timer expires: the alignment runs again and this time
        # the verification confirms the requested values.
        t._fan_startup_retry_at = time.monotonic() - 1
        t.api.patch_fields.return_value = True
        t.api.get_info.return_value = readings(autofanspeed=1,
                                               temptarget=59,
                                               minFanSpeed=20)
        t._fan_startup_config()
        self.assertIsNone(t._fan_startup_retry_at)
        self.assertTrue(t._fan_active)
        t.api.patch_fields.assert_called_with(
            {"autofanspeed": 1, "temptarget": 59, "minFanSpeed": 20})

    def test_startup_unconfirmed_disables_fan_management(self):
        t = make_tuner()
        # the miner read-back still reports the old temptarget
        t.api.get_info.return_value = readings(temptarget=60)
        t._fan_startup_config()
        self.assertFalse(t._fan_active)

    def test_startup_follows_the_configured_zone(self):
        t = make_tuner({"regulation": {"asic_zone_low": 61,
                                       "asic_zone_high": 63}})
        t.api.get_info.return_value = readings(temptarget=60)
        t._fan_startup_config()
        t.api.patch_fields.assert_called_once_with(
            {"autofanspeed": 1, "temptarget": 60, "minFanSpeed": 20})

    def test_startup_config_can_be_disabled(self):
        t = make_tuner({"regulation": {"fan_startup_config": False}})
        t._fan_startup_config()
        t.api.patch_fields.assert_not_called()
        self.assertTrue(t._fan_active)  # boosts still allowed

    def test_startup_runs_only_once(self):
        t = make_tuner()
        t.api.get_info.return_value = readings()
        t._fan_startup_config()
        t._fan_startup_config()
        self.assertEqual(t.api.patch_fields.call_count, 1)

    def test_no_apply_sends_nothing(self):
        t = make_tuner()
        t.no_apply = True
        t._fan_startup_config()
        t.api.patch_fields.assert_not_called()


# ------------------------------------------------------ fan floor boosts

class TestFanBoosts(unittest.TestCase):

    def test_first_boost_uses_the_measured_fanspeed(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 30})
        self.assertEqual(t._fan_boosts_done, 1)

    def test_boost_follows_a_fan_already_spun_up(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=35.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 52})
        # the floor never pulls the fan down
        self.assertGreater(t._fan_pending["minFanSpeed"], 35)

    def test_second_boost_at_95_percent_of_the_zone(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        t._fan_flush()
        t._fan_evaluate(readings(temp=57.2, fanspeed=30.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 45})
        self.assertEqual(t._fan_boosts_done, 2)

    def test_boosts_never_compose_across_cycles(self):
        t = make_tuner()
        t._fan_startup_done = True
        for _ in range(10):
            t._fan_evaluate(readings(temp=55.0, fanspeed=20.0))
            t._fan_flush()
        # edge-triggered: one boost per threshold, never 20->30->45->67
        self.assertEqual(t._fan_boosts_done, 1)
        self.assertEqual(t._fan_floor, 30.0)

    def test_max_two_boosts_per_episode(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        t._fan_flush()
        t._fan_evaluate(readings(temp=57.0, fanspeed=30.0))
        t._fan_flush()
        t._fan_evaluate(readings(temp=59.0, fanspeed=45.0))
        self.assertIsNone(t._fan_pending)
        self.assertEqual(t._fan_boosts_done, 2)

    def test_boost_capped_under_90_percent(self):
        t = make_tuner({"regulation": {"fan_boost_ratio": 1.5,
                                       "fan_max_pct": 89}})
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=80.0))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 89})

    def test_missing_fanspeed_falls_back_to_the_current_floor(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=None))
        self.assertEqual(t._fan_pending, {"minFanSpeed": 30})

    def test_invalid_temp_does_not_act(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=-1))
        self.assertIsNone(t._fan_pending)

    def test_boost_rides_in_the_probe_patch(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        extra = t._fan_pop_pending()
        self.assertEqual(extra, {"minFanSpeed": 30})
        t._apply("probe", extra=extra)
        t.api.patch_settings.assert_called_once_with(
            1150.0, 525.0, extra={"minFanSpeed": 30})

    def test_flush_sends_a_standalone_fan_patch(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        t._fan_flush()
        t.api.patch_fields.assert_called_once_with(
            {"minFanSpeed": 30})
        # a fan PATCH is NOT a tuning change: the frequency/voltage
        # PATCH path must stay untouched
        t.api.patch_settings.assert_not_called()

    def test_no_apply_flush_logs_only(self):
        t = make_tuner()
        t.no_apply = True
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        t._fan_flush()
        t.api.patch_fields.assert_not_called()

    def test_fan_management_only_in_climb_and_thermal(self):
        t = make_tuner({"mode": "hold"})
        t._fan_startup_done = True
        t._fan_evaluate(readings(temp=54.5, fanspeed=20.0))
        self.assertIsNone(t._fan_pending)


# ------------------------------------------------------- VR zone + return

class TestFanVrRule(unittest.TestCase):

    def test_vr_zone_decays_the_floor_30_percent(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_floor = 45.0
        t._fan_evaluate(readings(temp=56.0, vrTemp=81, fanspeed=40.0))
        self.assertAlmostEqual(t._fan_floor, 31.5, delta=0.01)
        t._fan_flush()
        # fanspeed (40) now sits above the floor: the decay stops and
        # the firmware autofan keeps control
        t._fan_evaluate(readings(temp=56.0, vrTemp=81, fanspeed=40.0))
        self.assertAlmostEqual(t._fan_floor, 31.5, delta=0.01)

    def test_decay_never_goes_below_the_starting_floor(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_floor = 25.0
        for _ in range(5):
            t._fan_evaluate(readings(temp=56.0, vrTemp=81, fanspeed=20.0))
            t._fan_flush()
        self.assertEqual(t._fan_floor, 20.0)

    def test_vr_rule_primes_over_asic_boosts(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_floor = 20.0
        # ASIC high enough for a boost, but the VR sits in its zone:
        # no new boost may be armed while the VR rule governs
        t._fan_evaluate(readings(temp=57.5, vrTemp=81, fanspeed=40.0))
        self.assertEqual(t._fan_boosts_done, 0)
        self.assertLessEqual(t._fan_floor, 20.0)

    def test_return_to_starting_floor_after_two_cool_readings(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_floor = 45.0
        t._fan_boosts_done = 2
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))  # < 0.85 x 60 = 51 C (v2.4)
        self.assertEqual(t._fan_floor, 45.0)  # one reading is not enough
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))  # < 0.85 x 60 = 51 C (v2.4)
        self.assertEqual(t._fan_floor, 20.0)
        self.assertEqual(t._fan_boosts_done, 0)
        self.assertEqual(t._fan_pending, {"minFanSpeed": 20})

    def test_cool_reading_counter_resets_on_a_warm_one(self):
        t = make_tuner()
        t._fan_startup_done = True
        t._fan_floor = 45.0
        # a completed episode: both boosts spent, thresholds armed
        t._fan_boosts_done = 2
        t._fan_boost_armed_low = True
        t._fan_boost_armed_high = True
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))  # < 0.85 x 60 = 51 C (v2.4)
        t._fan_evaluate(readings(temp=55.0, fanspeed=40.0))
        t._fan_evaluate(readings(temp=50.0, fanspeed=40.0))  # < 0.85 x 60 = 51 C (v2.4)
        self.assertEqual(t._fan_floor, 45.0)

    def test_status_publishes_the_fan_state(self):
        t = make_tuner()
        t._fan_startup_done = True
        payload = t._write_status(readings(fanspeed=33.8, fanrpm=4415), None)
        fan = payload["fan_v23"]
        self.assertTrue(fan["enabled"])
        self.assertEqual(fan["floor_pct"], 20)
        self.assertEqual(fan["fanspeed_pct"], 33.8)
        self.assertEqual(fan["fanrpm"], 4415)


# ------------------------------------------- intervention diagnostics

def fake_ping(loss="0%", avg="10.5"):
    proc = mock.Mock()
    proc.returncode = 0
    proc.stdout = (f"4 packets transmitted, 4 received, {loss} packet loss\n"
                   f"rtt min/avg/max/mdev = 9.0/{avg}/12.0/1.0 ms")
    proc.stderr = ""
    return proc


class TestInterventionDiagnostic(unittest.TestCase):

    def test_diagnostic_reports_ping_and_wifi(self):
        t = make_tuner()
        t.api.get_info.return_value = readings(wifiRSSI=-78,
                                               wifiStatus="Weak",
                                               uptimeSeconds=155762)
        with mock.patch("bitaxe_autotune.tuner.subprocess.run",
                        return_value=fake_ping()) as run:
            diag = t._network_diagnostic()
            run.assert_called_once()
        self.assertIn("0% loss", diag)
        self.assertIn("10.5 ms", diag)
        self.assertIn("-78 dBm", diag)
        self.assertIn("Weak", diag)
        self.assertIn("155762 s", diag)

    def test_diagnostic_reports_api_failures_when_unreachable(self):
        t = make_tuner()
        t.api.get_info.return_value = None
        t._api_failures = 12
        with mock.patch("bitaxe_autotune.tuner.subprocess.run",
                        side_effect=subprocess.SubprocessError("boom")):
            diag = t._network_diagnostic()
        self.assertIn("12 consecutive failures", diag)

    def test_diagnostic_survives_a_missing_ping_binary(self):
        t = make_tuner()
        t.api.get_info.return_value = readings(wifiRSSI=-42)
        with mock.patch("bitaxe_autotune.tuner.subprocess.run",
                        side_effect=FileNotFoundError("ping")):
            diag = t._network_diagnostic()
        self.assertIn("-42 dBm", diag)
        self.assertNotIn("ping", diag)

    def test_intervention_alert_carries_the_diagnostic(self):
        t = make_tuner()
        t.api.get_info.return_value = readings(wifiRSSI=-78,
                                               wifiStatus="Weak")
        with mock.patch("bitaxe_autotune.tuner.subprocess.run",
                        return_value=fake_ping(loss="25%")):
            t._autonomy_intervene("the validated safe pair itself "
                                  "triggered a protection")
        self.assertEqual(t.autonomy.state, "intervention")
        args, kwargs = t.alerter.alert.call_args
        self.assertEqual(kwargs.get("level", args[4] if len(args) > 4
                                    else "ERROR"), "ERROR")
        message = args[2]
        self.assertIn("network diagnostic", message)
        self.assertIn("-78 dBm", message)
        self.assertIn("25% loss", message)


# ------------------------------------------------- webhook severity filter

class TestWebhookSeverityFilter(unittest.TestCase):

    # v2.4.1 reclassifies known codes via CODE_LEVEL: use an unknown
    # code so the level PASSED by the caller is the one filtered.
    def fire(self, alerter, level, code="severity_probe"):
        alerter.repeat_alert_s = 0  # never throttle: one call per code
        with mock.patch("urllib.request.urlopen") as urlopen:
            alerter.alert("bitaxe-old", code, "accepted 700 MHz",
                          level=level)
            return urlopen.called

    def test_default_warn_filters_info(self):
        alerter = Alerter(tempfile.mkdtemp(),
                          webhook_url="https://discord.com/api/webhooks/1/a")
        self.assertEqual(alerter.min_level, "WARN")
        self.assertFalse(self.fire(alerter, "INFO"))

    def test_warn_and_error_pass_the_warn_filter(self):
        alerter = Alerter(tempfile.mkdtemp(),
                          webhook_url="https://discord.com/api/webhooks/1/a")
        self.assertTrue(self.fire(alerter, "WARN"))
        self.assertTrue(self.fire(alerter, "ERROR"))

    def test_info_level_restores_the_old_behaviour(self):
        alerter = Alerter(
            tempfile.mkdtemp(),
            webhook_url="https://discord.com/api/webhooks/1/a",
            min_level="info")
        self.assertTrue(self.fire(alerter, "INFO"))

    def test_error_level_only_sends_errors(self):
        alerter = Alerter(
            tempfile.mkdtemp(),
            webhook_url="https://discord.com/api/webhooks/1/a",
            min_level="error")
        self.assertFalse(self.fire(alerter, "WARN"))
        self.assertTrue(self.fire(alerter, "ERROR"))

    def test_invalid_level_falls_back_to_warn(self):
        alerter = Alerter(
            tempfile.mkdtemp(),
            webhook_url="https://discord.com/api/webhooks/1/a",
            min_level="nonsense")
        self.assertEqual(alerter.min_level, "WARN")

    def test_filtered_alert_still_runs_the_command(self):
        alerter = Alerter(tempfile.mkdtemp(), command="true",
                          min_level="warn")
        with mock.patch("subprocess.run") as run:
            alerter.alert("bitaxe-old", "performance_accept",
                          "accepted 700 MHz", level="INFO")
            self.assertTrue(run.called)

    def test_config_rejects_an_unknown_min_level(self):
        with self.assertRaises(ValueError):
            build_config({"miners": [{"ip": "10.0.0.1"}],
                          "alert": {"min_level": "sometimes"}})

    def test_config_normalizes_warning_to_warn(self):
        cfg = build_config({"miners": [{"ip": "10.0.0.1"}],
                             "alert": {"min_level": "warning"}})
        self.assertEqual(cfg["global"]["alert"]["min_level"], "WARN")

    def test_default_min_level_is_warn(self):
        self.assertEqual(DEFAULT_GLOBAL["alert"]["min_level"], "WARN")


# ----------------------------------------------------- wizard webhook

class TestWizardWebhook(unittest.TestCase):

    def answers(self, *responses):
        iterator = iter(responses)
        return lambda prompt, default=None: next(iterator)

    def test_webhook_url_and_level_are_recorded(self):
        with mock.patch("bitaxe_autotune.wizard.probe_webhook",
                        return_value=(True, "")):
            got = prompt_global(ask_fn=self.answers(
                "https://discord.com/api/webhooks/1/a", "error"))
        self.assertEqual(got["webhook_url"],
                         "https://discord.com/api/webhooks/1/a")
        self.assertEqual(got["min_level"], "error")

    def test_invalid_url_is_asked_again(self):
        with mock.patch("bitaxe_autotune.wizard.probe_webhook",
                        return_value=(True, "")):
            got = prompt_global(ask_fn=self.answers(
                "not-a-url", "https://discord.com/api/webhooks/1/a", "warn"))
        self.assertEqual(got["webhook_url"],
                         "https://discord.com/api/webhooks/1/a")

    def test_empty_answer_disables_the_webhook(self):
        got = prompt_global(ask_fn=self.answers(""))
        self.assertIsNone(got["webhook_url"])
        self.assertEqual(got["min_level"], "warn")

    def test_apply_global_answers_writes_the_alert_section(self):
        config = {"alert": {"min_level": "WARN"}}
        apply_global_answers(config, {
            "webhook_url": "https://discord.com/api/webhooks/1/a",
            "min_level": "error"})
        self.assertEqual(config["alert"]["webhook_url"],
                         "https://discord.com/api/webhooks/1/a")
        self.assertEqual(config["alert"]["min_level"], "error")

    def test_apply_global_answers_without_webhook_changes_nothing(self):
        config = {"alert": {"min_level": "WARN"}}
        apply_global_answers(config, {"webhook_url": None,
                                      "min_level": "warn"})
        self.assertNotIn("webhook_url", config["alert"])


# ------------------------------------------------- fan config validation

class TestFanConfigValidation(unittest.TestCase):

    def build(self, regulation):
        return build_config({"miners": [
            {"ip": "10.0.0.1", "regulation": regulation}]})

    def test_boost_ratio_below_one_is_rejected(self):
        with self.assertRaises(ValueError):
            self.build({"fan_boost_ratio": 0.9})

    def test_max_pct_must_stay_above_the_floor(self):
        with self.assertRaises(ValueError):
            self.build({"fan_max_pct": 10})

    def test_decay_must_be_a_fraction(self):
        with self.assertRaises(ValueError):
            self.build({"fan_vr_decay": 1.5})

    def test_threshold_ratios_must_be_ordered(self):
        with self.assertRaises(ValueError):
            self.build({"fan_boost_ratio_low": 0.95,
                        "fan_boost_ratio_high": 0.90})

    def test_valid_custom_keys_load(self):
        cfg = self.build({"fan_boost_ratio": 1.4, "fan_max_pct": 70,
                          "fan_floor_pct": 15, "fan_vr_decay": 0.2,
                          "fan_return_reads": 3})
        reg = cfg["miners"][0]["regulation"]
        self.assertEqual(reg["fan_boost_ratio"], 1.4)
        self.assertEqual(reg["fan_max_pct"], 70)
        self.assertEqual(reg["fan_floor_pct"], 15)
        self.assertEqual(reg["fan_vr_decay"], 0.2)
        self.assertEqual(reg["fan_return_reads"], 3)


if __name__ == "__main__":
    unittest.main()
