"""Kleine Verwaltungsoberfläche für den Mailserver.

Benutzer + Passwörter kommen aus LDAP (nur lesend).
Domains und Aliase liegen in einer SQLite-Datenbank, die Postfix direkt abfragt.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import urllib.error
import urllib.request
import secrets
import shutil
import sqlite3
import threading
import time
from functools import wraps

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from ldap3 import Connection, Server, SUBTREE
from ldap3.core.exceptions import LDAPException
from ldap3.utils.conv import escape_filter_chars

import birthdays
import sieve

DB_PATH = os.environ.get("DB_PATH", "/data/config/mail.db")
MAIL_HOSTNAME = os.environ["MAIL_HOSTNAME"]
LDAP_URI = os.environ["LDAP_URI"]
LDAP_BASE_DN = os.environ["LDAP_BASE_DN"]
LDAP_BIND_DN = os.environ["LDAP_BIND_DN"]
LDAP_BIND_PW = os.environ["LDAP_BIND_PW"]
LDAP_USER_FILTER = os.environ["LDAP_USER_FILTER"]
LDAP_MAIL_ATTR = os.environ.get("LDAP_MAIL_ATTR", "mail")
# Optionales Standard-LDAP-Attribut mit dem Speicherlimit, z. B. description: quota=10G
# (hat Vorrang vor der Weboberfläche)
LDAP_QUOTA_ATTR = os.environ.get("LDAP_QUOTA_ATTR", "").strip()
# Verteiler aus LDAP: Eintrag mit cn = Verteiler-Adresse, mail-Werte = Empfänger
# (gleiche Werte wie im Mail-Container; leerer Filter = aus)
LDAP_ALIAS_FILTER = os.environ.get("LDAP_ALIAS_FILTER", "(&(cn=%s)(mail=*))").strip()
LDAP_ALIAS_BASE_DN = os.environ.get("LDAP_ALIAS_BASE_DN", "").strip() or LDAP_BASE_DN
# Attribut mit der Verteiler-Adresse: aus dem Filter abgeleitet, z. B. (uid=%s) -> uid
_m = re.search(r"\(([A-Za-z][\w-]*)=%s\)", LDAP_ALIAS_FILTER)
LDAP_ALIAS_ATTR = os.environ.get("LDAP_ALIAS_ATTR", "").strip() or (_m.group(1) if _m else "cn")
LDAP_QUOTA_SYNC_SECONDS = int(os.environ.get("LDAP_QUOTA_SYNC_SECONDS", "300"))
QUEUE_API_URL = os.environ.get("QUEUE_API_URL", "http://mail:8081")
MAIL_ROOT = "/var/mail"
DAV_ROOT = os.environ.get("DAV_ROOT", "/dav-data/collections/collection-root")
DAV_BIRTHDAYS = os.environ.get("DAV_BIRTHDAYS", "true").lower() in ("1", "true", "yes", "ja")
DAV_BIRTHDAY_CALENDAR = os.environ.get("DAV_BIRTHDAY_CALENDAR", "Geburtstage").strip() or "Geburtstage"
DAV_BIRTHDAY_SECONDS = int(os.environ.get("DAV_BIRTHDAY_SECONDS", "900"))
DAV_BIRTHDAY_AGE = os.environ.get("DAV_BIRTHDAY_AGE", "true").lower() in ("1", "true", "yes", "ja")
AUTH_POLICY_URL = os.environ.get("AUTH_POLICY_URL", "http://mail:8082")
DKIM_DIR = os.environ.get("DKIM_DIR", "/dkim")
DKIM_SELECTOR = os.environ.get("DKIM_SELECTOR", "mail")
QUOTA_DEFAULT_MB = int(os.environ.get("QUOTA_DEFAULT_MB", "5120"))
DOVEADM_URL = os.environ.get("DOVEADM_URL", "http://mail:8080/doveadm/v1")
DOVEADM_API_KEY = os.environ.get("DOVEADM_API_KEY", "")
ADMIN_USERS = {u.strip().lower() for u in os.environ.get("ADMIN_USERS", "").split(",") if u.strip()}

QUOTA_RE = re.compile(r"^\s*(?:quota\s*[=:]\s*)?(\d+(?:[.,]\d+)?)\s*([MGT]i?B?)?\s*$", re.I)
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,63}$")

app = Flask(__name__)
# Läuft immer hinter einem Reverse-Proxy (Caddy oder nginx): dessen Angaben
# zu Protokoll/Host/Client-IP übernehmen
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ["SECRET_KEY"]
app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax")


# ------------------------------------------------------------------ Datenbank
def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS domains (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            active INTEGER NOT NULL DEFAULT 1,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS aliases (
            id INTEGER PRIMARY KEY,
            source TEXT NOT NULL,
            destination TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (source, destination)
        );
        -- Zusätzliche Absenderadressen: 'login' darf als 'sender' senden.
        -- sender = 'x@domain.tld' (einzelne Adresse) oder '@domain.tld' (ganze Domain)
        CREATE TABLE IF NOT EXISTS senders (
            id INTEGER PRIMARY KEY,
            sender TEXT NOT NULL,
            login TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (sender, login)
        );
        -- Abweichendes Speicherlimit pro Postfach (MB, 0 = unbegrenzt).
        -- Kein Eintrag = Standard aus QUOTA_DEFAULT_MB.
        CREATE TABLE IF NOT EXISTS quotas (
            email TEXT PRIMARY KEY,
            quota_mb INTEGER NOT NULL
        );
        -- Wer darf an einen Verteiler/Alias senden (liest list-policy.py im Mail-Container)
        --   mode: internal = nur angemeldete Benutzer, selected = nur Logins in allowed
        CREATE TABLE IF NOT EXISTS list_policies (
            address TEXT PRIMARY KEY,
            mode TEXT NOT NULL CHECK (mode IN ('internal', 'selected')),
            allowed TEXT NOT NULL DEFAULT ''
        );
        -- Abwesenheit + Filterregeln je Postfach (JSON), daraus wird das Sieve-Skript erzeugt
        CREATE TABLE IF NOT EXISTS sieve_settings (
            email TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        -- Rundmails an alle Postfächer (Verlauf)
        CREATE TABLE IF NOT EXISTS broadcasts (
            id INTEGER PRIMARY KEY,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            admin TEXT NOT NULL,
            sender TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            target TEXT NOT NULL,
            sent INTEGER NOT NULL DEFAULT 0,
            failed TEXT NOT NULL DEFAULT ''
        );
        -- Spamfilter: Positiv-/Negativliste (daraus entstehen die Map-Dateien für rspamd)
        --   list: white | black    kind: addr | domain | ip
        CREATE TABLE IF NOT EXISTS spam_lists (
            id INTEGER PRIMARY KEY,
            list TEXT NOT NULL CHECK (list IN ('white', 'black')),
            kind TEXT NOT NULL CHECK (kind IN ('addr', 'domain', 'ip')),
            value TEXT NOT NULL,
            comment TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (list, kind, value)
        );
        -- Abgleich aus dem LDAP-Attribut LDAP_QUOTA_ATTR (wird komplett neu geschrieben)
        CREATE TABLE IF NOT EXISTS ldap_quotas (
            email TEXT PRIMARY KEY,
            quota_mb INTEGER NOT NULL
        );
    """)
    if con.execute("SELECT COUNT(*) FROM domains").fetchone()[0] == 0:
        for d in os.environ.get("INITIAL_DOMAINS", "").split(","):
            d = d.strip().lower()
            if DOMAIN_RE.match(d):
                con.execute("INSERT OR IGNORE INTO domains (name) VALUES (?)", (d,))
    con.commit()
    con.close()
    # Postfix (läuft im anderen Container als Benutzer 'postfix') muss lesen dürfen
    os.chmod(DB_PATH, 0o644)


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


