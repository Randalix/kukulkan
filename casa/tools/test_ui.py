#!/usr/bin/python3
"""UI-Test der Casa-Oberfläche gegen die Test-Mails von kukulkan (nie das echte Postfach).

Aufruf:  casa/tools/test_ui.py                 Test
         casa/tools/test_ui.py --bilder DIR    zusätzlich Screenshots (Testdaten)
Braucht: .venv (casa/tools/setup-venv.sh), /usr/bin/chromium, python3-playwright.
"""
import argparse, json, os, re, shutil, socket, sqlite3, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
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
conf.write_text(f'[database]\npath={mails}\n[search]\nexclude_tags=deleted;spam\n[new]\ntags=unread;inbox\n')

# Fake-Modell (OpenAI-kompatibel): deterministisch, ohne Hufflepuff
STIL_SLOP = ('ich wäre Ihnen dankbar, wenn Sie mir ein Angebot schicken könnten. Dazu noch ein paar Fragen und Hinweise: '
             'Wir haben das bewusst so berücksichtigt.')
STIL_GUT = 'können Sie mir bis Freitag ein Angebot schicken? Abholen würde ich nächste Woche.'
class FakeLLM(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        d = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        sys_, nutzer = d['messages'][0]['content'], d['messages'][-1]['content']
        if d.get('stream'):
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
            stuecke = ['Fake', '-Antwort', f' (Kontext: {"ja" if "<<<MAIL" in sys_ else "nein"})']
            for t in stuecke:
                self.wfile.write(b'data: ' + json.dumps({'choices': [{'delta': {'content': t}}]}).encode() + b'\n\n')
            self.wfile.write(b'data: [DONE]\n\n'); return
        if d.get('tools'):   # Assistent mit Taskwarrior-Werkzeug (aktionen.agent)
            letzte = d['messages'][-1]
            user = [m['content'] for m in d['messages'] if m['role'] == 'user'][-1]
            if '<<<ENTWURF' in sys_ and 'ENTWURF-TEST' in user:   # Assistent im Entwurf: liefert immer einen Block
                neu = 'KURZ' if '[[MARKIERUNG]]' in sys_ else 'Geschrieben vom Fake'
                if 'STIL-TEST' in user:   # Floskeln → slop-lint findet sie, das Nachbessern (unten) liefert STIL_GUT
                    neu = STIL_SLOP
                msg = {'role': 'assistant', 'content': f'Erledigt.\n\n```entwurf\n{neu}\n```'}
            elif 'Glühbirne' in user and letzte['role'] == 'user':
                msg = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {
                    'name': 'task', 'arguments': json.dumps({'args': ['add', 'project:haus', '--', 'Glühbirne versetzen']})}}]}
            elif 'Glühbirne' in user:
                msg = {'role': 'assistant', 'content': 'Vorschlag: Aufgabe anlegen.\n\n```json\n{"aktionen": [{"typ": "notiz", "datei": "../geheim", "text": "x"}]}\n```'}
            else:
                msg = {'role': 'assistant', 'content': f'Fake-Antwort (Kontext: {"ja" if "<<<MAIL" in sys_ else "nein"})'}
            b = json.dumps({'choices': [{'message': msg}]}).encode()
            self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b); return
        if 'überarbeitest einen Mail-Text' in sys_:   # Nachbessern nach slop-lint (casa/stil.py)
            b = json.dumps({'choices': [{'message': {'content': STIL_GUT}}]}).encode()
            self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b); return
        if 'aktuelle Themen' in sys_:
            out = {'themen': [{'name': 'Notmuch-Liste', 'query': 'subject:notmuch'}, {'name': 'Verboten', 'query': 'tag:inbox'},
                              {'name': 'Leer', 'query': 'from:niemand@nirgends.example'}, {'name': 'Kaputt', 'query': 'from:a) or (*'}]}
        elif 'sortierst' in sys_:
            nrs = re.findall(r'^(\d+) \|', nutzer, re.M)
            out = {n: ('newsletter' if int(n) % 2 == 0 else 'erfunden') for n in nrs}
        else:
            adr = re.search(r'Von: .*?([\w.+-]+@[\w.-]+)', nutzer)
            out = {'name': 'Test-Regel', 'query': f'from:{adr.group(1)}' if adr else 'from:nobody@x',
                   'plus': ['newsletter'], 'minus': ['inbox'], 'erklaerung': 'Fake'}
        b = json.dumps({'choices': [{'message': {'content': json.dumps(out)}}]}).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b)
