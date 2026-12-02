#!/usr/bin/env python3
"""Kalender und Kontakte aus mailcow/SOGo in Radicale übernehmen.

Eingabe: JSON-Lines-Export aus der mailcow-Datenbank (siehe README,
"Kalender und Kontakte aus mailcow übernehmen"), eine Zeile pro Termin/Kontakt:
  {"user", "type": "Appointment"|"Contact", "folder", "name", "item", "content"}

Läuft im admin-Container (hat das Radicale-Volume unter /dav-data):
  docker compose cp sogo-export.jsonl admin:/tmp/sogo-export.jsonl
  docker compose exec -T admin python3 - /tmp/sogo-export.jsonl --dry-run < tools/import-sogo.py
  docker compose exec -T admin python3 - /tmp/sogo-export.jsonl            < tools/import-sogo.py
Optional: --user anna@example.com  (nur dieses Konto)

Verhalten:
  * SOGo-Ordner "personal" geht in den automatisch angelegten Kalender "kalender"
    bzw. das Adressbuch "kontakte", wenn diese noch leer sind – sonst in eigene Sammlungen
  * weitere Ordner werden als eigene Sammlungen "sogo-<ordner>" mit ihrem SOGo-Namen angelegt
  * vorhandene Einträge mit gleichem Dateinamen werden nicht überschrieben -> mehrfach ausführbar
"""
import json
import os
import re
import sys
from collections import defaultdict

ROOT = os.environ.get("DAV_ROOT", "/dav-data/collections/collection-root")
UID = GID = 5232                       # Benutzer "radicale" im Radicale-Container

args = sys.argv[1:]
dry = "--dry-run" in args
only_user = None
files = []
it = iter(args)
for a in it:
    if a == "--user":
        only_user = next(it, "").lower()
    elif not a.startswith("--"):
        files.append(a)
if not files:
    sys.exit("Aufruf: … import-sogo.py <export.jsonl> [--dry-run] [--user adresse]")

SAFE = re.compile(r"[^A-Za-z0-9._@+-]")


def safe_name(name, default):
    name = SAFE.sub("_", name or "").strip("._")
    return name[:120] or default


def mkdir(path):
    if not dry and not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)
        os.chown(path, UID, GID)


def write(path, text):
    if dry:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.chown(tmp, UID, GID)
    os.replace(tmp, path)


def items_in(path):
    try:
        return [n for n in os.listdir(path) if not n.startswith(".")]
    except FileNotFoundError:
        return []


# ------------------------------------------------------------------ einlesen
folders = defaultdict(lambda: {"name": "", "items": {}})
skipped = 0
with open(files[0], encoding="utf-8") as f:
    for lineno, line in enumerate(f, 1):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            print(f"Zeile {lineno}: kein gültiges JSON, übersprungen", file=sys.stderr)
            continue
        user = (r.get("user") or "").lower()
        kind = r.get("type")
        content = r.get("content") or ""
        if "@" not in user or kind not in ("Appointment", "Contact"):
            skipped += 1
            continue
        if only_user and user != only_user:
            continue
        marker = "BEGIN:VCALENDAR" if kind == "Appointment" else "BEGIN:VCARD"
        if marker not in content[:200].upper():
            skipped += 1
            continue
        key = (user, kind, r.get("folder") or "personal")
        folders[key]["name"] = r.get("name") or folders[key]["name"]
        ext = ".ics" if kind == "Appointment" else ".vcf"
        item = safe_name(r.get("item"), f"item{lineno}")
        if not item.endswith(ext):
            item += ext
        folders[key]["items"][item] = content.replace("\r\n", "\n").replace("\n", "\r\n")

# ------------------------------------------------------------------ schreiben
def load_map(principal):
    """Zuordnung SOGo-Ordner -> Radicale-Sammlung (für wiederholte Läufe)."""
    try:
        with open(os.path.join(principal, ".sogo-import.json"), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_map(principal, mapping):
    write(os.path.join(principal, ".sogo-import.json"), json.dumps(mapping, indent=1))


maps = {}
total_new = total_existing = 0
for (user, kind, folder), data in sorted(folders.items()):
    principal = os.path.join(ROOT, user)
    mapping = maps.setdefault(user, load_map(principal))
    key = f"{kind}/{folder}"
    target = mapping.get(key)
    if target is None:
        default = "kalender" if kind == "Appointment" else "kontakte"
        prefix = "sogo-kalender-" if kind == "Appointment" else "sogo-kontakte-"
        if folder == "personal" and default not in mapping.values() \
                and os.path.isdir(os.path.join(principal, default)) \
                and not items_in(os.path.join(principal, default)):
            target = default                               # leere Standard-Sammlung nutzen
        else:
            target = prefix + safe_name(folder, "ordner")
        mapping[key] = target
    cpath = os.path.join(principal, target)

    mkdir(principal)
    mkdir(cpath)
    props_path = os.path.join(cpath, ".Radicale.props")
    if not os.path.exists(props_path):
        props = {"tag": "VCALENDAR", "C:supported-calendar-component-set": "VEVENT,VJOURNAL,VTODO"} \
            if kind == "Appointment" else {"tag": "VADDRESSBOOK"}
        props["D:displayname"] = data["name"] or ("Kalender" if kind == "Appointment" else "Kontakte")
        write(props_path, json.dumps(props, ensure_ascii=False))

    existing = set(items_in(cpath))
    new = 0
    for item, content in data["items"].items():
        if item in existing:
            total_existing += 1
            continue
        write(os.path.join(cpath, item), content)
        new += 1
    total_new += new
    save_map(principal, mapping)
    what = "Kalender" if kind == "Appointment" else "Adressbuch"
    print(f"{user:40} {what:10} {data['name'] or folder!r:30} -> {target:20} {new:5} neu"
          f"{'  (' + str(len(data['items']) - new) + ' schon vorhanden)' if len(data['items']) - new else ''}")

print(f"\n{'PROBELAUF – nichts geschrieben. ' if dry else ''}"
      f"{total_new} Einträge neu, {total_existing} schon vorhanden, {skipped} übersprungen.")
if not dry and total_new:
    print("Radicale liest die Dateien direkt; ein Neustart ist nicht nötig.")
