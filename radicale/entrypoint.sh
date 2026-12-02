#!/bin/sh
set -eu

# Radicale erwartet den Platzhalter {0} statt %s
FILTER=$(printf '%s' "$LDAP_USER_FILTER" | sed 's/%s/{0}/g')

CA_FILE="${LDAP_CA_FILE:-/etc/ssl/certs/ca-certificates.crt}"
case "${LDAP_TLS_VERIFY:-yes}" in
    no|false|0) VERIFY_MODE=NONE ;;
    *)          VERIFY_MODE=REQUIRED ;;
esac
# Standard-Kalender und -Adressbuch, die Radicale beim ersten Zugriff eines
# Benutzers automatisch anlegt (leerer Name = nicht anlegen)
PREDEFINED=$(python3 - <<'PY'
import json, os
cols = {}
cal = os.environ.get("DAV_DEFAULT_CALENDAR", "Kalender").strip()
book = os.environ.get("DAV_DEFAULT_ADDRESSBOOK", "Kontakte").strip()
if cal:
    cols["kalender"] = {"tag": "VCALENDAR", "D:displayname": cal,
                        "C:supported-calendar-component-set": "VEVENT,VJOURNAL,VTODO"}
if book:
    cols["kontakte"] = {"tag": "VADDRESSBOOK", "D:displayname": book}
# configparser: % verdoppeln
print(json.dumps(cols, ensure_ascii=False).replace("%", "%%") if cols else "")
PY
)

# configparser: % im Passwort verdoppeln
LDAP_BIND_PW=$(printf '%s' "$LDAP_BIND_PW" | sed 's/%/%%/g')

cat > /etc/radicale/config <<EOF
[server]
hosts = 0.0.0.0:5232

[auth]
type = ldap
ldap_uri = ${LDAP_URI}
ldap_base = ${LDAP_BASE_DN}
ldap_reader_dn = ${LDAP_BIND_DN}
ldap_secret = ${LDAP_BIND_PW}
ldap_filter = ${FILTER}
ldap_ssl_verify_mode = ${VERIFY_MODE}
ldap_ssl_ca_file = ${CA_FILE}
# Login = Mailadresse, immer kleingeschrieben
lc_username = True
realm = CalDAV/CardDAV

[rights]
# Jeder sieht nur seine eigenen Kalender/Adressbücher
type = owner_only

[storage]
filesystem_folder = /data/collections
${PREDEFINED:+predefined_collections = $PREDEFINED}

[web]
type = internal

[logging]
level = info
EOF
chown radicale:radicale /etc/radicale/config
chmod 600 /etc/radicale/config

# Volume gehört beim ersten Start oft root -> für radicale beschreibbar machen
mkdir -p /data/collections
chown radicale:radicale /data
[ "$(stat -c %u /data/collections)" = "5232" ] || chown -R radicale:radicale /data/collections

exec su-exec radicale python -m radicale --config /etc/radicale/config