def active_domains():
    return {r["name"] for r in db().execute("SELECT name FROM domains WHERE active = 1")}


# ------------------------------------------------------------------ LDAP
def ldap_server():
    """LDAP-Server; bei ldaps:// mit Zertifikatsprüfung wie in Dovecot/Postfix."""
    tls = None
    if LDAP_URI.lower().startswith("ldaps://"):
        import ssl
        from ldap3 import Tls
        verify = os.environ.get("LDAP_TLS_VERIFY", "yes").lower() not in ("no", "false", "0")
        tls = Tls(validate=ssl.CERT_REQUIRED if verify else ssl.CERT_NONE,
                  ca_certs_file=os.environ.get("LDAP_CA_FILE") or "/etc/ssl/certs/ca-certificates.crt")
    return Server(LDAP_URI, connect_timeout=5, tls=tls)


def ldap_reader():
    return Connection(ldap_server(), LDAP_BIND_DN, LDAP_BIND_PW,
                      auto_bind=True, receive_timeout=10)


def ldap_filter(value):
    return LDAP_USER_FILTER.replace("%s", value)


def ldap_authenticate(email, password):
    """True, wenn E-Mail + Passwort gegen LDAP gültig sind."""
    if not password:
        return False
    try:
        conn = ldap_reader()
        conn.search(LDAP_BASE_DN, ldap_filter(escape_filter_chars(email)), SUBTREE,
                    attributes=[LDAP_MAIL_ATTR])
        if len(conn.entries) != 1:
            return False
        user_dn = conn.entries[0].entry_dn
        conn.unbind()
        user = Connection(ldap_server(), user_dn, password)
        ok = user.bind()
        user.unbind()
        return ok
    except LDAPException:
        return False


def ldap_all_addresses():
    """Alle Mailadressen von LDAP-Benutzern mit Postfach-Flag – unabhängig vom Domain-Status."""
    conn = ldap_reader()
    conn.search(LDAP_BASE_DN, ldap_filter("*"), SUBTREE, attributes=[LDAP_MAIL_ATTR])
    addrs = {m.strip().lower() for e in conn.entries
             for m in e.entry_attributes_as_dict.get(LDAP_MAIL_ATTR, []) if "@" in m}
    conn.unbind()
    return addrs


def dir_size(path):
    total = files = 0
    for root, _dirs, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(root, n))
                files += 1
            except OSError:
                pass
    return total, files


def last_change(path):
    """Jüngste Änderung an neuen/gelesenen Mails (Maildir new/cur aller Ordner)."""
    latest = 0
    for root, dirs, _names in os.walk(path):
        for d in ("new", "cur"):
            if d in dirs:
                try:
                    latest = max(latest, os.path.getmtime(os.path.join(root, d)))
                except OSError:
                    pass
    return latest


def mailbox_dirs():
    """Postfächer auf der Platte: {adresse: pfad}"""
    found = {}
    if not os.path.isdir(MAIL_ROOT):
        return found
    for domain in os.listdir(MAIL_ROOT):
        dpath = os.path.join(MAIL_ROOT, domain)
        if domain.startswith(".") or not os.path.isdir(dpath) or not DOMAIN_RE.match(domain):
            continue
        for local in os.listdir(dpath):
            lpath = os.path.join(dpath, local)
            if not local.startswith(".") and os.path.isdir(lpath):
                found[f"{local}@{domain}".lower()] = lpath
    return found


def orphaned_mailboxes():
    """Postfächer mit Daten auf der Platte, aber ohne aktiven LDAP-Benutzer.

    Wirft RuntimeError, wenn LDAP keinen einzigen Benutzer liefert – dann wäre sonst
    bei einer Störung jedes Postfach "verwaist".
    """
    active = ldap_all_addresses()
    if not active:
        raise RuntimeError("LDAP liefert keinen einzigen Benutzer – Liste aus Sicherheitsgründen nicht angezeigt.")
    on_disk = mailbox_dirs()
    dav = set(os.listdir(DAV_ROOT)) if os.path.isdir(DAV_ROOT) else set()
    dav = {d.lower() for d in dav}
    domains = {r["name"]: r["active"] for r in db().execute("SELECT name, active FROM domains")}
    result = []
    for addr in sorted(set(on_disk) | (dav - active), key=lambda a: (a.split("@")[-1], a)):
        if addr in active or "@" not in addr:
            continue
        path = on_disk.get(addr)
        size, files = dir_size(path) if path else (0, 0)
        dav_path = os.path.join(DAV_ROOT, addr)
        dav_size = dir_size(dav_path)[0] if os.path.isdir(dav_path) else None
        changed = last_change(path) if path else 0
        domain = addr.split("@", 1)[1]
        result.append({
            "email": addr, "size": size, "files": files, "dav_size": dav_size,
            "changed": time.strftime("%d.%m.%Y", time.localtime(changed)) if changed else "–",
            "domain_state": "aktiv" if domains.get(domain) else ("inaktiv" if domain in domains else "unbekannt"),
            "settings": sum(db().execute(q, (addr,)).fetchone()[0] for q in (
                "SELECT COUNT(*) FROM aliases WHERE destination = ?",
                "SELECT COUNT(*) FROM senders WHERE login = ?",
                "SELECT COUNT(*) FROM sieve_settings WHERE email = ?",
                "SELECT COUNT(*) FROM quotas WHERE email = ?")),
        })
    return result


def delete_mailbox_everywhere(addr):
    """Postfach endgültig löschen: Mails, Kalender/Kontakte, Einstellungen. Gibt Protokoll zurück."""
    done = []
    path = mailbox_dirs().get(addr)
    if path and os.path.realpath(path).startswith(os.path.realpath(MAIL_ROOT) + os.sep):
        shutil.rmtree(path)
        done.append("Mails")
    dav_path = os.path.join(DAV_ROOT, addr)
    if os.path.isdir(dav_path) and os.path.realpath(dav_path).startswith(os.path.realpath(DAV_ROOT) + os.sep):
        shutil.rmtree(dav_path)
        done.append("Kalender/Kontakte")
    con = db()
    n = 0
    n += con.execute("DELETE FROM aliases WHERE destination = ?", (addr,)).rowcount
    n += con.execute("DELETE FROM senders WHERE login = ? OR sender = ?", (addr, addr)).rowcount
    n += con.execute("DELETE FROM sieve_settings WHERE email = ?", (addr,)).rowcount
    n += con.execute("DELETE FROM quotas WHERE email = ?", (addr,)).rowcount
    n += con.execute("DELETE FROM ldap_quotas WHERE email = ?", (addr,)).rowcount
    # aus "erlaubte Absender" von Verteilern entfernen
    for row in con.execute("SELECT address, allowed FROM list_policies WHERE mode = 'selected'").fetchall():
        entries = [e for e in row["allowed"].split() if e.lower() != addr]
        if len(entries) != len(row["allowed"].split()):
            n += 1
            if entries:
                con.execute("UPDATE list_policies SET allowed = ? WHERE address = ?", ("\n".join(entries), row["address"]))
            else:   # niemand mehr erlaubt -> auf "nur intern" zurückfallen statt offen
                con.execute("UPDATE list_policies SET mode = 'internal', allowed = '' WHERE address = ?", (row["address"],))
    con.commit()
    if n:
        done.append(f"{n} Einstellung(en)")
    app.logger.warning("Postfach %s endgültig gelöscht von %s: %s", addr, session.get("user"), ", ".join(done) or "nichts gefunden")
    return done


def ldap_user_exists(email):
    conn = ldap_reader()
    conn.search(LDAP_BASE_DN, ldap_filter(escape_filter_chars(email)), SUBTREE,
                attributes=[LDAP_MAIL_ATTR])
    found = len(conn.entries) > 0
    conn.unbind()
    return found


