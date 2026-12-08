#!/bin/bash
set -euo pipefail

log() { echo "[entrypoint] $*"; }

for v in MAIL_HOSTNAME DOVEADM_API_KEY LDAP_URI LDAP_BASE_DN LDAP_BIND_DN LDAP_BIND_PW LDAP_USER_FILTER; do
    if [ -z "${!v:-}" ]; then echo "FEHLER: Variable $v ist nicht gesetzt" >&2; exit 1; fi
done
export LDAP_MAIL_ATTR="${LDAP_MAIL_ATTR:-mail}"
export MESSAGE_SIZE_LIMIT="${MESSAGE_SIZE_LIMIT:-52428800}"
export TLS_MODE="${TLS_MODE:-caddy}"
export INET_PROTOCOLS="${INET_PROTOCOLS:-ipv4}"
export QUOTA_DEFAULT_MB="${QUOTA_DEFAULT_MB:-5120}"
# Zufallswert für die Dovecot Auth Policy (wird bei jedem Start neu erzeugt)
export AUTH_POLICY_NONCE="$(openssl rand -hex 16)"

# Filter je Dienst: Postfix nutzt %s, Dovecot 2.4 %{user}
export LDAP_FILTER_POSTFIX="$LDAP_USER_FILTER"
export LDAP_FILTER_DOVECOT="${LDAP_USER_FILTER//%s/%\{user\}}"

# Bind-Passwort für Dovecot in "…": \ und " maskiert, %{ als %%{ (sonst Variable)
LDAP_BIND_PW_QUOTED="${LDAP_BIND_PW//\\/\\\\}"
LDAP_BIND_PW_QUOTED="${LDAP_BIND_PW_QUOTED//\"/\\\"}"
export LDAP_BIND_PW_QUOTED="${LDAP_BIND_PW_QUOTED//%\{/%%\{}"

# Zertifikatsprüfung für ldaps:// – Standard: System-CAs (z. B. Let's Encrypt).
# Eigene CA: Datei nach ./certs legen und LDAP_CA_FILE=/ext-certs/<datei> setzen.
export LDAP_CA_FILE="${LDAP_CA_FILE:-/etc/ssl/certs/ca-certificates.crt}"
case "${LDAP_TLS_VERIFY:-yes}" in
    no|false|0) export LDAP_TLS_REQCERT=allow LDAP_TLS_REQCERT_POSTFIX=no LDAP_TLS_VERIFY_DOVECOT=no
                log "WARNUNG: LDAP-Zertifikat wird NICHT geprüft (LDAP_TLS_VERIFY=no)" ;;
    *)          export LDAP_TLS_REQCERT=demand LDAP_TLS_REQCERT_POSTFIX=yes LDAP_TLS_VERIFY_DOVECOT=yes ;;
esac
if [ ! -r "$LDAP_CA_FILE" ]; then
    log "WARNUNG: LDAP_CA_FILE $LDAP_CA_FILE nicht lesbar"
fi

# Verteiler aus LDAP (leerer Filter = aus)
export LDAP_ALIAS_FILTER="${LDAP_ALIAS_FILTER-(&(cn=%s)(mail=*))}"
export LDAP_ALIAS_BASE_DN="${LDAP_ALIAS_BASE_DN:-$LDAP_BASE_DN}"
if [ -n "$LDAP_ALIAS_FILTER" ]; then
    export LDAP_ALIAS_MAP=", ldap:/etc/postfix/maps/ldap-aliases.cf"
else
    export LDAP_ALIAS_MAP=""
fi


# --------------------------------------------------------------- Zertifikate
mkdir -p /certs
if [ "$TLS_MODE" = "selfsigned" ]; then
    if [ ! -f /certs/fullchain.pem ]; then
        log "Erzeuge selbstsigniertes Zertifikat für $MAIL_HOSTNAME"
        # Wird im Volume mail_certs gespeichert und bleibt so über Neustarts
        # und Rebuilds erhalten. subjectAltName ist für heutige Clients Pflicht.
        openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
            -subj "/CN=$MAIL_HOSTNAME" -addext "subjectAltName=DNS:$MAIL_HOSTNAME" \
            -keyout /certs/privkey.pem -out /certs/fullchain.pem 2>/dev/null
    fi
