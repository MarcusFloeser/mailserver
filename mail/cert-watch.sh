#!/bin/bash
# Übernimmt das Zertifikat (von Caddy oder aus Dateien, z. B. certbot/nginx)
# und lädt Postfix/Dovecot neu, sobald es erneuert wurde.
#   --once : nur einmal kopieren (Exit 1, wenn noch kein Zertifikat da ist)

[ "${TLS_MODE:-caddy}" = "selfsigned" ] && { [ "${1:-}" = "--once" ] && exit 0; exec sleep infinity; }

sync_cert() {
    local crt key
    if [ "${TLS_MODE:-caddy}" = "files" ]; then
        # Standard: certbot-Struktur (live/<host>/…) oder direkt im Verzeichnis
        # (so legt nginx/certbot-deploy-hook.sh die Dateien ab)
        local base="/ext-certs/live/${MAIL_HOSTNAME}"
        [ -f "$base/fullchain.pem" ] || base="/ext-certs"
        crt="${TLS_CERT_FILE:-$base/fullchain.pem}"
        key="${TLS_KEY_FILE:-$base/privkey.pem}"
    else
        crt=$(find /caddy-data/caddy/certificates -type f -name "${MAIL_HOSTNAME}.crt" 2>/dev/null | head -n1)
        [ -n "$crt" ] || return 1
        key="${crt%.crt}.key"
    fi
    [ -f "$crt" ] && [ -f "$key" ] || return 1

    if ! cmp -s "$crt" /certs/fullchain.pem 2>/dev/null; then
        install -m 644 "$crt" /certs/fullchain.pem
        install -m 600 "$key" /certs/privkey.pem
        echo "[cert-watch] Zertifikat aktualisiert"
        return 2
    fi
    return 0
}

if [ "${1:-}" = "--once" ]; then
    sync_cert; rc=$?
    [ $rc -eq 1 ] && exit 1 || exit 0
fi

while true; do
    sleep 21600   # alle 6 Stunden
    sync_cert
    if [ $? -eq 2 ]; then
        postfix reload || true
        doveadm reload || true
    fi
done
