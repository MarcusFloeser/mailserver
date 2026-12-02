#!/bin/bash
# restic mit den Einstellungen aus tools/backup.conf direkt aufrufen – für alles, was
# restore-mail.sh nicht abdeckt (Kalender, Konfiguration, Komplett-Wiederherstellung).
# Wiederhergestellte Dateien landen auf dem Host in RESTORE_DIR (Standard /backup/restore).
#
#   tools/restic.sh snapshots
#   tools/restic.sh ls latest /backup-src/volumes/dav_data
#   tools/restic.sh restore latest --target /restore --include /backup-src/volumes/dav_data
#   tools/restic.sh restore 4f2a91c3 --target /restore --include /backup-src/project/.env
#   tools/restic.sh check --read-data
#
# Im Container heißt der Zielordner immer /restore.
set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CONF="$PROJECT_DIR/tools/backup.conf"
[ -f "$CONF" ] || { echo "Bitte $CONF anlegen (Vorlage: tools/backup.conf.example)." >&2; exit 1; }
# shellcheck disable=SC1090
source "$CONF"
: "${BACKUP_REPO:?BACKUP_REPO fehlt}" "${RESTIC_PASSWORD_FILE:?RESTIC_PASSWORD_FILE fehlt}"
RESTIC_IMAGE="${RESTIC_IMAGE:-restic/restic:0.17.3}"
RESTORE_DIR="${RESTORE_DIR:-/backup/restore}"
[ $# -ge 1 ] || { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }
mkdir -p "$RESTORE_DIR"

TTY=(-i); [ -t 0 ] && TTY=(-it)
exec docker run --rm "${TTY[@]}" --hostname mailserver \
    -e RESTIC_REPOSITORY=/repo -e RESTIC_PASSWORD_FILE=/run/restic-password \
    -v "$BACKUP_REPO":/repo \
    -v "$RESTIC_PASSWORD_FILE":/run/restic-password:ro \
    -v mailserver-restic-cache:/root/.cache/restic \
    -v "$RESTORE_DIR":/restore \
    "$RESTIC_IMAGE" "$@"
