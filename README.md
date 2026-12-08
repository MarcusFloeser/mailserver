# Einfacher Mailserver (Docker Compose)

IMAP · SMTP · SSL/TLS · CalDAV/CardDAV · LDAP-Login · mehrere Domains · kleine Web-Verwaltung

## Aufbau

| Container  | Aufgabe                                                        | Ports            |
|------------|----------------------------------------------------------------|------------------|
| `caddy`    | HTTPS + Let's-Encrypt-Zertifikat (wird von Mail mitgenutzt)    | 80, 443          |
| `mail`     | Postfix (SMTP) + Dovecot (IMAP, LMTP, SASL, Sieve)             | 25, 465, 587, 993, 4190|
| `radicale` | CalDAV/CardDAV unter `https://MAIL_HOSTNAME/dav/`              | intern           |
| `rspamd`   | Spamfilter, Greylisting, DKIM-Signatur; Weboberfläche unter `/rspamd/` | intern |
| `redis`    | Speicher für rspamd (Bayes, Greylisting)                        | intern           |
| `admin`    | Weboberfläche unter `https://MAIL_HOSTNAME/` (Admins + Benutzer)| intern          |

**Wer ist wofür zuständig?**

- **LDAP** = Benutzer & Passwörter (nur lesend). Jeder LDAP-Benutzer, dessen `mail`-Attribut
  zu einer aktiven Domain gehört, hat automatisch ein Postfach. Login überall mit der vollen Mailadresse.
- **SQLite** (`/data/config/mail.db`) = Domains und Aliase, gepflegt über die Weboberfläche.
  Postfix fragt die DB direkt ab – Änderungen wirken sofort, kein Reload nötig.

Alle Domains laufen über einen gemeinsamen Hostnamen (`MAIL_HOSTNAME`), dadurch reicht ein Zertifikat.

## Voraussetzungen

1. **DNS:** A/AAAA-Record für `MAIL_HOSTNAME`, PTR (Reverse-DNS) beim Hoster auf denselben Namen.
   Pro Domain MX/SPF/DMARC – die Weboberfläche zeigt unter „DNS" die passenden Einträge.
2. **Ports 25, 80, 443, 465, 587, 993, 4190** frei. ⚠️ Läuft auf demselben Host noch mailcow,
   kollidieren die Ports – dann einen anderen Host nehmen oder mailcow vorher stoppen.
   Viele Heim-/Cloud-Anschlüsse sperren ausgehend Port 25.
3. **LDAP-Lesebenutzer:** Bei osixia/openldap `LDAP_READONLY_USER=true` setzen
   (ergibt `cn=readonly,dc=…`) oder einen eigenen Bind-User mit Leserechten anlegen.
4. **LDAP-Server:**
   - auf einem **anderen Host**: in `.env` nur `LDAP_URI=ldap://<host>:<port>` setzen. Der
     Port muss vom Mail-Host aus erreichbar sein (Firewall).
   - als **Container auf demselben Host**: `COMPOSE_FILE=docker-compose.yml:docker-compose.ldap-local.yml`
     und `LDAP_DOCKER_NETWORK` (per `docker network ls`) setzen, `LDAP_URI` mit dem
     Containernamen (`docker ps`).

## Installation

```bash
cp .env.example .env
nano .env                       # Hostname, Domains, LDAP-Daten, ADMIN_USERS, SECRET_KEY
openssl rand -hex 32            # -> SECRET_KEY
docker compose up -d --build
docker compose logs -f mail     # wartet auf das Zertifikat von Caddy, dann Start
```

Danach `https://MAIL_HOSTNAME/` öffnen und mit einem Konto aus `ADMIN_USERS` anmelden.

**Lokal testen ohne öffentliche Domain:** `TLS_MODE=selfsigned` und `CADDY_TLS=internal` setzen
(Weboberfläche bekommt ein Zertifikat der Caddy-eigenen CA, Mail ein selbstsigniertes).

## Eigener nginx statt Caddy

Läuft schon ein nginx (Port 80/443 belegt), bleibt Caddy aus und nginx leitet weiter.
Postfix/Dovecot nutzen dann das Zertifikat von certbot/nginx (`TLS_MODE=files`).

### nginx auf einem anderen Host

```
Internet ──80/443──────────────▶ nginx-Host ──8000/5232 (LAN)──▶ Mail-Host
Internet ──25/465/587/993/4190──────────────────────────────────▶ Mail-Host
```

`MAIL_HOSTNAME` muss für **beide** Wege stimmen: Bei einer öffentlichen IP leitet der Router
80/443 zum nginx-Host und die Mail-Ports zum Mail-Host weiter.

**Auf dem Mail-Host**, `.env`:
```
COMPOSE_PROFILES=
TLS_MODE=files
EXT_CERT_DIR=./certs
ADMIN_BIND=192.168.1.20:8000      # LAN-IP des Mail-Hosts
DAV_BIND=192.168.1.20:5232
```

**Auf dem nginx-Host:**
1. `nginx/mailserver.conf` nach `/etc/nginx/conf.d/`, Hostnamen und IP anpassen,
   Zertifikat holen: `certbot --nginx -d mail.example.com`.
2. SSH-Schlüssel nur für die Zertifikatsübergabe:
   ```bash
   ssh-keygen -t ed25519 -N "" -f /root/.ssh/mailserver_certs
   ssh-copy-id -i /root/.ssh/mailserver_certs.pub root@192.168.1.20
   ```
3. Hook installieren, Werte oben im Skript anpassen, **einmal von Hand ausführen**:
   ```bash
   cp nginx/certbot-deploy-hook.sh /etc/letsencrypt/renewal-hooks/deploy/mailserver.sh
   chmod 755 /etc/letsencrypt/renewal-hooks/deploy/mailserver.sh
   certbot certificates      # zeigt Zertifikatsname (Ordner in live/) und enthaltene Namen
   RENEWED_LINEAGE=/etc/letsencrypt/live/<zertifikatsname> RENEWED_DOMAINS="mail.example.com" \
     /etc/letsencrypt/renewal-hooks/deploy/mailserver.sh
   ```
   Ein SAN-Zertifikat für Weboberfläche und Mailserver zusammen funktioniert, ebenso ein
   Wildcard-Zertifikat (`*.example.com` deckt `mail.example.com` ab, aber nicht
   `mail.sub.example.com`). Beim Test dann `RENEWED_DOMAINS="*.example.com"` angeben.
   Danach kopiert certbot das Zertifikat bei jeder Erneuerung automatisch und lädt
   Postfix/Dovecot neu. Den ersten Lauf vor dem Start des Mailservers machen, sonst wartet
   der Mail-Container (bis zu 10 Minuten) auf das Zertifikat.

