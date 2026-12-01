"""casa: Regeln und Kategorien (Ablage, Prüfung, Anwenden, Batch-Datei für den post-new-Hook).

Ablage in CASA_CONFIG_DIR (Default ~/.config/mail-web):
  kategorien.json  [{name, tag, hilfe}]
  regeln.batch     erzeugt (Anbieter-Spam, gelernte Absender, +geregelt); der post-new-Hook ruft
                   `notmuch tag --batch --input=…` auf.
Filter (Joes Regeln): eine normale notmuch-Batch-Datei FILTER (~/.config/notmuch/default/filter.batch),
die der Hook VOR regeln.batch ausführt. Joe, die Agenten und die Mail-App ändern sie direkt; Format:
  # Name
  +tag -inbox -- tag:new and not tag:geregelt and (<query>)
(Joe 2026-11-29: „der agent soll notmuch filtering verwalten“, eine Datei statt eigener Schicht.)
"""
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List

import notmuch2

import spamordner

ORDNER = Path(os.getenv("CASA_CONFIG_DIR", os.path.expanduser("~/.config/mail-web")))
MARKER = "geregelt"
FILTER = Path(os.getenv("CASA_FILTER") or (ORDNER / "filter.batch" if os.getenv("CASA_CONFIG_DIR")
                                           else Path.home() / ".config/notmuch/default/filter.batch"))
FILTER_KOPF = """\
# notmuch-Filter: eine Zeile je Filter im Format von `notmuch tag --batch`, ausgeführt vom
# post-new-Hook (vor regeln.batch der Mail-App). Jede Zeile wirkt nur auf neue, noch nicht
# geregelte Mails:   +tag -inbox -- tag:new and not tag:geregelt and (<query>)
# Ein Kommentar direkt über einer Zeile ist ihr Name. Verwaltet von Joe, den Agenten und der Mail-App.
"""
SCOPE = f"tag:new and not tag:{MARKER} and ("
_ZEILE = re.compile(r"^((?:[+-][^\s]+\s+)+)--\s+(.+)$")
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


def _filter_id(zeile: str) -> str:
    return hashlib.sha1(zeile.encode()).hexdigest()[:8]


def regeln() -> List[Dict[str, Any]]:
    """Filter aus FILTER als Regeln {id, name, query, plus, minus, aktiv, zeile}."""
    _migriere()
    if not FILTER.exists():
        return []
    aus, name = [], None
    for z in FILTER.read_text(encoding="utf8").splitlines():
        s = z.strip()
        if not s:
            name = None
        elif s.startswith("#"):
            name = s[1:].strip()
        else:
            m = _ZEILE.match(s)
            if m:
                ops, q = m.group(1).split(), m.group(2).strip()
                innen = q[len(SCOPE):-1] if q.startswith(SCOPE) and q.endswith(")") else q
                aus.append({"id": _filter_id(s), "name": (name or innen)[:60], "query": innen, "zeile": s,
                            "plus": [o[1:] for o in ops if o[0] == "+"], "minus": [o[1:] for o in ops if o[0] == "-"],
                            "aktiv": True})
            name = None
    return aus


def filter_zeile(plus: List[str], minus: List[str], query: str) -> str:
    ops = " ".join([f"+{t}" for t in plus] + [f"-{t}" for t in minus])
    return f"{ops} -- {SCOPE}{query})"


def pruefe_filterzeile(db: notmuch2.Database, zeile: str) -> Dict[str, Any]:
    """Zeile im Filterformat prüfen (Tags, Bereich tag:new/geregelt, Query) → Regel + Treffer bisher."""
    s = " ".join(str(zeile or "").split())
    m = _ZEILE.match(s)
    if not m:
        raise RegelFehler("Format: +tag -tag -- " + SCOPE + "<query>)")
    q = m.group(2).strip()
    if not (q.startswith(SCOPE) and q.endswith(")")):
        raise RegelFehler("Filter wirken nur auf neue Mails: Query muss mit „" + SCOPE + "“ beginnen und mit „)“ enden")
    ops = m.group(1).split()
    r = normalisiere(db, {"query": q[len(SCOPE):-1], "plus": [o[1:] for o in ops if o[0] == "+"],
                          "minus": [o[1:] for o in ops if o[0] == "-"]})
    r["zeile"] = filter_zeile(r["plus"], r["minus"], r["query"])
    return r


