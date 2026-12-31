"""STATO: operativo su 'demo' (header paptrading:1) e su 'mainnet' (SOLDI VERI).
Il conto e' UTA: si usa la famiglia /api/v3 (la /api/v2/mix vede il conto futures
CLASSICO, che per un utente UTA e' vuoto). I dati pubblici restano su /api/v2/mix.

NB il commento storico "mainnet bloccato nel registry" non era piu' vero da tempo:
il registry ha bitget enabled=True con mainnet fra le reti. Rimosso per evitare
che qualcuno (o qualche AI) continui a citarlo come se fosse lo stato attuale.

LIMITE NOTO (demo): la set-leverage sul paptrading puo' rispondere 00000 senza
applicare la leva (verificato: conto fermo a 20x con richieste a 5x, nessun errore
API). Per questo la leva viene sempre RILETTA dal conto e, se non combacia con
quella del bot, l'apertura viene VETATA invece di aprire a leva sbagliata (la leva
la decide l'utente, non l'exchange). Sul mainnet l'endpoint e' quello vero: e' li'
che il comportamento va validato.

Implementa la stessa interfaccia del broker Bybit (LiveBroker), normalizzando i
campi Bitget su quelli comuni usati dal resto dell'app (es. get_closed_pnl ritorna
dict con chiavi avgExitPrice/closedPnl/updatedTime, come Bybit): cosi' manager.py
non deve sapere quale exchange sta usando."""
import base64
import hashlib
import hmac
import json
import logging
import time

import requests

BASE = "https://api.bitget.com"
PRODUCT = "USDT-FUTURES"
MARGIN_COIN = "USDT"
log = logging.getLogger("bitget")
xlog = logging.getLogger("exchange")
TAKER_FEE = 0.0006  # ~0.06% taker futures Bitget (verificare per il tuo livello VIP)

# Codici Bitget per "coppia non esistente / non negoziabile": ritentarli non ha senso,
# vanno saltati (25100 does not exist, 25101 not open, 25104 delisted, 25105 no opening).
DEAD_SYMBOL_CODES = ("25100", "25101", "25104", "25105")


class SymbolUnavailable(RuntimeError):
    """Coppia non esistente/negoziabile su Bitget (codici DEAD_SYMBOL_CODES). Lo strato
    manager la cattura per SALTARE il symbol invece di ritentare l'ordine a ogni tick."""


def _now_ms() -> str:
    return str(int(time.time() * 1000))


