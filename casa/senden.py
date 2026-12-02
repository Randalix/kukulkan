"""casa: Mail senden über msmtp (eigener Endpunkt statt Upstream-/api/send).

Warum nicht Upstream: kukulkans /api/send hängt ewig, wenn sendmail sofort abbricht
(feed_input → BrokenPipe, worker wartet auf die Queue), und hängt an der Backend-Härtung.
Hier: ein synchroner msmtp-Aufruf mit Timeout, klare Fehlermeldung (Joe 2026-12-02).

Konten: KONTEN unten, überschreibbar per CASA_KONTEN (JSON-Datei, gleiche Felder).
  email    Absenderadresse
  name     Anzeigename
  msmtp    Konto-Name in ~/.msmtprc
  ablage   Ordner (relativ zur notmuch-Datenbank) für die lokale Gesendet-Kopie.
           manitu: Sent → mbsync lädt die Kopie hoch.
           Gmail legt Gesendetes selbst ab → Kopie in casa-gesendet (nicht von mbsync
           synchronisiert); notmuch fasst sie über die Message-ID mit Gmails Kopie zusammen.
CASA_MSMTP: msmtp-Befehl (Tests: Fake, nie das echte msmtp).
"""
import email.message
import email.policy
import email.utils
import json
import os
import re
import socket
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import notmuch2

KONTEN: List[Dict[str, str]] = [
    {"email": "j.heintz.90@gmail.com", "name": "Johannes Heintz",
     "msmtp": "j.heintz.90@gmail", "ablage": "casa-gesendet"},
    {"email": "johannes@riotpixels.de", "name": "Johannes Heintz",
     "msmtp": "johannes@riotpixels.de", "ablage": "johannes@riotpixels.de/Sent"},
]
# Unter dem Proxy-Timeout (NPM/nginx 60 s) bleiben, sonst meldet der Browser einen Fehler,
# obwohl die Mail raus ist (Review 02.12.)
TIMEOUT = 40
DB_VERSUCHE = 6   # × 0,5 s auf die notmuch-Schreibsperre
ADRESSE = re.compile(r"^[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+$")
POLICY = email.policy.default


class SendeFehler(Exception):
    """Eingabe ungültig (400)."""


class VersandFehler(Exception):
    """msmtp hat nicht gesendet (502)."""


def konten() -> List[Dict[str, str]]:
    pfad = os.getenv("CASA_KONTEN")
    if pfad:
        return json.loads(Path(pfad).read_text(encoding="utf8"))
    return KONTEN


def _konto(adresse: str) -> Dict[str, str]:
    for k in konten():
        if k["email"].lower() == (adresse or "").strip().lower():
            return k
    raise SendeFehler(f"Unbekannter Absender: {adresse!r}")


def _empfaenger(feld: str, wert: str) -> List[str]:
    """„Name <a@b>, c@d“ → ['Name <a@b>', 'c@d'] (geprüft); leere Einträge fallen weg."""
    if any(z in (wert or "") for z in "\r\n"):
        raise SendeFehler(f"Zeilenumbruch in {feld}")
    aus = []
    for name, adr in email.utils.getaddresses([wert or ""]):
        if not name and not adr:
            continue
        if not ADRESSE.match(adr):
            raise SendeFehler(f"Ungültige Adresse in {feld}: {adr or name!r}")
        aus.append(email.utils.formataddr((name, adr)) if name else adr)
    return aus


def _db_schreiben(versuche: int = DB_VERSUCHE) -> notmuch2.Database:
    letzter = None
    for _ in range(versuche):
        try:
            return notmuch2.Database(mode=notmuch2.Database.MODE.READ_WRITE)
        except notmuch2.NotmuchError as e:
            letzter = e
            time.sleep(0.5)
    raise RuntimeError(f"Datenbank gesperrt: {letzter}")


def _bezug(ref: str) -> Optional[Dict[str, str]]:
    """Message-ID und References der beantworteten Mail (notmuch-ID ohne <>)."""
    if not ref:
        return None
    with notmuch2.Database() as db:
        try:
            msg = db.find(ref)
        except LookupError as e:
            raise SendeFehler("Die beantwortete Mail gibt es nicht mehr") from e
        try:
            refs = msg.header("References") or ""
        except LookupError:
            refs = ""
        return {"id": msg.messageid, "refs": refs}


