# bitaxe-autotune 2.3.0

## FR : webhook, diagnostic réseau, ventilation anticipative

**Le problème constaté en v2.2.0** : trois manques révélés par la nuit du
23-24/12. (1) La config régénérée par le wizard perdait le webhook : plus
d'alertes téléphone, silencieusement. (2) L'intervention de bitaxe-New du
24/12 matin (blocage après 2 incidents + protection déclenchée sur le
couple sûr) ressemblait à une panne de puce, alors que la cause racine
était un WiFi de cave dégradé (RSSI -78 dBm) : rien dans l'alerte ne le
montrait. (3) L'autofan du firmware ne réagit qu'une fois la puce déjà
chaude : au passage de palier de fréquence, la température ASIC saute
avant que le ventilateur ait accéléré.

**La v2.3.0 corrige les trois** :

- **Webhook demandé par le wizard + filtre de sévérité** : l'assistant de
  configuration demande l'URL du webhook (`http(s)://...`, validée,
  re-demandée si invalide), une config régénérée garde donc ses alertes.
  Nouvelle clé `alert.min_level` (info, warn, error, critical, défaut
  **warn**) : à warn, les avis `performance_accept` de routine (~1
  message/11 min/carte en montée) ne partent plus au webhook ; les
  incidents et interventions partent toujours. `info` restaure l'ancien
  comportement. **Seul le webhook est filtré** : le journal et le
  `--status` gardent tout, la commande `alert_command` n'est pas filtrée.
  La valeur `warning` est normalisée en `warn`.
- **Diagnostic réseau au passage en intervention** : ping (4 paquets)
  + interrogation de l'API au moment du blocage ; si la carte répond,
  l'alerte `autonomy_intervention` et le journal embarquent `wifiRSSI`,
  `wifiStatus` et la latence ; si elle reste muette, le nombre d'échecs
  consécutifs et la durée de silence. L'intervention du 24/12 aurait
  affiché « WiFi -78 dBm » d'emblée.