Dann auf dem Mail-Host `docker compose up -d --build --remove-orphans`.

**Sicherheit:**
- Zwischen nginx und Mail-Host läuft HTTP unverschlüsselt, auch die Passwörter der Anmeldung
  und von CalDAV/CardDAV. Das ist in Ordnung in einem vertrauenswürdigen internen Netz
  (z. B. Proxmox-Bridge, eigenes VLAN), sonst über WireGuard o. Ä. verbinden.
- Docker umgeht ufw/firewalld bei veröffentlichten Ports. Darum an die LAN-IP binden
  (nicht `0.0.0.0`) und optional nur den nginx-Host zulassen:
  ```bash
  iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 8000 ! -s 192.168.1.10 -j DROP
  iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 5232 ! -s 192.168.1.10 -j DROP
  ```
  (192.168.1.10 = nginx-Host; Regeln dauerhaft speichern, z. B. mit `iptables-persistent`.)
- Dem SSH-Schlüssel kann man in `authorized_keys` zusätzlich `from="192.168.1.10"` voranstellen.

### nginx auf demselben Host

`.env`: `COMPOSE_PROFILES=`, `TLS_MODE=files`, `EXT_CERT_DIR=/etc/letsencrypt` (immer das ganze
Verzeichnis einbinden, unter `live/` liegen nur Symlinks), `ADMIN_BIND`/`DAV_BIND` auf
`127.0.0.1` lassen und in `nginx/mailserver.conf` bei den `upstream`-Zeilen `127.0.0.1`
eintragen. Den Hook braucht es nicht, der Mail-Container übernimmt Erneuerungen innerhalb
von 6 Stunden selbst.

Läuft nginx selbst in Docker, statt IP/Ports den nginx-Container ins Netz
`mailserver_mailnet` hängen und `admin:8000` bzw. `radicale:5232` als Upstream eintragen.

## Zertifikat zentral verwalten

Postfix und Dovecot nutzen dasselbe Zertifikat aus `/certs` im Mail-Container (Volume
`mail_certs`, bleibt bei Neustarts und Rebuilds erhalten). Woher es kommt, legt `TLS_MODE` fest:

| `TLS_MODE`   | Quelle |
|--------------|--------|
| `caddy`      | Let's Encrypt über den Caddy im Projekt |
| `files`      | Dateien `fullchain.pem` + `privkey.pem` in `EXT_CERT_DIR` (Standard `./certs`) |
| `selfsigned` | einmalig erzeugt, 10 Jahre gültig, nur zum Testen |

**Eigenes Zertifikat** (z. B. von einer internen CA oder einmal selbst erzeugt): Dateien nach
`./certs` legen und `TLS_MODE=files` setzen. Austauschen = Dateien ersetzen; der Container
übernimmt sie innerhalb von 6 Stunden, sofort mit `docker compose restart mail`.

Einmalig ein langlebiges selbstsigniertes Zertifikat im Projektordner erzeugen:
```bash
mkdir -p certs
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -subj "/CN=mailserver.mfrlab.org" -addext "subjectAltName=DNS:mailserver.mfrlab.org" \
  -keyout certs/privkey.pem -out certs/fullchain.pem
chmod 600 certs/privkey.pem
```
Dieselben Dateien lassen sich dann auch für nginx verwenden und in den Clients bzw. im
Schlüsselbund einmal als vertrauenswürdig hinterlegen.

## Client-Einstellungen

| Dienst        | Server          | Port | Verschlüsselung |
|---------------|-----------------|------|-----------------|
| IMAP          | MAIL_HOSTNAME   | 993  | SSL/TLS         |
| SMTP          | MAIL_HOSTNAME   | 465  | SSL/TLS         |
| SMTP (alt.)   | MAIL_HOSTNAME   | 587  | STARTTLS        |
| CalDAV/CardDAV| `https://MAIL_HOSTNAME/dav/` | 443 | HTTPS |
| ManageSieve   | MAIL_HOSTNAME   | 4190 | STARTTLS        |

Benutzername = vollständige Mailadresse, Passwort = LDAP-Passwort.

## Kurztests

```bash
# LDAP-Abfrage von Postfix (muss die Adresse zurückgeben)
docker compose exec mail postmap -q user@example.com ldap:/etc/postfix/maps/ldap-mailboxes.cf

# Domain aktiv?
docker compose exec mail postmap -q example.com sqlite:/etc/postfix/maps/sqlite-domains.cf

# Login gegen LDAP über Dovecot
docker compose exec mail doveadm auth test user@example.com

# TLS von außen
openssl s_client -connect MAIL_HOSTNAME:993 -quiet
```

## Funktionsumfang der Weboberfläche

- Domains anlegen, (de)aktivieren, löschen – inkl. DNS-Vorlagen je Domain
- Aliase/Weiterleitungen, auch mehrere Ziele und Catch-All (`@domain`)
- Zusätzliche Absenderadressen je Benutzer (einzeln oder ganze Domain)
- Postfachübersicht aus LDAP mit Belegung und Speicherlimit je Postfach
- Anmeldung nur für LDAP-Benutzer in `ADMIN_USERS`
- Abwesenheitsnotiz und Filterregeln je Postfach (für Admins, z. B. bei Krankheit)

Benutzer selbst legst du weiterhin in LDAP (phpLDAPadmin) an – einfach mit `mail`-Attribut
in einer der Domains.

## Verteiler aus LDAP

Verteiler lassen sich zusätzlich zur Weboberfläche in LDAP pflegen: ein Eintrag, dessen
`cn` die Verteiler-Adresse ist; die `mail`-Werte sind die Empfänger.

```
dn: cn=team@mfrlab.org,ou=verteiler,dc=mfrlab,dc=org
objectClass: inetOrgPerson
cn: team@mfrlab.org          <- Verteiler-Adresse (weitere cn-Werte = weitere Adressen)
sn: Verteiler                <- Pflichtfeld bei inetOrgPerson
mail: anna@mfrlab.org        <- Empfänger
mail: hans.muster@mfrlab.org
mail: extern@example.net     <- auch externe Empfänger möglich
```

