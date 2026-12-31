"""Feed WebSocket Bybit v5 per candele real-time (kline stream).

Architettura:
- un buffer in-memory per (symbol, interval, category): seminato via REST,
  aggiornato in push dal WS (candela corrente aggiornata tick-by-tick,
  nuova candela appesa alla conferma)
- get_klines_rt(): se il buffer è fresco (< WS_STALE_S) lo serve direttamente
  (latenza ~0 invece dei 10s di cache REST); se è stale o assente,
  fallback REST immediato + (ri)sottoscrizione in background
- un solo socket per (category, testnet), gestito da pybit (ping/riconnessione)

Filosofia: il WS è un'ottimizzazione, MAI un single point of failure.
Qualsiasi problema WS degrada silenziosamente a REST: il bot continua a operare,
il footer di stato mostra il degrado.
"""
import json as _json
import logging
import threading
import time

from engine import health

log = logging.getLogger("ws_feed")

WS_STALE_S = 30          # oltre questa età il buffer non è più affidabile
BUFFER_MAX = 500

_lock = threading.Lock()
_buffers: dict = {}      # (symbol, interval, category, testnet) -> {"klines": [...], "updated": ts}
_sockets: dict = {}      # (category, testnet) -> WebSocket pybit
_subscribed: set = set() # chiavi già sottoscritte sul socket
_sub_lock = threading.Lock()
_bad: dict = {}          # chiavi con seed fallito -> ts (TTL sotto)
BAD_TTL_S = 900


def _key(symbol: str, interval: str, category: str, testnet: bool,
         exchange: str = "bybit", network: str = ""):
    """La RETE fa parte della chiave:"""
    return (symbol, interval, category, bool(testnet),
            (exchange or "bybit").lower(), (network or "").lower())


def _make_handler(key):
    def handler(msg):
        try:
            for d in msg.get("data", []):
                bar = [int(d["start"]), float(d["open"]), float(d["high"]),
                       float(d["low"]), float(d["close"]), float(d["volume"])]
                with _lock:
                    buf = _buffers.get(key)
                    if buf is None:
                        return
                    kl = buf["klines"]
                    if kl and kl[-1][0] == bar[0]:
                        kl[-1] = bar                      # candela corrente aggiornata
                    elif not kl or bar[0] > kl[-1][0]:
                        if _salto(kl, bar[0]):
                            _butta(key, "candele mancanti")
                            _subscribed.discard(key)
                            return
                        kl.append(bar)                    # nuova candela
                        if len(kl) > BUFFER_MAX:
                            del kl[:len(kl) - BUFFER_MAX]
                    buf["updated"] = time.time()
            health.record("bybit_ws", True, f"{len(_buffers)} feed attivi")
        except Exception as e:
            log.warning("handler kline %s: %s", key, e)
    return handler


def subscribe(symbol: str, interval: str, category: str, testnet: bool) -> bool:
    key = _key(symbol, interval, category, testnet)
    with _sub_lock:
        if key in _subscribed:
            return True
        bad_ts = _bad.get(key)
        if bad_ts and time.time() - bad_ts < BAD_TTL_S:
            return False  # symbol morto di recente: niente tentativi a raffica
        # seed dal REST: il WS manda solo candele nuove, lo storico serve subito
        with _lock:
            if key not in _buffers:
                from engine.exchange import get_klines as rest_klines
                try:
                    seed = rest_klines(symbol, interval, 200, category, testnet)
                except Exception as e:
                    log.warning("seed REST %s fallito, escluso per %ss: %s",
                                key, BAD_TTL_S, str(e)[:120])
                    _bad[key] = time.time()
                    return False
                _buffers[key] = {"klines": seed, "updated": time.time()}
        _bad.pop(key, None)
        try:
            sk = (category, testnet)
            ws = _sockets.get(sk)
            if ws is None:
                from pybit.unified_trading import WebSocket
                ws = WebSocket(testnet=testnet, channel_type=category)
                _sockets[sk] = ws
            ws.kline_stream(interval=int(interval), symbol=symbol,
                            callback=_make_handler(key))
            _subscribed.add(key)
            health.record("bybit_ws", True, f"{len(_subscribed)} feed attivi")
            log.info("WS sottoscritto: %s", key)
            return True
        except Exception as e:
            health.record("bybit_ws", False, str(e)[:150])
            log.warning("sottoscrizione WS %s fallita (fallback REST): %s", key, e)
            return False


