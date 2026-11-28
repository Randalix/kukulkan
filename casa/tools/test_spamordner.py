#!/mnt/raid1/mail_web/.venv/bin/python
"""Test für casa/spamordner.py an einer Kopie – fasst das echte Postfach nicht an.

„Anbieter“ ist ein zweites Maildir, mbsync gleicht Maildir↔Maildir ab (wie IMAP: Expunge
Both, Create Both). Geprüft wird, dass verschobene Dateien beim nächsten mbsync-Lauf
auf der Anbieter-Seite im Spam-Ordner landen und aus dem Posteingang verschwinden.

Aufruf: casa/tools/test_spamordner.py      (Ende: „alles grün“)
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="casa-spam."))
os.environ["CASA_CONFIG_DIR"] = str(tmp / "casa")
os.environ["NOTMUCH_CONFIG"] = str(tmp / "notmuch-config")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notmuch2  # noqa: E402

import regeln  # noqa: E402
import spamordner as so  # noqa: E402

RIOT, GMAIL = "johannes@riotpixels.de", "j.heintz.90@gmail.com"
near, far = tmp / "near", tmp / "far"
fehler = []


def ok(b, was):
    print(("  ok   " if b else "  FAIL ") + was)
    if not b:
        fehler.append(was)


def mail(box: Path, n: str, betreff: str):
    for s in ("cur", "new", "tmp"):
        (box / s).mkdir(parents=True, exist_ok=True)
    (box / "cur" / f"1700000000.{n}.test:2,").write_text(
        f"From: Absender {n} <a{n}@example.org>\nTo: joe@example.org\nSubject: {betreff}\n"
        f"Message-ID: <{n}@test>\nDate: Mon, 1 Jan 2024 10:00:00 +0000\n\nText {n}\n")


def sh(*a, **kw):
    return subprocess.run(a, check=True, capture_output=True, text=True, **kw).stdout


# Anbieter-Seite: Posteingang + Spam-Ordner je Konto
for konto, (inbox, junk) in so.KONTEN.items():
    for box in (inbox, junk):
        for s in ("cur", "new", "tmp"):
            (far / konto / box / s).mkdir(parents=True, exist_ok=True)
for i in range(1, 7):
    mail(far / RIOT / "INBOX", f"r{i}", f"Riot {i}")
mail(far / RIOT / "Junk", "rj", "Riot schon Junk")
mail(far / GMAIL / "INBOX", "g1", "Gmail 1")
mail(far / GMAIL / "[Google Mail]/Spam", "gj", "Gmail schon Spam")

for k in so.KONTEN:
    (near / k).mkdir(parents=True)
conf = tmp / "mbsyncrc"
conf.write_text("".join(f"""
MaildirStore {k}-far
Path {far / k}/
Inbox {far / k}/INBOX
SubFolders Verbatim

MaildirStore {k}-near
Path {near / k}/
Inbox {near / k}/INBOX
SubFolders Verbatim

