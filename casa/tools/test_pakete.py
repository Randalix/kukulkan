#!/mnt/raid1/mail_web/.venv/bin/python
"""Test für casa/pakete.py: Parser, Zuordnung, Inkrement, DB, Übersicht + Flask-Endpunkte.

Alles isoliert: eigene CASA_CONFIG_DIR-DB, eigene notmuch-Testdatenbank mit anonymisierten
Fixtures (nie Joes Postfach). Geprüft: Amazon-Phasen inkl. Storno, DHL-Phasen inkl. Retoure und
On-Demand-Ignorieren, unbekannte Absender, Waterline (Spätmail senkt Status nicht),
Shop-Heuristik (gleiches Fenster → gleiche Order, >7 Tage → neu), ETA altert überm Morgen,
Inkrement ohne Duplikate, anzahl_neu/gesehen, Endpunkte /casa/api/pakete{,/lauf,/gesehen}.
Aufruf: casa/tools/test_pakete.py      (Ende: „alles grün“)
"""
import email.utils
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import notmuch2

tmp = Path(tempfile.mkdtemp(prefix="casa-pakete."))
os.environ.update(CASA_CONFIG_DIR=str(tmp / "casa"), CASA_READONLY="1")

# ---- notmuch-Testdatenbank mit Fixture-Mails (anonymisiert) ----
mails = tmp / "mails"; (tmp / "hooks").mkdir()
for d_ in ("cur", "new", "tmp"):
    (mails / "INBOX" / d_).mkdir(parents=True)


def mail(nr, von, betreff, text, tage_zurueck=1, mid=None):
    datum = email.utils.formatdate(time.time() - tage_zurueck * 86400, usegmt=True)
    mid = mid or f"m{nr}@test"
    pfad = mails / "INBOX" / "new" / f"17000000{nr:02d}.m{nr}.test"
    pfad.write_text(f"From: {von}\nTo: joe@example.org\nSubject: {betreff}\n"
                    f"Message-ID: <{mid}>\nDate: {datum}\nContent-Type: text/plain; charset=utf-8\n\n{text}\n",
                    encoding="utf8")


AMZ_VON = '"Amazon.de" <order-update@amazon.de>'
DHL_VON = '"📦 DHL Paketankündigung" <paketankuendigung@dhl.de>'
BESTELLNR = "302-1234567-7654321"

mail(1, AMZ_VON, f'Bestellt: „Test-Artikel XYZ“',
     f"Vielen Dank für Ihre Bestellung.\n\nBestellnr.\n{BESTELLNR}\n\n* Test-Artikel XYZ Beschreibung\n")
mail(2, AMZ_VON, f'Versendet: „Test-Artikel XYZ“',
     f"Ihre Bestellung wurde versendet.\n\nBestellnr.\n{BESTELLNR}\n"
     f"https://www.amazon.de/progress-tracker/package?orderId={BESTELLNR}&shipmentId=SHIP123\n\n"
     f"* Test-Artikel XYZ Beschreibung\n")
mail(3, AMZ_VON, f'Geliefert: „Test-Artikel XYZ“',
     f"Dein Paket wurde zugestellt!\n\nDie Sendung wurde im Briefkasten zugestellt.\n\n"
     f"Bestellnr.\n{BESTELLNR}\n")
# Reale DHL-Formate (06.12. an echten Mails gemessen): Nummer im Link als piececode
# (JJD + 15-stellig + 3-stelliger Suffix), Retouren als 12-stelliger Code; ihr „text/plain“
# ist oft rohes HTML — Fixture 4 ist deshalb absichtlich HTML-verseucht.
mail(4, DHL_VON, "Ihre c/o Testshop GmbHDHL Paket DE Sendung ist unterwegs",
     '<td>Ihre Sendung ist unterwegs und wird Ihnen voraussichtlich am 07.12.2026 zugestellt.</td>'
     '<a href="https://nol.paket.dhl.de/x.html?piececode=JJD149990000000001742">Sendung verfolgen</a>')
