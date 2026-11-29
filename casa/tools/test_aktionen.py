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
ok(wirft({"typ": "rm"}, "unbekannt") and wirft({"typ": "aufgabe_neu", "text": "x"}, "unbekannt"), "unbekannte/alte Typen abgelehnt")
ok(wirft({"typ": "termin_neu", "titel": "x", "datum": "morgen"}, "datum") and wirft({"typ": "termin_neu", "titel": "x", "datum": heute, "start": "10:00", "ende": "09:00"}, "ende"),
   "Termin: Datum und Ende geprüft")
ok(A.pruefen({"typ": "termin_neu", "titel": "Zahnarzt", "datum": heute})["ganztags"], "Termin ohne Start = ganztags")
for d in ["../x", "/etc/passwd", ".livesync-trash/x", "Pflanzen/CLAUDE.md", "Pflanzen/gibtsnicht", "Pflanzen/../../x"]:
    ok(wirft({"typ": "notiz", "datei": d, "text": "x"}, "datei"), f"Notizpfad abgelehnt: {d}")
ok(A.pruefen({"typ": "notiz", "datei": "[[Pflanzen/Pflanzenlampe Wohnzimmer]]", "text": "a"})["datei"] == "Pflanzen/Pflanzenlampe Wohnzimmer.md",
   "Notiz als Wikilink ohne .md")
gut, f = A.alle_pruefen([{"typ": "task", "args": ["list"]}, {"typ": "x"}, "kaputt"] + [{"typ": "task", "args": ["next"]}] * 10)
ok(len(gut) == 6 and len(f) == 2, f"alle_pruefen: höchstens {A.MAX_AKTIONEN}, Fehler gesammelt ({len(gut)}, {f})")

print("task-Befehl")
ok(A.pruefen({"typ": "task", "args": "task project:haus modify +dach"}) == {"typ": "task", "args": ["project:haus", "modify", "+dach"]},
   "String wird zerlegt, führendes task fällt weg")
ok(all(wirft({"typ": "task", "args": x}, "args") for x in [["rc.data.location=/tmp", "list"], ["RC:/tmp/x", "list"], ["execute", "id"],
   ["1", "edit"], ["_show"], ["_get", "x"], ["config", "x", "y"], ["undo"], ["synchronize"], [], "a 'b", ["x\ny"]]),
   "rc-Overrides, execute/edit/_show/_get/config/undo/sync, leer, kaputt abgelehnt")
ok(all(wirft({"typ": "task", "args": x}, "Filter") for x in [["modify", "16", "project:haus"], ["done"], ["delete", "1"], ["annotate", "x"]])
   and A.pruefen({"typ": "task", "args": ["add", "x"]}) and A.pruefen({"typ": "task", "args": ["log", "x"]}),
   "ändernder Befehl ohne Filter davor abgelehnt (träfe alle Aufgaben), add/log ok")
ok(A.pruefen({"typ": "task", "args": ["status:pending", "rm"]}).get("klick") and A.beschreiben(A.pruefen({"typ": "task", "args": ["1", "delete"]})) == "⚠ task 1 delete",
   "delete/rm nur per Klick, Karte zeigt Befehl")
ok(A.schreibend(["add", "x"]) and A.schreibend(["1", "MODIFY", "+a"]) and not A.schreibend(["project:haus", "list"]), "schreibend erkannt")
out = A.anwenden({"typ": "task", "args": ["add", "project:house", "+dach", "Dach", "flicken"]})
ok(out.startswith("ausgeführt") and "Created task" in out, f"add mit Ausgabe ({out!r})")
for args in [["add", "project:house.kueche", "Spüle"], ["add", "project:house", "Alt"], ["add", "project:haus", "Fenster"],
             ["add", "project:houseboat", "Fremd"], ["add", "--", "project:boese", "+x"]]:
    A.anwenden({"typ": "task", "args": args})
ok(any(x["description"] == "project:boese +x" and not x.get("project") for x in A.export(["status:pending"])), "nach -- bleibt task-Syntax Text")
A.anwenden({"typ": "task", "args": ["description:Alt", "done"]})
out = A.anwenden({"typ": "task", "args": ["project:house", "modify", "project:haus"]})
pj = {x["description"]: (x.get("project"), x["status"]) for x in A.export(["status.not:deleted"])}
ok(pj["Dach flicken"] == ("haus", "pending") and pj["Alt"] == ("haus", "completed") and pj["Fenster"] == ("haus", "pending")
   and pj["Spüle"][0] == "haus" and pj["Fremd"][0] == "haus", f"Zusammenführen wie in der Konsole (project: ist Präfix, wie bei task selbst) ({pj})")
