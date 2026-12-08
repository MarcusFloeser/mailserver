"""Sieve im Postfach.

Regeln/Abwesenheit der Weboberfläche:
    /var/mail/<domain>/<local>/sieve-admin/webui.sieve
    läuft per sieve_before2 bei jeder Zustellung, VOR dem Skript des Benutzers –
    unabhängig davon, welches Skript der Benutzer aktiv hat.
Skripte des Benutzers (ManageSieve, z. B. Thunderbird):
    /var/mail/<domain>/<local>/sieve/<name>.sieve
    aktiv:  /var/mail/<domain>/<local>/.dovecot.sieve -> sieve/<name>.sieve
"""
import os
import re
import time

MAIL_ROOT = "/var/mail"
VMAIL_UID = VMAIL_GID = 5000
SCRIPT_NAME = "webui"

FIELDS = {
    "from": ("Absender", '"from"'),
    "to": ("Empfänger (An/Cc)", '["to", "cc"]'),
    "subject": ("Betreff", '"subject"'),
}
OPS = {
    "contains": ("enthält", ":contains"),
    "is": ("ist genau", ":is"),
}
ACTIONS = {
    "move": "in Ordner verschieben",
    "forward": "weiterleiten (ohne Kopie)",
    "forward_copy": "weiterleiten und behalten",
    "markread": "als gelesen markieren",
    "delete": "löschen",
}

DEFAULT_SETTINGS = {
    "vacation": {"enabled": False, "start": "", "end": "", "subject": "", "body": "", "days": 1},
    "rules": [],
}


def q(text):
    """Sieve-String in Anführungszeichen, sauber escaped."""
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def multiline(text):
    """Mehrzeiliger Sieve-Text (text: ... .), Zeilen mit '.' am Anfang gedoppelt."""
    lines = str(text).replace("\r\n", "\n").split("\n")
    lines = ["." + line if line.startswith(".") else line for line in lines]
    return "text:\n" + "\n".join(lines) + "\n.\n"


def build_script(settings, addresses):
    vac = settings.get("vacation", {})
    rules = settings.get("rules", [])
    out = [
        'require ["fileinto", "mailbox", "copy", "imap4flags", "vacation", "date", "relational"];',
        "# Automatisch erzeugt von der Mail-Weboberfläche – manuelle Änderungen werden überschrieben.",
        "",
    ]

    if vac.get("enabled") and vac.get("body", "").strip():
        conds = []
        if vac.get("start"):
            conds.append(f'currentdate :value "ge" "date" {q(vac["start"])}')
        if vac.get("end"):
            conds.append(f'currentdate :value "le" "date" {q(vac["end"])}')
        args = f":days {int(vac.get('days') or 1)}"
        if vac.get("subject", "").strip():
            args += f" :subject {q(vac['subject'].strip())}"
        if addresses:
            args += " :addresses [" + ", ".join(q(a) for a in addresses) + "]"
        action = f"vacation {args} {multiline(vac['body'].strip())};"
        out.append("# ---- Abwesenheit")
        if conds:
            cond = conds[0] if len(conds) == 1 else "allof(" + ", ".join(conds) + ")"
            # Nicht einrücken: im text:-Block zählt jedes Zeichen, und die
            # Endzeile muss exakt "." sein.
            out.append(f"if {cond} {{")
            out.append(action)
            out.append("}")
        else:
            out.append(action)
        out.append("")

    if rules:
        out.append("# ---- Filter")
    for r in rules:
        field = FIELDS.get(r.get("field"))
        op = OPS.get(r.get("op"))
        if not field or not op or not r.get("value"):
            continue
        # "ist genau" bei Adressen: nur die reine Adresse vergleichen (ohne Anzeigenamen)
        kind = "address" if r["op"] == "is" and r["field"] in ("from", "to") else "header"
        test = f"{kind} {op[1]} {field[1]} {q(r['value'])}"
        act = r.get("action")
        target = r.get("target", "")
        if act == "move":
            body = f"fileinto :create {q(target)}; stop;"
        elif act == "forward":
            body = f"redirect {q(target)}; stop;"
        elif act == "forward_copy":
            body = f"redirect :copy {q(target)};"
        elif act == "markread":
            body = 'addflag "\\\\Seen";'
        elif act == "delete":
            body = "discard; stop;"
        else:
            continue
        out.append(f"if {test} {{ {body} }}")
    out.append("")
    return "\n".join(out)


def mailbox_home(email):
    local, domain = email.lower().split("@", 1)
    return os.path.join(MAIL_ROOT, domain, local)


def _mkdir_vmail(path):
    if not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)
    os.chown(path, VMAIL_UID, VMAIL_GID)


