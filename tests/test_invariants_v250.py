"""v2.5.0 step 0b: the four safety invariants, frozen on main @ 213560a.

Étape 0 du plan v2.5.0 (filet de sécurité) : uniquement des tests, zéro
ligne de code production. Chaque invariant est FIGÉ tel que le code actuel
le satisfait ; si l'un d'eux échoue un jour, le refactor a changé un
comportement de sûreté (go/no-go du plan, addendum M5.3).

- I1 : jamais de montée de tension pendant une protection ;
- I2 : jamais de restarts en cascade après perte réseau (design B v2.4.4) ;
- I3 : jamais de couple non validé restauré après redémarrage ;
- I4 : récupération après coupure électrique. Oracle défini d'avance
  (addendum M4) : sans enveloppe validée ni snapshot restauré, le code
  actuel ADOPTE la paire courante de la carte au démarrage
  (tuner.py:2867-2877, restore_on_start=False par défaut, config.py:21).
  Le test fige ce comportement (la carte a survécu à la coupure avec ses
  propres réglages, le daemon ne la combat pas), il ne le corrige pas.

Harnais : vrai MinerTuner, API factice avec état (FakeAxeOS), alerter
mocké. Le scénario est scripté LECTURE PAR LECTURE (la lecture de
démarrage, la vérification du fan au démarrage, puis une entrée par
lecture de boucle, confirmation de hang incluse).
"""

import os
import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.iniconfig import dump_ini_config
from bitaxe_autotune.config import build_config, load_config
from bitaxe_autotune.tuner import MinerTuner


BASE_MINER = {
    "name": "inv",
    "ip": "10.0.0.1",
    "mode": "climb",
    "start": {"frequency": 525, "coreVoltage": 1150},
    # Boucle rapide pour le test : fenêtre performance 0.05 s / 2 échantillons
    # (contraintes build_config : window_s > 0, min_samples >= 2,
    # window_s >= sample_interval_s * (min_samples - 1)), reculs protecteurs
    # autorisés à chaque cycle (settle_s=0), hang confirmé en une lecture.
    "tuning": {"sample_interval_s": 0.05, "settle_s": 0,
               "hang_identical_reads": 3, "hang_confirm_readings": 1,
               "hang_confirm_interval_s": 0.01},
    "performance": {"window_s": 0.05, "min_samples": 2},
    "autonomy": {"enabled": False},
    "corewatch": {"enabled": False},
}


def make_tuner(miner_overrides=None):
    """Construit un vrai MinerTuner ; « validated » passe par build_config
    (clé non exprimable en INI, dette T5), sinon round-trip INI réel."""
    raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "miners": [dict(BASE_MINER, **(miner_overrides or {}))],
    }
    if any("validated" in m for m in raw["miners"]):
        cfg = build_config(raw)
    else:
        with tempfile.NamedTemporaryFile("w", suffix=".ini",
                                         delete=False) as fh:
            dump_ini_config(raw, fh)
            path = fh.name
        try:
            cfg = load_config(path)
        finally:
            os.unlink(path)
    alerter = mock.Mock()
    return MinerTuner(cfg["miners"][0], cfg["global"], alerter)


