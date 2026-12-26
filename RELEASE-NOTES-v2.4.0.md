# bitaxe-autotune 2.4.0

## EN: generic by design, rail-limited memory, hysteresis, smoothed watchdogs

**Why this release.** The night of 25-26/12 was clean (0 intervention, 0
incident, 0 sample under 4.8 V, 0 % rejects), but it showed the remaining
friction points: New re-probed the same rejected couple (845/1260) 14
times in 9 h, its VR oscillated at 81-83 °C around the 82 °C freeze, Old
spammed a `performance_non_conform` alert every window (~92-94 %), and
the soft `input_margin_v` could silently back off without any lock. On top
of that, the daemon was still Bitaxe/Pi-specific in places.

**Generic by design (rule for the whole project).** No value is hardcoded
in the code anymore: everything lives in the commented INI, including the
API endpoints (`api_info_path`, `api_settings_path`, `api_restart_path`,
`api_ws_path`) so another firmware or another host works unchanged. The
shipped `config.example.ini` carries a real, validated config.

**The 11 changes:**

1. **Rail-limited memory (RAM only).** On a hard rail backoff
   (`< min_input_v`) or a soft margin backoff (`input_margin_v`), the
   current frequency is remembered: no probe above it, no voltage
   staircase, until `rail_cooldown_s` (3600 s) expires, an early release
   (window min rail >= `min_input_v + drop + 0.02 V`), or an accepted
   probe at that frequency. Reset on daemon restart and on miner restart
   (uptimeSeconds drop). Visible in `--status` (`rail_limited`,
   `rail_window_min_v`).
2. **VR freeze hysteresis.** Freeze at `vr_freeze` (82 °C), release only
   below `vr_unfreeze` (80 °C): no more flapping when the VR hovers at
   81-83 °C. `vr_unfreeze` is clamped under `vr_freeze` with a warning when
   implicit, rejected when explicit and inconsistent.
3. **Fan hysteresis + dwell.** Return to the start floor only below
   `fan_return_ratio x asic_zone_low` (0.85 x 60 = 51 °C, was 54 °C);
   `fan_min_dwell_s` (300 s) blocks floor decreases after the last change
   (boosts still allowed). `vrTemp` added to every fan log line.
4. **Smoothed rejection watchdog.** `reject_confirm_cycles` (3)
   consecutive intervals above `reject_rate_warn_pct` (min
   `reject_min_shares`) before flagging unstable; API-outage intervals
   ignored (neither counted nor resetting); count in `--status`
   (`reject_confirm`).
5. **Per-rejected-couple cooldown.** `probe_reject_cooldown_s` (3600 s);
   the mrv777 staircase is not blocked (different couple). Falls back to
   `probe_retry_s` when unset.
6. **Rate-limited non-conform alerts.** `performance_non_conform` on state
   change + max 1/h (`performance_alert_repeat_s`) + immediate on
   worsening >= `performance_alert_worsen_pts` (3 pts). The verdict is
   never gated; `performance.last_conformity_ratio` always in `--status`.
7. **Opt-in voltage exploration at the cap.** `explore_voltage_at_cap`
   (false in code, true for Bitaxe in the shipped INI): at `max_frequency`,
   probe `+explore_volt_step_mv` (10 mV) only when the window min rail >=
   `explore_voltage_gate_v` (4.90 V). Same 98 % certification, 4.8 V hard
   ceiling unchanged. Probe kind `cap_volt`.
8. **`status.sh` without sudo.** The daemon writes
   `status/config.public.json` (0644, credential-looking keys stripped:
   password, webhook, command, token, wallet, api key); `status.sh` falls
   back to it when the real config is unreadable.
9. **Generic `tools/export-history.sh`.** Remote/base from the 3rd
   argument or from `export_remote` / `export_base_path` in the INI;
   refuses to run when neither is set. Same safety rules as before
   (single DEST variable, user-owned staging, chmod a+r, copy + ls verify,
   nothing deleted remotely, rclone 1.60 compatible).
10. **`input_margin_v` trap documented** in the INI and README: a soft
    margin is a SILENT backoff (WARN alert + rail-limited memory, no lock,
    no incident); a 5 V margin would back off from 9.8 V. The hard
    `min_input_v` (4.8 V) is unchanged.
11. **Config example matches a real setup** (validated safe pair 525/1150
    on both cards, `resume_stability_s = 90`, all v2.4 keys with their
    values and comments).

**Validation.** 536 unit tests (21 legacy skips), including 40 new
v2.4.0 tests (`tests/test_v240.py`), and the E2E simulation now runs 22
phases (new phase 22 covers `reject_confirm_cycles` end to end, phase 18
feeds 3 bad intervals as the new default requires). All offline/simulated,
not a validation on a real BM1370.

**Upgrade.** Same procedure as before: stop the daemon, replace the
directory, `pip install -r requirements.txt` (unchanged dependency),
restart. The new INI keys are all optional with backward-compatible
defaults; `config.example.ini` shows the recommended values. Deployment on
the Pi is a separate explicit step.

---

## FR : générique par conception, mémoire rail-limited, hystérésis, watchdogs lissés

**Pourquoi cette version.** La nuit du 25-26/12 a été propre (0
intervention, 0 incident, 0 échantillon sous 4,8 V, 0 % de rejets), mais
elle a montré les frictions restantes : New a re-sondé 14 fois en 9 h le
même couple rejeté (845/1260), son VR oscillait à 81-83 °C autour du gel
à 82 °C, Old spamait une alerte `performance_non_conform` à chaque fenêtre
(~92-94 %), et la marge souple `input_margin_v` pouvait reculer
silencieusement sans verrou. Et le daemon restait par endroits spécifique
Bitaxe/Pi.

