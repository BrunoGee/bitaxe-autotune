# bitaxe-autotune 2.0.1

Autonomous tuning daemon for Bitaxe Gamma (BM1370) miners running AxeOS /
ESP-Miner v2.15.x. It continuously searches the best stable
frequency/voltage pair for each card, regulates it, and improves it over
time, without ever sacrificing the hardware for hashrate.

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
`resume_stability_s` of uninterrupted green, from a fresh baseline.
Three backoffs from the same pair within one hour trigger a 6 h
anti-oscillation cooldown at the lower step.

### mrv777 voltage staircase (v2.2.0)

A frequency probe rejected for a hashrate collapse or non-conformity
(under-volted chip) is retried at the SAME frequency with the voltage
raised by `climb_volt_step` (20 mV), without waiting out the probe
cooldown: 800/1150 collapses -> 800/1170 -> 800/1190... capped by
`max_core_voltage`. Already rejected stairs are skipped, and when the
ceiling is reached the conform point simply holds. Rejections that are
NOT under-voltage signatures (stable but not faster, failed refinement)
keep the plain cooldown: more voltage would not help them.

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

- The voltage is **never raised speculatively**: only the staircase
  reacts a measured collapse, by bounded steps, under every ceiling.
- Exploration starts from a configured known-healthy pair.
- No invented "safe pair": a safe preset is opt-in per miner.
- Watchdogs (hang, silent cores, hashrate, sensors) keep running during
  holds; alerts are throttled and can go to a webhook.

### Installation

One-shot install on an Ubuntu server (a Raspberry Pi works too). Requires
Python 3.9+, `git`, and network access from the server to the miners
(default port 80):

```bash
# 1. dedicated unprivileged user + clone the public repository
sudo apt install -y git python3-venv
sudo useradd --system --shell /usr/sbin/nologin bitaxe
sudo git clone https://github.com/BrunoGee/bitaxe-autotune.git /opt/bitaxe-autotune

# 2. virtualenv + the single optional dependency (websocket-client)
sudo python3 -m venv /opt/bitaxe-autotune/venv
sudo /opt/bitaxe-autotune/venv/bin/pip install -r /opt/bitaxe-autotune/requirements.txt

# 3. hand the directory to the service user (it writes log/status/curves/history there)
sudo chown -R bitaxe:bitaxe /opt/bitaxe-autotune

# 4. configuration: scan the LAN and generate a config, or copy the example
cd /opt/bitaxe-autotune
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.wizard --out config.json
#    full v2.0 feature set: use the INI instead
#    sudo cp config.example.ini config.ini    # then edit it (Old/New examples inside)
#    the unit below points at config.json: either keep a JSON config (still loads)
#    or change its -c path to /opt/bitaxe-autotune/config.ini

# 5. install + start the systemd service
sudo cp systemd/bitaxe-autotune.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bitaxe-autotune
journalctl -u bitaxe-autotune -f
```

Updating later:

```bash
sudo -u bitaxe git -C /opt/bitaxe-autotune pull
sudo systemctl restart bitaxe-autotune
```

The daemon runs as the unprivileged `bitaxe` user and writes
`bitaxe-autotune.log`, `status/`, `snapshots/`, `curves/` and `history/` in
its working directory, hence the `chown` in step 3. Those runtime files
are gitignored: never commit them. Settings are applied with
`PATCH /api/system` on ESP-Miner v2.15.x; re-test after any firmware update.
The config file can hold pool or wallet credentials: keep it out of git
(`config.json` is gitignored) and never paste it with its secrets.

### The three usage modes

1. **`--dry-run`, offline validation**:
   `python3 -m bitaxe_autotune.main -c config.ini --dry-run`
   Loads and validates the config, prints every effective value with its
   origin (file, default, clamped) plus the effective limits. It never
   contacts the miners. Rerun it after every manual edit, before anything
   else.
2. **`--no-apply`, rehearsal on the real miners**:
   `python3 -m bitaxe_autotune.main -c config.ini --no-apply`
   Reads the real miners and logs every decision, but sends no PATCH, no
   restart, no webhook and no snapshot. Nothing is changed. Ctrl+C to stop.
3. **Active run**: `python3 -m bitaxe_autotune.main -c config.ini`, or the
   installed service via `./start.sh` (it refuses to start a second daemon
   while a manual one runs). This is the only mode that changes the miners.

Read-only, safe at any time: `--status` (short French summary built from
the last status files, no miner contact), `--status-json` (full JSON),
`./status.sh`. `./start.sh` and `./stop.sh` manage only the systemd
service; stopping leaves the current Bitaxe settings unchanged.
`--core-test IP` is a one-off diagnostic for a specific suspicion, not a
routine step.

### Tests

```bash
python3 -m unittest discover -s tests -q   # 416 unit tests (21 legacy skips)
python3 tools/sim_e2e.py                   # 20 end-to-end simulation phases
```

All of these are offline/simulated validations, not a validation on a real
BM1370.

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
`resume_stability_s` de zone verte ininterrompue, depuis une
baseline fraîche. Trois reculs du même couple en une heure déclenchent un
cooldown anti-oscillation de 6 h au cran inférieur.

### Escalier de tension mrv777 (v2.2.0)

