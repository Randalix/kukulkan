#!/mnt/raid1/mail_web/.venv/bin/python
"""Test für casa/push.py + benachrichtigen.py – eigenes notmuch, Fake-Push-Dienst, echte Verschlüsselung.

Geprüft: erster Lauf meldet nichts; neue wichtige Mail → genau eine Push-Nachricht (VAPID,
aes128gcm, entschlüsselbar mit dem Geräteschlüssel); unwichtig/gelesen/alt/eigene → nichts;
viele auf einmal → Sammelmeldung; abgelaufenes Abo (410) fliegt raus; Abo-Prüfung.
Aufruf: casa/tools/test_push.py      (Ende: „alles grün“)
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import http_ece
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

tmp = Path(tempfile.mkdtemp(prefix="casa-push."))
mails = tmp / "mails"
os.environ.update(NOTMUCH_CONFIG=str(tmp / "notmuch-config"), CASA_CONFIG_DIR=str(tmp / "casa"))
(tmp / "hooks").mkdir()
Path(os.environ["NOTMUCH_CONFIG"]).write_text(
    f"[database]\npath={mails}\nhook_dir={tmp / 'hooks'}\n[user]\nprimary_email=joe@example.org\n"
    "[search]\nexclude_tags=deleted;spam\n[new]\ntags=unread;inbox\n")
for s in ("cur", "new", "tmp"):
    (mails / "INBOX" / s).mkdir(parents=True)

eingang, antwort = [], {"code": 201}


class Dienst(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_POST(self):
        eingang.append({"pfad": self.path, "kopf": {k.title(): v for k, v in self.headers.items()},
                        "daten": self.rfile.read(int(self.headers.get("Content-Length", 0)))})
        self.send_response(antwort["code"]); self.end_headers()


srv = ThreadingHTTPServer(("127.0.0.1", 0), Dienst)
threading.Thread(target=srv.serve_forever, daemon=True).start()

geraet = ec.generate_private_key(ec.SECP256R1())
auth = os.urandom(16)
b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
p256dh = b64u(geraet.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))

n_mail = 0


def mail(von, betreff, alt=False):
    global n_mail
    n_mail += 1
    datum = formatdate(1700000000 if alt else None, localtime=True)
    (mails / "INBOX" / "new" / f"m{n_mail}.test").write_text(
        f"From: {von}\nTo: joe@example.org\nSubject: {betreff}\nMessage-ID: <m{n_mail}@test>\nDate: {datum}\n\nText\n")
    return f"m{n_mail}"


nm = lambda *a: subprocess.run(["notmuch", *a], check=True, capture_output=True, text=True).stdout
fehler = []


def ok(b, was):
    print(("  ok   " if b else "  FAIL ") + was)
    if not b: fehler.append(was)


def entschluesseln(e):
    return json.loads(http_ece.decrypt(e["daten"], private_key=geraet, auth_secret=auth, version="aes128gcm"))


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import benachrichtigen  # noqa: E402
import push  # noqa: E402
import regeln  # noqa: E402

print("Abo")
for schlecht in ({"endpoint": "http://x.example/p", "keys": {"p256dh": "a", "auth": "b"}}, {"endpoint": "https://x.example/p"}):
    try:
        push.anmelden(schlecht); ok(False, f"ungültiges Abo abgelehnt ({schlecht})")
    except regeln.RegelFehler:
        ok(True, "ungültiges Abo abgelehnt")
ok(len(push.oeffentlich()) == 87, "öffentlicher VAPID-Schlüssel (65 Byte, base64url)")
ok(oct(os.stat(push.SCHLUESSEL).st_mode & 0o777) == "0o600", "privater Schlüssel nur für den Besitzer lesbar")
# Fake-Dienst läuft auf http; anmelden() verlangt https → Abo direkt ablegen
regeln._schreib("push.json", [{"endpoint": f"http://127.0.0.1:{srv.server_address[1]}/geraet1", "keys": {"p256dh": p256dh, "auth": b64u(auth)}}])

print("Erster Lauf")
mail("Chefin <chefin@firma.example>", "Altbestand"); nm("new", "--quiet"); nm("tag", "+work", "--", "*")
ok(benachrichtigen.lauf() == 0 and not eingang, "Bestand wird gemerkt, nichts gesendet")

print("Neue wichtige Mail")
m = mail("Chefin <chefin@firma.example>", "Angebot bis Freitag"); nm("new", "--quiet"); nm("tag", "+work", "--", f"id:{m}@test")
benachrichtigen.lauf()
ok(len(eingang) == 1, f"genau eine Nachricht ({len(eingang)})")
if eingang:
    k = eingang[0]["kopf"]
    ok(k.get("Content-Encoding") == "aes128gcm" and k.get("Authorization", "").lower().startswith(("vapid t=", "webpush ")), f"verschlüsselt, mit VAPID ({k.get('Content-Encoding')}, {k.get('Authorization', '')[:12]})")
    d = entschluesseln(eingang[0])
    tid = nm("search", "--output=threads", f"id:{m}@test").strip().removeprefix("thread:")
    ok(d["titel"] == "Chefin" and d["text"] == "Angebot bis Freitag" and d["thread"] == tid, f"Inhalt entschlüsselt ({d})")
eingang.clear(); benachrichtigen.lauf()
ok(not eingang, "dieselbe Mail nur einmal")

print("Nicht melden")
u = mail("Shop <shop@x.example>", "Rabatt"); g = mail("Chefin <chefin@firma.example>", "schon gelesen")
a = mail("Chefin <chefin@firma.example>", "uralt", alt=True); e = mail("Joe <joe@example.org>", "eigene")
nm("new", "--quiet")
nm("tag", "+newsletter", "--", f"id:{u}@test"); nm("tag", "+work", "-unread", "--", f"id:{g}@test")
nm("tag", "+work", "--", f"id:{a}@test"); nm("tag", "+work", "+sent", "--", f"id:{e}@test")
benachrichtigen.lauf()
ok(not eingang, f"unwichtig, gelesen, älter als 24 h, eigene → nichts ({len(eingang)})")

print("Markiert zählt")
f = mail("Fremd <f@x.example>", "markiert"); nm("new", "--quiet"); nm("tag", "+flagged", "+info", "--", f"id:{f}@test")
benachrichtigen.lauf()
ok(len(eingang) == 1 and entschluesseln(eingang[0])["text"] == "markiert", "markierte Mail wird gemeldet")

print("Absender aus dem Adressbuch")
eingang.clear()
buch = tmp / "casa" / "adressbuch"; buch.mkdir()
(buch / "oma.vcf").write_text("BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Oma\r\nitem1.EMAIL;TYPE=INTERNET:Oma.Erna@fam\r\n ilie.example\r\nEND:VCARD\r\n")
k1 = mail("Oma <oma.erna@familie.example>", "Kuchen"); k2 = mail("Falsch <erna@familie.example>", "ähnlich")
k3 = mail('"oma.erna@familie.example" <boese@x.example>', "Adresse nur im Namen"); k4 = mail("Oma <oma.erna@familie.example>", "als Spam")
(buch / "ich.vcf").write_text("BEGIN:VCARD\nEMAIL:joe@example.org\nEND:VCARD\n")
k5 = mail("Joe <joe@example.org>", "an mich selbst")
nm("new", "--quiet"); nm("tag", "+newsletter", "--", f"id:{k1}@test or id:{k2}@test or id:{k3}@test or id:{k5}@test"); nm("tag", "+spam", "--", f"id:{k4}@test")
benachrichtigen.lauf()
texte = [entschluesseln(e)["text"] for e in eingang]
ok(texte == ["Kuchen"], f"nur die genaue Adresse, trotz unwichtiger Kategorie; Spam nicht ({texte})")
nm("tag", "-inbox", "--", f"id:{k4}@test")    # sonst zählt die Kachel unten den Spam mit

print("Viele auf einmal")
eingang.clear()
for i in range(6):
    mail(f"Kunde {i} <k{i}@x.example>", f"Anfrage {i}")
nm("new", "--quiet"); nm("tag", "+work", "--", "subject:Anfrage")
benachrichtigen.lauf()
ok(len(eingang) == 1 and entschluesseln(eingang[0])["titel"] == "6 wichtige neue Mails", f"Sammelmeldung ({len(eingang)})")

print("Ohne Geräte")
regeln._schreib("push.json", [])
mail("Chefin <chefin@firma.example>", "ohne Gerät"); nm("new", "--quiet"); nm("tag", "+work", "--", "subject:Gerät")
eingang.clear(); benachrichtigen.lauf()
regeln._schreib("push.json", [{"endpoint": f"http://127.0.0.1:{srv.server_address[1]}/geraet1", "keys": {"p256dh": p256dh, "auth": b64u(auth)}}])
benachrichtigen.lauf()
ok(not eingang, "ohne Abo gemerkt, später kein Nachschwall")

print("Abgelaufenes Abo")
antwort["code"] = 410
r = push.senden({"titel": "x", "text": "y", "thread": "", "tag": "t"})
ok(r["weg"] == 1 and push.abos() == [], f"410 → Abo entfernt ({r})")

print("Startseiten-Kachel")
(tmp / "web" / "api").mkdir(parents=True)
(tmp / "casa" / "kachel-ziel").write_text(str(tmp / "web" / "api" / "mail.json"))
benachrichtigen.main([])
k = json.loads((tmp / "web" / "api" / "mail.json").read_text())
soll = int(nm("count", f"({regeln.wichtig_query()}) and tag:unread"))
ok(k["n"] == soll and k["text"] == f"{soll} neu" and set(k) == {"n", "text", "stand"}, f"Zähler = ungelesene in „Wichtig“, nur die Zahl ({k})")
ok(oct(os.stat(tmp / "web" / "api" / "mail.json").st_mode & 0o777) == "0o644", "für Apache lesbar")
(tmp / "casa" / "kachel-ziel").write_text("/etc/passwd")
import kachel  # noqa: E402
ok(kachel.schreiben() is None, "Ziel ohne .json wird verweigert")

print("Hook-Aufruf")
r = subprocess.run([sys.executable, str(Path(benachrichtigen.__file__))], capture_output=True, text=True,
                   env={**os.environ, "NOTMUCH_CONFIG": "/nonexistent"})
ok(r.returncode == 0 and "benachrichtigen:" in r.stderr, f"Fehler blockiert notmuch new nicht (rc={r.returncode})")

srv.shutdown()
print(f"\n{'FEHLER: ' + str(len(fehler)) if fehler else 'alles grün'}")
sys.exit(1 if fehler else 0)