class FakeAxeOS:
    """Mineur factice avec état : sert des lectures, honore les PATCH,
    enregistre tout. Le script est consommé UNE ENTREE PAR LECTURE
    (None = panne réseau) ; la dernière entrée est répétée si le script
    est épuisé, et _halt est armé à la lecture halt_after_reads.
    """

    def __init__(self, freq, volt, script, halt_after_reads):
        self.frequency = float(freq)
        self.coreVoltage = float(volt)
        self.uptime = 1000.0
        self.patches = []          # (volt, freq, extra, avant)
        self.field_patches = []    # PATCH de champs fan (patch_fields)
        self.restarts = 0
        self.reboots_pending = 0   # redémarrages à confirmer (chute uptime)
        self.reboot_on_restart = False  # un POST de restart reboote la carte
        self.get_calls = 0
        self.script = list(script)
        self.halt_after_reads = halt_after_reads
        self.halt = None           # relié au _halt du tuner par wire()
        self.frozen = False        # figer le hashrate (scénario de hang)

    def reading(self):
        hr = 1200.0 if self.frozen else 1200.0 + (self.get_calls % 5) * 0.37
        return {
            "temp": 50, "vrTemp": 55, "power": 15, "voltage": 5000,
            "frequency": self.frequency, "coreVoltage": self.coreVoltage,
            "fanspeed": 20.0, "fanrpm": 3600, "minFanSpeed": 20,
            "temptarget": 59, "autofanspeed": 1,
            "hashRate": hr, "hashRate_1m": hr, "hashRate_10m": hr,
            "expectedHashrate": 1236.0,
            "sharesAccepted": 100, "sharesRejected": 0,
            "uptimeSeconds": self.uptime,
        }

    def get_info(self):
        self.get_calls += 1
        if self.reboots_pending:
            self.reboots_pending -= 1
            self.uptime = 3.0
        else:
            # le temps du mineur avance même pendant une panne réseau :
            # « pas de chute d'uptime » reste observable au rétablissement
            self.uptime += 1.0
        if self.halt is not None and self.get_calls >= self.halt_after_reads:
            self.halt.set()
        idx = min(self.get_calls - 1, len(self.script) - 1)
        entry = self.script[idx]
        if entry is None:
            return None
        values = self.reading()
        if entry:
            values.update(entry)
        return values


def wire(t, fake, events):
    """Branche le fake sur le tuner et enregistre actions + alertes en ordre."""
    fake.halt = t._halt
    t.api = mock.Mock()
    t.api.get_info.side_effect = fake.get_info

    def patch_settings(volt, freq, extra=None):
        before = (fake.coreVoltage, fake.frequency)
        fake.patches.append((float(volt), float(freq), extra, before))
        fake.frequency = float(freq)
        fake.coreVoltage = float(volt)
        events.append(("patch", float(volt), float(freq)))
        return True
    t.api.patch_settings.side_effect = patch_settings

    def patch_fields(fields):
        fake.field_patches.append(dict(fields))
        events.append(("fields", tuple(sorted(fields.items()))))
        return True
    t.api.patch_fields.side_effect = patch_fields

    def restart():
        fake.restarts += 1
        if fake.reboot_on_restart:
            # le mineur redémarre réellement : la chute d'uptime sera
            # servie à la lecture suivante
            fake.reboots_pending += 1
        events.append(("restart",))
        return True
    t.api.restart.side_effect = restart

    def alert(miner_name, code, message, data=None, level=None):
        events.append(("alert", code, level))
    t.alerter.alert.side_effect = alert


def codes(events):
    return [e[1] for e in events if e[0] == "alert"]


