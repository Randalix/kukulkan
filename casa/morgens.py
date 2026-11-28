"""casa: Morgenlauf (systemd-Timer, täglich 06:00) – einziger automatischer Einsatz des Modells.

1. Kategorisieren: alle Unterhaltungen im Posteingang ohne Kategorie (Pakete à 40).
   Das Modell darf nur Tags aus kategorien.json vergeben; archiviert wird nie.
2. Absender lernen: Wer in den letzten Wochen ≥ 2 Mails mit immer derselben Kategorie
   hatte, landet in gelernt.json. Daraus entstehen Zeilen in regeln.batch, d. h. tagsüber
   kategorisiert notmuch (post-new-Hook) neue Mails dieser Absender ohne Modell.
3. Themen für die Filterleiste neu erzeugen.

Aufruf: python morgens.py [--max N] [--ohne-themen] [--nachsortieren]     (Arbeitsverzeichnis casa/)
  --nachsortieren: stündlich tagsüber (casa-nachsortieren.timer) – nur neue Mails ohne Kategorie,
  höchstens 2 Pakete, keine Themen; ohne offene Mails wird das Modell gar nicht gefragt.
Log: CASA_CONFIG_DIR/morgens.log
"""
import argparse
import datetime
import os
import re
import sys
import time
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Tuple

import notmuch2

import ki
import regeln

PAKET = 40
LERN_ZEITRAUM = os.getenv("CASA_LERN_ZEITRAUM", "date:26w..")
LERN_MIN = 2
ADRESSE = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+")
LOG = regeln.ORDNER / "morgens.log"


def log(text: str) -> None:
    regeln.ORDNER.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf8") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {text}\n")
    print(text)


def adresse(von: str) -> str:
    m = re.search(r"<([^>]+)>", von or "")
    a = (m.group(1) if m else (von or "")).strip().lower()
    return a if ADRESSE.fullmatch(a) else ""


def ohne_kategorie(kats: Iterable[str]) -> str:
    return "tag:inbox and not tag:spam and not (" + " or ".join(f"tag:{k}" for k in sorted(kats)) + ")"


def kategorisieren(max_threads: int = 2000) -> Tuple[int, int]:
    """→ (Threads ohne Kategorie, davon eingeordnet)."""
    kategorien = regeln.kategorien()
    kat_tags = {k["tag"] for k in kategorien}
    db = notmuch2.Database()
    try:
        offen = [{"tid": t.threadid, "subject": t.subject or "",
                  "authors": [a.strip() for a in (t.authors or "").replace("|", ",").split(",")]}
                 for _, t in zip(range(max_threads),
                                 db.threads(ohne_kategorie(kat_tags), sort=notmuch2.Database.SORT.NEWEST_FIRST))]
    finally:
        db.close()
    fertig, fehlschlaege = 0, 0
    for i in range(0, len(offen), PAKET):
        paket = offen[i:i + PAKET]
        t0 = time.time()
        try:
            roh = ki.kategorisiere([dict(t, nr=str(n)) for n, t in enumerate(paket)], kategorien)
            fehlschlaege = 0
        except ki.KiFehler as e:
            fehlschlaege += 1
            log(f"Paket {i // PAKET + 1}: Modell-Fehler {e}")
            if fehlschlaege >= 3:
                log("Abbruch: Modell dreimal nicht erreichbar")
                break
            continue
        je_tag: Dict[str, List[str]] = defaultdict(list)
        for n, tag in roh.items():
            if n.isdigit() and int(n) < len(paket):
                je_tag[tag].append(paket[int(n)]["tid"])
        for tag, tids in je_tag.items():
            # nur Threads, die noch keine Kategorie haben (Joe kann inzwischen geklickt haben)
            q = "(" + " or ".join(f"thread:{t}" for t in tids) + ") and not (" + \
                " or ".join(f"tag:{k}" for k in sorted(kat_tags)) + ")"
            regeln.tagge(q, [tag], [])
            fertig += len(tids)
        log(f"Paket {i // PAKET + 1}: {sum(len(v) for v in je_tag.values())}/{len(paket)} eingeordnet "
            f"({time.time() - t0:.1f} s)")
    return len(offen), fertig


