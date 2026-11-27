"""casa: eigene Oberfläche (casa/web) auf dem kukulkan-Backend.

Start (Entwicklung):  .venv/bin/python casa/app.py [--port 8791]
Upstream-Code bleibt unverändert: Wir erzeugen die kukulkan-App, ersetzen die
beiden Routen, die den SolidJS-Client ausliefern, und ergänzen /casa/api/*.

CASA_READONLY (Default "1"): Alle schreibenden UPSTREAM-Endpunkte antworten mit 403
(sie ändern teils per GET → CSRF). Die eigenen /casa/api/* schreiben nur per POST/DELETE
mit JSON und Header X-Casa: 1 (erzwingt CORS-Preflight, den wir nie erlauben) und
prüfen Origin. Der Assistent (casa/ki.py) macht nur Vorschläge; angewendet wird per Klick.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

from flask import Response, abort, jsonify, request, send_from_directory, stream_with_context

HIER = Path(__file__).resolve().parent
sys.path.insert(0, str(HIER.parent / "server" / "src"))
import kukulkan  # noqa: E402

sys.path.insert(0, str(HIER))
import ki  # noqa: E402
import regeln  # noqa: E402

WEB = HIER / "web"

# Pfade, die Daten ändern oder Prozesse starten. Teils per GET erreichbar.
SCHREIBEND = ("/api/tag/", "/api/tag_batch/", "/api/group/", "/api/send",
              "/api/edit_external")

# Gespeicherte Suchen für die linke Spalte (Name, notmuch-Query).
SUCHEN = [
    ("Posteingang", "tag:inbox"),
    ("Ungelesen", "tag:inbox and tag:unread"),
    ("Markiert", "tag:flagged"),
    ("Gesendet", "tag:sent and date:8w.."),
    ("Spam", "tag:spam and date:8w.."),
]


def create_app():
    app = kukulkan.create_app()
    nur_lesen = os.getenv("CASA_READONLY", "1") != "0"

    @app.before_request
    def sperre_schreiben():
        if nur_lesen and request.path.startswith(SCHREIBEND):
            abort(403, description="Nur-Lesen-Modus (CASA_READONLY)")

    def index(path: str = ""):
        datei = WEB / path
        if path and datei.is_file() and WEB in datei.resolve().parents:
            return send_from_directory(WEB, path)
        return send_from_directory(WEB, "index.html")

    # Upstream-Endpunkte für "/" und "/<path>" auf unsere Seite umbiegen.
    app.view_functions["send_index"] = index
    app.view_functions["send_js"] = index

    @app.route("/casa/api/meta")
    def meta():
        db = kukulkan.get_db()
        g = kukulkan.get_globals()
        suchen = [{"name": n, "query": q,
                   "anzahl": db.count_messages(f"({q}) and tag:unread")}
                  for n, q in SUCHEN]
        kats = [dict(k, query=f"tag:{k['tag']} and tag:inbox",
                     anzahl=db.count_messages(f"tag:{k['tag']} and tag:inbox and tag:unread"))
                for k in regeln.kategorien()]
        tags = sorted(t for t in g["allTags"]
                      if t not in ("inbox", "unread", "sent", "new", "attachment",
                                   "replied", "passed", "signed", "encrypted", regeln.MARKER))
        return jsonify({"suchen": suchen, "kategorien": kats, "tags": tags,
                        "nurLesen": nur_lesen, "regeln": regeln.regeln(),
                        "themen": regeln.themen(),
                        "modell": ki.MODELL,
                        "konten": [a.get("email") for a in g["accounts"]]})

    # ---- eigene schreibende Endpunkte: CSRF-Schutz ------------------------
    @app.before_request
    def casa_csrf():
        if not request.path.startswith("/casa/api/") or request.method in ("GET", "HEAD"):
            return None
        if request.headers.get("X-Casa") != "1" or not request.is_json:
            abort(403, description="Header X-Casa/JSON fehlt")
        herkunft = request.headers.get("Origin")
        if herkunft and urlparse(herkunft).netloc != request.host:
            abort(403, description="Fremde Herkunft")
        return None

    @app.errorhandler(regeln.RegelFehler)
    def regel_fehler(e):
        return jsonify({"fehler": str(e)}), 400

    @app.errorhandler(ki.KiFehler)
    def ki_fehler(e):
        return jsonify({"fehler": str(e)}), 502

    def thread_ids() -> list:
        ids = (request.get_json() or {}).get("threads") or []
        if not isinstance(ids, list) or len(ids) > 200 or not all(
                isinstance(i, str) and i.isalnum() for i in ids):
            abort(400, description="threads: Liste von Thread-IDs (max. 200)")
        return ids

    def thread_info(db, tid: str) -> dict:
        for t in db.threads(f"thread:{tid}", exclude_tags=[]):
            return {"authors": [a.strip() for a in (t.authors or "").replace("|", ",").split(",")],
                    "subject": t.subject or "", "tags": sorted(t.tags)}
        abort(404, description=f"Thread {tid} fehlt")

    @app.route("/casa/api/kategorisieren", methods=["POST"])
    def kategorisieren():
        """Vorschläge: {thread_id: tag}. Ändert nichts."""
        db = kukulkan.get_db()
        ids = thread_ids()
        threads = [dict(thread_info(db, tid), nr=str(n)) for n, tid in enumerate(ids)]
        roh = ki.kategorisiere(threads, regeln.kategorien())
        return jsonify({"vorschlaege": {ids[int(n)]: tag for n, tag in roh.items()
                                        if n.isdigit() and int(n) < len(ids)}})

    @app.route("/casa/api/kategorie", methods=["POST"])
    def kategorie_setzen():
        """{zuordnung: {thread_id: tag}} → setzt die Kategorie, entfernt andere Kategorien."""
        zu = (request.get_json() or {}).get("zuordnung") or {}
        kat_tags = {k["tag"] for k in regeln.kategorien()}
        if not isinstance(zu, dict) or len(zu) > 200:
            abort(400)
        n = 0
        for tid, tag in zu.items():
            if not (isinstance(tid, str) and tid.isalnum()) or tag not in kat_tags:
                abort(400, description=f"Ungültig: {tid} → {tag}")
            n += regeln.tagge(f"thread:{tid}", [tag], sorted(kat_tags - {tag}))
        return jsonify({"nachrichten": n})

    @app.route("/casa/api/regel/vorschlag", methods=["POST"])
    def regel_vorschlag():
        d = request.get_json() or {}
        tid = d.get("thread", "")
        if not (isinstance(tid, str) and tid.isalnum()):
            abort(400)
        db = kukulkan.get_db()
        msg = next(iter(db.messages(f"thread:{tid}", exclude_tags=[])), None)
        if msg is None:
            abort(404)
        beispiel = {"from": kukulkan.get_header(msg, "from") or "",
                    "to": kukulkan.get_header(msg, "to") or "",
                    "subject": kukulkan.get_header(msg, "subject") or ""}
        roh = ki.regel_vorschlag(beispiel, str(d.get("wunsch") or "")[:300],
                                 sorted(t["tag"] for t in regeln.kategorien()))
        return jsonify(pruefe_regel(db, roh))

    def pruefe_regel(db, roh: dict) -> dict:
        r = regeln.normalisiere(db, roh)
        r["beispiele"] = [t.subject for _, t in zip(range(5), db.threads(r["query"]))]
        return r

    @app.route("/casa/api/regel/pruefen", methods=["POST"])
    def regel_pruefen():
        return jsonify(pruefe_regel(kukulkan.get_db(), request.get_json() or {}))

    @app.route("/casa/api/regel", methods=["POST"])
    def regel_speichern():
        d = request.get_json() or {}
        r = regeln.normalisiere(kukulkan.get_db(), d.get("regel") or {})
        kukulkan.close_db()  # Lesehandle vor dem Schreiben schließen
        gespeichert = regeln.speichere(r)
        n = regeln.tagge(r["query"], r["plus"], r["minus"]) if d.get("anwenden") else 0
        return jsonify({"regel": gespeichert, "angewendet": n})

    @app.route("/casa/api/regel/<rid>", methods=["DELETE"])
    def regel_loeschen(rid: str):
        if not regeln.loesche(rid):
            abort(404)
        return jsonify({"ok": True})

    # Rückgängig-Schnappschüsse im Speicher (gunicorn: 1 Worker, mehrere Threads)
    import threading, time as _time, uuid as _uuid
    schnappschuesse: dict = {}
    schnapp_lock = threading.Lock()

    @app.route("/casa/api/aktion", methods=["POST"])
    def aktion():
        d = request.get_json() or {}
        name = d.get("aktion")
        if name == "rueckgaengig":
            with schnapp_lock:
                eintrag = schnappschuesse.pop(str(d.get("token")), None)
            if not eintrag:
                abort(410, description="Rückgängig nicht mehr möglich")
            return jsonify({"wiederhergestellt": regeln.rueckgaengig(eintrag[1])})
        ids = thread_ids()
        vorher = regeln.aktion(ids, name)
        token = _uuid.uuid4().hex
        with schnapp_lock:
            jetzt = _time.time()
            for k in [k for k, (t, _) in schnappschuesse.items() if jetzt - t > 600]:
                del schnappschuesse[k]
            while len(schnappschuesse) >= 100:
                schnappschuesse.pop(next(iter(schnappschuesse)))
            schnappschuesse[token] = (jetzt, vorher)
        return jsonify({"nachrichten": len(vorher), "token": token})

    @app.route("/casa/api/themen", methods=["POST"])
    def themen_erzeugen():
        """Lässt das Modell aktuelle Themen bilden. Eingabe: die neuesten 400 Inbox-Mails,
        gruppiert nach Absender-Domain (echte Adressen, damit from:-Queries stimmen)."""
        db = kukulkan.get_db()
        gruppen: dict = {}
        for _, msg in zip(range(400), db.messages("tag:inbox", sort=kukulkan.notmuch2.Database.SORT.NEWEST_FIRST)):
            von = kukulkan.get_header(msg, "from") or ""
            adr = (re.search(r"[\w.+-]+@([\w-]+\.)*([\w-]+\.[\w-]+)", von) or [None])[0] or von
            dom = adr.split("@")[-1].lower()
            g = gruppen.setdefault(dom, {"domain": dom, "n": 0, "adressen": set(), "betreffs": []})
            g["n"] += 1
            g["adressen"].add(adr.lower())
            b = kukulkan.get_header(msg, "subject") or ""
            if len(g["betreffs"]) < 3 and b not in g["betreffs"]:
                g["betreffs"].append(b)
        top = sorted(gruppen.values(), key=lambda g: -g["n"])[:45]
        roh = ki.themen(top, regeln.kategorien())
        return jsonify(regeln.themen_speichern(db, roh))

    @app.route("/casa/api/chat", methods=["POST"])
    def chat():
        """Streamt die Antwort des lokalen Modells als Text."""
        d = request.get_json() or {}
        verlauf = [m for m in (d.get("verlauf") or [])[-12:]
                   if isinstance(m, dict) and m.get("role") in ("user", "assistant")
                   and isinstance(m.get("content"), str)]
        if not verlauf or verlauf[-1]["role"] != "user":
            abort(400)
        kontext = ""
        tid = d.get("thread")
        if isinstance(tid, str) and tid.isalnum():
            db = kukulkan.get_db()
            teile = []
            for msg in db.messages(f"thread:{tid}", exclude_tags=[],
                                   sort=kukulkan.notmuch2.Database.SORT.OLDEST_FIRST):
                try:
                    text = kukulkan.get_nested_body(kukulkan.email_from_notmuch(msg))[0]
                except Exception:  # kaputte Mail: nur Kopf
                    text = ""
                teile.append(f"Von: {kukulkan.get_header(msg, 'from')}\n"
                             f"Datum: {kukulkan.get_header(msg, 'date')}\n"
                             f"Betreff: {kukulkan.get_header(msg, 'subject')}\n\n{text[:6000]}")
            kontext = "\n\n---\n\n".join(teile)[-24000:]
        system = ("Du bist Joes Mail-Assistent in seinem Webmailer. Antworte knapp auf Deutsch. "
                  "Du kannst nichts senden, löschen oder taggen; für Kategorien und Regeln gibt es "
                  "Knöpfe in der Oberfläche. " + ki.UNTRUSTED)
        if kontext:
            system += "\n\nGeöffnete Unterhaltung:\n<<<MAIL\n" + kontext + "\nMAIL>>>"
        nachrichten = [{"role": "system", "content": system}] + [
            {"role": m["role"], "content": m["content"][:4000]} for m in verlauf]

        def strom():
            try:
                for stueck in ki.chat_stream(nachrichten):
                    yield stueck
            except ki.KiFehler as e:
                yield f"\n[{e}]"
        return Response(stream_with_context(strom()), mimetype="text/plain; charset=utf-8",
                        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})

    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    create_app().run(host=a.host, port=a.port, threaded=True)
