"""Accesso Bybit v5: market data pubblico (REST), broker paper e live.

Il PaperBroker simula fill a prezzo mark con fee taker; il LiveBroker usa pybit.
Tutto passa dal RiskEngine prima di toccare un ordine.
"""
import json
import time
import threading
import logging
import urllib.request
import urllib.parse
import logging
xlog = logging.getLogger("exchange")

log = logging.getLogger("exchange")

MAINNET = "https://api.bybit.com"
TESTNET = "https://api-testnet.bybit.com"

TAKER_FEE = 0.00055  # fee taker perp Bybit standard; spot 0.001
SPOT_FEE = 0.001

_kline_cache = {}
_kline_lock = threading.Lock()
_instr_cache = {}
_INSTR_TTL = 3600
_KLINE_TTL = 5  # secondi
_CACHE_MAX = 500


def _http_get(url: str, timeout=10) -> dict:
    from engine import health
    import time as _t
    req = urllib.request.Request(url, headers={"User-Agent": "cryptobot/1.0"})
    _t0 = _t.time()
    try:
        _parsed = urllib.parse.urlparse(url)
        _qs = urllib.parse.parse_qs(_parsed.query)
        _sym = (_qs.get("symbol") or ["-"])[0]
        _path = _parsed.path
    except Exception:
        _sym, _path = "-", url[:60]
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode())
        health.record("bybit_rest", True)
        try:
            _ms = int((_t.time() - _t0) * 1000)
            _rc = str(out.get("retCode"))
            _fn = xlog.info if _rc == "0" else xlog.warning
            _fn("BYBIT  PUB  GET %s sym=%s -> retCode=%s %dms%s", _path, _sym, _rc, _ms,
                "" if _rc == "0" else f" msg={str(out.get('retMsg'))[:80]}")
            if xlog.isEnabledFor(logging.DEBUG):
                xlog.debug("BYBIT  PUB  GET %s", url)
        except Exception:
            pass
        return out
    except Exception as e:
        health.record("bybit_rest", False, str(e)[:150])
        try:
            xlog.warning("BYBIT  PUB  GET %s sym=%s -> ECCEZIONE %s: %s", _path, _sym,
                         type(e).__name__, str(e)[:100])
        except Exception:
            pass
        raise


def _is_rate_limit(msg: str) -> bool:
    m = (msg or "").lower()
    return ("too many" in m or "rate limit" in m or "10006" in m
            or "10018" in m or "10429" in m or "exceeded" in m)


def get_klines(symbol: str, interval: str = "1", limit: int = 200,
               category: str = "linear", testnet: bool = True, exchange: str = "bybit",
               demo: bool = False, network: str = "") -> list:
    """Ritorna candele [ts, open, high, low, close, volume] in ordine cronologico.
    Cache 5s per non martellare l'API con N bot sullo stesso symbol.
    NB: il LIMIT fa parte della chiave. Senza, una richiesta corta (es. last_price
    che chiede 2 candele) avvelenava la cache e una strategia sullo stesso
    (symbol, interval) riceveva 2 candele invece di 200 -> indicatori spazzatura."""
    if exchange == "bitget":
        from engine.exchange_bitget import bitget_klines
        return bitget_klines(symbol, interval, limit, demo=demo)
    if exchange == "okx":
        from engine.exchange_okx import okx_klines
        return okx_klines(symbol, interval, limit, demo=demo, network=network)
    key = (symbol, interval, category, testnet, int(limit or 200))
    nowt = time.time()
    with _kline_lock:
        hit = _kline_cache.get(key)
        if hit and nowt - hit[0] < _KLINE_TTL:
            return hit[1]
    base = TESTNET if testnet else MAINNET
    qs = urllib.parse.urlencode({"category": category, "symbol": symbol,
                                 "interval": interval, "limit": limit})
    url = f"{base}/v5/market/kline?{qs}"
    # Retry a backoff sul rate-limit ("Too many visits"): la lettura klines è idempotente,
    # quindi ritentarla è sicuro (a differenza degli ordini). Evita che un picco di
    # richieste faccia fallire un tick del bot in live.
    data, delay = None, 0.4
    for attempt in range(4):
        data = _http_get(url)
        if data.get("retCode") == 0:
            break
        if _is_rate_limit(data.get("retMsg")) and attempt < 3:
            log.warning("rate-limit Bybit (klines live %s), retry tra %.1fs", symbol, delay)
            time.sleep(delay); delay = min(delay * 2, 3.2); continue
        raise RuntimeError(f"Bybit kline error: {data.get('retMsg')}")
    rows = data["result"]["list"]
    if not rows:
        net = "testnet" if testnet else "mainnet"
        raise RuntimeError(f"nessuna candela per {symbol} su {category}/{net}: "
                           f"symbol inesistente su questa rete/mercato? "
                           f"(verifica il nome o BYBIT_TESTNET nel .env)")
    out = []
    for r in reversed(rows):
        try:
            out.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                        float(r[4]), float(r[5])])
        except (TypeError, ValueError, IndexError):
            continue
    with _kline_lock:
        if len(_kline_cache) > _CACHE_MAX:
            for k in [k for k, v in _kline_cache.items() if nowt - v[0] >= _KLINE_TTL]:
                _kline_cache.pop(k, None)
            if len(_kline_cache) > _CACHE_MAX:
                for k in sorted(_kline_cache, key=lambda kk: _kline_cache[kk][0])[:len(_kline_cache) - _CACHE_MAX + 100]:
                    _kline_cache.pop(k, None)
        _kline_cache[key] = (nowt, out)
    return out


