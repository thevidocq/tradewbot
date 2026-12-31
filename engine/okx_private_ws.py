"""COME SI EVITA LA POSIZIONE FANTASMA
-----------------------------------
Il rischio del push e' opposto a quello del polling: non un dato vecchio, ma un dato
che NON ARRIVA MAI. Se una chiusura non venisse notificata, lo specchio terrebbe in
vita una posizione che sull'exchange non c'e' piu'. Tre difese, tutte fondate su dati
reali e nessuna su una stima:

- LIVENESS: si serve dallo specchio solo se il socket e' connesso, il login e' passato
  e l'ultimo pong e' recente. Socket morto = specchio invalido = REST.
- RISINCRONIA: ogni RESYNC_S una GET REST sostituisce l'INTERA mappa posizioni. Un
  eventuale fantasma dura al massimo quella finestra, e il dato con cui si sostituisce
  e' comunque dell'exchange.
- SPORCO DOPO UN ORDINE: appena mandiamo un ordine, lo specchio di quel contratto e'
  marcato sporco e non viene servito finche' non arriva un push piu' recente
  dell'ordine (`uTime`). Senza, `get_position` subito dopo un'apertura poteva
  rispondere con lo stato PRECEDENTE all'ordine.

Ordinamento: si applica un aggiornamento solo se il suo `uTime` e' >= a quello gia'
in mano per lo stesso instId. E' l'unica protezione dal riordino che OKX permette su
questo canale (niente numero di sequenza come sui book): dichiarata, non simulata."""
import base64
import hashlib
import hmac
import json as _json
import logging
import os
import threading
import time

from engine import health

log = logging.getLogger("okx.ws")
xlog = logging.getLogger("exchange")

PING_S = 20.0            # OKX chiude il socket dopo 30s di silenzio
PONG_MAX_S = 45.0        # oltre: il socket e' considerato morto, si torna al REST
RESYNC_S = float(os.getenv("OKX_WS_RESYNC_S", "60") or 60)
DIRTY_RESYNC_S = 5.0     # sporco da piu' di tot: si forza la risincronia REST
DB_MIN_S = float(os.getenv("OKX_WS_DB_MIN_S", "300") or 300)
# tetto di righe: la pulizia a tempo non basta se un giorno si alza la frequenza.
EVENT_MAX_ROWS = int(os.getenv("OKX_WS_EVENT_MAX", "200000") or 200000)
EVENT_KEEP_DAYS = float(os.getenv("OKX_WS_EVENT_DAYS", "7") or 7)
AUTH_RETRY_S = 300.0     # dopo un rifiuto della chiave: si riprova piano, non ogni 2s
CHIUSE_KEEP_S = 6 * 3600   # per quanto si ricorda una chiusura gia' avvenuta
LOGIN_MAX_S = 15.0       # connessi ma senza risposta al login: si dichiara e si cambia
# codici OKX che significano "questa chiave non vale QUI" (non un guasto passeggero)
_AUTH_CODES = ("60032", "60005", "60006", "60007", "60009", "60022", "50111", "50113")

_registry: dict = {}
_ultimo_uso: dict = {}
IDLE_MAX_S = float(os.getenv("OKX_WS_IDLE_MAX_S", "1800") or 1800)
_reg_lock = threading.Lock()


def enabled() -> bool:
    """Il canale privato si puo' spegnere senza toccare il codice:"""
    return (os.getenv("OKX_PRIVATE_WS", "1") or "1").strip() not in ("0", "false", "no")


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _acct_tag(api_key: str) -> str:
    """Impronta breve della chiave, per i log e per il registro a DB.
    La chiave in chiaro non finisce MAI ne' nei log ne' nel database."""
    return hashlib.sha256((api_key or "").encode()).hexdigest()[:12]


def _private_urls(network: str) -> list:
    """Endpoint WS privati, negli stessi domini regionali del REST."""
    forced = os.getenv("OKX_WS_PRIVATE_URL")
    if forced:
        return [forced]
    net = (network or "").lower()
    demo = net.startswith("demo")
    if demo:
        if net.endswith("_eea"):
            return ["wss://wseeapap.okx.com:8443/ws/v5/private"]
        return ["wss://wspap.okx.com:8443/ws/v5/private"]
    hosts = (["wseea.okx.com:8443", "ws.okx.com:8443"] if net.endswith("_eea")
             else ["ws.okx.com:8443"])
    return [f"wss://{h}/ws/v5/private" for h in hosts]