def lerne(paare: Iterable[Tuple[str, str]], min_n: int = LERN_MIN) -> Dict[str, str]:
    """[(adresse, kategorie)] → {adresse: kategorie}, nur wenn eindeutig und ≥ min_n Mails."""
    je: Dict[str, Counter] = defaultdict(Counter)
    for a, k in paare:
        if a:
            je[a][k] += 1
    return {a: next(iter(c)) for a, c in sorted(je.items())
            if len(c) == 1 and sum(c.values()) >= min_n}


def absender_lernen() -> int:
    kat_tags = {k["tag"] for k in regeln.kategorien()}
    db = notmuch2.Database()
    paare = []
    try:
        eigene = set()
        for k in ("user.primary_email", "user.other_email"):
            try:
                eigene |= {x.strip().lower() for x in (db.config[k] or "").split(";") if x.strip()}
            except (KeyError, notmuch2.NotmuchError):
                pass
        q = f"{LERN_ZEITRAUM} and (" + " or ".join(f"tag:{k}" for k in sorted(kat_tags)) + ")"
        for msg in db.messages(q):
            a = adresse(msg.header("from") or "")
            if a in eigene:
                continue
            for k in kat_tags & set(msg.tags):
                paare.append((a, k))
    finally:
        db.close()
    gelernt = lerne(paare)
    regeln.gelernt_speichern(gelernt)
    return len(gelernt)


def themen() -> int:
    db = notmuch2.Database()
    try:
        gruppen = themen_gruppen(db)
    finally:
        db.close()
    roh = ki.themen(gruppen, regeln.kategorien())
    db = notmuch2.Database()
    try:
        return len(regeln.themen_speichern(db, roh)["themen"])
    finally:
        db.close()


def themen_gruppen(db: notmuch2.Database) -> List[Dict[str, Any]]:
    """Neueste 400 Inbox-Mails nach Absender-Domain (echte Adressen, damit from: stimmt)."""
    gruppen: dict = {}
    for _, msg in zip(range(400), db.messages("tag:inbox", sort=notmuch2.Database.SORT.NEWEST_FIRST)):
        von = msg.header("from") or ""
        adr = (re.search(r"[\w.+-]+@([\w-]+\.)*([\w-]+\.[\w-]+)", von) or [None])[0] or von
        dom = adr.split("@")[-1].lower()
        g = gruppen.setdefault(dom, {"domain": dom, "n": 0, "adressen": set(), "betreffs": []})
        g["n"] += 1
        g["adressen"].add(adr.lower())
        b = msg.header("subject") or ""
        if len(g["betreffs"]) < 3 and b not in g["betreffs"]:
            g["betreffs"].append(b)
    return sorted(gruppen.values(), key=lambda g: -g["n"])[:45]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max", type=int, default=2000, help="höchstens so viele Threads kategorisieren")
    ap.add_argument("--ohne-themen", action="store_true")
    ap.add_argument("--nachsortieren", action="store_true")
    a = ap.parse_args(argv)
    if a.nachsortieren:
        a.max, a.ohne_themen = min(a.max, 2 * PAKET), True
    t0 = time.time()
    rc = 0
    try:
        n, fertig = kategorisieren(a.max)
        if a.nachsortieren and not n:
            return 0          # nichts offen: kein Log-Eintrag, kein Lernlauf
        log(f"{'Nachsortieren' if a.nachsortieren else 'Kategorien'}: {fertig} von {n} Unterhaltungen ohne Kategorie eingeordnet")
    except Exception as e:
        log(f"FEHLER Kategorisieren: {e}"); rc = 1
    try:
        log(f"Gelernt: {absender_lernen()} Absender → notmuch-Regeln (regeln.batch)")
    except Exception as e:
        log(f"FEHLER Lernen: {e}"); rc = 1
    if not a.ohne_themen:
        try:
            log(f"Themen: {themen()} neu")
        except Exception as e:
            log(f"FEHLER Themen: {e}"); rc = 1
    try:   # frisch als wichtig eingeordnete Mails aufs Handy melden (nur < 24 h, je Mail einmal)
        import benachrichtigen
        benachrichtigen.lauf()
    except Exception as e:
        log(f"FEHLER Benachrichtigen: {e}"); rc = 1
    log(f"{'Nachsortieren' if a.nachsortieren else 'Morgenlauf'} fertig ({time.time() - t0:.0f} s)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
