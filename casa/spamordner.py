"""casa: Spam an den Anbieter melden – Dateien zwischen Posteingang und Spam-Ordner verschieben.

Läuft als notmuch-pre-new-Hook (in refresh_mail: nach `mbsync -a`, vor `notmuch new`).
  tag:spam      + Datei im Posteingang  → in den Spam-Ordner des Kontos
  tag:kein-spam + Datei im Spam-Ordner  → zurück in den Posteingang, danach -kein-spam
Beim Verschieben fällt `,U=<uid>` aus dem Dateinamen, damit mbsync die Datei beim nächsten
Lauf als neu hochlädt und im Quellordner löscht (Muster wie afew MailMover).
Nur Konten in KONTEN werden angefasst (rpxls1312 ist ein reines Hol-Konto).

Aufruf:  python -m spamordner [--trocken] [--max N]      (Arbeitsverzeichnis casa/)
"""
import argparse
import datetime
import os
import re
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

import notmuch2

# Konto-Ordner unter mail_root → (Posteingang, Spam-Ordner beim Anbieter)
KONTEN = {
    "johannes@riotpixels.de": ("INBOX", "Junk"),
    "j.heintz.90@gmail.com": ("INBOX", "[Google Mail]/Spam"),
}
ZURUECK = "kein-spam"            # Marker von der Aktion „Kein Spam“


def anbieter_spam_query() -> str:
    """Mails, die der Anbieter selbst in den Spam-Ordner gelegt hat (und nirgends sonst liegen)."""
    spam = " or ".join(f'folder:"{k}/{v[1]}"' for k, v in KONTEN.items())
    ein = " or ".join(f'folder:"{k}/{v[0]}"' for k, v in KONTEN.items())
    return f"({spam}) and not ({ein})"
UID_RE = re.compile(r",U=\d+")
LOG = Path(os.getenv("CASA_CONFIG_DIR", os.path.expanduser("~/.config/mail-web"))) / "spamordner.log"
MAX = 100                        # mehr Dateien pro Lauf → nichts tun, nur melden


def mail_root(db: notmuch2.Database) -> Path:
    try:
        return Path(db.config["database.mail_root"])
    except (KeyError, notmuch2.NotmuchError):
        return Path(str(db.path))


def ort(pfad: Path, root: Path) -> Optional[Tuple[str, str, str]]:
    """Datei → (konto, 'inbox'|'junk', 'cur'|'new') oder None (anderer Ordner/Konto)."""
    try:
        teile = Path(pfad).relative_to(root).parts
    except ValueError:
        return None
    if len(teile) < 4 or teile[-2] not in ("cur", "new") or teile[0] not in KONTEN:
        return None
    box = "/".join(teile[1:-2])
    inbox, junk = KONTEN[teile[0]]
    art = "inbox" if box == inbox else "junk" if box == junk else None
    return (teile[0], art, teile[-2]) if art else None


def in_junk(pfade: Iterable[Path], root: Path) -> bool:
    return any((o := ort(p, root)) and o[1] == "junk" for p in pfade)


def _query(tag: str, art: str) -> str:
    i = 0 if art == "inbox" else 1
    ordner = " or ".join(f'folder:"{k}/{v[i]}"' for k, v in KONTEN.items())
    return f"tag:{tag} and ({ordner})"


def plane(db: notmuch2.Database, root: Path) -> List[Tuple[str, Path, Optional[Path]]]:
    """→ [(aktion, quelle, ziel)], aktion ∈ verschieben | entfernen (Kopie liegt schon im Ziel)."""
    schritte = []
    for tag, von, nach in (("spam", "inbox", "junk"), (ZURUECK, "junk", "inbox")):
        for msg in db.messages(_query(tag, von), exclude_tags=[]):
            if tag == ZURUECK and "spam" in msg.tags:
                continue          # widersprüchlich (z. B. erneut als Spam markiert) → nichts tun
            dateien = [Path(p) for p in msg.filenames()]
            for p in dateien:
                o = ort(p, root)
                if not o or o[1] != von:
                    continue
                konto, _, sub = o
                schon_da = any((x := ort(q, root)) and x[0] == konto and x[1] == nach for q in dateien)
                if schon_da:
                    schritte.append(("entfernen", p, None))
                    continue
                box = KONTEN[konto][0 if nach == "inbox" else 1]
                ziel = root / konto / box / sub / UID_RE.sub("", p.name)
                schritte.append(("verschieben", p, ziel))
    return schritte


def _log(text: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf8") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {text}\n")


def _db_schreiben(retries: int = 20) -> notmuch2.Database:
    letzter = None
    for _ in range(retries):
        try:
            return notmuch2.Database(mode=notmuch2.Database.MODE.READ_WRITE)
        except notmuch2.NotmuchError as e:
            letzter = e
            time.sleep(0.5)
    raise RuntimeError(f"Datenbank gesperrt: {letzter}")


def lauf(trocken: bool = False, max_dateien: int = MAX, ausgabe=print) -> int:
    """Führt einen Durchgang aus. Rückgabe: Anzahl bewegter Dateien."""
    db = notmuch2.Database() if trocken else _db_schreiben()
    try:
        root = mail_root(db)
        schritte = plane(db, root)
        if len(schritte) > max_dateien:
            text = f"ABBRUCH: {len(schritte)} Dateien > Grenze {max_dateien}, nichts verschoben"
            ausgabe(text)
            if not trocken:
                _log(text)
            return 0
        n, fehler = 0, set()
        for aktion, q, z in schritte:
            zeile = f"{aktion}: {q.relative_to(root)}" + (f" → {z.relative_to(root)}" if z else "")
            if trocken:
                ausgabe("[trocken] " + zeile)
                continue
            try:
                if aktion == "verschieben":
                    if z.exists():
                        raise FileExistsError(z)
                    z.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(q, z)
                else:
                    os.unlink(q)
                n += 1
                _log(zeile)
            except OSError as e:     # Datei inzwischen weg o. ä.: nächster Lauf versucht es neu
                fehler.add(q)
                _log(f"FEHLER {zeile}: {e}")
                ausgabe(f"FEHLER {zeile}: {e}")
        if not trocken:
            # Marker ist erledigt: Datei verschoben oder lag schon im Posteingang
            for msg in db.messages(f"tag:{ZURUECK}", exclude_tags=[]):
                if not fehler & {Path(p) for p in msg.filenames()}:
                    msg.tags.discard(ZURUECK)
        if not schritte:
            ausgabe("nichts zu tun")
        return n
    finally:
        db.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--trocken", action="store_true", help="nur anzeigen, nichts ändern")
    ap.add_argument("--max", type=int, default=MAX)
    a = ap.parse_args(argv)
    try:
        lauf(a.trocken, a.max)
    except Exception as e:  # Hook darf `notmuch new` nie blockieren
        print(f"spamordner: {e}", file=sys.stderr)
        if not a.trocken:
            _log(f"FEHLER {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