def _log_event(exchange: str, acct: str, network: str, channel: str,
               inst_id: str, payload: dict):
    """Registro append-only di cio' che l'exchange ha mandato, GREZZO.

    Si scrive la riga come e' arrivata: se un giorno bisogna capire perche' una
    posizione e' finita in un certo stato, la risposta deve stare nel database, non
    nella ricostruzione a posteriori di quello che il codice PENSAVA di aver visto."""
    try:
        from db import q, now, safe_json_dumps
        q("INSERT INTO exchange_events (ts, exchange, account, network, channel, "
          "inst_id, payload) VALUES (?,?,?,?,?,?,?)",
          (now(), exchange, acct, network, channel, inst_id or None,
           safe_json_dumps(payload)), commit=True)
    except Exception as e:
        log.warning("registro eventi %s/%s non scritto: %s", channel, inst_id, str(e)[:120])


def _prune_events():
    """Pulizia del registro: per ETA' e per NUMERO."""
    try:
        from db import q, now
        q("DELETE FROM exchange_events WHERE ts < ?",
          (now() - int(EVENT_KEEP_DAYS * 86400),), commit=True)
        _row = q("SELECT COUNT(*) AS n FROM exchange_events", one=True)
        _n = (_row["n"] if _row is not None else 0) or 0
        if _n > EVENT_MAX_ROWS:
            q("DELETE FROM exchange_events WHERE id NOT IN "
              "(SELECT id FROM exchange_events ORDER BY id DESC LIMIT ?)",
              (EVENT_MAX_ROWS,), commit=True)
            log.info("registro eventi: %s righe -> tagliato a %s (tetto)",
                     _n, EVENT_MAX_ROWS)
    except Exception as e:
        log.warning("pulizia registro eventi fallita: %s", str(e)[:120])


