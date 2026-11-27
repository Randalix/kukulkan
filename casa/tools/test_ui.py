#!/usr/bin/python3
"""UI-Test der Casa-Oberfläche gegen die Test-Mails von kukulkan (nie das echte Postfach).

Aufruf:  casa/tools/test_ui.py                 Test
         casa/tools/test_ui.py --bilder DIR    zusätzlich Screenshots (Testdaten)
Braucht: .venv (casa/tools/setup-venv.sh), /usr/bin/chromium, python3-playwright.
"""
import argparse, os, shutil, socket, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.request import urlopen
from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[2]
CASA_CSS = Path('/mnt/raid1/landing_page')          # casa.css / casa.js wie auf der Startseite

ap = argparse.ArgumentParser(); ap.add_argument('--bilder'); a = ap.parse_args()
bilder = Path(a.bilder) if a.bilder else None
if bilder: bilder.mkdir(parents=True, exist_ok=True)

# Test-Maildir kopieren und indexieren, isoliert von ~/.config/notmuch (Hooks!)
tmp = Path(tempfile.mkdtemp(prefix='casa-mail-ui.'))
mails = tmp / 'mails'
shutil.copytree(REPO / 'server/test/mails', mails, ignore=shutil.ignore_patterns('.notmuch', '.notmuch-config'))
(tmp / 'xdg').mkdir()
conf = tmp / 'notmuch-config'
conf.write_text(f'[database]\npath={mails}\n[search]\nexclude_tags=deleted\n[new]\ntags=unread;inbox\n')
env = dict(os.environ, NOTMUCH_CONFIG=str(conf), XDG_CONFIG_HOME=str(tmp / 'xdg'), HOME=str(tmp))
subprocess.run(['notmuch', 'new', '--quiet'], env=env, check=True)

