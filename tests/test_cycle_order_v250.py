"""v2.5.0 step 0c: cycle decision order, frozen on main @ 213560a.

Étape 0 du plan v2.5.0 (filet de sécurité) : uniquement des tests, zéro
ligne de production. La boucle _run (tuner.py:2899-3094) traite les
événements dans un ordre précis ; quand deux conditions sont vraies en
même temps, celle traitée en premier gagne. Ce fichier fige la séquence
des décisions (actions et alertes dans l'ordre) sur un mineur factice
qui déclenche plusieurs conditions SIMULTANÉMENT.

Checklist de lecture de _run (addendum M7, 13 points), telle que la
golden la démontre :

 1. lecture API et branche panne/rétablissement (le scénario garde
    l'API joignable ; la branche None est couverte par 0b/I2) ;
 2. uptime et confirmation de redémarrage : la chute d'uptime CONFIRME
    le restart demandé au cycle 8 (design B v2.4.4) ;
 3. paire rapportée, retry fan de démarrage, autodétection cœurs,
    identité de courve (passifs ici) ;
 4. restauration après redémarrage : _restore_start_after_restart
    ré-applique la paire start AVANT toute adoption ou sonde (cycle 9) ;
 5. sûreté : _check_safety, plafonds durs dans l'ordre température ->
    VR -> puissance (cycles 3, 4 et 5) ;
 6. enveloppe validée : _check_validated ne rejette la paire externe
    hors enveloppe que si la sûreté n'a pas agi (cycle 3 : 900/1210 +
    surchauffe en même temps, la sûreté gagne), puis sync paire
    validée/efficacité ;
 7. hang : _check_hang, le gel persistant demande un restart au cycle 8 ;
 8. rejets : _check_rejects, signal PUR évalué dans le MÊME cycle que
    l'action de sûreté (cycle 3 : reject_rate après le PATCH protecteur) ;
 9. protections puis fan : _protective_checks (rien à faire ici) ;
10. efficacité/sonde : _fan_evaluate + _tuning_step ne courent qu'aucun
    chien de garde n'a agi (la sonde du cycle 2 est la dernière décision
    de son cycle) ;
11. autonomie (désactivée dans ce scénario pour garder la golden
    lisible : _autonomy_update rend acted inchangé) ;
12. santé cœurs et statut (écritures passives) ;
13. attente hors step_once : _halt.wait(sample_s).

L'étape 3 du plan (step_once) devra reproduire LA MÊME séquence : le
test golden compare la liste entière, événement par événement.
"""

import tempfile
import unittest
from unittest import mock

from bitaxe_autotune.config import build_config
from bitaxe_autotune.tuner import MinerTuner


BASE_MINER = {
    "name": "order",
    "ip": "10.0.0.1",
    "mode": "climb",
    "start": {"frequency": 525, "coreVoltage": 1150},
    # Boucle rapide (cf. 0b) : fenêtre 0.05 s / 2 échantillons, reculs
    # protecteurs à chaque cycle, hang confirmé en une lecture. Un seul
    # intervalle de rejets suffit (regulation.reject_confirm_cycles=1)
    # pour que le signal de rejets soit visible dans le cycle simultané.
    "tuning": {"sample_interval_s": 0.05, "settle_s": 0,
               "hang_identical_reads": 3, "hang_confirm_readings": 1,
               "hang_confirm_interval_s": 0.01},
    "performance": {"window_s": 0.05, "min_samples": 2},
    "autonomy": {"enabled": False},
    "corewatch": {"enabled": False},
    "regulation": {"reject_confirm_cycles": 1},
    # « validated » n'est pas exprimable en INI (dette T5) : build_config.
    "validated": {"max_frequency": 875,
                  "min_core_voltage": 1150,
                  "max_core_voltage": 1210},
    "safe": {"frequency": 525, "coreVoltage": 1150},
}

