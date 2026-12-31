"""Mappa testo-italiano-esatto -> testo-inglese, generata dai param_info di
STRATEGY_INFO. Lookup per corrispondenza esatta della stringa IT: robusto e
indipendente da strategia/parametro. Usato da tr_param() per servire le
descrizioni nella lingua dell'utente senza toccare le sorgenti dati."""

PARAM_EN = {
 "Filtro liquidità (solo modalità AUTO): esclude dallo scan i simboli con meno di X MILIONI di USDT di turnover nelle ultime 24h su Bybit. I book sottili producono spread larghi, wick artificiali e slippage che trasforma i TP in perdite anche quando il segnale era giusto. Il valore è in milioni: 20 = 20.000.000 USDT/24h (passano major e mid-cap solide, restano fuori i micro-cap illiquidi). 0 = filtro spento. Sui bot a simbolo FISSO non fa nulla: la moneta l’hai scelta tu. Default 20 per i bot nuovi; i bot esistenti restano a 0 (comportamento storico) finché non lo attivi tu.": "Liquidity filter (AUTO mode only): excludes from the scan any symbol with less than X MILLION USDT of turnover in the last 24h on Bybit. Thin books produce wide spreads, artificial wicks and slippage that turns TPs into losses even when the signal was right. Value is in millions: 20 = 20,000,000 USDT/24h (solid majors and mid-caps pass, illiquid micro-caps stay out). 0 = filter off. On FIXED-symbol bots it does nothing: you picked the coin yourself. Default 20 for new bots; existing bots stay at 0 (legacy behavior) until you enable it.",
 "Segnali sulla candela CHIUSA: 1 = il cross/estremo deve essere confermato alla chiusura della candela (niente segnali che appaiono e spariscono a metà candela, stesso comportamento del backtest). 0 = valuta anche la candela in formazione (entra prima ma con più falsi segnali). Default 1.": "Signals on the CLOSED candle: 1 = the cross/extreme must be confirmed at candle close (no signals that appear and vanish mid-candle, same behavior as the backtest). 0 = also evaluate the forming candle (enters earlier but with more false signals). Default 1.",
 "Conviction sizing: se 1, il rischio per trade viene modulato dalla QUALITÀ del setup (punteggio 0..1 da forza del trend, allineamento RSI/MACD, volatilità, posizione d'ingresso). Setup migliori = posizione un po' più grande. Resta sempre sotto il tetto di margine. 0 = off.": "Conviction sizing: if 1, per-trade risk is modulated by setup QUALITY (a 0..1 score from trend strength, RSI/MACD alignment, volatility, entry location). Better setups = slightly larger position. Always stays under the margin cap. 0 = off.",
 "Moltiplicatore massimo del conviction sizing (score=1 -> rischio × questo). Es. 1.5 = fino al +50% sul setup migliore. Conservativo: 1.3-1.8. Vale solo se conviction_sizing=1.": "Maximum conviction-sizing multiplier (score=1 -> risk x this). E.g. 1.5 = up to +50% on the best setup. Conservative: 1.3-1.8. Only applies if conviction_sizing=1.",
 "Pavimento anti-fee: non apre se la distanza fino alla media di Bollinger (il target) non vale almeno questo multiplo delle commissioni di roundtrip. Evita i rientri alla media troppo piccoli, mangiati dalle fee.": "Anti-fee floor: does not open unless the distance to the Bollinger mean (the target) is worth at least this multiple of the roundtrip fees. Avoids mean reversions that are too small and eaten by fees.",
 "Conviction sizing: se 1, il rischio per trade è modulato dalla qualità del setup. Per il mean reversion il punteggio viene dall'estremo dell'RSI (più ipervenduto/ipercomprato = più convinzione). Resta sotto il tetto di margine. 0 = off.": "Conviction sizing: if 1, per-trade risk is modulated by setup quality. For mean reversion the score comes from the RSI extreme (more oversold/overbought = more conviction). Stays under the margin cap. 0 = off.",
 "Stop loss di emergenza in %": "Emergency stop loss in %",
 "Acquisto sulla candela CHIUSA: 1 = il calo deve essere consolidato alla chiusura della candela da 15m (un affondo che recupera dentro la stessa candela non compra — parità col backtest). 0 = compra sul primo tocco intrabar della soglia di drop. Default 1 per i bot nuovi; i bot esistenti restano a 0 (comportamento storico).": "Buy on the CLOSED candle: 1 = the drop must be consolidated at the 15m candle close (a dip that recovers within the same candle does not buy - parity with the backtest). 0 = buy on the first intrabar touch of the drop threshold. Default 1 for new bots; existing bots stay at 0 (legacy behavior).",
 "Soglia di USCITA: chiude quando il rendimento a N giorni scende sotto questa percentuale — il momentum si è esaurito e lo slot si libera per il migliore del momento. Può essere 0 o negativa (tieni finché non gira in perdita sul periodo). La rotazione è SLOT-BASED: una posizione sana non viene chiusa solo perché un’altra moneta corre di più.": "EXIT threshold: closes when the N-day return falls below this percentage - momentum has faded and the slot frees up for the current best. Can be 0 or negative (hold until it turns negative over the period). Rotation is SLOT-BASED: a healthy position is not closed just because another coin is running harder.",
 "Stop loss di emergenza in % dall’ingresso: protezione di ultima istanza. Il momentum è misurato sulle chiusure orarie, quindi un crollo verticale potrebbe correre più veloce della soglia di uscita — lo stop (anche nativo su Bybit) copre quel buco. 0 = disattivato (sconsigliato).": "Emergency stop loss in % from entry: last-resort protection. Momentum is measured on hourly closes, so a vertical crash could run faster than the exit threshold - the stop (also native on Bybit) covers that gap. 0 = disabled (not recommended).",
 "Filtro liquidità (solo modalità AUTO): esclude dallo scan i simboli con meno di X MILIONI di USDT di turnover nelle ultime 24h su Bybit. I book sottili producono spread larghi, wick artificiali e slippage che trasforma i TP in perdite anche quando il segnale era giusto. Il valore è in milioni: 20 = 20.000.000 USDT/24h (passano major e mid-cap solide, restano fuori i micro-cap illiquidi). 0 = filtro spento. Sui bot a simbolo FISSO non fa nulla: la moneta l’hai scelta tu. Default 20 per i bot nuovi.": "Liquidity filter (AUTO mode only): excludes from the scan any symbol with less than X MILLION USDT of turnover in the last 24h on Bybit. Thin books produce wide spreads, artificial wicks and slippage that turns TPs into losses even when the signal was right. Value is in millions: 20 = 20,000,000 USDT/24h (solid majors and mid-caps pass, illiquid micro-caps stay out). 0 = filter off. On FIXED-symbol bots it does nothing: you picked the coin yourself. Default 20 for new bots.",
 "Ingresso sulla candela ORARIA chiusa: 1 = il momentum d’ingresso si misura sull’ultima chiusura consolidata, non sulla candela in formazione (stesso comportamento del backtest). 0 = valuta anche la candela live. Default 1. Le uscite (momentum esaurito, SL) restano sempre sul prezzo vivo.": "Entry on the CLOSED hourly candle: 1 = entry momentum is measured on the last consolidated close, not the forming candle (same behavior as the backtest). 0 = also evaluate the live candle. Default 1. Exits (momentum exhausted, SL) always stay on the live price.",
 "Conviction sizing: se 1, il rischio per trade viene modulato dalla forza del momentum (score 0..1: alla soglia d’ingresso ~0.33, a 3 volte la soglia = 1). Momentum più forte = posizione un po’ più grande. 0 = off (rischio fisso).": "Conviction sizing: if 1, per-trade risk is modulated by momentum strength (score 0..1: ~0.33 at the entry threshold, 1 at 3x the threshold). Stronger momentum = slightly larger position. 0 = off (fixed risk).",
 "EMA LENTA che definisce il trend (n. candele 4h): si opera solo dal suo lato e solo se è inclinata nella direzione giusta. 50 = ~8 giorni di trend. Più alta = trend più maturi e meno segnali.": "SLOW EMA that defines the trend (4h candles): trade only on its side and only if it is sloped in the right direction. 50 = ~8 days of trend. Higher = more mature trends and fewer signals.",
 "Ingresso sulla candela 4h CHIUSA: 1 = trigger valutato sull’ultima candela consolidata, stesso comportamento del backtest. 0 = valuta anche la candela in formazione. Default 1. Le uscite di inversione restano sul prezzo vivo; stop e target sono nativi su Bybit.": "Entry on the CLOSED 4h candle: 1 = trigger evaluated on the last consolidated candle, same behavior as the backtest. 0 = also evaluate the forming candle. Default 1. Reversal exits stay on the live price; stop and target are native on Bybit.",
 "Filtro liquidità (solo modalità AUTO): esclude dallo scan i simboli con meno di X MILIONI di USDT di turnover nelle ultime 24h su Bybit. I book sottili producono spread larghi, wick artificiali e slippage. Il valore è in milioni: 20 = 20.000.000 USDT/24h. 0 = filtro spento. Sui bot a simbolo FISSO non fa nulla. Default 20 per i bot nuovi.": "Liquidity filter (AUTO mode only): excludes from the scan any symbol with less than X MILLION USDT of turnover in the last 24h on Bybit. Thin books produce wide spreads, artificial wicks and slippage. Value is in millions: 20 = 20,000,000 USDT/24h. 0 = filter off. On FIXED-symbol bots it does nothing. Default 20 for new bots.",
 "Conviction sizing: se 1, il rischio per trade viene modulato dalla qualità del setup (score 0..1 da forza del trend + compattezza del rischio strutturale). 0 = off (rischio fisso).": "Conviction sizing: if 1, per-trade risk is modulated by setup quality (score 0..1 from trend strength + structural-risk tightness). 0 = off (fixed risk).",
}


