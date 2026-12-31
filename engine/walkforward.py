"""Walk-forward 'leggera' (test di stabilità nel tempo).

Idea terra-terra: invece di valutare la strategia su UN solo blocco di storico (dove è facile
illudersi), la testiamo a pezzi su finestre temporali CONSECUTIVE, ognuna un periodo diverso.
I parametri restano FISSI (quelli scelti dall'utente): non li ri-ottimizziamo. Questo risponde
alla domanda "questa strategia, coi suoi parametri, è robusta nel tempo o va a sprazzi?".

Ogni finestra è comunque un pezzo di mercato a sé: se la strategia rende +10% in una e -8%
nella successiva, è instabile (probabile curve-fitting). Se è costantemente positiva (o
costantemente negativa), almeno è coerente.

NB: questa è la versione "leggera". La versione "completa" (ri-ottimizzare i parametri su ogni
finestra di train e testare su quella di test) è un lavoro a parte, non incluso qui.

Riusa run_backtest iniettando le klines di ogni fetta: stesso identico motore del backtest
normale, fee e funding inclusi. Nessuna logica di simulazione duplicata.
"""
import time

from engine.backtest import (run_backtest, fetch_history_for, INTERVAL_MINUTES,
                             MAX_CANDLES)
from engine.strategies import REGISTRY


MIN_FINESTRE, MIN_TRADE = 5, 30


def verdetto_oos(rendimenti: list, pnl_trade: list, ritorno: float, tentativi: int = 1) -> tuple:
    """(codice, etichetta) dai risultati fuori campione.

    Contare le finestre positive non basta: su dati casuali succede spesso. Serve un campione
    minimo e un guadagno medio per operazione distinguibile dal caso. Provando piu' monete la
    soglia sale, perche' fra molte una buona per fortuna c'e' quasi sempre."""
    from statistics import NormalDist, mean, stdev
    n, m = len(rendimenti), len(pnl_trade)
    if n < MIN_FINESTRE or m < MIN_TRADE:
        return "scarso", "Campione insufficiente"
    if ritorno <= 0:
        return "non_regge", "Non robusto fuori campione"
    soglia = NormalDist().inv_cdf(1 - 0.025 / max(1, tentativi))
    dev = stdev(pnl_trade)
    t = mean(pnl_trade) / (dev / m ** 0.5) if dev > 0 else 0.0
    if sum(x > 0 for x in rendimenti) > n / 2 and t > soglia:
        return "regge", "Robusto fuori campione"
    return "fragile", "Instabile fuori campione"


