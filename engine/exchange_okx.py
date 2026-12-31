"""Perche' OKX: il suo DEMO (paper trading) gira sul BOOK REALE con l'header
`x-simulated-trading: 1` e le STESSE credenziali del live. Niente mercato simulato
separato alla SUSDT di Bitget: i trigger TP/SL nativi del demo valutano sugli stessi
prezzi dei fill, quindi NON scattano a ridosso dell'ingresso (il difetto che affligge il
demo Bitget). Un solo dominio, un solo universo.

Interfaccia broker implementata (identica a Bybit/Bitget, il resto dell'app resta agnostico):
verify_credentials, get_available_balance, set_leverage, market_order, get_position,
get_all_positions, set_trading_stop, get_closed_pnl, last_price, effective_leverage."""
import os
import time
import uuid
import json
import hmac
import base64
import hashlib
import logging
from datetime import datetime, timezone

import requests

log = logging.getLogger("okx")
xlog = logging.getLogger("exchange")

BASE = "https://www.okx.com"


def base_for(network: str) -> str:
    """Le infrastrutture
    regionali OKX hanno anche LISTINI diversi:"""
    _n = (network or "").lower()
    if _n.endswith("_eea"):
        return "https://eea.okx.com"
    if _n.endswith("_us"):
        return "https://us.okx.com"
    return BASE
TAKER_FEE = 0.0005          # 0.05% taker perp (tier base); il PnL vero lo legge l'exchange
_INSTR_TTL = 3600
_instr_cache = {}
_inst_ctval_cache: dict = {}

_ACCT_INST: dict = {}
_inst_mismatch_warned: set = set()


def register_acct_inst(base: str, symbol: str, inst: str, demo: bool = False):
    """Il conto ha risolto `inst` per `symbol`: da ora i prezzi seguono quel contratto."""
    if base and symbol and inst:
        _ACCT_INST[(base, bool(demo), xnorm(symbol))] = inst


def price_inst(base: str, symbol: str, demo: bool = False):
    """    Priorita' al contratto del CONTO: e' quello su cui si compra e si vende, quindi e'
    l'unico prezzo che descrive la posizione. La mappa pubblica resta il ripiego per chi
    legge prezzi senza avere un conto collegato (scanner, backtest, card pubblica).
    Quando i due divergono lo si dice a log UNA volta per contratto: non e' rumore, e'
    la condizione che ha reso cieco lo stop software."""
    _sym = xnorm(symbol)
    _acct = _ACCT_INST.get((base, bool(demo), _sym))
    if demo and not _acct:
        _dm = (_xperp_demo_cache.get(base) or (0, {}))[1].get(_sym)
        if _dm:
            return _dm["instId"]          # listino del CONTO simulato (canale firmato)
        return (xperp_map(base, True).get(_sym) or {}).get("instId") or None
    if _acct and demo:
        return _acct
    _pub = (xperp_map(base, demo).get(_sym) or {}).get("instId")
    if _acct and _pub and _acct != _pub and (base, _sym) not in _inst_mismatch_warned:
        _inst_mismatch_warned.add((base, _sym))
        xlog.warning("OKX %s: il listino PUBBLICO indica %s ma il CONTO opera %s — i "
                     "prezzi seguono il contratto OPERATO (%s). Decidere sul prezzo di "
                     "un contratto diverso da quello in mano rende cieco lo stop "
                     "software.", _sym, _pub, _acct, _acct)
    return _acct or _pub


class OrdineIncerto(RuntimeError):
    """Ordine inviato ma con esito sconosciuto: puo' essere stato eseguito.

    Non equivale a un rifiuto. Chi apre deve tenere traccia del `client_id` e verificarlo
    finche' l'exchange non risponde, senza inviare un secondo ordine nel frattempo."""
    def __init__(self, messaggio, client_id=None):
        super().__init__(messaggio)
        self.client_id = client_id


# Risposte che non dicono se l'ordine e' stato accettato: rete, timeout, servizio occupato.
_ESITO_IGNOTO = {"http", "50001", "50004", "50013", "50026", "None", ""}
_ORDINE_INESISTENTE = {"51603"}


class _EmptyBook(RuntimeError):
    pass


def _iso_ts() -> str:
    _n = datetime.now(timezone.utc)
    return _n.strftime("%Y-%m-%dT%H:%M:%S.") + f"{_n.microsecond // 1000:03d}Z"


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _fmt(x) -> str:
    """Numero in DECIMALE PURO per i campi OKX (sz, px, trigger)."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return "0"
    if f == 0:
        return "0"
    s = repr(f)                       # decimale minimo e corretto (0.1008 -> "0.1008")
    if "e" not in s and "E" not in s:
        return s
    # solo se repr e' esponenziale (|f| molto piccolo/grande) espando con Decimal,
    # che non introduce cifre spurie come farebbe f"{f:.18f}".
    from decimal import Decimal
    d = Decimal(s)
    out = format(d, "f")             # notazione fissa, senza esponente
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return out or "0"


def to_inst(symbol: str) -> str:
    s = (symbol or "").upper()
    if s.endswith("-SWAP"):
        return s
    if s.endswith("USDT"):
        return f"{s[:-4]}-USDT-SWAP"
    return s


def from_inst(inst: str) -> str:
    s = (inst or "").upper().replace("-SWAP", "")
    return s.replace("-", "")


# ---------------- letture pubbliche (no auth) ----------------
def _pub_get(path: str, params: dict = None, base: str = None,
             demo: bool = False) -> dict:
    """    Gli endpoint pubblici non richiedono firma ma rispettano `x-simulated-trading`:
    passando l'header si legge il mercato dell'ambiente su cui si opera davvero. Cosi'
    prezzo di decisione, fill, PnL e stop parlano tutti dello stesso strumento — che e'
    la sola configurazione in cui i numeri mostrati corrispondono a qualcosa."""
    delay = 0.5
    for attempt in range(5):
        _t0 = time.time()
        try:
            r = requests.get((base or BASE) + path, params=params, timeout=10,
                             headers={"x-simulated-trading": "1"} if demo else None)
            _ms = int((time.time() - _t0) * 1000)
            _sym = (params or {}).get("instId") or "-"
            if r.status_code == 429 and attempt < 4:
                _ra = 0.0
                try:
                    _ra = float(r.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    _ra = 0.0
                _wait = min(max(_ra, delay), 10.0)
                xlog.warning("OKX    PUB  GET %s sym=%s -> HTTP 429 %dms "
                             "(tentativo %d/5, attendo %.1fs%s)", path, _sym, _ms,
                             attempt + 1, _wait,
                             " da Retry-After" if _ra else "")
                time.sleep(_wait); delay = min(delay * 2, 8.0); continue
            data = r.json()
            _code = str(data.get("code"))
            _fn = xlog.info if _code == "0" else xlog.warning
            _fn("OKX    PUB  GET %s sym=%s -> code=%s %dms%s", path, _sym, _code, _ms,
                "" if _code == "0" else f" msg={str(data.get('msg'))[:80]}")
            if _code == "51001" and "_XPERP" in str(_sym):
                _b = base or BASE
                if _xperp_cache.pop((_b, bool(demo)), None) is not None:
                    xlog.warning("OKX    mappa contratti di %s (%s) INVALIDATA dopo "
                                 "51001 su %s: il listino verra' riletto al prossimo "
                                 "giro", _b, "demo" if demo else "reale", _sym)
                _xperp_demo_cache.pop(_b, None)
            return data
        except Exception as e:
            _ms = int((time.time() - _t0) * 1000)
            _sym = (params or {}).get("instId") or "-"
            if attempt < 4:
                xlog.warning("OKX    PUB  GET %s sym=%s -> ECCEZIONE %s: %s %dms "
                             "(tentativo %d/5, riprovo fra %.1fs)", path, _sym,
                             type(e).__name__, str(e)[:120], _ms, attempt + 1, delay)
                time.sleep(delay); delay = min(delay * 2, 3.2); continue
            xlog.error("OKX    PUB  GET %s sym=%s -> FALLITA dopo 5 tentativi: %s: %s",
                       path, _sym, type(e).__name__, str(e)[:160])
            return {"code": "http", "data": None}
    return {"code": "http", "data": None}


_okx_kline_cache: dict = {}
_OKX_KLINE_TTL = 5.0     # come la cache Bybit: N bot sullo stesso symbol = 1 chiamata
_OKX_KLINE_MAX = 400


_OKX_BAR = {"1": "1m", "3": "3m", "5": "5m", "15": "15m", "30": "30m",
            "60": "1H", "120": "2H", "240": "4H", "D": "1D",
            "Dutc": "1Dutc"}


def okx_bar(interval) -> str:
    """Intervallo del motore -> `bar` OKX."""
    return _OKX_BAR.get(str(interval), "1m")


def okx_klines(symbol: str, interval: str = "1", limit: int = 200,
               demo: bool = False, network: str = "") -> list:
    """Candele [ts, o, h, l, c, v] in ordine CRONOLOGICO (come get_klines Bybit)."""
    _bar = okx_bar(interval)
    _ck = ((network or "").lower(), symbol, _bar, int(limit or 200))
    _now = time.time()
    _hit = _okx_kline_cache.get(_ck)
    if _hit and _now - _hit[0] < _OKX_KLINE_TTL:
        return _hit[1]
    if is_xperp_network(network):
        _b = base_for(network)
        _pi = price_inst(_b, symbol, demo)
        _e = {"instId": _pi} if _pi else xperp_map(_b, demo).get(xnorm(symbol))
        if not _e:
            raise RuntimeError(
                f"OKX X-Perp {symbol}: contratto non trovato nell'ambiente "
                f"{'DEMO' if demo else 'REALE'} di {_b}. In demo il listino e' quello "
                f"del simulato: finche' il conto non ha risolto il contratto non si "
                f"ripiega su quello reale (sarebbe un altro strumento).")
        inst = _e["instId"]
        resp = _pub_get("/api/v5/market/candles",
                        {"instId": inst, "bar": _bar,
                         "limit": min(int(limit or 200), 300)}, base=_b, demo=demo)
    else:
        inst = to_inst(symbol)
        resp = _pub_get("/api/v5/market/candles",
                        {"instId": inst, "bar": _bar,
                         "limit": min(int(limit or 200), 300)}, demo=demo)
    rows = resp.get("data") or []
    out = []
    for r in reversed(rows):
        try:
            out.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                        float(r[4]), float(r[5])])
        except (TypeError, ValueError, IndexError):
            continue
    if not out:
        _c, _m = str(resp.get("code")), str(resp.get("msg") or "")[:80]
        raise RuntimeError(
            f"nessuna candela OKX per {symbol} ({_bar}) su inst={inst} "
            f"amb={'demo' if demo else 'live'} — risposta code={_c}"
            + (f" msg={_m}" if _m else ""))
    if len(_okx_kline_cache) > _OKX_KLINE_MAX:
        for k in sorted(_okx_kline_cache,
                        key=lambda kk: _okx_kline_cache[kk][0])[:100]:
            _okx_kline_cache.pop(k, None)
    _okx_kline_cache[_ck] = (_now, out)
    return out


def okx_funding_oi(symbol: str, base: str = None, network: str = "",
                   demo: bool = False) -> dict:
    """Funding rate e open interest della moneta, dall'exchange su cui si OPERA."""
    _b = base or (base_for(network) if network else BASE)
    if is_xperp_network(network):
        inst = price_inst(_b, symbol, demo)      # il contratto OPERATO, non un altro
        tipo = "FUTURES"
    else:
        inst = to_inst(symbol)
        tipo = "SWAP"
    if not inst:
        return {}
    _c = _px_cached("fundoi", _b, inst, demo)
    if _c is not None:
        return _c
    out = {}
    try:
        _rf = _pub_get("/api/v5/public/funding-rate", {"instId": inst},
                       base=_b, demo=demo)
        _df = (_rf.get("data") or [{}])[0]
        if _df.get("fundingRate") not in (None, ""):
            out["funding_rate"] = float(_df["fundingRate"])
    except Exception as e:
        log.warning("OKX funding %s (%s): %s", symbol, inst, e)
    try:
        _ro = _pub_get("/api/v5/public/open-interest",
                       {"instType": tipo, "instId": inst}, base=_b, demo=demo)
        _do = (_ro.get("data") or [{}])[0]
        if _do.get("oi") not in (None, ""):
            out["open_interest"] = float(_do["oi"])
    except Exception as e:
        log.warning("OKX open interest %s (%s): %s", symbol, inst, e)
    # si mette in cache anche il vuoto: se lo strumento non espone i dati, richiederli a
    # ogni tick e' solo traffico. La TTL e' la stessa dei prezzi, quindi si riprova presto.
    return _px_store("fundoi", _b, inst, out, demo)


