"""Backtesting engine.

Principio: PARITÀ con il runner live. Il simulatore chiama la stessa
Strategy.evaluate() bar-by-bar, con la stessa logica di SL/TP/trailing e le
stesse fee taker. Niente lookahead: a ogni barra la strategia vede solo le
candele fino a quella corrente (chiusura inclusa, come nel runner che valuta
sul tick)."""
import json
import logging
import time
import urllib.request
import urllib.parse
import urllib.error

from engine.strategies import REGISTRY
from engine.strategies.base import SLITTAMENTO
from engine.risk import SL_BUFFER_FRAC
from engine.exchange import MAINNET, TAKER_FEE, SPOT_FEE, get_instrument_rules, quantize_qty
from engine.sizing import position_qty
from engine import mtf

log = logging.getLogger("backtest")

MAX_CANDLES = 5000
from engine.strategies.base import TIMEFRAME_MINUTES
INTERVAL_MINUTES = TIMEFRAME_MINUTES

_RULES_CACHE: dict = {}


def _lot_rules(symbol: str, category: str, exchange: str = "bybit", network: str = ""):
    """Regole strumento (qty_step, min_qty) con cache di modulo: la walk-forward
    chiama run_backtest centinaia di volte sullo stesso symbol — una sola HTTP.
    None se non recuperabili (symbol di test iniettato, rete giù): in quel caso
    il backtest procede senza veto lotto, annotandolo nel risultato."""
    key = (symbol, category, exchange or "bybit", network or "")
    if key in _RULES_CACHE:
        return _RULES_CACHE[key]
    try:
        rules = get_instrument_rules(symbol, category, testnet=False,
                                     exchange=exchange or "bybit",
                                     network=(network or "").replace("demo", "mainnet"))
    except Exception:
        rules = None
    _RULES_CACHE[key] = rules
    return rules


def fetch_funding_history(symbol: str, start_ms: int, end_ms: int) -> list:
    """Funding storici Bybit [(ts_ms, rate)] in ordine cronologico, paginati."""
    out, end = [], end_ms
    for _ in range(20):  # cap di sicurezza: 20*200 eventi = anni di storico
        qs = urllib.parse.urlencode({"category": "linear", "symbol": symbol,
                                     "limit": 200, "endTime": end})
        req = urllib.request.Request(f"{MAINNET}/v5/market/funding/history?{qs}",
                                     headers={"User-Agent": "cryptobot/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode())
        rows = data.get("result", {}).get("list", [])  # recenti prima
        if not rows:
            break
        batch = [(int(x["fundingRateTimestamp"]), float(x["fundingRate"]))
                 for x in reversed(rows)]
        out = batch + out
        if batch[0][0] <= start_ms:
            break
        end = batch[0][0] - 1
    return [f for f in out if start_ms <= f[0] <= end_ms]


_KLINE_THROTTLE = 0.12   # pausa tra le pagine: evita il burst che fa scattare il rate-limit
_KLINE_RETRIES = 5       # tentativi su errore di rate-limit prima di arrendersi


def _is_rate_limit(msg: str) -> bool:
    m = (msg or "").lower()
    return ("too many" in m or "rate limit" in m or "10006" in m or "10018" in m
            or "10429" in m or "exceeded" in m)


def _fetch_kline_page(url: str) -> dict:
    """GET di una pagina di candele con retry a backoff esponenziale sui rate-limit di
    Bybit ("Too many visits"). Su scan AUTO di tanti symbol l'API throttla: invece di far
    fallire l'intero symbol, aspettiamo e riproviamo. Gli altri errori si propagano subito."""
    delay = 0.5
    for attempt in range(_KLINE_RETRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cryptobot/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (403, 429) and attempt < _KLINE_RETRIES - 1:
                log.warning("rate-limit Bybit (HTTP %s), retry tra %.1fs", e.code, delay)
                time.sleep(delay); delay = min(delay * 2, 8.0); continue
            raise
        if data.get("retCode") != 0:
            if _is_rate_limit(data.get("retMsg")) and attempt < _KLINE_RETRIES - 1:
                log.warning("rate-limit Bybit, retry tra %.1fs", delay)
                time.sleep(delay); delay = min(delay * 2, 8.0); continue
            raise RuntimeError(f"Bybit kline error: {data.get('retMsg')}")
        return data
    raise RuntimeError("Bybit kline error: rate-limit persistente, tentativi esauriti")


def fetch_history(symbol: str, interval: str, total: int, category: str = "linear") -> list:
    """Klines storiche paginate (Bybit max 1000/richiesta), mainnet, ordine cronologico.
    Con throttle tra le pagine e retry a backoff: regge gli scan AUTO multi-symbol senza
    cadere per 'Too many visits'."""
    total = min(int(total), MAX_CANDLES)
    out, end = [], None
    while len(out) < total:
        params = {"category": category, "symbol": symbol, "interval": interval,
                  "limit": min(1000, total - len(out))}
        if end:
            params["end"] = end
        qs = urllib.parse.urlencode(params)
        data = _fetch_kline_page(f"{MAINNET}/v5/market/kline?{qs}")
        rows = data["result"]["list"]  # newest first
        if not rows:
            break
        batch = [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])]
                 for x in reversed(rows)]
        out = batch + out
        end = int(rows[-1][0]) - 1
        if len(rows) < params["limit"]:
            break
        time.sleep(_KLINE_THROTTLE)   # anti-burst: rispetta il rate-limit di Bybit
    return out[-total:]