- **Ventilation anticipative** (clés `fan_*` dans
  `[miner.<nom>.regulation]`, `fan_enabled = false` restaure le
  comportement 2.2) :
  - **Au démarrage**, PATCH d'alignement de chaque carte :
    `autofanspeed=1`, `temptarget = asic_zone_low - 1` (59 °C avec les
    zones par défaut, suit la zone si vous la changez),
    `minFanSpeed = fan_floor_pct` (20), **vérifié par relecture** ; si la
    relecture échoue, les boosts sont désactivés pour la session et
    l'autofan du firmware reste maître.
  - **Boost au passage de seuil** (edge-triggered) : à la PREMIÈRE
    lecture ASIC ≥ 0,90 × asic_zone_low (54 °C), puis à la première ≥
    0,95 × (57 °C), le plancher passe à `fan_boost_ratio × la vitesse
    MESURÉE` (champ `fanspeed`, défaut 1,5), plafonné à `fan_max_pct`
    (89, toujours < 90 : la marge haute reste à l'autofan). Maximum
    **2 boosts par épisode**, posé à l'entrée de palier uniquement,
    **jamais composé entre cycles** ; quand le PATCH de la sonde de
    montée et le plancher tombent dans le même cycle, ils partent en
    **une seule requête**.
  - **Zone VR prioritaire** : tant que le VR est dans sa zone cible
    [80, 82), le plancher décroît de `fan_vr_decay` (30 %) par cycle
    jusqu'à ce que la vitesse mesurée repasse au-dessus du plancher
    (l'autofan reprend la main), jamais sous le plancher de départ ;
    **aucun boost ASIC armé tant que le VR est en zone** (l'ASIC reste
    ignoré uniquement pour le plancher ventilateur, jamais pour la
    sécurité).
  - **Retour** : `fan_return_reads` (2) lectures ASIC consécutives sous
    le premier seuil (54 °C) rétablissent le plancher de départ et
    réinitialisent l'épisode.
  - Le plancher **ne tire jamais le ventilateur vers le bas** : il ne
    fait que monter le minimum. `fanspeed`, `fanrpm` et `minFanSpeed`
    sont journalisés à chaque évaluation pour juger de l'effet.

**Nouvelles clés** : `alert.min_level` (global, défaut warn) ;
`regulation.fan_enabled` (true), `fan_floor_pct` (20), `fan_boost_ratio`
(1,5), `fan_max_pct` (89), `fan_boost_ratio_low` (0,90),
`fan_boost_ratio_high` (0,95), `fan_vr_decay` (0,30), `fan_return_reads`
(2), `fan_startup_config` (true). Configs v2.2 compatibles telles quelles
(les défauts s'appliquent).

**Synchronisation des tests** : `test_regulation_v20.py` (reprise :
resume_stability_s 90 s depuis la v2.1.2, plus 30 min), `test_v164.py`
(fenêtre 600 s / 40 échantillons depuis la v2.1.2, plus 300 s / 5),
`test_v170.py` (récupération par le couple sûr appris de la courbe, pas
un preset), `test_v162.py` (la relecture de vérification ventilatoire au
démarrage décale d'un appel le compteur `get_info` de la boucle).

**Tests** : 496 tests unitaires OK (21 skips legacy), 21 phases E2E OK
(la phase 21 démontre l'alignement démarrage + 2 boosts bornés + décroissance
en zone VR + retour au plancher), dry-run INI et JSON OK. Nouveau
`tests/test_v23.py` (48 tests). Validations hors ligne et en simulation
uniquement.

## EN: webhook, network diagnostics, anticipative fan control

**The v2.2.0 problem**: three gaps exposed by the night of Dec 23-24.
(1) A wizard-regenerated config silently lost the webhook: no more
phone alerts. (2) bitaxe-New's intervention on Dec 24th (locked after 2
incidents + a protection firing on the validated safe pair) looked like
a chip fault while the root cause was degraded basement WiFi (RSSI
-78 dBm): nothing in the alert showed it. (3) The firmware's auto-fan
only reacts once the chip is already hot: at a frequency step the ASIC
temperature jumps before the fan has spun up.

**v2.3.0 fixes all three**:

- **Wizard asks for the webhook + severity filter**: the configuration
  wizard now prompts for the webhook URL (`http(s)://...`, validated,
  re-asked when invalid), so a regenerated config keeps its alerts. New
  key `alert.min_level` (info, warn, error, critical, default **warn**):
  at warn the routine `performance_accept` notices (~1 message/11
  min/card while climbing) no longer hit the webhook; incidents and
  interventions always do. `info` restores the old behavior. **Only
  the webhook is filtered**: the log and `--status` keep everything,
  the `alert_command` path is unfiltered. `warning` is normalized to
  `warn`.
- **Network diagnostics on intervention**: ping (4 packets) + an API
  attempt at lock time; if the card answers, the
  `autonomy_intervention` alert and the log carry `wifiRSSI`,
  `wifiStatus` and the latency; if it stays silent, the consecutive
  failure count and silence duration. The Dec 24th intervention would
  have read "WiFi -78 dBm" at a glance.
- **Anticipative fan control** (`fan_*` keys under
  `[miner.<name>.regulation]`; `fan_enabled = false` restores the 2.2
  behavior):
  - **At startup**, one alignment PATCH per card: `autofanspeed=1`,
    `temptarget = asic_zone_low - 1` (59 C with the default zones,
    follows the zone if you change it), `minFanSpeed = fan_floor_pct`
    (20), **verified by reading back**; on failure the boosts are
    disabled for the session and the firmware's auto-fan stays in
    charge.
  - **Edge-triggered boost**: at the FIRST ASIC reading >= 0.90 x
    asic_zone_low (54 C), then at the first >= 0.95 x (57 C), the floor
    becomes `fan_boost_ratio x the MEASURED fan speed` (the `fanspeed`
    field, default 1.5), capped at `fan_max_pct` (89, always < 90: the
    headroom stays with the auto-fan). At most **2 boosts per
    episode**, set only when entering the step, **never composed across
    cycles**; when the probe PATCH and the fan floor fall in the same
    cycle they are **bundled into one request**.
  - **VR zone first**: while the VR sits in its target zone [80, 82),
    the floor decays by `fan_vr_decay` (30%) per cycle until the
    measured speed rises back above the floor (auto-fan takes over),
    never below the starting floor; **no ASIC boost is armed while the
    VR is in zone** (the ASIC is ignored for the fan floor only, never
    for safety).
  - **Return**: `fan_return_reads` (2) consecutive ASIC readings below
    the first threshold (54 C) restore the starting floor and reset the
    episode.
  - The floor **never pulls the fan down**: it only raises the minimum.
    `fanspeed`, `fanrpm` and `minFanSpeed` are logged at each
    evaluation.

**New keys**: `alert.min_level` (global, default warn);
`regulation.fan_enabled` (true), `fan_floor_pct` (20), `fan_boost_ratio`
(1.5), `fan_max_pct` (89), `fan_boost_ratio_low` (0.90),
`fan_boost_ratio_high` (0.95), `fan_vr_decay` (0.30), `fan_return_reads`
(2), `fan_startup_config` (true). v2.2 configs work unchanged (defaults
apply).

**Test sync**: `test_regulation_v20.py` (resume: resume_stability_s has
been 90 s since v2.1.2, not 30 min), `test_v164.py` (600 s / 40-sample
window since v2.1.2, not 300 s / 5), `test_v170.py` (recovery via the
learned safe pair, not a preset), `test_v162.py` (the startup fan
verification read shifts the loop's `get_info` counter by one call).

**Tests**: 496 unit tests OK (21 legacy skips), 21 E2E phases OK (phase
21 demonstrates startup alignment + 2 bounded boosts + VR-zone decay +
return to the starting floor), INI and JSON dry-runs OK. New
`tests/test_v23.py` (48 tests). Offline and simulated validation only.
