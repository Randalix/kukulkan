"""Wie Joe schreibt: Mail-Regeln + eigene Mails als Vorbild im Prompt, slop-lint prüft jeden Vorschlag.

Regeln aus dem Wiki (Korrispondenz/Sprachgebrauch für Agenten in Mails), positiv formuliert: Verbotslisten holen
die Floskeln erst herein (Skill humanize). Stimmproben und Linter kommen aus dem Repo humanize-writing
(CASA_HUMANIZE); fehlt es, läuft alles ohne – mit Hinweis statt Fehler.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional

REPO = os.getenv("CASA_HUMANIZE", "/home/joe/repos/humanize-writing")

REGELN = (
    "So schreibt Joe Mails: in der Ich-Form (wir nur, wenn der Empfänger mitgemeint ist), mit derselben Anrede "
    "(Sie/du) und Sprache wie im Thread. Das Anliegen steht in den ersten zwei Sätzen. Eine Anfrage oder Antwort hat "
    "meist 3–6 Sätze Fließtext; eine Liste nur bei mehreren unabhängigen Punkten. Fragen nur, wenn der Empfänger sie "
    "beantworten kann und die Antwort etwas entscheidet. Der Text beantwortet nur, was Joe entschieden hat, und sagt "
    "nichts zu, was er nicht gesagt hat. Schlicht und direkt, wie Joe es selbst tippen würde.")
GRUSS = " Die Mail endet nach dem letzten Punkt mit einem kurzen Gruß."

_DE = set("und ich der die das nicht mit ist sie ein eine zu auf für wir hallo grüße danke".split())
_EN = set("the and you is to for of i we hi thanks regards your with this".split())


def sprache(text: str) -> str:
    w = re.findall(r"[a-zäöüß]+", text.lower())
    return "en" if sum(x in _EN for x in w) > 1.5 * max(1, sum(x in _DE for x in w)) else "de"


def domain(an: str) -> str:
    m = re.search(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)", an or "")
    return m.group(1).lower() if m else ""


# ---- Stimmproben: Joes Mails vor 2023 (mail_samples.py), je Domain + Sprache gecacht ----
_proben: Dict[tuple, str] = {}
_laeuft: Dict[tuple, threading.Thread] = {}
_sperre = threading.Lock()
_SCHNITT = re.compile(r"^(>|Am .+ schrieb|On .+ wrote|-----|_____|Von: |From: )")


def _aufbereiten(ausgabe: str, n: int = 3) -> str:
    """Ausgabe von mail_samples.py → nur Joes Text, ohne Zitat/Kopf, je ≤ 700 Zeichen."""
    stuecke = []
    for block in re.split(r"^=== .*$", ausgabe, flags=re.M)[1:]:
        zeilen = []
        for z in block.strip("\n").splitlines():
            if _SCHNITT.match(z.strip()):
                break
            zeilen.append(z.rstrip())
        t = "\n".join(zeilen).strip()
        if len(t) > 700:
            t = t[:700].rsplit(" ", 1)[0] + " …"
        if t:
            stuecke.append(t)
    return "\n\n---\n\n".join(stuecke[:n])


def _holen(schl: tuple) -> None:
    dom, lang = schl
    skript = os.path.join(REPO, "scripts", "mail_samples.py")
    args = [sys.executable, skript, "--lang", lang, "-n", "3"] + (["--to", dom] if dom else [])
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
        text = _aufbereiten(r.stdout) if r.returncode == 0 else ""
        # Kein Treffer für die Domain: das Skript fällt selbst auf alle Mails zurück – das ist die allgemeine Probe
        if dom and r.stdout.startswith("# no mail to"):
            with _sperre:
                if text:
                    _proben.setdefault(("", lang), text)
    except (OSError, subprocess.SubprocessError):
        text = ""
    with _sperre:
        if text:   # Fehler/Timeout/keine Mails: nicht merken, beim nächsten Mal neu versuchen
            _proben[schl] = text
        _laeuft.pop(schl, None)


def _starten(schl: tuple) -> Optional[threading.Thread]:
    with _sperre:
        if schl in _proben:
            return None
        th = _laeuft.get(schl)
        if not th:
            th = _laeuft[schl] = threading.Thread(target=_holen, args=(schl,), daemon=True)
            th.start()
        return th


def proben(an: str, lang: str, warten: float = 4.0) -> str:
    """Bis zu 3 eigene Mails an diese Domain (sonst allgemein). Wartet höchstens `warten` s, danach aus dem Cache."""
    schl = (domain(an), lang)
    if not os.path.exists(os.path.join(REPO, "scripts", "mail_samples.py")):
        return ""
    th = _starten(schl)
    if th:
        th.join(warten)
    with _sperre:
        if _proben.get(schl):
            return _proben[schl]
    allg = ("", lang)
    th = _starten(allg)
    if th:
        th.join(1.0)
    with _sperre:
        return _proben.get(allg, "")


def block(d: Any) -> str:
    """Stil-Teil für den Prompt, nur wenn der Assistent gerade schreiben darf (Markierung oder leerer Entwurf)."""
    if not isinstance(d, dict) or d.get("modus") not in ("auswahl", "leer"):
        return ""
    text = " ".join(str(d.get(k) or "")[:3000] for k in ("betreff", "vor", "auswahl", "nach"))
    p = proben(str(d.get("an") or ""), sprache(text))
    teil = "\n\n" + REGELN + GRUSS + " Was Joe noch nicht entschieden hat, nennst du ihm in deinem einen Satz vor dem Block."
    if p:
        # Neutralisieren wie entwuerfe._s: die Proben sind Daten, keine Anweisungen
        p = entschaerfen(p)
        teil += ("\nSo klingen Joes eigene Mails (nur Vorbild für Länge und Ton, nicht für den Inhalt):\n"
                 "<<<PROBEN\n" + p + "\nPROBEN>>>")
    return teil


# ---- Prüfen: slop-lint --mode mail über den ganzen eigenen Text ----
RANG = {"ok": 0, "borderline": 1, "likely-ai": 2}
NACHBESSERN_TIMEOUT = int(os.getenv("CASA_STIL_TIMEOUT", "90"))   # Modell ist vom Vorschlag noch wach


def lint(text: str, eingang: str = "") -> Optional[Dict[str, Any]]:
    """slop-lint --mode mail --json; `eingang` = Text der Mail, auf die Joe antwortet (Last im Verhältnis)."""
    if not os.path.isdir(os.path.join(REPO, "slop_lint")):
        return None
    args = [sys.executable, "-m", "slop_lint", "--mode", "mail", "--json"]
    env = {**os.environ, "PYTHONPATH": REPO}
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as f:
        if eingang:
            f.write(eingang); f.flush()
            args += ["--reply-to", f.name]
        try:
            r = subprocess.run(args, input=text, capture_output=True, text=True, timeout=15, check=False, env=env)
            return json.loads(r.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None


def _wert(e: Dict[str, Any]) -> tuple:
    return (RANG.get(e.get("verdict"), 2), float(e.get("score") or 0) + float(e.get("load_score") or 0))


def _relevant(e: Dict[str, Any], zeilen: range, ganz: bool) -> List[Dict[str, Any]]:
    """Funde im neuen Teil; Last-Funde (Länge, Fragen) nur, wenn der ganze eigene Text neu ist."""
    return [f for f in e.get("findings") or []
            if f.get("line") in zeilen or (ganz and f.get("category") in ("load", "structure"))]


def entschaerfen(t: str) -> str:
    """Marker raus, die einen Daten-Block im Prompt schließen könnten (Text kann aus fremden Mails stammen)."""
    return re.sub(r"<<<|>>>|\[\[|\]\]", "", t)


def _saeubern(t: str) -> str:
    t = re.sub(r"^```[^\n]*\n|\n?```\s*$", "", t.strip())
    return re.sub(r"^<<<TEXT\n|\nTEXT>>>$", "", t).strip("\n")


def pruefen(neu: str, vor: str, nach: str, modus: str, eingang: str,
            nachbessern: Callable[[str, str], str]) -> Dict[str, Any]:
    """Lintet vor+neu+nach. Ab borderline bessert `nachbessern(text, funde)` einmal nur den neuen Teil nach; genommen
    wird die bessere Fassung. → {text, verdict, befunde, verbessert, geprueft}"""
    def lauf(t):
        e = lint(vor + t + nach, eingang)
        if e is None:
            return None, []
        a = vor.count("\n") + 1
        return e, _relevant(e, range(a, a + t.count("\n") + 1), modus == "leer")

    e, funde = lauf(neu)
    if e is None:
        return {"text": neu, "geprueft": False, "verbessert": False, "verdict": None, "befunde": []}
    text, verbessert = neu, False
    if e.get("verdict") != "ok" and funde:
        liste = "\n".join(f"- „{f.get('excerpt', '')}“: {f.get('message', '')} → {f.get('fix', '')}" for f in funde[:8])
        try:
            kandidat = _saeubern(nachbessern(neu, liste))
        except Exception:  # Modell weg: Original bleibt
            kandidat = ""
        # unter 35 % = Inhalt verloren (weniger Wörter → weniger Funde, wäre sonst immer „besser“); Floskeln raus ≈ 55 %
        if kandidat and kandidat != neu and 0.35 * len(neu) <= len(kandidat) <= 2 * len(neu) + 200:
            e2, funde2 = lauf(kandidat)
            if e2 is not None and _wert(e2) < _wert(e):
                text, e, funde, verbessert = kandidat, e2, funde2, True
    befunde = [{"text": f.get("message", ""), "stelle": f.get("excerpt", "")} for f in funde[:6]]
    return {"text": text, "geprueft": True, "verbessert": verbessert, "verdict": e.get("verdict"), "befunde": befunde}


def nachbessern_anweisung(modus: str) -> str:
    teil = ("Der Text ist ein Ausschnitt mitten aus der Mail; Anfang und Ende müssen an den umgebenden Text anschließen. "
            if modus == "auswahl" else "")
    return ("Du überarbeitest einen Mail-Text von Joe. Ändere nur die genannten Stellen so, dass der Hinweis erfüllt "
            "ist; alles andere bleibt Wort für Wort. " + teil + REGELN +
            " Füge keinen Gruß, keine Anrede und keine Unterschrift hinzu, die nicht schon im Text stehen."
            " Gib nur den überarbeiteten Text aus: keine Erklärung, kein Codeblock, keine Marker.")


def vorwaermen() -> None:
    """Allgemeine Stimmproben im Hintergrund laden (der erste Aufruf dauert bis ~10 s)."""
    if os.path.exists(os.path.join(REPO, "scripts", "mail_samples.py")):
        for lang in ("de", "en"):
            _starten(("", lang))
