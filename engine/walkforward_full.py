"""Walk-forward COMPLETA (con ri-ottimizzazione dei parametri).

Differenza dalla leggera (walkforward.py): qui, su OGNI finestra di allenamento, si prova una
griglia di combinazioni di parametri (grid search), si sceglie la migliore sul train, e la si
applica alla finestra di test SUCCESSIVA (dati mai visti). Poi si scorre.

Questo simula quello che faresti nella realtà: ottimizzo sul passato recente, applico al futuro
prossimo, riottimizzo, vado avanti. Il valore vero non è "trovare i parametri buoni" (facile e
ingannevole sul singolo blocco) ma vedere se i parametri ottimizzati su un periodo REGGONO sul
periodo successivo che non hanno visto.

Output ricco: per ogni finestra mostra TUTTE le combinazioni provate sul train coi loro
risultati (per la UI cliccabile), quale ha vinto, e come ha reso quella vincente sul test.

Tiene tutto sotto controllo: la griglia è limitata a 2-3 parametri chiave per strategia
(meno overfitting, più veloce). Riusa run_backtest come motore.
"""
import time
import itertools
import logging

from engine.backtest import run_backtest, fetch_history_for, INTERVAL_MINUTES, MAX_CANDLES
from engine.strategies import REGISTRY

log = logging.getLogger("walkforward")


# Griglie di ottimizzazione: per ogni strategia, i 2-3 parametri CHIAVE e i valori da provare.
# Scelti attorno ai default per esplorare senza esplodere il numero di combinazioni.
OPT_GRID = {
    # Griglie curate: i parametri che spostano davvero il risultato, non tutti.
    # La grid search è un prodotto cartesiano, quindi ogni asse moltiplica le combo e
    # l'overfitting: meglio pochi assi giusti che decine inutili. Dove abbiamo aggiunto
    # un filtro nuovo includiamo il valore "off" (0), così la WF confronta da sola
    # con-vs-senza e sceglie il migliore per finestra.
    "scalper": {
        "atr_tp": [2.0, 3.0, 4.0],
        "atr_sl": [1.5, 2.0, 2.5],
        "adx_min": [15, 20, 25],
        "exit_min_hold_bars": [0, 3, 5],   # 0 = off: A/B dell'hold minimo
        "min_tp_fee_mult": [1.5, 2.0, 3.0],
    },
    "trend": {
        "donchian": [15, 20, 30],
        "atr_trail": [2.0, 2.5, 3.0],
        "adx_min": [20, 25, 30],
        "require_squeeze": [0, 1],          # 0 = off: A/B dello squeeze breakout
        "min_vol_ratio": [1.0, 1.2, 1.4],
    },
    "meanrev": {
        "rsi_low": [22, 25, 28],
        "rsi_high": [72, 75, 78],
        "atr_sl": [1.0, 1.5, 2.0],
        "min_tp_fee_mult": [1.5, 2.0, 3.0],
        "adx_max": [20, 25, 30],            # gate di regime: range vs trend
    },
    "dca": {
        "drop_pct": [1.5, 2.0, 3.0],
        "tp_pct": [3.0, 5.0, 7.0],
        "sl_pct": [8.0, 10.0, 11.5],
    },
    "rotation": {
        "lookback_days": [4, 7, 8],
        "entry_mom_pct": [6.0, 10.0, 15.0],
        "exit_mom_pct": [0.0, 3.0],
        "sl_pct": [5.0, 7.0, 10.0],
    },
    "swing": {
        "trend_ema": [40, 50, 80],
        "pull_lookback": [4, 5, 6],
        "rr_target": [1.5, 2.0, 2.5],
        "max_sl_atr": [1.5, 2.0, 2.5],
    },
}


def _combos(grid: dict) -> list:
    """Prodotto cartesiano della griglia -> lista di dict parametri."""
    if not grid:
        return [{}]
    keys = list(grid.keys())
    out = []
    for vals in itertools.product(*[grid[k] for k in keys]):
        out.append(dict(zip(keys, vals)))
    return out