Channel {k}
Far :{k}-far:
Near :{k}-near:
Patterns *
Create Both
Expunge Both
SyncState *
""" for k in so.KONTEN))
(tmp / "hooks").mkdir()   # leer: Joes echte Hooks laufen hier nicht
Path(os.environ["NOTMUCH_CONFIG"]).write_text(
    f"[database]\npath={near}\nhook_dir={tmp / 'hooks'}\n[search]\nexclude_tags=deleted;spam\n"
    "[new]\ntags=unread;inbox\n[maildir]\nsynchronize_flags=true\n")


def sync():
    sh("mbsync", "-c", str(conf), "-a")
    sh("notmuch", "new", "--quiet")


def far_hat(konto, box, n):
    return any(f.read_text().find(f"<{n}@test>") >= 0 for s in ("cur", "new") for f in (far / konto / box / s).iterdir())


def near_ort(n):
    sh("notmuch", "new", "--quiet")   # wie im echten Ablauf: Hook, dann notmuch new
    return [str(Path(p).relative_to(near)) for p in sh("notmuch", "search", "--exclude=false", "--output=files", f"id:{n}@test").split("\n") if p]


def tid(n):
    return sh("notmuch", "search", "--exclude=false", "--output=threads", f"id:{n}@test").strip().removeprefix("thread:")


ausgabe = []
lauf = lambda trocken=False, **kw: so.lauf(trocken, ausgabe=ausgabe.append, **kw)

print("Abgleich Anbieter → lokal")
sync()
ok(all(",U=" in p for p in near_ort("r1")), f"mbsync-Dateinamen mit UID ({near_ort('r1')})")
ok(lauf(True) == 0 and ausgabe[-1] == "nichts zu tun", "ohne Spam: nichts zu tun")

print("Spam im Posteingang → Spam-Ordner beim Anbieter (riotpixels)")
vorher_r1 = regeln.aktion([tid("r1")], "spam")
ausgabe.clear(); lauf(True)
ok(len(ausgabe) == 1 and ausgabe[0].startswith("[trocken] verschieben: " + RIOT + "/INBOX/cur/") and "/Junk/cur/" in ausgabe[0],
   f"Trockenlauf zeigt den Umzug ({ausgabe})")
ok(any("INBOX" in p for p in near_ort("r1")), "Trockenlauf ändert nichts")
ok(lauf() == 1, "scharf: eine Datei verschoben")
p = near_ort("r1")
ok(len(p) == 1 and p[0].startswith(RIOT + "/Junk/cur/") and ",U=" not in p[0], f"lokal im Junk, ohne UID ({p})")
sync()
ok(far_hat(RIOT, "Junk", "r1") and not far_hat(RIOT, "INBOX", "r1"), "Anbieter: in Junk, nicht mehr im Posteingang")
ok(",U=" in near_ort("r1")[0], "mbsync hat die neue UID vergeben")
ok("spam" in sh("notmuch", "search", "--exclude=false", "--output=tags", "id:r1@test").split(), "Tags bleiben nach dem Umzug")

print("Rückgängig nach dem Umzug → zurück in den Posteingang")
regeln.rueckgaengig(vorher_r1)
tags = sh("notmuch", "search", "--exclude=false", "--output=tags", "id:r1@test").split()
ok("inbox" in tags and "spam" not in tags and "kein-spam" in tags, f"Rückgängig setzt kein-spam ({tags})")
ok(lauf() == 1 and near_ort("r1")[0].startswith(RIOT + "/INBOX/"), "Hook holt die Datei zurück")
sync()
ok(far_hat(RIOT, "INBOX", "r1") and not far_hat(RIOT, "Junk", "r1"), "Anbieter: wieder im Posteingang")
ok("kein-spam" not in sh("notmuch", "search", "--exclude=false", "--output=tags", "id:r1@test").split(), "Marker kein-spam entfernt")

print("Rückgängig vor dem Umzug: kein Marker")
v = regeln.aktion([tid("r2")], "spam"); regeln.rueckgaengig(v)
tags = sh("notmuch", "search", "--exclude=false", "--output=tags", "id:r2@test").split()
ok("kein-spam" not in tags and "spam" not in tags, f"nur Tags zurück ({tags})")
ausgabe.clear(); lauf(True); ok(ausgabe == ["nichts zu tun"], "danach nichts zu tun")

print("Kein Spam für Mail, die der Anbieter als Spam einsortiert hat (riotpixels)")
regeln.aktion([tid("rj")], "kein_spam")
ok(lauf() == 1 and near_ort("rj")[0].startswith(RIOT + "/INBOX/"), "kein_spam → Posteingang")
sync()
ok(far_hat(RIOT, "INBOX", "rj") and not far_hat(RIOT, "Junk", "rj"), "Anbieter: aus Junk in den Posteingang")

print("Gmail: Ordner mit Klammern und Leerzeichen")
regeln.aktion([tid("g1")], "spam")
ok(lauf() == 1 and near_ort("g1")[0].startswith(GMAIL + "/[Google Mail]/Spam/cur/"), "Gmail-Spam lokal verschoben")
sync()
ok(far_hat(GMAIL, "[Google Mail]/Spam", "g1") and not far_hat(GMAIL, "INBOX", "g1"), "Anbieter: im Gmail-Spam-Ordner")
regeln.aktion([tid("gj")], "spam")
ausgabe.clear(); lauf(True); ok(ausgabe == ["nichts zu tun"], "Spam, der schon im Spam-Ordner liegt: nichts zu tun")

print("Doppelte Datei (Posteingang + Spam-Ordner)")
kopie = next(f for s in ("cur", "new") for f in (near / RIOT / "INBOX" / s).iterdir() if "<r3@test>" in f.read_text())
ziel = near / RIOT / "Junk" / "cur" / "1700000000.r3dup.test:2,S"
ziel.write_bytes(kopie.read_bytes()); sh("notmuch", "new", "--quiet")
regeln.aktion([tid("r3")], "spam")
ausgabe.clear(); lauf(True)
ok(len(ausgabe) == 1 and "entfernen" in ausgabe[0], f"Kopie liegt schon im Ziel → nur aus dem Posteingang entfernen ({ausgabe})")
lauf(); sh("notmuch", "new", "--quiet")
ok(near_ort("r3") == [str(ziel.relative_to(near))], "nur die Junk-Datei bleibt")

print("Grenze pro Lauf")
for n in ("r4", "r5", "r6"):
    regeln.aktion([tid(n)], "spam")
ausgabe.clear()
ok(lauf(max_dateien=2) == 0 and ausgabe[0].startswith("ABBRUCH: 3 Dateien"), f"über der Grenze: Abbruch ({ausgabe[:1]})")
ok(all(near_ort(n)[0].startswith(RIOT + "/INBOX/") for n in ("r4", "r5", "r6")), "nichts verschoben")
ok(lauf() == 3, "mit normaler Grenze: 3 verschoben")

print("Anbieter-Spam gar nicht erst in den Posteingang (regeln.batch)")
mail(far / RIOT / "Junk", "rj2", "neu im Junk"); mail(far / GMAIL / "[Google Mail]/Spam", "gj2", "neu im Gmail-Spam")
mail(far / RIOT / "INBOX", "rd", "Posteingang und Junk"); mail(far / RIOT / "Junk", "rd", "Posteingang und Junk")
sync()
sh("notmuch", "tag", "+new", "--", "id:rj2@test or id:gj2@test or id:rd@test")
(tmp / "batch").write_text(regeln.batch_text([]))
sh("notmuch", "tag", "--batch", f"--input={tmp / 'batch'}")
zeigt = lambda n: sh("notmuch", "search", "--exclude=false", "--output=tags", f"id:{n}@test").split()
ok(all("spam" in zeigt(n) and "inbox" not in zeigt(n) for n in ("rj2", "gj2")), "neu im Spam-Ordner → spam, nicht im Posteingang")
ok("inbox" in zeigt("rd") and "spam" not in zeigt("rd"), "liegt auch im Posteingang → bleibt unangetastet")
ausgabe.clear(); lauf(True)
ok(ausgabe == ["nichts zu tun"], f"Spamordner verschiebt danach nichts ({ausgabe})")

print("Hook-Aufruf")
r = subprocess.run([sys.executable, str(Path(so.__file__)), "--trocken"], capture_output=True, text=True,
                   env={**os.environ, "NOTMUCH_CONFIG": "/nonexistent"})
ok(r.returncode == 0 and "spamordner:" in r.stderr, f"Fehler blockiert notmuch new nicht (rc={r.returncode})")
log = (tmp / "casa/spamordner.log").read_text()
ok(log.count("verschieben:") == 7 and "ABBRUCH" in log, "Log-Datei protokolliert jeden Umzug")

print(f"\n{'FEHLER: ' + str(len(fehler)) if fehler else 'alles grün'}")
sys.exit(1 if fehler else 0)
