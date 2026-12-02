#!/bin/bash
# Exportiert alle Kalender und Adressbücher aus mailcow/SOGo als JSON-Lines-Datei
# für tools/import-sogo.py. Läuft auf dem MAILCOW-Host im mailcow-Verzeichnis:
#
#   cd /docker/mailcow-dockerized
#   bash /pfad/zu/export-from-sogo.sh                 # -> sogo-export.jsonl
#   bash /pfad/zu/export-from-sogo.sh --check         # nur zählen, nichts exportieren
#
# Es werden nur Daten gelesen; an mailcow wird nichts verändert.
set -euo pipefail

[ -f mailcow.conf ] || { echo "Bitte im mailcow-Verzeichnis starten (mailcow.conf fehlt)." >&2; exit 1; }
# shellcheck disable=SC1091
source mailcow.conf

sql() {
    docker compose exec -T mysql-mailcow mysql -u"$DBUSER" -p"$DBPASS" "$DBNAME" -N -B --raw -e "$1"
}

echo "Ordner in SOGo:" >&2
sql "SELECT c_folder_type, COUNT(*) FROM sogo_folder_info GROUP BY c_folder_type;" >&2
echo "Einträge (Termine/Kontakte):" >&2
sql "SELECT i.c_folder_type, COUNT(*) FROM sogo_folder_info i JOIN sogo_store s ON s.c_folder_id = i.c_folder_id
     WHERE COALESCE(s.c_deleted, 0) = 0 GROUP BY i.c_folder_type;" >&2

[ "${1:-}" = "--check" ] && exit 0

sql "SELECT JSON_OBJECT('user', i.c_path2, 'type', i.c_folder_type, 'folder', i.c_path4,
                        'name', i.c_foldername, 'item', s.c_name, 'content', s.c_content)
     FROM sogo_folder_info i JOIN sogo_store s ON s.c_folder_id = i.c_folder_id
     WHERE COALESCE(s.c_deleted, 0) = 0 AND i.c_folder_type IN ('Appointment', 'Contact');" \
    > sogo-export.jsonl

echo "$(wc -l < sogo-export.jsonl) Einträge in $(pwd)/sogo-export.jsonl" >&2