# Fake-Codeman: ein Case, Worker antwortet nach 0,5 s mit der Frage aus der Auftragsdatei
cm = {'sitz': {}, 'starts': [], 'eingaben': []}
class FakeCodeman(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def ant(self, d):
        b = json.dumps({'success': True, 'data': d}).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        p = self.path.split('?')[0]
        if p == '/api/v1/cases': return self.ant([{'name': 'Shopping', 'location': 'linked-local'}, {'name': 'Familie', 'location': 'linked-local'}, {'name': 'Rezepte', 'location': 'linked-local'}])
        if p == '/api/v1/sessions': return self.ant(list(cm['sitz'].values()))
        if p.endswith('/wait-output'): return self.ant({'wait': {'matched': True}})
        if p.endswith('/last-response'): return self.ant({'text': cm['sitz'][p.split('/')[4]]['_a']})
    def do_POST(self):
        d = json.loads(self.rfile.read(int(self.headers['Content-Length'])) or b'{}'); p = self.path
        if p == '/api/v1/quick-start':
            sid = f'cmsitzung{len(cm["sitz"]) + 1}'; cm['starts'].append(d)
            cm['sitz'][sid] = {'id': sid, 'status': 'idle', 'isWorking': False, 'turnEndedAt': None, '_a': ''}; return self.ant({'sessionId': sid})
        if p.endswith('/input'):
            s_ = cm['sitz'][p.split('/')[4]]; s_.update(status='busy', isWorking=True); cm['eingaben'].append(d)
            datei = Path(d['input'].split(' ')[1]).read_text()
            frage = datei.split('## Frage\n\n')[1].split('\n')[0]
            def fertig():
                time.sleep(0.5); s_.update(status='idle', isWorking=False, turnEndedAt=int(time.time() * 1000),
                                           _a=f'Shopping sagt: {frage} (Kontext: {"ja" if "<<<KONTEXT" in datei else "nein"})')
            threading.Thread(target=fertig, daemon=True).start(); return self.ant({})   # echtes Codeman ohne wait: kein delivered
cmsrv = ThreadingHTTPServer(('127.0.0.1', 0), FakeCodeman)
threading.Thread(target=cmsrv.serve_forever, daemon=True).start()

llm = ThreadingHTTPServer(('127.0.0.1', 0), FakeLLM)
threading.Thread(target=llm.serve_forever, daemon=True).start()

# Fake-msmtp: legt jede Mail als Datei ab, sendet nie echt
(tmp / 'fake_msmtp.py').write_text(f'''import sys, time
from pathlib import Path
d = Path({str(tmp / "gesendet")!r}); d.mkdir(exist_ok=True)
(d / f"{{time.time_ns()}}.eml").write_bytes(" ".join(sys.argv[1:]).encode() + b"\\n" + sys.stdin.buffer.read())
''')
def gesendet(): return sorted((tmp / 'gesendet').glob('*.eml')) if (tmp / 'gesendet').exists() else []

env = dict(os.environ, NOTMUCH_CONFIG=str(conf), XDG_CONFIG_HOME=str(tmp / 'xdg'), HOME=str(tmp),
           CASA_LLM_URL=f'http://127.0.0.1:{llm.server_address[1]}/v1', CASA_CONFIG_DIR=str(tmp / 'casa'),
           CASA_THEMEN_ZEITRAUM='date:1970..', CASA_CODEMAN_URL=f'http://127.0.0.1:{cmsrv.server_address[1]}',
           CASA_CODEMAN_ENV=str(tmp / 'keine-codeman.env'),
           CASA_ABHOLEN=str(tmp / 'abholen.sh'), CASA_ABHOLEN_ABSTAND='3',   # nie echtes mbsync
           # Assistent-Aktionen: eigene Taskwarrior-Datenbank, leeres Wiki, Kalender ins Leere (nie Joes Daten)
           CASA_TASKRC=str(tmp / 'taskrc'), CASA_TASK_SYNC='0', CASA_WIKI=str(tmp / 'wiki'), CASA_KALENDER_API='http://127.0.0.1:9/',
           CASA_MSMTP=f'{sys.executable} {tmp / "fake_msmtp.py"}', CASA_SENDEN_VERZOEGERUNG='2')
(tmp / 'wiki').mkdir(); (tmp / 'task').mkdir(); (tmp / 'taskrc').write_text(f"data.location={tmp / 'task'}\nnews.version=3.4.2\n")
def tw_export():
    r = subprocess.run(['task', f'rc:{tmp / "taskrc"}', 'rc.json.array=1', 'rc.confirmation=0', 'rc.verbose=nothing', 'status:pending', 'export'],
                       capture_output=True, text=True, env=dict(os.environ, HOME=str(tmp)))
    return json.loads(r.stdout or '[]')
(tmp / 'abholen.sh').write_text(f'#!/bin/sh\necho x >> {tmp}/abgeholt\n'); (tmp / 'abholen.sh').chmod(0o755)
(mails / 'cur').mkdir(exist_ok=True)
(mails / 'cur' / 'casa-html-extern:2,').write_text(
    'From: Shop <shop@shop.example>\nTo: joe@example.org\nSubject: Extern HTML\nMessage-ID: <extern@test>\n'
    'Date: Mon, 1 Jan 2024 10:00:00 +0000\nMIME-Version: 1.0\nContent-Type: text/html; charset=utf-8\n\n'
    '<html><head><style>.k{color:red}</style><link rel="stylesheet" href="https://css.example/a.css"></head>'
    '<body><p class="k">Hallo</p><img src="https://bilder.example/logo.png" onerror="alert(1)">'
    '<script>alert(2)</script><form action="https://x.example"><input name="pw"></form>'
    '<iframe src="https://x.example"></iframe><a href="javascript:alert(3)">x</a>'
    '<p>Nackt: https://nackt.example/a?b=1.</p><a href="https://selbst.example/" target="_self">hier</a></body></html>\n')
# Kontakte: gesendet an Bertha (stark), empfangen von Berthold (schwach) und noreply (nie)
from email.utils import formatdate
for i, (von, an) in enumerate([('Joe <joe@example.org>', 'Bertha Beispiel <bertha@beispiel.example>'),
                               ('Berthold Fremd <berthold@fremd.example>', 'joe@example.org'),
                               ('Bernd Shop <noreply@bershop.example>', 'joe@example.org')]):
    (mails / 'cur' / f'casa-kontakt{i}:2,S').write_text(f'From: {von}\nTo: {an}\nSubject: Kontakt {i}\nMessage-ID: <kontakt{i}@test>\n'
                                                     f'Date: {formatdate(localtime=True)}\n\nHallo\n')
subprocess.run(['notmuch', 'new', '--quiet'], env=env, check=True)
subprocess.run(['notmuch', 'tag', '+sent', '--', 'id:kontakt0@test'], env=env, check=True)
subprocess.run(['notmuch', 'tag', '-inbox', '--', 'subject:Kontakt'], env=env, check=True)   # Listen der übrigen Tests unverändert
nm = lambda *a: subprocess.run(['notmuch', *a], env=env, check=True, capture_output=True, text=True).stdout

s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
srv = subprocess.Popen([str(REPO / '.venv/bin/python'), str(REPO / 'casa/app.py'), '--port', str(port)],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
basis = f'http://127.0.0.1:{port}/'
for _ in range(40):
    try: urlopen(basis + 'casa/api/meta', timeout=1); break
    except Exception: time.sleep(0.25)

def such(p, q):
    # wie Joe: aus dem Thread (Übersicht ausgeblendet) erst „/“ → Übersicht mit Suchfeld
    if not p.locator('#suche').is_visible(): p.keyboard.press('/'); time.sleep(0.4)
    p.fill('#suche', q); p.press('#suche', 'Enter'); time.sleep(0.5)

fehler = []
def ok(b, was):
    print(('  ok   ' if b else '  FAIL ') + was)
    if not b: fehler.append(was)

def casa_dateien(route):
    name = route.request.url.split('/')[-1].split('?')[0]
    route.fulfill(path=str(CASA_CSS / name))

def neue_seite(b, w, h, filter=True, stand_takt=0):
    p = b.new_page(viewport={'width': w, 'height': h}, device_scale_factor=2)
    p.add_init_script(f'window.casaStandTakt = {stand_takt}')   # Nachladen nur im eigenen Test
    p.route('https://casapicante.duckdns.org/casa*.{css,js}', casa_dateien)
    p.jsfehler = []
    p.on('pageerror', lambda e: p.jsfehler.append(str(e)))
    p.goto(basis); p.wait_for_selector('.thr')
    if filter and w > 760:   # Desktop: Filterleiste hinter der Lupe aufklappen
        p.click('#such-auf'); p.wait_for_selector('#filter', state='visible')
        p.evaluate('document.activeElement.blur()')   # Lupe setzt den Cursor ins Suchfeld; Tasten-Tests brauchen ihn nicht
    return p

try:
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path='/usr/bin/chromium', args=['--no-sandbox'])

        print('Breit (1440×900)')
        p = neue_seite(b, 1440, 900, filter=False)
        ok(not p.locator('#filter').is_visible() and p.locator('#such-auf').is_visible(), 'Desktop: Filterleiste zu, Lupe oben sichtbar')
        ok(not p.locator('#suche').is_visible() and p.locator('#neu-kopf').is_visible() and not p.locator('#neu').is_visible(), 'Desktop: Suchfeld auch zu, Neue Mail oben (nur ein ✎)')
        p.keyboard.press('/'); time.sleep(0.3)
        ok(p.locator('#suche').is_visible() and p.locator('#filter').is_visible() and p.evaluate('document.activeElement.id') == 'suche', '„/“ öffnet Filterleiste + Suchfeld und springt hinein')
        p.keyboard.press('Escape'); time.sleep(0.3)
        ok(not p.locator('#suche').is_visible() and not p.locator('#filter').is_visible(), 'Esc schließt beides wieder')
        lh = p.locator('.zeile').first.bounding_box()['y']
        if bilder: p.screenshot(path=str(bilder / 'breit-filter-zu.png'))
        p.click('#such-auf'); p.wait_for_selector('#filter', state='visible')
        ok(p.locator('#suche').is_visible() and p.evaluate('document.activeElement.id') == 'suche', 'Lupe zeigt Filterleiste + Suchfeld, Cursor im Feld')
        ok('Alle Mails' in p.get_attribute('#suche', 'placeholder'), 'Suchfeld: „Alle Mails durchsuchen“')
        ok(p.locator('#such-auf').get_attribute('aria-expanded') == 'true' and p.locator('#such-auf').get_attribute('aria-controls') == 'filter', 'Lupe klappt die Filterleiste auf')
        ok(p.locator('.zeile').first.bounding_box()['y'] > lh + 30, f'zu: Liste beginnt höher ({lh:.0f}px)')
        p.locator('#suchen .chip', has_text='Posteingang').click(); p.wait_for_selector('.thr'); time.sleep(0.3)
        p.click('#such-auf'); time.sleep(0.2)
        ok(not p.locator('#filter').is_visible() and 'aktiv' in p.locator('#such-auf').get_attribute('class'), 'zu + andere Ansicht gewählt: Lupe hervorgehoben')
        p.reload(); p.wait_for_selector('.thr'); p.click('#such-auf'); p.wait_for_selector('#filter', state='visible')
        p.reload(); p.wait_for_selector('.thr'); time.sleep(0.3)
        ok(not p.locator('#filter').is_visible() and not p.locator('#suche').is_visible(), 'nach Neuladen wieder zu (Zustand nicht gemerkt)')
        p.click('#such-auf'); p.wait_for_selector('#filter', state='visible'); p.evaluate('document.activeElement.blur()')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.3)
        ok('aktiv' not in p.locator('#such-auf').get_attribute('class'), 'Wichtig: Lupe normal')
        ok(p.evaluate('document.body.dataset.modus') == 'uebersicht' and not p.locator('#mail').is_visible(), 'Start im Übersicht-Modus (Mail-Spalte aus)')
        ok(p.locator('#ki-schiene').is_visible() and p.locator('#ki').bounding_box()['width'] < 70, 'Assistent in der Übersicht eingeklappt')
        lb, vb = p.locator('#liste').bounding_box(), p.locator('#vorschau').bounding_box()
        ok(lb['width'] > 750 and vb['width'] > 450 and vb['x'] > lb['x'] + lb['width'] and vb['height'] > 700,
           f'Spalten: Liste {lb["width"]:.0f}px | Vorschau {vb["width"]:.0f}×{vb["height"]:.0f} | Assistent-Schiene')
        p.wait_for_function("document.querySelector('#vorschau h3')", timeout=5000)
        ok(p.locator('#vorschau h3').inner_text() == p.locator('.thr .betreff').first.inner_text(), 'Vorschau zeigt beim Start die erste Mail')
        hz = [p.locator('.zeile').nth(i).bounding_box()['height'] for i in range(3)]
        ok(max(hz) <= 40, f'Zeilen einzeilig ({hz})')
        ok(p.locator('#filter').bounding_box()['height'] <= 52, f'Filterleiste einzeilig ({p.locator("#filter").bounding_box()["height"]:.0f}px)')
        ok(p.locator('.thr').count() > 3, f'Thread-Liste gefüllt ({p.locator(".thr").count()})')
        ok(p.locator('#nurlesen').is_hidden(), 'Senden an: kein Hinweis „Senden aus“')
        if bilder: p.screenshot(path=str(bilder / 'breit-uebersicht.png'))
        # Startansicht „Wichtig“: Newsletter & Co. ausgeblendet, markiert/ohne Kategorie bleibt
        ok(p.locator('#suchen .chip').first.inner_text().startswith('Wichtig') and p.locator('#suchen .chip[aria-pressed="true"]').inner_text().startswith('Wichtig'), 'Start in „Wichtig“')
        nm('tag', '+newsletter', '--', 'id:extern@test'); nm('tag', '+shopping', '+flagged', '--', 'subject:"Test Edge Cases"')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.5)
        betreffs = p.locator('.thr .betreff').all_inner_texts()
        ok('Extern HTML' not in betreffs and 'Test Edge Cases' in betreffs, f'Wichtig: Newsletter weg, markierte Shopping-Mail bleibt ({len(betreffs)} Zeilen)')
        p.locator('#suchen .chip', has_text='Posteingang').click(); p.wait_for_selector('.thr'); time.sleep(0.5)
        ok('Extern HTML' in p.locator('.thr .betreff').all_inner_texts(), 'Posteingang zeigt weiter alles')
        nm('tag', '-newsletter', '--', 'id:extern@test'); nm('tag', '-shopping', '-flagged', '--', 'subject:"Test Edge Cases"')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.5)
        # Sortieren: Popup, Kategorie von Hand; Zeile fällt aus „Wichtig“, bleibt im Posteingang, kein Assistent
        z = p.locator('.zeile').nth(1); utid = z.get_attribute('data-thread'); n0 = p.locator('.zeile').count()
        utags = lambda: nm('search', '--exclude=false', '--output=tags', f'thread:{utid}').split()
        nm('tag', '+work', '--', f'thread:{utid}')
        z.hover(); z.locator('.aktionen button[aria-label="Sortieren"]').click()
        p.wait_for_selector('#sortieren-dialog[open]')
        ok(p.locator('#sortieren-kats button').count() >= 8 and 'work' in utags() and 'unwichtig' not in utags(), 'Sortieren öffnet das Popup und ändert noch nichts')
        if bilder: p.screenshot(path=str(bilder / 'breit-sortier-popup.png'))
        p.keyboard.press('e'); p.keyboard.press('Escape'); time.sleep(0.4)
        ok(not p.locator('#sortieren-dialog').is_visible() and 'inbox' in utags(), 'Esc schließt; Listen-Kürzel ruhen im Popup')
        p.locator(f'.zeile[data-thread="{utid}"]').hover(); p.locator(f'.zeile[data-thread="{utid}"] .aktionen button[aria-label="Sortieren"]').click()
        p.click('#sortieren-kats button[data-tag="unwichtig"]'); p.wait_for_selector('#toast.offen:has-text("einsortiert")')
        ut = utags()
        ok('unwichtig' in ut and 'inbox' in ut and 'work' not in ut, f'Unwichtig gewählt: alte Kategorie weg, bleibt im Posteingang ({ut})')
        ok(p.locator(f'.zeile[data-thread="{utid}"]').count() == 0 and p.locator('.zeile').count() == n0 - 1, 'Zeile verschwindet aus „Wichtig“')
        ok(p.locator('#karte-regel').count() == 0, 'Assistent bleibt still')
        p.locator('#toast button:has-text("Rückgängig")').click(); p.wait_for_selector(f'.zeile[data-thread="{utid}"]', timeout=5000)
        ok('unwichtig' not in utags() and 'work' in utags(), 'Rückgängig stellt die alte Kategorie her')
        nm('tag', '-work', '--', f'thread:{utid}')
        # Taste „-“ + Ziffer; „✦ Regel“ im Popup ruft den Assistenten
        time.sleep(0.5); p.keyboard.press('j'); utid = p.locator('.zeile.cursor').get_attribute('data-thread'); p.keyboard.press('-')
        p.wait_for_selector('#sortieren-dialog[open]'); p.keyboard.press('1'); p.wait_for_selector('#toast.offen:has-text("Arbeit einsortiert")')
        ok('work' in utags(), 'Tasten „-“ und „1“ sortieren die Zeile am Cursor')
        p.locator('#toast button:has-text("Rückgängig")').click(); time.sleep(0.6)
        p.locator(f'.zeile[data-thread="{utid}"]').hover(); p.locator(f'.zeile[data-thread="{utid}"] .aktionen button[aria-label="Sortieren"]').click()
        p.click('#sortieren-regel'); p.wait_for_selector('#karte-regel', timeout=10000)
        ok(p.locator('#ki').bounding_box()['width'] > 200, '„✦ Regel“ öffnet den Assistenten mit Vorschlag')
        breite_betreff = p.locator('.thr .betreff').first.bounding_box()['width']
        ok(breite_betreff > 150, f'schmale Liste (Assistent offen): Betreff bleibt sichtbar ({breite_betreff:.0f}px)')
        p.click('#ki-klapp'); time.sleep(0.3)
        # Vorschau-Spalte folgt der Maus sofort (vorgeladen), Klick → Lese-Modus (View Transition)
        time.sleep(1)   # Vorladen
        zeiten = []
        for i in (1, 2, 3, 1):
            ziel = p.locator('.thr .betreff').nth(i).inner_text()
            t0 = time.time(); p.locator('.zeile').nth(i).hover()
            p.wait_for_function("t => document.querySelector('#vorschau h3')?.textContent === t", arg=ziel, timeout=5000)
            zeiten.append(round((time.time() - t0) * 1000))
        ok(min(zeiten[1:]) >= 110 and max(zeiten) < 350, f'Vorschau wechselt nach kurzem Verweilen ({zeiten} ms, Delay 120 ms + Playwright)')
        # schnelles Drüberfahren (< Delay) wechselt nicht
        vorher_h3 = p.locator('#vorschau h3').inner_text()
        p.locator('.zeile').nth(4).hover(); time.sleep(0.04); p.locator('.zeile').nth(1).hover(); time.sleep(0.4)
        ok(p.locator('#vorschau h3').inner_text() in (vorher_h3, p.locator('.thr .betreff').nth(1).inner_text()) and p.locator('#vorschau h3').inner_text() != p.locator('.thr .betreff').nth(4).inner_text(), 'Drüberfahren ohne Verweilen wechselt nicht')
        ok(p.locator('#vorschau .htmlrahmen, #vorschau .text').count() == 1, 'Vorschau zeigt den Inhalt')
        if bilder: time.sleep(0.6); p.screenshot(path=str(bilder / 'breit-vorschau.png'))
        p.mouse.move(5, 5); time.sleep(0.3)
        ok(p.locator('#vorschau h3').inner_text() == p.locator('.thr .betreff').nth(1).inner_text(), 'Vorschau bleibt beim Verlassen stehen')
        # Vorschau 1,5 s bewusst gezeigt (Maus/Cursor) = gelesen; die beim Laden gezeigte erste Mail nicht
        erst, dritt = p.locator('.thr').nth(0).get_attribute('data-thread'), p.locator('.thr').nth(3).get_attribute('data-thread')
        nm('tag', '+unread', '--', f'thread:{erst} or thread:{dritt}')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(2.6)
        ok(nm('count', f'thread:{erst} and tag:unread') != '0\n', 'automatisch gezeigte erste Mail bleibt ungelesen')
        p.locator(f'.zeile[data-thread="{dritt}"]').hover(); time.sleep(0.6); p.mouse.move(5, 5); time.sleep(0.3)
        ok(nm('count', f'thread:{dritt} and tag:unread') != '0\n', 'nach 0,9 s Vorschau noch ungelesen')
        time.sleep(1.0)
        ok(nm('count', f'thread:{dritt} and tag:unread') == '0\n', 'nach 1,5 s Vorschau gelesen (auch wenn die Maus weiterzieht)')
        ok(p.locator(f'.thr[data-thread="{dritt}"]').count() == 1, 'Zeile bleibt in der Liste')
        p.locator(f'.zeile[data-thread="{erst}"]').hover(); time.sleep(2.5); p.mouse.move(5, 5)
        ok(nm('count', f'thread:{erst} and tag:unread') == '0\n', 'Drüberfahren über die schon gezeigte Mail zählt dann doch')
        p.locator('.zeile').nth(1).hover(); time.sleep(0.4); p.mouse.move(5, 5); time.sleep(0.3)
        otid = p.locator('.thr').nth(1).get_attribute('data-thread')
        nm('tag', '+unread', '--', f'thread:{otid}')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector(f'.thr[data-thread="{otid}"]'); time.sleep(0.8)   # Liste neu (Seite kennt „ungelesen“)
        p.locator('.thr .betreff').nth(1).click(); p.wait_for_selector('.msg[open]'); time.sleep(0.5)
        ok(p.evaluate('document.body.dataset.modus') == 'lesen' and not p.locator('#vorschau').is_visible(), 'Klick: Übergang in den Lese-Modus')
        ok(nm('count', f'thread:{otid} and tag:unread') == '0\n', 'Öffnen markiert die Unterhaltung als gelesen')
        ok(p.locator(f'.thr[data-thread="{otid}"][aria-current="true"]').count() == 1, 'Zeile bleibt gewählt nach „gelesen“')
        if bilder: p.screenshot(path=str(bilder / 'breit-nach-klick.png'))
        p.keyboard.press('Escape'); time.sleep(0.5)
        ok(p.evaluate('document.body.dataset.modus') == 'uebersicht', 'Esc: zurück zur Übersicht')
        ok(p.locator('#suchen .chip[aria-pressed="true"]').inner_text().startswith('Wichtig'), 'Startansicht „Wichtig“ aktiv')
        p.locator('.thr').first.click(); p.wait_for_selector('.msg[open] .inhalt > *')
        ok(p.locator('#mail-titel').inner_text() != 'Keine Mail gewählt', 'Unterhaltung geöffnet')
        ok(p.locator('.thr[aria-current="true"]').count() == 1, 'gewählte Zeile markiert')
        ok(p.evaluate('document.body.dataset.modus') == 'lesen' and p.locator('#mail').is_visible() and p.locator('#ki-schiene').is_visible(), 'Lese-Modus: Mail offen, Assistent als Schiene')
        mb = p.locator('#mail').bounding_box(); ab = p.locator('#app').bounding_box()
        ok(not p.locator('#liste').is_visible(), 'Lese-Modus: Übersicht ganz ausgeblendet')
        ok(not p.locator('#filter').is_visible() and not p.locator('#kategorien').is_visible() and mb['y'] < 90, f'Lese-Modus: Filter und Tabs aus, Mail beginnt oben ({mb["y"]:.0f}px)')
        ok(mb['width'] <= 990 and abs(mb['x'] + mb['width'] / 2 - 720) < 10, f'Lese-Modus: Thread mittig ({mb["x"]:.0f}+{mb["width"]:.0f})')
        ok('✉' in p.locator('#ki-kontext').text_content(), 'Assistent kennt den Kontext')
        if bilder: p.screenshot(path=str(bilder / 'breit-mail.png'))
        time.sleep(0.6); p.mouse.click(ab['x'] + 6, mb['y'] + 200); time.sleep(0.6)   # erst nach dem View-Transition
        ok(p.evaluate('document.body.dataset.modus') == 'uebersicht' and p.locator('#liste').is_visible(), 'Klick auf den Hintergrund: zurück zur Übersicht')
        p.locator('.thr').first.click(); p.wait_for_selector('.msg[open] .inhalt > *'); time.sleep(0.4)
        p.mouse.click(mb['x'] + 200, mb['y'] + 120); time.sleep(0.4)
        ok(p.evaluate('document.body.dataset.modus') == 'lesen', 'Klick in den Thread bleibt im Thread')
        tb = p.locator('#antwort-text').bounding_box()
        if tb:   # Ziehen aus dem Antwortfeld hinaus auf den Hintergrund: bleibt im Thread
            p.mouse.move(tb['x'] + 20, tb['y'] + tb['height'] / 2); p.mouse.down(); p.mouse.move(ab['x'] + 6, tb['y'] + tb['height'] / 2, steps=5); p.mouse.up(); time.sleep(0.4)
            ok(p.evaluate('document.body.dataset.modus') == 'lesen', 'Ziehen aus dem Antwortfeld nach draußen bleibt im Thread')
            p.evaluate('document.activeElement.blur()')
        else: ok(False, 'Antwortfeld sichtbar für Zieh-Test')
        p.keyboard.press('/'); time.sleep(0.5)
        ok(p.evaluate('document.body.dataset.modus') == 'uebersicht' and p.evaluate('document.activeElement.id') == 'suche', '„/“ aus dem Thread: Übersicht + Suchfeld')
        p.locator('.thr').first.click(); p.wait_for_selector('.msg[open] .inhalt > *'); time.sleep(0.4)
        p.evaluate("suche(zustand.meta.kategorien[0].query)"); time.sleep(0.6)
        ok(p.evaluate('document.body.dataset.modus') == 'uebersicht', 'Filterwechsel aus dem Thread: Übersicht')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); p.locator('.thr').first.click(); p.wait_for_selector('.msg[open] .inhalt > *')
        # HTML-Mail: Sandbox-Iframe ohne Skripte
        such(p, 'subject:"test mail eml parser"'); time.sleep(0.6)
        html_thr = p.locator('.thr')
        ok(html_thr.count() >= 1, 'Suche findet HTML-Testmail')
        if html_thr.count():
            html_thr.first.click(); p.wait_for_selector('.msg[open]')
            knopf = p.locator('.msg[open] summary .umschalt').first
            ok(knopf.count() and knopf.inner_text() == 'Als Text', 'HTML-Mail startet in der HTML-Ansicht, Umschalter in der Kopfzeile')
            fr0 = p.locator('.msg[open] .inhalt').first.bounding_box(); sm = p.locator('.msg[open] summary').first.bounding_box()
            ok(fr0['y'] - (sm['y'] + sm['height']) < 6, 'kein eigener Umschalter-Absatz über dem Inhalt')
            knopf.click(); time.sleep(0.3)
            ok(p.locator('.msg[open] iframe.htmlrahmen').count() == 0 and knopf.inner_text() == 'Als HTML' and p.locator('.msg[open]').count() >= 1, 'Umschalter zeigt Text, Mail bleibt offen')
            knopf.click(); p.wait_for_selector('.msg[open] iframe.htmlrahmen')
            fr = p.locator('.msg[open] iframe.htmlrahmen')
            ok(fr.count() == 1, 'HTML-Mail im Iframe')
            if fr.count():
                sb = fr.first.get_attribute('sandbox')
                ok('allow-same-origin' not in sb, f'HTML-Iframe ohne Same-Origin ({sb})')
                p.wait_for_function("() => document.querySelector('.msg[open] iframe.htmlrahmen').srcdoc.length > 0")
                doc = fr.first.get_attribute('srcdoc')
                ok("img-src data: https: http:" in doc and "style-src 'unsafe-inline' https: http:" in doc, 'externe Bilder und CSS erlaubt (CSP)')
                ok(re.search(r"script-src 'nonce-[0-9a-f]{24}';", doc) and "unsafe-eval" not in doc, 'Skripte nur mit Nonce (Mail-Skripte gesperrt)')
                p.wait_for_function("() => document.querySelector('.msg[open] iframe.htmlrahmen').style.height !== ''", timeout=5000)
                h = fr.first.bounding_box()['height']
                ok(20 < h < 200, f'kurze HTML-Mail: Rahmen schrumpft auf den Inhalt ({h:.0f}px)')
                if bilder: p.screenshot(path=str(bilder / 'breit-html.png'))
        # Suche
        such(p, 'tag:inbox'); p.wait_for_selector('.thr'); p.evaluate('document.activeElement.blur()')
        p.keyboard.press('j'); time.sleep(0.4)
        ok(p.locator('.thr[aria-current="true"]').count() == 1, 'Taste j öffnet eine Unterhaltung')
        p.keyboard.press('Enter'); p.wait_for_selector('.msg[open]'); time.sleep(0.4)   # Suche führt in die Übersicht
        p.click('#ki-schiene'); time.sleep(0.3)
        # Assistent: Chat (gestreamt, mit Kontext der geöffneten Unterhaltung)
        p.fill('#ki-text', 'Hallo'); p.press('#ki-text', 'Enter')
        p.wait_for_function("() => [...document.querySelectorAll('.blase.ki')].pop()?.textContent.includes('Kontext')")
        ok(p.locator('.blase.ich').last.inner_text() == 'Hallo', 'Assistent: Frage erscheint')
        ok(p.locator('.blase.ki').last.inner_text() == 'Fake-Antwort (Kontext: ja)', 'Chat streamt Antwort mit Mail-Kontext')
        # Aktionen auch im Mail-Assistenten: Karte, nur per Klick (Mails sind fremd, kein „Direkt eintragen“)
        p.fill('#ki-text', 'Glühbirne aus dieser Mail als Aufgabe'); p.press('#ki-text', 'Enter')
        p.locator('.blase.ki .karte button:has-text("Übernehmen")').wait_for(timeout=15000)
        ok('```' not in p.locator('.blase.ki').last.inner_text() and p.locator('#direkt-an').count() == 0 and tw_export() == [],
           'Mail-Assistent: Karte statt JSON-Block, kein Direkt-Schalter, nichts ohne Klick')
        p.locator('.blase.ki').last.locator('.karte button:has-text("Übernehmen")').click()
        p.locator('.blase.ki .karte.ok:has-text("Created task")').wait_for(timeout=8000)
        ok(len(tw_export()) == 1, 'Mail-Assistent: Übernehmen legt Aufgabe an')
        if bilder: p.screenshot(path=str(bilder / 'mail-assistent-vorschlag.png'))
        p.evaluate("setModus('uebersicht')"); time.sleep(0.3)   # Tabs gibt es nur in der Übersicht
        ok(p.locator('#kategorien .kat[data-tag]').count() == 9 and p.locator('#kategorien .kat:has-text("Unwichtig")').count() == 1, 'Kategorien als Tab-Leiste (inkl. Unwichtig)')
        ok(p.locator('#kategorien .neu-n').count() == 0, 'Tabs: erster Aufruf zählt ab jetzt, kein Altbestand als neu')
        # Gmail-Prinzip: „N neu“ + neueste Mail seit dem letzten Öffnen der Kategorie
        gs = tmp / 'casa/gesehen.json'; g = json.loads(gs.read_text()); g['work'] = 1; gs.write_text(json.dumps(g))
        nm('tag', '+work', '--', 'id:extern@test')
        p.evaluate('ladeMeta()'); p.wait_for_selector('#kategorien .kat[data-tag="work"] .neu-n')
        tab = p.locator('#kategorien .kat[data-tag="work"]')
        ok(tab.locator('.neu-n').inner_text() == '1 neu' and tab.locator('.neueste').count() == 0 and 'Extern HTML' in (tab.get_attribute('title') or ''), f'Tab mit Neuem: nur Badge, neueste Mail im Tooltip ({tab.inner_text()!r})')
        kh = p.locator('#kategorien').evaluate('e => e.getBoundingClientRect().height')
        ok(kh <= 44, f'Reiter-Leiste einzeilig ({kh:.0f}px, vorher ~56)')
        tab.click(); p.wait_for_selector('.thr'); time.sleep(0.5)
        ok(tab.get_attribute('aria-pressed') == 'true' and tab.locator('.neu-n').count() == 0, 'Öffnen der Kategorie: Badge verschwindet, Tab aktiv')
        ok(json.loads(gs.read_text())['work'] > 1, 'Zeitpunkt auf dem Server gespeichert')
        p.evaluate('ladeMeta()'); time.sleep(0.5)
        ok(tab.locator('.neu-n').count() == 0, 'nach Neuladen weiter leer')
        if bilder: g = json.loads(gs.read_text()); g['work'] = 1; gs.write_text(json.dumps(g)); p.evaluate("suche('tag:inbox')"); p.evaluate('ladeMeta()'); time.sleep(0.6); p.screenshot(path=str(bilder / 'breit-kategorie-tabs.png'), clip={'x': 0, 'y': 0, 'width': 1440, 'height': 260})
        nm('tag', '-work', '--', 'id:extern@test'); p.evaluate('ladeMeta()')
        such(p, 'tag:inbox'); p.wait_for_selector('.thr')
        # Filterleiste oben über volle Breite, Spalten als freistehende Blöcke
        f = p.locator('#filter').bounding_box(); app = p.locator('#app').bounding_box(); li = p.locator('#liste').bounding_box()
        ok(f['width'] > 1440 - 40 and f['y'] + f['height'] <= li['y'], f'Filterleiste oben, volle Breite ({f["width"]:.0f}px)')
        ok(p.locator('#liste').evaluate('e => parseFloat(getComputedStyle(e).borderTopLeftRadius)') >= 12 and
           p.locator('#vorschau').bounding_box()['x'] - (li['x'] + li['width']) >= 10, 'Spalten als abgerundete Blöcke mit Abstand')
        # Themen: automatisch erzeugt, ungültige/leere verworfen, Klick filtert
        p.wait_for_selector('#themen .chip')
        ok(p.locator('#themen .chip').count() == 1, f'Themen geprüft ({p.locator("#themen .chip").all_inner_texts()})')
        p.locator('#themen .chip').first.click(); p.wait_for_selector('.thr')
        ok('subject:notmuch' in p.input_value('#suche') and p.locator('#themen .chip[aria-pressed="true"]').count() == 1, 'Thema filtert die Liste')
        if bilder: p.screenshot(path=str(bilder / 'breit-themen.png'))
        p.click('#themen-neu'); p.wait_for_function("() => !document.querySelector('#themen-neu').hasAttribute('aria-busy')")
        ok(json.loads((tmp / 'casa/themen.json').read_text())['themen'][0]['name'] == 'Notmuch-Liste', 'Themen neu erzeugt und abgelegt')
        # Sortieren → Vorschläge (unbekannte Tags fallen raus) → Übernehmen
        such(p, 'tag:inbox'); p.wait_for_selector('.thr')
        if not p.locator('#ki-sortieren').is_visible(): p.click('.ki-schiene'); time.sleep(0.4)   # Übersicht: Assistent eingeklappt
        p.click('#ki-sortieren'); p.wait_for_selector('#karte-sortieren')
        gesamt = p.locator('#karte-sortieren .vz').count()
        gewaehlt = p.locator('#karte-sortieren input[type=checkbox]:checked').count()
        ok(gesamt > 2 and gewaehlt == (gesamt + 1) // 2, f'Sortier-Vorschlag: {gewaehlt}/{gesamt} (erfundene Tags verworfen)')
        if bilder: p.screenshot(path=str(bilder / 'breit-sortieren.png'))
        p.locator('#karte-sortieren .knopf.primaer').click(); p.wait_for_selector('.blase.sys:has-text("einsortiert")')
        n_nl = len(nm('search', '--output=threads', 'tag:newsletter').split())
        ok(n_nl == gewaehlt, f'Kategorie in notmuch gesetzt ({n_nl} Threads tag:newsletter)')
        ok(p.locator('.thr .pill:text-is("newsletter")').count() >= 1, 'Liste zeigt die neue Kategorie')
        # Kategorie per Auswahl in der Mitte ändern
        z = p.locator('.zeile').first; z.hover(); time.sleep(0.2)
        ak, bt = z.locator('.aktionen').bounding_box(), z.locator('.betreff').bounding_box()
        ok(p.locator('#liste').bounding_box()['width'] < 580 and ak['width'] < 150 and ak['y'] + ak['height'] <= bt['y'] + 2, f'Schmale Liste: Symbol-Knöpfe oben rechts ({ak["width"]:.0f}px)')
        if bilder: p.screenshot(path=str(bilder / 'breit-schmale-liste-knoepfe.png'))
        p.locator('.thr .betreff').first.click(); p.wait_for_selector('.msg[open]')
        tid = p.locator('.thr[aria-current="true"]').get_attribute('data-thread')
        p.select_option('#kat-wahl', 'work'); p.wait_for_selector('.blase.sys:has-text("Arbeit einsortiert")')
        tags = nm('search', '--output=tags', f'thread:{tid}').split()
        ok('work' in tags and 'newsletter' not in tags, f'Auswahl setzt Kategorie, alte fällt weg ({tags})')
        # Regel: Vorschlag → speichern + anwenden
        n_karten = p.locator('.ki-karte h3:text-is("Regel-Vorschlag")').count()
        p.click('#ki-regel'); p.wait_for_function(f"document.querySelectorAll('.ki-karte h3').length > {n_karten} && document.querySelector('#karte-regel')")
        q = p.locator('#karte-regel input[aria-label="notmuch-Suche"]').input_value()
        ok(q.startswith('from:'), f'Regel-Vorschlag mit Absender ({q})')
        info = p.locator('#karte-regel').inner_text()
        ok('[object' not in info and '· ' in info, 'Regel-Karte zeigt Beispiel-Betreffs')
        if bilder: p.screenshot(path=str(bilder / 'breit-regel.png'))
        # Vorschläge: vorhandene Tags sehen, nichts doppelt anlegen
        karte = p.locator('#karte-regel')
        plus, minus, sfeld = (karte.locator(f'input[aria-label="{n}"]') for n in ('Tags hinzufügen', 'Tags entfernen', 'notmuch-Suche'))
        vorher = [f.input_value() for f in (plus, minus, sfeld)]
        offen_ = lambda f: karte.locator(f'#{f.get_attribute("aria-controls")}')
        namen = lambda f: offen_(f).locator('li b').all_inner_texts()
        plus.fill(''); plus.click(); offen_(plus).wait_for()
        alle_tags = namen(plus)
        ok({'work', 'invoice', 'newsletter', 'unwichtig'} <= set(alle_tags) and not {'new', 'geregelt', 'inbox'} & set(alle_tags), f'+Tags: Fokus zeigt die vorhandenen Tags ({alle_tags})')
        ok('Rechnung' in offen_(plus).inner_text() and 'Mail' in offen_(plus).inner_text(), 'Vorschlag nennt Kategorie und Anzahl')
        if bilder: p.screenshot(path=str(bilder / 'breit-regel-tags.png'))
        plus.press_sequentially('rech'); p.wait_for_function("[...document.querySelectorAll('#karte-regel .kvor:not([hidden]) li b')].map(x=>x.textContent).join() === 'invoice,rech'")
        plus.press('Enter')
        ok(plus.input_value() == 'invoice ', f'Kategoriename findet den Tag, Enter nimmt den vorhandenen ({plus.input_value()!r})')
        p.wait_for_timeout(300); ok(offen_(plus).is_hidden(), 'nach der Wahl ist die Liste zu')
        plus.click(); offen_(plus).wait_for()
        ok('invoice' not in namen(plus) and 'work' in namen(plus), 'schon gewählter Tag fehlt in der Liste')
        plus.press_sequentially('newsleter'); p.wait_for_timeout(400)
        ok(namen(plus) == ['newsletter', 'newsleter'] and offen_(plus).locator('li[aria-selected="true"]').count() == 0, f'Tippfehler: ähnlicher Tag sichtbar, nicht vorausgewählt ({namen(plus)})')
        ok('Neuer Tag „newsleter“' in karte.locator('.neu-tags').inner_text() and 'newsletter' in karte.locator('.neu-tags').inner_text(), f'Warnung vor Doppel-Tag ({karte.locator(".neu-tags").inner_text()!r})')
        plus.press('ArrowDown'); plus.press('Enter')
        ok(plus.input_value() == 'invoice newsletter ' and karte.locator('.neu-tags').is_hidden(), f'Pfeil + Enter übernimmt, Warnung weg ({plus.input_value()!r})')
        plus.fill('work'); offen_(plus).wait_for(); p.wait_for_timeout(300)
        ok('invoice' in namen(plus) and 'work' not in namen(plus), 'bei fertigem Tag bleibt die Liste sichtbar')
        offen_(plus).locator('li', has_text='invoice').click()
        ok(plus.input_value() == 'work invoice ', f'Klick hängt an ({plus.input_value()!r})')
        plus.click(); offen_(plus).wait_for(); plus.press('Escape'); ok(offen_(plus).is_hidden() and karte.is_visible() and plus.evaluate('e => e === document.activeElement'), 'Esc schließt nur die Liste')
        minus.fill(''); minus.click(); p.wait_for_timeout(400)
        ok(namen(minus)[:2] == ['inbox', 'unread'], f'−Tags bietet inbox und unread ({namen(minus)[:4]})')
        sfeld.fill('from:a@b.de and tag:news'); p.wait_for_timeout(400); sfeld.press('Enter')
        ok(sfeld.input_value() == 'from:a@b.de and tag:newsletter', f'Suche ergänzt tag: ({sfeld.input_value()!r})')
        sfeld.fill('from:john'); offen_(sfeld).wait_for()
        ok(offen_(sfeld).locator('li').count() > 0 and offen_(sfeld).locator('li[aria-selected="true"]').count() == 0, 'Suche: Kontakte zu from:, nichts vorausgewählt')
        sfeld.press('ArrowDown'); sfeld.press('Enter')
        ok(re.fullmatch(r'from:[^\s@]+@\S+', sfeld.input_value()), f'Suche ergänzt from: ({sfeld.input_value()!r})')
        for f_, w_ in zip((plus, minus, sfeld), vorher): f_.fill(w_)
        sfeld.evaluate('e => e.blur()')
        p.wait_for_timeout(900); p.wait_for_function("!document.querySelector('#karte-regel .knopf.primaer').disabled")
        p.locator('#karte-regel .knopf.primaer').click(); p.wait_for_selector('.blase.sys:has-text("gespeichert")')
        regeln_ = (tmp / 'casa/filter.batch').read_text()
        ok(regeln_.startswith('# notmuch-Filter') and len([z for z in regeln_.splitlines() if z.startswith('+') or z.startswith('-')]) == 1, 'Regel als Zeile in der Filterdatei')
        ok(nm('count', f'({q}) and tag:inbox') == '0\n', 'Regel auf vorhandene Mail angewendet (aus dem Posteingang)')
        ok(f'+newsletter -inbox -- tag:new and not tag:geregelt and ({q})' in regeln_, f'Filterzeile für den post-new-Hook ({regeln_[-300:]!r})')
        # wie im Hook: erst Filterdatei, dann regeln.batch (+geregelt); wirkt nur auf neue, ungeregelte Mail, einmal
        hook = lambda: (nm('tag', '--batch', f'--input={tmp / "casa/filter.batch"}'), nm('tag', '--batch', f'--input={tmp / "casa/regeln.batch"}'))
        nm('tag', '+inbox', '--', q); nm('tag', '+new', '--', q)
        hook()
        ok(nm('count', f'({q}) and tag:inbox') == '0\n' and nm('count', f'({q}) and not tag:geregelt') == '0\n', 'Hook-Batch sortiert neue Mail und markiert sie')
        nm('tag', '+inbox', '--', q); hook()
        ok(nm('count', f'({q}) and tag:inbox') != '0\n', 'Hook-Batch greift je Mail nur einmal')
        p.click('#ki-regeln'); ok(p.locator('.ki-karte:has-text("Regeln (1)")').count() == 1, 'Regel-Liste zeigt die Regel')
        kopf = p.locator('.msg[open] summary .von').last.inner_text()
        ok(re.search(r'<[^>]+@[^>]+>', kopf) and re.search(r'an .*@', kopf), f'Mail-Kopf zeigt volle Adressen ({kopf[:90]!r})')
        ok('@' in p.locator('#antwort-an').inner_text(), f'Blase zeigt die volle Adresse ({p.locator("#antwort-an").inner_text()})')
        ok(p.evaluate("antwortAn({tags:[], from:'Faust, Andrea <a@x.de>'})") == '"Faust, Andrea" <a@x.de>'
           and p.evaluate("antwortAn({tags:[], from:'Shop.de – versendet. <i@x.de>'})") == '"Shop.de – versendet." <i@x.de>', 'Antwort-Ziel: Namen mit Komma/Punkt gequotet')
        ok(p.evaluate("antwortAn({tags:['sent'], to:['a@x.de'], from:'ich <ich@y.de>'})") == 'a@x.de' and p.evaluate("antwortAn({tags:[], reply_to:['r@x.de'], from:'b@x.de'})") == 'r@x.de', 'Antwort auf eigene Mail geht an den Empfänger')
        # Antwort-Blase unten in der Mail-Spalte
        bl = p.locator('#antwort')
        ok(bl.is_visible() and 'offen' not in bl.get_attribute('class') and bl.bounding_box()['height'] < 60, f'Antwort-Blase zu: eine Zeile ({bl.bounding_box()["height"]:.0f}px)')
        mb = p.locator('#mail').bounding_box(); bb = bl.bounding_box()
        ok(bb['y'] + bb['height'] > mb['y'] + mb['height'] - 30, 'Blase sitzt unten in der Mail-Spalte')
        p.click('#antworten'); time.sleep(0.2)
        ok('offen' in bl.get_attribute('class') and p.evaluate("document.activeElement.id") == 'antwort-text', 'Antworten-Knopf öffnet die Blase')
        time.sleep(0.3); th = p.locator('#antwort-text').bounding_box()['height']
        ok(th >= 160, f'offen: Eingabefeld groß ({th:.0f}px)')
        ok(p.locator('#antwort-senden').is_enabled() and 'Strg+Enter' in p.locator('#antwort-hinweis').inner_text(), 'Blase: Senden an')
        ok(p.locator('#antwort-von').input_value() == 'j.heintz.90@gmail.com', 'Blase: Absender vorgewählt (Gmail, Mail ging an keins der Konten)')
        p.fill('#antwort-text', 'Zeile 1\nZeile 2\nZeile 3\nZeile 4')
        ok(p.locator('#antwort-text').bounding_box()['height'] > 70, 'Textfeld wächst mit')
        ok(p.locator('#antwort .antwort-leiste > .casa-diktat:first-child').is_visible(), 'Diktier-Knopf vorne in der Antwort-Leiste')
        ok(p.locator('#ki-text + .casa-diktat').count() == 1, 'Diktier-Knopf am Mail-Assistenten')
        if bilder: p.screenshot(path=str(bilder / 'breit-antwort-blase.png'))
        p.press('#antwort-text', 'Escape'); time.sleep(0.1)
        ok('offen' in bl.get_attribute('class'), 'Esc mit Text: Entwurf bleibt offen')
        p.click('#antwort-weg'); p.locator('#antwort-text').blur(); time.sleep(0.1)
        ok(p.locator('#antwort-text').input_value() == '' and 'offen' not in bl.get_attribute('class'), 'Verwerfen leert und klappt zu')
        p.click('#antwort-text'); p.click('#antwort-ki'); p.wait_for_function("document.querySelector('#antwort-text').value.includes('Fake-Antwort')", timeout=10000)
        ok(p.locator('#antwort-text').input_value().startswith('Fake-Antwort (Kontext: ja)'), 'Entwurf vom Modell landet in der Blase')
        if bilder: p.screenshot(path=str(bilder / 'breit-antwort-entwurf.png'))
        # Großer Editor übernimmt den Text
        p.click('#antwort-gross'); p.wait_for_selector('#schreiben')
        ok(p.locator('#schreiben textarea').input_value().startswith('Fake-Antwort') and not bl.is_visible(), 'Großer Editor übernimmt den Entwurf, Blase weg')
        ok(p.locator('#schreiben button[type="submit"]').is_enabled() and p.locator('#schreiben select[name="von"] option').count() == 2, 'Großer Editor: Senden an, zwei Absender')
        ok(p.locator('#schreiben input[name="subject"]').input_value().lower().startswith('re:'), 'Antwort mit Re:-Betreff')
        ok(p.locator('#mail-aktionen').is_hidden(), 'Großer Editor: Thread-Knöpfe aus')
        if bilder: p.screenshot(path=str(bilder / 'breit-antworten.png'))
        # Absender-Vorwahl: Antwort → Konto, an das die Mail ging; neu → Gmail
        ok(p.evaluate("absenderFuer({from: 'x@y.de', to: ['Joe <Johannes@riotpixels.de>'], cc: []})") == 'johannes@riotpixels.de'
           and p.evaluate("absenderFuer({from: 'x@y.de', to: ['a@b.de'], cc: [], delivered_to: 'j.heintz.90@gmail.com'})") == 'j.heintz.90@gmail.com'
           and p.evaluate("absenderFuer(null)") == 'j.heintz.90@gmail.com', 'Absender-Vorwahl (Antwort: Empfänger-Konto, neu: Gmail)')
        # Senden mit Rückgängig: nichts geht raus, Entwurf bleibt
        sent0 = int(nm('count', 'tag:sent'))
        p.click('#schreiben button[type="submit"]'); time.sleep(0.3)
        ok('Wird gesendet' in p.locator('#sendeleiste').inner_text() and p.locator('#schreiben textarea').is_disabled()
           and p.locator('#schreiben button[name="verwerfen"]').is_disabled(), 'Senden: Leiste „Wird gesendet … Rückgängig“, Formular + Verwerfen gesperrt')
        p.evaluate("toast('andere Meldung')"); time.sleep(0.1)
        ok(p.locator('#sendeleiste button:has-text("Rückgängig")').is_visible(), 'andere Meldung verdeckt „Rückgängig“ nicht')
        if bilder: p.screenshot(path=str(bilder / 'breit-senden-rueckgaengig.png'))
        p.click('#sendeleiste button:has-text("Rückgängig")'); time.sleep(2.5)
        ok(gesendet() == [] and p.locator('#schreiben textarea').is_enabled() and p.locator('#schreiben textarea').input_value().startswith('Fake-Antwort'), 'Rückgängig: nichts gesendet, Entwurf wieder bearbeitbar')
        # Senden nach Ablauf der Frist
        p.fill('#schreiben input[name="cc"]', 'Bertha <bertha@example.org>, ')
        p.click('#schreiben button[type="submit"]')
        p.wait_for_function("document.querySelector('#toast').textContent.startsWith('Gesendet')", timeout=10000)
        roh_mail = gesendet()[0].read_text() if gesendet() else ''
        ok(len(gesendet()) == 1 and roh_mail.startswith('-a j.heintz.90@gmail -- ') and 'bertha@example.org' in roh_mail.split('\n')[0], f'nach 2 s gesendet, Konto + Cc ({roh_mail[:80]!r})')
        import email, email.policy
        em = email.message_from_bytes(roh_mail.split('\n', 1)[-1].encode(), policy=email.policy.default) if roh_mail else None
        ok(em and (em['In-Reply-To'] or '').startswith('<') and 'Fake-Antwort' in em.get_content(), f'Antwort mit In-Reply-To und Text ({em and em["In-Reply-To"]}, {em and em["Content-Transfer-Encoding"]})')
        ok(int(nm('count', 'tag:sent')) == sent0 + 1 and p.locator('#schreiben').count() == 0, 'Kopie indexiert (tag:sent), Editor zu')
        p.wait_for_selector('#antwort:not([hidden])', timeout=5000)
        # Antwort-Blase: Strg+Enter sendet nach der Frist
        p.click('#antwort-text'); p.fill('#antwort-text', 'Kurze Antwort aus der Blase')
        p.press('#antwort-text', 'Control+Enter'); time.sleep(0.3)
        ok('Wird gesendet' in p.locator('#sendeleiste').inner_text() and p.locator('#antwort-weg').is_disabled(), 'Blase: Strg+Enter startet die Frist, Verwerfen gesperrt')
        for _ in range(100):
            if len(gesendet()) >= 2: break
            time.sleep(0.1)
        p.wait_for_function("!document.querySelector('#sendeleiste').classList.contains('offen')", timeout=10000)
        ok(len(gesendet()) == 2 and 'Kurze Antwort aus der Blase' in gesendet()[1].read_text() and 'Subject: Re: ' in gesendet()[1].read_text(), f'Blase: gesendet mit Re:-Betreff ({len(gesendet())}, {gesendet()[-1].read_text()[:300] if gesendet() else ""!r}, toast={p.locator("#toast").inner_text()!r})')
        time.sleep(0.5)
        ok(p.locator('#antwort-text').input_value() == '' and p.locator('#antwort-senden').is_enabled(), 'Blase danach leer und wieder bereit')
        # Weiterleiten mit Original-Anhängen (abwählbar) + eigener Datei
        p.evaluate('document.activeElement.blur()'); such(p, 'attachment:test.csv'); p.wait_for_selector('.thr'); p.locator('.thr').first.click()
        p.wait_for_selector('#weiterleiten:visible', timeout=5000)
        p.click('#weiterleiten'); p.wait_for_selector('#schreiben')
        ok(p.locator('#schreiben input[name="subject"]').input_value().startswith('Fwd: ') and p.locator('#schreiben input[name="to"]').input_value() == ''
           and p.evaluate("document.activeElement.name") == 'to', 'Weiterleiten: Fwd:-Betreff, An leer und fokussiert')
        ok('Weitergeleitete Nachricht' in p.locator('#schreiben textarea').input_value(), 'Weiterleiten: Kopf + Originaltext im Text')
        kb = p.locator('#schreiben input[name="weiter"]')
        namen = [re.sub(r'\s*\d+(,\d)? [KM]B$', '', p.locator('#schreiben label.datei').nth(i).inner_text()).strip('📎 \n') for i in range(kb.count())]
        ok(kb.count() == 3 and all(kb.nth(i).is_checked() for i in range(3)), f'Original-Anhänge vorgewählt ({namen})')
        kb.nth(1).uncheck()
        p.locator('#schreiben input[type="file"]').set_input_files([{'name': 'eigen.txt', 'mimeType': 'text/plain', 'buffer': 'Hallo Datei'.encode()}])
        ok(p.locator('#schreiben .anh-zeile span.datei').count() == 1 and 'eigen.txt' in p.locator('#schreiben .anh-zeile span.datei').inner_text(), 'eigene Datei erscheint in der Liste')
        p.locator('#schreiben input[type="file"]').set_input_files([{'name': 'weg.bin', 'mimeType': 'application/octet-stream', 'buffer': b'x'}])
        p.locator('#schreiben .anh-zeile span.datei', has_text='weg.bin').locator('button').click()
        ok(p.locator('#schreiben .anh-zeile span.datei').count() == 1, '✕ entfernt eine Datei')
        if bilder: p.screenshot(path=str(bilder / 'breit-weiterleiten.png'))
        p.fill('#schreiben input[name="to"]', 'Clara <clara@example.org>')
        n = len(gesendet()); p.click('#schreiben button[type="submit"]')
        for _ in range(100):
            if len(gesendet()) > n: break
            time.sleep(0.1)
        roh_mail = gesendet()[-1].read_text() if len(gesendet()) > n else ''
        em = email.message_from_bytes(roh_mail.split('\n', 1)[-1].encode(), policy=email.policy.default) if roh_mail else None
        at = [a.get_filename() for a in em.iter_attachments()] if em else []
        ok(em is not None and at == [namen[0], namen[2], 'eigen.txt'], f'Weitergeleitet mit gewählten Original-Anhängen + eigener Datei ({at})')
        ok(em is not None and em['In-Reply-To'] is None and em['Subject'].startswith('Fwd: '), 'Weiterleiten ohne In-Reply-To')
        p.wait_for_function("!document.querySelector('#sendeleiste').classList.contains('offen')", timeout=10000); time.sleep(0.5)
        ok(p.locator('#schreiben').count() == 0, 'Editor nach dem Weiterleiten zu')
        # Assistent an Codeman-Agent übergeben (Case wählen, Mail als Daten, Antwort im Assistenten)
        p.click('#mail-scroll button:has-text("Verwerfen")') if p.locator('#mail-scroll button:has-text("Verwerfen")').count() else None
        time.sleep(0.4)
        sel = p.locator('#ki-ziel'); sel.focus(); p.wait_for_function("document.querySelectorAll('#ki-ziel option').length >= 3", timeout=5000)
        ok(p.locator('#ki-ziel option').all_inner_texts() == ['lokal', 'Familie', 'Rezepte', 'Shopping'], f'Ziel-Auswahl: lokal + Cases ({p.locator("#ki-ziel option").all_inner_texts()})')
        ok(p.locator('#ki-neu').is_hidden(), 'lokal: ↻ zum Neu-Starten versteckt')
        sel.select_option('Shopping'); time.sleep(0.2)
        ok(p.locator('#ki-neu').is_visible(), 'Codeman gewählt: ↻ zum Neu-Starten sichtbar')
        ok('codeman' in sel.get_attribute('class') and 'Codeman-Agent „Shopping“' in p.locator('#ki-verlauf .blase.sys').last.inner_text(), 'Umschalten auf Shopping mit Hinweis')
        p.fill('#ki-text', 'Wann kommt das Paket?'); p.press('#ki-text', 'Enter')
        p.wait_for_function("[...document.querySelectorAll('#ki-verlauf .blase.ki')].some(b => b.textContent.startsWith('Shopping sagt'))", timeout=15000)
        bl_cm = p.locator('#ki-verlauf .blase.ki').last
        ok(bl_cm.inner_text().startswith('Shopping sagt: Wann kommt das Paket? (Kontext: ja)'), f'Antwort des Agenten im Assistenten, mit Mail als Kontext ({bl_cm.inner_text()[:60]!r})')
        ok(bl_cm.locator('a.cm-link').get_attribute('href').endswith('#session=cmsitzung1'), 'Link „in Codeman öffnen“')
        ok(cm['starts'][-1]['caseName'] == 'Shopping' and cm['starts'][-1]['sessionName'].startswith('mail: '), f'Worker im Case gestartet ({cm["starts"][-1]})')
        if bilder: p.screenshot(path=str(bilder / 'breit-codeman.png'))
        p.fill('#ki-text', 'Und die Rechnung?'); p.press('#ki-text', 'Enter')
        p.wait_for_function("[...document.querySelectorAll('#ki-verlauf .blase.ki')].some(b => b.textContent.startsWith('Shopping sagt: Und die Rechnung?'))", timeout=15000)
        ok(len(cm['starts']) == 1 and 'Kontext: nein' in p.locator('#ki-verlauf .blase.ki').last.inner_text(), 'Folgefrage an denselben Agenten')
        # ↻ koppelt die Sitzung los, die nächste Frage startet einen frischen Worker
        p.click('#ki-neu'); time.sleep(0.3)
        ok('losgekoppelt' in p.locator('#ki-verlauf .blase.sys').last.inner_text(), 'Mail: ↻ meldet losgekoppelte Sitzung')
        p.fill('#ki-text', 'Anders begonnen?'); p.press('#ki-text', 'Enter')
        p.wait_for_function("[...document.querySelectorAll('#ki-verlauf .blase.ki')].some(b => b.textContent.includes('Anders begonnen?'))", timeout=15000)
        ok(len(cm['starts']) == 2, 'Mail: nach ↻ frischer Worker')
        # Agenten-Antwort als Markdown (casa.js casaMarkdown), fremdes HTML bleibt Text
        p.fill('#ki-text', 'Liste **fett** `code` <img src=x onerror=alert(1)> [x](javascript:alert(1))'); p.press('#ki-text', 'Enter')
        p.wait_for_function("[...document.querySelectorAll('#ki-verlauf .blase.ki')].some(b => b.textContent.startsWith('Shopping sagt: Liste'))", timeout=15000)
        md = p.locator('#ki-verlauf .blase.ki').last
        ok(md.locator('.casa-md strong').inner_text() == 'fett' and md.locator('.casa-md code').inner_text() == 'code', 'Agenten-Antwort als Markdown gerendert')
        ok(md.locator('img').count() == 0 and md.locator('a[href^="javascript"]').count() == 0 and '<img' in md.inner_text(), 'HTML/javascript: in der Antwort bleibt Text')
        ok(md.locator('.cm-link').count() == 1, 'Link „in Codeman öffnen“ bleibt')
        sel.select_option(''); time.sleep(0.2)
        ok('codeman' not in (sel.get_attribute('class') or '') and 'lokale Modell' in p.locator('#ki-verlauf .blase.sys').last.inner_text(), 'zurück auf lokal')
        # Kontakt-Vorschläge beim Verfassen
        for _ in range(40):     # Liste baut im Hintergrund
            kv = json.loads(urlopen(basis + 'casa/api/kontakte?q=ber').read())
            if kv: break
            time.sleep(0.25)
        ok([k['adresse'] for k in kv][:2] == ['bertha@beispiel.example', 'berthold@fremd.example'] and all('noreply' not in k['adresse'] for k in kv),
           f'Kontakte: Gesendet vor Empfangen, kein noreply ({[k["adresse"] for k in kv]})')
        ok(json.loads(urlopen(basis + 'casa/api/kontakte?q=beispiel').read())[0]['voll'] == 'Bertha Beispiel <bertha@beispiel.example>', 'Treffer auch über die Adresse, voller Name')
        ok(json.loads(urlopen(basis + 'casa/api/kontakte?q=rtha').read()) == [], 'nur Wortanfänge (nicht mitten im Wort)')
        p.keyboard.press('Escape'); time.sleep(0.2)
        p.click('#neu-kopf'); p.wait_for_selector('#schreiben input[name="to"]')
        an = p.locator('#schreiben input[name="to"]')
        ok(p.locator('#mail-aktionen').is_hidden() and p.locator('#mail-titel').inner_text() == 'Neue Mail', 'Verfassen: keine Knöpfe der vorigen Unterhaltung')
        an.click(); an.type('ber', delay=30); p.wait_for_selector('#kvor-to:not([hidden]) li', timeout=5000)
        ok(p.locator('#kvor-to li').count() == 2 and p.locator('#kvor-to li').first.inner_text().startswith('Bertha Beispiel'), 'Vorschläge unter „An“')
        if bilder: p.screenshot(path=str(bilder / 'breit-kontakte.png'))
        p.keyboard.press('ArrowDown'); p.keyboard.press('Enter'); time.sleep(0.2)
        ok(an.input_value() == 'Berthold Fremd <berthold@fremd.example>, ' and p.locator('#kvor-to').is_hidden(), f'↓ + Enter übernimmt, Komma für den nächsten ({an.input_value()!r})')
        an.type('bertha', delay=30); p.wait_for_selector('#kvor-to:not([hidden]) li', timeout=5000)
        p.locator('#kvor-to li').first.click(); time.sleep(0.2)
        ok(an.input_value() == 'Berthold Fremd <berthold@fremd.example>, Bertha Beispiel <bertha@beispiel.example>, ', f'zweiter Empfänger per Klick ({an.input_value()!r})')
        an.type('bert', delay=30); p.wait_for_selector('#kvor-to:not([hidden]) li', timeout=5000); p.keyboard.press('Escape'); time.sleep(0.2)
        ok(p.locator('#kvor-to').is_hidden() and p.locator('#schreiben').is_visible(), 'Esc schließt nur die Vorschläge')
        cc = p.locator('#schreiben input[name="cc"]'); cc.click(); cc.type('bertho', delay=30); p.wait_for_selector('#kvor-cc:not([hidden]) li', timeout=5000)
        p.keyboard.press('Tab'); time.sleep(0.2)
        ok(cc.input_value().startswith('Berthold Fremd <'), 'Cc: Tab übernimmt')
        ok(not p.jsfehler, f'keine JS-Fehler {p.jsfehler}')

        print('Aktionen (1440×900)')
        p = neue_seite(b, 1440, 900)
        n0 = p.locator('.zeile').count()
        z = p.locator('.zeile').first; tid = z.get_attribute('data-thread')
        z.hover(); ok(z.locator('.aktionen').is_visible(), 'Zeilen-Aktionen beim Überfahren')
        z.locator('.aktionen button[aria-label="Archiv"]').click(); p.wait_for_selector('#toast.offen')
        ok(nm('count', f'thread:{tid} and tag:inbox') == '0\n', 'Archiv nimmt Thread aus der Inbox')
        ok(p.locator(f'.zeile[data-thread="{tid}"]').count() == 0 and p.locator('.zeile').count() == n0 - 1, 'Zeile verschwindet lokal')
        if bilder: p.screenshot(path=str(bilder / 'breit-rueckgaengig.png'))
        p.locator('#toast button:text-is("Rückgängig")').click(); p.wait_for_selector(f'.zeile[data-thread="{tid}"]')
        ok(nm('count', f'thread:{tid} and tag:inbox') != '0\n', 'Rückgängig holt Thread zurück')
        # Mehrfachauswahl per Checkbox + Shift-Klick, Gelesen über die Auswahlleiste
        p.evaluate("() => { document.querySelector('#toast').classList.remove('offen') }")
        zs = p.locator('.zeile')
        ids = [zs.nth(i).get_attribute('data-thread') for i in range(3)]
        zs.nth(0).locator('.wahl').check(); zs.nth(2).locator('.wahl').click(modifiers=['Shift'])
        ok(p.locator('#auswahl').is_visible() and not p.locator('#filter').is_visible(), 'Auswahlleiste ersetzt die Filterleiste')
        ok(p.locator('#auswahl-n').inner_text() == '3 gewählt', f'Shift-Klick wählt Bereich ({p.locator("#auswahl-n").inner_text()})')
        if bilder: p.screenshot(path=str(bilder / 'breit-auswahl.png'))
        nm('tag', '+unread', '--', *[f'thread:{t}' for t in ids][:1])
        p.click('#auswahl [data-aktion="gelesen"]'); p.wait_for_selector('#toast.offen')
        ok(all(nm('count', f'thread:{t} and tag:unread') == '0\n' for t in ids), 'Gelesen für die Auswahl')
        p.keyboard.press('Escape')
        ok(p.locator('#filter').is_visible(), 'Esc hebt die Auswahl auf')
        # Tasten: j bewegt Cursor (Übersicht), e archiviert
        p.keyboard.press('j'); cur = p.locator('.zeile.cursor').get_attribute('data-thread')
        ok(p.evaluate('document.body.dataset.modus') == 'uebersicht' and cur, 'j bewegt den Cursor in der Übersicht')
        p.keyboard.press('e'); p.wait_for_function(f"() => !document.querySelector('.zeile[data-thread=\"{cur}\"]')")
        ok(nm('count', f'thread:{cur} and tag:inbox') == '0\n', 'Taste e archiviert')
        # Spam aus dem Mailkopf → verschwindet, Angebot Regel, Ansicht Spam, Kein Spam
        p.locator('.thr').first.click(); p.wait_for_selector('.msg[open]')
        tid = p.locator('.thr[aria-current="true"]').get_attribute('data-thread')
        p.click('#spam-knopf'); p.wait_for_selector('#toast.offen:has-text("Spam")', timeout=5000)   # nicht der Toast der vorigen Aktion
        ok('spam' in nm('search', '--exclude=false', '--output=tags', f'thread:{tid}').split() and nm('count', f'thread:{tid} and tag:inbox') == '0\n', 'Spam-Knopf: +spam -inbox')
        ok(nm('count', f'thread:{tid}') == '0\n', 'Spam ist in der Suche ausgeblendet (exclude_tags)')
        ok(p.locator('#toast button:has-text("Immer Spam")').count() == 1, f'Angebot „Immer Spam“ ({p.locator("#toast").inner_text()})')
        ok(p.locator(f'.zeile[data-thread="{tid}"]').count() == 0, 'Spam-Thread aus der Liste')
        if bilder: p.screenshot(path=str(bilder / 'breit-spam.png'))
        ok(p.locator('#suchen .chip[data-query^="tag:spam"]').count() == 1, 'Ansicht Spam in der Filterleiste')
        such(p, 'tag:spam'); p.wait_for_selector(f'.zeile[data-thread="{tid}"]')
        p.keyboard.press('Escape'); p.keyboard.press('Escape')   # Suchfeld verlassen, zurück zur Übersicht
        z = p.locator(f'.zeile[data-thread="{tid}"]'); z.hover()
        z.locator('.aktionen button[aria-label="Kein Spam"]').click(); p.wait_for_selector('#toast.offen')
        tags = nm('search', '--exclude=false', '--output=tags', f'thread:{tid}').split()
        ok('spam' not in tags and 'inbox' in tags, f'Kein Spam holt zurück ({tags})')
        # Assistent auf-/zuklappen, Zustand bleibt
        if not p.locator('#filter').is_visible(): p.click('#such-auf'); p.evaluate('document.activeElement.blur()')   # Esc im Suchfeld schließt die Lupe
        p.locator('#suchen .chip:has-text("Posteingang")').click(); p.keyboard.press('Escape')
        p.click('#ki-schiene'); ok(p.locator('#ki-text').is_visible(), 'Assistent klappt auf')
        p.reload(); p.wait_for_selector('.thr')
        ok(p.locator('#ki-text').is_visible(), 'Klapp-Zustand gespeichert')
        p.click('#ki-klapp'); ok(p.locator('#ki-schiene').is_visible(), 'Assistent klappt ein')
        ok(not p.jsfehler, f'keine JS-Fehler {p.jsfehler}')

        print('Mittel (1024×768)')
        p = neue_seite(b, 1024, 768)
        ok(not p.locator('#ki').evaluate('e => e.getBoundingClientRect().left < innerWidth'), 'Assistent als Schublade versteckt')
        p.click('#ki-auf'); time.sleep(0.35)
        ok(p.locator('#ki').evaluate('e => e.getBoundingClientRect().left < innerWidth'), 'Schublade geht auf')
        p.click('#ki-zu'); time.sleep(0.3)
        lb, vb = p.locator('#liste').bounding_box(), p.locator('#vorschau').bounding_box()
        ok(lb['width'] > 550 and vb['width'] >= 370 and vb['x'] > lb['x'] + lb['width'], f'Mittel: Liste {lb["width"]:.0f}px + Vorschau-Spalte {vb["width"]:.0f}px')
        ok(max(p.locator('.zeile').nth(i).bounding_box()['height'] for i in range(3)) <= 40, 'Mittel: Zeilen einzeilig')
        p.locator('.thr .wer').first.click(); p.wait_for_selector('.msg[open]')   # Hover-Leiste liegt rechts über dem Betreff
        ok(p.locator('#mail').is_visible() and not p.locator('#liste').is_visible(), 'Mittel: Lese-Modus nur der Thread')
        mb = p.locator('#mail').bounding_box()
        ok(abs(mb['x'] + mb['width'] / 2 - 512) < 20, f'Mittel: Thread mittig ({mb["x"]:.0f}+{mb["width"]:.0f})')
        if bilder: p.screenshot(path=str(bilder / 'mittel-lesen.png'))
        p.click('#unwichtig-knopf'); p.wait_for_selector('#sortieren-dialog[open]')
        db_ = p.locator('#sortieren-dialog').bounding_box()
        ok(abs(db_['x'] + db_['width'] / 2 - 512) < 20, 'Mittel: Sortier-Popup mittig')
        p.keyboard.press('Escape'); time.sleep(0.3)
        ok(p.locator('#mail').is_visible() and not p.locator('#liste').is_visible(), 'Mittel: Esc schließt nur das Popup')
        p.keyboard.press('Escape'); time.sleep(0.5)
        ok(p.locator('#liste').is_visible(), 'Mittel: Esc zurück zur Übersicht')
        p.locator('.thr .wer').first.click(); p.wait_for_selector('.msg[open]')
        if bilder: p.click('#ki-auf'); time.sleep(0.5); p.screenshot(path=str(bilder / 'mittel-schublade.png'))

        print('Aktualisieren bei aktiver Nutzung')
        abgeholt = lambda: len((tmp / 'abgeholt').read_text().splitlines()) if (tmp / 'abgeholt').exists() else 0
        s1 = json.loads(urlopen(basis + 'casa/api/stand').read())
        ok(json.loads(urlopen(basis + 'casa/api/stand').read())['stand'] == s1['stand'] and not s1['abholen'] and abgeholt() == 0,
           'Stempel stabil, ohne aktiv=1 kein Abholen')
        a1 = json.loads(urlopen(basis + 'casa/api/stand?aktiv=1').read()); a2 = json.loads(urlopen(basis + 'casa/api/stand?aktiv=1').read())
        time.sleep(0.5)
        ok(a1['abholen'] and not a2['abholen'] and abgeholt() == 1, f'aktiv=1 stößt Abholen an, höchstens einmal je Abstand ({abgeholt()})')
        time.sleep(3.1); urlopen(basis + 'casa/api/stand?aktiv=1').read(); time.sleep(0.5)
        ok(abgeholt() == 2, 'nach dem Abstand wieder')
        p = neue_seite(b, 1280, 860, stand_takt=1000); p.bring_to_front()
        n0 = p.locator('.thr').count()
        nm('tag', '+inbox', '--', 'subject:Kontakt')          # „neue Mail“ im Posteingang
        p.wait_for_function(f"document.querySelectorAll('.thr').length > {n0}", timeout=8000)
        ok(p.locator('.thr').count() > n0, f'Liste lädt neu, wenn sich etwas ändert ({n0} → {p.locator(".thr").count()})')
        p.evaluate('waehle(zustand.threads[0].thread_id, true)')
        n1 = p.locator('.thr').count()
        nm('tag', '-inbox', '--', 'subject:Kontakt'); time.sleep(3)
        ok(p.locator('.thr').count() == n1 and p.evaluate('zustand.auswahl.size') == 1, 'bei Auswahl kein Neuladen')
        p.evaluate('auswahlLeeren()')
        p.wait_for_function(f"document.querySelectorAll('.thr').length < {n1}", timeout=8000)
        ok(p.locator('.thr').count() < n1, 'nach dem Abwählen wird nachgeholt')
        ok(abgeholt() >= 3, 'aktive Seite stößt Abholen an')
        ok(not p.jsfehler, f'keine JS-Fehler {p.jsfehler}')
        p.close()

        print('Assistent in anderen Apps (casa.js ✦ → mail.…/assistent)')
        r_as = urlopen(basis + 'assistent'); r_st = urlopen(basis)
        ok('frame-ancestors' in (r_as.headers.get('Content-Security-Policy') or '') and not r_as.headers.get('X-Frame-Options')
           and r_st.headers.get('X-Frame-Options') == 'SAMEORIGIN', 'nur /assistent einbettbar (eigene Subdomains), Rest bleibt SAMEORIGIN')
        MAIL = 'https://mail.casapicante.duckdns.org'
        ga = b.new_context(viewport={'width': 1280, 'height': 860})
        ga.route('https://casapicante.duckdns.org/casa*.{css,js}', casa_dateien)
        ga.route('https://casapicante.duckdns.org/api/taskbar.php', lambda r: r.fulfill(json={'apps': [
            {'nr': 1, 'name': 'Garten', 'url': 'https://garten.casapicante.duckdns.org/', 'icon': '<circle cx="12" cy="12" r="5"/>'},
            {'nr': 2, 'name': 'Rezepte', 'url': 'https://rezepte.casapicante.duckdns.org/', 'icon': '<circle cx="12" cy="12" r="5"/>'}]}, headers={'Access-Control-Allow-Origin': '*'}))
        def zur_mail(r):   # mail.… → lokaler Testserver (ohne Origin, wie hinter NPM gleiche Herkunft)
            h = {k: v for k, v in r.request.headers.items() if k.lower() != 'origin'}
            r.fulfill(response=r.fetch(url=r.request.url.replace(MAIL + '/', basis), headers=h))
        ga.route(MAIL + '/**', zur_mail)
        ga.route('https://garten.casapicante.duckdns.org/', lambda r: r.fulfill(content_type='text/html', body=
            '<!doctype html><html lang="de"><head><meta charset="utf-8"><title>Garten</title>'
            '<link rel="stylesheet" href="https://casapicante.duckdns.org/casa.css"><script src="https://casapicante.duckdns.org/casa.js"></script></head>'
            '<body><main><h1>Beet 3</h1><p>Tomaten im Mai pflanzen, Basilikum daneben.</p></main></body></html>'))
        g = ga.new_page(); g.jsfehler = []; g.on('pageerror', lambda e: g.jsfehler.append(str(e)))
        g.goto('https://garten.casapicante.duckdns.org/'); g.wait_for_selector('.casa-tb-ki')
        ok(g.locator('.casa-tb-ki').is_visible() and g.locator('.casa-ki').count() == 0, '✦ in der Taskbar, Leiste noch zu')
        g.click('.casa-tb-ki'); g.wait_for_selector('.casa-ki iframe')
        fr = g.frame_locator('.casa-ki iframe'); fr.locator('#text').wait_for(timeout=10000)
        bx = g.locator('.casa-ki').bounding_box()
        ok(abs(bx['x'] + bx['width'] - 1280) < 2 and 380 <= bx['width'] <= 421 and g.locator('.casa-tb-ki').get_attribute('aria-expanded') == 'true', f'Seitenleiste rechts ({bx["width"]:.0f}px)')
        g.wait_for_function("1", timeout=1000); time.sleep(0.5)
        ok('Garten' in fr.locator('#kontext').inner_text(), f'Kontext der Seite angekommen ({fr.locator("#kontext").inner_text()!r})')
        fr.locator('#text').fill('Was steht hier?'); fr.locator('#text').press('Enter')
        fr.locator('.blase.ki:has-text("Fake-Antwort")').wait_for(timeout=15000)
        ok('Kontext: ja' in fr.locator('.blase.ki').last.inner_text(), 'lokales Modell antwortet mit Seite als Kontext')
        ok(fr.locator('.blase.ki.md .casa-md p').count() >= 1, 'Assistent rendert die Antwort als Markdown')
        if bilder: g.screenshot(path=str(bilder / 'garten-assistent.png'))
        # Aktionen: Vorschlag als Karte, JSON-Block unsichtbar, Übernehmen schreibt in Taskwarrior
        ok(fr.locator('#direkt').is_visible() and not fr.locator('#direkt-an').is_checked(), '„Direkt eintragen“ sichtbar, Standard aus')
        fr.locator('#text').fill('Glühbirne der Pflanzenlampe versetzen, 30 min'); fr.locator('#text').press('Enter')
        fr.locator('.karte button:has-text("Übernehmen")').wait_for(timeout=15000)
        letzte = fr.locator('.blase.ki').last
        ok('```' not in letzte.inner_text() and '"aktionen"' not in letzte.inner_text(), 'JSON-Block nicht sichtbar')
        ok("task add project:haus -- 'Glühbirne versetzen'" in letzte.inner_text() and 'Verworfen: notiz' in letzte.inner_text(),
           f'Karte + verworfene Aktion ({letzte.inner_text()!r})')
        n0 = len(tw_export())
        ok(n0 == 1, 'vor dem Klick nichts eingetragen (nur die Aufgabe aus dem Mail-Test)')
        if bilder: g.screenshot(path=str(bilder / 'garten-assistent-vorschlag.png'))
        letzte.locator('.karte button:has-text("Übernehmen")').click()
        letzte.locator('.karte.ok:has-text("Created task")').wait_for(timeout=8000)
        t_ = tw_export()
        ok(len(t_) == n0 + 1 and t_[-1]['description'] == 'Glühbirne versetzen' and t_[-1].get('project') == 'haus', f'Übernehmen legt Aufgabe an ({t_})')
        if bilder: g.screenshot(path=str(bilder / 'garten-assistent-uebernommen.png'))
        fr.locator('#direkt-an').check()
        fr.locator('#text').fill('Noch eine Glühbirne'); fr.locator('#text').press('Enter')
        fr.locator('.blase.ki:has-text("› task add")').wait_for(timeout=15000)
        n_tw, n_btn = len(tw_export()), fr.locator('.blase.ki').last.locator('.karte button:has-text("Übernehmen")').count()
        ok(n_tw == n0 + 2 and n_btn == 0, f'Direkt eintragen: ohne Klick angelegt, Schritt „› task add … ✓“ sichtbar ({n_tw} Aufgaben, {n_btn} Knöpfe)')
        fr.locator('#direkt-an').uncheck()
        fr.locator('#ziel').focus(); time.sleep(0.6); fr.locator('#ziel').select_option('Shopping')
        ok(fr.locator('#direkt').is_hidden(), 'Codeman gewählt: Schalter „Direkt eintragen“ weg')
        ok(fr.locator('#cmneu').is_visible(), 'Seitenleiste: ↻ zum Neu-Starten sichtbar')
        n_starts = len(cm['starts'])
        fr.locator('#text').fill('Was brauche ich dafür?'); fr.locator('#text').press('Enter')
        fr.locator('.blase.ki:has-text("Shopping sagt")').wait_for(timeout=15000)
        ok(fr.locator('.blase.ki').last.inner_text().startswith('Shopping sagt: Was brauche ich dafür? (Kontext: ja)'), 'Codeman-Agent antwortet mit Seite als Kontext')
        ok(len(cm['starts']) == n_starts + 1 and cm['starts'][-1]['sessionName'] == 'Garten', f'eigener Worker je App ({cm["starts"][-1]})')
        if bilder: g.screenshot(path=str(bilder / 'garten-assistent-codeman.png'))
        fr.locator('#zu').click(); time.sleep(0.3)
        ok(g.locator('.casa-ki').is_hidden() and g.locator('.casa-tb-ki').get_attribute('aria-expanded') == 'false', '✕ im Assistenten schließt die Leiste')
        g.click('.casa-tb-ki'); time.sleep(0.3); g.keyboard.press('Escape'); time.sleep(0.2)
        ok(g.locator('.casa-ki').is_hidden(), 'Esc schließt die Leiste')
        ok(not g.jsfehler, f'keine JS-Fehler {g.jsfehler}')
        # Themen-Agent: in Rezepte ist der Case „Rezepte“ vorgewählt (darf die Rezept-Dateien ändern)
        ga.route('https://rezepte.casapicante.duckdns.org/', lambda r: r.fulfill(content_type='text/html', body=
            '<!doctype html><html lang="de"><head><meta charset="utf-8"><title>Blumenkohl Wings</title>'
            '<link rel="stylesheet" href="https://casapicante.duckdns.org/casa.css"><script src="https://casapicante.duckdns.org/casa.js"></script></head>'
            '<body><main><h1>Blumenkohl Wings</h1><p>1 Blumenkohl, 100 g Mehl.</p></main></body></html>'))
        rz = ga.new_page(); rz.jsfehler = []; rz.on('pageerror', lambda e: rz.jsfehler.append(str(e)))
        rz.goto('https://rezepte.casapicante.duckdns.org/'); rz.wait_for_selector('.casa-tb-ki')
        rz.click('.casa-tb-ki'); fz = rz.frame_locator('.casa-ki iframe'); fz.locator('#text').wait_for(timeout=10000)
        fz.locator('.blase.sys:has-text("Themen-Agent")').wait_for(timeout=8000)
        ok(fz.locator('#ziel').input_value() == 'Rezepte' and 'codeman' in fz.locator('#ziel').get_attribute('class'), 'Rezepte: Themen-Agent „Rezepte“ vorgewählt')
        n_starts = len(cm['starts'])
        fz.locator('#text').fill('Mach es mit Reismehl'); fz.locator('#text').press('Enter')
        fz.locator('.blase.ki:has-text("sagt")').wait_for(timeout=15000)
        ok(cm['starts'][-1]['caseName'] == 'Rezepte' and len(cm['starts']) == n_starts + 1, f'Worker im Case Rezepte ({cm["starts"][-1]})')
        auftrag = Path(cm['eingaben'][-1]['input'].split(' ')[1]).read_text()
        ok('ändere die passende Datei direkt' in auftrag and 'Blumenkohl Wings' in auftrag, 'Auftrag: Änderung im Thema erlaubt, Rezept als Kontext')
        # ↻ in der Seitenleiste: Sitzung loskoppeln, nächste Frage startet frisch
        fz.locator('#cmneu').click(); time.sleep(0.3)
        ok(fz.locator('.blase.sys:has-text("losgekoppelt")').count() >= 1, 'Seitenleiste: ↻ meldet losgekoppelte Sitzung')
        n_starts = len(cm['starts'])
        fz.locator('#text').fill('Und jetzt?'); fz.locator('#text').press('Enter')
        fz.locator('.blase.ki:has-text("Und jetzt?")').wait_for(timeout=15000)
        ok(len(cm['starts']) == n_starts + 1, 'Seitenleiste: nach ↻ frischer Worker')
        if bilder: rz.screenshot(path=str(bilder / 'rezepte-assistent-thema.png'))
        ok(not rz.jsfehler, f'keine JS-Fehler {rz.jsfehler}')
        ga.close()
        p = neue_seite(b, 1280, 860)
        ok(p.evaluate("!document.dispatchEvent(new CustomEvent('casa-assistent', {cancelable: true}))"), 'Mail fängt ✦ ab (eigener Assistent)')

        print('Installierbar + Benachrichtigungen')
        man = p.evaluate("fetch('/manifest.webmanifest', {credentials: 'include'}).then(async r => [r.headers.get('content-type'), await r.json()])")
        ok(man[0].startswith('application/manifest+json') and man[1]['display'] == 'fullscreen' and any(i['purpose'] == 'maskable' for i in man[1]['icons']), f'Manifest: Vollbild, Icons ({man[0]})')
        ok(all(p.evaluate(f"fetch('{i['src']}').then(r => r.ok && r.headers.get('content-type') === 'image/png')") for i in man[1]['icons']), 'Icons ausgeliefert')
        ok(p.locator('link[rel=manifest]').get_attribute('crossorigin') == 'use-credentials', 'Manifest mit Login-Daten (NPM-Login)')
        p.wait_for_function("navigator.serviceWorker.controller || navigator.serviceWorker.ready.then(r => !!r.active)", timeout=10000)
        ok(p.evaluate("navigator.serviceWorker.ready.then(r => r.active.scriptURL.endsWith('/sw.js') && r.scope.endsWith('/'))"), 'Service Worker aktiv (Scope /)')
        ok(p.locator('#glocke').is_visible(), 'Glocke für Benachrichtigungen sichtbar')
        k = urlopen(basis + 'casa/api/push/schluessel', timeout=10); sch = json.loads(k.read())['schluessel']
        ok(len(sch) == 87, 'Server liefert den öffentlichen Push-Schlüssel')
        try: code = urlopen(Request(basis + 'casa/api/push/abo', data=json.dumps({'abo': {'endpoint': 'http://x.example', 'keys': {}}}).encode(), headers={'Content-Type': 'application/json', 'X-Casa': '1'}), timeout=10).status
        except HTTPError as e: code = e.code
        ok(code == 400, f'ungültiges Abo → 400 ({code})')
        # Tippen auf eine Benachrichtigung → /?thread=… öffnet den Thread
        dtid = nm('search', '--output=threads', 'id:extern@test').strip().removeprefix('thread:')
        p.goto(basis + f'?thread={dtid}'); p.wait_for_selector('.msg[open]'); time.sleep(0.5)
        ok(p.locator(f'.thr[data-thread="{dtid}"][aria-current="true"]').count() + (1 if 'Extern HTML' in p.locator('#mail-titel').inner_text() else 0) >= 1 and p.evaluate('location.search') == '', 'Link aus der Benachrichtigung öffnet den Thread')

        print('Handy (412×900)')
        p = neue_seite(b, 412, 900)
        ok(p.locator('#liste').is_visible() and not p.locator('#mail').is_visible(), 'nur Übersicht sichtbar')
        ok(p.locator('#reiter').is_visible(), 'Reiter unten sichtbar')
        ok(p.locator('#filter').is_visible(), 'Filterleiste über der Liste')
        ok(not p.locator('#suche').is_visible() and p.locator('#such-auf').is_visible() and p.locator('#neu-kopf').is_visible(), 'Handy: Suche nur als Lupe, Neue Mail oben')
        ok(not p.locator('#kategorien').is_visible() and p.locator('#kat-chips .chip').count() == 9 and p.locator('#kat-chips').is_visible(), 'Handy: Kategorien als Chips in der Filterzeile')
        ok(not p.locator('#filter .gtitel').first.is_visible(), 'Handy: Gruppen-Titel ausgeblendet')
        # Neu in Kategorien: Zeile über der Liste (wie die Gmail-App) + Chip mit Zahl vorne
        gs = tmp / 'casa/gesehen.json'; g = json.loads(gs.read_text()); gs.write_text(json.dumps({k: int(time.time()) + 5 for k in g}))
        p.evaluate('ladeMeta()'); time.sleep(0.6)
        ok(p.locator('#kat-neu .kn').count() == 0 and not p.locator('#kat-neu').is_visible(), 'Handy: ohne Neues keine Kategorie-Zeilen')
        g = json.loads(gs.read_text()); g['work'] = 1; gs.write_text(json.dumps(g))
        nm('tag', '+work', '--', 'id:extern@test')
        p.evaluate('ladeMeta()'); p.wait_for_selector('#kat-neu .kn[data-tag="work"]')
        kn = p.locator('#kat-neu .kn[data-tag="work"]')
        mk = p.evaluate("zustand.meta.kategorien.find(k => k.tag === 'work')")
        ok(kn.is_visible() and f"{mk['neu']} neu" in kn.inner_text() and f" — {mk['neueste']['subject']}" in kn.inner_text(), f'Handy: Kategorie-Zeile „N neu“ + Absender — Betreff ({kn.inner_text()!r})')
        ok(kn.bounding_box()['y'] < p.locator('.thr').first.bounding_box()['y'], 'Kategorie-Zeile steht über der Liste')
        ok(p.locator('#kat-chips .chip').first.get_attribute('data-tag') == 'work' and p.locator('#kat-chips .chip').first.locator('.neu').count() == 1, 'Chip mit Neuem rückt nach vorn')
        if bilder: p.screenshot(path=str(bilder / 'handy-kategorie-neu.png'))
        kn.click(); p.wait_for_selector('.thr'); time.sleep(0.5)
        ok(p.locator('#kat-chips .chip[data-tag="work"]').get_attribute('aria-pressed') == 'true' and p.locator('#kat-neu .kn').count() == 0, 'Tippen öffnet die Kategorie, Zeile verschwindet')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.4)
        ok(p.locator('#kat-neu .kn').count() == 0, 'zurück in „Wichtig“: bleibt weg (gesehen)')
        nm('tag', '-work', '--', 'id:extern@test'); p.evaluate('ladeMeta()'); time.sleep(0.4)
        ok(p.locator('#nurlesen').is_hidden(), 'Handy: kein „Senden aus“-Punkt (Senden an)')
        p.locator('#kat-chips .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.3)
        ok(p.locator('#kat-chips .chip').first.get_attribute('aria-pressed') == 'true', 'Kategorie-Chip filtert und ist aktiv')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.3)
        hf = p.locator('#filter').bounding_box()
        p.evaluate("$('#liste-scroll').style.paddingBottom = '2000px'")
        p.locator('#liste-scroll').evaluate('e => e.scrollTop = 200'); time.sleep(0.4)
        ok(p.locator('#filter').bounding_box()['y'] + p.locator('#filter').bounding_box()['height'] <= hf['y'] + 2, 'Runterscrollen: Filterzeile fährt weg')
        if bilder: p.screenshot(path=str(bilder / 'handy-gescrollt.png'))
        p.locator('#liste-scroll').evaluate('e => e.scrollTop = 120'); time.sleep(0.4)
        ok(abs(p.locator('#filter').bounding_box()['y'] - hf['y']) < 2, 'Hochscrollen: Filterzeile kommt zurück')
        p.locator('#liste-scroll').evaluate('e => e.scrollTop = 0'); p.evaluate("$('#liste-scroll').style.paddingBottom = ''"); time.sleep(0.3)
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.3)
        y0 = p.locator('.zeile').first.bounding_box()['y']
        p.click('#such-auf'); time.sleep(0.2)
        ok(p.locator('#suche').is_visible() and p.evaluate('document.activeElement.id') == 'suche', 'Lupe klappt das Suchfeld auf und fokussiert es')
        p.fill('#suche', 'tag:inbox'); p.press('#suche', 'Enter'); p.wait_for_selector('.thr'); time.sleep(0.3)
        p.locator('#filter').click(position={'x': 5, 'y': 5}); time.sleep(0.4)
        ok(not p.locator('#suche').is_visible(), 'Suchfeld klappt nach dem Verlassen wieder zu')
        ok(p.locator('#such-auf').evaluate("e => e.classList.contains('aktiv')") == (p.locator('[data-query][aria-pressed="true"]').count() == 0), 'Lupe markiert eine eigene Suche')
        p.click('#such-auf'); time.sleep(0.2); p.keyboard.press('Escape'); time.sleep(0.3)
        ok(not p.locator('#suche').is_visible(), 'Esc schließt das Suchfeld')
        p.locator('#suchen .chip').first.click(); p.wait_for_selector('.thr'); time.sleep(0.3)
        ok(abs(p.locator('.zeile').first.bounding_box()['y'] - y0) < 2, f'Liste beginnt höher ({y0:.0f}px)')
        hz = p.locator('.zeile').first.bounding_box()['height']
        ok(hz <= 64, f'Handy-Zeile kompakt ({hz:.0f}px)')
        if bilder: p.screenshot(path=str(bilder / 'handy-liste.png'))
        p.locator('.thr').first.click(); p.wait_for_selector('.msg[open]')
        ok(p.locator('#mail').is_visible() and not p.locator('#liste').is_visible(), 'Tippen öffnet die Mail-Ansicht')
        ok(not p.locator('#filter').is_visible(), 'Filterleiste in der Mail-Ansicht weg (Platz)')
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
        # HTML mit externen Inhalten: Bilder/CSS bleiben, Aktives fliegt raus
        h = urlopen(basis + 'casa/api/html?message=extern@test', timeout=10).read().decode()
        ok('https://bilder.example/logo.png' in h and '.k{color:red}' in h, 'HTML behält externe Bilder und <style>-CSS (Stylesheet-Links entfernt der Cleaner)')
        ok(all(x not in h for x in ('<script', 'onerror', '<form', '<iframe', 'javascript:')), f'HTML ohne Skript/Formular/Frame ({h[:300]})')
        # CSRF: ohne X-Casa bzw. fremde Herkunft → 403; Regel-Prüfung lehnt Gefährliches ab
        def roh(pfad, daten, kopf):
            try: return urlopen(Request(basis + pfad, data=json.dumps(daten).encode(), headers=kopf), timeout=10).status
            except HTTPError as e: return e.code
        js = {'Content-Type': 'application/json'}
        ok(roh('casa/api/kategorie', {'zuordnung': {}}, js) == 403, 'POST ohne X-Casa → 403')
        ok(roh('casa/api/kategorie', {'zuordnung': {}}, dict(js, **{'X-Casa': '1', 'Origin': 'https://boese.example'})) == 403, 'fremder Origin → 403')
        ok(roh('casa/api/kategorie', {'zuordnung': {}}, {'Content-Type': 'text/plain', 'X-Casa': '1'}) == 403, 'Nicht-JSON → 403')
        for bad, was in [({'query': '*', 'plus': ['x']}, 'Query *'), ({'query': 'from:a', 'plus': ['new']}, 'geschütztes Tag'),
                         ({'query': 'from:a', 'plus': ['inbox']}, 'inbox hinzufügen'), ({'query': 'from:a\n+x -- *', 'plus': ['x']}, 'Zeilenumbruch'),
                         ({'query': 'from:a', 'plus': ['a b']}, 'Tag mit Leerzeichen'),
                         ({'query': 'from:a) or (*', 'plus': ['x']}, 'Ausbruch aus der Klammer'), ({'query': 'from:"a', 'plus': ['x']}, 'offenes Anführungszeichen')]:
            ok(roh('casa/api/regel/pruefen', bad, dict(js, **{'X-Casa': '1'})) == 400, f'Regel abgelehnt: {was}')

        # Entwürfe auf dem Server + Assistent schreibt nur in die Markierung (Joe 04.12.)
        print('Entwürfe + Assistent im Entwurf')
        p = neue_seite(b, 1440, 900, filter=False)
        entw = lambda: json.loads(urlopen(basis + 'casa/api/entwuerfe').read())['entwuerfe']
        for x in entw():   # Reste der Tests oben (Blase/Formular speichern jetzt auf dem Server)
            urlopen(Request(basis + 'casa/api/entwurf/loeschen', json.dumps({'schluessel': x['schluessel']}).encode(), {'Content-Type': 'application/json', 'X-Casa': '1'}))
        p.reload(); p.wait_for_selector('.thr')
        ok(p.locator('#entwurf-ordner').count() == 0, 'ohne Entwürfe kein Ordner „Entwürfe“')
        p.locator('.thr').first.click(); p.wait_for_selector('#antwort:not([hidden])')
        tid = p.evaluate('zustand.thread')
        p.click('#antwort-text'); p.fill('#antwort-text', 'Hallo Anna,\ndas ist viel zu lang\nGruß Joe'); time.sleep(1.6)
        e = [x for x in entw() if x['schluessel'] == 'blase:' + tid]
        ok(e and e[0]['text'] == 'Hallo Anna,\ndas ist viel zu lang\nGruß Joe' and e[0]['betreff'].lower().startswith('re:'), 'Blase: Entwurf nach 1 s auf dem Server')
        p.reload(); p.wait_for_selector('.thr')
        ok(p.locator('#entwurf-ordner').inner_text().replace('\n', ' ') == 'Entwürfe 1', f'Ordner „Entwürfe 1“ ({p.locator("#entwurf-ordner").inner_text()!r})')
        p.locator(f'.thr[data-thread="{tid}"]').click(); p.wait_for_selector('#antwort:not([hidden])')
        ok(p.locator('#antwort-text').input_value() == 'Hallo Anna,\ndas ist viel zu lang\nGruß Joe', 'Blase: Entwurf nach Neuladen wieder da')
        # Markierung → Pill → Assistent ersetzt genau die Markierung
        p.evaluate('kiOeffnen()'); p.wait_for_selector('#ki-text', state='visible')
        p.click('#antwort-text'); p.evaluate("(() => { const t = $('#antwort-text'), i = t.value.indexOf('das ist'); t.setSelectionRange(i, i + 20); t.dispatchEvent(new Event('select')); })()"); time.sleep(0.2)
        pill = p.locator('#ki-kontext .entwurf-pill').inner_text()
        ok('Markierung (20 Zeichen)' in pill and 'das ist viel zu lang' in pill, f'Kontext zeigt die Markierung ({pill!r})')
        if bilder: p.screenshot(path=str(bilder / 'breit-entwurf-markierung.png'))
        # wie Joe: markieren, in den Chat klicken – Markierung bleibt (sichtbar), auch wenn der Browser sie zurücksetzt (iOS)
        p.click('#ki-text'); time.sleep(0.2)
        ok(p.locator('#antwort .auswahl-marke mark').inner_text() == 'das ist viel zu lang', 'im Chat: Markierung im Entwurf weiter sichtbar')
        p.evaluate("$('#antwort-text').setSelectionRange(0, 0)"); time.sleep(0.1)
        ok('Markierung (20 Zeichen)' in p.locator('#ki-kontext .entwurf-pill').inner_text(), 'Browser setzt Auswahl zurück: gemerkte Markierung gilt weiter')
        mb, tb = p.locator('#antwort .auswahl-marke mark').bounding_box(), p.locator('#antwort-text').bounding_box()
        ok(tb['x'] <= mb['x'] < tb['x'] + tb['width'] and tb['y'] <= mb['y'] < tb['y'] + tb['height'], f'Markierung liegt über dem Text im Feld ({mb})')
        if bilder: p.screenshot(path=str(bilder / 'breit-entwurf-markierung-im-chat.png'))
        n0 = p.locator('#ki-verlauf .karte').count()
        p.type('#ki-text', 'ENTWURF-TEST kürzer'); p.press('#ki-text', 'Enter')
        p.wait_for_function(f"document.querySelectorAll('#ki-verlauf .karte').length > {n0}", timeout=15000)
        ok(p.locator('#antwort-text').input_value() == 'Hallo Anna,\nKURZ\nGruß Joe', f'nur die Markierung ersetzt ({p.locator("#antwort-text").input_value()!r})')
        ok('Markierung ersetzt' in p.locator('#ki-verlauf .karte.ok').last.inner_text() and '```' not in p.locator('#ki-verlauf .blase.ki').last.inner_text(), 'Karte „Markierung ersetzt“, Block nicht im Chat')
        ok(p.evaluate("entwurfBereich($('#antwort-text'))") == {'modus': 'auswahl', 'start': 12, 'ende': 16} and p.locator('#antwort .auswahl-marke mark').inner_text() == 'KURZ',
           'neuer Text bleibt markiert und sichtbar (Folgewunsch im Chat möglich)')
        if bilder: p.screenshot(path=str(bilder / 'breit-entwurf-ersetzt.png'))
        time.sleep(1.4)
        ok([x for x in entw() if x['schluessel'] == 'blase:' + tid][0]['text'] == 'Hallo Anna,\nKURZ\nGruß Joe', 'Änderung des Assistenten gespeichert')
        p.locator('#ki-verlauf .karte button', has_text='Zurücknehmen').last.click()
        ok(p.locator('#antwort-text').input_value() == 'Hallo Anna,\ndas ist viel zu lang\nGruß Joe', 'Zurücknehmen stellt den Text wieder her')
        ok('slop-lint: unauffällig' in p.locator('#ki-verlauf .karte.stil').last.inner_text(), 'Stilprüfung: kurzer Ersatz unauffällig')
        # Stilprüfung: Floskeln im Vorschlag → slop-lint findet sie, Modell bessert nach; „Original“ tauscht, Zurücknehmen stellt her
        p.click('#antwort-text'); p.evaluate("(() => { const t = $('#antwort-text'), i = t.value.indexOf('das ist'); t.setSelectionRange(i, i + 20); t.dispatchEvent(new Event('select')); })()"); time.sleep(0.2)
        n0 = p.locator('#ki-verlauf .karte.stil').count()
        p.fill('#ki-text', 'ENTWURF-TEST STIL-TEST schreib das aus'); p.press('#ki-text', 'Enter')
        p.wait_for_function(f"document.querySelectorAll('#ki-verlauf .karte.stil').length > {n0}", timeout=30000)
        stil_karte = p.locator('#ki-verlauf .karte.stil').last
        ok(p.locator('#antwort-text').input_value() == f'Hallo Anna,\n{STIL_GUT}\nGruß Joe', f'Floskeln nachgebessert ({p.locator("#antwort-text").input_value()!r})')
        ok('nachgebessert' in stil_karte.inner_text() and p.locator('.stil-warte').count() == 0, f'Karte „nachgebessert“ ({stil_karte.inner_text()!r})')
        if bilder: p.screenshot(path=str(bilder / 'breit-entwurf-stil-nachgebessert.png'))
        stil_karte.locator('button', has_text='Original').click()
        ok(p.locator('#antwort-text').input_value() == f'Hallo Anna,\n{STIL_SLOP}\nGruß Joe', '„Original“ setzt den unveränderten Vorschlag ein')
        stil_karte.locator('button', has_text='Nachgebessert').click()
        ok(p.locator('#antwort-text').input_value() == f'Hallo Anna,\n{STIL_GUT}\nGruß Joe', '„Nachgebessert“ tauscht zurück')
        stil_karte.locator('button', has_text='Original').click()
        p.locator('#ki-verlauf .karte button', has_text='Zurücknehmen').last.click()
        ok(p.locator('#antwort-text').input_value() == 'Hallo Anna,\ndas ist viel zu lang\nGruß Joe' and stil_karte.locator('button').count() == 0,
           'Zurücknehmen nach dem Tausch stellt den Text her, Tausch-Knopf weg')
        # ohne Markierung: Modell liefert trotzdem einen Block → nichts geändert
        p.click('#antwort-text'); p.evaluate("(() => { const t = $('#antwort-text'); t.setSelectionRange(5, 5); t.dispatchEvent(new Event('select')); })()"); time.sleep(0.2)
        ok('markiere' in p.locator('#ki-kontext .entwurf-pill').inner_text(), 'ohne Markierung: Hinweis „markiere …“')
        n0 = p.locator('#ki-verlauf .karte').count()
        p.fill('#ki-text', 'ENTWURF-TEST schreib alles neu'); p.press('#ki-text', 'Enter')
        p.wait_for_function(f"document.querySelectorAll('#ki-verlauf .karte').length > {n0}", timeout=15000)
        ok(p.locator('#antwort-text').input_value() == 'Hallo Anna,\ndas ist viel zu lang\nGruß Joe' and 'Nicht übernommen' in p.locator('#ki-verlauf .karte').last.inner_text(),
           'ohne Markierung bleibt der Entwurf unverändert')
        # Markierung, dann tippt Joe vor der Antwort weiter → nicht übernehmen
        p.evaluate("(() => { const t = $('#antwort-text'); t.focus(); t.setSelectionRange(0, 5); t.dispatchEvent(new Event('select')); })()")
        z = p.evaluate("(() => { const z = entwurfFuerKi(); $('#antwort-text').value = 'X' + $('#antwort-text').value; const b = el('div'); entwurfAnwenden(z, 'NEU', b); return b.textContent; })()")
        ok('inzwischen geändert' in z and p.locator('#antwort-text').input_value().startswith('XHallo'), 'Entwurf zwischendurch geändert: nichts übernommen')
        # Markierung über 8000 Zeichen: nicht änderbar (sonst ginge der Rest verloren)
        p.evaluate("(() => { const t = $('#antwort-text'); t.value = 'a'.repeat(9000); t.focus(); t.setSelectionRange(0, 9000); t.dispatchEvent(new Event('select')); })()"); time.sleep(0.2)
        ok('zu lang' in p.locator('#ki-kontext .entwurf-pill').inner_text() and p.evaluate("entwurfFuerKi().modus") == 'lesen', 'Markierung über 8000 Zeichen: nur lesen')
        p.evaluate("(() => { const t = $('#antwort-text'); t.value = 'XHallo'; t.dispatchEvent(new Event('input', { bubbles: true })); })()")
        # Blase ganz geleert: Entwurf weg
        p.evaluate("(() => { const t = $('#antwort-text'); t.value = ''; t.dispatchEvent(new Event('input', { bubbles: true })); })()"); time.sleep(0.4)
        ok(not [x for x in entw() if x['schluessel'] == 'blase:' + tid] and p.locator('#entwurf-ordner').count() == 0, 'Blase geleert: gespeicherter Entwurf weg')
        # In der Liste gelöscht → Blase bleibt beim Öffnen leer
        p.fill('#antwort-text', 'Wird gelöscht'); time.sleep(1.4)
        p.evaluate("zeigeEntwuerfe()"); p.locator('.entwurf-zeile button[aria-label="Entwurf löschen"]').first.click(); time.sleep(0.3)
        p.evaluate(f"oeffne('{tid}')"); p.wait_for_selector('#antwort:not([hidden])'); time.sleep(0.2)
        ok(p.locator('#antwort-text').input_value() == '' and not entw(), 'in der Liste gelöscht: Blase leer, Server leer')
        # anderes Gerät hat gesendet (Server-Entwurf weg) → Blase folgt beim Neuladen der Entwürfe
        p.fill('#antwort-text', 'Auf Gerät A'); time.sleep(1.4)
        urlopen(Request(basis + 'casa/api/entwurf/loeschen', json.dumps({'schluessel': 'blase:' + tid}).encode(), {'Content-Type': 'application/json', 'X-Casa': '1'}))
        p.evaluate("document.activeElement.blur()"); p.evaluate("ladeEntwuerfe()"); time.sleep(0.4)
        ok(p.locator('#antwort-text').input_value() == '', 'anderes Gerät hat gesendet: alter Text verschwindet')
        # leerer Entwurf: darf geschrieben werden
        p.click('#antwort-text'); p.fill('#antwort-text', 'Zum Verwerfen'); time.sleep(1.4)
        p.click('#antwort-weg'); time.sleep(0.3)
        ok(not [x for x in entw() if x['schluessel'] == 'blase:' + tid], 'Verwerfen löscht den gespeicherten Entwurf')
        p.click('#antwort-text'); time.sleep(0.1)
        ok('leer' in p.locator('#ki-kontext .entwurf-pill').inner_text(), 'leerer Entwurf: Pill „Entwurf leer“')
        n0 = p.locator('#ki-verlauf .karte').count()
        p.evaluate('kiOeffnen()'); p.wait_for_selector('#ki-text', state='visible')
        p.fill('#ki-text', 'ENTWURF-TEST schreib eine Antwort'); p.press('#ki-text', 'Enter')
        p.wait_for_function(f"document.querySelectorAll('#ki-verlauf .karte').length > {n0}", timeout=15000)
        ok(p.locator('#antwort-text').input_value() == 'Geschrieben vom Fake', 'leerer Entwurf wird befüllt')
        p.click('#antwort-weg'); time.sleep(0.3)
        # Formular „Antwort“ mit Zitat: leerer eigener Text → vor das Zitat, Zitat unverändert
        p.evaluate("document.body.classList.add('ki-ein')")   # Assistent eingeklappt (Standard in der Lese-Ansicht)
        p.evaluate("schreiben(letzteMail())"); p.wait_for_selector('#schreiben')
        zitat = p.locator('#schreiben textarea').input_value()
        ok(p.locator('#ki-text').is_visible(), 'Schreiben öffnet den Assistenten daneben')
        p.click('#schreiben textarea'); p.evaluate("$('#schreiben textarea').setSelectionRange(0, 0)"); time.sleep(0.1)
        n0 = p.locator('#ki-verlauf .karte').count()
        p.fill('#ki-text', 'ENTWURF-TEST schreib'); p.press('#ki-text', 'Enter')
        p.wait_for_function(f"document.querySelectorAll('#ki-verlauf .karte').length > {n0}", timeout=15000)
        if bilder: p.screenshot(path=str(bilder / 'breit-entwurf-formular.png'))
        ok(p.locator('#schreiben textarea').input_value() == 'Geschrieben vom Fake' + zitat and zitat.startswith('\n\n'), 'Formular: Text vor das Zitat, Zitat unverändert')
        time.sleep(1.4)
        e = [x for x in entw() if x['art'] == 'antwort']
        ok(len(e) == 1 and e[0]['thread'] == tid and e[0]['text'].startswith('Geschrieben vom Fake'), 'Formular-Entwurf gespeichert')
        ok(p.evaluate('entwurfFuerKi().thread') == tid, 'Antwort-Formular: Thread als Bezug für die Stilprüfung')
        # neue Mail: speichern, über die Liste „Entwürfe“ wieder öffnen, verwerfen + rückgängig
        p.click('#neu-kopf'); p.wait_for_selector('#schreiben')
        p.fill('#schreiben input[name="to"]', 'bertha@beispiel.example'); p.fill('#schreiben input[name="subject"]', 'Entwurf-Test')
        p.fill('#schreiben textarea', 'Neue Mail im Entwurf'); time.sleep(1.4)
        p.click('#schreiben textarea')
        ok(p.evaluate('entwurfFuerKi().thread') is None, 'neue Mail: kein Bezugs-Thread für die Stilprüfung')
        p.reload(); p.wait_for_selector('.thr'); p.wait_for_selector('#entwurf-ordner')
        ok(p.locator('#entwurf-ordner .neu-n').inner_text() == '2', 'Ordner zählt 2 Entwürfe (Formular-Antwort + neu)')
        p.click('#entwurf-ordner'); p.wait_for_selector('.entwurfliste')
        ok(p.locator('.entwurf-auf').count() == 2 and 'Entwurf-Test' in p.locator('.entwurf-auf').first.inner_text(), 'Liste „Entwürfe“, neueste oben')
        if bilder: p.screenshot(path=str(bilder / 'breit-entwuerfe-liste.png'))
        p.locator('.entwurf-auf').first.click(); p.wait_for_selector('#schreiben')
        ok(p.locator('#schreiben input[name="to"]').input_value() == 'bertha@beispiel.example' and p.locator('#schreiben textarea').input_value() == 'Neue Mail im Entwurf',
           'neue Mail aus der Liste wieder geöffnet')
        p.click('#schreiben button[name="verwerfen"]'); time.sleep(0.4)
        ok(not [x for x in entw() if x['art'] == 'neu'], 'Verwerfen löscht die neue Mail')
        p.locator('#toast button', has_text='Rückgängig').click(); p.wait_for_selector('#schreiben'); time.sleep(1.4)
        ok([x['betreff'] for x in entw() if x['art'] == 'neu'] == ['Entwurf-Test'], 'Rückgängig nach Verwerfen: Entwurf wieder da')
        # Senden löscht den Entwurf
        p.click('#schreiben button[type="submit"]'); p.wait_for_function("!document.querySelector('#schreiben')", timeout=15000); time.sleep(0.5)
        ok(not [x for x in entw() if x['art'] == 'neu'], 'nach dem Senden ist der Entwurf weg')
        # Formular-Antwort ohne eigenen Text wird kein Entwurf
        n_vor = len(entw())
        p.evaluate(f"oeffne('{tid}')"); p.wait_for_selector('#antwort:not([hidden])'); p.evaluate("schreiben(letzteMail(), null, 'weiterleiten')"); p.wait_for_selector('#schreiben')
        p.fill('#schreiben input[name="to"]', 'x@y.example'); time.sleep(1.4)
        e = [x for x in entw() if x['art'] == 'weiterleiten']
        ok(len(e) == 1 and 'weiter' in e[0], 'Weiterleiten: Entwurf mit Anhang-Auswahl gespeichert')
        p.fill('#schreiben input[name="to"]', ''); time.sleep(0.4)
        ok(len(entw()) == n_vor, 'Formular zurück im Ausgangszustand: kein Entwurf')
        p.evaluate("setModus('uebersicht')")
        p.click('#entwurf-ordner'); p.wait_for_selector('.entwurfliste')
        p.locator('.entwurf-zeile button[aria-label="Entwurf löschen"]').first.click(); time.sleep(0.4)
        ok(not entw() and p.locator('#entwurf-ordner').count() == 0, 'Löschen in der Liste, Ordner verschwindet')
        ok(not p.jsfehler, f'keine JS-Fehler {p.jsfehler}')
        p.close()

        # Ordner „Gesendet“ als Reiter, Zeilen zeigen die Empfänger
        print('Gesendet + Links')
        p = neue_seite(b, 1440, 900, filter=False)
        p.locator('#kategorien .ordner', has_text='Gesendet').click()
        p.wait_for_function("() => document.querySelector('.thr .wer')?.textContent.startsWith('An: ')", timeout=5000)
        wer = p.locator('.thr .wer').all_inner_texts()
        ok(p.locator('#filter').is_hidden() and 'An: Bertha Beispiel' in wer, f'Reiter „Gesendet“ sichtbar, Zeile nennt den Empfänger ({wer})')
        ok(p.locator('#kategorien .ordner[aria-pressed="true"]').inner_text() == 'Gesendet', 'Reiter „Gesendet“ hervorgehoben')
        if bilder: p.screenshot(path=str(bilder / 'breit-gesendet.png'))
        p.locator('#kategorien .ordner', has_text='Eingang').click(); time.sleep(0.8)
        ok(not any(w.startswith('An: ') for w in p.locator('.thr .wer').all_inner_texts()), 'zurück im Eingang: wieder Absender')
        # Links: Textansicht
        text = 'a https://x.example/p_(1). (siehe www.y.example/z) <http://z.example/q?a=1&b=2> javascript:alert(1)\n> https://zitat.example/!'
        links = p.evaluate("t => [...textMitZitaten(t).querySelectorAll('a')].map(a => [a.textContent, a.getAttribute('href'), a.target, a.rel])", text)
        ok([l[1] for l in links] == ['https://x.example/p_(1)', 'https://www.y.example/z', 'http://z.example/q?a=1&b=2', 'https://zitat.example/'],
           f'Text: URLs werden Links, ohne Satzzeichen ({links})')
        ok(all(l[2] == '_blank' and 'noopener' in l[3] for l in links), 'Links öffnen im neuen Tab')
        ok(p.evaluate("t => textMitZitaten(t).textContent.includes('(siehe www.y.example/z)')", text), 'Text bleibt unverändert')
        # Links: HTML-Mail im Sandbox-Iframe
        such(p, 'id:extern@test'); p.wait_for_selector('.thr'); p.locator('.thr').first.click(); p.wait_for_selector('.msg[open] iframe.htmlrahmen')
        fr = p.frame_locator('.msg[open] iframe.htmlrahmen')
        fr.locator('a[href="https://nackt.example/a?b=1"]').wait_for(timeout=5000)
        ok(fr.locator('a[href="https://selbst.example/"]').get_attribute('target') == '_blank', 'HTML: target=_self wird neuer Tab')
        p.context.route(re.compile(r'https://nackt\.example/.*'), lambda r: r.fulfill(body='ok'))
        with p.expect_popup(timeout=5000) as neu: fr.locator('a[href="https://nackt.example/a?b=1"]').click()
        neu.value.wait_for_url('https://nackt.example/**', timeout=5000)
        ok(neu.value.url == 'https://nackt.example/a?b=1', f'HTML: Klick auf nackte URL öffnet neuen Tab ({neu.value.url})')
        ok(not p.jsfehler, f'keine JS-Fehler {p.jsfehler}')
        p.close()

        # Pakete-Leiste: erst verborgen (leere DB), dann aktive Sendung + Zugestellt-Abschnitt, Zustand gemerkt
        print('Pakete')
        ctx = b.new_context(viewport={'width': 1440, 'height': 900}, device_scale_factor=2)
        p = ctx.new_page()
        p.add_init_script('window.casaStandTakt = 0')
        p.goto(basis); p.wait_for_selector('.thr')
        tid = nm('search', 'id:extern@test').strip().split(':', 1)[1].split()[0]   # Textformat: „thread:<id>  …“
        db = tmp / 'casa' / 'pakete.db'
        for _ in range(40):                       # erste Seite: DB anlegen + Erst-Scan abwarten
            if db.exists() and p.evaluate("fetch('/casa/api/pakete').then(r => r.json()).then(d => !d.laeuft)"):
                break
            time.sleep(0.25)
        ok(p.locator('#pakete-leiste').is_hidden(), 'Leiste verborgen, solange nichts aktiv ist')
        con = sqlite3.connect(db)
        con.executescript(f"""
          INSERT INTO orders (id, hersteller, shop, bestellnr, artikel, status) VALUES
            (1,'amazon','Testshop','220-1234567-1234567','SPAX Schrauben','unterwegs'),
            (2,'dhl',NULL,NULL,NULL,'zugestellt');
          INSERT INTO sendungen (id, sendungsnummer, order_id, hersteller, shop, artikel, status) VALUES
            (1,'149990000000001',1,'amazon','Testshop','SPAX Schrauben','unterwegs'),
            (2,'239260426597',2,'dhl',NULL,'Andere Sendung','zugestellt');
          INSERT INTO events (sendung_id, phase, zeit, thread) VALUES (1,'unterwegs',{int(time.time())},{tid!r});
        """)
        con.commit(); con.close()
        p.reload(); p.wait_for_selector('#pakete-leiste:not([hidden])')
        ok('1 unterwegs' in p.locator('#pakete-leiste .pak-toggle').inner_text(), 'Leiste zeigt „1 unterwegs“')
        vorschau = p.locator('#pakete-leiste .pak-vorschau').inner_text()   # CSS macht den Status-Span gross
        ok('UNTERWEGS' in vorschau and 'Testshop' in vorschau, f'Vorschau-Zeile nennt Status und Shop ({vorschau!r})')
        p.click('#pakete-leiste .pak-toggle'); p.wait_for_selector('#pakete-auf')
        ok('SPAX Schrauben' in p.locator('#pakete-auf').inner_text(), 'Ausgeklappt: aktive Sendung mit Artikel')
        auf = p.locator('#pakete-auf').inner_text()
        ok('ZUGESTELLT (1)' in auf and 'Andere Sendung' in auf, 'Ausgeklappt: Abschnitt „Zugestellt“ mit der Lieferung')
        p.click('#pakete-leiste .pak-toggle'); p.wait_for_selector('#pakete-leiste .pak-vorschau')   # wieder zuklappen
        p.locator('#pakete-leiste .pak-z').click()
        try:
            p.wait_for_function("document.querySelector('#mail-titel')?.textContent.includes('Extern HTML')", timeout=8000)
            chip_oeffnet = True
        except Exception:
            chip_oeffnet = False
        ok(chip_oeffnet, 'Klick auf den Vorschau-Chip öffnet die Quellmail')
        p.click('#pakete-leiste .pak-toggle'); p.wait_for_selector('#pakete-auf')
        p.locator('#pakete-auf .pak-zeile').first.click()
        p.wait_for_selector('#mail', state='visible')
        try:
            p.wait_for_function("document.querySelector('#mail')?.innerText.includes('Extern HTML')", timeout=8000)
            geoeffnet = True
        except Exception:
            geoeffnet = False
        dbg = p.evaluate("t => fetch('/api/thread/?thread=' + t).then(r => r.json()).then(a => [a.length, document.querySelector('#mail-titel').textContent])", tid)
        ok(geoeffnet, f'Klick auf Sendung öffnet die Quellmail (tid={tid!r}, thread-api={dbg!r})')
        p2 = ctx.new_page()   # gleicher Context → localStorage geteilt
        p2.add_init_script('window.casaStandTakt = 0')
        p2.goto(basis); p2.wait_for_selector('#pakete-auf')
        ok(p2.locator('#pakete-leiste .pak-toggle').get_attribute('aria-expanded') == 'true', 'Ausgeklappt-Zustand bleibt gemerkt (localStorage)')
        p2.close(); p.close()
        p = neue_seite(b, 412, 900)
        p.wait_for_selector('#pakete-leiste:not([hidden])')
        ok(p.locator('#pakete-leiste').bounding_box()['width'] <= 412 and p.locator('#pakete-leiste .pak-vorschau').is_visible(),
           'Handy (412): Leiste sichtbar, innerhalb der Breite')
        if bilder: p.screenshot(path=str(bilder / 'handy-pakete.png'))
        ok(not p.jsfehler, f'keine JS-Fehler auf der Pakete-Seite {p.jsfehler}')
        p.close()
        b.close()
finally:
    srv.terminate(); srv.wait(5); llm.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)

print(f'\n{"FEHLER: " + str(len(fehler)) if fehler else "alles grün"}')
sys.exit(1 if fehler else 0)
