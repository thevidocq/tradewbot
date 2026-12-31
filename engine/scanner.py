"""Market scanner per la modalità symbol automatica.

Costruisce l'universo dei candidati dai ticker Bybit:
- solo coppie USDT
- esclusi i leveraged token (3L/3S/2L/2S/UP/DOWN)
- ranking per turnover 24h (liquidità prima di tutto: mai aprire dove non c'è volume)
- cache 5 minuti

Il bot in modalità auto valuta la propria strategia su ogni candidato e apre
sul primo segnale valido in ordine di liquidità. Lo scanner SELEZIONA, non decide:
la decisione resta della strategia + risk engine + filtri.
"""
import json
import logging
import time
import threading
import urllib.request
import urllib.parse

from engine.exchange import MAINNET, TESTNET

log = logging.getLogger("scanner")

TTL = int(__import__("os").getenv("SCANNER_TTL_S", "120") or 120)
TTL_OKX = int(__import__("os").getenv("SCANNER_TTL_OKX_S", "30") or 30)
_cache = {}
_lock = threading.Lock()

EXCLUDE_SUFFIXES = ("3LUSDT", "3SUSDT", "2LUSDT", "2SUSDT", "UPUSDT", "DOWNUSDT")
MIN_TURNOVER_24H = 5_000_000  # USDT: sotto questa liquidità non si apre


def top_symbols(category: str = "linear", n: int = 10, testnet: bool = False,
                exchange: str = "bybit", network: str = None) -> list[dict]:
    """Top N per turnover DALLA RETE SU CUI SI OPERA: un bot su testnet deve ricevere
    solo symbol che esistono sul testnet, altrimenti ogni candidato fallisce le klines.
    Sul testnet i volumi sono finti: niente filtro turnover, solo esclusioni e ranking.
    Best-effort: lista vuota se API giù."""
    n = max(1, min(int(n or 30), 60))
    if exchange == "bitget":
        return _bitget_top_symbols(n, demo=(network == "demo"))
    if exchange == "okx":
        # OKX: il demo gira sul book reale, quindi il ranking pubblico e' lo stesso per
        # demo e mainnet. Nessun universo separato (a differenza del SUSDT di Bitget).
        from engine.exchange_okx import okx_top_symbols, okx_xperp_top, is_xperp_network
        _k_okx = ("okx", n, (network or "").lower())
        _now = time.time()
        with _lock:
            _hit = _cache.get(_k_okx)
            if _hit and _now - _hit[0] < TTL_OKX:
                return _hit[1]
        try:
            if is_xperp_network(network or ""):
                _out = okx_xperp_top(n, network=network or "")
                with _lock:
                    _cache[_k_okx] = (_now, _out)
                return _out
            _out = okx_top_symbols(n, network=network or "")
            with _lock:
                _cache[_k_okx] = (_now, _out)
            return _out
        except Exception as e:
            log.warning("scanner OKX non disponibile: %s", e)
            return []
    key = (category, n, testnet)
    nowt = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and nowt - hit[0] < TTL:
            return hit[1]
    base = TESTNET if testnet else MAINNET
    min_turnover = 0 if testnet else MIN_TURNOVER_24H
    try:
        qs = urllib.parse.urlencode({"category": category})
        req = urllib.request.Request(f"{base}/v5/market/tickers?{qs}",
                                     headers={"User-Agent": "cryptobot/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        out = []
        for t in data.get("result", {}).get("list", []):
            sym = t.get("symbol", "")
            if not sym.endswith("USDT") or any(sym.endswith(s) for s in EXCLUDE_SUFFIXES):
                continue
            turnover = float(t.get("turnover24h") or 0)
            if turnover < min_turnover:
                continue
            out.append({"symbol": sym, "turnover": turnover,
                        "price_24h_pct": float(t.get("price24hPcnt") or 0) * 100})
        out.sort(key=lambda x: -x["turnover"])
        out = out[:n]
        with _lock:
            _cache[key] = (nowt, out)
        return out
    except Exception as e:
        log.warning("scanner non disponibile: %s", e)
        with _lock:
            hit = _cache.get(key)
            return hit[1] if hit else []


def _bitget_top_symbols(n: int, demo: bool = True) -> list[dict]:
    """Top symbol Bitget per volume (stessa forma di top_symbols:"""
    from engine.exchange_bitget import bitget_tradable_symbols, is_dead_symbol, _pub_get
    # cache per (n, rete) come per Bybit (TTL 5 min): senza, OGNI tick di OGNI bot Bitget
    # riscaricava l'intero listino tickers. Con piu' bot in parallelo era un martellamento
    # inutile dell'API (e un rate-limit dietro l'angolo).
    ckey = ("bitget", n, bool(demo))
    nowt = time.time()
    with _lock:
        hit = _cache.get(ckey)
        if hit and nowt - hit[0] < TTL:
            return hit[1]
    try:
        data = _pub_get("/api/v2/mix/market/tickers",
                        {"productType": "USDT-FUTURES"}, demo=demo)
        if str(data.get("code")) != "00000":
            return []
        tradable = bitget_tradable_symbols(demo=demo)
        out = []
        for t in (data.get("data") or []):
            sym = t.get("symbol", "")
            if not sym.endswith("USDT") or any(sym.endswith(s) for s in EXCLUDE_SUFFIXES):
                continue
            if tradable is not None and sym not in tradable:
                continue          # non ordinabile su questo conto: non e' un candidato
            if is_dead_symbol(sym, demo=demo):
                continue          # gia' rifiutata dall'exchange su QUESTA rete
            def _vol(x):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return 0.0
            turnover = _vol(t.get("usdtVolume")) or _vol(t.get("quoteVolume"))
            if turnover < MIN_TURNOVER_24H:
                continue
            out.append({"symbol": sym, "turnover": turnover,
                        "price_24h_pct": float(t.get("change24h") or 0) * 100})
        out.sort(key=lambda x: -x["turnover"])
        out = out[:n]
        with _lock:
            _cache[ckey] = (nowt, out)
        return out
    except Exception as e:
        log.warning("scanner Bitget non disponibile: %s", e)
        return []