def run_walkforward(strategy_name: str, params: dict, symbol: str, days: int = 60,
                    market: str = "linear", leverage: float = 1.0,
                    capital: float = 1000.0, n_windows: int = 6,
                    exchange: str = "bybit", min_margin_pct: float = 0.0,
                    network: str = "", max_position_pct: float | None = None,
                    n_slot: int = 1) -> dict:
    """Esegue la walk-forward leggera su `n_windows` finestre consecutive.
    Ritorna verdetto + dettaglio per finestra + equity out-of-sample concatenata."""
    if strategy_name not in REGISTRY:
        raise ValueError(f"strategia sconosciuta: {strategy_name}")
    cls = REGISTRY[strategy_name]
    strat = cls(dict(params or {}))
    interval = strat.interval
    minutes = INTERVAL_MINUTES.get(interval, 5)
    warmup = strat.needs_klines
    n_windows = max(2, min(int(n_windows), 12))

    # scarico tutto lo storico UNA volta
    total = min(int(days * 24 * 60 / minutes), MAX_CANDLES)
    full = fetch_history_for(exchange, symbol, interval, total, market, network)
    t0 = time.time()

    # Ogni finestra di TEST ha bisogno di `warmup` candele PRECEDENTI per scaldare gli
    # indicatori. Invece di sprecare un warmup intero per finestra (che riduce drasticamente il
    # numero di finestre su storico corto), divido la parte "testabile" (dopo il primo warmup)
    # in n blocchi, e ogni finestra parte `warmup` candele prima del suo blocco. Così le finestre
    # condividono il warmup e ne otteniamo molte di più.
    usable = len(full) - warmup
    if usable < n_windows * 25:
        # storico troppo corto: riduco le finestre ma provo a tenerne il più possibile
        n_windows = max(2, usable // 25)
    if n_windows < 2 or usable < 50:
        raise ValueError(f"storico insufficiente per la walk-forward: {len(full)} candele")

    block = usable // n_windows   # candele di TEST per finestra (il warmup è condiviso a monte)

    windows = []
    oos_equity = []        # equity out-of-sample concatenata (i pezzi mai visti, in fila)
    eq_base = capital
    rets, pnl_trade = [], []
    for i in range(n_windows):
        # la finestra i testa il blocco [i], ma parte `warmup` candele prima per gli indicatori
        test_start = warmup + i * block
        win_start = max(0, test_start - warmup)
        end = warmup + (i + 1) * block if i < n_windows - 1 else len(full)
        sl = full[win_start:end]
        if len(sl) <= warmup + 5:
            continue
        try:
            r = run_backtest(strategy_name, params, symbol, market=market,
                             leverage=leverage, capital=capital, klines=sl,
                             include_funding=False, exchange=exchange, network=network,
                             min_margin_pct=min_margin_pct, storico_prima=full[:win_start],
                             max_position_pct=max_position_pct, n_slot=n_slot)
        except Exception:
            continue
        ret = r["return_pct"]
        rets.append(ret)
        pnl_trade += [t["pnl"] for t in r["trades"]]
        # concateno l'equity: riscalo la curva della finestra sull'equity finale precedente
        for pt in r.get("equity_curve", []):
            ev = pt["equity"] if isinstance(pt, dict) else pt
            oos_equity.append(round(eq_base * (ev / capital), 2))
        eq_base = eq_base * (1 + ret / 100.0)
        # periodo leggibile della finestra (giorni effettivi)
        wdays = round(len(sl) * minutes / 1440, 1)
        # date reali del periodo testato (escludo le candele di warmup iniziali dal range mostrato)
        def _ts(c):
            try:
                return int(c[0]) // 1000
            except Exception:
                return None
        test_slice = full[test_start:end]
        windows.append({
            "window": i + 1,
            "days": wdays,
            "start_ts": _ts(test_slice[0]) if test_slice else _ts(sl[0]),
            "end_ts": _ts(test_slice[-1]) if test_slice else _ts(sl[-1]),
            "return_pct": ret,
            "n_trades": r["n_trades"],
            "win_rate": r["win_rate"],
            "max_drawdown_pct": r["max_drawdown_pct"],
            "profit_factor": r.get("profit_factor"),
        })

    if not windows:
        raise ValueError("nessuna finestra valida prodotta")

    # --- VERDETTO ---
    n = len(rets)
    positivi = sum(1 for x in rets if x > 0)
    media = sum(rets) / n
    # deviazione standard dei rendimenti (stabilità)
    var = sum((x - media) ** 2 for x in rets) / n
    std = var ** 0.5
    equity_finale = round(eq_base, 2)
    ritorno_totale = round((eq_base - capital) / capital * 100, 2)

    total_trades = sum(w["n_trades"] for w in windows)

    verdetto, verdetto_label = verdetto_oos(rets, pnl_trade, ritorno_totale)

    return {
        "symbol": symbol, "strategy": strategy_name, "interval": interval,
        "n_windows": len(windows),
        "verdict": verdetto,
        "verdict_label": verdetto_label,
        "windows_positive": positivi,
        "total_trades": total_trades,
        "avg_return_pct": round(media, 2),
        "std_return_pct": round(std, 2),
        "total_return_pct": ritorno_totale,
        "final_equity": equity_finale,
        "capital": capital,
        "windows": windows,
        "oos_equity": oos_equity,
        "candles": len(full),
        "days_effective": round(len(full) * minutes / 1440, 1),
        "funding_note": "Funding escluso nella walk-forward (molte finestre): per il costo "
                        "funding reale usa il backtest singolo." if market == "linear" else None,
        "elapsed_s": round(time.time() - t0, 2),
    }
