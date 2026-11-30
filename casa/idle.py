"""casa: Schnellspur für neue Mail per IMAP IDLE (Login-Codes sollen so schnell da sein wie bei Gmail).

Je Konto bleibt eine Verbindung zum Posteingang offen (EXAMINE, nur lesend). Meldet der Server
neue Post, holt `mbsync --pull-new <konto>:INBOX` nur die neuen Mails (ändert nichts auf dem
Server), danach indexiert `notmuch new` samt Hooks. Der volle Abgleich (mbsync.timer) bleibt.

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


def notmuch_new() -> None:
    SPERRE.parent.mkdir(parents=True, exist_ok=True)
    with SPERRE.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        r = subprocess.run(NOTMUCH, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, text=True, timeout=600)
    if r.returncode:
        log(f"notmuch new: rc={r.returncode} {r.stderr[-300:]}")


def abholen(kanal: str) -> bool:
    """Nur neue Mails des Posteingangs holen, dann indexieren."""
    start = time.monotonic()
    for _ in range(GESPERRT_VERSUCHE):
        r = subprocess.run(MBSYNC + ["--pull-new", f"{kanal}:INBOX"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=600)
        if r.returncode == 0 or "locked" not in r.stderr:
            break
        time.sleep(GESPERRT_PAUSE)
    if r.returncode:
        log(f"{kanal}: mbsync rc={r.returncode} {r.stderr[-300:]}")
    geholt = time.monotonic() - start
    notmuch_new()   # auch nach Fehler: der volle Abgleich kann die Mail schon geladen haben
    log(f"{kanal}: geholt nach {geholt:.1f} s, indexiert nach {time.monotonic() - start:.1f} s")
    return r.returncode == 0


class Holer(threading.Thread):
    """Ein Abholer je Konto: Meldungen während eines Laufs ergeben genau einen weiteren."""

    def __init__(self, kanal: str):
        super().__init__(daemon=True)
        self.kanal, self.anstehend = kanal, threading.Event()

    def run(self):
        while True:
            self.anstehend.wait()
            self.anstehend.clear()
            try:
                abholen(self.kanal)
            except Exception as e:
                log(f"{self.kanal}: abholen: {e}")


def lauschen(kanal: str, konto: dict, holer: Holer) -> None:
    pause = 5
    while True:
        imap = None
        try:
            r = subprocess.run(konto["passcmd"], shell=True, capture_output=True, text=True, timeout=60)
            if r.returncode:
                raise RuntimeError(f"PassCmd rc={r.returncode}")
            imap = Imap(konto)
            imap.anmelden(konto["user"], r.stdout.split("\n")[0])
            log(f"{kanal}: verbunden")
            holer.anstehend.set()                   # was während der Lücke kam
            pause = 5
            while True:
                if imap.warte_auf_neue(ERNEUERN):
                    holer.anstehend.set()
        except Exception as e:
            log(f"{kanal}: {e} – neuer Versuch in {pause} s")
        finally:
            if imap:
                imap.schliessen()
        time.sleep(pause)
        pause = min(pause * 2, 300)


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
    for f in faeden:
        f.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
