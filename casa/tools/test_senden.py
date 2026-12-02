#!/mnt/raid1/mail_web/.venv/bin/python
"""Test für casa/senden.py und /casa/api/senden – mit Fake-msmtp, nie echtes Senden.

Test-Maildir in einem Temp-Ordner, eigene notmuch-Config (keine Hooks).
Aufruf: casa/tools/test_senden.py      (Ende: „alles grün“)
"""
import email
import email.policy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="casa-senden."))
mails = tmp / "mails"
os.environ.update({
    "CASA_CONFIG_DIR": str(tmp / "casa"), "NOTMUCH_CONFIG": str(tmp / "notmuch-config"),
    "XDG_CONFIG_HOME": str(tmp / "xdg"), "HOME": str(tmp),
    "CASA_MSMTP": f"{sys.executable} {tmp / 'fake_msmtp.py'}",
    "CASA_ABHOLEN": str(tmp / "abholen.sh"),
})
(tmp / "notmuch-config").write_text(f"[database]\npath={mails}\n[new]\ntags=unread;inbox\n")
(tmp / "xdg").mkdir()
# Fake-msmtp: Argumente + stdin ablegen; Verhalten über Datei „modus“ (ok | fehler | haengt)
(tmp / "fake_msmtp.py").write_text(f"""import json, sys, time
from pathlib import Path
d = Path({str(tmp)!r})
modus = (d / "modus").read_text().strip() if (d / "modus").exists() else "ok"
roh = sys.stdin.buffer.read()
if modus == "haengt": time.sleep(30)
if modus == "fehler":
    sys.stderr.write("msmtp: authentication failed (method PLAIN)\\n"); sys.exit(77)
n = len(list(d.glob("gesendet-*.json")))
(d / f"gesendet-{{n}}.json").write_text(json.dumps({{"args": sys.argv[1:], "mail": roh.decode("utf8")}}))
""")
fehler = []


def ok(b, was):
    print(("  ok   " if b else "  FAIL ") + was)
    if not b:
        fehler.append(was)


box = mails / "j.heintz.90@gmail.com" / "INBOX"
for s in ("cur", "new", "tmp"):
    (box / s).mkdir(parents=True, exist_ok=True)
(box / "cur" / "1700000000.1.test:2,").write_text(
    "From: Girav <webshop@girav.de>\nTo: Johannes Heintz <j.heintz.90@gmail.com>\n"
    "Subject: Ihre Bestellung\nMessage-ID: <orig-1@girav.de>\nReferences: <alt-0@girav.de>\n"
    "Date: Mon, 1 Dec 2026 10:00:00 +0000\n\nHallo\n")
