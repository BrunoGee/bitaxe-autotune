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
- **Alertes webhook** : Telegram, Discord, Slack, ntfy, Gotify... tout service
  acceptant un POST HTTP. Niveaux ℹ️ INFO / ⚠️ WARN / ❌ ERROR / 🚨 CRITICAL,
  un emoji par niveau, préfixe par mineur, indices actionnables (hints).
- **Bilingue** : anglais et français (`alert_language`), catalogue complet.
- **Historique 15 s** par mineur, exportable vers le cloud (rclone).
- `--status` : état complet de la flotte en un coup d'œil, alertes actives
  comprises.

## Installation

```bash
git clone https://github.com/BrunoGee/bitaxe-autotune.git
cd bitaxe-autotune
python3 -m venv venv && venv/bin/pip install -r requirements.txt
sudo cp systemd/bitaxe-autotune.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bitaxe-autotune
```

## Configuration

Copiez `config.example.ini` vers `config.ini`, puis adaptez. La section
`[global]` définit la flotte et le webhook ; chaque `[miner.<nom>]` définit une
carte (adresse, profil de courbe, bandes de sondes). Les sections mineurs de
l'exemple sont symétriques : gardez-les symétriques, un test automatique
l'exige.


Alternative : l'assistant bilingue `python -m bitaxe_autotune.wizard --lang fr` (ou `--lang en`) scanne le réseau, détecte vos Bitaxe et écrit `config.json` (le démon accepte aussi le JSON).

### Seuils et protections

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
| `alert_min_level` | `info` | Niveau minimum envoyé (`info`/`warn`/`error`/`critical`) |
| `alert_show_code` | `true` | Affiche le code `[entre crochets]` |
| `alert_show_hint` | `true` | Affiche l'indice actionnable (dès WARN) |
| `alert_prefix` | auto | Préfixe par mineur : ronds de couleur 🔴🟠🟡🟢🔵🟣🟤⚫⚪ si absent |
| `notify_on_start` | `true` | Message à chaque démarrage du daemon (throttle 1/h) |
| `zombie_after_s` | `600` | Durée d'injoignabilité avant l'alerte CRITICAL `miner_zombie` |

Deux messages spéciaux : le **message de bienvenue** (une seule fois, au
premier envoi réussi ou si l'URL change : mineurs, préfixes, format, et
comment modifier chaque réglage) et le **message de démarrage** (un mineur
par ligne : préfixe, nom, réglage courant, mode). Le `--status` affiche la
santé du webhook ; 5 échecs consécutifs = état défaillant. Un doublon de
préfixe dans la flotte génère un avertissement non bloquant dans le message
de démarrage.

### Niveaux et exemples

| Niveau | Emoji | Contenu |
|---|---|---|
| CRITICAL | 🚨 | Danger matériel : effondrement hashrate, rail hors 4.8–5.5 V, plafonds durs |
| ERROR | ❌ | Le tuner a agi : backoffs, watchdog, injoignable prolongé, capteur HS |
| WARN | ⚠️ | À surveiller : non-conformité persistante, rejets élevés, doublon de préfixe |
| INFO | ℹ️ | Régulation normale : baseline, sondes, gels de zone, démarrage |

```text
⚠️ 🟠 bitaxe-Old — non conforme persistante : médiane 1723,7 GH/s = 95,5 % de
l'attendu (requis ≥ 98 %) [performance_non_conform]
→ Hashrate stable mais sous la référence. Aucune action si stable ; consulter
--status et l'historique 15 s si ça s'aggrave.
```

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

## Sources et crédits

Ce projet s'inspire des travaux de la communauté Bitaxe, en particulier :

- [mrv777](https://github.com/mrv777) — l'ancêtre du projet et son approche du tuning
- [maxencevaulch](https://github.com/maxencevaulch) — bitaxe-tuner
- [skot](https://github.com/skot) / projet **Bitaxe** — le matériel et AxeOS/ESP-Miner

## Licence

MIT — voir [LICENSE](LICENSE).

**Avertissement** : ce projet pilote du matériel réel (tensions, températures,
alimentation secteur). Les seuils par défaut sont validés sur Bitaxe BM1370 en
conditions réelles ; vérifiez les vôtres avant de monter en fréquence.
Utilisation à vos risques et périls.