class BitgetBroker:
    def __init__(self, api_key: str, api_secret: str, category: str,
                 network: str = "demo", passphrase: str = ""):
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase or ""
        self.category = category            # 'linear' (futures). spot: Fase futura.
        self.network = network              # 'demo' | 'mainnet'
        self.demo = (network == "demo")
        self.fee = TAKER_FEE
        self._hold_mode = None        # None | 'one_way_mode' | 'hedge_mode' (rilevato da /account/settings)
        self._mode_setup_done = False
        self._lev_error = None        # ultimo errore set-leverage (per il veto del manager)

    # ---------- HTTP firmato ----------
    def _sign(self, ts: str, method: str, path_with_query: str, body: str) -> str:
        msg = ts + method.upper() + path_with_query + body
        mac = hmac.new(self.api_secret.encode(), msg.encode(), hashlib.sha256).digest()
        return base64.b64encode(mac).decode()

    def _request(self, method: str, path: str, params: dict = None, body: dict = None):
        method = method.upper()
        if self.demo and path.startswith("/api/v2/mix"):
            if params:
                params = {k: ("SUSDT-FUTURES" if k in ("category", "productType")
                              and str(v).upper() == "USDT-FUTURES" else v)
                          for k, v in params.items()}
            if body:
                body = {k: ("SUSDT-FUTURES" if k in ("category", "productType")
                            and str(v).upper() == "USDT-FUTURES" else v)
                        for k, v in body.items()}
        query = ""
        if params:
            query = "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
        path_q = path + (("?" + query) if query else "")
        body_str = json.dumps(body) if body else ""
        ts = _now_ms()
        headers = {
            "ACCESS-KEY": self.api_key,
            "ACCESS-SIGN": self._sign(ts, method, path_q, body_str),
            "ACCESS-PASSPHRASE": self.passphrase,
            "ACCESS-TIMESTAMP": ts,
            "Content-Type": "application/json",
            "locale": "en-US",
        }
        if self.demo:
            headers["paptrading"] = "1"        # ambiente demo Bitget
        url = BASE + path_q
        _t0 = time.time()
        r = requests.request(method, url, headers=headers,
                             data=body_str if body_str else None, timeout=10)
        try:
            data = r.json()
        except Exception:
            data = {"code": "http", "msg": f"HTTP {r.status_code}", "data": None}
        try:
            _ms = int((time.time() - _t0) * 1000)
            _sym = (params or {}).get("symbol") or (body or {}).get("symbol") or "-"
            _code = str(data.get("code"))
            _fn = xlog.info if _code == "00000" else xlog.warning
            _fn("BITGET AUTH %s %s sym=%s demo=%s -> code=%s %dms%s",
                method, path, _sym, int(bool(self.demo)), _code, _ms,
                "" if _code == "00000" else f" msg={str(data.get('msg'))[:80]}")
            if xlog.isEnabledFor(logging.DEBUG):
                xlog.debug("BITGET AUTH %s %s params=%s body=%s", method, path, params, body)
        except Exception:
            pass
        return data

    @staticmethod
    def _ok(resp: dict) -> bool:
        return str(resp.get("code")) == "00000"

    # ---------- interfaccia broker ----------
    # ---------- interfaccia broker (API v3 / Unified Trading Account) ----------
    # Il conto e' UTA: si usa la famiglia /api/v3 (non /api/v2/mix, che vede il conto
    # futures classico VUOTO). Firma/header identici (paptrading per il demo).
    def verify_credentials(self) -> tuple:
        resp = self._request("GET", "/api/v3/account/assets", params={})
        if self._ok(resp):
            return True, None, False
        msg = resp.get("msg") or "chiave rifiutata"
        rejected = str(resp.get("code", "")).startswith("40")
        return False, f"{resp.get('code')}: {msg}", rejected

    def get_available_balance(self):
        """USDT disponibile nell'Unified Trading Account (v3). I fondi dell'UTA stanno
        qui, non nel futures classico."""
        resp = self._request("GET", "/api/v3/account/assets", params={})
        if not self._ok(resp):
            log.warning("Bitget v3 assets: %s %s", resp.get("code"), resp.get("msg"))
            return None
        d = resp.get("data") or {}
        for a in (d.get("assets") or []):
            if a.get("coin") in ("USDT", "SUSDT") and a.get("available") is not None:
                try:
                    return float(a.get("available") or 0)
                except (TypeError, ValueError):
                    pass
        # solo se NESSUNA riga USDT espone `available`: ultima spiaggia, con avviso, perche'
        # effEquity puo' sovrastimare cio' che si puo' davvero impegnare.
        try:
            def _n(x):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return 0.0
            eq = _n(d.get("effEquity")) or _n(d.get("usdtEquity"))
            if eq:
                log.warning("Bitget saldo: campo 'available' assente, uso effEquity=%s "
                            "(puo' includere margine gia' impegnato)", eq)
                return eq
        except (TypeError, ValueError):
            pass
        return None

    def effective_leverage(self, symbol: str, hold_side: str = None):
        """Leva REALE applicata dall'exchange su questo symbol (None se ignota).
        Serve al manager per fare i conti sulla verita' del conto invece che sulla leva
        richiesta: sul demo Bitget la set-leverage puo' rispondere success e non applicare."""
        if self._hold_mode is None:
            self._ensure_mode()
        return self._symbol_leverage(symbol, hold_side)

    def _symbol_leverage(self, symbol: str, pos_side: str = None,
                         target: float = None, attempts: int = 1):
        """Rilegge la leva EFFETTIVA del symbol dal conto (GET /api/v3/account/settings,
        symbolConfigList)."""
        last = None
        for attempt in range(max(1, attempts)):
            if attempt:
                time.sleep(0.5)
            last = self._read_symbol_leverage(symbol, pos_side)
            if last is None:
                continue
            if target is None or abs(last - target) < 0.01:
                return last
        return last

    def _read_symbol_leverage(self, symbol: str, pos_side: str = None):
        """Rilegge la leva EFFETTIVA del symbol dal conto (GET /api/v3/account/settings,
        symbolConfigList)."""
        self._lev_raw = None
        try:
            resp = self._request("GET", "/api/v3/account/settings", params={})
            if not self._ok(resp):
                return None
            d = resp.get("data") or {}
            rows = [c for c in (d.get("symbolConfigList") or [])
                    if c.get("symbol") == symbol
                    and (not c.get("category") or c.get("category") == PRODUCT)]
            if not rows:
                return None
            iso = [c for c in rows
                   if str(c.get("marginMode") or "").lower() == "isolated"]
            c = (iso or rows)[0]
            self._lev_raw = c          # riga grezza, per la diagnostica nel log
            keys = ["leverage"]
            if pos_side == "long":
                keys.insert(0, "longLeverage")
            elif pos_side == "short":
                keys.insert(0, "shortLeverage")
            for k in keys:
                v = c.get(k)
                if v not in (None, ""):
                    return _f(v)
        except Exception:
            pass
        return None

    def _set_lev_v2(self, symbol: str, lev: str, hold_side: str) -> bool:
        """Fallback sull'endpoint CLASSICO v2 (holdSide/productType/marginCoin): su alcuni
        conti/demo la v3 non morde. Best-effort: l'esito vero lo dice la rilettura."""
        pt = "SUSDT-FUTURES" if self.demo else "USDT-FUTURES"
        try:
            resp = self._request("POST", "/api/v2/mix/account/set-leverage",
                                 body={"symbol": symbol, "productType": pt,
                                       "marginCoin": MARGIN_COIN, "leverage": lev,
                                       "holdSide": hold_side})
            return self._ok(resp)
        except Exception:
            return False

    def set_leverage(self, symbol: str, leverage, hold_side: str = None) -> bool:
        """Imposta la leva ISOLATA sul book giusto e ne VERIFICA l'applicazione."""
        lev = _fmt_lev(leverage)
        target = _f(leverage)
        self._lev_error = None
        if self._hold_mode is None:
            self._ensure_mode()
        if self._hold_mode == "hedge_mode":
            sides = [hold_side] if hold_side in ("long", "short") else ["long", "short"]
        else:
            sides = [hold_side] if hold_side in ("long", "short") else ["long"]
        ok = True
        for ps in sides:
            variants = []
            if self._hold_mode == "hedge_mode":
                variants.append({"category": PRODUCT, "symbol": symbol, "marginMode": "isolated",
                                 "posSide": ps, "leverage": lev,
                                 "longLeverage": lev, "shortLeverage": lev})
                variants.append({"category": PRODUCT, "symbol": symbol, "marginMode": "isolated",
                                 "posSide": ps, "longLeverage": lev, "shortLeverage": lev})
                variants.append({"category": PRODUCT, "symbol": symbol, "marginMode": "isolated",
                                 "longLeverage": lev, "shortLeverage": lev})
            variants.append({"category": PRODUCT, "symbol": symbol, "marginMode": "isolated",
                             "posSide": ps, "leverage": lev})
            variants.append({"category": PRODUCT, "symbol": symbol, "marginMode": "isolated",
                             "marginCoin": MARGIN_COIN, "posSide": ps, "leverage": lev})
            variants.append({"category": PRODUCT, "symbol": symbol, "leverage": lev})

            applied = False
            errs = []
            for body in variants:
                tag = "+".join(k for k in ("leverage", "longLeverage", "shortLeverage", "posSide") if k in body)
                try:
                    resp = self._request("POST", "/api/v3/account/set-leverage", body=body)
                except Exception as e:
                    errs.append(f"[{tag}] rete {str(e)[:40]}")
                    continue
                if self._ok(resp):
                    applied = True
                else:
                    code = str(resp.get("code"))
                    msg = (resp.get("msg") or "")
                    if code in DEAD_SYMBOL_CODES:
                        raise SymbolUnavailable(f"Bitget {code}: {msg} [{symbol}]")
                    ml = msg.lower()
                    if "not modified" in ml or "no change" in ml or "not changed" in ml:
                        applied = True
                    else:
                        errs.append(f"[{tag}] {code}: {msg[:60]}")
                # confermata dal conto? (best-effort: settings NON e' affidabile, vedi sotto)
                real = self._symbol_leverage(symbol, ps)
                if real is not None and abs(real - target) < 0.01:
                    applied = True
                    self._lev_error = None
                    errs = []
                    break
                if applied:
                    break          # la scrittura e' andata: basta, non si insiste
            if errs and not applied:
                self._lev_error = " | ".join(errs[:4])
            if not applied:
                # fallback endpoint classico v2. NB: NON azzera _lev_error — la v2 punta al
                # conto CLASSICO (vuoto su UTA) e puo' rispondere 00000 senza alcun effetto:
                # azzerando si cancellavano gli errori v3 e il log non mostrava piu' nulla.
                if self._set_lev_v2(symbol, lev, ps):
                    applied = True
            if not applied:
                log.warning("Bitget set-leverage %s posSide=%s fallita: %s",
                            symbol, ps, self._lev_error)
                ok = False
            elif real is not None and abs(real - target) >= 0.01:
                log.info("Bitget %s: set-leverage %gx accettata; settings riporta %gx "
                         "(fonte inaffidabile, verifica sulla posizione)", symbol, target, real)
        return ok

    # ---------- position mode (one-way vs hedge) ----------
    def _detect_hold_mode(self):
        """Legge holdMode effettivo dell'UTA (GET /api/v3/account/settings). Il default
        Bitget e' hedge_mode: saperlo PRIMA di ordinare evita di sprecare un ordine
        fallito con 25236."""
        try:
            resp = self._request("GET", "/api/v3/account/settings", params={})
            if self._ok(resp):
                hm = (resp.get("data") or {}).get("holdMode")
                if hm in ("one_way_mode", "hedge_mode"):
                    self._hold_mode = hm
        except Exception:
            pass
        return self._hold_mode

    def _try_set_one_way(self):
        """Best-effort: mette il conto in ONE-WAY. E' la configurazione per cui l'app e'
        progettata (come Bybit) e soprattutto DISINNESCA la validazione DOUBLE_SIDE_HOLD
        della set-leverage, che in hedge+isolato rende la leva quasi impossibile da
        impostare via API."""
        pt = "SUSDT-FUTURES" if self.demo else "USDT-FUTURES"
        for path, body in (
            ("/api/v3/account/set-hold-mode", {"category": "USDT-FUTURES", "holdMode": "one_way_mode"}),
            ("/api/v3/account/set-position-mode", {"category": "USDT-FUTURES", "posMode": "one_way_mode"}),
            ("/api/v2/mix/account/set-position-mode", {"productType": pt, "posMode": "one_way_mode"}),
        ):
            try:
                resp = self._request("POST", path, body=body)
                if self._ok(resp):
                    self._hold_mode = "one_way_mode"
                    log.info("Bitget: conto impostato in one-way via %s", path)
                    return
                log.debug("Bitget one-way via %s: %s %s", path, resp.get("code"), resp.get("msg"))
            except Exception:
                pass

    def _ensure_mode(self):
        """Una sola volta per broker: (1) tenta one-way, (2) legge il modello vero.
        La verita' del conto (2) vince sempre sul tentativo (1)."""
        if self._mode_setup_done:
            return
        self._mode_setup_done = True
        self._try_set_one_way()
        self._detect_hold_mode()

    @staticmethod
    def _pos_side(side: str, reduce_only: bool) -> str:
        """posSide per l'hedge mode. In apertura il book segue il side (buy=long,
        sell=short); in chiusura e' l'opposto (per chiudere un long si vende):
            apri  buy  -> long      apri  sell -> short
            chiudi sell -> long     chiudi buy  -> short"""
        s = side.lower()
        if reduce_only:
            return "long" if s == "sell" else "short"
        return "long" if s == "buy" else "short"

    def _place(self, symbol: str, side: str, qty: float,
               reduce_only: bool, hedge: bool) -> dict:
        """Invia il place-order v3 nel formato giusto per il modello attivo."""
        body = {
            "category": PRODUCT, "symbol": symbol, "marginMode": "isolated",
            "marginCoin": MARGIN_COIN, "qty": _fmt(qty),
            "side": side.lower(), "orderType": "market",
        }
        if hedge:
            # hedge: side+posSide determinano gia' apri/chiudi (es. sell+posSide=long =
            # "chiudi long"), quindi reduceOnly e' ridondante -> resta 'no' per non
            # incrociare due flag che l'API potrebbe rifiutare.
            body["posSide"] = self._pos_side(side, reduce_only)
            body["reduceOnly"] = "no"
        else:
            # one-way: la chiusura e' side opposto + reduceOnly=yes, niente posSide.
            body["reduceOnly"] = "yes" if reduce_only else "no"
        return self._request("POST", "/api/v3/trade/place-order", body=body)

    def market_order(self, symbol: str, side: str, qty: float,
                     reduce_only: bool = False) -> dict:
        self._ensure_mode()
        hedge = (self._hold_mode == "hedge_mode")
        resp = self._place(symbol, side, qty, reduce_only, hedge)
        code = str(resp.get("code"))

        if code in DEAD_SYMBOL_CODES:
            raise SymbolUnavailable(f"Bitget {code}: {resp.get('msg')} [{symbol}]")

        # 25236 'Incorrect position open type' = mismatch one-way/hedge. Ribalto il
        # modello, ritento UNA volta e memorizzo: i prossimi ordini partono gia' giusti.
        if code == "25236":
            hedge = not hedge
            self._hold_mode = "hedge_mode" if hedge else "one_way_mode"
            log.warning("Bitget 25236 su %s: ripiego su %s", symbol,
                        "hedge (posSide)" if hedge else "one-way")
            resp = self._place(symbol, side, qty, reduce_only, hedge)
            code = str(resp.get("code"))
            if code in DEAD_SYMBOL_CODES:
                raise SymbolUnavailable(f"Bitget {code}: {resp.get('msg')} [{symbol}]")

        if code != "00000":
            raise RuntimeError(f"Bitget ordine rifiutato: {resp.get('code')} {resp.get('msg')}")

        oid = (resp.get("data") or {}).get("orderId")
        det = self._fill_details(symbol, oid)
        if det:
            avg, exec_qty, fee = det
            return {"price": avg, "qty": exec_qty, "fee": fee, "order_id": oid,
                    "paper": False, "estimated": False}
        if not reduce_only:
            try:
                _pos = self.get_position(symbol)
            except Exception:
                _pos = None
            if _pos and _pos.get("entry_price"):
                _ep = _pos["entry_price"]
                log.warning("Bitget %s: dettagli fill non disponibili, uso l'entry REALE "
                            "della posizione (%s)", symbol, _ep)
                return {"price": _ep, "qty": _pos.get("qty") or qty,
                        "fee": _ep * qty * self.fee, "order_id": oid,
                        "paper": False, "estimated": True}
        # 2) l'ultimo prezzo di mercato;
        px_ = self.last_price(symbol)
        # 3) niente: si RIFIUTA di inventare uno zero. Meglio un errore rumoroso (la
        #    posizione esiste sull'exchange e si vede) che un entry_price=0 a registro,
        #    che avvelena in silenzio PnL, equity e stop.
        if not px_ or px_ <= 0:
            raise RuntimeError(
                f"Bitget {symbol}: ordine ESEGUITO (id {oid}) ma prezzo di riempimento "
                f"non determinabile (ne' fill, ne' posizione, ne' ticker). "
                f"CONTROLLA LA POSIZIONE SULL'EXCHANGE.")
        return {"price": px_, "qty": qty, "fee": px_ * qty * self.fee,
                "order_id": oid, "paper": False, "estimated": True}

    def _fill_details(self, symbol: str, order_id: str):
        if not order_id:
            return None
        for attempt in range(5):
            resp = self._request("GET", "/api/v3/trade/order-info",
                                 params={"category": PRODUCT, "symbol": symbol,
                                         "orderId": order_id})
            d = resp.get("data") if self._ok(resp) else None
            if isinstance(d, list):
                d = d[0] if d else None
            if d:
                try:
                    avg = float(_first(d, "avgPrice", "priceAvg") or 0)
                    cq = float(_first(d, "cumExecQty", "baseVolume", "filledQty", "qty") or 0)
                    fee = _fee_of(d)
                    if avg > 0 and cq > 0:
                        return avg, cq, fee
                except (TypeError, ValueError):
                    pass
            time.sleep(0.25 * (attempt + 1))
        return None

    def asset_class(self, symbol: str):
        """Su questo exchange il listino perpetual e'
        interamente crypto:"""
        return "crypto"

    def pos_limit(self, symbol: str):
        """Questo exchange non espone un
        equivalente del `posLmtAmt` di OKX:"""
        return None

    def get_position(self, symbol: str):
        """Stato REALE della posizione dal conto (v3). Oltre a side/qty/entry ritorna i
        numeri autorevoli dell'exchange: margine isolato, uPnL, prezzo di liquidazione,
        leva effettiva, mark. Cosi' la app MOSTRA e USA i valori del conto invece di
        ricostruirli (ed evita di 'sparare cazzate' quando la leva reale != quella attesa)."""
        resp = self._request("GET", "/api/v3/position/current-position",
                             params={"category": PRODUCT, "symbol": symbol})
        if not self._ok(resp):
            raise RuntimeError(f"Bitget {symbol}: lettura posizione fallita "
                               f"({resp.get('code')} {str(resp.get('msg'))[:60]})")
        data = resp.get("data")
        if isinstance(data, dict):
            rows = data.get("list") or []
        elif isinstance(data, list):
            rows = data
        else:
            rows = [data] if data else []
        for pp in rows:
            if not pp:
                continue
            try:
                size = float(pp.get("total") or 0)
            except (TypeError, ValueError):
                size = 0
            if size <= 0:
                continue
            return {
                "side": "long" if pp.get("posSide") == "long" else "short",
                "qty": size,
                "entry_price": _f(pp.get("avgPrice")),
                # --- numeri REALI del conto (autorevoli) ---
                "margin": _f(pp.get("positionBalance")),     # margine isolato di QUESTA posizione
                "upnl": _f(pp.get("unrealisedPnl")),
                "liq_price": _f(pp.get("liquidationPrice")),
                "leverage": _f(pp.get("leverage")),
                "mark_price": _f(pp.get("markPrice")),
                "margin_mode": pp.get("marginMode"),
                "open_time": int(_f(_first(pp, "cTime", "ctime", "createTime")) or 0) or None,
                "pos_id": str(_first(pp, "positionId", "posId") or "") or None,
            }
        return None

    def get_all_positions(self) -> list | None:
        """        Serve alla riconciliazione degli ORFANI: se il processo muore fra `market_order`
        e l'INSERT della posizione, sull'exchange c'e' una posizione live che il DB
        ignora. `reconcile` interroga solo i symbol che gia' conosce (le righe nel DB + il
        symbol fisso in manuale), quindi su un bot AUTO un orfano su un symbol MAI scritto
        resta invisibile per sempre — senza stop software, senza gestione. Qui si chiede
        all'exchange l'elenco completo, senza filtrare per symbol.
        None (non []) se la lettura fallisce: 'non ho potuto chiedere' != 'non ce ne sono',
        cosi' il chiamante non scambia un errore di rete per 'nessun orfano'."""
        resp = self._request("GET", "/api/v3/position/current-position",
                             params={"category": PRODUCT})
        if not self._ok(resp):
            return None
        data = resp.get("data")
        if isinstance(data, dict):
            rows = data.get("list") or []
        elif isinstance(data, list):
            rows = data
        else:
            rows = [data] if data else []
        out = []
        for pp in rows:
            if not pp:
                continue
            try:
                if float(pp.get("total") or 0) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            sym = pp.get("symbol") or pp.get("instId")
            if sym:
                out.append(sym)
        return out

    def get_strategy_orders(self, symbol: str):
        """Strategy order (TPSL/trigger) PENDENTI sul symbol. Ritorna la lista, oppure
        None se la verifica non e' possibile (rete/errore): None e [] sono DIVERSI —
        [] significa 'verificato: non ce ne sono', None 'non ho potuto verificare'."""
        resp = self._request("GET", "/api/v3/trade/unfilled-strategy-orders",
                             params={"category": PRODUCT, "symbol": symbol})
        if not self._ok(resp):
            return None
        data = resp.get("data") or {}
        lst = data.get("list") if isinstance(data, dict) else data
        return lst if isinstance(lst, list) else None

    def set_trading_stop(self, symbol: str, stop_loss=None, take_profit=None, pos_side=None):
        """SL/TP NATIVI sulla posizione: la rete di sicurezza che scatta lato exchange
        se l'app muore o il prezzo gappa fra due tick."""
        if not stop_loss and not take_profit:
            return
        side = pos_side
        if not side:
            for _a in range(3):
                pos = self.get_position(symbol)
                if pos:
                    side = pos["side"]
                    break
                time.sleep(0.4 * (_a + 1))
            if not side:
                raise RuntimeError(
                    f"Bitget {symbol}: impossibile impostare SL/TP nativi, posizione non "
                    f"ancora visibile sull'exchange dopo 3 tentativi")
        body = {"category": PRODUCT, "symbol": symbol, "marginMode": "isolated",
                "posSide": side,
                "side": "sell" if side == "long" else "buy"}
        if getattr(self, "_hold_mode", "one_way_mode") != "hedge_mode":
            body["reduceOnly"] = "yes"
        from engine.exchange import quantize_stop
        try:
            _rules = bitget_instrument_rules(symbol)
        except Exception:
            _rules = None
        _side = pos_side or ("long" if (stop_loss and take_profit and stop_loss < take_profit)
                             else "short")
        if stop_loss:
            stop_loss = quantize_stop(stop_loss, _rules, _side, is_tp=False)
        if take_profit:
            take_profit = quantize_stop(take_profit, _rules, _side, is_tp=True)
        if stop_loss:
            body["stopLoss"] = _fmt(stop_loss)
        if take_profit:
            body["takeProfit"] = _fmt(take_profit)
        last_err = None
        for _a in range(5):
            if _a:
                time.sleep(0.5 * (2 ** (_a - 1)))     # 0.5s, 1s, 2s, 4s (~7.5s totali)
            resp = self._request("POST", "/api/v3/trade/place-strategy-order", body=body)
            if self._ok(resp):
                chk = self.get_strategy_orders(symbol)
                if chk is None:
                    log.warning("Bitget %s: SL/TP accettati ma verifica non possibile "
                                "(rete): assumo impostati", symbol)
                    return
                if len(chk) == 0:
                    raise RuntimeError(
                        f"Bitget {symbol}: SL/TP ACCETTATI (00000) ma NON risultano fra "
                        f"gli ordini pendenti — protezione NON attiva sull'exchange")
                if len(chk) > 2:
                    log.warning(
                        "Bitget %s: %d strategy order PENDENTI dopo un solo push (attesi "
                        "max 2: SL + TP). Gli ordini si ACCUMULANO invece di sostituirsi: "
                        "il trailing ne lascia uno per ogni spostamento. Vanno cancellati "
                        "prima di piazzare il nuovo.", symbol, len(chk))
                return
            last_err = f"{resp.get('code')} {str(resp.get('msg'))[:60]}"
            if str(resp.get("code")) != "31008":
                break                                  # errore diverso: inutile insistere
        raise RuntimeError(f"Bitget {symbol}: SL/TP nativi RIFIUTATI ({last_err})")

    def get_closed_pnl(self, symbol: str, limit: int = 20) -> list:
        """Storico posizioni chiuse (v3), normalizzato ai campi comuni."""
        resp = self._request("GET", "/api/v3/position/history-position",
                             params={"category": PRODUCT, "symbol": symbol, "limit": limit})
        if not self._ok(resp):
            return None
        data = resp.get("data") or {}
        lst = data.get("list") if isinstance(data, dict) else data
        out = []
        for r in (lst or []):
            _side = str(_first(r, "holdSide", "posSide", "direction") or "").lower()
            out.append({
                "avgExitPrice": _first(r, "closeAvgPrice", "closePriceAvg"),
                "closedPnl": _first(r, "pnl", "netProfit", "achievedProfits"),
                "updatedTime": _first(r, "uTime", "utime", "ctime") or 0,
                "createdTime": _first(r, "cTime", "ctime") or 0,
                "qty": _fnum(_first(r, "closeTotalPos", "closeSize", "closeVolume", "size")),
                "side": _side if _side in ("long", "short") else None,
                "entryPrice": _fnum(_first(r, "openAvgPrice", "openPriceAvg",
                                           "avgEntryPrice", "openAvgPx")),
                "posId": str(_first(r, "positionId", "posId") or "") or None,
            })
        return out

    def closed_by(self, symbol: str, since_ms: int = 0):
        """CHI ha chiuso la posizione: "sl", "tp" o None se non si sa.

        None = "non lo so", e chi chiama lo dichiara invece di spacciare una stima per
        un fatto."""
        try:
            resp = self._request("GET", "/api/v3/trade/history-strategy-orders",
                                 params={"category": PRODUCT, "symbol": symbol,
                                         "limit": "20"})
        except Exception as e:
            log.warning("Bitget %s: non so quale stop sia scattato: %s", symbol, str(e)[:120])
            return None
        if not self._ok(resp):
            return None
        data = resp.get("data") or {}
        rows = data.get("list") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return None

        def _ts(r):
            return _f(_first(r, "uTime", "updateTime", "cTime", "createTime") or 0)

        for r in sorted(rows, key=_ts, reverse=True):
            _st = str(_first(r, "status", "state", "orderStatus") or "").lower()
            if _st and not any(k in _st for k in ("executed", "filled", "triggered", "effective")):
                continue
            if since_ms and _ts(r) and _ts(r) < int(since_ms) - 60_000:
                break                        # ordinati per tempo: oltre non serve andare
            _tipo = " ".join(str(_first(r, "planType", "strategyType", "orderType",
                                        "triggerType") or "").lower().split())
            if "profit" in _tipo or _tipo.startswith("tp") or "_tp" in _tipo:
                return "tp"
            if ("loss" in _tipo or _tipo.startswith("sl") or "_sl" in _tipo
                    or "track" in _tipo or "trail" in _tipo or "moving" in _tipo):
                return "sl"
            # il tipo non lo dice: lo dice quale dei due prezzi e' valorizzato
            if _f(_first(r, "takeProfit", "tpTriggerPrice", "tpTriggerPx") or 0) > 0:
                return "tp"
            if _f(_first(r, "stopLoss", "slTriggerPrice", "slTriggerPx") or 0) > 0:
                return "sl"
        return None

    def allinea_stop(self, symbol: str, prezzo: float, side: str,
                     is_tp: bool = False):
        """come su OKX — il prezzo che lo stop avra' dopo l'allineamento
        al tick di Bitget, cosi' registro e messaggi non mostrano un valore diverso
        da quello che finisce sull'exchange."""
        try:
            from engine.exchange import quantize_stop
            _r = self._rules(symbol) if hasattr(self, "_rules") else None
            return quantize_stop(prezzo, _r, side, is_tp=is_tp) if _r else prezzo
        except Exception:
            return prezzo

    def stop_levels(self, symbol: str):
        """Livelli di stop REALMENTE presenti sull'exchange, o None se non si sa.

        Qui si legge dagli strategy order pendenti, che `get_strategy_orders` gia'
        recuperava davvero (a differenza di Bybit, dove i livelli stanno sulla
        posizione). I nomi dei campi sono gli stessi che `set_trading_stop` INVIA su
        questo stesso exchange — `stopLoss` / `takeProfit` — con le varianti dei prezzi
        di trigger come ripiego.

        Ritorna {"stop_loss": x|None, "take_profit": y|None} oppure **None**: None =
        "non ho potuto chiedere", chi chiama non tocca cio' che ha (F10); il dizionario
        con valori None = "verificato: sull'exchange non c'e'"."""
        try:
            rows = self.get_strategy_orders(symbol)
        except Exception as e:
            log.warning("Bitget %s: livelli di stop non leggibili: %s", symbol, str(e)[:120])
            return None
        if rows is None:
            return None                    # non ho potuto chiedere: non so, non invento

        def _ts(r):
            return _f(_first(r, "cTime", "createTime", "uTime", "updateTime") or 0)

        _sl = _tp = None
        for r in sorted(rows, key=_ts, reverse=True):
            if _sl is None:
                v = _f(_first(r, "stopLoss", "slTriggerPrice", "slTriggerPx",
                              "presetStopLossPrice") or 0)
                if v > 0:
                    _sl = v
            if _tp is None:
                v = _f(_first(r, "takeProfit", "tpTriggerPrice", "tpTriggerPx",
                              "presetTakeProfitPrice") or 0)
                if v > 0:
                    _tp = v
            if _sl is not None and _tp is not None:
                break
        return {"stop_loss": _sl, "take_profit": _tp}

    def closed_on_exchange(self, symbol: str):
        """parita' d'interfaccia."""
        return None

    def ws_status(self) -> dict:
        """parita' d'interfaccia col canale privato OKX."""
        return {"enabled": False, "source": "rest",
                "detail": "canale privato WS non implementato per Bitget"}

    # ---------- dati pubblici (Bitget) ----------
    def probe_price_sources(self, symbol: str) -> dict:
        """DIAGNOSTICA (sola lettura): prezzo dello stesso symbol su ENTRAMBI i
        productType, per stabilire se il conto demo ha un mercato proprio."""
        out = {}
        for pt in ("USDT-FUTURES", "SUSDT-FUTURES"):
            try:
                r = _pub_get("/api/v2/mix/market/ticker",
                             {"symbol": symbol, "productType": pt})
                d = r.get("data") or []
                d = d[0] if isinstance(d, list) and d else d
                v = float((d or {}).get("lastPr") or (d or {}).get("last") or 0)
                out[pt] = v or None
            except Exception:
                out[pt] = None
        return out

    def last_price(self, symbol: str) -> float | None:
        """Ultimo prezzo scambiato."""
        resp = self._request("GET", "/api/v2/mix/market/ticker",
                             params={"symbol": symbol, "productType": PRODUCT})
        try:
            d = (resp.get("data") or [])
            d = d[0] if isinstance(d, list) else d
            raw = d.get("lastPr") if d.get("lastPr") is not None else d.get("last")
            px = float(raw) if raw is not None else 0.0
            return px if px > 0 else None
        except Exception:
            return None


