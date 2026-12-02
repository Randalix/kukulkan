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
import ssl
import subprocess
import time

import idle
import loeschen as lo

KONTO = "j.heintz.90@gmail.com"
SCHUTZ_LABELS = {"\\starred": "markiert", "\\sent": "gesendet", "\\draft": "Entwurf"}
SCHUTZ_FLAGS = {"\\flagged": "markiert", "\\answered": "beantwortet", "\\draft": "Entwurf"}
# Message-ID geht in den Suchbefehl: nichts, was die Anführungszeichen verlassen könnte.
# notmuch erfindet für Mails ohne Message-ID eine eigene, die der Server nicht kennt.
SICHERE_ID = re.compile(r"(?!notmuch-sha1-)[!#-\[\]-~]+")
MAX_FEHLER = 3
NETZFEHLER = (OSError, imaplib.IMAP4.abort)      # Timeout, getrennte Verbindung, SSL-Fehler
MAX_NEU_VERBINDEN = 5
PAUSE_NEU_VERBINDEN = 30


class Abbruch(RuntimeError):
    pass


def verbinde():
    konto = idle.konten(idle.MBSYNCRC.read_text(), [KONTO])[KONTO]
    r = subprocess.run(konto["passcmd"], shell=True, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise Abbruch(f"PassCmd rc={r.returncode}")
    # Ohne eigenen Kontext prüft imaplib (Python 3.13) weder Zertifikat noch Servernamen.
    m = imaplib.IMAP4_SSL(konto["host"], konto["port"], timeout=60,
                          ssl_context=ssl.create_default_context())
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


def antwort(daten: list, uid: str):
    """→ (eigene Metadaten, Kopfzeilen, fremde Meldungen zur selben UID) oder None.

    imaplib mischt unaufgeforderte FETCH-Meldungen (auch zu anderen Mails) unter die Antwort.
    Zur eigenen Antwort gehören nur das Tupel und der Rest direkt dahinter."""
    stellen = [i for i, d in enumerate(daten) if isinstance(d, tuple)]
    if len(stellen) != 1:
        return None
    i = stellen[0]
    teile, belegt = [daten[i][0]], {i}
    if i + 1 < len(daten) and isinstance(daten[i + 1], bytes) and not re.match(rb"\d+ \(", daten[i + 1]):
        teile.append(daten[i + 1])
        belegt.add(i + 1)
    meta = b" ".join(teile).decode("utf8", "replace")
    meine = re.compile(rf"\bUID {uid}\b")
    if not meine.search(meta):
        return None
    fremd = [d.decode("utf8", "replace") for k, d in enumerate(daten)
             if k not in belegt and isinstance(d, bytes)]
    return meta, daten[i][1], [z for z in fremd if meine.search(z)]


def eigener_thread(m, thread: str) -> bool:
    """Hat Joe in dem Gmail-Thread geschrieben? (Der lokale Stand kann veraltet sein.)"""
    von = " ".join(f"from:{a}" for a in lo.EIGENE)
    typ, daten = m.uid("SEARCH", None, "X-GM-THRID", thread, "X-GM-RAW", f'"{{from:me {von}}}"')
    if typ != "OK":
        raise Abbruch(f"SEARCH Thread: {typ}")
    return bool(daten and daten[0] and daten[0].split())


def im_papierkorb(m, wege: dict, message_id: str, trocken: bool) -> bool:
    """Liegt die Mail jetzt im Papierkorb? Gmail meldet bei `MOVE` gelegentlich „System Error“,
    obwohl verschoben wurde (so beobachtet am 01.12.: 4 von 158). Danach wieder „Alle Nachrichten“."""
    m.select(wege["Trash"], readonly=True)
    try:
        return bool(suche(m, message_id))
    finally:
        m.select(wege["All"], readonly=trocken)


def pruefe(m, uid, e: dict, gruppe: dict, jetzt: float = None):
    """Prüft einen Treffer auf dem Server → None (darf weg) oder der Grund, ihn zu behalten."""
    typ, daten = m.uid("FETCH", uid, "(UID FLAGS INTERNALDATE X-GM-LABELS X-GM-THRID "
                                     "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])")
    teile = antwort(daten or [], uid.decode()) if typ == "OK" else None
    if not teile:
        return "nicht prüfbar"
    meta, kopf, weitere = teile
    # FLAGS/Labels stehen je nach Server vor oder nach dem Kopfzeilen-Block
    flags = re.search(r"FLAGS \(([^)]*)\)", meta)
    labels = re.search(r'X-GM-LABELS \(((?:"(?:\\.|[^"\\])*"|[^()"])*)\)', meta)
    thread = re.search(r"X-GM-THRID (\d+)", meta)
    eingang = imaplib.Internaldate2tuple(meta.encode())
    if not flags or not labels or not thread or not eingang:
        return "nicht prüfbar"
    alle_flags = flags.group(1).split()
    for zeile in weitere:             # neuere Meldung zur selben Mail: zählt zusätzlich als Schutz
        alle_flags += [f for t in re.findall(r"FLAGS \(([^)]*)\)", zeile) for f in t.split()]
    for flag in alle_flags:
        if flag.lower() in SCHUTZ_FLAGS:
            return SCHUTZ_FLAGS[flag.lower()]
    marken = labels.group(1).lower().replace("\\\\", "\\")
    for marke, grund in SCHUTZ_LABELS.items():
        if marke in marken:
            return grund
    # Dieselbe Message-ID kann eine neue Mail tragen; notmuch kennt dann nur eines der Daten.
    if time.mktime(eingang) > (jetzt or time.time()) - int(gruppe["tage"]) * 86400:
        return "zu jung"
    nachricht = email.message_from_bytes(kopf)
    try:
        mid = (nachricht.get("message-id") or "").strip().strip("<>")
        von, betreff = _kopf(nachricht, "from"), _kopf(nachricht, "subject")
    except (LookupError, UnicodeError, ValueError):
        return "nicht prüfbar"
    if mid != e["id"]:
        return "andere Message-ID"
    if not lo.passt(von, e["absender"]):
        return "anderer Absender"
    if lo.FILTER[gruppe.get("belegfilter", "streng")].search(betreff):
        return "Beleg-Wort"
    if eigener_thread(m, thread.group(1)):
        return "eigener Thread"
    return None


def protokoll(text: str) -> None:
    lo.CONFIG.mkdir(parents=True, exist_ok=True)
    pfad = lo.CONFIG / "loeschen.log"
    with open(os.open(pfad, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a", encoding="utf8") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {text}\n")


def gmail_kandidaten(db, treffer: list) -> list:
    """Nur Gmail-Treffer, die noch in „Alle Nachrichten“ liegen; älteste zuerst.

    Alle Dateien im Gmail-Konto, eine in `All Mail`, keine in Papierkorb oder Spam: sonst
    zählten schon Verschobene bis zur Leerung weiter mit (und gegen die Tagesgrenze)."""
    wurzel = str(db.config["database.mail_root"]).rstrip("/") if "database.mail_root" in db.config \
        else str(db.path)

    def da(e):
        dateien = [str(p) for p in db.find(e["id"]).filenames()]
        if not all(p.startswith(f"{wurzel}/{KONTO}/") for p in dateien):
            return False
        boxen = {p[len(f"{wurzel}/{KONTO}/"):].rsplit("/", 2)[0].split("/")[-1] for p in dateien}
        return "All Mail" in boxen and not boxen & {"Trash", "Spam"}

    return sorted(filter(da, treffer), key=lambda e: e["datum"])


def verschiebe(m, kandidaten: list, gruppen: list, anzahl: int, trocken: bool, ausgabe=print,
               stand: dict = None) -> dict:
    """Bis zu `anzahl` Mails verschieben (trocken: nur prüfen). → Zähler je Ergebnis.

    `stand` überlebt einen Verbindungsabbruch: Mit demselben Dict und neuer Verbindung geht es
    bei der unterbrochenen Mail weiter (deren Treffer werden einfach erneut gesucht)."""
    if stand is None:
        stand = {}
    stand.setdefault("i", 0)
    stand.setdefault("erledigt", 0)
    stand.setdefault("fehler", 0)
    zaehler = stand.setdefault("zaehler", {})
    gruppe_je = {g["name"]: g for g in gruppen}
    if "MOVE" not in m.capabilities:
        raise Abbruch("Server bietet kein MOVE")
    wege = ordner(m)
    if m.select(wege["All"], readonly=trocken)[0] != "OK":
        raise Abbruch("„Alle Nachrichten“ nicht wählbar")

    def zaehle(was):
        zaehler[was] = zaehler.get(was, 0) + 1

    for stand["i"] in range(stand["i"], len(kandidaten)):
        e = kandidaten[stand["i"]]
        if stand["erledigt"] >= anzahl:
            break
        if not SICHERE_ID.fullmatch(e["id"]):
            zaehle("übersprungen: Message-ID unbrauchbar")
            continue
        uids = suche(m, e["id"])
        if not uids:
            zaehle("nicht (mehr) in „Alle Nachrichten“")
            continue
        for uid in uids:
            if stand["erledigt"] >= anzahl:
                break
            grund = pruefe(m, uid, e, gruppe_je[e["gruppe"]])
            if grund:
                zaehle(f"behalten: {grund}")
                continue
            zeile = (f"{e['absender']} | {datetime.date.fromtimestamp(e['datum'])} | "
                     f"{' '.join(e['betreff'].split())} | <{e['id']}>")
            if trocken:
                stand["erledigt"] += 1
                zaehle("würde verschoben")
                ausgabe("[trocken] " + zeile)
                continue
            protokoll("verschiebe " + zeile)      # vorher: auch bei Abriss ist nachvollziehbar, was lief
            typ, antwort = m.uid("MOVE", uid, wege["Trash"])
            if typ == "OK":
                stand["erledigt"] += 1
                zaehle("verschoben")
            elif im_papierkorb(m, wege, e["id"], trocken) and not suche(m, e["id"]):
                stand["erledigt"] += 1
                zaehle("verschoben (trotz Fehlermeldung)")
                protokoll(f"Fehlermeldung {typ} {antwort}, aber verschoben <{e['id']}>")
            else:
                stand["fehler"] += 1
                zaehle("FEHLER")
                protokoll(f"FEHLER {typ} {antwort} <{e['id']}>")
                if stand["fehler"] >= MAX_FEHLER:
                    raise Abbruch(f"{stand['fehler']} Fehler beim Verschieben")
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
        stand, versuche = {}, 0
        while True:
            try:
                m = verbinde()
            except Exception as e:              # unbeaufsichtigt: muss im Protokoll stehen
                protokoll(f"ABBRUCH beim Verbinden: {type(e).__name__}: {e}")
                raise Abbruch(f"keine Verbindung: {e}") from e
            try:
                zaehler = verschiebe(m, kandidaten, gruppen, anzahl, modus == "pruefen", ausgabe, stand)
                break
            except NETZFEHLER as e:
                versuche += 1
                if modus != "pruefen":
                    protokoll(f"Verbindung verloren ({type(e).__name__}: {e}), Versuch {versuche}/{MAX_NEU_VERBINDEN}")
                if versuche > MAX_NEU_VERBINDEN:
                    if modus != "pruefen":
                        protokoll(f"ABBRUCH: Verbindung {versuche}× verloren")
                    raise Abbruch(f"Verbindung {versuche}× verloren: {e}") from e
                time.sleep(PAUSE_NEU_VERBINDEN)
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
