#!/bin/bash
# Übernimmt Postfächer per IMAP von mailcow (funktioniert auch mit mail_crypt-
# verschlüsselten Mails). Läuft auf dem NEUEN Mail-Host im Projektverzeichnis.
#
# Voraussetzungen in mailcow (mailcow.conf), danach dort "docker compose up -d":
#   DOVECOT_MASTER_USER=migration
#   DOVECOT_MASTER_PASS=<langes-passwort>
#   (leer = mailcow erzeugt bei jedem Start zufällige Werte, die man nicht kennt)
#
# Aufruf:
#   export MAILCOW_HOST=mail.alt.example     # IMAP-Server von mailcow
#   export MASTER_USER=migration
#   export MASTER_PASS='…'
#   ./tools/migrate-from-mailcow.sh --test anna@example.com     # nur Ordnerliste holen
#   ./tools/migrate-from-mailcow.sh anna@example.com hans@example.com
#   ./tools/migrate-from-mailcow.sh < postfaecher.txt            # eine Adresse pro Zeile
#
# Mehrfach ausführbar: weitere Läufe übertragen nur noch Änderungen.
# Zwei Modi:
#   (Standard)  backup: macht das neue Postfach IDENTISCH zu mailcow – für die
#               Vorab-Übernahme VOR der Umstellung des MX. Löscht im neuen Postfach,
#               was es auf mailcow nicht gibt!
#   --merge     sync -1: holt nur Neues von mailcow dazu, löscht im neuen Postfach
#               nichts – für den letzten Abgleich NACH der Umstellung des MX.
#   ./tools/migrate-from-mailcow.sh --merge < postfaecher.txt

set -uo pipefail

: "${MAILCOW_HOST:?MAILCOW_HOST setzen}"
: "${MASTER_USER:?MASTER_USER setzen}"
: "${MASTER_PASS:?MASTER_PASS setzen}"
MAILCOW_PORT="${MAILCOW_PORT:-993}"
SSL_VERIFY="${SSL_VERIFY:-no}"          # yes, wenn mailcow ein gültiges Zertifikat hat

cd "$(dirname "$0")/.." || exit 1

TEST=0
MODE=backup
case "${1:-}" in
    --test)  TEST=1; shift ;;
    --merge) MODE=merge; shift ;;
esac

