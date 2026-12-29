#!/usr/bin/env bash
# Stop only the installed systemd service; never kill an unknown process.
set -euo pipefail

SERVICE="bitaxe-autotune"

if ! systemctl is-active --quiet "$SERVICE"; then
    echo "Le tuner est déjà arrêté."
    exit 0
fi

sudo systemctl stop "$SERVICE"
echo "Le tuner est arrêté. Les réglages actuels des Bitaxe sont conservés."
