#!/bin/sh
set -eu

log() { echo "[rspamd-entrypoint] $*"; }

: "${RSPAMD_PASSWORD:?RSPAMD_PASSWORD ist nicht gesetzt}"
GREYLISTING="${GREYLISTING:-true}"
SPAM_REJECT="${SPAM_REJECT_SCORE:-15}"
SPAM_JUNK="${SPAM_JUNK_SCORE:-6}"
SPAM_GREYLIST="${SPAM_GREYLIST_SCORE:-4}"
DKIM_SELECTOR="${DKIM_SELECTOR:-mail}"
L=/etc/rspamd/local.d
mkdir -p "$L" /var/lib/rspamd /run/rspamd
chown -R _rspamd:_rspamd /var/lib/rspamd /run/rspamd

# Passwort der Weboberfläche als Hash ablegen (Klartext nur als Rückfall)
PW_HASH=$(rspamadm pbkdf -q -p "$RSPAMD_PASSWORD" </dev/null 2>/dev/null | grep '^\$2\$' || true)
[ -n "$PW_HASH" ] || PW_HASH="$RSPAMD_PASSWORD"

# ------------------------------------------------------------------ Worker
cat > "$L/worker-proxy.inc" <<EOF
# Milter für Postfix
bind_socket = "*:11332";
milter = yes;
timeout = 120s;
upstream "local" {
  default = yes;
  self_scan = yes;
}
EOF

cat > "$L/worker-controller.inc" <<EOF
# Weboberfläche + Lernen (aus Dovecot)
bind_socket = "*:11334";
password = "$PW_HASH";
enable_password = "$PW_HASH";
EOF

cat > "$L/worker-normal.inc" <<EOF
# Scannen übernimmt der Proxy (self_scan)
enabled = false;
EOF

cat > "$L/logging.inc" <<EOF
type = "console";
level = "notice";
EOF

# ------------------------------------------------------------------ Optionen
{
  # Nur localhost gilt als "intern" (rspamd-Standard wären alle privaten Netze;
  # dann würden Mails, die über Docker-NAT mit interner IP ankommen, nicht geprüft)
  echo 'local_addrs = ["127.0.0.0/8", "::1"];'
  if [ -n "${RSPAMD_DNS:-}" ]; then
    echo "dns {"
    echo "  nameserver = [$(echo "$RSPAMD_DNS" | tr -d ' ' | sed 's/[^,][^,]*/"&"/g')];"
    echo "}"
  fi
} > "$L/options.inc"

cat > "$L/redis.conf" <<EOF
servers = "${REDIS_HOST:-redis}:6379";
EOF

# ------------------------------------------------------------------ Bewertung
cat > "$L/actions.conf" <<EOF
# Punktgrenzen
reject = $SPAM_REJECT;        # ablehnen
add_header = $SPAM_JUNK;      # als Spam markieren -> Ordner Junk
greylist = $SPAM_GREYLIST;    # Greylisting (falls aktiv)
EOF

cat > "$L/classifier-bayes.conf" <<EOF
backend = "redis";
autolearn = true;
EOF

if [ "$GREYLISTING" = "true" ]; then
  cat > "$L/greylist.conf" <<EOF
enabled = true;
# Absender muss es nach 5 Minuten erneut versuchen
timeout = 5min;
# Bekannte Absender-Netze 7 Tage ohne Wartezeit
expire = 7d;
EOF
else
  echo "enabled = false;" > "$L/greylist.conf"
fi

cat > "$L/milter_headers.conf" <<EOF
# X-Spamd-Result: alle Merkmale mit Punkten (in Thunderbird: Quelltext anzeigen)
use = ["authentication-results", "x-spam-status", "x-spamd-bar", "x-spamd-result"];
# nur bei eingehenden Mails, nicht bei Mails der eigenen Benutzer nach außen
skip_local = true;
skip_authenticated = true;
authenticated_headers = ["authentication-results"];
EOF

