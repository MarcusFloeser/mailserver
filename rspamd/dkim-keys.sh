#!/bin/sh
# Legt für jede Domain aus der Konfigurationsdatenbank einen DKIM-Schlüssel an,
# sobald sie in der Weboberfläche hinzugefügt wird (Prüfung jede Minute).
#   privater Schlüssel:  /var/lib/rspamd/dkim/<domain>.<selector>.key   (nur rspamd)
#   DNS-Eintrag:         /dkim-public/<domain>.<selector>.txt            (für die Weboberfläche)

SEL="${DKIM_SELECTOR:-mail}"
KEYS=/var/lib/rspamd/dkim
PUB=/dkim-public
DB="file:/data/config/mail.db?immutable=1"

log() { echo "[dkim] $*"; }

mkdir -p "$KEYS" "$PUB"
chown _rspamd:_rspamd "$KEYS"
chmod 750 "$KEYS"

log "Überwachung gestartet (Selector $SEL)"
last_err=""
while true; do
    if [ ! -f /data/config/mail.db ]; then
        err="Konfigurationsdatenbank /data/config/mail.db nicht gefunden (Volume config_db eingebunden?)"
    elif ! domains=$(sqlite3 "$DB" "SELECT name FROM domains" 2>&1); then
        err="Domainliste nicht lesbar: $domains"
    else
        err=""
        for d in $domains; do
            key="$KEYS/$d.$SEL.key"
            if [ ! -f "$key" ]; then
                if out=$(rspamadm dkim_keygen -b 2048 -s "$SEL" -d "$d" -k "$key" 2>&1) && [ -s "$key" ]; then
                    printf '%s\n' "$out" > "$PUB/$d.$SEL.txt"
                    chown _rspamd:_rspamd "$key"
                    chmod 640 "$key"
                    log "Schlüssel für $d angelegt"
                else
                    rm -f "$key"
                    log "FEHLER beim Erzeugen für $d: $out"
                fi
            elif [ ! -f "$PUB/$d.$SEL.txt" ]; then
                # DNS-Eintrag fehlt (z. B. Volume neu) -> aus dem Schlüssel neu erzeugen
                p=$(openssl pkey -in "$key" -pubout 2>/dev/null | grep -v '^-----' | tr -d '\n')
                [ -n "$p" ] && echo "$SEL._domainkey IN TXT ( \"v=DKIM1; k=rsa; \" \"p=$p\" ) ;" > "$PUB/$d.$SEL.txt"
            fi
        done
    fi
    # Fehler nur bei Änderung melden, nicht jede Minute
    if [ -n "$err" ] && [ "$err" != "$last_err" ]; then log "FEHLER: $err"; fi
    last_err="$err"
    sleep 60
done
