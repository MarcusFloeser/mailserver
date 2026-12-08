#!/bin/bash
# Einzelne Mails, Ordner oder ein ganzes Postfach aus dem restic-Backup zurückholen.
# Die Mails landen im Postfach des Benutzers im Ordner "Wiederhergestellt-<Datum>";
# vorhandene Mails werden nicht angefasst, es wird nichts überschrieben.
#
#   tools/restore-mail.sh list                                Sicherungsstände anzeigen
#   tools/restore-mail.sh folders <user@domain> [stand]       Ordner im Backup anzeigen
#   tools/restore-mail.sh <user@domain> [ordner] [stand]      wiederherstellen
#
#   ordner:  leer oder "-" = ganzes Postfach, sonst z. B. INBOX, Sent, "Projekte/2025"
#   stand:   Snapshot-ID aus "list" (z. B. 4f2a91c3), Standard: latest
#
# Beispiele:
#   tools/restore-mail.sh anna@example.com INBOX
#   tools/restore-mail.sh anna@example.com - 4f2a91c3
set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CONF="$PROJECT_DIR/tools/backup.conf"
[ -f "$CONF" ] || { echo "Bitte $CONF anlegen (Vorlage: tools/backup.conf.example)." >&2; exit 1; }
# shellcheck disable=SC1090
source "$CONF"
: "${BACKUP_REPO:?BACKUP_REPO fehlt}" "${RESTIC_PASSWORD_FILE:?RESTIC_PASSWORD_FILE fehlt}"
RESTIC_IMAGE="${RESTIC_IMAGE:-restic/restic:0.17.3}"
cd "$PROJECT_DIR" || exit 1

if [ -z "${COMPOSE_PROJECT:-}" ]; then
    COMPOSE_PROJECT=$(grep -E '^COMPOSE_PROJECT_NAME=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"'"'")
    COMPOSE_PROJECT="${COMPOSE_PROJECT:-$(basename "$PROJECT_DIR")}"