def tr_param(text: str, lang: str = "it") -> str:
    """Traduce una descrizione di parametro nella lingua richiesta.
    lang="en" -> versione inglese se disponibile, altrimenti il testo originale.
    Qualsiasi altra lingua o testo non mappato -> testo invariato."""
    if lang == "en":
        return PARAM_EN.get(text, text)
    return text

META_EN = {
 # timeframe
 "1 minuto": "1 minute", "5 minuti": "5 minutes", "15 minuti": "15 minutes",
 "1 ora (fisso)": "1 hour (fixed)", "4 ore (fisso)": "4 hours (fixed)",
 # best_market
 "Perpetual con leva bassa (2-3x)": "Perpetual with low leverage (2-3x)",
 "Perpetual, leva media (3-5x)": "Perpetual, medium leverage (3-5x)",
 "Spot o perpetual con leva bassa": "Spot or perpetual with low leverage",
 "Solo spot, niente leva": "Spot only, no leverage",
 "Futures linear in AUTO multi-posizione (3-5 slot)": "Linear futures in AUTO multi-position (3-5 slots)",
 "Futures linear, singolo symbol o AUTO con pochi slot": "Linear futures, single symbol or AUTO with few slots",
 # risk_label
 "Alto ritmo, rischio per singolo trade basso": "High pace, low per-trade risk",
 "Trade lunghi, sopporta oscillazioni intermedie": "Long trades, tolerates intermediate swings",
 "Controcorrente: stop loss essenziale": "Counter-trend: stop loss essential",
 "Rischio se il prezzo esce dal range verso il basso": "Risk if price exits the range downward",
 "Basso ritmo, esposizione prolungata nei ribassi lunghi": "Low pace, prolonged exposure in long downtrends",
 "Medio: cavalca trend maturi, soffre le inversioni brusche di regime": "Medium: rides mature trends, suffers abrupt regime reversals",
 "Medio-basso di frequenza, medio di ampiezza: stop larghi ma strutturali": "Medium-low frequency, medium size: wide but structural stops",
 # description
 "Tanti trade piccoli e veloci su candele da 1 minuto. Entra sugli incroci delle medie mobili veloci, esce con take profit e stop loss stretti. Funziona meglio in mercati liquidi e nervosi.": "Many small, fast trades on 1-minute candles. Enters on fast moving-average crossovers, exits with tight take profit and stop loss. Works best in liquid, nervous markets.",
 "Cavalca i movimenti direzionali su candele da 15 minuti. Entra alla rottura dei massimi/minimi recenti (canale Donchian) e segue il trend con uno stop che si muove dietro al prezzo. Pochi trade, ma lunghi.": "Rides directional moves on 15-minute candles. Enters on breakouts of recent highs/lows (Donchian channel) and follows the trend with a stop that trails behind price. Few trades, but long ones.",
 "Compra gli eccessi di ribasso e vende gli eccessi di rialzo su candele da 5 minuti, puntando al ritorno verso la media. Entra quando prezzo e RSI sono su valori estremi. Funziona nei mercati laterali, soffre i trend forti.": "Buys oversold dips and sells overbought spikes on 5-minute candles, aiming for a return to the mean. Enters when price and RSI are at extreme values. Works in ranging markets, struggles in strong trends.",
 "Compra e rivende dentro un intervallo di prezzo che definisci tu, a livelli regolari. Guadagna dalle oscillazioni in un mercato laterale. RICHIEDE di impostare il range: senza, resta fermo.": "Buys and sells within a price range you define, at regular levels. Profits from oscillations in a ranging market. REQUIRES setting the range: without it, it stays idle.",
 "Accumula sui ribassi: compra quando il prezzo scende di una certa percentuale dal massimo recente e rivende con un piccolo profitto. Strategia lenta e paziente, adatta ad accumulo spot.": "Accumulates on dips: buys when price drops a set percentage from the recent high and sells for a small profit. A slow, patient strategy, suited to spot accumulation.",
 "Compra la forza: entra long sulle monete che hanno reso di piu' negli ultimi N giorni e le tiene finche' il momentum resta vivo. In AUTO multi-posizione ruota da sola: quando una gamba esaurisce la spinta esce e libera lo slot al migliore del momento. Pochi trade, fee leggere. Il suo habitat e' la rotazione settoriale (BTC laterale, alt che tirano a turno).": "Buys strength: goes long on the coins that returned the most over the last N days and holds them while momentum stays alive. In AUTO multi-position it rotates on its own: when a leg runs out of push it exits and frees the slot for the current best. Few trades, light fees. Its habitat is sector rotation (BTC ranging, alts pumping in turns).",
 "L'approccio classico sul 4 ore: acquista il ritracciamento dentro un trend stabilito (pullback sulla EMA veloce, trigger di ripartenza), stop sotto la struttura dello swing, target a multipli del rischio, tenuta di giorni. Long e short. Pochissimi trade, fee quasi irrilevanti. Habitat: mercati che respirano dentro un trend. Nemico: il laterale senza direzione, dove i trigger sono falsi.": "The classic 4-hour approach: buys the pullback within an established trend (pullback on the fast EMA, restart trigger), stop below the swing structure, targets at multiples of risk, holds for days. Long and short. Very few trades, fees almost irrelevant. Habitat: markets that breathe within a trend. Enemy: directionless ranging, where triggers are false.",
 # regime labels
 "trend direzionale": "directional trend", "lateralizzazione": "ranging",
 "alta volatilita'": "high volatility", "bassa volatilita'": "low volatility",
 # regime notes
 "Il mercato si muove in modo direzionale: le strategie che seguono il trend (trend, scalper) lavorano col vento in poppa; mean reversion e grid rischiano di andare controcorrente.": "The market is moving directionally: trend-following strategies (trend, scalper) work with a tailwind; mean reversion and grid risk going against the current.",
 "Il mercato lateralizza senza direzione chiara: mean reversion e grid trovano il loro terreno; lo scalper tende a sprecare operazioni (e commissioni) sul rumore.": "The market is ranging with no clear direction: mean reversion and grid find their footing; the scalper tends to waste trades (and fees) on noise.",
 "Alta volatilita': movimenti ampi e veloci. Il trend following puo' cavalcare gli strappi, ma scalper e mean reversion sono esposti a falsi segnali e stop frequenti.": "High volatility: wide, fast moves. Trend following can ride the bursts, but scalper and mean reversion are exposed to false signals and frequent stops.",
 "Bassa volatilita', mercato piatto e compresso: poche occasioni reali. Lo scalper soprattutto fatica a coprire le commissioni; meglio attendere espansione.": "Low volatility, flat and compressed market: few real opportunities. The scalper in particular struggles to cover fees; better to wait for expansion.",
 "Dati di mercato non disponibili al momento: Magister attende prima di agire.": "Market data unavailable right now: Magister waits before acting.",
}
# normalizza gli apostrofi tipografici/accenti reali: le chiavi sopra usano forme
# ASCII per sicurezza nel sorgente; a runtime i dati veri usano accenti unicode,
# quindi generiamo anche le varianti con accenti reali.
_ACC = {"a'":"\u00e0","e'":"\u00e8","i'":"\u00ec","o'":"\u00f2","u'":"\u00f9"}
def _accentize(x):
    for k,v in _ACC.items():
        x=x.replace(k,v)
    return x
