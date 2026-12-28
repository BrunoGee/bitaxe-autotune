# Release notes v2.4.2

<!-- Version française : voir le résumé en bas / README.fr.md -->

Alerts 100% French, richer startup message, one-time update notices, wizard
webhook test, README webhook tutorial (all decisions validated point by
point, 2026-12-28). `tuner.py` is unchanged (frozen in v2.4.x).

## Alerts

- **Localized alert bodies**: the message catalog now carries a `title` per
  code, used as the alert BODY (placeholders filled from the alert `data`,
  then from regex extraction of the inline message). Alerts read fully
  French without touching the frozen tuner; any missing code or missing
  placeholder falls back to the English inline message, never a broken
  value. Both catalogs (fr/en) cover every emitted code; a completeness
  test enforces `CODES` == `CODE_LEVEL` and placeholder coverage.
- **Message order fixed**: (1) body, (2) 💡 hint, (3) ⚙️ Setup line LAST.
- **No pair duplication**: the frequency/voltage pair is prefixed to the
  body only during a probe (window pair different from the applied pair
  shown in Setup). The four non-conform/collapse verdict messages are
  compacted to `median X GH/s is Y% of expected Z GH/s (required >= N%)`
  and the window pair travels in the event data.
- **New codes**: `tuner_updated`, `firmware_updated` (INFO), plus catalog
  entries for every previously uncatalogued code (watchdogs, autonomy,
  post-restart, efficiency, curve).

## Startup & notices

- **Startup message**: one line per miner now includes a clickable
  `http://<ip>` link (Telegram auto-links it), the current pair and the mode.
- **`tuner_updated`**: local constat at startup comparing `__version__` to
  the last version seen; ONE localized notice per change, persisted, so a
  restart never repeats it. Nothing is sent on the very first run.
- **`firmware_updated`**: a light watcher thread reads ONLY the `version`
  field of each miner's info endpoint (`firmware_check_interval_s`, default
  300 s, `0` disables); ONE notice per firmware change, per miner,
  persisted. Both notices bypass `alert_min_level` (they are INFO but must
  reach the phone even with `warn`), like the startup message.

## Wizard

- **Webhook test**: `probe_webhook()` replicates the daemon's exact delivery
  (Telegram `chat_id`+`text` expecting `{"ok": true}`, Discord `content`,
  generic JSON) as soon as the URL is entered. On failure the prompt loops:
  paste a corrected URL or press Enter to leave the webhook unset. A
  network error is a failure, never a crash.

## Docs

- **Telegram webhook tutorial** in README.md and README.fr.md: BotFather
  `/newbot`, token privacy/revocation, `getUpdates` for the `chat_id`, URL
  format, first test, Discord/ntfy note (Backspace-to-paste).