def fetch_history_bitget(symbol: str, interval: str, total: int,
                         category: str = "linear") -> list:
    """Klines storiche Bitget, paginate a ritroso, ordine cronologico."""
    from engine.exchange_bitget import bitget_klines_range
    total = min(int(total), MAX_CANDLES)
    out, end = [], None
    while len(out) < total:
        want = min(1000, total - len(out))
        batch = bitget_klines_range(symbol, interval, want, end_ms=end)
        if not batch:
            break
        out = batch + out
        end = int(batch[0][0]) - 1
        if len(batch) < want:
            break
        time.sleep(_KLINE_THROTTLE)
    return out[-total:]


def fetch_history_for(exchange: str, symbol: str, interval: str, total: int,
                      category: str = "linear", network: str = "") -> list:
    """Storico dall'exchange GIUSTO. Unico punto di scelta: il resto del backtest resta
    agnostico (stesso schema di `make_live_broker` per gli ordini)."""
    ex = (exchange or "bybit")
    if ex == "bitget":
        return fetch_history_bitget(symbol, interval, total, category)
    if ex == "okx":
        if category == "spot":
            raise ValueError("backtest OKX: lo spot non e' supportato (i bot OKX operano "
                             "in derivati; storico solo perp/X-Perp)")
        from engine.exchange_okx import okx_history
        return okx_history(symbol, interval, min(int(total), MAX_CANDLES), network,
                           throttle=_KLINE_THROTTLE)
    if ex != "bybit":
        raise ValueError(f"backtest non disponibile su {ex.upper()}: lo storico di questo "
                         f"exchange non e' implementato (disponibili: Bybit, Bitget, OKX). "
                         f"Nessun ripiego su un altro exchange: il risultato non sarebbe "
                         f"quello del tuo bot.")
    return fetch_history(symbol, interval, total, category)


def fetch_funding_for(exchange: str, symbol: str, start_ms: int, end_ms: int,
                      network: str = "") -> list:
    """Prima si prendeva sempre da Bybit."""
    if (exchange or "bybit") == "okx":
        from engine.exchange_okx import okx_funding_history
        return okx_funding_history(symbol, start_ms, end_ms, network)
    if (exchange or "bybit") == "bitget":
        from engine.exchange_bitget import bitget_funding_history
        return bitget_funding_history(symbol, start_ms, end_ms)
    return fetch_funding_history(symbol, start_ms, end_ms)


