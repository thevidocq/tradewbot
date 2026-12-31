"""1. VOLUME PROFILE — quanto si e' scambiato in ogni fascia di prezzo negli ultimi 7 o 30
   giorni. Sono scambi avvenuti: non si possono falsificare. Le fasce ad alto volume sono
   le zone dove il prezzo ha lavorato di piu' (supporti e resistenze). Dalle candele di
   BTC dell'exchange dell'utente (1h per 7 giorni, 4h per 30): il volume di ogni candela
   si distribuisce in parti uguali sulle fasce fra il suo minimo e il suo massimo.

2. ORDINI IN ATTESA VICINO AL PREZZO — i book pubblici di BTC su OKX (mercato globale),
   Bybit e Binance, sommati per fascia, separati per exchange. Un muro presente su tutti e
   tre e' piu' credibile di uno su uno solo (gli ordini grossi spesso sono finti). Le API
   pubbliche danno solo i livelli vicini al prezzo: la vista copre la fascia che TUTTI gli
   exchange letti coprono (copertura dichiarata), cosi' il confronto e' onesto. Quantita'
   in BTC (OKX la da' in contratti: si converte col ctVal).

Nessuna chiave, nessun account. Cache: profilo 15 minuti, book 60 secondi."""
import math
import time
import logging
import threading

import requests

log = logging.getLogger("livelli_btc")

FASCE_PROFILO = 24
FASCE_BOOK = 10                 # per lato
TTL_PROFILO = 900
TTL_BOOK = 60
TIMEOUT = 6
EXCHANGE = ("okx", "bybit", "binance")
_OKX = "https://www.okx.com"
_BYBIT = "https://api.bybit.com"
_BINANCE = "https://fapi.binance.com"

_lock = threading.Lock()
_cache_profilo = {}             # (exchange, rete, giorni) -> (ts, dato)
_cache_book = {"ts": 0, "dato": None}
_ctval = {"ts": 0, "v": None}


def passo_bello(x: float) -> float:
    """Il passo "rotondo" piu' vicino per difetto: 1, 2, 2.5, 5 x 10^n (fasce leggibili)."""
    if x <= 0:
        return 1.0
    e = 10 ** math.floor(math.log10(x))
    for m in (5, 2.5, 2, 1):
        if m * e <= x:
            return m * e
    return e


def _hlv(k):
    """(massimo, minimo, volume) di una candela, o None se illeggibile o incoerente."""
    try:
        h, lo, v = float(k[2]), float(k[3]), float(k[5])
    except (TypeError, ValueError, IndexError):
        return None
    return (h, lo, v) if h > 0 and lo > 0 and h >= lo and v >= 0 else None