- **Sources section** extended: bitaxeorg/ESP-Miner, osmu.wiki, braiins.com,
  findmyblock.xyz (+ Pixel_pow's French YouTube channel in README.fr.md).
- `config.example.ini`: `firmware_check_interval_s` documented.

## Fixes

- `tools/export-history.sh`: `$USER` unbound under `set -u` crashed the
  rclone guard when `USER` was not exported; now falls back to `id -un`.
- Test debt from the v2.4.1 hotfixes cleared: the whole suite runs green
  again, including the INI example test rewritten for
  `config.example.ini` (the JSON example was removed from the repo).
- Code review pass (same day): four catalog regexes were silently falling
  back to English on real messages (`performance_accept` with a gain arrow,
  `performance_incomparable` trailing `;`, `performance_restored_hold`
  reason suffix, `post_restart_pair_mismatch` missing "target"), one
  `validated_range` variant was missing for `--no-apply`, `record_once()`
  persisted state during a rehearsal, and a scheme-less `webhook_url`
  (e.g. `api.telegram.org/...`) raised `ValueError` outside the delivery
  guard: the tuner thread died, then the daemon (tuner_died re-raised).
  Delivery is now skipped with a single clear warning, the firmware watcher
  never dies on an alerting error, `--status-json` stays pure JSON, the
  "no status" line follows `alert_language`, and the INI example header
  says 2.4.2. A third pass hardened the INI loader (`inf`/`nan` crashed
  the daemon with a traceback, now a clean French error; duplicate
  `start_coreVoltage`/`start_core_voltage` silently overwrote each other),
  made `VoltageCurve.save()` atomic (a crash mid-save no longer corrupts
  the learned curve), and rejected negative `alert_repeat_s` /
  `zombie_after_s`. Regression tests lock every fix (607 tests total).
- Concurrency hotfix (found on a live 2-miner Pi the same day): the shared
  state files `alerts_state.json` / `.notify_once.json` were written with a
  fixed tmp name by every tuner thread; when both miners alert in the same
  second, the second `os.replace` failed with ENOENT and its state update
  was lost (warning "cannot write alerts state"). Writes are now
  serialized by a lock with a per-thread tmp file, and `record_once()`
  does its read-modify-write under the lock (a concurrent record could
  silently swallow a one-time notice). `--status` also printed the
  webhook age without a unit ("il y a 158"); it now reads "158 s",
  "12 min" or "1 h 02 min" (613 tests total).
- Documentation audit (external review): the English README documented
  parameter names that do not exist (`asic_temp_limit`, `vr_temp_yellow`,
  `vr_temp_freeze`...); it now lists the real keys (`asic_zone_low`/
  `asic_zone_high`, `vr_zone_low`/`vr_freeze`) like the French README.
  Both READMEs claimed `alert_min_level = info` by default while the
  actual default is `warn`. The `input_margin_v` comment described an
  unreachable example (a margin must stay below `min_input_v`, enforced
  at load); it now shows a realistic one. A stale performance comment
  (~20 samples / 300 s) matches the real window again (~40 / 600 s), and
  both READMEs gained a "Security assumptions" section (AxeOS serves
  plain HTTP: assume a trusted LAN, use a dedicated miner password).
  A second documentation pass fixed the stale test count (35 → 610),
  stated that the INI is the reference config format (JSON stays for
  backward compatibility), clarified that the wizard language only
  affects its own prompts (`alert_language` governs the daemon's
  messages) and that the manual commands assume an active virtualenv.
  A third review pass found a real secret leak: the "webhook unhealthy"
  and "webhook URL invalid" ERROR lines logged the raw webhook URL,
  exposing the Telegram bot token (and chat id) in the system journal;
  every log line now masks the URL (token and chat id replaced with
  `***`, host kept for diagnosis), covered by regression tests. Both
  READMEs also gained a "Modes" section documenting the four tuning
  modes (`climb`, `hold`, `thermal`, `efficiency`) and their config
  sections, which were previously not described. A fourth review pass
  hardened config validation: `reject_confirm_cycles` and
  `explore_volt_step_mv` now enforce the whole number their error
  message promised (a JSON float like 2.5 was silently truncated by
  `int()`), `global.api` is validated once after the miner loop instead
  of once per miner, the stale `settle_s` comment (120 s vs the actual
  90 s) is aligned, and the UI catalogs are symmetric again: the nine
  status keys that only existed in the English catalog (French relied
  on hard-coded fallbacks) now live in both, with a dedicated
  `action_hold` key so the performance-hold line no longer reuses the
  intervention wording in English (617 tests total).
  A fifth review pass closed the last secret-on-disk gap: the alert
  state files (`alerts_state.json`, `.webhook_welcome.json`) stored the
  raw webhook URL (Telegram bot token + chat id) in plain text with
  default 0644 permissions; they now keep only a non-reversible sha256
  fingerprint (enough to detect a webhook change), every daemon state
  file is written owner-only (0600), legacy files are scrubbed on
  sight, and the systemd unit sets `UMask=0077` so all daemon-created
  files stay private. The wizard's `ask_int` also stopped silently
  truncating a fractional answer ("58.9" became 58) and no longer
  crashes on "inf" (uncaught OverflowError): it enforces the whole
  number its error message promises, like the config loader
  (627 tests total).

## Upgrade

```bash
sudo systemctl stop bitaxe-autotune
cd /opt/bitaxe-autotune && sudo -u bitaxe git pull
sudo systemctl start bitaxe-autotune
```

No configuration change required; all new keys have safe defaults.

---

# Résumé en français

**Alertes 100 % FR** : le corps des alertes vient désormais du catalogue
(titre FR par code, placeholders remplis par les données de l'alerte puis
extraction regex du message inline), repli sur l'anglais si un code ou un
placeholder manque. `tuner.py` reste gelé. Ordre fixe : (1) corps,
(2) indice 💡, (3) ligne ⚙️ Setup en dernier. Le couple n'apparaît dans le
corps que pendant une sonde (couple de fenêtre différent du couple appliqué) :
les 4 verdicts non conforme/effondrement sont compactés et le couple voyage
dans les données d'événement.

**Démarrage enrichi** : une ligne par mineur avec lien cliquable
`http://<ip>`, couple courant et mode. **Deux notifications uniques** :
« tuner mis à jour » (constat local au démarrage, une fois par changement
de version) et « ESP-Miner mis à jour » (veille légère du champ `version`
de chaque carte, `firmware_check_interval_s` = 300 s par défaut, 0 =
désactivé, une fois par changement). Elles contournent `alert_min_level`
comme le message de démarrage.

**Assistant** : test du webhook dès la saisie de l'URL (même POST que le
daemon, Telegram/Discord/générique), re-saisie ou webhook vide en cas
d'échec, jamais de crash. **README** : tutoriel webhook Telegram complet
(BotFather, token, chat_id, URL, test) + section Sources élargie
(bitaxeorg, osmu.wiki, braiins.com, findmyblock.xyz, + Pixel_pow en FR).