def _write_vmail(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.chown(tmp, VMAIL_UID, VMAIL_GID)
    os.replace(tmp, path)


def _remove(path):
    for p in (path, path[:-len(".sieve")] + ".svbin" if path.endswith(".sieve") else None):
        if p and os.path.lexists(p):
            os.remove(p)


def script_has_content(settings):
    vac = settings.get("vacation", {})
    return bool(settings.get("rules")) or bool(vac.get("enabled") and vac.get("body", "").strip())


def write_script(email, script, settings=None):
    """Skript der Weboberfläche schreiben (oder entfernen, wenn nichts eingestellt ist)."""
    home = mailbox_home(email)
    path = os.path.join(home, "sieve-admin", SCRIPT_NAME + ".sieve")
    if settings is not None and not script_has_content(settings):
        _remove(path)
        return
    _mkdir_vmail(os.path.join(MAIL_ROOT, email.split("@", 1)[1]))
    _mkdir_vmail(home)
    _mkdir_vmail(os.path.dirname(path))
    _write_vmail(path, script)


def migrate_old_location(email):
    """Früher lag das Skript als ~/sieve/webui.sieve und wurde als Benutzerskript aktiviert –
    das blockierte eigene Skripte. Alte Datei und Aktivierung entfernen."""
    home = mailbox_home(email)
    old = os.path.join(home, "sieve", SCRIPT_NAME + ".sieve")
    link = os.path.join(home, ".dovecot.sieve")
    changed = False
    if os.path.islink(link) and os.path.basename(os.readlink(link)) == SCRIPT_NAME + ".sieve":
        os.remove(link)
        changed = True
    if os.path.exists(old):
        _remove(old)
        changed = True
    return changed


# ------------------------------------------------------------------ Skripte des Benutzers
NAME_RE = re.compile(r"^[^/\\\x00-\x1f.][^/\\\x00-\x1f]{0,99}$")


def _user_dir(email):
    return os.path.join(mailbox_home(email), "sieve")


def _script_path(email, name):
    if not NAME_RE.match(name or ""):
        raise ValueError("Ungültiger Skriptname")
    return os.path.join(_user_dir(email), name + ".sieve")


def active_script(email):
    """Name des aktiven Benutzerskripts (None = keins)."""
    link = os.path.join(mailbox_home(email), ".dovecot.sieve")
    if not os.path.lexists(link):
        return None
    if os.path.islink(link):
        return os.path.basename(os.readlink(link)).removesuffix(".sieve")
    return "(Datei)"


REDIRECT_RE = re.compile(r'\bredirect\b[^"]*"([^"]+)"', re.I)
VACATION_RE = re.compile(r'\bvacation\b', re.I)


def summarize(text):
    """Was steckt drin? Für die Übersicht: Weiterleitungsziele, Abwesenheit."""
    # Kommentare entfernen, damit auskommentierte Regeln nicht zählen
    code = re.sub(r"#[^\n]*", "", re.sub(r"/\*.*?\*/", "", text, flags=re.S))
    return {"redirects": sorted(set(REDIRECT_RE.findall(code))),
            "vacation": bool(VACATION_RE.search(code))}


def list_user_scripts(email):
    d = _user_dir(email)
    active = active_script(email)
    out = []
    if os.path.isdir(d):
        for f in sorted(os.listdir(d), key=str.lower):
            if not f.endswith(".sieve") or f.startswith("."):
                continue
            name = f[:-6]
            path = os.path.join(d, f)
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            st = os.stat(path)
            out.append({"name": name, "active": name == active, "text": text,
                        "size": st.st_size, "mtime": st.st_mtime,
                        "changed": time.strftime("%d.%m.%Y %H:%M", time.localtime(st.st_mtime)),
                        **summarize(text)})
    return out


def read_user_script(email, name):
    with open(_script_path(email, name), encoding="utf-8", errors="replace") as f:
        return f.read()


def save_user_script(email, name, text, old_name=None):
    path = _script_path(email, name)
    _mkdir_vmail(mailbox_home(email))
    _mkdir_vmail(_user_dir(email))
    if old_name and old_name != name:
        old = _script_path(email, old_name)
        if os.path.exists(path):
            raise ValueError(f"Ein Skript „{name}“ gibt es schon")
        was_active = active_script(email) == old_name
        _remove(old)
        _write_vmail(path, text)
        if was_active:
            activate_user_script(email, name)
        return
    _write_vmail(path, text)


def activate_user_script(email, name):
    """Skript aktivieren (None = alle deaktivieren). Es ist immer höchstens eins aktiv."""
    link = os.path.join(mailbox_home(email), ".dovecot.sieve")
    if name is not None:
        _script_path(email, name)        # Name prüfen
        if not os.path.exists(_script_path(email, name)):
            raise ValueError("Skript nicht gefunden")
    if os.path.lexists(link):
        if not os.path.islink(link):
            raise ValueError("~/.dovecot.sieve ist eine Datei, kein Verweis – bitte von Hand prüfen")
        os.remove(link)
    if name is not None:
        os.symlink(os.path.join("sieve", name + ".sieve"), link)
        os.lchown(link, VMAIL_UID, VMAIL_GID)


def delete_user_script(email, name):
    if active_script(email) == name:
        activate_user_script(email, None)
    _remove(_script_path(email, name))
