#!/usr/bin/python3
"""Test casa/idle.py gegen einen nachgebauten IMAP-Server; mbsync und notmuch sind Attrappen."""
import os, socket, subprocess, sys, tempfile, threading, time
from pathlib import Path

CASA = Path(__file__).resolve().parents[1]
tmp = Path(tempfile.mkdtemp(prefix='casa-idle.'))
fehler = []
def ok(b, was):
    print(('  ok   ' if b else '  FAIL ') + was)
    if not b: fehler.append(was)

# mbsync-Attrappe: die ersten beiden Aufrufe melden „gesperrt“ (voller Abgleich läuft)
(tmp / 'mbsync').write_text(f'#!/bin/sh\necho "$@" >> {tmp}/mbsync.log\n'
                            f'[ $(wc -l < {tmp}/mbsync.log) -le 2 ] && {{ echo "Error: channel is locked" >&2; exit 1; }}\nexit 0\n')
(tmp / 'notmuch').write_text(f'#!/bin/sh\necho new >> {tmp}/notmuch.log\n')
for n in ('mbsync', 'notmuch'): (tmp / n).chmod(0o755)

srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen()
befehle, melden, trennen = [], threading.Event(), threading.Event()
uid, status_fehler, ohne_uidnext = [100], threading.Event(), threading.Event()
def bedienen(c):
    f = c.makefile('rb'); sag = lambda t: c.sendall(t.encode() + b'\r\n')
    sag('* OK fake')
    while True:
        z = f.readline().decode().strip()
        if not z: return
        marke, rest = z.split(' ', 1); befehle.append(rest)
        if rest.startswith('STATUS'):
            if status_fehler.is_set(): sag(f'{marke} NO nicht jetzt')
            elif ohne_uidnext.is_set(): sag('* STATUS INBOX (MESSAGES 3)'); sag(f'{marke} OK')
            else: sag(f'* STATUS INBOX (UIDNEXT {uid[0]})'); sag(f'{marke} OK')
            continue
        if rest != 'IDLE': sag(f'{marke} OK'); continue
        sag('+ idling'); c.settimeout(0.05); puffer = b''
        while b'DONE\r\n' not in puffer:
            if melden.is_set(): melden.clear(); sag('* 7 EXISTS')
            if trennen.is_set(): trennen.clear(); c.shutdown(socket.SHUT_RDWR); return
            try:
                d = c.recv(100)
                if not d: return
                puffer += d
            except TimeoutError: pass
        c.settimeout(None); befehle.append('DONE'); sag(f'{marke} OK')
def annehmen():
    while True:
        c, _ = srv.accept()
        threading.Thread(target=bedienen, args=(c,), daemon=True).start()
threading.Thread(target=annehmen, daemon=True).start()

rc = tmp / 'mbsyncrc'
(tmp / 'pw').write_text('ge"heim\n')
rc.write_text(f'IMAPStore a@x.example-remote\nHost 127.0.0.1\nPort {srv.getsockname()[1]}\nUser a@x.example\n'
              f'PassCmd "+cat {tmp}/pw"\nTLSType None\n\nChannel a@x.example\nFar :a@x.example-remote:\n')
env = dict(os.environ, HOME=str(tmp), CASA_MBSYNCRC=str(rc), CASA_IDLE_KONTEN='a@x.example fehlt@x.example',
           CASA_MBSYNC=str(tmp / 'mbsync'), CASA_NOTMUCH_NEW=str(tmp / 'notmuch'), CASA_NOTMUCH_SPERRE=str(tmp / 'sperre'),
           CASA_IDLE_ERNEUERN='2', CASA_IDLE_PAUSE='0.1',
           CASA_NACHSCHAUEN_KONTEN='a@x.example', CASA_NACHSCHAUEN_TAKT='0.3', CASA_NACHSCHAUEN_MAX='1.2')
logdatei = open(tmp / 'aus.log', 'w')
p = subprocess.Popen([sys.executable, '-u', str(CASA / 'idle.py')], env=env, stdout=logdatei, stderr=subprocess.STDOUT, text=True)
zeilen = lambda n: (tmp / n).read_text().splitlines() if (tmp / n).exists() else []
def bis(bed, s=8):
    ende = time.time() + s
    while time.time() < ende:
        if bed(): return True
        time.sleep(0.05)
    return False
