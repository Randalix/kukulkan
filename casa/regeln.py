"""casa: Regeln und Kategorien (Ablage, Prüfung, Anwenden, Batch-Datei für den post-new-Hook).

Ablage in CASA_CONFIG_DIR (Default ~/.config/mail-web):
  kategorien.json  [{name, tag, hilfe}]
  regeln.json      [{id, name, query, plus, minus, aktiv, erstellt}]
  regeln.batch     erzeugt; der post-new-Hook ruft `notmuch tag --batch --input=…` auf.
Jede Regel wirkt im Hook nur auf `tag:new and not tag:geregelt`, danach `+geregelt`.
"""
import datetime
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List

import notmuch2

import spamordner

ORDNER = Path(os.getenv("CASA_CONFIG_DIR", os.path.expanduser("~/.config/mail-web")))
MARKER = "geregelt"
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# Tags, die die App nie setzen/entfernen darf (Zustand von notmuch/Hooks)
GESCHUETZT = {"new", MARKER, "deleted", "sent", "draft", "attachment", "signed", "encrypted",
              "replied", "passed", spamordner.ZURUECK}

STANDARD_KATEGORIEN = [
    {"name": "Arbeit", "tag": "work", "wichtig": True, "hilfe": "Jobs, Kunden, Projekte"},
    {"name": "Rechnung", "tag": "invoice", "wichtig": True, "hilfe": "Rechnungen, Zahlungen, Belege"},
    {"name": "Shopping", "tag": "shopping", "hilfe": "Bestellungen, Versand, Händler"},
    {"name": "Sozial", "tag": "social", "hilfe": "soziale Netzwerke, Gruppen, Foodsharing"},
    {"name": "Newsletter", "tag": "newsletter", "hilfe": "Newsletter, Werbung, Angebote"},
    {"name": "Info", "tag": "info", "hilfe": "automatische Benachrichtigungen, Konten, Sicherheit"},
    {"name": "Privat", "tag": "privat", "wichtig": True, "hilfe": "Familie, Freunde, persönliche Mails"},
    {"name": "Unwichtig", "tag": "unwichtig", "hand": True, "hilfe": "von Johannes als unwichtig markiert"},
    {"name": "Spam-Verdacht", "tag": "spammy", "hilfe": "Spam, Gewinnspiele, Casino, Betrug"},
]


class RegelFehler(ValueError):
    pass


def _lies(name: str, standard: Any) -> Any:
    p = ORDNER / name
    if not p.exists():
        return standard
    return json.loads(p.read_text(encoding="utf8"))


def _schreib(name: str, daten: Any) -> None:
    ORDNER.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=ORDNER, prefix="." + name)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        if isinstance(daten, str):
            f.write(daten)
        else:
            json.dump(daten, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ORDNER / name)


def kategorien() -> List[Dict[str, str]]:
    return _lies("kategorien.json", STANDARD_KATEGORIEN)


WICHTIG_STANDARD = {"work", "invoice", "privat"}


def ist_wichtig(k: Dict[str, Any]) -> bool:
    return bool(k.get("wichtig", k.get("tag") in WICHTIG_STANDARD))


def wichtig_query() -> str:
    """Startansicht „Wichtig“: Posteingang ohne unwichtige Kategorien. Markierte Mails und Mails
    ohne Kategorie bleiben drin (Unbekanntes soll nicht verschwinden; der Morgenlauf ordnet ein)."""
    unwichtig = sorted(k["tag"] for k in kategorien() if not ist_wichtig(k))
    if not unwichtig:
        return "tag:inbox"
    return "tag:inbox and (tag:flagged or not (" + " or ".join(f"tag:{t}" for t in unwichtig) + "))"


def regeln() -> List[Dict[str, Any]]:
    return _lies("regeln.json", [])


THEMEN_ZEITRAUM = os.getenv("CASA_THEMEN_ZEITRAUM", "date:6w..")   # Themen sind „aktuell“


def themen() -> Dict[str, Any]:
    return _lies("themen.json", {"erzeugt": 0, "themen": []})


def themen_speichern(db: notmuch2.Database, roh: List[Dict[str, str]]) -> Dict[str, Any]:
    """Prüft Modell-Themen (Query gültig, keine tag:/date:, Treffer > 0) und legt sie ab."""
    aus, gesehen = [], set()
    for t in roh:
        q = t["query"]
        if re.search(r"\b(tag|date|path|folder|id|thread|lastmod):", q, re.I):
            continue
        try:
            pruefe_query(db, q)
            voll = f"({q}) and {THEMEN_ZEITRAUM}"
            n = db.count_threads(f"{voll} and tag:inbox")
        except (RegelFehler, notmuch2.NotmuchError):
            continue
        if n < 1 or voll in gesehen:
            continue
        gesehen.add(voll)
        aus.append({"name": t["name"], "query": voll, "treffer": n})
    daten = {"erzeugt": int(time.time()), "themen": aus[:8]}
    _schreib("themen.json", daten)
    return daten