def _fmt(x) -> str:
    """Numero come stringa decimale piena (niente notazione scientifica, che Bitget
    rifiuta su size piccole)."""
    if not isinstance(x, float):
        return str(x)
    from decimal import Decimal
    s = format(Decimal(repr(x)), "f")        # repr: la rappresentazione piu' breve fedele
    return s.rstrip("0").rstrip(".") if "." in s else s


def _fmt_lev(x) -> str:
    """Leva come stringa: intera se e' un intero (5 non 5.0), altrimenti decimale."""
    try:
        f = float(x)
        return str(int(f)) if f == int(f) else str(f)
    except (TypeError, ValueError):
        return str(x)


def _fee_of(d: dict) -> float:
    """Commissione REALE di un ordine/fill UTA v3."""
    fd = d.get("feeDetail")
    if isinstance(fd, list) and fd:
        tot = 0.0
        for it in fd:
            if not isinstance(it, dict):
                continue
            try:
                tot += float(it.get("fee") or 0)
            except (TypeError, ValueError):
                pass
        return abs(tot)
    if isinstance(fd, str) and fd.strip().startswith("{"):
        try:                       # forma v2: stringa JSON con totalFee per valuta
            import json as _json
            obj = _json.loads(fd)
            for v in obj.values():
                if isinstance(v, dict) and v.get("totalFee") is not None:
                    return abs(float(v["totalFee"]))
        except Exception:
            pass
    try:
        return abs(float(d.get("fee") or 0))
    except (TypeError, ValueError):
        return 0.0


