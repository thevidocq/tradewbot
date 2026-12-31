// v505 — NOMI NON DEFINITI: controllo sull'AST, con analisi di scope vera.
//
// PERCHE' ESISTE. `tools_jsx_check.js` compila il bundle e prende gli errori di SINTASSI.
// Ma `money(pnl)` e' sintatticamente perfetta: manca solo il nome, e il difetto arriva a
// runtime come schermata rotta. E' successo con la v504 — `money` era definita
// LOCALMENTE dentro due componenti e il muro dei grafici la chiamava da fuori.
//
// PRIMA STESURA, SCARTATA. Avevo scritto questo controllo a espressioni regolari sul
// testo. Inservibile: non distingue il codice dalle stringhe, e su un file pieno di prosa
// italiana segnalava centinaia di "funzioni non definite" che erano parole dentro i
// messaggi ("liquidazione", "posizione"...). Un controllo che grida sempre non lo guarda
// piu' nessuno, ed e' peggio di nessun controllo. Qui si usa l'AST di Babel e
// `scope.hasBinding`, che sa distinguere il codice dalle stringhe e conosce gli scope.
const fs = require('fs');
let babel = null;
for (const p of [process.cwd() + '/node_modules/@babel/standalone', '@babel/standalone']) {
  try { babel = require(p); break; } catch (e) { /* provo il prossimo */ }
}
if (!babel) { console.log(JSON.stringify({ skip: '@babel/standalone non installato' })); process.exit(0); }

const GLOBALI = new Set([
  'React','ReactDOM','fetch','setTimeout','setInterval','clearTimeout','clearInterval',
  'requestAnimationFrame','cancelAnimationFrame','alert','confirm','prompt','parseInt',
  'parseFloat','isNaN','isFinite','encodeURIComponent','decodeURIComponent','Number',
  'String','Boolean','Array','Object','Math','JSON','Date','Promise','Error','Set','Map',
  'WeakMap','RegExp','Intl','localStorage','sessionStorage','console','window','document',
  'navigator','location','history','atob','btoa','structuredClone','AbortController',
  'URLSearchParams','Blob','File','FileReader','Image','CustomEvent','Event','WebSocket',
  'IntersectionObserver','ResizeObserver','MutationObserver','URL','Symbol','BigInt',
  'Proxy','Reflect','queueMicrotask','crypto','performance','getComputedStyle','undefined',
  'globalThis','NaN','Infinity','TextEncoder','TextDecoder','Notification','FormData',
  // v588: `arguments` esiste sempre dentro una funzione non-freccia. Lo usa Babel stesso
  // nel codice che genera per le funzioni asincrone (riga 0 = codice generato): senza
  // questa voce lo strumento dava un falso allarme su ogni versione, anche quelle sane.
  'arguments',
]);

const html = fs.readFileSync(process.argv[2], 'utf8');
const re = /<script[^>]*text\/babel[^>]*>([\s\S]*?)<\/script>/g;
let m, mancanti = [], blocchi = 0, riferimenti = 0;
while ((m = re.exec(html))) {
  blocchi++;
  const visti = new Set();
  const plugin = () => ({
    visitor: {
      ReferencedIdentifier(path) {
        riferimenti++;
        const n = path.node.name;
        if (GLOBALI.has(n) || path.scope.hasBinding(n, true)) return;
        if (visti.has(n)) return;
        visti.add(n);
        mancanti.push({ nome: n, riga: (path.node.loc && path.node.loc.start.line) || 0 });
      },
    },
  });
  try {
    babel.transform(m[1], { presets: ['react'], plugins: [plugin], code: false, ast: false });
  } catch (e) {
    console.log(JSON.stringify({ errore: e.message.split('\n')[0] }));
    process.exit(2);
  }
}
console.log(JSON.stringify({ blocchi, riferimenti, mancanti }, null, 1));
process.exit(mancanti.length ? 1 : 0);
