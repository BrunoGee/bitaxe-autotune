#!/usr/bin/env bash
# export-history.sh - export a local directory to a remote (rclone), safely.
#
# v2.4 generic tool: nothing is hardcoded. Usage:
#   tools/export-history.sh <local-dir> <dest-name> [remote:base-path] [--check]
#   tools/export-history.sh <local-dir> <dest-name> -c <config.ini|json> [--check]
#
# The remote and base path come, in order of priority, from:
#   1. the 3rd argument (remote:base-path),
#   2. the config file (-c, default: config.ini then config.json in the
#      install dir): global keys export_remote / export_base_path.
# If neither is set, the script REFUSES to run rather than guessing a
# destination. A destination on another host (another user, another
# account, S3, ...) therefore works unchanged.
#
# Safety rules baked in:
#   - set -euo pipefail, the full destination is built in ONE variable
#     (anti copy-paste error),
#   - staging happens in a fresh mktemp -d owned by the invoking user
#     (a root-owned staging breaks the gzip redirect),
#   - chmod a+r on the staged files before rclone reads them,
#   - rclone copy, then rclone ls verification of the destination,
#     optional rclone check with --check,
#   - NOTHING is ever deleted on the remote before the copy is verified,
#   - rclone 1.60 compatible: `listremotes` with `list remotes` fallback.
#
# Example (hivan's setup, also pre-filled in config.example.ini):
#   tools/export-history.sh status/history Historique-2026-12-26 gdrive:bitaxe
#   tools/export-history.sh /tmp/bench Benchmark-2026-12-25 --check
set -euo pipefail

usage() {
    sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

CHECK=0
CONFIG=""
ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --check) CHECK=1; shift ;;
        -c|--config) CONFIG="${2:?missing value for $1}"; shift 2 ;;
        -h|--help) usage 0 ;;
        *) ARGS+=("$1"); shift ;;
    esac
done
[[ ${#ARGS[@]} -ge 2 ]] || usage 2
SRC_DIR="${ARGS[0]}"
DEST_NAME="${ARGS[1]}"
REMOTE_ARG="${ARGS[2]:-}"

# resolve the source relative to the CALLER's cwd, before any cd
if [[ "$SRC_DIR" != /* ]]; then
    SRC_DIR="$PWD/$SRC_DIR"
fi

cd "$(dirname "$0")/.."

[[ -d "$SRC_DIR" ]] || { echo "error: local directory not found: $SRC_DIR" >&2; exit 2; }

# --- resolve remote:base-path ------------------------------------------------
REMOTE=""
BASE=""
if [[ -n "$REMOTE_ARG" ]]; then
    REMOTE="${REMOTE_ARG%%:*}"
    BASE="${REMOTE_ARG#*:}"
    [[ "$BASE" != "$REMOTE_ARG" ]] || BASE=""   # no ':' in the arg
else
    # from the config file (INI or JSON), keys export_remote / export_base_path
    if [[ -z "$CONFIG" ]]; then
        for c in config.ini config.conf config.cfg config.json; do
            [[ -r "$c" ]] && CONFIG="$c" && break
        done
    fi
    if [[ -n "$CONFIG" && -r "$CONFIG" ]]; then
        case "$CONFIG" in
            *.json)
                vals="$(python3 - "$CONFIG" << 'PYEOF'
import json, sys
try:
    with open(sys.argv[1]) as fh:
        cfg = json.load(fh)
    g = cfg.get("global", cfg)
    print(g.get("export_remote") or "")
    print(g.get("export_base_path") or "")
except Exception:
    print("")
    print("")
PYEOF
)" ;;
            *)
                vals="$(awk -F= '
                    /^\[/ { ing = ($0 ~ /^\[global\]/) ? 1 : 0 }
                    ing && /^[ \t]*export_remote[ \t]*=/ { gsub(/^[ \t]+|[ \t]+$/, "", $2); sub(/[ \t#;].*$/, "", $2); print $2 }
                    ing && /^[ \t]*export_base_path[ \t]*=/ { gsub(/^[ \t]+|[ \t]+$/, "", $2); sub(/[ \t#;].*$/, "", $2); print $2 }
                ' "$CONFIG")" ;;
        esac
        REMOTE="$(printf '%s\n' "$vals" | sed -n 1p)"
        BASE="$(printf '%s\n' "$vals" | sed -n 2p)"
        REMOTE="${REMOTE#\"}"; REMOTE="${REMOTE%\"}"
        BASE="${BASE#\"}"; BASE="${BASE%\"}"
    fi
fi
if [[ -z "$REMOTE" ]]; then
    echo "error: no remote configured." >&2
    echo "  pass it as 3rd argument (remote:base-path) or set export_remote /" >&2
    echo "  export_base_path in [global] of the config (-c). Refusing to guess." >&2
    exit 2
fi
# the FULL destination in one single variable (anti copy-paste error)
if [[ -n "$BASE" ]]; then
    DEST="${REMOTE}:${BASE%/}/${DEST_NAME}"
else
    DEST="${REMOTE}:${DEST_NAME}"
fi

# --- rclone present, 1.60-compatible remote listing ---------------------------
command -v rclone >/dev/null 2>&1 || { echo "error: rclone not found in PATH" >&2; exit 2; }
if rclone listremotes 2>/dev/null | grep -qx "${REMOTE}:"; then
    :
elif rclone list remotes 2>/dev/null | grep -qx "${REMOTE}:"; then
    :
else
    echo "error: rclone remote '${REMOTE}:' is not configured (rclone listremotes)" >&2
    exit 2
fi

# --- staging owned by the invoking user ---------------------------------------
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/export-history.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
cp -a "$SRC_DIR" "$STAGE/$DEST_NAME"
find "$STAGE" -type f -exec chmod a+r {} +

echo "export: $STAGE/$DEST_NAME -> $DEST"
rclone copy "$STAGE/$DEST_NAME" "$DEST"

echo "verify: listing $DEST"
rclone ls "$DEST"

if [[ "$CHECK" -eq 1 ]]; then
    echo "verify: rclone check (local staging vs $DEST)"
    rclone check "$STAGE/$DEST_NAME" "$DEST"
fi

echo "OK: exported to $DEST (nothing was deleted on the remote)"
