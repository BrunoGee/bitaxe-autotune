# bitaxe-autotune 2.2.0

## FR : Escalier de tension mrv777

**Le problème constaté en v2.1.2** : la tension ne montait jamais depuis une
courbe vide. Les cartes partaient de 1150 mV, montaient en fréquence jusqu'à
la limite de leur silicium à 1150 mV, puis le couple rejeté attendait
`probe_retry_s` (30 min) avant d'être retenté à l'identique. Résultat : un
plateau sous la zone cible avec des rejets silencieux toutes les 30 min, et
aucune chance d'atteindre les points historiques (Old 900/1210, New 850/1280)
qui exigent plus de tension.

**La v2.2.0 implémente l'escalier mrv777 demandé depuis le début du projet**,
tel que lu dans `bitaxe_hashrate_benchmark.py` (boucle lignes 406-443) et
visible dans les benchmarks réels :

- **Conforme → +25 MHz, même tension** (montée verticale, inchangé).
- **Effondrement ou non-conformité → même fréquence, tension +20 mV**
  (`climb_volt_step`, nouvelle clé, défaut 20 mV) : 800/1150 effondre →
  800/1170 → 800/1190... comme le vrai .20 du 21/12 : 1150 mV jusqu'à 775,
  800 effondre → 1170 mV, 800/825 OK, 850 effondre → 1190 mV, 850/875/900 →
  1210 mV, 900 OK.
- **Plus d'attente de 30 min** sur un rejet de sonde fréquence : la marche
  suivante est sondée immédiatement. Les couples déjà rejetés sont sautés
  (la marche d'escalier ne redescend jamais).
- **Plafond** : la marche s'arrête à `max_core_voltage` (1300 mV par défaut) ;
  quand le plafond est atteint, le point conforme se tient et le cooldown ne
  pace plus que ce cas terminal.
- **Précision importante** : seuls les rejets **signatures de sous-tension**
  (effondrement ≤ 85 % ou non-conformité < 98 % de l'`expectedHashrate`)
  arment l'escalier. Un candidat conforme mais pas plus rapide, ou un affinage
  échoué, garde le cooldown simple : plus de tension n'y changerait rien.
- L'effondrement d'une fenêtre de **candidat** devient un rejet silencieux
  (`restore_continue` + escalier) ; l'effondrement d'une fenêtre de
  **référence** reste une vraie protection (incident d'autonomie).
- Tous les plafonds durs sont inchangés : VR 85 °C, ASIC 66 °C, 40 W,
  1300 mV, 900 MHz ; les zones v2.1.2 (80/60-62/82), l'affinage -10 mV en
  zone, les reculs protectifs sans hold et l'anti-oscillation sont conservés.

**Autres changements** :
- Le wizard écrit `config.json` en **permissions 0600** par défaut (le
  fichier peut contenir le mot de passe AxeOS en clair ; un fichier existant
  plus large est resserré).
- Docstring périmé de `_check_rejects` corrigé (mention de la branche
  « support tension » supprimée en v1.6.4 ; sans effet comportemental).
- `tools/sim_e2e.py` : les phases 2, 7, 16, 17 et 20 étaient restées sur les
  sémantiques v2.0 (marge douce ASIC, verrou après rejet, incident VR à
  81 °C) et ne reflétaient plus les zones v2.1.2 ; elles sont réalignées et
  la phase 16 démontre maintenant l'escalier complet 1260 → 1280 → 1300.
  La phase 2 prouve la cadence windowed par horodatage des PATCH (plus de
  dépendance à la vitesse de la machine).

**Nouvelles clés** : `regulation.climb_volt_step` (défaut 20, minimum 1).
Config v2.1.x compatible telle quelle.

**Tests** : 448 tests unitaires (exactement les 4 échecs v2.0.2 connus, sans
rapport avec ce changement, + 21 skip), 20 phases E2E OK, dry-run INI et JSON
OK. Nouveau `tests/test_staircase_v220.py` (14 tests). Validations hors
ligne et en simulation uniquement.

## EN: mrv777 voltage staircase

**The v2.1.2 problem**: the voltage never rose from an empty curve. Cards
climbed at 1150 mV to their silicon limit, then the rejected pair idled out
`probe_retry_s` (30 min) before being retried identically - a plateau below
the target zone with silent rejections every 30 minutes, and no path to the
historical points (Old 900/1210, New 850/1280) that need more voltage.

**v2.2.0 implements the mrv777 staircase requested from the start**, as read
in `bitaxe_hashrate_benchmark.py` (loop lines 406-443) and visible in the
real benchmarks:

- Conform -> +25 MHz, same voltage (vertical climb, unchanged).
- **Collapse or non-conformity -> same frequency, voltage +20 mV**
  (`climb_volt_step`, new key, default 20): 800/1150 collapses ->
  800/1170 -> 800/1190... mirroring the real .20 card of Dec 21st.
- **No more 30-minute wait** on a rejected frequency probe: the next stair
  is probed immediately; already rejected pairs are skipped.
- Capped by `max_core_voltage` (default 1300 mV); at the ceiling the
  conform point simply holds (the cooldown then only paces that terminal
  case).
- Only **under-voltage signatures** (collapse <= 85% or non-conformity
  < 98% of `expectedHashrate`) arm the stairs. A conform-but-slower
  candidate or a failed refinement keeps the plain cooldown: more voltage
  would not help them.
- A **candidate** window collapse becomes a quiet rejection
  (`restore_continue` + staircase); a **reference** window collapse remains
  a true protection (autonomy incident).
- All hard ceilings unchanged (VR 85 C, ASIC 66 C, 40 W, 1300 mV,
  900 MHz); v2.1.2 zones, in-zone -10 mV refinement, protective backoffs
  without hold and anti-oscillation are preserved.

**Other changes**: the wizard writes `config.json` with **0600 permissions**
by default (it may embed the AxeOS password in clear text); stale
`_check_rejects` docstring fixed; `tools/sim_e2e.py` phases 2, 7, 16, 17 and
20 realigned with the v2.1.2 zone semantics (they still encoded v2.0
behaviours), phase 16 now demonstrates the full 1260 -> 1280 -> 1300
staircase, and phase 2 proves the windowed cadence from PATCH timestamps
instead of machine-speed-dependent deadlines.

**New key**: `regulation.climb_volt_step` (default 20, minimum 1). v2.1.x
configs work unchanged.

**Tests**: 448 unit tests (exactly the 4 known v2.0.2 failures, unrelated to
this change, + 21 skips), 20 E2E phases OK, INI and JSON dry-runs OK. New
`tests/test_staircase_v220.py` (14 tests). Offline and simulated validation
only.