class OKXPrivateChannel:
    """Un socket privato per conto (dominio + demo + chiave). Condiviso da tutti i bot
    che usano quelle credenziali: lo stato del conto e' uno solo.

      - `self._stop = Event()` shadowa il METODO `Thread._stop` -> muore a `is_alive()`;
      - il metodo `_handle()` viene shadowato DALL'ATTRIBUTO `Thread._handle`, che su
        Python 3.13 e' un `_thread._ThreadHandle` -> "object is not callable".

    Due collisioni, due direzioni opposte, lo stesso messaggio inutile. E l'insieme dei
    nomi pericolosi CAMBIA CON LA VERSIONE di Python: `_handle` non esiste su 3.12 (dove
    girano i test) ed esiste su 3.13 (dove gira il container), quindi nessun controllo
    fatto in locale poteva vederlo.

    Con la composizione il thread e' un attributo, non un antenato: i nostri nomi vivono
    in casa nostra e la famiglia di difetti si chiude per costruzione, non a forza di
    rinomine."""

    def __init__(self, api_key: str, api_secret: str, passphrase: str,
                 base: str, network: str, demo: bool):
        self._thread = None
        self.api_key = api_key
        self.api_secret = api_secret
        self.passphrase = passphrase or ""
        self.base = base
        self.network = network or ""
        self.demo = bool(demo)
        self.tag = _acct_tag(api_key)

        self._lock = threading.RLock()
        self._positions: dict = {}     # instId -> riga GREZZA OKX
        self._account: dict = {}       # riga GREZZA del canale account
        self._ready: set = set()       # canali che hanno ricevuto almeno un push
        self._dirty: dict = {}         # instId -> ts della marcatura ("" = tutto il conto)
        self._last_msg = 0.0
        self._last_pong = 0.0
        self._connected = False
        self._login_ok = False
        self._last_resync = 0.0
        self._last_prune = 0.0
        self._db_last: dict = {}       # instId -> ts ultima scrittura a registro
        self._chiuse: dict = {}
        self._url_i = 0
        self._fails = 0        # fallimenti consecutivi di connessione (throttle del log)
        self._auth_failed = False   # la chiave e' stata rifiutata da questo endpoint
        self._auth_warned = False
        self._abbandonato = False
        self._halt = threading.Event()
        self._ws = None
        self._err = ""

    # ------------------------------------------------------------------ stato
    def live(self) -> bool:
        """Lo specchio si puo' usare? Connesso, autenticato e con un pong recente.
        Nota: la LIVENESS non e' l'eta' del dato. Se il conto e' fermo OKX non manda
        nulla, e va benissimo: "nessun aggiornamento" su un socket vivo significa
        "non e' cambiato niente", non "non lo so". A dire "non lo so" e' il socket
        morto, ed e' li' che si torna al REST."""
        if self._halt.is_set() or not self._connected or not self._login_ok:
            return False
        return (time.time() - self._last_pong) < PONG_MAX_S

    def positions_rows(self, inst_type: str = "", inst_ids=None) -> list | None:
        """Righe posizione dell'exchange, GREZZE. None = "non lo so" (specchio non
        utilizzabile): il chiamante deve chiedere in REST, non assumere zero."""
        if not self.live() or "positions" not in self._ready:
            return None
        with self._lock:
            if "" in self._dirty:
                return None           # marcatura sull'INTERO conto: non si sa niente
            if inst_ids is None:
                if self._dirty:
                    return None
            else:
                _voluti = set(inst_ids)
                if _voluti & set(self._dirty):
                    return None
            rows = []
            for inst, r in self._positions.items():
                if inst_type and (r.get("instType") or "") != inst_type:
                    continue
                rows.append(dict(r))
            return rows

    def account_row(self) -> dict | None:
        if not self.live() or "account" not in self._ready:
            return None
        with self._lock:
            return dict(self._account) if self._account else None

    def chiusa_da(self, inst_id: str):
        """Quando l'exchange ha comunicato pos=0 per questo contratto, o None."""
        if not self.live():
            return None
        with self._lock:
            return self._chiuse.get(inst_id)

    def mark_dirty(self, inst_id: str = ""):
        """Da chiamare SUBITO dopo un ordine/uno stop: da qui lo specchio di quel
        contratto non e' piu' attendibile finche' l'exchange non conferma con un push
        piu' recente. Con instId vuoto si marca l'intero conto."""
        with self._lock:
            self._dirty[inst_id or ""] = time.time()

    def status(self) -> dict:
        with self._lock:
            _age = round(time.time() - self._last_msg, 1) if self._last_msg else None
            return {"account": self.tag, "network": self.network, "demo": self.demo,
                    "connected": self._connected, "login": self._login_ok,
                    "live": self.live(), "channels": sorted(self._ready),
                    "positions": len(self._positions),
                    "dirty": sorted(self._dirty), "chiuse": sorted(self._chiuse),
                    "last_msg_age_s": _age,
                    "error": self._err}

    # ------------------------------------------------------- REST (risincronia)
    def _rest_positions(self) -> list | None:
        """Snapshot REST completo delle posizioni."""
        return self._rest_positions_by_type()

    def _rest_positions_by_type(self) -> list | None:
        from engine.exchange_okx import _iso_ts
        _rows = []
        for _it in ("SWAP", "FUTURES"):
            _r = self._rest_positions_one(_it, _iso_ts)
            if _r is None:
                # Snapshot incompleto: le posizioni del tipo non letto sembrerebbero chiuse.
                return None
            _rows.extend(_r)
        return _rows

    def _rest_positions_one(self, inst_type: str, _iso_ts) -> list | None:
        path = f"/api/v5/account/positions?instType={inst_type}"
        ts = _iso_ts()
        msg = ts + "GET" + path
        sign = base64.b64encode(hmac.new(self.api_secret.encode(), msg.encode(),
                                         hashlib.sha256).digest()).decode()
        headers = {"OK-ACCESS-KEY": self.api_key, "OK-ACCESS-SIGN": sign,
                   "OK-ACCESS-PASSPHRASE": self.passphrase,
                   "OK-ACCESS-TIMESTAMP": ts, "Content-Type": "application/json"}
        if self.demo:
            headers["x-simulated-trading"] = "1"
        try:
            import requests
            r = requests.get(self.base + path, headers=headers, timeout=10)
            data = r.json()
        except Exception as e:
            xlog.warning("OKX    WS   risincronia REST %s fallita (%s): specchio "
                         "invariato", inst_type, str(e)[:90])
            return None
        if str(data.get("code")) != "0":
            xlog.warning("OKX    WS   risincronia REST %s code=%s %s: specchio "
                         "invariato", inst_type, data.get("code"),
                         str(data.get("msg"))[:80])
            return None
        return data.get("data") or []

    def _resync(self):
        _inizio = time.time()
        rows = self._rest_positions()
        if rows is None:
            return        # F10: "non ho potuto chiedere" non e' "non c'e'": non si svuota nulla
        with self._lock:
            _nuove = {r.get("instId"): r for r in rows if r and r.get("instId")}
            # L'endpoint REST puo' essere in ritardo sul canale: a parita' di contratto
            # vince la riga piu' recente, anche quando dice che la posizione e' chiusa.
            for _i, _r in self._positions.items():
                _ut_r, _ut_n = _f(_r.get("uTime")), _f((_nuove.get(_i) or {}).get("uTime"))
                if _i in _nuove and _ut_r and _ut_n and _ut_r > _ut_n:
                    _nuove[_i] = _r
            for _i, _r in self._positions.items():
                if _f(_r.get("pos")) != 0 and _f((_nuove.get(_i) or {}).get("pos")) == 0:
                    self._chiuse.setdefault(_i, time.time())
            for _i in list(self._chiuse):
                if _f((_nuove.get(_i) or {}).get("pos")) != 0:
                    self._chiuse.pop(_i, None)
            self._positions = _nuove
            self._ready.add("positions")
            for _i in [k for k, t in self._dirty.items() if t < _inizio]:
                self._dirty.pop(_i, None)     # quelle nate durante la lettura restano
            self._last_resync = time.time()
        log.info("OKX %s: risincronia REST — %s posizioni sullo specchio", self.tag,
                 len(rows))

    # -------------------------------------------------------------- push in arrivo
    def _apply_positions(self, rows: list):
        _nowt = time.time()
        for r in rows:
            inst = r.get("instId")
            if not inst:
                continue
            _da_svegliare = None
            with self._lock:
                prev = self._positions.get(inst)
                _ut, _pu = _f(r.get("uTime")), _f((prev or {}).get("uTime"))
                if prev and _ut and _pu and _ut < _pu:
                    log.debug("OKX %s: push %s scartato (uTime %s < %s)", self.tag,
                              inst, _ut, _pu)
                    continue          # arrivato fuori ordine: vince il piu' recente
                changed = (not prev or _f(prev.get("pos")) != _f(r.get("pos"))
                           or _f(prev.get("avgPx")) != _f(r.get("avgPx")))
                if _f(r.get("pos")) == 0:
                    if inst not in self._chiuse:
                        self._chiuse[inst] = _ut / 1000.0 if _ut else _nowt
                        log.info("OKX %s: %s CHIUSA sull'exchange (pos=0)",
                                 self.tag, inst)
                        _da_svegliare = inst
                        if len(self._chiuse) > 50:
                            _limite = _nowt - CHIUSE_KEEP_S
                            for _k in [k for k, v in self._chiuse.items()
                                       if v < _limite]:
                                self._chiuse.pop(_k, None)
                else:
                    self._chiuse.pop(inst, None)   # riaperta: l'evento decade
                self._positions[inst] = r
                self._ready.add("positions")
                _d = self._dirty.get(inst)
                if _d is not None and _ut and _ut / 1000.0 >= _d:
                    self._dirty.pop(inst, None)     # confermato dall'exchange
                # la marcatura GLOBALE non si toglie qui: un push su un contratto non
                # dice niente sugli altri. La toglie la risincronia, che li vede tutti.
                _due = _nowt - self._db_last.get(inst, 0) >= DB_MIN_S
            if _da_svegliare:
                try:
                    from engine.manager import chiusura_dall_exchange
                    chiusura_dall_exchange(_da_svegliare, self.tag)
                except Exception as e:
                    log.warning("OKX %s: campanello di chiusura non suonato: %s",
                                self.tag, str(e)[:110])
                _da_svegliare = None
            # un CAMBIO di size o di entry e' un evento e si scrive sempre; il resto
            # (uPnL e mark che si muovono col mercato) e' campionato, o il registro
            # diventa un tick-by-tick inutile da leggere.
            if changed or _due:
                self._db_last[inst] = _nowt
                _log_event("okx", self.tag, self.network, "positions", inst, r)

    def _apply_account(self, rows: list):
        for r in rows:
            if not r:
                continue
            with self._lock:
                self._account = r
                self._ready.add("account")
            _log_event("okx", self.tag, self.network, "account", None, r)

    def _apply_orders(self, rows: list):
        """Solo registro. Gli ordini NON toccano lo stato delle posizioni: dedurre una
        posizione dai fill e' un calcolo nostro, ed e' esattamente cio' che non si fa.
        Un fill marca pero' il contratto come SPORCO: l'exchange sta per mandare la
        posizione aggiornata, e fino ad allora lo specchio non va servito."""
        for r in rows:
            if not r:
                continue
            inst = r.get("instId")
            if (r.get("state") or "") in ("filled", "partially_filled") and inst:
                self.mark_dirty(inst)
            _log_event("okx", self.tag, self.network, "orders", inst, r)

    # -------------------------------------------------------------------- socket
    def _guardiano(self, ws, conn_t: float):
        """Sorveglia la connessione DA FUORI e, se non progredisce, chiude il socket.

        Questo guardiano vive in un thread suo, non tocca la logica del canale e agisce
        in un modo solo: CHIUDE il socket. La chiusura fa fallire `recv()`, il ciclo si
        srotola dalla sua eccezione e la riconnessione riparte per la strada normale.
        Prima di chiudere scrive lo STATO — connesso, login, eta' dell'ultimo dato —
        perche' e' esattamente quello che serviva sapere e non c'era."""
        while not self._halt.is_set():
            if self._halt.wait(2):
                return
            if self._ws is not ws:
                return                      # e' un'altra connessione: questo ha finito
            _now = time.time()
            if not self._login_ok and _now - conn_t > LOGIN_MAX_S:
                _perche = f"nessuna risposta al login dopo {LOGIN_MAX_S:.0f}s"
            elif _now - self._last_pong > PONG_MAX_S:
                _perche = f"nessun dato dal socket da {_now - self._last_pong:.0f}s"
            else:
                continue
            log.warning("OKX %s: chiudo il socket — %s (connesso=%s login=%s "
                        "ultimo_dato=%.0fs fa)",
                        self.tag, _perche, self._connected, self._login_ok,
                        _now - self._last_msg if self._last_msg else -1)
            self._err = _perche
            # Lo stato va messo a terra PRIMA di chiudere: da questo istante il canale
            # non e' utilizzabile, e chi legge le posizioni deve tornare al REST anche
            # se il thread del ciclo restasse appeso.
            self._connected = False
            self._login_ok = False
            try:
                ws.close()
            except Exception:
                pass
            try:
                # `close()` puo' non bastare a sbloccare una lettura gia' in corso.
                # `shutdown` sul socket sottostante la fa fallire subito.
                import socket as _sk
                ws.sock.shutdown(_sk.SHUT_RDWR)
            except Exception:
                pass
            for _ in range(20):
                if self._halt.wait(0.5) or self._ws is not ws:
                    return                  # si e' sganciato: riprovera' lui, con backoff
            self._abbandonato = True
            self._halt.set()
            log.warning("OKX %s: il ciclo non si e' sbloccato dopo la chiusura del "
                        "socket — canale ABBANDONATO, ne verra' creato uno nuovo al "
                        "prossimo utilizzo", self.tag)
            return

    def _login_payload(self) -> str:
        ts = str(int(time.time()))
        msg = ts + "GET" + "/users/self/verify"
        sign = base64.b64encode(hmac.new(self.api_secret.encode(), msg.encode(),
                                         hashlib.sha256).digest()).decode()
        return _json.dumps({"op": "login", "args": [{
            "apiKey": self.api_key, "passphrase": self.passphrase,
            "timestamp": ts, "sign": sign}]})

    def _subscribe_payload(self) -> str:
        return _json.dumps({"op": "subscribe", "args": [
            {"channel": "positions", "instType": "ANY"},
            {"channel": "orders", "instType": "ANY"},
            {"channel": "account"}]})

    def _on_message(self, msg: dict):
        ev = msg.get("event")
        if ev == "login":
            if str(msg.get("code")) == "0":
                self._login_ok = True
                self._err = ""
                log.info("OKX %s: login WS privato OK (%s)", self.tag,
                         "demo" if self.demo else "live")
            else:
                self._login_ok = False
                self._err = f"login {msg.get('code')}: {str(msg.get('msg'))[:80]}"
                log.warning("OKX %s: login privato RIFIUTATO: %s", self.tag, self._err)
                xlog.warning("OKX    WS   login privato RIFIUTATO: %s", self._err)
            return
        if ev == "subscribe":
            log.info("OKX %s: sottoscritto %s", self.tag,
                     (msg.get("arg") or {}).get("channel"))
            return
        if ev == "error":
            self._err = f"{msg.get('code')}: {str(msg.get('msg'))[:100]}"
            _code = str(msg.get("code") or "")
            if _code in _AUTH_CODES:
                self._auth_failed = True
                if not self._auth_warned:
                    self._auth_warned = True
                    _msg = (f"canale privato NON attivo: la chiave e' RIFIUTATA da "
                            f"{self.base} ({self._err}). Le posizioni continuano a "
                            f"funzionare in REST. Se il conto e' regionale (EEA/US), "
                            f"l'endpoint WS del demo globale puo' non conoscere questa "
                            f"chiave: in tal caso serve OKX_WS_PRIVATE_URL.")
                    log.warning("OKX %s: %s", self.tag, _msg)
                    xlog.warning("OKX    WS   %s: %s", self.tag, _msg)
            else:
                log.warning("OKX %s: errore dal canale privato: %s",
                            self.tag, self._err)
                xlog.warning("OKX    WS   errore canale privato: %s", self._err)
            return
        arg = msg.get("arg") or {}
        ch = arg.get("channel")
        rows = msg.get("data") or []
        if ch == "positions":
            self._apply_positions(rows)
        elif ch == "account":
            self._apply_account(rows)
        elif ch == "orders":
            self._apply_orders(rows)

    def _loop(self):
        backoff = 1
        while not self._halt.is_set():
            try:
                import websocket
            except ImportError:
                self._err = "websocket-client non installato"
                log.warning("OKX %s: websocket-client non installato — il canale "
                            "privato NON parte, si resta sul REST", self.tag)
                health.record("okx_ws_priv", False, self._err)
                return
            cands = _private_urls(self.network)
            url = cands[self._url_i % len(cands)]
            try:
                self._ws = websocket.create_connection(url, timeout=20)
                self._ws.settimeout(5)
                self._connected = True
                log.info("OKX %s: socket privato aperto su %s%s — attendo il login",
                         self.tag, url,
                         f" (dopo {self._fails} tentativi)" if self._fails else "")
                self._fails = 0
                self._abbandonato = False
                _conn_t = time.time()
                self._last_pong = _conn_t
                threading.Thread(target=self._guardiano, args=(self._ws, _conn_t),
                                 daemon=True,
                                 name=f"okx-priv-wd-{self.tag}").start()
                self._login_ok = False
                with self._lock:
                    self._ready.clear()      # dopo una riconnessione lo stato e' da rifare
                    self._dirty.clear()
                self._last_resync = 0.0
                self._ws.send(self._login_payload())
                _sent_sub = False
                _last_ping = time.time()
                self._last_pong = time.time()
                backoff = 1
                while not self._halt.is_set():
                    _nowt = time.time()
                    if self._login_ok and not _sent_sub:
                        self._ws.send(self._subscribe_payload())
                        _sent_sub = True
                    if _nowt - _last_ping >= PING_S:
                        self._ws.send("ping")
                        _last_ping = _nowt
                    if _nowt - self._last_pong > PONG_MAX_S:
                        raise RuntimeError(f"nessun pong da {PONG_MAX_S}s")
                    if not self._login_ok and _nowt - _conn_t > LOGIN_MAX_S:
                        raise RuntimeError(
                            f"connesso ma nessuna risposta al login dopo {LOGIN_MAX_S}s")
                        # NB: questo ramo vale solo se il ciclo gira. Il guardiano
                        # (`_guardiano`) copre il caso in cui non giri affatto.
                    with self._lock:
                        _dirty_since = (min(self._dirty.values())
                                        if self._dirty else None)
                    if (_sent_sub and (_nowt - self._last_resync >= RESYNC_S
                                       or (_dirty_since
                                           and _nowt - _dirty_since >= DIRTY_RESYNC_S))):
                        self._resync()
                    if _nowt - self._last_prune >= 3600:
                        self._last_prune = _nowt
                        _prune_events()
                    try:
                        raw = self._ws.recv()
                    except Exception as e:
                        if "timed out" in str(e).lower():
                            continue          # nessun dato: normale, il conto e' fermo
                        raise
                    if not raw:
                        break
                    self._last_msg = self._last_pong = time.time()
                    if raw == "pong":
                        continue
                    try:
                        self._on_message(_json.loads(raw))
                    except ValueError:
                        continue
                    health.record("okx_ws_priv", self.live(),
                                  f"{self.tag} {len(self._positions)} pos")
            except Exception as e:
                self._err = str(e)[:150]
                self._fails += 1
                if self._fails == 1 or self._fails % 10 == 0:
                    log.warning("OKX %s: canale privato %s caduto (%s), riprovo fra %ss "
                                "[tentativo %s]", self.tag, url, self._err, backoff,
                                self._fails)
                health.record("okx_ws_priv", False, self._err)
                self._url_i += 1
            finally:
                self._connected = False
                self._login_ok = False
                try:
                    if self._ws:
                        self._ws.close()
                except Exception:
                    pass
                self._ws = None
            if self._auth_failed:
                backoff = max(backoff, AUTH_RETRY_S)
            if self._halt.wait(backoff):
                break
            backoff = min(backoff * 2, 60)

    # ---------------------------------------------------- ciclo di vita (composizione)
    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name=f"okx-priv-{self.tag}")
            self._thread.start()

    def is_alive(self) -> bool:
        if self._abbandonato:
            return False
        return bool(self._thread and self._thread.is_alive())

    def stop(self):
        self._halt.set()