# Lectures du scénario, UNE ENTREE PAR LECTURE get_info :
#   r1  démarrage (carte à 600/1200, dans l'enveloppe) ;
#   r2  vérification du fan de démarrage ;
#   r3  cycle 1 : sain (échantillon 1 de la fenêtre) ;
#   r4  cycle 2 : sain (baseline mesurée -> sonde 625/1200 appliquée) ;
#   r5  cycle 3 : SIMULTANÉ : paire externe 900/1210 (hors enveloppe) +
#       chip 70 °C (>= 66) + VR 90 °C (>= 85) + 45 W (>= 40) + hashrate
#       gelé + 30 parts rejetées sur 100 ;
#   r6  cycle 4 : la carte est sur la paire du premier recul 600/1180,
#       la surchauffe chip persiste (70 °C) -> nouveau recul protecteur ;
#   r7  cycle 5 : chip revenu normal, VR rouge persiste (90 °C) ;
#   r8  cycle 6 : tout normal, hashrate gelé (fenêtre post-recul 1/2) ;
#   r9  cycle 7 : hashrate gelé (fenêtre 2/2 -> re-baseline ; la sonde
#       reste bloquée par la garde de reprise VR) ;
#   r10 cycle 8 : hashrate gelé (3/3 -> hang ; confirmation désactivée
#       par hang_confirm_readings=1, comportement pré-1.5) -> POST
#       restart ;
#   r11 cycle 9 : chute d'uptime -> redémarrage CONFIRMÉ -> restauration
#       de la paire start ;
#   r12 cycle 10 : attente de santé post-redémarrage (hold) ;
#   r13 cycle 11 : hold (arrêt de la boucle par le harnais).
FROZEN = {"hashRate": 1200.0, "hashRate_1m": 1200.0, "hashRate_10m": 1200.0}
SCRIPT = [
    {}, {},
    {}, {},
    {"frequency": 900, "coreVoltage": 1210, "temp": 70, "vrTemp": 90,
     "power": 45, "sharesRejected": 30, **FROZEN},
    {"temp": 70, "vrTemp": 90, "power": 45, **FROZEN},
    {"vrTemp": 90, **FROZEN},
    dict(FROZEN),
    dict(FROZEN),
    dict(FROZEN),
    dict(FROZEN),
    {},
    {},
]
HALT_AFTER_READS = 13


class FakeAxeOS:
    """Mineur factice avec état (même harnais que 0b, cf.
    test_invariants_v250.py)."""

    def __init__(self, freq, volt):
        self.frequency = float(freq)
        self.coreVoltage = float(volt)
        self.uptime = 1000.0
        self.patches = []
        self.field_patches = []
        self.restarts = 0
        self.reboots_pending = 0
        self.reboot_on_restart = True
        self.get_calls = 0

    def reading(self):
        hr = 1200.0 + (self.get_calls % 5) * 0.37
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
            self.uptime += 1.0
        if self.halt is not None and self.get_calls >= self.halt_after_reads:
            self.halt.set()
        idx = min(self.get_calls - 1, len(SCRIPT) - 1)
        entry = SCRIPT[idx]
        values = self.reading()
        if entry:
            values.update(entry)
        return values


def run_scenario():
    """Exécute le scénario complet et retourne (events, fake, tuner).

    events : liste plate (kind, ...) des actions et alertes DANS L'ORDRE
    où le cycle les prend. L'étape 3 (step_once) devra reproduire la
    même liste, un pas par cycle.
    """
    raw = {
        "status_dir": tempfile.mkdtemp(),
        "snapshot_dir": tempfile.mkdtemp(),
        "curve_dir": tempfile.mkdtemp(),
        "miners": [dict(BASE_MINER)],
    }
    cfg = build_config(raw)
    alerter = mock.Mock()
    t = MinerTuner(cfg["miners"][0], cfg["global"], alerter)
    events = []
    fake = FakeAxeOS(600, 1200)
    fake.halt = t._halt
    fake.halt_after_reads = HALT_AFTER_READS
    t.api = mock.Mock()
    t.api.get_info.side_effect = fake.get_info

    def patch_settings(volt, freq, extra=None):
        fake.patches.append((float(volt), float(freq)))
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
            fake.reboots_pending += 1
        events.append(("restart",))
        return True
    t.api.restart.side_effect = restart

    def alert(miner_name, code, message, data=None, level=None):
        events.append(("alert", code, level))
    t.alerter.alert.side_effect = alert

    t._run()
    return events, fake, t