if [ $# -gt 0 ]; then
    USERS=("$@")
else
    mapfile -t USERS < <(grep -v '^\s*#' | grep -v '^\s*$')
fi
[ ${#USERS[@]} -gt 0 ] || { echo "Keine Postfächer angegeben." >&2; exit 1; }

imapc_opts() {
    local user="$1"
    printf '%s\n' \
        -o "imapc_host=$MAILCOW_HOST" \
        -o "imapc_port=$MAILCOW_PORT" \
        -o "imapc_ssl=imaps" \
        -o "imapc_ssl_verify=$SSL_VERIFY" \
        -o "imapc_user=${user}*${MASTER_USER}" \
        -o "imapc_password=$MASTER_PASS" \
        -o "imapc_features=rfc822.size fetch-headers" \
        -o "mail_prefetch_count=20"
}

# ---------------------------------------------------------------- Fortschritt
ISTTY=0; [ -t 1 ] && ISTTY=1
# Summe aus "doveadm mailbox status 'messages vsize'" -> "<mails> <bytes>"
sum_status() {
    awk '{for (i = 1; i <= NF; i++) { split($i, a, "=");
          if (a[1] == "messages") m += a[2]; if (a[1] == "vsize") v += a[2] } }
         END { printf "%d %d\n", m, v }'
}
src_totals() {   # Größe auf mailcow
    docker compose exec -T mail doveadm "${OPTS[@]}" -o mail_location=imapc: \
        mailbox status -u "$1" 'messages vsize' '*' 2>/dev/null </dev/null | sum_status
}
dst_totals() {   # Größe im neuen Postfach
    docker compose exec -T mail doveadm mailbox status -u "$1" 'messages vsize' '*' 2>/dev/null </dev/null | sum_status
}
hsize() { awk -v b="$1" 'BEGIN { if (b >= 1073741824) printf "%.1f GB", b/1073741824;
                                 else printf "%.0f MB", b/1048576 }'; }
hdur()  { printf '%d:%02d:%02d' $(($1 / 3600)) $(($1 % 3600 / 60)) $(($1 % 60)); }

# läuft im Hintergrund, solange dsync arbeitet
progress_loop() {
    local u="$1" tm="$2" tb="$3" start="$4" n=0 m v pct line
    while sleep 10; do
        n=$((n + 1))
        read -r m v < <(dst_totals "$u")
        if [ "${tm:-0}" -gt 0 ]; then
            pct=$(( m * 100 / tm )); [ $pct -gt 100 ] && pct=100
        else
            pct=0
        fi
        line=$(printf '%3d %%  %s / %s Mails  %s / %s  (%s)' "$pct" "$m" "$tm" \
               "$(hsize "$v")" "$(hsize "$tb")" "$(hdur $(( $(date +%s) - start )))")
        if [ $ISTTY = 1 ]; then
            printf '\r\033[K   %s' "$line"
        elif [ $((n % 6)) = 0 ]; then          # ohne Terminal (Log-Datei): jede Minute
            echo "   $line"
        fi
    done
}
TICKER=
stop_ticker() {
    [ -n "$TICKER" ] || return 0
    kill "$TICKER" 2>/dev/null; wait "$TICKER" 2>/dev/null
    TICKER=
    [ $ISTTY = 1 ] && printf '\r\033[K'
    return 0
}
trap stop_ticker EXIT
trap 'stop_ticker; echo; echo "Abgebrochen." >&2; exit 130' INT TERM

run_dsync() {   # dsync mit Fortschrittsanzeige; Ausgabe zusätzlich nach $LOGF
    local u="$1"; shift
    progress_loop "$u" "$SRC_M" "$SRC_B" "$T_USER" &
    TICKER=$!
    docker compose exec -T mail doveadm "${OPTS[@]}" "$@" -u "$u" imapc: 2>&1 </dev/null \
        | while IFS= read -r l; do [ $ISTTY = 1 ] && printf '\r\033[K'; echo "$l"; done | tee -a "$LOGF"
    local r=${PIPESTATUS[0]}
    stop_ticker
    return "$r"
}

# ---------------------------------------------------------------- Übernahme
ok=0; failed=(); N=${#USERS[@]}; I=0; T_ALL=$(date +%s)
for u in "${USERS[@]}"; do
    u="$(echo "$u" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
    I=$((I + 1))
    mapfile -t OPTS < <(imapc_opts "$u")

    if [ $TEST = 1 ]; then
        echo "== [$I/$N] $u: Ordner auf mailcow"
        docker compose exec -T mail doveadm "${OPTS[@]}" -o mail_location=imapc: \
            mailbox status -u "$u" 'messages vsize' '*' || failed+=("$u")
        continue
    fi

    if [ "$MODE" = merge ]; then
        echo "== [$I/$N] $u: führe zusammen (nur Neues, nichts löschen) …  ($(date +%H:%M:%S))"
        DSYNC=(sync -1 -R)
    else
        echo "== [$I/$N] $u: übertrage (Ziel = Kopie der Quelle) …  ($(date +%H:%M:%S))"
        DSYNC=(backup -R)
    fi
    T_USER=$(date +%s)
    read -r SRC_M SRC_B < <(src_totals "$u")
    echo "   auf mailcow: ${SRC_M:-?} Mails, $(hsize "${SRC_B:-0}")"

    LOGF=$(mktemp)
    run_dsync "$u" "${DSYNC[@]}"
    rc=$?
    # Das neue Postfach hat schon einen INBOX (Login, Zustellung oder Belegungsanzeige der
    # Weboberfläche legen ihn an) mit anderer Kennung als mailcow. "backup" würde ihn
    # löschen und neu anlegen wollen, was bei INBOX nicht geht. Ein einmaliger "sync -1"
    # übernimmt die Kennung von mailcow (ohne etwas zu löschen), danach klappt "backup".
    if [ "$rc" != 0 ] && [ "$MODE" = backup ] && grep -q "INBOX can't be deleted" "$LOGF"; then
        echo "   INBOX existiert schon im neuen Postfach – gleiche einmalig per sync -1 ab …"
        if run_dsync "$u" sync -1 -R; then
            echo "   wiederhole backup …"
            run_dsync "$u" "${DSYNC[@]}"
            rc=$?
        fi
    fi
    rm -f "$LOGF"
    DUR=$(hdur $(( $(date +%s) - T_USER )))
    if [ "$rc" = 0 ]; then
        # Abos kommen über IMAP nicht immer mit – alle Ordner abonnieren, sonst zeigen
        # Mailprogramme sie nicht an
        docker compose exec -T mail sh -c 'doveadm mailbox list -u "$1" | while IFS= read -r m; do
            doveadm mailbox subscribe -u "$1" "$m"; done' _ "$u" || true
        docker compose exec -T mail doveadm quota recalc -u "$u" >/dev/null 2>&1 || true
        read -r DM DB < <(dst_totals "$u")
        echo "   fertig in $DUR: $DM Mails, $(hsize "$DB")"
        ok=$((ok + 1))
    else
        echo "   FEHLER bei $u (nach $DUR)" >&2
        failed+=("$u")
    fi
    if [ "$I" -lt "$N" ]; then
        EL=$(( $(date +%s) - T_ALL ))
        echo "   gesamt: $I von $N erledigt, bisher $(hdur $EL), Rest ca. $(hdur $(( EL * (N - I) / I )))"
    fi
done

echo
echo "Erfolgreich: $ok von $N  (Dauer $(hdur $(( $(date +%s) - T_ALL ))))"
if [ ${#failed[@]} -gt 0 ]; then
    echo "Fehlgeschlagen: ${failed[*]}" >&2
    exit 1
fi