**Règle générale : générique par conception.** Plus aucune valeur en dur
dans le code : tout passe par l'INI commentée, y compris les endpoints API
(`api_info_path`, `api_settings_path`, `api_restart_path`, `api_ws_path`)
pour qu'un autre firmware ou une autre machine fonctionne sans toucher au
code. Le `config.example.ini` livré porte une vraie config validée.

**Les 11 changements :**

1. **Mémoire rail-limited (RAM seule).** Au backoff rail dur
   (`< min_input_v`) ou souple (`input_margin_v`), la fréquence courante
   est mémorisée : aucune sonde au-dessus, aucun escalier de tension tant
   que `rail_cooldown_s` (3600 s) n'a pas expiré, qu'il n'y a pas levée
   anticipée (min du rail fenêtre >= `min_input_v + chute + 0,02 V`), ou
   qu'une sonde à cette fréquence n'est acceptée. Remise à zéro au
   restart du daemon ET au restart du mineur (baisse d'uptimeSeconds).
   Visible dans `--status` (`rail_limited`, `rail_window_min_v`).
2. **Hystérésis du gel VR.** Gel à `vr_freeze` (82 °C), dégel seulement
   sous `vr_unfreeze` (80 °C) : plus de battement quand le VR oscille à
   81-83 °C. `vr_unfreeze` est plafonné sous `vr_freeze` avec warning s'il
   est implicite, refusé s'il est explicite et incohérent.
3. **Hystérésis + dwell du ventilateur.** Retour au plancher de départ
   seulement sous `fan_return_ratio x asic_zone_low` (0,85 x 60 = 51 °C,
   au lieu de 54 °C) ; `fan_min_dwell_s` (300 s) bloque les baisses du
   plancher après le dernier changement (les boosts restent permis). Le
   `vrTemp` est ajouté à chaque ligne de log ventilateur.
4. **Watchdog de rejets lissé.** `reject_confirm_cycles` (3) intervalles
   consécutifs au-dessus de `reject_rate_warn_pct` (min `reject_min_shares`)
   avant de flaguer instable ; les intervalles chevauchant une panne API
   sont ignorés (ni comptés ni remis à zéro) ; compteur dans `--status`
   (`reject_confirm`).
5. **Cooldown par couple rejeté.** `probe_reject_cooldown_s` (3600 s) ;
   l'escalier mrv777 n'est pas bloqué (couple différent). Repli sur
   `probe_retry_s` si non renseigné.
6. **Alertes non-conformes cadencées.** `performance_non_conform` au
   changement d'état + max 1/h (`performance_alert_repeat_s`) + immédiat
   si aggravation >= `performance_alert_worsen_pts` (3 points). Le verdict
   n'est jamais filtré ; `performance.last_conformity_ratio` toujours dans
   `--status`.
7. **Exploration de tension au plafond (opt-in).**
   `explore_voltage_at_cap` (false dans le code, true pour les Bitaxe dans
   l'INI livrée) : à `max_frequency`, sonde de `+explore_volt_step_mv`
   (10 mV) seulement si le min du rail fenêtre >= `explore_voltage_gate_v`
   (4,90 V). Certification 98 % identique, plafond dur 4,8 V inchangé.
   Type de sonde `cap_volt`.
8. **`status.sh` sans sudo.** Le daemon écrit `status/config.public.json`
   (0644, clés de type secret retirées : mot de passe, webhook, commande,
   token, wallet, clé API) ; `status.sh` s'y replie quand la vraie config
   n'est pas lisible.
9. **`tools/export-history.sh` générique.** Remote/base depuis le 3e
   argument ou depuis `export_remote` / `export_base_path` dans l'INI ;
   refuse de tourner si aucun des deux n'est renseigné. Mêmes règles de
   sécurité (DEST en une seule variable, staging utilisateur, chmod a+r,
   copie + ls de vérification, rien de supprimé sur le remote, compatible
   rclone 1.60).
10. **Piège `input_margin_v` documenté** dans l'INI et le README : une marge
    souple est un recul SILENCIEUX (alerte WARN + mémoire rail-limited, pas
    de verrou ni d'incident) ; une marge de 5 V reculerait dès 9,8 V. Le
    plafond dur `min_input_v` (4,8 V) est inchangé.
11. **Exemple de config conforme à une vraie installation** (couple sûr
    validé 525/1150 sur les deux cartes, `resume_stability_s = 90`, toutes
    les clés v2.4 avec leurs valeurs et commentaires).

**Validation.** 536 tests unitaires (21 skips legacy), dont 40 nouveaux
tests v2.4.0 (`tests/test_v240.py`), et la simulation de bout en bout
passe à 22 phases (la nouvelle phase 22 couvre `reject_confirm_cycles` de
bout en bout, la phase 18 alimente 3 mauvais intervalles comme l'exige le
nouveau défaut). Tout est hors ligne/simulé, pas une validation sur un
vrai BM1370.

**Mise à niveau.** Même procédure qu'avant : arrêter le daemon, remplacer
le répertoire, `pip install -r requirements.txt` (dépendance inchangée),
redémarrer. Toutes les nouvelles clés INI sont optionnelles avec des
défauts rétrocompatibles ; `config.example.ini` montre les valeurs
recommandées. Le déploiement sur le Pi reste une étape séparée et
explicite.
