"""Geburtstagskalender aus den Adressbüchern erzeugen (direkt im Radicale-Speicher).

Pro Benutzer: alle Adressbücher (Sammlungen mit tag VADDRESSBOOK) lesen, für jeden
Kontakt mit BDAY einen jährlich wiederkehrenden Ganztagstermin in der Sammlung
"geburtstage" anlegen. Erzeugte Termine heißen bday-*.ics; gelöschte Kontakte oder
entfernte Geburtstage verschwinden beim nächsten Lauf. Andere Dateien in der Sammlung
werden nicht angefasst.
"""
import datetime
import fcntl
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager

UID = GID = 5232                    # Benutzer "radicale" im Radicale-Container
COLLECTION = "geburtstage"


def _unfold(text):
    return re.sub(r"\r?\n[ \t]", "", text)


def _value(line):
    return line.split(":", 1)[1].strip() if ":" in line else ""


def _unescape(v):
    return v.replace("\\,", ",").replace("\\;", ";").replace("\\n", " ").replace("\\N", " ").replace("\\\\", "\\")


def _escape(v):
    return v.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", " ")


def parse_bday(raw):
    """-> (jahr|None, monat, tag) oder None. Versteht 19800815, 1980-08-15, --0815, --08-15, mit Uhrzeit."""
    v = raw.strip().split("T", 1)[0].replace("-", "")
    if re.fullmatch(r"\d{8}", v):
        y, m, d = int(v[:4]), int(v[4:6]), int(v[6:8])
        if y < 1800:       # manche Programme speichern 1604 o. Ä. für "Jahr unbekannt"
            y = None
    elif re.fullmatch(r"\d{4}", v):   # --MMDD
        y, m, d = None, int(v[:2]), int(v[2:])
    else:
        return None
    if not (1 <= m <= 12 and 1 <= d <= 31):
        return None
    return y, m, d


def contacts_with_birthday(vcf_text):
    """Alle Kontakte einer .vcf-Datei mit Geburtstag: [(uid, name, (y, m, d))]"""
    out = []
    for card in re.findall(r"BEGIN:VCARD.*?END:VCARD", _unfold(vcf_text), flags=re.S | re.I):
        name = uid = bday = None
        n_field = None
        for line in card.splitlines():
            key = line.split(":", 1)[0].split(";", 1)[0].upper()
            key = key.split(".", 1)[-1]          # Gruppen wie item1.BDAY
            if key == "FN" and not name:
                name = _unescape(_value(line))
            elif key == "N" and not n_field:
                parts = [_unescape(p) for p in _value(line).split(";")]
                n_field = " ".join(p for p in (parts[1:2] + parts[:1]) if p)
            elif key == "UID" and not uid:
                uid = _value(line)
            elif key == "BDAY" and not bday:
                bday = parse_bday(_value(line))
        if bday:
            out.append((uid or hashlib.sha1(card.encode()).hexdigest(), name or n_field or "Unbekannt", bday))
    return out


def _instance_date(year, m, d):
    """Datum der Wiederholung in diesem Jahr (29.02. -> 28.02. in Nicht-Schaltjahren)."""
    if (m, d) == (2, 29) and not (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)):
        return datetime.date(year, 2, 28)
    return datetime.date(year, m, d)


def event_ics(uid, name, bday, book, with_age=True, today=None):
    y, m, d = bday
    start_year = y or 2000                       # ohne Jahr: Schaltjahr, damit 29.02. gültig bleibt
    rrule = "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=-1" if (m, d) == (2, 29) else "FREQ=YEARLY"
    try:
        start = datetime.date(start_year, m, d)
    except ValueError:          # z. B. 31.02. -> ungültig, überspringen lassen
        return None
    one_day = datetime.timedelta(days=1)
    desc = f"Geboren {d:02d}.{m:02d}.{y}" if y else f"Geburtstag am {d:02d}.{m:02d}."
    desc += f" – aus dem Adressbuch „{book}“"

    def vevent(summary, dtstart, recurrence_id=None):
        lines = ["BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20260101T000000Z"]
        if recurrence_id:
            lines.append(f"RECURRENCE-ID;VALUE=DATE:{recurrence_id:%Y%m%d}")
        lines += [f"DTSTART;VALUE=DATE:{dtstart:%Y%m%d}",
                  f"DTEND;VALUE=DATE:{dtstart + one_day:%Y%m%d}"]
        if not recurrence_id:
            lines.append(f"RRULE:{rrule}")
        lines += [f"SUMMARY:{_escape(summary)}", f"DESCRIPTION:{_escape(desc)}",
                  "CATEGORIES:Geburtstag", "TRANSP:TRANSPARENT", "CLASS:PUBLIC", "END:VEVENT"]
        return lines

    out = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//mailserver//Geburtstage//DE"]
    out += vevent("🎂 " + name, start)
    # Alter: einzelne Wiederholungen (Vorjahr bis +5 Jahre) mit eigenem Titel überschreiben.
    # Das Fenster wandert jedes Jahr mit; danach greift wieder der Titel ohne Alter.
    if with_age and y:
        this_year = (today or datetime.date.today()).year
        for year in range(max(this_year - 1, y + 1), this_year + 6):
            inst = _instance_date(year, m, d)
            out += vevent(f"🎂 {name} ({year - y})", inst, recurrence_id=inst)
    out += ["END:VCALENDAR", ""]
    return "\r\n".join(out)