try:
    ok(bis(lambda: len(zeilen('notmuch.log')) == 1), 'nach dem Verbinden: einmal nachholen und indexieren')
    ok(zeilen('mbsync.log') == ['--pull-new a@x.example:INBOX'] * 3, f'nur neue Mails des Posteingangs, bei Sperre erneut ({zeilen("mbsync.log")})')
    ok(befehle.count('LOGIN "a@x.example" "ge\\"heim"') == 2 and befehle.count('EXAMINE INBOX') == 2, 'beide Verbindungen: Anmeldung maskiert, Posteingang nur lesend')
    ok(bis(lambda: befehle.count('IDLE') >= 2) and len(zeilen('notmuch.log')) == 1, 'IDLE wird erneuert, ohne abzuholen')
    t0 = time.time(); melden.set()
    ok(bis(lambda: len(zeilen('notmuch.log')) == 2, 3), f'EXISTS → sofort abholen ({time.time() - t0:.2f} s)')
    n = befehle.count('EXAMINE INBOX'); trennen.set()
    ok(bis(lambda: befehle.count('EXAMINE INBOX') == n + 1 and len(zeilen('notmuch.log')) == 3, 12), 'Abbruch → neu verbinden und nachholen')
    # Nachschauen (zweite Verbindung): neue UID ohne EXISTS-Meldung genügt
    n = len(zeilen('notmuch.log')); t0 = time.time(); uid[0] += 1
    ok(bis(lambda: len(zeilen('notmuch.log')) == n + 1, 3), f'UIDNEXT steigt (ohne IDLE-Meldung) → abholen ({time.time() - t0:.2f} s)')
    time.sleep(1)
    ok(len(zeilen('notmuch.log')) == n + 1, 'unveränderte UIDNEXT → kein weiterer Abruf')
    # Fehler: Abstand verdoppelt sich bis zur Grenze, nach der Erholung wird Verpasstes nachgeholt
    status_fehler.set(); uid[0] += 1
    ok(bis(lambda: (tmp / 'aus.log').read_text().count('nachschauen:') >= 4, 12), 'Fehler → Wiederholung mit wachsendem Abstand')
    abstaende = [float(x) for x in __import__('re').findall(r'nachschauen: .* neuer Versuch in ([\d.]+) s', (tmp / 'aus.log').read_text())]
    ok(abstaende[:4] == [0.3, 0.6, 1.2, 1.2], f'Abstände 0,3 → 0,6 → 1,2 (Grenze) ({abstaende[:4]})')
    status_fehler.clear()
    ok(bis(lambda: len(zeilen('notmuch.log')) == n + 2, 8), 'nach der Erholung: die in der Lücke gekommene Mail wird geholt')
    # Abstand springt nach einer haltenden Verbindung (>= 3 Takte) auf den Takt zurück; fallende UIDNEXT löst nichts aus
    n = len(zeilen('notmuch.log')); uid[0] -= 5; time.sleep(1.5)
    ok(len(zeilen('notmuch.log')) == n, 'fallende UIDNEXT (UIDVALIDITY-Wechsel) → kein Abruf')
    uid[0] += 6
    ok(bis(lambda: len(zeilen('notmuch.log')) == n + 1, 3), 'danach steigende UIDNEXT → wieder Abruf')
    ohne_uidnext.set(); vor = (tmp / 'aus.log').read_text().count('nachschauen:')
    ok(bis(lambda: (tmp / 'aus.log').read_text().count('kein UIDNEXT') >= 1, 5), 'Antwort ohne UIDNEXT → Fehler geloggt, nicht stillschweigend')
    ohne_uidnext.clear(); time.sleep(3)
    spaeter = [float(x) for x in __import__('re').findall(r'nachschauen: .* neuer Versuch in ([\d.]+) s', (tmp / 'aus.log').read_text())]
    ok(spaeter[-1] <= 1.2, f'Abstand bleibt unter der Grenze ({spaeter[-3:]})')
    grund = __import__('re').findall(r'indexiert nach [\d.]+ s \[(\w+)\]', (tmp / 'aus.log').read_text())
    ok({'verbunden', 'idle', 'nachschauen'} <= set(grund), f'Log nennt den Auslöser ({sorted(set(grund))})')
    ok('mbsync gesperrt' in (tmp / 'aus.log').read_text() and 'notmuch-Sperre' in (tmp / 'aus.log').read_text(), 'Log trennt Sperre, Holen und Indexieren')
    erlaubt = ('LOGIN ', 'EXAMINE INBOX', 'STATUS INBOX (UIDNEXT)', 'IDLE', 'DONE')
    ok(all(b.startswith(erlaubt) for b in befehle), f'nur lesende Befehle ({sorted({b.split()[0] for b in befehle})})')
finally:
    p.terminate(); p.wait(timeout=5); logdatei.close(); aus = (tmp / 'aus.log').read_text()
ok('heim' not in aus, 'Passwort steht nie im Log')
print(f'\n{"FEHLER: " + str(len(fehler)) + chr(10) + aus if fehler else "alles grün"}')
sys.exit(1 if fehler else 0)