def profilo(kl: list, fasce: int = FASCE_PROFILO) -> dict | None:
    """Volume profile dalle candele [ts, o, h, l, c, v]. Ogni candela distribuisce il suo
    volume in parti uguali sulle fasce tra minimo e massimo (una candela senza escursione
    lo mette tutto nella sua fascia). Il volume e' relativo (0-100 sulla fascia piu'
    piena): l'unita' dell'exchange (contratti) non serve."""
    righe = [r for r in (_hlv(k) for k in kl or []) if r]
    if len(righe) < 10:
        return None
    alto = max(r[0] for r in righe)
    basso = min(r[1] for r in righe)
    if alto <= basso:
        return None
    passo = passo_bello((alto - basso) / fasce)
    inizio = math.floor(basso / passo) * passo
    n = int(math.ceil((alto - inizio) / passo)) or 1
    vol = [0.0] * n
    for c_alto, c_basso, c_vol in righe:
        i0 = min(n - 1, int((c_basso - inizio) // passo))
        i1 = min(n - 1, int((c_alto - inizio) // passo))
        quota = c_vol / (i1 - i0 + 1)
        for j in range(i0, i1 + 1):
            vol[j] += quota
    massimo = max(vol) or 1.0
    return {"passo": passo,
            "fasce": [{"da": inizio + i * passo, "a": inizio + (i + 1) * passo,
                       "vol": vol[i] / massimo * 100} for i in range(n)]}


# --- book pubblici -------------------------------------------------------------------

def _num(lati):
    out = []
    for r in lati or []:
        try:
            p, q = float(r[0]), float(r[1])
        except (TypeError, ValueError, IndexError):
            continue
        if p > 0 and q > 0:
            out.append((p, q))
    return out


def _okx_ctval() -> float:
    if _ctval["v"] and time.time() - _ctval["ts"] < 86400:
        return _ctval["v"]
    try:
        r = requests.get(_OKX + "/api/v5/public/instruments",
                         params={"instType": "SWAP", "instId": "BTC-USDT-SWAP"}, timeout=TIMEOUT)
        v = float((r.json().get("data") or [{}])[0].get("ctVal") or 0)
        if v > 0:
            _ctval.update(ts=time.time(), v=v)
            return v
    except Exception:
        pass
    return _ctval["v"] or 0.01        # BTC-USDT-SWAP: 1 contratto = 0,01 BTC


def book_okx() -> dict:
    """OKX mercato globale, BTC-USDT-SWAP: fino a 5000 livelli (books-full), in contratti."""
    ct = _okx_ctval()
    try:
        r = requests.get(_OKX + "/api/v5/market/books-full",
                         params={"instId": "BTC-USDT-SWAP", "sz": 5000}, timeout=TIMEOUT)
        d = (r.json().get("data") or [{}])[0]
        if not d.get("bids") or not d.get("asks"):
            raise ValueError("books-full senza livelli")
    except Exception:
        r = requests.get(_OKX + "/api/v5/market/books",
                         params={"instId": "BTC-USDT-SWAP", "sz": 400}, timeout=TIMEOUT)
        d = (r.json().get("data") or [{}])[0]
    return {"bids": [(p, q * ct) for p, q in _num(d.get("bids"))],
            "asks": [(p, q * ct) for p, q in _num(d.get("asks"))]}


def book_bybit() -> dict:
    """fino a 500 livelli, quantita' in BTC."""
    r = requests.get(_BYBIT + "/v5/market/orderbook",
                     params={"category": "linear", "symbol": "BTCUSDT", "limit": 500}, timeout=TIMEOUT)
    d = r.json().get("result") or {}
    return {"bids": _num(d.get("b")), "asks": _num(d.get("a"))}


def book_binance() -> dict:
    """fino a 1000 livelli, quantita' in BTC."""
    r = requests.get(_BINANCE + "/fapi/v1/depth", params={"symbol": "BTCUSDT", "limit": 1000},
                     timeout=TIMEOUT)
    d = r.json() or {}
    return {"bids": _num(d.get("bids")), "asks": _num(d.get("asks"))}


LETTORI = {"okx": book_okx, "bybit": book_bybit, "binance": book_binance}


def leggi_book() -> tuple[dict, dict]:
    """I tre book in parallelo. Ritorna (book per exchange letto, stato per exchange).
    Un exchange che non risponde non ferma gli altri: e' segnato come non disponibile."""
    risultati, stato = {}, {}

    def uno(nome):
        try:
            b = LETTORI[nome]()
            if b["bids"] and b["asks"]:
                risultati[nome] = b
                stato[nome] = "ok"
            else:
                stato[nome] = "vuoto"
        except Exception as e:
            stato[nome] = "errore"
            log.info("livelli BTC: book %s non letto (%s)", nome, str(e)[:80])

    fili = [threading.Thread(target=uno, args=(n,), daemon=True) for n in EXCHANGE]
    for avvio in fili:
        avvio.start()
    for attesa in fili:
        attesa.join(TIMEOUT + 2)
    for n in EXCHANGE:
        stato.setdefault(n, "errore")
    return risultati, stato


def muri(books: dict, fasce: int = FASCE_BOOK) -> dict | None:
    """Ordini in attesa sommati per fascia di prezzo, separati per exchange.

    Prezzo di riferimento: la media dei prezzi medi (miglior acquisto + miglior vendita)
    degli exchange letti. Copertura: la distanza dal prezzo che OGNI exchange copre su
    ENTRAMBI i lati (la minima): oltre, un exchange non direbbe niente e la barra
    impilata confronterebbe mele con pere."""
    if not books:
        return None
    medi = [(max(px for px, _ in lib["bids"]) + min(px for px, _ in lib["asks"])) / 2
            for lib in books.values()]
    prezzo = sum(medi) / len(medi)
    copertura = min(min(prezzo - min(px for px, _ in lib["bids"]),
                        max(px for px, _ in lib["asks"]) - prezzo) for lib in books.values())
    if copertura <= 0:
        return None
    passo = passo_bello(copertura / fasce)
    n = max(1, int(copertura // passo))
    vuoto = lambda: {e: 0.0 for e in books}
    bid = [vuoto() for _ in range(n)]
    ask = [vuoto() for _ in range(n)]
    for e, libro in books.items():
        for px, q in libro["bids"]:
            ib = int((prezzo - px) // passo)
            if 0 <= ib < n:
                bid[ib][e] += q
        for px, q in libro["asks"]:
            ia = int((px - prezzo) // passo)
            if 0 <= ia < n:
                ask[ia][e] += q
    return {"prezzo": prezzo, "passo": passo, "copertura": n * passo,
            "copertura_pct": n * passo / prezzo * 100,
            "acquisti": [{"da": prezzo - (i + 1) * passo, "a": prezzo - i * passo, "btc": bid[i]}
                         for i in range(n)],
            "vendite": [{"da": prezzo + i * passo, "a": prezzo + (i + 1) * passo, "btc": ask[i]}
                        for i in range(n)]}


def book_aggregato() -> dict:
    """Muri dei tre exchange con cache di 60 secondi (una lettura per tutti gli utenti)."""
    with _lock:
        if _cache_book["dato"] and time.time() - _cache_book["ts"] < TTL_BOOK:
            return _cache_book["dato"]
    books, stato = leggi_book()
    dato = {"muri": muri(books), "exchange": stato, "ts": time.time()}
    with _lock:
        _cache_book.update(ts=time.time(), dato=dato)
    return dato


def profilo_btc(user_id: int, giorni: int) -> dict | None:
    """Volume profile di BTC sull'exchange dell'utente: 7 giorni su candele 1h, 30 su 4h."""
    from engine.magister import _riferimento_macro
    from engine.exchange import get_klines
    from engine import ampiezza_alt as A
    ex, net, demo, macro = _riferimento_macro(user_id)
    chiave = (ex, net, giorni)
    with _lock:
        c = _cache_profilo.get(chiave)
        if c and time.time() - c[0] < TTL_PROFILO:
            return c[1]
    btc = next((s_ex for s, s_ex in macro if A._base(s) == "BTC"), None)
    if not btc:
        return None
    tf, n = ("60", 7 * 24) if giorni <= 7 else ("240", 30 * 6)
    kl = get_klines(btc, tf, n, "linear", False, exchange=ex, demo=demo, network=net) or []
    dato = profilo(kl)
    if dato:
        dato.update({"giorni": 7 if giorni <= 7 else 30, "prezzo": float(kl[-1][4]), "exchange": ex})
        with _lock:
            _cache_profilo[chiave] = (time.time(), dato)
    return dato