Une sonde de fréquence rejetée pour effondrement ou non-conformité du
hashrate (puce sous-voltée) est réessayée à la MÊME fréquence avec la
tension majorée de `climb_volt_step` (20 mV), sans attendre le cooldown
de sonde : 800/1150 effondre -> 800/1170 -> 800/1190... plafonné par
`max_core_voltage`. Les marches déjà rejetées sont sautées, et quand le
plafond est atteint le point conforme se tient simplement. Les rejets qui
ne sont PAS des signatures de sous-tension (stable mais pas plus rapide,
affinage échoué) gardent le cooldown simple : plus de tension n'y
changerait rien.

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

- La tension n'est **jamais** augmentée spéculativement : seul
  l'escalier réagit à un effondrement mesuré, par pas bornés,
  sous tous les plafonds.
- L'exploration part d'un couple sain connu configuré.
- Aucun couple « sûr » inventé : le preset de sécurité est opt-in par
  mineur.
- Les watchdogs (gel, cœurs silencieux, hashrate, capteurs) restent actifs
  pendant les verrous ; les alertes sont anti-spam et peuvent aller sur un
  webhook.

### Installation

Installation en une fois sur un serveur Ubuntu (un Raspberry Pi convient).
Prérequis : Python 3.9+, `git`, et un accès réseau du serveur vers les
mineurs (port 80 par défaut) :

```bash
# 1. utilisateur dédié non privilégié + clone du dépôt public
sudo apt install -y git python3-venv
sudo useradd --system --shell /usr/sbin/nologin bitaxe
sudo git clone https://github.com/BrunoGee/bitaxe-autotune.git /opt/bitaxe-autotune

# 2. virtualenv + la seule dépendance optionnelle (websocket-client)
sudo python3 -m venv /opt/bitaxe-autotune/venv
sudo /opt/bitaxe-autotune/venv/bin/pip install -r /opt/bitaxe-autotune/requirements.txt

# 3. rendre le répertoire à l'utilisateur du service (il y écrit log/status/curves/history)
sudo chown -R bitaxe:bitaxe /opt/bitaxe-autotune

# 4. configuration : scan du LAN et génération, ou copie de l'exemple
cd /opt/bitaxe-autotune
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.wizard --out config.json
#    ensemble complet des fonctions 2.0 : utiliser plutôt l'INI
#    sudo cp config.example.ini config.ini    # puis éditez-la (exemples Old/New inclus)
#    l'unité ci-dessous pointe sur config.json : garder une config JSON (toujours lue)
#    ou changer son chemin -c en /opt/bitaxe-autotune/config.ini

# 5. installer + démarrer le service systemd
sudo cp systemd/bitaxe-autotune.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bitaxe-autotune
journalctl -u bitaxe-autotune -f
```

Mise à jour ensuite :

```bash
sudo -u bitaxe git -C /opt/bitaxe-autotune pull
sudo systemctl restart bitaxe-autotune
```

Le daemon tourne sous l'utilisateur non privilégié `bitaxe` et écrit
`bitaxe-autotune.log`, `status/`, `snapshots/`, `curves/` et `history/` dans
son répertoire de travail, d'où le `chown` de l'étape 3. Ces fichiers
d'exécution sont gitignorés : ne jamais les committer. Les réglages sont
appliqués par `PATCH /api/system` sur ESP-Miner v2.15.x ; re-tester après
toute mise à jour du firmware. Le fichier de config peut contenir des
identifiants pool ou wallet : le garder hors de git (`config.json` est
gitignoré) et ne jamais le coller avec ses secrets.

### Les 3 modes d'utilisation

1. **`--dry-run`, validation hors ligne** :
   `python3 -m bitaxe_autotune.main -c config.ini --dry-run`
   Charge et valide la config, affiche chaque valeur effective avec son
   origine (fichier, défaut, plafonnée) et les limites effectives. Ne
   contacte jamais les mineurs. À relancer après chaque édition manuelle,
   avant toute autre chose.
2. **`--no-apply`, répétition sur les vrais mineurs** :
   `python3 -m bitaxe_autotune.main -c config.ini --no-apply`
   Lit les vrais mineurs et journalise chaque décision, mais n'envoie aucun
   PATCH, aucun redémarrage, aucun webhook, aucun snapshot. Rien n'est
   changé. Ctrl+C pour arrêter.
3. **Lancement actif** : `python3 -m bitaxe_autotune.main -c config.ini`, ou
   le service installé via `./start.sh` (il refuse de lancer un second
   daemon tant qu'un manuel tourne). Seul ce mode modifie les mineurs.

Lecture seule, sans danger à tout moment : `--status` (résumé court en
français depuis les derniers fichiers de statut, sans contacter les
mineurs), `--status-json` (JSON complet), `./status.sh`. `./start.sh` et
`./stop.sh` ne gèrent que le service systemd ; arrêter laisse les réglages
actuels des Bitaxe inchangés. `--core-test IP` est un diagnostic ponctuel
pour une suspicion précise, pas une étape de routine.

### Tests

```bash
python3 -m unittest discover -s tests -q   # 416 tests unitaires (21 skips legacy)
python3 tools/sim_e2e.py                   # 20 phases de bout en bout
```

Ce sont des validations hors ligne/simulées, pas une validation sur un
vrai BM1370.