def get_channel(api_key: str, api_secret: str, passphrase: str,
                base: str, network: str, demo: bool):
    """Canale del conto, avviato al primo uso. None se il canale privato e' spento
    o se mancano le credenziali: il chiamante torna al REST senza accorgersene."""
    if not enabled() or not api_key or not api_secret:
        return None
    key = (base, bool(demo), _acct_tag(api_key))
    with _reg_lock:
        _raccogli_inutilizzati()
        ch = _registry.get(key)
        if ch is None or not ch.is_alive():
            if ch is not None:
                try:
                    ch.stop()
                except Exception:
                    pass
                log.info("OKX %s: canale privato sostituito (il precedente e' stato "
                         "fermato)", ch.tag)
            ch = OKXPrivateChannel(api_key, api_secret, passphrase, base, network, demo)
            _registry[key] = ch
            ch.start()
            log.info("OKX %s: canale privato avviato su %s (%s)", ch.tag, base,
                     "demo" if demo else "live")
        _ultimo_uso[key] = time.time()
        return ch


def _raccogli_inutilizzati():
    """Ferma i canali che nessuno chiede piu'. Da chiamare con `_reg_lock` preso."""
    _ora = time.time()
    for _k, _c in list(_registry.items()):
        if _ora - _ultimo_uso.get(_k, _ora) < IDLE_MAX_S:
            continue
        try:
            _c.stop()
        except Exception:
            pass
        _registry.pop(_k, None)
        _ultimo_uso.pop(_k, None)
        log.info("OKX %s: canale privato fermato — nessun bot lo usa da %.0f minuti",
                 _c.tag, IDLE_MAX_S / 60)


def channels_status() -> list:
    with _reg_lock:
        return [c.status() for c in _registry.values()]
