/* casa: Aktionen des lokalen Assistenten als Karten („Übernehmen“), gemeinsam für assistent.html und index.html.
   Das Modell hängt ```json {"aktionen": […]}``` an; /casa/api/aktionen/pruefen liefert Karten,
   /casa/api/aktionen/anwenden prüft erneut und schreibt (casa/aktionen.py).
   Plan: wiki „Assistent-Aktionen — lokaler Assistent trägt Aufgaben, Termine und Notizen ein (Plan)“. */
'use strict';
(() => {
  const css = `
  .karten { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
  .karte { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 6px 8px; border: 1px solid var(--linie); border-radius: 10px; background: var(--papier); font-size: 13px; white-space: normal; }
  .karte span { flex: 1; }
  .karte button { flex: none; padding: 4px 10px; border: 1px solid var(--akzent); border-radius: 8px; background: var(--karte); color: var(--akzent); font: inherit; font-size: 12px; cursor: pointer; }
  .karte.ok { border-color: var(--akzent); }
  .karte em { flex: none; white-space: pre-wrap; max-height: 16em; overflow: auto; font-style: normal; font-size: 12px; color: var(--akzent); }
  .karte.fehler em { color: var(--rot, #b3261e); }`;
  document.head.append(Object.assign(document.createElement('style'), { textContent: css }));

  const el = (tag, attrs = {}, ...kids) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) { if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else e.setAttribute(k, v); }
    e.append(...kids); return e;
  };
  async function post(pfad, d) {
    const r = await fetch(pfad, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Casa': '1', Accept: 'application/json' }, body: JSON.stringify(d) });
    if (!r.ok) { let t = ''; try { t = (await r.json()).fehler || ''; } catch { } throw new Error(t || `${r.status} ${r.statusText}`); }
    return r.json();
  }
  // Antworttext ohne den (auch halb gestreamten) Aktions-Block
  const ohneBlock = t => { const i = t.search(/```(json)?\s*\{\s*"aktionen"/); return i < 0 ? t : t.slice(0, i).trimEnd(); };
  function aus(t) {
    const m = [...t.matchAll(/```(?:json)?\s*(\{[\s\S]*?\})\s*```/g)].pop();
    if (!m) return [];
    try { const a = JSON.parse(m[1]).aktionen; return Array.isArray(a) ? a : []; } catch { return []; }
  }
  async function anwenden(k, aktion) {
    k.querySelector('button')?.remove();
    const em = el('em', {}, '…'); k.append(em);
    try { const r = await post('/casa/api/aktionen/anwenden', { aktion }); k.classList.add('ok'); em.textContent = '✓ ' + r.ergebnis; }
    catch (e) { k.classList.add('fehler'); em.textContent = e.message; k.append(el('button', { type: 'button', onclick: () => { em.remove(); k.classList.remove('fehler'); anwenden(k, aktion); } }, 'Nochmal')); }
  }
  // Karten unter die Antwortblase; direkt = ohne Klick eintragen
  async function zeigen(blase, roh, { direkt = false } = {}) {
    if (!roh.length) return;
    const box = el('div', { class: 'karten' }); blase.append(box);
    let d;
    try { d = await post('/casa/api/aktionen/pruefen', { aktionen: roh }); }
    catch (e) { box.append(el('div', { class: 'karte fehler' }, el('em', {}, 'Vorschläge nicht lesbar: ' + e.message))); return; }
    for (const f of d.fehler) box.append(el('div', { class: 'karte fehler' }, el('span', {}, 'Verworfen: ' + f)));
    for (const k of d.karten) {
      const karte = el('div', { class: 'karte' }, el('span', {}, k.text));
      box.append(karte);
      if (direkt && !k.aktion.klick) await anwenden(karte, k.aktion);
      else karte.append(el('button', { type: 'button', onclick: () => anwenden(karte, k.aktion) }, 'Übernehmen'));
    }
  }
  window.casaAktionen = { ohneBlock, aus, zeigen };
})();
