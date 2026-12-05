"""casa: Paket- und Bestellstatus aus Shopping-Mails (Plan: Wiki → Mail-App — Paket- und Bestellstatus-Fenster).

Kein Live-Scraping: Die Shops schicken für jede Phase eine Mail (Amazon: Bestellt/Versendet/In
Zellung/Geliefert, DHL: unterwegs/kommt heute/zugestellt …). Wir parsen diese Mails aus dem
notmuch-Postfach und pflegen eine persistente Bestell-DB (SQLite) unter CASA_CONFIG_DIR/pakete.db:
orders (Bestellung), sendungen (Pakete), events (Timeline), gescannt (Inkrement-Dedup), meta.

Nur Lektüre: getaggt/verändert wird am Postfach nichts. Quelle zuerst Amazon + DHL, weitere Shops
folgen (parse_mail liefert Events, einreihen ordnet sie zu — pro neuem Shop nur ein Parser-Zweig).

Anbindung: app.py → POST /casa/api/pakete/lauf (Hintergrund-Thread, eigener notmuch2-DB-Zugriff),
GET /casa/api/pakete (Übersicht), POST /casa/api/pakete/gesehen.
"""
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server" / "src"))
import kukulkan  # noqa: E402

ORDNER = Path(os.getenv("CASA_CONFIG_DIR", os.path.expanduser("~/.config/mail-web")))
DB_PFAD = Path(os.getenv("CASA_PAKETE_DB") or (ORDNER / "pakete.db"))

BACKFILL_TAGE = 90        # erster Lauf schaut so weit zurück (gemessen: 220 Mails/90 Tage)
UEBERLAPPUNG_TAGE = 14    # spätere Läufe: Fenster überlappen, damit nachträglich indexierte Mails nicht verloren gehen
ORDER_FENSTER_TAGE = 7    # DHL-Sendung ohne Bestellnr.: offene Order desselben Shops nur so alt zuordnen
ZUGESTELLT_MAX = 30       # „Zugestellt“-Abschnitt: so viele, neueste zuerst

# Phasen in Auftragsreihenfolge; hoeher = weiter. storniert/retoure sind Enden ohne Reihenfolge.
PHASEN = {"bestellt": 0, "versendet": 1, "unterwegs": 2, "zustellung-verkuendet": 3, "zugestellt": 4}
STATUS_TEXT = {"bestellt": "Bestellt", "versendet": "Versendet", "unterwegs": "Unterwegs",
               "zustellung-verkuendet": "Kommt heute", "zugestellt": "Zugestellt",
               "storniert": "Storniert", "retoure": "Retoure"}

# --- Parser (pro Mail eine Liste von Events; unbekannte Absender liefern nichts) ---
# Amazon: Status steht als Präfix im Betreff, Bestellnr./Artikel/Sendungs-ID im Text.
_AMZ_VON = re.compile(r"@amazon\.de\s*>?\s*$", re.I)
_AMZ_PHASE = [(re.compile(r"^Bestellt\b"), "bestellt"),
              (re.compile(r"^Versendet\b"), "versendet"),
              (re.compile(r"^In Zustellung\b"), "zustellung-verkuendet"),
              (re.compile(r"storniert", re.I), "storniert"),
              (re.compile(r"^(Geliefert|Zugestellt)\b"), "zugestellt")]
_BESTELLNR = re.compile(r"\b(\d{3}-\d{7}-\d{7})\b")
_SHIPMENTID = re.compile(r"shipmentId=([A-Za-z0-9]+)")
_AMZ_ARTIKEL = re.compile(r"^\s*\*\s+(.{3,})", re.M)
_AMZ_BETREFF_ARTIKEL = re.compile(r':\s*[\u201e"\u201c](.{3,}?)[\u201e"\u201c]')
_AMZ_DETAIL = re.compile(r"(im Briefkasten|als Nachbar|im Nachbar|Einschrank|Packstation)")