- Die Objektklasse ist egal, solange sie `cn` und `mail` erlaubt (z. B. `inetOrgPerson`).
  **Wichtig:** Der Verteiler-Eintrag darf nicht auf den Benutzer-Filter
  (`LDAP_USER_FILTER`) passen, sonst wird er auch als Postfach behandelt. Bei einem Filter
  mit `(postOfficeBox=1)` also dieses Attribut beim Verteiler weglassen. Ein eigener Zweig
  wie `ou=verteiler` hält es zusätzlich sauber.
- `cn: @domain.tld` = Catch-All.
- Die Empfänger dürfen mit der Verteiler-Adresse **nicht** senden. Soll jemand das dürfen,
  unter „Absender" gezielt freigeben. Abwesenheitsnotizen der Empfänger antworten nicht auf
  Mails an den Verteiler.
- Postfix liest live aus LDAP, Änderungen gelten sofort.

Einstellungen in `.env`:
```
LDAP_ALIAS_FILTER=(&(cn=%s)(mail=*))
LDAP_ALIAS_BASE_DN=ou=verteiler,dc=example,dc=com
```
`LDAP_ALIAS_FILTER=` (leer) schaltet das ab. Einträge, deren `cn` keine Mailadresse ist
(also normale Benutzer wie `cn=Hans Muster`), werden nie als Verteiler verwendet.

Die Weboberfläche zeigt die Verteiler unter „Aliase" (nur lesend).

```bash
# Wohin geht team@?
docker compose exec mail postmap -q team@mfrlab.org ldap:/etc/postfix/maps/ldap-aliases.cf
```

## Wer darf an einen Verteiler senden?

Für jeden Verteiler und Alias (aus LDAP oder aus der Weboberfläche) lässt sich unter
**Aliase → Spalte „Senden erlaubt"** festlegen, wer dorthin schreiben darf:

| Stufe | Wirkung |
|---|---|
| **alle** (Standard) | jeder, auch von außen |
| **nur intern** | nur Benutzer, die sich am Server anmelden (Versand über 465/587); Mails von außen über Port 25 werden abgelehnt |
| **ausgewählte Absender** | nur die eingetragenen Logins; `@domain.tld` erlaubt alle Benutzer einer Domain |

Geprüft wird der **Login**, nicht die Absenderadresse – eine gefälschte Absenderadresse hilft
also nicht. Nicht berechtigte Absender bekommen sofort beim Senden eine Fehlermeldung
(`5.7.1 Keine Berechtigung …`), es entstehen keine Rückläufer.

Technik: Postfix fragt bei jedem Empfänger einen kleinen Prüfdienst im Mail-Container
(`list-policy.py`, Port 10040 nur intern). Die Regeln liegen in der Konfigurationsdatenbank
und gelten sofort. Fällt der Dienst aus, wird nicht blockiert – die Verteiler sind dann
vorübergehend offen. Abgelehnte Versuche stehen im Log:

```bash
docker compose logs mail | grep list-policy
```

Hinweis: Geprüft wird die Adresse, an die geschrieben wird. Ein ungeschützter Alias, der
auf einen geschützten Verteiler weiterleitet, umgeht den Schutz – solche Weiterleitungen
also ebenfalls schützen.

## Absenderadressen

Beim Versand prüft Postfix, ob der angemeldete Benutzer die Absenderadresse verwenden darf
(`reject_sender_login_mismatch`). Erlaubt sind:

1. die eigene Adresse aus LDAP,
2. alle Aliase, bei denen der Benutzer als Ziel eingetragen ist,
3. zusätzliche Adressen aus **Weboberfläche → Absender**, entweder einzeln
   (`vertrieb@example.com`) oder für eine ganze Domain (`@example.com` = jede Adresse dort).

Freigegeben werden können nur Adressen aus eigenen Domains, weil fremde Absender an SPF/DMARC
scheitern würden. Die Änderungen wirken sofort.

Test, wer als eine Adresse senden darf:

```bash
docker compose exec mail postmap -q vertrieb@example.com sqlite:/etc/postfix/maps/sqlite-senders.cf
```

## Versand über ein Relay (Smarthost)

Läuft der Server an einem Anschluss mit dynamischer IP oder sperrt der Provider ausgehenden
Port 25, kommen direkt zugestellte Mails nicht an (Timeout) oder landen bei Gmail/Outlook im
Spam (IP auf Sperrlisten, kein passender Reverse-DNS). Dann gibt Postfix alle ausgehenden Mails
an einen Relay-Dienst ab. Der **Empfang** über Port 25 bleibt unverändert.

```
RELAYHOST=[smtp-relay.brevo.com]:587
RELAY_USER=<Benutzer beim Relay>
RELAY_PASSWORD=<SMTP-Schlüssel>
```
Danach `docker compose up -d --force-recreate mail`. Port 465 wird automatisch mit TLS von
Anfang an verwendet, sonst STARTTLS (verpflichtend).

Wichtig bei Relay-Diensten:
- Die **Absender-Domains** müssen beim Dienst meist verifiziert werden.
- **SPF** jeder Domain um den Dienst ergänzen, z. B. `v=spf1 mx include:spf.brevo.com -all`
  (genauer Eintrag steht in der Doku des Dienstes).
- Die **DKIM-Signatur** von rspamd bleibt erhalten; DMARC passt dadurch auch über das Relay.

Test ob Port 25 nach außen offen ist: `nc -vz -w 10 portquiz.net 25` (Timeout = gesperrt).

## Spamfilter, Greylisting und DKIM (rspamd)

**Eingehend** bewertet rspamd jede Mail (SPF, DKIM, DMARC, Blocklisten, Inhalt, Bayes):

| Punkte | Aktion |
|---|---|
| ab `SPAM_GREYLIST_SCORE` (4) | Greylisting: Absender muss es nach 5 Minuten erneut versuchen |
| ab `SPAM_JUNK_SCORE` (6) | wird zugestellt, aber in den Ordner **Junk** verschoben |
| ab `SPAM_REJECT_SCORE` (15) | wird abgelehnt |

Greylisting trifft nur unbekannte Absender; wer einmal durchgekommen ist, wird 7 Tage lang
nicht mehr verzögert. Angemeldete Benutzer (Versand über 465/587) werden nie gegreylistet.
Abschalten: `GREYLISTING=false`.

**Lernen:** Verschiebt ein Benutzer eine Mail nach **Junk**, lernt rspamd „Spam"; holt er sie
aus Junk heraus (nicht in den Papierkorb), lernt es „kein Spam". Zusätzlich lernt rspamd
eindeutige Fälle selbst. Der Bayes-Filter wird erst nach rund 200 gelernten Spam- und
Nicht-Spam-Mails aktiv.