META_EN = { _accentize(k): v for k,v in META_EN.items() }
# override con accenti reali (finché = e acuta, non gestita da _accentize)
META_EN['Compra la forza: entra long sulle monete che hanno reso di più negli ultimi N giorni e le tiene finché il momentum resta vivo. In AUTO multi-posizione ruota da sola: quando una gamba esaurisce la spinta esce e libera lo slot al migliore del momento. Pochi trade, fee leggere. Il suo habitat è la rotazione settoriale (BTC laterale, alt che tirano a turno).'] = 'Buys strength: goes long on the coins that returned the most over the last N days and holds them while momentum stays alive. In AUTO multi-position it rotates on its own: when a leg runs out of push it exits and frees the slot for the current best. Few trades, light fees. Its habitat is sector rotation (BTC ranging, alts pumping in turns).'


def tr_meta(text: str, lang: str = "it") -> str:
    """Traduce i META di strategia e le etichette/note di regime."""
    if lang == "en":
        return META_EN.get(text, text)
    return text


import re as _re

# (pattern_regex_IT, replacement_EN) — \1, \2... catturano i valori da preservare
_REASON_RULES = [
    (r"sotto BB low, RSI (\d+)",           r"below BB low, RSI \1"),
    (r"sopra BB high, RSI (\d+)",          r"above BB high, RSI \1"),
    (r"\bsotto BB low\b",                  r"below BB low"),
    (r"\bsopra BB high\b",                 r"above BB high"),
    (r"HTF bias: timeframe (\S+) chiaramente rialzista",
     r"HTF bias: timeframe \1 clearly bullish"),
    (r"HTF bias: timeframe (\S+) chiaramente ribassista",
     r"HTF bias: timeframe \1 clearly bearish"),
    (r"short controtendenza bloccato",     r"counter-trend short blocked"),
    (r"long controtendenza bloccato",      r"counter-trend long blocked"),
    (r"prezzo sopra EMA50, pendenza",      r"price above EMA50, slope"),
    (r"prezzo sotto EMA50, pendenza",      r"price below EMA50, slope"),
    (r"\[(\w+)\] swing in corso: gestione affidata ai livelli",
     r"[\1] swing in progress: managed by native levels"),
    (r"swing in corso: gestione affidata ai livelli",
     r"swing in progress: managed by native levels"),
    (r"aperture sospese da Magister \(regime non adatto\)",
     r"openings suspended by Magister (regime not suitable)"),
    (r"aperture sospese da Magister — (.+)",
     r"openings suspended by Magister — \1"),
    (r"aperture sospese da Magister",      r"openings suspended by Magister"),
    (r"scan: (\d+) segnali su (\d+) symbol, nessuna apertura",
     r"scan: \1 signals across \2 symbols, no entry"),
    (r"LOTTO: qty nulla o sotto il lotto minimo del symbol",
     r"LOT: qty is zero or below the symbol's minimum lot"),
    (r"RISK: Stop loss troppo lontano rispetto al buffer",
     r"RISK: stop loss too far relative to the buffer"),
    (r"RISK: posizione su (\w+) gia' aperta dal bot",
     r"RISK: position on \1 already open for this bot"),
    (r"ESPOSIZIONE: aprire (\w+) porterebbe l'esposizione del bot a",
     r"EXPOSURE: opening \1 would bring the bot's exposure to"),
    (r"CAP POSIZIONE: esposizione su (\w+) gia' a",
     r"POSITION CAP: exposure on \1 already at"),
    (r"CAP POSIZIONE: qty ridotta (\S+) su (\w+) per",
     r"POSITION CAP: qty reduced \1 on \2 to"),
    (r"CAP POSIZIONE: residuo su (\w+)",   r"POSITION CAP: remaining on \1"),
    (r"nessun margine per aggiungere",     r"no margin left to add"),
    (r"restare entro il tetto aggregato",  r"stay within the aggregate cap"),
    (r"gia' impegnato",                    r"already committed"),
    (r"sotto il lotto minimo; ingresso bloccato per non sforare il tetto",
     r"below the minimum lot; entry blocked to avoid breaching the cap"),
    (r"NEWS: evento critico su (\w+)",     r"NEWS: critical event on \1"),
    (r"NEWS: sentiment negativo su (\w+) \((.+?)\): conviction ridotta",
     r"NEWS: negative sentiment on \1 (\2): conviction reduced"),
    (r"NEWS: sentiment positivo su (\w+) \((.+?)\): conviction aumentata",
     r"NEWS: positive sentiment on \1 (\2): conviction increased"),
    (r"conviction ridotta",                r"conviction reduced"),
    (r"conviction aumentata",              r"conviction increased"),
    (r"DOPPIO PARERE",                     r"DUAL OPINION"),
    (r"pareri divergenti",                 r"diverging opinions"),
    (r"l'analista rialzista",              r"the bull analyst"),
    (r"l'analista ribassista",             r"the bear analyst"),
    (r"non conferma",                      r"does not confirm"),
]
_REASON_COMPILED = [(_re.compile(p), r) for p, r in _REASON_RULES]


def tr_reason(text: str, lang: str = "it") -> str:
    """Traduce una reason di decision log preservando numeri e simboli.
    lang='en' -> applica le sostituzioni note; testo non riconosciuto -> invariato."""
    if lang != "en" or not text:
        return text
    out = text
    for rx, rep in _REASON_COMPILED:
        out = rx.sub(rep, out)
    return out


from engine.param_docs import traduzioni as _traduzioni_param  # noqa: E402
PARAM_EN.update(_traduzioni_param())
