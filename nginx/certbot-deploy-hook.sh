#!/bin/sh
# certbot-Deploy-Hook für den nginx-Host:
# Kopiert nach jeder Erneuerung das Zertifikat auf den Mail-Host und lädt
# Postfix/Dovecot dort neu (ohne Unterbrechung laufender Verbindungen).
#
# Installation auf dem nginx-Host:
#   cp certbot-deploy-hook.sh /etc/letsencrypt/renewal-hooks/deploy/mailserver.sh
#   chmod 755 /etc/letsencrypt/renewal-hooks/deploy/mailserver.sh
#   # Werte unten anpassen, SSH-Schlüssel einrichten (siehe README), dann einmal testen
#   # (Pfad = Ordner des Zertifikats, siehe "certbot certificates"):
#   RENEWED_LINEAGE=/etc/letsencrypt/live/<zertifikatsname> \
#     RENEWED_DOMAINS="mail.example.com" /etc/letsencrypt/renewal-hooks/deploy/mailserver.sh
#
# Funktioniert auch mit einem SAN-Zertifikat für mehrere Namen (z. B. Weboberfläche
# und Mailserver in einem) und mit Wildcard-Zertifikaten (*.example.com):
# entscheidend ist nur, dass MAIL_HOSTNAME davon abgedeckt ist.

set -eu

MAIL_HOSTNAME="mail.example.com"          # Name, den das Zertifikat enthalten muss
MAIL_HOST_SSH="root@192.168.1.20"          # SSH-Ziel des Mail-Hosts
REMOTE_PROJECT="/docker/mailserver"        # Projektverzeichnis auf dem Mail-Host
SSH_KEY="/root/.ssh/mailserver_certs"      # eigener Schlüssel nur für diesen Zweck

# certbot ruft den Hook für jedes erneuerte Zertifikat auf -> nur das behandeln,
# das MAIL_HOSTNAME enthält (RENEWED_DOMAINS = alle Namen des Zertifikats, durch
# Leerzeichen getrennt; der Ordnername in live/ ist bei SAN-Zertifikaten oft ein anderer)
# Wildcard-Zertifikate (*.example.com) decken mail.example.com ebenfalls ab
# (nur eine Ebene: *.example.com gilt nicht für mail.sub.example.com).
PARENT_DOMAIN="${MAIL_HOSTNAME#*.}"
case " ${RENEWED_DOMAINS:-} " in
    *" $MAIL_HOSTNAME "*|*" *.$PARENT_DOMAIN "*) ;;
    *) exit 0 ;;
esac

SSH="ssh -i $SSH_KEY -o BatchMode=yes"

# Inhalt kopieren (cat folgt den Symlinks in live/), Schlüssel mit 600
$SSH "$MAIL_HOST_SSH" "umask 077; mkdir -p $REMOTE_PROJECT/certs && cat > $REMOTE_PROJECT/certs/privkey.pem.new" \
    < "$RENEWED_LINEAGE/privkey.pem"
$SSH "$MAIL_HOST_SSH" "cat > $REMOTE_PROJECT/certs/fullchain.pem.new" \
    < "$RENEWED_LINEAGE/fullchain.pem"

# Dateien austauschen und Mailserver das neue Zertifikat übernehmen lassen
$SSH "$MAIL_HOST_SSH" "cd $REMOTE_PROJECT/certs \
    && mv privkey.pem.new privkey.pem && mv fullchain.pem.new fullchain.pem \
    && cd $REMOTE_PROJECT \
    && docker compose exec -T mail sh -c '/usr/local/bin/cert-watch.sh --once && postfix reload && doveadm reload'"

echo "Zertifikat für $MAIL_HOSTNAME auf $MAIL_HOST_SSH aktualisiert."