**Ausgehend** signiert rspamd jede Mail mit DKIM. Den Schlüssel legt es für jede Domain
automatisch an (spätestens eine Minute nach dem Anlegen in der Weboberfläche). Den
DNS-Eintrag zeigt **Domains → DNS**. Erst danach DMARC von `p=none` verschärfen.

**Weboberfläche:** `https://MAIL_HOSTNAME/rspamd/`, Passwort `RSPAMD_PASSWORD` – Verlauf,
Punkte je Mail, Statistik, eigene Black-/Whitelists. Bei nginx die Route aus
`nginx/mailserver.conf` übernehmen und `RSPAMD_BIND` auf die LAN-IP setzen (wie `ADMIN_BIND`).

**DNS-Resolver:** Spamhaus & Co. beantworten keine Anfragen über öffentliche Resolver
(8.8.8.8, 1.1.1.1). Läuft im Netz ein eigener rekursiver Resolver (z. B. bind9/unbound, der
**selbst auflöst** und nicht an Google/Cloudflare weiterleitet), in `RSPAMD_DNS` eintragen.

**Wenn rspamd ausfällt**, nimmt Postfix Mails ungeprüft an (`milter_default_action = accept`) –
es geht nichts verloren.

```bash
docker compose exec rspamd rspamadm configtest              # Konfiguration prüfen
docker compose exec rspamd rspamc stat                      # Statistik, gelernte Mails
docker compose logs rspamd | grep dkim                      # angelegte DKIM-Schlüssel
docker compose exec mail sh -c 'ls /etc/dovecot/sieve'      # Sieve-Skripte inkl. .svbin
```

### Positiv- und Sperrliste

Weboberfläche → **Spamlisten**. Einträge: Adresse (`news@firma.de`), Domain (`firma.de`, gilt
auch für Subdomains) oder IP/Netz (`203.0.113.0/24`); mehrere auf einmal möglich.

- **Sperrliste:** wird schon beim Empfang abgelehnt (`554 Absender gesperrt`), geprüft werden
  die SMTP-Absenderadresse, die Adresse im `From:` und die einliefernde IP.
- **Positivliste:** IP-Adressen gelten immer (−20 Punkte, kein Greylisting). Adressen/Domains
  gelten voll nur, wenn SPF oder DKIM den Absender bestätigt – eine gefälschte Absenderadresse
  hebelt den Filter also nicht aus. Unbestätigt gibt es nur einen kleinen Bonus.

Die Weboberfläche schreibt die Listen nach `config_db/rspamd/*.map`, rspamd lädt sie bei
Änderungen innerhalb etwa einer Minute selbst nach. In der rspamd-Oberfläche erscheinen
Treffer als Symbole `SPAMLIST_…`.

## Admin-Zugriff auf ein Postfach

Mit `MASTER_LOGIN=true` in der `.env` (danach `docker compose up -d mail`) können sich die
Admins aus `ADMIN_USERS` per IMAP und ManageSieve in jedes Postfach einloggen – mit dem **eigenen**
LDAP-Passwort, ohne das Passwort des Benutzers zu kennen:

- Benutzername: `<postfach>*<admin-adresse>`, z. B. `anna@floeser.net*marcus@floeser.net`
- Passwort: das LDAP-Passwort von `marcus@floeser.net`
- Server/Port wie gewohnt (IMAP 993), am besten als eigenes Konto in Thunderbird

Erlaubt sind IMAP und ManageSieve (Port 4190, z. B. Sieve-Add-on in Thunderbird – dort
dieselbe Anmeldung eintragen). SMTP (Senden im Namen des Benutzers) wird für solche
Anmeldungen abgelehnt. Jeder Zugriff steht im Log:
`docker compose logs mail | grep "Admin-Zugriff"`. Was der Admin im Postfach ändert
(gelesen markieren, verschieben, löschen), sieht der Benutzer genauso.

**Rechtliches:** Ist die private Nutzung der Mailadressen erlaubt oder geduldet, ist der
Zugriff auf fremde Postfächer in Deutschland und der Schweiz nur eingeschränkt zulässig
(Einwilligung, Regelung/Betriebsvereinbarung, Vier-Augen-Prinzip). Vorher klären.

## Rundmail an alle Postfächer

Weboberfläche → **Rundmail**: Betreff und Text (reiner Text), Absender, optional Auswahl der
Domains. „Testmail an mich“ schickt sie zuerst nur an den angemeldeten Admin. Die Mail wird per
`doveadm save` direkt in den Posteingang gelegt – kein SMTP, kein Spamfilter, keine
Weiterleitung, keine Abwesenheitsantwort. Postfächer ohne Platz (Quota voll) werden gemeldet.
Gesendete Rundmails stehen mit Datum und Empfängerzahl im Verlauf darunter.

## Papierkorb und Spam-Ordner automatisch leeren

Der Mail-Container löscht täglich um `CLEANUP_TIME` (Standard 03:30) in allen Postfächern
Mails, die länger als `TRASH_DAYS` Tage im Papierkorb bzw. `JUNK_DAYS` Tage im Spam-Ordner
liegen (Standard je 30, `0` = nie). Gezählt wird ab dem Zeitpunkt, an dem die Mail in den
Ordner verschoben wurde – nicht ab dem Empfangsdatum. Nach einer Migration beginnt die Frist
mit dem Übertragungsdatum.

```bash
docker compose exec mail cleanup.sh --dry-run   # nur zählen, was gelöscht würde
docker compose exec mail cleanup.sh --now       # sofort ausführen
docker compose logs mail | grep cleanup          # Protokoll
```

Heißen die Ordner anders (z. B. alte Namen aus mailcow), in `TRASH_FOLDERS` / `JUNK_FOLDERS`
kommagetrennt eintragen.

## Filter und Abwesenheit (Sieve)

Benutzer verwalten Filter und Abwesenheit selbst in ihrem Mailprogramm über **ManageSieve**
(Port 4190, z. B. Thunderbird mit Sieve-Erweiterung). Die Weboberfläche ist nur für Admins:
Unter „Postfächer" können sie pro Benutzer Abwesenheit und Filter setzen, etwa die
Abwesenheitsnotiz bei Krankheit.