def _filter_schreiben(text: str) -> None:
    FILTER.parent.mkdir(parents=True, exist_ok=True)
    modus = FILTER.stat().st_mode & 0o777 if FILTER.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=FILTER.parent, prefix="." + FILTER.name)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        f.write(text)
    os.chmod(tmp, modus)
    os.replace(tmp, FILTER)


def filter_hinzufuegen(name: str, zeile: str) -> Dict[str, Any]:
    alt = FILTER.read_text(encoding="utf8") if FILTER.exists() else FILTER_KOPF
    if any(r["zeile"] == zeile for r in regeln()):
        raise RegelFehler("Filter gibt es schon")
    name = re.sub(r"\s+", " ", str(name or "")).strip()[:60]
    _filter_schreiben(alt.rstrip("\n") + "\n\n" + (f"# {name}\n" if name else "") + zeile + "\n")
    if not (ORDNER / "regeln.batch").exists():   # setzt +geregelt; ohne sie griffe ein Filter bei jedem Lauf erneut
        _schreib("regeln.batch", batch_text())
    return next(r for r in regeln() if r["zeile"] == zeile)


def filter_entfernen(rid_oder_zeile: str) -> bool:
    """Zeile (per id oder genauem Text) samt Namenskommentar darüber entfernen."""
    if not FILTER.exists():
        return False
    z = FILTER.read_text(encoding="utf8").split("\n")
    ziel = " ".join(str(rid_oder_zeile).split())
    for i, zeile in enumerate(z):
        s = zeile.strip()
        if s and not s.startswith("#") and (s == ziel or _filter_id(s) == ziel):
            von = i - 1 if i > 0 and z[i - 1].strip().startswith("#") and (i < 2 or z[i - 2].strip() == "") else i
            del z[von:i + 1]
            if von > 0 and von < len(z) and not z[von - 1].strip() and not z[von].strip():
                del z[von]
            _filter_schreiben("\n".join(z))
            return True
    return False


def _migriere() -> None:
    """Einmalig: alte regeln.json (Mail-App) in die Filterdatei übernehmen."""
    alt = ORDNER / "regeln.json"
    if not alt.exists():
        return
    try:
        liste = json.loads(alt.read_text(encoding="utf8"))
    except ValueError:
        return
    text = FILTER.read_text(encoding="utf8") if FILTER.exists() else FILTER_KOPF
    for r in liste:
        if r.get("aktiv", True):
            text = text.rstrip("\n") + f"\n\n# {r['name']}\n" + filter_zeile(r["plus"], r["minus"], r["query"]) + "\n"
    _filter_schreiben(text)
    alt.rename(alt.with_name("regeln.json.migriert"))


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


def tag_liste(db: notmuch2.Database) -> List[Dict[str, Any]]:
    """Vorhandene Tags für die Vorschläge im Regel-Vorschlag (immer frisch, damit nichts doppelt entsteht):
    in Mails benutzte, die der Kategorien und die der Filter; mit Anzahl und Kategoriename."""
    namen = {k["tag"]: k["name"] for k in kategorien()}
    alle = set(db.tags) | set(namen) | {t for r in regeln() for t in r["plus"] + r["minus"]}
    aus = [{"tag": t, "n": db.count_messages('tag:"' + t.replace('"', '""') + '"', exclude_tags=[]),
            "name": namen.get(t, "")} for t in alle - GESCHUETZT - {"inbox", "unread"}]
    return sorted(aus, key=lambda x: (-x["n"], x["tag"]))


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