def okx_ticker(symbol: str, base: str = None, network: str = "",
               demo: bool = False) -> dict:

    """con `network` X-Perp risolve il CONTRATTO attivo sul dominio regionale;
    senza, resta il vecchio comportamento (swap USDT sul dominio dato/globale)."""
    if is_xperp_network(network):
        _b = base or base_for(network)
        _pi = price_inst(_b, symbol, demo)
        _e = {"instId": _pi} if _pi else None
        if not _e:
            return {}
        _c = _px_cached("tick", _b, _e["instId"], demo)
        if _c is not None:
            return _c
        resp = _pub_get("/api/v5/market/ticker", {"instId": _e["instId"]}, base=_b, demo=demo)
        d = resp.get("data") or []
        return _px_store("tick", _b, _e["instId"], d[0], demo) if d else {}
    _inst_g = to_inst(symbol)
    _bg = base or BASE
    _c = _px_cached("tick", _bg, _inst_g, demo)
    if _c is not None:
        return _c
    resp = _pub_get("/api/v5/market/ticker", {"instId": _inst_g}, base=base)
    d = (resp.get("data") or [])
    return _px_store("tick", _bg, _inst_g, d[0], demo) if d else {}


def okx_top_symbols(n: int, demo: bool = False, network: str = "") -> list:
    """Top perpetui USDT per turnover 24h. Stessa forma di scanner.top_symbols:
    {symbol, turnover, price_24h_pct}."""
    resp = _pub_get("/api/v5/market/tickers", {"instType": "SWAP"},
                    base=base_for(network))
    out = []
    for t in (resp.get("data") or []):
        inst = t.get("instId") or ""
        if not inst.endswith("-USDT-SWAP"):
            continue
        last = _f(t.get("last"))
        base_vol = _f(t.get("volCcy24h"))          # in moneta base (es. BTC)
        turnover = base_vol * last                  # -> controvalore in USDT
        if turnover <= 0:
            continue
        op = _f(t.get("open24h"))
        pct = ((last - op) / op * 100.0) if op else 0.0
        out.append({"symbol": from_inst(inst), "turnover": turnover,
                    "price_24h_pct": pct})
    out.sort(key=lambda x: -x["turnover"])
    return out[:n]


def okx_instrument_rules(symbol: str, base: str = None,
                         demo: bool = False) -> dict | None:
    inst = to_inst(symbol)
    now = time.time()
    _ck = (base or BASE, bool(demo), inst)
    hit = _instr_cache.get(_ck)
    if hit and now - hit[0] < _INSTR_TTL:
        return hit[1]
    resp = _pub_get("/api/v5/public/instruments",
                    {"instType": "SWAP", "instId": inst}, base=base, demo=demo)
    d = (resp.get("data") or [])
    if not d:
        return None
    row = d[0]
    rules = {
        "tick_size": _f(row.get("tickSz")),
        "qty_step": _f(row.get("lotSz")),
        "min_qty": _f(row.get("minSz")),
        "contract_val": _f(row.get("ctVal")) or 1.0,   # valore di 1 contratto
    }
    _instr_cache[_ck] = (now, rules)
    return rules


_XPERP_TTL = 3600
_xperp_cache = {}
_xperp_demo_cache = {}
_XPERP_TRADFI = {"AAPL", "AMZN", "GOOGL", "META", "MSFT", "NVDA", "TSLA",
                 "SPY", "QQQ", "MU", "SNDK", "KLAC", "LRCX", "TTMI",
                 "SPCX", "SPACEX", "OPENAI", "ANTHROPIC",
                 "XAU", "XAG", "XCU", "CL",
                 "GOLD", "SILVER", "WTIOIL", "BRENTOIL"}


def _xperp_crypto_only() -> bool:
    return os.environ.get("OKX_XPERP_CRYPTO_ONLY", "0") == "1"


def xnorm(symbol: str) -> str:
    """normalizza il symbol per il mondo X-Perps."""
    u = (symbol or "").upper()
    return (u[:-4] + "USD") if u.endswith("USDT") else u


def is_xperp_network(network: str) -> bool:
    """I conti EEA operano SOLO in X-Perps (i perp USDT sono vietati dal MiCA)."""
    return (network or "").lower().endswith("_eea")


def _inst_in_family(inst: str, fam: str) -> bool:
    """un instId appartiene alla famiglia se dopo il nome viene un
    SEPARATORE."""
    s = (inst or "")
    return s.startswith(fam + "-") or s.startswith(fam + "_")


def _build_xperp_map(rows) -> dict:
    """Costruisce {symbol_app: contratto attivo} da righe /public/instruments
    (instType=FUTURES), qualunque sia l'universo di provenienza (reale o demo).
    X-Perp = FUTURES lineare, settle USD/USDC/USDG, scadenza LONTANA (>180gg: i
    trimestrali normali stanno sotto). Con due contratti vivi della stessa famiglia
    (finestra di rollover) si sceglie quello con expiry PIU' LONTANA: il vecchio e'
    nel suo mese di scadenza e non va usato per aprire."""
    now = time.time()
    out = {}
    for r in (rows or []):
        try:
            if r.get("state") != "live" or r.get("ctType") != "linear":
                continue
            if (r.get("settleCcy") or "").upper() not in ("USD", "USDC", "USDG"):
                continue
            _rt = (r.get("ruleType") or "").lower()
            exp = int(r.get("expTime") or 0) / 1000.0
            if _rt:
                if _rt != "xperp":
                    continue
            elif exp - now < 180 * 86400:
                continue                      # ripiego: trimestrale normale, non X-Perp
            fam = (r.get("instFamily") or r.get("uly") or "")   # es. "BTC-USD"
            bsym = fam.split("-")[0].upper()
            if not bsym:
                continue
            _cat = str(r.get("instCategory") or "")
            if _xperp_crypto_only():
                if _cat:
                    if _cat != "1":
                        continue
                elif bsym in _XPERP_TRADFI:
                    continue
            sym = bsym + "USD"
            cur = out.get(sym)
            if cur is None or exp > cur["exp"]:
                out[sym] = {"instId": r.get("instId"), "exp": exp,
                            "family": fam,
                            "contract_val": _f(r.get("ctVal")) or 1.0,
                            "tick_size": _f(r.get("tickSz")),
                            "qty_step": _f(r.get("lotSz")),
                            "min_qty": _f(r.get("minSz")),
                            "inst_category": _cat or None,
                            "rule_type": _rt or None,
                            "pos_limit_amt": _f(r.get("posLmtAmt")) or None}
        except Exception:
            continue
    return out