def run_walkforward_full(strategy_name: str, base_params: dict, symbol: str, days: int = 90,
                         market: str = "linear", leverage: float = 1.0,
                         capital: float = 1000.0, n_windows: int = 5,
                         progress=None, min_margin_pct: float = 0.0,
                         exchange: str = "bybit", network: str = "",
                         max_position_pct: float | None = None, n_slot: int = 1,
                         tentativi: int = 1) -> dict:
    """Walk-forward con ri-ottimizzazione. `progress(pct, msg)` opzionale per la UI.
    Ritorna verdetto + per ogni finestra: combinazioni provate (train), la vincente, il
    risultato sul test (out-of-sample)."""
    if strategy_name not in REGISTRY:
        raise ValueError(f"strategia sconosciuta: {strategy_name}")
    grid = OPT_GRID.get(strategy_name)
    if not grid:
        raise ValueError(f"la strategia '{strategy_name}' non ha parametri ottimizzabili "
                         f"(es. grid/dca a range fisso): usa la walk-forward semplice")
    cls = REGISTRY[strategy_name]
    strat = cls(dict(base_params or {}))
    interval = strat.interval
    minutes = INTERVAL_MINUTES.get(interval, 5)
    warmup = strat.needs_klines
    n_windows = max(2, min(int(n_windows), 8))

    total = min(int(days * 24 * 60 / minutes), MAX_CANDLES)
    full = fetch_history_for(exchange, symbol, interval, total, market, network)
    t0 = time.time()

    # servono finestre a COPPIE: train (ottimizza) + test (verifica). Divido lo storico in
    # n_windows+1 blocchi: ogni coppia (blocco i = train, blocco i+1 = test).
    usable = len(full) - warmup
    nblocks = n_windows + 1
    if usable < nblocks * (warmup + 20):
        nblocks = max(3, usable // (warmup + 20))
        n_windows = nblocks - 1
    if n_windows < 2:
        raise ValueError(f"storico insufficiente per la walk-forward completa: {len(full)} candele")

    block = (len(full) - warmup) // nblocks
    combos = _combos(grid)
    # scarta le combo internamente incoerenti PRIMA di spendere backtest: per rotation
    # tutte quelle con entry_mom_pct <= exit_mom_pct (isteresi rotta) sarebbero solo
    # rumore nella grid search. Usa lo stesso validatore dell'API (unica fonte di verità).
    from blueprints.bots import _validate_param_combo as _vpc
    combos = [c for c in combos if _vpc(strategy_name, {**(base_params or {}), **c}) is None] or [{}]
    # la configurazione di partenza e' sempre fra quelle provate; fuori quelle che il motore
    # rifiuterebbe per lo stop oltre il buffer di liquidazione
    from engine.risk import sl_pct_max
    _att = {**cls.default_params, **(base_params or {})}
    _base = {k: _att[k] for k in grid if k in _att}
    if _base and _base not in combos:
        combos.insert(0, _base)
    _tetto = sl_pct_max(leverage) if market == "linear" else 0
    if _tetto:
        combos = [c for c in combos
                  if float({**_att, **c}.get("sl_pct") or 0) <= _tetto * 0.98] or combos[:1]
    log.info("WF avvio %s %s: %dgg, %d combo/finestra, %d finestre",
             strategy_name, symbol, days, len(combos), n_windows)

    def bt(params_override, sl, prima=None):
        p = dict(base_params or {})
        p.update(params_override)
        return run_backtest(strategy_name, p, symbol, market=market, leverage=leverage,
                            capital=capital, klines=sl, include_funding=False,
                            min_margin_pct=min_margin_pct, exchange=exchange,
                            network=network, storico_prima=prima,
                            max_position_pct=max_position_pct, n_slot=n_slot)

    windows = []
    oos_equity = []
    eq_base = capital
    rets, pnl_trade = [], []
    total_steps = n_windows * len(combos)
    step = 0
    skipped_errors = 0
    skipped_no_trades = 0     # finestre senza alcuna combo con trade

    for i in range(n_windows):
        # blocco train = [i], blocco test = [i+1]
        tr_start = i * block
        tr_end = warmup + (i + 1) * block
        te_start = (i + 1) * block
        te_end = warmup + (i + 2) * block if i < n_windows - 1 else len(full)
        train = full[tr_start:tr_end]
        test = full[te_start:te_end]
        if len(train) <= warmup + 5 or len(test) <= warmup + 5:
            continue

        train_days = len(train) * minutes / 1440
        min_trades_req = max(3, int(train_days / 7))
        def _score(r):
            return r["return_pct"] - 0.3 * r["max_drawdown_pct"]
        tried = []
        best = None
        best_fallback = None
        for combo in combos:
            step += 1
            if progress and step % 3 == 0:
                progress(10 + 80 * step / total_steps,
                         f"finestra {i+1}/{n_windows}, combinazione {len(tried)+1}/{len(combos)}")
            try:
                r = bt(combo, train, full[:tr_start])
            except Exception:
                skipped_errors += 1
                continue
            row = {"params": combo, "return_pct": r["return_pct"], "n_trades": r["n_trades"],
                   "win_rate": r["win_rate"], "max_drawdown_pct": r["max_drawdown_pct"],
                   "profit_factor": r.get("profit_factor"),
                   "score": round(_score(r), 2)}
            tried.append(row)
            if r["n_trades"] >= min_trades_req:
                if best is None or row["score"] > best["score"]:
                    best = row
            elif r["n_trades"] >= 1:
                if best_fallback is None or row["score"] > best_fallback["score"]:
                    best_fallback = row

        low_sample = False
        if best is None and best_fallback is not None:
            best, low_sample = best_fallback, True

        if best is None:
            # nessuna combo ha fatto trade sul train: salto la finestra (tracciato)
            skipped_no_trades += 1
            continue

        # --- applico i parametri vincenti al TEST (out-of-sample) ---
        try:
            rt = bt(best["params"], test, full[:te_start])
        except Exception:
            continue
        ret = rt["return_pct"]
        rets.append(ret)
        pnl_trade += [t["pnl"] for t in rt["trades"]]
        for pt in rt.get("equity_curve", []):
            ev = pt["equity"] if isinstance(pt, dict) else pt
            oos_equity.append(round(eq_base * (ev / capital), 2))
        eq_base = eq_base * (1 + ret / 100.0)

        # ordino le combinazioni provate per rendimento (per la UI: le migliori in alto)
        tried_sorted = sorted(tried, key=lambda x: x.get("score", x["return_pct"]), reverse=True)
        def _ts(c):
            try:
                return int(c[0]) // 1000   # ms -> s
            except Exception:
                return None
        windows.append({
            "window": i + 1,
            "train_days": round(len(train) * minutes / 1440, 1),
            "test_days": round(len(test) * minutes / 1440, 1),
            "train_start_ts": _ts(train[0]), "train_end_ts": _ts(train[-1]),
            "test_start_ts": _ts(test[0]), "test_end_ts": _ts(test[-1]),
            "best_params": best["params"],
            "best_train_return": best["return_pct"],
            "best_train_score": best.get("score"),
            "min_trades_required": min_trades_req,
            "low_sample": low_sample,   # selezione ripiegata sul vecchio criterio
            "test_return_pct": ret,
            "test_trades": rt["n_trades"],
            "test_win_rate": rt["win_rate"],
            "test_max_drawdown_pct": rt["max_drawdown_pct"],
            "n_combos": len(tried),
            "tried": tried_sorted,   # TUTTE le combinazioni provate (per la tabella cliccabile)
        })

    if not windows:
        raise ValueError("nessuna finestra valida prodotta (storico troppo corto o zero trade)")

    if progress:
        progress(95, "calcolo verdetto…")

    n = len(rets)
    positivi = sum(1 for x in rets if x > 0)
    media = sum(rets) / n
    var = sum((x - media) ** 2 for x in rets) / n
    std = var ** 0.5
    ritorno_totale = round((eq_base - capital) / capital * 100, 2)
    total_trades = sum(w["test_trades"] for w in windows)

    # verdetto: stessa logica della leggera, ma qui il test è SU PARAMETRI OTTIMIZZATI ALTROVE.
    # Un esito robusto qui è un segnale forte (ha retto l'ottimizzazione onesta).
    from engine.walkforward import verdetto_oos
    verdict, vlabel = verdetto_oos(rets, pnl_trade, ritorno_totale, tentativi)

    # Parametri consigliati: solo una combinazione provata INTERA. La piu' ricorrente fra le
    # finestre; a parita', quella col risultato medio migliore fuori campione.
    esiti = {}
    for w in windows:
        esiti.setdefault(tuple(sorted(w["best_params"].items())), []).append(w["test_return_pct"])
    suggested = dict(max(esiti.items(), key=lambda e: (len(e[1]), sum(e[1]) / len(e[1])))[0])
    suggested_note = "combinazione provata per intero, la piu' ricorrente fra le finestre"

    log.info("WF esito %s %s: %s — %d/%d finestre positive, ritorno %.2f%%",
             strategy_name, symbol, vlabel, positivi, len(windows), ritorno_totale)

    return {
        "mode": "full",
        "symbol": symbol, "strategy": strategy_name, "interval": interval,
        "n_windows": len(windows),
        "verdict": verdict, "verdict_label": vlabel,
        "windows_positive": positivi,
        "total_trades": total_trades,
        "avg_return_pct": round(media, 2),
        "std_return_pct": round(std, 2),
        "total_return_pct": ritorno_totale,
        "final_equity": round(eq_base, 2),
        "capital": capital,
        "suggested_params": suggested,   # da usare nel "crea bot"
        "combos_per_window": len(combos),
        "suggested_note": suggested_note,
        "skipped_backtests": skipped_errors,
        "skipped_windows_no_trades": skipped_no_trades,
        "windows": windows,
        "oos_equity": oos_equity,
        "candles": len(full),
        "days_effective": round(len(full) * minutes / 1440, 1),
        "funding_note": "Funding escluso (molte simulazioni)." if market == "linear" else None,
        "elapsed_s": round(time.time() - t0, 2),
    }
