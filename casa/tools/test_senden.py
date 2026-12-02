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
# Original mit zwei Anhängen (PDF-Bytes + Latin-1-Text) zum Weiterleiten
(box / "cur" / "1700000001.2.test:2,").write_bytes(
    b"From: Shop <shop@example.org>\nTo: j.heintz.90@gmail.com\nSubject: Rechnung\nMessage-ID: <rechnung-1@example.org>\n"
    b"Date: Mon, 1 Dec 2026 11:00:00 +0000\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=XX\n\n"
    b"--XX\nContent-Type: text/plain; charset=utf-8\n\nAnbei die Rechnung.\n"
    b"--XX\nContent-Type: application/pdf\nContent-Disposition: attachment; filename=\"rechnung.pdf\"\nContent-Transfer-Encoding: base64\n\n"
    + __import__("base64").b64encode(b"%PDF-1.4 fake\x00\xff") + b"\n"
    b"--XX\nContent-Type: text/plain; charset=latin-1\nContent-Disposition: attachment; filename=\"notiz.txt\"\nContent-Transfer-Encoding: base64\n\n"
    + __import__("base64").b64encode("Grüße".encode("latin-1")) + b"\n--XX--\n")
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

print("Anhänge")
import base64  # noqa: E402
b64 = lambda b: base64.b64encode(b).decode()
def letzte_mail():
    return email.message_from_bytes(gesendet()[-1]["mail"].encode("utf8", "surrogateescape"), policy=email.policy.default)
n0 = len(gesendet())
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "betreff": "Mit Anhang", "text": "Siehe Anhang",
          "anhaenge": [{"name": "C:\\Users\\x\\Bild ä.png", "typ": "image/png", "daten": b64(b"\x89PNG\r\n\x1a\nDATEN")}]})
m = letzte_mail()
at = list(m.iter_attachments())
ok(r.status_code == 200 and len(gesendet()) == n0 + 1, f"Anhang gesendet ({r.get_json()})")
ok(len(at) == 1 and at[0].get_filename() == "Bild ä.png" and at[0].get_content_type() == "image/png"
   and at[0].get_content() == b"\x89PNG\r\n\x1a\nDATEN", "Anhang: Name ohne Pfad, Typ, Bytes unverändert")
