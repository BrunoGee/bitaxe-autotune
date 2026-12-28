#!/usr/bin/env bash
# export-history.sh - export a local directory to a remote (rclone), safely.
#
# v2.4.1: every refusal is explicit (cause + action), exit codes are
# meaningful (0 = OK, 1 = safety guard refused, 2 = tool/config error),
# and `--force` bypasses the daemon guard on purpose only.
#
# Usage:
#   tools/export-history.sh <local-dir> <dest-name> [remote:base-path] [--check] [--force]
#   tools/export-history.sh <local-dir> <dest-name> -c <config.ini|json> [--check] [--force]
#
# The remote and base path come, in order of priority, from:
#   1. the 3rd argument (remote:base-path),
#   2. the config file (-c, default: config.ini then config.json in the
#      install dir): global keys export_remote / export_base_path.
# If neither is set, the script REFUSES to run rather than guessing a
# destination. Any rclone-supported provider works (Google Drive, Dropbox,
# pCloud, S3...): only the remote name changes.
#
# RULE: run this script as the user who owns the rclone config
# (~/.config/rclone/rclone.conf). Running it as another user (root, the
# daemon user...) fails the rclone guard below on purpose, and a config
# pointing at ANOTHER account's Drive cannot be detected: keep one user.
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
#   - the daemon must be stopped (its history files are being written);
#     --force skips this guard explicitly.
#
# Example (hivan's setup, also pre-filled in config.example.ini):
#   sudo systemctl stop bitaxe-autotune
#   tools/export-history.sh status/history Historique-2026-12-27 gdrive:bitaxe --check
#   sudo systemctl start bitaxe-autotune
set -euo pipefail

usage() {
    sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

CHECK=0
FORCE=0
CONFIG=""
ARGS=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --check) CHECK=1; shift ;;
        --force) FORCE=1; shift ;;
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

[[ -d "$SRC_DIR" ]] || { echo "erreur : répertoire local introuvable : $SRC_DIR" >&2; exit 2; }

# --- guard: the daemon must be stopped (history files are being written) -----
if [[ "$FORCE" -eq 0 ]] && pgrep -f "bitaxe_autotune.main" >/dev/null 2>&1; then
    echo "Refusé (garde-fou, code 1) : le daemon bitaxe-autotune est actif," >&2
    echo "  les fichiers d'historique sont en cours d'écriture et l'archive" >&2
    echo "  pourrait être tronquée." >&2
    echo "  Action : sudo systemctl stop bitaxe-autotune, relancez l'export," >&2
    echo "  puis sudo systemctl start bitaxe-autotune. Ou --force si vous" >&2
    echo "  acceptez le risque." >&2
    exit 1
fi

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
    echo "erreur (code 2) : aucun remote configuré." >&2
    echo "  Action : passez remote:base-path en 3e argument, ou renseignez" >&2
    echo "  export_remote / export_base_path dans [global] de la config (-c)." >&2
    echo "  Le script refuse de deviner une destination." >&2
    exit 2
fi
# the FULL destination in one single variable (anti copy-paste error)
if [[ -n "$BASE" ]]; then
    DEST="${REMOTE}:${BASE%/}/${DEST_NAME}"
else
    DEST="${REMOTE}:${DEST_NAME}"
fi

# --- guard: rclone present, config owned by THIS user, remote answers --------
command -v rclone >/dev/null 2>&1 || {
    echo "erreur (code 2) : rclone introuvable dans le PATH." >&2
    echo "  Action : installez rclone (https://rclone.org/install/)." >&2
    exit 2
}
RCONF="${RCLONE_CONFIG:-$HOME/.config/rclone/rclone.conf}"
if [[ ! -r "$RCONF" ]]; then
    echo "Refusé (garde-fou, code 1) : pas de config rclone pour l'utilisateur" >&2
    echo "  courant (${USER:-$(id -un)}, fichier attendu : $RCONF)." >&2
    echo "  Action : exécutez le script sous l'utilisateur propriétaire de la" >&2
    echo "  config rclone, ou configurez-la : rclone config." >&2
    exit 1
fi
if rclone listremotes 2>/dev/null | grep -qx "${REMOTE}:"; then
    :
elif rclone list remotes 2>/dev/null | grep -qx "${REMOTE}:"; then
    :
else
    echo "Refusé (garde-fou, code 1) : le remote rclone '${REMOTE}:' n'existe pas" >&2
    echo "  pour cet utilisateur (rclone listremotes)." >&2
    echo "  Action : rclone config, ou corrigez export_remote dans la config." >&2
    exit 1
fi
if ! rclone about "${REMOTE}:" >/dev/null 2>&1; then
    echo "Refusé (garde-fou, code 1) : le remote '${REMOTE}:' ne répond pas" >&2
    echo "  (rclone about). Compte verrouillé, jeton expiré, ou réseau coupé." >&2
    echo "  Action : rclone config reconnect (OAuth), ou vérifiez le réseau." >&2
    exit 1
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

echo "OK: exporté vers $DEST (rien n'a été supprimé sur le remote)"
