#!/bin/sh
# Wird von Dovecot (IMAPSieve) mit der Mail auf stdin aufgerufen.
#   $1 = spam | ham,  $2 = Benutzer
# Passwort der rspamd-Weboberfläche: legt der Container beim Start ab.
PW=$(cat /etc/dovecot/sieve/rspamd.pw 2>/dev/null)
exec /usr/bin/curl -s -o /dev/null --max-time 30 \
    -H "Password: $PW" \
    -H "Deliver-To: $2" \
    --data-binary @- "http://rspamd:11334/learn$1"
