# bitaxe-autotune 2.4.0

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

### What's new in v2.4.0

**Generic by design.** The daemon is no longer Bitaxe/Pi-specific in code:
no value is hardcoded anymore, everything lives in the commented INI
(`config.example.ini`), and the API endpoints themselves are configurable
(`api_info_path`, `api_settings_path`, `api_restart_path`, `api_ws_path`),
so another firmware with other routes, or another host, works unchanged.
The values shipped in the example INI are a real, validated config.

**Rail-limited memory (RAM only).** When the 5 V rail drops under
`min_input_v` (or into the soft `input_margin_v` band), the current
frequency is remembered as rail-limited: no probe above it and no voltage
staircase while the entry is active. The memory lives in RAM only, resets
on daemon restart AND on miner restart (detected via `uptimeSeconds`),
expires after `rail_cooldown_s` (1 h), releases early when the window
minimum rail recovers above `min_input_v + drop + 0.02 V`, and is cleared
by any probe accepted at that frequency. Visible in `--status`
(`rail_limited`, `rail_window_min_v`).

**Hysteresis everywhere a sensor hovers.** VR freeze now releases only
below `vr_unfreeze` (80 °C) instead of at the freeze threshold (82 °C), so
a VR oscillating at 81-83 °C no longer flaps the freeze and its alert
every cycle. The fan floor returns to its start value only when the ASIC
drops under `fan_return_ratio x asic_zone_low` (0.85 x 60 = 51 °C, not the
54 °C boost threshold), and `fan_min_dwell_s` (300 s) blocks floor
*decreases* for that long after the last change (boosts can still raise
it). The `vrTemp` is now in every fan log line.

**Smoothed rejection watchdog.** `reject_confirm_cycles` (3) consecutive
intervals above `reject_rate_warn_pct` (min `reject_min_shares` shares)
are required before a point is flagged unstable; an interval overlapping
an API outage is ignored (neither counted nor resetting). The counter is
in `--status` (`reject_confirm.count`).

**Per-rejected-couple cooldown.** `probe_reject_cooldown_s` (1 h): a
rejected (frequency, voltage) pair is not probed again before the delay.
The mrv777 voltage staircase (+`climb_volt_step`) is NOT blocked: it moves
to a different couple.

**Rate-limited non-conform alerts.** `performance_non_conform` is emitted
on entering the state, then at most once per `performance_alert_repeat_s`
(1 h), and immediately if the conformity ratio worsens by at least
`performance_alert_worsen_pts` (3 pts). The verdict itself is never gated;
the current ratio is always in `--status`
(`performance.last_conformity_ratio`).

**Opt-in voltage exploration at the frequency cap.**
`explore_voltage_at_cap` (off in code, enabled for Bitaxe in the shipped
INI): when the miner sits at `max_frequency`, probe
`+explore_volt_step_mv` (10 mV), but only if the window minimum rail is at
least `explore_voltage_gate_v` (4.90 V, i.e. a really measured margin,
e.g. a cool room). Same 98 % certification, hard 4.8 V ceiling unchanged.

**`status.sh` without sudo.** The daemon writes a sanitized copy of the
config (`status/config.public.json`, mode 0644, every credential-looking
key stripped: passwords, webhook URLs, alert commands, tokens, wallets)
that `status.sh` falls back to when the real config is not readable.

**Generic history export.** `tools/export-history.sh` takes the remote and
base path as an argument or from the INI (`export_remote` /
`export_base_path`) and refuses to run when neither is set: no hardcoded
`gdrive:bitaxe` anymore, any rclone remote works.

**Documented trap.** `input_margin_v > 0` is a SILENT backoff (no lock, no
incident, just a WARN alert and the rail-limited memory): a 5 V margin
would silently back off from 9.8 V. The hard ceiling stays `min_input_v`.
This trap is documented in the INI and here.

### What's new in v2.3.0

**Webhook asked by the wizard + severity filter.** The configuration
wizard now asks for the alert webhook URL (Discord/Telegram style,
`http(s)://...`), so a regenerated config no longer silently loses the
phone alerts. A new `alert.min_level` key (info, warn, error, critical,
default **warn**) filters what the webhook sends: at warn, the routine
`performance_accept` notices no longer spam the chat, while incidents and
interventions still do. Setting it to `info` restores the old
everything-goes behavior. Only the webhook is filtered: the log and the
`--status` output always keep everything.

**Network diagnostics on intervention.** When a card crosses into the
intervention state, the tuner immediately pings it and tries its API: if
the card answers, the alert and the log now carry `wifiRSSI`,
`wifiStatus` and the ping latency; if it stays silent, they carry the
number of consecutive failures and for how long. A degraded-WiFi
intervention (like the Dec 24th one, RSSI -78 dBm) is now readable at a
glance instead of looking like a chip fault.

**Anticipative fan control.** The firmware's auto-fan only reacts once
the chip is already hot; the tuner now raises the fan floor *before* the
ASIC zone is reached:

