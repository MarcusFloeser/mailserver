#!/usr/bin/env python3
"""Sperre bei wiederholten Fehlanmeldungen (Dovecot Auth Policy + Weboberfläche).

Dovecot fragt vor jeder Anmeldung (IMAP, SMTP-AUTH von Postfix, ManageSieve)
  POST /?command=allow   {"login": ..., "remote": IP, ...}
und meldet danach das Ergebnis
  POST /?command=report  {..., "success": true|false, "policy_reject": bool}
Antwort: {"status": 0} = erlaubt, -1 = ablehnen, >0 = so viele Sekunden verzögern.

Regeln (per Umgebungsvariable einstellbar):
  * IP mit AUTH_MAX_FAILURES Fehlversuchen in AUTH_WINDOW_MIN Minuten
    -> AUTH_BAN_MIN Minuten gesperrt (auch mit richtigem Passwort)
  * Dasselbe falsche Passwort für dasselbe Konto zählt nur einmal (z. B. Handy
    mit altem Passwort, das ständig neu versucht) – Raten mit vielen Passwörtern zählt voll
  * IP mit erfolgreicher Anmeldung in den letzten AUTH_TRUST_HOURS Stunden:
    AUTH_TRUST_FACTOR-fache Grenze (Büro mit dynamischer IP)
  * Konto mit vielen Fehlversuchen (von beliebigen IPs) -> nur verzögert, nie gesperrt
    (sonst könnte ein Angreifer Benutzer gezielt aussperren)
  * AUTH_WHITELIST: IPs, Netze oder Hostnamen (DynDNS, alle 5 min neu aufgelöst)
    werden nie gesperrt
Erfolgreiche Anmeldung setzt den Zähler der IP zurück.

Verwaltung (Weboberfläche, Header X-Api-Key = DOVEADM_API_KEY):
  GET /bans, POST /unban {"ip": ...}
Die Weboberfläche nutzt allow/report mit Schlüssel ebenfalls für ihren Login.
Sperren liegen im Speicher und gelten bis zum Ablauf oder Neustart des Containers.
"""
import hmac
import ipaddress
import json
import os
import socket
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_FAILS = int(os.environ.get("AUTH_MAX_FAILURES", "10"))
WINDOW = int(os.environ.get("AUTH_WINDOW_MIN", "15")) * 60
BAN = int(os.environ.get("AUTH_BAN_MIN", "60")) * 60
ACCOUNT_SLOWDOWN = int(os.environ.get("AUTH_ACCOUNT_SLOWDOWN", "20"))   # Fehlversuche je Konto
TRUST = float(os.environ.get("AUTH_TRUST_HOURS", "24")) * 3600
TRUST_FACTOR = int(os.environ.get("AUTH_TRUST_FACTOR", "5"))
API_KEY = os.environ.get("DOVEADM_API_KEY", "")
WHITELIST = []          # feste Netze
WHITELIST_HOSTS = []    # Hostnamen (DynDNS)
for entry in os.environ.get("AUTH_WHITELIST", "").replace(",", " ").split():
    try:
        WHITELIST.append(ipaddress.ip_network(entry, strict=False))
    except ValueError:
        if all(c.isalnum() or c in "-." for c in entry) and "." in entry:
            WHITELIST_HOSTS.append(entry.lower())
        else:
            print(f"[auth-policy] ungültiger Eintrag in AUTH_WHITELIST: {entry}", flush=True)
host_ips = {}           # hostname -> set(ip)

lock = threading.Lock()
ip_fails = defaultdict(deque)        # ip -> (Zeitpunkt, Login+Passwort-Hash)
trusted = {}                         # ip -> bis wann vertrauenswürdig (nach Erfolg)
acct_fails = defaultdict(deque)      # login -> Zeitpunkte
bans = {}                            # ip -> {"until": ts, "since": ts, "fails": n, "logins": set}
recent_logins = defaultdict(set)     # ip -> versuchte Logins (für die Anzeige)


def log(msg):
    print(f"[auth-policy] {msg}", flush=True)


def whitelisted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.is_loopback or any(addr in n for n in WHITELIST):
        return True
    return any(str(addr) in ips for ips in host_ips.values())


def resolve_loop():
    """DynDNS-Namen der Ausnahmeliste alle 5 Minuten neu auflösen."""
    while WHITELIST_HOSTS:
        for host in WHITELIST_HOSTS:
            try:
                ips = {str(ipaddress.ip_address(ai[4][0])) for ai in socket.getaddrinfo(host, None)}
            except (socket.gaierror, ValueError):
                ips = host_ips.get(host, set())     # bei DNS-Problemen alten Stand behalten
            if ips != host_ips.get(host):
                log(f"Ausnahme {host} = {', '.join(sorted(ips)) or '(nicht auflösbar)'}")
                with lock:
                    host_ips[host] = ips
                    for ip in ips:                   # neue Adresse sofort entsperren
                        bans.pop(ip, None)
                        ip_fails.pop(ip, None)
        time.sleep(300)


def prune(q, now):
    while q and (q[0][0] if isinstance(q[0], tuple) else q[0]) < now - WINDOW:
        q.popleft()


def limit_for(ip, now):
    return MAX_FAILS * TRUST_FACTOR if trusted.get(ip, 0) > now else MAX_FAILS


def check(ip, login):
    now = time.time()
    with lock:
        b = bans.get(ip)
        if b and b["until"] > now:
            return -1, "Zu viele fehlgeschlagene Anmeldungen, IP vorübergehend gesperrt"
        if b:
            del bans[ip]
        if login:
            q = acct_fails[login]
            prune(q, now)
            if len(q) >= ACCOUNT_SLOWDOWN:
                return 5, ""        # Konto wird angegriffen: bremsen, nicht sperren
    return 0, ""


