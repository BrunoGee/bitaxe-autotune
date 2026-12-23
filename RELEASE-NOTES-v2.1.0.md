# v2.1.0 — comportement de mesure façon benchmark

## Changements de comportement
- Démarrage immédiat depuis les valeurs actuelles du Bitaxe (adoption live,
  inchangé) ; `climb_interval_s` par défaut 300 → **0** : une sonde est tentée
  dès que la fenêtre de mesure en cours est terminée, plus d'attente d'1 h.
- Fenêtre de verdict : `performance.window_s` 300 → **600 s** et
  `min_samples` 10 → **40** (40 mesures × 15 s ≈ 10 min), verdict sur les
  moyennes (hashrate, T chip, T VR, J/TH).
- `tuning.settle_s` 120 → **90 s** de stabilisation après chaque changement.
- **Marges douces** (température/puissance/rail dans la marge) : le verrou
  d'incident n'est plus posé pendant le transitoire (45 s après un changement) ;
  il n'est posé qu'une fois les 90 s de settling écoulées. Les **plafonds durs**
  (chip ≥ max_temp, VR ≥ max_vr_temp, puissance ≥ max) restent immédiats.
- `restore_on_start` reste `false` : au démarrage on adopte les valeurs live
  du Bitaxe plutôt qu'un snapshot.

## Packaging
- `.gitattributes` `export-ignore` : les releases construites via
  `git archive` excluent `tests/`, `tools/`, logs, snapshots, courbes et
  `__pycache__`. Le zip livré ne contient plus que le runtime.