out = A.anwenden({"typ": "task", "args": ["projects"]})
ok("haus" in out, f"Lesebefehl zeigt Ausgabe ({out!r})")
fremd = [x for x in A.export(["status:pending"]) if x["description"] == "Fremd"][0]["uuid"]
A.anwenden({"typ": "task", "args": [fremd[:8], "delete"]})
ok(A.export([fremd])[0]["status"] == "deleted", "delete ohne Rückfrage (stdin ist kein Terminal)")
try:
    A.anwenden({"typ": "task", "args": ["deadbeef", "done"]}); ok(True, "unbekannte uuid: task meldet nichts Schlimmes")
except A.AktionFehler as e:
    ok(True, f"unbekannte uuid → Fehlertext ({e})")

print("Werkzeug-Schleife")
def fake(antworten):
    gesehen = []
    def llm(n):
        gesehen.append([dict(m) for m in n]); return antworten.pop(0)
    return llm, gesehen
def ruf(*args, i="c1"):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": i, "type": "function", "function": {"name": "task", "arguments": json.dumps({"args": list(args)})}}]}
llm, gesehen = fake([ruf("projects"), ruf("project:haus", "modify", "+neu", i="c2"),
                     {"role": "assistant", "content": "Vorschlag: +neu an haus.\n```json\n{\"aktionen\":[{\"typ\":\"termin_neu\",\"titel\":\"X\",\"datum\":\"2026-12-01\"}]}\n```"}])
txt = "".join(A.agent([{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], llm, direkt=False))
ok("› `task projects`" in txt and gesehen[1][-1]["role"] == "tool" and "haus" in gesehen[1][-1]["content"], "Lesebefehl läuft, Ausgabe geht ans Modell")
ok("NICHT ausgeführt" in gesehen[2][-1]["content"] and not A.export(["+neu"]), "Schreiben ohne direkt: nur Vorschlag, nichts geschrieben")
blk = json.loads(txt.split("```json")[1].split("```")[0])["aktionen"]
ok([b["typ"] for b in blk] == ["task", "termin_neu"] and blk[0]["args"] == ["project:haus", "modify", "+neu"] and txt.count("```json") == 1,
   f"ein Block: task-Vorschlag + Termin des Modells ({blk})")
llm, gesehen = fake([ruf("project:haus", "status:pending", "modify", "+direkt"), ruf("1", "delete", i="c2"), ruf("rc.x=1", "list", i="c3"),
                     {"role": "assistant", "content": "Fertig."}])
txt = "".join(A.agent([{"role": "user", "content": "u"}], llm, direkt=True))
ok(A.export(["+direkt"]) and "✓" in txt and "ausgeführt" in gesehen[1][-1]["content"], "direkt: Schreiben läuft sofort, Modell sieht Ergebnis")
ok('"delete"' in txt and "NICHT" in gesehen[2][-1]["content"], "direkt: delete trotzdem nur Karte")
ok("abgelehnt" in gesehen[3][-1]["content"] and "abgelehnt" in txt, "rc-Override im Werkzeug abgelehnt, sichtbar")
llm, _ = fake([ruf("list")] * 20)
ok("zu viele Schritte" in "".join(A.agent([{"role": "user", "content": "u"}], llm)), f"Abbruch nach {A.MAX_SCHRITTE} Schritten")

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
k = A.kontext("bei der pflanzenlampe im wohnzimmer die glühbirne", dt.date(2026, 11, 29))
ok("Sonntag, 2026-11-29" in k, "Datum mit Wochentag")
ok("Pflanzen/Pflanzenlampe Wohnzimmer.md" in k, f"passende Notiz\n{k}")
ok(".livesync-trash" not in k and "CLAUDE.md" not in k, "keine Punkt-Ordner/CLAUDE.md in der Notizliste")

print("Routen")
import app as casa_app
c = casa_app.create_app().test_client()
h = {"X-Casa": "1"}
r = c.post("/casa/api/aktionen/pruefen", json={"aktionen": [{"typ": "task", "args": ["add", "Test-Route"]}, {"typ": "boese"}]}, headers=h)
d = r.get_json()
ok(r.status_code == 200 and len(d["karten"]) == 1 and d["karten"][0]["text"] == "task add Test-Route" and len(d["fehler"]) == 1, f"pruefen ({d})")
ok(c.post("/casa/api/aktionen/anwenden", json={"aktion": {"typ": "task", "args": ["add", "x"]}}).status_code == 403, "ohne X-Casa: 403")
r = c.post("/casa/api/aktionen/anwenden", json={"aktion": d["karten"][0]["aktion"]}, headers=h)
ok(r.status_code == 200 and any(x["description"] == "Test-Route" for x in A.export(["status:pending"])), f"anwenden ({r.get_json()})")
r = c.post("/casa/api/aktionen/anwenden", json={"aktion": {"typ": "notiz", "datei": "../x", "text": "x"}}, headers=h)
ok(r.status_code == 400 and "datei" in r.get_json()["fehler"], "anwenden prüft erneut (400)")

print("alles grün" if not fehler else f"{fehler} FEHLER")
sys.exit(1 if fehler else 0)