s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
srv = subprocess.Popen([str(REPO / '.venv/bin/python'), str(REPO / 'casa/app.py'), '--port', str(port)],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
basis = f'http://127.0.0.1:{port}/'
for _ in range(40):
    try: urlopen(basis + 'casa/api/meta', timeout=1); break
    except Exception: time.sleep(0.25)

fehler = []
def ok(b, was):
    print(('  ok   ' if b else '  FAIL ') + was)
    if not b: fehler.append(was)

def casa_dateien(route):
    name = route.request.url.split('/')[-1].split('?')[0]
    route.fulfill(path=str(CASA_CSS / name))

def neue_seite(b, w, h):
    p = b.new_page(viewport={'width': w, 'height': h}, device_scale_factor=2)
    p.route('https://casapicante.duckdns.org/casa.*', casa_dateien)
    p.jsfehler = []
    p.on('pageerror', lambda e: p.jsfehler.append(str(e)))
    p.goto(basis); p.wait_for_selector('.thr')
    return p

try:
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path='/usr/bin/chromium', args=['--no-sandbox'])

        print('Breit (1440×900)')
        p = neue_seite(b, 1440, 900)
        ok(p.locator('#liste').is_visible() and p.locator('#mail').is_visible() and p.locator('#ki').is_visible(), 'drei Spalten sichtbar')
        ok(p.locator('.thr').count() > 3, f'Thread-Liste gefüllt ({p.locator(".thr").count()})')
        ok(p.locator('#nurlesen').is_visible(), 'Hinweis „nur lesen“ sichtbar')
        ok(p.locator('#suchen .chip[aria-pressed="true"]').inner_text().startswith('Posteingang'), 'Posteingang aktiv')
        p.locator('.thr').first.click(); p.wait_for_selector('.msg[open] .inhalt > *')
        ok(p.locator('#mail-titel').inner_text() != 'Keine Mail gewählt', 'Unterhaltung geöffnet')
        ok(p.locator('.thr[aria-current="true"]').count() == 1, 'gewählte Zeile markiert')
        ok('✉' in p.locator('#ki-kontext').inner_text(), 'Assistent kennt den Kontext')
        if bilder: p.screenshot(path=str(bilder / 'breit-mail.png'))
        # HTML-Mail: Sandbox-Iframe ohne Skripte
        p.fill('#suche', 'subject:"test mail eml parser"'); p.press('#suche', 'Enter'); time.sleep(0.6)
        html_thr = p.locator('.thr')
        ok(html_thr.count() >= 1, 'Suche findet HTML-Testmail')
        if html_thr.count():
            html_thr.first.click(); p.wait_for_selector('.msg[open]')
            knopf = p.locator('.msg[open] .umschalter .knopf').first
            if knopf.count() and knopf.inner_text() == 'Als HTML': knopf.click()
            fr = p.locator('.msg[open] iframe.htmlrahmen')
            ok(fr.count() == 1, 'HTML-Mail im Iframe')
            if fr.count():
                sb = fr.first.get_attribute('sandbox')
                ok('allow-scripts' not in sb and 'allow-same-origin' not in sb, f'HTML-Iframe ohne Skripte/Origin ({sb})')
                p.wait_for_function("() => document.querySelector('.msg[open] iframe.htmlrahmen').srcdoc.length > 0")
                ok("img-src data: ;" in fr.first.get_attribute('srcdoc') or "img-src data: \"" in fr.first.get_attribute('srcdoc'), 'fremde Bilder blockiert (CSP)')
                if bilder: p.screenshot(path=str(bilder / 'breit-html.png'))
        # Suche
        p.fill('#suche', 'tag:inbox'); p.press('#suche', 'Enter'); p.wait_for_selector('.thr')
        p.keyboard.press('j'); time.sleep(0.4)
        ok(p.locator('.thr[aria-current="true"]').count() == 1, 'Taste j öffnet eine Unterhaltung')
        # Assistent (Platzhalter)
        p.fill('#ki-text', 'Hallo'); p.press('#ki-text', 'Enter'); p.wait_for_selector('.blase.ki')
        ok(p.locator('.blase.ich').last.inner_text() == 'Hallo', 'Assistent: Frage erscheint')
        ok('nicht verbunden' in p.locator('.blase.ki').last.inner_text(), 'Assistent sagt ehrlich: nicht verbunden')
        # Schreiben: Senden gesperrt
        p.click('#antworten'); p.wait_for_selector('#schreiben')
        ok(p.locator('#schreiben button[type="submit"]').is_disabled(), 'Senden im Nur-Lesen-Modus gesperrt')
        ok(p.locator('#schreiben input[name="subject"]').input_value().lower().startswith('re:'), 'Antwort mit Re:-Betreff')
        if bilder: p.screenshot(path=str(bilder / 'breit-antworten.png'))
        ok(not p.jsfehler, f'keine JS-Fehler {p.jsfehler}')

        print('Mittel (1024×768)')
        p = neue_seite(b, 1024, 768)
        ok(not p.locator('#ki').evaluate('e => e.getBoundingClientRect().left < innerWidth'), 'Assistent als Schublade versteckt')
        p.click('#ki-auf'); time.sleep(0.35)
        ok(p.locator('#ki').evaluate('e => e.getBoundingClientRect().left < innerWidth'), 'Schublade geht auf')
        if bilder: p.locator('.thr').first.click(); time.sleep(0.5); p.screenshot(path=str(bilder / 'mittel-schublade.png'))

        print('Handy (412×900)')
        p = neue_seite(b, 412, 900)
        ok(p.locator('#liste').is_visible() and not p.locator('#mail').is_visible(), 'nur Übersicht sichtbar')
        ok(p.locator('#reiter').is_visible(), 'Reiter unten sichtbar')
        if bilder: p.screenshot(path=str(bilder / 'handy-liste.png'))
        p.locator('.thr').first.click(); p.wait_for_selector('.msg[open]')
        ok(p.locator('#mail').is_visible() and not p.locator('#liste').is_visible(), 'Tippen öffnet die Mail-Ansicht')
        if bilder: p.screenshot(path=str(bilder / 'handy-mail.png'))
        p.go_back(); time.sleep(0.3)
        ok(p.locator('#liste').is_visible(), 'Zurück (Browser) führt zur Liste')
        p.click('#reiter [data-ansicht="ki"]'); time.sleep(0.2)
        ok(p.locator('#ki').is_visible() and p.locator('#ki-text').is_visible(), 'Reiter Assistent zeigt den Assistenten')
        if bilder: p.screenshot(path=str(bilder / 'handy-assistent.png'))
        bbox = p.locator('#ki-form').bounding_box(); reiter = p.locator('#reiter').bounding_box()
        ok(bbox['y'] + bbox['height'] <= reiter['y'] + 1, 'Eingabe liegt über den Reitern')
        ok(not p.jsfehler, f'keine JS-Fehler {p.jsfehler}')

        # Sperre schreibender Endpunkte
        code = p.evaluate("fetch('/api/tag/?type=message&id=x&tag=y&op=add').then(r => r.status)")
        ok(code == 403, f'Tag-Endpunkt gesperrt ({code})')
        b.close()
finally:
    srv.terminate(); srv.wait(5)
    shutil.rmtree(tmp, ignore_errors=True)

print(f'\n{"FEHLER: " + str(len(fehler)) if fehler else "alles grün"}')
sys.exit(1 if fehler else 0)