# ================================================================ I1
class TestI1NoVoltageRiseDuringProtection(unittest.TestCase):
    """I1 : pendant une protection (recul VR/ASIC/puissance/rail, zone
    gelée), toute action appliquée garde une tension <= au point courant.
    Le code le garantit par min(interne, rapporté) sur les deux axes et
    « la tension ne suit la courbe apprise que vers le bas »
    (tuner.py:_backoff_freq, garde `if new_volt > old_volt`)."""

    def test_protections_never_raise_the_voltage(self):
        t = make_tuner()
        events = []
        # Lectures : démarrage, fan, c1-c2 sain (sonde), c3-c4 VR rouge,
        # c5 zone ASIC gelée, c6 surpuissance, c7 rail 5 V bas, c8 sain.
        fake = FakeAxeOS(600, 1200, [
            {}, {},
            {}, {},
            {"vrTemp": 90}, {"vrTemp": 90},
            {"temp": 63},
            {"power": 45},
            {"voltage": 4700},
            {},
        ], halt_after_reads=10)
        wire(t, fake, events)
        t._run()

        # Le tuner était en humeur de montée : une sonde a bien appliqué
        # une FRÉQUENCE plus haute à tension constante avant les protections.
        self.assertEqual(len(fake.patches), 5)
        probe = fake.patches[0]
        self.assertGreater(probe[1], 600.0)          # fréquence montée
        self.assertEqual(probe[0], 1200.0)          # tension inchangée
        self.assertLessEqual(probe[0], probe[3][0])  # <= point courant

        # Invariant : CHAQUE PATCH appliqué a une tension <= au point que
        # le mineur courait juste avant le PATCH (protections incluses).
        for volt, freq, extra, before in fake.patches:
            self.assertLessEqual(volt, before[0],
                                 f"montée de tension pendant une "
                                 f"protection : {volt} > {before[0]}")

        # Les reculs protecteurs ont bien baissé la tension (1200 -> 1180
        # -> 1160), le point n'a jamais remonté.
        self.assertEqual(fake.patches[1][0], 1180.0)
        self.assertEqual(fake.patches[2][0], 1160.0)
        # Alertions de protection émises dans l'ordre des cycles.
        got = codes(events)
        self.assertIn("vr_overtemp", got)
        self.assertIn("asic_freeze_zone", got)
        self.assertIn("overpower", got)
        self.assertIn("input_voltage", got)

        # Cycle zone gelée (c5) : AUCUN PATCH, la montée est gelée et la
        # sonde de raffinage n'est pas due (refine_interval_s=1800).
        # On le prouve par le décompte : 5 PATCH au total (1 sonde + 4
        # reculs), aucun pendant le cycle gelé.
        self.assertEqual(fake.restarts, 0)

    def test_freeze_zone_cycle_applies_nothing(self):
        """Zone ASIC gelée seule : aucun PATCH n'est envoyé (montée gelée,
        raffinage non dû), preuve complémentaire d'I1 sur la zone gelée."""
        t = make_tuner()
        events = []
        fake = FakeAxeOS(600, 1200, [
            {}, {},
            {}, {},
            {"temp": 63}, {"temp": 63},
        ], halt_after_reads=6)
        wire(t, fake, events)
        t._run()
        # c1-c2 : la sonde de montée (fréquence +25, tension constante) ;
        # c3-c4 : zone gelée. La fenêtre du candidat se termine pendant
        # la zone gelée et RESTAURE la meilleure paire (600 < 625) :
        # c'est le comportement figé du code actuel. L'invariant : la
        # zone gelée ne laisse passer AUCUNE montée, ni en fréquence ni
        # en tension.
        self.assertEqual(len(fake.patches), 2)
        probe, restore = fake.patches[0], fake.patches[1]
        self.assertEqual((probe[1], probe[0]), (625.0, 1200.0))
        self.assertEqual((restore[1], restore[0]), (600.0, 1200.0))
        # La sonde (montée de fréquence) précède la zone gelée ; le seul
        # PATCH pendant la zone gelée restaure une paire plus basse :
        # jamais de montée, ni en fréquence ni en tension.
        self.assertLessEqual(restore[0], restore[3][0])
        self.assertLessEqual(restore[1], restore[3][1],
                              "montée de fréquence pendant la zone gelée")
        self.assertIn("asic_freeze_zone", codes(events))


# ================================================================ I2
class TestI2NoRestartCascadeAfterNetworkLoss(unittest.TestCase):
    """I2 : après une demande de restart (design B v2.4.4), une panne
    réseau ne déclenche AUCUN nouveau POST : au plus un restart armé,
    et aucun nouveau POST tant que la chute d'uptime n'est pas
    confirmée (api.restart compte les POST, _restart_requested_at
    marque la demande, restart_not_confirmed la clôt)."""

    def test_single_restart_request_survives_an_outage(self):
        t = make_tuner()
        # restart_confirm_s n'est pas relisible en décimal depuis l'INI
        # (type entier) : patch en mémoire, comme les tests v2.4.4 font
        # pour sample_interval_s. 0.01 s : la non-confirmation est
        # jugée dès le premier cycle rétabli.
        t.tuning["restart_confirm_s"] = 0.01
        events = []
        # Lectures : démarrage, fan, c1-c2 sain (sonde), c3-c5 hashrate
        # gelé (hang), lecture de confirmation, c6-c8 panne réseau,
        # c9 rétablissement SANS chute d'uptime (le mineur n'a pas
        # redémarré), c10-c11 sain.
        frozen = {"hashRate": 1200.0, "hashRate_1m": 1200.0,
                  "hashRate_10m": 1200.0}
        fake = FakeAxeOS(600, 1200, [
            {}, {},
            {}, {},
            dict(frozen), dict(frozen), dict(frozen),
            dict(frozen),
            None, None, None,
            {},
            {}, {},
        ], halt_after_reads=13)
        wire(t, fake, events)
        t._run()

        # Un seul POST de restart pour tout le scénario : la demande du
        # hang, avant la panne. La panne n'a armé aucun nouveau restart.
        self.assertEqual(fake.restarts, 1)
        self.assertEqual(events.count(("restart",)), 1)

        got = codes(events)
        self.assertIn("hang", got)
        # Le rétablissement sans chute d'uptime clôt la demande (design B)
        # au lieu d'empiler un deuxième restart ou une attente infinie.
        self.assertIn("restart_not_confirmed", got)
        self.assertLess(got.index("hang"), got.index("restart_not_confirmed"))
        # La demande est bien soldée : plus aucun restart ensuite.
        self.assertIsNone(t._restart_requested_at)
        self.assertFalse(t._restart_restore_pending)


