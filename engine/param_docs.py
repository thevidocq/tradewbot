"""Descrizioni dei parametri delle strategie, come le vede l'utente.

Unica fonte per l'interfaccia, in italiano e in inglese affiancati: una traduzione non
puo' restare indietro rispetto al testo originale, perche' stanno sulla stessa riga.

REGOLE DI SCRITTURA (valgono per ogni voce, e un test le verifica):
  - prima frase: che cosa fa il parametro
  - poi: come si imposta (unita', valori tipici, effetto di valori alti o bassi)
  - chiusura: cosa succede a 0, o i vincoli con altri parametri
  - nessun riferimento a versioni, date, casi reali o storia dello sviluppo: quella sta
    nel README e nello storico delle versioni, non nell'interfaccia
  - nessuna parola tutta in maiuscolo, salvo sigle (ATR, ADX, RSI, EMA, USDT...)
  - lunghezza contenuta: poche frasi

`COMUNI` vale per ogni strategia che usa il parametro; `PER_STRATEGIA` sostituisce la
voce comune dove, su quella strategia, il parametro significa qualcosa di diverso.
"""

COMUNI = {
    "adx_min": (
        "Forza minima del trend, misurata con l'ADX, necessaria per aprire una posizione. "
        "Valori tra 20 e 25 escludono i mercati laterali e senza direzione. 0 disattiva il filtro.",
        "Minimum trend strength, measured by ADX, required to open a position. "
        "Values between 20 and 25 exclude sideways, directionless markets. 0 disables the filter."),
    "alt_breadth_max": (
        "Rinvia le aperture long sulle alt quando il loro rialzo è già avvenuto: se la quota "
        "di alt che hanno fatto meglio di BTC negli ultimi 7 giorni è pari o superiore a "
        "questa percentuale, il long non viene aperto. Comprare dopo una corsa generale "
        "delle alt espone al ritracciamento che raggiunge gli stop. Non riguarda short, BTC "
        "ed ETH. L’indice si calcola sulle 40 alt più scambiate dell’exchange. "
        "0 disattiva il filtro.",
        "Postpones long entries on altcoins when their rally has already happened: if the "
        "share of altcoins that outperformed BTC over the last 7 days is at or above this "
        "percentage, the long is not opened. Buying after a broad altcoin run exposes you to "
        "the pullback that hits stops. It does not apply to shorts, BTC or ETH. The index is "
        "calculated on the exchange’s 40 most traded altcoins. 0 disables the filter."),
    "atr_sl": (
        "Distanza dello stop loss dal prezzo d'ingresso, in multipli dell'ATR (la volatilità media "
        "della moneta). Valori più alti lasciano più spazio al prezzo, ma aumentano la perdita "
        "quando lo stop viene raggiunto.",
        "Stop-loss distance from the entry price, in multiples of ATR (the coin's average "
        "volatility). Higher values give price more room, but increase the loss when the stop is hit."),
    "confirm_on_close": (
        "Se attivo, la strategia decide solo sulle candele chiuse e ignora quella ancora in "
        "formazione: un movimento che si esaurisce prima della chiusura non genera un ingresso. "
        "Rende il comportamento reale coerente con i backtest. 1 = attivo, 0 = decide anche sulla "
        "candela in formazione, con ingressi più rapidi ma più segnali falsi.",
        "When on, the strategy decides only on closed candles and ignores the one still forming: "
        "a move that fades before the close does not trigger an entry. This keeps live behaviour "
        "consistent with backtests. 1 = on, 0 = also decides on the forming candle, with faster "
        "entries but more false signals."),
    "conviction_mult": (
        "Aumento massimo della dimensione della posizione sui segnali di qualità più alta: con 1,5 "
        "il segnale migliore può usare fino al 50% in più. Si applica solo se conviction_sizing è "
        "attivo, e la posizione resta comunque entro i limiti di rischio del conto.",
        "Maximum increase in position size on the highest-quality signals: with 1.5 the best "
        "signal can use up to 50% more. Applies only when conviction_sizing is on, and the "
        "position always stays within the account's risk limits."),
    "conviction_sizing": (
        "Adatta la dimensione di ogni posizione alla qualità del segnale: più grande sui segnali "
        "più solidi, più piccola su quelli deboli, sempre entro i limiti di rischio. "
        "1 = attivo, 0 = stessa dimensione per ogni operazione.",
        "Scales each position to the quality of the signal: larger on stronger signals, smaller "
        "on weaker ones, always within risk limits. 1 = on, 0 = same size for every trade."),
    "htf_filter": (
        "Apre solo se la tendenza sul timeframe superiore va nella stessa direzione "
        "dell'operazione, ad esempio l'ora per una strategia a 15 minuti. "
        "1 = attivo, 0 = disattivato.",
        "Opens only when the trend on the higher timeframe points in the same direction as the "
        "trade, for example the hourly chart for a 15-minute strategy. 1 = on, 0 = off."),
    "lock_stop_pct": (
        "Livello a cui viene portato lo stop quando scatta la protezione del profitto, in "
        "percentuale dal prezzo d'ingresso: 0,5 significa mezzo punto sopra l'ingresso su un long "
        "(sotto su uno short), in genere sufficiente a coprire le commissioni. Deve essere "
        "inferiore a lock_trigger_pct. Se il prezzo è già oltre questo livello, la posizione viene "
        "chiusa. Si applica solo se lock_trigger_pct è maggiore di 0.",
        "Level the stop is moved to when profit protection triggers, as a percentage from the "
        "entry price: 0.5 means half a point above entry on a long (below on a short), usually "
        "enough to cover fees. Must be lower than lock_trigger_pct. If price is already beyond "
        "this level, the position is closed. Applies only when lock_trigger_pct is above 0."),
    "lock_trigger_pct": (
        "Protezione del profitto: guadagno, in percentuale dal prezzo d'ingresso, oltre il quale "
        "lo stop viene spostato in area di profitto e non torna più indietro. Esempio: con 1,5 e "
        "lock_stop_pct a 0,5, un long aperto a 100 porta lo stop a 100,5 quando il prezzo tocca "
        "101,5. Lo stop della strategia può solo diventare più stretto e il take profit non "
        "cambia. 0 disattiva la protezione.",
        "Profit protection: gain, as a percentage from the entry price, beyond which the stop is "
        "moved into profit and never moves back. Example: with 1.5 and lock_stop_pct at 0.5, a "
        "long opened at 100 moves its stop to 100.5 when price reaches 101.5. The strategy's stop "
        "can only get tighter, and the take profit is unchanged. 0 disables protection."),
    "min_liquidity_musdt": (
        "Solo per i bot in modalità automatica: esclude le monete con un volume scambiato nelle "
        "ultime 24 ore inferiore a questo valore, in milioni di USDT (20 = 20 milioni). Le monete "
        "poco liquide hanno spread più ampi ed esecuzioni peggiori. Non ha effetto sui bot con una "
        "moneta fissa. 0 disattiva il filtro.",
        "Automatic-mode bots only: excludes coins whose 24-hour traded volume is below this "
        "value, in millions of USDT (20 = 20 million). Illiquid coins have wider spreads and worse "
        "fills. No effect on bots with a fixed coin. 0 disables the filter."),
    "min_pos_limit_musdt": (
        "Solo per i bot in modalità automatica su OKX: esclude le monete su cui l'exchange consente "
        "una posizione massima inferiore a questo valore, in milioni di USDT. Su alcuni conti OKX il "
        "limite è uguale per tutte le monete: in quel caso il filtro esclude tutto o niente, ed è "
        "consigliabile lasciarlo a 0. Sugli altri exchange non ha effetto. 0 disattiva il filtro.",
        "Automatic-mode bots on OKX only: excludes coins on which the exchange allows a maximum "
        "position below this value, in millions of USDT. On some OKX accounts the limit is the "
        "same for every coin: the filter then excludes everything or nothing, so leaving it at 0 "
        "is recommended. No effect on other exchanges. 0 disables the filter."),
    "min_tp_fee_mult": (
        "Scarta le operazioni in cui il take profit è troppo vicino per ripagare i costi: il "
        "guadagno previsto deve valere almeno questo multiplo delle commissioni di apertura e "
        "chiusura. Valori più alti eliminano le operazioni con un margine ridotto e ne diminuiscono "
        "il numero.",
        "Skips trades whose take profit is too close to pay for costs: the expected gain must be "
        "at least this multiple of the opening and closing fees. Higher values remove thin-margin "
        "trades and reduce their number."),
    "min_vol_delta": (
        "Richiede una prevalenza minima di acquisti per aprire un long, o di vendite per aprire "
        "uno short, su una scala da 0 a 1 (ad esempio 0,2). 0 disattiva il filtro.",
        "Requires a minimum predominance of buying to open a long, or of selling to open a short, "
        "on a 0 to 1 scale (for example 0.2). 0 disables the filter."),
    "min_vol_ratio": (
        "Volume minimo della candela del segnale rispetto alla media delle ultime 20 candele: 1,2 "
        "richiede un volume superiore del 20% alla media. Esclude i segnali nati senza "
        "partecipazione del mercato. 0 disattiva il filtro.",
        "Minimum volume of the signal candle compared with the average of the last 20 candles: "
        "1.2 requires volume 20% above average. Excludes signals formed without market "
        "participation. 0 disables the filter."),
    "ob_imbalance_block": (
        "Blocca l'apertura se il book degli ordini, nei primi livelli, è sbilanciato contro la "
        "direzione dell'operazione oltre questa soglia: 0,6 blocca un long quando oltre il 60% "
        "della liquidità vicina al prezzo è in vendita. 0 disattiva il filtro.",
        "Blocks the entry when the order book's top levels are skewed against the trade beyond "
        "this threshold: 0.6 blocks a long when more than 60% of the liquidity near price is on "
        "the sell side. 0 disables the filter."),
    "reentry_new_bar": (
        "Dopo la chiusura di una posizione, impedisce di riaprire la stessa moneta prima che si "
        "chiuda una nuova candela del timeframe della strategia. Evita di rientrare subito sullo "
        "stesso segnale da cui si è appena usciti. 1 = attivo, 0 = rientro consentito subito. "
        "Sulla strategia griglia è consigliato 0, perché lavora con ingressi ripetuti sulla "
        "stessa moneta.",
        "After a position closes, prevents reopening the same coin until a new candle of the "
        "strategy's timeframe has closed. Avoids re-entering straight away on the signal just "
        "exited. 1 = on, 0 = immediate re-entry allowed. For the grid strategy 0 is recommended, "
        "since it works through repeated entries on the same coin."),
    "rsi_block_extreme": (
        "Evita di inseguire i prezzi agli estremi: non apre long con RSI sopra 70 né short con "
        "RSI sotto 30. 1 = attivo, 0 = disattivato.",
        "Avoids chasing extremes: no longs with RSI above 70 and no shorts with RSI below 30. "
        "1 = on, 0 = off."),
    "sl_pct": (
        "Stop loss in percentuale dal prezzo d'ingresso. Con la leva la distanza massima si "
        "riduce: il motore di rischio rifiuta le aperture con uno stop troppo vicino al prezzo di "
        "liquidazione, circa 60 diviso la leva (12% a 5x). 0 disattiva lo stop, scelta "
        "sconsigliata.",
        "Stop loss as a percentage from the entry price. Leverage reduces the maximum distance: "
        "the risk engine rejects entries whose stop is too close to the liquidation price, "
        "roughly 60 divided by leverage (12% at 5x). 0 disables the stop, which is not "
        "recommended."),
    "trend_ema": (
        "Filtro di tendenza aggiuntivo: apre solo se il prezzo è dalla parte giusta di questa "
        "media mobile, espressa in numero di candele (ad esempio 200). 0 disattiva il filtro.",
        "Additional trend filter: opens only when price is on the right side of this moving "
        "average, expressed in candles (for example 200). 0 disables the filter."),
    "use_divergence": (
        "Blocca l'apertura se l'RSI mostra una divergenza contraria, segno che lo slancio si sta "
        "esaurendo. 1 = attivo, 0 = disattivato.",
        "Blocks the entry when RSI shows an opposing divergence, a sign that momentum is fading. "
        "1 = on, 0 = off."),
    "use_macd": (
        "Richiede che l'istogramma del MACD confermi la direzione: crescente per i long, "
        "decrescente per gli short. 1 = attivo, 0 = disattivato.",
        "Requires the MACD histogram to confirm the direction: rising for longs, falling for "
        "shorts. 1 = on, 0 = off."),
    "use_vwap_filter": (
        "Apre solo dalla parte giusta del VWAP, il prezzo medio ponderato per i volumi: sopra per "
        "i long, sotto per gli short. 1 = attivo, 0 = disattivato.",
        "Opens only on the right side of VWAP, the volume-weighted average price: above it for "
        "longs, below it for shorts. 1 = on, 0 = off."),
}

