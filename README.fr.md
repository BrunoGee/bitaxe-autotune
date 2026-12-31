# bitaxe-autotune

🇬🇧 **[English version](README.md)**

[![Licence : MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Tuner autonome pour Bitaxe sous AxeOS/ESP-Miner : régulation continue de la
fréquence et de la tension du cœur pour tenir le meilleur point de minage
stable, en respectant des limites matérielles strictes (températures, rail
5 V, puissance).

Utilisable avec tout matériel exposant l'API AxeOS : Bitaxe (ESP-Miner
officiel) et compatibles forkés comme la famille NerdAxe (Nerd*OS, fork
d'ESP-Miner). **Les réglages par défaut sont validés sur BM1370 uniquement** :
pour tout autre hashboard (BM1366, BM1368...) ou matériel dérivé, vérifiez la
compatibilité de l'API et révisez les seuils avant toute montée.

## Fonctionnalités

- **Régulation continue** : sondes → verdict sur fenêtre glissante → ajustement
  fin, avec référence (baseline) et retour au dernier point conforme.
- **Protections en cascade** : recul immédiat sur dépassement de température ou
  de rail, jamais au-dessus des plafonds durs.
- **Écritures protectrices confirmées** (v2.4.3) : un PATCH raté est traité
  comme non confirmé (cible restaurée, cooldown non armé, nouvelle tentative
  à la lecture suivante), les reculs se calculent depuis la fréquence
  RAPPORTÉE par le mineur, et un boost ventilateur n'est jamais consommé
  par une écriture qui n'est pas arrivée.
- **Redémarrages confirmés et watchdogs durcis** (v2.4.4) : un redémarrage
  est une REQUÊTE confirmée par la chute d'uptime ; sans chute après
  `restart_confirm_s`, le tuner alerte et continue au lieu d'attendre
  indéfiniment. Les reculs protecteurs utilisent le couple RAPPORTÉ sur les
  deux axes (et peuvent passer sous le plancher configuré), la garde
  anti-oscillation ne compte que les reculs confirmés, les budgets de cœurs
  silencieux ne sont consommés que sur écriture confirmée, un décalage de
  couple sur `pair_mismatch_hold_cycles` MET EN VEILLE le réglage automatique
  (détection du recul de surchauffe du firmware), et l'alignement ventilateur
  réessaie après un échec de transport.
- **Alertes webhook** : Telegram, Discord, Slack, ntfy, Gotify... tout service
  acceptant un POST HTTP. Niveaux ℹ️ INFO / ⚠️ WARN / ❌ ERROR / 🚨 CRITICAL,
  un emoji par niveau, préfixe par mineur, indices actionnables (hints).
- **Bilingue** : anglais et français (`alert_language`), catalogue complet.
- **Historique 15 s** par mineur, exportable vers le cloud (rclone).
- `--status` : état complet de la flotte en un coup d'œil, alertes actives
  comprises.

## Installation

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
sudo -u bitaxe HOME=/opt/bitaxe-autotune venv/bin/python -m bitaxe_autotune.wizard --lang fr --out config.ini
#    ou partir de l'exemple documenté :
#    sudo cp config.example.ini config.ini    # puis éditez-la (exemples Old/New inclus)
#    l'unité de service ci-dessous pointe sur /opt/bitaxe-autotune/config.ini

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
identifiants pool ou wallet : le garder hors de git (`config.ini` est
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

Les commandes ci-dessus supposent une exécution depuis
`/opt/bitaxe-autotune` avec le virtualenv activé
(`source venv/bin/activate`) ; sinon, préfixez-les par `venv/bin/python`
comme dans la section Installation. Le service systemd utilise toujours
l'interpréteur du venv.

Lecture seule, sans danger à tout moment : `--status` (résumé court dans
la langue configurée depuis les derniers fichiers de statut, sans contacter
les mineurs), `--status-json` (JSON, assaini avec la copie publique),
`./status.sh`. `./start.sh` et
`./stop.sh` ne gèrent que le service systemd ; arrêter laisse les réglages
actuels des Bitaxe inchangés. `--core-test IP` est un diagnostic ponctuel
pour une suspicion précise, pas une étape de routine.

### Tests

```bash
python3 -m unittest discover -s tests -q   # 639 tests
python3 tools/sim_e2e.py                   # 22 phases de bout en bout
```

Ce sont des validations hors ligne/simulées, pas une validation sur un
vrai BM1370.

## Configuration

Copiez `config.example.ini` vers `config.ini`, puis adaptez (la copie est
gitignorée, comme tout `*.ini.local`, pour que les identifiants locaux
n'atteignent jamais le dépôt). La section
`[global]` définit la flotte et le webhook ; chaque `[miner.<nom>]` définit une
carte (adresse, profil de courbe, bandes de sondes). Les sections mineurs de
l'exemple sont symétriques : gardez-les symétriques, un test automatique
l'exige.


Alternative : l'assistant `python -m bitaxe_autotune.wizard` scanne le
réseau, détecte vos Bitaxe, demande la langue (fr/en, anglais par défaut ;
`--lang fr` pré-sélectionne le français) et écrit `config.ini`.

**L'INI (`config.example.ini` → `config.ini`) est le seul format de
configuration** (la v2.4.4 supprime totalement la config JSON héritée :
le démon, l'assistant et les outils ne lisent et n'écrivent que de
l'INI). Précision : la langue de l'assistant ci-dessus ne
concerne que ses propres prompts ; les messages d'alerte du démon suivent
`alert_language` (défaut `fr`).

| Paramètre | Défaut | Description |
|---|---|---|
| `min_input_v` / `max_input_v` | 4.8 / 5.5 V | Plage **dure** du rail 5 V, hors plage = recul immédiat |
| Zone ASIC (`asic_zone_low`/`asic_zone_high`) | 60–62 °C | Zone cible ASIC, montée gelée au-delà |
| `max_temp` | 66 °C | Plafond dur ASIC, recul en cascade |
| Zone VR (`vr_zone_low`/`vr_freeze`) | 80 / 82 °C | Zone cible du régulateur, gel de la montée |
| `max_vr_temp` | 85 °C | Plafond dur VR, recul en cascade |
| Conformité | ≥ 98 % | Médiane du hashrate vs référence, fenêtre glissante |
| `unreachable_after_s` | 300 s | Carte injoignable → alerte ERROR |
| `zombie_after_s` | 600 s | Injoignable en continu → CRITICAL, power-cycle physique requis |
| `resume_stability_s` | 90 s | Stabilité requise avant reprise d'une sonde |
| `alert_repeat_s` | 3600 s | Anti-spam : répétition minimale d'une même alerte |

Chaque clé peut être surchargée par mineur : définie dans `[miner.<nom>]`,
elle remplace la valeur de `[global]` pour cette carte uniquement.

### Alertes webhook

| Clé | Défaut | Rôle |
|---|---|---|
| `webhook_url` | — | URL du service (Telegram, Discord, ntfy, ...) |
| `alert_language` | `fr` | Langue des messages (`en` / `fr`), repli anglais si absent |
| `alert_min_level` | `warn` | Niveau minimum envoyé (`info`/`warn`/`error`/`critical`) |
| `alert_show_code` | `true` | Affiche le code `[entre crochets]` |
| `alert_show_hint` | `true` | Affiche l'indice actionnable (dès WARN) |
| `alert_prefix` | auto | Préfixe par mineur : ronds de couleur 🟠🟣🔴🟡🟢🔵🟤⚫⚪ si absent |
| `notify_on_start` | `true` | Message à chaque démarrage du daemon (throttle 1/h) |
| `zombie_after_s` | `600` | Durée d'injoignabilité avant l'alerte CRITICAL `miner_zombie` |
| `firmware_check_interval_s` | `300` | v2.4.2 : lit uniquement le champ `version` ESP-Miner de chaque carte ; chaque changement envoie UNE fois « ESP-Miner mis à jour ». `0` = désactivé |

Deux messages spéciaux : le **message de bienvenue** (une seule fois, au
premier envoi réussi ou si l'URL change : mineurs, préfixes, format, et
comment modifier chaque réglage) et le **message de démarrage** (un mineur
par ligne : préfixe, lien cliquable `http://<ip>`, réglage courant, mode).
Le `--status` affiche la santé du webhook ; 5 échecs consécutifs = état
défaillant. Un doublon de préfixe dans la flotte génère un avertissement
non bloquant dans le message de démarrage. Deux notifications uniques
(v2.4.2) contournent aussi le filtre de sévérité : **tuner mis à jour**
(changement de version du daemon constaté au démarrage) et **ESP-Miner
mis à jour** (changement de firmware détecté par carte).

### Créer le webhook Telegram

Les alertes sont livrées par un bot Telegram dans un chat privé.
Mise en place : environ 5 minutes, aucun serveur nécessaire.

1. **Créer le bot** : dans Telegram, parlez à [@BotFather](https://t.me/BotFather),
   envoyez `/newbot`, choisissez un nom d'affichage (ex. `Bitaxe Tuner`)
   et un identifiant finissant par `bot` (ex. `bitaxe_tuner_bot`).
   BotFather répond avec le **token** (`123456789:AA...`) : c'est le mot de
   passe du bot, gardez-le privé (révocable à tout moment via `/revoke`
   dans BotFather).
2. **Récupérer le chat_id** : envoyez n'importe quel message à votre bot
   (bouton Start dans son chat), puis ouvrez dans un navigateur :
   `https://api.telegram.org/bot<TOKEN>/getUpdates` et cherchez
   `"chat":{"id":123456789,...}`. Ce numéro est votre **chat_id** (un chat
   privé : vous seul recevez les alertes).
3. **Construire l'URL** et la mettre dans `[global]` de `config.ini` :
   `webhook_url = https://api.telegram.org/bot<TOKEN>/sendMessage?chat_id=<CHAT_ID>`
4. **Tester** : l'assistant (`python -m bitaxe_autotune.wizard`) envoie un
   message de test dès que vous saisissez l'URL ; le daemon envoie aussi le
   message de bienvenue au premier envoi réussi. Si rien n'arrive,
   vérifiez le token, le chat_id, et que vous avez appuyé sur Start dans le
   chat du bot.

La même démarche fonctionne avec un webhook Discord (Paramètres du
serveur → Intégrations → Webhooks → Copier l'URL) ou tout service
acceptant un POST HTTP (ntfy, Gotify...). Astuce Discord : appuyez sur
Retour arrière dans l'invite de l'assistant pour coller, le terminal ne
supporte pas Ctrl+V.

### Niveaux et exemples

| Niveau | Emoji | Contenu |
|---|---|---|
| CRITICAL | 🚨 | Danger matériel : effondrement hashrate, rail hors 4.8–5.5 V, plafonds durs |
| ERROR | ❌ | Le tuner a agi : backoffs, watchdog, injoignable prolongé, capteur HS |
| WARN | ⚠️ | À surveiller : non-conformité persistante, rejets élevés, doublon de préfixe |
| INFO | ℹ️ | Régulation normale : baseline, sondes, gels de zone, démarrage |

```text
⚠️ 🟠 bitaxe-Old — non conforme : médiane 1723,7 GH/s = 95,5 % de l'attendu
1836,0 GH/s (requis ≥ 98 %) [performance_non_conform]
💡 Hashrate stable mais sous la référence. Aucune action si stable ; consulter
--status et l'historique 15 s si ça s'aggrave.
⚙️ Setup : 875 MHz / 1200 mV | 1723 GH/s | ASIC 57 °C | VR 61 °C | 27,4 W | rail 5,12 V | 12 rejet(s)
```

## Modes

Chaque mineur tourne dans l'un des quatre modes (`mode = ...` dans
`[miner.<nom>]`, défaut `climb`) :

- **`climb`** (défaut) : montée continue vers le meilleur couple stable.
  Le mode le plus abouti et le seul réellement validé : zones VR/ASIC,
  escalier +20 mV sur rejet de sonde, affinage -10 mV, reprise après une
  fenêtre de stabilité.
- **`hold`** : tenir le couple courant, aucune exploration. Les watchdogs
  et protections tournent toujours.
- **`thermal`** : viser des températures cibles plutôt que le hashrate
  maximum (`target_temp` pour l'ASIC, `vr_target_temp` optionnelle,
  section `[miner.<nom>.thermal]`).
- **`efficiency`** : optimiser le rendement en J/TH (section
  `[miner.<nom>.efficiency]`, plafond optionnel `max_j_per_th`).

Les protections (reculs, couple sûr, watchdogs, alertes) restent actives
dans tous les modes, y compris pendant l'initialisation et ses retries. Un
mode inconnu est refusé au chargement de la configuration.

En mode `efficiency`, un PATCH de récupération après un backoff sous le
plancher doit être confirmé par la télémétrie après `settle_s`. Si l'ancien
couple persiste, `efficiency_recovery_unconfirmed` alerte une fois et le
tuner reste en pause sans PATCH aveugle répété. La confirmation du couple
cible ou une réinitialisation réarme la récupération.

## Utilisation

```bash
venv/bin/python -m bitaxe_autotune.main -c config.ini --status   # état de la flotte
venv/bin/python -m bitaxe_autotune.main -c config.ini --dry-run  # valide la config
sudo journalctl -u bitaxe-autotune -f                            # journal du daemon
```

## Export de l'historique (rclone)

`tools/export-history.sh` archive l'historique 15 s et le journal vers le
cloud. **À exécuter sous l'utilisateur propriétaire de la config rclone**
(la config est par utilisateur : `~/.config/rclone/rclone.conf`). Tout
fournisseur supporté par rclone convient (Google Drive, Dropbox, pCloud...) :
seul le nom du remote change.

Le script refuse de démarrer si le daemon tourne (historique en cours
d'écriture) ou si le remote n'existe pas ou ne répond pas — chaque refus
explique la cause et l'action ; `--force` by-passe volontairement le
garde-fou daemon. Codes de retour : 0 OK, 1 garde-fou refusé, 2 erreur
outil/config.

## Alimentation

Le rail 5 V est surveillé en continu (plage dure 4,8–5,5 V). Toute
intervention sur l'alimentation (réglage, câblage) doit se faire carte hors
tension ; pour le réglage fin d'une alim type LRS-200-5, voir
[docs/power-trim-fr.md](docs/power-trim-fr.md).

## Hypothèses de sécurité

Le firmware AxeOS/ESP-Miner ne sert son API qu'en HTTP simple (pas de TLS
sur la carte). Si un mot de passe de mineur est défini, il transite en
Basic auth HTTP, donc encodé en base64, **non chiffré**. bitaxe-autotune
suppose donc un **réseau local de confiance** : lancez-le sur un réseau
que vous contrôlez et préférez un mot de passe dédié au mineur plutôt
qu'un mot de passe sensible réutilisé. L'URL de webhook (qui embarque son
propre secret) part en HTTPS vers Telegram/Discord/ntfy mais ne quitte
jamais le Pi autrement ; le démon écrit aussi une copie de config sans
secrets et des copies de statut strictement limitées à une liste de champs
dans `status/public/` (`0644`), pour que les outils en lecture seule
n'aient besoin d'aucun secret. Les originaux privés restent dans `status/`
en `0600` ; ce parent est traversable (`0711`) mais pas listable. Pour un
`status_dir` personnalisé, lancer `BITAXE_STATUS_DIR=/ce/chemin ./status.sh`.
Les lignes de journal masquent toujours l'URL de webhook (token et chat id
remplacés par `***`) : le journal système ne porte jamais le secret. Les
fichiers d'état privés ne stockent pas non plus l'URL brute : ils gardent
une empreinte non réversible (sha256) pour détecter un changement de
webhook. Les copies publiques d'alertes omettent cette empreinte, et
l'unité systemd pose `UMask=0077` pour que les fichiers privés créés par
le démon restent privés.

## Comportement du firmware en surchauffe (ESP-Miner v2.15.4)

Le firmware protège le matériel de son propre chef, indépendamment du tuner :

- **ASIC 75 °C / VR 105 °C** : le firmware arrête le minage et pousse le
  ventilateur à 100 % jusqu'au refroidissement.
- **Point protecteur persistant** : lors de cette surchauffe, le firmware
  écrit aussi un point ~100 MHz / ~100 mV PLUS BAS dans la NVS, et il ne
  remonte jamais seul après un redémarrage.
- **Détection** : le tuner voit cela comme un décalage de couple. Après
  `pair_mismatch_hold_cycles` lectures consécutives où AxeOS rapporte un
  autre couple que la cible, il émet `performance_pair_hold` (ERROR) et MET
  EN VEILLE le réglage automatique jusqu'à ce que la carte roule à nouveau
  le couple cible (ou qu'une enveloppe validée adopte le couple externe).
  La télémétrie est relue à chaque cycle : une correction manuelle dans
  AxeOS reprend le réglage dans le même cycle (`performance_pair_resumed`,
  INFO). Depuis v2.4.5, des rejets de shares confirmés déclenchent aussi le
  backoff protecteur pendant ce hold. Il utilise min(interne, rapporté) sur
  les deux axes ; le hold n'est levé que lorsque AxeOS rapporte le nouveau
  couple cible.
- **Redémarrages confirmés** : un redémarrage protecteur est une REQUÊTE ;
  il est confirmé par la chute d'uptime (design B). Sans chute après
  `restart_confirm_s`, le tuner émet `restart_not_confirmed` et continue
  le réglage. Depuis v2.4.5, une chute d'uptime sans redémarrage demandé
  adopte le couple valide rapporté comme cible interne, sans PATCH, et
  réinitialise les mesures. La récupération d'un redémarrage demandé garde
  la priorité.
- **Support firmware** : ESP-Miner v2.16.0rc0 supporte déjà l'authentification
  Basic, l'IPv6 et OTA BOOT : le client HTTP du tuner reste compatible.

## Sources et crédits

Ce projet s'inspire des travaux de la communauté Bitaxe, en particulier :

- [mrv777](https://github.com/mrv777) — l'ancêtre du projet et son approche du tuning
- [maxencevaulch](https://github.com/maxencevaulch) — bitaxe-tuner
- [skot](https://github.com/skot) / projet **Bitaxe** — le matériel et AxeOS/ESP-Miner

Références utiles :

- [bitaxe.org](https://bitaxe.org) / [github.com/bitaxeorg/ESP-Miner](https://github.com/bitaxeorg/ESP-Miner) — le matériel Bitaxe et le firmware AxeOS/ESP-Miner
- [osmu.wiki](https://osmu.wiki) — documentation communautaire de l'écosystème Bitaxe
- [braiins.com](https://braiins.com) — firmwares de minage et références de pool
- [findmyblock.xyz](https://findmyblock.xyz) — navigateur de pools de minage solo
- [Pixel_pow](https://www.youtube.com/@Pixel_pow) — chaîne YouTube francophone sur le minage Bitaxe

## Licence

MIT — voir [LICENSE](LICENSE).

**Avertissement** : ce projet pilote du matériel réel (tensions, températures,
alimentation secteur). Les seuils par défaut sont validés sur Bitaxe BM1370 en
conditions réelles ; vérifiez les vôtres avant de monter en fréquence.
Utilisation à vos risques et périls.
