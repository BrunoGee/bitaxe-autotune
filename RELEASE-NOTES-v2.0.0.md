# Release notes 2.0

## English

Version 2.0 changes the promise: instead of a one-shot climb that ends in
a protective lock, the tuner now **regulates continuously**. It searches the
best stable pair, holds it, and keeps improving it, with the same safety
rules that made the previous versions conservative.

### New in 2.0

- **Three-zone VR regulation.** The old soft margin (backoff 5 °C below the
  VR ceiling) is replaced by explicit zones: green below `vr_freeze`
  (82 °C, exploration allowed), orange up to the ceiling (ascent frozen,
  the point holds), red at the ceiling (85 °C, immediate -25 MHz backoff).
  Climbing resumes after 30 minutes of uninterrupted green, from a fresh
  baseline. Three backoffs from the same pair within an hour trigger a
  6-hour anti-oscillation cooldown. Validated points at 81 °C VR, which
  the old soft margin used to reject, are now reachable.
- **Conformity verdict.** Every measurement window is judged against the
  firmware's `expectedHashrate` using the median of the smoothed samples:
  conform at ≥ 98 %, never certified between 85 and 98 %, and a collapse at
  ≤ 85 % without share rejects (silent cores / undervolt) returns to the
  last conform point. A faster but non-conform candidate is rejected.
- **INI configuration.** All settings live in one commented, hand-editable
  INI file (`config.example.ini`), with clear French errors naming the
  section and key, booleans accepting oui/non, and safe documented
  defaults. The JSON format of 1.x still loads.
- **Per-card memory.** The learned voltage curve is keyed by the card's
  MAC address, stored inside the JSON file. Renaming a miner in the config
  keeps its curve; a name conflict between two cards alerts instead of
  overwriting.
- **Background refinement.** Near the frequency ceiling the step drops to
  10 MHz, and every 30 minutes a 10 mV lower voltage is tried at the
  current frequency for a better J/TH, each time validated by a full
  verdict window.
- **Thermal profile with VR target.** The `thermal` mode can optionally
  regulate around a user-chosen VR temperature in addition to the ASIC
  target.
- **Fixes.** The `--no-apply` rehearsal now attributes its measurement
  window to the pair the miner actually reports instead of the internal
  target. Settings PATCH uses `/api/system` with an automatic fallback to
  `/api/system/info` for older firmwares. A latent flaky test (floating
  point boundary at exactly `settle_s`) was fixed.

### Upgrading from 1.7.0

- Copy your `config.json` values into a new `config.ini` (see
  `config.example.ini`), or keep using the JSON file: both formats load.
- `vr_temp_margin_c` no longer applies to the VR; the zones in
  `[miner.<name>.regulation]` replace it.
- Curve files are migrated automatically: on the first successful read the
  card's MAC is written into the existing file, data preserved.
- Default `settle_s` rises from 90 to 120 s and the verdict window requires
  10 samples minimum.

## Français

La version 2.0 change la promesse : au lieu d'une montée unique qui finit
en verrou protecteur, le tuner **régule en continu**. Il cherche le meilleur
couple stable, le tient, et continue de l'améliorer, avec les mêmes règles
de sécurité qui rendaient les versions précédentes prudentes.

### Nouveautés de la 2.0

- **Régulation VR en trois zones.** L'ancienne marge douce (recul 5 °C
  sous le plafond VR) est remplacée par des zones explicites : verte sous
  `vr_freeze` (82 °C, exploration autorisée), orange jusqu'au plafond
  (ascension gelée, le point se tient), rouge au plafond (85 °C, recul
  immédiat de -25 MHz). La montée reprend après 30 minutes de zone verte
  ininterrompue, depuis une baseline fraîche. Trois reculs du même couple
  en une heure déclenchent un cooldown anti-oscillation de 6 h. Les points
  validés à 81 °C de VR, que l'ancienne marge douce rejetait, redeviennent
  atteignables.
- **Verdict de conformité.** Chaque fenêtre de mesure est jugée par rapport
  à l'`expectedHashrate` du firmware via la médiane des échantillons
  lissés : conforme à ≥ 98 %, jamais certifiée entre 85 et 98 %, et un
  effondrement à ≤ 85 % sans rejet de parts (cœurs silencieux /
  sous-voltage) ramène au dernier point conforme. Un candidat plus rapide
  mais non conforme est refusé.
- **Configuration INI.** Tous les réglages vivent dans un fichier INI
  commenté et modifiable à la main (`config.example.ini`), avec des
  erreurs claires en français nommant la section et la clé, des booléens
  acceptant oui/non, et des défauts sûrs documentés. Le format JSON de la
  1.x se charge toujours.
- **Mémoire par carte.** La courbe de tension apprise est indexée par
  l'adresse MAC de la carte, enregistrée dans le fichier JSON. Renommer un
  mineur dans la config conserve sa courbe ; un conflit de nom entre deux
  cartes alerte au lieu d'écraser.
- **Affinage en tâche de fond.** Près du plafond de fréquence le pas passe
  à 10 MHz, et toutes les 30 minutes une tension de 10 mV inférieure est
  testée à fréquence constante pour un meilleur J/TH, à chaque fois
  validée par une fenêtre de verdict complète.
- **Profil thermique avec cible VR.** Le mode `thermal` peut en option
  réguler autour d'une température VR choisie par l'utilisateur, en plus de
  la cible ASIC.
- **Correctifs.** Le répétiteur `--no-apply` attribue désormais sa fenêtre
  de mesure au couple réellement rapporté par le mineur au lieu du couple
  interne. L'écriture des réglages utilise `/api/system` avec repli
  automatique vers `/api/system/info` pour les firmwares plus anciens. Un
  test instable latent (frontière flottante exactement à `settle_s`) a été
  corrigé.

### Migrer depuis la 1.7.0

- Recopiez les valeurs de votre `config.json` dans un nouveau `config.ini`
  (voir `config.example.ini`), ou gardez le fichier JSON : les deux
  formats se chargent.
- `vr_temp_margin_c` ne s'applique plus au VR ; les zones de
  `[miner.<nom>.regulation]` le remplacent.
- Les fichiers de courbe migrent automatiquement : à la première lecture
  réussie, la MAC de la carte est écrite dans le fichier existant, données
  conservées.
- Le `settle_s` par défaut passe de 90 à 120 s et la fenêtre de verdict
  exige au moins 10 échantillons.