def xperp_map(base: str, demo: bool = False) -> dict:
    """Mappa contratti X-Perp del listino PUBBLICO sul dominio dato, NELL'AMBIENTE dato.

    Gli endpoint pubblici di OKX rispettano `x-simulated-trading`: il listino del
    simulato si legge senza credenziali, esattamente come quello reale. Quindi non
    serve piu' ripiegare su un altro mondo — basta chiedere nel proprio."""
    now = time.time()
    _ck = (base, bool(demo))
    hit = _xperp_cache.get(_ck)
    if hit and now - hit[0] < _XPERP_TTL:
        return hit[1]
    resp = _pub_get("/api/v5/public/instruments", {"instType": "FUTURES"},
                    base=base, demo=demo)
    out = _build_xperp_map(resp.get("data") or [])
    if str(resp.get("code", "0")) != "0" or not out:
        # Errore o risposta vuota: non e' "nessun contratto". Si tiene l'ultima mappa buona
        # e si riprova presto, altrimenti chiusure e stop resterebbero bloccati per un'ora.
        xlog.warning("OKX    listino X-Perp non leggibile su %s (code=%s): uso l'ultimo noto",
                     base, resp.get("code"))
        # nuovo tentativo fra 20 secondi: ne' un'ora di blocco, ne' una raffica di chiamate
        out = (hit[1] if hit else None) or {}
        _xperp_cache[_ck] = (time.time() - _XPERP_TTL + 20, out)
        return out
    _xperp_cache[_ck] = (now, out)
    return out


_okx_px_cache: dict = {}      # (kind, base, symbol) -> (ts, valore)
_OKX_PX_TTL = 5.0             # come la cache candele: N bot sullo stesso symbol = 1 chiamata


def _px_cached(kind: str, base: str, symbol: str, demo: bool = False):
    """`demo` nella chiave."""
    hit = _okx_px_cache.get((kind, base, bool(demo), symbol))
    if hit and time.time() - hit[0] < _OKX_PX_TTL:
        return hit[1]
    return None


def _px_store(kind: str, base: str, symbol: str, val, demo: bool = False):
    if len(_okx_px_cache) > 800:
        for k in sorted(_okx_px_cache, key=lambda kk: _okx_px_cache[kk][0])[:200]:
            _okx_px_cache.pop(k, None)
    _okx_px_cache[(kind, base, bool(demo), symbol)] = (time.time(), val)
    return val


def okx_mark_price(symbol: str, network: str = "", demo: bool = False) -> float:
    """Mark price PUBBLICO di OKX."""
    _base = base_for(network)
    if is_xperp_network(network):
        inst = price_inst(_base, symbol, demo)
        if not inst:
            return 0.0
        itype = "FUTURES"
    else:
        inst, itype = to_inst(symbol), "SWAP"
    _c = _px_cached("mark", _base, inst, demo)
    if _c is not None:
        return _c
    resp = _pub_get("/api/v5/public/mark-price",
                    {"instType": itype, "instId": inst}, base=_base, demo=demo)
    d = (resp.get("data") or [])
    _v = (_f(d[0].get("markPx")) if d else 0.0)
    # un valore NON ottenuto (0) non si mette in cache: al giro dopo si riprova subito,
    # altrimenti un buco momentaneo resterebbe congelato 5s su tutti i bot (regola F10).
    return _px_store("mark", _base, inst, _v, demo) if _v else _v


def okx_orderbook(symbol: str, depth: int = 25, network: str = "",
                  demo: bool = False):
    """Book OKX normalizzato come Bybit/Bitget:"""
    _base = base_for(network)
    _cv = 1.0
    if is_xperp_network(network):
        inst = price_inst(_base, symbol, demo)
        if not inst:
            return None
        e = xperp_map(_base, demo).get(xnorm(symbol)) or {}
        _cv = float(e.get("contract_val") or 1.0) or 1.0
    else:
        inst = to_inst(symbol)
        r = okx_instrument_rules(symbol, base=_base)
        _cv = float((r or {}).get("contract_val") or 1.0) or 1.0
    resp = _pub_get("/api/v5/market/books",
                    {"instId": inst, "sz": str(min(int(depth or 25), 400))},
                    base=_base, demo=demo)
    d = (resp.get("data") or [])
    if not d:
        return None
    row = d[0] or {}
    # OKX: [price, size, liqOrders, numOrders] -> teniamo [price, size_in_base]
    bids = [[b[0], _f(b[1]) * _cv] for b in (row.get("bids") or []) if len(b) >= 2]
    asks = [[a[0], _f(a[1]) * _cv] for a in (row.get("asks") or []) if len(a) >= 2]
    if not bids or not asks:
        return None
    return bids, asks


def okx_xperp_top(n: int, network: str = "") -> list:
    """Ranking X-Perps per turnover (stessa forma di top_symbols). Ticker FUTURES sul
    dominio regionale, filtrati sui contratti attivi della mappa."""
    demo = (network or "").lower().startswith("demo")
    base = base_for(network)
    m = xperp_map(base, demo)
    by_inst = {v["instId"]: sym for sym, v in m.items()}
    resp = _pub_get("/api/v5/market/tickers", {"instType": "FUTURES"}, base=base,
                    demo=demo)
    out = []
    for t in (resp.get("data") or []):
        sym = by_inst.get(t.get("instId") or "")
        if not sym:
            continue
        last = _f(t.get("last"))
        turnover = _f(t.get("volCcy24h")) * last     # base -> controvalore USD
        if turnover <= 0:
            continue
        op = _f(t.get("open24h"))
        pct = ((last - op) / op * 100.0) if op else 0.0
        out.append({"symbol": sym, "turnover": turnover, "price_24h_pct": pct})
    out.sort(key=lambda x: -x["turnover"])
    return out[:n]


class BrokerSaldo:

    @staticmethod
    def disponibile(det: dict) -> float:
        for campo in ("availBal", "availEq"):
            v = det.get(campo)
            if v not in (None, ""):
                x = _f(v)
                if x or campo == "availEq" or det.get("availEq") in (None, ""):
                    return x
        return _f(det.get("cashBal"))


