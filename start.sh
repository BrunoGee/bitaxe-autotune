#!/usr/bin/env bash
# Start the installed systemd service, never a second manual daemon.
set -euo pipefail

SERVICE="bitaxe-autotune"

if systemctl is-active --quiet "$SERVICE"; then
    echo "Le tuner est déjà démarré."
    exit 0
fi

if pgrep -f '[b]itaxe_autotune.main' >/dev/null; then
    echo "Un tuner manuel est déjà actif. Arrêtez-le avant d'utiliser ce script."
    exit 1
fi

sudo systemctl start "$SERVICE"
systemctl is-active --quiet "$SERVICE"
echo "Le tuner est démarré."