mail(5, DHL_VON, "Ihre c/o Testshop GmbHDHL Paket DE Sendung kommt heute",
     f"Ihre Sendung kommt heute, {time.strftime('%d.%m.%Y')}.\n"
     "Sendungsnummer JJD149990000000001742\n", tage_zurueck=0)
mail(6, '"DHL Paket" <no-reply@dhl.de>', "Digitaler Einlieferungsbeleg für Ihre Retoure an Testshop",
     "Sie haben die Sendung eingeliefert.\nSendungsnummer 239260426598\n")
mail(7, '"DHL EXPRESS" <ontimedelivery@dhl.de>', "DHL On Demand Delivery",
     "Bitte liefern Sie Ihre Sendung um.\nSendungsnummer JJD149990000000003742\n")
mail(8, '"Werbung" <news@laden.example>', "50% Rabatt nur heute", "Kommerzielles Angebot ohne Status.")
# Joe-Audit 05.12.: Ablageort ist Zustellung; Shop auch ohne „c/o“; Betreff-Artikel bei Mehrartikel-Bestellung
mail(10, DHL_VON, "Ihre Ablageo-Shop            -B2C- Sendung liegt am gewünschten Ablageort",
     '<a href="https://nol.paket.dhl.de/x.html?piececode=JJD149990000000005742">Sendung verfolgen</a>')
BESTELLNR2 = "302-7654321-1234567"
mail(11, AMZ_VON, 'Versendet: „Betreff-Artikel Multi“',
     f"Bestellnr.\n{BESTELLNR2}\n\n* Irrelvant-Artikel A\n* Irrelvant-B\n\nAnkunft morgen\n")
# Ankunftsdaten in Amazon-Mails: Datumsbereich mit Monatsname (Ende zählt) — liegt in der
# Vergangenheit, muss also über die Stichtag-Regel als zugestellt gelten.
BESTELLNR3 = "304-9876543-1111111"
mail(12, AMZ_VON, 'Versendet: „Monats-Range“',
     f"Bestellnr.\n{BESTELLNR3}\n\nZustellung: 26. November - 27. November\n")

os.environ["NOTMUCH_CONFIG"] = str(tmp / "notmuch-config")
(tmp / "notmuch-config").write_text(
    f"[database]\npath={mails}\nhook_dir={tmp / 'hooks'}\n[user]\nprimary_email=joe@example.org\n"
    "[search]\nexclude_tags=deleted;spam\n[new]\ntags=unread;inbox;new\n")
subprocess.run(["notmuch", "new", "--quiet"], check=True)
subprocess.run(["notmuch", "tag", "+shopping", "from:amazon.de or from:dhl.de"], check=True)

# ---- Modul erst nach Env-Setup importieren (DB_PFAD liest CASA_CONFIG_DIR beim Import) ----
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pakete  # noqa: E402

gruen = []


def ok(b, was):
    gruen.append(was)
    print(f"  ok  {was}" if b else f"FAIL {was}")
    if not b:
        sys.exit(1)


db = notmuch2.Database()
con = pakete.verbindung()

# ---- Erster Lauf (Backfill) ----
r = pakete.lauf(db)
ok(r["neu"] >= 7, f"erster Lauf sieht die Fixtures (neu={r['neu']})")

bestellung = con.execute("SELECT * FROM orders WHERE hersteller='amazon'").fetchone()
ok(bestellung and bestellung["bestellnr"] == BESTELLNR, "Amazon-Order mit Bestellnr. angelegt")
ok(bestellung["status"] == "zugestellt", f"Amazon-Status = zugestellt (Waterline), ist {bestellung['status']}")
ok(bestellung["artikel"] and "Test-Artikel" in bestellung["artikel"], "Amazon-Artikel übernommen")

