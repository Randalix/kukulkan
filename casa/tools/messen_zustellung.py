#!/usr/bin/python3
"""Misst, wie lange eine Mail an Gmail bis in den notmuch-Index auf Albus braucht (Login-Code-Wartezeit).

Je Testmail: per msmtp von johannes@riotpixels.de an j.heintz.90@gmail.com senden, dann
  Postfach = Mail per IMAP-Suche (nur lesend, 1 s Takt) bei Gmail gefunden,
  Datei    = Maildir-Datei angelegt (ctime),
  Index    = `notmuch count id:…` findet sie.
Alle Zeiten ab Absenden. Am Ende räumt das Werkzeug seine Testmails selbst auf: genau die gesendeten
Message-IDs (Betreff-Suche + Prüfung) per UID MOVE nach [Google Mail]/Trash. Sonst wird nichts angefasst.

Aufruf: messen_zustellung.py [--anzahl 5] [--pause 60] [--ohne-abfrage] [--behalten]
Hinweis: die Abfrage jede Sekunde ist eine zweite IMAP-Verbindung; --ohne-abfrage misst nur den Index.
"""
import argparse
import email.utils
import json
import os
import re
import statistics
import subprocess
import sys
import time
import uuid
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import idle  # noqa: E402

VON = "johannes@riotpixels.de"
AN = "j.heintz.90@gmail.com"
PAPIERKORB = "[Google Mail]/Trash"
LIMIT = 300


def nm(*a) -> str:
    return subprocess.run(["notmuch", *a], capture_output=True, text=True).stdout.strip()


def verbinden(konto: dict):
    imap = idle.Imap(konto)
    imap.anmelden(konto["user"], idle.passwort(konto))   # EXAMINE: nur lesend
    return imap


def eigene_uids(treffer: list, kopf: str, mids: set) -> list:
    """Nur UIDs, deren Message-ID exakt `latenztest-<32 hex>@riotpixels.de` ist und in `mids` steht."""
    eigene = []
    for u in treffer:
        teil = re.search(rf"UID {u}\b.*?(?=\* \d+ FETCH|\Z)", kopf, re.S)
        gefunden = re.search(r"Message-ID: <(latenztest-[0-9a-f]{32}@riotpixels\.de)>", teil.group(0) if teil else "", re.I)
        if gefunden and gefunden.group(1) in mids:
            eigene.append(u)
    return eigene


def messen(lauf: str, nr: int, konto: dict, abfragen: bool, mids: set) -> dict:
    mid = f"latenztest-{uuid.uuid4().hex}@riotpixels.de"
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = VON, AN, f"Zustelltest {lauf} {nr}"
    m["Date"], m["Message-ID"] = email.utils.formatdate(localtime=True), f"<{mid}>"
    m.set_content("Automatischer Test (messen_zustellung.py): Zustellzeit bis in die Mail-App. Wird aufgeräumt.\n")
    mids.add(mid)                                   # vor dem Senden merken: Aufräumen findet auch Abgebrochenes
    imap = None
    try:
        imap = verbinden(konto) if abfragen else None   # vor dem Senden anmelden: die Anmeldezeit zählt nicht mit
    except Exception as e:
        print(f"Abfrage-Verbindung nicht möglich ({e}), messe nur den Index", flush=True)
    t0 = time.time()
    r = subprocess.run(["msmtp", "-a", VON, AN], input=m.as_bytes(), capture_output=True, timeout=90)
    z = {"nr": nr, "mid": mid, "gesendet": time.strftime("%H:%M:%S", time.localtime(t0)), "smtp": round(time.time() - t0, 1)}
    if r.returncode:
        z["fehler"] = f"msmtp rc={r.returncode} {r.stderr.decode(errors='replace')[-200:]}"
        if imap:
            imap.schliessen()
        return z
    try:
        _warten(z, mid, t0, konto, imap)
    except Exception as e:
        z["fehler"] = f"{type(e).__name__}: {e}"
    finally:
        if imap:
            imap.schliessen()
    return z