class OKXBroker:
    def __init__(self, api_key: str, api_secret: str, category: str,
                 network: str = "demo", passphrase: str = ""):
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase or ""
        self.category = category
        self.network = network
        _n = (network or "").lower()
        from engine.exchanges import is_demo_network
        self.demo = is_demo_network(_n)
        if _n.endswith("_eea"):
            self.base = "https://eea.okx.com"
        elif _n.endswith("_us"):
            self.base = "https://us.okx.com"
        else:
            self.base = BASE
        self.fee = TAKER_FEE
        self._lev_error = None
        self.xperp = is_xperp_network(network)
        self._ws_ch = None
        self._ws_ch_tried = False

    # ---------- HTTP firmato ----------
    def _xperp_map_acct(self) -> dict:
        """mappa contratti X-Perp nell'universo del CONTO."""
        if not self.demo:
            return xperp_map(self.base, False)
        hit = _xperp_demo_cache.get(self.base)
        if hit and time.time() - hit[0] < _XPERP_TTL:
            return hit[1]
        resp = self._request("GET", "/api/v5/public/instruments",
                             params={"instType": "FUTURES"})
        if str(resp.get("code")) != "0":
            # F10: "non ho potuto chiedere" NON e' "non c'e" — niente cache
            raise RuntimeError(f"OKX demo: listino strumenti non leggibile "
                               f"({resp.get('code')} {str(resp.get('msg'))[:60]})")
        m = _build_xperp_map(resp.get("data") or [])
        _xperp_demo_cache[self.base] = (time.time(), m)
        return m

    def _inst(self, symbol: str) -> str:
        """instId per il symbol nel modo del conto:"""
        if self.xperp:
            m = self._xperp_map_acct()
            e = m.get(xnorm(symbol))
            if not e:
                if self.demo and not m:
                    raise RuntimeError(
                        f"OKX demo: l'ambiente simulato non quota NESSUN contratto "
                        f"X-Perp (listino demo vuoto su {self.base}): per operare in "
                        f"X-Perps serve una chiave reale")
                raise RuntimeError(f"OKX X-Perp {symbol}: nessun contratto attivo "
                                   f"trovato sul listino "
                                   f"{'DEMO ' if self.demo else ''}{self.base}")
            register_acct_inst(self.base, symbol, e["instId"], self.demo)
            return e["instId"]
        return to_inst(symbol)

    def _rules(self, symbol: str) -> dict | None:
        if self.xperp:
            e = self._xperp_map_acct().get(xnorm(symbol))
            return dict(e) if e else None
        return okx_instrument_rules(symbol, base=self.base, demo=self.demo)

    def _family(self, symbol: str) -> str:
        """Prefisso famiglia per riconoscere posizioni anche sul contratto VECCHIO
        durante il rollover (es. 'BTC-USD')."""
        if self.xperp:
            e = self._xperp_map_acct().get(xnorm(symbol))
            if e:
                return e["family"]
            b = xnorm(symbol)
            return (b[:-3] + "-USD") if b.endswith("USD") else b
        return to_inst(symbol).rsplit("-", 1)[0]      # BTC-USDT-SWAP -> BTC-USDT

    def _sym_from_inst(self, inst: str) -> str:
        """        Quella chirurgia sulla stringa decide quale posizione viene adottata dalla
        riconciliazione: un separatore diverso, un base con un trattino o un contratto
        di una famiglia che l'app non tratta producevano un symbol PLAUSIBILE ma
        inesistente, e da li' in poi ogni lookup (regole di lotto, prezzo, ctVal) sarebbe
        partito su un simbolo sbagliato. La mappa e' la fonte: se il contratto non c'e',
        la risposta e' "non lo conosco", non un nome inventato.
        Il ripiego resta solo per non regredire su casi gia' funzionanti (mappa non
        leggibile), ma viene DICHIARATO."""
        if self.xperp:
            try:
                for sym, e in (self._xperp_map_acct() or {}).items():
                    if e.get("instId") == inst:
                        return sym
                    _fam = e.get("family") or ""
                    if _fam and _inst_in_family(inst, _fam):
                        return sym          # gamba vecchia della stessa famiglia
            except Exception:
                pass
            _guess = (inst or "").split("-")[0].upper() + "USD"
            xlog.warning("OKX: instId %s non trovato nella mappa del conto — symbol "
                         "DEDOTTO dal nome (%s): verificarlo prima di operarci",
                         inst, _guess)
            return _guess
        return from_inst(inst)

    def _inst_type(self) -> str:
        return "FUTURES" if self.xperp else "SWAP"

    def _sign(self, ts: str, method: str, path: str, body: str) -> str:
        msg = ts + method.upper() + path + body
        mac = hmac.new(self.api_secret.encode(), msg.encode(), hashlib.sha256).digest()
        return base64.b64encode(mac).decode()

    def _request(self, method: str, path: str, params: dict = None, body: dict = None):
        method = method.upper()
        query = ""
        if params:
            query = "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
        path_q = path + (("?" + query) if query else "")
        body_str = json.dumps(body) if body else ""
        ts = _iso_ts()
        headers = {
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": self._sign(ts, method, path_q, body_str),
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "OK-ACCESS-TIMESTAMP": ts,
            "Content-Type": "application/json",
        }
        if self.demo:
            headers["x-simulated-trading"] = "1"    # ambiente demo OKX (book reale)
        _t0 = time.time()
        _delay = 0.5
        _retriable = method == "GET"
        _attempts = 3 if _retriable else 1
        data = None
        for _i in range(_attempts):
            if _i:
                time.sleep(_delay)
            try:
                r = requests.request(method, self.base + path_q, headers=headers,
                                     data=body_str if body_str else None, timeout=10)
                _delay = 0.5 * (2 ** _i)
                if r.status_code == 429 and _i < _attempts - 1:
                    try:
                        _ra = float(r.headers.get("Retry-After") or 0)
                    except (TypeError, ValueError):
                        _ra = 0.0
                    _delay = min(_ra, 5.0) if _ra else _delay
                    xlog.warning("OKX    AUTH %s %s -> HTTP 429, ritento fra %.1fs "
                                 "(tentativo %s/%s)", method, path, _delay,
                                 _i + 1, _attempts)
                    continue
                data = r.json()
            except Exception as e:
                _delay = 0.5 * (2 ** _i)
                data = {"code": "http", "msg": str(e)[:120], "data": None}
                if _i < _attempts - 1:
                    xlog.warning("OKX    AUTH %s %s -> %s, ritento fra %.1fs "
                                 "(tentativo %s/%s)", method, path,
                                 type(e).__name__, _delay, _i + 1, _attempts)
                    continue
                break
            # 50011 = rate limit lato applicativo (HTTP 200 con code d'errore)
            if str(data.get("code")) == "50011" and _i < _attempts - 1:
                _delay = 0.5 * (2 ** _i)
                xlog.warning("OKX    AUTH %s %s -> 50011 rate limit, ritento fra %.1fs "
                             "(tentativo %s/%s)", method, path, _delay, _i + 1, _attempts)
                continue
            break
        if data is None:
            data = {"code": "http", "msg": "nessuna risposta dopo i tentativi",
                    "data": None}
        try:
            _ms = int((time.time() - _t0) * 1000)
            _sym = (params or {}).get("instId") or (body or {}).get("instId") or "-"
            _code = str(data.get("code"))
            _d0 = (data.get("data") or [{}])
            _d0 = _d0[0] if isinstance(_d0, list) and _d0 and isinstance(_d0[0], dict) else {}
            _sc = str(_d0.get("sCode") or "")
            _smsg = str(_d0.get("sMsg") or "")
            _bad = _code != "0" or (_sc and _sc != "0")
            _fn = xlog.warning if _bad else xlog.info
            _extra = ""
            if _bad:
                _extra = f" msg={str(data.get('msg'))[:80]}"
                if _sc and _sc != "0":
                    _extra += f" sCode={_sc} sMsg={_smsg[:120]}"
                # sugli errori si registra COSA e' stato inviato: qty, prezzi, tdMode,
                # posSide. Senza, ricostruire un rifiuto significa indovinare.
                if body:
                    _safe = {k: v for k, v in dict(body).items()
                             if k not in ("apiKey", "passphrase", "sign")}
                    _extra += f" body={str(_safe)[:220]}"
                elif params:
                    _extra += f" params={str(dict(params))[:160]}"
            _fn("OKX    AUTH %s %s sym=%s demo=%s -> code=%s %dms%s",
                method, path, _sym, int(bool(self.demo)), _code, _ms, _extra)
        except Exception:
            pass
        return data

    @staticmethod
    def _ok(resp: dict) -> bool:
        return str(resp.get("code")) == "0"

    @staticmethod
    def _first(resp: dict) -> dict:
        d = resp.get("data") or []
        return d[0] if d else {}

    def _ws_channel(self):
        """Canale privato del conto, o None se spento/non disponibile."""
        # getattr e non self._ws_ch_tried: un broker costruito senza __init__ (i test
        # lo fanno, e qualunque codice futuro potrebbe) non deve schiantare qui —
        # al massimo non usa il push.
        if not getattr(self, "_ws_ch_tried", False):
            self._ws_ch_tried = True
            try:
                from engine.okx_private_ws import get_channel
                self._ws_ch = get_channel(self.api_key, self.api_secret,
                                          self.passphrase, self.base,
                                          self.network, self.demo)
            except Exception as e:
                log.warning("OKX: canale privato non avviato, resto sul REST: %s",
                            str(e)[:120])
                self._ws_ch = None
        return self._ws_ch

    def _ws_mark_dirty(self, inst: str = ""):
        """Dopo un ordine o uno stop lo specchio di quel contratto non e' piu'
        attendibile finche' l'exchange non conferma. Senza questo, `get_position`
        chiamata subito dopo un'apertura poteva rispondere con lo stato PRECEDENTE
        all'ordine — e chi legge non aveva modo di accorgersene."""
        ch = self._ws_channel()
        if ch is not None:
            try:
                ch.mark_dirty(inst)
            except Exception:
                pass

    def _positions_raw(self, inst_type: str = None, symbol: str = None):
        """Righe posizione GREZZE dell'exchange + provenienza ('ws' | 'rest').

        Unica porta d'ingresso dello stato posizioni. Le righe NON vengono toccate qui:
        sono quelle che OKX ha mandato, e le legge lo stesso identico codice sia che
        arrivino in push sia in pull. E' il punto: due sorgenti, UNA interpretazione,
        quindi niente possibilita' che il ramo WS e quello REST divergano.

        Lo specchio WS si usa solo se e' vivo e ha ricevuto lo snapshot; `None` da
        `positions_rows()` significa "non lo so" e manda al REST — non "nessuna
        posizione"."""
        it = inst_type or self._inst_type()
        ch = self._ws_channel()
        if ch is not None:
            _voluti = None
            if symbol:
                try:
                    if self.xperp:
                        _fam = self._family(symbol)
                        _voluti = [i for i in {*ch._positions, *ch._dirty}
                                   if _inst_in_family(i, _fam)] + [_fam]
                    else:
                        _voluti = [to_inst(symbol)]
                except Exception:
                    _voluti = None
            try:
                rows = ch.positions_rows(it, _voluti)
            except Exception as e:
                log.warning("OKX: specchio WS illeggibile, uso il REST: %s", str(e)[:120])
                rows = None
            if rows is not None:
                return rows, "ws"
        resp = self._request("GET", "/api/v5/account/positions",
                             params={"instType": it})
        if not self._ok(resp):
            raise RuntimeError(f"lettura posizioni fallita ({resp.get('code')} "
                               f"{str(resp.get('msg'))[:60]})")
        return (resp.get("data") or []), "rest"

    def closed_on_exchange(self, symbol: str):
        """L'exchange ha COMUNICATO la chiusura di questo symbol? Epoch, o None.

        Qui la chiusura torna a essere un fatto che si puo' CHIEDERE. Sugli X-Perp si
        guarda l'intera famiglia: il contratto operato puo' essere cambiato per
        rollover, ma la chiusura riguarda comunque quella posizione."""
        ch = self._ws_channel()
        if ch is None:
            return None
        try:
            if self.xperp:
                _b = xnorm(symbol)
                _fam = (_b[:-3] + "-USD") if _b.endswith("USD") else _b
                _tutte = [t for t in (ch.chiusa_da(i) for i in list(ch._chiuse)
                                      if _inst_in_family(i, _fam)) if t]
                return min(_tutte) if _tutte else None
            return ch.chiusa_da(to_inst(symbol))
        except Exception as e:
            # e se qualcosa va storto lo si DICE: un None silenzioso qui significa
            # "posizione ancora aperta" per chi chiama, ed e' la bugia peggiore.
            log.warning("OKX %s: evento di chiusura non leggibile (%s) — la posizione "
                        "restera' aperta fino al controllo successivo",
                        symbol, str(e)[:120])
            return None

    def ws_status(self) -> dict:
        """Stato del canale privato per il footer/diagnostica. `source` dice da dove
        arriverebbe ADESSO una lettura di posizione: e' l'informazione che serve
        davvero quando un numero non torna."""
        ch = self._ws_channel()
        if ch is None:
            return {"enabled": False, "source": "rest",
                    "detail": "canale privato spento o non disponibile"}
        st = ch.status()
        st["enabled"] = True
        st["source"] = "ws" if ch.positions_rows(self._inst_type()) is not None else "rest"
        return st

    # ---------- interfaccia broker ----------
    def verify_credentials(self) -> tuple:
        """Ritorna (ok, msg, rejected) come gli altri adapter. `rejected` = chiave
        sicuramente sbagliata (auth negata) vs errore temporaneo (rete): evita di
        marcare come invalida una chiave buona solo perche' la rete e' andata giu'."""
        resp = self._request("GET", "/api/v5/account/balance", params={"ccy": "USDT"})
        if self._ok(resp):
            return True, None, False
        code = str(resp.get("code", ""))
        msg = resp.get("msg") or "chiave rifiutata"
        # 50111 firma errata, 50102 timestamp, 50113 passphrase, 50100/50105 key: auth
        _auth_codes = ("50100", "50101", "50102", "50103", "50104", "50105",
                       "50111", "50113")
        rejected = code in _auth_codes
        return False, f"{code}: {msg}", rejected

    def get_available_balance(self):
        """Disponibile del conto unificato nella valuta di margine del modo (USDT sul
        globale, USD/USDC/USDG in X-Perps)."""
        d = None
        ch = self._ws_channel()
        if ch is not None:
            try:
                d = ch.account_row()
            except Exception:
                d = None
        if d is None:
            _prm = None if self.xperp else {"ccy": "USDT"}
            resp = self._request("GET", "/api/v5/account/balance", params=_prm)
            if not self._ok(resp):
                return None
            d = self._first(resp)
        _ccys = ("USD", "USDC", "USDG") if self.xperp else ("USDT",)
        _tot = 0.0
        _trovata = False
        for det in (d.get("details") or []):
            if (det.get("ccy") or "").upper() in _ccys:
                _trovata = True
                _tot += BrokerSaldo.disponibile(det)
        if _trovata:
            return _tot
        # ultima spiaggia: equity totale
        v = _f(d.get("totalEq"))
        if v:
            log.warning("OKX saldo: uso totalEq=%s (dettaglio USDT assente)", v)
        return v or None

    def _pos_mode(self) -> str:
        """Modalita' posizione del CONTO: 'net_mode' (one-way, default OKX) o
        'long_short_mode' (hedge). Cache per broker: cambia solo se l'utente la cambia
        sull'exchange."""
        pm = getattr(self, "_pos_mode_cache", None)
        if pm:
            return pm
        try:
            resp = self._request("GET", "/api/v5/account/config")
            pm = (self._first(resp).get("posMode") or "net_mode")
        except Exception:
            pm = "net_mode"
        self._pos_mode_cache = pm
        return pm

    def _td_mode(self) -> str:
        """modalita' di margine da usare negli ordini (tdMode/mgnMode)."""
        tm = getattr(self, "_td_mode_cache", None)
        if tm:
            return tm
        tm = "isolated"
        try:
            resp = self._request("GET", "/api/v5/account/config")
            d = self._first(resp)
            acct_lv = str(d.get("acctLv") or "")
            if acct_lv in ("3", "4"):
                tm = "cross"
        except Exception:
            tm = "isolated"      # fallback = comportamento storico
        self._td_mode_cache = tm
        return tm

    def set_leverage(self, symbol: str, leverage, hold_side: str = None) -> bool:
        """Imposta la leva ISOLATED sul perpetuo, rispettando la modalita' del conto."""
        self._lev_error = None
        try:
            inst = self._inst(symbol)
        except RuntimeError as e:
            self._lev_error = str(e)[:120]
            return False
        lev = str(int(float(leverage)))
        if self._pos_mode() == "long_short_mode":
            _failed = []
            for ps in ("long", "short"):
                body = {"instId": inst, "lever": lev,
                        "mgnMode": self._td_mode(), "posSide": ps}
                resp = self._request("POST", "/api/v5/account/set-leverage", body=body)
                if not self._ok(resp):
                    _failed.append(f"{ps}: {resp.get('code')} "
                                   f"{str(resp.get('msg'))[:40]}")
            if _failed:
                self._lev_error = ("leva impostata solo in parte — "
                                   + "; ".join(_failed))
                xlog.warning("OKX %s: set-leverage PARZIALE in hedge (%s): trattato "
                             "come fallimento", symbol, "; ".join(_failed))
                return False
            return True
        body = {"instId": inst, "lever": lev, "mgnMode": self._td_mode()}
        resp = self._request("POST", "/api/v5/account/set-leverage", body=body)
        if self._ok(resp):
            return True
        self._lev_error = f"{resp.get('code')} {str(resp.get('msg'))[:60]}"
        # ripiego: se il conto e' in hedge ma la config non era leggibile
        if "posside" in str(resp.get("msg", "")).lower():
            self._pos_mode_cache = "long_short_mode"
            return self.set_leverage(symbol, leverage, hold_side)
        return False

    def effective_leverage(self, symbol: str, hold_side: str = None):
        pos = self.get_position(symbol)
        return pos.get("leverage") if pos else None

    def _ctval(self, symbol: str) -> float:
        """Valore di 1 contratto (in coin) per il perpetuo."""
        try:
            rules = self._rules(symbol)
            cv = float((rules or {}).get("contract_val") or 0)
        except Exception as e:
            cv = 0.0
            log.warning("OKX %s: valore di contratto non leggibile (%s)",
                        symbol, str(e)[:110])
        if cv > 0:
            return cv
        log.warning("OKX %s: valore di contratto NON RISOLTO — la conversione "
                    "moneta/contratti non e' misurabile per questo symbol", symbol)
        return 1.0

    def asset_class(self, symbol: str):
        """        None significa "non lo so", non "va bene": chi filtra deve decidere cosa farne,
        e la scelta presa a monte e' di NON escludere su un dato mancante — un simbolo
        legittimo bloccato da una lettura fallita e' un danno silenzioso."""
        try:
            e = (self._xperp_map_acct() or {}).get(xnorm(symbol)) or {}
            _c = e.get("inst_category")
            if not _c:
                return None
            return {"1": "crypto", "3": "equity"}.get(str(_c), "other")
        except Exception:
            return None

    def pos_limit(self, symbol: str):
        """        None = non disponibile. Chi filtra NON deve escludere su None."""
        try:
            return ((self._xperp_map_acct() or {}).get(xnorm(symbol)) or {}).get("pos_limit_amt")
        except Exception:
            return None

    def _ctval_verificato(self, symbol: str) -> float:
        """Valore di contratto, oppure eccezione. Per chi manda ORDINI."""
        cv = 0.0
        if self.xperp:
            try:
                _e = (self._xperp_map_acct() or {}).get(xnorm(symbol)) or {}
                cv = _f(_e.get("contract_val"))
            except Exception:
                cv = 0.0
        if cv <= 0:
            try:
                rules = self._rules(symbol)
                cv = _f((rules or {}).get("contract_val"))
            except Exception as e:
                raise RuntimeError(
                    f"OKX {symbol}: valore di contratto non leggibile ({str(e)[:80]}) "
                    f"— ordine NON inviato: la quantita' in contratti non e' calcolabile")
        if cv > 0:
            return cv
        raise RuntimeError(
            f"OKX {symbol}: il listino non dichiara il valore di contratto — ordine "
            f"NON inviato. Mandare una size calcolata con un fattore ipotizzato "
            f"significa operare una quantita' diversa da quella decisa.")

    def _ctval_inst(self, inst: str):
        """        Ritorna None se il contratto non e' risolvibile: chi chiama deve trattarlo come
        "non misurabile" e degradare in modo esplicito, non ripiegare su 1.0."""
        if not inst:
            return None
        _key = (self.base, int(bool(self.demo)), inst)
        try:
            for e in (self._xperp_map_acct() or {}).values():
                if e.get("instId") == inst:
                    _cv = _f(e.get("contract_val")) or None
                    if _cv:
                        _inst_ctval_cache[_key] = (time.time(), _cv)
                        return _cv
        except Exception:
            pass
        hit = _inst_ctval_cache.get(_key)
        if hit and time.time() - hit[0] < _INSTR_TTL:
            return hit[1]
        # contratto NON attivo (scaduto o in rollover): si interroga il listino sullo
        # STESSO canale del conto (regola F21: ogni identificatore va risolto dal
        # listino del canale che lo usera').
        try:
            resp = self._request("GET", "/api/v5/public/instruments",
                                 params={"instType": "FUTURES", "instId": inst})
            if self._ok(resp):
                d = self._first(resp)
                _cv = _f(d.get("ctVal")) or None
                if _cv:
                    _inst_ctval_cache[_key] = (time.time(), _cv)
                    return _cv
        except Exception:
            pass
        xlog.warning("OKX: ctVal non risolvibile per %s — le quantita' di quel "
                     "contratto restano NON misurate (nessun ripiego a 1.0)", inst)
        return None

    def market_order(self, symbol: str, side: str, qty: float,
                     reduce_only: bool = False, hedge: bool = False,
                     client_id: str = None) -> dict:
        """Ordine a mercato. qty in MONETA (coin); qui si converte in CONTRATTI OKX
        (sz = qty / ctVal), arrotondando allo step di lotto. side: 'buy'|'sell'."""
        inst = self._inst(symbol)
        pos_side = "long" if side.lower() == "buy" else "short"
        if reduce_only:
            pos_side = "short" if side.lower() == "buy" else "long"
        _cv = self._ctval_verificato(symbol)
        _contracts = float(qty) / _cv
        try:
            _rules = self._rules(symbol) or {}
            _step = float(_rules.get("qty_step") or 0)
            if _step > 0:
                import math as _m
                _contracts = round(_m.floor(_contracts / _step + 1e-9) * _step, 8)
            _minq = float(_rules.get("min_qty") or 0)
            if _minq > 0 and _contracts < _minq:
                if reduce_only:
                    raise RuntimeError(
                        f"OKX {symbol}: residuo da chiudere ({_contracts:g} contratti) "
                        f"sotto il lotto minimo ({_minq:g}): non si puo' chiudere di "
                        f"piu' per rispettare il lotto. Residuo da gestire a mano.")
                raise RuntimeError(
                    f"OKX {symbol}: size richiesta {_contracts:g} contratti sotto il "
                    f"minimo del symbol ({_minq:g}). NON viene alzata: la size la decide "
                    f"il sizing sul rischio, non il lotto minimo dell'exchange.")
        except RuntimeError:
            raise
        except Exception:
            pass
        body = {
            "instId": inst, "tdMode": self._td_mode(), "side": side.lower(),
            "ordType": "market", "sz": _fmt(_contracts),
            # identificativo nostro: permette di ritrovare l'ordine se la risposta si perde
            "clOrdId": client_id or uuid.uuid4().hex,
        }
        _hedge = hedge or self._pos_mode() == "long_short_mode"
        if _hedge:
            body["posSide"] = pos_side
        if reduce_only and not _hedge:
            body["reduceOnly"] = "true"
        # lo specchio di questo contratto e' sospeso PRIMA di mandare l'ordine: se lo
        # marcassimo dopo la risposta, una lettura fatta nel frattempo servirebbe lo
        # stato pre-ordine come se fosse quello corrente.
        self._ws_mark_dirty(inst)
        resp = self._request("POST", "/api/v5/trade/order", body=body)
        d = self._first(resp)
        if not self._ok(resp) or str(d.get("sCode", "0")) != "0":
            _msg = d.get("sMsg") or resp.get("msg") or resp.get("code")
            _codice = str(d.get("sCode") or resp.get("code"))
            if _codice not in _ESITO_IGNOTO:
                raise RuntimeError(f"OKX {symbol}: ordine rifiutato ({_msg})")
            _esito, d = self._cerca_ordine(inst, body["clOrdId"])
            if _esito == "assente":
                raise RuntimeError(f"OKX {symbol}: ordine non arrivato all'exchange ({_msg})")
            if _esito == "ignoto":
                raise OrdineIncerto(f"OKX {symbol}: esito dell'ordine sconosciuto ({_msg})",
                                    body["clOrdId"])
            xlog.warning("OKX    %s: risposta persa (%s) ma ordine trovato con clOrdId, "
                         "si prosegue", inst, _msg)
        oid = d.get("ordId")
        self._fill_letto, self._fill_stato = True, ""
        px, filled_contracts, fee = self._fill_details(inst, oid)
        if self._fill_stato in ("live", "partially_filled") and (filled_contracts or 0) > 0:
            # riempito in parte e ancora vivo: si annulla il resto e si rilegge la size finale
            self._request("POST", "/api/v5/trade/cancel-order",
                          body={"instId": inst, "ordId": oid})
            _p2, _q2, _f2 = self._fill_details(inst, oid)
            if _q2 and _q2 >= filled_contracts:
                px, filled_contracts, fee = _p2 or px, _q2, _f2
        if filled_contracts is None or filled_contracts <= 0:
            # ordine non (ancora) eseguito: tenta l'annullamento e riconferma una volta
            try:
                self._request("POST", "/api/v5/trade/cancel-order",
                              body={"instId": inst, "ordId": oid})
            except Exception:
                pass
            px2, fc2, fee2 = self._fill_details(inst, oid)   # fill arrivato nel frattempo?
            if fc2 and fc2 > 0:
                px, filled_contracts, fee = px2, fc2, fee2
            elif not self._fill_letto:
                raise OrdineIncerto(f"OKX {symbol}: ordine {oid} inviato ma non rileggibile, "
                                    f"esito sconosciuto", body["clOrdId"])
            else:
                raise _EmptyBook(
                    f"OKX {symbol}: ordine non eseguito (0 riempito, ordId {oid}): il "
                    f"market non ha trovato liquidita' e resta pendente/annullato. "
                    + ("LA POSIZIONE RESTA APERTA: chiusura non riuscita, il book non ha "
                       "controparte. Prova un limit sul miglior bid/ask, o a pezzi."
                       if reduce_only else "Nessuna posizione aperta."))
        filled_coin = round(filled_contracts * _cv, 10)
        _estimated = px is None
        if px is None:
            try:
                px = self.last_price(symbol) or None
            except Exception:
                px = None
        # contratto del fill IDENTICO a Bybit/Bitget: {price, qty, fee, order_id, paper}
        return {"price": px, "qty": filled_coin,
                "fee": fee, "order_id": oid, "paper": False, "estimated": _estimated}

    def _cerca_ordine(self, inst: str, client_id: str, tentativi: int = 5):
        """Cerca un ordine dal nostro identificativo.
        ("trovato", dati) | ("assente", {}) se l'exchange dice piu' volte che non esiste |
        ("ignoto", {}) se non si riesce a saperlo."""
        assenze = 0
        for _a in range(tentativi):
            if _a:
                time.sleep(min(0.4 * _a, 1.2))
            resp = self._request("GET", "/api/v5/trade/order",
                                 params={"instId": inst, "clOrdId": client_id})
            d = self._first(resp)
            if self._ok(resp) and d.get("ordId"):
                return "trovato", d
            if str(resp.get("code")) in _ORDINE_INESISTENTE:
                assenze += 1
                if assenze >= 3:
                    return "assente", {}
        return "ignoto", {}

    def stato_ordine(self, symbol: str, client_id: str) -> dict | None:
        """Esito di un ordine d'apertura rimasto in sospeso. None = ancora sconosciuto."""
        inst = self._inst(symbol)
        esito, d = self._cerca_ordine(inst, client_id)
        if esito == "assente":
            return {"stato": "assente"}
        if esito != "trovato":
            return None
        if (d.get("state") or "") in ("live", "partially_filled"):
            self._request("POST", "/api/v5/trade/cancel-order",
                          body={"instId": inst, "ordId": d.get("ordId")})
            return None               # si rilegge al giro dopo, a stato finale
        contratti = _f(d.get("accFillSz"))
        if contratti <= 0:
            return {"stato": "assente"}
        prezzo = _f(d.get("avgPx"))
        if not prezzo:
            return None
        return {"stato": "eseguito", "price": prezzo, "fee": abs(_f(d.get("fee"))),
                "qty": round(contratti * self._ctval_verificato(symbol), 10),
                "order_id": d.get("ordId")}

    def _fill_details(self, inst: str, order_id: str):
        """Prezzo medio, qty eseguita e fee reali dall'ordine."""
        _last = (None, None, 0.0)
        self._fill_letto = False      # diventa True alla prima lettura riuscita
        for _a in range(5):
            if _a:
                time.sleep(min(0.3 * _a, 1.0))
            resp = self._request("GET", "/api/v5/trade/order",
                                 params={"instId": inst, "ordId": order_id})
            d = self._first(resp)
            _acc = _f(d.get("accFillSz")) if d else 0.0
            _state = (d.get("state") or "") if d else ""
            if d:
                self._fill_letto, self._fill_stato = True, _state
            if d and _acc > 0:
                _last = (_f(d.get("avgPx")) or None, _acc, abs(_f(d.get("fee"))))
                if _state in ("live", "partially_filled"):
                    continue          # size non definitiva: si aspetta lo stato finale
                return _last
            if _state in ("canceled", "mmp_canceled") and _acc <= 0:
                return (None, 0.0, 0.0)     # annullato senza fill: inutile ritentare
        return _last

    def get_position(self, symbol: str):
        try:
            _all, _src = self._positions_raw(symbol=symbol)
        except RuntimeError as e:
            raise RuntimeError(f"OKX {symbol}: {e}")
        if self.xperp:
            _fam = self._family(symbol)
            _rows = [pp for pp in _all
                     if pp and _inst_in_family(pp.get("instId"), _fam)]
        else:
            _inst = to_inst(symbol)
            _rows = [pp for pp in _all if pp and pp.get("instId") == _inst]
        resp = {"code": "0", "data": _rows}
        _legs = []
        for pp in (resp.get("data") or []):
            if not pp:
                continue
            sz = _f(pp.get("pos"))
            if sz == 0:
                continue
            _ps = pp.get("posSide")
            if _ps in ("long", "short"):
                _side = _ps
            else:
                _side = "long" if sz > 0 else "short"      # net mode
            _inst_i = pp.get("instId")
            _cv = self._ctval_inst(_inst_i) if self.xperp else None
            if not _cv:
                _cv = self._ctval(symbol) if self.xperp else 1.0
            _legs.append({"row": pp, "side": _side, "qty": abs(sz) * _cv,
                          "entry": _f(pp.get("avgPx")), "inst": _inst_i,
                          "contracts": abs(sz)})
        if not _legs:
            return None
        _sides = {l["side"] for l in _legs}
        if len(_sides) > 1:
            raise RuntimeError(
                f"OKX {symbol}: la famiglia ha posizioni su lati OPPOSTI "
                f"({', '.join(sorted(_sides))}) su {len(_legs)} contratti "
                f"({', '.join(str(l['inst']) for l in _legs)}): non aggregabili, "
                f"stato non interpretabile senza inventare numeri")
        _tot = sum(l["qty"] for l in _legs)
        if _tot <= 0:
            return None
        # entry medio PONDERATO. Se una gamba non ha avgPx non si puo' pesare: si
        # dichiara e si sale, invece di far passare una media parziale per l'entry.
        if any(not l["entry"] for l in _legs):
            raise RuntimeError(f"OKX {symbol}: una gamba della famiglia non espone "
                               f"avgPx: entry aggregato non calcolabile")
        _entry = sum(l["qty"] * l["entry"] for l in _legs) / _tot
        _rows_l = [l["row"] for l in _legs]

        def _sum(*keys):
            t = 0.0
            for r in _rows_l:
                for k in keys:
                    v = _f(r.get(k))
                    if v:
                        t += v
                        break
            return t

        def _same(key):
            """Il valore se tutte le gambe concordano, altrimenti None: leva,
            liquidazione e mark di scadenze diverse NON si mediano."""
            vals = {round(_f(r.get(key)), 8) for r in _rows_l}
            return vals.pop() if len(vals) == 1 else None

        _dom = max(_legs, key=lambda l: l["qty"])["row"]     # gamba dominante
        _ctimes = [int(_f(r.get("cTime")) or 0) for r in _rows_l if _f(r.get("cTime"))]
        if len(_legs) > 1:
            xlog.warning("OKX %s: %s contratti aperti nella stessa famiglia (%s) — "
                         "aggregati: qty %.10g, entry medio ponderato %.10g",
                         symbol, len(_legs),
                         ", ".join(str(l["inst"]) for l in _legs), _tot, _entry)
        return {
            "side": _legs[0]["side"],
            "qty": _tot,
            "entry_price": _entry,
            "margin": _sum("margin", "imr"),
            "upnl": _sum("upl"),
            "liq_price": _same("liqPx"),      # None se le gambe divergono
            "leverage": _same("lever"),
            "mark_price": _same("markPx") or _f(_dom.get("markPx")),
            "margin_mode": _dom.get("mgnMode"),
            "open_time": min(_ctimes) if _ctimes else None,
            "pos_id": ",".join(str(r.get("posId") or "") for r in _rows_l) or None,
            "legs": len(_legs),
            "legs_detail": [{"inst": l["inst"], "contracts": l["contracts"],
                             "side": l["side"], "qty": l["qty"]} for l in _legs],
            "source": _src,
        }

    def get_all_positions(self) -> list | None:
        """Tutti i symbol con posizione aperta (per la riconciliazione orfani)."""
        try:
            _all, _src = self._positions_raw()
        except RuntimeError as e:
            log.warning("OKX: elenco posizioni non leggibile: %s", str(e)[:120])
            return None      # F10: "non ho potuto chiedere" non e' "non c'e' niente"
        resp = {"code": "0", "data": _all}
        out = []
        for pp in (resp.get("data") or []):
            if pp and _f(pp.get("pos")) != 0:
                inst = pp.get("instId")
                if not inst:
                    continue
                _s = self._sym_from_inst(inst)
                if _s and _s not in out:
                    out.append(_s)
        return out

    def get_strategy_orders(self, symbol: str):
        """TP/SL 'algo' pendenti sul symbol (per verificare che lo stop esista davvero)."""
        _params_base = ({"instType": "FUTURES"} if self.xperp
                        else {"instId": self._inst(symbol)})
        def _fetch(ordtype):
            p = dict(_params_base); p["ordType"] = ordtype
            r = self._request("GET", "/api/v5/trade/orders-algo-pending", params=p)
            if not self._ok(r):
                return None
            rows = r.get("data") or []
            if self.xperp:
                _fam = self._family(symbol)
                rows = [x for x in rows
                        if _inst_in_family(x.get("instId"), _fam)]
            return rows
        oco = _fetch("oco")
        cond = _fetch("conditional")
        if oco is None and cond is None:
            return None                       # F10: "non ho potuto chiedere" != "non c'e'"
        return (oco or []) + (cond or [])

    def closed_by(self, symbol: str, since_ms: int = 0):
        """CHI ha chiuso la posizione: "sl", "tp" o None se non si sa.

        Non e' un'etichetta e basta: quella parola viene riletta per decidere se far
        scattare il COOLDOWN dopo stop-loss. Chiamando "TP" un trailing stop, il
        cooldown non parte."""
        _prm = {"ordType": "oco", "state": "effective"}
        if self.xperp:
            _prm["instType"] = "FUTURES"
        else:
            _prm["instId"] = self._inst(symbol)
        _out = None
        for _ot in ("oco", "conditional"):
            _p = dict(_prm); _p["ordType"] = _ot
            try:
                r = self._request("GET", "/api/v5/trade/orders-algo-history", params=_p)
            except Exception as e:
                log.warning("OKX %s: storico algo non leggibile: %s", symbol, str(e)[:110])
                continue
            if not self._ok(r):
                continue
            _fam = self._family(symbol) if self.xperp else None
            for _x in (r.get("data") or []):
                if _fam and not _inst_in_family(_x.get("instId"), _fam):
                    continue
                if since_ms and _f(_x.get("uTime")) < since_ms:
                    continue
                if (_x.get("state") or "") != "effective":
                    continue            # non e' scattato: non dice niente su questa uscita
                _as = (_x.get("actualSide") or "").lower()
                if _as in ("sl", "tp"):
                    # il piu' recente vince: `uTime` e' dell'exchange
                    if _out is None or _f(_x.get("uTime")) > _out[1]:
                        _out = (_as, _f(_x.get("uTime")))
        return _out[0] if _out else None

    def allinea_stop(self, symbol: str, prezzo: float, side: str, is_tp: bool = False):
        """A quale prezzo finira' DAVVERO questo stop, una volta allineato al tick."""
        try:
            from engine.exchange import quantize_stop
            _r = self._rules(symbol)
            return quantize_stop(prezzo, _r, side, is_tp=is_tp) if _r else prezzo
        except Exception:
            return prezzo

    def stop_levels(self, symbol: str):
        """Livelli di stop REALMENTE presenti sull'exchange, o None se non si sa.

        Non e' solo estetica: la classificazione di una chiusura come SL o TP confronta
        il prezzo reale con questi livelli. Se sono i nostri, una chiusura al limite puo'
        essere etichettata al contrario, e da quell'etichetta dipende il cooldown dopo
        stop-loss.

        Ritorna {"stop_loss": x|None, "take_profit": y|None} oppure **None** se la
        lettura non e' riuscita. None significa "non lo so" e chi chiama NON deve
        toccare quello che ha (F10); un dizionario con valori None significa invece
        "verificato: sull'exchange quel livello non c'e'"."""
        try:
            rows = self.get_strategy_orders(symbol)
        except Exception as e:
            log.warning("OKX %s: livelli di stop non leggibili: %s", symbol, str(e)[:120])
            return None
        if rows is None:
            return None                    # non ho potuto chiedere: non so, non invento
        _ordinate = sorted(rows, key=lambda r: _f(r.get("cTime")), reverse=True)
        _sl = _tp = None
        for r in _ordinate:
            if _sl is None and _f(r.get("slTriggerPx")) > 0:
                _sl = _f(r.get("slTriggerPx"))
            if _tp is None and _f(r.get("tpTriggerPx")) > 0:
                _tp = _f(r.get("tpTriggerPx"))
            if _sl is not None and _tp is not None:
                break
        return {"stop_loss": _sl, "take_profit": _tp}

    def set_trading_stop(self, symbol: str, stop_loss=None, take_profit=None, pos_side=None):
        """SL/TP nativi come ordine algo OCO legato alla posizione. Su OKX si usa
        /trade/order-algo con ordType=oco (o conditional se manca un lato). Prezzi
        allineati al tick. Se rifiutato, SOLLEVA: il manager notifica e ritenta."""
        if not stop_loss and not take_profit:
            return
        inst = self._inst(symbol)
        side = pos_side
        if not side:
            for _a in range(3):
                pos = self.get_position(symbol)
                if pos:
                    side = pos["side"]
                    break
                time.sleep(0.4 * (_a + 1))
            if not side:
                raise RuntimeError(f"OKX {symbol}: posizione non ancora visibile, "
                                   f"SL/TP non impostati")
        # direzione di CHIUSURA
        # size in CONTRATTI: gli esempi reali funzionanti (freqtrade/ccxt) usano `sz`,
        # non `closeFraction`. Serve la size della posizione -> la leggo e converto.
        close_side = "sell" if side == "long" else "buy"
        _sz_contracts = None
        _pos_mgn = None
        _targets = None
        try:
            _pos = self.get_position(symbol)
            if _pos and _pos.get("qty"):
                _legs_d = _pos.get("legs_detail") or []
                if not _legs_d:
                    _cv = self._ctval(symbol)
                    _legs_d = [{"inst": inst,
                                "contracts": (float(_pos["qty"]) / _cv) if _cv
                                             else float(_pos["qty"])}]

                def _align(c, is_active):
                    c = round(float(c), 8)
                    if not is_active:
                        return c        # gamba non attiva: niente regole, size dell'exchange
                    try:
                        _st = float((self._rules(symbol) or {}).get("qty_step") or 0)
                        if _st > 0:
                            import math as _m
                            return round(_m.floor(c / _st + 1e-9) * _st, 8)
                    except Exception:
                        pass
                    return c

                _targets = []
                for _l in _legs_d:
                    _c = _align(_l.get("contracts") or 0, _l.get("inst") == inst)
                    if _c > 0:
                        _targets.append((_l.get("inst") or inst, _c))
                if len(_targets) > 1:
                    xlog.warning("OKX %s: stop nativi piazzati PER GAMBA su %s contratti "
                                 "(%s) — in rollover la gamba vecchia restava SCOPERTA",
                                 symbol, len(_targets),
                                 ", ".join(f"{i}:{c:g}" for i, c in _targets))
                _sz_contracts = _targets[0][1] if _targets else None
            if _pos and _pos.get("margin_mode") in ("isolated", "cross"):
                _pos_mgn = _pos["margin_mode"]
        except Exception:
            _sz_contracts = None
        _old_algos = []
        try:
            _old_algos = [{"algoId": x.get("algoId"), "instId": x.get("instId")}
                          for x in (self.get_strategy_orders(symbol) or [])
                          if x.get("algoId") and x.get("instId")][:10]
        except Exception:
            _old_algos = []
        rules = None
        try:
            rules = self._rules(symbol)
        except Exception:
            rules = None
        from engine.exchange import quantize_stop
        if stop_loss and rules:
            stop_loss = quantize_stop(stop_loss, rules, side, is_tp=False)
        if take_profit and rules:
            take_profit = quantize_stop(take_profit, rules, side, is_tp=True)
        body = {
            "instId": inst, "tdMode": _pos_mgn or self._td_mode(), "side": close_side,
            "reduceOnly": "true",
        }
        if _sz_contracts:
            body["sz"] = _fmt(_sz_contracts)
        else:
            body["closeFraction"] = "1"        # ripiego: chiudi tutta la posizione
        if self._pos_mode() == "long_short_mode" and side:
            body["posSide"] = side
        if stop_loss and take_profit:
            body["ordType"] = "oco"
            body["slTriggerPx"] = _fmt(stop_loss); body["slOrdPx"] = "-1"   # -1 = mercato
            body["slTriggerPxType"] = "mark"
            body["tpTriggerPx"] = _fmt(take_profit); body["tpOrdPx"] = "-1"
            body["tpTriggerPxType"] = "last"   # TP sul LAST (si incassa dove si scambia davvero)
        elif stop_loss:
            body["ordType"] = "conditional"
            body["slTriggerPx"] = _fmt(stop_loss); body["slOrdPx"] = "-1"
            body["slTriggerPxType"] = "mark"
        else:
            body["ordType"] = "conditional"
            body["tpTriggerPx"] = _fmt(take_profit); body["tpOrdPx"] = "-1"
            body["tpTriggerPxType"] = "last"
        _plan = _targets if _targets else [(inst, _sz_contracts)]
        _bodies = []
        for _inst_i, _sz_i in _plan:
            _b = dict(body)
            _b["instId"] = _inst_i
            if _sz_i:
                _b["sz"] = _fmt(_sz_i)
                _b.pop("closeFraction", None)
            _bodies.append(_b)
        last_err = None
        _new_algos = []
        for _a in range(5):
            if _a:
                time.sleep(0.5 * (2 ** (_a - 1)))
                try:
                    if _new_algos:
                        self._request("POST", "/api/v5/trade/cancel-algos",
                                      body=_new_algos[:10])
                except Exception:
                    pass
                _new_algos = []
            resp = None
            _placed = 0
            for _b in _bodies:
                resp = self._request("POST", "/api/v5/trade/order-algo", body=_b)
                _dd = self._first(resp)
                if _dd.get("algoId"):
                    _new_algos.append({"algoId": _dd.get("algoId"),
                                       "instId": _b.get("instId")})
                if not (self._ok(resp) and str(_dd.get("sCode", "0")) == "0"):
                    if _placed:
                        xlog.warning("OKX %s: stop piazzato su %s/%s gambe, la %sa ha "
                                     "fallito — ripulisco e ritento il gruppo",
                                     symbol, _placed, len(_bodies), _placed + 1)
                    break          # una gamba fallita = si ritenta il gruppo
                _placed += 1
            d = self._first(resp)
            if self._ok(resp) and str(d.get("sCode", "0")) == "0":
                # verifica: lo stop deve risultare fra gli algo pendenti
                chk = self.get_strategy_orders(symbol)
                if chk is None:
                    log.warning("OKX %s: SL/TP accettati ma verifica non possibile (rete)",
                                symbol)
                    return
                if len(chk) == 0:
                    raise RuntimeError(f"OKX {symbol}: SL/TP accettati ma NON risultano "
                                       f"fra gli ordini algo pendenti")
                _stale = [a for a in _old_algos
                          if a.get("algoId") not in {n.get("algoId") for n in _new_algos}]
                if _stale:
                    try:
                        self._request("POST", "/api/v5/trade/cancel-algos", body=_stale)
                        xlog.info("OKX %s: stop nuovo attivo, cancellati %s algo "
                                  "precedenti", symbol, len(_stale))
                    except Exception:
                        xlog.warning("OKX %s: stop nuovo attivo ma la cancellazione dei "
                                     "%s precedenti e' fallita — possibili livelli "
                                     "doppi sull'app", symbol, len(_stale))
                return
            last_err = f"{d.get('sCode') or resp.get('code')} " \
                       f"{str(d.get('sMsg') or resp.get('msg'))[:60]}"
            if str(d.get("sCode") or "") in ("51302", "51303"):
                _mk = None
                try:
                    _mk = (self.get_position(symbol) or {}).get("mark_price")
                except Exception:
                    pass
                last_err += (f" | mark {_fmt(_mk)} vs SL {_fmt(stop_loss)} "
                             f"(pos {side}): livello GIA' superato dal mercato, "
                             f"lo stop nativo non e' piazzabile — chiudere, non ritentare"
                             if _mk else
                             " | livello gia' superato dal mercato (mark non letto)")
                xlog.warning("OKX %s: %s", symbol, last_err)
                raise RuntimeError(f"OKX {symbol}: SL/TP nativi RIFIUTATI ({last_err})")
            _le = last_err.lower()
            if ("no position" not in _le and "51169" not in last_err
                    and "51023" not in last_err and "doesn't exist" not in _le):
                break
        raise RuntimeError(f"OKX {symbol}: SL/TP nativi RIFIUTATI ({last_err})")

    def get_closed_pnl(self, symbol: str, limit: int = 20) -> list:
        """Storico chiusure:"""
        if self.xperp:
            resp = self._request("GET", "/api/v5/account/positions-history",
                                 params={"instType": self._inst_type(),
                                         "limit": min(int(limit or 20), 100)})
            _fam = self._family(symbol)
            _rows = [r for r in (resp.get("data") or [])
                     if r and _inst_in_family(r.get("instId"), _fam)]
            resp = {"code": "0", "data": _rows} if self._ok(resp) else resp
        else:
            inst = self._inst(symbol)
            resp = self._request("GET", "/api/v5/account/positions-history",
                                 params={"instType": self._inst_type(), "instId": inst,
                                         "limit": min(int(limit or 20), 100)})
        if not self._ok(resp):
            xlog.warning("OKX %s: storico chiusure NON leggibile (%s %s) — None, non "
                         "\"nessuna chiusura\"", symbol, resp.get("code"),
                         str(resp.get("msg"))[:60])
            return None
        out = []
        for r in (resp.get("data") or []):
            _net = r.get("realizedPnl")
            _pnl = _f(_net) if _net not in (None, "") else _f(r.get("pnl"))
            _cv = self._ctval_inst(r.get("instId")) if self.xperp else 1.0
            _qty = r.get("closeTotalPos")
            _dir = (r.get("direction") or "").lower()
            _open = r.get("openAvgPx")
            out.append({
                "updatedTime": int(r.get("uTime") or r.get("cTime") or 0),
                "createdTime": int(r.get("cTime") or 0),
                "closedPnl": _pnl,                       # NETTO (realizedPnl)
                "avgExitPrice": _f(r.get("closeAvgPx")),
                "fee": abs(_f(r.get("fee"))) if r.get("fee") not in (None, "") else None,
                "fundingFee": (_f(r.get("fundingFee"))
                               if r.get("fundingFee") not in (None, "") else None),
                "qty": (_f(_qty) * _cv) if (_qty not in (None, "") and _cv) else None,
                "side": _dir if _dir in ("long", "short") else None,
                "entryPrice": _f(_open) if _open not in (None, "") else None,
                "posId": str(r.get("posId") or "") or None,
                "instId": r.get("instId"),
            })
        return out

    def last_price(self, symbol: str) -> float | None:
        t = okx_ticker(symbol, base=self.base, network=self.network)
        v = _f(t.get("last")) or _f(t.get("markPx"))
        return v or None

    def probe_price_sources(self, symbol: str) -> dict:
        """Diagnostica: prezzo dal ticker pubblico del dominio della chiave."""
        t = okx_ticker(symbol, base=self.base, network=self.network)
        return {"ticker_last": _f(t.get("last")), "mark": _f(t.get("markPx"))}


