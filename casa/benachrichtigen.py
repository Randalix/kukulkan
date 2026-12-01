"""casa: Benachrichtigung für wichtige neue Mails und Mails von Kontakten (Web Push aufs Handy).

Läuft im notmuch-post-new-Hook (alle 5 min nach mbsync) und nach dem Nachsortieren.
Gemeldet wird eine Mail genau einmal, wenn sie
  - im Posteingang liegt, ungelesen ist, nicht von Johannes selbst stammt, kein Spam ist,
  - in einer wichtigen Kategorie (kategorien.json, „wichtig“) steckt, markiert ist
    oder von einer Adresse aus dem Adressbuch kommt (adressbuch.py, jede Kategorie),
  - jünger als 24 h ist (Umsortieren alter Mails löst nichts aus).
Erster Lauf: merkt sich den Bestand, meldet nichts. Mehr als MAX auf einmal → eine Sammelmeldung.

Aufruf: python benachrichtigen.py [--trocken]      (Arbeitsverzeichnis casa/)
Log: CASA_CONFIG_DIR/push.log
"""
import argparse
import datetime
import email.utils
import fcntl
import re
import sys
from typing import Any, Dict, List, Set

import notmuch2

import adressbuch
import kachel
import kontakte
import push
import regeln

MAX = 4
FENSTER = "date:24h.."
MERKEN = 3000


def _log(text: str) -> None:
    regeln.ORDNER.mkdir(parents=True, exist_ok=True)
    with (regeln.ORDNER / "push.log").open("a", encoding="utf8") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {text}\n")


BASIS = f"tag:inbox and tag:unread and not tag:sent and not tag:spam and {FENSTER}"


def wichtig_tags() -> Set[str]:
    return {k["tag"] for k in regeln.kategorien() if regeln.ist_wichtig(k)} | {"flagged"}


def _name(von: str) -> str:
    m = re.match(r'\s*"?([^"<]+?)"?\s*<', von or "")
    return (m.group(1) if m else (von or "")).strip() or "Unbekannt"


def _adresse(m) -> str:
    try:
        return email.utils.parseaddr(m.header("from") or "")[1].lower()
    except LookupError:     # Mail ohne From
        return ""


def kandidaten() -> List[Dict[str, Any]]:
    wichtig, bekannt = wichtig_tags(), adressbuch.adressen() - kontakte.eigene()
    db = notmuch2.Database()
    try:
        # Absender hier genau vergleichen: notmuch from: vergleicht nur Wortfolgen.
        return [{"id": m.messageid, "thread": m.threadid, "von": _name(m.header("from") or ""),
                 "betreff": (m.header("subject") or "(ohne Betreff)").strip()}
                for m in db.messages(BASIS, sort=notmuch2.Database.SORT.OLDEST_FIRST)
                if wichtig & set(m.tags) or _adresse(m) in bekannt]
    finally:
        db.close()


def nachrichten(neu: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if len(neu) <= MAX:
        return [{"titel": m["von"], "text": m["betreff"], "thread": m["thread"], "tag": "thread-" + m["thread"]}
                for m in neu]
    namen = ", ".join(dict.fromkeys(m["von"] for m in neu[-5:]))
    return [{"titel": f"{len(neu)} wichtige neue Mails", "text": namen, "thread": "", "tag": "sammel"}]


def lauf(trocken: bool = False) -> int:
    regeln.ORDNER.mkdir(parents=True, exist_ok=True)
    with (regeln.ORDNER / "push-stand.lock").open("w") as sperre:
        fcntl.flock(sperre, fcntl.LOCK_EX)    # Hook und Nachsortieren nicht doppelt melden
        return _lauf(trocken)


def _lauf(trocken: bool) -> int:
    stand = regeln._lies("push-stand.json", None)
    alle = kandidaten()
    if stand is None:        # erster Lauf: Bestand merken, nichts melden
        if not trocken:
            regeln._schreib("push-stand.json", {"gemeldet": [m["id"] for m in alle][-MERKEN:]})
        return 0
    gemeldet = list(stand.get("gemeldet", []))
    schon = set(gemeldet)
    neu = [m for m in alle if m["id"] not in schon]
    if not neu:
        return 0
    if trocken:
        for n in nachrichten(neu):
            print(f"[trocken] {n['titel']}: {n['text']}")
        return len(neu)
    if push.abos():
        for n in nachrichten(neu):
            erg = push.senden(n)
            _log(f"{n['titel']}: {n['text'][:80]} → {erg}")
    gemeldet = (gemeldet + [m["id"] for m in neu])[-MERKEN:]
    regeln._schreib("push-stand.json", {"gemeldet": gemeldet})
    return len(neu)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--trocken", action="store_true")
    a = ap.parse_args(argv)
    try:
        lauf(a.trocken)
    except Exception as e:   # Hook darf notmuch new nie stören
        print(f"benachrichtigen: {e}", file=sys.stderr)
        _log(f"FEHLER {e}")
    if not a.trocken:
        try:
            kachel.schreiben()     # Zähler auf der Startseite frisch halten
        except Exception as e:
            print(f"kachel: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