- at startup, each card is aligned once: `autofanspeed=1`,
  `temptarget = asic_zone_low - 1` (59 °C with the default zones),
  `minFanSpeed = fan_floor_pct` (20), verified by reading back; if the
  read-back fails the boosts are disabled for the session and the
  firmware's auto-fan stays in charge;
- boost, edge-triggered: at the FIRST ASIC reading ≥ 0.90 ×
  asic_zone_low (54 °C), then at the first ≥ 0.95 × (57 °C), the floor
  becomes `fan_boost_ratio × the MEASURED fan speed` (1.5 × `fanspeed`),
  capped at `fan_max_pct` (89, always < 90). Maximum 2 boosts per
  episode, set only when entering the step, never composed across
  cycles; when the probe PATCH and the fan floor fall in the same
  cycle they are bundled into a single request;
- VR zone first: while the VR sits in its target zone [80, 82), the
  floor decays by `fan_vr_decay` (30 %) per cycle until the measured
  speed rises back above the floor (auto-fan takes over), never below
  the starting floor; no ASIC boost is armed while the VR is in zone;
- return: `fan_return_reads` (2) consecutive ASIC readings below the
  first threshold (54 °C) restore the starting floor and reset the
  episode.

The floor never pulls the fan down: it only raises the minimum, the
firmware's auto-fan stays free to spin faster. `fanspeed`, `fanrpm` and
`minFanSpeed` are logged so the effect can be judged. Everything lives
in the `fan_*` keys of the `[miner.<name>.regulation]` section, and
`fan_enabled = false` restores the pre-2.3 behavior.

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
python3 -m unittest discover -s tests -q   # 536 unit tests (21 legacy skips)
python3 tools/sim_e2e.py                   # 22 end-to-end simulation phases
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

### Nouveautés v2.4.0

**Générique par conception.** Le daemon n'a plus de valeurs en dur dans
le code : tout passe par l'INI commentée (`config.example.ini`), et même
les endpoints de l'API sont configurables (`api_info_path`,
`api_settings_path`, `api_restart_path`, `api_ws_path`) : un autre
firmware avec d'autres routes, ou une autre machine, fonctionne sans
changer le code. Les valeurs livrées dans l'exemple sont une vraie config
validée.

**Mémoire rail-limited (RAM seule).** Quand le rail 5 V passe sous
`min_input_v` (ou dans la bande souple `input_margin_v`), la fréquence
courante est mémorisée comme rail-limitée : aucune sonde au-dessus, aucun
escalier de tension tant que l'entrée est active. La mémoire est
seulement en RAM, remise à zéro au restart du daemon ET au restart du
mineur (détecté via `uptimeSeconds`), expire après `rail_cooldown_s`
(1 h), levée anticipée quand le min du rail sur la fenêtre remonte au-dessus
de `min_input_v + chute + 0,02 V`, et effacée par toute sonde acceptée à
cette fréquence. Visible dans `--status` (`rail_limited`,
`rail_window_min_v`).

**Hystérésis partout où un capteur oscille.** Le gel VR ne se lève plus
qu'en dessous de `vr_unfreeze` (80 °C) au lieu du seuil de gel (82 °C) :
un VR qui oscille à 81-83 °C ne fait plus battre le gel et son alerte à
chaque cycle. Le plancher ventilateur ne revient à sa valeur de départ que
quand l'ASIC passe sous `fan_return_ratio x asic_zone_low`
(0,85 x 60 = 51 °C, pas le seuil de boost 54 °C), et `fan_min_dwell_s`
(300 s) bloque les *baisses* du plancher pendant ce temps après le dernier
changement (un boost peut encore le monter entre-temps). Le `vrTemp` est
maintenant dans chaque ligne de log ventilateur.

**Watchdog de rejets lissé.** `reject_confirm_cycles` (3) intervalles
consécutifs au-dessus de `reject_rate_warn_pct` (min `reject_min_shares`
shares) sont requis avant de flaguer un point instable ; un intervalle
chevauchant une panne API est ignoré (ni compté ni remis à zéro). Le
compteur est dans `--status` (`reject_confirm.count`).

**Cooldown par couple rejeté.** `probe_reject_cooldown_s` (1 h) : un
couple (fréquence, tension) refusé n'est plus re-sondé avant ce délai.
L'escalier de tension mrv777 (+`climb_volt_step`) n'est PAS bloqué : il
passe à un couple différent.

**Alertes non-conformes cadencées.** `performance_non_conform` est émise
à l'entrée dans l'état, puis au plus une fois par
`performance_alert_repeat_s` (1 h), et immédiatement si le ratio de
conformité baisse d'au moins `performance_alert_worsen_pts` (3 points).
Le verdict lui-même n'est jamais filtré ; le ratio courant est toujours
dans `--status` (`performance.last_conformity_ratio`).

