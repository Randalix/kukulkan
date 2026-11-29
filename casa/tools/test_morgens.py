#!/mnt/raid1/mail_web/.venv/bin/python
"""Test für casa/morgens.py (Morgenlauf) – synthetische Mails, Fake-Modell, eigenes notmuch.

Kette: Modell ordnet ein → Absender gelernt → Zeile in regeln.batch → neue Mail desselben
Absenders wird im Hook (notmuch tag --batch) ohne Modell kategorisiert.
Aufruf: casa/tools/test_morgens.py      (Ende: „alles grün“)
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="casa-morgens."))
mails = tmp / "mails"
anfragen = []


class Fake(BaseHTTPRequestHandler):
    """Ordnet nach Absender: shop@ → shopping, news@ → newsletter, sonst nichts; Themen fest."""
    def log_message(self, *a): pass

    def do_POST(self):
        d = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        sys_, nutzer = d["messages"][0]["content"], d["messages"][-1]["content"]
        anfragen.append(sys_[:30])
        if "aktuelle Themen" in sys_:
            out = {"themen": [{"name": "Shop", "query": "from:shop.example"}]}
        else:
            out = {}
            for nr, wer in re.findall(r"^(\d+) \| ([^|]*)\|", nutzer, re.M):
                if "Shop" in wer: out[nr] = "shopping"          # Threads liefern nur Namen
                elif "News" in wer: out[nr] = "newsletter"
                elif "Mensch" in wer: out[nr] = "info" if int(nr) % 2 else "social"
        b = json.dumps({"choices": [{"message": {"content": json.dumps(out)}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)


llm = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=llm.serve_forever, daemon=True).start()

os.environ.update(NOTMUCH_CONFIG=str(tmp / "notmuch-config"), CASA_CONFIG_DIR=str(tmp / "casa"),
                  CASA_LLM_URL=f"http://127.0.0.1:{llm.server_address[1]}/v1", CASA_THEMEN_ZEITRAUM="date:1970..", CASA_LERN_ZEITRAUM="date:1970..")
(tmp / "hooks").mkdir()
Path(os.environ["NOTMUCH_CONFIG"]).write_text(
    f"[database]\npath={mails}\nhook_dir={tmp / 'hooks'}\n[user]\nprimary_email=joe@example.org\n"
    "[search]\nexclude_tags=deleted;spam\n[new]\ntags=unread;inbox;new\n")
for s in ("cur", "new", "tmp"):
    (mails / "INBOX" / s).mkdir(parents=True)
n_mail = 0


def mail(von, betreff):
    global n_mail
    n_mail += 1
    (mails / "INBOX" / "new" / f"17000000{n_mail:02d}.m{n_mail}.test").write_text(
        f"From: {von}\nTo: joe@example.org\nSubject: {betreff}\nMessage-ID: <m{n_mail}@test>\n"
        f"Date: Mon, 1 Jan 2024 10:{n_mail:02d}:00 +0000\n\nText\n")
    return f"m{n_mail}"


nm = lambda *a: subprocess.run(["notmuch", *a], check=True, capture_output=True, text=True).stdout
tags = lambda mid: nm("search", "--exclude=false", "--output=tags", f"id:{mid}@test").split()
fehler = []


def ok(b, was):
    print(("  ok   " if b else "  FAIL ") + was)
    if not b: fehler.append(was)


shop = [mail("Shop <shop@shop.example>", f"Bestellung {i}") for i in range(3)]
news = [mail("News <news@news.example>", f"Ausgabe {i}") for i in range(2)]
einmal = mail("Einmal <einmal@x.example>", "Nur einmal")      # nur 1 Mail → nicht lernen
nm("new", "--quiet")
nm("tag", "-new", "--", "*")
mensch = mail("Mensch <misch@x.example>", "Hallo"); mail("Mensch <misch@x.example>", "Nochmal")  # uneinig
gesetzt = mail("Shop <shop@shop.example>", "Schon Arbeit"); nm("new", "--quiet")
nm("tag", "+work", "-new", "--", f"id:{gesetzt}@test")
nm("tag", "-new", "--", "*")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import morgens  # noqa: E402
import regeln  # noqa: E402

print("Morgenlauf")
rc = morgens.main([])
ok(rc == 0, "Lauf ohne Fehler")
ok(all("shopping" in tags(m) for m in shop) and all("newsletter" in tags(m) for m in news), "Modell ordnet ein")
ok(tags(gesetzt).count("work") == 1 and "shopping" not in tags(gesetzt), "vorhandene Kategorie bleibt unangetastet")
ok(not ({"inbox"} - set(tags(shop[0]))), "nichts archiviert")
g = regeln.gelernt()
ok(g == {"news@news.example": "newsletter"}, f"gelernt nur eindeutige Absender mit ≥ 2 Mails ({g})")
# shop@ hat 3× shopping + 1× work → uneinig → nicht gelernt; misch@ uneinig; einmal@ nur 1
batch = (tmp / "casa/regeln.batch").read_text()
ok('+newsletter -- tag:new and not tag:geregelt and not (' in batch and 'from:"news@news.example"' in batch,
   "Batch-Zeile für den Hook")
ok(batch.strip().splitlines()[-1].startswith("+geregelt --"), "Marker-Zeile bleibt am Ende")
ok(json.loads((tmp / "casa/themen.json").read_text())["themen"][0]["name"] == "Shop", "Themen neu erzeugt")
log = (tmp / "casa/morgens.log").read_text()
ok("Kategorien: " in log and "Gelernt: 1 Absender" in log and "Morgenlauf fertig" in log, "Log")

print("Tagsüber: neue Mail, nur notmuch")
vorher = len(anfragen)
neu = mail("News <news@news.example>", "Ausgabe neu"); nm("new", "--quiet")
nm("tag", "--batch", f"--input={tmp / 'casa/regeln.batch'}")
ok("newsletter" in tags(neu) and "geregelt" in tags(neu), "Hook kategorisiert gelernten Absender")
ok(len(anfragen) == vorher, "ohne Modell-Anfrage")

print("Joes Regel geht vor")
regeln.speichere({"name": "News ist Info", "query": "from:news@news.example", "plus": ["info"], "minus": []})
neu2 = mail("News <news@news.example>", "Ausgabe neu 2"); nm("new", "--quiet")
nm("tag", "--batch", f"--input={regeln.FILTER}")      # Hook: erst Joes Filterdatei, dann regeln.batch
nm("tag", "--batch", f"--input={tmp / 'casa/regeln.batch'}")
ok("info" in tags(neu2) and "newsletter" not in tags(neu2), f"eigene Regel statt gelernter ({tags(neu2)})")

print("Zweiter Lauf: nichts mehr offen")
anfragen.clear(); morgens.main(["--ohne-themen"])
ok(len(anfragen) == 1, f"ein Paket für den Rest ({len(anfragen)})")
q = morgens.ohne_kategorie({k["tag"] for k in regeln.kategorien()})
ok(int(nm("count", "--output=threads", q)) == 1, f"übrig nur einmal@ (Modell ordnet nicht ein) ({nm('count', '--output=threads', q).strip()})")
ok(not {"news@news.example", "misch@x.example"} - set(regeln.gelernt()) or "misch@x.example" not in regeln.gelernt(), "uneiniger Absender wird nicht gelernt")

print("Nachsortieren (stündlich)")
anfragen.clear(); log_vorher = (tmp / "casa/morgens.log").read_text()
nm("tag", "+newsletter", "--", f"id:{einmal}@test")        # nichts mehr offen
ok(morgens.main(["--nachsortieren"]) == 0 and not anfragen and (tmp / "casa/morgens.log").read_text() == log_vorher,
   "nichts offen: kein Modell-Aufruf, kein Log")
neu3 = mail("Shop <shop@shop.example>", "Neu am Tag"); nm("new", "--quiet"); nm("tag", "-new", "--", "*")
morgens.main(["--nachsortieren"])
ok("shopping" in tags(neu3) and len(anfragen) == 1 and not any("aktuelle Themen" in a for a in anfragen), f"neue Mail eingeordnet, ohne Themen ({anfragen})")
ok("Nachsortieren fertig" in (tmp / "casa/morgens.log").read_text(), "Log: Nachsortieren")

print("Sicherheit")
regeln.gelernt_speichern({'x@y.de") or (*': "newsletter", "ok@ok.de": "erfunden", "gut@gut.de": "info"})
ok(regeln.gelernt() == {"gut@gut.de": "info"}, "unsaubere Adressen und fremde Tags verworfen")
ok(morgens.lerne([("a@b.de", "info"), ("a@b.de", "info"), ("c@d.de", "info"), ("e@f.de", "info"), ("e@f.de", "social")])
   == {"a@b.de": "info"}, "lerne(): eindeutig und ≥ 2")
print("Modell nicht erreichbar")
mail("Fremd <fremd@x.example>", "Offen"); nm("new", "--quiet"); nm("tag", "-new", "--", "*")   # etwas Offenes
os.environ["CASA_LLM_URL"] = "http://127.0.0.1:9/v1"
r = subprocess.run([sys.executable, str(Path(morgens.__file__)), "--ohne-themen"], capture_output=True, text=True,
                   env=dict(os.environ, CASA_LLM_TIMEOUT="2"), cwd=Path(morgens.__file__).parent)
ok("Abbruch: Modell dreimal" in r.stdout or "Modell-Fehler" in r.stdout, f"Fehler wird geloggt ({r.stdout.strip()[-80:]})")

llm.shutdown()
print(f"\n{'FEHLER: ' + str(len(fehler)) if fehler else 'alles grün'}")
sys.exit(1 if fehler else 0)