ok(m.get_body(("plain",)).get_content().strip() == "Siehe Anhang", "Text bleibt Hauptteil")
for daten, was in [({"anhaenge": [{"name": "x", "daten": "%%%kein base64"}]}, "kaputtes Base64"),
                   ({"anhaenge": [{"name": "", "daten": b64(b"x")}]}, "leerer Dateiname"),
                   ({"anhaenge": [{"name": "a\nb", "daten": b64(b"x")}]}, "Zeilenumbruch im Dateinamen"),
                   ({"anhaenge": "x"}, "anhaenge keine Liste"),
                   ({"weiter": [0], "ref": "rechnung-1@example.org", "art": "antwort"}, "Original-Anhänge ohne Weiterleiten"),
                   ({"art": "weiterleiten"}, "Weiterleiten ohne Bezug"),
                   ({"art": "quatsch"}, "unbekannte Art")]:
    ok(post(dict({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x"}, **daten)).status_code == 400, f"{was} → 400")
alt_max = senden.MAX_ANHANG; senden.MAX_ANHANG = 10
ok(post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x", "anhaenge": [{"name": "g", "daten": b64(b"x" * 11)}]}).status_code == 400, "zu groß → 400")
senden.MAX_ANHANG = alt_max
ok(len(gesendet()) == n0 + 1, "bei Ablehnung nichts gesendet")

print("Weiterleiten")
import kukulkan  # noqa: E402
with notmuch2.Database() as db:
    pfad = str(db.find("rechnung-1@example.org").path)
k_namen = [a["filename"] for a in kukulkan.get_attachments(email.message_from_binary_file(open(pfad, "rb"), policy=email.policy.default))]
ok([a[0] for a in senden._original_anhaenge(pfad, list(range(len(k_namen))))] == k_namen, f"Original-Anhänge zählen wie kukulkan ({k_namen})")
r = post({"von": "j.heintz.90@gmail.com", "an": "c@d.de", "betreff": "Fwd: Rechnung", "text": "Zur Info\n\n---------- Weitergeleitet ----------",
          "art": "weiterleiten", "ref": "rechnung-1@example.org", "weiter": [1],
          "anhaenge": [{"name": "extra.txt", "typ": "text/plain", "daten": b64(b"extra")}]})
m = letzte_mail(); at = list(m.iter_attachments())
ok(r.status_code == 200, f"Weiterleiten 200 ({r.get_json()})")
ok([a.get_filename() for a in at] == ["notiz.txt", "extra.txt"], f"nur gewählter Original-Anhang + eigener ({[a.get_filename() for a in at]})")
ok(at[0].get_payload(decode=True) == "Grüße".encode("latin-1"), "Original-Anhang Bytes unverändert (Latin-1)")
ok(m["In-Reply-To"] is None and m["References"] is None and m["Subject"] == "Fwd: Rechnung", "Weiterleiten ohne Threading-Köpfe")
with notmuch2.Database() as db:
    tags = set(db.find("rechnung-1@example.org").tags)
ok("passed" in tags and "replied" not in tags, "Original bekommt passed")
ok(post({"von": "j.heintz.90@gmail.com", "an": "c@d.de", "text": "x", "art": "weiterleiten", "ref": "rechnung-1@example.org", "weiter": [5]}).status_code == 400, "Original-Anhang außerhalb → 400")
for w, was in [([True], "bool als Index"), (["0"], "Text als Index"), ("0", "keine Liste")]:
    ok(post({"von": "j.heintz.90@gmail.com", "an": "c@d.de", "text": "x", "art": "weiterleiten", "ref": "rechnung-1@example.org", "weiter": w}).status_code == 400, f"{was} → 400")
r = post({"von": "j.heintz.90@gmail.com", "an": "c@d.de", "text": "x", "art": "weiterleiten", "ref": "rechnung-1@example.org", "weiter": [1, 1, 1]})
ok(r.status_code == 200 and [a.get_filename() for a in letzte_mail().iter_attachments()] == ["notiz.txt"], "doppelte Indizes nur einmal")
# Zählung wie kukulkan für ALLE Testmails (S/MIME mit inneren Anhängen, angehängte Mails, Kalender …)
TESTMAILS = Path(__file__).resolve().parents[2] / "server/test/mails"
abweichend = []
for eml in sorted(TESTMAILS.glob("*.eml")):
    em = email.message_from_binary_file(open(eml, "rb"), policy=email.policy.default)
    try:
        k = [(a["filename"], a["content_type"]) for a in kukulkan.get_attachments(em)]
    except Exception:  # noqa: BLE001  (kukulkan selbst scheitert → UI zeigt nichts)
        continue
    sn = [(p.get_filename() or "unnamed attachment", p.get_content_type()) for p in senden._teile(em)]
    if k != sn:
        abweichend.append(eml.name)
ok(not abweichend, f"Zählung wie kukulkan in allen {len(list(TESTMAILS.glob('*.eml')))} Testmails (abweichend: {abweichend})")
signiert = email.message_from_binary_file(open(TESTMAILS / "signed-attachment.eml", "rb"), policy=email.policy.default)
ok(len(kukulkan.get_attachments(signiert)) > 0, f"S/MIME-Testmail hat Anhänge ({[a['filename'] for a in kukulkan.get_attachments(signiert)]})")
# angehängte Mail (message/rfc822) wird als Mail weitergeleitet, nicht leer
import shutil  # noqa: E402
shutil.copy(TESTMAILS / "mail_nested.eml", box / "cur" / "1700000002.3.test:2,")
subprocess.run(["notmuch", "new", "--quiet"], check=True)
with notmuch2.Database() as db:
    nested = next(iter(db.messages("path:j.heintz.90@gmail.com/INBOX/** and not id:orig-1@girav.de and not id:rechnung-1@example.org")))
    nested_id, nested_pfad = nested.messageid, str(nested.path)
teile = senden._teile(email.message_from_binary_file(open(nested_pfad, "rb"), policy=email.policy.default))
idx = [i for i, t in enumerate(teile) if t.get_content_type() == "message/rfc822"]
ok(idx, f"Testmail hat eine angehängte Mail ({[t.get_content_type() for t in teile]})")
r = post({"von": "j.heintz.90@gmail.com", "an": "c@d.de", "text": "x", "art": "weiterleiten", "ref": nested_id, "weiter": idx[:1]})
at = list(letzte_mail().iter_attachments())
ok(r.status_code == 200 and at and at[0].get_content_type() == "message/rfc822" and at[0].get_content()["Subject"],
   f"angehängte Mail weitergeleitet mit Inhalt ({r.get_json()}, {[a.get_content_type() for a in at]})")

print("Fehler")
n_vor_fehlern = len(gesendet())
(tmp / "modus").write_text("fehler")
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x"})
ok(r.status_code == 502 and "authentication failed" in r.get_json()["fehler"], f"msmtp-Fehler → 502 mit Meldung ({r.get_json()})")
(tmp / "modus").write_text("haengt")
senden.TIMEOUT = 2
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x"})
ok(r.status_code == 502 and "Status unklar" in r.get_json()["fehler"], "Timeout → 502 „Status unklar“, kein Hängen")
ok(len(gesendet()) == n_vor_fehlern, "bei Fehlern nichts abgelegt")
r = post({"von": "j.heintz.90@gmail.com", "an": "a@b.de", "text": "x", "ref": "gibtsnicht@x"})
ok(r.status_code == 400, "unbekannte Bezugs-Mail → 400")

print("Schalter")
os.environ["CASA_SENDEN"] = "0"
c2 = casa_app.create_app().test_client()
ok(c2.post("/casa/api/senden", json={}, headers=H).status_code == 403, "CASA_SENDEN=0 → 403")
ok(c2.get("/casa/api/meta").get_json()["senden"] is False, "meta: senden aus")

print("\nalles grün" if not fehler else f"\n{len(fehler)} FEHLER")
sys.exit(1 if fehler else 0)