def baue(daten: Dict[str, Any]) -> tuple:
    """Prüft die Eingabe und baut die Mail. Rückgabe: (msg, konto, empfänger, bezug)."""
    konto = _konto(daten.get("von", ""))
    an = _empfaenger("An", daten.get("an", ""))
    cc = _empfaenger("Cc", daten.get("cc", ""))
    if not an:
        raise SendeFehler("Kein Empfänger")
    betreff = (daten.get("betreff") or "").strip()
    if any(z in betreff for z in "\r\n"):
        raise SendeFehler("Zeilenumbruch im Betreff")
    text = daten.get("text") or ""
    if not text.strip():
        raise SendeFehler("Die Mail ist leer")
    bezug = _bezug(daten.get("ref") or "")
    try:
        return _bauen(konto, an, cc, betreff, text, bezug)
    except (ValueError, UnicodeError) as e:   # z. B. \x85/\u2028 im Betreff, kaputte Zeichen im Text
        raise SendeFehler(f"Ungültige Zeichen: {e}") from e


def _bauen(konto, an, cc, betreff, text, bezug) -> tuple:
    msg = email.message.EmailMessage(policy=POLICY)
    msg["From"] = email.utils.formataddr((konto["name"], konto["email"]))
    msg["To"] = ", ".join(an)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = betreff
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=konto["email"].split("@", 1)[1])
    if bezug:
        msg["In-Reply-To"] = f"<{bezug['id']}>"
        msg["References"] = f"{bezug['refs']} <{bezug['id']}>".strip()
    msg.set_content(text.replace("\r\n", "\n"))
    msg.as_bytes(policy=POLICY)   # Kodierfehler hier (→ 400), nicht erst beim Senden
    alle = [email.utils.parseaddr(x)[1] for x in an + cc]
    return msg, konto, alle, bezug


def _ablegen(msg: email.message.EmailMessage, konto: Dict[str, str], bezug) -> str:
    """Gesendet-Kopie als Maildir-Datei ablegen, mit `sent` indexieren, Original `replied`."""
    db = _db_schreiben()
    try:
        ordner = Path(str(db.path)) / konto["ablage"]
        for sub in ("cur", "new", "tmp"):
            (ordner / sub).mkdir(parents=True, exist_ok=True)
        name = f"{int(time.time())}.{os.getpid()}_{uuid.uuid4().hex[:12]}.{socket.gethostname()}:2,S"
        tmp, ziel = ordner / "tmp" / name, ordner / "cur" / name
        tmp.write_bytes(msg.as_bytes(policy=POLICY))
        tmp.rename(ziel)
        with db.atomic():
            neu, _ = db.add(str(ziel))
            neu.tags.add("sent")
            if bezug:
                try:
                    db.find(bezug["id"]).tags.add("replied")
                except LookupError:
                    pass
        return str(ziel)
    finally:
        db.close()


def senden(daten: Dict[str, Any]) -> Dict[str, Any]:
    msg, konto, empfaenger, bezug = baue(daten)
    befehl = os.getenv("CASA_MSMTP", "msmtp").split() + ["-a", konto["msmtp"], "--"] + empfaenger
    try:
        p = subprocess.run(befehl, input=msg.as_bytes(policy=POLICY), capture_output=True,
                           timeout=TIMEOUT, check=False)
    except subprocess.TimeoutExpired as e:
        raise VersandFehler(f"msmtp antwortete nicht in {TIMEOUT} s – Status unklar. "
                            "Erst im Ordner „Gesendet“ nachsehen, bevor du nochmal sendest.") from e
    except OSError as e:
        raise VersandFehler(f"msmtp nicht startbar: {e}") from e
    if p.returncode != 0:
        aus = (p.stderr or p.stdout or b"").decode("utf8", "replace").strip()[-500:]
        raise VersandFehler(f"Nicht gesendet: {aus or 'msmtp Fehler ' + str(p.returncode)}")
    mid = msg["Message-ID"].strip("<>")
    try:
        _ablegen(msg, konto, bezug)
    except Exception as e:  # pylint: disable=broad-except
        # Die Mail ist raus; nur die lokale Kopie fehlt → nicht als Fehler melden
        return {"ok": True, "id": mid, "warnung": f"Gesendet, aber Kopie nicht abgelegt: {e}"}
    return {"ok": True, "id": mid}
