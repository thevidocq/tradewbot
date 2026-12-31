// v588 — monta davvero static/index.html in un browser simulato (jsdom) e dice se
// l'interfaccia si disegna. Compilare non basta: un errore durante l'avvio produce lo
// stesso schermo nero di un errore di sintassi.
//
// Uso: node tools_render_check.js static/index.html [it|en]
// Stampa una riga JSON: {skip} se mancano le librerie, altrimenti
// {montata, testo, errori, lingua}.
//
// Le chiamate all'API ricevono 401 (utente non autenticato): si verifica la pagina
// d'ingresso, che e' la prima cosa che vede chiunque apra l'app. React e ReactDOM sono
// le stesse versioni caricate dalla pagina (18.2.0), Babel la stessa (7.23.5).
const fs = require('fs');
const path = require('path');
let JSDOM, babel, reactPath, reactDomPath;
try {
  ({ JSDOM } = require(path.join(process.cwd(), 'node_modules/jsdom')));
  babel = require(path.join(process.cwd(), 'node_modules/@babel/standalone'));
  reactPath = require.resolve(path.join(process.cwd(), 'node_modules/react/umd/react.production.min.js'));
  reactDomPath = require.resolve(path.join(process.cwd(), 'node_modules/react-dom/umd/react-dom.production.min.js'));
} catch (e) {
  console.log(JSON.stringify({ skip: 'librerie mancanti: ' + String(e.message).split('\n')[0] }));
  process.exit(0);
}
const lingua = process.argv[3] || 'it';
const html = fs.readFileSync(process.argv[2], 'utf8');
const m = /<script[^>]*text\/babel[^>]*>([\s\S]*?)<\/script>/.exec(html);
if (!m) { console.log(JSON.stringify({ montata: false, errori: ['nessun blocco JSX'] })); process.exit(0); }
let codice;
try {
  codice = babel.transform(m[1], { presets: ['env', 'react'] }).code;
} catch (e) {
  console.log(JSON.stringify({ montata: false, errori: ['compilazione: ' + e.message.split('\n')[0]] }));
  process.exit(0);
}
const errori = [];
const avvisi = [];
// Un browser, davanti a una promessa rifiutata non gestita (tipico: l'API risponde 401
// perche' non c'e' login), la segnala in console e prosegue. Node invece si fermerebbe:
// qui si fa come il browser, e la si conta come avviso, non come errore.
process.on('unhandledRejection', (e) => avvisi.push('promessa rifiutata: ' + String(e && e.message || e).slice(0, 120)));
const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>',
  { url: 'https://console.example.test/', runScripts: 'outside-only', pretendToBeVisual: true });