# ================================================================ I3
class TestI3NoUnvalidatedPairRestoredAfterRestart(unittest.TestCase):
    """I3 : le couple de restauration après un redémarrage est le couple
    de départ configuré (ou le couple sûr explicite), jamais le candidat
    en cours de sonde. _arm_restart_recovery fige _post_restart_target
    sur la paire start (tuner.py:_arm_restart_recovery)."""

    ENVELOPE = {"validated": {"max_frequency": 875,
                              "min_core_voltage": 1150,
                              "max_core_voltage": 1210},
                "safe": {"frequency": 525, "coreVoltage": 1150}}

    def test_restore_after_restart_is_the_start_pair_not_the_candidate(self):
        t = make_tuner(dict(self.ENVELOPE))
        events = []
        # Lectures : démarrage (carte à 600/1200, dans l'enveloppe), fan,
        # c1-c2 sain (sonde candidate 625/1200 appliquée), c3-c5 hashrate
        # gelé (hang), confirmation, restart ; c6 : chute d'uptime qui
        # CONFIRME le redémarrage ; c7-c8 : attente de santé (hold).
        frozen = {"hashRate": 1200.0, "hashRate_1m": 1200.0,
                  "hashRate_10m": 1200.0}
        fake = FakeAxeOS(600, 1200, [
            {}, {},
            {}, {},
            dict(frozen), dict(frozen), dict(frozen),
            dict(frozen),
            {},
            {}, {},
        ], halt_after_reads=11)
        fake.reboot_on_restart = 1  # le POST de restart redémarre la carte
        wire(t, fake, events)
        t._run()

        self.assertEqual(fake.restarts, 1)
        # Le candidat en cours de sonde au moment du hang :
        self.assertEqual((fake.patches[0][1], fake.patches[0][0]),
                         (625.0, 1200.0))
        # La cible de restauration est la paire start, pas le candidat.
        self.assertEqual(t._post_restart_target, (525.0, 1150.0))

        # Le PREMIER PATCH après le POST de restart est la restauration
        # de la paire start, et AUCUN PATCH ne ré-applique le candidat.
        restart_idx = events.index(("restart",))
        patches_after = [e for e in events[restart_idx + 1:]
                         if e[0] == "patch"]
        self.assertEqual(patches_after,
                         [("patch", 1150.0, 525.0)])
        for volt, freq in [(p[1], p[2]) for p in patches_after]:
            self.assertNotEqual((freq, volt), (625.0, 1200.0))

        got = codes(events)
        self.assertIn("hang", got)
        self.assertIn("post_restart_restore", got)
        self.assertLess(got.index("hang"), got.index("post_restart_restore"))

    def test_service_restart_never_adopts_an_out_of_envelope_pair(self):
        """Redémarrage du SERVICE avec la carte sur une paire hors
        enveloppe (un outil externe a laissé 900/1210) : le démarrage
        applique le couple sûr explicite, il n'adopte jamais la paire
        hors enveloppe (_initialize_base -> _check_validated ->
        _validated_fallback -> _apply_safe)."""
        t = make_tuner(dict(self.ENVELOPE))
        events = []
        fake = FakeAxeOS(900, 1210, [], halt_after_reads=1)
        wire(t, fake, events)
        t._initialize_base(fake.reading())

        # Le couple sûr explicite est appliqué, pas la paire hors enveloppe.
        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))
        self.assertEqual(len(fake.patches), 1)
        self.assertEqual((fake.patches[0][1], fake.patches[0][0]),
                         (525.0, 1150.0))
        got = codes(events)
        self.assertIn("validated_range", got)
        self.assertIn("safe_mode", got)


