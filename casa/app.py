"""casa: eigene Oberfläche (casa/web) auf dem kukulkan-Backend.

Start (Entwicklung):  .venv/bin/python casa/app.py [--port 8791]
Upstream-Code bleibt unverändert: Wir erzeugen die kukulkan-App, ersetzen die
beiden Routen, die den SolidJS-Client ausliefern, und ergänzen /casa/api/*.

CASA_READONLY (Default "1"): Alle schreibenden Endpunkte antworten mit 403.
Erst abschalten, wenn Tag/Group per POST + Header laufen (CSRF, siehe Plan).
"""
import argparse
import os
import sys
from pathlib import Path

from flask import abort, current_app, jsonify, request, send_from_directory

HIER = Path(__file__).resolve().parent
sys.path.insert(0, str(HIER.parent / "server" / "src"))
import kukulkan  # noqa: E402

WEB = HIER / "web"

# Pfade, die Daten ändern oder Prozesse starten. Teils per GET erreichbar.
SCHREIBEND = ("/api/tag/", "/api/tag_batch/", "/api/group/", "/api/send",
              "/api/edit_external")

# Gespeicherte Suchen für die linke Spalte (Name, notmuch-Query).
SUCHEN = [
    ("Posteingang", "tag:inbox"),
    ("Ungelesen", "tag:inbox and tag:unread"),
    ("Arbeit", "tag:work"),
    ("Markiert", "tag:flagged"),
    ("Gesendet", "tag:sent and date:8w.."),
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
        tags = sorted(t for t in g["allTags"]
                      if t not in ("inbox", "unread", "sent", "new", "attachment",
                                   "replied", "passed", "signed", "encrypted"))
        return jsonify({"suchen": suchen, "tags": tags, "nurLesen": nur_lesen,
                        "konten": [a.get("email") for a in g["accounts"]]})

    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    create_app().run(host=a.host, port=a.port, threaded=True)