_BAR = {"1": ("1m", "1m"), "3": ("3m", "3m"), "5": ("5m", "5m"), "15": ("15m", "15m"),
        "30": ("30m", "30m"), "60": ("1H", "1H"), "120": ("2H", "2H"),
        "240": ("4H", "4H"), "D": ("1D", "1D")}


def _bar_for(exchange: str, interval: str) -> str:
    """Nome del canale candele: OKX usa candle1m/1H/1D, Bitget idem (v2)."""
    b = _BAR.get(str(interval))
    if not b:
        return ""
    return "candle" + (b[0] if exchange == "okx" else b[1])


def _ws_urls(exchange: str, network: str) -> list:
    """Candidati in ordine di preferenza."""
    import os
    if exchange != "okx":
        return [os.getenv("BITGET_WS_URL") or "wss://ws.bitget.com/v2/ws/public"]
    forced = os.getenv("OKX_WS_URL")
    if forced:
        return [forced]
    net = (network or "").lower()
    demo = net.startswith("demo")
    if net.endswith("_eea"):
        hosts = (["wseeapap.okx.com:8443"] if demo
                 else ["wseea.okx.com:8443", "ws.okx.com:8443"])
    else:
        hosts = (["wspap.okx.com:8443"] if demo else ["ws.okx.com:8443"])
    return [f"wss://{h}/ws/v5/business" for h in hosts]


def _sub_args(exchange: str, symbol: str, interval: str, network: str, demo: bool):
    """Argomenti di sottoscrizione, con l'instId risolto ESATTAMENTE come nel REST."""
    ch = _bar_for(exchange, interval)
    if not ch:
        return None
    if exchange == "okx":
        from engine.exchange_okx import (price_inst, base_for, is_xperp_network,
                                         to_inst)
        if is_xperp_network(network):
            inst = price_inst(base_for(network), symbol, demo)
            if not inst:
                return None
        else:
            inst = to_inst(symbol)
        return {"channel": ch, "instId": inst}
    return {"instType": "USDT-FUTURES", "channel": ch, "instId": symbol}


def _parse_rows(exchange: str, msg: dict) -> list:
    """Righe candela -> formato interno [ts, o, h, l, c, v] (come il REST)."""
    out = []
    for r in (msg.get("data") or []):
        try:
            if isinstance(r, dict):
                continue
            out.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                        float(r[4]), float(r[5])])
        except (ValueError, TypeError, IndexError):
            continue
    return out


def _salto(kl: list, ts) -> bool:
    """La candela in arrivo lascia un buco rispetto all'ultima del buffer?"""
    if len(kl) < 3:
        return False
    passo = min(kl[i][0] - kl[i - 1][0] for i in range(max(1, len(kl) - 5), len(kl)))
    return passo > 0 and ts - kl[-1][0] > passo


def _butta(key, perche: str):
    """Scarta un buffer non piu' affidabile: la prossima lettura riparte dal REST."""
    if _buffers.pop(key, None) is not None:
        log.warning("ws: buffer %s scartato (%s), si rilegge lo storico", key, perche)


