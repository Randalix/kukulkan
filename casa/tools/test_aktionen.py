#!/mnt/raid1/mail_web/.venv/bin/python
"""Test für casa/aktionen.py: eigene Taskwarrior-Datenbank, Fake-Kalender, Test-Wiki (nie echte Daten).

Geprüft: pruefen() normalisiert und lehnt ab (Typ, UUID, Datum, Pfade außerhalb/Punkt-Ordner/CLAUDE.md,
fehlende Notiz); anwenden() legt Aufgaben an, ändert, annotiert, erledigt; Termin geht mit richtigem
Format an die Kalender-API; Notiz wird angehängt, Rest der Datei byte-gleich; Kontext findet die
passende Aufgabe und Notiz; Flask-Routen /casa/api/aktionen/{pruefen,anwenden} inkl. CSRF-Header.
Aufruf: casa/tools/test_aktionen.py      (Ende: „alles grün“)
"""
import datetime as dt, json, os, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="casa-aktionen."))
(tmp / "task").mkdir()
(tmp / "taskrc").write_text(f"data.location={tmp / 'task'}\nnews.version=3.4.2\n")
wiki = tmp / "wiki"
(wiki / "Pflanzen").mkdir(parents=True); (wiki / "Daily Notes").mkdir(); (wiki / ".livesync-trash").mkdir()
(wiki / "Pflanzen" / "Pflanzenlampe Wohnzimmer.md").write_text("# Pflanzenlampe\n\nAlt.\n")
(wiki / "Pflanzen" / "CLAUDE.md").write_text("regeln\n")
(wiki / ".livesync-trash" / "x.md").write_text("weg\n")
heute = dt.date.today().isoformat()
(wiki / "Daily Notes" / f"{heute}.md").write_text("# Heute")      # ohne Zeilenende