const w = dom.window;
w.console.error = (...a) => errori.push('console.error: ' + a.map(String).join(' ').slice(0, 200));
w.addEventListener('error', (ev) => errori.push('errore: ' + (ev.message || ev.error)));
// ambiente minimo del browser
// Con BASE_URL le chiamate vanno al backend VERO (avviato dal test con un DB di prova),
// con il cookie di sessione in COOKIE se si vuole un utente loggato. Senza BASE_URL si
// risponde come un server senza login.
const BASE = process.env.BASE_URL || '';
const COOKIE = process.env.COOKIE || '';
w.fetch = async (url, opts = {}) => {
  if (BASE) {
    const r = await fetch(BASE + url, { method: opts.method || 'GET', body: opts.body,
      headers: { ...(opts.headers || {}), cookie: COOKIE, 'content-type': 'application/json' } });
    const t = await r.text();
    return { ok: r.ok, status: r.status, headers: { get: (k) => r.headers.get(k) },
      json: async () => JSON.parse(t || 'null'), text: async () => t };
  }
  // SCHEDA_INDICE: risposta finta per la scheda dell'Indice Altcoin (v600)
  if (process.env.SCHEDA_INDICE && String(url).includes('/magister/bussola')) {
    const corpoI = JSON.parse(process.env.SCHEDA_INDICE);
    return { ok: true, status: 200, headers: { get: () => 'application/json' },
      json: async () => corpoI, text: async () => JSON.stringify(corpoI) };
  }
  // LIVELLI_BTC: risposta finta per il pannello Livelli BTC della pagina Statistiche (v617)
  if (process.env.LIVELLI_BTC && String(url).includes('/magister/livelli')) {
    const corpoL = JSON.parse(process.env.LIVELLI_BTC);
    return { ok: true, status: 200, headers: { get: () => 'application/json' },
      json: async () => corpoL, text: async () => JSON.stringify(corpoL) };
  }
  // CANCELLO: risposta finta per la card Cancello di mercato (v631)
  if (process.env.CANCELLO && String(url).includes('/magister/cancello')) {
    const corpoC = JSON.parse(process.env.CANCELLO);
    return { ok: true, status: 200, headers: { get: () => 'application/json' },
      json: async () => corpoC, text: async () => JSON.stringify(corpoC) };
  }
  // EVENTI: risposta finta per la card Eventi macro USA (v630)
  if (process.env.EVENTI && String(url).includes('/magister/eventi')) {
    const corpoE = JSON.parse(process.env.EVENTI);
    return { ok: true, status: 200, headers: { get: () => 'application/json' },
      json: async () => corpoE, text: async () => JSON.stringify(corpoE) };
  }
  // MOMENTO: risposta finta per la card Momento di mercato (v624)
  if (process.env.MOMENTO && String(url).includes('/magister/momento')) {
    const corpoM = JSON.parse(process.env.MOMENTO);
    return { ok: true, status: 200, headers: { get: () => 'application/json' },
      json: async () => corpoM, text: async () => JSON.stringify(corpoM) };
  }
  // FLUSSO_ALT: risposta finta per il pannello Flusso alt della pagina Statistiche (v616)
  if (process.env.FLUSSO_ALT && String(url).includes('/magister/flusso')) {
    const corpoF = JSON.parse(process.env.FLUSSO_ALT);
    return { ok: true, status: 200, headers: { get: () => 'application/json' },
      json: async () => corpoF, text: async () => JSON.stringify(corpoF) };
  }
  const corpo = String(url).includes('/auth/me') ? { authenticated: false } : { error: 'unauthorized' };
  const ok = String(url).includes('/auth/me');
  return { ok, status: ok ? 200 : 401, headers: { get: () => 'application/json' },
    json: async () => corpo, text: async () => JSON.stringify(corpo) };
};
try { w.localStorage.setItem('twb_lang', lingua); } catch (e) { /* storage non disponibile */ }
w.matchMedia = w.matchMedia || (() => ({ matches: false, addListener() {}, removeListener() {},
  addEventListener() {}, removeEventListener() {} }));
