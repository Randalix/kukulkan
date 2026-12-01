"""casa: Löschkandidaten bei Gmail in den Papierkorb verschieben (nie endgültig löschen).

Verschoben wird auf dem Server per `UID MOVE` von „Alle Nachrichten“ in den Papierkorb; das
nimmt alle Labels mit, mbsync zieht lokal nach. Der lokale Stand kann veraltet sein, darum
wird jeder Treffer direkt davor auf dem Server noch einmal geprüft. Einen Ersatzweg über
COPY/EXPUNGE gibt es bewusst nicht. Andere Konten als Gmail werden nicht angefasst.
"""
import datetime
import email
import email.header
import email.utils
import fcntl
import imaplib
import os
import re
import subprocess

import idle
import loeschen as lo

KONTO = "j.heintz.90@gmail.com"
SCHUTZ_LABELS = {"\\starred": "markiert", "\\sent": "gesendet", "\\draft": "Entwurf"}
SCHUTZ_FLAGS = {"\\flagged": "markiert", "\\answered": "beantwortet", "\\draft": "Entwurf"}
# Message-ID geht in den Suchbefehl: nichts, was die Anführungszeichen verlassen könnte.
# notmuch erfindet für Mails ohne Message-ID eine eigene, die der Server nicht kennt.
SICHERE_ID = re.compile(r"(?!notmuch-sha1-)[!#-\[\]-~]+")
MAX_FEHLER = 3


class Abbruch(RuntimeError):
    pass