def parse_quota(values):
    """Erster gültiger Quota-Wert aus einem (ggf. mehrwertigen) Attribut, in MB.

    Akzeptiert z. B. 'quota=10G', 'quota: 500M', '10GB', '2048' (= MB), 'quota=0' (unbegrenzt).
    Alles andere (normaler Beschreibungstext) wird ignoriert.
    """
    if isinstance(values, (str, int)):
        values = [values]
    factor = {"M": 1, "G": 1024, "T": 1024 * 1024}
    for v in values:
        m = QUOTA_RE.match(str(v))
        if m:
            number = float(m.group(1).replace(",", "."))
            unit = (m.group(2) or "M")[0].upper()
            return round(number * factor[unit])
    return None


def ldap_lists():
    """Verteiler aus LDAP (nur Anzeige): cn = Verteiler-Adresse, mail-Werte = Empfänger."""
    if not LDAP_ALIAS_FILTER:
        return []
    conn = ldap_reader()
    conn.search(LDAP_ALIAS_BASE_DN, LDAP_ALIAS_FILTER.replace("%s", "*"), SUBTREE,
                attributes=[LDAP_ALIAS_ATTR, LDAP_MAIL_ATTR])
    result = []
    for e in conn.entries:
        attrs = e.entry_attributes_as_dict
        dests = sorted({m.strip().lower() for m in attrs.get(LDAP_MAIL_ATTR, [])})
        for addr in attrs.get(LDAP_ALIAS_ATTR, []):
            addr = str(addr).strip().lower()
            if "@" in addr:    # nur Einträge, deren Adress-Attribut eine Mailadresse ist
                result.append({"source": addr, "destinations": dests, "dn": e.entry_dn,
                               "domain": addr.split("@", 1)[1]})
    conn.unbind()
    return sorted(result, key=lambda a: (a["source"].split("@", 1)[1], a["source"]))


def ldap_mailboxes():
    """Alle LDAP-Benutzer, deren Mailadresse zu einer aktiven Domain gehört."""
    conn = ldap_reader()
    conn.search(LDAP_BASE_DN, ldap_filter("*"), SUBTREE,
                attributes=[LDAP_MAIL_ATTR, "cn", "displayName"] + ([LDAP_QUOTA_ATTR] if LDAP_QUOTA_ATTR else []))
    domains = active_domains()
    result = []
    for e in conn.entries:
        attrs = e.entry_attributes_as_dict
        name = (attrs.get("displayName") or attrs.get("cn") or [""])[0]
        ldap_mb = parse_quota(attrs.get(LDAP_QUOTA_ATTR, [])) if LDAP_QUOTA_ATTR else None
        for addr in attrs.get(LDAP_MAIL_ATTR, []):
            addr = addr.lower()
            if "@" in addr and addr.split("@", 1)[1] in domains:
                result.append({"email": addr, "name": name, "ldap_mb": ldap_mb})
    conn.unbind()
    return sorted(result, key=lambda m: (m["email"].split("@")[1], m["email"]))


def dovecot_quota(emails):
    """Belegung + Limit je Postfach über die doveadm-HTTP-API (ein Request für alle).

    Rückgabe: {email: {"used": Bytes, "limit": Bytes oder None}}
    """
    if not emails:
        return {}
    cmds = [["quotaGet", {"user": e}, str(i)] for i, e in enumerate(emails)]
    req = urllib.request.Request(
        DOVEADM_URL, data=json.dumps(cmds).encode(), method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "X-Dovecot-API " + base64.b64encode(DOVEADM_API_KEY.encode()).decode()})
    with urllib.request.urlopen(req, timeout=20) as resp:
        answer = json.load(resp)

    result = {}
    for kind, data, tag in answer:
        if kind != "doveadmResponse":
            continue
        for row in data:
            if row.get("type") == "STORAGE":
                limit = row.get("limit", "-")
                result[emails[int(tag)]] = {
                    "used": int(row.get("value") or 0) * 1024,          # KiB -> Bytes
                    "limit": int(limit) * 1024 if limit not in ("-", "", None) else None,
                }
    return result


def store_ldap_quotas(boxes):
    """Schreibt die LDAP-Limits nach SQLite, wo Dovecot sie liest."""
    con = sqlite3.connect(DB_PATH, timeout=10)
    with con:
        con.execute("DELETE FROM ldap_quotas")
        con.executemany("INSERT OR REPLACE INTO ldap_quotas (email, quota_mb) VALUES (?, ?)",
                        [(m["email"], m["ldap_mb"]) for m in boxes if m["ldap_mb"] is not None])
    con.close()


def ldap_quota_sync_loop():
    while True:
        try:
            store_ldap_quotas(ldap_mailboxes_standalone())
        except Exception as exc:  # LDAP kurz weg: alte Werte bleiben stehen
            app.logger.warning("LDAP-Quota-Abgleich fehlgeschlagen: %s", exc)
        time.sleep(LDAP_QUOTA_SYNC_SECONDS)


def ldap_mailboxes_standalone():
    """ldap_mailboxes() außerhalb eines Requests (eigene DB-Verbindung)."""
    with app.app_context():
        try:
            return ldap_mailboxes()
        finally:
            close_db(None)


@app.template_filter("split_domain")
def split_domain(addr):
    return str(addr).rsplit("@", 1)[-1]


@app.template_filter("filesize")
def filesize(n):
    if n is None:
        return "–"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ------------------------------------------------------------------ Login / CSRF
def login_required(view):
    """Jeder angemeldete Postfach-Benutzer."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    """Nur Benutzer aus ADMIN_USERS."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            return redirect(url_for("login", next=request.path))
        if not session.get("admin"):
            abort(403)
        return view(*args, **kwargs)
    return wrapper


@app.before_request
def csrf_protect():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
        abort(400, "Ungültiges Formular-Token")


@app.context_processor
def inject_globals():
    return {"csrf": session.get("csrf"), "user": session.get("user"),
            "is_admin": session.get("admin", False), "mail_hostname": MAIL_HOSTNAME}