**Abwesenheit:** an/aus, optional Zeitraum (Von/Bis, inklusive), Betreff, Text, Antwortabstand
pro Absender. Geantwortet wird auf die eigene Adresse, die Aliase des Benutzers und seine
zusätzlichen Absenderadressen, jeweils mit der angeschriebenen Adresse als Absender.
Mailinglisten und automatische Mails bekommen keine Antwort.

**Filter:** Regeln der Form „Wenn Absender/Empfänger/Betreff enthält/ist genau X, dann …"
- in Ordner verschieben (wird bei Bedarf angelegt, Unterordner mit `/`)
- weiterleiten (ohne Kopie) bzw. weiterleiten und behalten
- als gelesen markieren
- löschen

Die Reihenfolge ist mit ↑/↓ änderbar. Änderungen gelten sofort für neu eingehende Mails.

**Reihenfolge bei jeder Mail:** 1. Spam nach Junk → 2. Abwesenheit/Filter der Weboberfläche
(`~/sieve-admin/webui.sieve`, per `sieve_before2`) → 3. das aktive eigene Skript des Benutzers.
Beides wirkt also gleichzeitig. Eine Admin-Regel mit „verschieben“, „weiterleiten (ohne Kopie)“
oder „löschen“ beendet die Verarbeitung, das Benutzerskript greift für diese Mail dann nicht.

**Skripte der Benutzer (ManageSieve, Port 4190):** Unter Postfächer → **Sieve-Skripte** sieht
der Admin alle Skripte, die ein Benutzer z. B. mit dem Thunderbird-Add-on „Sieve“ angelegt hat,
und kann sie bearbeiten (Prüfung vor dem Speichern), aktivieren/deaktivieren, umbenennen,
löschen oder neu anlegen. Die Postfachliste zeigt das aktive Skript sowie darin enthaltene
Weiterleitungen (→ Adresse) und Abwesenheitsnotizen. Aktiv ist pro Benutzer höchstens ein Skript.

**Weiterleitungen** nach extern laufen ohne SRS. Damit SPF beim Ziel passt, wird die Adresse
des Empfängers als Envelope-Absender verwendet. Für Weiterleitungen an Gmail & Co. ist DKIM
(siehe unten) trotzdem empfehlenswert.

```bash
# Skript eines Benutzers prüfen / testweise kompilieren
docker compose exec mail sh -c 'cat /var/mail/example.com/anna/sieve-admin/webui.sieve'
docker compose exec mail sh -c 'ls -la /var/mail/example.com/anna/sieve/ /var/mail/example.com/anna/.dovecot.sieve'
```

## Speicherlimits (Quota)

- Standardlimit pro Postfach: `QUOTA_DEFAULT_MB` in `.env` (0 = unbegrenzt).
- Abweichende Limits je Postfach: **Weboberfläche → Postfächer**, Feld „Limit (GB)".
  Leer = Standard, 0 = unbegrenzt. Wirkt sofort.
- Volle Postfächer lehnt Postfix schon beim Einliefern ab (`552 Mailbox full`), der Absender
  bekommt eine saubere Fehlermeldung. Der Papierkorb darf 200 MB über das Limit, damit
  Benutzer auch bei vollem Postfach noch löschen können.
- Mailprogramme mit IMAP-QUOTA-Unterstützung (Thunderbird, Apple Mail) zeigen die Belegung an.
- Die Belegung führt Dovecot laufend mit (`count`-Backend). Die Weboberfläche fragt sie über
  die interne Dovecot-HTTP-API ab, ein Request für alle Postfächer, auch bei großen Datenmengen schnell.
  Beim allerersten Abruf eines bestehenden, großen Postfachs muss Dovecot einmalig die Indizes
  aufbauen, das kann einen Moment dauern.

```bash
# Belegung eines Postfachs auf der Kommandozeile
docker compose exec mail doveadm quota get -u anna@example.com
```

### Quota aus LDAP (Standard-Attribut, kein Zusatzschema)

Welcher Wert gilt: **LDAP → Wert aus der Weboberfläche → Standard**.

In `.env` wird ein vorhandenes Attribut gewählt, voreingestellt `LDAP_QUOTA_ATTR=description`
(gehört zu `person`/`inetOrgPerson`, ist also bei jedem Benutzer verfügbar). Beim Benutzer
einfach einen Wert ergänzen:

```
description: quota=10G
```

- Erlaubt: `quota=10G`, `quota=500M`, `quota=1,5G`, `quota=0` (unbegrenzt), auch ohne
  `quota=` (`10G`, `2048` = MB).
- `description` ist mehrwertig: normale Beschreibungen daneben stören nicht, sie werden ignoriert.
- Fehlt ein gültiger Wert, gilt der Wert aus der Weboberfläche bzw. der Standard.

Die Weboberfläche liest die Werte alle `LDAP_QUOTA_SYNC_SECONDS` (Standard 5 Minuten) und bei
jedem Aufruf der Seite „Postfächer" und schreibt sie in die SQLite-Datenbank, aus der Dovecot
liest. Ein ungültiger Text in LDAP kann so die Zustellung nie stören. Ist LDAP kurz nicht
erreichbar, bleiben die zuletzt gelesenen Werte gültig.

Statt `description` geht jedes andere Attribut, das du sonst nicht nutzt, z. B. `employeeType`.

Prüfen, welches Limit Dovecot für einen Benutzer sieht:
```bash
docker compose exec mail doveadm user anna@example.com    # Zeile quota_rule
```

## Bewusst (noch) nicht enthalten

- **Virenscanner** (ClamAV, braucht ~1,5 GB RAM) – bei Bedarf als rspamd-Modul ergänzbar.
- Webmail, Quota-Warnmails (z. B. bei 90 % Belegung).

## Schutz vor Passwort-Raten

Nach `AUTH_MAX_FAILURES` (10) fehlgeschlagenen Anmeldungen innerhalb von `AUTH_WINDOW_MIN`
(15) Minuten wird die IP für `AUTH_BAN_MIN` (60) Minuten gesperrt – gemeinsam für IMAP,
SMTP-Versand (465/587), ManageSieve und die Weboberfläche. Während der Sperre wird auch das
richtige Passwort abgelehnt.

- **Konten werden nie gesperrt**, sonst könnte ein Angreifer Benutzer gezielt aussperren.
  Bei sehr vielen Fehlversuchen für ein Konto werden dessen Anmeldungen nur verlangsamt.