# DHL: Phase aus dem Betreff, 15-stellige Sendungsnummer im Text. On-Demand-Mails sind reine
# Aktionsmails (kein Status), Retouren eigener Typ. Express-Nummern (10-stellig GM…) sind
# bewusst noch nicht abgedeckt (Limitation im Plan).
_DHL_VON = re.compile(r"@dhl\.de\s*>?\s*$", re.I)
_DHL_PHASE = [(re.compile(r"On Demand", re.I), None),
              (re.compile(r"Retoure|Einlieferungsbeleg", re.I), "retoure"),
              (re.compile(r"kommt heute"), "zustellung-verkuendet"),
              # „liegt am gewünschten Ablageort“ ist eine Zustellbestätigung (Joe-Audit 05.12.),
              # nicht „unterwegs“ — sonst hängt die Sendung wochenlang als aktiv in der Leiste.
              (re.compile(r"Abladeort|Ablageort"), "zugestellt"),
              (re.compile(r"zugestellt|Sendung erhalten", re.I), "zugestellt"),
              (re.compile(r"fehlgeschlagen|abgeholt", re.I), "unterwegs"),
              (re.compile(r"ist unterwegs"), "unterwegs")]
_DHL_NUMMER = re.compile(r"\b(\d{15})\b")
_DHL_PIECECODE = re.compile(r"piececode=([A-Z]{0,4}\d{10,30})")
_DHL_NR_KONTEXT = re.compile(r"Sendungsnummer\s*([A-Z]{0,4}\d{10,30})")
_DHL_SHOP = re.compile(r"c/o\s+(.+?)(?:DHL\b|$)", re.I)
# Ohne „c/o“ nennt DHL den Shop im Sichttext: „Ihre Girav Sendung kommt heute“.
_DHL_SHOP_IHR = re.compile(r"Ihre\s+(.+?)\s+Sendung", re.I)
_DATUM = re.compile(r"\b(\d{2})\.(\d{2})\.(\d{4})")

# Amazon nennt die Ankunft in „Zustellung: …“/„Ankunft …“-Zeilen. Echte Formate (05.12. gemessen):
# Wochentag („Zustellung: Samstag“), relativ („Ankunft morgen“, „Zustellung heute 15:30–18:30“)
# und Datumsbereiche mit Monatsname („Zustellung: 26. November - 27. November“).
_AMZ_ANK = re.compile(r"(?:Zustellung|Ankunft)[:\s]+([^\n]{2,40})", re.I)
_AMZ_MONAT = {"januar": 1, "februar": 2, "märz": 3, "april": 4, "mai": 5, "juni": 6,
              "juli": 7, "august": 8, "september": 9, "oktober": 10, "november": 11, "dezember": 12}
_AMZ_WOCHENTAG = {"montag": 0, "dienstag": 1, "mittwoch": 2, "donnerstag": 3,
                  "freitag": 4, "samstag": 5, "sonntag": 6}


def _amz_ankunft(text: str, zeit: Optional[float] = None) -> Optional[str]:
    """Spätestes Ankunfts-Datum aus Zustell-/Ankunftszeilen → „dd.mm.yyyy“ oder None.

    Wochentage/Relative rechnen vom Mail-Datum; bei Datumsbereichen zählt das ENDE (lieber
    einen Tag zu spät als zu früh als zugestellt markieren).
    """
    basis = zeit if zeit is not None else time.time()
    bester = None
    for m in _AMZ_ANK.finditer(text or ""):
        wert = m.group(1).strip().lower()
        zet = None
        for wort, tage in (("übermorgen", 2), ("morgen", 1), ("heute", 0)):
            if wert.startswith(wort):
                zet = basis + tage * 86400
                break
        if zet is None:
            for tag_name, idx in _AMZ_WOCHENTAG.items():
                if wert.startswith(tag_name):
                    zet = basis + ((idx - time.localtime(basis).tm_wday) % 7) * 86400
                    break
        if zet is None:
            daten = re.findall(r"(\d{1,2})\.\s*(" + "|".join(_AMZ_MONAT) + ")", wert)
            if daten:
                tag, monat = daten[-1]              # Ende des Bereichs
                zet = time.mktime((time.localtime(basis).tm_year, _AMZ_MONAT[monat],
                                   int(tag), 12, 0, 0, 0, 0, -1))
        if zet is not None and (bester is None or zet > bester):
            bester = zet
    return time.strftime("%d.%m.%Y", time.localtime(bester)) if bester is not None else None