fi
COMPOSE_PROJECT=$(echo "$COMPOSE_PROJECT" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')
# Postfach-Speicher: Docker-Volume oder lokal eingehängter Ordner, aus dem Container gelesen
cid=$(docker compose ps -aq mail 2>/dev/null | head -1)
MAIL_VOL=
[ -n "$cid" ] && MAIL_VOL=$(docker inspect "$cid" --format \
    '{{range .Mounts}}{{if eq .Destination "/var/mail"}}{{if eq .Type "bind"}}{{.Source}}{{else}}{{.Name}}{{end}}{{end}}{{end}}' 2>/dev/null)
MAIL_VOL="${MAIL_VOL:-${COMPOSE_PROJECT}_mail_data}"

usage() { sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }
die()   { echo "Fehler: $*" >&2; exit 1; }

[ -f "$BACKUP_REPO/config" ] || die "kein restic-Repository in $BACKUP_REPO"
[ -r "$RESTIC_PASSWORD_FILE" ] || die "Passwortdatei $RESTIC_PASSWORD_FILE nicht lesbar"

restic_run() {
    docker run --rm -i --hostname mailserver \
        -e RESTIC_REPOSITORY=/repo -e RESTIC_PASSWORD_FILE=/run/restic-password \
        -v "$BACKUP_REPO":/repo:ro \
        -v "$RESTIC_PASSWORD_FILE":/run/restic-password:ro \
        -v mailserver-restic-cache:/root/.cache/restic \
        "${EXTRA[@]}" "$RESTIC_IMAGE" --no-lock "$@"
}
EXTRA=()

snap_args() {   # "latest" nur aus Sicherungen dieses Servers
    if [ "$1" = latest ]; then echo "latest --host mailserver --tag mailserver"; else echo "$1"; fi
}

[ $# -ge 1 ] || usage
case "$1" in
    -h|--help) usage ;;
    list)
        restic_run snapshots --tag mailserver; exit $? ;;
    folders)
        [ $# -ge 2 ] || usage
        ADDR=$(echo "$2" | tr '[:upper:]' '[:lower:]'); SNAP="${3:-latest}"
        BASE="/backup-src/volumes/mail_data/${ADDR#*@}/${ADDR%@*}/Maildir"
        # shellcheck disable=SC2046
        restic_run ls $(snap_args "$SNAP") "$BASE" 2>/dev/null \
            | grep -E "^$BASE/\.[^/]+$" | sed "s#^$BASE/\.##; s#\.#/#g" | sort \
            | { echo "INBOX"; cat; }
        exit 0 ;;
esac

ADDR=$(echo "$1" | tr '[:upper:]' '[:lower:]')
[[ "$ADDR" =~ ^[a-z0-9._%+-]+@[a-z0-9.-]+$ ]] || die "ungültige Adresse: $1"
FOLDER="${2:--}"
SNAP="${3:-latest}"
DOMAIN="${ADDR#*@}"; LOCAL="${ADDR%@*}"
SRC="/backup-src/volumes/mail_data/$DOMAIN/$LOCAL/Maildir"
TS=$(date +%Y%m%d-%H%M%S)
TARGET_NAME="Wiederhergestellt-$(date +%F_%H%M)"

if [ "${MAIL_VOL:0:1}" = / ]; then
    [ -d "$MAIL_VOL" ] || die "Ordner $MAIL_VOL nicht gefunden"
else
    docker volume inspect "$MAIL_VOL" >/dev/null 2>&1 || die "Volume $MAIL_VOL nicht gefunden (COMPOSE_PROJECT prüfen)"
fi
docker compose exec -T mail doveadm user "$ADDR" >/dev/null 2>&1 \
    || die "$ADDR ist kein aktives Postfach (zum Zurückholen muss es in LDAP existieren)"

# nicht parallel zu einem laufenden Backup
exec 9>/run/mailserver-backup.lock
flock -w 600 9 || die "Backup läuft noch – später erneut versuchen"

TMP="/var/mail/.restore/$TS"
MD="$TMP$SRC"
cleanup() { docker compose exec -T mail rm -rf "$TMP" >/dev/null 2>&1; }
trap cleanup EXIT

echo "Hole $SRC aus Stand $SNAP …"
EXTRA=(-v "$MAIL_VOL":/restore-target)
# shellcheck disable=SC2046
restic_run restore $(snap_args "$SNAP") --target "/restore-target/.restore/$TS" --include "$SRC" \
    || die "restic restore fehlgeschlagen"

docker compose exec -T mail test -d "$MD" \
    || die "Postfach $ADDR ist in diesem Stand nicht enthalten (tools/restore-mail.sh list)"
# restic legt die Zwischenordner als root mit 0700 an – Dovecot (vmail) muss hinein
docker compose exec -T mail sh -c 'chown 5000:5000 /var/mail/.restore && chmod 750 /var/mail/.restore && chown -R 5000:5000 "$1"' _ "$TMP" \
    || die "Rechte für $TMP konnten nicht gesetzt werden"

if [ "$FOLDER" = "-" ]; then
    QUERY=(all)
    echo "Importiere das ganze Postfach nach \"$TARGET_NAME\" …"
else
    # im Maildir der Sicherung ist "." der Trenner für Unterordner (Projekte/2025 -> Projekte.2025)
    if [[ "$FOLDER" == */* ]]; then
        # Unterordner: je nach Trennzeichen der Quelle "a/b" oder "a.b"
        QUERY=(OR mailbox "$FOLDER" mailbox "${FOLDER//\//.}")
    else
        QUERY=(mailbox "$FOLDER")
    fi
    echo "Importiere Ordner \"$FOLDER\" nach \"$TARGET_NAME/$FOLDER\" …"
fi

# Quelle nur lesend mit Indizes im Speicher; Ziel ist ein neuer Unterordner
# Dovecot 2.4: Quelle als mail_driver:mail_path, Indizes nur im Speicher
docker compose exec -T mail doveadm import -s -u "$ADDR" -p mail_index_path=MEMORY \
    "maildir:$MD" "$TARGET_NAME" "${QUERY[@]}" \
    || die "doveadm import fehlgeschlagen"

COUNT=$(docker compose exec -T mail doveadm search -u "$ADDR" mailbox "$TARGET_NAME*" 2>/dev/null | wc -l)
echo "Fertig: $COUNT Mails in \"$TARGET_NAME\" bei $ADDR."
echo "Der Benutzer kann sie dort prüfen und zurückverschieben; den Ordner danach löschen."
