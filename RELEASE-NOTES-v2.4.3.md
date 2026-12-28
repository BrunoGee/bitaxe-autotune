# Release notes v2.4.3

<!-- Version française : voir le résumé en bas / README.fr.md -->

Safety fixes from the community review (issue #1, reported and reproduced in
isolation by maximevaulch, 2026-12-28): every protective write is now
confirmed before it changes the tuner's internal state, and a protective
reduction can never raise the actual frequency.

## Confirmed protective writes

- **A rejected PATCH is unconfirmed** (`_backoff_freq`): the previous
  frequency/voltage target is restored and the stabilisation cooldown is
  NOT armed, so a still-hot miner retries on the next reading instead of
  sitting on a reduction that never happened. The cooldown and the
  measurement reset now commit only after a successful write.
- **Backoffs are computed from the reported frequency**: the step is
  subtracted from `min(internal target, frequency reported by the miner)`.
  After a failed write or an external change in climb mode, the internal
  target could sit above the real frequency; a "protective" reduction now
  always lands below what the miner actually runs, never above it.
- **`corewatch.backoff_freq_step` must be strictly positive** (config
  validation): `0` made every backoff a no-op and a negative value would
  have RAISED the frequency during a protection. `build_config` now rejects
  both with an explicit error.
- **A failed fan PATCH does not consume the boost**: the staged floor is
  rolled back (floor, boost budget, arming flags, counters) when the write
  fails, in both the standalone flush and the probe-bundled path, and the
  regulation retries on the next reading.
- **A dwell-blocked floor decrease keeps the boost budget**: the boost
  counter and threshold flags are reset only when the floor actually
  returns to baseline. A hovering ASIC can no longer obtain a third boost
  through a decrease that the dwell blocked.

## Validation

- 12 new regression tests (`tests/test_v243.py`), one per finding and one
  per preserved behaviour (successful backoff still arms the cooldown,
  return after dwell still resets the budget).
- Full suite: **639 tests green** (627 + 12), 22-phase end-to-end
  simulation green.
- One existing test (`test_red_cascade_keeps_backing_off`) now feeds a
  telemetry frequency matching the internal target: its purpose is the
  cascade SPACING, and the divergence case it used to cover implicitly
  (reported 800 vs internal 850) is asserted explicitly by the new tests.

## Compatibility

- No configuration change is required: the default
  `backoff_freq_step = 25` passes the new validation.
- `--no-apply` keeps its simulated trajectory (rehearsal writes always
  "succeed").
- tuner.py is touched for the first time since v2.4.2 (the v2.4.x freeze
  is lifted for this release only, per the safety invariant at stake: a
  protective action must never increase frequency or voltage).

---

## Résumé (français)

Correctifs de sécurité issus de la revue communautaire (issue #1, signalée
et reproduite en isolation par maximevaulch, 28/12/2026) : toute écriture
protectrice est désormais confirmée avant de modifier l'état interne du
tuner, et une réduction protectrice ne peut jamais remonter la fréquence
réelle. Un PATCH refusé restaure la cible précédente et n'arme pas le
cooldown (nouvelle tentative à la lecture suivante) ; le recul se calcule
depuis la fréquence RAPPORTÉE par le mineur (min(cible interne, fréquence
rapportée)), donc une cible périmée ne peut plus atterrir au-dessus de la
fréquence réelle ; `corewatch.backoff_freq_step` doit être strictement
positif (0 = recul inopérant, négatif = hausse, désormais refusés au
chargement) ; un PATCH ventilateur raté ne consomme plus le boost (plancher
et budget restaurés, nouvelle tentative au cycle suivant) ; une baisse de
plancher bloquée par le dwell conserve le budget de boosts (plus de
troisième hausse sans retour à la baseline). 12 tests de régression
nouveaux, suite complète 639 verts, simulation E2E 22 phases verte.
Aucun changement de configuration requis ; `--no-apply` garde sa
trajectoire simulée. tuner.py est touché pour la première fois depuis la
v2.4.2 : le gel v2.4.x est levé pour cette release uniquement, l'invariant
de sécurité en jeu (une action protectrice ne monte jamais fréquence ni
tension) le justifiant.