- **Gleiches falsches Passwort zählt nur einmal**: Ein Handy mit altem Passwort, das ständig
  neu versucht, löst keine Sperre aus. Wer Passwörter rät, probiert verschiedene und wird
  voll gezählt. (Dovecot übermittelt dafür nur einen gekürzten, nicht umkehrbaren Hash.)
- **Vertraute IPs**: Nach einer erfolgreichen Anmeldung verträgt eine IP für
  `AUTH_TRUST_HOURS` (24) Stunden `AUTH_TRUST_FACTOR`-mal (5×) so viele Fehlversuche.
  Wechselt die IP eines Büros, stellt die erste erfolgreiche Anmeldung das wieder her.
- **`AUTH_WHITELIST`**: IPs, Netze oder **Hostnamen**, die nie gesperrt werden. Für ein Büro
  mit dynamischer IP den DynDNS-Namen eintragen (z. B. `xyz.myfritz.net`); er wird alle
  5 Minuten neu aufgelöst, eine neue Adresse wird dabei sofort entsperrt.
- **Weboberfläche → Sperren**: gesperrte IPs mit versuchten Logins, Entsperren per Klick.
- Erfolgreiche Anmeldung setzt den Zähler der IP zurück. Sperren liegen im Speicher und
  enden mit Ablauf oder Neustart des Mail-Containers.

Technik: Dovecot fragt vor jeder Anmeldung den Dienst `auth-policy.py` im Mail-Container
(Port 8082, nur intern). Postfix prüft Passwörter über Dovecot, daher gilt die Sperre auch
für SMTP. Ist der Dienst nicht erreichbar, wird nicht blockiert.

**Wichtig:** Die Sperre braucht die echte IP des Clients. Prüfen, dass unter „Sperren" bzw.
im Log echte Adressen stehen und nicht alle Versuche von einer Docker-Adresse (`172.x.x.x`)
kommen – das passiert, wenn Docker Verbindungen über seinen Userland-Proxy annimmt (z. B. bei
IPv6). Dann würde ein Angreifer alle aussperren.

```bash
docker compose logs mail | grep auth-policy       # Sperren und Entsperrungen
```

## Kalender und Adressbuch automatisch anlegen

Radicale legt für jeden Benutzer beim **ersten Zugriff** auf CalDAV/CardDAV automatisch einen
Kalender und ein Adressbuch an (`DAV_DEFAULT_CALENDAR`, `DAV_DEFAULT_ADDRESSBOOK` in `.env`,
Standard „Kalender" und „Kontakte"; leer = nicht anlegen). Danach findet jeder Client sie
sofort, auch Thunderbird.

Gilt nur für Benutzer, die CalDAV/CardDAV noch nie benutzt haben. Wer schon einmal
angemeldet war, behält seine vorhandenen Kalender; fehlende legt man dort über
`https://<host>/dav/` (Radicale-Weboberfläche) an.

## Geburtstagskalender

Die Weboberfläche erzeugt für jeden Benutzer aus allen seinen Adressbüchern einen Kalender
**„Geburtstage"** mit jährlich wiederkehrenden Ganztagsterminen („🎂 Name", in der
Beschreibung Geburtsdatum bzw. -jahr und Adressbuch). Aktualisierung alle 15 Minuten:
neue, geänderte und gelöschte Kontakte werden übernommen.

- Einstellungen in `.env`: `DAV_BIRTHDAYS=true|false`, `DAV_BIRTHDAY_CALENDAR`, `DAV_BIRTHDAY_SECONDS`
- **Alter** (`DAV_BIRTHDAY_AGE=true`): „🎂 Anna Müller (46)" – bei bekanntem Geburtsjahr für
  das Vorjahr und die nächsten fünf Jahre (einzelne überschriebene Wiederholungen eines
  Termins); das Fenster wandert jedes Jahr automatisch mit. Weiter in der Zukunft steht der
  Name ohne Alter.
- Der Kalender wird nur angelegt, wenn mindestens ein Kontakt einen Geburtstag hat.
- Änderungen an Terminen im Geburtstagskalender werden beim nächsten Lauf überschrieben –
  Geburtstage im Adressbuch pflegen. Eigene Termine darin bleiben aber erhalten.
- Apple-Geräte und manche Android-Kalender zeigen Geburtstage zusätzlich selbst an; dort
  einen der beiden Kalender ausblenden.
- Benötigt beim Dienst `admin` das Volume `dav_data:/dav-data`.

## Postfach sperren und löschen

**Sperren:** Postfach-Flag in LDAP entfernen (bei `LDAP_USER_FILTER` mit `(postOfficeBox=1)`
also dieses Attribut löschen). Sofort danach: keine Anmeldung mehr, neue Mails werden
abgelehnt. Alle Daten bleiben erhalten – Flag wieder setzen, und alles ist wie vorher.
Achtung: Ein Catch-All der Domain fängt Mails an die gesperrte Adresse dann auf.

**Endgültig löschen:** Weboberfläche → Postfächer → **Verwaiste Postfächer**. Dort stehen alle
Postfächer mit Daten auf der Platte, deren Benutzer kein Postfach mehr hat, mit Größe und
letzter Änderung. „Endgültig löschen" (Adresse zur Bestätigung eintippen) entfernt:
Mails, Kalender/Kontakte, Aliase mit dieser Adresse als Ziel, Absender-Freigaben,
Filter/Abwesenheit, Quota und Einträge bei „erlaubte Absender" von Verteilern.

Schutz: Liefert LDAP keinen einzigen Benutzer (Störung, falscher Filter), zeigt die Seite
nichts an; vor dem Löschen wird LDAP erneut geprüft.

## Mail-Warteschlange

**Weboberfläche → Warteschlange** zeigt alle Mails, die Postfix noch nicht zustellen konnte,
mit Grund der Verzögerung. Pro Mail oder für mehrere ausgewählte:

- **Details**: Umschlag, Kopfzeilen und Inhalt (bis 200 KB)
- **Erneut senden**, **Anhalten** / **Freigeben**, **Löschen**
- **Auffällige Absender** (ab 3 Mails in der Warteschlange) mit „Alle löschen"
- „Alle zurückgestellten jetzt erneut senden"

Technik: Der Mail-Container stellt dafür eine kleine interne Schnittstelle auf Port 8081
bereit (nur im Docker-Netz, Schlüssel `DOVEADM_API_KEY`), die `postqueue`, `postcat` und
`postsuper` aufruft.

```bash
docker compose exec mail postqueue -p            # dasselbe auf der Kommandozeile
docker compose exec mail postsuper -d <QUEUE-ID>
```

