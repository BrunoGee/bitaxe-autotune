# Release notes v2.4.4

<!-- Version française : voir le résumé en bas / README.fr.md -->

Fixes from the multi-model review of the v2.4.3 code base (2026-12-28):
every protective action is now CONFIRMED before it consumes a budget or
arms a cooldown, a restart is a request that the uptime drop confirms, and
the firmware's own overheat backoff is detected instead of silently
fighting it.

## Confirmed restarts (design B)

- **A restart POST is only a REQUEST** (`_restart`): the recovery (restore
  the configured start pair, hold tuning, reset the core window) is armed
  by `_confirm_restart_recovery()` when the run loop sees the uptime DROP,
  never by the POST alone. A reboot that never happens can no longer leave
  the tuner waiting for a restore that will never come.
- **`restart_not_confirmed` (WARN)**: after `tuning.restart_confirm_s`
  (default 300 s) without an uptime drop, the tuner alerts, clears the
  request marker and continues tuning.
- **`--no-apply` rehearsals** arm the recovery immediately (no real reboot
  will ever confirm them), so the same path stays exercised.

## Confirmed protective actions

- **Backoff base = the reported pair** (`_backoff_freq`): the reduction is
  computed from the frequency AND voltage the miner reports, falling back
  to the last pair the run loop memorized (`_last_reported_pair`). With
  neither, the backoff is REFUSED with a `sensor_fault` alert: a reduction
  from a guessed frequency could raise the real one.
- **A protective backoff may drop below the configured floor** (never
  below 50 MHz): `_apply(envelope_floor=False)` skips the min_frequency
  clamp for backoffs only; the hard ceiling still applies.
- **The VR anti-oscillation guard counts only REAL backoffs**
  (`_note_vr_backoff(pair)`): a failed PATCH no longer feeds the counter,
  and the recorded pair is the one the backoff STARTED from.
- **Silent-core budgets are consumed only on confirmed writes**: a failed
  backoff PATCH restores the running pair, keeps the budget and the core
  window, and raises `silent_cores_backoff_failed` (ERROR). The
  `silent_cores_restart` alert fires BEFORE the POST; a refused restart
  does not arm the cooldown and raises `silent_cores_restart_failed`
  (ERROR).
- **A failed hang restart keeps the detector armed**
  (`hang_restart_failed`, ERROR): the zero-hang latch is disarmed only
  when the restart request was accepted.
- **Measurement state commits only on confirmed writes**
  (`_apply_commit_state`): a failed PATCH no longer discards a still-valid
  measurement window or the rail-window minimum.
- **A failed autonomy safe-pair PATCH restores the baseline voltage**, so a
  later core backoff reverts to the voltage the miner actually runs.
- **Efficiency**: a transport failure (`on_apply_failed(confirmed=False)`)
  keeps the candidate eligible instead of silently shrinking the search
  space on evidence that was never measured, and a failed restore never
  adopts the rejected pair (the miner still runs the previous one).

## Firmware overheat backoff detection (R2-3)

- After `tuning.pair_mismatch_hold_cycles` (default 4) consecutive
  readings where AxeOS reports another pair than the target, the tuner
  raises `performance_pair_hold` (ERROR) and HELDS the automatic tuning:
  this is how the ESP-Miner v2.15.4 overheat backoff (a ~-100 MHz/-100 mV
  point persisted in NVS) is detected instead of fought.
- The hold is released in the SAME cycle the miner runs the target pair
  again (`performance_pair_resumed`, INFO), and the state is visible in
  `--status` (`pair_mismatch`).

## Hardened watchdogs and I/O

- **Fan startup alignment retries** (`regulation.fan_startup_retry_s`,
  default 300 s): a transport-level PATCH failure or an unreadable
  verification no longer disables the floor boosts for the whole run; only
  a coherent re-read showing different values disarms them.
- **A zero fanspeed reading no longer pins the boost**: the boost falls
  back to the floor so ratio x floor still raises the fan.
- **The rail cap is exclusive**: probing AT a rail-limited frequency
  re-drops the rail; the tuner now holds the current frequency instead.
- **A refinement's dwell starts only once its PATCH is confirmed**
  (`_refine_selected`): a failed PATCH leaves the selection pending so
  the next cycle retries it.
- **The flatline confirmation aborts at once on a stop request** instead
  of blocking the join for up to count x interval seconds.
- **Zombie tracking re-arms when the API answers again**
  (`Alerter.note_reachable`): a second outage in the same run can raise
  `miner_zombie` again.
- **Unknown-route warning is emitted once** (the flag existed but was
  never read); non-dict API bodies (empty, list, scalar) are refused
  instead of feeding a non-dict to the watchdogs.

## Configuration and privacy

- New keys: `tuning.restart_confirm_s` (300),
  `tuning.pair_mismatch_hold_cycles` (4),
  `regulation.fan_startup_retry_s` (300). `config.example.ini` documents
  them and gains the symmetric `[miner.X.performance]` and
  `[miner.X.autonomy]` sections.