def parse_mail(von: str, betreff: str, text: str, zeit: Optional[float] = None) -> List[Dict[str, Any]]:
    """Eine Mail → Liste von Events ({quelle, phase, bestellnr?, sendungsnummer?, …}).

    Unbekannte Absender → []. Retouren bekommen phase='retoure', On-Demand-Mails werden ignoriert.
    `zeit` ist das Mail-Datum (Wochentags-/Relative-Angaben rechnen von dort).
    """
    betreff = (betreff or "").strip()
    if _AMZ_VON.search(von or ""):
        phase = next((p for rx, p in _AMZ_PHASE if rx.search(betreff)), None)
        bestellnr = _BESTELLNR.search(text or "")
        if phase is None or not bestellnr:
            return []                       # kein Status oder nicht zuordenbar → verwerfen
        # Betreff-Artikel zuerst: bei Mehrartikel-Bestellungen-listet der Mailtext beliebige
        # Positionen, der Betreff nennt das mit dieser Mail versendete Produkt (Joe-Audit 05.12.).
        artikel = _AMZ_BETREFF_ARTIKEL.search(betreff) or _AMZ_ARTIKEL.search(text or "")
        shipment = _SHIPMENTID.search(text or "")
        detail = _AMZ_DETAIL.search(text or "")
        return [{"quelle": "amazon", "phase": phase, "bestellnr": bestellnr.group(1),
                 "sendungsnummer": shipment.group(1) if shipment else None,
                 "artikel": (artikel.group(1).strip()[:120] if artikel else None),
                 "eta": _amz_ankunft(text, zeit), "detail": detail.group(1) if detail else None}]
    if _DHL_VON.search(von or ""):
        phase = next((p for rx, p in _DHL_PHASE if rx.search(betreff)), "SKIP")
        if phase == "SKIP" or phase is None:
            return []
        nummern = _dhl_sendungsnummern(text or "")
        if not nummern:
            return []
        _shop = _DHL_SHOP.search(betreff)
        if _shop:
            shop = _shop.group(1).strip()[:80]
        else:
            _ihr = _DHL_SHOP_IHR.search(betreff)
            # „Ihre NAGOTEC SL            -B2C- Sendung …“ → Shop-Teil vor dem Kanal-Suffix
            shop = _ihr.group(1).split("-B2C-")[0].strip()[:80] if _ihr else None
        eta = _DATUM.search(text or "")
        bestellnr = _BESTELLNR.search(text or "")
        return [{"quelle": "dhl", "phase": phase, "sendungsnummer": nummern[0],
                 "shop": shop,
                 "eta": f"{eta.group(1)}.{eta.group(2)}.{eta.group(3)}" if eta else None,
                 "bestellnr": bestellnr.group(1) if bestellnr else None,
                 "artikel": None, "detail": None}]
    return []


def _dhl_sendungsnummern(text: str) -> List[str]:
    """Sendungsnummern aus einem DHL-Text — echte Mails zeigen sie unterschiedlich:
    im Link als piececode (JJD + 15-stellig +Suffix), im Sichttext als „Sendungsnummer <code>“
    (Retouren: 12-stellig ohne Präfix) oder als nackte 15-stellige Zahl. Rückgabe: 15-stelliger
    Kern, wo vorhanden, sonst der Code ohne Briefcode-Präfix.
    """
    codes = _DHL_PIECECODE.findall(text) or _DHL_NR_KONTEXT.findall(text)
    if codes:
        aus = []
        for c in codes:
            m = re.match(r"[A-Z]*(\d{15})", c)
            aus.append(m.group(1) if m else re.sub(r"^[A-Z]+", "", c))
        return list(dict.fromkeys(aus))
    return _DHL_NUMMER.findall(text)


