#!/bin/bash
# Sicherung des Mailservers mit restic in einen Ordner auf dieser VM.
#
#   tools/backup.sh            Backup + Aufräumen + Prüfung
#   tools/backup.sh --init     nur Repository anlegen
#   tools/backup.sh --list     vorhandene Stände anzeigen
#
# Gesichert werden (im Snapshot unter /backup-src/…):
#   volumes/mail_data     Postfächer                      volumes/config_db   Domains, Aliase, Einstellungen
#   volumes/dav_data      Kalender und Kontakte           volumes/rspamd_data DKIM-Schlüssel, Spam-Statistik
#   volumes/redis_data    Bayes-Lernstand, Greylisting    volumes/mail_queue  noch nicht zugestellte Mails
#   project/              Projektordner inkl. .env, certs/, Compose-Dateien
# Nicht gesichert: Caddy-Daten (Zertifikate werden neu geholt), Zwischenspeicher.
# Benutzer und Passwörter liegen in OpenLDAP – das bitte separat sichern (slapcat).
set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CONF="$PROJECT_DIR/tools/backup.conf"
[ -f "$CONF" ] || { echo "Bitte $CONF anlegen (Vorlage: tools/backup.conf.example)." >&2; exit 1; }
# shellcheck disable=SC1090
source "$CONF"

: "${BACKUP_REPO:?BACKUP_REPO fehlt}" "${RESTIC_PASSWORD_FILE:?RESTIC_PASSWORD_FILE fehlt}"
KEEP_DAILY="${KEEP_DAILY:-14}"; KEEP_WEEKLY="${KEEP_WEEKLY:-8}"; KEEP_MONTHLY="${KEEP_MONTHLY:-12}"
RESTIC_IMAGE="${RESTIC_IMAGE:-restic/restic:0.17.3}"
LOG=/var/log/mailserver-backup.log
# Name im Backup  Dienst  Pfad im Container
SOURCES=(
    "mail_data   mail     /var/mail"
    "config_db   admin    /data/config"
    "dav_data    radicale /data"
    "rspamd_data rspamd   /var/lib/rspamd"
    "redis_data  redis    /data"
    "mail_queue  mail     /var/spool/postfix"
)

cd "$PROJECT_DIR" || exit 1

log() { echo "$(date '+%F %T') $*" | tee -a "$LOG"; }

# Projektname der Volumes: backup.conf > COMPOSE_PROJECT_NAME in .env > Ordnername
if [ -z "${COMPOSE_PROJECT:-}" ]; then
    COMPOSE_PROJECT=$(grep -E '^COMPOSE_PROJECT_NAME=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"'"'")
    COMPOSE_PROJECT="${COMPOSE_PROJECT:-$(basename "$PROJECT_DIR")}"
fi
COMPOSE_PROJECT=$(echo "$COMPOSE_PROJECT" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')

restic_run() {
    # restic im Container; Repository und Passwort vom Host, Quellen nur lesend
    docker run --rm -i --hostname mailserver \
        -e RESTIC_REPOSITORY=/repo -e RESTIC_PASSWORD_FILE=/run/restic-password \
        -v "$BACKUP_REPO":/repo \
        -v "$RESTIC_PASSWORD_FILE":/run/restic-password:ro \
        -v mailserver-restic-cache:/root/.cache/restic \
        "${EXTRA_MOUNTS[@]}" \
        "$RESTIC_IMAGE" "$@"
}

alert() {
    local subject="$1" body="$2"
    [ -n "${ALERT_MAIL:-}" ] || return 0
    printf 'To: %s\nSubject: [Mailserver-Backup] %s\nContent-Type: text/plain; charset=utf-8\n\n%s\n' \
        "$ALERT_MAIL" "$subject" "$body" \
        | docker compose exec -T mail sendmail -t 2>/dev/null \
        || log "WARNUNG: Benachrichtigung an $ALERT_MAIL konnte nicht gesendet werden"
}

fail() {
    log "FEHLER: $*"
    alert "FEHLGESCHLAGEN auf $(hostname)" "$(date '+%F %T')  $*

Letzte Log-Zeilen ($LOG):
$(tail -30 "$LOG" 2>/dev/null)"
    exit 1
}

# ------------------------------------------------------------------ Vorbereitung
[ -r "$RESTIC_PASSWORD_FILE" ] || { echo "Passwortdatei $RESTIC_PASSWORD_FILE fehlt (siehe backup.conf)." >&2; exit 1; }
mkdir -p "$BACKUP_REPO"
chmod 700 "$BACKUP_REPO"
EXTRA_MOUNTS=()

# nie zwei Läufe gleichzeitig (auch nicht mit restore-mail.sh)
exec 9>/run/mailserver-backup.lock
flock -n 9 || { echo "Es läuft bereits ein Backup bzw. eine Wiederherstellung." >&2; exit 1; }

if [ ! -f "$BACKUP_REPO/config" ]; then
    log "Lege restic-Repository in $BACKUP_REPO an"
    restic_run init >>"$LOG" 2>&1 || fail "Repository konnte nicht angelegt werden"
fi

case "${1:-}" in
    --init) log "Repository bereit: $BACKUP_REPO"; exit 0 ;;
    --list) restic_run snapshots; exit $? ;;