def auth_policy(path, payload):
    """Sperrdienst im Mail-Container (gemeinsam mit IMAP/SMTP). Fehler = nicht blockieren."""
    try:
        req = urllib.request.Request(AUTH_POLICY_URL + path, data=json.dumps(payload).encode(),
                                     headers={"X-Api-Key": DOVEADM_API_KEY,
                                              "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.load(resp)
    except Exception:
        return {"status": 0}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        ip = request.remote_addr or ""
        pwhash = hmac.new(app.secret_key.encode(), f"{email}:{password}".encode(), hashlib.sha256).hexdigest()[:8]
        verdict = auth_policy("/?command=allow", {"login": email, "remote": ip, "protocol": "web"})
        if verdict.get("status", 0) < 0:
            auth_policy("/?command=report", {"login": email, "remote": ip, "protocol": "web",
                                             "success": False, "policy_reject": True})
            flash("Zu viele fehlgeschlagene Anmeldungen – bitte später erneut versuchen.", "error")
            return render_template("login.html"), 429
        if verdict.get("status", 0) > 0:
            time.sleep(min(verdict["status"], 10))
        # Nur Admins – Benutzer verwalten ihre Filter per ManageSieve (z. B. Thunderbird)
        ok = email in ADMIN_USERS and ldap_authenticate(email, password)
        auth_policy("/?command=report", {"login": email, "remote": ip, "protocol": "web",
                                         "pwhash": pwhash, "success": ok, "policy_reject": False})
        if ok:
            session.clear()
            session["user"] = email
            session["admin"] = True
            session["csrf"] = secrets.token_urlsafe(32)
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))
        flash("Anmeldung fehlgeschlagen oder keine Admin-Berechtigung.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------------ Start
@app.get("/")
@login_required
def index():
    return redirect(url_for("mailboxes"))


# ------------------------------------------------------------------ Domains
@app.get("/domains")
@admin_required
def domains():
    rows = db().execute("""
        SELECT d.*, (SELECT COUNT(*) FROM aliases a
                     WHERE a.source LIKE '%@' || d.name) AS alias_count
        FROM domains d ORDER BY d.name""").fetchall()
    return render_template("domains.html", domains=rows)


@app.post("/domains/add")
@admin_required
def domain_add():
    name = request.form.get("name", "").strip().lower()
    if not DOMAIN_RE.match(name):
        flash(f"Ungültiger Domainname: {name}", "error")
    else:
        try:
            db().execute("INSERT INTO domains (name) VALUES (?)", (name,))
            db().commit()
            flash(f"Domain {name} angelegt.", "ok")
        except sqlite3.IntegrityError:
            flash(f"Domain {name} existiert bereits.", "error")
    return redirect(url_for("domains"))


@app.post("/domains/<int:did>/toggle")
@admin_required
def domain_toggle(did):
    db().execute("UPDATE domains SET active = 1 - active WHERE id = ?", (did,))
    db().commit()
    return redirect(url_for("domains"))


@app.post("/domains/<int:did>/delete")
@admin_required
def domain_delete(did):
    row = db().execute("SELECT name FROM domains WHERE id = ?", (did,)).fetchone()
    if row:
        db().execute("DELETE FROM aliases WHERE source LIKE ?", ("%@" + row["name"],))
        db().execute("DELETE FROM senders WHERE sender LIKE ?", ("%@" + row["name"],))
        db().execute("DELETE FROM domains WHERE id = ?", (did,))
        db().commit()
        flash(f"Domain {row['name']} und ihre Aliase gelöscht. "
              "Postfächer auf der Platte bleiben erhalten.", "ok")
    return redirect(url_for("domains"))


@app.get("/domains/<int:did>/dns")
@admin_required
def domain_dns(did):
    row = db().execute("SELECT * FROM domains WHERE id = ?", (did,)).fetchone()
    if not row:
        abort(404)
    return render_template("dns.html", domain=row, dkim=dkim_record(row["name"]),
                           dkim_selector=DKIM_SELECTOR)


def dkim_record(domain):
    """DKIM-TXT-Wert aus der von rspamd erzeugten Datei (None = noch nicht da)."""
    path = os.path.join(DKIM_DIR, f"{domain}.{DKIM_SELECTOR}.txt")
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return None
    # Datei im BIND-Format: ... TXT ( "v=DKIM1; k=rsa; " "p=MIIB..." ) ;
    value = "".join(re.findall(r'"([^"]*)"', raw)).replace(" ", "").replace(";", "; ").strip()
    value = re.sub(r";\s*$", "", value)
    # Für DNS-Oberflächen, die 255-Zeichen-Blöcke brauchen
    chunks = [value[i:i + 250] for i in range(0, len(value), 250)]
    return {"value": value, "chunks": chunks}


# ------------------------------------------------------------------ Aliase
@app.get("/aliases")
@admin_required
def aliases():
    rows = [dict(r, domain=r["source"].split("@", 1)[1]) for r in db().execute(
        "SELECT * FROM aliases ORDER BY substr(source, instr(source, '@') + 1), source, destination")]
    doms = db().execute("SELECT name FROM domains ORDER BY name").fetchall()
    ldap_rows, ldap_error = [], None
    try:
        ldap_rows = ldap_lists()
    except LDAPException as exc:
        ldap_error = str(exc)
    policies = {r["address"]: r for r in db().execute("SELECT * FROM list_policies")}
    return render_template("aliases.html", aliases=rows, domains=doms, ldap_lists=ldap_rows, policies=policies,
                           ldap_error=ldap_error, ldap_alias_enabled=bool(LDAP_ALIAS_FILTER),
                           ldap_alias_base=LDAP_ALIAS_BASE_DN, mail_attr=LDAP_MAIL_ATTR,
                           alias_attr=LDAP_ALIAS_ATTR,
                           active_domains=active_domains())


@app.post("/aliases/add")
@admin_required
def alias_add():
    local = request.form.get("local", "").strip().lower()
    domain = request.form.get("domain", "").strip().lower()
    dests = [d.strip().lower() for d in re.split(r"[,\s]+", request.form.get("destination", "")) if d.strip()]
    source = f"{local}@{domain}" if local else f"@{domain}"   # leer = Catch-All

    if domain not in {r["name"] for r in db().execute("SELECT name FROM domains")}:
        flash("Unbekannte Domain.", "error")
    elif local and not EMAIL_RE.match(source):
        flash(f"Ungültige Adresse: {source}", "error")
    elif not dests or not all(EMAIL_RE.match(d) for d in dests):
        flash("Bitte gültige Zieladresse(n) angeben.", "error")
    else:
        for d in dests:
            db().execute("INSERT OR IGNORE INTO aliases (source, destination) VALUES (?, ?)", (source, d))
        db().commit()
        flash(f"Alias {source} → {', '.join(dests)} angelegt.", "ok")
    return redirect(url_for("aliases"))


@app.route("/aliases/policy", methods=["GET", "POST"])
@admin_required
def alias_policy():
    """Wer darf an eine Verteiler-/Alias-Adresse senden?"""
    address = request.values.get("address", "").strip().lower()
    if not EMAIL_RE.match(address):
        abort(404)
    if request.method == "POST":
        mode = request.form.get("mode", "all")
        entries = [e.strip().lower() for e in re.split(r"[,\s]+", request.form.get("allowed", "")) if e.strip()]
        bad = [e for e in entries if not (EMAIL_RE.match(e) or (e.startswith("@") and DOMAIN_RE.match(e[1:])))]
        if mode not in ("all", "internal", "selected"):
            abort(400)
        if bad:
            flash("Ungültige Einträge: " + ", ".join(bad), "error")
        elif mode == "selected" and not entries:
            flash("Bitte mindestens einen erlaubten Absender angeben.", "error")
        else:
            if mode == "all":
                db().execute("DELETE FROM list_policies WHERE address = ?", (address,))
            else:
                db().execute("INSERT INTO list_policies (address, mode, allowed) VALUES (?, ?, ?) "
                             "ON CONFLICT(address) DO UPDATE SET mode = excluded.mode, allowed = excluded.allowed",
                             (address, mode, "\n".join(sorted(set(entries))) if mode == "selected" else ""))
            db().commit()
            flash(f"{address}: " + {"all": "jeder darf senden.", "internal": "nur interne Benutzer dürfen senden.",
                                     "selected": f"{len(set(entries))} Absender dürfen senden."}[mode], "ok")
            return redirect(url_for("aliases"))
    row = db().execute("SELECT * FROM list_policies WHERE address = ?", (address,)).fetchone()
    # Empfänger anzeigen (Hilfe beim Auswählen)
    members = [r["destination"] for r in db().execute(
        "SELECT destination FROM aliases WHERE source = ? ORDER BY destination", (address,))]
    try:
        members += next((l["destinations"] for l in ldap_lists() if l["source"] == address), [])
    except LDAPException:
        pass
    return render_template("alias_policy.html", address=address, policy=row,
                           allowed=request.form.get("allowed") if request.method == "POST" else (row["allowed"] if row else ""),
                           members=sorted(set(members)))


@app.post("/aliases/<int:aid>/toggle")
@admin_required
def alias_toggle(aid):
    db().execute("UPDATE aliases SET active = 1 - active WHERE id = ?", (aid,))
    db().commit()
    return redirect(url_for("aliases"))


@app.post("/aliases/<int:aid>/delete")
@admin_required
def alias_delete(aid):
    db().execute("DELETE FROM aliases WHERE id = ?", (aid,))
    db().commit()
    return redirect(url_for("aliases"))


# ------------------------------------------------------------------ Absender
@app.get("/senders")
@admin_required
def senders():
    rows = db().execute("SELECT * FROM senders ORDER BY login, "
                        "substr(sender, instr(sender, '@') + 1), sender").fetchall()
    doms = db().execute("SELECT name FROM domains ORDER BY name").fetchall()
    return render_template("senders.html", senders=rows, domains=doms)


@app.post("/senders/add")
@admin_required
def sender_add():
    login = request.form.get("login", "").strip().lower()
    local = request.form.get("local", "").strip().lower()
    domain = request.form.get("domain", "").strip().lower()
    sender = f"{local}@{domain}" if local else f"@{domain}"   # leer = ganze Domain

    # Nur eigene Domains – fremde Adressen würden an SPF/DMARC scheitern
    if domain not in {r["name"] for r in db().execute("SELECT name FROM domains")}:
        flash("Unbekannte Domain.", "error")
    elif local and not EMAIL_RE.match(sender):
        flash(f"Ungültige Absenderadresse: {sender}", "error")
    elif not EMAIL_RE.match(login):
        flash("Bitte die Mailadresse (Login) des Benutzers angeben.", "error")
    else:
        try:
            exists = ldap_user_exists(login)
        except LDAPException:
            exists = True   # LDAP gerade nicht erreichbar – nicht blockieren
        if not exists:
            flash(f"Kein LDAP-Benutzer mit Login {login} gefunden.", "error")
        else:
            db().execute("INSERT OR IGNORE INTO senders (sender, login) VALUES (?, ?)",
                         (sender, login))
            db().commit()
            what = f"jeder Adresse @{domain}" if not local else sender
            flash(f"{login} darf jetzt mit {what} senden.", "ok")
    return redirect(url_for("senders"))


@app.post("/senders/<int:sid>/delete")
@admin_required
def sender_delete(sid):
    db().execute("DELETE FROM senders WHERE id = ?", (sid,))
    db().commit()
    return redirect(url_for("senders"))


# ------------------------------------------------------------------ Abwesenheit & Filter
def target_user():
    """Postfach aus ?user= (wird aus der Postfach-Liste aufgerufen)."""
    email = request.values.get("user", "").strip().lower()
    if not EMAIL_RE.match(email):
        abort(404)
    return email


def load_settings(email):
    row = db().execute("SELECT data FROM sieve_settings WHERE email = ?", (email,)).fetchone()
    settings = json.loads(json.dumps(sieve.DEFAULT_SETTINGS))
    if row:
        settings.update(json.loads(row["data"]))
    return settings


def own_addresses(email):
    """Adressen, auf die die Abwesenheitsnotiz antworten soll."""
    addrs = {email}
    addrs |= {r["source"] for r in db().execute(
        "SELECT source FROM aliases WHERE destination = ? AND active = 1 AND source NOT LIKE '@%'", (email,))}
    addrs |= {r["sender"] for r in db().execute(
        "SELECT sender FROM senders WHERE login = ? AND sender NOT LIKE '@%'", (email,))}
    # LDAP-Verteiler bewusst nicht: sonst ginge die Abwesenheitsnotiz mit der
    # Verteiler-Adresse als Absender an alle, die an den Verteiler schreiben.
    return sorted(addrs)


def save_settings(email, settings):
    db().execute("INSERT INTO sieve_settings (email, data) VALUES (?, ?) "
                 "ON CONFLICT(email) DO UPDATE SET data = excluded.data, updated = CURRENT_TIMESTAMP",
                 (email, json.dumps(settings)))
    db().commit()
    sieve.write_script(email, sieve.build_script(settings, own_addresses(email)), settings)


def back(endpoint, email):
    return redirect(url_for(endpoint, user=email))


@app.route("/mailbox/vacation", methods=["GET", "POST"])
@admin_required
def vacation():
    email = target_user()
    settings = load_settings(email)
    if request.method == "POST":
        v = {
            "enabled": request.form.get("enabled") == "1",
            "start": request.form.get("start", "").strip(),
            "end": request.form.get("end", "").strip(),
            "subject": request.form.get("subject", "").strip()[:200],
            "body": request.form.get("body", "").strip()[:5000],
            "days": max(1, min(30, int(request.form.get("days") or 1) if (request.form.get("days") or "1").isdigit() else 1)),
        }
        date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        if any(d and not date_re.match(d) for d in (v["start"], v["end"])):
            flash("Ungültiges Datum.", "error")
        elif v["start"] and v["end"] and v["end"] < v["start"]:
            flash("Das Ende liegt vor dem Beginn.", "error")
        elif v["enabled"] and not v["body"]:
            flash("Bitte einen Text für die Abwesenheitsnotiz eingeben.", "error")
        else:
            settings["vacation"] = v
            save_settings(email, settings)
            flash("Abwesenheitsnotiz " + ("aktiviert." if v["enabled"] else "gespeichert (aus)."), "ok")
            return back("vacation", email)
    return render_template("vacation.html", email=email, v=settings["vacation"],
                           addresses=own_addresses(email), active=sieve.active_script(email))


@app.route("/mailbox/filters", methods=["GET", "POST"])
@admin_required
def filters():
    email = target_user()
    settings = load_settings(email)
    if request.method == "POST":
        r = {k: request.form.get(k, "").strip() for k in ("field", "op", "value", "action", "target")}
        if r["field"] not in sieve.FIELDS or r["op"] not in sieve.OPS or r["action"] not in sieve.ACTIONS:
            flash("Ungültige Regel.", "error")
        elif not r["value"]:
            flash("Bitte einen Suchbegriff angeben.", "error")
        elif r["action"] == "move" and not r["target"]:
            flash("Bitte einen Zielordner angeben.", "error")
        elif r["action"] in ("forward", "forward_copy") and not EMAIL_RE.match(r["target"].lower()):
            flash("Bitte eine gültige Weiterleitungsadresse angeben.", "error")
        else:
            if r["action"] in ("forward", "forward_copy"):
                r["target"] = r["target"].lower()
            elif r["action"] != "move":
                r["target"] = ""
            settings["rules"].append(r)
            save_settings(email, settings)
            flash("Regel hinzugefügt.", "ok")
            return back("filters", email)
    return render_template("filters.html", email=email, rules=settings["rules"],
                           fields=sieve.FIELDS, ops=sieve.OPS, actions=sieve.ACTIONS,
                           active=sieve.active_script(email))


def sieve_check(text):
    """Skript vom Mail-Container prüfen lassen -> (ok, Fehlertext)."""
    try:
        res = queue_api("/sieve/check", {"script": text})
        return bool(res.get("ok")), res.get("errors", "")
    except Exception as exc:
        return None, f"Prüfung nicht möglich: {exc}"


@app.route("/mailbox/sieve", methods=["GET", "POST"])
@admin_required
def user_sieve():
    """Sieve-Skripte des Benutzers (aus Thunderbird & Co.) ansehen und bearbeiten."""
    email = target_user()
    name = request.values.get("script", "").strip()
    text, errors = None, None
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        old_name = request.form.get("old_name", "").strip() or None
        text = request.form.get("text", "").replace("\r\n", "\n")
        if not sieve.NAME_RE.match(name):
            flash("Ungültiger Name (keine / oder \\, nicht mit Punkt beginnen).", "error")
        else:
            ok, errors = sieve_check(text)
            if ok is False:
                flash("Das Skript enthält Fehler und wurde nicht gespeichert.", "error")
            else:
                try:
                    sieve.save_user_script(email, name, text, old_name)
                    if request.form.get("activate") == "1":
                        sieve.activate_user_script(email, name)
                    flash(f"Skript „{name}“ gespeichert." + (" (Ungeprüft: " + errors + ")" if ok is None else ""),
                          "ok" if ok else "error")
                    return redirect(url_for("user_sieve", user=email, script=name))
                except ValueError as exc:
                    flash(str(exc), "error")
    scripts = sieve.list_user_scripts(email)
    current = next((sc for sc in scripts if sc["name"] == name), None)
    if text is None and current:
        text = current["text"]
    admin_settings = load_settings(email)
    return render_template("user_sieve.html", email=email, scripts=scripts, current=current,
                           name=name if (current or request.method == "POST") else "",
                           text=text if text is not None else "", errors=errors,
                           new=request.args.get("new") == "1" or (request.method == "POST" and not current),
                           admin_active=sieve.script_has_content(admin_settings),
                           active=sieve.active_script(email))


@app.post("/mailbox/sieve/<op>")
@admin_required
def user_sieve_change(op):
    email = target_user()
    name = request.form.get("script", "").strip()
    try:
        if op == "activate":
            sieve.activate_user_script(email, name)
            flash(f"„{name}“ ist jetzt aktiv.", "ok")
        elif op == "deactivate":
            sieve.activate_user_script(email, None)
            flash("Kein Benutzerskript mehr aktiv.", "ok")
        elif op == "delete":
            sieve.delete_user_script(email, name)
            flash(f"„{name}“ gelöscht.", "ok")
            return redirect(url_for("user_sieve", user=email))
        else:
            abort(404)
    except ValueError as exc:
        flash(str(exc), "error")
    return redirect(url_for("user_sieve", user=email, script=name))


@app.post("/mailbox/filters/<int:idx>/<op>")
@admin_required
def filter_change(idx, op):
    email = target_user()
    settings = load_settings(email)
    rules = settings["rules"]
    if 0 <= idx < len(rules):
        if op == "delete":
            rules.pop(idx)
        elif op == "up" and idx > 0:
            rules[idx - 1], rules[idx] = rules[idx], rules[idx - 1]
        elif op == "down" and idx < len(rules) - 1:
            rules[idx + 1], rules[idx] = rules[idx], rules[idx + 1]
        save_settings(email, settings)
    return back("filters", email)


# ------------------------------------------------------------------ Sperren (Fehlanmeldungen)
def auth_policy_get(path):
    req = urllib.request.Request(AUTH_POLICY_URL + path, headers={"X-Api-Key": DOVEADM_API_KEY})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


@app.get("/bans")
@admin_required
def bans():
    data, error = {"bans": [], "watch": [], "settings": {}}, None
    try:
        data = auth_policy_get("/bans")
    except Exception as exc:
        error = str(exc)
    now = time.time()
    for b in data["bans"]:
        b["since_txt"] = time.strftime("%d.%m. %H:%M", time.localtime(b["since"]))
        b["left_min"] = max(1, round((b["until"] - now) / 60))
    return render_template("bans.html", error=error, **data)


@app.post("/bans/unban")
@admin_required
def unban():
    ip = request.form.get("ip", "").strip()
    res = auth_policy("/unban", {"ip": ip})
    flash(f"{ip} entsperrt." if res.get("done") else f"{ip} war nicht (mehr) gesperrt.", "ok")
    return redirect(url_for("bans"))



# ------------------------------------------------------------------ Spamfilter-Listen
# rspamd (anderer Container) liest diese Dateien aus dem gemeinsamen Volume und lädt sie bei
# Änderungen von selbst neu (spätestens nach etwa einer Minute).
SPAM_MAP_DIR = os.path.join(os.path.dirname(DB_PATH), "rspamd")
SPAM_KINDS = {"addr": "Adresse", "domain": "Domain", "ip": "IP / Netz"}


def classify_spam_entry(raw):
    """Eingabe -> (kind, normalisierter Wert) oder (None, Fehlermeldung)."""
    v = raw.strip().lower().rstrip(".")
    if not v:
        return None, None
    try:
        net = ipaddress.ip_network(v, strict=False)
        return "ip", str(net) if "/" in v else str(net.network_address)
    except ValueError:
        pass
    if v.startswith("*."):
        v = v[2:]
    if v.startswith("@"):
        v = v[1:]
        return ("domain", v) if DOMAIN_RE.match(v) else (None, raw)
    if "@" in v:
        return ("addr", v) if EMAIL_RE.match(v) else (None, raw)
    return ("domain", v) if DOMAIN_RE.match(v) else (None, raw)


def write_spam_maps():
    os.makedirs(SPAM_MAP_DIR, exist_ok=True)
    rows = db().execute("SELECT list, kind, value FROM spam_lists ORDER BY value").fetchall()
    for lst in ("white", "black"):
        for kind in SPAM_KINDS:
            values = [r["value"] for r in rows if r["list"] == lst and r["kind"] == kind]
            if kind == "domain":
                # Domain gilt auch für alle Subdomains (glob-Map)
                values = [x for v in values for x in (v, "*." + v)]
            path = os.path.join(SPAM_MAP_DIR, f"{lst}_{kind}.map")
            content = "".join(v + "\n" for v in values)
            try:
                with open(path, encoding="utf-8") as f:
                    if f.read() == content:
                        continue
            except FileNotFoundError:
                pass
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)


