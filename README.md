# bitaxe-autotune 2.0

Autonomous tuning daemon for Bitaxe Gamma (BM1370) miners running AxeOS /
ESP-Miner. It continuously searches the best stable frequency/voltage pair
for each card, regulates it, and improves it over time, without ever
sacrificing the hardware for hashrate.

- [English](#english) (below)
- [Français](#français)

---

## English

### What it does

**Search, regulate, refine.** For each Bitaxe, the tuner:

1. **Searches** from a known-healthy pair: fast hill-climbing (25 MHz steps)
   with a full verdict window per candidate (settle 120 s, then ~20 smoothed
   samples over 300 s, median compared against the firmware's
   `expectedHashrate`).
2. **Regulates continuously**: a 15 s safety cycle watches the ASIC, the
   voltage regulator (VR), power and shares. There is no permanent lock:
   after a protective backoff, climbing resumes once conditions are stable
   again.
3. **Refines in the background**: near the frequency ceiling it switches to
   10 MHz steps, and every 30 minutes it tries a 10 mV *lower* voltage at
   the current frequency to improve J/TH. Every candidate faces the same
   verdict window; a failed candidate is reverted.

### The three VR zones (v2.0)

The voltage regulator is the real limit of a Gamma. Instead of a soft
margin, v2.0 regulates around three zones, all configurable:

| Zone | VR temperature | Behaviour |
|------|----------------|-----------|
| Green | < 82 °C (`vr_freeze`) | exploration and refinement allowed |
| Orange | 82-84.9 °C | ascent frozen, the current point holds |
| Red | ≥ 85 °C (`max_vr_temp`) | immediate -25 MHz backoff, cascade |

Backoffs never raise the voltage. Climbing resumes only after
`resume_stability_s` (30 min) of uninterrupted green, from a fresh baseline.
Three backoffs from the same pair within one hour trigger a 6 h
anti-oscillation cooldown at the lower step.

### Conformity verdict

A candidate is judged against the firmware's own `expectedHashrate`:

- **conform** (median ≥ 98 % of expected): the point is certified and
  remembered;
- **non-conform** (85-98 %): never certified, even if faster than the
  baseline;
- **collapse** (≤ 85 % without share rejects): silent cores or undervolt
  suspected, the pair is marked unreliable and the tuner returns to the
  last conform point.

### Per-card memory (MAC-indexed)

The learned voltage curve is stored per *card*, keyed by the MAC address
read from `/api/system/info` and stored inside the JSON file. Rename a
miner in the config: its curve follows the card automatically. A filename
already bound to another card is never overwritten: you get an alert and
decide.

### Profiles

- `climb` (performance): maximize hashrate under the ceilings only
  (ASIC 66 °C, VR 85 °C, 40 W by default).
- `thermal`: regulate around user-chosen targets (ASIC and, optionally, VR).
- `efficiency`: optimize J/TH.
- `hold`: keep the current pair, watchdogs stay active.

### Configuration: one editable INI file

Every value lives in `config.example.ini` (copy it to `config.ini`):
thresholds, zones, cadences, steps, cooldowns, envelope, verdict ratios,
per-miner sections with commented defaults. Nothing is hardcoded.
Unknown keys, bad types and impossible values produce clear French errors
naming the section and the key. The JSON format of previous versions still
loads.

### Safety rules

- The voltage is **never raised** on a backoff or a rejection.
- Exploration starts from a configured known-healthy pair.
- No invented "safe pair": a safe preset is opt-in per miner.
- Watchdogs (hang, silent cores, hashrate, sensors) keep running during
  holds; alerts are throttled and can go to a webhook.

### Install and use

```bash
python3 -m bitaxe_autotune.main -c config.example.ini --dry-run   # validate
python3 -m bitaxe_autotune.main -c config.ini                    # run
bash start.sh | bash stop.sh | bash status.sh                    # helpers
```

`--status` prints a short French summary, `--status-json` the full JSON,
`--no-apply` rehearses every decision without touching the miners.

### Tests

```bash
python3 -m unittest discover -s tests -q   # 410 unit tests
python3 tools/sim_e2e.py                   # 20 end-to-end phases
```

---

## Français

### Ce que fait le tuner

**Chercher, réguler, affiner.** Pour chaque Bitaxe, le tuner :

1. **Cherche** depuis un couple sain connu : montée rapide par pas de
   25 MHz, avec une fenêtre de verdict complète par candidat (stabilisation
   120 s, puis ~20 échantillons lissés sur 300 s, médiane comparée à
   l'`expectedHashrate` du firmware).
2. **Régule en continu** : un cycle de sécurité de 15 s surveille l'ASIC, le
   régulateur de tension (VR), la puissance et les parts. Pas de verrou
   permanent : après un recul protecteur, la montée reprend quand les
   conditions sont redevenues stables.
3. **Affine en tâche de fond** : près du plafond de fréquence il passe au
   pas de 10 MHz, et toutes les 30 minutes il tente 10 mV *de moins* à
   fréquence constante pour améliorer le J/TH. Chaque candidat affronte la
   même fenêtre de verdict ; un candidat refusé est annulé.

### Les trois zones VR (v2.0)

Le régulateur de tension est la vraie limite d'une Gamma. Au lieu d'une
marge douce, la 2.0 régule autour de trois zones, toutes configurables :

| Zone | Température VR | Comportement |
|------|----------------|--------------|
| Verte | < 82 °C (`vr_freeze`) | exploration et affinage autorisés |
| Orange | 82-84,9 °C | gel de l'ascension, le point se tient |
| Rouge | ≥ 85 °C (`max_vr_temp`) | recul immédiat de -25 MHz, en cascade |

Les reculs n'augmentent jamais la tension. La montée ne reprend qu'après
`resume_stability_s` (30 min) de zone verte ininterrompue, depuis une
baseline fraîche. Trois reculs du même couple en une heure déclenchent un
cooldown anti-oscillation de 6 h au cran inférieur.

### Verdict de conformité

Un candidat est jugé par rapport à l'`expectedHashrate` du firmware :

- **conforme** (médiane ≥ 98 % de l'attendu) : le point est certifié et
  mémorisé ;
- **non conforme** (85-98 %) : jamais certifié, même plus rapide que la
  baseline ;
- **effondrement** (≤ 85 % sans rejet de parts) : cœurs silencieux ou
  sous-voltage suspecté, le couple est marqué non fiable et le tuner
  revient au dernier point conforme.

### Mémoire par carte (indexée par MAC)

La courbe de tension apprise est stockée par *carte*, clé sur l'adresse
MAC lue dans `/api/system/info` et enregistrée dans le fichier JSON.
Renommez un mineur dans la config : sa courbe suit la carte automatiquement.
Un nom de fichier déjà lié à une autre carte n'est jamais écrasé : une
alerte est émise et vous tranchez.

### Profils

- `climb` (performance) : maximiser le hashrate sous les seuls plafonds
  (ASIC 66 °C, VR 85 °C, 40 W par défaut).
- `thermal` : réguler autour de cibles choisies (ASIC et, au choix, VR).
- `efficiency` : optimiser le J/TH.
- `hold` : garder le couple courant, watchdogs actifs.

### Configuration : un fichier INI modifiable

Toutes les valeurs vivent dans `config.example.ini` (copiez-le en
`config.ini`) : seuils, zones, cadences, pas, cooldowns, enveloppe, ratios
de verdict, sections par mineur avec les défauts commentés. Rien n'est codé
en dur. Une clé inconnue, un type erroné ou une valeur impossible produit
une erreur claire en français nommant la section et la clé. Le format JSON
des versions précédentes se charge toujours.

### Règles de sécurité

- La tension n'est **jamais augmentée** lors d'un recul ou d'un rejet.
- L'exploration part d'un couple sain connu configuré.
- Aucun couple « sûr » inventé : le preset de sécurité est opt-in par
  mineur.
- Les watchdogs (gel, cœurs silencieux, hashrate, capteurs) restent actifs
  pendant les verrous ; les alertes sont anti-spam et peuvent aller sur un
  webhook.

### Installation et usage

```bash
python3 -m bitaxe_autotune.main -c config.example.ini --dry-run   # valider
python3 -m bitaxe_autotune.main -c config.ini                    # lancer
bash start.sh | bash stop.sh | bash status.sh                    # aides
```

`--status` affiche un résumé court en français, `--status-json` le JSON
complet, `--no-apply` répète chaque décision sans toucher aux mineurs.

### Tests

```bash
python3 -m unittest discover -s tests -q   # 410 tests unitaires
python3 tools/sim_e2e.py                   # 20 phases de bout en bout
```