def _merge(key, rows, inst: str = ""):
    """Aggiorna la candela corrente o appende la nuova. Stessa semantica del Bybit path."""
    if not rows:
        return
    with _lock:
        buf = _buffers.get(key)
        if not buf:
            return
        if inst and buf.get("inst") and buf["inst"] != inst:
            log.warning("ws: scartate candele di %s nel buffer di %s (%s) — due "
                        "contratti non si mescolano", inst, buf["inst"], key)
            return
        kl = buf["klines"]
        for row in sorted(rows, key=lambda x: x[0]):
            if kl and kl[-1][0] == row[0]:
                kl[-1] = row                      # stessa candela: aggiorna
            elif not kl or row[0] > kl[-1][0]:
                if _salto(kl, row[0]):
                    _butta(key, "candele mancanti")
                    return
                kl.append(row)                    # candela nuova
                if len(kl) > BUFFER_MAX:
                    del kl[:-BUFFER_MAX]
        buf["updated"] = time.time()


class _RawFeed:
    """Un socket per (exchange, network): multiplexa tutte le sottoscrizioni."""

    def __init__(self, exchange: str, network: str, demo: bool):
        self._thread = None
        self.exchange, self.network, self.demo = exchange, network, demo
        self.subs = {}            # (instId, channel) -> key del buffer
        self.ws = None
        self._halt = threading.Event()
        self._pending = []
        self._url_i = 0        # indice del candidato in uso (ruota sui fallimenti)

    def add(self, args: dict, key):
        sid = (args.get("instId"), args.get("channel"))
        if sid in self.subs:
            return
        self.subs[sid] = key
        if self.ws:
            try:
                self.ws.send(_json.dumps({"op": "subscribe", "args": [args]}))
            except Exception as e:
                log.warning("ws %s: subscribe fallita: %s", self.exchange, str(e)[:100])
        else:
            self._pending.append(args)

    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, daemon=True,
                                            name=f"ws-{self.exchange}")
            self._thread.start()

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def stop(self):
        self._halt.set()

    def _loop(self):
        backoff = 1
        _gia_connesso = False
        while not self._halt.is_set():
            try:
                import websocket
            except ImportError:
                log.warning("ws %s: websocket-client non installato, resto su REST",
                            self.exchange)
                return
            try:
                cands = _ws_urls(self.exchange, self.network)
                url = cands[self._url_i % len(cands)]
                self.ws = websocket.create_connection(url, timeout=20)
                # Durante la caduta si sono perse candele, o l'ultima e' rimasta a meta':
                # lo storico va riletto. Alla prima connessione solo se il seed e' vecchio.
                with _lock:
                    for _k in list(self.subs.values()):
                        _b = _buffers.get(_k)
                        if _b and (_gia_connesso or time.time() - _b["updated"] > 5):
                            _butta(_k, "riconnessione")
                _gia_connesso = True
                if self._url_i:
                    log.info("ws %s: connesso su %s (candidato %d/%d)",
                             self.exchange, url, self._url_i % len(cands) + 1, len(cands))
                # ricostruisco gli args completi dalle sottoscrizioni note (dopo un
                # riavvio del socket vanno risottoscritte tutte)
                full = [a for a in (self._pending or []) if a]
                for sid in self.subs:
                    a = {"channel": sid[1], "instId": sid[0]}
                    if self.exchange == "bitget":
                        a["instType"] = "USDT-FUTURES"
                    if a not in full:
                        full.append(a)
                self._pending = []
                if full:
                    self.ws.send(_json.dumps({"op": "subscribe", "args": full}))
                backoff = 1
                while not self._halt.is_set():
                    raw = self.ws.recv()
                    if not raw:
                        break
                    if raw == "pong":
                        continue
                    try:
                        msg = _json.loads(raw)
                    except ValueError:
                        continue
                    arg = msg.get("arg") or {}
                    sid = (arg.get("instId"), arg.get("channel"))
                    key = self.subs.get(sid)
                    if key:
                        _merge(key, _parse_rows(self.exchange, msg),
                               sid[0] or "")
            except Exception as e:
                _c = _ws_urls(self.exchange, self.network)
                log.warning("ws %s: %s fallito (%s), provo il prossimo host, retry fra %ss",
                            self.exchange, _c[self._url_i % len(_c)], str(e)[:90], backoff)
                self._url_i += 1        # prossimo giro: candidato successivo
            finally:
                try:
                    if self.ws:
                        self.ws.close()
                except Exception:
                    pass
                self.ws = None
            if self._halt.wait(backoff):
                break
            backoff = min(backoff * 2, 60)