@app.get("/spamlists")
@admin_required
def spamlists():
    rows = db().execute("SELECT * FROM spam_lists ORDER BY list DESC, kind, value").fetchall()
    return render_template("spamlists.html", rows=rows, kinds=SPAM_KINDS,
                           white=[r for r in rows if r["list"] == "white"],
                           black=[r for r in rows if r["list"] == "black"])


@app.post("/spamlists/add")
@admin_required
def spamlist_add():
    lst = request.form.get("list")
    if lst not in ("white", "black"):
        abort(400)
    comment = request.form.get("comment", "").strip()[:200]
    added, bad = [], []
    for raw in re.split(r"[,;\s]+", request.form.get("values", "")):
        kind, value = classify_spam_entry(raw)
        if kind:
            cur = db().execute("INSERT OR IGNORE INTO spam_lists (list, kind, value, comment) VALUES (?, ?, ?, ?)",
                               (lst, kind, value, comment))
            if cur.rowcount:
                added.append(value)
            # steht der Eintrag auf der anderen Liste, dort entfernen
            db().execute("DELETE FROM spam_lists WHERE list != ? AND kind = ? AND value = ?", (lst, kind, value))
        elif value:
            bad.append(value)
    db().commit()
    write_spam_maps()
    name = "Positivliste" if lst == "white" else "Sperrliste"
    if added:
        flash(f"{len(added)} Eintrag/Einträge zur {name} hinzugefügt: " + ", ".join(added[:10])
              + (" …" if len(added) > 10 else "") + ". Wirksam in spätestens einer Minute.", "ok")
    if bad:
        flash("Nicht erkannt: " + ", ".join(bad), "error")
    if not added and not bad:
        flash("Nichts Neues eingetragen.", "ok")
    return redirect(url_for("spamlists"))


