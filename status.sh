#!/usr/bin/env bash
# Show the last known state without contacting or changing the miners.
#
# v2.4: when the real config is not readable (e.g. mode 0600 owned by
# another user), fall back to the secret-free copy the daemon writes at
# startup (status/config.public.json, mode 0644), so no sudo is needed.
set -euo pipefail

cd "$(dirname "$0")"
CONFIG="${1:-config.json}"

if [[ ! -r "$CONFIG" ]]; then
    FALLBACK="status/config.public.json"
    if [[ -r "$FALLBACK" ]]; then
        echo "note: $CONFIG non lisible, utilisation de la copie sans secrets $FALLBACK" >&2
        CONFIG="$FALLBACK"
    fi
fi

if [[ -x venv/bin/python ]]; then
    PYTHON="venv/bin/python"
else
    PYTHON="python3"
fi

"$PYTHON" -m bitaxe_autotune.main -c "$CONFIG" --status
