#!/usr/bin/env python3
"""Interne HTTP-Schnittstelle zur Postfix-Warteschlange für die Weboberfläche.

Nur im Docker-Netz erreichbar (Port 8081 wird nicht veröffentlicht), Zugriff nur
mit Header  X-Api-Key: <DOVEADM_API_KEY>.

  GET  /queue                  -> Liste (postqueue -j)
  GET  /queue/<id>             -> Umschlag, Kopfzeilen, Anfang des Inhalts (postcat)
  POST /queue/action           -> {"action": "delete|hold|release|retry", "ids": [...]}
  POST /queue/flush            -> alle zurückgestellten Mails sofort erneut senden
"""
import hmac
import json
import os
import re
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = os.environ.get("DOVEADM_API_KEY", "")
QID_RE = re.compile(r"^[0-9A-Za-z]{5,32}$")
MAX_DETAIL = 200_000          # Bytes, die von einer Mail angezeigt werden


def run(cmd, stdin=None):
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout, p.stderr


def queue_list():
    rc, out, err = run(["postqueue", "-j"])
    if rc != 0:
        raise RuntimeError(err.strip() or "postqueue fehlgeschlagen")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def queue_detail(qid):
    rc, out, err = run(["postcat", "-ehb", "-q", qid])
    if rc != 0:
        return None
    return out[:MAX_DETAIL]


def queue_action(action, ids):
    ids = [i for i in ids if QID_RE.match(i)]
    if not ids:
        return 0, "keine gültigen Queue-IDs"
    flags = {"delete": "-d", "hold": "-h", "release": "-H"}
    if action in flags:
        # postsuper liest die IDs zeilenweise von stdin
        rc, out, err = run(["postsuper", flags[action], "-"], stdin="\n".join(ids) + "\n")
        return (len(ids) if rc == 0 else 0), (err or out).strip()
    if action == "retry":
        done = 0
        for qid in ids:
            rc, _, _ = run(["postqueue", "-i", qid])
            done += rc == 0
        return done, ""
    raise ValueError("unbekannte Aktion")


def sieve_check(script):
    """Sieve-Skript mit sievec übersetzen; Fehlermeldungen ohne Temp-Pfade zurückgeben."""
    if len(script) > 256_000:
        return False, "Skript zu groß"
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "skript.sieve")
        with open(src, "w", encoding="utf-8") as f:
            f.write(script)
        rc, out, err = run(["sievec", src, os.path.join(d, "skript.svbin")])
        text = (err + out).replace(src + ": ", "").replace(src, "Skript").strip()
        return rc == 0, text


USER_RE = re.compile(r"^[^@\s/]+@[^@\s/]+$")


def broadcast(messages):
    """Mails ohne Umweg über SMTP in den Posteingang legen – keine Filter, keine
    Weiterleitung, keine Abwesenheitsantwort, kein Spamfilter."""
    results = {}
    for m in messages[:5000]:
        user, raw = str(m.get("user", "")), str(m.get("raw", ""))
        if not USER_RE.match(user) or not raw:
            results[user] = "ungültig"
            continue
        rc, out, err = run(["doveadm", "save", "-u", user, "-m", "INBOX"], stdin=raw)
        results[user] = "" if rc == 0 else (err or out).strip()[-300:] or f"Fehler {rc}"
    return results


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):          # leiser Log
        pass

    def _auth(self):
        key = self.headers.get("X-Api-Key", "")
        if not API_KEY or not hmac.compare_digest(key, API_KEY):
            self._send(403, {"error": "forbidden"})
            return False
        return True

    def _send(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._auth():
            return
        try:
            if self.path == "/queue":
                return self._send(200, {"items": queue_list()})
            m = re.fullmatch(r"/queue/([0-9A-Za-z]+)", self.path)
            if m and QID_RE.match(m.group(1)):
                text = queue_detail(m.group(1))
                if text is None:
                    return self._send(404, {"error": "nicht (mehr) in der Warteschlange"})
                return self._send(200, {"id": m.group(1), "text": text})
            self._send(404, {"error": "not found"})
        except Exception as exc:
            self._send(500, {"error": str(exc)})

    def do_POST(self):
        if not self._auth():
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/queue/action":
                n, msg = queue_action(data.get("action", ""), data.get("ids", []))
                return self._send(200, {"done": n, "message": msg})
            if self.path == "/broadcast":
                return self._send(200, {"results": broadcast(data.get("messages", []))})
            if self.path == "/sieve/check":
                ok, errors = sieve_check(str(data.get("script", "")))
                return self._send(200, {"ok": ok, "errors": errors})
            if self.path == "/queue/flush":
                rc, out, err = run(["postqueue", "-f"])
                return self._send(200, {"done": rc == 0, "message": (err or out).strip()})
            self._send(404, {"error": "not found"})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:
            self._send(500, {"error": str(exc)})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8081), Handler).serve_forever()