@contextmanager
def radicale_lock(collections_dir, timeout=30):
    """Dieselbe Sperrdatei wie Radicale, damit nicht gleichzeitig geschrieben wird."""
    path = os.path.join(collections_dir, ".Radicale.lock")
    with open(path, "a+") as f:
        # Die Datei muss Radicale gehören, sonst kann Radicale sie nicht mehr öffnen
        # ("Permission denied: .Radicale.lock"), wenn wir sie zuerst angelegt haben
        try:
            if os.fstat(f.fileno()).st_uid != UID:
                os.fchown(f.fileno(), UID, GID)
        except PermissionError:
            pass
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise TimeoutError("Radicale-Sperre nicht frei")
                time.sleep(0.5)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _props(path):
    try:
        with open(os.path.join(path, ".Radicale.props"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    try:
        os.chown(tmp, UID, GID)
    except PermissionError:
        pass
    os.replace(tmp, path)


def sync_user(principal, calendar_name="Geburtstage", color="#E8A33D", with_age=True):
    """Geburtstagskalender eines Benutzers aktualisieren. -> (neu/geändert, gelöscht)"""
    wanted = {}
    for coll in sorted(os.listdir(principal)):
        cpath = os.path.join(principal, coll)
        if coll.startswith(".") or coll == COLLECTION or not os.path.isdir(cpath):
            continue
        props = _props(cpath)
        if props.get("tag") != "VADDRESSBOOK":
            continue
        book = props.get("D:displayname") or coll
        for item in os.listdir(cpath):
            if item.startswith(".") or not os.path.isfile(os.path.join(cpath, item)):
                continue
            try:
                with open(os.path.join(cpath, item), encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            for uid, name, bday in contacts_with_birthday(text):
                ev_uid = "bday-" + hashlib.sha1(f"{coll}/{uid}".encode()).hexdigest()[:24]
                ics = event_ics(ev_uid, name, bday, book, with_age)
                if ics:
                    wanted[ev_uid + ".ics"] = ics

    # Kalender immer anlegen (auch leer) – so ist er bei allen Benutzern einheitlich vorhanden
    cal = os.path.join(principal, COLLECTION)
    if not os.path.isdir(cal):
        os.makedirs(cal)
        try:
            os.chown(cal, UID, GID)
        except PermissionError:
            pass
    if not os.path.exists(os.path.join(cal, ".Radicale.props")):
        _write(os.path.join(cal, ".Radicale.props"), json.dumps({
            "tag": "VCALENDAR", "D:displayname": calendar_name,
            "C:supported-calendar-component-set": "VEVENT", "ICAL:calendar-color": color,
            "C:calendar-description": "Automatisch aus den Adressbüchern erzeugt – Änderungen hier werden überschrieben."},
            ensure_ascii=False))

    changed = removed = 0
    for fname, content in wanted.items():
        path = os.path.join(cal, fname)
        try:
            with open(path, encoding="utf-8", newline="") as f:
                if f.read() == content:
                    continue
        except OSError:
            pass
        _write(path, content)
        changed += 1
    for fname in os.listdir(cal):
        if fname.startswith("bday-") and fname.endswith(".ics") and fname not in wanted:
            os.remove(os.path.join(cal, fname))
            removed += 1
    return changed, removed


def sync_all(root, calendar_name="Geburtstage", with_age=True):
    """Alle Benutzer unter collection-root. -> {benutzer: (geändert, gelöscht)}"""
    result = {}
    if not os.path.isdir(root):
        return result
    with radicale_lock(os.path.dirname(root)):
        for user in sorted(os.listdir(root)):
            principal = os.path.join(root, user)
            if user.startswith(".") or "@" not in user or not os.path.isdir(principal):
                continue
            c, r = sync_user(principal, calendar_name, with_age=with_age)
            if c or r:
                result[user] = (c, r)
    return result