def _first(d: dict, *keys):
    """Si guarda la PRESENZA,
    non la verita':"""
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def _f(x) -> float:
    """Float robusto: None/'' -> 0.0 (i campi Bitget arrivano come stringhe)."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _fnum(x):
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


import threading as _thr

_MKT = "https://api.bitget.com"
_kl_cache = {}
_kl_lock = _thr.Lock()
_KL_TTL = 5
_tk_cache = {}
_TK_TTL = 1.5
_rules_cache = {}
_RULES_TTL = 3600

# interval "Bybit-style" dell'app -> granularity Bitget v2
_GRAN = {"1": "1m", "3": "3m", "5": "5m", "15": "15m", "30": "30m",
         "60": "1H", "120": "2H", "240": "4H", "360": "6H", "720": "12H",
         "D": "1D", "W": "1W", "M": "1M"}


def _pub_get(path: str, params: dict, demo: bool = False) -> dict:
    """GET su un endpoint di mercato Bitget."""
    delay = 0.5
    for attempt in range(3):
        try:
            headers = None
            _t0 = time.time()
            r = requests.get(_MKT + path, params=params, headers=headers, timeout=10)
            _ms = int((time.time() - _t0) * 1000)
            _sym = (params or {}).get("symbol") or "-"
            if r.status_code == 429:
                xlog.warning("BITGET PUB  GET %s sym=%s -> HTTP 429 %dms (tentativo %d/3)",
                             path, _sym, _ms, attempt + 1)
            if r.status_code == 429 and attempt < 2:
                _sleep_ra(r, delay); delay = min(delay * 2, 3.2); continue
            data = r.json()
            # anche il rate-limit "applicativo" (code Bitget, non solo HTTP 429) va ritentato
            if str(data.get("code")) in ("429", "30001", "30007") and attempt < 2:
                _sleep_ra(r, delay); delay = min(delay * 2, 3.2); continue
            try:
                _code = str(data.get("code"))
                _fn = xlog.info if _code == "00000" else xlog.warning
                _fn("BITGET PUB  GET %s sym=%s -> code=%s %dms%s%s",
                    path, _sym, _code, _ms,
                    f" (tentativo {attempt + 1})" if attempt else "",
                    "" if _code == "00000" else f" msg={str(data.get('msg'))[:80]}")
            except Exception:
                pass
            return data
        except Exception as e:
            _sym = (params or {}).get("symbol") or "-"
            if attempt < 2:
                xlog.warning("BITGET PUB  GET %s sym=%s -> ECCEZIONE %s: %s "
                             "(tentativo %d/3, riprovo fra %.1fs)", path, _sym,
                             type(e).__name__, str(e)[:120], attempt + 1, delay)
                time.sleep(delay); delay = min(delay * 2, 3.2); continue
            xlog.error("BITGET PUB  GET %s sym=%s -> FALLITA dopo 3 tentativi: %s: %s",
                       path, _sym, type(e).__name__, str(e)[:160])
            return {"code": "http", "data": None}
    return {"code": "http", "data": None}


def _sleep_ra(resp, default_delay: float):
    """Dorme rispettando Retry-After se presente, altrimenti il backoff calcolato."""
    try:
        ra = resp.headers.get("Retry-After")
        if ra:
            time.sleep(min(float(ra), 5.0)); return
    except (TypeError, ValueError):
        pass
    time.sleep(default_delay)


def bitget_funding_history(symbol: str, start_ms: int, end_ms: int,
                           demo: bool = False) -> list:
    """Storico funding Bitget: [(ts_ms, rate), ...] cronologico, per il backtest."""
    out, end = [], int(end_ms)
    for _ in range(20):                       # paginazione a ritroso, cap di sicurezza
        params = {"symbol": symbol, "productType": PRODUCT, "pageSize": "100"}
        resp = _pub_get("/api/v2/mix/market/history-fund-rate", params, demo=demo)
        if str(resp.get("code")) != "00000":
            break
        rows = resp.get("data") or []
        if not rows:
            break
        batch = []
        for r in rows:
            try:
                ts = int(r.get("fundingTime") or r.get("settleTime") or 0)
                rt = float(r.get("fundingRate") or 0)
            except (TypeError, ValueError):
                continue
            if ts and start_ms <= ts <= end_ms:
                batch.append((ts, rt))
        out.extend(batch)
        if len(rows) < 100 or not batch:
            break
        end = min(t for t, _ in batch) - 1
        if end <= start_ms:
            break
    return sorted(set(out))


def bitget_klines_range(symbol: str, interval: str = "1", limit: int = 200,
                        end_ms: int | None = None, demo: bool = False) -> list:
    """Candele STORICHE [ts,o,h,l,c,v] in ordine cronologico, fino a `end_ms` (escluso)."""
    gran = _GRAN.get(str(interval), "1m")
    params = {"symbol": symbol, "productType": PRODUCT, "granularity": gran,
              "limit": min(int(limit or 200), 1000)}
    if end_ms:
        params["endTime"] = int(end_ms)
    resp = _pub_get("/api/v2/mix/market/history-candles", params, demo=demo)
    if str(resp.get("code")) != "00000":
        # history-candles copre lo storico profondo; su alcuni symbol/granularita' Bitget
        # risponde solo su market/candles. Si ripiega invece di far fallire il backtest.
        resp = _pub_get("/api/v2/mix/market/candles", params, demo=demo)
        if str(resp.get("code")) != "00000":
            raise RuntimeError(f"Bitget kline storiche {symbol}: "
                               f"{resp.get('msg') or resp.get('code')}")
    out = []
    for r in (resp.get("data") or []):
        try:
            out.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                        float(r[4]), float(r[5])])
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda k: k[0])
    return out


def bitget_klines(symbol: str, interval: str = "1", limit: int = 200,
                  demo: bool = False) -> list:
    """Candele [ts, o, h, l, c, v] in ordine CRONOLOGICO, come get_klines Bybit."""
    gran = _GRAN.get(str(interval), "1m")
    key = (symbol, gran, int(limit or 200), bool(demo))
    now = time.time()
    with _kl_lock:
        hit = _kl_cache.get(key)
        if hit and now - hit[0] < _KL_TTL:
            return hit[1]
    _pars = {"symbol": symbol, "productType": PRODUCT, "granularity": gran, "limit": limit}
    resp = _pub_get("/api/v2/mix/market/candles", _pars, demo=demo)
    if str(resp.get("code")) != "00000" and demo:
        log.warning("Bitget %s: candele demo non disponibili, ripiego sul mercato "
                    "pubblico (i prezzi possono differire da quelli di esecuzione)", symbol)
        resp = _pub_get("/api/v2/mix/market/candles", _pars)
    if str(resp.get("code")) != "00000":
        raise RuntimeError(f"Bitget kline error {symbol}: {resp.get('msg') or resp.get('code')}")
    rows = resp.get("data") or []
    out = []
    for r in rows:
        try:
            out.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]),
                        float(r[4]), float(r[5])])
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda x: x[0])          # cronologico garantito
    if not out:
        raise RuntimeError(f"nessuna candela Bitget per {symbol} ({gran}): symbol inesistente?")
    with _kl_lock:
        if len(_kl_cache) > 500:
            _expired = [k for k, v in _kl_cache.items() if now - v[0] >= _KL_TTL]
            for k in _expired:
                _kl_cache.pop(k, None)
            if len(_kl_cache) > 500:
                for k in sorted(_kl_cache, key=lambda kk: _kl_cache[kk][0])[:len(_kl_cache) - 400]:
                    _kl_cache.pop(k, None)
        _kl_cache[key] = (now, out)
    return out


def bitget_last_price(symbol: str, demo: bool = False) -> float | None:
    """Ultimo prezzo scambiato, o None se non ottenibile."""
    tk = bitget_ticker(symbol, demo=demo)
    return (tk or {}).get("last")


def bitget_ticker(symbol: str, demo: bool = False):
    """{'last': ultimo scambio, 'mark': mark price} come ticker_prices Bybit.
    I valori possono essere None: significa "l'exchange non me l'ha dato", e chi chiama
    deve mostrare "—", non un numero."""
    now = time.time()
    key = (symbol, bool(demo))
    hit = _tk_cache.get(key)
    if hit and now - hit[0] < _TK_TTL:
        return hit[1]
    resp = _pub_get("/api/v2/mix/market/ticker",
                    {"symbol": symbol, "productType": PRODUCT}, demo=demo)
    if str(resp.get("code")) != "00000" and demo:
        # il demo non espone questo symbol: meglio il prezzo del mainnet che nessun prezzo
        resp = _pub_get("/api/v2/mix/market/ticker",
                        {"symbol": symbol, "productType": PRODUCT})
    if str(resp.get("code")) != "00000":
        return None
    d = resp.get("data") or []
    d = d[0] if isinstance(d, list) and d else (d if isinstance(d, dict) else {})
    _last = _first(d, "lastPr", "last")
    _mark = _first(d, "markPrice")
    try:
        out = {"last": float(_last) if _last is not None else None,
               "mark": float(_mark) if _mark is not None else None}
    except (TypeError, ValueError):
        return None
    if out["mark"] is None and out["last"] is None:
        return None
    _tk_cache[key] = (now, out)
    return out


_instr_cache = {}
_INSTR_TTL = 3600
_dead_syms = {}          # (demo, symbol) -> ts primo rifiuto (condiviso tra i bot)
_DEAD_TTL = 86400


def mark_dead_symbol(symbol: str, demo: bool = True):
    """Registra una coppia rifiutata dall'exchange (25100 & co.)."""
    _dead_syms[(bool(demo), symbol)] = time.time()