def pruefe_tags(tags: Iterable[str]) -> List[str]:
    aus = []
    for t in tags:
        t = (t or "").strip().lower()
        if not t:
            continue
        if t == "inbox" or t == "unread":
            aus.append(t)
            continue
        if not TAG_RE.match(t) or t in GESCHUETZT:
            raise RegelFehler(f"Tag nicht erlaubt: {t!r}")
        aus.append(t)
    return sorted(set(aus))


def pruefe_query(db: notmuch2.Database, query: str) -> int:
    q = (query or "").strip()
    if not q or "\n" in q or "\r" in q or len(q) > 500:
        raise RegelFehler("Suche leer, zu lang oder mehrzeilig")
    if q in ("*", "tag:inbox", "tag:unread"):
        raise RegelFehler("Suche zu allgemein")
    # Klammern müssen ausgeglichen sein (außerhalb von "…"), sonst bricht die Query im
    # Hook aus "tag:new and not tag:geregelt and (…)" aus und trifft alle Mails.
    tiefe, in_q = 0, False
    for c in q:
        if c == '"':
            in_q = not in_q
        elif not in_q and c in "()":
            tiefe += 1 if c == "(" else -1
            if tiefe < 0:
                break
    if tiefe != 0 or in_q:
        raise RegelFehler("Klammern oder Anführungszeichen nicht ausgeglichen")
    try:
        return db.count_messages(q)
    except notmuch2.NotmuchError as e:
        raise RegelFehler(f"Suche ungültig: {e}") from e


def normalisiere(db: notmuch2.Database, roh: Dict[str, Any]) -> Dict[str, Any]:
    plus, minus = pruefe_tags(roh.get("plus", [])), pruefe_tags(roh.get("minus", []))
    if "unread" in plus or "inbox" in plus:
        raise RegelFehler("Regeln dürfen nichts in den Posteingang holen oder ungelesen machen")
    if not plus and not minus:
        raise RegelFehler("Regel ändert nichts")
    if set(plus) & set(minus):
        raise RegelFehler("Tag zugleich hinzufügen und entfernen")
    query = (roh.get("query") or "").strip()
    treffer = pruefe_query(db, query)
    name = re.sub(r"\s+", " ", str(roh.get("name") or query))[:60]
    return {"name": name, "query": query, "plus": plus, "minus": minus,
            "erklaerung": str(roh.get("erklaerung") or "")[:200], "treffer": treffer}


ADRESSE_RE = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)+")


def gelernt() -> Dict[str, str]:
    """Vom Morgenlauf gelernte Absender {adresse: kategorie} (morgens.py)."""
    return _lies("gelernt.json", {}).get("absender", {})


def gesehen() -> Dict[str, int]:
    """Kategorie-Tag → Zeitpunkt, zu dem Johannes sie zuletzt geöffnet hat (Tab-Leiste „N neu“)."""
    roh = _lies("gesehen.json", {})
    return {k: int(v) for k, v in roh.items() if isinstance(v, (int, float))}


def gesehen_setzen(tags: List[str], ts: int = 0) -> Dict[str, int]:
    kats = {k["tag"] for k in kategorien()}
    g = gesehen()
    for t in tags:
        if t in kats:
            g[t] = ts or int(time.time())
    _schreib("gesehen.json", g)
    return g


def gelernt_speichern(absender: Dict[str, str]) -> None:
    kats = {k["tag"] for k in kategorien()}
    sauber = {a: k for a, k in sorted(absender.items())
              if ADRESSE_RE.fullmatch(a) and k in kats}
    _schreib("gelernt.json", {"erzeugt": int(time.time()), "absender": dict(list(sauber.items())[:3000])})
    _schreib("regeln.batch", batch_text(regeln()))


def batch_text(liste: List[Dict[str, Any]]) -> str:
    import spamordner
    zeilen = ["# erzeugt von mail_web/casa/regeln.py – nicht von Hand ändern",
              # Anbieter-Spam (Junk / Gmail-Spam) gar nicht erst in den Posteingang (Joe 2026-11-28)
              f"+spam -inbox -- tag:new and {spamordner.anbieter_spam_query()}"]
    for r in liste:
        if not r.get("aktiv", True):
            continue
        ops = " ".join([f"+{t}" for t in r["plus"]] + [f"-{t}" for t in r["minus"]])
        zeilen.append(f"{ops} -- tag:new and not tag:{MARKER} and ({r['query']})")
    # Gelernte Absender: nur Kategorie, nur wenn noch keine gesetzt ist (Joes Regeln zuerst)
    kats = {k["tag"] for k in kategorien()}
    ohne = " or ".join(f"tag:{k}" for k in sorted(kats))
    for adr, kat in gelernt().items():
        if ADRESSE_RE.fullmatch(adr) and kat in kats:
            zeilen.append(f'+{kat} -- tag:new and not tag:{MARKER} and not ({ohne}) and from:"{adr}"')
    zeilen.append(f"+{MARKER} -- tag:new and not tag:{MARKER}")
    return "\n".join(zeilen) + "\n"