def verbinde():
    konto = idle.konten(idle.MBSYNCRC.read_text(), [KONTO])[KONTO]
    r = subprocess.run(konto["passcmd"], shell=True, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise Abbruch(f"PassCmd rc={r.returncode}")
    m = imaplib.IMAP4_SSL(konto["host"], konto["port"], timeout=60)
    m.login(konto["user"], r.stdout.split("\n")[0])
    # imaplib kennt sonst nur die Fähigkeiten von vor der Anmeldung (ohne MOVE)
    m.capabilities = tuple(m.capability()[1][-1].decode().upper().split())
    return m


def ordner(m) -> dict:
    """→ {'All': '"…"', 'Trash': '"…"'} nach den Sonderkennzeichen, nicht nach (lokalisierten) Namen."""
    gefunden = {}
    for zeile in m.list()[1]:
        t = re.fullmatch(r'\(([^)]*)\) "[^"]*" (".*")', zeile.decode())
        if t:
            for art in ("All", "Trash"):
                if "\\" + art in t.group(1).split():
                    gefunden[art] = t.group(2)
    if set(gefunden) != {"All", "Trash"}:
        raise Abbruch(f"Ordner „Alle Nachrichten“/Papierkorb nicht gefunden: {gefunden}")
    return gefunden


def suche(m, message_id: str) -> list:
    typ, daten = m.uid("SEARCH", None, "X-GM-RAW", f'"rfc822msgid:{message_id}"')
    if typ != "OK":
        raise Abbruch(f"SEARCH: {typ}")
    return daten[0].split() if daten and daten[0] else []


def _kopf(nachricht, name: str) -> str:
    wert = nachricht.get(name)
    return str(email.header.make_header(email.header.decode_header(wert))) if wert else ""


def pruefe(m, uid, e: dict, belegfilter: str):
    """Prüft einen Treffer auf dem Server → None (darf weg) oder der Grund, ihn zu behalten."""
    typ, daten = m.uid("FETCH", uid, "(FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])")
    teile = [d for d in daten or [] if isinstance(d, tuple)]
    if typ != "OK" or len(teile) != 1:
        return "nicht prüfbar"
    # FLAGS/Labels stehen je nach Server vor oder nach dem Kopfzeilen-Block
    meta = b" ".join([teile[0][0]] + [d for d in daten if isinstance(d, bytes)]).decode("utf8", "replace")
    flags = re.search(r"FLAGS \(([^)]*)\)", meta)
    labels = re.search(r'X-GM-LABELS \(((?:"(?:\\.|[^"\\])*"|[^()"])*)\)', meta)
    if not flags or not labels:
        return "nicht prüfbar"
    for flag in flags.group(1).lower().split():
        if flag in SCHUTZ_FLAGS:
            return SCHUTZ_FLAGS[flag]
    marken = labels.group(1).lower().replace("\\\\", "\\")
    for marke, grund in SCHUTZ_LABELS.items():
        if marke in marken:
            return grund
    nachricht = email.message_from_bytes(teile[0][1])
    try:
        mid = (nachricht.get("message-id") or "").strip().strip("<>")
        von, betreff = _kopf(nachricht, "from"), _kopf(nachricht, "subject")
    except (LookupError, UnicodeError, ValueError):
        return "nicht prüfbar"
    if mid != e["id"]:
        return "andere Message-ID"
    if not lo.passt(von, e["absender"]):
        return "anderer Absender"
    if lo.FILTER[belegfilter].search(betreff):
        return "Beleg-Wort"
    return None


def protokoll(text: str) -> None:
    lo.CONFIG.mkdir(parents=True, exist_ok=True)
    pfad = lo.CONFIG / "loeschen.log"
    with open(os.open(pfad, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a", encoding="utf8") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {text}\n")


def gmail_kandidaten(db, treffer: list) -> list:
    """Nur Treffer, deren Dateien alle im Gmail-Konto liegen; älteste zuerst."""
    wurzel = str(db.config["database.mail_root"]).rstrip("/") if "database.mail_root" in db.config \
        else str(db.path)
    nur = [e for e in treffer
           if all(str(p).startswith(f"{wurzel}/{KONTO}/") for p in db.find(e["id"]).filenames())]
    return sorted(nur, key=lambda e: e["datum"])


def verschiebe(m, kandidaten: list, gruppen: list, anzahl: int, trocken: bool, ausgabe=print) -> dict:
    """Bis zu `anzahl` Mails verschieben (trocken: nur prüfen). → Zähler je Ergebnis."""
    filter_je = {g["name"]: g.get("belegfilter", "streng") for g in gruppen}
    if "MOVE" not in m.capabilities:
        raise Abbruch("Server bietet kein MOVE")
    wege = ordner(m)
    if m.select(wege["All"], readonly=trocken)[0] != "OK":
        raise Abbruch("„Alle Nachrichten“ nicht wählbar")
    zaehler, erledigt, fehler = {}, 0, 0

    def zaehle(was):
        zaehler[was] = zaehler.get(was, 0) + 1

    for e in kandidaten:
        if erledigt >= anzahl:
            break
        if not SICHERE_ID.fullmatch(e["id"]):
            zaehle("übersprungen: Message-ID unbrauchbar")
            continue
        uids = suche(m, e["id"])
        if not uids:
            zaehle("nicht (mehr) in „Alle Nachrichten“")
            continue
        for uid in uids:
            if erledigt >= anzahl:
                break
            grund = pruefe(m, uid, e, filter_je[e["gruppe"]])
            if grund:
                zaehle(f"behalten: {grund}")
                continue
            zeile = (f"{e['absender']} | {datetime.date.fromtimestamp(e['datum'])} | "
                     f"{' '.join(e['betreff'].split())} | <{e['id']}>")
            if trocken:
                erledigt += 1
                zaehle("würde verschoben")
                ausgabe("[trocken] " + zeile)
                continue
            protokoll("verschiebe " + zeile)      # vorher: auch bei Abriss ist nachvollziehbar, was lief
            typ, antwort = m.uid("MOVE", uid, wege["Trash"])
            if typ == "OK":
                erledigt += 1
                zaehle("verschoben")
            else:
                fehler += 1
                zaehle("FEHLER")
                protokoll(f"FEHLER {typ} {antwort} <{e['id']}>")
                if fehler >= MAX_FEHLER:
                    raise Abbruch(f"{fehler} Fehler beim Verschieben")
    return zaehler


def lauf(gruppen: list, modus: str, anzahl: int, ausgabe=print) -> int:
    """modus: 'pruefen' (nur lesen) | 'portion' (bis zu `anzahl`) | 'taeglich' (mehr als `anzahl` → nichts)."""
    if anzahl < 1:
        raise Abbruch("Anzahl muss mindestens 1 sein")
    lo.CONFIG.mkdir(parents=True, exist_ok=True)
    with open(lo.CONFIG / "loeschen.lock", "a") as sperre:
        try:
            fcntl.flock(sperre, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Abbruch("ein anderer Löschlauf läuft noch") from None
        db = lo.notmuch2.Database()          # nur lesend, vor dem Netzverkehr wieder zu
        try:
            kandidaten = gmail_kandidaten(db, lo.finde(db, gruppen)[0])
        finally:
            db.close()
        if modus == "taeglich" and len(kandidaten) > anzahl:
            text = f"ABBRUCH: {len(kandidaten)} Kandidaten > Grenze {anzahl}, nichts verschoben"
            protokoll(text)
            ausgabe(text)
            return 2
        if not kandidaten:
            ausgabe("nichts zu tun")
            return 0
        m = verbinde()
        try:
            zaehler = verschiebe(m, kandidaten, gruppen, anzahl, modus == "pruefen", ausgabe)
        except Exception as e:
            if modus != "pruefen":
                protokoll(f"ABBRUCH: {e}")
            raise
        finally:
            try:
                m.logout()
            except (OSError, imaplib.IMAP4.error):
                pass
        bilanz = ", ".join(f"{k}: {v}" for k, v in sorted(zaehler.items()))
        text = f"{modus} ({len(kandidaten)} Gmail-Kandidaten) – {bilanz}"
        if modus != "pruefen":
            protokoll(text)
        ausgabe(text)
        return 1 if zaehler.get("FEHLER") else 0
