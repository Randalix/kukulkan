"""casa: Web Push – Schlüssel (VAPID), Abos der Geräte, Versand.

Dateien in CASA_CONFIG_DIR (~/.config/mail-web):
  vapid.pem   privater Schlüssel des Servers (0600, einmal erzeugt)
  push.json   Abos der Geräte [{endpoint, keys{p256dh, auth}, geraet, seit}]
Der Inhalt jeder Nachricht ist für das Gerät verschlüsselt (RFC 8291); der Push-Dienst des
Browsers (Google FCM, Apple, Mozilla) sieht nur Zeitpunkt und Größe.
"""
import base64
import fcntl
import json
import os
import time
from typing import Any, Dict, List

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

import regeln

SCHLUESSEL = regeln.ORDNER / "vapid.pem"
# VAPID verlangt eine Kontaktangabe; bewusst neutral, keine persönliche Adresse.
SUB = os.getenv("CASA_VAPID_SUB", "mailto:webpush@example.org")
MAX_ABOS = 20


def _vapid() -> Vapid:
    if not SCHLUESSEL.exists():
        regeln.ORDNER.mkdir(parents=True, exist_ok=True)
        with (regeln.ORDNER / "vapid.lock").open("w") as sperre:
            fcntl.flock(sperre, fcntl.LOCK_EX)     # mehrere Worker: nur einer erzeugt den Schlüssel
            if not SCHLUESSEL.exists():
                v = Vapid()
                v.generate_keys()
                tmp = SCHLUESSEL.with_suffix(".tmp")
                v.save_key(str(tmp))
                os.chmod(tmp, 0o600)
                os.replace(tmp, SCHLUESSEL)
    return Vapid.from_file(str(SCHLUESSEL))


def oeffentlich() -> str:
    """Öffentlicher Schlüssel für pushManager.subscribe (applicationServerKey, base64url)."""
    roh = _vapid().public_key.public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(roh).rstrip(b"=").decode()


def abos() -> List[Dict[str, Any]]:
    return [a for a in regeln._lies("push.json", []) if isinstance(a, dict) and a.get("endpoint")]


def _speichern(liste: List[Dict[str, Any]]) -> None:
    regeln._schreib("push.json", liste[-MAX_ABOS:])


def anmelden(abo: Dict[str, Any], geraet: str = "") -> int:
    ep, keys = abo.get("endpoint", ""), abo.get("keys") or {}
    if not (isinstance(ep, str) and ep.startswith("https://") and keys.get("p256dh") and keys.get("auth")):
        raise regeln.RegelFehler("ungültiges Push-Abo")
    liste = [a for a in abos() if a["endpoint"] != ep]
    liste.append({"endpoint": ep, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]},
                  "geraet": (geraet or "")[:120], "seit": int(time.time())})
    _speichern(liste)
    return len(liste)


def abmelden(endpoint: str) -> int:
    liste = [a for a in abos() if a["endpoint"] != endpoint]
    _speichern(liste)
    return len(liste)


def senden(nachricht: Dict[str, Any], ttl: int = 6 * 3600) -> Dict[str, int]:
    """An alle Geräte; abgelaufene Abos (404/410) fliegen raus. → {ok, weg, fehler}."""
    v = _vapid()
    daten = json.dumps(nachricht, ensure_ascii=False)
    erg, bleiben = {"ok": 0, "weg": 0, "fehler": 0}, []
    for a in abos():
        try:
            webpush(subscription_info={"endpoint": a["endpoint"], "keys": a["keys"]}, data=daten,
                    vapid_private_key=v, vapid_claims={"sub": SUB}, ttl=ttl, timeout=15)
            erg["ok"] += 1
            bleiben.append(a)
        except WebPushException as e:
            code = getattr(e.response, "status_code", 0)
            if code in (404, 410):
                erg["weg"] += 1
            else:
                erg["fehler"] += 1
                bleiben.append(a)
        except Exception:   # Netz weg o. ä.: Abo behalten, nächster Lauf
            erg["fehler"] += 1
            bleiben.append(a)
    if erg["weg"]:
        _speichern(bleiben)
    return erg