def speichere(regel: Dict[str, Any]) -> Dict[str, Any]:
    liste = regeln()
    r = {"id": uuid.uuid4().hex[:8], "name": regel["name"], "query": regel["query"],
         "plus": regel["plus"], "minus": regel["minus"], "aktiv": True,
         "erstellt": datetime.datetime.now().isoformat(timespec="seconds")}
    liste.append(r)
    _schreib("regeln.json", liste)
    _schreib("regeln.batch", batch_text(liste))
    return r


def loesche(rid: str) -> bool:
    liste = regeln()
    neu = [r for r in liste if r["id"] != rid]
    if len(neu) == len(liste):
        return False
    _schreib("regeln.json", neu)
    _schreib("regeln.batch", batch_text(neu))
    return True


def schreib_db(retries: int = 20) -> notmuch2.Database:
    """Schreibzugriff; wartet, falls `notmuch new` (Timer) gerade sperrt."""
    letzter = None
    for _ in range(retries):
        try:
            return notmuch2.Database(mode=notmuch2.Database.MODE.READ_WRITE)
        except notmuch2.NotmuchError as e:
            letzter = e
            time.sleep(0.5)
    raise RegelFehler(f"Datenbank gesperrt: {letzter}")


def tagge(query: str, plus: List[str], minus: List[str], limit: int = 5000) -> int:
    """Wendet Tags auf alle Nachrichten der Query an (inkl. Maildir-Flags)."""
    plus, minus = pruefe_tags(plus), pruefe_tags(minus)
    db = schreib_db()
    n = 0
    try:
        with db.atomic():
            for msg in db.messages(query, exclude_tags=[]):
                n += 1
                if n > limit:
                    raise RegelFehler(f"Mehr als {limit} Nachrichten, abgebrochen")
                with msg.frozen():
                    for t in minus:
                        msg.tags.discard(t)
                    for t in plus:
                        msg.tags.add(t)
                msg.tags.to_maildir_flags()
    finally:
        db.close()
    return n


# ---- Aktionen aus der Liste (feste Tag-Änderungen, mit Rückgängig) ----------
AKTIONEN = {
    "archiv": ([], ["inbox"]),
    "gelesen": ([], ["unread"]),
    "ungelesen": (["unread"], []),
    "spam": (["spam"], ["inbox", "unread"]),
    "kein_spam": (["inbox", spamordner.ZURUECK], ["spam"]),   # Hook holt die Datei zurück
    "unwichtig": (["unwichtig"], []),   # bleibt im Posteingang, fällt aus „Wichtig“
}
BETROFFEN = {"inbox", "unread", "spam", "unwichtig", spamordner.ZURUECK}   # nur diese merkt sich der Schnappschuss
JUNK = "@junk"   # Pseudo-Eintrag im Schnappschuss: eine Datei lag schon im Spam-Ordner


def aktion(thread_ids: List[str], name: str) -> Dict[str, List[str]]:
    """Wendet eine feste Aktion auf ganze Threads an. Rückgabe: Schnappschuss
    {message_id: [betroffene Tags vorher]} für rueckgaengig()."""
    if name not in AKTIONEN:
        raise RegelFehler(f"Unbekannte Aktion: {name}")
    if not thread_ids or not all(isinstance(t, str) and t.isalnum() for t in thread_ids):
        raise RegelFehler("Keine gültigen Threads")
    plus, minus = AKTIONEN[name]
    query = " or ".join(f"thread:{t}" for t in thread_ids)
    vorher: Dict[str, List[str]] = {}
    db = schreib_db()
    root = spamordner.mail_root(db)
    try:
        with db.atomic():
            for msg in db.messages(query, exclude_tags=[]):
                vorher[msg.messageid] = sorted(BETROFFEN & set(msg.tags)) + (
                    [JUNK] if spamordner.in_junk(msg.filenames(), root) else [])
                with msg.frozen():
                    for t in minus:
                        msg.tags.discard(t)
                    for t in plus:
                        msg.tags.add(t)
                msg.tags.to_maildir_flags()
    finally:
        db.close()
    return vorher


def rueckgaengig(vorher: Dict[str, List[str]]) -> int:
    """Stellt die betroffenen Tags laut Schnappschuss wieder her (andere Tags bleiben).
    Hat der Hook eine Spam-Mail inzwischen in den Spam-Ordner verschoben, holt `kein-spam`
    sie beim nächsten Lauf zurück."""
    db = schreib_db()
    root = spamordner.mail_root(db)
    n = 0
    try:
        with db.atomic():
            for mid, eintrag in vorher.items():
                msg = db.find(mid)
                tags = set(eintrag) - {JUNK}
                if ("spam" not in tags and JUNK not in eintrag
                        and spamordner.in_junk(msg.filenames(), root)):
                    tags.add(spamordner.ZURUECK)
                with msg.frozen():
                    for t in BETROFFEN - tags:
                        msg.tags.discard(t)
                    for t in tags:
                        msg.tags.add(t)
                msg.tags.to_maildir_flags()
                n += 1
    finally:
        db.close()
    return n
