"""casa: Zähler für die Mail-Kachel auf der Startseite (casapicante).

Schreibt {"n": <ungelesene in „Wichtig“>, "text": "N neu", "stand": <unix>} in die Datei, deren Pfad
in CASA_CONFIG_DIR/kachel-ziel steht (live: /mnt/raid1/landing_page/api/mail.json). Fehlt die
Datei, passiert nichts (Tests). Nur die Zahl verlässt die Mail-App, keine Absender oder Betreffs.
Aufgerufen nach jeder Aktion in der App und alle 5 min aus benachrichtigen.py.
"""
import json
import os
import time
from pathlib import Path
from typing import Optional

import notmuch2

import regeln


def ziel() -> Optional[Path]:
    f = regeln.ORDNER / "kachel-ziel"
    try:
        p = Path(f.read_text().strip())
    except OSError:
        return None
    return p if p.suffix == ".json" and p.parent.is_dir() else None


def schreiben(db: Optional["notmuch2.Database"] = None) -> Optional[int]:
    p = ziel()
    if not p:
        return None
    eigene = db is None
    db = db or notmuch2.Database()
    try:
        n = db.count_messages(f"({regeln.wichtig_query()}) and tag:unread")
    finally:
        if eigene:
            db.close()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"n": n, "text": f"{n} neu" if n else "", "stand": int(time.time())}))
    os.chmod(tmp, 0o644)
    os.replace(tmp, p)
    return n