def okx_inst_storico(symbol: str, network: str = "") -> tuple[str, str]:
    """(dominio, instId) del contratto REALE di `symbol` sulla rete data."""
    _net = (network or "").replace("demo", "mainnet")
    _b = base_for(_net) if _net else BASE
    if is_xperp_network(_net):
        _e = xperp_map(_b, False).get(xnorm(symbol))
        if not _e:
            raise ValueError(f"OKX X-Perp {symbol}: contratto non trovato sul listino "
                             f"reale di {_b}")
        return _b, _e["instId"]
    return _b, to_inst(symbol)


def okx_history(symbol: str, interval: str, total: int, network: str = "",
                throttle: float = 0.12) -> list:
    """Candele storiche [ts, o, h, l, c, v] in ordine CRONOLOGICO, paginate a ritroso.

    `/market/history-candles` da' al massimo 100 candele per richiesta, dalle piu'
    recenti, e `after=<ts>` chiede quelle PRECEDENTI a ts. Una pagina vuota o un codice
    d'errore fermano la paginazione: se lo storico e' piu' corto del richiesto lo si
    restituisce corto, e chi chiama lo vede dal numero di candele (nessun riempimento)."""
    _b, inst = okx_inst_storico(symbol, network)
    bar = okx_bar(interval)
    out, after = [], None
    total = max(1, int(total))
    while len(out) < total:
        params = {"instId": inst, "bar": bar, "limit": 100}
        if after:
            params["after"] = str(after)
        resp = _pub_get("/api/v5/market/history-candles", params, base=_b, demo=False)
        if str(resp.get("code")) != "0":
            if not out:
                raise RuntimeError(f"storico OKX {symbol} ({inst}, {bar}): code="
                                   f"{resp.get('code')} msg={str(resp.get('msg') or '')[:80]}")
            break
        rows = resp.get("data") or []
        batch = []
        for r in reversed(rows):                       # OKX: recenti prima -> si inverte
            try:
                batch.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                              float(r[4]), float(r[5])])
            except (TypeError, ValueError, IndexError):
                continue
        if not batch:
            break
        out = batch + out
        after = batch[0][0]
        if len(rows) < 100:
            break
        time.sleep(throttle)
    # niente doppioni ai bordi delle pagine, ordine garantito
    _vis, _pul = set(), []
    for k in sorted(out, key=lambda x: x[0]):
        if k[0] not in _vis:
            _vis.add(k[0]); _pul.append(k)
    return _pul[-total:]


def okx_funding_history(symbol: str, start_ms: int, end_ms: int,
                        network: str = "") -> list:
    """Funding storici [(ts_ms, rate)] cronologici."""
    _b, inst = okx_inst_storico(symbol, network)
    out, after = [], None
    for _ in range(40):
        params = {"instId": inst, "limit": 100}
        if after:
            params["after"] = str(after)
        resp = _pub_get("/api/v5/public/funding-rate-history", params, base=_b, demo=False)
        if str(resp.get("code")) != "0":
            raise RuntimeError(f"funding OKX {symbol} ({inst}): code={resp.get('code')}")
        rows = resp.get("data") or []
        batch = []
        for r in rows:
            try:
                _rate = r.get("realizedRate") or r.get("fundingRate")
                batch.append((int(r["fundingTime"]), float(_rate)))
            except (TypeError, ValueError, KeyError):
                continue
        if not batch:
            break
        out.extend(batch)
        _min = min(b[0] for b in batch)
        if _min <= start_ms or len(rows) < 100:
            break
        after = _min
        time.sleep(0.12)
    return sorted(f for f in set(out) if start_ms <= f[0] <= end_ms)
