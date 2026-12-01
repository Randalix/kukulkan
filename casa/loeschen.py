"""casa: alte Newsletter und Benachrichtigungen finden und bei Gmail in den Papierkorb verschieben.

Ausgewählt wird nur, was in der Absenderliste (loeschregeln.json) steht und älter als die
Frist der Gruppe ist. Die Datenbank wird nur lesend geöffnet. Ohne Schalter: nur Probelauf.

Aufruf (Arbeitsverzeichnis casa/):
  python -m loeschen [--regeln DATEI] [--beispiele N]   Bericht über alle Kandidaten
  python -m loeschen --pruefen N      bis zu N auf dem Server prüfen, nichts ändern
  python -m loeschen --portion N      bis zu N verschieben (Altbestand, älteste zuerst)
  python -m loeschen --taeglich N     alle fälligen verschieben; mehr als N → nichts tun
"""
import argparse
import collections
import email.utils
import json
import os
import re
import sys
import time
from pathlib import Path

import notmuch2

CONFIG = Path(os.getenv("CASA_CONFIG_DIR", os.path.expanduser("~/.config/mail-web")))
KONTEN = ("johannes@riotpixels.de", "j.heintz.90@gmail.com")   # rpxls1312: reines Belege-Postfach
EIGENE = ("johannes@riotpixels.de", "j.heintz.90@gmail.com", "j.heintz.90@googlemail.com")
SCHUTZ_TAGS = {"flagged": "markiert", "replied": "beantwortet", "work": "Arbeit",
               "invoice": "Rechnung", "privat": "Privat", "attachment": "Anhang"}
# Teilwörter, damit auch „Rechnungsnummer“ oder „Bestellbestätigung“ greifen. Lieber zu viel behalten.
BELEG = re.compile(
    r"rechnung|beleg|quittung|bestell|zahlung|bezahl|kauf|buchung|gebucht|ticket|versand|"
    r"sendung|lieferung|geliefert|paket|vertrag|kündigung|gutschrift|erstattung|abbuchung|"
    r"lastschrift|spende|garantie|invoice|receipt|order|payment|paid|purchase|booking|"
    r"refund|shipp|deliver|subscription|abonnement|€|\$\s?\d|\bEUR\b", re.IGNORECASE)

# Für reine Newsletter-Adressen ("belegfilter": "eng"): Werbung ist voll von „€“, „Versand“ und
# „Bestellung“, darum schützt hier nur eine eindeutige Beleg-Formulierung.
BELEG_ENG = re.compile(
    # nicht \b: „Rechnung_4711“ soll zählen; „Rechnungshof“ muss nicht
    r"rechnung(en)?(?![a-zäöüß])|rechnungs-?(nr|nummer|detail|betrag|kopie|datum|übersicht)|"
    r"quittung|zahlungsbestätigung|zahlungseingang|zahlung(en)? (erhalten|eingegangen)|"
    r"bestellbestätigung|versandbestätigung|buchungsbestätigung|spendenbescheinigung|"
    r"spendenquittung|auftragsbestätigung|(deine|ihre) (bestellung(en)?|buchung(en)?|zahlung(en)?)\b|"
    r"bestell(-?nr|nummer)|bestellung\s*(#|nr\b|\d)|"
    r"bestellung\b.{0,20}(bestätigt|versandt|versendet|eingegangen|erhalten)|"
    r"\b(deine?|ihre?) tickets?\b|\binvoices?\b|\breceipts?\b|\b(your|order) (order|confirmation)\b|"
    r"\border\s*#|\border\b.{0,30}\b(shipped|confirmed|received)\b|your purchase\b|"
    r"\bpayment (received|confirmation)\b|subscription\b.{0,20}\brenew",
    re.IGNORECASE)
FILTER = {"streng": BELEG, "eng": BELEG_ENG}


def lade_regeln(pfad: Path) -> list:
    gruppen = json.loads(Path(pfad).read_text(encoding="utf8"))["gruppen"]
    if len({g["name"] for g in gruppen}) != len(gruppen):
        raise ValueError("Gruppenname doppelt")     # der Servercheck findet den Filter über den Namen
    for g in gruppen:
        # Eine zu kurze Frist oder ein leerer Absender träfe viel zu viel → lieber abbrechen.
        if int(g["tage"]) < 7:
            raise ValueError(f"{g['name']}: Frist unter 7 Tagen")
        if g.get("belegfilter", "streng") not in FILTER:
            raise ValueError(f"{g['name']}: unbekannter Belegfilter")
        for a in g["absender"]:
            if not re.fullmatch(r"([^\s\"@]+@)?[^\s\"@]+\.[a-z]{2,}", a, re.IGNORECASE):
                raise ValueError(f"{g['name']}: ungültiger Absender {a!r}")
    return gruppen


