"""casa: Mailadressen aus dem Adressbuch (vCards von khard/vdirsyncer), nur lesend.

Ordner: CASA_ADRESSBUCH, sonst ~/.contacts/contacts. Mit gesetztem CASA_CONFIG_DIR (Tests)
dessen Unterordner „adressbuch“, damit Tests nie das echte Adressbuch lesen.
Nicht zu verwechseln mit kontakte.py (Vorschläge aus dem Postfach).
"""
import os
import re
from pathlib import Path
from typing import Set

import regeln

ORDNER = Path(os.getenv("CASA_ADRESSBUCH") or (regeln.ORDNER / "adressbuch" if os.getenv("CASA_CONFIG_DIR")
                                              else Path.home() / ".contacts/contacts"))
_EMAIL = re.compile(r"^(?:[\w-]+\.)?EMAIL(?:;[^:\r\n]*)?:(.+)$", re.M | re.I)


def adressen() -> Set[str]:
    """Alle Adressen, kleingeschrieben. Fehlender Ordner oder unlesbare Karte → übersprungen."""
    aus: Set[str] = set()
    for karte in ORDNER.glob("*.vcf"):
        try:
            text = karte.read_text(encoding="utf8", errors="replace")
        except OSError:
            continue
        text = re.sub(r"\r?\n[ \t]", "", text)    # gefaltete Zeilen zusammensetzen
        aus |= {a.strip().lower() for a in _EMAIL.findall(text) if "@" in a}
    return aus