kal = []
class FakeKal(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        kal.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        b = json.dumps({"ok": True, "uid": "u1"}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
ks = ThreadingHTTPServer(("127.0.0.1", 0), FakeKal); threading.Thread(target=ks.serve_forever, daemon=True).start()

os.environ.update(CASA_TASKRC=str(tmp / "taskrc"), CASA_TASK_SYNC="0", CASA_WIKI=str(wiki),
                  CASA_KALENDER_API=f"http://127.0.0.1:{ks.server_address[1]}/", CASA_CONFIG_DIR=str(tmp / "casa"),
                  TASKRC=str(tmp / "taskrc"), TASKDATA=str(tmp / "task"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aktionen as A

fehler = 0
def ok(b, was):
    global fehler
    print(("  ok   " if b else "  FEHL ") + was)
    fehler += 0 if b else 1

def wirft(a, teil=""):
    try:
        A.pruefen(a); return False
    except A.AktionFehler as e:
        return teil in str(e)

print("pruefen")
n = A.pruefen({"typ": "aufgabe_neu", "text": "  Glühbirne  versetzen ", "projekt": "haus", "tags": "+wohnzimmer, licht",
               "prio": "h", "dauer": "30", "faellig": "2026-12-01T00:00", "boese": "x"})
ok(n == {"typ": "aufgabe_neu", "text": "Glühbirne versetzen", "projekt": "haus", "tags": ["wohnzimmer", "licht"],
         "prio": "H", "dauer": 30, "faellig": "2026-12-01"}, f"aufgabe_neu normalisiert ({n})")
ok(wirft({"typ": "rm"}, "unbekannt") and wirft({"typ": "aufgabe_neu", "text": ""}) and wirft({"typ": "aufgabe_neu", "text": "x", "tags": ["a;b"]}),
   "unbekannter Typ, leerer Text, kaputter Tag abgelehnt")
ok(wirft({"typ": "aufgabe_erledigt", "uuid": "1; rm"}, "uuid") and wirft({"typ": "aufgabe_aendern", "uuid": "abcdef12"}, "nichts"),
   "UUID-Schema, Ändern ohne Feld abgelehnt")
ok(wirft({"typ": "termin_neu", "titel": "x", "datum": "morgen"}, "datum") and wirft({"typ": "termin_neu", "titel": "x", "datum": heute, "start": "10:00", "ende": "09:00"}, "ende"),
   "Termin: Datum und Ende geprüft")
ok(A.pruefen({"typ": "termin_neu", "titel": "Zahnarzt", "datum": heute})["ganztags"], "Termin ohne Start = ganztags")
for d in ["../x", "/etc/passwd", ".livesync-trash/x", "Pflanzen/CLAUDE.md", "Pflanzen/gibtsnicht", "Pflanzen/../../x"]:
    ok(wirft({"typ": "notiz", "datei": d, "text": "x"}, "datei"), f"Notizpfad abgelehnt: {d}")
ok(A.pruefen({"typ": "notiz", "datei": "[[Pflanzen/Pflanzenlampe Wohnzimmer]]", "text": "a"})["datei"] == "Pflanzen/Pflanzenlampe Wohnzimmer.md",
   "Notiz als Wikilink ohne .md")
gut, f = A.alle_pruefen([{"typ": "aufgabe_neu", "text": "a"}, {"typ": "x"}, "kaputt"] + [{"typ": "aufgabe_neu", "text": "b"}] * 10)
ok(len(gut) == 6 and len(f) == 2, f"alle_pruefen: höchstens {A.MAX_AKTIONEN}, Fehler gesammelt ({len(gut)}, {f})")

print("anwenden: Taskwarrior")
r = A.anwenden({"typ": "aufgabe_neu", "text": "Glühbirne der Pflanzenlampe versetzen", "projekt": "haus", "tags": ["wohnzimmer"], "dauer": 30, "prio": "M"})
t = A.export(["status:pending"])
ok(r.startswith("Aufgabe angelegt") and len(t) == 1 and t[0]["description"] == "Glühbirne der Pflanzenlampe versetzen"
   and t[0]["project"] == "haus" and t[0]["tags"] == ["wohnzimmer"] and t[0]["priority"] == "M" and t[0].get("dauer") == "PT30M",
   f"Aufgabe angelegt ({r}, {t[0] if t else None})")
A.anwenden({"typ": "aufgabe_neu", "text": "project:boese +x -- rc.data.location=/tmp"})
ok(any(x["description"] == "project:boese +x -- rc.data.location=/tmp" and not x.get("project") for x in A.export(["status:pending"])),
   "Text mit task-Syntax bleibt Text")
kurz = t[0]["uuid"][:8]
ok("Glühbirne" in A.beschreiben(A.pruefen({"typ": "aufgabe_erledigt", "uuid": kurz})), "Karte nennt den Aufgabentext")
A.anwenden({"typ": "aufgabe_aendern", "uuid": kurz, "faellig": "2026-12-03", "tags_plus": ["licht"], "tags_minus": ["wohnzimmer"], "notiz": "Leiter holen"})
t = A.export([kurz])[0]
ok(t["due"].startswith("20261202") or t["due"].startswith("20261203"), f"fällig gesetzt ({t.get('due')})")
ok(t["tags"] == ["licht"] and t["annotations"][0]["description"] == "Leiter holen", f"Tags getauscht, Anmerkung ({t.get('tags')})")
try:
    A.anwenden({"typ": "aufgabe_erledigt", "uuid": "deadbeef"}); ok(False, "unbekannte UUID abgelehnt")
except A.AktionFehler as e:
    ok("nicht gefunden" in str(e), "unbekannte UUID abgelehnt")
ok(A.anwenden({"typ": "aufgabe_erledigt", "uuid": kurz}) == "Aufgabe erledigt" and A.export([kurz])[0]["status"] == "completed", "erledigt")
try:
    A.anwenden({"typ": "aufgabe_erledigt", "uuid": kurz}); ok(False, "zweites Erledigen abgelehnt")
except A.AktionFehler:
    ok(True, "zweites Erledigen abgelehnt (nur offene)")

print("anwenden: Projekt umbenennen/zusammenführen")
ok(A.pruefen({"typ": "projekt_umbenennen", "von": " house ", "nach": "haus", "x": 1}) == {"typ": "projekt_umbenennen", "von": "house", "nach": "haus"},
   "projekt_umbenennen normalisiert")
ok(wirft({"typ": "projekt_umbenennen", "von": "haus", "nach": "haus"}, "gleich") and wirft({"typ": "projekt_umbenennen", "von": "a b", "nach": "x"}, "von")
   and wirft({"typ": "projekt_umbenennen", "von": "house", "nach": "rc.data.location:/tmp"}, "nach") and wirft({"typ": "projekt_umbenennen", "von": "house", "nach": ".x"}),
   "gleicher Name, Leerzeichen, task-Syntax, Punkt am Anfang abgelehnt")
for text, proj in [("Dach", "house"), ("Spüle", "house.kueche"), ("Alt erledigt", "house"), ("Fenster", "haus"), ("Fremd", "houseboat")]:
    A.anwenden({"typ": "aufgabe_neu", "text": text, "projekt": proj})
erl = [x for x in A.export(["status:pending"]) if x["description"] == "Alt erledigt"][0]["uuid"]
A.anwenden({"typ": "aufgabe_erledigt", "uuid": erl[:8]})
ok("Projekte: " in A.kontext("") and "house" in A.kontext("").split("Projekte: ")[1].split("\n")[0], "Kontext listet Projekte")
ok(A.beschreiben(A.pruefen({"typ": "projekt_umbenennen", "von": "house", "nach": "haus"})) == "Projekt house zusammenführen mit haus (3 Aufgaben)",
   "Karte: zusammenführen, 3 Aufgaben (houseboat zählt nicht)")
ok(A.anwenden({"typ": "projekt_umbenennen", "von": "house", "nach": "haus"}) == "3 Aufgaben von house nach haus verschoben", "zusammengeführt")
pj = {x["description"]: (x.get("project"), x["status"]) for x in A.export(["status.not:deleted"])}
ok(pj["Dach"] == ("haus", "pending") and pj["Spüle"] == ("haus.kueche", "pending") and pj["Alt erledigt"] == ("haus", "completed")
   and pj["Fenster"] == ("haus", "pending") and pj["Fremd"] == ("houseboat", "pending"), f"Projekte nachher ({pj})")
try:
    A.anwenden({"typ": "projekt_umbenennen", "von": "house", "nach": "haus"}); ok(False, "leeres Projekt abgelehnt")
except A.AktionFehler as e:
    ok("keine Aufgaben" in str(e), "zweites Mal: keine Aufgaben mehr")

print("anwenden: Kalender, Notiz")
A.anwenden({"typ": "termin_neu", "titel": "Elektriker", "datum": "2026-12-04", "start": "9:30", "kal": "shared"})
A.anwenden({"typ": "termin_neu", "titel": "Urlaub", "datum": "2026-12-31", "ganztags": True})
ok(kal[0] == {"aktion": "neu", "kal": "shared", "termin": {"title": "Elektriker", "start": "2026-12-04T09:30", "end": "2026-12-04T10:30", "allDay": False}},
   f"Termin mit Uhrzeit ({kal[0]})")
ok(kal[1]["termin"] == {"title": "Urlaub", "start": "2026-12-31", "end": "2027-01-01", "allDay": True}, f"ganztags über Jahresende ({kal[1]})")
alt = (wiki / "Pflanzen" / "Pflanzenlampe Wohnzimmer.md").read_text()
A.anwenden({"typ": "notiz", "datei": "Pflanzen/Pflanzenlampe Wohnzimmer.md", "text": "Glühbirne sitzt zu tief.\nVersetzen."})
neu = (wiki / "Pflanzen" / "Pflanzenlampe Wohnzimmer.md").read_text()
ok(neu.startswith(alt) and neu == alt + "\nGlühbirne sitzt zu tief.\nVersetzen.\n", f"Notiz angehängt, Rest gleich ({neu!r})")
A.anwenden({"typ": "notiz", "datei": "Tagesnotiz", "text": "Lampe!"})
ok((wiki / "Daily Notes" / f"{heute}.md").read_text() == "# Heute\n\nLampe!\n", "Tagesnotiz ohne Zeilenende: Leerzeile davor")

E = A.einfuegen
ok(E("# T\n\nText.\n\nlink: [[X]]\n#Tag #B\n", "Neu") == "# T\n\nText.\n\nNeu\n\nlink: [[X]]\n#Tag #B\n", "vor Fuß (link:/Tags)")
tn = "# So\n\n## Tagesplan\n- 9:00 x\n\n## Notizen\n- alt\n\n## Journal\nLieber Tag\n\n---\nlink: [[W]]\n#Journal\n"
ok(E(tn, "- neu", "Notizen") == tn.replace("- alt\n", "- alt\n\n- neu\n"), "Tagesnotiz: ans Ende von ## Notizen")
tj = "# So\n\n## Journal\nLieber Tag\n\nlink: [[W]]\n"
ok(E(tj, "neu", "Notizen") == "# So\n\nneu\n\n## Journal\nLieber Tag\n\nlink: [[W]]\n", "nie ins Journal (Journal am Ende, ohne Notizen-Abschnitt)")
ok(E("", "neu") == "neu\n", "leere Datei")
(wiki / "Daily Notes" / "j.md").write_text(tn); (wiki / "Daily Notes" / "j.md").chmod(0o640)
A.anwenden({"typ": "notiz", "datei": "Daily Notes/j.md", "text": "- per Aktion"})
ok("- alt\n\n- per Aktion\n\n## Journal\nLieber Tag" in (wiki / "Daily Notes" / "j.md").read_text()
   and oct((wiki / "Daily Notes" / "j.md").stat().st_mode & 0o777) == "0o640", "anwenden: Tagesnotiz in ## Notizen, Rechte bleiben")

print("Kontext")
A.anwenden({"typ": "aufgabe_neu", "text": "Steuererklärung", "tags": ["agent"]})
A.anwenden({"typ": "aufgabe_neu", "text": "Pflanzenlampe Zeitschaltuhr prüfen"})
k = A.kontext("bei der pflanzenlampe im wohnzimmer die glühbirne", dt.date(2026, 11, 29))
ok("Sonntag, 2026-11-29" in k, "Datum mit Wochentag")
ok("Zeitschaltuhr" in k and "Pflanzen/Pflanzenlampe Wohnzimmer.md" in k, f"passende Aufgabe + Notiz\n{k}")
ok(".livesync-trash" not in k and "CLAUDE.md" not in k, "keine Punkt-Ordner/CLAUDE.md in der Notizliste")

print("Routen")
import app as casa_app
c = casa_app.create_app().test_client()
h = {"X-Casa": "1"}
r = c.post("/casa/api/aktionen/pruefen", json={"aktionen": [{"typ": "aufgabe_neu", "text": "Test-Route"}, {"typ": "boese"}]}, headers=h)
d = r.get_json()
ok(r.status_code == 200 and len(d["karten"]) == 1 and d["karten"][0]["text"] == "Neue Aufgabe: Test-Route" and len(d["fehler"]) == 1, f"pruefen ({d})")
ok(c.post("/casa/api/aktionen/anwenden", json={"aktion": {"typ": "aufgabe_neu", "text": "x"}}).status_code == 403, "ohne X-Casa: 403")
r = c.post("/casa/api/aktionen/anwenden", json={"aktion": d["karten"][0]["aktion"]}, headers=h)
ok(r.status_code == 200 and any(x["description"] == "Test-Route" for x in A.export(["status:pending"])), f"anwenden ({r.get_json()})")
r = c.post("/casa/api/aktionen/anwenden", json={"aktion": {"typ": "notiz", "datei": "../x", "text": "x"}}, headers=h)
ok(r.status_code == 400 and "datei" in r.get_json()["fehler"], "anwenden prüft erneut (400)")

print("alles grün" if not fehler else f"{fehler} FEHLER")
sys.exit(1 if fehler else 0)