@app.post("/spamlists/<int:sid>/delete")
@admin_required
def spamlist_delete(sid):
    db().execute("DELETE FROM spam_lists WHERE id = ?", (sid,))
    db().commit()
    write_spam_maps()
    return redirect(url_for("spamlists"))



# ------------------------------------------------------------------ Rundmail
# Wird per doveadm direkt in den Posteingang gelegt (nicht über SMTP): kommt sicher an,
# löst keine Weiterleitungen und Abwesenheitsnotizen aus und landet nie im Spam.
def build_broadcast(from_name, from_addr, to_addr, to_name, subject, body):
    from email.message import EmailMessage
    from email.utils import formataddr, formatdate, make_msgid
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg["To"] = formataddr((to_name, to_addr)) if to_name else to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=from_addr.split("@", 1)[1])
    msg["Auto-Submitted"] = "auto-generated"
    msg["Precedence"] = "bulk"
    msg["X-Mailserver-Rundmail"] = "1"
    msg.set_content(body, cte="quoted-printable")
    return msg.as_string()


def broadcast_recipients(domains):
    seen, out = set(), []
    for m in ldap_mailboxes():
        if m["email"] in seen or (domains and m["email"].split("@", 1)[1] not in domains):
            continue
        seen.add(m["email"])
        out.append(m)
    return out