def _subscribe_raw(symbol, interval, category, testnet, exchange, network, demo) -> bool:
    """Sottoscrizione OKX/Bitget: seed REST + canale push, come il ramo Bybit."""
    key = _key(symbol, interval, category, testnet, exchange, network)
    args = _sub_args(exchange, symbol, interval, network, demo)
    if not args:
        return False
    with _sub_lock:
        with _lock:
            _manca = key not in _buffers
        if _manca:
            # lettura di rete FUORI da `_lock`: altrimenti una moneta lenta ferma le
            # candele, e quindi stop software e trailing, di tutti gli altri bot
            from engine.exchange import get_klines as rest_klines
            try:
                seed = rest_klines(symbol, interval, 200, category, testnet,
                                   exchange, demo=demo, network=network)
            except Exception as e:
                log.warning("seed REST %s (%s) fallito, escluso per %ss: %s",
                            symbol, exchange, BAD_TTL_S, str(e)[:120])
                _bad[key] = time.time()
                return False
            with _lock:
                _buffers[key] = {"klines": seed, "updated": time.time(),
                                 "inst": args.get("instId") or ""}
        fk = (exchange, (network or "").lower())
        feed = _sockets.get(fk)
        if feed is None or not feed.is_alive():
            feed = _RawFeed(exchange, network, demo)
            _sockets[fk] = feed
            feed.start()
        feed.add(args, key)
        _subscribed.add(key)
    return True


def get_klines_rt(symbol: str, interval: str, limit: int,
                  category: str, testnet: bool, exchange: str = "bybit",
                  demo: bool = False, network: str = "") -> list:
    """Buffer WS se fresco, altrimenti REST + risottoscrizione in background."""
    exchange = (exchange or "bybit").lower()
    key = _key(symbol, interval, category, testnet, exchange, network)
    _want = ""
    if exchange == "okx":
        try:
            from engine.exchange_okx import price_inst, base_for, is_xperp_network
            if is_xperp_network(network):
                _want = price_inst(base_for(network), symbol, demo) or ""
        except Exception:
            _want = ""
    with _lock:
        buf = _buffers.get(key)
        if buf and _want and buf.get("inst") and buf["inst"] != _want:
            log.warning("ws %s %s: il contratto operato e' passato da %s a %s — buffer "
                        "scartato, si riparte dal REST", symbol, interval,
                        buf["inst"], _want)
            _buffers.pop(key, None)
            _subscribed.discard(key)
            buf = None
        if buf and buf["klines"] and time.time() - buf["updated"] < WS_STALE_S:
            return [list(b) for b in buf["klines"][-limit:]]
    bad_ts = _bad.get(key)
    if not (bad_ts and time.time() - bad_ts < BAD_TTL_S):
        if exchange == "bybit":
            threading.Thread(target=subscribe,
                             args=(symbol, interval, category, testnet),
                             daemon=True).start()
        else:
            threading.Thread(target=_subscribe_raw,
                             args=(symbol, interval, category, testnet,
                                   exchange, network, demo), daemon=True).start()
    from engine.exchange import get_klines as rest_klines
    return rest_klines(symbol, interval, limit, category, testnet, exchange,
                       demo=demo, network=network)


def feeds_status() -> list[dict]:
    nowt = time.time()
    out = []
    with _lock:
        for (symbol, interval, category, testnet, _ex, _net), buf in _buffers.items():
            age = round(nowt - buf["updated"], 1) if buf["updated"] else None
            out.append({"symbol": symbol, "interval": interval, "category": category,
                        "exchange": _ex,
                        "network": _net or ("testnet" if testnet else "mainnet"),
                        "age_s": age,
                        "state": "live" if age is not None and age < WS_STALE_S
                                 else "stale"})
    return out