# --- DB ---

def verbindung(db_pfad: Optional[Path] = None) -> sqlite3.Connection:
    """Eigene Verbindung pro Zugriff (gthread = 8 Threads), WAL gegen Schreibkonflikte."""
    p = db_pfad or DB_PFAD
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY, hersteller TEXT NOT NULL, shop TEXT, bestellnr TEXT,
        artikel TEXT, status TEXT NOT NULL DEFAULT 'bestellt',
        status_zet REAL, updated REAL, angelegt REAL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS sendungen (
        id INTEGER PRIMARY KEY, sendungsnummer TEXT UNIQUE NOT NULL, order_id INTEGER REFERENCES orders(id),
        hersteller TEXT, shop TEXT, artikel TEXT, status TEXT NOT NULL, status_zet REAL,
        eta TEXT, eta_zet REAL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY, zeit REAL, phase TEXT, order_id INTEGER, sendung_id INTEGER,
        mail_id TEXT, thread TEXT, detail TEXT)""")
    con.execute("CREATE TABLE IF NOT EXISTS gescannt (mail_id TEXT PRIMARY KEY, zeit REAL)")
    con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, wert TEXT)")
    con.execute("PRAGMA user_version=1")
    con.commit()
    return con


def _meta(con: sqlite3.Connection, key: str) -> Optional[str]:
    zeile = con.execute("SELECT wert FROM meta WHERE key=?", (key,)).fetchone()
    return zeile["wert"] if zeile else None


def _meta_setzen(con: sqlite3.Connection, key: str, wert: str) -> None:
    con.execute("INSERT INTO meta (key, wert) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET wert=excluded.wert", (key, wert))


def gesehen_setzen(con: sqlite3.Connection) -> Dict[str, Any]:
    """„N neu“ zurücksetzen: Zeitpunkt merken, ab dem wieder gezählt wird."""
    jetzt = time.time()
    _meta_setzen(con, "gesehen", str(jetzt))
    con.commit()
    return {"gesehen": jetzt}


# --- Zuordnung + Einreihen ---

def _order_holen_oder_anlegen(con: sqlite3.Connection, ev: Dict[str, Any], jetzt: float) -> sqlite3.Row:
    """Amazon immer über die Bestellnr.; DHL ohne Bestellnr. über den Shop (offenes Fenster)."""
    bestellnr = ev.get("bestellnr")
    if bestellnr:
        row = con.execute("SELECT * FROM orders WHERE hersteller='amazon' AND bestellnr=?",
                          (bestellnr,)).fetchone()
        if row:
            return row
        con.execute("INSERT INTO orders (hersteller, bestellnr, artikel, status, status_zet, updated, angelegt) "
                    "VALUES ('amazon', ?, ?, 'bestellt', ?, ?, ?)",
                    (bestellnr, ev.get("artikel"), jetzt, jetzt, jetzt))
        return con.execute("SELECT * FROM orders WHERE hersteller='amazon' AND bestellnr=?", (bestellnr,)).fetchone()
    # DHL ohne Bestellnr.: offene Order desselben Shops, nicht älter als das Fenster — sonst neu.
    shop = ev.get("shop") or "DHL"
    grenze = jetzt - ORDER_FENSTER_TAGE * 86400
    row = con.execute("SELECT * FROM orders WHERE hersteller='dhl' AND shop=? AND angelegt>? "
                      "AND status NOT IN ('zugestellt','storniert','retoure') "
                      "ORDER BY angelegt DESC LIMIT 1", (shop, grenze)).fetchone()
    if row:
        return row
    con.execute("INSERT INTO orders (hersteller, shop, artikel, status, status_zet, updated, angelegt) "
                "VALUES ('dhl', ?, NULL, ?, ?, ?, ?)", (shop, ev.get("phase", "unterwegs"), jetzt, jetzt, jetzt))
    return con.execute("SELECT * FROM orders WHERE id=last_insert_rowid()").fetchone()


def _sendung_holen_oder_anlegen(con: sqlite3.Connection, ev: Dict[str, Any], order: sqlite3.Row,
                                jetzt: float) -> sqlite3.Row:
    # Schlüssel: Amazon = Bestellnr. (eine Sendung pro Bestellung — shipmentId würde je nach
    # Mailreihenfolge splittern und ist in Zustell-Mails oft nicht enthalten), DHL = Sendungsnummer.
    nummer = ev.get("bestellnr") if ev.get("quelle") == "amazon" else ev.get("sendungsnummer")
    row = con.execute("SELECT * FROM sendungen WHERE sendungsnummer=?", (nummer,)).fetchone()
    if row:
        return row
    if not ev.get("sendungsnummer"):
        # Sicherheitsnetz: erst wenn nichts passt, letzter Sendung dieser Order zuordnen.
        row = con.execute("SELECT * FROM sendungen WHERE order_id=? ORDER BY id DESC LIMIT 1",
                          (order["id"],)).fetchone()
        if row:
            return row
    con.execute("INSERT INTO sendungen (sendungsnummer, order_id, hersteller, shop, artikel, status, status_zet) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (nummer, order["id"], order["hersteller"], order["shop"], ev.get("artikel"),
                 ev["phase"], jetzt))
    return con.execute("SELECT * FROM sendungen WHERE sendungsnummer=?", (nummer,)).fetchone()


def einreihen(con: sqlite3.Connection, ev: Dict[str, Any], mail_id: str, thread: str,
              zeit: Optional[float] = None) -> None:
    """Ein Event → DB. Phasen sinken nie (Spätmail alter Phasen ändert nichts zurück)."""
    jetzt = zeit or time.time()
    order = _order_holen_oder_anlegen(con, ev, jetzt)
    sendung = _sendung_holen_oder_anlegen(con, ev, order, jetzt)
    phase = ev["phase"]
    if phase != "retoure":
        alt, neu = PHASEN.get(sendung["status"], -1), PHASEN.get(phase, -1)
        if neu >= alt:
            if phase == "zugestellt":       # Zustellung räumt eine alte ETA ab
                con.execute("UPDATE sendungen SET status=?, status_zet=?, order_id=?, eta=NULL, eta_zet=? "
                            "WHERE id=?", (phase, jetzt, order["id"], None, sendung["id"]))
            else:
                con.execute("UPDATE sendungen SET status=?, status_zet=?, order_id=? WHERE id=?",
                            (phase, jetzt, order["id"], sendung["id"]))
            sendung = con.execute("SELECT * FROM sendungen WHERE id=?", (sendung["id"],)).fetchone()
    if ev.get("eta"):
        con.execute("UPDATE sendungen SET eta=?, eta_zet=? WHERE id=?", (ev["eta"], jetzt, sendung["id"]))
    con.execute("INSERT INTO events (zeit, phase, order_id, sendung_id, mail_id, thread, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (jetzt, phase, order["id"], sendung["id"], mail_id, thread, ev.get("detail")))
    _order_status_aktualisieren(con, order["id"], jetzt)
    con.commit()


def _order_status_aktualisieren(con: sqlite3.Connection, order_id: int, jetzt: float) -> None:
    """Order-Status = höchste Phase ihrer (Non-Retoure-)Sendungen."""
    zeilen = con.execute("SELECT status, status_zet FROM sendungen WHERE order_id=? AND status!='retoure'",
                         (order_id,)).fetchall()
    if not zeilen:
        return
    hoechste = max(zeilen, key=lambda z: PHASEN.get(z["status"], -1))
    con.execute("UPDATE orders SET status=?, status_zet=?, updated=? WHERE id=?",
                (hoechste["status"], hoechste["status_zet"], jetzt, order_id))


# --- Lauf über das Postfach ---

def lauf(db, force: bool = False) -> Dict[str, Any]:
    """Neue Shopping-Mails seit dem letzten Lauf einlesen (erster Lauf: Backfill über BACKFILL_TAGE).

    `db` ist eine notmuch2.Database — der Aufrufer (app.py-Thread) muss ihre eigene öffnen;
    kukulkan.get_db() hängt am Flask-App-Kontext und ist hier nicht verfügbar.
    """
    con = verbindung()
    jetzt = time.time()
    letzter = _meta(con, "scan_von")
    if force or not letzter:
        von = jetzt - BACKFILL_TAGE * 86400
    else:
        von = float(letzter) - UEBERLAPPUNG_TAGE * 86400
    # date: will kein Unix-Timestamp, sondern ISO-Datum (ggf. mit Tages-Präzision).
    query = (f"(tag:shopping or from:dhl.de or from:amazon.de) "
             f"and date:{time.strftime('%Y-%m-%d', time.localtime(von))}.. "
             "and not tag:spam and not tag:deleted")
    neu = 0
    for msg in db.messages(query, sort=db.SORT.OLDEST_FIRST):
        mail_id = msg.messageid or msg.path
        if con.execute("SELECT 1 FROM gescannt WHERE mail_id=?", (mail_id,)).fetchone():
            continue
        try:
            events = parse_mail(msg.header("from") or "", msg.header("subject") or "", _textpart(msg),
                                zeit=float(msg.date) if msg.date else None)
            for ev in events:
                einreihen(con, ev, mail_id, msg.threadid, zeit=float(msg.date) if msg.date else jetzt)
        except Exception as e:  # eine kaputte Mail darf den Lauf nicht stoppen
            print(f"pakete: Mail übersprungen ({mail_id}): {type(e).__name__}: {e}", flush=True)
        finally:
            con.execute("INSERT OR IGNORE INTO gescannt (mail_id, zeit) VALUES (?, ?)", (mail_id, jetzt))
            con.commit()
            neu += 1
    _meta_setzen(con, "scan_von", str(jetzt))
    con.commit()
    return {"neu": neu, "ab": von}


def _textpart(msg) -> str:
    """text/plain aus der MIME-Struktur, sonst HTML minimal geschält.

    Bewusst nicht kukulkan.get_nested_body(): das liest Filtereinstellungen aus current_app und
    läuft hier (Hintergrund-Thread ohne Flask-Kontext) ins Leere. email_from_notmuch (Policy-
    Parsing) kommt von kukulkan, das Walken machen wir lokal.
    """
    em = kukulkan.email_from_notmuch(msg)
    for part in em.walk():
        if part.get_content_type() == "text/plain":
            try:
                t = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True) or b""
                t = payload.decode(part.get_content_charset() or "utf-8", "replace")
            # DHL schickt kaputte Mails: ihr „text/plain“ ist rohes HTML → schälen, sonst
            # findet der Parser weder Sendungsnummer noch Datum. href-Werte bleiben stehen:
            # die Sendungsnummer steht oft nur im Tracking-Link als piececode=… (Audit 05.12.).
            if "</" in t and re.search(r"<(td|div|a|p|span)\b", t):
                t = _html_schaelen(t)
            return t
    for part in em.walk():
        if part.get_content_type() == "text/html":
            try:
                html = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True) or b""
                html = payload.decode(part.get_content_charset() or "utf-8", "replace")
            return _html_schaelen(html)
    return ""


def _html_schaelen(html: str) -> str:
    """Tags entfernen, aber href-Werte als Text stehen lassen (Tracking-Links tragen piececode)."""
    def _tag(m: re.Match) -> str:
        href = re.search(r"href=[\"']?([^\"'\s>]+)", m.group(0))
        return " " + (href.group(1) if href else "") + " "
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", _tag, html))


# --- Übersicht für die UI ---

def uebersicht(con: sqlite3.Connection, laeuft: bool = False) -> Dict[str, Any]:
    jetzt = time.time()
    heute = time.strftime("%Y-%m-%d", time.localtime(jetzt))

    def zeile(s: sqlite3.Row) -> Dict[str, Any]:
        o = con.execute("SELECT hersteller, shop, bestellnr, artikel FROM orders WHERE id=?",
                        (s["order_id"],)).fetchone()
        status, status_text = s["status"], STATUS_TEXT.get(s["status"], s["status"])
        eta = s["eta"]
        try:
            eta_tag = time.strftime("%Y-%m-%d", time.strptime(eta, "%d.%m.%Y")) if eta else None
        except ValueError:
            eta_tag = None
        if status == "zustellung-verkuendet":
            # Die Zustell-Ankündigung („In Zustellung“ / „Zustellung heute“) IST der Stichtag
            # (Joe 05.12.): am Ankündigungstag „Kommt heute“, ab dem FOLLOWENDEN Tag gilt die
            # Sendung als zugestellt — auch ohne Zustell-Mail (Amazon bestätigt nicht immer;
            # eine gestrige „kommt heute“-Mail heißt: das Paket ist da).
            ankündigung = eta_tag or time.strftime("%Y-%m-%d", time.localtime(s["status_zet"] or 0))
            if ankündigung > heute:
                status_text = f"Kommt am {eta}" if eta else "Kommt bald"
            elif ankündigung < heute:
                status, status_text, eta = "zugestellt", STATUS_TEXT["zugestellt"], None
        elif status in ("bestellt", "versendet", "unterwegs") and eta_tag and eta_tag < heute:
            # Stichtag auch für Bestellt/Versendet/Unterwegs (Joe 05.12.): Die Ankunft ist in der
            # Mail („Zustellung: Samstag“) angekündigt und der Tag ist vorbei — ohne weitere Mail
            # ist das Paket da. Das räumt Bestellungen mit fehlender „In Zustellung“-Mail ab.
            status, status_text, eta = "zugestellt", STATUS_TEXT["zugestellt"], None
        if eta and not eta_tag:
            eta = None
        return {"sendungsnummer": s["sendungsnummer"], "order_id": s["order_id"],
                "hersteller": o["hersteller"], "shop": o["shop"],
                "artikel": s["artikel"] or o["artikel"], "bestellnr": o["bestellnr"],
                "status": status, "status_text": status_text,
                "eta": eta, "zeit": s["status_zet"],
                "mails": [z["thread"] for z in con.execute(
                    "SELECT DISTINCT thread FROM events WHERE sendung_id=? AND thread IS NOT NULL "
                    "ORDER BY zeit DESC", (s["id"],))]}

    # Eine Zeile kann ihr Alterungs-Ergebnis („Ankündigung gestern → zugestellt“) erst in
    # zeile() ableiten — deshalb alle zeilen, dann nach ABGELEITEM Status verteilen.
    alle = [zeile(s) for s in con.execute(
        "SELECT s.* FROM sendungen s JOIN orders o ON o.id=s.order_id "
        "WHERE s.status != 'retoure' ORDER BY s.status_zet DESC")]
    aktive = [z for z in alle if z["status"] not in ("zugestellt", "storniert")]
    zugestellt = [z for z in alle if z["status"] in ("zugestellt", "storniert")][:ZUGESTELLT_MAX]
    gesehen = float(_meta(con, "gesehen") or 0)
    anzahl_neu = con.execute("SELECT COUNT(*) FROM events WHERE zeit>? AND phase!='retoure'",
                             (gesehen,)).fetchone()[0]
    return {"laeuft": laeuft, "db_leer": _meta(con, "scan_von") is None,
          "aktive": aktive, "zugestellt": zugestellt, "anzahl_neu": anzahl_neu}