- **Config validation**: NaN/Infinity rejected anywhere in the tree,
  `log_level` checked at load time, integer `start.frequency` /
  `coreVoltage`, `ip` refuses URLs or credentials, duplicate miner
  names/IPs rejected, `climb_interval_s >= 0`, whole-number
  `pair_mismatch_hold_cycles`, `refine_freq_step >= 1`,
  `thermal.hysteresis_c > 0`, `corewatch.min_results >= 1`,
  `min_input_v < max_input_v`.
- **`public_config_copy` is a whitelist** (global, alert and miner keys):
  an unknown future key carrying a secret can no longer leak into
  `status/config.public.json`.
- **Private I/O**: per-thread tmp files with mode 0600 for the snapshots
  and the alert state; the persisted state is a snapshot copy (no more
  "dictionary changed size during iteration"); the whole webhook query
  string is masked in logs.
- **`config.ini` and `*.ini.local` are gitignored** so local credentials
  never reach the repository.
- **Wizard**: the AxeOS password is read with `getpass` (never in the
  terminal scrollback) and `alert_min_level` accepts `critical`.

## Validation

- 86 new regression tests (`tests/test_v244.py`), one per reviewed finding.
- Full suite: **728 tests green** (642 + 86), 21 skipped (legacy
  scenarios), 22-phase end-to-end simulation green (the fake miner now
  reboots on the restart POST, proving the design-B confirmation).
- Historical tests were adapted, never removed: backoffs now feed a
  reported pair, restart tests confirm the recovery explicitly, the
  anti-oscillation tests bypass the hard-backoff dwell per iteration so
  they still exercise three REAL backoffs.

## Compatibility

- No configuration change is required: every new key has a default.
- Design decisions preserved on purpose: the autonomy escalation
  (R1-10/R1-14/R1-17) and the hashrate-watchdog path are unchanged.
- The two reviewed features (per-miner `[miner.X.validated]` INI
  subsection and post-overheat autofan) are deferred to v2.5.0.

---

## Résumé (français)

Correctifs issus de la revue multi-modèles de la base v2.4.3 (28/12/2026) :
toute action protectrice est désormais CONFIRMÉE avant de consommer un
budget ou armer un cooldown, un redémarrage est une requête que la chute
d'uptime confirme, et le recul de surchauffe du firmware est détecté au
lieu d'être combattu en silence. Un POST de redémarrage n'est qu'une
REQUÊTE : la restauration du couple de départ et le verrou de réglage ne
s'arment qu'à la chute d'uptime ; sans chute après `restart_confirm_s`
(défaut 300 s), alerte `restart_not_confirmed` et le réglage continue. Le
recul protecteur se calcule depuis le couple RAPPORTÉ (les deux axes,
repli sur le dernier couple mémorisé, REFUS avec `sensor_fault` sinon) et
peut passer sous le plancher configuré (jamais sous 50 MHz). La garde
anti-oscillation ne compte que les reculs réels ; les budgets de cœurs
silencieux ne se consomment que sur écriture confirmée (alerte AVANT le
POST, `silent_cores_backoff_failed` / `silent_cores_restart_failed` en
ERROR) ; un redémarrage de hang refusé laisse le détecteur armé
(`hang_restart_failed`) ; l'état de mesure ne s'invalide que sur écriture
confirmée ; un PATCH de couple sûr refusé restaure aussi la tension de
référence ; en mode rendement, un échec de transport garde le candidat
éligible et un restauration ratée n'adopte jamais le couple refusé. Après
`pair_mismatch_hold_cycles` (défaut 4) lectures consécutives avec un couple
rapporté différent de la cible : `performance_pair_hold` (ERROR) et
réglage automatique SUSPENDU (détection du point -100 MHz/-100 mV que
l'ESP-Miner v2.15.4 persiste en NVS après une surchauffe), reprise dans le
même cycle dès que la carte roule à nouveau le couple cible
(`performance_pair_resumed`, INFO), état visible dans `--status`
(`pair_mismatch`). L'alignement ventilateur réessaie après
`fan_startup_retry_s` (défaut 300 s) ; une lecture fanspeed à 0 retombe
sur le plancher ; le plafond rail est EXCLUSIF ; le dwell d'affinage ne
démarre qu'à la confirmation du PATCH ; la confirmation de flatline
s'interrompt immédiatement à l'arrêt ; le suivi zombie se réarme au
retour de l'API ; l'avertissement de route inconnue n'est émis qu'une
fois ; les corps API non-dict sont refusés. Nouvelles clés
`restart_confirm_s`, `pair_mismatch_hold_cycles`, `fan_startup_retry_s` ;
NaN/infinis refusés partout, `log_level` validé, `start` entiers, IP sans
URL ni identifiants, doublons name/ip refusés, bornes de réglage
strictes ; `public_config_copy` passe en liste blanche ; écritures
privées (tmp par thread, 0600, snapshot d'état) ; query du webhook
entièrement masquée ; `config.ini` et `*.ini.local` gitignorés ; mot de
passe wizard via `getpass` ; `critical` accepté pour `alert_min_level`.
86 tests de régression nouveaux, suite complète 728 verts (21 sautés),
simulation E2E 22 phases verte (le mineur factice redémarre vraiment au
POST, preuve du design B). Aucun changement de configuration requis ;
choix de conception préservés ; les deux fonctionnalités revues
(sous-section `[miner.X.validated]` et autofan post-surchauffe) passent en
v2.5.0.