## Übernahme aus mailcow

mailcow speichert Mails verschlüsselt (`mail_crypt`), daher **nicht** die Maildir-Dateien
kopieren, sondern per IMAP übernehmen: `tools/migrate-from-mailcow.sh`.

1. In mailcow (`mailcow.conf`) einen festen Master-User setzen und mailcow neu starten:
   ```
   DOVECOT_MASTER_USER=migration
   DOVECOT_MASTER_PASS=<langes-passwort>
   ```
2. Auf dem neuen Mail-Host Liste der Postfächer erzeugen (aus LDAP):
   ```bash
   docker compose exec -T admin python -c 'import app
   with app.app.app_context(): print("\n".join(sorted({m["email"] for m in app.ldap_mailboxes()})))' > postfaecher.txt
   ```
3. Testen und übertragen:
   ```bash
   export MAILCOW_HOST=<mailcow-host> MASTER_USER=migration MASTER_PASS='…'
   ./tools/migrate-from-mailcow.sh --test anna@mfrlab.org      # zeigt Ordner + Anzahl Mails
   ./tools/migrate-from-mailcow.sh < postfaecher.txt
   ```
4. Umstellung ohne Mailverlust:
   - einen Tag vorher die TTL der MX-Einträge auf 300 s senken
   - Vorab-Übernahme (beliebig oft): `./tools/migrate-from-mailcow.sh < postfaecher.txt`
   - MX auf den neuen Server umstellen, Mailprogramme umstellen
   - Port 25 von mailcow schließen (Router/Firewall) – andere Server stellen dann erneut zu,
     und zwar beim neuen MX; IMAP (993) für den Abgleich offen lassen
   - letzter Abgleich, der nichts löscht: `./tools/migrate-from-mailcow.sh --merge < postfaecher.txt`

Standard-Modus (`backup`) macht das Ziel identisch zur Quelle – nach der Umstellung nur noch
`--merge` verwenden. Nicht übernommen werden Sieve-Filter aus
mailcow sowie Kalender/Kontakte aus SOGo (dort als .ics/.vcf exportieren und in Radicale
importieren).

## Übernahme aus mailcow auf demselben Host

IP und Hostnamen bleiben gleich – kein DNS-/MX-Wechsel. Während der Übernahme läuft der
neue Server ohne veröffentlichte Ports (die gehören noch mailcow) und holt die Mails über
das Docker-Netz von mailcow (`docker-compose.migration.yml`).

1. **Vorbereiten** – in `.env` des neuen Servers:
   ```
   COMPOSE_FILE=docker-compose.yml:docker-compose.migration.yml
   COMPOSE_PROFILES=
   ```
   Netzname prüfen (`docker network ls | grep mailcow`, ggf. `MAILCOW_NETWORK=` setzen),
   Plattenplatz prüfen (`df -h` – die Mails liegen vorübergehend doppelt), dann
   `docker compose up -d --build`.
2. **Vorab übernehmen**, während mailcow normal weiterläuft (beliebig oft):
   ```bash
   export MAILCOW_HOST=dovecot-mailcow MASTER_USER=migration@mailcow.local MASTER_PASS='…'
   ./tools/migrate-from-mailcow.sh --test <adresse>
   ./tools/migrate-from-mailcow.sh < postfaecher.txt
   ```
3. **Umschalten** (Ausfall nur wenige Minuten, keine Mail geht verloren):
   ```bash
   # mailcow: Annahme stoppen – andere Server stellen später erneut zu
   (cd /pfad/zu/mailcow-dockerized && docker compose stop postfix-mailcow)
   ./tools/migrate-from-mailcow.sh --merge < postfaecher.txt
   # Kalender/Kontakte: tools/export-from-sogo.sh + tools/import-sogo.py (siehe unten)
   (cd /pfad/zu/mailcow-dockerized && docker compose down)   # gibt alle Ports frei
   ```
   In `.env` `COMPOSE_FILE` entfernen und `COMPOSE_PROFILES=caddy` setzen (oder eigenen
   nginx), dann `docker compose up -d --remove-orphans`.
4. **Zurück, falls nötig:** neuen Server stoppen (`docker compose down`), mailcow wieder
   starten (`docker compose up -d` im mailcow-Verzeichnis) – dessen Daten sind unverändert.

## Kalender und Kontakte aus mailcow (SOGo) übernehmen

Ohne Passwörter der Benutzer, direkt aus der mailcow-Datenbank. Mehrfach ausführbar –
bereits übernommene Einträge werden übersprungen.

1. **Auf dem mailcow-Host** im mailcow-Verzeichnis (liest nur, ändert nichts):
   ```bash
   bash export-from-sogo.sh --check     # Anzahl Kalender/Adressbücher/Einträge
   bash export-from-sogo.sh             # -> sogo-export.jsonl
   ```
2. Datei auf den Mail-Host kopieren (`scp`), dann im Projektverzeichnis:
   ```bash
   docker compose cp sogo-export.jsonl admin:/tmp/sogo-export.jsonl
   docker compose exec -T admin python3 - /tmp/sogo-export.jsonl --dry-run < tools/import-sogo.py
   docker compose exec -T admin python3 - /tmp/sogo-export.jsonl --user anna@example.com < tools/import-sogo.py
   docker compose exec -T admin python3 - /tmp/sogo-export.jsonl < tools/import-sogo.py
   ```