w.scrollTo = () => {};
// jsdom non disegna: getContext('2d') restituisce null e i grafici su canvas andrebbero
// in errore per un limite del simulatore, non della pagina. Un contesto finto che accetta
// ogni chiamata lascia girare il codice dei grafici come nel browser.
const _ctxFinto = () => new Proxy(function () {}, {
  get: (t, k) => (k === 'measureText' ? () => ({ width: 10 })
    : k === 'createLinearGradient' || k === 'createRadialGradient' ? () => ({ addColorStop() {} })
    : k === 'getImageData' ? () => ({ data: [] })
    : k === 'canvas' ? { width: 300, height: 150 } : _ctxFinto()),
  set: () => true, apply: () => undefined,
});
w.HTMLCanvasElement.prototype.getContext = function () { return _ctxFinto(); };
w.ResizeObserver = w.ResizeObserver || class { observe() {} unobserve() {} disconnect() {} };
w.IntersectionObserver = w.IntersectionObserver || class { observe() {} unobserve() {} disconnect() {} };
try {
  w.eval(fs.readFileSync(reactPath, 'utf8'));
  w.eval(fs.readFileSync(reactDomPath, 'utf8'));
  // Babel compila in modalita' strict: le dichiarazioni restano dentro l'eval. Si
  // espongono i pochi nomi che servono ai controlli successivi.
  w.eval(codice + '\n;window.__TW = { HELP_SECTIONS, ADMIN_SECTIONS, HelpPage, SignalPulse, BussolaCard, FlussoAlt, LivelliBtc, MomentoCard, EventiCard, CancelloCard };');
} catch (e) {
  errori.push('avvio: ' + String(e && e.message || e).split('\n')[0]);
}
// CLICCA="Help|Documentazione": dopo il montaggio clicca, in ordine, il primo elemento
// il cui testo coincide, come farebbe un utente. Serve a verificare le pagine interne.
const passi = (process.env.CLICCA || '').split('|').filter(Boolean);
const cliccati = [];
function clicca(i) {
  if (i >= passi.length) return;
  const el = [...w.document.querySelectorAll('a,button,span,div,li')]
    .find((e) => e.textContent.trim() === passi[i] && e.children.length <= 2);
  if (el) { el.dispatchEvent(new w.MouseEvent('click', { bubbles: true })); cliccati.push(passi[i]); }
  else cliccati.push('NON TROVATO: ' + passi[i]);
  setTimeout(() => clicca(i + 1), 800);
}
setTimeout(() => clicca(0), 2500);
// SCHEDA_INDICE: disegna la sola scheda dell'Indice Altcoin e ne registra righe e stili
const scheda = {};
if (process.env.SCHEDA_INDICE) {
  setTimeout(() => {
    const d = w.document.createElement('div');
    w.document.body.appendChild(d);
    try {
      w.eval(`ReactDOM.createRoot(document.body.lastChild).render(React.createElement(__TW.BussolaCard))`);
    } catch (e) { errori.push('scheda: ' + String(e.message || e).slice(0, 100)); }
    setTimeout(() => {
      const val = d.querySelector('.val');
      scheda.stato = val ? val.textContent : null;
      scheda.stato_nowrap = val ? val.style.whiteSpace === 'nowrap' : false;
      scheda.righe = [...d.querySelectorAll('.muted.mono')].map(x => x.textContent);
      scheda.righe_nowrap = [...d.querySelectorAll('.muted.mono')].every(x => x.style.whiteSpace === 'nowrap');
      scheda.titolo = d.firstChild ? d.firstChild.getAttribute('title') : null;
      scheda.testo = d.textContent;
      scheda.html = d.innerHTML.slice(0, 3000);
    }, 600);
  }, 2800);
}
// LIVELLI_BTC: disegna il solo pannello Livelli BTC e ne registra righe e segmenti (v617)
const livelli = {};
if (process.env.LIVELLI_BTC) {
  setTimeout(() => {
    const d = w.document.createElement('div');
    w.document.body.appendChild(d);
    try {
      w.eval(`ReactDOM.createRoot(document.body.lastChild).render(React.createElement(__TW.LivelliBtc))`);
    } catch (e) { errori.push('livelli: ' + String(e.message || e).slice(0, 100)); }
    setTimeout(() => {
      livelli.testo = d.textContent;
      livelli.profilo = [...d.querySelectorAll('.livelli-profilo')].map(r => r.textContent);
      livelli.muri = [...d.querySelectorAll('.livelli-muro')].map(r => ({
        testo: r.textContent,
        segmenti: [...r.querySelectorAll('[data-ex]')].map(x => ({ ex: x.getAttribute('data-ex'),
          left: parseFloat(x.style.left), width: parseFloat(x.style.width), title: x.getAttribute('title') }))
      }));
    }, 600);
  }, 2800);
}
// FLUSSO_ALT: disegna il solo pannello Flusso alt e ne registra righe, barre e colori (v616)
const flusso = {};
if (process.env.FLUSSO_ALT) {
  setTimeout(() => {
    const d = w.document.createElement('div');
    w.document.body.appendChild(d);
    try {
      w.eval(`ReactDOM.createRoot(document.body.lastChild).render(React.createElement(__TW.FlussoAlt))`);
    } catch (e) { errori.push('flusso: ' + String(e.message || e).slice(0, 100)); }
    setTimeout(() => {
      flusso.testo = d.textContent;
      flusso.righe = [...d.querySelectorAll('.flusso-riga')].map(r => {
        const barra = r.children[1].children[1];
        return { testo: r.textContent, sinistra: barra.style.left, larghezza: barra.style.width,
                 colore: barra.style.background };
      });
    }, 600);
  }, 2800);
}
// CANCELLO: disegna la sola card Cancello di mercato (v631)
const cancello = {};
if (process.env.CANCELLO) {
  setTimeout(() => {
    const d = w.document.createElement('div');
    w.document.body.appendChild(d);
    try {
      w.eval(`ReactDOM.createRoot(document.body.lastChild).render(React.createElement(__TW.CancelloCard))`);
    } catch (e) { errori.push('cancello: ' + String(e.message || e).slice(0, 100)); }
    setTimeout(() => {
      const st = d.querySelector('.cancello-stato');
      cancello.stato = st ? st.textContent.trim() : null;
      cancello.colore = st ? st.style.color : null;
      const m = d.querySelector('.cancello-modo');
      cancello.modo = m ? m.textContent : null;
      cancello.righe = [...d.querySelectorAll('.cancello-riga')].map(r => r.textContent);
      cancello.testo = d.textContent;
    }, 600);
  }, 2800);
}
// EVENTI: disegna la sola card Eventi macro USA e ne registra stato, modo e righe (v630)
const eventi = {};
if (process.env.EVENTI) {
  setTimeout(() => {
    const d = w.document.createElement('div');
    w.document.body.appendChild(d);
    try {
      w.eval(`ReactDOM.createRoot(document.body.lastChild).render(React.createElement(__TW.EventiCard))`);
    } catch (e) { errori.push('eventi: ' + String(e.message || e).slice(0, 100)); }
    setTimeout(() => {
      const st = d.querySelector('.eventi-stato');
      eventi.stato = st ? st.textContent.trim() : null;
      eventi.colore = st ? st.style.color : null;
      const m = d.querySelector('.eventi-modo');
      eventi.modo = m ? m.textContent : null;
      eventi.righe = [...d.querySelectorAll('.eventi-riga')].map(r => r.textContent);
      eventi.testo = d.textContent;
    }, 600);
  }, 2800);
}
// MOMENTO: disegna la sola card Momento di mercato e ne registra stato, colore e righe (v624)
const momento = {};
if (process.env.MOMENTO) {
  setTimeout(() => {
    const d = w.document.createElement('div');
    w.document.body.appendChild(d);
    try {
      w.eval(`ReactDOM.createRoot(document.body.lastChild).render(React.createElement(__TW.MomentoCard))`);
    } catch (e) { errori.push('momento: ' + String(e.message || e).slice(0, 100)); }
    setTimeout(() => {
      const st = d.querySelector('.momento-stato');
      momento.stato = st ? st.textContent : null;
      momento.colore = st ? st.style.color : null;
      const c = d.querySelector('.momento-contesto');
      momento.contesto = c ? c.textContent : null;
      momento.letture = [...d.querySelectorAll('.momento-lettura')].map(r => ({ testo: r.textContent,
        colore: r.children[1] ? r.children[1].style.color : null }));
      momento.testo = d.textContent;
    }, 600);
  }, 2800);
}
// BARRA_ENGINE=1: disegna la barra ENGINE della scheda bot (SignalPulse) negli stati
// possibili e registra l'etichetta mostrata. v596: slot pieni, in pausa, senza dati...
const barre = {};
if (process.env.BARRA_ENGINE) {
  setTimeout(() => {
    const casi = {
      slot_pieni: { samples: [0.4, 0.5], paused: false, status: 'running', pieni: true },
      in_pausa: { samples: [0.4, 0.5], paused: true, status: 'running', pieni: false },
      fermo: { samples: [], paused: false, status: 'stopped', pieni: false },
      senza_dati: { samples: [], paused: false, status: 'running', pieni: false },
      vicino: { samples: [0.5, 0.9], paused: false, status: 'running', pieni: false },
      lontano: { samples: [0.5, 0.2], paused: false, status: 'running', pieni: false },
    };
    for (const [nome, props] of Object.entries(casi)) {
      const d = w.document.createElement('div');
      w.document.body.appendChild(d);
      try {
        w.__props = props;
        w.eval(`ReactDOM.flushSync(() => ReactDOM.createRoot(document.body.lastChild).render(
          React.createElement(__TW.SignalPulse, window.__props)))`);
        barre[nome] = d.textContent.replace('ENGINE', '').trim();
      } catch (e) { errori.push('barra ' + nome + ': ' + String(e.message || e).slice(0, 100)); }
    }
  }, 3000);
}
// SEZIONI_HELP=1: disegna ogni sezione dell'help (utente e amministratore) con il
// componente vero, HelpPage, e registra quante voci e quanto testo produce ciascuna.
const sezioni = [];
if (process.env.SEZIONI_HELP) {
  setTimeout(() => {
    try {
      const elenco = w.eval('__TW.HELP_SECTIONS.concat(__TW.ADMIN_SECTIONS).map(s => s.id)');
      elenco.forEach((id) => {
        const d = w.document.createElement('div');
        w.document.body.appendChild(d);
        try {
          w.__idSez = id;
          w.eval(`(() => { const s = __TW.HELP_SECTIONS.concat(__TW.ADMIN_SECTIONS).find(x => x.id === window.__idSez);
            ReactDOM.flushSync(() => ReactDOM.createRoot(document.body.lastChild).render(
              React.createElement(__TW.HelpPage, { sections: [s], groups: [{ name: 'x', ids: [s.id] }] }))); })()`);
          sezioni.push({ id, caratteri: d.textContent.length });
        } catch (e) { errori.push('sezione ' + id + ': ' + String(e.message || e).slice(0, 120)); }
      });
    } catch (e) { errori.push('help: ' + String(e.message || e).slice(0, 120)); }
  }, 3000);
}
setTimeout(() => {
  const root = w.document.getElementById('root');
  const testo = (root && root.textContent || '').replace(/\s+/g, ' ').trim();
  console.log(JSON.stringify({ montata: testo.length > 20, testo: testo.slice(0, 600),
    lunghezza: testo.length, errori: errori.slice(0, 8), avvisi: avvisi.slice(0, 4), lingua, cliccati, sezioni, barre, scheda, flusso, livelli, momento, eventi, cancello }));
  process.exit(0);
}, Number(process.env.ATTESA_MS || 4000));