else
    log "Warte auf Zertifikat für $MAIL_HOSTNAME (TLS_MODE=$TLS_MODE) ..."
    # Erfolg der Übernahme prüfen, nicht nur ob /certs etwas enthält: im Volume
    # kann noch ein altes (z. B. selbstsigniertes) Zertifikat liegen.
    got_cert=0
    for i in $(seq 1 120); do
        if /usr/local/bin/cert-watch.sh --once; then got_cert=1; break; fi
        [ "$i" = 1 ] && [ "$TLS_MODE" = "files" ] && \
            log "Noch keine Zertifikatsdateien in /ext-certs gefunden (Inhalt: $(ls -A /ext-certs 2>/dev/null | tr '\n' ' '))"
        sleep 5
    done
    if [ "$got_cert" != 1 ]; then
        echo "FEHLER: Kein Zertifikat übernommen. TLS_MODE=caddy: läuft Caddy, stimmen DNS/Port 80?" >&2
        echo "        TLS_MODE=files: liegen fullchain.pem + privkey.pem in EXT_CERT_DIR (Container: /ext-certs)?" >&2
        echo "        Oder TLS_CERT_FILE / TLS_KEY_FILE setzen." >&2
        exit 1
    fi
fi
log "Zertifikat: $(openssl x509 -in /certs/fullchain.pem -noout -subject -enddate | tr '\n' ' ')"
log "  gilt für: $(openssl x509 -in /certs/fullchain.pem -noout -ext subjectAltName 2>/dev/null | tail -n +2 | tr -d ' ')"
chmod 600 /certs/privkey.pem

# --------------------------------------------------------------- Templates
VARS='${MAIL_HOSTNAME} ${LDAP_URI} ${LDAP_BASE_DN} ${LDAP_BIND_DN} ${LDAP_BIND_PW} ${LDAP_BIND_PW_QUOTED} ${LDAP_CA_FILE} ${LDAP_TLS_REQCERT} ${LDAP_TLS_REQCERT_POSTFIX} ${LDAP_TLS_VERIFY_DOVECOT} ${LDAP_MAIL_ATTR} ${LDAP_FILTER_POSTFIX} ${LDAP_FILTER_DOVECOT} ${MESSAGE_SIZE_LIMIT} ${INET_PROTOCOLS} ${QUOTA_DEFAULT_MB} ${DOVEADM_API_KEY} ${AUTH_POLICY_NONCE} ${LDAP_ALIAS_FILTER} ${LDAP_ALIAS_BASE_DN} ${LDAP_ALIAS_MAP}'

render() { envsubst "$VARS" < "$1" > "$2"; }

