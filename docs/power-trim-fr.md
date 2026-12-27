# Réglage fin d'une alim LRS-200-5 (procédure de référence)

<!-- English version: [power-trim-en.md](power-trim-en.md) -->

Procédure validée le 27/12/2026 (bitaxe-Old / bitaxe-New, Gamma 601 BM1370).

## Sécurité

- La vis de réglage (« +V ADJ. ») est adjacente au bornier 230 V :
  **tournevis isolé, une seule main**, carte hors tension pour tout câblage.
- Ne jamais dépasser 5,5 V côté carte, quelle que soit la lecture aux bornes
  de l'alim.

## Procédure

1. Mesurer avant : lire le rail 5 V via l'API (`GET /api/system/info` →
   `inputVoltage`), et aux bornes de l'alim au multimètre.
2. Cible : **5,00–5,10 V mesuré côté carte**, soit typiquement ≈ 5,20–5,25 V
   aux bornes de l'alim (chute de câble ≈ 0,15 V en charge).
3. Régler par **1/8 de tour maximum**, attendre la stabilisation de la lecture
   entre chaque pas.
4. Mesurer après via l'API, et confirmer que la marge du tuner
   (`explore_voltage_gate_v`, défaut 4,90 V) s'ouvre désormais en pièce fraîche.

## Pourquoi

Un rail qui s'affaisse (ex. ~4,81 V) provoque des backoffs rail silencieux et
bloque les sondes d'exploration de tension au plafond de fréquence. Un rail
correctement réglé supprime les deux.
