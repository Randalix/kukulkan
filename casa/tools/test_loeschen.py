#!/mnt/raid1/mail_web/.venv/bin/python
"""Test für casa/loeschen.py an einem Wegwerf-Maildir – fasst das echte Postfach nicht an.

Aufruf: casa/tools/test_loeschen.py      (Ende: „alles grün“)
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from email.utils import formatdate
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="casa-loeschen."))
os.environ["CASA_CONFIG_DIR"] = str(tmp / "casa")
os.environ["NOTMUCH_CONFIG"] = str(tmp / "notmuch-config")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notmuch2  # noqa: E402

import loeschen as lo  # noqa: E402

RIOT, GMAIL, BELEGE = "johannes@riotpixels.de", "j.heintz.90@gmail.com", "rpxls1312@gmail.com"
root = tmp / "mail"
fehler = []


def ok(b, was):
    print(("  ok   " if b else "  FAIL ") + was)
    if not b:
        fehler.append(was)


def mail(n, tage, absender="news@shop.example.org", betreff="Angebote", konto=GMAIL, extra=""):
    box = root / konto / "INBOX"
    for s in ("cur", "new", "tmp"):
        (box / s).mkdir(parents=True, exist_ok=True)
    (box / "cur" / f"1700000000.{n}.test:2,").write_text(
        f"From: {absender}\nTo: x@example.org\nSubject: {betreff}\nMessage-ID: <{n}@test>\n"
        f"Date: {formatdate(time.time() - tage * 86400)}\n{extra}\nText {n}\n")


mail("alt", 100)
mail("jung", 80)
mail("social", 40, "no-reply@social.example.org", "Neue Nachricht")
mail("socialjung", 20, "no-reply@social.example.org", "Neue Nachricht")
mail("beleg", 100, betreff="Deine Bestellbestätigung")
mail("betrag", 100, betreff="12,99 € für dich")
mail("flag", 100)
mail("arbeit", 100)
mail("antwort", 100)
mail("eigene", 99, GMAIL, "Re: Angebote",
     extra="In-Reply-To: <antwort@test>\nReferences: <antwort@test>\n")
mail("werbung", 100, betreff="Gratis Versand: alles ab 5 € kaufen")
mail("engbeleg", 100, betreff="Deine Bestellung ist unterwegs")
mail("socialeuro", 40, "no-reply@social.example.org", "Biete Rad für 50 €")
mail("falschinvoice", 100)
mail("socialinvoice", 40, "no-reply@social.example.org", "Hallo")
mail("aehnlich", 100, "jobs-news@shop.example.org")
mail("name", 100, '"news@shop.example.org" <mensch@example.org>')
mail("subdomain", 40, "x@mail.social.example.org", "Hallo")
mail("fremd", 100, "mensch@example.org")
mail("belegfach", 100, konto=BELEGE)
mail("riot", 100, konto=RIOT)
(tmp / "notmuch-config").write_text(f"[database]\npath={root}\n[new]\ntags=\n")
subprocess.run(["notmuch", "new"], check=True, capture_output=True)
for tag, n in (("flagged", "flag"), ("work", "arbeit"), ("invoice", "falschinvoice"),
               ("invoice", "socialinvoice")):
    subprocess.run(["notmuch", "tag", f"+{tag}", "--", f"id:{n}@test"], check=True)

regeln = tmp / "regeln.json"


def schreibe(gruppen):
    regeln.write_text(json.dumps({"gruppen": gruppen}))


schreibe([{"name": "Newsletter", "tage": 90, "belegfilter": "eng", "absender": ["news@shop.example.org"]},
          {"name": "Benachrichtigungen", "tage": 30, "absender": ["social.example.org"]}])
dateien = lambda: sorted(str(p) for p in root.rglob("*") if p.is_file() and ".notmuch" not in str(p))
vorher = dateien()
db = notmuch2.Database()
treffer, geschuetzt = lo.finde(db, lo.lade_regeln(regeln))
db.close()
weg = {e["id"].split("@")[0] for e in treffer}
grund = {e["id"].split("@")[0]: e["grund"] for e in geschuetzt}

ok(weg == {"alt", "betrag", "werbung", "social", "riot", "falschinvoice", "subdomain"}, f"nur fällige Mails ausgewählt: {sorted(weg)}")
ok(grund.get("beleg") == "Beleg-Wort", "Bestellbestätigung bleibt")
ok(grund.get("engbeleg") == "Beleg-Wort", "Newsletter: eindeutige Beleg-Formulierung bleibt")
ok(grund.get("socialeuro") == "Beleg-Wort", "Benachrichtigung: Betrag im Betreff bleibt")
ok(grund.get("socialinvoice") == "Rechnung", "Benachrichtigung mit invoice-Tag bleibt")
ok(grund.get("flag") == "markiert", "markierte bleibt")
ok(grund.get("arbeit") == "Arbeit", "Arbeit bleibt")
ok(grund.get("antwort") == "eigener Thread", "Thread mit eigener Mail bleibt")
ok("belegfach" not in weg | set(grund), "Belege-Postfach außen vor")
for boese in ({"name": "x", "tage": 1, "absender": ["a@b.de"]},
              {"name": "x", "tage": 90, "absender": [""]},
              {"name": "x", "tage": 90, "absender": ["a@b.de"], "belegfilter": "aus"},
              {"name": "x", "tage": 90, "absender": ["a@b.de or tag:inbox"]}):
    schreibe([boese])
    try:
        lo.lade_regeln(regeln)
        ok(False, f"Regel abgelehnt: {boese}")
    except ValueError:
        ok(True, f"Regel abgelehnt: {boese['tage']} {boese['absender']}")
ok(dateien() == vorher, "keine Datei verändert")

# ---- Verschieben: gegen einen nachgebauten Gmail-Server ----
import loeschen_server as ls  # noqa: E402


class FakeGmail:
    """Gerade so viel IMAP wie gebraucht; jede Antwort in der Form von imaplib."""

    def __init__(self, mails, faehig=("IMAP4REV1", "MOVE"), move="OK", hinten=False):
        self.alle = {str(i).encode(): dict(m) for i, m in enumerate(mails, 1)}
        self.capabilities, self.move_antwort, self.hinten = faehig, move, hinten
        self.papierkorb, self.befehle, self.readonly = [], [], None

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Google Mail]/Alle"',
                      b'(\\HasNoChildren \\Trash) "/" "[Google Mail]/Papierkorb"']

    def select(self, box, readonly=False):
        assert box == '"[Google Mail]/Alle"'
        self.readonly = readonly
        return "OK", [b"1"]

    def uid(self, befehl, *a):
        self.befehle.append(befehl)
        if befehl == "SEARCH":
            gesucht = a[2].strip('"').removeprefix("rfc822msgid:")
            return "OK", [b" ".join(u for u, m in self.alle.items() if m["id"] == gesucht)]
        if befehl == "FETCH":
            assert "BODY.PEEK" in a[1]
            m = self.alle[a[0]]
            kopf = f"Message-ID: <{m['id']}>\r\nFrom: {m['von']}\r\nSubject: {m['betreff']}\r\n\r\n".encode()
            meta = f"FLAGS ({m.get('flags', '')}) X-GM-LABELS ({m.get('labels', '')})"
            if self.hinten:
                return "OK", [(b"1 (UID 1 BODY[HEADER] {9}", kopf), f" {meta})".encode()]
            return "OK", [(f"1 ({meta} UID 1 BODY[HEADER] {{9}}".encode(), kopf), b")"]
        if befehl == "MOVE":
            assert not self.readonly and a[1] == '"[Google Mail]/Papierkorb"'
            if self.move_antwort == "OK":
                self.papierkorb.append(self.alle.pop(a[0])["id"])
            return self.move_antwort, [b""]
        raise AssertionError(befehl)


def srv(n, **kw):
    return dict({"id": f"{n}@test", "von": "News <news@shop.example.org>", "betreff": "Angebote"}, **kw)


def kand(n):
    return dict(gruppe="Newsletter", absender="news@shop.example.org", id=f"{n}@test",
                betreff="Angebote", datum=1700000000)


gruppen = [{"name": "Newsletter", "tage": 90, "belegfilter": "eng", "absender": ["news@shop.example.org"]}]
faelle = [srv("gut"), srv("stern", labels='"\\\\Inbox" "\\\\Starred"'), srv("flag", flags="\\Seen \\Flagged"),
          srv("antw", flags="\\Answered"), srv("gesendet", labels="\\Sent"),
          srv("klammer", labels='"Ablage (alt)" "\\\\Starred"'),
          srv("absender", von="jobs-news@shop.example.org"), srv("beleg", betreff="Deine Rechnung"),
          srv("kodiert", betreff="=?utf-8?q?Deine_Bestellbest=C3=A4tigung?="),
          srv("doppelt"), srv("doppelt", betreff="Deine Quittung")]
namen = ["gut", "stern", "flag", "antw", "gesendet", "klammer", "absender", "beleg", "kodiert", "doppelt", "weg"]
for hinten in (False, True):
    g = FakeGmail(faelle, hinten=hinten)
    z = ls.verschiebe(g, [kand(n) for n in namen], gruppen, 100, False, lambda t: None)
    ok(g.papierkorb == ["gut@test", "doppelt@test"] and len(g.alle) == 9,
       f"nur Unbedenkliches verschoben (Metadaten {'hinten' if hinten else 'vorn'}): {g.papierkorb}")
ok(z["behalten: markiert"] == 3 and z["behalten: Beleg-Wort"] == 3 and z["behalten: beantwortet"] == 1
   and z["behalten: gesendet"] == 1 and z["behalten: anderer Absender"] == 1, f"Schutzgründe am Server: {z}")
g = FakeGmail(faelle)
ls.verschiebe(g, [kand(n) for n in namen], gruppen, 100, True, lambda t: None)
ok("MOVE" not in g.befehle and g.readonly is True, "Prüfmodus: nur lesend, kein MOVE")
g = FakeGmail([srv(f"p{i}") for i in range(5)])
ls.verschiebe(g, [kand(f"p{i}") for i in range(5)], gruppen, 2, False, lambda t: None)
ok(g.papierkorb == ["p0@test", "p1@test"], "Portionsgrenze eingehalten")
g = FakeGmail([srv("gleich") for i in range(4)])
ls.verschiebe(g, [kand("gleich")], gruppen, 2, False, lambda t: None)
ok(len(g.papierkorb) == 2, "Grenze gilt auch bei gleicher Message-ID")
g = FakeGmail([srv('x" OR "y')])
ls.verschiebe(g, [kand('x" OR "y'), kand("notmuch-sha1-abc")], gruppen, 9, False, lambda t: None)
ok(not g.befehle, "gefährliche/erfundene Message-ID erreicht den Server nicht")
for was, g in (("ohne MOVE kein Ersatzweg", FakeGmail(faelle, faehig=("IMAP4REV1",))),
               ("Abbruch nach wiederholten Fehlern", FakeGmail([srv(f"p{i}") for i in range(9)], move="NO"))):
    try:
        ls.verschiebe(g, [kand("gut")] + [kand(f"p{i}") for i in range(9)], gruppen, 9, False, lambda t: None)
        ok(False, was)
    except ls.Abbruch:
        ok(not g.papierkorb and g.befehle.count("MOVE") <= ls.MAX_FEHLER, was)
log = tmp / "casa" / "loeschen.log"
ok(log.stat().st_mode & 0o077 == 0 and "gut@test" in log.read_text(), "Protokoll geschrieben, nur für Joe lesbar")

# ---- ganzer Lauf: Auswahl, Tagesgrenze, Sperre ----
schreibe([{"name": "Newsletter", "tage": 90, "belegfilter": "eng", "absender": ["news@shop.example.org"]}])
server = FakeGmail([srv(n) for n in ("alt", "betrag", "werbung", "falschinvoice", "riot", "flag", "eigene")])
ls.verbinde = lambda: server
server.logout = lambda: None
ok(ls.lauf(lo.lade_regeln(regeln), "taeglich", 2, lambda t: None) == 2 and not server.befehle,
   "Tagesgrenze überschritten: nichts passiert")
ls.lauf(lo.lade_regeln(regeln), "portion", 99, lambda t: None)
ok(sorted(server.papierkorb) == sorted(f"{n}@test" for n in ("alt", "betrag", "werbung", "falschinvoice")),
   f"ganzer Lauf: nur Gmail-Kandidaten (riot, markiert, eigene nicht): {server.papierkorb}")
import fcntl  # noqa: E402
with open(tmp / "casa" / "loeschen.lock", "a") as f:
    fcntl.flock(f, fcntl.LOCK_EX)
    try:
        ls.lauf(lo.lade_regeln(regeln), "portion", 1, lambda t: None)
        ok(False, "Sperre")
    except ls.Abbruch:
        ok(True, "zweiter Lauf gleichzeitig wird abgelehnt")
ok(dateien() == vorher, "Maildir auch danach unverändert")

print("alles grün" if not fehler else f"{len(fehler)} FEHLER")
sys.exit(1 if fehler else 0)