PER_STRATEGIA = {
    # ------------------------------------------------------------------ scalper
    ("scalper", "ema_fast"): (
        "Periodo della media mobile veloce, in numero di candele. Il suo incrocio con la media "
        "lenta genera il segnale.",
        "Period of the fast moving average, in candles. Its crossover with the slow average "
        "generates the signal."),
    ("scalper", "ema_slow"): (
        "Periodo della media mobile lenta, in numero di candele. Deve essere maggiore di ema_fast.",
        "Period of the slow moving average, in candles. Must be greater than ema_fast."),
    ("scalper", "atr_tp"): (
        "Distanza del take profit dal prezzo d'ingresso, in multipli dell'ATR. Con un take profit "
        "più lontano dello stop, ogni operazione vincente compensa più di una perdente.",
        "Take-profit distance from the entry price, in multiples of ATR. With a take profit "
        "further away than the stop, each winning trade covers more than one losing trade."),
    ("scalper", "rsi_min"): (
        "Valore minimo dell'RSI per aprire uno short: sotto questa soglia la vendita arriverebbe "
        "troppo tardi.",
        "Minimum RSI to open a short: below this threshold the sell would come too late."),
    ("scalper", "rsi_max"): (
        "Valore massimo dell'RSI per aprire un long: sopra questa soglia l'acquisto arriverebbe "
        "troppo tardi.",
        "Maximum RSI to open a long: above this threshold the buy would come too late."),
    ("scalper", "exit_min_hold_bars"): (
        "Numero minimo di candele prima che un incrocio contrario delle medie possa chiudere la "
        "posizione. Evita uscite premature sul rumore subito dopo l'apertura; stop loss e take "
        "profit restano sempre attivi. 0 disattiva l'attesa.",
        "Minimum number of candles before an opposite moving-average crossover can close the "
        "position. Avoids premature exits on noise right after entry; stop loss and take profit "
        "always remain active. 0 disables the wait."),
    ("scalper", "timeframe"): (
        "Durata delle candele in minuti: 1, 3 o 5. Timeframe più lunghi producono meno operazioni "
        "ma con movimenti più ampi, su cui le commissioni pesano meno. Per timeframe da 15 minuti "
        "in su è indicata la strategia Trend. Si consiglia di verificare ogni modifica con un "
        "backtest.",
        "Candle length in minutes: 1, 3 or 5. Longer timeframes produce fewer trades with larger "
        "moves, on which fees weigh less. For 15 minutes and above, use the Trend strategy. "
        "Validate every change with a backtest."),
    # ------------------------------------------------------------------ trend
    ("trend", "adx_min"): (
        "Forza minima del trend, misurata con l'ADX, perché un breakout sia considerato valido. "
        "Intorno a 25 esclude buona parte delle rotture false. 0 disattiva il filtro.",
        "Minimum trend strength, measured by ADX, for a breakout to be considered valid. Around "
        "25 it excludes most false breakouts. 0 disables the filter."),
    ("trend", "donchian"): (
        "Numero di candele usate per il canale di Donchian: il segnale nasce quando il prezzo "
        "chiude oltre il massimo o il minimo di questo periodo.",
        "Number of candles used for the Donchian channel: a signal forms when price closes "
        "beyond the high or low of this period."),
    ("trend", "ema_filter"): (
        "Media mobile di direzione, in numero di candele: i breakout al rialzo sono validi solo "
        "sopra la media, quelli al ribasso solo sotto.",
        "Direction moving average, in candles: upside breakouts are valid only above it, "
        "downside breakouts only below it."),
    ("trend", "atr_trail"): (
        "Distanza del trailing stop dal prezzo, in multipli dell'ATR. Valori più alti lasciano più "
        "spazio al trend, valori più bassi proteggono prima il guadagno.",
        "Trailing-stop distance from price, in multiples of ATR. Higher values give the trend more "
        "room, lower values lock in gains sooner."),
    ("trend", "trail_activate_atr"): (
        "Guadagno, in multipli dell'ATR, oltre il quale il trailing stop comincia a seguire il "
        "prezzo. Fino ad allora resta lo stop iniziale, per non uscire su un normale "
        "ritracciamento. 0 attiva il trailing da subito.",
        "Gain, in multiples of ATR, beyond which the trailing stop starts following price. Until "
        "then the initial stop remains, so a normal pullback does not close the trade. 0 starts "
        "trailing immediately."),
    ("trend", "trail_tighten_atr"): (
        "Guadagno, in multipli dell'ATR, oltre il quale il trailing passa dalla distanza ampia "
        "(atr_trail) a quella stretta (atr_trail_tight), per proteggere i guadagni più "
        "consistenti. Deve essere maggiore di trail_activate_atr. 0 mantiene un'unica distanza.",
        "Gain, in multiples of ATR, beyond which trailing switches from the wide distance "
        "(atr_trail) to the tight one (atr_trail_tight), to protect larger gains. Must be greater "
        "than trail_activate_atr. 0 keeps a single distance."),
    ("trend", "atr_trail_tight"): (
        "Distanza del trailing stop, in multipli dell'ATR, dopo il superamento di "
        "trail_tighten_atr. Deve essere inferiore ad atr_trail. Non ha effetto se "
        "trail_tighten_atr è 0.",
        "Trailing-stop distance, in multiples of ATR, once trail_tighten_atr is exceeded. Must be "
        "lower than atr_trail. No effect when trail_tighten_atr is 0."),
    ("trend", "sl_pct"): (
        "Stop fisso, in percentuale dal prezzo d'ingresso, al posto del trailing in ATR: resta "
        "fermo per tutta la durata della posizione. Quando è attivo, i parametri del trailing "
        "non hanno effetto. 0 mantiene il trailing in ATR.",
        "Fixed stop, as a percentage of the entry price, replacing the ATR trailing stop: it "
        "stays put for the whole life of the position. When active, the trailing parameters have "
        "no effect. 0 keeps the ATR trailing stop."),
    ("trend", "max_hold_hours"): (
        "Durata massima della posizione, in ore: raggiunta, la posizione viene chiusa al prezzo "
        "di mercato. 168 corrisponde a 7 giorni. 0 disattiva il limite.",
        "Maximum position duration, in hours: once reached, the position is closed at market "
        "price. 168 equals 7 days. 0 disables the limit."),
    ("trend", "long_only"): (
        "Apre solo posizioni long e ignora le rotture al ribasso. 1 attivo, 0 opera in entrambe "
        "le direzioni.",
        "Opens long positions only and ignores downside breakouts. 1 active, 0 trades both "
        "directions."),
    ("trend", "min_breakout_atr"): (
        "Distanza minima, in multipli dell'ATR, tra il prezzo d'ingresso e il livello rotto. Le "
        "rotture troppo deboli rientrano spesso nel canale: questo valore le esclude. 0 disattiva "
        "il limite.",
        "Minimum distance, in multiples of ATR, between the entry price and the broken level. "
        "Weak breakouts often fall back into the channel: this value excludes them. 0 disables "
        "the limit."),
    ("trend", "max_breakout_atr"): (
        "Distanza massima, in multipli dell'ATR, tra il prezzo d'ingresso e il livello rotto. "
        "Oltre questa distanza l'ingresso arriverebbe dopo gran parte del movimento, con un rischio "
        "elevato di ritracciamento. 0 disattiva il limite.",
        "Maximum distance, in multiples of ATR, between the entry price and the broken level. "
        "Beyond it the entry would come after most of the move, with a high risk of a pullback. "
        "0 disables the limit."),
    ("trend", "min_vol_delta"): (
        "Richiede che i volumi confermino la direzione del breakout: prevalenza di acquisti sulle "
        "rotture al rialzo, di vendite su quelle al ribasso, su una scala da 0 a 1. "
        "0 disattiva il filtro.",
        "Requires volume to confirm the breakout direction: buying predominance on upside "
        "breakouts, selling on downside ones, on a 0 to 1 scale. 0 disables the filter."),
    ("trend", "rsi_block_extreme"): (
        "Non apre long con RSI sopra 70 né short con RSI sotto 30. Sui breakout può escludere "
        "anche rotture valide, che spesso partono da un RSI già elevato. 1 = attivo, "
        "0 = disattivato.",
        "No longs with RSI above 70 and no shorts with RSI below 30. On breakouts it can also "
        "exclude valid moves, which often start from an already high RSI. 1 = on, 0 = off."),
    ("trend", "require_squeeze"): (
        "Considera solo i breakout che seguono una fase di compressione della volatilità (bande "
        "di Bollinger all'interno dei canali di Keltner). Riduce molto il numero di operazioni, "
        "concentrandole sulle rotture con maggiore potenziale. 1 = attivo, 0 = disattivato.",
        "Considers only breakouts that follow a volatility squeeze (Bollinger Bands inside the "
        "Keltner Channels). Greatly reduces the number of trades, focusing on breakouts with more "
        "potential. 1 = on, 0 = off."),
    ("trend", "squeeze_lookback"): (
        "Numero di candele entro cui deve essersi verificata la compressione perché il breakout "
        "sia valido. Si applica solo se require_squeeze è attivo.",
        "Number of candles within which the squeeze must have occurred for the breakout to be "
        "valid. Applies only when require_squeeze is on."),
    # ------------------------------------------------------------------ meanrev
    ("meanrev", "rsi_low"): (
        "Soglia di ipervenduto dell'RSI: sotto questo valore la strategia valuta un acquisto.",
        "RSI oversold threshold: below this value the strategy considers a buy."),
    ("meanrev", "rsi_high"): (
        "Soglia di ipercomprato dell'RSI: sopra questo valore la strategia valuta una vendita.",
        "RSI overbought threshold: above this value the strategy considers a sell."),
    ("meanrev", "bb_period"): (
        "Numero di candele usate per le bande di Bollinger. La media centrale delle bande è anche "
        "il target del take profit.",
        "Number of candles used for the Bollinger Bands. The bands' middle line is also the "
        "take-profit target."),
    ("meanrev", "adx_max"): (
        "Forza massima del trend, misurata con l'ADX, oltre la quale la strategia non entra: con "
        "un trend forte le inversioni sono meno probabili. 0 disattiva il filtro.",
        "Maximum trend strength, measured by ADX, above which the strategy does not enter: "
        "reversals are less likely in a strong trend. 0 disables the filter."),
    ("meanrev", "htf_bias"): (
        "Evita di operare contro una tendenza netta sul timeframe superiore: se è chiaramente "
        "rialzista blocca le vendite, se è chiaramente ribassista blocca gli acquisti. Con una "
        "tendenza incerta restano possibili entrambe le direzioni. È meno restrittivo di "
        "htf_filter. 1 = attivo, 0 = disattivato.",
        "Avoids trading against a clear trend on the higher timeframe: when it is clearly bullish "
        "it blocks shorts, when clearly bearish it blocks longs. With an unclear trend both "
        "directions remain possible. Less restrictive than htf_filter. 1 = on, 0 = off."),
    ("meanrev", "min_vol_delta"): (
        "Richiede un segnale di inversione nei volumi prima di entrare: prevalenza di acquisti "
        "per il long, di vendite per lo short, su una scala da 0 a 1. 0 disattiva il filtro.",
        "Requires a reversal signal in volume before entering: buying predominance for a long, "
        "selling for a short, on a 0 to 1 scale. 0 disables the filter."),
    ("meanrev", "use_divergence"): (
        "Richiede una divergenza dell'RSI a favore dell'inversione prima di entrare, come conferma "
        "che la spinta si sta esaurendo. Riduce il numero di operazioni. 1 = attivo, "
        "0 = disattivato.",
        "Requires an RSI divergence in favour of the reversal before entering, confirming that "
        "the move is losing strength. Reduces the number of trades. 1 = on, 0 = off."),
    ("meanrev", "spike_pct"): (
        "Se maggiore di 0, la strategia entra solo dopo un movimento violento: una discesa di "
        "almeno questa percentuale per il long, una salita per lo short, misurata sulle ultime "
        "spike_lookback candele. Limita le operazioni agli eccessi di mercato. 0 disattiva il "
        "filtro.",
        "When above 0, the strategy enters only after a sharp move: a drop of at least this "
        "percentage for a long, a rise for a short, measured over the last spike_lookback "
        "candles. Limits trading to market excesses. 0 disables the filter."),
    ("meanrev", "spike_lookback"): (
        "Numero di candele su cui misurare il movimento richiesto da spike_pct: con candele da "
        "5 minuti, 3 corrisponde agli ultimi 15 minuti. Si applica solo se spike_pct è maggiore "
        "di 0.",
        "Number of candles over which the move required by spike_pct is measured: with 5-minute "
        "candles, 3 covers the last 15 minutes. Applies only when spike_pct is above 0."),
    # ------------------------------------------------------------------ grid
    ("grid", "range_low"): (
        "Prezzo minimo della griglia. Obbligatorio.",
        "Lowest price of the grid. Required."),
    ("grid", "range_high"): (
        "Prezzo massimo della griglia. Obbligatorio; deve essere maggiore di range_low.",
        "Highest price of the grid. Required; must be greater than range_low."),
    ("grid", "levels"): (
        "Numero di livelli in cui viene divisa la griglia tra il prezzo minimo e il massimo. Più "
        "livelli producono operazioni più frequenti e più piccole.",
        "Number of levels the grid is divided into between the lowest and highest price. More "
        "levels produce more frequent, smaller trades."),
    # ------------------------------------------------------------------ dca
    ("dca", "drop_pct"): (
        "Calo, in percentuale dal massimo recente, che fa scattare un nuovo acquisto.",
        "Drop, as a percentage from the recent high, that triggers a new buy."),
    ("dca", "tp_pct"): (
        "Guadagno, in percentuale, al quale la posizione viene chiusa.",
        "Gain, as a percentage, at which the position is closed."),
    # ------------------------------------------------------------------ rotation
    ("rotation", "lookback_days"): (
        "Periodo, in giorni, su cui si misura il rendimento di ogni moneta. Periodi brevi rendono "
        "la strategia più reattiva ma più sensibile ai movimenti passeggeri, periodi lunghi più "
        "stabile. Valori ammessi da 2 a 8.",
        "Period, in days, over which each coin's return is measured. Short periods make the "
        "strategy more responsive but more sensitive to short-lived moves, long periods more "
        "stable. Allowed values: 2 to 8."),
    ("rotation", "entry_mom_pct"): (
        "Rendimento minimo, in percentuale sul periodo lookback_days, perché una moneta sia "
        "considerata per l'acquisto. Valori più alti selezionano solo le tendenze più forti. Deve "
        "essere maggiore di exit_mom_pct.",
        "Minimum return, as a percentage over the lookback_days period, for a coin to be "
        "considered for purchase. Higher values select only the strongest trends. Must be greater "
        "than exit_mom_pct."),
    ("rotation", "fresh_hours"): (
        "Finestra recente, in ore, in cui si verifica che il rialzo sia ancora in corso (vedi "
        "fresh_min_pct e max_spike_share_pct). Evita di acquistare monete il cui rendimento "
        "dipende da un movimento ormai concluso. 0 disattiva entrambi i controlli.",
        "Recent window, in hours, used to check that the rise is still under way (see "
        "fresh_min_pct and max_spike_share_pct). Avoids buying coins whose return comes from a "
        "move that has already ended. 0 disables both checks."),
    ("rotation", "fresh_min_pct"): (
        "Rendimento minimo, in percentuale, nella finestra fresh_hours. Con 0 basta che il prezzo "
        "non sia sceso; valori più alti richiedono che il rialzo sia ancora chiaramente in atto. "
        "Valori negativi tollerano una breve pausa.",
        "Minimum return, as a percentage, within the fresh_hours window. With 0 price just must "
        "not have fallen; higher values require the rise to be clearly continuing. Negative "
        "values tolerate a short pause."),
    ("rotation", "max_spike_share_pct"): (
        "Quota massima del rialzo complessivo concentrata nella finestra fresh_hours. Distingue "
        "una tendenza costruita nel tempo da un picco improvviso: con 60 una moneta viene esclusa "
        "se oltre il 60% del suo guadagno è arrivato nelle ultime ore. 0 disattiva il controllo.",
        "Maximum share of the total rise concentrated in the fresh_hours window. Distinguishes a "
        "trend built over time from a sudden spike: with 60 a coin is excluded when more than 60% "
        "of its gain came in the last hours. 0 disables the check."),
    ("rotation", "max_drawdown_pct"): (
        "Distanza massima, in percentuale, tra il prezzo attuale e il massimo del periodo. Esclude "
        "le monete che hanno già iniziato a ritracciare; valori troppo bassi portano ad acquistare "
        "sui massimi. Con conviction_sizing attivo, le monete ammesse ma più lontane dal massimo "
        "ricevono anche una posizione più piccola. 0 disattiva il controllo.",
        "Maximum distance, as a percentage, between the current price and the period high. "
        "Excludes coins that have already started to pull back; values that are too low lead to "
        "buying at the top. With conviction_sizing on, admitted coins further from their high "
        "also get a smaller position. 0 disables the check."),
    ("rotation", "exit_mom_pct"): (
        "Chiude la posizione quando il rendimento sul periodo lookback_days scende sotto questa "
        "percentuale. Il rendimento si misura dall'inizio del periodo, non dal prezzo d'ingresso: "
        "dopo rialzi molto ampi la soglia può non essere mai raggiunta. 0 disattiva questa uscita "
        "e lascia la gestione a stop, trailing e protezione del profitto.",
        "Closes the position when the return over the lookback_days period falls below this "
        "percentage. Return is measured from the start of the period, not from the entry price: "
        "after very large rises the threshold may never be reached. 0 disables this exit and "
        "leaves management to the stop, trailing and profit protection."),
    ("rotation", "sl_pct"): (
        "Stop loss in percentuale dal prezzo d'ingresso, attivo fino all'attivazione del trailing. "
        "Con la leva la distanza massima si riduce: il motore di rischio rifiuta le aperture con "
        "uno stop troppo vicino al prezzo di liquidazione, circa 60 diviso la leva (12% a 5x). "
        "0 disattiva lo stop, scelta sconsigliata.",
        "Stop loss as a percentage from the entry price, active until trailing starts. Leverage "
        "reduces the maximum distance: the risk engine rejects entries whose stop is too close to "
        "the liquidation price, roughly 60 divided by leverage (12% at 5x). 0 disables the stop, "
        "which is not recommended."),
    ("rotation", "trail_pct"): (
        "Distanza del trailing stop dal massimo raggiunto dalla posizione, in percentuale. Lo stop "
        "sale a ogni nuovo massimo e non scende mai: con 12, se il prezzo sale da 100 a 130 lo "
        "stop si porta a 114,4. 0 disattiva il trailing.",
        "Trailing-stop distance from the position's highest price, as a percentage. The stop "
        "rises with every new high and never moves down: with 12, if price rises from 100 to 130 "
        "the stop moves to 114.4. 0 disables trailing."),
    ("rotation", "trail_start_pct"): (
        "Guadagno, in percentuale dal prezzo d'ingresso, oltre il quale si attiva il trailing. "
        "Fino ad allora resta lo stop di sl_pct. Deve essere maggiore di trail_pct, altrimenti il "
        "trailing partirebbe con uno stop più largo di quello iniziale.",
        "Gain, as a percentage from the entry price, beyond which trailing starts. Until then the "
        "sl_pct stop remains. Must be greater than trail_pct, otherwise trailing would start with "
        "a wider stop than the initial one."),
    ("rotation", "htf_adx_filter"): (
        "Prima di ogni apertura verifica la forza del trend sulle candele a 4 ore con l'ADX, e "
        "apre solo se raggiunge htf_adx_min. Evita gli ingressi su movimenti brevi in un mercato "
        "senza direzione. 1 = attivo, 0 = disattivato.",
        "Before each entry it checks trend strength on 4-hour candles with ADX, and opens only if "
        "it reaches htf_adx_min. Avoids entries on short moves in a directionless market. "
        "1 = on, 0 = off."),
    ("rotation", "htf_adx_min"): (
        "Valore minimo dell'ADX a 4 ore per consentire un'apertura. Valori più alti rendono gli "
        "ingressi più selettivi. Si applica solo se htf_adx_filter è attivo.",
        "Minimum 4-hour ADX required to allow an entry. Higher values make entries more "
        "selective. Applies only when htf_adx_filter is on."),
    ("rotation", "htf_adx_dir"): (
        "Con htf_adx_filter attivo, controlla anche la direzione del trend a 4 ore: apre long "
        "solo se +DI è sopra -DI. Un ADX alto indica un trend forte ma non dice il verso: "
        "senza questo controllo un 4 ore in forte discesa supera il filtro. "
        "1 = attivo, 0 = disattivato.",
        "With htf_adx_filter on, it also checks the direction of the 4-hour trend: it opens "
        "long only if +DI is above -DI. A high ADX means a strong trend but says nothing about "
        "its direction: without this check a 4-hour chart in a strong decline passes the "
        "filter. 1 = on, 0 = off."),
    ("rotation", "entry_max_pctb"): (
        "Apre solo se il prezzo non è nella parte alta delle Bande di Bollinger. Il valore è "
        "il %B massimo ammesso: 0 corrisponde alla banda bassa, 0,5 alla media, 1 alla banda "
        "alta. Con 0,5 il bot compra una moneta forte solo durante un ritracciamento, non al "
        "picco. Valori più alti consentono più aperture. 0 = disattivato.",
        "Opens only if price is not in the upper part of the Bollinger Bands. The value is the "
        "maximum %B allowed: 0 is the lower band, 0.5 the average, 1 the upper band. With 0.5 "
        "the bot buys a strong coin only during a pullback, not at the peak. Higher values "
        "allow more entries. 0 = off."),
    ("rotation", "entry_at_close"): (
        "Apre solo subito dopo la chiusura della candela, quando il segnale e' appena nato. "
        "Se il segnale e' vero da tempo e si libera uno slot a meta' candela, l'apertura "
        "aspetta la chiusura successiva e si fa solo se il segnale c'e' ancora. "
        "1 = attivo, 0 = disattivato.",
        "Opens only right after the candle closes, when the signal is new. If the signal has "
        "been valid for a while and a slot frees up mid-candle, the entry waits for the next "
        "close and goes ahead only if the signal is still there. 1 = on, 0 = off."),
    # ------------------------------------------------------------------ swing
    ("swing", "trend_ema"): (
        "Media mobile lenta che definisce la tendenza principale, in numero di candele: la "
        "strategia compra solo con il prezzo sopra la media e la media in salita, e vende nel "
        "caso opposto. Deve essere maggiore di pull_ema.",
        "Slow moving average defining the main trend, in candles: the strategy buys only with "
        "price above the average and the average rising, and sells in the opposite case. Must be "
        "greater than pull_ema."),
    ("swing", "pull_ema"): (
        "Media mobile veloce, in numero di candele, che il prezzo deve toccare durante il "
        "ritracciamento perché si formi un segnale. Deve essere minore di trend_ema.",
        "Fast moving average, in candles, that price must touch during the pullback for a signal "
        "to form. Must be lower than trend_ema."),
    ("swing", "pull_lookback"): (
        "Numero di candele entro cui deve essere avvenuto il tocco della media veloce. Valori "
        "bassi accettano solo ritracciamenti recenti. Minimo 2.",
        "Number of candles within which the touch of the fast average must have occurred. Low "
        "values accept only recent pullbacks. Minimum 2."),
    ("swing", "swing_lookback"): (
        "Numero di candele in cui cercare l'ultimo minimo (per i long) o massimo (per gli short) "
        "su cui posizionare lo stop. Minimo 3.",
        "Number of candles searched for the latest low (for longs) or high (for shorts) used to "
        "place the stop. Minimum 3."),
    ("swing", "atr_pad"): (
        "Margine aggiuntivo dello stop oltre il minimo o il massimo di riferimento, in multipli "
        "dell'ATR, per non collocarlo nel punto in cui si concentrano gli ordini.",
        "Additional stop buffer beyond the reference low or high, in multiples of ATR, so the "
        "stop is not placed where orders cluster."),
    ("swing", "rr_target"): (
        "Distanza del take profit in multipli del rischio: con 1,5 il target è 1,5 volte la "
        "distanza dello stop, e basta circa il 40% di operazioni vincenti per chiudere in pari. "
        "Di fabbrica 1,5: sui trade reali nessuno arrivava a 2,5. Minimo 1.",
        "Take-profit distance in multiples of risk: with 1.5 the target is 1.5 times the stop "
        "distance, and about 40% winning trades are enough to break even. Default 1.5: on real "
        "trades none reached 2.5. Minimum 1."),
    ("swing", "max_sl_atr"): (
        "Distanza massima dello stop, in multipli dell'ATR: se il minimo di riferimento è più "
        "lontano, lo stop viene avvicinato a questo valore per non aprire operazioni con un "
        "rischio sproporzionato. Di fabbrica 2 (con 3 lo stop medio era del 6,4%).",
        "Maximum stop distance, in multiples of ATR: when the reference low is further away, the "
        "stop is brought in to this value to avoid trades with disproportionate risk. Default 2 "
        "(with 3 the average stop was 6.4%)."),
    ("swing", "adx_min"): (
        "Forza minima del trend sul 4 ore, misurata con l'ADX: sotto questo valore il setup non "
        "apre. Di fabbrica 20: sui trade reali quelli con trend debole hanno perso di più. "
        "0 disattiva il filtro.",
        "Minimum trend strength on the 4-hour chart, measured by ADX: below this value the setup "
        "does not open. Default 20: on real trades those with a weak trend lost more. 0 disables "
        "the filter."),
    ("swing", "max_ext_atr"): (
        "Distanza massima del prezzo dalla media lenta, in multipli dell'ATR: oltre, il prezzo è "
        "già scappato e l'ingresso arriva tardi. Di fabbrica 1,5. 0 disattiva il controllo.",
        "Maximum distance of price from the slow average, in multiples of ATR: beyond it, price "
        "has already run and the entry comes late. Default 1.5. 0 disables the check."),
    ("swing", "btc_align"): (
        "Long solo con BTC sopra la sua EMA50 sul 4 ore, short solo sotto. Sui trade reali quelli "
        "contro BTC hanno perso molto di più. Non si applica a BTC stesso. 1 = attivo, 0 = spento.",
        "Longs only with BTC above its 4-hour EMA50, shorts only below. On real trades those "
        "against BTC lost much more. Not applied to BTC itself. 1 = on, 0 = off."),
    ("swing", "short_alt"): (
        "Short sulle alt: 0 sempre, 1 solo con l'Indice Altcoin in ribasso (Iniziale o Avanzato), 2 mai. "
        "BTC ed ETH non sono toccati. Di fabbrica 1: sui trade reali gli short sulle alt hanno "
        "perso quasi sempre, molto meno con le alt in ribasso.",
        "Shorts on altcoins: 0 always, 1 only with the Altcoin Index in decline (Early or Advanced), 2 never. BTC "
        "and ETH are not affected. Default 1: on real trades altcoin shorts lost almost always, "
        "much less with altcoins falling."),
    ("swing", "fib_filter"): (
        "Filtro Fibonacci: 1 = entra solo se il ritracciamento sta tra fib_min e fib_max del "
        "movimento recente, 0 = spento (di fabbrica). Un ritracciamento troppo piccolo è un "
        "ingresso prematuro, uno troppo profondo segnala un trend probabilmente finito.",
        "Fibonacci filter: 1 = enters only if the pullback lies between fib_min and fib_max of "
        "the recent move, 0 = off (default). A pullback that is too shallow is a premature entry, "
        "one that is too deep signals a trend that has probably ended."),
    ("swing", "fib_min"): (
        "Ritracciamento minimo per entrare, come frazione del movimento: 0,382 è il 38,2%.",
        "Minimum pullback to enter, as a fraction of the move: 0.382 is 38.2%."),
    ("swing", "fib_max"): (
        "Ritracciamento massimo per entrare, come frazione del movimento: 0,618 è il 61,8%.",
        "Maximum pullback to enter, as a fraction of the move: 0.618 is 61.8%."),
    ("swing", "fib_lookback"): (
        "Candele su cui si misura il movimento (massimo e minimo): 30 candele da 4 ore sono 5 "
        "giorni. Minimo 10.",
        "Candles over which the move is measured (high and low): 30 four-hour candles are 5 days. "
        "Minimum 10."),
    ("swing", "rsi_block"): (
        "Non apre long con RSI pari o superiore a 70 né short con RSI pari o inferiore a 30. "
        "1 = attivo, 0 = disattivato.",
        "No longs with RSI at or above 70 and no shorts with RSI at or below 30. 1 = on, 0 = off."),
}


def testo(strategia: str, parametro: str, lingua: str = "it") -> str | None:
    voce = PER_STRATEGIA.get((strategia, parametro)) or COMUNI.get(parametro)
    if not voce:
        return None
    return voce[1] if lingua == "en" else voce[0]


def traduzioni() -> dict:
    """{testo italiano: testo inglese} per tutte le voci, per il traduttore del backend."""
    fuori = {it: en for it, en in COMUNI.values()}
    fuori.update({it: en for it, en in PER_STRATEGIA.values()})
    return fuori
