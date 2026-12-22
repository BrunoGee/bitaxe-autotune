# bitaxe-autotune v1.7.0

## Objectif

Rendre le tuner autonome sans le laisser tourner en boucle après un incident.
Les protections de la v1.6.4 sont conservées. Les tests de cores ne font plus
partie de l'utilisation courante : ce sont des diagnostics facultatifs.

## Utilisation courante

Après l'installation du service systemd :

```bash
cd /opt/bitaxe-autotune
./status.sh
./start.sh
./stop.sh
```

- `status.sh` affiche un résumé français : OK, récupération automatique ou
  intervention nécessaire.
- `start.sh` démarre le service et refuse de lancer un second tuner manuel.
- `stop.sh` arrête le service sans changer les réglages actuels des Bitaxe.

Commandes équivalentes :

```bash
python3 -m bitaxe_autotune.main -c config.json --status
python3 -m bitaxe_autotune.main -c config.json --status-json
```

## Reprise automatique encadrée

Chaque mineur peut avoir son propre réglage sûr, validé séparément :

```json
"safe": {
  "frequency": 525,
  "coreVoltage": 1150,
  "on_exit": false,
  "on_unreachable": false
},
"autonomy": {
  "enabled": true,
  "recovery_s": 1800,
  "max_incidents": 3,
  "incident_window_s": 3600,
  "retry_s": 60
}
```

Le couple 525/1150 est un exemple, pas un réglage universel. Ne pas copier le
point optimum d'une autre carte.

Après une protection, le tuner :

1. revient une fois au couple `safe` configuré ;
2. exige 1800 secondes consécutives avec le couple réel confirmé, des capteurs
   valides, un hashrate lissé positif et aucune action de protection ;
3. recommence à zéro si une mesure ou une action interrompt cette stabilité ;
4. repart avec une nouvelle baseline et oublie l'ancien meilleur couple.

Le tuner passe en **INTERVENTION NÉCESSAIRE**, sans boucle de PATCH, dans ces
cas :

- troisième incident dans la fenêtre de 3600 secondes ;
- protection ou rejets alors que le couple sûr est déjà appliqué ;
- impossibilité répétée d'appliquer le couple sûr ;
- instabilité ou télémétrie invalide pendant toute la durée de récupération.

Sans couple `safe`, l'ancien verrou manuel de la v1.6.4 est conservé.
L'autonomie exige `performance.policy: "windowed"` ; elle est refusée avec
`legacy` pour ne pas faire croire que l'ancien algorithme est devenu autonome.

## Vérifications hors ligne

- 335 tests unitaires ;
- 20 phases de simulation de bout en bout ;
- compilation Python, validation de `config.example.json`, scripts shell ;
- archive ZIP contrôlée après extraction fraîche.

Ces résultats ne valident pas le comportement sur les BM1370 réels. Aucun
déploiement, redémarrage de service, push GitHub ou changement matériel n'est
inclus dans cette archive. Faire un dry-run, puis un essai `--no-apply` après
avoir arrêté l'instance existante. Tout essai actif demande une décision
séparée et une surveillance.