def report(ip, login, success, policy_reject, pwhash=""):
    if policy_reject:
        return                      # Ablehnung durch die Sperre selbst nicht nochmal zählen
    now = time.time()
    with lock:
        if success:
            ip_fails.pop(ip, None)
            recent_logins.pop(ip, None)
            if ip and TRUST > 0:
                trusted[ip] = now + TRUST
            return
        if not ip or whitelisted(ip):
            return
        q = ip_fails[ip]
        prune(q, now)
        # Dasselbe falsche Passwort für dasselbe Konto nur einmal zählen
        key = f"{login}:{pwhash}" if pwhash else f"{login}:{now}"
        if any(k == key for _, k in q):
            return
        q.append((now, key))
        if login:
            acct_fails[login].append(now)
            recent_logins[ip].add(login)
        if len(q) >= limit_for(ip, now) and ip not in bans:
            bans[ip] = {"until": now + BAN, "since": now, "fails": len(q),
                        "logins": sorted(recent_logins[ip])[:20]}
            log(f"{ip} gesperrt für {BAN // 60} min ({len(q)} Fehlversuche, Logins: "
                f"{', '.join(sorted(recent_logins[ip])[:5]) or '-'})")
            ip_fails.pop(ip, None)
            recent_logins.pop(ip, None)


def cleanup_loop():
    while True:
        time.sleep(300)
        now = time.time()
        with lock:
            for d in (ip_fails, acct_fails):
                for k in list(d):
                    prune(d[k], now)
                    if not d[k]:
                        del d[k]
            for ip in [i for i, b in bans.items() if b["until"] <= now]:
                del bans[ip]
            for ip in [i for i in recent_logins if i not in ip_fails]:
                del recent_logins[ip]
            for ip in [i for i, t in trusted.items() if t <= now]:
                del trusted[ip]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _trusted(self):
        """Dovecot (localhost) oder Weboberfläche mit Schlüssel."""
        if self.client_address[0] in ("127.0.0.1", "::1"):
            return True
        key = self.headers.get("X-Api-Key", "")
        return bool(API_KEY) and hmac.compare_digest(key, API_KEY)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        if not self._trusted():
            return self._send(403, {"error": "forbidden"})
        if urlparse(self.path).path == "/bans":
            now = time.time()
            with lock:
                items = [{"ip": ip, "until": b["until"], "since": b["since"], "fails": b["fails"],
                          "logins": b["logins"]} for ip, b in bans.items() if b["until"] > now]
                watch = [{"ip": ip, "fails": len(q), "limit": limit_for(ip, now),
                          "trusted": trusted.get(ip, 0) > now} for ip, q in ip_fails.items() if q]
            return self._send(200, {"bans": sorted(items, key=lambda x: -x["since"]),
                                    "watch": sorted(watch, key=lambda x: -x["fails"])[:20],
                                    "settings": {"max_failures": MAX_FAILS, "window_min": WINDOW // 60,
                                                 "ban_min": BAN // 60,
                                                 "trust_hours": TRUST / 3600, "trust_factor": TRUST_FACTOR,
                                                 "whitelist": [str(n) for n in WHITELIST] +
                                                 [f"{h} ({', '.join(sorted(host_ips.get(h, []))) or 'nicht aufgelöst'})"
                                                  for h in WHITELIST_HOSTS]}})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._trusted():
            return self._send(403, {"error": "forbidden"})
        try:
            url = urlparse(self.path)
            data = self._body()
            if url.path == "/unban":
                ip = str(data.get("ip", ""))
                with lock:
                    found = bans.pop(ip, None) is not None
                    ip_fails.pop(ip, None)
                if found:
                    log(f"{ip} manuell entsperrt")
                return self._send(200, {"done": found})
            command = parse_qs(url.query).get("command", [""])[0]
            ip = str(data.get("remote", "")).strip()
            login = str(data.get("login", "")).strip().lower()
            if command == "allow":
                # Admin-Zugriff (postfach*admin) nur per IMAP und ManageSieve (Filter) –
                # nicht zum Senden über SMTP im Namen des Benutzers
                proto = str(data.get("protocol", "")).lower()
                target = str(data.get("login_user", "")).strip().lower()
                if target and proto not in ("imap", "sieve"):
                    log(f"{ip} Admin-Zugriff {login} auf {target} über {proto or '?'} abgelehnt (nur IMAP/Sieve)")
                    return self._send(200, {"status": -1, "msg": "Admin-Zugriff nur per IMAP/ManageSieve"})
                if target:
                    log(f"{ip} Admin-Zugriff: {login} öffnet Postfach {target}")
                status, msg = check(ip, login)
                return self._send(200, {"status": status, "msg": msg})
            if command == "report":
                report(ip, login, bool(data.get("success")), bool(data.get("policy_reject")),
                       str(data.get("pwhash", "")))
                return self._send(200, {"status": 0, "msg": ""})
            self._send(404, {"error": "unknown command"})
        except Exception as exc:          # nie die Anmeldung blockieren, nur weil hier etwas klemmt
            self._send(200, {"status": 0, "msg": "", "error": str(exc)})


if __name__ == "__main__":
    log(f"Sperre nach {MAX_FAILS} Fehlversuchen in {WINDOW // 60} min für {BAN // 60} min; "
        f"vertraute IPs: {MAX_FAILS * TRUST_FACTOR}; "
        f"Ausnahmen: {', '.join([str(n) for n in WHITELIST] + WHITELIST_HOSTS) or 'keine'}")
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=resolve_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8082), Handler).serve_forever()