Zuordnung: SOGos Standardkalender und -adressbuch („personal") landen in den automatisch
angelegten Sammlungen „Kalender" / „Kontakte", sofern diese noch leer sind; alle weiteren
werden als eigene Sammlungen mit ihrem SOGo-Namen angelegt. Freigaben zwischen Benutzern
und Abonnements aus SOGo werden nicht übernommen.

Nach der Umstellung des MX noch einmal exportieren und importieren, um zwischenzeitlich
in SOGo angelegte Einträge nachzuholen (Änderungen an schon übernommenen Einträgen
werden dabei nicht übertragen).

## Backup

`tools/backup.sh` sichert mit [restic](https://restic.net) (läuft als Docker-Container, nichts
zu installieren) in einen Ordner auf dieser VM. Das Repository ist verschlüsselt und
dedupliziert: jeder Lauf ist ein vollständiger Stand, belegt aber nur Platz für Änderungen.

Gesichert werden die Volumes `mail_data`, `dav_data`, `config_db` (inkl. konsistenter Kopie
`mail.backup.db`), `rspamd_data` (DKIM-Schlüssel), `redis_data`, `mail_queue` sowie der
Projektordner mit `.env` und `certs/`. Wo die Daten liegen, liest das Skript aus den
Containern – Docker-Volumes und lokal eingehängte Ordner (z. B. `./data/mail:/var/mail`)
funktionieren gleichermaßen; liegt ein solcher Ordner im Projektordner, wird er nur einmal
gesichert. **Nicht** enthalten: OpenLDAP (Benutzer, Passwörter,
Verteiler) – dort separat z. B. täglich `slapcat -n 1 > ldap-data.ldif` sichern.

### Einrichten

```bash
# 1. Passwort erzeugen – zusätzlich im Passwortmanager ablegen, ohne es ist das Backup wertlos!
openssl rand -base64 32 > /root/.mailserver-restic-password
chmod 600 /root/.mailserver-restic-password

# 2. Einstellungen (Ordner, Aufbewahrung, Alarm-Adresse)
cp tools/backup.conf.example tools/backup.conf
nano tools/backup.conf

# 3. Erster Lauf (legt das Repository an), dann Stände ansehen
sudo tools/backup.sh
sudo tools/backup.sh --list

# 4. Täglich um 02:30 (Pfad in der .service-Datei anpassen)
sudo cp tools/systemd/mailserver-backup.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mailserver-backup.timer
systemctl list-timers mailserver-backup.timer
```

Jeder Lauf: Backup → alte Stände entfernen (14 täglich, 8 wöchentlich, 12 monatlich) →
`restic check` (sonntags zusätzlich 5 % der Daten echt gelesen). Bei einem Fehler kommt eine
Mail an `ALERT_MAIL`. Log: `/var/log/mailserver-backup.log`.

### Nach außen kopieren (rsync)

Den Repository-Ordner einfach 1:1 kopieren – er ist verschlüsselt, das Ziel muss nicht
vertrauenswürdig sein. Wichtig: **nicht während eines Backups** kopieren. Am einfachsten
übernimmt das Skript das selbst, nur nach erfolgreichem Lauf (`tools/backup.conf`):

```bash
POST_COMMAND="rsync -a --delete /backup/mailserver-restic/ backup@nas.lan:/volume1/mailserver-restic/"
```

Wer lieber vom Zielsystem aus holt (Pull, sicherer bei Ransomware), legt den Cronjob dort
nach dem Backup-Zeitpunkt an, z. B. 05:00. Ein laufendes Backup lässt sich am Lock
erkennen: `flock -n /run/mailserver-backup.lock true` schlägt fehl, solange es läuft.
Der Ordner gehört root (Rechte 700) – beim Pull also per `sudo rsync` auf der VM
(`--rsync-path="sudo rsync"`) oder als root lesen. `--delete` überträgt auch das Aufräumen; wer gelöschte Stände am Ziel länger behalten will,
lässt es weg (das Repository bleibt gültig, wird nur größer).

### Wiederherstellen

**Einzelne Mails / Ordner / ganzes Postfach** – landen im Ordner
`Wiederhergestellt-<Datum>` des Benutzers, nichts wird überschrieben:

```bash
tools/restore-mail.sh list                             # Stände mit ID und Datum
tools/restore-mail.sh folders anna@example.com         # Ordner im Backup
tools/restore-mail.sh anna@example.com INBOX           # Posteingang, letzter Stand
tools/restore-mail.sh anna@example.com Projekte/2025 4f2a91c3
tools/restore-mail.sh anna@example.com                 # ganzes Postfach
```

**Kalender, Kontakte, Konfiguration** – mit `tools/restic.sh` in einen Ordner auf dem Host
holen (Standard `/backup/restore`, im Container `/restore`):

```bash
tools/restic.sh ls latest /backup-src/volumes/dav_data/collection-root/anna@example.com
tools/restic.sh restore latest --target /restore \
    --include /backup-src/volumes/dav_data/collection-root/anna@example.com
```

Einzelne `.ics`/`.vcf`-Dateien kann der Benutzer in Thunderbird/Outlook importieren; ganze
Sammlungen bei gestopptem Radicale zurück ins Volume kopieren.

**Totalausfall** (neue VM):

1. Docker installieren, Repository-Ordner zurückkopieren, Passwortdatei anlegen.
2. Projektordner nach `/opt/mailserver` holen:
   ```bash
   docker run --rm -v /backup/mailserver-restic:/repo \
     -v /root/.mailserver-restic-password:/pw:ro -v /opt/mailserver:/target \
     -e RESTIC_REPOSITORY=/repo -e RESTIC_PASSWORD_FILE=/pw restic/restic:0.17.3 \
     restore latest:/backup-src/project --target /target
   ```
3. `docker compose up -d`, dann `docker compose down` – legt die leeren Volumes an.
4. Volumes füllen, je Volume (Beispiel `mail_data`, Projektname `mailserver`):
   ```bash
   docker run --rm -v /backup/mailserver-restic:/repo \
     -v /root/.mailserver-restic-password:/pw:ro -v mailserver_mail_data:/target \
     -e RESTIC_REPOSITORY=/repo -e RESTIC_PASSWORD_FILE=/pw restic/restic:0.17.3 \
     restore latest:/backup-src/volumes/mail_data --target /target
   ```
   Für `config_db` danach `mail.backup.db` nach `mail.db` umbenennen.
5. `docker compose up -d`, DNS/IP prüfen. DKIM-Schlüssel sind dabei, DNS bleibt gültig.

### Regelmäßig testen

Ein Backup, das nie zurückgespielt wurde, ist keins: einmal im Monat eine Testmail mit
`restore-mail.sh` zurückholen, einmal im Jahr die Totalwiederherstellung auf einer
Test-VM durchspielen.

## Hinweise

- Basis: `mail` und `rspamd` auf **Debian 13 (trixie)** mit Postfix 3.10 und **Dovecot 2.4**
  (neue Konfigurationssyntax, siehe `mail/dovecot/dovecot.conf`), Weboberfläche und Radicale
  auf Python 3.13. Prüfen der erzeugten Dovecot-Konfiguration:
  `docker compose exec mail doveconf -n`
- Ein `%`-Zeichen im LDAP-Bind-Passwort vermeiden (Radicales Config-Parser kann darüber stolpern).
- Zertifikat: Caddy erneuert automatisch, der Mail-Container prüft alle 6 h und lädt Postfix/Dovecot neu.