@app.route("/broadcast", methods=["GET", "POST"])
@admin_required
def broadcast():
    doms = sorted(active_domains())
    me = session.get("user", "")
    f = {
        "from_name": request.form.get("from_name", "Systemadministration").strip()[:100],
        "from_addr": request.form.get("from_addr", "").strip().lower()
                     or (f"postmaster@{doms[0]}" if doms else ""),
        "subject": request.form.get("subject", "").strip()[:200],
        "body": request.form.get("body", "").replace("\r\n", "\n").strip()[:50000],
        "domains": request.form.getlist("domains") if request.method == "POST" else [],
    }
    try:
        recipients = broadcast_recipients(set(f["domains"]))
        ldap_error = None
    except LDAPException as exc:
        recipients, ldap_error = [], str(exc)

    if request.method == "POST":
        mode = request.form.get("mode")
        if not EMAIL_RE.match(f["from_addr"]):
            flash("Bitte eine gültige Absenderadresse angeben.", "error")
        elif not f["subject"] or not f["body"]:
            flash("Betreff und Text dürfen nicht leer sein.", "error")
        elif mode not in ("test", "send"):
            abort(400)
        else:
            if mode == "test":
                targets = [{"email": me, "name": ""}]
            else:
                targets = recipients
                if str(len(targets)) != request.form.get("confirm_count"):
                    flash("Die Zahl der Empfänger hat sich geändert – bitte noch einmal prüfen.", "error")
                    targets = []
            if targets:
                subject = ("[TEST] " if mode == "test" else "") + f["subject"]
                msgs = [{"user": t["email"],
                         "raw": build_broadcast(f["from_name"], f["from_addr"], t["email"], t.get("name", ""),
                                                subject, f["body"])} for t in targets]
                results = {}
                try:
                    for i in range(0, len(msgs), 50):
                        results.update(queue_api("/broadcast", {"messages": msgs[i:i + 50]}, timeout=120)["results"])
                except Exception as exc:
                    flash(f"Mail-Container nicht erreichbar: {exc}", "error")
                failed = {u: e for u, e in results.items() if e}
                ok = len(results) - len(failed)
                if mode == "send":
                    db().execute("INSERT INTO broadcasts (admin, sender, subject, body, target, sent, failed) "
                                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (me, f["from_addr"], f["subject"], f["body"],
                                  ", ".join(f["domains"]) or "alle Domains", ok,
                                  "\n".join(f"{u}: {e}" for u, e in failed.items())))
                    db().commit()
                if ok:
                    flash(f"Testmail an {me} zugestellt." if mode == "test"
                          else f"Rundmail an {ok} Postfächer zugestellt.", "ok")
                if failed:
                    flash("Nicht zugestellt: " + "; ".join(f"{u} ({e})" for u, e in list(failed.items())[:10])
                          + (" …" if len(failed) > 10 else ""), "error")
                if mode == "send" and ok and not failed:
                    return redirect(url_for("broadcast"))

    history = db().execute("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 20").fetchall()
    return render_template("broadcast.html", f=f, domains=doms, recipients=recipients,
                           ldap_error=ldap_error, history=history, me=me)


# ------------------------------------------------------------------ Mail-Warteschlange
QUEUE_NAMES = {"active": "wird gesendet", "deferred": "zurückgestellt", "hold": "angehalten",
               "incoming": "eingehend", "maildrop": "eingehend"}
QUEUE_ACTIONS = {"delete": "gelöscht", "hold": "angehalten", "release": "freigegeben",
                 "retry": "zum erneuten Senden markiert"}