**Exploration de tension au plafond de fréquence (opt-in).**
`explore_voltage_at_cap` (off dans le code, activée pour les Bitaxe dans
l'INI livrée) : quand le mineur est à `max_frequency`, sonde de
`+explore_volt_step_mv` (10 mV), mais seulement si le min du rail sur la
fenêtre est au moins `explore_voltage_gate_v` (4,90 V, donc une marge
réellement mesurée, ex. pièce fraîche). Certification 98 % identique,
plafond dur 4,8 V inchangé.

**`status.sh` sans sudo.** Le daemon écrit une copie sanitizée de la
config (`status/config.public.json`, mode 0644, toutes les clés
ressemblant à un secret retirées : mots de passe, URLs de webhook,
commandes d'alerte, tokens, wallets) que `status.sh` utilise en repli
quand la vraie config n'est pas lisible.

**Export d'historique générique.** `tools/export-history.sh` prend le
remote et le chemin de base en argument ou depuis l'INI (`export_remote` /
`export_base_path`) et refuse de tourner si aucun des deux n'est renseigné
: plus de `gdrive:bitaxe` en dur, tout remote rclone fonctionne.

**Piège documenté.** `input_margin_v > 0` est un recul SILENCIEUX (pas de
verrou, pas d'incident, juste une alerte WARN et la mémoire rail-limited)
: une marge de 5 V ferait reculer silencieusement dès 9,8 V. Le vrai
plafond de protection reste `min_input_v`. Ce piège est documenté dans
l'INI et ici.

### Nouveautés v2.3.0

**Webhook demandé par l'assistant + filtre de sévérité.** L'assistant de
configuration demande maintenant l'URL du webhook d'alerte (style
Discord/Telegram, `http(s)://...`) : une config régénérée ne perd plus
silencieusement les alertes téléphone. Une nouvelle clé
`alert.min_level` (info, warn, error, critical, défaut **warn**) filtre
ce que le webhook envoie : à warn, les avis `performance_accept` de
routine ne spamment plus le téléphone, les incidents et interventions
partent toujours. La mettre à `info` restaure l'ancien comportement.
Seul le webhook est filtré : le journal et le `--status` gardent tout.

**Diagnostic réseau au passage en intervention.** Quand une carte bascule
en intervention, le tuner la ping et interroge son API immédiatement :
si la carte répond, l'alerte et le journal embarquent `wifiRSSI`,
`wifiStatus` et la latence du ping ; si elle reste muette, le nombre
d'échecs consécutifs et la durée. Une intervention due à un WiFi dégradé
(comme celle du 24/12, RSSI -78 dBm) se lit désormais d'un coup d'œil au
lieu de ressembler à une panne de puce.

**Ventilation anticipative.** L'autofan du firmware ne réagit qu'une
fois la puce déjà chaude ; le tuner pose maintenant un plancher de
ventilateur AVANT que la zone ASIC soit atteinte :

- au démarrage, alignement de chaque carte : `autofanspeed=1`,
  `temptarget = asic_zone_low - 1` (59 °C avec les zones par défaut),
  `minFanSpeed = fan_floor_pct` (20), vérifié par relecture ; si la
  relecture échoue les boosts sont désactivés pour la session et
  l'autofan du firmware reste maître ;
- boost, déclenché au passage de seuil : à la PREMIÈRE lecture ASIC ≥
  0,90 × asic_zone_low (54 °C), puis à la première ≥ 0,95 × (57 °C), le
  plancher passe à `fan_boost_ratio × la vitesse MESURÉE` (1,5 ×
  `fanspeed`), plafonné à `fan_max_pct` (89, toujours < 90). Maximum
  2 boosts par épisode, posé à l'entrée de palier uniquement, jamais
  composé entre cycles ; quand le PATCH de la sonde de montée et le
  plancher tombent dans le même cycle ils partent en une seule requête ;
- zone VR prioritaire : tant que le VR est dans sa zone cible [80, 82),
  le plancher décroît de `fan_vr_decay` (30 %) par cycle jusqu'à ce que
  la vitesse mesurée repasse au-dessus (l'autofan reprend la main),
  jamais sous le plancher de départ ; aucun boost ASIC armé tant que le
  VR est en zone ;
- retour : `fan_return_reads` (2) lectures ASIC consécutives sous le
  premier seuil (54 °C) rétablissent le plancher de départ et
  réinitialisent l'épisode.

Le plancher ne tire jamais le ventilateur vers le bas : il ne fait que
monter le minimum, l'autofan du firmware reste libre d'aller plus vite.
`fanspeed`, `fanrpm` et `minFanSpeed` sont journalisés pour juger de
l'effet. Tout vit dans les clés `fan_*` de la section
`[miner.<nom>.regulation]`, et `fan_enabled = false` restaure le
comportement d'avant la 2.3.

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
python3 -m unittest discover -s tests -q   # 536 tests unitaires (21 skips legacy)
python3 tools/sim_e2e.py                   # 22 phases de bout en bout
```

Ce sont des validations hors ligne/simulées, pas une validation sur un
vrai BM1370.