# ------------------------------------------------------------------ Spamlisten
# Positiv-/Sperrliste aus der Weboberfläche (Admin schreibt die Map-Dateien ins gemeinsame
# Volume, rspamd lädt sie bei Änderungen selbst neu)
M=/data/config/rspamd
cat > "$L/multimap.conf" <<EOF
# --- Sperrliste: sofort ablehnen
SPAMLIST_BLACK_IP {
  type = "ip"; map = "file://$M/black_ip.map";
  prefilter = true; action = "reject"; message = "Absender gesperrt";
  description = "Sperrliste (IP)";
}
SPAMLIST_BLACK_FROM_ADDR {
  type = "header"; header = "From"; filter = "email:addr"; map = "file://$M/black_addr.map";
  prefilter = true; action = "reject"; message = "Absender gesperrt";
  description = "Sperrliste (Adresse im From)";
}
SPAMLIST_BLACK_ENV_ADDR {
  type = "from"; filter = "email:addr"; map = "file://$M/black_addr.map";
  prefilter = true; action = "reject"; message = "Absender gesperrt";
  description = "Sperrliste (Absender-Adresse SMTP)";
}
SPAMLIST_BLACK_FROM_DOM {
  type = "header"; header = "From"; filter = "email:domain"; map = "file://$M/black_domain.map"; glob = true;
  prefilter = true; action = "reject"; message = "Absender gesperrt";
  description = "Sperrliste (Domain im From)";
}
SPAMLIST_BLACK_ENV_DOM {
  type = "from"; filter = "email:domain"; map = "file://$M/black_domain.map"; glob = true;
  prefilter = true; action = "reject"; message = "Absender gesperrt";
  description = "Sperrliste (Absender-Domain SMTP)";
}

# --- Positivliste: IP immer, Adresse/Domain nur zusammen mit SPF oder DKIM (siehe composites)
SPAMLIST_WHITE_IP {
  type = "ip"; map = "file://$M/white_ip.map"; score = -20.0;
  description = "Positivliste (IP)";
}
SPAMLIST_WHITE_FROM_ADDR {
  type = "header"; header = "From"; filter = "email:addr"; map = "file://$M/white_addr.map"; score = -1.0;
  description = "Positivliste (Adresse im From)";
}
SPAMLIST_WHITE_ENV_ADDR {
  type = "from"; filter = "email:addr"; map = "file://$M/white_addr.map"; score = -1.0;
  description = "Positivliste (Absender-Adresse SMTP)";
}
SPAMLIST_WHITE_FROM_DOM {
  type = "header"; header = "From"; filter = "email:domain"; map = "file://$M/white_domain.map"; glob = true; score = -1.0;
  description = "Positivliste (Domain im From)";
}
SPAMLIST_WHITE_ENV_DOM {
  type = "from"; filter = "email:domain"; map = "file://$M/white_domain.map"; glob = true; score = -1.0;
  description = "Positivliste (Absender-Domain SMTP)";
}
EOF

cat > "$L/composites.conf" <<EOF
# Positivliste greift voll nur, wenn der Absender per SPF oder DKIM bestätigt ist –
# sonst könnte jeder Spammer die Adresse einfach fälschen
SPAMLIST_WHITE_VERIFIED {
  expression = "(SPAMLIST_WHITE_FROM_ADDR | SPAMLIST_WHITE_ENV_ADDR | SPAMLIST_WHITE_FROM_DOM | SPAMLIST_WHITE_ENV_DOM) & (R_SPF_ALLOW | R_DKIM_ALLOW)";
  score = -20.0;
  policy = "leave";
  description = "Positivliste, Absender bestätigt";
}
EOF

# Die Map-Dateien legt die Weboberfläche an – kurz darauf warten (sonst lädt rspamd sie nach)
for _ in $(seq 1 30); do [ -f "$M/white_ip.map" ] && break; sleep 2; done
[ -f "$M/white_ip.map" ] || log "Hinweis: Spamlisten noch nicht vorhanden (admin-Container läuft?), werden nachgeladen"

# ------------------------------------------------------------------ DKIM-Signatur
cat > "$L/dkim_signing.conf" <<EOF
# Signiert ausgehende Mails mit dem Schlüssel der Absenderdomain
path = "/var/lib/rspamd/dkim/\$domain.\$selector.key";
selector = "$DKIM_SELECTOR";
sign_authenticated = true;
sign_local = true;
use_domain = "header";
allow_username_mismatch = true;
EOF

log "Greylisting: $GREYLISTING · Junk ab $SPAM_JUNK · Ablehnen ab $SPAM_REJECT Punkten"
rspamadm configtest || { echo "FEHLER: rspamd-Konfiguration ungültig" >&2; exit 1; }

# DKIM-Schlüssel im Hintergrund pflegen, rspamd im Vordergrund
/usr/local/bin/dkim-keys.sh &
exec rspamd -f -u _rspamd -g _rspamd
