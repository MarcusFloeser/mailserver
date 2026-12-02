#!/usr/bin/env python3
"""Postfix-Policy-Dienst: Wer darf an einen Verteiler/Alias senden?

Regeln pflegt die Weboberfläche in der Tabelle list_policies:
  address  = Verteiler-/Alias-Adresse
  mode     = internal  -> nur angemeldete Benutzer (Versand über 465/587)
             selected  -> nur die Logins in 'allowed' (eine pro Zeile,
                          '@domain' = alle Benutzer dieser Domain)
  keine Zeile = jeder darf senden

Entscheidend ist der Login (sasl_username), nicht die Absenderadresse, die
sich beliebig fälschen lässt. Mails von außen (Port 25) haben keinen Login.
"""
import socketserver
import sqlite3

DB = "file:/data/config/mail.db?mode=ro"


def decide(attrs):
    if attrs.get("request") != "smtpd_access_policy" or attrs.get("protocol_state") != "RCPT":
        return "DUNNO"
    rcpt = attrs.get("recipient", "").strip().lower()
    if not rcpt:
        return "DUNNO"
    try:
        con = sqlite3.connect(DB, uri=True, timeout=5)
        row = con.execute("SELECT mode, allowed FROM list_policies WHERE address = ?", (rcpt,)).fetchone()
        con.close()
    except sqlite3.Error:
        return "DUNNO"          # Tabelle (noch) nicht da o. Ä.: nicht blockieren
    if not row:
        return "DUNNO"
    mode, allowed = row
    user = attrs.get("sasl_username", "").strip().lower()
    if not user:
        return f"REJECT 5.7.1 <{rcpt}>: Diese Adresse nimmt nur Mails von internen Absendern an"
    if mode == "internal":
        return "DUNNO"
    entries = {e.strip().lower() for e in (allowed or "").split()}
    domain = "@" + user.split("@", 1)[-1]
    if user in entries or domain in entries:
        return "DUNNO"
    return f"REJECT 5.7.1 <{rcpt}>: Keine Berechtigung, an diese Adresse zu senden"


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        attrs = {}
        for raw in self.rfile:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                action = decide(attrs)
                if action != "DUNNO":
                    print(f"[list-policy] {attrs.get('recipient')} von {attrs.get('sasl_username') or attrs.get('sender') or '<>'}"
                          f" ({attrs.get('client_address')}): {action}", flush=True)
                self.wfile.write(f"action={action}\n\n".encode())
                self.wfile.flush()
                attrs = {}
                continue
            key, _, value = line.partition("=")
            attrs[key] = value


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    Server(("127.0.0.1", 10040), Handler).serve_forever()