_KLAMMER_BETREFF = re.compile(r'subject:\s*\(?\s*"?\s*\[', re.I)


def pruefe_spamregel(plus: List[str], minus: List[str], query: str) -> None:
    """Leitplanken gegen zwei Fehler, die still das Falsche tun (Plan „[SPAM]-Mails aus dem Posteingang“)."""
    if "spam" in plus and "inbox" not in minus:
        raise RegelFehler("Spam bleibt ohne -inbox im Posteingang: +spam -inbox")
    if _KLAMMER_BETREFF.search(query):
        raise RegelFehler('notmuch ignoriert eckige Klammern (trifft jedes Wort im Betreff). '
                          'Betreff-Anfang exakt als Muster: subject:"/^\\[SPAM\\]/"')


def normalisiere(db: notmuch2.Database, roh: Dict[str, Any]) -> Dict[str, Any]:
    plus, minus = pruefe_tags(roh.get("plus", [])), pruefe_tags(roh.get("minus", []))
    if "unread" in plus or "inbox" in plus:
        raise RegelFehler("Regeln dürfen nichts in den Posteingang holen oder ungelesen machen")
    if not plus and not minus:
        raise RegelFehler("Regel ändert nichts")
    if set(plus) & set(minus):
        raise RegelFehler("Tag zugleich hinzufügen und entfernen")
    query = (roh.get("query") or "").strip()
    pruefe_spamregel(plus, minus, query)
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


def batch_text(_liste: Any = None) -> str:
    import spamordner
    zeilen = ["# erzeugt von mail_web/casa/regeln.py – nicht von Hand ändern",
              # Anbieter-Spam (Junk / Gmail-Spam) gar nicht erst in den Posteingang (Joe 2026-11-28)
              f"+spam -inbox -- tag:new and {spamordner.anbieter_spam_query()}"]
    # Joes Regeln stehen in der Filterdatei (FILTER), die der Hook vorher ausführt
    # Gelernte Absender: nur Kategorie, nur wenn noch keine gesetzt ist (Joes Regeln zuerst)
    kats = {k["tag"] for k in kategorien()}
    ohne = " or ".join(f"tag:{k}" for k in sorted(kats))
    for adr, kat in gelernt().items():
        if ADRESSE_RE.fullmatch(adr) and kat in kats:
            zeilen.append(f'+{kat} -- tag:new and not tag:{MARKER} and not ({ohne}) and from:"{adr}"')
    zeilen.append(f"+{MARKER} -- tag:new and not tag:{MARKER}")
    return "\n".join(zeilen) + "\n"


def speichere(regel: Dict[str, Any]) -> Dict[str, Any]:
    """Regel aus der Oberfläche → Zeile in der Filterdatei."""
    return filter_hinzufuegen(regel["name"], filter_zeile(regel["plus"], regel["minus"], regel["query"]))


def loesche(rid: str) -> bool:
    return filter_entfernen(rid)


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


def kategorie_stand(thread_ids: List[str], kat_tags: Iterable[str]) -> Dict[str, List[str]]:
    """{message_id: [Kategorie-Tags jetzt]} – Schnappschuss fürs Rückgängig beim Sortieren."""
    db = schreib_db()
    try:
        return {m.messageid: sorted(set(kat_tags) & set(m.tags))
                for t in thread_ids for m in db.messages(f"thread:{t}", exclude_tags=[])}
    finally:
        db.close()


def kategorie_zurueck(vorher: Dict[str, List[str]], kat_tags: Iterable[str]) -> int:
    """Stellt die Kategorien laut Schnappschuss wieder her (andere Tags bleiben)."""
    db = schreib_db()
    try:
        with db.atomic():
            for mid, alt in vorher.items():
                msg = db.find(mid)
                with msg.frozen():
                    for t in set(kat_tags) - set(alt):
                        msg.tags.discard(t)
                    for t in alt:
                        msg.tags.add(t)
    finally:
        db.close()
    return len(vorher)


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
