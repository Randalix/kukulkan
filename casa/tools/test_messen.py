#!/usr/bin/python3
"""Test messen_zustellung.eigene_uids: nur exakt gesendete Testmails dürfen zum Verschieben vorgesehen werden."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import messen_zustellung as m

fehler = []
def ok(b, was):
    print(("  ok   " if b else "  FAIL ") + was)
    if not b: fehler.append(was)

a, b = "latenztest-" + "a" * 32 + "@riotpixels.de", "latenztest-" + "b" * 32 + "@riotpixels.de"
fremd = "latenztest-" + "c" * 32 + "@riotpixels.de"
kopf = (f"* 1 FETCH (UID 11 BODY[HEADER.FIELDS (MESSAGE-ID)] {{50}}\nMessage-ID: <{a}>\n\n)\n"
        f"* 2 FETCH (UID 111 BODY[HEADER.FIELDS (MESSAGE-ID)] {{50}}\nMessage-ID: <{fremd}>\n\n)\n"
        f"* 3 FETCH (UID 12 BODY[HEADER.FIELDS (MESSAGE-ID)] {{50}}\nMessage-ID: <andere@example.com>\n\n)\n"
        f"* 4 FETCH (UID 13 BODY[HEADER.FIELDS (MESSAGE-ID)] {{50}}\nMessage-ID: <{b}>\n\n)\n")
ok(m.eigene_uids(["11", "111", "12", "13"], kopf, {a, b}) == ["11", "13"], "nur gesendete IDs (UID 11 ≠ 111, fremde Message-ID bleibt)")
ok(m.eigene_uids(["14"], kopf, {a, b}) == [], "UID ohne Block wird nicht verschoben")
ok(m.eigene_uids(["11"], kopf, set()) == [], "ohne gesendete IDs wird nichts verschoben")
ok(m.eigene_uids(["11"], kopf.replace(a, a.upper()), {a}) == [], "abweichende Schreibweise der ID → nicht verschieben")
print("\nalles grün" if not fehler else f"\nFEHLER: {len(fehler)}")
sys.exit(1 if fehler else 0)