def queue_api(path, payload=None, timeout=30):
    req = urllib.request.Request(
        QUEUE_API_URL + path, method="POST" if payload is not None else "GET",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"X-Api-Key": DOVEADM_API_KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            msg = json.load(exc).get("error")
        except Exception:
            msg = str(exc)
        raise RuntimeError(msg)


@app.get("/queue")
@admin_required
def queue():
    q = request.args.get("q", "").strip().lower()
    which = request.args.get("which", "")
    items, error = [], None
    try:
        items = queue_api("/queue")["items"]
    except Exception as exc:
        error = str(exc)
    counts = {}
    for it in items:
        counts[it.get("queue_name")] = counts.get(it.get("queue_name"), 0) + 1
        it["recipients"] = it.get("recipients", [])
        it["arrival"] = time.strftime("%d.%m.%Y %H:%M", time.localtime(it.get("arrival_time", 0)))
        it["age_h"] = (time.time() - it.get("arrival_time", time.time())) / 3600
    # Absender mit vielen Mails in der Warteschlange (typisch für Spam/Backscatter)
    by_sender = {}
    for it in items:
        by_sender[it.get("sender") or "<>"] = by_sender.get(it.get("sender") or "<>", 0) + 1
    top_senders = sorted(((n, s) for s, n in by_sender.items() if n >= 3), reverse=True)[:10]
    if which:
        items = [it for it in items if it.get("queue_name") == which]
    if q:
        items = [it for it in items if q in (it.get("sender") or "").lower()
                 or q in it.get("queue_id", "").lower()
                 or any(q in r.get("address", "").lower() for r in it["recipients"])]
    items.sort(key=lambda it: it.get("arrival_time", 0), reverse=True)
    return render_template("queue.html", items=items, error=error, counts=counts, q=q, which=which,
                           names=QUEUE_NAMES, top_senders=top_senders, total=sum(counts.values()))


@app.get("/queue/<qid>")
@admin_required
def queue_item(qid):
    if not re.fullmatch(r"[0-9A-Za-z]{5,32}", qid):
        abort(404)
    try:
        data = queue_api(f"/queue/{qid}")
    except Exception as exc:
        flash(f"Mail {qid}: {exc}", "error")
        return redirect(url_for("queue"))
    text = data["text"]
    # postcat-Ausgabe besteht aus Abschnitten "*** NAME queue/ID ***"
    names = {"ENVELOPE RECORDS": "Umschlag", "MESSAGE CONTENTS": "Inhalt",
             "HEADER EXTRACTED": "Zusatzangaben", "MESSAGE FILE END": None}
    parts = re.split(r"^\*\*\* (.+?) \*\*\*$", text, flags=re.M)
    sections = []
    for name, content in zip(parts[1::2], parts[2::2]):
        key = next((k for k in names if name.startswith(k)), name)
        label = names.get(key, name)
        if label and content.strip():
            sections.append((label, content.strip("\n")))
    return render_template("queue_item.html", qid=qid, sections=sections or [("Inhalt", text)],
                           truncated=len(text) >= 200_000)


@app.post("/queue/action")
@admin_required
def queue_action():
    action = request.form.get("action", "")
    ids = request.form.getlist("ids")
    sender = request.form.get("sender")
    back_to = request.form.get("back") or url_for("queue")
    if not back_to.startswith("/") or back_to.startswith("//"):
        back_to = url_for("queue")
    try:
        if sender is not None:   # alle Mails eines Absenders
            ids = [it["queue_id"] for it in queue_api("/queue")["items"] if (it.get("sender") or "<>") == sender]
        if action == "flush":
            queue_api("/queue/flush", {})
            flash("Alle zurückgestellten Mails werden erneut gesendet.", "ok")
        elif action in QUEUE_ACTIONS and ids:
            res = queue_api("/queue/action", {"action": action, "ids": ids})
            flash(f"{res.get('done', 0)} Mail(s) {QUEUE_ACTIONS[action]}."
                  + (f" ({res['message']})" if res.get("message") and not res.get("done") else ""),
                  "ok" if res.get("done") else "error")
        else:
            flash("Keine Mails ausgewählt.", "error")
    except Exception as exc:
        flash(f"Warteschlange: {exc}", "error")
    return redirect(back_to)


# ------------------------------------------------------------------ Postfächer
@app.get("/mailboxes")
@admin_required
def mailboxes():
    boxes, error, quota_error = [], None, None
    try:
        boxes = ldap_mailboxes()
        if LDAP_QUOTA_ATTR:
            store_ldap_quotas(boxes)   # Änderungen in LDAP sofort übernehmen
    except LDAPException as exc:
        error = str(exc)

    custom = {r["email"]: r["quota_mb"] for r in db().execute("SELECT * FROM quotas")}
    try:
        usage = dovecot_quota([m["email"] for m in boxes])
    except Exception as exc:  # Mail-Container nicht erreichbar o. Ä.
        usage, quota_error = {}, str(exc)

    for m in boxes:
        u = usage.get(m["email"], {})
        m["used"] = u.get("used")
        m["limit"] = u.get("limit")
        m["percent"] = (min(100, round(100 * m["used"] / m["limit"]))
                        if m["used"] is not None and m["limit"] else None)
        mb = custom.get(m["email"])
        m["custom_gb"] = "" if mb is None else f"{round(mb / 1024, 2):g}"
        if m["ldap_mb"] is not None:
            m["source"] = "LDAP"
            m["ldap_gb"] = "unbegrenzt" if m["ldap_mb"] == 0 else f"{round(m['ldap_mb'] / 1024, 2):g} GB"
        else:
            m["source"] = "Weboberfläche" if mb is not None else "Standard"
    # Status Abwesenheit/Filter für die Übersicht
    today = time.strftime("%Y-%m-%d")
    sieve_rows = {r["email"]: json.loads(r["data"]) for r in db().execute("SELECT * FROM sieve_settings")}
    for m in boxes:
        st = sieve_rows.get(m["email"], {})
        v = st.get("vacation", {})
        m["vacation"] = None
        if v.get("enabled"):
            if v.get("end") and v["end"] < today:
                m["vacation"] = None
            elif v.get("start") and v["start"] > today:
                m["vacation"] = "geplant"
            else:
                m["vacation"] = "aktiv"
        m["rule_count"] = len(st.get("rules", []))
        # Skripte des Benutzers (ManageSieve): aktives Skript und darin enthaltene Weiterleitungen
        try:
            us = [x for x in sieve.list_user_scripts(m["email"]) if x["active"]]
        except OSError:
            us = []
        m["user_script"] = us[0]["name"] if us else None
        m["user_redirects"] = us[0]["redirects"] if us else []
        m["user_vacation"] = bool(us and us[0]["vacation"])
    total = sum(m["used"] or 0 for m in boxes)
    orphan_count = None
    if boxes and not error:
        try:
            active = ldap_all_addresses()
            orphan_count = len([a for a in mailbox_dirs() if a not in active]) if active else None
        except LDAPException:
            pass
    return render_template("mailboxes.html", mailboxes=boxes, error=error, orphan_count=orphan_count,
                           quota_error=quota_error, total=total,
                           default_mb=QUOTA_DEFAULT_MB, ldap_quota_attr=LDAP_QUOTA_ATTR)


@app.get("/mailboxes/orphans")
@admin_required
def orphans():
    items, error = [], None
    try:
        items = orphaned_mailboxes()
    except (LDAPException, RuntimeError) as exc:
        error = str(exc)
    return render_template("orphans.html", items=items, error=error,
                           total=sum(i["size"] + (i["dav_size"] or 0) for i in items),
                           # Volume eingebunden? (collection-root fehlt auch, wenn noch niemand Kalender hat)
                           dav_mounted=os.path.isdir(os.environ.get("DAV_MOUNT", "/dav-data")))


@app.post("/mailboxes/orphans/delete")
@admin_required
def orphan_delete():
    addr = request.form.get("email", "").strip().lower()
    confirm = request.form.get("confirm", "").strip().lower()
    if not EMAIL_RE.match(addr) or confirm != addr:
        flash("Zum Löschen die Adresse exakt eintippen.", "error")
        return redirect(url_for("orphans"))
    try:   # unmittelbar vor dem Löschen erneut prüfen
        active = ldap_all_addresses()
    except LDAPException as exc:
        flash(f"LDAP nicht erreichbar – nichts gelöscht ({exc}).", "error")
        return redirect(url_for("orphans"))
    if not active or addr in active:
        flash(f"{addr} ist (wieder) ein aktiver LDAP-Benutzer oder LDAP liefert niemanden – nichts gelöscht.", "error")
        return redirect(url_for("orphans"))
    done = delete_mailbox_everywhere(addr)
    flash(f"{addr} endgültig gelöscht: {', '.join(done) or 'keine Daten gefunden'}.", "ok")
    return redirect(url_for("orphans"))


@app.post("/mailboxes/quota")
@admin_required
def mailbox_quota():
    email = request.form.get("email", "").strip().lower()
    value = request.form.get("quota_gb", "").strip().replace(",", ".")
    if not EMAIL_RE.match(email):
        abort(400)
    if value == "":
        db().execute("DELETE FROM quotas WHERE email = ?", (email,))
        flash(f"{email}: Standardlimit gesetzt.", "ok")
    else:
        try:
            mb = round(float(value) * 1024)
            if mb < 0:
                raise ValueError
        except ValueError:
            flash("Bitte eine Zahl in GB angeben (0 = unbegrenzt).", "error")
            return redirect(url_for("mailboxes"))
        db().execute("INSERT INTO quotas (email, quota_mb) VALUES (?, ?) "
                     "ON CONFLICT(email) DO UPDATE SET quota_mb = excluded.quota_mb", (email, mb))
        flash(f"{email}: Limit {'unbegrenzt' if mb == 0 else value + ' GB'}.", "ok")
    db().commit()
    return redirect(url_for("mailboxes"))


init_db()
with app.app_context():
    write_spam_maps()     # Map-Dateien für rspamd immer vorhanden
    # Skripte der Weboberfläche an den neuen Ort (sieve_before2) verlegen
    try:
        for _r in db().execute("SELECT email, data FROM sieve_settings").fetchall():
            _st = json.loads(json.dumps(sieve.DEFAULT_SETTINGS)); _st.update(json.loads(_r["data"]))
            if os.path.isdir(sieve.mailbox_home(_r["email"])):
                sieve.migrate_old_location(_r["email"])
                sieve.write_script(_r["email"], sieve.build_script(_st, own_addresses(_r["email"])), _st)
    except Exception as _exc:          # Volume nicht eingebunden o. Ä. – beim nächsten Speichern
        app.logger.warning("Sieve-Umstellung: %s", _exc)

if LDAP_QUOTA_ATTR:
    threading.Thread(target=ldap_quota_sync_loop, daemon=True).start()


def birthday_loop():
    """Geburtstagskalender aus den Adressbüchern aller Benutzer pflegen."""
    time.sleep(30)
    while True:
        try:
            for user, (changed, removed) in birthdays.sync_all(DAV_ROOT, DAV_BIRTHDAY_CALENDAR, DAV_BIRTHDAY_AGE).items():
                app.logger.warning("Geburtstage %s: %d neu/geändert, %d entfernt", user, changed, removed)
        except Exception as exc:
            app.logger.warning("Geburtstagskalender: %s", exc)
        time.sleep(DAV_BIRTHDAY_SECONDS)


# Nur ein gunicorn-Worker übernimmt den Abgleich (Sperrdatei), sonst liefen mehrere parallel
if DAV_BIRTHDAYS and os.path.isdir(os.path.dirname(DAV_ROOT)):
    import fcntl
    try:
        _bday_lock = open("/tmp/birthdays.lock", "w")
        fcntl.flock(_bday_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        threading.Thread(target=birthday_loop, daemon=True).start()
    except BlockingIOError:
        pass
