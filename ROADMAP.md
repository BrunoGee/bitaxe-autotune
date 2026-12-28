# Roadmap bitaxe-autotune

Dernière mise à jour : 28/12/2026.

## Ordre de bataille

1. **Stabilité / résilience** : le daemon doit repartir d'un état sain après restart.
2. **Observabilité** : assez d'alertes pour décider sans deviner.
3. **Fonctionnalités** : nouveaux modes, nouveaux mineurs, agenda.
4. **Qualité / architecture** : refactor transversal, réarbitrage du gel de `tuner.py`.

## Versions prévues

| Version | Contenu | Vague de test communautaire |
|---|---|---|
| **v2.4.2** | **Implémentée le 28/12/2026, livrée** : alertes 100 % FR (corps = titre du catalogue + extraction regex, repli inline), message de démarrage enrichi (IP cliquable `http://<ip>` + couple + mode par mineur), message d'alerte simplifié (ordre corps → 💡 hint → ⚙️ Setup en dernier, couple dans le corps seulement pendant une sonde), webhook « tuner mis à jour » (1 fois par changement, constat local au démarrage), webhook « ESP-Miner mis à jour » (veille du champ `version`, `firmware_check_interval_s` = 300 s, 0 = off), tuto webhook README EN+FR, test webhook fin de wizard (`probe_webhook`), section Sources README (bitaxeorg, osmu.wiki, braiins.com, findmyblock.xyz, + @Pixel_pow en FR), bug `$USER` export-history.sh, dette de tests résorbée. **Trois passes de revue de code le 28/12 : 16 bugs/incohérences corrigés (4 regex du catalogue, variante validated_range no-apply, record_once en dry-run, warning interval négatif, webhook_url sans schéma qui tuait le démon, --status-json non JSON, ligne « aucun statut » figée en français, en-têtes INI 2.4.1, import mort, inf/nan INI qui plantaient le daemon, alias de couple en double silencieux, sauvegarde de courbe non atomique, alert_repeat_s/zombie_after_s négatifs acceptés), 17 tests de régression ajoutés, 607 tests verts, banc 67 corps FR/EN sans repli involontaire.** **Reste : tag/release + annonce** | **Vague 1** : tag release + annonce, testeurs volontaires pour valider l'UX des messages et la stabilité quotidienne |
| **v2.5.0** | Résilience : persistance des mémoires au restart (cooldowns, points conformes, état anti-oscillation), hystérésis anti-yo-yo de l'affinage, **reprise automatique encadrée après intervention** (preuves de santé au couple sûr + plafond 2 reprises/24 h) | **Vague 2** : appel à testeurs large, plusieurs nuits, car la persistance change le comportement au restart |
| **v2.6.0** | Observabilité : digest quotidien Telegram par mineur, finalisation des alertes FR, **dashboard via outil open-source existant** (HashFleet / Bitaxe Monitor) : le tuner publie son JSON de statut sur le disque + collecteur léger qui le pousse vers l'outil choisi, zéro dev UI | retours de la vague 2 |
| **v2.7.0** | Watchdog / heartbeat (si tranché oui ; la règle « pas d'usine à gaz » reste en vigueur) | idem |
| **v3.0.0** | Expansion fonctionnelle : modes autres que CLIMB (inspirés de Braiins OS+ : **power target** = budget de watts, **mode efficacité** = optimiser le W/TH), multi-mineurs de types différents mais compatibles ESP-Miner ou forks (Bitaxe, NerdQaxe/NerdOS…) : ajout/suppression via wizard, profils par modèle de carte, découverte auto mDNS — le INI multi-sections `[miner.X]` existe déjà, c'est l'ergonomie multi-cartes hétérogènes qu'il reste à rendre simple, agenda de modes (créneaux horaires) | bêta ouverte avant release |

## Perspectives long terme (hors numérotation)

- Chantier qualité/architecture : revue du code, organisation des modules, dette documentée ; réarbitrage du gel de `tuner.py`.
- Veille externe : sortie d'AxeOS **v2.16.0 stable** (fix des domaines BM1370 silencieux, ESP-Miner issue #2019 / fix #2006) à vérifier à chaque release.

## Contraintes en vigueur

- `tuner.py` gelé sur la lignée v2.4.x (réarbitrable dans le chantier qualité).
- Pas d'« usine à gaz » : chaque feature doit rester justifiée et testable.
- 2 Bitaxe Gamma (BM1370) surveillés en production, AxeOS v2.15.4.
