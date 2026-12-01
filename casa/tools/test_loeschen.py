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

print("alles grün" if not fehler else f"{len(fehler)} FEHLER")
sys.exit(1 if fehler else 0)