def is_dead_symbol(symbol: str, demo: bool = True) -> bool:
    key = (bool(demo), symbol)
    ts = _dead_syms.get(key)
    if not ts:
        return False
    if time.time() - ts > _DEAD_TTL:
        _dead_syms.pop(key, None)
        return False
    return True


def bitget_tradable_symbols(demo: bool = True):
    """Set dei symbol REALMENTE negoziabili sul conto UTA (endpoint instruments v3).
    None se non determinabile (in quel caso non si filtra: meglio non azzerare
    l'universo per un endpoint che non risponde)."""
    key = bool(demo)
    hit = _instr_cache.get(key)
    if hit and time.time() - hit[0] < _INSTR_TTL:
        return hit[1]
    try:
        data = _pub_get("/api/v3/market/instruments", {"category": PRODUCT}, demo=demo)
        if str(data.get("code")) != "00000":
            return None
        d = data.get("data")
        rows = d.get("list") if isinstance(d, dict) else d
        out = set()
        for it in (rows or []):
            sym = it.get("symbol")
            st = str(it.get("status") or "").lower()
            if sym and st in ("", "online", "normal", "listed"):
                out.add(sym)
        if not out:
            return None
        _instr_cache[key] = (time.time(), out)
        return out
    except Exception:
        return None


