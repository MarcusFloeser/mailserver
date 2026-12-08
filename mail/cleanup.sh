#!/bin/bash
# Leert Papierkorb und Spam-Ordner aller Postfächer: Mails, die länger als TRASH_DAYS bzw.
# JUNK_DAYS Tage im Ordner liegen, werden endgültig gelöscht. Läuft täglich um CLEANUP_TIME.
#   --now     sofort einmal ausführen (z. B. docker compose exec mail cleanup.sh --now)
#   --dry-run nur zählen, nichts löschen
#   --now 10mins / --dry-run 10mins   zum Testen: statt der Tage aus der .env gilt dieses
#                                     Alter (z. B. 10mins, 2hours) für Papierkorb und Spam

TRASH_DAYS="${TRASH_DAYS:-30}"
JUNK_DAYS="${JUNK_DAYS:-30}"
TRASH_FOLDERS="${TRASH_FOLDERS:-Trash}"
JUNK_FOLDERS="${JUNK_FOLDERS:-Junk}"
CLEANUP_TIME="${CLEANUP_TIME:-03:30}"

log() { echo "[cleanup] $*"; }

# Alter für doveadm: reine Zahl = Tage, sonst so übernehmen (10mins, 2hours, 1weeks)
age() {
    if [[ "$1" =~ ^[0-9]+$ ]]; then echo "${1}d"
    elif [[ "$1" =~ ^[0-9]+[a-z]+$ ]]; then echo "$1"
    fi
}
active() { case "$1" in ''|0|*[!0-9a-z]*) return 1;; *) [ -n "$(age "$1")" ];; esac; }

# alle Postfächer: Verzeichnisse /var/mail/<domain>/<name>/Maildir
mailboxes() {
    for d in /var/mail/*/*/Maildir; do
        [ -d "$d" ] || continue
        local rel=${d#/var/mail/}; local dom=${rel%%/*}; local rest=${rel#*/}; local loc=${rest%%/*}
        case "$dom" in .*) continue ;; esac          # .restore u. Ä.
        echo "$loc@$dom"
    done
}

# expunge <user> <tage> <ordnerliste> <art> <dry>
expunge() {
    local u="$1" days="$2" folders="$3" what="$4" dry="$5" f n total=0
    active "$days" || return 0
    IFS=',' read -ra list <<<"$folders"
    for f in "${list[@]}"; do
        f=$(echo "$f" | sed 's/^ *//; s/ *$//')
        [ -n "$f" ] || continue
        n=$(doveadm search -u "$u" mailbox "$f" savedbefore "$(age "$days")" </dev/null 2>/dev/null | wc -l)
        [ "$n" -gt 0 ] || continue
        if [ "$dry" != 1 ]; then
            doveadm expunge -u "$u" mailbox "$f" savedbefore "$(age "$days")" </dev/null >&2 \
                || { log "$u: $f – Fehler beim Löschen" >&2; continue; }
        fi
        total=$((total + n))
    done
    [ $total -gt 0 ] && echo "$total"
    return 0
}

run_once() {
    local dry="${1:-0}" u t j sum_t=0 sum_j=0 boxes=0
    local tt="älter als $(age "$TRASH_DAYS")" jt="älter als $(age "$JUNK_DAYS")"
    active "$TRASH_DAYS" || tt="aus"
    active "$JUNK_DAYS" || jt="aus"
    log "Start: Papierkorb $tt, Spam $jt$([ "$dry" = 1 ] && echo ' (nur zählen)')"
    while read -r u; do
        # nur aktive Postfächer (verwaiste ohne LDAP-Eintrag überspringen)
        doveadm user "$u" </dev/null >/dev/null 2>&1 || continue
        boxes=$((boxes + 1))
        t=$(expunge "$u" "$TRASH_DAYS" "$TRASH_FOLDERS" trash "$dry")
        j=$(expunge "$u" "$JUNK_DAYS" "$JUNK_FOLDERS" junk "$dry")
        if [ -n "$t$j" ]; then
            log "$u: Papierkorb ${t:-0}, Spam ${j:-0}"
            sum_t=$((sum_t + ${t:-0})); sum_j=$((sum_j + ${j:-0}))
            [ "$dry" = 1 ] || doveadm quota recalc -u "$u" </dev/null >/dev/null 2>&1
        fi
    done < <(mailboxes)
    log "Fertig: $boxes Postfächer, $([ "$dry" = 1 ] && echo 'würde löschen' || echo 'gelöscht'): Papierkorb $sum_t, Spam $sum_j Mails"
}

case "${1:-}" in
    --now|--dry-run)
        if [ -n "${2:-}" ]; then
            active "$2" || { echo "Ungültiges Alter: $2 (z. B. 10mins, 2hours, 3)" >&2; exit 1; }
            TRASH_DAYS="$2"; JUNK_DAYS="$2"
        fi
        [ "$1" = --now ] && run_once 0 || run_once 1
        exit 0 ;;
esac

if ! active "$TRASH_DAYS" && ! active "$JUNK_DAYS"; then
    log "TRASH_DAYS und JUNK_DAYS = 0 – automatisches Leeren aus"
    exec sleep infinity
fi
log "Papierkorb nach ${TRASH_DAYS} Tagen, Spam nach ${JUNK_DAYS} Tagen leeren – täglich um ${CLEANUP_TIME} (0 = aus)"

while true; do
    now=$(date +%s)
    next=$(date -d "today ${CLEANUP_TIME}" +%s 2>/dev/null) || { log "CLEANUP_TIME ungültig: ${CLEANUP_TIME}"; next=$(date -d "today 03:30" +%s); }
    [ "$next" -le "$now" ] && next=$(date -d "tomorrow ${CLEANUP_TIME}" +%s 2>/dev/null || echo $((now + 86400)))
    sleep $((next - now))
    run_once 0
done