def last_price(symbol: str, category: str, testnet: bool, exchange: str = "bybit",
               demo: bool = False, network: str = "") -> float:
    if exchange == "bitget":
        from engine.exchange_bitget import bitget_last_price
        return bitget_last_price(symbol, demo=demo)
    if exchange == "okx":
        from engine.exchange_okx import OKXBroker
        _net = network or ("demo" if demo else "mainnet")
        return OKXBroker("", "", category, _net).last_price(symbol) or 0.0
    kl = get_klines(symbol, "1", 2, category, testnet, exchange)
    return kl[-1][4]


_ticker_cache: dict = {}
_TICKER_TTL = 1.5   # il PnL live polla a 2s: la cache dedupa più bot/pannelli sullo stesso symbol


def _f(x) -> float:
    """float tollerante:"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v in (float("inf"), float("-inf")):   # nan o infinito
        return 0.0
    return v


def ticker_prices(symbol: str, category: str, testnet: bool, exchange: str = "bybit",
                  demo: bool = False, network: str = "") -> dict | None:
    """lastPrice (ultimo scambio reale — è il prezzo
    che fa scattare il TP nativo) e markPrice (indice — fa scattare lo SL nativo e fa
    da base all'uPnL secondo la convenzione Bybit)."""
    if exchange == "bitget":
        from engine.exchange_bitget import bitget_ticker
        return bitget_ticker(symbol, demo=demo)
    if exchange == "okx":
        from engine.exchange_okx import okx_ticker, okx_mark_price
        _t = okx_ticker(symbol, network=network, demo=demo)
        if not _t:
            return None
        try:
            _mk = okx_mark_price(symbol, network=network, demo=demo)
        except Exception:
            _mk = 0.0
        _last = _f(_t.get("last"))
        _mark = _f(_mk)
        return {"last": _last if _last > 0 else None,
                "mark": _mark if _mark > 0 else None}
    key = (symbol, category, testnet)
    nowt = time.time()
    hit = _ticker_cache.get(key)
    if hit and nowt - hit[0] < _TICKER_TTL:
        return hit[1]
    try:
        base = TESTNET if testnet else MAINNET
        qs = urllib.parse.urlencode({"category": category, "symbol": symbol})
        data = _http_get(f"{base}/v5/market/tickers?{qs}")
        row = ((data.get("result") or {}).get("list") or [None])[0]
        if not row:
            return None
        last = float(row.get("lastPrice") or 0) or None
        mark = float(row.get("markPrice") or 0) or None
        if last is None and mark is None:
            return None
        out = {"last": last, "mark": mark}
        _ticker_cache[key] = (nowt, out)
        return out
    except Exception:
        return None


_ob_cache: dict = {}
_OB_TTL = 5   # l'order book cambia in fretta: cache cortissima, solo anti-burst


def get_orderbook_imbalance(symbol: str, category: str = "linear",
                            testnet: bool = True, depth: int = 25,
                            top_n: int = 10, exchange: str = "bybit",
                            demo: bool = False, network: str = "") -> dict | None:
    """Snapshot dell'order book → squilibrio bid/ask. Best-effort: None se non disponibile.

    Ritorna {imbalance, bid_vol, ask_vol, spread_pct} dove imbalance ∈ [-1, +1]:
      +1 = tutta la liquidità in acquisto (pressione rialzista)
      -1 = tutta in vendita (pressione ribassista)
       0 = bilanciato

    DIFESA ANTI-SPOOFING: invece di guardare i singoli livelli (manipolabili con muri
    finti che spariscono), aggreghiamo i primi `top_n` livelli per lato. Un singolo
    ordine-civetta enorme pesa meno se diluito sull'aggregato, e usiamo questo dato SOLO
    come veto difensivo su squilibri estremi, mai come segnale d'ingresso."""
    key = (symbol, category, testnet, exchange, bool(demo), (network or ""))
    nowt = time.time()
    hit = _ob_cache.get(key)
    if hit and nowt - hit[0] < _OB_TTL:
        return hit[1]
    try:
        if exchange == "bitget":
            from engine.exchange_bitget import bitget_orderbook
            ob = bitget_orderbook(symbol, depth, demo=demo)
            if not ob:
                return None
            bids, asks = ob[0][:top_n], ob[1][:top_n]
        elif exchange == "okx":
            from engine.exchange_okx import okx_orderbook
            ob = okx_orderbook(symbol, depth, network=network)
            if not ob:
                return None
            bids, asks = ob[0][:top_n], ob[1][:top_n]
        else:
            base = TESTNET if testnet else MAINNET
            qs = urllib.parse.urlencode({"category": category, "symbol": symbol, "limit": depth})
            data = _http_get(f"{base}/v5/market/orderbook?{qs}")
            if data.get("retCode") != 0:
                return None
            res = data["result"]
            bids = res.get("b", [])[:top_n]   # [[price, size], ...]
            asks = res.get("a", [])[:top_n]
        if not bids or not asks:
            return None
        bid_vol = sum(float(p) * float(s) for p, s in bids)   # valore in quote (USDT)
        ask_vol = sum(float(p) * float(s) for p, s in asks)
        tot = bid_vol + ask_vol
        if tot <= 0:
            return None
        imbalance = (bid_vol - ask_vol) / tot
        best_bid = float(bids[0][0]); best_ask = float(asks[0][0])
        spread_pct = (best_ask - best_bid) / best_bid * 100 if best_bid else 0
        out = {"imbalance": round(imbalance, 3),
               "bid_vol": round(bid_vol, 2), "ask_vol": round(ask_vol, 2),
               "spread_pct": round(spread_pct, 4)}
        if len(_ob_cache) > _CACHE_MAX:
            for k in [k for k, v in _ob_cache.items() if nowt - v[0] >= _OB_TTL]:
                _ob_cache.pop(k, None)
            if len(_ob_cache) > _CACHE_MAX:
                for k in sorted(_ob_cache, key=lambda kk: _ob_cache[kk][0])[:len(_ob_cache) - _CACHE_MAX + 100]:
                    _ob_cache.pop(k, None)
        _ob_cache[key] = (nowt, out)
        return out
    except Exception as e:
        log.warning("orderbook %s non disponibile: %s", symbol, e)
        return None


def get_instrument_rules(symbol: str, category: str, testnet: bool = False,
                         exchange: str = "bybit", demo: bool = False,
                         network: str = "") -> dict | None:
    """Regole di lotto del symbol (qtyStep, min/maxOrderQty). Cache 1h. None se non disponibili."""
    if exchange == "bitget":
        from engine.exchange_bitget import bitget_instrument_rules
        return bitget_instrument_rules(symbol, demo=demo)
    if exchange == "okx":
        from engine.exchange_okx import (okx_instrument_rules, xperp_map, xnorm,
                                         is_xperp_network, base_for)
        try:
            if is_xperp_network(network):
                e = xperp_map(base_for(network), demo).get(xnorm(symbol))
                r = dict(e) if e else None
            else:
                r = okx_instrument_rules(symbol, base=base_for(network))
            if not r:
                return None
            cv = float(r.get("contract_val") or 1.0) or 1.0
            return {"tick_size": r.get("tick_size"),
                    "qty_step": (float(r.get("qty_step") or 0) * cv) or None,
                    "min_qty": (float(r.get("min_qty") or 0) * cv) or None,
                    # max non esposto dalle nostre mappe: inf e' neutro in quantize_qty
                    "max_qty": float(r.get("max_qty") or "inf")}
        except Exception:
            return None
    import time as _t
    key = (symbol, category, testnet, exchange, bool(demo), (network or ""))
    hit = _instr_cache.get(key)
    if hit and _t.time() - hit[0] < _INSTR_TTL:
        return hit[1]
    try:
        base = TESTNET if testnet else MAINNET
        qs = urllib.parse.urlencode({"category": category, "symbol": symbol})
        data = _http_get(f"{base}/v5/market/instruments-info?{qs}")
        lst = data.get("result", {}).get("list", [])
        if not lst:
            return None
        lot = lst[0].get("lotSizeFilter", {})
        pf = lst[0].get("priceFilter", {})
        rules = {"qty_step": float(lot.get("qtyStep") or lot.get("basePrecision") or 0.000001),
                 "min_qty": float(lot.get("minOrderQty") or 0),
                 "max_qty": float(lot.get("maxOrderQty") or 1e12),
                 "tick_size": float(pf.get("tickSize") or 0)}
        _instr_cache[key] = (_t.time(), rules)
        return rules
    except Exception as e:
        log.warning("instruments-info %s non disponibile: %s", symbol, e)
        return None


def fmt_qty(qty: float) -> str:
    """Qty come stringa DECIMALE per l'API. str(0.00005) = '5e-05' (notazione
    scientifica) e Bybit la rifiuta: si formatta sempre in decimale fisso,
    senza zeri di coda."""
    s = f"{qty:.10f}".rstrip("0").rstrip(".")
    return s or "0"


def quantize_qty(qty: float, rules: dict | None) -> float:
    """Arrotonda la qty allo step del symbol (per difetto)."""
    if not rules:
        return round(qty, 6)
    step = rules.get("qty_step") or 0.000001
    q = int(qty / step + 1e-9) * step
    # uccide la polvere float: arrotonda ai decimali dello step
    dec = max(0, -1 * __import__("math").floor(__import__("math").log10(step) + 1e-9))           if step < 1 else 0
    q = round(q, dec)
    if q < (rules.get("min_qty") or 0):
        return 0.0
    return min(q, rules.get("max_qty") or float("inf"))


def quantize_price(price: float, rules: dict | None) -> float:
    """Allinea un PREZZO al tickSize del symbol (arrotondamento al tick più vicino).
    Serve per SL/TP nativi: Bybit rifiuta prezzi che non rispettano il tick.
    Senza regole o tick, prezzo invariato."""
    if not price or not rules or not rules.get("tick_size"):
        return price
    t = rules["tick_size"]
    p = round(price / t) * t
    dec = max(0, -1 * __import__("math").floor(__import__("math").log10(t) + 1e-9)) \
        if t < 1 else 0
    return round(p, dec)


def quantize_stop(price: float, rules: dict | None, side: str, is_tp: bool = False) -> float:
    """    `quantize_price` arrotonda al tick piu' VICINO — giusto per un prezzo d'ordine, ma per
    uno stop su un tick grosso (0.5, 1.0 su certi token) puo' spostarlo VERSO l'entry: uno
    SL a 99.4 con tick 0.5 diventa 99.5, cioe' piu' stretto di quello deciso dalla
    strategia. La scelta conservativa e' la stessa per SL e TP e dipende solo dal LATO:
      - posizione LONG  -> arrotonda in GIU'  (SL piu' lontano; TP raggiunto un filo prima)
      - posizione SHORT -> arrotonda in SU'
    Mai nella direzione che riduce la protezione (SL) o allontana l'incasso (TP)."""
    if not price or not rules or not rules.get("tick_size"):
        return price
    import math
    t = rules["tick_size"]
    long_side = str(side).lower() in ("long", "buy", "open_long")
    chosen = (math.floor(price / t) * t) if long_side else (math.ceil(price / t) * t)
    dec = max(0, -1 * math.floor(math.log10(t) + 1e-9)) if t < 1 else 0
    return round(chosen, dec)


class PaperBroker:
    """Broker simulato: fill immediato al prezzo corrente, fee applicate.
    Lo stato posizione vive nella tabella positions; qui solo esecuzione."""

    def __init__(self, category: str, testnet: bool):
        self.category = category
        self.testnet = testnet
        self.fee = SPOT_FEE if category == "spot" else TAKER_FEE

    def market_order(self, symbol: str, side: str, qty: float,
                     reduce_only: bool = False) -> dict:
        px = last_price(symbol, self.category, self.testnet)
        fee = px * qty * self.fee
        return {"price": px, "qty": qty, "fee": fee, "order_id": None, "paper": True}

    def get_closed_pnl(self, symbol: str, limit: int = 20) -> list:
        return []   # paper: nessun record d'uscita dell'exchange


class _LoggedPybit:
    """    Trasparente: espone gli stessi metodi, logga nome, symbol, retCode e durata; WARNING
    sui retCode non-zero e sulle eccezioni, cosi' un rifiuto sistematico salta fuori con
    un grep invece di restare muto dietro l'except di chi chiama."""
    def __init__(self, session, network):
        self._s = session
        self._net = network

    def __getattr__(self, name):
        attr = getattr(self._s, name)
        if not callable(attr):
            return attr

        def wrapped(*a, **k):
            import time as _t
            _t0 = _t.time()
            try:
                out = attr(*a, **k)
            except Exception as e:
                xlog.warning("BYBIT  AUTH %s sym=%s net=%s -> ECCEZIONE %s: %s",
                             name, k.get("symbol", "-"), self._net,
                             type(e).__name__, str(e)[:100])
                raise
            try:
                _ms = int((_t.time() - _t0) * 1000)
                _rc = str((out or {}).get("retCode")) if isinstance(out, dict) else "?"
                _fn = xlog.info if _rc in ("0", "?") else xlog.warning
                _fn("BYBIT  AUTH %s sym=%s net=%s -> retCode=%s %dms%s",
                    name, k.get("symbol", "-"), self._net, _rc, _ms,
                    "" if _rc in ("0", "?") else
                    f" msg={str((out or {}).get('retMsg'))[:80]}")
                if xlog.isEnabledFor(logging.DEBUG):
                    xlog.debug("BYBIT  AUTH %s kwargs=%s", name, k)
            except Exception:
                pass
            return out
        return wrapped


class LiveBroker:
    """Broker reale via pybit. Margine sempre isolated per i perp.
    network: 'testnet' (testnet.bybit.com), 'mainnet', 'demo' (Demo Trading
    del sito principale, endpoint api-demo: soldi finti, prezzi mainnet reali)."""

    def __init__(self, api_key: str, api_secret: str, category: str,
                 network: str = "testnet"):
        from pybit.unified_trading import HTTP
        if network == "demo":
            self.session = HTTP(demo=True, api_key=api_key, api_secret=api_secret)
        elif network == "testnet":
            self.session = HTTP(testnet=True, api_key=api_key, api_secret=api_secret)
        else:
            self.session = HTTP(api_key=api_key, api_secret=api_secret)
        self.session = _LoggedPybit(self.session, network)
        self.network = network
        self.category = category
        self.fee = SPOT_FEE if category == "spot" else TAKER_FEE

    def set_leverage(self, symbol: str, leverage: float, hold_side: str = None) -> bool:
        """Imposta la leva (buy+sell)."""
        if self.category != "linear":
            return True
        self._lev_error = None
        try:
            self.session.set_leverage(category="linear", symbol=symbol,
                                      buyLeverage=str(leverage), sellLeverage=str(leverage))
            return True
        except Exception as e:
            # 110043 = leverage not modified: benigno (leva gia' a target)
            if "110043" in str(e):
                return True
            self._lev_error = str(e)[:120]
            log.warning("Bybit set-leverage %s RIFIUTATA: %s", symbol, str(e)[:160])
            return False

    def market_order(self, symbol: str, side: str, qty: float,
                     reduce_only: bool = False) -> dict:
        """Market order con FILL REALE: prezzo/qty/fee letti dall'ordine eseguito,
        non stimati dall'ultima candela (che poteva essere vecchia fino a 5s e
        nascondeva lo slippage, falsando entry/SL/TP/PnL sui microcap).

        - reduce_only (linear): una chiusura può SOLO ridurre la posizione. Senza,
          se la size locale supera quella reale, l'ordine FLIPPA in posizione opposta.
        - spot market BUY: Bybit v5 legge la qty in QUOTE coin di default
          (marketUnit=quoteCoin) -> senza override la size era completamente sbagliata.
        - qty formattata decimale: str(5e-05) in notazione scientifica viene rifiutata.
        """
        kwargs = dict(category=self.category, symbol=symbol, side=side.capitalize(),
                      orderType="Market", qty=fmt_qty(qty))
        if reduce_only and self.category == "linear":
            kwargs["reduceOnly"] = True
        if self.category == "spot" and side.lower() == "buy":
            kwargs["marketUnit"] = "baseCoin"
        r = self.session.place_order(**kwargs)
        if r.get("retCode") != 0:
            raise RuntimeError(f"Ordine rifiutato: {r.get('retMsg')}")
        oid = r["result"]["orderId"]
        det = self._fill_details(oid)
        if det:
            avg, exec_qty, raw_fee = det
            if self.category == "linear" or side.lower() == "sell":
                fee = abs(raw_fee)               # cumExecFee già in USDT (quote)
            else:
                # spot BUY: la fee è trattenuta nella COIN ricevuta -> stima in USDT
                fee = avg * exec_qty * self.fee
            return {"price": avg, "qty": exec_qty, "fee": fee, "order_id": oid,
                    "paper": False, "estimated": False}
        # fallback (propagazione lenta / API momentaneamente giù): stima come prima,
        # ma marcata come tale nel fill e loggata. Meglio una stima che un tick rotto.
        px = last_price(symbol, self.category, self.network == "testnet")
        log.warning("fill reale non disponibile per %s ordine %s: uso stima last_price",
                    symbol, oid)
        return {"price": px, "qty": qty, "fee": px * qty * self.fee,
                "order_id": oid, "paper": False, "estimated": True}

    def _fill_details(self, order_id: str) -> tuple | None:
        """(avgPrice, cumExecQty, cumExecFee) REALI dell'ordine. I market order si
        riempiono subito ma la propagazione può richiedere qualche decimo: poll breve
        con backoff, prima sull'endpoint realtime poi sullo storico. None se non
        disponibile entro ~3s (il chiamante degrada a stima)."""
        for attempt in range(5):
            for fn in (self.session.get_open_orders, self.session.get_order_history):
                try:
                    r = fn(category=self.category, orderId=order_id)
                    lst = r.get("result", {}).get("list", [])
                except Exception as e:
                    log.warning("lettura fill %s: %s", order_id, str(e)[:120])
                    lst = []
                if lst:
                    o = lst[0]
                    avg = float(o.get("avgPrice") or 0)
                    cq = float(o.get("cumExecQty") or 0)
                    if (o.get("orderStatus") in ("Filled", "PartiallyFilledCanceled")
                            and avg > 0 and cq > 0):
                        return avg, cq, float(o.get("cumExecFee") or 0)
            time.sleep(0.2 * (attempt + 1))
        return None

    def set_trading_stop(self, symbol: str, stop_loss: float | None = None,
                         take_profit: float | None = None):
        """SL/TP NATIVI sull'exchange (solo linear, posizione one-way). È la rete di
        sicurezza sotto la logica software: se l'app muore, la rete cade o il prezzo
        gappa tra un tick e l'altro, lo stop scatta comunque LATO BYBIT.
        Prezzi allineati al tickSize (altrimenti Bybit rifiuta). tpslMode=Full: lo
        stop chiude l'intera posizione, coerente con la gestione software.
        Errore 34040 (not modified) = valore già impostato: ignorato.
        Nota: quando la posizione si chiude (software o nativa), Bybit cancella da sé
        il TP/SL agganciato — nessuna pulizia necessaria."""
        if self.category != "linear":
            return
        rules = get_instrument_rules(symbol, "linear", self.network == "testnet")
        kwargs = dict(category="linear", symbol=symbol, positionIdx=0, tpslMode="Full")
        if stop_loss and take_profit:
            _side = "long" if stop_loss < take_profit else "short"
        elif stop_loss:
            try:
                _ref = self.last_price(symbol)
            except Exception:
                _ref = None
            _side = "long" if (_ref and stop_loss < _ref) else \
                    ("short" if _ref else "long")
        else:
            _side = "long"
        if stop_loss and stop_loss > 0:
            kwargs["stopLoss"] = fmt_qty(quantize_stop(stop_loss, rules, _side, is_tp=False))
            kwargs["slTriggerBy"] = "MarkPrice"
        if take_profit and take_profit > 0:
            kwargs["takeProfit"] = fmt_qty(quantize_stop(take_profit, rules, _side, is_tp=True))
        if "stopLoss" not in kwargs and "takeProfit" not in kwargs:
            return
        try:
            r = self.session.set_trading_stop(**kwargs)
            if r.get("retCode") not in (0, 34040):
                raise RuntimeError(f"set_trading_stop rifiutato: {r.get('retMsg')}")
        except Exception as e:
            m = str(e)
            if "34040" in m or "not modified" in m.lower():
                return
            raise

    _bal_cache = (0, None)  # (ts, valore) condiviso per istanza via attributo

    def get_available_balance(self) -> float | None:
        """USDT disponibile sul conto UNIFIED. Cache 10s. None se non leggibile."""
        import time as _t
        ts, val = getattr(self, "_bal", (0, None))
        if _t.time() - ts < 10 and val is not None:
            return val
        try:
            r = self.session.get_wallet_balance(accountType="UNIFIED")
            acct = r["result"]["list"][0]
            val = float(acct.get("totalAvailableBalance") or 0)
            self._bal = (_t.time(), val)
            return val
        except Exception:
            return None

    def closed_by(self, symbol: str, since_ms: int = 0):
        """CHI ha chiuso la posizione: "sl", "tp" o None se non si sa.

        Bybit espone il dato nello storico ordini: gli ordini generati dai livelli
        portano `stopOrderType` — "StopLoss", "TakeProfit", "TrailingStop",
        "PartialStopLoss", "PartialTakeProfit". Si legge da li'.

        None = "non lo so": chi chiama lo dichiara invece di far passare una stima per
        un fatto."""
        if self.category != "linear":
            return None
        try:
            prm = {"category": self.category, "symbol": symbol, "limit": 20}
            if since_ms:
                # margine indietro: l'ordine di chiusura puo' precedere di poco il
                # timestamp che il chiamante conosce (apertura della posizione a DB).
                prm["startTime"] = max(0, int(since_ms) - 60_000)
            r = self.session.get_order_history(**prm)
        except Exception as e:
            log.warning("Bybit %s: non so quale stop sia scattato: %s", symbol, str(e)[:120])
            return None
        if (r or {}).get("retCode") not in (0, None):
            return None
        rows = ((r or {}).get("result") or {}).get("list") or []

        def _ts(row):
            try:
                return int(float(row.get("updatedTime") or row.get("createdTime") or 0))
            except (TypeError, ValueError):
                return 0

        for row in sorted(rows, key=_ts, reverse=True):
            if str(row.get("orderStatus") or "").lower() not in ("filled", "partiallyfilledcanceled"):
                continue
            t = str(row.get("stopOrderType") or "").lower()
            if not t:
                continue
            if "takeprofit" in t:
                return "tp"
            if "stoploss" in t or "trailing" in t:
                return "sl"
        return None

    def allinea_stop(self, symbol: str, prezzo: float, side: str,
                     is_tp: bool = False):
        """come su OKX — il prezzo che lo stop avra' dopo l'allineamento
        al tick di Bybit, cosi' registro e messaggi non mostrano un valore diverso
        da quello che finisce sull'exchange."""
        try:
            from engine.exchange import quantize_stop
            _r = self._rules(symbol) if hasattr(self, "_rules") else None
            return quantize_stop(prezzo, _r, side, is_tp=is_tp) if _r else prezzo
        except Exception:
            return prezzo

    def stop_levels(self, symbol: str):
        """Livelli di stop REALMENTE presenti sull'exchange, o None se non si sa.

        Su Bybit i livelli NON vivono su ordini algo separati come su OKX: stanno sulla
        POSIZIONE, nei campi `stopLoss`/`takeProfit` della stessa risposta che
        `get_position` legge gia'. La lettura era quindi gia' in mano e veniva scartata —
        qui si prende quella, senza una chiamata in piu'.

        Ritorna {"stop_loss": x|None, "take_profit": y|None} oppure **None** se la
        lettura non e' riuscita. La distinzione e' quella di sempre e conta: None
        significa "non ho potuto chiedere" e chi chiama non deve toccare cio' che ha
        (F10); un dizionario con valori None significa "verificato: sull'exchange quel
        livello non c'e'", e allora il registro va aggiornato.

        Bybit restituisce "0" (o stringa vuota) per un livello NON impostato: non e' un
        livello a zero, e' un'assenza — va tradotto in None, non in 0.0, o il manager
        crederebbe che ci sia uno stop a prezzo zero."""
        if self.category != "linear":
            return None
        try:
            r = self.session.get_positions(category="linear", symbol=symbol)
        except Exception as e:
            log.warning("Bybit %s: livelli di stop non leggibili: %s", symbol, str(e)[:120])
            return None
        if (r or {}).get("retCode") not in (0, None):
            log.warning("Bybit %s: livelli di stop, risposta non valida: %s",
                        symbol, str((r or {}).get("retMsg"))[:90])
            return None
        lst = ((r or {}).get("result") or {}).get("list") or []
        if not lst:
            return None                      # nessuna posizione: niente da attribuire
        p = lst[0]

        def _liv(v):
            if v is None or str(v).strip() in ("", "0", "0.0", "0.00"):
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return f if f > 0 else None

        return {"stop_loss": _liv(p.get("stopLoss")),
                "take_profit": _liv(p.get("takeProfit"))}

    def closed_on_exchange(self, symbol: str):
        """parita' d'interfaccia."""
        return None

    def ws_status(self) -> dict:
        """parita' d'interfaccia col canale privato OKX."""
        return {"enabled": False, "source": "rest",
                "detail": "canale privato WS non implementato per Bybit"}

    def get_all_positions(self) -> list | None:
        """Tutti i symbol con posizione aperta, o None se non si sa.

        None = "non ho potuto chiedere" e NON "non c'e' niente" (F10): la differenza qui
        e' pesante, perche' una lista vuota autorizza a considerare chiuso cio' che a
        registro risulta aperto.

        Deduplica per symbol, come su OKX: in hedge mode lo stesso symbol puo' avere due
        righe (long e short) e questo e' un elenco di SYMBOL, non di gambe."""
        if self.category != "linear":
            return None
        try:
            r = self.session.get_positions(category="linear", settleCoin="USDT")
        except Exception as e:
            log.warning("Bybit: elenco posizioni non leggibile: %s", str(e)[:120])
            return None
        if (r or {}).get("retCode") not in (0, None):
            log.warning("Bybit: elenco posizioni, risposta non valida: %s",
                        str((r or {}).get("retMsg"))[:90])
            return None
        out = []
        for p in (((r or {}).get("result") or {}).get("list") or []):
            try:
                if float(p.get("size") or 0) == 0:
                    continue
            except (TypeError, ValueError):
                continue
            sym = p.get("symbol")
            if sym and sym not in out:
                out.append(sym)
        return out

    def get_closed_pnl(self, symbol: str, limit: int = 20) -> list:
        """Record closed-PnL REALI dell'exchange (avgExitPrice + closedPnl). Metodo
        dell'INTERFACCIA broker: il resto dell'app non deve toccare self.session."""
        try:
            r = self.session.get_closed_pnl(category=self.category, symbol=symbol, limit=limit)
            rows = (r.get("result") or {}).get("list") or []
        except Exception:
            return None

        def _pn(v):
            if v is None or v == "":
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        for row in rows:
            try:
                _cs = str(row.get("side") or "").lower()
                row["qty"] = _pn(row.get("qty"))
                row["side"] = ("short" if _cs == "buy" else "long") if _cs else None
                row["entryPrice"] = _pn(row.get("avgEntryPrice"))
                row["posId"] = str(row.get("orderId") or "") or None
            except Exception:
                pass
        return rows

    def verify_credentials(self) -> tuple:
        """(ok, msg, rejected). ok=True se la chiave legge il wallet. Se ok=False:
        rejected=True -> l'exchange l'ha RIFIUTATA (auth error) -> errore bloccante;
        rejected=False -> non verificabile ora (exchange irraggiungibile) -> avviso."""
        try:
            r = self.session.get_wallet_balance(accountType="UNIFIED")
            if r.get("retCode") != 0:
                return False, (r.get("retMsg") or "chiave rifiutata"), True
            return True, None, False
        except Exception as e:
            m = str(e)
            rejected = ("10003" in m or "10004" in m or "invalid" in m.lower())
            return False, m, rejected

    def asset_class(self, symbol: str):
        """Su questo exchange il listino perpetual e'
        interamente crypto:"""
        return "crypto"

    def pos_limit(self, symbol: str):
        """Questo exchange non espone un
        equivalente del `posLmtAmt` di OKX:"""
        return None

    def get_position(self, symbol: str) -> dict | None:
        """Riconciliazione: stato reale della posizione su exchange."""
        if self.category != "linear":
            return None
        r = self.session.get_positions(category="linear", symbol=symbol)
        lst = r.get("result", {}).get("list", [])
        if not lst or float(lst[0].get("size", 0)) == 0:
            return None
        p = lst[0]

        def _pf(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0
        return {"side": "long" if p["side"] == "Buy" else "short",
                "qty": float(p["size"]), "entry_price": float(p["avgPrice"]),
                "liq_price": _pf(p.get("liqPrice")),
                "margin": _pf(p.get("positionIM")),
                "upnl": _pf(p.get("unrealisedPnl")),
                "leverage": _pf(p.get("leverage")),
                "mark_price": _pf(p.get("markPrice")),
                "open_time": int(_pf(p.get("createdTime"))) or None}