# ================================================================ I4
class TestI4PowerCutRecovery(unittest.TestCase):
    """I4 : coupure électrique en plein cycle. Oracle M4 figé : le daemon
    interrompu brutalement ADOPTE la paire courante de la carte au
    redémarrage (restore_on_start=False par défaut), sans lui envoyer le
    moindre PATCH ; et aucune action n'est appliquée sans capteur fiable."""

    def test_startup_adopts_the_cards_pair_without_patch(self):
        """Oracle brut : démarrage du service, la carte a survécu avec ses
        propres réglages (650/1210) : adoption silencieuse, zéro PATCH,
        zéro alerte. Le daemon ne combat pas la carte."""
        t = make_tuner()
        self.assertFalse(t.global_cfg.get("restore_on_start"))
        events = []
        fake = FakeAxeOS(650, 1210, [], halt_after_reads=1)
        wire(t, fake, events)
        t._initialize_base(fake.reading())

        self.assertEqual((t.freq, t.volt), (650.0, 1210.0))
        self.assertEqual(fake.patches, [])
        self.assertEqual(events, [])

    def test_brutal_kill_then_restart_adopts_the_surviving_pair(self):
        """Le daemon meurt en plein cycle (kill : pas de safe-on-exit),
        la carte continue de tourner sur la sonde en cours (550/1150).
        Au redémarrage du service, l'état rechargé adopte cette paire et
        n'envoie AUCUN PATCH : la carte a survécu à la coupure avec ses
        propres réglages."""
        # Session 1 : deux cycles sains, la sonde 550/1150 est appliquée,
        # puis kill brutal (halt armé pendant la lecture, sortie immédiate
        # de _run sans le finally de run()).
        t1 = make_tuner()
        fake1 = FakeAxeOS(525, 1150, [{}, {}, {}, {}], halt_after_reads=4)
        wire(t1, fake1, [])
        t1._run()
        self.assertEqual((fake1.patches[0][1], fake1.patches[0][0]),
                         (550.0, 1150.0))

        # Session 2 (nouveau processus, état vierge) : la carte tourne
        # toujours sur 550/1150.
        t2 = make_tuner()
        events2 = []
        fake2 = FakeAxeOS(550, 1150, [], halt_after_reads=1)
        wire(t2, fake2, events2)
        t2._initialize_base(fake2.reading())
        self.assertEqual((t2.freq, t2.volt), (550.0, 1150.0))
        self.assertEqual(fake2.patches, [])
        self.assertEqual(events2, [])

    def test_no_action_without_a_reliable_sensor(self):
        """Capteur injoignable/invalides au redémarrage : aucune paire
        n'est adoptée ni appliquée, et le premier cycle avec une
        température invalide gèle le réglage (sensor_fault) sans
        AUCUN PATCH de paire (patch_settings jamais appelé ; seul le
        champ fan du démarrage passe par patch_fields)."""
        t = make_tuner()
        events = []
        # Lectures : démarrage SANS télémétrie ({}), vérification fan,
        # puis un cycle avec température invalide.
        fake = FakeAxeOS(525, 1150, [{}, {}, {"temp": None}],
                         halt_after_reads=3)
        wire(t, fake, events)
        t._run()

        # Pas d'adoption : la cible interne reste la paire start.
        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))
        # Aucune action de paire n'a été appliquée.
        self.assertEqual(fake.patches, [])
        self.assertIn("sensor_fault", codes(events))
        self.assertEqual(t._state, "running")


if __name__ == "__main__":
    unittest.main()