mkdir -p /etc/postfix/maps
render /templates/postfix/main.cf               /etc/postfix/main.cf
cp     /templates/postfix/master.cf             /etc/postfix/master.cf
render /templates/postfix/ldap-mailboxes.cf     /etc/postfix/maps/ldap-mailboxes.cf
render /templates/postfix/ldap-aliases.cf       /etc/postfix/maps/ldap-aliases.cf
cp     /templates/postfix/sqlite-domains.cf     /etc/postfix/maps/sqlite-domains.cf
cp     /templates/postfix/sqlite-aliases.cf     /etc/postfix/maps/sqlite-aliases.cf
cp     /templates/postfix/sqlite-senders.cf     /etc/postfix/maps/sqlite-senders.cf
chown root:postfix /etc/postfix/maps/*.cf
chmod 640 /etc/postfix/maps/*.cf

# --------------------------------------------------------------- Relay (Smarthost)
# Ausgehende Mails über einen Relay-Dienst statt direkt (z. B. wenn der Provider
# Port 25 sperrt oder die IP dynamisch ist). RELAYHOST z. B. [smtp-relay.brevo.com]:587
rm -f /etc/postfix/sasl_passwd
if [ -n "${RELAYHOST:-}" ]; then
    {
        echo ""
        echo "# ---------------------------------------------------------------- Relay (aus .env)"
        echo "relayhost = ${RELAYHOST}"
        echo "smtp_tls_security_level = encrypt"
        case "$RELAYHOST" in
            *:465) echo "smtp_tls_wrappermode = yes" ;;
        esac
        if [ -n "${RELAY_USER:-}" ]; then
            echo "smtp_sasl_auth_enable = yes"
            echo "smtp_sasl_password_maps = texthash:/etc/postfix/sasl_passwd"
            echo "smtp_sasl_security_options = noanonymous"
            echo "smtp_sasl_tls_security_options = noanonymous"
        fi
    } >> /etc/postfix/main.cf
    if [ -n "${RELAY_USER:-}" ]; then
        printf '%s %s:%s\n' "$RELAYHOST" "$RELAY_USER" "${RELAY_PASSWORD:-}" > /etc/postfix/sasl_passwd
        chmod 600 /etc/postfix/sasl_passwd
    fi
    log "Ausgehende Mails über Relay $RELAYHOST${RELAY_USER:+ (Anmeldung als $RELAY_USER)}"
else
    log "Ausgehende Mails direkt (Port 25)"
fi

# Dovecot 2.4: alles in einer Datei (enthält das LDAP-Bind-Passwort -> nur root)
rm -f /etc/dovecot/conf.d/*.conf /etc/dovecot/dovecot-*.conf.ext 2>/dev/null || true
render /templates/dovecot/dovecot.conf /etc/dovecot/dovecot.conf
chmod 600 /etc/dovecot/dovecot.conf
# Admin-Zugriff auf fremde Postfächer (MASTER_LOGIN=true): Anmeldung als
#   <postfach>*<admin-adresse>  mit dem LDAP-Passwort des Admins.
# Nur Adressen aus ADMIN_USERS; die Sperre (auth-policy.py) erlaubt das nur für IMAP und ManageSieve.
case "${MASTER_LOGIN:-false}" in
  1|true|yes|on)
    adm=""
    for a in ${ADMIN_USERS//,/ }; do
        a="$(echo "$a" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')"
        [ -n "$a" ] && adm="${adm}(${LDAP_MAIL_ATTR}=${a})"
    done
    if [ -n "$adm" ]; then
        cat >> /etc/dovecot/dovecot.conf <<MASTEREOF

# ---------------------------------------------------------------- Admin-Zugriff (MASTER_LOGIN)
auth_master_user_separator = *
passdb admin-master {
  driver = ldap
  master = yes
  # volle Namen nötig: Kurzformen gelten nur, wenn der Block "ldap" heißt
  passdb_ldap_bind = yes
  passdb_ldap_filter = (&${LDAP_FILTER_DOVECOT}(|${adm}))
}
MASTEREOF
        echo "Admin-Zugriff auf Postfächer aktiv für: ${ADMIN_USERS}"
    fi ;;
esac
if ! doveconf -n >/dev/null 2>/tmp/doveconf.err; then
    echo "FEHLER in der Dovecot-Konfiguration:" >&2; cat /tmp/doveconf.err >&2; exit 1
fi

# Globale Sieve-Skripte (Spam -> Junk, Lernen) vorkompilieren; Dovecot darf
# zur Laufzeit nicht in /etc/dovecot/sieve schreiben
mkdir -p /etc/dovecot/sieve
cp /templates/sieve/*.sieve /etc/dovecot/sieve/
cp /templates/sieve/rspamd-learn.sh /etc/dovecot/sieve/rspamd-learn.sh
printf '%s' "${RSPAMD_PASSWORD:-}" > /etc/dovecot/sieve/rspamd.pw
chown root:vmail /etc/dovecot/sieve/rspamd-learn.sh /etc/dovecot/sieve/rspamd.pw
chmod 750 /etc/dovecot/sieve/rspamd-learn.sh
chmod 640 /etc/dovecot/sieve/rspamd.pw
for f in /etc/dovecot/sieve/*.sieve; do
    sievec "$f" || log "WARNUNG: $f ließ sich nicht kompilieren"
done

# --------------------------------------------------------------- Rechte / DB
mkdir -p /var/mail
chown vmail:vmail /var/mail
postfix set-permissions >/dev/null 2>&1 || true

log "Warte auf Konfigurationsdatenbank (wird von der Admin-Oberfläche angelegt) ..."
for i in $(seq 1 60); do
    [ -f /data/config/mail.db ] && break
    sleep 2
done
[ -f /data/config/mail.db ] || { echo "FEHLER: /data/config/mail.db fehlt" >&2; exit 1; }

postfix check || true
log "Start."
exec "$@"
