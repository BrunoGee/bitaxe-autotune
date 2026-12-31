#!/usr/bin/env bash
# Show the last known state without contacting or changing the miners.
#
# v2.4.5: when the real config is not readable (e.g. mode 0600 owned by
# another user), fall back to the sanitized public copy. Private originals
# stay in status/ (0600); only status/public/ is readable without sudo.
# For a custom private status_dir, set BITAXE_STATUS_DIR to that same path.
set -euo pipefail

cd "$(dirname "$0")"
CONFIG="${1:-config.ini}"
STATUS_DIR="${BITAXE_STATUS_DIR:-status}"

if [[ ! -r "$CONFIG" ]]; then
    FALLBACK="$STATUS_DIR/public/config.public.ini"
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