def fee_rate_for(exchange: str, market: str) -> float:
    """Commissione taker dell'exchange scelto."""
    if market == "spot":
        return SPOT_FEE
    if (exchange or "bybit") == "bitget":
        from engine.exchange_bitget import TAKER_FEE as BITGET_TAKER
        return BITGET_TAKER
    if (exchange or "bybit") == "okx":
        from engine.exchange_okx import TAKER_FEE as OKX_TAKER
        return OKX_TAKER
    return TAKER_FEE


def _f_reentry(params) -> bool:
    """`reentry_new_bar` acceso."""
    try:
        return float((params or {}).get("reentry_new_bar", 0) or 0) >= 1
    except (TypeError, ValueError):
        return False


def run_backtest(strategy_name: str, params: dict, symbol: str, days: int = 30,
                 market: str = "linear", leverage: float = 1.0, capital: float = 1000.0,
                 margin_pct: float = 9.0, klines: list | None = None,
                 include_funding: bool = True, funding: list | None = None,
                 min_margin_pct: float = 0.0, apply_lot_rules: bool = True,
                 exchange: str = "bybit", network: str = "",
                 max_position_pct: float | None = None, n_slot: int = 1,
                 slittamento: float | None = None, storico_prima: list | None = None) -> dict:
    """Simula la strategia. `max_position_pct` e `n_slot`: tetto dell'utente e slot del bot,
    per dimensionare come il motore. `slittamento`: scarto per lato fra prezzo atteso ed
    eseguito. `storico_prima`: candele precedenti alla finestra, usate solo dai filtri sul
    timeframe superiore. klines iniettabile per i test. Sizing identico al runner:
    margine = margin_pct% del capitale, notional = margine * leva."""
    if strategy_name not in REGISTRY:
        raise ValueError(f"strategia sconosciuta: {strategy_name}")
    cls = REGISTRY[strategy_name]
    _p = dict(params or {})
    _p["_fee_rate"] = fee_rate_for(exchange, market)
    # nel backtest OGNI candela della finestra è già chiusa: confirm_on_close non deve
    # tagliare nulla, o si valuterebbe la candela precedente rompendo la parità col live
    _p["_closed_candles"] = 1
    strat = cls(_p)
    interval = strat.interval
    minutes = INTERVAL_MINUTES.get(interval, 5)
    total = min(int(days * 24 * 60 / minutes), MAX_CANDLES)
    t0 = time.time()
    kl = klines if klines is not None else fetch_history_for(exchange, symbol,
                                                             interval, total, market,
                                                             network)
    warmup = strat.needs_klines
    if len(kl) <= warmup + 5:
        raise ValueError(f"storico insufficiente: {len(kl)} candele (servono > {warmup + 5})")

    funding_events, funding_note = [], None
    if market == "linear" and include_funding:
        if funding is not None:
            funding_events = sorted(funding)
        else:
            try:
                funding_events = fetch_funding_for(exchange, symbol, kl[0][0], kl[-1][0],
                                                   network)
            except Exception as e:
                funding_note = f"funding non disponibile, ignorato: {e}"
                log.warning("funding history %s: %s", symbol, e)
    f_idx = 0
    total_funding = 0.0

    fee_rate = fee_rate_for(exchange, market)
    slip = SLITTAMENTO if slittamento is None else max(0.0, float(slittamento))
    n_slot = max(1, int(n_slot or 1))
    _prima = storico_prima or []
    leverage = max(float(leverage), 1.0)

    def _storico(i, n):
        """Ultime n candele fino a i, completate con quelle precedenti alla finestra."""
        a = kl[max(0, i - n): i + 1]
        manca = n + 1 - len(a)
        return (_prima[-manca:] + a) if manca > 0 and _prima else a
    lot_rules = _lot_rules(symbol, market, exchange, network) if apply_lot_rules else None
    lot_vetoes = 0

    from engine.manager import BotRunner
    _livello_protezione = BotRunner._livello_protezione
    pos = None
    cash_pnl = 0.0          # PnL cash cumulato: entry fee sottratta all'apertura,
    fees_total = 0.0        # diff - exit fee accreditati alla chiusura. Zero doppi conteggi.
    trades = []
    eq_curve = []
    peak, max_dd = capital, 0.0
    sample_every = max(1, (len(kl) - warmup) // 200)

    _bar_ms = 0
    for _a, _b in zip(kl[warmup:-1], kl[warmup + 1:]):
        _d = int(_b[0]) - int(_a[0])
        if _d > 0:
            _bar_ms = _d if not _bar_ms else min(_bar_ms, _d)
    if _bar_ms <= 0:
        _bar_ms = 60_000
    for i in range(warmup, len(kl)):
        window = kl[i - warmup + 1: i + 1]
        bar_ts, px = kl[i][0], kl[i][4]

        # funding maturato in questa barra (solo con posizione aperta):
        # long PAGA con rate positivo, short RICEVE (e viceversa)
        while f_idx < len(funding_events) and funding_events[f_idx][0] <= bar_ts:
            f_ts, rate = funding_events[f_idx]
            f_idx += 1
            if pos:
                d = 1 if pos["side"] == "long" else -1
                pay = -rate * pos["qty"] * px * d
                cash_pnl += pay
                total_funding += pay

        sig = strat.evaluate(window, pos)

        if pos:
            # FILL INTRABAR: prima di tutto controllo se SL/TP sono stati toccati
            # DENTRO la candela (high/low), non solo al close. In un trade reale lo
            # stop scatta intrabar; ignorarlo rende il backtest troppo ottimista.
            hi_bar, lo_bar = kl[i][2], kl[i][3]
            sl, tp = pos.get("stop_loss"), pos.get("take_profit")
            exit_px, exit_reason = None, None
            if pos["side"] == "long":
                # se nella stessa candela vengono toccati sia SL che TP, assumo il
                # caso peggiore (SL prima): prudenza, non ottimismo
                if sl and lo_bar <= sl:
                    # candela aperta gia' oltre lo stop: si esce all'apertura, non al livello
                    exit_px, exit_reason = min(sl, kl[i][1]) * (1 - slip), f"SL intrabar @{sl:.4f}"
                elif tp and hi_bar >= tp:
                    exit_px, exit_reason = tp, f"TP intrabar @{tp:.4f}"
            else:
                if sl and hi_bar >= sl:
                    exit_px, exit_reason = max(sl, kl[i][1]) * (1 + slip), f"SL intrabar @{sl:.4f}"
                elif tp and lo_bar <= tp:
                    exit_px, exit_reason = tp, f"TP intrabar @{tp:.4f}"
            if exit_px is not None:
                direction = 1 if pos["side"] == "long" else -1
                exit_fee = exit_px * pos["qty"] * fee_rate
                fees_total += exit_fee
                cash_pnl += (exit_px - pos["entry_price"]) * pos["qty"] * direction - exit_fee
                trade_pnl = ((exit_px - pos["entry_price"]) * pos["qty"] * direction
                             - exit_fee - pos["entry_fee"])
                trades.append({"open_ts": pos["opened_ts"], "close_ts": bar_ts,
                               "side": pos["side"], "qty": round(pos["qty"], 6),
                               "entry": pos["entry_price"], "exit": exit_px,
                               "pnl": round(trade_pnl, 4), "reason": exit_reason})
                pos = None

        if pos:
            if sig.action == "close":
                direction = 1 if pos["side"] == "long" else -1
                px_mercato, px = px, px * (1 - slip * direction)
                exit_fee = px * pos["qty"] * fee_rate
                fees_total += exit_fee
                cash_pnl += (px - pos["entry_price"]) * pos["qty"] * direction - exit_fee
                trade_pnl = ((px - pos["entry_price"]) * pos["qty"] * direction
                             - exit_fee - pos["entry_fee"])
                trades.append({"open_ts": pos["opened_ts"], "close_ts": bar_ts,
                               "side": pos["side"], "qty": round(pos["qty"], 6),
                               "entry": pos["entry_price"], "exit": px,
                               "pnl": round(trade_pnl, 4), "reason": sig.reason})
                pos, px = None, px_mercato
            elif sig.stop_loss:
                pos["stop_loss"] = sig.stop_loss
            if pos:
                direction = 1 if pos["side"] == "long" else -1
                _fav = kl[i][2] if direction == 1 else kl[i][3]
                pos["mfe_pct"] = max(pos.get("mfe_pct") or 0.0,
                                     (_fav - pos["entry_price"]) / pos["entry_price"]
                                     * 100.0 * direction)
                _liv = _livello_protezione(strat.p, pos, px)
                if _liv is not None:
                    if (px <= _liv) if direction == 1 else (px >= _liv):
                        px_mercato, px = px, px * (1 - slip * direction)
                        exit_fee = px * pos["qty"] * fee_rate
                        fees_total += exit_fee
                        cash_pnl += (px - pos["entry_price"]) * pos["qty"] * direction - exit_fee
                        trades.append({"open_ts": pos["opened_ts"], "close_ts": bar_ts,
                                       "side": pos["side"], "qty": round(pos["qty"], 6),
                                       "entry": pos["entry_price"], "exit": px,
                                       "pnl": round((px - pos["entry_price"]) * pos["qty"]
                                                    * direction - exit_fee
                                                    - pos["entry_fee"], 4),
                                       "reason": "protezione profitto"})
                        pos, px = None, px_mercato
                    else:
                        _sl0 = pos.get("stop_loss")
                        if (not _sl0 or (_liv > _sl0 if direction == 1 else _liv < _sl0)):
                            pos["stop_loss"] = _liv
        elif sig.action in ("open_long", "open_short"):
            if _f_reentry(strat.p) and trades:
                _uscita = trades[-1].get("close_ts") or 0
                if _uscita and bar_ts < _uscita + 2 * _bar_ms:
                    continue      # stessa regola del live: manca la candela nuova
            if strat.p.get("htf_filter"):
                factor = mtf.HTF_FACTOR.get(interval, 15)
                hist = _storico(i, factor * 120)
                if mtf.confirm_backtest(hist, interval, sig.action):
                    continue  # veto MTF: stessa regola del live
            if strat.p.get("htf_bias"):
                factor = mtf.HTF_FACTOR.get(interval, 15)
                hist = _storico(i, factor * 120)
                if mtf.bias_backtest(hist, interval, sig.action):
                    continue
            if strat.p.get("htf_adx_filter"):
                factor = mtf.HTF_FACTOR.get(interval, 15)
                hist = _storico(i, factor * 120)
                if mtf.adx_htf_backtest(hist, interval, strat.p.get("htf_adx_min") or 25,
                                        sig.action if strat.p.get("htf_adx_dir") else None):
                    continue
            _conv_on = bool(strat.p.get("conviction_sizing", 0))
            _conv_mult = float(strat.p.get("conviction_mult", 1.5)) if _conv_on else 1.0
            _verso = 1 if sig.action == "open_long" else -1
            # ancora dei livelli e ingresso come nel motore: prezzo di mercato piu' slittamento
            _rif = sig.ref_price or px
            px_in = px * (1 + slip * _verso)
            for _campo in ("stop_loss", "take_profit"):
                if getattr(sig, _campo):
                    setattr(sig, _campo, getattr(sig, _campo) + px_in - _rif)
            _cap_eff = max(0.0, min(capital, capital + cash_pnl))
            if _cap_eff < capital * 0.2:
                continue              # stesso limite del motore: capitale esaurito
            if leverage > 1 and market == "linear" and sig.stop_loss and \
                    abs(px_in - sig.stop_loss) > px_in / leverage * SL_BUFFER_FRAC:
                continue              # il motore rifiuta uno stop oltre il buffer di liquidazione
            qty = position_qty(_cap_eff / n_slot, _cap_eff, leverage, px_in, sig.stop_loss,
                               max_position_pct or (margin_pct / 0.9 if margin_pct else 10.0),
                               float(strat.p.get("risk_pct", 1.0)),
                               score=(sig.score if _conv_on else None),
                               conviction_mult=_conv_mult,
                               fee_rate=fee_rate,
                               min_margin_pct=min_margin_pct)   # single-stream: slot = totale
            if qty <= 0:
                continue
            if lot_rules:
                qty = quantize_qty(qty, lot_rules)
                if qty <= 0:
                    lot_vetoes += 1
                    continue
            entry_fee = px_in * qty * fee_rate
            fees_total += entry_fee
            cash_pnl -= entry_fee
            pos = {"side": "long" if sig.action == "open_long" else "short",
                   "qty": qty, "entry_price": px_in, "stop_loss": sig.stop_loss,
                   "take_profit": sig.take_profit, "opened_ts": bar_ts,
                   "opened_at": int(bar_ts // 1000) + minutes * 60,
                   "entry_fee": entry_fee}

        upnl = 0.0
        if pos:
            d = 1 if pos["side"] == "long" else -1
            upnl = (px - pos["entry_price"]) * pos["qty"] * d
        equity = capital + cash_pnl + upnl
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100)
        if (i - warmup) % sample_every == 0:
            eq_curve.append({"ts": bar_ts, "equity": round(equity, 2)})

    # posizione residua: chiusura forzata all'ultimo close
    if pos:
        px = kl[-1][4]
        d = 1 if pos["side"] == "long" else -1
        exit_fee = px * pos["qty"] * fee_rate
        fees_total += exit_fee
        cash_pnl += (px - pos["entry_price"]) * pos["qty"] * d - exit_fee
        trades.append({"open_ts": pos["opened_ts"], "close_ts": kl[-1][0],
                       "side": pos["side"], "qty": round(pos["qty"], 6),
                       "entry": pos["entry_price"], "exit": px,
                       "pnl": round((px - pos["entry_price"]) * pos["qty"] * d
                                    - exit_fee - pos["entry_fee"], 4),
                       "reason": "fine backtest (chiusura forzata)"})

    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in losses))
    final_equity = capital + cash_pnl

    return {
        "symbol": symbol, "strategy": strategy_name, "interval": interval,
        "candles": len(kl), "days_effective": round(len(kl) * minutes / 1440, 1),
        "capital": capital, "leverage": leverage,
        "final_equity": round(final_equity, 2),
        "total_pnl": round(final_equity - capital, 2),
        "return_pct": round((final_equity - capital) / capital * 100, 2),
        "n_trades": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "max_drawdown_pct": round(max_dd, 2),
        "total_fees": round(fees_total, 4),
        "lot_vetoes": lot_vetoes,
        "lot_rules_note": None if (lot_rules or not apply_lot_rules) else
            "regole lotto non disponibili per questo symbol: veto LOTTO non simulato",
        "total_funding": round(total_funding, 4) if market == "linear" else None,
        "funding_events": len(funding_events) if market == "linear" else None,
        "funding_note": funding_note,
        "non_simulati": ["cooldown dopo uno stop", "pause del Magister", "cancello di mercato",
                         "bussola e filtri sull'Indice Altcoin", "contesto BTC (btc_align, "
                         "short_alt)", "calendario eventi", "Jev", "sospensione per shock",
                         "scelta fra piu' monete e slot (una moneta alla volta)",
                         "limiti su posizioni e perdite del conto"],
        "slittamento_pct": round(slip * 100, 3),
        "equity_curve": eq_curve,
        "trades": trades[-100:],
        "elapsed_s": round(time.time() - t0, 2),
    }