# La golden : la séquence EXACTE des décisions, cycle par cycle.
# Chaque commentaire désigne le cycle qui a produit les événements.
GOLDEN = [
    # démarrage : alignement du fan (point 3 de la checklist)
    ("fields", (("autofanspeed", 1), ("minFanSpeed", 20),
                ("temptarget", 59))),
    # cycle 2 : fenêtre baseline mesurée (non conforme : 1201 GH/s
    # attendus 1236), PUIS sonde de montée 625/1200 (point 10 : la
    # sonde ne court qu'aucun chien de garde n'a agi)
    ("alert", "performance_baseline", "INFO"),
    ("alert", "performance_non_conform", "WARN"),
    ("patch", 1200.0, 625.0),
    # cycle 3 SIMULTANÉ : la sûreté gagne sur l'enveloppe validée
    # (point 5 avant point 6) : recul protecteur 600/1180 calculé sur
    # la paire rapportée, sans preset safe qui pourrait remonter la
    # paire, puis le signal PUR de rejets dans le même cycle (point 8)
    ("patch", 1180.0, 600.0),
    ("alert", "overtemp", "WARN"),
    ("alert", "reject_rate", "WARN"),
    # cycle 4 : la surchauffe chip persiste : nouveau recul 575/1160
    ("patch", 1160.0, 575.0),
    ("alert", "overtemp", "WARN"),
    # cycle 5 : le plafond dur VR à son tour : recul 550/1150
    ("patch", 1150.0, 550.0),
    ("alert", "vr_overtemp", "WARN"),
    # cycle 7 : les reculs protecteurs ont invalidé la mesure ; la
    # fenêtre se re-mesure sur les lectures gelées et re-certifie une
    # baseline (550/1150). La sonde de montée est bloquée par la garde
    # de reprise VR (resume_stability_s non écoulé) : aucun PATCH.
    ("alert", "performance_baseline", "INFO"),
    # cycle 8 : hang (3 lectures gelées, confirmation désactivée) :
    # le restart est une DEMANDE (design B)
    ("alert", "hang", "WARN"),
    ("restart",),
    # cycle 9 : la chute d'uptime CONFIRME le redémarrage (point 2),
    # la restauration de la paire start précède toute reprise (point 4)
    ("patch", 1150.0, 525.0),
    ("alert", "post_restart_restore", "INFO"),
]


class TestCycleOrderGolden(unittest.TestCase):

    def test_golden_sequence(self):
        """La séquence des décisions est figée : toute divergence (ordre,
        action ajoutée ou retirée) est un changement de comportement."""
        events, fake, t = run_scenario()
        self.assertEqual(events, GOLDEN)
        # compléments d'état : un seul restart, la boucle s'est arrêtée
        # proprement, la paire restaurée est la paire start
        self.assertEqual(fake.restarts, 1)
        self.assertEqual((t.freq, t.volt), (525.0, 1150.0))
        self.assertTrue(t._post_restart_hold)

    def test_priority_order_assertions(self):
        """Les relations d'ordre de la checklist M7, en clair."""
        events, fake, t = run_scenario()

        def idx(kind, detail):
            for i, e in enumerate(events):
                if kind == "alert" and e[0] == "alert" and e[1] == detail:
                    return i
                if kind == "patch" and e[0] == "patch" \
                        and (e[1], e[2]) == detail:
                    return i
            self.fail(f"événement absent : {kind} {detail}")

        # point 5 avant point 6 : la sûreté est traitée avant l'enveloppe
        # validée quand les deux sont vraies en même temps, sans preset
        # safe qui pourrait remonter la paire pendant la surchauffe.
        alert_codes = [e[1] for e in events if e[0] == "alert"]
        self.assertNotIn("validated_range", alert_codes)
        self.assertNotIn("safe_mode", alert_codes)
        self.assertLess(idx("patch", (1180.0, 600.0)),
                        idx("alert", "overtemp"))
        # point 5 : dans la sûreté, plafond dur chip avant plafond dur VR.
        first_overtemp = idx("alert", "overtemp")
        second_overtemp = events.index(
            ("alert", "overtemp", "WARN"), first_overtemp + 1)
        self.assertLess(second_overtemp, idx("alert", "vr_overtemp"))
        # point 5 avant le hang : la protection thermique précède le
        # chien de garde de gel.
        self.assertLess(idx("alert", "vr_overtemp"), idx("alert", "hang"))
        # point 8 : le signal de rejets est évalué dans le même cycle que
        # l'action, après elle, et avant toute action du cycle suivant.
        self.assertGreater(idx("alert", "reject_rate"),
                            idx("patch", (1180.0, 600.0)))
        self.assertLess(idx("alert", "reject_rate"),
                        idx("patch", (1160.0, 575.0)))
        # point 10 : la sonde de montée est la dernière décision de son
        # cycle ; la décision suivante appartient au cycle d'après.
        self.assertLess(idx("patch", (1200.0, 625.0)),
                        idx("patch", (1180.0, 600.0)))
        # point 2/4 : la restauration suit immédiatement la confirmation
        # du redémarrage ; le PATCH juste après le POST de restart est
        # la paire start, jamais autre chose.
        restart_idx = events.index(("restart",))
        self.assertEqual(events[restart_idx + 1],
                         ("patch", 1150.0, 525.0))
        self.assertEqual(events[restart_idx + 2],
                         ("alert", "post_restart_restore", "INFO"))


if __name__ == "__main__":
    unittest.main()
