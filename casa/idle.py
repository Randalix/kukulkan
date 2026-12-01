"""casa: Schnellspur für neue Mail per IMAP IDLE (Login-Codes sollen so schnell da sein wie bei Gmail).

Je Konto bleibt eine Verbindung zum Posteingang offen (EXAMINE, nur lesend). Meldet der Server
neue Post, holt `mbsync --pull-new <konto>:INBOX` nur die neuen Mails (ändert nichts auf dem
Server), danach indexiert `notmuch new` samt Hooks. Der volle Abgleich (mbsync.timer) bleibt.

Gmail meldet neue Mail per IDLE oft erst nach 5–30 s, obwohl sie nach ~5 s abrufbar ist (gemessen 01.12.).
Deshalb schaut für `CASA_NACHSCHAUEN_KONTEN` (Standard: Gmail) zusätzlich alle `CASA_NACHSCHAUEN_TAKT` s
(5) eine zweite, nur lesende Verbindung nach: steigt UIDNEXT des Posteingangs, wird wie bei IDLE geholt.
Fehler verdoppeln den Abstand bis `CASA_NACHSCHAUEN_MAX` (300 s), der nächste Erfolg setzt ihn zurück.

Konten: Kanäle aus ~/.mbsyncrc mit eigenem Posteingang (Zugang über deren PassCmd, nie geloggt).
`notmuch new` läuft unter derselben Sperre wie in ~/bin/refresh_mail (CASA_NOTMUCH_SPERRE).
Aufruf: python idle.py      Dienst: casa/deploy/casa-idle.service
"""
import fcntl
import os
import re
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

MBSYNCRC = Path(os.getenv("CASA_MBSYNCRC", str(Path.home() / ".mbsyncrc")))
KONTEN = os.getenv("CASA_IDLE_KONTEN", "j.heintz.90@gmail.com johannes@riotpixels.de").split()
MBSYNC = shlex.split(os.getenv("CASA_MBSYNC", "/usr/bin/mbsync"))
NOTMUCH = shlex.split(os.getenv("CASA_NOTMUCH_NEW", "/usr/bin/notmuch new"))
SPERRE = Path(os.getenv("CASA_NOTMUCH_SPERRE", str(Path.home() / ".cache/notmuch-new.lock")))
ERNEUERN = int(os.getenv("CASA_IDLE_ERNEUERN", "540"))     # IDLE alle 9 min neu (tote Verbindung fällt auf)
GESPERRT_PAUSE = float(os.getenv("CASA_IDLE_PAUSE", "3"))  # voller Abgleich hält den Posteingang: warten
GESPERRT_VERSUCHE = 100
NACHSCHAUEN_KONTEN = os.getenv("CASA_NACHSCHAUEN_KONTEN", "j.heintz.90@gmail.com").split()
NACHSCHAUEN_TAKT = float(os.getenv("CASA_NACHSCHAUEN_TAKT", "5"))
NACHSCHAUEN_MAX = float(os.getenv("CASA_NACHSCHAUEN_MAX", "300"))


def log(text: str) -> None:
    print(text, flush=True)


def konten(text: str, namen: list) -> dict:
    """IMAPStore-Blöcke aus der mbsyncrc → {kanal: {host, port, user, passcmd, tls}}."""
    stores, aktuell = {}, None
    for zeile in text.splitlines():
        teile = zeile.strip().split(None, 1)
        if not teile:
            aktuell = None
        elif teile[0] == "IMAPStore":
            aktuell = stores.setdefault(teile[1].removesuffix("-remote"), {"port": 993, "tls": True})
        elif aktuell is not None and len(teile) == 2:
            wert = teile[1].strip()
            if wert.startswith('"') and wert.endswith('"'):
                wert = wert[1:-1]
            if teile[0] == "Host":
                aktuell["host"] = wert
            elif teile[0] == "Port":
                aktuell["port"] = int(wert)
            elif teile[0] == "User":
                aktuell["user"] = wert
            elif teile[0] == "PassCmd":
                aktuell["passcmd"] = wert.removeprefix("+")
            elif teile[0] == "TLSType" and wert == "None":
                aktuell["tls"] = False
    return {n: stores[n] for n in namen if n in stores}