def bitget_orderbook(symbol: str, depth: int = 25, demo: bool = False):
    """Book Bitget (merge-depth v2 pubblico) normalizzato come Bybit: (bids, asks) con
    righe [price, size]. None se non disponibile."""
    _p = {"symbol": symbol, "productType": PRODUCT, "limit": str(depth)}
    resp = _pub_get("/api/v2/mix/market/merge-depth", _p, demo=demo)
    if str(resp.get("code")) != "00000" and demo:
        resp = _pub_get("/api/v2/mix/market/merge-depth", _p)
    if str(resp.get("code")) != "00000":
        return None
    d = resp.get("data") or {}
    bids = d.get("bids") or []
    asks = d.get("asks") or []
    if not bids or not asks:
        return None
    return bids, asks


def bitget_instrument_rules(symbol: str, demo: bool = False):
    """{qty_step, min_qty, max_qty, tick_size} come get_instrument_rules Bybit."""
    now = time.time()
    key = (symbol, bool(demo))
    hit = _rules_cache.get(key)
    if hit and now - hit[0] < _RULES_TTL:
        return hit[1]
    _p = {"productType": PRODUCT, "symbol": symbol}
    resp = _pub_get("/api/v2/mix/market/contracts", _p, demo=demo)
    if str(resp.get("code")) != "00000" and demo:
        resp = _pub_get("/api/v2/mix/market/contracts", _p)
    if str(resp.get("code")) != "00000":
        return None
    lst = resp.get("data") or []
    if not lst:
        return None
    c = lst[0]
    try:
        price_place = int(c.get("pricePlace") or 0)
        price_step = float(c.get("priceEndStep") or 1)
        vol_place = int(c.get("volumePlace") or 0)
        rules = {
            "qty_step": 10 ** (-vol_place) if vol_place > 0 else 1.0,
            "min_qty": float(c.get("minTradeNum") or 0),
            "max_qty": float(c.get("maxTradeNum") or 1e12),
            "tick_size": price_step * (10 ** (-price_place)),
        }
    except (TypeError, ValueError):
        return None
    _rules_cache[key] = (now, rules)
    return rules