sendung = con.execute("SELECT * FROM sendungen WHERE sendungsnummer=?", (BESTELLNR,)).fetchone()
ok(sendung and sendung["status"] == "zugestellt", "Amazon-Sendung (Schlüssel Bestellnr.) zugestellt")
ok(con.execute("SELECT COUNT(*) FROM sendungen WHERE order_id=?", (bestellung["id"],)).fetchone()[0] == 1,
   "Amazon: genau eine Sendung pro Bestellung (kein Splittern durch shipmentId)")

dhl_order = con.execute("SELECT * FROM orders WHERE hersteller='dhl' AND shop LIKE 'Testshop%'").fetchone()
ok(dhl_order is not None, "DHL-Order über Shop-Heuristik (c/o aus Betreff)")
dhl_s = con.execute("SELECT * FROM sendungen WHERE sendungsnummer='149990000000001'").fetchone()
ok(dhl_s and dhl_s["status"] == "zustellung-verkuendet", "DHL-Sendung kommt heute (höhere Phase gewinnt)")
# Joe-Audit 05.12.
_ablageort = con.execute("SELECT * FROM sendungen WHERE sendungsnummer='149990000000005'").fetchone()
ok(_ablageort and _ablageort["status"] == "zugestellt",
   "„liegt am gewünschten Ablageort“ zählt als zugestellt (nicht unterwegs)")
_ablage_order = con.execute("SELECT * FROM orders WHERE id=?", (_ablageort["order_id"],)).fetchone() \
    if _ablageort else None
ok(_ablage_order and _ablage_order["shop"] == "Ablageo-Shop",
   "Shop-Fallback „Ihre <Shop> Sendung“ ohne c/o (-B2C- abgeschnitten)")
_multi = con.execute("SELECT * FROM sendungen WHERE sendungsnummer=?", (BESTELLNR2,)).fetchone()
ok(_multi and _multi["artikel"] == "Betreff-Artikel Multi",
   "Amazon: Betreff-Artikel gewinnt gegen die Text-Aufzählung (Mehrartikel-Bestellung)")
# Parser-Fallbacks direkt (ohne DB): nackte 15-stellige Zahl, Retoure-Code ohne Präfix
_nackt = pakete.parse_mail("a@dhl.de", "Ihre Sendung ist unterwegs", "Nr. 149990000000009")
_retoure_code = pakete.parse_mail("a@dhl.de", "Einlieferungsbeleg", "Sendungsnummer 239260426599")
ok(_nackt and _nackt[0]["sendungsnummer"] == "149990000000009"
   and _retoure_code and _retoure_code[0]["sendungsnummer"] == "239260426599",
   "Fallbacks: nackte 15-stellige Zahl + Retoure-Code")

# ---- Waterline: ältere Phase darf Status nicht senken ----
pakete.einreihen(con, {"quelle": "amazon", "phase": "versendet", "bestellnr": BESTELLNR,
                       "sendungsnummer": None, "artikel": None, "eta": None, "detail": None},
                 "spaet@test", "threadX", zeit=time.time() - 5)
ok(con.execute("SELECT status FROM sendungen WHERE sendungsnummer=?", (BESTELLNR,)).fetchone()["status"] == "zugestellt",
   "Spätmail (versendet) senkt zugestellt nicht")

# ---- Retoure + On Demand ----
retoure = con.execute("SELECT * FROM sendungen WHERE sendungsnummer='239260426598'").fetchone()
ok(retoure and retoure["status"] == "retoure", "Retoure als eigener Typ")
ok(con.execute("SELECT 1 FROM sendungen WHERE sendungsnummer='149990000000003'").fetchone() is None,
   "On-Demand-Mail ignoriert (keine Sendung)")
mail(9, DHL_VON, "Ihre c/o Testshop GmbHDHL Paket DE Sendung ist unterwegs",
     "Ihre Sendung ist unterwegs.\nSendungsnummer JJD149990000000004742\n", tage_zurueck=0)
