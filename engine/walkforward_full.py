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
        "atr_tp": [1.0, 1.5, 2.0],
        "atr_sl": [0.8, 1.0, 1.5],
        "adx_min": [15, 20, 25],
        "exit_min_hold_bars": [0, 3, 5],   # 0 = off: A/B dell'hold minimo
        "min_tp_fee_mult": [1.5, 2.0, 3.0],
    },  # 243 combinazioni/finestra
    "trend": {
        "donchian": [15, 20, 30],
        "atr_trail": [2.0, 2.5, 3.0],
        "adx_min": [20, 25, 30],
        "require_squeeze": [0, 1],          # 0 = off: A/B dello squeeze breakout
        "min_vol_ratio": [1.0, 1.2, 1.4],
    },  # 162 combinazioni/finestra
    "meanrev": {
        "rsi_low": [22, 25, 28],
        "rsi_high": [72, 75, 78],
        "atr_sl": [1.0, 1.5, 2.0],
        "min_tp_fee_mult": [1.5, 2.0, 3.0],
        "adx_max": [20, 25, 30],            # gate di regime: range vs trend
    },  # 243 combinazioni/finestra
    "dca": {
        "drop_pct": [1.5, 2.0, 3.0],
        "tp_pct": [1.0, 1.5, 2.0],
        "sl_pct": [8.0, 12.0, 18.0],
    },  # 27 combinazioni/finestra
    "rotation": {
        "lookback_days": [4, 7, 8],
        "entry_mom_pct": [6.0, 10.0, 15.0],
        "exit_mom_pct": [1.0, 3.0, 5.0],
        "sl_pct": [12.0, 15.0],
    },  # 54 combinazioni/finestra (le incoerenti entry<=exit le scarta il validatore a valle)
    "swing": {
        "trend_ema": [40, 50, 80],
        "pull_lookback": [4, 5, 6],
        "rr_target": [2.0, 2.5, 3.0],
        "max_sl_atr": [2.5, 3.0],
    },  # 54 combinazioni/finestra (pull_ema resta 20 < min(trend_ema): sempre coerente)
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
                         exchange: str = "bybit", network: str = "") -> dict:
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
    log.info("WF avvio %s %s: %dgg, %d combo/finestra, %d finestre",
             strategy_name, symbol, days, len(combos), n_windows)

    def bt(params_override, sl):
        p = dict(base_params or {})
        p.update(params_override)
        return run_backtest(strategy_name, p, symbol, market=market, leverage=leverage,
                            capital=capital, klines=sl, include_funding=False,
                            min_margin_pct=min_margin_pct, exchange=exchange,
                            network=network)

    windows = []
    oos_equity = []
    eq_base = capital
    rets = []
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
                r = bt(combo, train)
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
            rt = bt(best["params"], test)
        except Exception:
            continue
        ret = rt["return_pct"]
        rets.append(ret)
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
    if total_trades < n:
        verdict, vlabel = "scarso", "Campione insufficiente"
    elif ritorno_totale <= 0:
        verdict, vlabel = "non_regge", "Non robusto fuori campione"
    elif positivi >= (n + 1) // 2 + (1 if n > 3 else 0) and media > std * 0.3:
        verdict, vlabel = "regge", "Robusto fuori campione"
    else:
        verdict, vlabel = "fragile", "Instabile fuori campione"

    # i "parametri consigliati" = quelli più ricorrenti tra le finestre vincenti
    from collections import Counter
    param_votes = {}
    for w in windows:
        for k, v in w["best_params"].items():
            param_votes.setdefault(k, Counter())[v] += 1
    suggested = {k: c.most_common(1)[0][0] for k, c in param_votes.items()}
    suggested_note = "voto per-parametro tra le finestre vincenti (rivalidata: coerente)"
    _err = _vpc(strategy_name, {**(base_params or {}), **suggested})
    if _err:
        best_w = max(windows, key=lambda w: w["test_return_pct"])
        suggested = dict(best_w["best_params"])
        suggested_note = ("il voto per-parametro componeva una combo incoerente; "
                          "uso i parametri della finestra migliore out-of-sample")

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