def _warten(z: dict, mid: str, t0: float, konto: dict, imap) -> None:
    nachste = 0.0
    while time.time() - t0 < LIMIT and "index" not in z:
        if imap and "postfach" not in z and time.time() >= nachste:
            nachste = time.time() + 1
            try:
                imap.befehl("NOOP")
                if any(re.match(r"\* SEARCH \d", x) for x in imap.befehl(f'UID SEARCH HEADER Message-ID "{mid}"')):
                    z["postfach"] = round(time.time() - t0, 1)
            except Exception:
                imap.schliessen()
                imap = None                  # Abfrage fällt aus: für diese Mail kein „postfach“-Wert, Index wird weiter gemessen
        if nm("count", f"id:{mid}") != "0":
            z["index"] = round(time.time() - t0, 1)
            dateien = nm("search", "--output=files", f"id:{mid}").splitlines()
            if dateien:
                z["datei"] = round(min(os.stat(f).st_ctime for f in dateien) - t0, 1)
        else:
            time.sleep(0.25)
    if "index" not in z:
        z["fehler"] = f"nicht im Index nach {LIMIT} s"


def aufraeumen(lauf: str, mids: set, konto: dict) -> int:
    """Genau die gesendeten Mails (Message-ID geprüft) in den Papierkorb; gibt die Anzahl zurück."""
    imap = idle.Imap(konto)
    imap.anmelden(konto["user"], idle.passwort(konto))
    try:
        imap.befehl("SELECT INBOX")                       # schreibend, nur für UID MOVE
        treffer = [u for x in imap.befehl(f'UID SEARCH SUBJECT "{lauf}"') if x.startswith("* SEARCH") for u in x.split()[2:]]
        if not treffer:
            return 0
        kopf = "\n".join(imap.befehl("UID FETCH " + ",".join(treffer) + " (UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"))
        eigene = eigene_uids(treffer, kopf, mids)         # je UID prüfen, nicht nur zählen
        if not eigene:
            return 0
        imap.befehl("CAPABILITY")
        if "MOVE" not in " ".join(imap.befehl("CAPABILITY")):
            raise RuntimeError("Server kennt kein MOVE")
        imap.befehl("UID MOVE " + ",".join(eigene) + f' "{PAPIERKORB}"')
        return len(eigene)
    finally:
        imap.schliessen()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--anzahl", type=int, default=5)
    ap.add_argument("--pause", type=float, default=60, help="Sekunden zwischen den Mails (+0–30 s zufällig)")
    ap.add_argument("--ohne-abfrage", action="store_true")
    ap.add_argument("--behalten", action="store_true", help="Testmails nicht aufräumen")
    a = ap.parse_args(argv)
    konto = idle.konten(idle.MBSYNCRC.read_text(), [AN])[AN]
    lauf = time.strftime("%m%d-%H%M") + "-" + uuid.uuid4().hex[:4]
    erg, mids = [], set()
    try:
        for i in range(1, a.anzahl + 1):
            if i > 1:
                time.sleep(a.pause + (uuid.uuid4().int % 30))
            z = messen(lauf, i, konto, not a.ohne_abfrage, mids)
            erg.append(z)
            print(json.dumps({k: v for k, v in z.items() if k != "mid"}, ensure_ascii=False), flush=True)
    finally:
        if not a.behalten and mids:
            try:
                print(f"aufgeräumt: {aufraeumen(lauf, mids, konto)} von {len(mids)} Testmails → Papierkorb", flush=True)
            except Exception as e:
                print(f"AUFRÄUMEN FEHLGESCHLAGEN ({e}) – Betreff „Zustelltest {lauf}“ von Hand löschen", flush=True)
    zeiten = sorted(z["index"] for z in erg if "index" in z)
    if zeiten:
        print(f"\nIndex nach Absenden: Median {statistics.median(zeiten):.1f} s, schlechtester {zeiten[-1]:.1f} s, "
              f"{len(zeiten)}/{len(erg)} angekommen")
    return 0 if len(zeiten) == len(erg) else 1


if __name__ == "__main__":
    sys.exit(main())
