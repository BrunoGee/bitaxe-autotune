# bitaxe-autotune 2.0.1

## English

Fixes applied after the 2.0.0 review. No new feature; the public behaviour stays windowed regulation.

- Removed the `legacy` performance policy. `performance.policy` is now ignored and always forced to `windowed`; old config files containing `policy = "legacy"` load with a warning instead of restoring the pre-1.6.4 single-sample/support algorithm.
- Removed the `PATCH /api/system/info` settings fallback. Settings are written only to `PATCH /api/system`, which is the route used by all inspected official ESP-Miner v2.x firmwares. A 404/unknown-route now fails loudly. `GET /api/system/info` remains telemetry only.
- Protective backoff never raises voltage. During a VR red-zone backoff the voltage can only stay unchanged or drop toward the learned curve; a safety clamp guarantees `new_volt <= old_volt`.
- A voltage refinement (`-10 mV`) can only start from a currently conform point (`last_verdict == "conform"` and `conform_pair == pair`). It is never chained after a `non_conform` verdict.
- Conformity certification is no longer sticky: when the currently trusted `conform_pair` measures `non_conform` or `collapse`, it is dropped as a restore target, and `reset_measurement()` clears it so a fresh baseline is required.
- Measurement windows now reject gaps: samples must be contiguous within `max_gap_s` (at least two sample intervals and two expected window spacings). Elapsed time alone no longer certifies a window with a long hole.
- MAC-indexed curve persistence kept, with the 2.0.0 safety rules: no write before MAC identification, conflict is read-only and never overwrites, unknown MAC starts a full exploration, `ASICModel` is checked, and the MAC is truncated in alerts.

Validation: full unittest suite, E2E simulation and dry-run are green on the extracted archive. These remain offline/simulated checks, not BM1370 hardware validation.

## Français

Correctifs appliqués après la revue de la 2.0.0. Pas de nouvelle fonction ; le comportement public reste la régulation « windowed ».

- Suppression du mode `legacy`. `performance.policy` est ignoré et forcé à `windowed` ; un ancien fichier contenant `policy = "legacy"` charge avec un avertissement au lieu de restaurer l’ancien algorithme pré-1.6.4.
- Suppression du repli `PATCH /api/system/info`. Les réglages ne sont écrits que vers `PATCH /api/system`, route utilisée par tous les firmwares ESP-Miner v2.x officiels inspectés. Un 404 ou « unknown route » échoue franchement. `GET /api/system/info` reste de la télémétrie.
- Pendant un recul protecteur, la tension ne monte jamais. En zone rouge VR, elle reste inchangée ou descend selon la courbe apprise ; un clamp de sécurité garantit `new_volt <= old_volt`.
- Un affinage de tension (`-10 mV`) ne peut partir que d’un point actuellement conforme (`last_verdict == "conform"` et `conform_pair == pair`). Il n’est jamais enchaîné après un verdict `non_conform`.
- La certification de conformité n’est plus collante : si le `conform_pair` courant mesure `non_conform` ou `collapse`, il est retiré comme cible de restauration, et `reset_measurement()` le vide pour exiger une nouvelle baseline.
- Les fenêtres de mesure rejettent les trous : les échantillons doivent être contigus dans `max_gap_s` (au moins deux intervalles d’échantillonnage et deux espacements attendus de fenêtre). La durée écoulée seule ne certifie plus une fenêtre percée d’un long trou.
- Persistance de courbe indexée par MAC conservée, avec les règles 2.0.0 : aucune écriture avant identification par MAC, conflit en lecture seule sans écrasement, MAC inconnue = exploration complète, `ASICModel` vérifié, MAC tronquée dans les alertes.

Validation : suite unitaire complète, simulation E2E et dry-run au vert sur l’archive extraite. Ce restent des validations hors ligne/simulées, pas une validation matérielle BM1370.
