# Release notes v2.1.1

## English

### Behavior changes
- **Immediate startup** from the Bitaxe's current live settings (unchanged live
  adoption); `climb_interval_s` default 300 -> **0**: a probe is attempted as
  soon as the current measurement window ends, no more 1-hour wait.
- **Verdict window**: `performance.window_s` 300 -> **600 s** and
  `min_samples` 10 -> **40** (40 samples x 15 s, about 10 min), verdict on
  averages (hashrate, chip temp, VR temp, J/TH).
- `tuning.settle_s` 120 -> **90 s** stabilization after every change.
- **Soft margins** (chip/power/rail within margin of a ceiling): the incident
  latch is no longer armed during the post-change transient (the old 45 s
  reaction); it is only armed once the 90 s settle has elapsed. **Hard
  ceilings** (chip >= max_temp, VR >= max_vr_temp, power >= max) stay immediate.
- `restore_on_start` stays `false`: on startup the tuner adopts the miner's live
  values rather than a snapshot.
- **Safe pair is now learned, not configured**: the wizard no longer asks for
  `safe` values. With no static pair in the config, the fallback pair is derived
  at runtime from the learned curve (lowest confirmed frequency + its voltage),
  so it always follows the tested settings. A static `safe` pair in the config
  still wins when present.

### Packaging
- `.gitattributes` `export-ignore`: archives produced via `git archive`
  (including GitHub auto-generated source zips) exclude `tests/`, `tools/`,
  logs, snapshots, curves and `__pycache__`. The shipped archive contains
  runtime files only.

---

## Français

### Changements de comportement
- **Démarrage immédiat** depuis les valeurs actuelles du Bitaxe (adoption live,
  inchangé) ; `climb_interval_s` par défaut 300 -> **0** : une sonde est tentée
  dès que la fenêtre de mesure en cours est terminée, plus d'attente d'1 h.
- **Fenêtre de verdict** : `performance.window_s` 300 -> **600 s** et
  `min_samples` 10 -> **40** (40 mesures x 15 s, ~10 min), verdict sur les
  moyennes (hashrate, T chip, T VR, J/TH).
- `tuning.settle_s` 120 -> **90 s** de stabilisation après chaque changement.
- **Marges douces** (chip/puissance/rail dans la marge d'un plafond) : le verrou
  d'incident n'est plus armé pendant le transitoire qui suit un changement (la
  réaction à 45 s) ; il ne l'est qu'une fois les 90 s de settling écoulées. Les
  **plafonds durs** (chip >= max_temp, VR >= max_vr_temp, puissance >= max)
  restent immédiats.
- `restore_on_start` reste `false` : au démarrage, le tuner adopte les valeurs
  live du mineur plutôt qu'un snapshot.
- **Paire `safe` apprise, plus configurable** : le wizard ne pose plus les
  questions `safe`. Sans paire statique dans la config, le repli est dérivé à
  l'exécution depuis la courbe apprise (fréquence confirmée la plus basse +
  sa tension), donc il suit toujours les réglages testés. Une paire `safe`
  statique dans la config reste prioritaire si elle est présente.

### Packaging
- `.gitattributes` `export-ignore` : les archives produites via `git archive`
  (y compris les zips source auto-générés par GitHub) excluent `tests/`,
  `tools/`, logs, snapshots, courbes et `__pycache__`. L'archive livrée ne
  contient que le runtime.
