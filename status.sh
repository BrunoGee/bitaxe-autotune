#!/usr/bin/env bash
# Show the last known state without contacting or changing the miners.
set -euo pipefail

cd "$(dirname "$0")"
CONFIG="${1:-config.json}"

if [[ -x venv/bin/python ]]; then
    PYTHON="venv/bin/python"
else
    PYTHON="python3"
fi

"$PYTHON" -m bitaxe_autotune.main -c "$CONFIG" --status