esac

START=$(date +%s)
log "=== Backup startet (Projekt $COMPOSE_PROJECT)"

# Wo liegen die Daten? Aus dem Container gelesen – funktioniert mit Docker-Volumes und
# mit lokal eingehängten Ordnern (bind mount, z. B. ./data/mail:/var/mail).
# Ohne Container (nie gestartet) wird das Standard-Volume <projekt>_<name> angenommen.
mount_source() {   # <dienst> <pfad im container>
    local cid
    cid=$(docker compose ps -aq "$1" 2>/dev/null | head -1)
    [ -n "$cid" ] || return 0
    docker inspect "$cid" --format \
        '{{range .Mounts}}{{if eq .Destination "'"$2"'"}}{{if eq .Type "bind"}}{{.Source}}{{else}}{{.Name}}{{end}}{{end}}{{end}}' 2>/dev/null
}

PROJECT_EXCLUDES=()
for entry in "${SOURCES[@]}"; do
    read -r name svc path <<<"$entry"
    src=$(mount_source "$svc" "$path")
    [ -n "$src" ] || src="${COMPOSE_PROJECT}_$name"
    if [ "${src:0:1}" = / ]; then
        # lokaler Ordner
        if [ -d "$src" ]; then
            EXTRA_MOUNTS+=(-v "$src:/backup-src/volumes/$name:ro")
            log "  $name: Ordner $src"
            # liegt er im Projektordner, dort nicht doppelt sichern
            case "$src/" in "$PROJECT_DIR"/*)
                PROJECT_EXCLUDES+=(--exclude "/backup-src/project/${src#"$PROJECT_DIR"/}") ;;
            esac
            continue
        fi
    elif docker volume inspect "$src" >/dev/null 2>&1; then
        EXTRA_MOUNTS+=(-v "$src:/backup-src/volumes/$name:ro")
        log "  $name: Volume $src"
        continue
    fi
    if [ "$name" = mail_data ] || [ "$name" = config_db ]; then
        fail "$name nicht gefunden ($src) – läuft der Mailserver? (docker compose ps)"
    fi
    log "Hinweis: $name nicht vorhanden ($src), übersprungen"
done
EXTRA_MOUNTS+=(-v "$PROJECT_DIR:/backup-src/project:ro")

# Konsistente Kopie der SQLite-Datenbank (liegt danach im Volume config_db)
if docker compose exec -T admin python3 -c '
import sqlite3
src = sqlite3.connect("/data/config/mail.db"); dst = sqlite3.connect("/data/config/mail.backup.db")
src.backup(dst); dst.close(); src.close()' >>"$LOG" 2>&1; then
    log "SQLite-Kopie mail.backup.db erstellt"
else
    log "WARNUNG: SQLite-Kopie fehlgeschlagen (admin-Container läuft?) – sichere die laufende Datei"
fi
# Redis auf die Platte schreiben lassen (Bayes/Greylisting), Fehler sind nicht kritisch
docker compose exec -T redis redis-cli SAVE >/dev/null 2>&1 || true

# ------------------------------------------------------------------ Sichern
restic_run backup /backup-src --tag mailserver \
    --exclude '/backup-src/project/.git' "${PROJECT_EXCLUDES[@]}" \
    --exclude '/backup-src/volumes/mail_data/*/*/Maildir/**/dovecot.index.cache' \
    >>"$LOG" 2>&1 || fail "restic backup fehlgeschlagen"
log "Backup fertig"

# ------------------------------------------------------------------ Aufräumen und prüfen
restic_run forget --tag mailserver --keep-daily "$KEEP_DAILY" --keep-weekly "$KEEP_WEEKLY" \
    --keep-monthly "$KEEP_MONTHLY" --prune >>"$LOG" 2>&1 || fail "restic forget/prune fehlgeschlagen"

# Sonntags zusätzlich 5 % der Daten tatsächlich lesen und prüfen
if [ "$(date +%u)" = 7 ]; then
    restic_run check --read-data-subset=5% >>"$LOG" 2>&1 || fail "restic check meldet Fehler"
else
    restic_run check >>"$LOG" 2>&1 || fail "restic check meldet Fehler"
fi

SIZE=$(du -sh "$BACKUP_REPO" 2>/dev/null | cut -f1)
DUR=$(( ($(date +%s) - START) / 60 ))
log "=== Backup erfolgreich in ${DUR} min, Repository-Größe ${SIZE}"

# ------------------------------------------------------------------ Nacharbeiten
if [ -n "${POST_COMMAND:-}" ]; then
    log "POST_COMMAND: $POST_COMMAND"
    bash -c "$POST_COMMAND" >>"$LOG" 2>&1 || fail "POST_COMMAND fehlgeschlagen"
fi
if [ "${NOTIFY_ON_SUCCESS:-no}" = yes ]; then
    alert "erfolgreich auf $(hostname)" "Backup in ${DUR} min, Repository ${SIZE} ($BACKUP_REPO)."
fi
exit 0