class Imap:
    """Das Nötigste für IDLE (imaplib kann es erst ab Python 3.14)."""

    def __init__(self, konto: dict):
        s = socket.create_connection((konto["host"], konto["port"]), timeout=30)
        if konto["tls"]:
            s = ssl.create_default_context().wrap_socket(s, server_hostname=konto["host"])
        s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.sock, self.puffer, self.nr = s, b"", 0
        self.zeile(30)

    def zeile(self, warten: float):
        """Nächste Antwortzeile; None, wenn in `warten` Sekunden keine kommt."""
        ende = time.monotonic() + warten
        while b"\r\n" not in self.puffer:
            rest = ende - time.monotonic()
            if rest <= 0:
                return None
            self.sock.settimeout(rest)
            try:
                neu = self.sock.recv(4096)
            except TimeoutError:
                return None
            if not neu:
                raise ConnectionError("Verbindung geschlossen")
            self.puffer += neu
        z, self.puffer = self.puffer.split(b"\r\n", 1)
        return z.decode("utf-8", "replace")

    def sende(self, text: str) -> None:
        self.sock.settimeout(30)
        self.sock.sendall(text.encode() + b"\r\n")

    def bis_fertig(self, marke: str) -> list:
        zeilen = []
        while True:
            z = self.zeile(60)
            if z is None:
                raise ConnectionError("keine Antwort")
            if z.startswith(marke + " "):
                if not z.startswith(marke + " OK"):
                    raise ConnectionError(f"abgelehnt: {z[:120]}")
                return zeilen
            zeilen.append(z)

    def befehl(self, text: str) -> list:
        self.nr += 1
        self.sende(f"a{self.nr} {text}")
        return self.bis_fertig(f"a{self.nr}")

    def anmelden(self, user: str, passwort: str) -> None:
        q = lambda t: '"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"'
        self.befehl(f"LOGIN {q(user)} {q(passwort)}")
        self.befehl("EXAMINE INBOX")

    def warte_auf_neue(self, dauer: float) -> bool:
        """Eine IDLE-Runde: True, sobald der Server neue Mail meldet (EXISTS), sonst nach `dauer` False."""
        self.nr += 1
        marke = f"a{self.nr}"
        self.sende(f"{marke} IDLE")
        neu = False
        while True:                                 # bis „+ idling“ (EXISTS kann davor kommen)
            z = self.zeile(60)
            if z is None or z.startswith(marke + " "):
                raise ConnectionError(f"IDLE nicht möglich: {z}")
            if z.startswith("+"):
                break
            neu = neu or bool(re.match(r"\* \d+ EXISTS", z))
        ende = time.monotonic() + dauer
        while not neu:
            z = self.zeile(ende - time.monotonic())
            if z is None:
                break
            if z.startswith("* BYE"):
                raise ConnectionError(z[:120])
            neu = bool(re.match(r"\* \d+ EXISTS", z))
        self.sende("DONE")
        rest = self.bis_fertig(marke)               # stirbt die Verbindung unbemerkt, fällt es hier auf
        return neu or any(re.match(r"\* \d+ EXISTS", z) for z in rest)

    def schliessen(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def notmuch_new() -> float:
    """`notmuch new` unter der gemeinsamen Sperre; gibt zurück, wie lange auf die Sperre gewartet wurde."""
    SPERRE.parent.mkdir(parents=True, exist_ok=True)
    with SPERRE.open("a") as f:
        t = time.monotonic()
        fcntl.flock(f, fcntl.LOCK_EX)
        gewartet = time.monotonic() - t
        r = subprocess.run(NOTMUCH, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, text=True, timeout=600)
    if r.returncode:
        log(f"notmuch new: rc={r.returncode} {r.stderr[-300:]}")
    return gewartet


def abholen(kanal: str, grund: str = "") -> bool:
    """Nur neue Mails des Posteingangs holen, dann indexieren. Das Log trennt Warten und Arbeit."""
    start = time.monotonic()
    gesperrt = 0.0
    for _ in range(GESPERRT_VERSUCHE):
        versuch = time.monotonic()
        r = subprocess.run(MBSYNC + ["--pull-new", f"{kanal}:INBOX"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=600)
        if r.returncode == 0 or "locked" not in r.stderr:
            break
        time.sleep(GESPERRT_PAUSE)
        gesperrt += time.monotonic() - versuch
    if r.returncode:
        log(f"{kanal}: mbsync rc={r.returncode} {r.stderr[-300:]}")
    geholt = time.monotonic() - start
    gewartet = notmuch_new()   # auch nach Fehler: der volle Abgleich kann die Mail schon geladen haben
    log(f"{kanal}: geholt nach {geholt:.1f} s (davon mbsync gesperrt {gesperrt:.1f} s), "
        f"notmuch-Sperre {gewartet:.1f} s, indexiert nach {time.monotonic() - start:.1f} s"
        + (f" [{grund}]" if grund else ""))
    return r.returncode == 0


class Holer(threading.Thread):
    """Ein Abholer je Konto: Meldungen während eines Laufs ergeben genau einen weiteren."""

    def __init__(self, kanal: str):
        super().__init__(daemon=True)
        self.kanal, self.anstehend, self.grund, self._sperre = kanal, threading.Event(), "", threading.Lock()

    def melden(self, grund: str) -> None:
        with self._sperre:
            self.grund = self.grund or grund
            self.anstehend.set()

    def run(self):
        while True:
            self.anstehend.wait()
            with self._sperre:
                self.anstehend.clear()
                grund, self.grund = self.grund, ""
            try:
                abholen(self.kanal, grund)
            except Exception as e:
                log(f"{self.kanal}: abholen: {e}")


def passwort(konto: dict) -> str:
    r = subprocess.run(konto["passcmd"], shell=True, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"PassCmd rc={r.returncode}")
    return r.stdout.split("\n")[0]


def lauschen(kanal: str, konto: dict, holer: Holer) -> None:
    pause = 5
    while True:
        imap = None
        try:
            imap = Imap(konto)
            imap.anmelden(konto["user"], passwort(konto))
            log(f"{kanal}: verbunden")
            holer.melden("verbunden")               # was während der Lücke kam
            pause = 5
            while True:
                if imap.warte_auf_neue(ERNEUERN):
                    holer.melden("idle")
        except Exception as e:
            log(f"{kanal}: {e} – neuer Versuch in {pause} s")
        finally:
            if imap:
                imap.schliessen()
        time.sleep(pause)
        pause = min(pause * 2, 300)


def uidnext(imap: Imap) -> int:
    for z in imap.befehl("STATUS INBOX (UIDNEXT)"):
        m = re.search(r"UIDNEXT (\d+)", z)
        if m:
            return int(m.group(1))
    raise ConnectionError("kein UIDNEXT in der Antwort")


def nachschauen(kanal: str, konto: dict, holer: Holer) -> None:
    """Zweite, nur lesende Verbindung: alle NACHSCHAUEN_TAKT s UIDNEXT des Posteingangs vergleichen."""
    abstand, letzte = NACHSCHAUEN_TAKT, None
    while True:
        imap = None
        try:
            imap = Imap(konto)
            imap.anmelden(konto["user"], passwort(konto))   # EXAMINE: nur lesend
            seit = time.monotonic()
            while True:
                n = uidnext(imap)
                if letzte is not None and n > letzte:
                    holer.melden("nachschauen")
                letzte = n
                if time.monotonic() - seit >= 3 * NACHSCHAUEN_TAKT:
                    abstand = NACHSCHAUEN_TAKT              # Verbindung hält: Abstand zurück (sonst Dauer-Anmelden)
                time.sleep(NACHSCHAUEN_TAKT)
        except Exception as e:
            log(f"{kanal}: nachschauen: {e} – neuer Versuch in {abstand:.1f} s")
        finally:
            if imap:
                imap.schliessen()
        time.sleep(abstand)
        abstand = min(abstand * 2, NACHSCHAUEN_MAX)


def main() -> int:
    gefunden = konten(MBSYNCRC.read_text(), KONTEN)
    if not gefunden:
        log("keine Konten in der mbsyncrc gefunden")
        return 1
    faeden = []
    for kanal, konto in gefunden.items():
        holer = Holer(kanal)
        holer.start()
        faeden.append(threading.Thread(target=lauschen, args=(kanal, konto, holer), daemon=True))
        faeden[-1].start()
        if kanal in NACHSCHAUEN_KONTEN and NACHSCHAUEN_TAKT > 0:
            faeden.append(threading.Thread(target=nachschauen, args=(kanal, konto, holer), daemon=True))
            faeden[-1].start()
    for f in faeden:
        f.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