subprocess.run(["notmuch", "new", "--quiet"], check=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notmuch2  # noqa: E402
import senden  # noqa: E402
import app as casa_app  # noqa: E402

app = casa_app.create_app()
c = app.test_client()
H = {"X-Casa": "1"}


def gesendet():
    return [json.loads(p.read_text()) for p in sorted(tmp.glob("gesendet-*.json"))]


def post(daten, kopf=H):
    return c.post("/casa/api/senden", json=daten, headers=kopf)


print("Meta")
m = c.get("/casa/api/meta").get_json()
ok(m["senden"] is True and m["sendenVerzoegerung"] == 10, "meta: senden an, 10 s Verzögerung")
ok([a["email"] for a in m["absender"]] == ["j.heintz.90@gmail.com", "johannes@riotpixels.de"], "meta: beide Absender")
ok("johannes@riotpixels.de" in m["konten"], "meta: eigene Adressen in konten")

print("Schutz")
ok(post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x"}, kopf={}).status_code == 403, "ohne X-Casa → 403")
ok(c.post("/casa/api/senden", data="von=x", headers=H).status_code == 403, "ohne JSON → 403")
ok(post({"von": "fremd@example.org", "an": "a@b.de", "text": "x"}).status_code == 400, "fremder Absender → 400")
ok(post({"von": "j.heintz.90@gmail.com", "an": "", "text": "x"}).status_code == 400, "ohne Empfänger → 400")
ok(post({"von": "j.heintz.90@gmail.com", "an": "kaputt", "text": "x"}).status_code == 400, "ungültige Adresse → 400")
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "betreff": "Hi\nBcc: opfer@x.de", "text": "x"})
ok(r.status_code == 400, "Zeilenumbruch im Betreff → 400")
ok(post({"von": "j.heintz.90@gmail.com", "an": "a@b.de\nBcc: opfer@x.de", "text": "x"}).status_code == 400, "Zeilenumbruch in An → 400")
ok(post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "  "}).status_code == 400, "leere Mail → 400")
ok(post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "betreff": "a\u2028b", "text": "x"}).status_code == 400, "U+2028 im Betreff → 400 (nicht 500)")
ok(post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x\ud800"}).status_code == 400, "kaputtes Zeichen im Text → 400")
ok(post({"von": "j.heintz.90@gmail.com", "an": '"Faust, Andrea" <a@b.de>, "Shop.de – versendet." <i@x.de>', "text": "x"}).status_code == 200,
   "gequotete Namen mit Komma/Punkt → 200")
(tmp / "gesendet-0.json").unlink()
ok(c.get("/api/send").status_code == 403, "Upstream /api/send bleibt gesperrt")
ok(gesendet() == [], "nichts gesendet")

print("Antwort über Gmail")
r = post({"von": "j.heintz.90@gmail.com", "an": "Girav Team <webshop@girav.de>", "cc": "x@y.de",
          "betreff": "Re: Rücksendung", "text": "Hallo,\nbitte Etikett.\n\nGrüße", "ref": "orig-1@girav.de"})
d = r.get_json()
ok(r.status_code == 200 and d.get("ok") and "warnung" not in d, f"200 ok ({d})")
g = gesendet()
ok(len(g) == 1, "Fake-msmtp einmal aufgerufen")
ok(g[0]["args"] == ["-a", "j.heintz.90@gmail", "--", "webshop@girav.de", "x@y.de"], f"Konto + Empfänger: {g[0]['args']}")
mail = email.message_from_bytes(g[0]["mail"].encode("utf8"), policy=email.policy.default)
ok(mail["From"] == "Johannes Heintz <j.heintz.90@gmail.com>", "From")
ok(mail["Subject"] == "Re: Rücksendung", "Betreff mit Umlaut")
ok(mail["In-Reply-To"] == "<orig-1@girav.de>", "In-Reply-To")
ok(mail["References"] == "<alt-0@girav.de> <orig-1@girav.de>", f"References: {mail['References']}")
ok(mail.get_content().strip().endswith("Grüße"), "Text")
ok(mail["Message-ID"].endswith("@gmail.com>"), "Message-ID mit Absender-Domain")
with notmuch2.Database() as db:
    kopie = db.find(d["id"])
    ok("sent" in set(kopie.tags) and "inbox" not in set(kopie.tags), "Kopie indexiert mit sent, ohne inbox")
    ok("/casa-gesendet/cur/" in str(kopie.path), f"Gmail-Kopie in casa-gesendet: {kopie.path}")
    ok(kopie.threadid == db.find("orig-1@girav.de").threadid, "Kopie im selben Thread")
    ok("replied" in set(db.find("orig-1@girav.de").tags), "Original bekommt replied")

print("Neue Mail über manitu")
r = post({"von": "johannes@riotpixels.de", "an": "a@b.de", "betreff": "Neu", "text": "Text"})
d = r.get_json()
ok(r.status_code == 200 and gesendet()[1]["args"][:2] == ["-a", "johannes@riotpixels.de"], "msmtp-Konto riotpixels")
ok("In-Reply-To" not in gesendet()[1]["mail"], "keine Threading-Köpfe")
with notmuch2.Database() as db:
    ok("/johannes@riotpixels.de/Sent/cur/" in str(db.find(d["id"]).path), "Kopie in Sent/cur (mbsync lädt hoch)")

print("Fehler")
(tmp / "modus").write_text("fehler")
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x"})
ok(r.status_code == 502 and "authentication failed" in r.get_json()["fehler"], f"msmtp-Fehler → 502 mit Meldung ({r.get_json()})")
(tmp / "modus").write_text("haengt")
senden.TIMEOUT = 2
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x"})
ok(r.status_code == 502 and "Status unklar" in r.get_json()["fehler"], "Timeout → 502 „Status unklar“, kein Hängen")
ok(len(gesendet()) == 2, "bei Fehlern nichts abgelegt")
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x", "ref": "gibtsnicht@x"})
ok(r.status_code == 400, "unbekannte Bezugs-Mail → 400")

print("Schalter")
os.environ["CASA_SENDEN"] = "0"
c2 = casa_app.create_app().test_client()
ok(c2.post("/casa/api/senden", json={}, headers=H).status_code == 403, "CASA_SENDEN=0 → 403")
ok(c2.get("/casa/api/meta").get_json()["senden"] is False, "meta: senden aus")

print("\nalles grün" if not fehler else f"\n{len(fehler)} FEHLER")
sys.exit(1 if fehler else 0)
