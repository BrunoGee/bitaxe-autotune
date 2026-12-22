# bitaxe-autotune v1.6.4

## Objectif

La politique `windowed` privilégie le **hashrate moyen utile le plus élevé** sur des fenêtres comparables. Elle ne cherche pas à obtenir une courbe instantanée plate.

## Nouveau comportement par défaut

- La section `performance` est facultative. Si elle est absente, `policy` vaut `windowed`.
- Après `tuning.settle_s`, le couple fréquence/tension doit rester réellement appliqué pendant toute la fenêtre `performance.window_s`, avec au moins `performance.min_samples` échantillons valides.
- La source lissée est explicite : `hashRate_1m`, puis `hashRate_10m`. Le brut `hashRate` est refusé si `require_smoothed` est vrai.
- Les moyennes sont comparées à durée configurée, nombre minimal d'échantillons et source identiques. Les durées réelles peuvent différer d'au plus un intervalle d'échantillonnage.
- `min_gain_ratio: 0.0` accepte toute moyenne strictement supérieure. Un hashrate variable peut donc gagner si sa moyenne est meilleure.
- Un candidat moins bon restaure le meilleur couple mesuré, effectue une nouvelle fenêtre complète, puis verrouille le tuning.
- Il n'existe **aucune branche `support` en tension** dans cette politique. Un candidat utilise la tension actuelle ou une tension déjà prouvée par la courbe. La recherche est locale et ne prétend pas découvrir un maximum global avec des tensions inconnues.

## Verrou protecteur

Un recul thermique/VR/puissance/rail, des cores ou domaines silencieux, un défaut de hashrate confirmé, des parts rejetées ou un redémarrage protecteur verrouillent la remontée automatique.

- Le retour du VR sous 80 °C ne lève pas le verrou.
- Les watchdogs restent actifs pendant le verrou.
- Le couple ayant déclenché l'alerte n'est pas restauré automatiquement.
- Après inspection, un redémarrage délibéré du processus tuner est nécessaire.
- Le meilleur couple est conservé en mémoire pour le processus courant. Un redémarrage manuel repart sur une nouvelle ligne de base au lieu de restaurer aveuglément un ancien optimum.

L'ancien algorithme reste disponible explicitement :

```json
"performance": {
  "policy": "legacy"
}
```

## Configuration exemple

```json
"performance": {
  "policy": "windowed",
  "window_s": 300,
  "min_samples": 5,
  "min_gain_ratio": 0.0,
  "require_smoothed": true
}
```

Avec `settle_s: 90`, prévoir au moins 90 s de stabilisation puis 300 s de mesure avant de juger un couple. Les journaux et le statut exposent la source, la durée, le nombre d'échantillons, la moyenne, le minimum/maximum, le meilleur couple, le candidat, le verrou et sa raison.

## Vérifications effectuées

- 314 tests unitaires : OK.
- 19 phases E2E avec un vrai thread `MinerTuner` et un faux serveur AxeOS : OK.
- Scénarios couverts : moyenne supérieure variable, restauration après moyenne inférieure, séquence New avec VR à 81 °C puis refroidissement, Old à 900/1190 sans support automatique à 1210 mV, sources incompatibles, télémétrie invalide, échec de restauration et `--no-apply` sans PATCH/restart.
- Compilation Python, `--version` et dry-run de `config.example.json` : OK.

Ces résultats sont hors ligne. Ils ne constituent pas une validation sur BM1370 ni une garantie de fonctionnement sur le matériel.

## Mise en service prudente

1. Sauvegarder la configuration et les courbes existantes.
2. Vérifier la configuration avec `--dry-run`.
3. Arrêter le service existant avant tout essai manuel, afin de ne jamais lancer deux tuners concurrents.
4. Faire un essai `--no-apply` pour contrôler la télémétrie et les décisions simulées. Ce mode ne prouve pas la stabilité matérielle des candidats, puisqu'il ne les applique pas.
5. Faire ensuite un essai actif court et surveillé, avec les limites et le couple de secours appropriés, avant toute utilisation sans surveillance.

Aucune installation, aucun redémarrage de service et aucun changement matériel ne sont effectués par cette archive.
