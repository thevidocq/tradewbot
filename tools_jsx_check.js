// v466 — compila il JSX di static/index.html esattamente come fa il browser.
// Serve perche' un apostrofo non sfuggito dentro una stringa JS rompe l'intero bundle
// e produce una schermata NERA: nessun errore lato server, React che non monta.
// I test che cercavano sottostringhe passavano lo stesso su un file rotto.
const fs = require('fs');
let babel = null;
for (const p of [process.cwd() + '/node_modules/@babel/standalone', '@babel/standalone']) {
  try { babel = require(p); break; } catch (e) { /* provo il prossimo */ }
}
if (!babel) { console.log(JSON.stringify({ skip: '@babel/standalone non installato' })); process.exit(0); }
const html = fs.readFileSync(process.argv[2], 'utf8');
const re = /<script[^>]*text\/babel[^>]*>([\s\S]*?)<\/script>/g;
let m, out = { blocchi: 0, errori: [] };
while ((m = re.exec(html))) {
  out.blocchi++;
  try { babel.transform(m[1], { presets: ['env', 'react'] }); }
  catch (e) { out.errori.push(e.message.split('\n')[0]); }
}
console.log(JSON.stringify(out));