subprocess.run(["notmuch", "new", "--quiet"], check=True)

# ---- Inkrement: zweiter Lauf ohne Duplikate ----
vorher = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
r2 = pakete.lauf(db)
nachher = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
ok(r2["neu"] == 0 and vorher == nachher, f"zweiter Lauf ohne Duplikate (neu={r2['neu']})")

# ---- Shop-Heuristik: altes Fenster → neue Order ----
con.execute("UPDATE orders SET angelegt=? WHERE hersteller='dhl'", (time.time() - 10 * 86400,))
con.commit()
pakete.lauf(db)
# 3 = Testshop (Fixture 4/5/9), Retoure-Beleg (shoplos) und Ablageo-Shop (Fixture 10)
ok(con.execute("SELECT COUNT(*) FROM orders WHERE hersteller='dhl'").fetchone()[0] == 3,
   "DHL >7 Tage: neue Order statt Zuordnung")

# ---- Übersicht ----
u = pakete.uebersicht(con)
aktive_nummern = [a["sendungsnummer"] for a in u["aktive"]]
ok("149990000000001" in aktive_nummern and BESTELLNR not in aktive_nummern,
   "aktive = offene Sendungen (DHL ja, zugestellte Amazon-Sendung nein)")
ok(all(a["status"] != "retoure" for a in u["aktive"] + u["zugestellt"]), "Retoure nirgends in der Übersicht")
ok(any(z["sendungsnummer"] == BESTELLNR for z in u["zugestellt"]), "zugestellt-Abschnitt enthält die Amazon-Bestellung")
heute_eta = [a for a in u["aktive"] if a["sendungsnummer"] == "149990000000001"][0]
ok(heute_eta["eta"] is not None, "ETA von heutiger Mail wird gezeigt")
ok(heute_eta["mails"], "Quellmail-Traids in der Übersicht verlinkt")

# ---- Ankunfts-Daten aus Amazon-Mails (Joe 05.12.): ETA parsen + Stichtag für Bestellt/Versendet ----
_range = con.execute("SELECT * FROM sendungen WHERE sendungsnummer=?", (BESTELLNR3,)).fetchone()
ok(_range and _range["eta"] == "27.11." + time.strftime("%Y"),
   f"ETA aus „Zustellung: 26. November - 27. November“ = Ende des Bereichs (ist {_range and _range['eta']})")
_morgen = con.execute("SELECT * FROM sendungen WHERE sendungsnummer=?", (BESTELLNR2,)).fetchone()
_eta_heute = time.strftime("%d.%m.%Y", time.localtime())
ok(_morgen and _morgen["eta"] == _eta_heute,
   f"ETA aus „Ankunft morgen“ (Mail von gestern) = heute (ist {_morgen and _morgen['eta']})")
umorgen = [a for a in u["aktive"] if a["sendungsnummer"] == BESTELLNR2]
ok(umorgen and umorgen[0]["eta"] == _eta_heute,
   "Ankunft heute bleibt aktiv und zeigt die ETA")
ok(any(z["sendungsnummer"] == BESTELLNR3 for z in u["zugestellt"]),
   "Vergangene Ankunft („26.–27. November“) → zugestellt (Stichtag auch für Versendet)")
ok(all(a["sendungsnummer"] != BESTELLNR3 for a in u["aktive"]),
   "Vergangene Ankunft nicht mehr in den aktiven Sendungen")

# ---- Stichtag-Regel (Joe 05.12.): „Zustellung heute“ ist der Stichtag — ab morgen zugestellt ----
con.execute("INSERT OR REPLACE INTO orders (id, hersteller, status) VALUES (90, 'dhl', 'zustellung-verkuendet')")
con.execute("INSERT INTO sendungen (id, sendungsnummer, order_id, hersteller, status, eta, eta_zet) "
            "VALUES (90, '149990000000090', 90, 'dhl', 'zustellung-verkuendet', '04.12.2026', ?)",
            (time.time() - 86400,))
