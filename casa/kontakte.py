"""casa: Kontakt-Vorschläge beim Verfassen (An/Cc).

Quelle ist das eigene Postfach, kein Adressbuch:
  - Empfänger gesendeter Mails (tag:sent): zählen stark – an die schreibt Johannes wirklich.
  - Absender der letzten 2 Jahre (ohne Spam): zählen schwach; no-reply & Co. nur, wenn
    Johannes ihnen selbst geschrieben hat.
Empfänger stehen nicht im notmuch-Index (kalt ~25 s Datei-Lesen), darum Liste in
CASA_CONFIG_DIR/kontakte.json, im Hintergrund aufgebaut und alle ALTER s erneuert.
Die Suche filtert nur im Speicher.
"""
import fcntl
import json
import re
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

import regeln

DATEI = "kontakte.json"
ALTER = 6 * 3600
EMPFANGEN_Q = "not tag:spam and not tag:sent and date:2y.."
AUTOMAT = re.compile(r"(^|[._+-])(no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|bounces?|notifications?|newsletter|info|news|service|support|kundenservice)([._+-]|@)", re.I)

_cache: Dict[str, Any] = {"mtime": None, "liste": []}
_baut = threading.Lock()


def _adressen(output: str, query: str) -> List[Dict[str, Any]]:
    r = subprocess.run(["notmuch", "address", "--format=json", f"--output={output}", "--output=count",
                        "--deduplicate=address", query], capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or f"notmuch address rc={r.returncode}")
    return json.loads(r.stdout or "[]")


def _eigene() -> set:
    eig = set()
    for k in ("user.primary_email", "user.other_email"):
        r = subprocess.run(["notmuch", "config", "get", k], capture_output=True, text=True)
        eig |= {x.strip().lower() for x in r.stdout.replace(";", "\n").splitlines() if x.strip()}
    return eig


def aufbauen() -> int:
    """Liste neu schreiben → Anzahl Kontakte."""
    eigene = _eigene()
    je: Dict[str, Dict[str, Any]] = {}
    for output, query, feld in (("recipients", "tag:sent", "gesendet"), ("sender", EMPFANGEN_Q, "empfangen")):
        for a in _adressen(output, query):
            adr = (a.get("address") or "").strip().lower()
            if "@" not in adr or adr in eigene:
                continue
            k = je.setdefault(adr, {"name": "", "adresse": adr, "gesendet": 0, "empfangen": 0})
            k[feld] += int(a.get("count") or 0)
            name = (a.get("name") or "").strip().strip('"\'')
            if name and name.lower() != adr and (not k["name"] or feld == "gesendet"):
                k["name"] = name
    liste = [k for k in je.values() if k["gesendet"] or not AUTOMAT.search(k["adresse"])]
    regeln._schreib(DATEI, {"stand": int(time.time()), "liste": liste})
    return len(liste)


def _bau_im_hintergrund() -> None:
    if not _baut.acquire(blocking=False):
        return

    def lauf():
        try:
            regeln.ORDNER.mkdir(parents=True, exist_ok=True)
            with (regeln.ORDNER / "kontakte.lock").open("w") as sperre:
                try:
                    fcntl.flock(sperre, fcntl.LOCK_EX | fcntl.LOCK_NB)   # anderer Worker baut schon
                except BlockingIOError:
                    return
                aufbauen()
        except Exception as e:   # Vorschläge sind Komfort: Fehler nur loggen
            print(f"kontakte: {e}", flush=True)
        finally:
            _baut.release()
    threading.Thread(target=lauf, daemon=True).start()


def liste() -> List[Dict[str, Any]]:
    pfad = regeln.ORDNER / DATEI
    try:
        mtime = pfad.stat().st_mtime
    except FileNotFoundError:
        mtime = None
    if mtime is None or time.time() - mtime > ALTER:
        _bau_im_hintergrund()
    if mtime is not None and mtime != _cache["mtime"]:
        _cache.update(mtime=mtime, liste=regeln._lies(DATEI, {}).get("liste", []))
    return _cache["liste"] if mtime is not None else []


def _passt(k: Dict[str, Any], woerter: List[str]) -> bool:
    text = f"{k['name']} {k['adresse']}".casefold()
    return all(re.search(r"(^|[^\w])" + re.escape(w), text) for w in woerter)


def vorschlaege(q: str, n: int = 8, alle: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, str]]:
    woerter = [w for w in re.split(r"[\s,;<>\"]+", (q or "").casefold()) if w][:4]
    if not woerter or len(woerter[0]) < 1:
        return []
    treffer = [k for k in (liste() if alle is None else alle) if _passt(k, woerter)]
    treffer.sort(key=lambda k: (-(k["gesendet"] * 10 + min(k["empfangen"], 50)), k["adresse"]))
    aus = []
    for k in treffer[:n]:
        name = k["name"]
        voll = f'"{name}" <{k["adresse"]}>' if name and re.search(r'[,;"<>@()]', name) else (f"{name} <{k['adresse']}>" if name else k["adresse"])
        aus.append({"name": name, "adresse": k["adresse"], "voll": voll})
    return aus