def passt(von: str, regel: str) -> bool:
    """Genaue Adresse (bzw. Domain). notmuchs `from:` vergleicht nur Wortfolgen:
    `news@x.com` träfe auch `jobs-news@x.com` oder eine Adresse im Anzeigenamen."""
    adresse, regel = email.utils.parseaddr(von)[1].lower(), regel.lower()
    if "@" in regel:
        return adresse == regel
    return adresse.endswith("@" + regel) or adresse.endswith("." + regel)


def finde(db: notmuch2.Database, gruppen: list, jetzt: float = None):
    """→ (treffer, geschuetzt); Einträge: dict(gruppe, absender, id, betreff, datum[, grund])."""
    jetzt = jetzt or time.time()
    konten = " or ".join(f'path:"{k}/**"' for k in KONTEN)
    nur_andere = 'path:"rpxls1312@gmail.com/**"'
    eigene = " or ".join(f'from:"{a}"' for a in EIGENE)
    eigene_threads = {t.threadid for t in db.threads(eigene, exclude_tags=[])}
    treffer, geschuetzt, gesehen = [], [], set()
    for g in gruppen:
        grenze = int(jetzt - int(g["tage"]) * 86400)
        for absender in g["absender"]:
            q = f'from:"{absender}" and date:..@{grenze} and ({konten}) and not {nur_andere}'
            for m in db.messages(q, exclude_tags=[]):
                if m.messageid in gesehen:
                    continue
                try:
                    von = m.header("from")
                except LookupError:
                    continue
                if not passt(von, absender):
                    continue
                gesehen.add(m.messageid)
                try:
                    betreff = m.header("subject")
                except LookupError:
                    betreff = ""
                e = dict(gruppe=g["name"], absender=absender, id=m.messageid,
                         betreff=betreff, datum=m.date)
                tags = set(m.tags)
                eng = g.get("belegfilter") == "eng"
                # `invoice` liegt auf vielen alten Newslettern falsch; dort entscheidet der Betreff.
                grund = next((n for t, n in SCHUTZ_TAGS.items()
                              if t in tags and not (eng and t == "invoice")), None)
                if not grund and m.threadid in eigene_threads:
                    grund = "eigener Thread"
                if not grund and FILTER[g.get("belegfilter", "streng")].search(betreff):
                    grund = "Beleg-Wort"
                if grund:
                    geschuetzt.append(dict(e, grund=grund))
                else:
                    treffer.append(e)
    return treffer, geschuetzt


def bericht(treffer: list, geschuetzt: list, beispiele: int = 3) -> str:
    z = [f"Probelauf – nichts geändert. Würde weg: {len(treffer)}, geschützt: {len(geschuetzt)}", ""]
    je = collections.defaultdict(list)
    for e in treffer:
        je[(e["gruppe"], e["absender"])].append(e)
    behalten = collections.defaultdict(list)
    for e in geschuetzt:
        behalten[(e["gruppe"], e["absender"])].append(e)
    for k in sorted(set(je) | set(behalten), key=lambda k: (k[0], -len(je.get(k, [])))):
        weg, bleibt = je.get(k, []), behalten.get(k, [])
        z.append(f"## {k[0]} · {k[1]}: weg {len(weg)}, bleibt {len(bleibt)}")
        for e in sorted(weg, key=lambda e: -e["datum"])[:beispiele]:
            z.append(f"  weg     {time.strftime('%Y-%m-%d', time.localtime(e['datum']))}  {e['betreff']}")
        for e in sorted(bleibt, key=lambda e: -e["datum"])[:beispiele]:
            z.append(f"  bleibt  [{e['grund']}]  {e['betreff']}")
    z += ["", "Schutzgründe: " + ", ".join(
        f"{g} {n}" for g, n in collections.Counter(e["grund"] for e in geschuetzt).most_common())]
    return "\n".join(z)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--regeln", default=str(CONFIG / "loeschregeln.json"))
    ap.add_argument("--beispiele", type=int, default=3)
    art = ap.add_mutually_exclusive_group()
    for name in ("pruefen", "portion", "taeglich"):
        art.add_argument(f"--{name}", type=int, metavar="N")
    a = ap.parse_args(argv)
    gruppen = lade_regeln(Path(a.regeln))
    for name in ("pruefen", "portion", "taeglich"):
        if getattr(a, name) is not None:
            import loeschen_server       # erst hier: importiert selbst dieses Modul
            try:
                return loeschen_server.lauf(gruppen, name, getattr(a, name))
            except loeschen_server.Abbruch as e:
                print(f"ABBRUCH: {e}", file=sys.stderr)
                return 2
    db = notmuch2.Database()          # nur lesend
    try:
        print(bericht(*finde(db, gruppen), beispiele=a.beispiele))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.modules.setdefault("loeschen", sys.modules[__name__])   # `-m loeschen`: nicht doppelt laden
    sys.exit(main())