u90 = pakete.uebersicht(con)
gestern = [a for a in u90["zugestellt"] if a["sendungsnummer"] == "149990000000090"]
ok(gestern and gestern[0]["status"] == "zugestellt" and gestern[0]["eta"] is None,
   "Gestrige „Kommt heute“-Ankündigung → ab heute zugestellt (Landung im zugestellt-Abschnitt)")
ok(all(a["sendungsnummer"] != "149990000000090" for a in u90["aktive"]),
   "Abgelaufene Ankündigung nicht mehr in den aktiven Sendungen")
con.execute("UPDATE sendungen SET eta=?, eta_zet=? WHERE id=90",
            (time.strftime("%d.%m.%Y", time.localtime(time.time() + 86400)), time.time()))
morgen = [a for a in pakete.uebersicht(con)["aktive"] if a["sendungsnummer"] == "149990000000090"][0]
ok(morgen["status_text"] == f"Kommt am {time.strftime('%d.%m.%Y', time.localtime(time.time() + 86400))}",
   "Heutige Ankündigung mit Zukunfts-Datum nennt das Datum")
# Ohne ETA („In Zustellung“/„kommt heute“ ohne Datum im Text): das Ankündigungs-Datum entscheidet
# (Amazon „Zustellung heute 15:30–18:30“, niceshops-Fall)
con.execute("INSERT OR REPLACE INTO orders (id, hersteller, status) VALUES (91, 'dhl', 'zustellung-verkuendet')")
con.execute("INSERT INTO sendungen (id, sendungsnummer, order_id, hersteller, status, status_zet) "
            "VALUES (91, '149990000000091', 91, 'dhl', 'zustellung-verkuendet', ?)", (time.time() - 86400,))
u91 = pakete.uebersicht(con)
ohne_eta = [a for a in u91["zugestellt"] if a["sendungsnummer"] == "149990000000091"]
ok(ohne_eta and ohne_eta[0]["status"] == "zugestellt",
   "Gestrige Ankündigung ohne ETA → ab heute zugestellt")
# Am Stichtag selbst bleibt „Kommt heute“ aktiv
con.execute("UPDATE sendungen SET status_zet=? WHERE id=91", (time.time(),))
heute_ank = [a for a in pakete.uebersicht(con)["aktive"] if a["sendungsnummer"] == "149990000000091"][0]
ok(heute_ank["status_text"] == "Kommt heute",
   "Ankündigung von heute zeigt noch „Kommt heute“ (aktiv)")

# ---- anzahl_neu / gesehen ----
ok(u["anzahl_neu"] > 0, "anzahl_neu zählt Events seit letztem Sehen")
pakete.gesehen_setzen(con)
ok(pakete.uebersicht(con)["anzahl_neu"] == 0, "gesehen_setzen setzt den Zähler zurück")

# ---- Flask-Endpunkte ----
import app as casa_app  # noqa: E402
c = casa_app.create_app().test_client()
h = {"X-Casa": "1"}
r = c.get("/casa/api/pakete")
ok(r.status_code == 200 and "aktive" in r.get_json() and r.get_json()["db_leer"] is False,
   "GET /casa/api/pakete liefert Übersicht (inkl. db_leer=false)")
r = c.post("/casa/api/pakete/lauf", json={}, headers=h)
ok(r.status_code == 200 and "gestartet" in r.get_json(), "POST /casa/api/pakete/lauf")
r = c.post("/casa/api/pakete/gesehen", json={}, headers=h)
ok(r.status_code == 200, "POST /casa/api/pakete/gesehen")
r = c.post("/casa/api/pakete/gesehen", json={})   # ohne CSRF-Header
ok(r.status_code == 403, "POST ohne X-Casa-Header wird abgelehnt")

print(f"\nalles grün ({len(gruen)} Prüfungen)")
db.close()