**Corrections** : bug `$USER` non défini dans `tools/export-history.sh`
(garde-fou rclone), dette de tests v2.4.1 résorbée (exemple INI retesté).
**Revue de code du même jour** : quatre regex du catalogue repliaient
silencieusement en anglais sur les messages réels (sonde acceptée avec
gain `1801.2 -> 1810.5`, « ; » final de mesures incomparables, suffixe du
motif de re-mesure, mot « target » de l'écart après redémarrage), une
variante `validated_range` manquait pour `--no-apply`, `record_once()`
persistait l'état en répétition, et une `webhook_url` sans schéma
(`api.telegram.org/...`) levait un `ValueError` hors garde : le thread du
tuner mourait, puis le démon. La livraison est désormais sautée avec un
avertissement unique, le veilleur de firmware ne meurt plus sur une erreur
d'alerte, `--status-json` reste du JSON pur, la ligne « aucun statut » suit
`alert_language`, et l'en-tête de l'exemple INI annonce 2.4.2. Une
troisième passe a durci le chargeur INI (« inf »/« nan » plantaient le
daemon avec une traceback, désormais erreur française propre ;
`start_coreVoltage` + `start_core_voltage` se surchargeaient en silence),
rendu `VoltageCurve.save()` atomique (un crash en cours d'écriture ne
corrompt plus la courbe apprise) et refusé `alert_repeat_s` /
`zombie_after_s` négatifs (607 tests verts). Aucun changement de
configuration requis.

**Correctif de concurrence (constaté sur un Pi bi-mineur en réel le jour
même)** : les fichiers d'état partagés `alerts_state.json` /
`.notify_once.json` étaient écrits avec un tmp à nom fixe depuis les
threads de chaque mineur ; quand les deux mineurs alertent à la même
seconde, le second `os.replace` échouait avec ENOENT et sa mise à jour
d'état était perdue (avertissement « cannot write alerts state »). Les
écritures sont désormais sérialisées par un verrou avec un tmp par
thread, et `record_once()` fait sa lecture-modification-écriture sous le
verrou (un enregistrement simultané pouvait avaler une notice
unique). Au passage, `--status` affichait l'âge du webhook sans unité
(« il y a 158 ») ; il affiche désormais « 158 s », « 12 min » ou
« 1 h 02 min » (613 tests verts).

**Audit de documentation (revue externe)** : le README anglais documentait
des noms de paramètres inexistants (`asic_temp_limit`, `vr_temp_yellow`,
`vr_temp_freeze`…) ; il liste désormais les vraies clés
(`asic_zone_low`/`asic_zone_high`, `vr_zone_low`/`vr_freeze`) comme le
README français. Les deux README annonçaient `alert_min_level = info` par
défaut alors que le défaut réel est `warn`. Le commentaire
`input_margin_v` décrivait un exemple inatteignable (la marge doit rester
sous `min_input_v`, refusé au chargement sinon) ; il montre un exemple
réaliste. Un commentaire de performance périmé (~20 échantillons /
300 s) retrouve la fenêtre réelle (~40 / 600 s), et les deux README
gagnent une section « Hypothèses de sécurité » (AxeOS ne sert que du
HTTP simple : supposez un réseau local de confiance, utilisez un mot de
passe dédié au mineur). Une seconde passe documentaire a corrigé le
compteur de tests périmé (35 → 610), précisé que l'INI est le format de
référence (le JSON reste par compatibilité), clarifié que la langue de
l'assistant ne concerne que ses propres prompts (`alert_language` gère
les messages du démon) et que les commandes manuelles supposent le
virtualenv activé. Une troisième passe a trouvé une vraie fuite de
secret : les lignes ERROR « webhook unhealthy » et « webhook URL
invalid » journalisaient l'URL brute du webhook, exposant le token du
bot Telegram (et le chat id) dans le journal système ; toute ligne de
journal masque désormais l'URL (token et chat id remplacés par `***`,
hôte conservé pour le diagnostic), couvert par des tests de régression.
Les deux README gagnent aussi une section « Modes » qui documente les
quatre modes de réglage (`climb`, `hold`, `thermal`, `efficiency`) et
leurs sections de config, jusque-là non décrits. Une quatrième passe a
durci la validation de config : `reject_confirm_cycles` et
`explore_volt_step_mv` exigent désormais le nombre entier que leur
message d'erreur promettait (un flottant JSON comme 2,5 était tronqué
en silence par `int()`), `global.api` est validé une seule fois après la
boucle des mineurs au lieu d'une fois par mineur, le commentaire
périmé de `settle_s` (120 s contre 90 s réels) est aligné, et les
catalogues UI redeviennent symétriques : les neuf clés de statut qui
n'existaient qu'en anglais (le français reposait sur des replis codés
en dur) sont dans les deux, avec une clé `action_hold` dédiée pour que
la ligne de pause performance ne réutilise plus le libellé
d'intervention en anglais (617 tests verts). Une cinquième passe a fermé
la dernière fuite de secret sur disque : les fichiers d'état des alertes
(`alerts_state.json`, `.webhook_welcome.json`) stockaient l'URL de
webhook brute (token du bot Telegram + chat id) en clair avec les
permissions par défaut 0644 ; ils ne gardent plus qu'une empreinte sha256
non réversible (suffisante pour détecter un changement de webhook),
chaque fichier d'état du démon est écrit pour le propriétaire seul
(0600), les anciens fichiers sont nettoyés au premier contact, et
l'unité systemd pose `UMask=0077` pour que tout fichier créé par le démon
reste privé. Le `ask_int` du wizard ne tronque plus non plus en silence
une réponse décimale (« 58,9 » devenait 58) et ne plante plus sur « inf »
(OverflowError non interceptée) : il exige désormais le nombre entier que
son message d'erreur promet, comme le chargeur de config
(627 tests verts).
