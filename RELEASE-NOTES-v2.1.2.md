# bitaxe-autotune 2.1.2

## FR : Régulation continue par zones cibles

**Le problème constaté en v2.1.1** : l'affinage (-10 mV) se déclenchait sur
simple timer de 30 min, sans condition thermique, et son verdict exigeait un
gain strict de hashrate. Le bruit de mesure le faisait échouer, et chaque échec
escaladait : gel, incident d'autonomie, retour au couple sûr. Résultat : les
cartes oscillaient 500↔525 / 525↔550 MHz sans fin, en effaçant toute la
progression.

**La v2.1.2 remplace cette logique par une régulation par zones**, conforme au
plan convenu :

| VR | ASIC | Action |
|---|---|---|
| < 76 °C et < 57 °C | | Montée **+25 MHz** (grossière), fenêtre de verdict |
| ≥ 76 °C ou ≥ 57 °C (sous la zone) | | Montée **+10 MHz** (approche fine) |
| 80-82 °C | ou 60-62 °C | **Zone cible atteinte** : point tenu, affinage -10 mV périodique |
| 82-85 °C | ou 62-66 °C | **Gel** : le point se tient, pas de recul |
| > 85 °C | ou > 66 °C | **Recul immédiat -25 MHz**, en cascade tant que dépassé, avec pause de stabilisation (`settle_s`, 90 s) entre chaque pas |

Règles transverses :
- La montée (tout pas) n'est autorisée que si VR < 80 °C **et** ASIC < 60 °C.
  La zone est atteinte dès qu'**un** des capteurs entre dans sa zone.
- L'approche fine démarre à 95 % du plancher de zone (`fine_approach_ratio`),
  pour entrer dans la zone sans la dépasser. C'est la réponse au piège
  « >85 °C → -25 MHz → sous 80 °C → +25 MHz → >85 °C » : après un recul on ne
  remonte jamais en pas grossier.
- L'affinage ne se déclenche **qu'en zone** (stable + conforme + timer 30 min).
  Son verdict est la conformité ≥ 98 % **et** une perte ≤ `refine_tolerance`
  (1 %) : un affinage échange un poil de hashrate contre de la tension/chaleur,
  il n'est jamais jugé sur un gain strict.
- **Tous les rejets de sonde sont silencieux** (affinage comme fréquence) :
  retour au point conforme, on continue. Le couple rejeté part en cooldown
  (`probe_retry_s`, 30 min). Plus aucun gel, incident d'autonomie ni retour au
  couple sûr pour un simple rejet de mesure.
- Les incidents d'autonomie restent réservés aux vraies protections : échec de
  PATCH, effondrement de la fenêtre de référence, instabilité sur rejets de
  shares, capteur défaillant.
- Les reculs protectifs (-25 MHz) ne déclenchent plus de gel non plus : la
  carte reste dans sa région, baseline fraîche au nouveau couple. La cascade
  est espacée de `settle_s` pour laisser la température réagir.
- La marge ASIC logicielle (`temp_margin_c`, recul à 63 °C) est **remplacée**
  par le gel de zone 62-66 °C ; le plafond dur 66 °C recule toujours
  immédiatement. Anti-oscillation (3 reculs du même couple/1 h → cooldown 6 h)
  conservée. Plafonds durs inchangés (85 °C VR, 66 °C ASIC, 40 W, 900 MHz,
  1300 mV).

Nouvelles clés `regulation` (défauts entre parenthèses) :
`vr_zone_low` (80), `asic_zone_low` (60), `asic_zone_high` (62),
`fine_approach_ratio` (0.95), `fine_freq_step` (10), `refine_tolerance` (0.01),
`probe_retry_s` (1800). Comme `vr_freeze`, les défauts sont automatiquement
rabotés si les plafonds de la config sont plus bas (avec avertissement).

Statut : le bloc `zones_v212` expose la géométrie des zones, l'état du gel ASIC
et les couples en cooldown ; `performance.status` expose `rejected_pairs`,
`evaluation_kind` et les nouveaux paramètres.

**Compatibilité** : aucune clé existante ne change de sens ; une config v2.1.1
fonctionne telle quelle avec les nouvelles zones par défaut. Mode thermique et
mode efficacité inchangés.

**Tests** : 434 tests (18 nouveaux dans `test_zone_v212.py` : zones, pas
grossier/fin, verdict d'affinage, rejets silencieux, cooldown, cascade espacée,
gel ASIC, points atterris réalistes). Les 4 échecs historiques de
synchronisation v2.0.2 restent connus et inchangés.

## EN: Continuous zone-based regulation

**The v2.1.1 flaw**: the -10 mV refinement fired on a bare 30-minute timer
with no thermal gate and was judged on a strict hashrate gain. Measurement
noise failed it, and every failure escalated: hold, autonomy incident, return
to the safe pair. The cards oscillated 500↔525 / 525↔550 MHz endlessly.

**v2.1.2 replaces it with zone-based regulation**: climb +25 MHz while both
sensors are below 95% of their zone floor (VR 80 / ASIC 60), climb +10 MHz
once either reaches it, hold the point in the zone (VR 80-82 or ASIC 60-62)
with a periodic -10 mV refinement judged on conformity plus noise tolerance
(`refine_tolerance` 1%), freeze above the zone, immediate -25 MHz cascade
spaced by `settle_s` above the hard ceilings. All probe rejections are quiet:
restore to the conform point, continue, rejected pair on a 30-minute cooldown.
Protective backoffs no longer latch a hold either; autonomy incidents are
reserved for real protections (PATCH failures, reference-window collapse,
share-reject instability, sensor faults). The old ASIC soft margin is replaced
by the 62-66 °C freeze zone. New `regulation` keys: `vr_zone_low`, 
`asic_zone_low`, `asic_zone_high`, `fine_approach_ratio`, `fine_freq_step`,
`refine_tolerance`, `probe_retry_s` - all clamped automatically like
`vr_freeze` when the configured ceilings are lower. Existing configs work
unchanged. 434 tests, 18 new.
