"""BotManager: un thread per bot running. Ogni tick:
1. fetch klines -> strategy.evaluate
2. decisione loggata SEMPRE (decision log)
3. open: risk engine -> (advisor LLM se attivo) -> broker -> trade + position
4. close: broker -> realized PnL -> daily_pnl -> check kill switch
5. snapshot equity

Al riavvio dell'app i bot 'running' vengono ripresi; per i live si riconcilia
lo stato locale con l'exchange prima di ripartire.
"""
import os
import json
import datetime as _dt
import logging
import threading
import time

from db import q, now
from security import decrypt
from engine.exchange import PaperBroker, LiveBroker, get_klines, ticker_prices
from engine.risk import (RiskVeto, validate_open, record_realized_pnl, check_daily_loss,
                        check_bot_drawdown, bot_realm, get_limits,
                        rileva_shock, attiva_shock)
from engine.strategies import REGISTRY
from engine.strategies.base import TIMEFRAME_MINUTES
from engine import scanner
from engine.exchange_okx import OrdineIncerto
from config import Config

log = logging.getLogger("manager")

# Oltre questa frazione della distanza dello stop, il prezzo si e' allontanato troppo dal
# prezzo su cui la strategia ha costruito il segnale.
SCARTO_SEGNALE_MAX = 0.5
# Sotto questa quota del capitale deciso, il bot non apre piu'.
CAPITALE_MIN_QUOTA = 0.2
# Quota della distanza dello stop che si puo' perdere fra segnale e ordine.
INGRESSO_PEGGIORE_MAX = 0.25


def params_bot(strategy: str, params_json) -> dict:
    """Parametri EFFETTIVI di un bot: default della strategia + quelli salvati."""
    try:
        salvati = json.loads(params_json or "{}") or {}
    except (TypeError, ValueError):
        salvati = {}
    difetto = getattr(REGISTRY.get(strategy), "default_params", None) or {}
    return {**difetto, **salvati}


_ORDER_LOCKS: dict[int, threading.RLock] = {}
_ORDER_LOCKS_GUARD = threading.Lock()


def _order_lock(bot_id: int) -> threading.RLock:
    """le due vie
    creano istanze BotRunner diverse, quindi il lock vive a livello di modulo, chiavato
    su bot_id."""
    with _ORDER_LOCKS_GUARD:
        lk = _ORDER_LOCKS.get(bot_id)
        if lk is None:
            lk = _ORDER_LOCKS[bot_id] = threading.RLock()
        return lk
from logging_setup import log_trade

# Lock per (user_id, symbol): serializza l'apertura di posizioni sullo stesso symbol tra bot
# diversi dello stesso utente. Senza, due bot su thread paralleli possono superare entrambi il
# controllo "doppia esposizione" prima che l'altro scriva la posizione (race condition TOCTOU)
# e aprire entrambi sulla stessa moneta, raddoppiando il rischio. Il lock chiude quella finestra.
_OPEN_LOCKS: dict = {}
_OPEN_LOCKS_GUARD = threading.Lock()


def _open_lock(user_id, symbol=None):
    """Serializza le aperture DELLO STESSO UTENTE.

    Il lock per utente e' strettamente piu' forte di quello per symbol: lo comprende,
    quindi la doppia esposizione resta protetta come prima e non serve annidare due lock
    (niente ordine di acquisizione da rispettare, niente deadlock possibile).

    Il costo, dichiarato: le aperture di uno stesso utente non avvengono piu' in
    parallelo. Il lock copre anche la chiamata all'exchange, che con il polling del fill
    puo' durare qualche secondo. E' accettabile perche' le aperture sono eventi rari e i
    tick vanno da 8 a 300 secondi — e perche' l'alternativa e' un cap di rischio che non
    tiene. `symbol` resta nella firma, non piu' nella chiave: i chiamanti non cambiano."""
    key = user_id
    with _OPEN_LOCKS_GUARD:
        lk = _OPEN_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _OPEN_LOCKS[key] = lk
        return lk


TICK_SECONDS = {"1": 8, "3": 12, "5": 15, "15": 45, "30": 90, "60": 120,
                "120": 240, "240": 300}  # frequenza valutazione per timeframe
EQUITY_EVERY = 60
SHOCK_OGNI = int(os.getenv("SHOCK_OGNI", "30") or 30)
MAX_CONSEC_ERRORS = 5


class _PositionRealigned(Exception):
    """Sollevata quando una chiusura trova la posizione reale su Bybit dal lato
    OPPOSTO al DB e riallinea il DB alla realtà. NON è un errore fatale: il loop la
    intercetta, non incrementa il contatore, e il prossimo tick opera col lato giusto.
    Evita il '110017 same side' in loop -> stop dopo 5 errori su posizioni stale."""
    pass


def px(v):
    """Formatta un prezzo mantenendo il valore REALE ma con decimali leggibili.
    Sceglie la precisione in base alla magnitudine: niente più 59.305846002478354.
    Cripto care (BTC ~64000) -> 2 decimali; medie (HYPE ~59) -> 4; micro (<1) -> 6."""
    if v is None:
        return "—"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    if v != v or v in (float('inf'), float('-inf')):   # nan o infinito
        return "—"
    if v == 0:
        return "0"
    a = abs(v)
    if a >= 1000:
        return f"{v:,.2f}"
    if a >= 1:
        return f"{v:.4f}"
    import math
    dec = min(12, max(6, 3 - int(math.floor(math.log10(a)))))
    return f"{v:.{dec}f}"

_fmt_px = px   # alias non-shadowed: dentro run() il nome 'px' e' una var locale (last_price),
               # questo permette comunque di formattare i prezzi nei log della gestione.


# ---------------------------------------------------------------------------
# HA (active-passive): interruttore di trading LOCALE all'istanza.
# Regola di ferro: SOLO l'istanza ATTIVA invia ordini all'exchange. In STANDBY il
# bot continua a girare e a monitorare, ma NON apre e NON chiude posizioni (gate sui
# due punti dove partono gli ordini). Cosi' due istanze accese non possono mai tradare
# insieme (niente ordini doppi su Bybit).
# Sta IN MEMORIA, non nel DB: il DB e' la cosa replicata, e una replica in ritardo
# potrebbe far credere allo standby di essere ancora attivo. Inoltre, in memoria un
# riavvio riparte SEMPRE dal default sicuro -> un nodo che torna su NON riprende a
# tradare da solo (niente failback automatico, che e' un classico autogol).
# Boot: ATTIVA in singola istanza (comportamento storico); STANDBY se HA_ENABLED.
# ---------------------------------------------------------------------------
_trading_lock = threading.Lock()
_trading_active = not Config.HA_ENABLED

def trading_active() -> bool:
    return _trading_active

def set_trading_active(active: bool) -> bool:
    """Promuove (True=ATTIVA) o degrada (False=STANDBY) QUESTA istanza. Da pannello admin."""
    global _trading_active
    with _trading_lock:
        _trading_active = bool(active)
    log.info("HA: questa istanza ora %s — trading %s",
             "ATTIVA" if _trading_active else "STANDBY", "ON" if _trading_active else "OFF")
    return _trading_active


def parse_blacklist(raw) -> set:
    """Elenco di symbol -> set normalizzato (UPPERCASE, senza spazi/duplicati/vuoti).
    Usato sia per l'enforcement nel runner sia per la normalizzazione lato API."""
    if not raw:
        return set()
    if isinstance(raw, (list, tuple, set)):
        _pezzi = [str(x) for x in raw]
    else:
        _t = str(raw)
        for _sep in (";", "\n", "\t", " "):
            _t = _t.replace(_sep, ",")
        _pezzi = _t.split(",")
    return {p.strip().upper() for p in _pezzi if p.strip()}


_bot_ex_cache = {}
_bot_net_cache = {}
_bot_demo_cache = {}


def _key_network(kid) -> str:
    """Rete della chiave, risolta UNA volta e in UN solo modo."""
    r = q("SELECT network, testnet FROM api_keys WHERE id=?", (kid,), one=True)
    if not r:
        return "mainnet"
    return (r["network"] or ("testnet" if r["testnet"] else "mainnet"))


def _bot_demo(bot) -> bool:
    """True se le letture di PREZZO di questo bot vanno fatte nell'ambiente simulato."""
    kid = bot.get("api_key_id")
    if not kid or (bot.get("mode") or "") == "paper":
        return False
    c = _bot_demo_cache.get(kid)
    if c is not None:
        return c
    from engine.exchanges import is_demo_network
    d = is_demo_network(_key_network(kid))
    _bot_demo_cache[kid] = d
    return d


def _bot_exchange(bot) -> str:
    """Exchange su cui opera il bot (dalla sua api_key)."""
    kid = bot.get("api_key_id")
    if not kid:
        return "bybit"
    c = _bot_ex_cache.get(kid)
    if c:
        return c
    kr = q("SELECT exchange FROM api_keys WHERE id=?", (kid,), one=True)
    ex = (kr["exchange"] if kr and kr["exchange"] else "bybit")
    _bot_ex_cache[kid] = ex
    return ex


JEV_USCITA_PAUSA = 20


def _bot_network(bot) -> str:
    """Rete su cui opera il bot (dalla sua api_key). Vuoto per paper o senza chiave."""
    kid = bot.get("api_key_id")
    if not kid:
        return ""
    c = _bot_net_cache.get(kid)
    if c is not None:
        return c
    kr = q("SELECT testnet, network FROM api_keys WHERE id=?", (kid,), one=True)
    net = ((kr["network"] or ("testnet" if kr["testnet"] else "mainnet")) if kr else "")
    _bot_net_cache[kid] = net
    return net


def _ex_label(bot) -> str:
    """Nome dell'exchange del bot come si scrive (Bybit / Bitget), preso dal registry:
    serve nei messaggi che l'utente legge, che prima dicevano "Bybit" a tutti."""
    ex = _bot_exchange(bot)
    try:
        from engine.exchanges import EXCHANGES
        return EXCHANGES.get(ex, {}).get("label") or ex.capitalize()
    except Exception:
        return ex.capitalize()


def _is_dead_symbol_err(e) -> bool:
    """True se l'errore d'ordine indica una coppia inesistente/delistata/non negoziabile
    su Bitget (25100/25101/25104/25105). Va SALTATA (marcata bad), non ritentata ogni
    tick: e' il caso tipico del demo, dove una coppia esiste sul feed pubblico ma non
    nell'ambiente paptrading e ogni ordine identico verrebbe rifiutato all'infinito."""
    s = str(e)
    return any(c in s for c in ("25100", "25101", "25104", "25105"))


SLIPPAGE_WARN_PCT = float(os.getenv("SLIPPAGE_WARN_PCT", "0.15") or 0.15)
AVVISO_OGNI_S = int(os.getenv("AVVISO_OGNI_S", "3600") or 3600)
_AVVISI_INVIATI: dict = {}
COOLDOWN_PROFIT_MIN = float(os.getenv("COOLDOWN_PROFIT_MIN", "0.0") or 0.0)
MAGISTER_MUTO_S = int(os.getenv("MAGISTER_MUTO_S", "3600") or 3600)
RECONCILE_S = int(os.getenv("RECONCILE_S", "30"))
# riconciliazione DENTRO il ciclo (prima girava solo all'avvio del runner).
STOP_SYNC_S = int(os.getenv("STOP_SYNC_S", "120"))
# rileggono dall'exchange i livelli di stop di una posizione gia' aperta.
_STOP_SYNC_LAST: dict = {}
STALE_POS_S = int(os.getenv("STALE_POS_S", "120"))
# interroga lo storico chiusure invece di fidarsi dell'elenco posizioni
KLINES_MAX_DRIFT = float(os.getenv("KLINES_MAX_DRIFT", "0.01"))

HIST_QTY_TOL = float(os.getenv("HIST_QTY_TOL", "0.001"))    # 0.1%

CONCENTRATION_WARN = float(os.getenv("CONCENTRATION_WARN", "0.60"))

ENTRY_DRIFT_MAX = float(os.getenv("ENTRY_DRIFT_MAX", "0.03"))
HIST_OPEN_SLACK_MS = 60_000                                  # 60s


def _hist_row_matches(row: dict, pos_qty, pos_side, opened_at) -> tuple:
    """Il record di chiusura `row` appartiene DAVVERO alla posizione descritta?
    Ritorna (ok: bool, motivo: str).

    Regola: si confrontano gli attributi che l'exchange espone (size, lato, apertura).
    Un attributo ASSENTE non e' un attributo verificato: non blocca, ma finisce nel
    motivo, cosi' un match "debole" resta leggibile nel log invece di sembrare certo."""
    weak = []
    # --- size: il discriminante piu' forte fra due posizioni sullo stesso symbol ---
    rq = row.get("qty")
    try:
        rq = float(rq) if rq is not None else None
    except (TypeError, ValueError):
        rq = None
    if rq is not None and pos_qty:
        _tol = max(abs(float(pos_qty)) * HIST_QTY_TOL, 1e-12)
        if abs(rq - abs(float(pos_qty))) > _tol:
            return False, (f"size del record {rq:g} != size della posizione "
                           f"{float(pos_qty):g} (tolleranza {HIST_QTY_TOL:.0%})")
    elif not rq:
        weak.append("size non esposta dall'exchange")

    # --- lato: un record di uno SHORT non puo' chiudere il nostro LONG ---
    rs = (row.get("side") or "").lower() or None
    ps = (str(pos_side or "").lower() or None)
    if rs and ps and rs != ps:
        return False, f"lato del record ({rs}) != lato della posizione ({ps})"
    if not rs:
        weak.append("lato non esposto")

    # --- apertura: un record aperto DOPO di noi e' di un'altra posizione ---
    # (il contrario non vale: una posizione ADOTTATA ha `opened_at` = adozione, quindi
    # posteriore alla sua apertura reale sull'exchange.)
    try:
        rc = int(row.get("createdTime") or 0)
    except (TypeError, ValueError):
        rc = 0
    if rc and opened_at:
        if rc > int(opened_at) * 1000 + HIST_OPEN_SLACK_MS:
            return False, ("il record appartiene a una posizione aperta DOPO la nostra "
                           f"({rc} > {int(opened_at) * 1000})")
    elif not rc:
        weak.append("apertura del record non esposta")

    if weak:
        return True, "match debole (" + ", ".join(weak) + ")"
    return True, "match pieno (size, lato, apertura)"


class KlinesUntrusted(RuntimeError):
    """Le candele divergono dal mercato oltre la soglia: nessuna decisione e' lecita."""


_WS_FALLBACK_VISTI: dict = {}


def klines_sufficienti(kl, strat, symbol: str) -> bool:
    """La serie ricevuta basta per gli indicatori di questa strategia?

        et_s = ema(c, te); et, et_prev = et_s[-1], et_s[-4]
        IndexError: list index out of range

    La strategia CHIEDE `needs_klines` candele (120) ma non verificava quante ne avesse
    RICEVUTE. Su un contratto appena quotato, o con poco storico sul simulato,
    l'exchange ne manda meno: gli indicatori lavorano su una serie corta e l'accesso al
    quart'ultimo valore esplode.

    Il controllo sta QUI e non dentro le strategie perche' il difetto non e' di una
    strategia: e' che si passa a valle una serie piu' corta di quella richiesta. Cosi'
    protegge anche quelle che oggi non contano gli elementi.

    Margine: si accetta fino al 20% in meno del richiesto — sotto, gli indicatori lunghi
    (EMA 50/200) darebbero comunque numeri senza significato."""
    _serve = max(int(getattr(strat, "needs_klines", 0) or 0), 30)
    _minimo = max(int(_serve * 0.8), 30)
    if kl and len(kl) >= _minimo:
        return True
    log.warning("%s: ricevute %s candele su %s richieste (minimo %s) — symbol saltato: "
                "gli indicatori su una serie cosi' corta non hanno significato",
                symbol, len(kl or []), _serve, _minimo)
    return False


def fetch_klines(symbol, interval, limit, category, testnet, exchange="bybit",
                 demo=False, network=""):
    """WS se abilitato e disponibile, altrimenti il REST classico. Il WS realtime e'
    Bybit-specifico: per altri exchange si va sempre di REST (coerente con l'exchange).
    Il fallback referenzia get_klines a livello di modulo: i test possono mockarlo."""
    _kl = None
    if Config.WS_ENABLED:
        try:
            from engine import ws_feed
            _kl = ws_feed.get_klines_rt(symbol, interval, limit, category, testnet,
                                        exchange, demo=demo, network=network)
        except Exception as e:
            _k = f"wsfb-{exchange}-{symbol}-{interval}"
            if time.time() - _WS_FALLBACK_VISTI.get(_k, 0) >= 300:
                _WS_FALLBACK_VISTI[_k] = time.time()
                log.warning("ws fallback REST: %s", e)
            _kl = None
    if _kl is None:
        _kl = get_klines(symbol, interval, limit, category, testnet, exchange,
                         demo=demo, network=network)
    if _kl and limit and limit > 5:
        try:                                   # diagnostica: mai far cadere un tick
            _tk = ticker_prices(symbol, category, testnet, exchange, demo=demo,
                                network=network)
            _lv = (_tk or {}).get("last")
            _cl = _kl[-1][4]
            if _lv and _cl and abs(_lv - _cl) / _cl > 0.0015:
                log.warning(
                    "DIAGNOSTICA %s %sm: ultima candela chiude a %s ma il mercato e' a "
                    "%s (%+.2f%%). La strategia decide sul primo, l'ordine esegue sul "
                    "secondo. Ultima candela ts=%s, ora=%s",
                    symbol, interval, _fmt_px(_cl), _fmt_px(_lv),
                    (_lv - _cl) / _cl * 100, _kl[-1][0], int(time.time() * 1000))
            if _lv and _cl and abs(_lv - _cl) / _cl > KLINES_MAX_DRIFT:
                raise KlinesUntrusted(
                    f"{symbol}: le candele non sono affidabili — l'ultima chiude a "
                    f"{_fmt_px(_cl)} ma il mercato e' a {_fmt_px(_lv)} "
                    f"({(_lv - _cl) / _cl * 100:+.2f}%, soglia "
                    f"{KLINES_MAX_DRIFT * 100:.1f}%). Nessuna decisione su questi dati")
            _mk = (_tk or {}).get("mark")
            if _lv and _mk and abs(_mk - _lv) / _lv > KLINES_MAX_DRIFT:
                raise KlinesUntrusted(
                    f"{symbol}: MARK e LAST divergono — mark {_fmt_px(_mk)} vs ultimo "
                    f"scambio {_fmt_px(_lv)} ({(_mk - _lv) / _lv * 100:+.2f}%, soglia "
                    f"{KLINES_MAX_DRIFT * 100:.1f}%). Tipico di un contratto REBASATO e "
                    f"non piu' scambiato: gli ordini eseguono sul mark mentre candele e "
                    f"livelli restano sulla scala vecchia. Nessuna decisione su questi dati")
        except KlinesUntrusted:
            raise                              # il veto deve arrivare al tick, non morire qui
        except Exception:
            pass
    if not _kl:
        raise KlinesUntrusted(f"{symbol}: nessuna candela disponibile — "
                              f"scartato per questo giro")
    return _kl


def _ne(a, b) -> bool:
    """Due livelli sono DIVERSI? Confronto tollerante: None e 0 significano entrambi
    'nessun livello', e due float uguali a meno di un miliardesimo sono lo stesso
    numero. Serve solo a decidere se vale la pena scrivere una riga di log."""
    _a = float(a) if a not in (None, "") else 0.0
    _b = float(b) if b not in (None, "") else 0.0
    return abs(_a - _b) > 1e-9


def commissione_uscita(hrow: dict, pos: dict, prezzo_uscita, tariffa: float) -> tuple[float, str]:
    """    Ordine delle fonti:
      1. commissione di chiusura data dall'exchange (`closeFee`, se c'e')
      2. totale della posizione (`fee`) MENO le commissioni d'ingresso gia' registrate
         nelle righe d'apertura dello stesso trade (anche piu' di una, per gli ingressi
         multipli); se il trade non si ritrova, meno la stima dell'ingresso da tariffa
      3. stima della sola uscita dalla tariffa del broker, dichiarata nella causale"""
    hrow = hrow or {}

    def _num(v):
        """Numero dall'exchange, o None se manca o non e' un numero (mai un'eccezione)."""
        if v in (None, ""):
            return None
        try:
            return abs(float(v))
        except (TypeError, ValueError):
            return None

    chiusura = _num(hrow.get("closeFee"))
    if chiusura is None:
        chiusura = _num(hrow.get("close_fee"))
    if chiusura is not None:
        return chiusura, ""
    qty = float(pos.get("qty") or 0)
    tot = _num(hrow.get("fee"))
    if tot is not None:
        ingresso = None
        tg = pos.get("trade_group_id")
        if tg:
            r = q("SELECT SUM(fee) AS f, COUNT(*) AS n FROM trades WHERE trade_group_id=? "
                  "AND realized_pnl IS NULL", (tg,), one=True)
            if r and r["n"]:
                ingresso = abs(float(r["f"] or 0))
        if ingresso is None and tariffa and pos.get("entry_price"):
            ingresso = float(pos["entry_price"]) * qty * tariffa
        return max(0.0, tot - (ingresso or 0.0)), ""
    if tariffa and prezzo_uscita:
        return float(prezzo_uscita) * qty * tariffa, " · fee stimata da tariffa (non fornita dall'exchange)"
    return 0.0, " · fee non disponibile"

class BotRunner(threading.Thread):
    def __init__(self, bot_id: int):
        super().__init__(daemon=True, name=f"bot-{bot_id}")
        self.bot_id = bot_id
        self.stop_event = threading.Event()
        self.sveglia = threading.Event()
        self._last_equity = 0
        self._consec_errors = 0
        self._bad_symbols = {}  # symbol -> ts ultimo fallimento (TTL 15 min)
        self._prox = []         # ring buffer vicinanza-al-segnale (ultimi N campioni)
        self._warn_seen = {}

    # ---------- helpers ----------

    def bot(self) -> dict | None:
        row = q("SELECT * FROM bots WHERE id=?", (self.bot_id,), one=True)
        return dict(row) if row else None

    def positions(self) -> list[dict]:
        """Tutte le posizioni aperte del bot (può essere più di una se max_positions>1)."""
        rows = q("SELECT * FROM positions WHERE bot_id=? AND qty>0", (self.bot_id,))
        return [dict(r) for r in rows]

    def position(self, symbol: str = None) -> dict | None:
        """Posizione singola."""
        if symbol is not None:
            row = q("SELECT * FROM positions WHERE bot_id=? AND symbol=? AND qty>0",
                    (self.bot_id, symbol), one=True)
        else:
            row = q("SELECT * FROM positions WHERE bot_id=? AND qty>0", (self.bot_id,), one=True)
        return dict(row) if row else None

    def open_exposure(self) -> float:
        """Esposizione aggregata corrente del bot (somma di qty*entry per ogni posizione)."""
        rows = q("SELECT qty, entry_price FROM positions WHERE bot_id=? AND qty>0", (self.bot_id,))
        return sum((r["qty"] or 0) * (r["entry_price"] or 0) for r in rows)

    def symbol_exposure(self, symbol: str) -> float:
        """Esposizione aggregata corrente SU UN SINGOLO symbol (qty*entry)."""
        rows = q("SELECT qty, entry_price FROM positions WHERE bot_id=? AND symbol=? AND qty>0",
                 (self.bot_id, symbol))
        return sum((r["qty"] or 0) * (r["entry_price"] or 0) for r in rows)

    def _veto_adx_htf(self, bot: dict, merged: dict, sig, symbol: str,
                      instr_testnet: bool) -> bool:
        if not merged.get("htf_adx_filter") or sig.action not in ("open_long", "open_short"):
            return False
        from engine import mtf as _mtf
        from engine.strategies import REGISTRY as _REG
        _base_tf = str(merged.get("timeframe") or _REG[bot["strategy"]].interval)
        try:
            _soglia = float(merged.get("htf_adx_min") or 25)
        except (TypeError, ValueError):
            _soglia = 25.0
        valore, riga, bloccato = _mtf.adx_htf_live(
            symbol, _base_tf, _soglia, bot["market"], instr_testnet, _bot_exchange(bot),
            demo=_bot_demo(bot), network=_key_network(bot.get("api_key_id")),
            azione=sig.action if merged.get("htf_adx_dir") else None)
        if valore is not None and isinstance(sig.signals, dict):
            sig.signals["adx_htf"] = round(valore, 2)
        try:
            self.log_decision(sig.signals, "veto" if bloccato else "info", riga, symbol)
        except Exception:
            log.warning("registro ADX HTF %s non scritto", symbol, exc_info=True)
        return bool(bloccato)

    FINESTRA_CHIUSURA_EXTRA = 60

    def _veto_ingresso_tardivo(self, bot: dict, merged: dict, sig, symbol: str,
                               adesso: float = None) -> bool:
        """        Il controllo e' in testa ai filtri d'apertura perche' non costa nessuna chiamata
        all'exchange. Il veto si scrive una volta per simbolo e per candela, non a ogni
        giro. Il backtest entra sempre alla chiusura: li' il filtro non cambia niente."""
        if not merged.get("entry_at_close") or sig.action not in ("open_long", "open_short"):
            return False
        from engine.strategies import REGISTRY as _REG
        _tf = str(merged.get("timeframe") or _REG[bot["strategy"]].interval)
        _min = TIMEFRAME_MINUTES.get(_tf)
        if not _min:
            return False                      # timeframe ignoto: non si inventa una candela
        _durata = _min * 60
        _t = time.time() if adesso is None else adesso
        _da_chiusura = int(_t) % _durata
        _finestra = TICK_SECONDS.get(_tf, 30) + self.FINESTRA_CHIUSURA_EXTRA
        if isinstance(sig.signals, dict):
            sig.signals["sec_da_chiusura"] = _da_chiusura
        if _da_chiusura <= _finestra:
            return False
        _candela = int(_t) - _da_chiusura
        # una riga per simbolo e per candela: `_warn_once` non basta, il suo promemoria
        # riparte dopo 15 minuti e sull'1h scriverebbe quattro righe per candela
        _visti = self.__dict__.setdefault("_tardivi_visti", {})
        if _visti.get(symbol) != _candela:
            _visti[symbol] = _candela
            from engine.orario import completo as _ts
            self.log_decision(sig.signals, "veto",
                              f"ingresso solo alla chiusura: la candela ha chiuso "
                              f"{_da_chiusura // 60} min fa (finestra {_finestra} s) e il "
                              f"segnale non è nuovo. Nuovo tentativo alla prossima "
                              f"chiusura: {_ts(_candela + _durata)}",
                              symbol)
        return True

    def _veto_alt_surriscaldate(self, bot: dict, merged: dict, sig, symbol: str) -> bool:
        try:
            soglia = float(merged.get("alt_breadth_max") or 0)
        except (TypeError, ValueError):
            soglia = 0.0
        if soglia <= 0 or sig.action != "open_long":
            return False
        try:
            from engine import ampiezza_alt as _aa
            if _aa.e_btc_o_eth(symbol):
                return False
            dato = _aa.valore(bot.get("user_id"), _bot_exchange(bot),
                              _key_network(bot.get("api_key_id")))
            if not dato:
                self._registra_alt(sig, symbol, "info", "assente",
                                   "alt surriscaldate: indice non ancora disponibile, "
                                   "filtro non applicato")
                return False
            if isinstance(sig.signals, dict):
                sig.signals["alt_7g"] = round(dato["pct"], 1)
            bloccato = dato["pct"] >= soglia
            self._registra_alt(sig, symbol, "veto" if bloccato else "info",
                               "blocca" if bloccato else "consente",
                               _aa.riga(dato, soglia, bloccato))
            return bloccato
        except Exception:
            log.warning("filtro alt surriscaldate %s non applicato", symbol, exc_info=True)
            return False

    ALT_LOG_OGNI = 1800

    def _registra_alt(self, sig, symbol: str, tipo: str, stato: str, riga: str,
                      chiave: str = None):
        """Registro del filtro alt surriscaldate, senza ripetizioni."""
        if not hasattr(self, "_alt_ultimo"):
            self._alt_ultimo = {}
        k = chiave or symbol
        prec = self._alt_ultimo.get(k)
        adesso = time.time()
        if prec and prec[0] == stato and adesso - prec[1] < self.ALT_LOG_OGNI:
            return
        self._alt_ultimo[k] = (stato, adesso)
        try:
            self.log_decision(sig.signals, tipo, riga, symbol)
        except Exception:
            log.warning("registro alt surriscaldate %s non scritto", symbol, exc_info=True)

    def _jev_passivo(self, bot: dict, azione: str, symbol: str, segnali: dict):
        """        Stessa domanda e stessa riga di registro di prima (azione `jev`, probabilita' nei
        signals come `jev`), ma in un thread: l'ordine non aspetta. `segnali` e' una
        COPIA, perche' il dizionario originale continua a essere usato dall'apertura.
        Tutto in un try: un thread che muore in silenzio non deve lasciare tracce
        diverse da una riga di log."""
        try:
            from engine import jev as _jev
            prob, riga, _ = _jev.giudizio(
                bot.get("user_id"), symbol, azione, bot.get("strategy"), segnali,
                _bot_exchange(bot), _bot_network(bot), _bot_demo(bot))
            if not riga:
                return
            if prob is not None:
                segnali["jev"] = round(prob, 4)
            self.log_decision(segnali, "jev", riga, symbol)
        except Exception:
            log.warning("giudizio Jev passivo %s saltato", symbol, exc_info=True)

    BUSSOLA_STRATEGIE = ("rotation", "trend")

    _btc_4h = {}
    BTC_4H_TTL = 600

    def _btc_direzione(self, bot: dict):
        """"su" se l'ultima candela chiusa e' sopra la EMA50, "giu"
        se sotto, None se non si legge."""
        from engine.magister import _riferimento_macro
        from engine.exchange import get_klines
        from engine import ampiezza_alt as _aa
        from engine.strategies.base import ema, solo_chiuse
        ex, net, demo, macro = _riferimento_macro(bot.get("user_id"), _bot_exchange(bot),
                                                  _key_network(bot.get("api_key_id")))
        c = BotRunner._btc_4h.get((ex, net))
        if c and time.time() - c[0] < self.BTC_4H_TTL:
            return c[1]
        btc = next((s_ex for s, s_ex in macro if _aa._base(s) == "BTC"), None)
        kl = solo_chiuse(get_klines(btc, "240", 120, "linear", False, exchange=ex, demo=demo,
                                    network=net) if btc else [], 240)
        verso = None
        if len(kl) >= 60:
            chiuse = [float(k[4]) for k in kl]
            verso = "su" if chiuse[-1] > ema(chiuse, 50)[-1] else "giu"
        BotRunner._btc_4h[(ex, net)] = (time.time(), verso)
        return verso

    def _veto_contesto(self, bot: dict, merged: dict, sig, symbol: str) -> bool:
        if sig.action not in ("open_long", "open_short"):
            return False
        try:
            from engine import ampiezza_alt as _aa
            lungo = sig.action == "open_long"
            if int(merged.get("btc_align") or 0) and _aa._base(symbol) != "BTC":
                verso = self._btc_direzione(bot)
                if verso is None:
                    self._registra_alt(sig, symbol, "veto", "btc-assente",
                                       "BTC sul 4 ore non letto: apertura rinviata",
                                       chiave=f"btc-{symbol}")
                    return True
                if (verso == "su") != lungo:
                    self._registra_alt(sig, symbol, "veto", f"btc-{verso}",
                                       f"BTC sul 4 ore {'sopra' if verso == 'su' else 'sotto'} la "
                                       f"EMA50: {'long' if lungo else 'short'} contro BTC rinviato",
                                       chiave=f"btc-{symbol}")
                    return True
            modo = int(merged.get("short_alt") or 0)
            if not lungo and modo and not _aa.e_btc_o_eth(symbol):
                if modo >= 2:
                    self._registra_alt(sig, symbol, "veto", "short-alt-spenti",
                                       "short sulle alt spenti (short_alt = 2)",
                                       chiave=f"shortalt-{symbol}")
                    return True
                cfg = q("SELECT magister_bussola_adx FROM user_settings WHERE user_id=?",
                        (bot.get("user_id"),), one=True)
                soglia = float(cfg["magister_bussola_adx"] or 25) if cfg else 25.0
                dato = _aa.valore(bot.get("user_id"), _bot_exchange(bot),
                                  _key_network(bot.get("api_key_id")))
                b = (dato or {}).get("bussola")
                if not b:
                    self._registra_alt(sig, symbol, "veto", "short-alt-assente",
                                       "Indice Altcoin non ancora disponibile: short sulle alt "
                                       "rinviato", chiave=f"shortalt-{symbol}")
                    return True
                if not (b["adx"] >= soglia and b["mdi"] > b["pdi"]):
                    _d = _aa.decimo
                    self._registra_alt(sig, symbol, "veto", "short-alt-no",
                                       f"short sulle alt solo con Indice Altcoin in Trend "
                                       f"Ribassista (ADX 1h {_d(b['adx'])}, soglia {soglia:.0f}, "
                                       f"+DI {_d(b['pdi'])} / -DI {_d(b['mdi'])}): rinviato",
                                       chiave=f"shortalt-{symbol}")
                    return True
        except Exception:
            log.warning("filtro contesto %s saltato", symbol, exc_info=True)
        return False

    def _veto_bussola_alt(self, bot: dict, sig, symbol: str) -> bool:
        """long sulle alt solo con il paniere delle alt in salita."""
        if sig.action != "open_long" or (bot.get("strategy") or "") not in self.BUSSOLA_STRATEGIE:
            return False
        try:
            from engine import ampiezza_alt as _aa
            if _aa.e_btc_o_eth(symbol):
                return False
            cfg = q("SELECT magister_enabled, magister_bussola, magister_bussola_adx "
                    "FROM user_settings WHERE user_id=?", (bot.get("user_id"),), one=True)
            if not cfg or not cfg["magister_enabled"] or not cfg["magister_bussola"]:
                return False
            soglia = float(cfg["magister_bussola_adx"] or 25)
            dato = _aa.valore(bot.get("user_id"), _bot_exchange(bot),
                              _key_network(bot.get("api_key_id")))
            b = (dato or {}).get("bussola")
            if not b:
                self._registra_alt(sig, symbol, "veto", "assente",
                                   "Indice Altcoin non ancora disponibile: apertura long "
                                   "rinviata finche' l'indice non e' pronto",
                                   chiave=f"bussola-{symbol}")
                return True
            su = _aa.in_salita(b, soglia)
            if isinstance(sig.signals, dict):
                sig.signals.update({"bussola_adx": b["adx"], "bussola_su": su})
            _d = _aa.decimo
            dett = (f"ADX 1h {_d(b['adx'])}, +DI {_d(b['pdi'])} / -DI {_d(b['mdi'])}, "
                    f"soglia {soglia:.0f}")
            if su:
                self._registra_alt(sig, symbol, "info", "su",
                                   f"Indice Altcoin in salita ({dett}): apertura consentita",
                                   chiave=f"bussola-{symbol}")
                return False
            verso = ("trend ribassista" if b["mdi"] > b["pdi"] and b["adx"] >= soglia
                     else "nessun trend")
            self._registra_alt(sig, symbol, "veto", "giu",
                               f"Indice Altcoin: {verso} ({dett}): apertura long rinviata",
                               chiave=f"bussola-{symbol}")
            return True
        except Exception:
            log.warning("bussola alt %s non applicata", symbol, exc_info=True)
            return False

    def _veto_jev(self, bot: dict, sig, symbol: str) -> bool:
        """True = apertura bloccata."""
        try:
            if sig.action not in ("open_long", "open_short"):
                return False
            from engine import jev as _jev
            _cfg = _jev._config(bot.get("user_id"))
            if not _cfg:
                return False                 # spento: nessuna chiamata, nessuna riga
            if _cfg.get("mode") == "passivo":
                threading.Thread(target=self._jev_passivo, name="jev-passivo", daemon=True,
                                 args=(dict(bot), sig.action, symbol,
                                       dict(sig.signals) if isinstance(sig.signals, dict) else {})
                                 ).start()
                return False
            prob, riga, bloccato = _jev.giudizio(
                bot.get("user_id"), symbol, sig.action, bot.get("strategy"),
                sig.signals if isinstance(sig.signals, dict) else {},
                _bot_exchange(bot), _bot_network(bot), _bot_demo(bot))
            if not riga:
                return False      # spento: nessuna riga, nessun rumore nel registro
            if prob is not None and isinstance(sig.signals, dict):
                sig.signals["jev"] = round(prob, 4)
            try:
                self.log_decision(sig.signals, "jev-veto" if bloccato else "jev",
                                  riga, symbol)
            except Exception:
                log.warning("registro Jev %s non scritto", symbol, exc_info=True)
            return bool(bloccato)
        except Exception:
            log.warning("giudizio Jev %s saltato (apertura consentita)", symbol,
                        exc_info=True)
            return False

    @staticmethod
    def _livello_protezione(params: dict, pos: dict, price) -> float | None:
        """        Si arma quando il guadagno massimo raggiunto dalla posizione (MFE, in % di
        prezzo dall'ingresso) tocca `lock_trigger_pct`; il livello e' l'ingresso piu'
        `lock_stop_pct` (meno, sugli short). Una volta armata resta armata: l'MFE non
        scende mai, quindi il livello si ricalcola identico a ogni tick."""
        try:
            trig = float((params or {}).get("lock_trigger_pct") or 0)
            if trig <= 0 or not pos:
                return None
            lock = float((params or {}).get("lock_stop_pct") or 0)
            entry = float(pos.get("entry_price") or 0)
            if not entry or not price:
                return None
            lato = "long" if pos.get("side") == "long" else "short"
            verso = 1.0 if lato == "long" else -1.0
            ora = (float(price) - entry) / entry * 100.0 * verso
            mfe = max(float(pos.get("mfe_pct") or 0), ora)
            if mfe < trig:
                return None
            return entry * (1 + verso * lock / 100.0)
        except (TypeError, ValueError):
            return None

    def _protezione_profitto(self, params: dict, pos: dict, sig, symbol: str, price):
        """        Lavora SOPRA lo stop della strategia, mai contro: prende il piu' stretto fra
        lo stop che la strategia propone (o quello a registro) e il livello di
        protezione. Cosi' una strategia che ricalcola il suo stop a ogni tick non puo'
        riabbassarlo sotto la protezione. Il movimento vero dello stop (registro,
        stop nativo sull'exchange, riga nel decision log) lo fa il percorso di sempre,
        quello del ramo `hold`: qui si cambia solo il numero."""
        try:
            liv = BotRunner._livello_protezione(params, pos, price)
            if liv is None:
                return None
            from engine.strategies.base import Signal as _Sig
            lato = "long" if pos.get("side") == "long" else "short"
            _sg = dict(sig.signals or {}) if isinstance(sig.signals, dict) else {}
            _sg["profit_lock"] = round(liv, 10)
            oltre = (float(price) <= liv) if lato == "long" else (float(price) >= liv)
            if oltre:
                return _Sig("close",
                            f"protezione profitto: prezzo {float(price):.8g} oltre lo stop "
                            f"protetto {liv:.8g} (+{float(params.get('lock_stop_pct') or 0):g}% "
                            f"dall'ingresso)", signals=_sg)
            base = sig.stop_loss if sig.stop_loss else pos.get("stop_loss")
            if base:
                piu_stretto = (liv > float(base)) if lato == "long" else (liv < float(base))
                if not piu_stretto:
                    return None          # lo stop della strategia protegge gia' di piu'
            import dataclasses as _dc
            return _dc.replace(sig, stop_loss=liv, signals=_sg)
        except Exception:
            log.warning("protezione profitto %s saltata", symbol, exc_info=True)
            return None

    @staticmethod
    def _jev_eta_sufficiente(pos: dict, kl: list) -> bool:
        """        Il passo si legge dalle ultime due candele (in millisecondi o in secondi, come
        le da' l'exchange); l'eta' da `opened_at` (secondi). Se manca uno dei due non si
        sa, e si risponde no."""
        try:
            if not pos or not kl or len(kl) < 2 or not pos.get("opened_at"):
                return False
            passo = float(kl[-1][0]) - float(kl[-2][0])
            if float(kl[-1][0]) > 1e12:          # millisecondi
                passo /= 1000.0
            if passo <= 0:
                return False
            return (time.time() - float(pos["opened_at"])) >= passo
        except (TypeError, ValueError, IndexError):
            return False

    def _uscita_jev(self, bot: dict, pos: dict, sig, kl: list, symbol: str, price):
        """        UNA VOLTA PER CANDELA della strategia: la candela nuova si riconosce dal
        timestamp dell'ultima candela, che cambia solo quando se ne apre un'altra.
        I numeri che Jev riceve cambiano solo li': chiedere a ogni tick darebbe la
        stessa risposta pagata di nuovo.

        Jev puo' solo far USCIRE PRIMA. Non tocca stop loss e take profit, non trattiene
        una posizione: se decide di chiudere, la chiusura passa dallo stesso percorso di
        tutte le altre uscite da segnale (lock ordini, guardia di freschezza, riga
        `close` col PnL nel decision log). In piu' scrive la SUA riga, con azione
        `jev-uscita`, cosi' nel registro si legge chi ha chiuso e perche'.

        Tutto dentro try: e' telemetria finche' il modo non e' 'completo', e anche in
        'completo' un errore qui vuol dire "nessuna chiusura anticipata", mai un tick
        rotto."""
        try:
            if not pos or not kl:
                return None
            _ult = getattr(self, "_jev_usc_candela", None)
            if _ult is None:
                self._jev_usc_candela, self._jev_usc_val = {}, {}
                self._jev_usc_ultima = 0.0
                _ult = self._jev_usc_candela
            candela = kl[-1][0]
            if _ult.get(symbol) == candela:
                return None                      # gia' giudicata questa candela
            from engine import jev as _jev
            if (bot.get("strategy") or "").lower() in _jev.STRATEGIE_ESCLUSE:
                return None
            _cfg_u = _jev._config(bot.get("user_id"))
            if not _cfg_u or _cfg_u.get("mode") != _jev.MODO_USCITA:
                return None
            if not BotRunner._jev_eta_sufficiente(pos, kl):
                return None
            if time.time() - getattr(self, "_jev_usc_ultima", 0.0) < JEV_USCITA_PAUSA:
                return None
            self._jev_usc_ultima = time.time()
            _ult[symbol] = candela
            try:
                _dr = q("SELECT diary_json, trail_tight, mfe_pct, mae_pct FROM positions "
                        "WHERE bot_id=? AND symbol=?", (self.bot_id, symbol), one=True)
                _diario = json.loads((_dr["diary_json"] if _dr else None) or "[]")
            except Exception:
                _dr, _diario = None, []
            if _dr:
                pos = dict(pos, trail_tight=_dr["trail_tight"],
                           mfe_pct=_dr["mfe_pct"] if _dr["mfe_pct"] is not None else pos.get("mfe_pct"),
                           mae_pct=_dr["mae_pct"] if _dr["mae_pct"] is not None else pos.get("mae_pct"))
            prob, riga, chiudi = _jev.giudizio_uscita(
                bot.get("user_id"), pos, price, bot.get("strategy"),
                sig.signals if isinstance(sig.signals, dict) else {},
                _bot_exchange(bot), _bot_network(bot), _bot_demo(bot), _diario)
            if not riga:
                return None                      # Jev spento
            if prob is not None:
                self._jev_usc_val[symbol] = round(prob, 4)
            _sg = dict(sig.signals or {}) if isinstance(sig.signals, dict) else {}
            if prob is not None:
                _sg["jev_uscita"] = round(prob, 4)
            try:
                self.log_decision(_sg, "jev-uscita" if chiudi else "jev", riga, symbol)
            except Exception:
                log.warning("registro Jev uscita %s non scritto", symbol, exc_info=True)
            if not chiudi:
                return None
            from engine.strategies.base import Signal as _Sig
            return _Sig("close",
                        f"Jev: chiusura anticipata, movimento esaurito "
                        f"({prob:.2f} sotto soglia)",
                        signals=_sg)
        except Exception:
            log.warning("giudizio Jev in uscita %s saltato (posizione invariata)",
                        symbol, exc_info=True)
            return None

    def log_decision(self, signals: dict, decision: str, reason: str, symbol: str = None):
        payload = dict(signals or {})
        if symbol:
            payload["symbol"] = symbol
            reason = f"[{symbol}] {reason}"
        q("INSERT INTO decisions (bot_id, ts, signals_json, decision, reason) VALUES (?,?,?,?,?)",
          (self.bot_id, now(), json.dumps(payload), decision, reason), commit=True)

    DIARIO_MAX = 200

    @staticmethod
    def _dirada(diario: list, massimo: int) -> list:
        """        Ora: il primo punto resta sempre (regime e indicatori all'ingresso); l'ultima
        meta' del massimo resta intera (risoluzione fitta dove il trade e' adesso); la
        parte vecchia si divide in fasce di TEMPO uguali, una per posto libero, e per
        ogni fascia resta il punto piu' lontano da zero, cosi' picchi e minimi
        sopravvivono (MFE e MAE esatti restano comunque salvati a parte). Ripetuta a
        ogni campione la regola resta stabile: le fasce si allargano col trade, ma
        coprono sempre tutto il tempo passato."""
        if len(diario) <= massimo:
            return diario
        n_recenti = max(1, massimo // 2)
        primo, recenti = diario[0], diario[-n_recenti:]
        vecchi = diario[1:-n_recenti]
        posti = massimo - 1 - len(recenti)
        if posti <= 0 or not vecchi:
            return ([primo] + recenti)[:massimo]

        def _t(p, i):
            try:
                return float(p.get("t"))
            except (TypeError, ValueError, AttributeError):
                return float(i)

        tt = [_t(p, i) for i, p in enumerate(vecchi)]
        t0, t1 = tt[0], tt[-1]
        if t1 <= t0:                       # tempi assenti o tutti uguali: fasce per posizione
            tt = [float(i) for i in range(len(vecchi))]
            t0, t1 = 0.0, float(len(vecchi) - 1) or 1.0
        larghezza = (t1 - t0) / posti or 1.0
        fasce = {}
        for p, t in zip(vecchi, tt):
            k = min(int((t - t0) / larghezza), posti - 1)
            cur = fasce.get(k)
            if cur is None or abs(float(p.get("esc") or 0)) > abs(float(cur.get("esc") or 0)):
                fasce[k] = p
        radi = [p for _, p in sorted(fasce.items(), key=lambda x: x[0])]
        return [primo] + radi + recenti

    def campiona_posizione(self, pos: dict, price: float, ind: dict = None,
                           regime: str = None, kl: list = None):
        """Un punto di analitica per una posizione aperta. NON tocca il trading."""
        try:
            entry = float(pos.get("entry_price") or 0)
            if not entry or not price:
                return
            verso = 1.0 if pos.get("side") == "long" else -1.0
            # escursione col segno della POSIZIONE: uno short che scende e' in favore
            esc = (float(price) - entry) / entry * 100.0 * verso
            _r = q("SELECT diary_json, mfe_pct, mae_pct FROM positions "
                   "WHERE bot_id=? AND symbol=?", (self.bot_id, pos.get("symbol")),
                   one=True)
            if not _r:
                return
            mfe = max(float(_r["mfe_pct"] or 0.0), esc)
            mae = min(float(_r["mae_pct"] or 0.0), esc)
            try:
                diario = json.loads(_r["diary_json"] or "[]")
            except (TypeError, ValueError):
                diario = []
            if regime is None:
                try:
                    from engine.magister import stato_applicato
                    _u = q("SELECT user_id FROM bots WHERE id=?", (self.bot_id,),
                           one=True)
                    regime = (stato_applicato(_u["user_id"]).get("applied_regime")
                              if _u else None)
                except Exception:
                    regime = None
            ind = dict(ind or {})
            if kl and len(kl) > 20:
                try:
                    from engine.strategies.base import adx as _adx, atr as _atr, \
                        rsi as _rsi, bollinger as _boll
                    _cl = [float(k[4]) for k in kl]
                    if ind.get("atr") is None:
                        ind["atr"] = round(_atr(kl, 14) or 0, 6) or None
                    if ind.get("rsi") is None:
                        ind["rsi"] = round(_rsi(_cl, 14) or 0, 1) or None
                    if ind.get("adx") is None:
                        ind["adx"] = round(_adx(kl) or 0, 1) or None
                    if ind.get("pctb") is None:
                        _lo, _mid, _hi = _boll(_cl, 20, 2)
                        if _hi and _lo and _hi > _lo:
                            ind["pctb"] = round((float(price) - _lo) / (_hi - _lo), 3)
                except Exception as e:
                    log.debug("indicatori analitica %s: %s", pos.get("symbol"), e)
            diario.append({
                "t": now(),
                "px": round(float(price), 10),
                "esc": round(esc, 3),
                "sl": pos.get("stop_loss"),
                "tmax": pos.get("trail_max"),
                "rsi": ind.get("rsi"),
                "adx": ind.get("adx"),
                "atr": ind.get("atr"),
                "pctb": ind.get("pctb"),
                "reg": regime,
                "jev": ind.get("jev"),
            })
            diario = self._dirada(diario, self.DIARIO_MAX)
            q("UPDATE positions SET mfe_pct=?, mae_pct=?, diary_json=? "
              "WHERE bot_id=? AND symbol=?",
              (round(mfe, 3), round(mae, 3), json.dumps(diario),
               self.bot_id, pos.get("symbol")), commit=True)
            pos["mfe_pct"], pos["mae_pct"] = mfe, mae
        except Exception as e:
            log.debug("campiona_posizione %s: %s", pos.get("symbol"), e)

    ESC_TF = (("1", 60), ("5", 300), ("15", 900), ("60", 3600))
    ESC_MAX_CANDELE = 290

    def _escursione_esatta_async(self, bot: dict, symbol: str):
        try:
            threading.Thread(target=self._escursione_esatta, args=(dict(bot), symbol),
                             daemon=True, name=f"esc-{self.bot_id}").start()
        except Exception:
            log.debug("escursione esatta: thread non avviato", exc_info=True)

    def _escursione_esatta(self, bot: dict, symbol: str, attesa: float = 3.0):
        try:
            if attesa:
                time.sleep(attesa)
            t = q("SELECT id, ts, side, trade_group_id, mfe_pct, mae_pct FROM trades "
                  "WHERE bot_id=? AND symbol=? AND realized_pnl IS NOT NULL "
                  "ORDER BY id DESC LIMIT 1", (self.bot_id, symbol), one=True)
            if not t:
                return None
            ap = None
            if t["trade_group_id"]:
                ap = q("SELECT ts, price FROM trades WHERE bot_id=? AND trade_group_id=? "
                       "AND realized_pnl IS NULL ORDER BY ts LIMIT 1",
                       (self.bot_id, t["trade_group_id"]), one=True)
            if not ap:
                ap = q("SELECT ts, price FROM trades WHERE bot_id=? AND symbol=? AND "
                       "realized_pnl IS NULL AND ts<=? ORDER BY ts DESC LIMIT 1",
                       (self.bot_id, symbol, t["ts"]), one=True)
            if not ap or not ap["price"]:
                return None
            t_ap, t_ch, entry = int(ap["ts"]), int(t["ts"]), float(ap["price"])
            durata = max(1, t_ch - t_ap)
            tf, sec = next(((f, s_) for f, s_ in self.ESC_TF
                            if durata / s_ + 3 <= self.ESC_MAX_CANDELE), self.ESC_TF[-1])
            limite = min(300, int((time.time() - t_ap) / sec) + 3)
            # testnet con la regola del bot (come la quantizzazione in apertura)
            from config import Config as _CF
            _net = _key_network(bot.get("api_key_id"))
            _tn = _CF.BYBIT_TESTNET if bot.get("mode") == "paper" else _net == "testnet"
            kl = get_klines(symbol, tf, limite, bot.get("market") or "linear", _tn,
                            _bot_exchange(bot), demo=_bot_demo(bot), network=_net)
            dentro = [k for k in (kl or []) if k[0] / 1000 >= t_ap and k[0] / 1000 + sec <= t_ch]
            if not dentro:
                return None                      # trade piu' corto di una candela intera
            alto = max(float(k[2]) for k in dentro)
            basso = min(float(k[3]) for k in dentro)
            if t["side"] == "sell":              # chiude un long
                mfe_c, mae_c = (alto / entry - 1) * 100, (basso / entry - 1) * 100
            else:
                mfe_c, mae_c = (1 - basso / entry) * 100, (1 - alto / entry) * 100
            # mai peggio del campionato: le candele coprono l'interno, i campioni anche i bordi
            mfe = max(0.0, mfe_c, float(t["mfe_pct"] or 0.0))
            mae = min(0.0, mae_c, float(t["mae_pct"] or 0.0))
            q("UPDATE trades SET mfe_pct=?, mae_pct=?, escursione_tf=? WHERE id=?",
              (round(mfe, 4), round(mae, 4), tf, t["id"]), commit=True)
            log.info("escursione esatta %s: MFE %.2f%% MAE %.2f%% (candele %sm, %d)",
                     symbol, mfe, mae, tf, len(dentro))
            return (mfe, mae, tf)
        except Exception:
            log.info("escursione esatta %s: non calcolata, restano i campioni", symbol,
                     exc_info=True)
            return None

    def _diario_chiusura(self, symbol: str):
        """None se
        assente:"""
        try:
            r = q("SELECT diary_json FROM positions WHERE bot_id=? AND symbol=?",
                  (self.bot_id, symbol), one=True)
            return (r["diary_json"] or None) if r else None
        except Exception:
            return None

    def _escursione(self, symbol: str) -> tuple:
        """(mfe_pct, mae_pct) della posizione, riletti dal DB. (None, None) se assenti."""
        try:
            r = q("SELECT mfe_pct, mae_pct FROM positions WHERE bot_id=? AND symbol=?",
                  (self.bot_id, symbol), one=True)
            return (r["mfe_pct"], r["mae_pct"]) if r else (None, None)
        except Exception:
            return (None, None)

    def record_proximity(self, value: float, fired: bool = False):
        """Campiona la vicinanza-al-segnale (0..1) in un ring buffer da 40 punti.
        fired marca i tick in cui un'apertura è effettivamente scattata (picco a 1).
        Pura telemetria di visualizzazione: non tocca la logica di trading."""
        try:
            v = 1.0 if fired else max(0.0, min(float(value), 1.0))
        except (TypeError, ValueError):
            v = 0.0
        self._prox.append(round(v, 3))
        if len(self._prox) > 40:
            del self._prox[:len(self._prox) - 40]
        q("UPDATE bots SET proximity_json=? WHERE id=?",
          (json.dumps(self._prox), self.bot_id), commit=True)

    def make_broker(self, bot: dict):
        category = bot["market"]
        if bot["mode"] == "paper":
            return PaperBroker(category, Config.BYBIT_TESTNET)
        key_row = q("SELECT * FROM api_keys WHERE id=? AND user_id=?",
                    (bot["api_key_id"], bot["user_id"]), one=True)
        if not key_row:
            raise RuntimeError("API key non trovata per bot live")
        network = key_row["network"] or ("testnet" if key_row["testnet"] else "mainnet")
        exchange = (key_row["exchange"] if "exchange" in key_row.keys() else None) or "bybit"
        _pp_enc = key_row["passphrase_enc"] if "passphrase_enc" in key_row.keys() else None
        passphrase = decrypt(_pp_enc) if _pp_enc else ""
        from engine.exchanges import make_live_broker
        br = make_live_broker(exchange, decrypt(key_row["key_enc"]),
                              decrypt(key_row["secret_enc"]), category, network, passphrase)
        if category == "linear":
            br.set_leverage(bot["symbol"], bot["leverage"])
        return br

    def realized_equity(self, bot: dict) -> float:
        """Equity realizzata = capitale + somma dei PnL NETTI."""
        row = q("SELECT COALESCE(SUM(COALESCE(realized_pnl,0)),0) AS p "
                "FROM trades WHERE bot_id=?", (self.bot_id,), one=True)
        return bot["capital"] + row["p"]

    def capitale_per_size(self, bot: dict) -> float:
        """Capitale su cui calcolare la size: quello del bot meno le perdite realizzate da
        quando e' stato deciso. I guadagni non lo aumentano: alzarlo e' scelta dell'utente."""
        capitale = float(bot["capital"] or 0)
        realizzato = self.realized_equity(bot) - capitale
        return max(0.0, min(capitale, capitale + realizzato - float(bot.get("pnl_base") or 0)))

    # ---------- esecuzione ordini ----------

    def open_position(self, bot, broker, sig, price, symbol=None):
        symbol = symbol or bot["symbol"]
        # serializzo l'apertura su questo (utente, symbol): se un altro bot dello stesso utente
        # sta aprendo sulla stessa moneta, aspetto e poi vedrò la sua posizione già scritta,
        # così il controllo doppia-esposizione non viene aggirato per race condition.
        with _open_lock(bot["user_id"], symbol):
            return self._open_position_locked(bot, broker, sig, price, symbol)

    def _open_position_locked(self, bot, broker, sig, price, symbol):
        if not trading_active():
            return False   # STANDBY: questa istanza non invia ordini all'exchange
        # SPOT = niente short: la vendita allo scoperto non esiste sullo spot. Prima
        # questo passava: il paper lo simulava (risultati fantasma non replicabili live)
        # e in live la Sell avrebbe venduto il saldo ESISTENTE della coin (magari
        # accumulato da un bot DCA) invece di aprire uno short. Gate unico qui: copre
        # auto e manuale, paper e live.
        if bot["market"] == "spot" and sig.action == "open_short":
            self.log_decision(sig.signals, "veto",
                              f"SPOT: short su {symbol} bloccato (vendita allo scoperto "
                              "non supportata sul mercato spot)", symbol)
            return False
        from engine.risk import get_limits
        from engine.sizing import position_qty, max_position_margin
        # blacklist per-bot: questo symbol non va MAI aperto da questo bot. Gate unico,
        # copre auto e manuale. Logga nel decision log (veto) e nell'app log.
        if symbol.upper() in parse_blacklist(bot.get("symbol_blacklist")):
            self.log_decision(sig.signals, "veto",
                              f"BLACKLIST: {symbol} è nella blacklist del bot, apertura bloccata", symbol)
            log.info("bot %s: %s in blacklist, apertura bloccata", self.bot_id, symbol)
            return False
        # cooldown post-stop: se questa moneta ha avuto uno stop-loss di recente su questo bot,
        # non rientrare finché non scadono le sl_cooldown_hours (evita lo stop-and-reenter).
        cd_hours = float(bot.get("sl_cooldown_hours") or 0)
        if cd_hours > 0:
            cd = q("SELECT stopped_at FROM sl_cooldown WHERE bot_id=? AND symbol=?",
                   (self.bot_id, symbol), one=True)
            if cd:
                elapsed_h = (now() - cd["stopped_at"]) / 3600.0
                if elapsed_h < cd_hours:
                    rem = cd_hours - elapsed_h
                    self.log_decision(sig.signals, "veto",
                        f"{symbol} in cooldown post-stop: altre {rem:.1f}h (su {cd_hours:.0f}h)", symbol)
                    return False
                # cooldown scaduto: pulisco la riga
                q("DELETE FROM sl_cooldown WHERE bot_id=? AND symbol=?", (self.bot_id, symbol), commit=True)
        lim = get_limits(bot["user_id"])
        if (int(lim.get("shock_guard") or 0) == 1
                and int(lim.get("shock_active") or 0) == 1):
            from engine.magister import SUITABILITY as _SUIT
            if _SUIT.get(bot["strategy"], {}).get("high_vol") == "pause":
                if self._warn_once(f"shock-{bot['strategy']}", symbol):
                    self.log_decision({}, "veto",
                                      f"SHOCK di mercato: aperture sospese per questa "
                                      f"strategia ({lim.get('shock_reason') or 'volatilita anomala'}). "
                                      f"Le posizioni aperte restano gestite. Si riparte "
                                      f"solo quando sblocchi tu da Risk limits", symbol)
                return False
        if self._ordine_in_sospeso(bot, broker, symbol):
            return False
        if self.position(symbol):
            return False          # gia' aperta da un altro giro: non si somma e non si sovrascrive
        if not self._riancora(sig, price, symbol):
            return False
        if self._veto_evento(bot, sig, symbol):
            return False
        if self._veto_cancello(bot, sig, symbol):
            return False
        bot_params = params_bot(bot["strategy"], bot["params_json"])
        try:
            _reentry_on = float(bot_params.get("reentry_new_bar", 0) or 0) >= 1
        except (TypeError, ValueError):
            _reentry_on = False
        if _reentry_on:
            _cls = REGISTRY.get(bot["strategy"])
            _tf_min = int(TIMEFRAME_MINUTES.get(
                str(bot_params.get("timeframe") or "").strip(),
                getattr(_cls, "interval", "60") or 60))
            _tf = max(60, _tf_min * 60)
            _last = q("SELECT ts FROM trades WHERE bot_id=? AND symbol=? "
                      "AND realized_pnl IS NOT NULL ORDER BY ts DESC LIMIT 1",
                      (self.bot_id, symbol), one=True)
            if _last and _last["ts"]:
                # la candela in cui si e' usciti non porta nulla di nuovo: si aspetta la
                # chiusura di quella DOPO. Uscita alle 18:02 (candela 18:00) -> rientro
                # possibile dalle 20:00.
                _apertura_ok = (int(_last["ts"]) // _tf + 2) * _tf
                if now() < _apertura_ok:
                    _rem = (_apertura_ok - now()) / 60.0
                    self.log_decision(
                        sig.signals, "veto",
                        f"{symbol}: chiuso da poco e nessuna candela nuova da allora "
                        f"(timeframe {_tf_min}m) — rientrare ora significherebbe "
                        f"ridecidere sugli stessi dati. Riapribile fra {_rem:.0f} min",
                        symbol)
                    log.info("bot %s: %s rientro rinviato, manca la candela nuova "
                             "(%.0f min)", self.bot_id, symbol, _rem)
                    return False
        max_pos = max(1, int(bot.get("max_positions") or 1))
        bot = dict(bot, capital_size=self.capitale_per_size(bot))
        if bot["capital_size"] < float(bot["capital"] or 0) * CAPITALE_MIN_QUOTA:
            if self._warn_once("capitale-esaurito", "1"):
                self.log_decision(sig.signals, "veto",
                                  f"CAPITALE: dopo le perdite restano {px(bot['capital_size'])} "
                                  f"USDT su {px(bot['capital'])}: aperture sospese. Per "
                                  f"ripartire va confermato un nuovo capitale", symbol)
            return False
        slot_capital = bot["capital_size"] / max_pos
        # conviction sizing: se attivo, lo score del setup modula il rischio (sotto il tetto)
        conv_on = bool(bot_params.get("conviction_sizing", 0))
        conv_mult = float(bot_params.get("conviction_mult", 1.5)) if conv_on else 1.0
        qty = position_qty(slot_capital, bot["capital_size"], bot["leverage"], price, sig.stop_loss,
                           lim["max_position_pct"],
                           float(bot_params.get("risk_pct", 1.0)),
                           score=(sig.score if conv_on else None),
                           conviction_mult=conv_mult,
                           min_margin_pct=float(bot.get("min_margin_pct") or 0),
                           fee_rate=getattr(broker, "fee", 0.0) or 0.0)
        # quantizzazione alle regole di lotto del symbol (qtyStep/min/max di Bybit)
        from engine.exchange import get_instrument_rules, quantize_qty
        from config import Config as _CF
        if bot["mode"] == "paper":
            instr_testnet = _CF.BYBIT_TESTNET
            net = "testnet" if instr_testnet else "mainnet"
        else:
            kr = q("SELECT testnet, network FROM api_keys WHERE id=?",
                   (bot["api_key_id"],), one=True)
            net = (kr["network"] or ("testnet" if kr["testnet"] else "mainnet")) if kr else "testnet"
            instr_testnet = net == "testnet"
        rules = get_instrument_rules(symbol, bot["market"], instr_testnet,
                                     _bot_exchange(bot), demo=_bot_demo(bot),
                                     network=net)
        qty = quantize_qty(qty, rules)
        if qty <= 0:
            self.log_decision(sig.signals, "veto",
                              "LOTTO: qty nulla o sotto il lotto minimo del symbol", symbol)
            return False

        lev = max(float(bot["leverage"]), 1.0)
        margin_cap_sym = max_position_margin(bot["capital"], lim["max_position_pct"], safety=1.0)
        exp_cap_sym = margin_cap_sym * lev                      # esposizione max sul symbol
        already_exp = self.symbol_exposure(symbol)
        new_entry_exp = qty * price
        if already_exp + new_entry_exp > exp_cap_sym + 1e-9:
            residual_exp = exp_cap_sym - already_exp
            if residual_exp <= 0:
                self.log_decision(sig.signals, "veto",
                                  f"CAP POSIZIONE: esposizione su {symbol} gia' a {px(already_exp)} "
                                  f"USDT (tetto {px(exp_cap_sym)} = {lim['max_position_pct']:g}% x "
                                  f"{px(bot['capital'])} x {lev:g}); nessun margine per aggiungere",
                                  symbol)
                return False
            trimmed = quantize_qty(residual_exp / price, rules)
            if trimmed <= 0:
                self.log_decision(sig.signals, "veto",
                                  f"CAP POSIZIONE: residuo su {symbol} ({px(residual_exp)} USDT) "
                                  f"sotto il lotto minimo; ingresso bloccato per non sforare il tetto",
                                  symbol)
                return False
            self.log_decision(sig.signals, "cap",
                              f"CAP POSIZIONE: qty ridotta {qty:g}->{trimmed:g} su {symbol} per "
                              f"restare entro il tetto aggregato {px(exp_cap_sym)} USDT "
                              f"(gia' impegnato {px(already_exp)})", symbol)
            qty = trimmed

        _lev = max(float(bot["leverage"]), 1.0)
        _notional = qty * price
        _buying_power = float(bot["capital"] or 0) * _lev
        _util = (_notional / _buying_power) if _buying_power > 0 else 0.0
        _bind = ("cap" if abs(_notional - exp_cap_sym) < exp_cap_sym * 0.02
                 else "rischio/lotto")
        log.info("bot %s: SIZING %s qty=%g @ %s -> nozionale %.2f = %.1f%% della potenza "
                 "d'acquisto (capitale %.2f x leva %g); rischio=%s%% stop=%s "
                 "tetto_symbol=%.2f gia_impegnato=%.2f vincolo=%s",
                 self.bot_id, symbol, qty, _fmt_px(price), _notional, _util * 100,
                 float(bot["capital"] or 0), _lev,
                 bot_params.get("risk_pct", 1.0), _fmt_px(sig.stop_loss or 0),
                 exp_cap_sym, already_exp, _bind)
        self._pav_pending = self._rischio_da_pavimento(bot, bot_params, sig, price, qty,
                                                       slot_capital)
        self._conc_pending = None
        if _util >= CONCENTRATION_WARN and int(bot.get("max_positions") or 1) > 1:
            self._conc_pending = (symbol, _util, _notional, _buying_power)

        # il margine di tutte le posizioni del bot non puo' superare il suo capitale
        if self._veto_capitale(bot, sig, symbol, qty, price):
            return False
        # cap di esposizione aggregata del bot (0 = nessun cap specifico, vale solo il globale)
        cap = float(bot.get("max_exposure_usdt") or 0)
        if cap > 0:
            new_exp = self.open_exposure() + qty * price
            if new_exp > cap:
                self.log_decision(sig.signals, "veto",
                                  f"ESPOSIZIONE: aprire {symbol} porterebbe l'esposizione del bot a "
                                  f"{px(new_exp)} USDT, oltre il tetto di {px(cap)}", symbol)
                return False

        validate_open(bot["user_id"], bot, qty, price, sig.stop_loss, symbol=symbol,
                      exclude_bot=self.bot_id, action=sig.action)

        # filtro multi-timeframe (parametro di strategia, default ON dove ha senso)
        from engine.strategies import REGISTRY as _REG
        merged = {**_REG[bot["strategy"]].default_params, **bot_params}
        if self._veto_ingresso_tardivo(bot, merged, sig, symbol):
            return False
        if merged.get("htf_filter"):
            from engine import mtf
            # base interval = quello configurato del bot (param timeframe), non il default di classe
            _base_tf = str(merged.get("timeframe") or _REG[bot["strategy"]].interval)
            veto = mtf.confirm_live(symbol, _base_tf, sig.action,
                                    bot["market"], instr_testnet, _bot_exchange(bot),
                                    demo=_bot_demo(bot),
                                    network=_key_network(bot.get("api_key_id")))
            if veto:
                self.log_decision(sig.signals, "veto", veto, symbol)
                return False

        if merged.get("htf_bias") and sig.action in ("open_long", "open_short"):
            from engine import mtf as _mtf
            _base_tf = str(merged.get("timeframe") or _REG[bot["strategy"]].interval)
            veto = _mtf.bias_live(symbol, _base_tf, sig.action,
                                  bot["market"], instr_testnet, _bot_exchange(bot),
                                  demo=_bot_demo(bot),
                                  network=_key_network(bot.get("api_key_id")))
            if veto:
                self.log_decision(sig.signals, "veto", veto, symbol)
                return False

        if self._veto_adx_htf(bot, merged, sig, symbol, instr_testnet):
            return False
        if self._veto_alt_surriscaldate(bot, merged, sig, symbol):
            return False
        if self._veto_bussola_alt(bot, sig, symbol):
            return False
        if self._veto_contesto(bot, merged, sig, symbol):
            return False


        if bot.get("sentiment_filter"):
            from engine.sentiment import sentiment_veto, riga_registro
            _snt = (_bot_exchange(bot), _bot_network(bot), _bot_demo(bot))
            veto = sentiment_veto(bot["user_id"], symbol, sig.action, *_snt)
            try:
                self.log_decision(sig.signals, "info",
                                  riga_registro(bot["user_id"], symbol, *_snt), symbol)
            except Exception:           # la telemetria non deve mai fermare un'apertura
                log.warning("registro sentiment %s non scritto", symbol, exc_info=True)
            if veto:
                self.log_decision(sig.signals, "veto", veto, symbol)
                return False

        if bot["mode"] == "live":
            bal = None
            _lato_s = "LONG" if sig.action == "open_long" else "SHORT"
            if hasattr(broker, "get_available_balance"):
                try:
                    bal = broker.get_available_balance()
                except Exception as e:
                    self.log_decision(sig.signals, "veto",
                                      f"SALDO: non leggibile dall'exchange per il {_lato_s} "
                                      f"({str(e)[:80]}) — apertura rimandata per "
                                      f"prudenza, non si opera senza sapere il saldo",
                                      symbol)
                    log.warning("bot %s: saldo non leggibile (%s) — %s %s non aperta",
                                self.bot_id, str(e)[:90], symbol, _lato_s)
                    return False
            if bal is not None:
                need = qty * price / max(bot["leverage"], 1.0) * 1.05  # margine + buffer fee
                if bal < need:
                    self.log_decision(sig.signals, "veto",
                                      f"SALDO: saldo exchange insufficiente per il {_lato_s}: disponibili {bal:.2f} USDT, "
                                      f"servono ~{need:.2f}. Richiedi fondi (demo) o riduci "
                                      f"capitale/leva del bot", symbol)
                    self._avvisa_una_volta(
                        bot, f"saldo-{symbol}",
                        f"⚠️ <b>{bot['name']}</b> · {symbol} {_lato_s} NON aperta\n"
                        f"Saldo exchange insufficiente: disponibili <b>{bal:.2f}</b> "
                        f"USDT, servono ~<b>{need:.2f}</b>.\n"
                        f"Il segnale c'era: il bot non ha potuto eseguirlo. "
                        f"Riduci capitale/leva del bot, oppure abbassa la quota per "
                        f"posizione — cosi' com'e' ogni trade impegna quasi tutto il "
                        f"conto e dopo una perdita non entra piu' nulla.")
                    return False
            if bot["market"] == "linear":
                _hs = "long" if sig.action == "open_long" else "short"
                try:
                    _lev_ok = broker.set_leverage(symbol, bot["leverage"], _hs)
                except Exception as e:
                    self.log_decision(sig.signals, "veto",
                                      f"LEVA: impostazione fallita ({str(e)[:80]}) — "
                                      f"apertura annullata: con la leva non confermata "
                                      f"la dimensione della posizione non sarebbe "
                                      f"quella decisa", symbol)
                    log.warning("bot %s: leva non impostata su %s (%s) — non apro",
                                self.bot_id, symbol, str(e)[:90])
                    return False
                if _lev_ok is False:
                    _le0 = getattr(broker, "_lev_error", None) or ""
                    if "nessun contratto attivo" in _le0:
                        self._bad_symbols[symbol] = time.time()
                        log.warning("bot %s: %s assente dal listino del conto — escluso "
                                    "dai prossimi scan", self.bot_id, symbol)
                    _le = getattr(broker, "_lev_error", None)
                    self.log_decision(sig.signals, "veto",
                                      f"LEVA: impossibile impostare leva {bot['leverage']:g}x su "
                                      f"{symbol}" + (f" [{_le}]" if _le else "") +
                                      " — apertura annullata per non aprire a leva errata "
                                      "(altrimenti margine e liquidazione risulterebbero sballati)", symbol)
                    log.warning("bot %s: set_leverage %s fallito (%s) -> apertura annullata",
                                self.bot_id, symbol, _le or "n/d")
                    return False
        side = "buy" if sig.action == "open_long" else "sell"
        if sig.stop_loss and bot["mode"] != "paper":
            _live = None
            try:
                _live = broker.last_price(symbol)
            except Exception:
                _live = None
            if _live and _live > 0:
                _wrong = ((sig.action == "open_short" and sig.stop_loss <= _live) or
                          (sig.action == "open_long" and sig.stop_loss >= _live))
                if _wrong:
                    _gap = abs(_live - price) / price * 100 if price else 0
                    self.log_decision(sig.signals, "veto",
                                      f"STOP DAL LATO SBAGLIATO sul prezzo reale: la strategia "
                                      f"ha calcolato lo stop {px(sig.stop_loss)} sulla candela "
                                      f"({px(price)}), ma il mercato e' a {px(_live)} "
                                      f"({_gap:.2f}% di scarto). Non apro: la posizione "
                                      f"resterebbe senza protezione", symbol)
                    log.warning("bot %s: %s apertura annullata, stop %s dal lato sbagliato "
                                "sul prezzo reale %s (candela %s, scarto %.2f%%)",
                                self.bot_id, symbol, _fmt_px(sig.stop_loss), _fmt_px(_live),
                                _fmt_px(price), _gap)
                    return False
            else:
                _wrong = ((sig.action == "open_short" and sig.stop_loss <= price) or
                          (sig.action == "open_long" and sig.stop_loss >= price))
                if _wrong:
                    self.log_decision(sig.signals, "veto",
                                      f"STOP DAL LATO SBAGLIATO: stop {px(sig.stop_loss)} "
                                      f"{'sopra' if sig.action == 'open_long' else 'sotto'} "
                                      f"l'ingresso {px(price)} (prezzo reale non verificabile). "
                                      f"Non apro: la posizione resterebbe senza protezione", symbol)
                    log.warning("bot %s: %s apertura annullata, stop %s dal lato sbagliato "
                                "sulla candela %s (prezzo reale non ottenibile)",
                                self.bot_id, symbol, _fmt_px(sig.stop_loss), _fmt_px(price))
                    return False
        if self._veto_jev(bot, sig, symbol):
            return False

        if self._fermato_nel_frattempo(bot, sig, symbol):
            return False
        if self._ingresso_peggiorato(bot, broker, sig, price, symbol):
            return False
        try:
            fill = self._invia_apertura(broker, bot, symbol, side, qty, sig, price)
        except OrdineIncerto:
            return False          # traccia salvata: se ne occupa `_risolvi_ordini`
        except Exception as e:
            _em = str(e).lower()
            if "110007" in str(e) or "not enough" in _em or "insufficient" in _em:
                self.log_decision(sig.signals, "veto",
                                  f"SALDO: ordine {'LONG' if sig.action == 'open_long' else 'SHORT'} "
                                  f"rifiutato dall'exchange "
                                  f"({str(e)[:100]})", symbol)
                return False
            if self._mark_untradable_if_compliance(symbol, str(e)):
                self.log_decision(sig.signals, "veto",
                                  f"COMPLIANCE: {symbol} non tradabile su questo conto "
                                  f"per restrizioni normative dell'exchange — escluso "
                                  f"dai prossimi scan ({str(e)[:90]})", symbol)
                return False
            raise
        if fill.get("price") is None:
            fill["price"] = price
            fill["estimated"] = True
            log.warning("bot %s: %s fill senza prezzo dall'exchange, uso il prezzo "
                        "candela %s come ripiego (estimated)", self.bot_id, symbol,
                        _fmt_px(price))
        exec_qty = float(fill.get("qty") or qty)
        if bot["market"] == "spot" and side == "buy":
            _net = quantize_qty(exec_qty * (1 - broker.fee), rules)
            if _net > 0:
                exec_qty = _net
        import uuid as _uuid
        tgid = _uuid.uuid4().hex
        _lev_txt = f" · leva {float(bot['leverage'] or 1):g}x"
        q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,reason,paper,exchange_order_id,symbol,trade_group_id) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
          (self.bot_id, bot["user_id"], now(), side, exec_qty, fill["price"], fill["fee"],
           sig.reason + _lev_txt, 1 if fill["paper"] else 0, fill["order_id"], symbol,
           tgid), commit=True)
        pos_side = "long" if sig.action == "open_long" else "short"
        q("INSERT INTO positions (bot_id,user_id,side,qty,entry_price,stop_loss,take_profit,opened_at,updated_at,symbol,trade_group_id) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
          "ON CONFLICT(bot_id,symbol) DO UPDATE SET side=excluded.side, qty=excluded.qty, "
          "entry_price=excluded.entry_price, stop_loss=excluded.stop_loss, "
          "take_profit=excluded.take_profit, opened_at=excluded.opened_at, "
          "updated_at=excluded.updated_at, trail_tight=0, trade_group_id=excluded.trade_group_id, "
          "mfe_pct=NULL, mae_pct=NULL, diary_json=NULL",
          (self.bot_id, bot["user_id"], pos_side, exec_qty, fill["price"], sig.stop_loss,
           sig.take_profit, now(), now(), symbol, tgid), commit=True)
        q("DELETE FROM ordini_apertura WHERE bot_id=? AND symbol=?", (self.bot_id, symbol),
          commit=True)
        _delta = fill["price"] - price
        _drift = abs(_delta) / price if price else 0.0
        if _drift > ENTRY_DRIFT_MAX and not fill.get("paper"):
            if self._chiudi_fuori_mercato(bot, broker, symbol, sig, price, fill["price"],
                                          _drift):
                return False
        _ancora = sig.ref_price if sig.ref_price else price
        _delta_liv = fill["price"] - _ancora
        if (_delta_liv and _ancora and abs(_delta_liv) / _ancora > 0.0005
                and not fill.get("paper")):
            _old_sl, _old_tp = sig.stop_loss, sig.take_profit
            if sig.stop_loss:
                sig.stop_loss = sig.stop_loss + _delta_liv
            if sig.take_profit:
                sig.take_profit = sig.take_profit + _delta_liv
            q("UPDATE positions SET stop_loss=?, take_profit=? WHERE bot_id=? AND symbol=?",
              (sig.stop_loss, sig.take_profit, self.bot_id, symbol), commit=True)
            self.log_decision(sig.signals, "hold",
                              f"livelli riancorati all'ingresso reale: la strategia aveva "
                              f"calcolato su {px(_ancora)} ma si e' eseguito a "
                              f"{px(fill['price'])} ({_delta_liv / _ancora * 100:+.2f}%). "
                              f"SL {px(_old_sl)} -> {px(sig.stop_loss)}"
                              + (f", TP {px(_old_tp)} -> {px(sig.take_profit)}"
                                 if _old_tp else "")
                              + " (distanza invariata)", symbol)
        _fp = fill["price"]
        if sig.take_profit and not fill.get("paper"):
            if ((pos_side == "long" and sig.take_profit <= _fp) or
                    (pos_side == "short" and sig.take_profit >= _fp)):
                log.warning("bot %s: %s TP %s dalla parte sbagliata dell'ingresso %s "
                            "(%s): scartato", self.bot_id, symbol,
                            _fmt_px(sig.take_profit), _fmt_px(_fp), pos_side)
                self.log_decision(sig.signals, "warn",
                                  f"take profit {_fmt_px(sig.take_profit)} scartato: e' "
                                  f"dalla parte sbagliata dell'ingresso {_fmt_px(_fp)} su "
                                  f"una posizione {pos_side}, chiuderebbe subito in "
                                  f"perdita. La posizione resta aperta e protetta dallo "
                                  f"stop", symbol)
                sig.take_profit = None
                q("UPDATE positions SET take_profit=NULL WHERE bot_id=? AND symbol=?",
                  (self.bot_id, symbol), commit=True)
        if sig.stop_loss and not fill.get("paper"):
            _bad = ((pos_side == "short" and sig.stop_loss <= _fp) or
                    (pos_side == "long" and sig.stop_loss >= _fp))
            if _bad:
                _lato = "SOTTO" if pos_side == "short" else "SOPRA"
                self.log_decision(sig.signals, "veto",
                                  f"STOP DAL LATO SBAGLIATO: eseguito a {px(_fp)} ma lo stop "
                                  f"e' {px(sig.stop_loss)}, {_lato} l'ingresso su uno "
                                  f"{pos_side.upper()} (la strategia aveva calcolato su "
                                  f"{px(price)}): posizione senza protezione, chiudo subito",
                                  symbol)
                if self._emergency_close(bot, broker, symbol, pos_side, exec_qty, tgid, sig,
                                         f"stop {px(sig.stop_loss)} dal lato sbagliato "
                                         f"rispetto all'ingresso {px(_fp)}",
                                         entry_price=fill["price"],
                                         entry_fee=fill.get("fee") or 0.0):
                    return False
                _dist = abs(sig.stop_loss - price) / price if price else 0.005
                _dist = min(max(_dist, 0.001), 0.10)      # fra 0.1% e 10%: niente assurdita'
                _new_sl = (_fp * (1 - _dist) if pos_side == "long"
                           else _fp * (1 + _dist))
                _old_bad = sig.stop_loss
                sig.stop_loss = _new_sl
                if sig.take_profit:
                    _tpd = abs(sig.take_profit - price) / price if price else 0.0
                    if _tpd:
                        sig.take_profit = (_fp * (1 + _tpd) if pos_side == "long"
                                           else _fp * (1 - _tpd))
                q("UPDATE positions SET stop_loss=?, take_profit=? "
                  "WHERE bot_id=? AND symbol=?",
                  (sig.stop_loss, sig.take_profit, self.bot_id, symbol), commit=True)
                log.error("bot %s: %s chiusura d'emergenza FALLITA (mercato senza "
                          "liquidita'): la posizione RESTA APERTA. Stop ricalcolato dal "
                          "lato giusto: %s -> %s (distanza %.2f%% dall'ingresso reale %s)",
                          self.bot_id, symbol, _fmt_px(_old_bad), _fmt_px(sig.stop_loss),
                          _dist * 100, _fmt_px(_fp))
                self.log_decision(sig.signals, "hold",
                                  f"STOP CORRETTO DOPO EMERGENZA FALLITA: non e' stato "
                                  f"possibile chiudere (mercato illiquido), quindi lo stop "
                                  f"e' stato ricalcolato dal lato giusto dell'ingresso "
                                  f"reale {px(_fp)}: {px(_old_bad)} -> {px(sig.stop_loss)}. "
                                  f"La posizione resta aperta MA protetta", symbol)
        if not fill.get("paper") and hasattr(broker, "get_position"):
            try:
                real = broker.get_position(symbol)
                if real:
                    q("UPDATE positions SET real_margin=?, real_leverage=?, real_liq_price=? "
                      "WHERE bot_id=? AND symbol=?",
                      (real.get("margin"), real.get("leverage"), real.get("liq_price"),
                       self.bot_id, symbol), commit=True)
                    _rlev = float(real.get("leverage") or 0)
                    if _rlev and abs(_rlev - float(bot["leverage"])) > 0.5:
                        _sl = sig.stop_loss
                        _liq = float(real.get("liq_price") or 0)
                        _danger = bool(_sl and _liq and (
                            (pos_side == "long" and _liq >= _sl) or
                            (pos_side == "short" and _liq <= _sl)))
                        log.warning("bot %s: leva REALE %gx != richiesta %gx su %s "
                                    "(liq %s, SL %s)%s", self.bot_id, _rlev,
                                    float(bot["leverage"]), symbol, _liq, _sl,
                                    " -> CHIUDO: liquidazione prima dello stop" if _danger else "")
                        self.log_decision(sig.signals, "veto" if _danger else "hold",
                                          f"LEVA REALE {_rlev:g}x invece di {bot['leverage']:g}x"
                                          + (f" — liquidazione ({_fmt_px(_liq)}) PRIMA dello stop "
                                             f"({_fmt_px(_sl)}): chiudo subito"
                                             if _danger else
                                             f" — stop ({_fmt_px(_sl)}) comunque dentro il buffer "
                                             f"di liquidazione ({_fmt_px(_liq)}): posizione mantenuta"),
                                          symbol)
                        if _danger:
                            if self._emergency_close(bot, broker, symbol, pos_side,
                                                     exec_qty, tgid, sig,
                                                     f"leva reale {_rlev:g}x: liquidazione "
                                                     f"prima dello stop",
                                                     entry_price=fill["price"],
                                                     entry_fee=fill.get("fee") or 0.0):
                                return False   # NON e' un'apertura: niente stop nativi,
            except Exception as e:
                log.warning("bot %s: snapshot posizione reale non letto su %s: %s",
                            self.bot_id, symbol, str(e)[:120])
        # rete di sicurezza NATIVA: SL/TP replicati sull'exchange appena aperta.
        # Se l'app muore o il prezzo gappa tra due tick, lo stop scatta lato Bybit.
        # apertura: entrambi i livelli vengono dalla strategia
        self._push_native_stop(bot, broker, symbol, sig.stop_loss, sig.take_profit,
                               sl_da_strategia=True, tp_da_strategia=True,
                               pos_side=pos_side)
        self.log_decision(sig.signals, sig.action, sig.reason + _lev_txt, symbol)
        log_trade("OPEN", self.bot_id, symbol, user_id=bot["user_id"],
                  detail=f"{pos_side} qty={exec_qty} @ {px(fill['price'])} "
                         f"{'paper' if fill['paper'] else 'LIVE'} SL={px(sig.stop_loss)}")
        from engine.notify import notify_async, tr
        arrow = "🟢" if pos_side == "long" else "🔴"
        _cp = getattr(self, "_conc_pending", None)
        if _cp:
            _cs, _cu, _cn, _cb = _cp
            self._conc_pending = None
            log.warning("bot %s: CONCENTRAZIONE — %s occupa il %.0f%% della potenza "
                        "d'acquisto (%.2f su %.2f). Consentito dal tuo tetto "
                        "max_position_pct, ma e' quasi tutto il conto in una posizione",
                        self.bot_id, _cs, _cu * 100, _cn, _cb)
            self.log_decision(sig.signals, "warn",
                              f"CONCENTRAZIONE: {_cs} occupa il {_cu * 100:.0f}% "
                              f"della potenza d'acquisto ({px(_cn)} su {px(_cb)} USDT). "
                              f"Rientra nel tetto impostato (max_position_pct); "
                              f"segnalato perche' un singolo stop qui pesa quanto "
                              f"l'intero conto", _cs)
            self._avvisa_una_volta(
                bot, f"concentrazione-{_cs}",
                f"⚠️ <b>{bot['name']}</b> · {_cs}\n"
                f"Questa posizione occupa il <b>{_cu * 100:.0f}%</b> della potenza "
                f"d'acquisto ({px(_cn)} su {px(_cb)} USDT).\n"
                f"Rientra nel tetto che hai impostato, ma un singolo stop qui pesa "
                f"quanto l'intero conto.")
        if getattr(self, "_pav_pending", None):
            self.log_decision(sig.signals, "warn", self._pav_pending, symbol)
            self._avvisa_una_volta(bot, "pavimento-margine",
                                   f"⚠️ <b>{bot['name']}</b> · {symbol}\n{self._pav_pending}")
            self._pav_pending = None
        notify_async(bot["user_id"],
                     f"{arrow} <b>{bot['name']}</b> · opened {symbol}\n"
                     f"{pos_side.upper()} {exec_qty} @ {px(fill['price'])} "
                     f"({'paper' if fill['paper'] else 'LIVE'})\n"
                     f"SL {px(sig.stop_loss)} · TP {px(sig.take_profit)}\n"
                     f"Reason: {tr(sig.reason)}", "trades")
        return True

    def _registra_attesa_pctb(self, sig, symbol: str, kl: list) -> bool:
        """        Gli `hold` della scansione non si scrivono (sarebbero decine a ogni giro), ma
        questo e' un segnale VERO che il filtro ha tenuto fuori: senza la riga non si
        puo' misurare cosa il filtro ha evitato. Una riga per moneta e per candela, non
        una a ogni tick. True = riga scritta."""
        try:
            if not isinstance(sig.signals, dict) or sig.signals.get("veto_pctb") is None:
                return False
            _candela = kl[-1][0] if kl else None
            _visti = self.__dict__.setdefault("_pctb_visti", {})
            if _visti.get(symbol) == _candela:
                return False
            _visti[symbol] = _candela
            self.log_decision(sig.signals, "veto", sig.reason, symbol)
            return True
        except Exception as e:
            log.debug("registro attesa %%B %s: %s", symbol, e)
            return False

    @staticmethod
    def _rischio_da_pavimento(bot: dict, params: dict, sig, price, qty,
                              slot_capital) -> str | None:
        try:
            if float(bot.get("min_margin_pct") or 0) <= 0:
                return None
            if not sig.stop_loss or not price or not qty or not slot_capital:
                return None
            previsto = max(min(float(params.get("risk_pct", 1.0) or 1.0), 5.0), 0.1)
            if params.get("conviction_sizing"):
                previsto *= max(1.0, float(params.get("conviction_mult", 1.5) or 1.0))
            reale = abs(float(price) - float(sig.stop_loss)) * float(qty) \
                / float(slot_capital) * 100.0
            if reale <= previsto * 1.25:
                return None
            return (f"MARGINE MINIMO: con min_margin_pct {float(bot['min_margin_pct']):g}% "
                    f"questa posizione perde allo stop il {reale:.1f}% del capitale dello "
                    f"slot, contro il {previsto:.1f}% massimo previsto da risk_pct. Il "
                    f"margine minimo sta scavalcando il controllo del rischio: abbassalo "
                    f"o azzeralo se non e' voluto")
        except (TypeError, ValueError):
            return None

    def _chiudi_fuori_mercato(self, bot, broker, symbol, sig, deciso, eseguito,
                              drift) -> bool:
        """        True = posizione chiusa. False = chiusura NON riuscita: il chiamante prosegue e
        mette comunque livelli e stop nativo, la posizione non resta scoperta."""
        log.error("bot %s: %s ESECUZIONE FUORI MERCATO — deciso su %s, eseguito a %s "
                  "(%.2f%%, soglia %.2f%%): chiudo subito, la posizione non rispetta "
                  "piu' size ne' distanza di stop calcolate", self.bot_id, symbol,
                  _fmt_px(deciso), _fmt_px(eseguito), drift * 100, ENTRY_DRIFT_MAX * 100)
        self.log_decision(sig.signals, "close",
                          f"VETO esecuzione: deciso su {_fmt_px(deciso)}, eseguito a "
                          f"{_fmt_px(eseguito)} ({drift * 100:.2f}%, soglia "
                          f"{ENTRY_DRIFT_MAX * 100:.2f}%). Non e' slippage da "
                          f"movimento ma book vuoto: size e distanza di stop erano "
                          f"calcolate su un prezzo che il mercato non aveva. Chiudo "
                          f"subito invece di riancorare i livelli", symbol)
        chiusa = False
        try:
            from engine.strategies.base import Signal as _VSig
            _pos = self.position(symbol)
            if _pos:
                _esito = self.close_position(
                    bot, broker, _pos,
                    _VSig("close", f"VETO esecuzione fuori mercato "
                                   f"({drift * 100:.2f}% dal prezzo di decisione)",
                          signals={"price": eseguito}), eseguito)
                chiusa = _esito is not False and not self.position(symbol)
        except Exception as _ce:
            log.error("bot %s: %s VETO esecuzione ma CHIUSURA FALLITA (%s)",
                      self.bot_id, symbol, str(_ce)[:120])
        try:
            from engine.notify import notify_async as _nax
            _nax(bot["user_id"],
                 f"\u26d4 <b>{bot['name']}</b> \u00b7 {symbol} ESECUZIONE FUORI MERCATO\n"
                 f"Deciso su {_fmt_px(deciso)}, eseguito a {_fmt_px(eseguito)} "
                 f"(<b>{drift * 100:.1f}%</b>)\n"
                 + ("Posizione chiusa subito: con un fill cosi' lontano, size e stop "
                    "non corrispondono piu' a nulla di deciso."
                    if chiusa else
                    "<b>Chiusura NON riuscita</b>: la posizione resta aperta con lo stop "
                    "riancorato all'ingresso reale. Controllala.")
                 + f" Valuta se togliere {symbol} dall'universo — un book cosi' sottile "
                   f"lo rifara'.", "errors")
        except Exception:
            pass
        if not chiusa:
            self.log_decision(sig.signals, "warn",
                              f"chiusura dopo esecuzione fuori mercato NON riuscita: "
                              f"{symbol} resta aperta, livelli riancorati all'ingresso "
                              f"reale e stop inviato all'exchange", symbol)
        return chiusa

    def _verify_level_exit(self, bot, broker, symbol, pos, sig) -> bool | None:
        """True = livello confermato dal mercato, False = SMENTITO (non chiudere),
        None = non applicabile o non verificabile."""
        _r = (sig.reason or "").strip().lower()
        is_tp = _r.startswith("tp") or "tp hit" in _r
        is_sl = _r.startswith("sl")
        if not (is_tp or is_sl) or bot["mode"] == "paper":
            return None
        lvl = pos.get("take_profit") if is_tp else pos.get("stop_loss")
        if not lvl:
            return None
        live = None
        _pos_gone = False
        try:
            _rp = broker.get_position(symbol)
            if _rp:
                live = _rp.get("mark_price") or None
            else:
                _pos_gone = True
        except Exception:
            live = None
        if _pos_gone:
            self.log_decision(sig.signals, "hold",
                              f"posizione non piu' presente sull'exchange (chiusa dallo "
                              f"stop nativo): finalizzo dallo storico", symbol)
            log.info("bot %s: %s posizione svanita in verifica livello -> "
                     "finalizzazione dallo storico", self.bot_id, symbol)
            try:
                self._finalize_vanished(bot, broker, pos, symbol)
            except Exception as e:
                log.warning("bot %s: %s finalizzazione svanita fallita: %s",
                            self.bot_id, symbol, str(e)[:120])
            # False = il chiamante NON deve chiamare close_position: la posizione e' gia'
            # stata finalizzata qui (altrimenti sarebbe una doppia chiusura).
            return False
        if not live:
            try:
                live = broker.last_price(symbol)      # ripiego: pubblico, meglio di nulla
            except Exception:
                live = None
        if not live or live <= 0:
            self.log_decision(sig.signals, "hold",
                              f"{'TP' if is_tp else 'SL'} NON verificabile: il prezzo reale "
                              f"non e' ottenibile (ne' dalla posizione ne' dal ticker). Non "
                              f"chiudo su una candela non confermata: riprovo al tick "
                              f"successivo", symbol)
            log.warning("bot %s: %s uscita %s NON verificabile (prezzo reale non "
                        "ottenibile) — chiusura rimandata al tick successivo. Se lo stop "
                        "NATIVO non e' impostato, la posizione e' protetta solo da qui.",
                        self.bot_id, symbol, "TP" if is_tp else "SL")
            return False
        long_ = pos["side"] == "long"
        reached = (live >= lvl) if (is_tp == long_) else (live <= lvl)
        if reached:
            return True
        self.log_decision(sig.signals, "hold",
                          f"{'TP' if is_tp else 'SL'} NON confermato dal mercato: la "
                          f"strategia ha visto {px(sig.signals.get('price') or 0)} sulla "
                          f"candela e dichiara {'TP' if is_tp else 'SL'} {px(lvl)}, ma il "
                          f"prezzo reale e' {px(live)}. Non chiudo: sarebbe un roundtrip "
                          f"di fee su un livello mai toccato", symbol)
        _wkey = f"exit_blocked:{symbol}:{'TP' if is_tp else 'SL'}"
        _wfp = _fmt_px(lvl)
        _show = self._warn_once(_wkey, _wfp)
        if _show:
            log.warning("bot %s: %s uscita %s BLOCCATA — livello %s non raggiunto dal prezzo "
                        "reale %s (candela: %s) [ulteriori occorrenze identiche silenziate "
                        "per %d min]", self.bot_id, symbol,
                        "TP" if is_tp else "SL", _fmt_px(lvl), _fmt_px(live),
                        _fmt_px(sig.signals.get("price") or 0),
                        int(self.WARN_THROTTLE_S / 60))
        try:
            if (_show and getattr(broker, "probe_price_sources", None)
                    and getattr(broker, "demo", False)):
                pr = broker.probe_price_sources(symbol)
                _m, _s = pr.get("USDT-FUTURES"), pr.get("SUSDT-FUTURES")
                if _m and _s:
                    log.warning("SONDA %s: mainnet(USDT-FUTURES)=%s | demo(SUSDT-FUTURES)"
                                "=%s | scarto %+.2f%% | candela usata=%s. Se lo scarto e' "
                                "sistematico, le letture di prezzo vanno spostate sul "
                                "productType del conto.", symbol, _fmt_px(_m), _fmt_px(_s),
                                (_m - _s) / _s * 100, _fmt_px(sig.signals.get("price") or 0))
                else:
                    log.warning("SONDA %s: mainnet=%s demo=%s (una delle due fonti non "
                                "risponde: il demo potrebbe non esporre questo symbol)",
                                symbol, _fmt_px(_m or 0), _fmt_px(_s or 0))
        except Exception:
            pass
        return False

    def _maybe_cooldown(self, bot, symbol, reason, pnl, livello=None) -> bool:
        """Registra il cooldown post-uscita se serve e RITORNA True se l'uscita conta
        come "stop" (usato anche per il livello di log dell'evento: STOP_LOSS vs CLOSE).
        UNICO punto che decide cos'e' uno stop: lo chiamano TUTTI i percorsi di chiusura
        (software, stop nativo rilevato alla riconciliazione, chiusura d'emergenza).

        `is_stop` (il valore di ritorno) resta la CLASSIFICAZIONE dell'uscita — serve al
        livello di log STOP_LOSS vs CLOSE — ed e' cosa diversa dal decidere il freno."""
        _r = (reason or "").strip().lower()
        if livello:
            is_stop = str(livello).strip().upper() == "SL"
        else:
            is_stop = (_r.startswith("sl") or "trailing stop" in _r or "stop @" in _r
                       or "sl nativo" in _r or "stop loss" in _r)
        if not is_stop and pnl is not None and pnl < 0:
            is_stop = True
        if not is_stop and pnl is None and "exchange" in _r:
            is_stop = True
        _in_guadagno = pnl is not None and pnl > COOLDOWN_PROFIT_MIN
        if is_stop and _in_guadagno:
            log.info("bot %s: %s uscita da stop ma in PROFITTO (%+.2f) — nessun "
                     "cooldown: il setup non e' fallito", self.bot_id, symbol, pnl)
            return is_stop
        if not is_stop or float(bot.get("sl_cooldown_hours") or 0) <= 0:
            return is_stop
        q("INSERT INTO sl_cooldown (bot_id,user_id,symbol,stopped_at) VALUES (?,?,?,?) "
          "ON CONFLICT(bot_id,symbol) DO UPDATE SET stopped_at=excluded.stopped_at",
          (self.bot_id, bot["user_id"], symbol, now()), commit=True)
        log.info("bot %s: %s in cooldown per %sh (uscita: %s, pnl=%s)",
                 self.bot_id, symbol, bot.get("sl_cooldown_hours"), reason,
                 f"{pnl:+.2f}" if pnl is not None else "n/d")
        return is_stop

    def _emergency_close(self, bot, broker, symbol, pos_side, qty, tgid, sig, why,
                         entry_price=None, entry_fee=0.0) -> bool:
        """Deve essere una chiusura COMPLETA, non una DELETE:"""
        from engine.notify import notify_async
        try:
            fill = self._chiudi_a_mercato(broker, symbol,
                                          "sell" if pos_side == "long" else "buy", qty)
        except Exception as e:
            log.error("bot %s: chiusura d'emergenza %s FALLITA (%s) — POSIZIONE APERTA, "
                      "CHIUDI A MANO", self.bot_id, symbol, str(e)[:120])
            notify_async(bot["user_id"],
                         f"⚠️ <b>{bot['name']}</b> · {symbol}: chiusura d'emergenza FALLITA "
                         f"({why}).\nLa posizione e' ANCORA APERTA: chiudila a mano.", "trades")
            return False
        if fill.get("residuo"):
            self._registra_parziale(bot, self.position(symbol) or {
                "symbol": symbol, "side": pos_side, "qty": qty, "trade_group_id": tgid,
                "entry_price": entry_price or fill["price"]}, fill, f"emergency: {why}")
            return False
        # exit price e PnL REALI dall'exchange (stessa fonte del percorso di chiusura)
        rec_price, real_pnl, _ = self._fetch_real_close(broker, symbol, now() - 60,
                                                        qty=qty, side=pos_side)
        rec_price = rec_price or fill.get("price")
        if real_pnl is not None:
            pnl = real_pnl
        else:
            d = 1 if pos_side == "long" else -1
            _ep = entry_price if entry_price is not None else rec_price
            pnl = ((rec_price - _ep) * qty * d
                   - (fill.get("fee") or 0.0) - (entry_fee or 0.0))
            log.warning("bot %s: %s closedPnl non disponibile — PnL calcolato dai fill "
                        "reali (%s -> %s)", self.bot_id, symbol, _fmt_px(_ep), _fmt_px(rec_price))
        q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,realized_pnl,reason,"
          "paper,exchange_order_id,symbol,trade_group_id,pos_id,mfe_pct,mae_pct,diary_json) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (self.bot_id, bot["user_id"], now(), "sell" if pos_side == "long" else "buy",
           qty, rec_price, fill.get("fee") or 0, pnl, f"emergency: {why}",
           1 if fill.get("paper") else 0, fill.get("order_id"), symbol, tgid,
           self._pos_id_chiusura(
               q("SELECT pos_id FROM positions WHERE bot_id=? AND symbol=?",
                 (self.bot_id, symbol), one=True) or {}),
           *self._escursione(symbol), self._diario_chiusura(symbol)), commit=True)
        self._escursione_esatta_async(bot, symbol)
        q("DELETE FROM positions WHERE bot_id=? AND symbol=?", (self.bot_id, symbol),
          commit=True)
        self._maybe_cooldown(bot, symbol, f"chiusura d'emergenza: {why}", pnl)
        record_realized_pnl(bot["user_id"], pnl, bot_realm(bot))
        log_trade("CLOSE", self.bot_id, symbol, user_id=bot["user_id"],
                  detail=f"EMERGENZA qty={qty} @ {_fmt_px(rec_price)} pnl={pnl:+.2f} ({why})")
        notify_async(bot["user_id"],
                     f"⚠️ <b>{bot['name']}</b> · {symbol} CHIUSA SUBITO dopo l'apertura\n"
                     f"{why}\nqty {qty} @ {_fmt_px(rec_price)} · PnL netto <b>{pnl:+.2f} USDT</b>",
                     "trades")
        check_daily_loss(bot["user_id"], bot_realm(bot))
        return True

    # ---------- ordini: esito incerto, riempimenti parziali, controlli finali ----------

    def _riancora(self, sig, price, symbol: str) -> bool:
        """Porta stop e target sul prezzo di adesso PRIMA di calcolare la size.

        Le strategie che costruiscono i livelli su una candela chiusa dichiarano quel prezzo
        in `ref_price`. Dimensionare con la distanza fra prezzo di adesso e stop vecchio, e
        poi traslare lo stop dopo l'esecuzione, faceva rischiare un multiplo del previsto.
        False = il prezzo si e' allontanato troppo dal segnale: non si apre."""
        rif = getattr(sig, "ref_price", None)
        if not rif or not price or not sig.stop_loss or rif == price:
            return True
        distanza, scarto = abs(rif - sig.stop_loss), price - rif
        if distanza > 0 and abs(scarto) > distanza * SCARTO_SEGNALE_MAX:
            self.log_decision(sig.signals, "veto",
                              f"SEGNALE SUPERATO: prezzo {_fmt_px(price)} contro "
                              f"{_fmt_px(rif)} del segnale, oltre meta' della distanza "
                              f"dello stop", symbol)
            return False
        sig.stop_loss += scarto
        if sig.take_profit:
            sig.take_profit += scarto
        sig.ref_price = price
        return True

    def _veto_capitale(self, bot, sig, symbol: str, qty, price) -> bool:
        leva = max(float(bot["leverage"] or 1), 1.0)
        impegnato, nuovo = self.open_exposure() / leva, qty * price / leva
        capitale = float(bot["capital"] or 0)
        if impegnato + nuovo <= capitale * 1.001:
            return False
        self.log_decision(sig.signals, "veto",
                          f"CAPITALE: margine gia' impegnato {px(impegnato)} USDT piu' "
                          f"{px(nuovo)} supera il capitale del bot ({px(capitale)})", symbol)
        return True

    def _ingresso_peggiorato(self, bot, broker, sig, price, symbol: str) -> bool:
        """Veto se, durante i controlli, il prezzo si e' mosso contro l'ingresso di una parte
        rilevante dello stop: quel tratto sarebbe rischio pagato in anticipo."""
        if bot["mode"] == "paper" or not sig.stop_loss or not price:
            return False
        try:
            vivo = float(broker.last_price(symbol) or 0)
        except Exception:
            return False
        verso = 1 if sig.action == "open_long" else -1
        peggio, distanza = (vivo - price) * verso, abs(price - sig.stop_loss)
        if vivo <= 0 or distanza <= 0 or peggio <= distanza * INGRESSO_PEGGIORE_MAX:
            return False
        self.log_decision(sig.signals, "veto",
                          f"PREZZO PEGGIORATO: {_fmt_px(vivo)} contro {_fmt_px(price)} del "
                          f"segnale, oltre il {INGRESSO_PEGGIORE_MAX * 100:.0f}% della distanza "
                          f"dello stop", symbol)
        return True

    def _fermato_nel_frattempo(self, bot, sig, symbol: str) -> bool:
        """Ultimo controllo prima dell'ordine: i veti precedenti richiedono secondi, e in
        quei secondi il bot puo' essere stato fermato."""
        b = self.bot() or {}
        if (not self.stop_event.is_set() and b.get("status") != "killed"
                and not get_limits(bot["user_id"])["kill_switch"]):
            return False
        self.log_decision(sig.signals, "veto", "bot fermato durante i controlli: "
                                               "ordine non inviato", symbol)
        return True

    def _invia_apertura(self, broker, bot, symbol, side, qty, sig, price) -> dict:
        """Manda l'ordine d'apertura lasciandone traccia PRIMA dell'invio.

        Se la risposta si perde l'ordine puo' essere stato eseguito: la traccia permette di
        chiederne l'esito all'exchange e di prendere in carico la posizione, invece di
        lasciarla senza stop e aprirne una seconda."""
        import uuid
        cid = uuid.uuid4().hex
        rintracciabile = callable(getattr(broker, "stato_ordine", None))
        q("INSERT INTO ordini_apertura (client_id,bot_id,symbol,ts,side,qty,ref_price,"
          "stop_loss,take_profit,reason) VALUES (?,?,?,?,?,?,?,?,?,?)",
          (cid, self.bot_id, symbol, now(), side, qty, price, sig.stop_loss,
           sig.take_profit, sig.reason), commit=True)
        try:
            if not rintracciabile:       # exchange senza ricerca per identificativo
                q("DELETE FROM ordini_apertura WHERE client_id=?", (cid,), commit=True)
                return broker.market_order(symbol, side, qty)
            return broker.market_order(symbol, side, qty, client_id=cid)
        except OrdineIncerto as e:
            log.error("bot %s: %s", self.bot_id, e)
            self.log_decision(sig.signals, "warn",
                              f"ESITO SCONOSCIUTO: {str(e)[:120]}. Nessun nuovo ordine su "
                              f"{symbol} finche' l'exchange non conferma", symbol)
            from engine.notify import notify_async
            notify_async(bot["user_id"],
                         f"⚠️ <b>{bot['name']}</b> · {symbol}\nOrdine inviato ma l'exchange "
                         f"non ha confermato l'esito. Verifica in corso: se risulta eseguito, "
                         f"la posizione viene presa in carico con il suo stop.", "trades")
            raise
        except Exception:
            q("DELETE FROM ordini_apertura WHERE client_id=?", (cid,), commit=True)
            raise

    def _ordine_in_sospeso(self, bot, broker, symbol: str) -> bool:
        """True se su questo symbol c'e' (o c'era fino a ora) un ordine da chiarire."""
        if not q("SELECT 1 FROM ordini_apertura WHERE bot_id=? AND symbol=? LIMIT 1",
                 (self.bot_id, symbol), one=True):
            return False
        self._risolvi_ordini(bot, broker, symbol)
        return True               # anche se risolto ora: si decide di nuovo al giro dopo

    def _risolvi_ordini(self, bot, broker, solo: str = None):
        """Chiarisce gli ordini d'apertura rimasti in sospeso chiedendone l'esito."""
        stato = getattr(broker, "stato_ordine", None)
        if not callable(stato):
            return
        for r in q("SELECT * FROM ordini_apertura WHERE bot_id=? ORDER BY ts", (self.bot_id,)):
            r = dict(r)
            if solo and r["symbol"] != solo:
                continue
            try:
                self._risolvi_ordine(bot, broker, r, stato(r["symbol"], r["client_id"]))
            except Exception as e:
                log.warning("bot %s: ordine %s su %s ancora da chiarire: %s", self.bot_id,
                            r["client_id"], r["symbol"], str(e)[:120])

    def _risolvi_ordine(self, bot, broker, r: dict, esito: dict | None):
        symbol, cid = r["symbol"], r["client_id"]
        if esito is None:
            return
        if esito["stato"] == "assente":
            if now() - r["ts"] >= 30:       # il tempo che un ordine in ritardo arrivi
                q("DELETE FROM ordini_apertura WHERE client_id=?", (cid,), commit=True)
            return
        if self.position(symbol):
            q("DELETE FROM ordini_apertura WHERE client_id=?", (cid,), commit=True)
            return
        lato = "long" if r["side"] == "buy" else "short"
        gia = q("SELECT trade_group_id FROM trades WHERE bot_id=? AND exchange_order_id=?",
                (self.bot_id, esito["order_id"]), one=True)
        scarto = esito["price"] - (r["ref_price"] or esito["price"])
        sl = r["stop_loss"] + scarto if r["stop_loss"] else None
        tp = r["take_profit"] + scarto if r["take_profit"] else None
        if gia:
            tgid = gia["trade_group_id"]
        else:
            import uuid
            tgid = uuid.uuid4().hex
            q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,reason,paper,"
              "exchange_order_id,symbol,trade_group_id) VALUES (?,?,?,?,?,?,?,?,0,?,?,?)",
              (self.bot_id, bot["user_id"], r["ts"], r["side"], esito["qty"], esito["price"],
               esito["fee"], f"{r['reason'] or ''} · esito confermato in ritardo",
               esito["order_id"], symbol, tgid), commit=True)
        q("INSERT INTO positions (bot_id,user_id,side,qty,entry_price,stop_loss,take_profit,"
          "opened_at,updated_at,symbol,trade_group_id) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
          "ON CONFLICT(bot_id,symbol) DO UPDATE SET side=excluded.side, qty=excluded.qty, "
          "entry_price=excluded.entry_price, stop_loss=excluded.stop_loss, "
          "take_profit=excluded.take_profit, opened_at=excluded.opened_at, "
          "updated_at=excluded.updated_at, trade_group_id=excluded.trade_group_id, "
          "trail_tight=0, trail_max=NULL, pushed_sl=NULL, pushed_tp=NULL, sl_ext=0, tp_ext=0, "
          "mfe_pct=NULL, mae_pct=NULL, diary_json=NULL",
          (self.bot_id, bot["user_id"], lato, esito["qty"], esito["price"], sl, tp, r["ts"],
           now(), symbol, tgid), commit=True)
        q("DELETE FROM ordini_apertura WHERE client_id=?", (cid,), commit=True)
        self._push_native_stop(bot, broker, symbol, sl, tp, sl_da_strategia=True,
                               tp_da_strategia=True, pos_side=lato)
        self.log_decision({}, "open_" + lato,
                          f"ordine confermato dall'exchange: {esito['qty']:g} @ "
                          f"{_fmt_px(esito['price'])}, posizione presa in carico", symbol)
        from engine.notify import notify_async
        notify_async(bot["user_id"],
                     f"✅ <b>{bot['name']}</b> · {symbol}\nOrdine confermato: {lato.upper()} "
                     f"{esito['qty']:g} @ {_fmt_px(esito['price'])}. Posizione gestita, stop "
                     f"{_fmt_px(sl or 0)}.", "trades")

    def _difendi_senza_candele(self, bot, broker, pos):
        """Protezione minima quando le candele non sono utilizzabili.

        La strategia non decide su dati inaffidabili, ma lo stop a registro si confronta
        comunque col mark dell'exchange, che dalle candele non dipende. Se non e' superato
        si ritenta lo stop nativo mancante."""
        symbol, sl = pos.get("symbol") or bot["symbol"], pos.get("stop_loss")
        if bot["mode"] != "live" or not sl or not hasattr(broker, "get_position"):
            return
        try:
            mark = float((broker.get_position(symbol) or {}).get("mark_price") or 0)
            if mark <= 0:
                return
            if mark <= sl if pos["side"] == "long" else mark >= sl:
                from engine.strategies.base import Signal
                self.close_position(bot, broker, pos,
                                    Signal("close", f"SL {_fmt_px(sl)} colpito (mark "
                                                    f"{_fmt_px(mark)}, candele non affidabili)",
                                           signals={}), mark)
            elif symbol in (getattr(self, "_native_fail", None) or ()):
                self._push_native_stop(bot, broker, symbol, sl, pos.get("take_profit"),
                                       pos_side=pos["side"])
        except Exception as e:
            log.warning("bot %s: %s difesa senza candele non riuscita: %s", self.bot_id,
                        symbol, str(e)[:120])

    def _chiudi_a_mercato(self, broker, symbol, side, qty, tentativi: int = 4) -> dict:
        """Chiusura a mercato fino all'intera quantita'.

        Un book sottile puo' riempirne solo una parte: si ritenta sul resto. Se ne avanza,
        `residuo` dice quanto e' ancora aperto e chi chiama registra solo cio' che e' chiuso."""
        fill = broker.market_order(symbol, side, qty, reduce_only=True)
        fatta = float(fill.get("qty") or qty)
        if fill.get("paper") or fatta >= qty * 0.999 or not fill.get("price"):
            return fill
        valore, fee, resto = fatta * fill["price"], fill.get("fee") or 0.0, qty - fatta
        for _ in range(tentativi - 1):
            try:
                f2 = broker.market_order(symbol, side, resto, reduce_only=True)
            except Exception as e:
                log.warning("bot %s: %s restano %g da chiudere: %s", self.bot_id, symbol,
                            resto, str(e)[:120])
                break
            n = float(f2.get("qty") or 0)
            if n <= 0 or not f2.get("price"):
                break
            valore, fee, fatta = valore + n * f2["price"], fee + (f2.get("fee") or 0.0), fatta + n
            resto = qty - fatta
            if resto <= qty * 0.001:
                break
        out = dict(fill, qty=fatta, price=valore / fatta, fee=fee)
        if resto > qty * 0.001:
            out["residuo"] = round(resto, 10)
        return out

    def _registra_parziale(self, bot, pos, fill, motivo: str):
        """Registra la parte chiusa e tiene aperta, e protetta, quella rimasta."""
        symbol, fatta, resto = pos["symbol"], fill["qty"], fill["residuo"]
        ap = q("SELECT fee, qty FROM trades WHERE trade_group_id=? AND realized_pnl IS NULL "
               "ORDER BY id LIMIT 1", (pos.get("trade_group_id"),), one=True)
        fee_in = (ap["fee"] or 0.0) * fatta / ap["qty"] if ap and ap["qty"] else 0.0
        verso = 1 if pos["side"] == "long" else -1
        pnl = (fill["price"] - pos["entry_price"]) * fatta * verso - (fill["fee"] or 0.0) - fee_in
        q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,realized_pnl,reason,paper,"
          "exchange_order_id,symbol,trade_group_id) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?)",
          (self.bot_id, bot["user_id"], now(), "sell" if verso == 1 else "buy", fatta,
           fill["price"], fill["fee"] or 0.0, pnl, f"chiusura parziale: {motivo}",
           fill.get("order_id"), symbol,
           f"{pos.get('trade_group_id') or 'senza'}-p{fill.get('order_id') or now()}"), commit=True)
        q("UPDATE positions SET qty=?, updated_at=? WHERE bot_id=? AND symbol=?",
          (resto, now(), self.bot_id, symbol), commit=True)
        record_realized_pnl(bot["user_id"], pnl, bot_realm(bot))
        self._native_fail = getattr(self, "_native_fail", None) or set()
        self._native_fail.add(symbol)          # lo stop nativo va ripubblicato sulla size nuova
        testo = (f"chiusura parziale: chiusi {fatta:g}, restano {resto:g} ancora aperti. "
                 f"Si riprova al prossimo giro")
        log.error("bot %s: %s %s", self.bot_id, symbol, testo)
        self.log_decision({}, "warn", testo, symbol)
        from engine.notify import notify_async
        notify_async(bot["user_id"], f"⚠️ <b>{bot['name']}</b> · {symbol}\n{testo}.", "trades")
        check_daily_loss(bot["user_id"], bot_realm(bot))

    def _mark_untradable_if_compliance(self, symbol: str, errmsg: str) -> bool:
        """True se l'errore e' un blocco di compliance/permessi dell'exchange (non
        transitorio):"""
        _m = (errmsg or "").lower()
        if ("compliance" in _m or "can't trade this pair" in _m
                or "cannot trade this pair" in _m or "restricted in your region" in _m
                or "not available in your" in _m):
            u = getattr(self, "_untradable", None)
            if u is None:
                u = self._untradable = set()
            u.add(symbol)
            log.warning("bot %s: %s NON tradabile su questo conto (compliance): %s",
                        self.bot_id, symbol, errmsg[:120])
            return True
        return False

    def _sync_stop_da_exchange(self, bot, broker, symbol) -> bool:
        """Riporta a DB i livelli di stop REALI dell'exchange. True se ha scritto.

        Le tre risposte possibili sono tenute distinte, ed e' il punto di tutto:
          - None                -> "non ho potuto chiedere": il DB NON si tocca (F10);
          - {"stop_loss": None} -> "verificato: sull'exchange non c'e'": si scrive NULL,
                                   perche' mostrare un livello che non esiste e' peggio
                                   che mostrarne nessuno;
          - un valore           -> si scrive QUELLO, non il nostro."""
        _get = getattr(broker, "stop_levels", None)
        if not callable(_get):
            return False
        try:
            liv = _get(symbol)
        except Exception as e:
            log.warning("bot %s: rilettura livelli %s fallita: %s",
                        self.bot_id, symbol, str(e)[:120])
            return False
        if liv is None:
            return False                  # non lo so: quello che c'e' a DB resta
        _sl, _tp = liv.get("stop_loss"), liv.get("take_profit")
        _pre = q("SELECT stop_loss, take_profit, pushed_sl, pushed_tp, sl_ext, tp_ext "
                 "FROM positions WHERE bot_id=? AND symbol=?",
                 (self.bot_id, symbol), one=True)
        if _sl is None and _pre and _pre["stop_loss"]:
            # verificato: lo stop non e' sull'exchange. Va rimesso, anche dopo un riavvio.
            self._native_fail = getattr(self, "_native_fail", None) or set()
            self._native_fail.add(symbol)
        if _sl is None and _tp is None:
            if _pre and (_pre["stop_loss"] or _pre["take_profit"]):
                log.warning("bot %s: %s non ha stop pendenti sull'exchange (a DB SL=%s "
                            "TP=%s). Il livello NON viene cancellato: se e' uno stop "
                            "software serve ancora, se e' nativo va ripiazzato.",
                            self.bot_id, symbol, _pre["stop_loss"], _pre["take_profit"])
            return False
        if _sl is None:
            _sl = _pre["stop_loss"] if _pre else None
        if _tp is None:
            _tp = _pre["take_profit"] if _pre else None
        if (_pre and _sl and _pre["stop_loss"] and _pre["pushed_sl"]
                and abs(_sl - _pre["pushed_sl"]) / _pre["pushed_sl"] <= 0.001
                and abs(_sl - _pre["stop_loss"]) / _pre["stop_loss"] > 0.001):
            # Sull'exchange c'e' ancora l'ultimo stop accettato, a DB uno piu' recente che
            # non e' passato: vince quello deciso, e si ritenta l'invio.
            _sl = _pre["stop_loss"]
            self._native_fail = getattr(self, "_native_fail", None) or set()
            self._native_fail.add(symbol)
        def _fuori(vero, spinto):
            if vero is None:
                return False                     # niente livello: niente da attribuire
            if not spinto:
                return True                      # il bot non ne ha mai spinto uno: e' esterno
            return abs(vero - spinto) / spinto * 100.0 > 0.1

        _sl_ext = 1 if _fuori(_sl, _pre["pushed_sl"] if _pre else None) else 0
        _tp_ext = 1 if _fuori(_tp, _pre["pushed_tp"] if _pre else None) else 0
        q("UPDATE positions SET stop_loss=?, take_profit=?, sl_ext=?, tp_ext=?, "
          "updated_at=? WHERE bot_id=? AND symbol=?",
          (_sl, _tp, _sl_ext, _tp_ext, now(), self.bot_id, symbol), commit=True)
        if _pre and (_sl_ext and not _pre["sl_ext"] or _tp_ext and not _pre["tp_ext"]):
            _q = [n for n, f in (("SL", _sl_ext and not _pre["sl_ext"]),
                                 ("TP", _tp_ext and not _pre["tp_ext"])) if f]
            log.info("bot %s: %s %s impostato fuori dal bot (sull'exchange: SL=%s TP=%s)",
                     self.bot_id, symbol, "/".join(_q), _sl, _tp)
            self.log_decision({}, "hold",
                              f"{'/'.join(_q)} modificato direttamente sull'exchange: "
                              f"il livello viene mostrato e rispettato, ma non e' il bot "
                              f"ad averlo deciso", symbol)
        if _pre and (_ne(_pre["stop_loss"], _sl) or _ne(_pre["take_profit"], _tp)):
            log.info("bot %s: livelli %s allineati all'exchange — SL %s->%s TP %s->%s",
                     self.bot_id, symbol, _pre["stop_loss"], _sl,
                     _pre["take_profit"], _tp)
        return True

    def _push_native_stop(self, bot, broker, symbol, stop_loss, take_profit=None,
                          sl_da_strategia=False, tp_da_strategia=False,
                          pos_side=None):
        """Replica SL/TP sull'exchange (rete di sicurezza NATIVA sotto la logica
        software). Best-effort sul tick: se fallisce resta lo stop software."""
        if bot["mode"] != "live" or bot["market"] != "linear":
            return
        if not hasattr(broker, "set_trading_stop"):
            return
        from engine.exchange_bitget import BitgetBroker as _BgB
        if (isinstance(broker, _BgB) and getattr(broker, "demo", False)
                and os.getenv("BITGET_DEMO_NATIVE_STOPS", "1") == "0"):
            _lg = getattr(self, "_native_skip_logged", None)
            if _lg is None:
                _lg = self._native_skip_logged = set()
            if symbol not in _lg:
                _lg.add(symbol)
                log.info("bot %s: %s conto DEMO Bitget -> stop nativi disabilitati "
                         "(trigger nel mercatino SUSDT): protezione via stop software "
                         "sul prezzo reale", self.bot_id, symbol)
            return
        _fails = getattr(self, "_native_fail", None)
        if _fails is None:
            _fails = self._native_fail = set()
        if stop_loss and pos_side in ("long", "short"):
            _mk = None
            try:
                _rp = broker.get_position(symbol)
                if _rp:
                    _mk = _rp.get("mark_price") or None
            except Exception:
                _mk = None
            if _mk and _mk > 0:
                _wrong = ((pos_side == "long" and stop_loss >= _mk)
                          or (pos_side == "short" and stop_loss <= _mk))
                if _wrong:
                    log.warning("bot %s: %s stop nativo %s NON inviato — e' dal lato "
                                "sbagliato del mark %s su una posizione %s: livello gia' "
                                "superato, tocca all'uscita software eseguirlo",
                                self.bot_id, symbol, _fmt_px(stop_loss), _fmt_px(_mk),
                                pos_side)
                    self.log_decision({}, "veto",
                                      f"stop nativo {_fmt_px(stop_loss)} non inviabile: "
                                      f"oltre il mark {_fmt_px(_mk)} su posizione "
                                      f"{pos_side} — livello gia' superato, chiusura "
                                      f"affidata all'uscita software", symbol)
                    return
        try:
            import inspect as _insp
            try:
                _sig = _insp.signature(broker.set_trading_stop)
                _has_ps = "pos_side" in _sig.parameters
            except (TypeError, ValueError):
                _has_ps = False
            if _has_ps:
                broker.set_trading_stop(symbol, stop_loss, take_profit, pos_side=pos_side)
            else:
                broker.set_trading_stop(symbol, stop_loss, take_profit)
            if sl_da_strategia and stop_loss is not None:
                q("UPDATE positions SET pushed_sl=? WHERE bot_id=? AND symbol=?",
                  (stop_loss, self.bot_id, symbol), commit=True)
            if tp_da_strategia and take_profit is not None:
                q("UPDATE positions SET pushed_tp=? WHERE bot_id=? AND symbol=?",
                  (take_profit, self.bot_id, symbol), commit=True)
            self._sync_stop_da_exchange(bot, broker, symbol)
            if symbol in _fails:
                _fails.discard(symbol)
                log.info("bot %s: stop nativo su %s IMPOSTATO al retry", self.bot_id, symbol)
                try:
                    from engine.notify import notify_async
                    _row_liv = q("SELECT stop_loss FROM positions WHERE bot_id=? AND symbol=?",
                                 (self.bot_id, symbol), one=True)
                    _liv_msg = _row_liv["stop_loss"] if _row_liv else stop_loss
                    notify_async(bot["user_id"],
                                 f"✅ <b>{bot['name']}</b> · {symbol}\n"
                                 f"Stop nativo ora IMPOSTATO sull'exchange a "
                                 f"<code>{_fmt_px(_liv_msg or stop_loss)}</code> "
                                 f"(retry riuscito). "
                                 f"La posizione e' di nuovo protetta anche se l'app si ferma.",
                                 "trades")
                except Exception:
                    pass
        except Exception as e:
            _emsg = str(e)
            _eml = _emsg.lower()
            if ("31008" in _emsg or "no position" in _eml
                    or "51023" in _emsg or "position doesn't exist" in _eml
                    or "position does not exist" in _eml):
                _still_there = None
                try:
                    _still_there = broker.get_position(symbol)
                except Exception:
                    _still_there = None
                if not _still_there:
                    _fails.discard(symbol)
                    log.info("bot %s: %s stop nativo rifiutato con 'no position' e la "
                             "posizione NON risulta sull'exchange -> finalizzo, stop retry",
                             self.bot_id, symbol)
                    try:
                        _p = None
                        for _pp in self.positions():
                            if (_pp.get("symbol") or bot.get("symbol")) == symbol:
                                _p = _pp; break
                        if _p:
                            self._finalize_vanished(bot, broker, _p, symbol)
                    except Exception as _fe:
                        log.warning("bot %s: %s finalizzazione post-31008 fallita: %s",
                                    self.bot_id, symbol, str(_fe)[:120])
                    return
            _first_fail = symbol not in _fails
            _fails.add(symbol)
            log.warning("bot %s: SL/TP nativo su %s NON impostato (resta lo stop "
                        "software): %s", self.bot_id, symbol, str(e)[:150])
            self.log_decision({}, "hold",
                              f"ATTENZIONE: stop nativo su {symbol} non impostato "
                              f"sull'exchange ({str(e)[:90]}). Resta lo stop software: "
                              f"se l'app si ferma la posizione e' scoperta", symbol)
            if _first_fail:
                try:
                    from engine.notify import notify_async
                    notify_async(bot["user_id"],
                                 f"⚠️ <b>{bot['name']}</b> · {symbol}\n"
                                 f"Stop nativo NON impostato sull'exchange.\n"
                                 f"Motivo: <code>{str(e)[:120]}</code>\n"
                                 f"Riprovero' a ogni tick finche' non riesce. Nel "
                                 f"frattempo la protezione dipende dalla logica software "
                                 f"del bot: se l'app si ferma la posizione e' scoperta.",
                                 "trades")
                except Exception:
                    pass

    def _hist_row_consumed(self, row) -> bool:
        """Un record di chiusura appartiene a UNA posizione sola:"""
        _pid = row.get("posId")
        if not _pid:
            return False
        return bool(q("SELECT 1 FROM closed_hist_used WHERE pos_id=? LIMIT 1",
                      (str(_pid),), one=True))

    def _mark_hist_row_consumed(self, row, symbol):
        """Registra il record come consumato. Best-effort: se la scrittura fallisce la
        finalizzazione va avanti lo stesso (il registro e' una rete, non un requisito)."""
        _pid = row.get("posId")
        if not _pid:
            return
        try:
            q("INSERT OR IGNORE INTO closed_hist_used (pos_id,bot_id,symbol,used_at) "
              "VALUES (?,?,?,?)", (str(_pid), self.bot_id, symbol, now()), commit=True)
        except Exception as e:
            log.warning("bot %s: registro record consumati non aggiornato (%s)",
                        self.bot_id, str(e)[:80])

    def _fetch_real_close(self, broker, symbol, opened_at, qty=None, side=None):
        """Fonte UNICA di verita' sulla chiusura: legge dall'exchange il prezzo d'uscita
        e il PnL REALI dell'ultima chiusura di questo symbol che copre l'apertura corrente
        (updatedTime >= opened_at, il piu' vecchio che la copre — cosi' non si prende il
        record di un trade precedente sullo stesso symbol). Ritorna (exit_price|None,
        closed_pnl|None). Retry ×3 best-effort. Il closedPnl e' NETTO (fee incluse):
        chi lo usa NON deve risottrarre le fee. L'app non calcola il PnL, lo legge."""
        opened_ms = int((opened_at or 0)) * 1000
        _rejected = []
        _unreachable = False
        for _attempt in range(3):
            if _attempt:
                time.sleep(0.6 * _attempt)
            try:
                rows = broker.get_closed_pnl(symbol, 20)
                if rows is None:
                    _unreachable = True
                    continue
                cand, cand_why = None, ""
                for row in rows:
                    ut = int(row.get("updatedTime") or row.get("createdTime") or 0)
                    if not (opened_ms and ut and ut >= opened_ms):
                        continue
                    ok, why = _hist_row_matches(row, qty, side, opened_at)
                    if not ok:
                        _rejected.append(why)
                        continue
                    cand, cand_why = row, why   # l'ultimo che soddisfa = il piu' vecchio che copre la mia apertura
                if cand is None:
                    continue         # NON esiste un record di QUESTA chiusura: ritento
                px_ = float(cand.get("avgExitPrice") or 0) or None
                try:
                    pnl = float(cand.get("closedPnl"))
                except (TypeError, ValueError):
                    pnl = None
                if px_ is not None or pnl is not None:
                    if "debole" in cand_why:
                        log.info("bot %s: %s record di chiusura accettato con %s",
                                 self.bot_id, symbol, cand_why)
                    return px_, pnl, cand
            except Exception:
                pass
        if _unreachable:
            log.warning("bot %s: %s storico chiusure IRRAGGIUNGIBILE dopo 3 tentativi — "
                        "nessuna conclusione tratta (il PnL non e' 'mancante': non e' "
                        "stato possibile leggerlo)", self.bot_id, symbol)
        elif _rejected:
            # Non e' rumore: se un record c'era ma NON era nostro, dirlo e' la differenza
            # fra \"non trovato\" e \"trovato quello di un altro trade\".
            log.warning("bot %s: %s nessun record di chiusura COMPATIBILE — %s record "
                        "scartati (%s)", self.bot_id, symbol, len(_rejected),
                        "; ".join(_rejected[:3]))
        else:
            log.warning("bot %s: nessun record di chiusura per %s dall'exchange — "
                        "PnL calcolato da prezzi/qty (fee approssimate)", self.bot_id, symbol)
        return None, None, None

    def _finalize_vanished(self, bot, broker, pos, symbol):
        """        Il motivo e' che le due vie corrono su THREAD DIVERSI e il controllo non era
        atomico: `close_position` prende `_order_lock` prima di leggere e scrivere,
        `_finalize_vanished` NO. Le due sequenze si intrecciano cosi':

            manuale   [lock] posizione c'e' -> ordine -> guardia: nessun trade -> ...
            runner           guardia: nessun trade -> INSERT  <-- qui, senza lock
            manuale                                  -> INSERT

        Entrambe hanno guardato prima che l'altra scrivesse: e' la classica TOCTOU, e
        nessuna guardia che legga-poi-scriva puo' chiuderla da sola.

        Qui si prende lo STESSO lock per-bot (RLock, quindi rientrante: chi lo tiene gia'
        non si blocca) e si rilegge la posizione DENTRO il lock — la riga passata come
        argomento e' stata letta prima e puo' essere gia' stale. Da qui in poi lettura,
        decisione e scrittura sono un blocco solo, come in `close_position`."""
        with _order_lock(self.bot_id):
            _fresca = self.position(symbol)
            if not _fresca:
                log.info("bot %s: %s gia' finalizzata da un'altra via mentre attendevo "
                         "il lock — nessun trade duplicato", self.bot_id, symbol)
                return
            return self._finalize_vanished_inner(bot, broker, dict(_fresca), symbol)

    def _finalize_vanished_inner(self, bot, broker, pos, symbol):
        """La posizione c'e' nel DB ma NON sull'exchange:"""
        from engine.notify import notify_async
        _tgid = pos.get("trade_group_id")
        if _tgid:
            _close_side = "sell" if pos["side"] == "long" else "buy"
            _exists = q("SELECT 1 FROM trades WHERE trade_group_id=? AND side=? "
                        "AND realized_pnl IS NOT NULL LIMIT 1",
                        (_tgid, _close_side), one=True)
            if _exists:
                log.warning("bot %s: %s chiusura gia' a registro (tgid %s) — non la "
                            "riscrivo, azzero solo la riga orfana", self.bot_id, symbol, _tgid)
                q("UPDATE positions SET side=NULL, qty=0 WHERE bot_id=? AND symbol=?",
                  (self.bot_id, symbol), commit=True)
                return
        rec_price, real_pnl, _hrow = self._fetch_real_close(
            broker, symbol, pos.get("opened_at") or 0,
            qty=pos.get("qty"), side=pos.get("side"))
        d = 1 if pos["side"] == "long" else -1
        if real_pnl is None and rec_price:
            # fee non note qui: si usa quella del broker sui due fill (dato reale, non inventato)
            _fr = getattr(broker, "fee", 0.0) or 0.0
            real_pnl = ((rec_price - pos["entry_price"]) * pos["qty"] * d
                        - (pos["entry_price"] + rec_price) * pos["qty"] * _fr)
        _lvl, _dedotto = "", False
        _f_by = getattr(broker, "closed_by", None)
        if callable(_f_by):
            try:
                _r = _f_by(symbol, int((pos.get("opened_at") or 0)) * 1000)
            except Exception as e:
                log.warning("bot %s: %s non so quale stop sia scattato: %s",
                            self.bot_id, symbol, str(e)[:110])
                _r = None
            if _r in ("sl", "tp"):
                _lvl = _r.upper()
        if not _lvl:
            # L'exchange non l'ha detto. Si deduce, ma lo si DICHIARA: una stima
            # presentata come un fatto e' esattamente cio' che ha nascosto il difetto.
            _dedotto = True
            if rec_price and pos.get("stop_loss") and pos.get("take_profit"):
                _lvl = ("SL" if abs(rec_price - pos["stop_loss"])
                        <= abs(rec_price - pos["take_profit"]) else "TP")
            elif pos.get("stop_loss"):
                _lvl = "SL"
        _smentito, _oltre_txt = False, ""
        if _dedotto and _lvl == "SL" and rec_price and pos.get("stop_loss"):
            _d_ = 1 if pos["side"] == "long" else -1
            # margine di tolleranza: il riempimento a mercato puo' scostarsi dal trigger
            _oltre = (rec_price - pos["stop_loss"]) * _d_ / pos["stop_loss"] * 100.0
            if _oltre > 0:
                _smentito, _oltre_txt = True, f"{_oltre:+.2f}%"
                log.warning("bot %s: %s uscita a %s OLTRE lo stop %s (%s) e nessun algo "
                            "eseguito sull'exchange: NON lo attribuisco allo stop nativo",
                            self.bot_id, symbol, _fmt_px(rec_price),
                            _fmt_px(pos["stop_loss"]), _oltre_txt)
                _lvl = ""
        _is_bg_demo = False
        try:
            from engine.exchange_bitget import BitgetBroker as _BgB
            _is_bg_demo = isinstance(broker, _BgB) and getattr(broker, "demo", False)
        except Exception:
            pass
        _scarto = ""
        _liv_atteso = (pos.get("stop_loss") if _lvl == "SL"
                       else pos.get("take_profit") if _lvl == "TP" else None)
        if rec_price and _liv_atteso:
            _delta = (rec_price - _liv_atteso) / _liv_atteso * 100.0
            if abs(_delta) >= SLIPPAGE_WARN_PCT:
                _scarto = (f" · SCARTO dal livello: atteso {_fmt_px(_liv_atteso)}, "
                           f"eseguito {_fmt_px(rec_price)} ({_delta:+.2f}%)")
                log.warning("bot %s: %s %s eseguito a %s invece di %s (%+.2f%%) — "
                            "l'ordine e' a mercato e ha preso il prezzo disponibile, "
                            "non il livello", self.bot_id, symbol, _lvl,
                            _fmt_px(rec_price), _fmt_px(_liv_atteso), _delta)
        if rec_price and not _lvl:
            reason = (f"chiusa sull'exchange @ {_fmt_px(rec_price)} (rilevato alla "
                      f"riconciliazione). NON e' stato lo stop nativo: nessun ordine "
                      f"algo risulta eseguito"
                      + (f", e l'uscita e' OLTRE il livello "
                         f"{_fmt_px(pos.get('stop_loss'))} ({_oltre_txt}), dalla parte in "
                         f"cui uno stop non puo' riempire" if _smentito else "")
                      + " — con ogni probabilita' l'hai chiusa tu dall'app")
        elif rec_price:
            _contraddice = ""
            if _lvl == "TP" and real_pnl is not None and real_pnl < 0:
                _contraddice = (" — ATTENZIONE: il take profit e' scattato ma il "
                                "riempimento a mercato ha chiuso il trade IN PERDITA; "
                                "il livello era corretto, l'esecuzione no")
            elif _lvl == "SL" and real_pnl is not None and real_pnl > 0:
                _contraddice = (" — nota: lo stop e' scattato ma il trade ha chiuso in "
                                "utile (riempimento favorevole rispetto al livello)")
            reason = (f"{_lvl} nativo eseguito su {_ex_label(bot)} @ {_fmt_px(rec_price)} "
                      f"(rilevato alla riconciliazione"
                      + (", livello DEDOTTO dal prezzo: l'exchange non l'ha confermato"
                         if _dedotto else ", confermato dall'exchange") + ")"
                      + _scarto + _contraddice)
            if _contraddice and _lvl == "TP":
                log.warning("bot %s: %s TP scattato a %s ma PnL %+.2f: il livello %s "
                            "e' stato toccato, il riempimento a mercato no",
                            self.bot_id, symbol, _fmt_px(rec_price), real_pnl,
                            _fmt_px(pos.get("take_profit")))
        elif _is_bg_demo:
            reason = ("chiusa dallo stop nativo del DEMO Bitget a ridosso dell'ingresso "
                      "(simulatore Bitget: trigger sul mercato SUSDT, diverge dai prezzi "
                      "reali). PnL da leggere sull'app")
        else:
            reason = "chiusa sull'exchange fra due tick (prezzo non recuperabile)"
        _fee_reale, _nota_fee = commissione_uscita(
            _hrow, pos, rec_price, getattr(broker, "fee", 0.0) or 0.0)
        reason += _nota_fee
        q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,realized_pnl,reason,"
          "paper,exchange_order_id,symbol,trade_group_id,pos_id,mfe_pct,mae_pct,diary_json,"
          "fee_uscita_corretta) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (self.bot_id, bot["user_id"], now(), "sell" if pos["side"] == "long" else "buy",
           pos["qty"], rec_price, _fee_reale, real_pnl, reason, 0, None, symbol,
           pos.get("trade_group_id"),
           self._pos_id_chiusura(pos, _hrow),
           *self._escursione(symbol), self._diario_chiusura(symbol), 1),
          commit=True)
        self._escursione_esatta_async(bot, symbol)
        q("UPDATE positions SET side=NULL, qty=0 WHERE bot_id=? AND symbol=?",
          (self.bot_id, symbol), commit=True)
        self._maybe_cooldown(bot, symbol, reason, real_pnl, livello=_lvl or None)
        if real_pnl is not None:
            record_realized_pnl(bot["user_id"], real_pnl, bot_realm(bot))
            check_daily_loss(bot["user_id"], bot_realm(bot))
        else:
            log.warning("bot %s: %s chiusa sull'exchange ma PnL NON recuperabile — "
                        "trade registrato senza PnL (equity incompleta, verifica sull'app)",
                        self.bot_id, symbol)
        log_trade("CLOSE", self.bot_id, symbol, user_id=bot["user_id"],
                  detail=f"riconciliazione: {reason} pnl={real_pnl}")
        self.log_decision({}, "hold", f"riconciliazione: {reason}", symbol)
        _emoji = ("✅" if real_pnl >= 0 else "❌") if real_pnl is not None else ""
        _head = (f"{_emoji} " if _emoji else "") + f"<b>{bot['name']}</b>"
        _side = (pos.get("side") or "").upper() or "—"
        _px_txt = _fmt_px(rec_price) if rec_price else "prezzo non recuperabile"
        notify_async(bot["user_id"],
                     f"{_head} · {symbol} chiusa sull'exchange\n"
                     f"{_side} {pos.get('qty')} @ {_px_txt} (LIVE)\n"
                     + (f"PnL netto <b>{real_pnl:+.2f} USDT</b> <i>(fee incluse)</i>\n"
                        if real_pnl is not None
                        else "PnL non recuperabile: controlla sull'app\n")
                     + f"Reason: {reason}", "trades")

    WARN_THROTTLE_S = 900        # 15 min: dopo, il promemoria riparte

    def _veto_evento(self, bot, sig, symbol) -> bool:
        """        Nella finestra di un evento USA ad alto impatto (30 minuti prima, 60 dopo):
          - veto acceso (Magister + interruttore): l'apertura si blocca, per ogni bot e
            strategia, con una riga nel registro. Solo le aperture: posizioni, stop e
            chiusure continuano. Finita la finestra si riparte da soli;
          - veto spento: si apre come sempre e la causale del trade dice "evento USA
            vicino", cosi' quei trade si misurano a parte.
        Il calendario non si legge qui: `eventi.leggi()` restituisce l'ultimo dato e, se
        serve, lo rinfresca in background. Senza dato, o su un errore, non si blocca."""
        from engine import eventi as _ev
        try:
            _dati = _ev.leggi()
            fin = _ev.finestra(_dati["eventi"], time.time())
        except Exception:
            _dati, fin = {}, None
        if not fin:
            if not _dati.get("ts") and self._filtro_acceso(bot, "magister_eventi") \
                    and self._warn_once("eventi-senza-dato", "1"):
                self.log_decision(sig.signals, "info",
                                  "EVENTI MACRO: calendario non disponibile, veto non applicato",
                                  symbol)
            return False
        quando = f"{fin['titolo']} alle {_ev.ora_it(fin['ts'])}"
        cfg = q("SELECT magister_enabled, magister_eventi FROM user_settings WHERE user_id=?",
                (bot["user_id"],), one=True)
        if cfg and cfg["magister_enabled"] and cfg["magister_eventi"]:
            if self._warn_once(f"evento-{fin['ts']}-{symbol}", "1"):
                self.log_decision(sig.signals, "veto",
                                  f"EVENTO MACRO: aperture sospese fino alle {_ev.ora_it(fin['fine'])} "
                                  f"({quando}). Le posizioni aperte restano gestite", symbol)
            return True
        sig.reason = f"{sig.reason or ''} · evento USA vicino: {quando}"
        return False

    @staticmethod
    def _filtro_acceso(bot, campo: str) -> bool:
        r = q("SELECT * FROM user_settings WHERE user_id=?", (bot["user_id"],), one=True)
        return bool(r and r["magister_enabled"] and r[campo])

    def _veto_cancello(self, bot, sig, symbol) -> bool:
        """        Chiuso: nessuna apertura. Aperto al rialzo: solo long; al ribasso: solo short.
          - veto acceso (Magister + interruttore): l'apertura si blocca, con una riga nel
            registro per candela 4h, moneta e lato. Solo le aperture: posizioni, stop e chiusure
            continuano;
          - veto spento: si apre e la causale dice "fuori dal cancello: <motivo>", per
            misurare quei trade a parte.
        Lo stato non si calcola qui: `cancello.leggi()` restituisce l'ultimo e lo rifa' in
        background dopo ogni chiusura 4h. Senza dato, o su un errore, non si blocca."""
        from engine import cancello as _ca
        try:
            st = _ca.leggi()["cancello"]
        except Exception:
            st = None
        from engine.magister import SUITABILITY as _SUIT
        _da_laterale = _SUIT.get(bot["strategy"], {}).get("trend") == "pause"
        if (not st or not _ca.valido(st, time.time())) and not _da_laterale \
                and self._filtro_acceso(bot, "magister_cancello"):
            # filtro acceso ma senza un dato valido: si aspetta, non si apre alla cieca
            if self._warn_once(f"cancello-assente-{symbol}", str(int(time.time() // 3600))):
                self.log_decision(sig.signals, "veto",
                                  "CANCELLO DI MERCATO: stato non disponibile, apertura "
                                  "rinviata finche' non viene calcolato", symbol)
            return True
        if not st:
            return False
        if not _ca.valido(st, time.time()):
            if self._warn_once(f"cancello-vecchio-{st.get('candela')}", "1"):
                self.log_decision(sig.signals, "info",
                                  "CANCELLO DI MERCATO: stato non aggiornato dall'ultima "
                                  "chiusura 4h, non applicato", symbol)
            return False
        lato = 1 if sig.action == "open_long" else -1
        ok, motivo = _ca.permesso(st["stato"], lato)
        if ok:
            return False
        cfg = q("SELECT magister_enabled, magister_cancello FROM user_settings WHERE user_id=?",
                (bot["user_id"],), one=True)
        if cfg and cfg["magister_enabled"] and cfg["magister_cancello"] and not _da_laterale:
            if self._warn_once(f"cancello-{st['candela']}-{symbol}-{lato}", "1"):
                self.log_decision(sig.signals, "veto",
                                  f"CANCELLO DI MERCATO: {'long' if lato == 1 else 'short'} bloccato, "
                                  f"{motivo}. Le posizioni aperte restano gestite", symbol)
            return True
        sig.reason = f"{sig.reason or ''} · fuori dal cancello: {motivo}"
        return False

    def _warn_once(self, key: str, fingerprint: str) -> bool:
        """True se questo warning va scritto ORA (primo, contenuto cambiato o TTL
        scaduto). Evita centinaia di righe identiche senza mai NASCONDERE un
        cambiamento: se il messaggio cambia, esce subito."""
        _now = time.time()
        _prev = self._warn_seen.get(key)
        if _prev and _prev[0] == fingerprint and _now - _prev[1] < self.WARN_THROTTLE_S:
            return False
        self._warn_seen[key] = (fingerprint, _now)
        return True

    def _handle_already_closed(self, bot, broker, pos, symbol, price, err):
        """La close software è stata rifiutata: se lo STOP NATIVO è scattato tra un
        tick e l'altro, la posizione sull'exchange non esiste più e il reduce-only
        viene respinto. Verifico che sia davvero flat: se sì, ritorno un fill
        SINTETICO (prezzo = stop registrato, il livello a cui Bybit ha eseguito,
        salvo slippage) così il chiamante finalizza la contabilità locale.
        Se la posizione esiste ancora, None: l'errore era un altro e va rilanciato."""
        if bot["mode"] != "live" or bot["market"] != "linear":
            return None
        m = str(err).lower()
        if not any(k in m for k in ("reduce-only", "reduce only", "110017",
                                    "position is zero", "zero position",
                                    "25227", "25225", "25226", "25231",
                                    "no position available", "insufficient available quantity",
                                    "insufficient total position",
                                    "51169", "51121", "51127", "51008",
                                    "don't have any position", "dont have any position",
                                    "no position to close", "position does not exist",
                                    "positions in this direction")):
            return None
        try:
            real = broker.get_position(symbol)
        except Exception:
            return None
        if real:
            real_side = str(real.get("side", "")).lower()
            db_side = str(pos.get("side", "")).lower()
            norm = lambda s: "long" if s in ("buy", "long") else ("short" if s in ("sell", "short") else s)
            if real_side and db_side and norm(real_side) != norm(db_side):
                try:
                    real_qty = abs(float(real.get("size") or real.get("qty") or 0))
                    real_entry = float(real.get("avgPrice") or real.get("entry_price") or 0) or pos.get("entry_price")
                    q("UPDATE positions SET side=?, qty=?, entry_price=?, updated_at=? "
                      "WHERE bot_id=? AND symbol=?",
                      (norm(real_side), real_qty, real_entry, now(), self.bot_id, symbol),
                      commit=True)
                    log.warning("bot %s: posizione %s disallineata (DB=%s, Bybit=%s) — "
                                "DB riallineato alla realtà exchange, nessun ordine forzato",
                                self.bot_id, symbol, norm(db_side), norm(real_side))
                except Exception as e2:
                    log.warning("bot %s: riallineamento %s fallito: %s",
                                self.bot_id, symbol, str(e2)[:100])
                # segnalo al loop che ho RIALLINEATO (non è un errore fatale): il
                # prossimo tick gestirà la posizione col lato corretto.
                raise _PositionRealigned(symbol)
            return None
        px_real, real_pnl, _ = self._fetch_real_close(broker, symbol, pos.get("opened_at"),
                                                      qty=pos.get("qty"), side=pos.get("side"))
        px = px_real or price   # MAI pos["stop_loss"]: falsava gli short chiusi in profitto
        log.info("bot %s: %s chiusa da ordine NATIVO exchange tra due tick, finalizzo @ %s "
                 "(%s, pnl_reale=%s)", self.bot_id, symbol, px,
                 "exit reale da closed-pnl" if px_real else "stimato dal prezzo corrente",
                 f"{real_pnl:+.4f}" if real_pnl is not None else "n/d")
        return {"price": px, "qty": pos["qty"], "fee": px * pos["qty"] * broker.fee,
                "order_id": None, "paper": False, "estimated": px_real is None,
                "real_pnl": real_pnl}

    def close_position(self, bot, broker, pos, sig, price):
        """serializza le chiusure tra il runner
        e la chiusura manuale, che ora corrono in parallelo (niente più stop+join da
        12s prima del click — era QUELLA finestra a far vincere quasi sempre lo stop
        nativo sulle posizioni in profitto, dove il trailing abbraccia il prezzo)."""
        symbol = pos.get("symbol") or bot["symbol"]
        with _order_lock(self.bot_id):
            if not self.position(symbol):
                self.log_decision(sig.signals if sig else None, "skip",
                                  f"[{symbol}] chiusura saltata: posizione già "
                                  f"finalizzata da un'altra via (nessun doppio trade)",
                                  symbol)
                log.info("bot %s: close su %s saltata, posizione già finalizzata",
                         self.bot_id, symbol)
                return False
            return self._close_position_inner(bot, broker, pos, sig, price)

    def _close_position_inner(self, bot, broker, pos, sig, price):
        symbol = pos.get("symbol") or bot["symbol"]
        _lvl = None
        if not trading_active():
            return False   # STANDBY: questa istanza non invia ordini all'exchange
        side = "sell" if pos["side"] == "long" else "buy"
        # reduce_only: una chiusura può SOLO ridurre. Se la size locale supera quella
        # reale (chiusura parziale fatta a mano, riconciliazione stale), senza questo
        # flag l'ordine flippava in una posizione OPPOSTA invece di chiudere.
        try:
            fill = self._chiudi_a_mercato(broker, symbol, side, pos["qty"])
        except Exception as e:
            fill = self._handle_already_closed(bot, broker, pos, symbol, price, e)
            if fill is None:
                raise
            _fpx = fill["price"]
            _exl = _ex_label(bot)
            _sl, _tp = pos.get("stop_loss"), pos.get("take_profit")
            _dir = 1 if pos["side"] == "long" else -1
            _lvl = None
            if _sl and _tp:
                _lvl = "SL" if abs(_fpx - _sl) <= abs(_fpx - _tp) else "TP"
            elif _sl:
                _lvl = "SL"
            elif _tp:
                _lvl = "TP"
            _gain = (_fpx - pos["entry_price"]) * _dir
            if _sl and _tp:
                if _gain > 0 and _lvl == "SL":
                    _lvl = "TP"
                elif _gain < 0 and _lvl == "TP":
                    _lvl = "SL"
            _old = sig.reason or ""
            _claim = "TP" if _old.startswith("TP") else ("SL" if _old.startswith("SL") else None)
            _manual = _old.startswith("chiusura manuale")
            if _lvl and _manual:
                sig.reason = (f"Chiusura manuale \u2014 la posizione era gia' stata chiusa "
                              f"dallo stop {_lvl} nativo su {_exl} @ {_fmt_px(_fpx)} un "
                              f"istante prima del tuo ordine")
            elif _lvl and _claim and _claim != _lvl:
                sig.reason = (f"{_lvl} nativo eseguito su {_exl} @ {_fmt_px(_fpx)} "
                              f"(il software aveva visto \u201c{_old}\u201d sullo spike, poi rientrato)")
            elif _lvl:
                sig.reason = (f"{_lvl} nativo eseguito su {_exl} @ {_fmt_px(_fpx)} "
                              f"(ordine algo dell'exchange gi\u00e0 eseguito)")
            else:
                sig.reason = f"{_old} — eseguito su {_exl} @ {_fmt_px(_fpx)}"
        if fill.get("residuo"):
            self._registra_parziale(bot, pos, fill, sig.reason)
            return False
        direction = 1 if pos["side"] == "long" else -1
        # PnL per-trade COMPLETO: fee di chiusura + fee di APERTURA. Prima mancava
        # quella di apertura -> daily loss / kill switch / drawdown per-bot ottimisti
        # (e disallineati dal backtest, che le fee le conta entrambe da sempre).
        # L'entry fee è quella dell'ultimo trade di apertura di questa posizione;
        # se non c'è (posizione importata dalla riconciliazione) vale 0.
        open_side = "buy" if pos["side"] == "long" else "sell"
        _tgid = pos.get("trade_group_id")
        _fr = None
        if _tgid:
            _fr = q("SELECT fee, qty FROM trades WHERE trade_group_id=? AND realized_pnl IS NULL "
                    "ORDER BY id LIMIT 1", (_tgid,), one=True)
        if _fr is None:
            _fr = q("SELECT fee, qty FROM trades WHERE bot_id=? AND side=? AND realized_pnl IS NULL "
                    "AND (symbol=? OR symbol IS NULL) AND ts >= ? ORDER BY ts DESC, id DESC LIMIT 1",
                    (self.bot_id, open_side, symbol, int(pos.get("opened_at") or 0)), one=True)
        # in proporzione: una parte puo' essere gia' stata chiusa e registrata
        entry_fee = ((_fr["fee"] or 0.0) * min(1.0, pos["qty"] / _fr["qty"])
                     if _fr and _fr["qty"] else (_fr["fee"] or 0.0) if _fr else 0.0)
        if _fr is None and pos.get("adopted"):
            _bfee = getattr(broker, "fee", 0.0) or 0.0
            entry_fee = (pos.get("entry_price") or 0.0) * (pos.get("qty") or 0.0) * _bfee
            log.info("bot %s: %s posizione adottata, fee d'ingresso STIMATA %.6f "
                     "(notional reale x fee broker)", self.bot_id, symbol, entry_fee)
        # FALLBACK (usato SOLO se l'exchange non risponde): ricostruzione da prezzi/qty.
        pnl = ((fill["price"] - pos["entry_price"]) * pos["qty"] * direction
               - fill["fee"] - entry_fee)
        rec_price = fill["price"]
        real_pnl = fill.get("real_pnl")
        _hrow_close = None
        if real_pnl is None and not fill.get("paper"):
            real_exit, real_pnl, _hrow_close = self._fetch_real_close(
                broker, symbol, pos.get("opened_at"),
                qty=pos.get("qty"), side=pos.get("side"))
            if real_exit:
                rec_price = real_exit
        if real_pnl is not None:
            # PnL = quello dell'exchange (segno e fee inclusi). Nessun ricalcolo app.
            pnl = real_pnl
        if _tgid:
            _gia = q("SELECT id, reason FROM trades WHERE trade_group_id=? AND side=? "
                     "AND realized_pnl IS NOT NULL LIMIT 1", (_tgid, side), one=True)
            if _gia:
                log.warning("bot %s: %s chiusura gia' a registro (tgid %s, trade #%s: "
                            "%s) — non la duplico, azzero solo la riga", self.bot_id,
                            symbol, _tgid, _gia["id"], (_gia["reason"] or "")[:70])
                q("UPDATE positions SET side=NULL, qty=0 WHERE bot_id=? AND symbol=?",
                  (self.bot_id, symbol), commit=True)
                self.log_decision({}, "hold",
                                  f"chiusura gia' registrata dalla riconciliazione "
                                  f"(trade #{_gia['id']}): non duplicata", symbol)
                return True
        q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,realized_pnl,reason,"
          "paper,exchange_order_id,symbol,trade_group_id,pos_id,mfe_pct,mae_pct,diary_json) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (self.bot_id, bot["user_id"], now(), side, pos["qty"], rec_price, fill["fee"],
           pnl, sig.reason, 1 if fill["paper"] else 0, fill["order_id"], symbol, _tgid,
           self._pos_id_chiusura(pos, _hrow_close),
           *self._escursione(symbol), self._diario_chiusura(symbol)),
          commit=True)
        self._escursione_esatta_async(bot, symbol)
        q("DELETE FROM positions WHERE bot_id=? AND symbol=?", (self.bot_id, symbol), commit=True)
        # cooldown post-stop: se la chiusura è un'uscita forzata da STOP, blocca il rientro
        # su questa moneta per sl_cooldown_hours (evita lo stop-and-reenter). Vale per ogni
        # tipo di stop, indipendentemente dal PnL: anche un trailing in pari, se rientri subito,
        # ricade nella stessa trappola. NON vale per le uscite "buone" (target/segnale).
        # Le strategie usano formati diversi: "SL ...", "trailing stop", "uscito sotto il range,
        # stop". Riconosco lo stop con keyword robuste invece di confronti esatti.
        is_stop = self._maybe_cooldown(bot, symbol, sig.reason, pnl,
                                       livello=_lvl if _lvl else None)
        record_realized_pnl(bot["user_id"], pnl, bot_realm(bot))
        self.log_decision(sig.signals, "close", f"{sig.reason} | PnL {pnl:+.2f}", symbol)
        _ev = "STOP_LOSS" if is_stop else ("TAKE_PROFIT" if "TP" in (sig.reason or "") else "CLOSE")
        log_trade(_ev, self.bot_id, symbol, user_id=bot["user_id"],
                  detail=f"qty={pos['qty']} @ {px(rec_price)} pnl={pnl:+.2f} "
                         f"{'paper' if fill['paper'] else 'LIVE'} ({sig.reason})",
                  level=(logging.WARNING if is_stop else logging.INFO))
        from engine.notify import notify_async, tr
        emoji = "✅" if pnl >= 0 else "❌"
        side_lbl = (pos.get("side") or "").upper() or "—"
        notify_async(bot["user_id"],
                     f"{emoji} <b>{bot['name']}</b> · closed {symbol}\n"
                     f"{side_lbl} {pos['qty']} @ {px(rec_price)} "
                     f"({'paper' if fill['paper'] else 'LIVE'})\n"
                     f"PnL netto: <b>{pnl:+.2f} USDT</b> <i>(fee incluse)</i>\nReason: {tr(sig.reason)}", "trades")
        check_daily_loss(bot["user_id"], bot_realm(bot))

    # ---------- loop ----------

    def _dormi(self, secondi: float):
        """Attende il prossimo tick, ma si sveglia se qualcuno chiama `svegliami()`."""
        _t0 = time.time()
        while not self.stop_event.is_set():
            _resto = secondi - (time.time() - _t0)
            if _resto <= 0:
                return
            if self.sveglia.wait(min(_resto, 1.0)):
                self.sveglia.clear()
                return
            if self.stop_event.wait(0):
                return

    def svegliami(self, perche: str = ""):
        """Interrompe l'attesa: c'e' qualcosa da guardare adesso."""
        if perche:
            log.info("bot %s: risveglio anticipato — %s", self.bot_id, perche)
        self.sveglia.set()

    def _e_nostra(self, symbol: str) -> bool:
        """Questa posizione l'abbiamo aperta noi? Si risponde coi NOSTRI dati.

        Se invece l'ultimo movimento e' una chiusura — o non c'e' nessun trade — quella
        posizione sull'exchange non e' nostra: e' stata aperta altrove, e non la
        tocchiamo."""
        # una chiusura senza PnL recuperato resta una chiusura: la dice la causale
        _ap = q("SELECT ts FROM trades WHERE bot_id=? AND symbol=? AND realized_pnl IS NULL "
                "AND COALESCE(reason,'') NOT LIKE 'chiusa sull%' "
                "ORDER BY id DESC LIMIT 1", (self.bot_id, symbol), one=True)
        if not _ap:
            return False
        _ch = q("SELECT ts FROM trades WHERE bot_id=? AND symbol=? AND (realized_pnl IS NOT NULL "
                "OR reason LIKE 'chiusa sull%') ORDER BY id DESC LIMIT 1",
                (self.bot_id, symbol), one=True)
        return not _ch or (_ap["ts"] or 0) > (_ch["ts"] or 0)

    def _avvisa_una_volta(self, bot, chiave: str, testo: str):
        """Manda un avviso su Telegram, ma non piu' di uno ogni AVVISO_OGNI_S per chiave.

        La chiave e' per (bot, motivo, symbol): due problemi diversi sullo stesso symbol
        restano due avvisi, e lo stesso problema su due symbol pure."""
        _k = (self.bot_id, chiave)
        if now() - _AVVISI_INVIATI.get(_k, 0) < AVVISO_OGNI_S:
            return
        _AVVISI_INVIATI[_k] = now()
        try:
            from engine.notify import notify_async
            notify_async(bot["user_id"], testo, "errors")
        except Exception as e:
            log.warning("bot %s: avviso '%s' non inviato: %s", self.bot_id, chiave,
                        str(e)[:110])

    def _pos_id_chiusura(self, pos: dict, hrow: dict = None) -> str | None:
        """L'identificativo che l'exchange ha dato a QUESTA posizione.

        Due fonti, in ordine: il record di chiusura dell'exchange (il piu' autorevole:
        e' l'exchange che dice quale posizione ha chiuso) e, in mancanza, il `pos_id`
        salvato sulla riga mentre era aperta. Se nessuna delle due c'e', `None` — e
        l'audit ricade sul confronto per prezzo, che resta come ripiego."""
        if hrow is not None and not isinstance(hrow, dict):
            hrow = dict(hrow)
        if pos is not None and not isinstance(pos, dict):
            pos = dict(pos)
        _v = (hrow or {}).get("posId")
        if _v:
            return str(_v)
        _v = (pos or {}).get("pos_id")
        return str(_v) if _v else None

    def _riconcilia_protetta(self, bot, broker):
        """Esegue la riconciliazione senza poter mai fermare il bot."""
        try:
            self.reconcile(bot, broker)
            self._ultima_riconciliazione = now()
        except Exception as re:
            # sincronizza lo stato con l'exchange: utile ma NON critica. Se fallisce si
            # logga e si prosegue, invece di bloccare l'intero bot in errore.
            log.warning("bot %s: riconciliazione non riuscita, proseguo: %s",
                        self.bot_id, re)
            self.log_decision({}, "hold", f"riconciliazione saltata: {str(re)[:120]}")

    def _va_riconciliato(self, bot, broker) -> bool:
        """Serve riconciliare adesso? Cadenza + urgenza.

        1. sono passati RECONCILE_S dall'ultima volta (cadenza di fondo, perche'
           `reconcile` interroga l'exchange e non puo' girare a ogni tick);
        2. il canale privato ha registrato una CHIUSURA per un symbol che noi teniamo
           ancora aperto. Quella non aspetta la cadenza: e' esattamente il caso in cui
           il bot sta gestendo una posizione che non esiste piu'.

        La (2) usa solo dati gia' in memoria — nessuna chiamata di rete — quindi puo'
        essere valutata a ogni tick senza costo."""
        if getattr(self, "_forza_riconcilia", False):
            self._forza_riconcilia = False
            return True
        if now() - getattr(self, "_ultima_riconciliazione", 0) >= RECONCILE_S:
            return True
        _f_ev = getattr(broker, "closed_on_exchange", None)
        if not callable(_f_ev):
            return False
        for _p in self.positions():
            _sym = _p.get("symbol") or bot["symbol"]
            try:
                _ev = _f_ev(_sym)
            except Exception:
                continue
            if _ev and _ev >= (_p.get("opened_at") or 0):
                log.warning("bot %s: %s risulta CHIUSA sull'exchange — riconcilio "
                            "subito senza aspettare la cadenza", self.bot_id, _sym)
                return True
        return False

    def reconcile(self, bot, broker):
        """Live perp: lo stato exchange vince su quello locale, PER SINGOLO SYMBOL.
        Controlla OGNI posizione locale del bot (multi-slot incluso) + il symbol fisso
        in manuale. Prima controllava un solo symbol e, se mancava su exchange,
        azzerava TUTTE le righe del bot (WHERE bot_id senza symbol): su un bot AUTO
        multi-posizione le altre posizioni live restavano orfane, senza gestione né stop.
        In auto senza posizioni locali non c'è un universo da interrogare: si parte flat."""
        if bot["mode"] != "live" or bot["market"] != "linear":
            return
        self._risolvi_ordini(bot, broker)
        locals_ = {(p.get("symbol") or bot["symbol"]): p for p in self.positions()}
        symbols = set(locals_)
        _ex_open = None
        if bot.get("symbol_mode") != "auto":
            symbols.add(bot["symbol"])
        else:
            if hasattr(broker, "get_all_positions"):
                try:
                    _ex_syms = broker.get_all_positions()
                    _ex_open = set(_ex_syms) if _ex_syms is not None else None
                    if _ex_syms:
                        for _s in _ex_syms:
                            if _s in locals_:
                                continue
                            _owned = q("SELECT 1 FROM positions WHERE symbol=? AND qty>0 "
                                       "AND bot_id!=? LIMIT 1", (_s, self.bot_id), one=True)
                            if _owned:
                                continue
                            if not self._e_nostra(_s):
                                # `_warn_once` decide SE scrivere (throttle), non scrive:
                                # senza questo la riga uscirebbe a ogni riconciliazione.
                                if self._warn_once(f"orfana-{_s}", _s):
                                    log.warning(
                                        "bot %s: %s e' aperta sull'exchange ma NON "
                                        "risulta aperta da questo bot — lasciata stare "
                                        "(nessuna adozione). Se l'hai aperta tu su OKX "
                                        "resta tua: il bot non la gestisce e non la "
                                        "chiude.", self.bot_id, _s)
                                continue
                            symbols.add(_s)
                            log.warning("bot %s: posizione ORFANA su %s aperta DA NOI "
                                        "(c'e' il trade, manca la riga) -> la riprendo "
                                        "in carico", self.bot_id, _s)
                except Exception as e:
                    log.warning("bot %s: get_all_positions fallito: %s", self.bot_id, e)
        for symbol in sorted(symbols):
            local = locals_.get(symbol)
            try:
                real = broker.get_position(symbol)
            except Exception as e:
                log.warning("bot %s: riconciliazione %s fallita: %s", self.bot_id, symbol, e)
                if local and _ex_open is not None and symbol not in _ex_open:
                    log.warning("bot %s: %s non leggibile ma ASSENTE dall'elenco "
                                "posizioni dell'exchange: la finalizzo dallo storico",
                                self.bot_id, symbol)
                    self._finalize_vanished(bot, broker, local, symbol)
                elif local and self._warn_once(f"pos-illeggibile-{symbol}", symbol):
                    self.log_decision({}, "warn",
                                      f"posizione {symbol} non leggibile dall'exchange "
                                      f"({str(e)[:80]}): resta a registro e riprovo, ma "
                                      f"finche' dura i numeri live non si aggiornano",
                                      symbol)
                continue
            if local and symbol.upper() in parse_blacklist(bot.get("symbol_blacklist")):
                if self._warn_once(f"bl-aperta-{symbol}", symbol):
                    log.warning("bot %s: %s e' in blacklist ma ha una posizione APERTA: "
                                "resta gestita (stop e trailing attivi) fino alla "
                                "chiusura. La blacklist impedisce nuove aperture, non "
                                "chiude le posizioni in corso.", self.bot_id, symbol)
            if local:
                _ev_diag = None
                _f_diag = getattr(broker, "closed_on_exchange", None)
                if callable(_f_diag):
                    try:
                        _ev_diag = _f_diag(symbol)
                    except Exception:
                        _ev_diag = None
                _ws_diag = {}
                try:
                    _f_ws = getattr(broker, "ws_status", None)
                    _ws_diag = _f_ws() if callable(_f_ws) else {}
                except Exception:
                    _ws_diag = {}
                log.warning("bot %s RICONCILIA %s: reale=%s fonte=%s evento_chiusura=%s "
                            "canale[vivo=%s fonte=%s conto=%s chiuse=%s] "
                            "aperta_da_noi=%s aggiornata=%s",
                            self.bot_id, symbol,
                            "si" if real else "NO",
                            (real or {}).get("source", "-"),
                            _dt.datetime.fromtimestamp(_ev_diag).strftime("%H:%M:%S")
                            if _ev_diag else "nessuno",
                            _ws_diag.get("live"), _ws_diag.get("source"),
                            _ws_diag.get("account"), len(_ws_diag.get("chiuse") or []),
                            _dt.datetime.fromtimestamp(
                                local.get("opened_at") or 0).strftime("%H:%M:%S"),
                            _dt.datetime.fromtimestamp(
                                local.get("updated_at") or 0).strftime("%H:%M:%S"))
            if local and real:
                if real.get("pos_id"):
                    q("UPDATE positions SET pos_id=? WHERE bot_id=? AND symbol=?",
                      (str(real["pos_id"]), self.bot_id, symbol), commit=True)
                _ev = None
                _f_ev = getattr(broker, "closed_on_exchange", None)
                if callable(_f_ev):
                    try:
                        _ev = _f_ev(symbol)
                    except Exception:
                        _ev = None
                if _ev and _ev >= (local.get("opened_at") or 0):
                    log.warning("bot %s: %s CHIUSA sull'exchange alle %s (evento dal "
                                "canale privato) — finalizzo subito, senza aspettare "
                                "che l'endpoint posizioni si allinei",
                                self.bot_id, symbol,
                                _dt.datetime.fromtimestamp(_ev).strftime("%H:%M:%S"))
                    self._finalize_vanished(bot, broker, local, symbol)
                    continue
            if (real and local and local.get("opened_at")
                    and now() - (local.get("updated_at") or local["opened_at"]) > STALE_POS_S
                    and getattr(broker, "get_closed_pnl", None)):
                try:
                    _hist = broker.get_closed_pnl(symbol, limit=10)
                    if _hist is None:
                        raise RuntimeError("storico chiusure non leggibile")
                    _op_ms = int(local["opened_at"]) * 1000
                    _closed = []
                    for _h0 in _hist:
                        if int(_h0.get("updatedTime") or 0) <= _op_ms:
                            continue
                        _ok, _why = _hist_row_matches(_h0, local.get("qty"),
                                                      local.get("side"),
                                                      local.get("opened_at"))
                        if not _ok:
                            log.warning("bot %s: %s record di chiusura SCARTATO (%s) — "
                                        "la posizione resta APERTA", self.bot_id,
                                        symbol, _why)
                            continue
                        if self._hist_row_consumed(_h0):
                            log.warning("bot %s: %s record di chiusura gia' usato per "
                                        "finalizzare un'altra posizione (posId %s) — "
                                        "scartato", self.bot_id, symbol,
                                        _h0.get("posId"))
                            continue
                        _closed.append((_h0, _why))
                    if _closed:
                        _h, _why = max(_closed,
                                       key=lambda x: int(x[0].get("updatedTime") or 0))
                        log.warning("bot %s: %s data per APERTA dall'exchange ma lo "
                                    "STORICO registra una chiusura @ %s (pnl %s) dopo la "
                                    "nostra apertura — %s — endpoint posizioni in "
                                    "ritardo, finalizzo ora", self.bot_id, symbol,
                                    _fmt_px(_h.get("avgExitPrice") or 0),
                                    _h.get("closedPnl"), _why)
                        self._mark_hist_row_consumed(_h, symbol)
                        real = None
                except Exception as _e:
                    log.warning("bot %s: %s controllo storico chiusure fallito: %s",
                                self.bot_id, symbol, str(_e)[:100])
            if real and local and _ex_open is not None and symbol not in _ex_open:
                log.warning("bot %s: %s risulta APERTA da get_position ma NON compare "
                            "fra le posizioni dell'exchange — la tratto come chiusa e "
                            "finalizzo (fonte incrociata)", self.bot_id, symbol)
                real = None
            if real and not local:
                _entry = real.get("entry_price")
                try:
                    _entry = float(_entry) if _entry is not None else 0.0
                except (TypeError, ValueError):
                    _entry = 0.0
                if _entry <= 0:
                    log.warning("bot %s: %s NON adottata — l'exchange non ha restituito "
                                "un prezzo d'ingresso valido (avgPx=%r). Riprovo al "
                                "prossimo giro: la posizione resta orfana ma nessun "
                                "numero viene inventato", self.bot_id, symbol,
                                real.get("entry_price"))
                    self.log_decision({}, "hold",
                                      f"riconciliazione: {symbol} trovata su exchange ma "
                                      "SENZA prezzo d'ingresso verificabile — adozione "
                                      "rimandata (nessun entry inventato)", symbol)
                    continue
                # apertura VERA della posizione, se l'adapter la espone: con `now()` ogni
                # confronto successivo con lo storico ragiona su una data falsa. E
                # `opened_at` va anche nel DO UPDATE, altrimenti una riga riadottata si
                # tiene la data della volta prima.
                _opened = real.get("open_time")
                try:
                    _opened = int(_opened) // 1000 if _opened else 0
                except (TypeError, ValueError):
                    _opened = 0
                if not (0 < _opened <= now() + 60):
                    _opened = now()
                q("INSERT INTO positions (bot_id,user_id,side,qty,entry_price,opened_at,"
                  "updated_at,symbol,adopted,entry_src) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(bot_id,symbol) DO UPDATE SET "
                  "side=excluded.side, qty=excluded.qty, entry_price=excluded.entry_price, "
                  "opened_at=excluded.opened_at, updated_at=excluded.updated_at, "
                  "symbol=excluded.symbol, adopted=excluded.adopted, "
                  "entry_src=excluded.entry_src, "
                  "stop_loss=NULL, take_profit=NULL, trade_group_id=NULL, trail_tight=0, "
                  "trail_max=NULL, pushed_sl=NULL, pushed_tp=NULL, sl_ext=0, tp_ext=0, "
                  "mfe_pct=NULL, mae_pct=NULL, diary_json=NULL",
                  (self.bot_id, bot["user_id"], real["side"], real["qty"],
                   _entry, _opened, now(), symbol, 1, "exchange"), commit=True)
                _det = (f"riconciliazione: posizione {symbol} trovata su exchange, "
                        f"adottata con entry REALE {_fmt_px(_entry)} letto dal conto "
                        f"(SL ricalcolato al primo tick)")
                log.warning("bot %s: %s ADOTTATA — %s %s @ %s (apertura %s)",
                            self.bot_id, symbol, real["side"], real["qty"],
                            _fmt_px(_entry), _opened)
                self.log_decision({}, "hold", _det, symbol)
                from engine.notify import notify_async as _na
                _na(bot["user_id"],
                    f"📥 <b>{bot['name']}</b> · adopted {symbol}\n"
                    f"{str(real['side']).upper()} {real['qty']} @ {_fmt_px(_entry)}\n"
                    f"Posizione trovata sull'exchange e presa in carico "
                    f"(entry letto dal conto, SL ricalcolato al primo tick)", "trades")
            elif local and not real:
                self._finalize_vanished(bot, broker, local, symbol)
            if local and real:
                _k_sync = (self.bot_id, symbol)
                if now() - _STOP_SYNC_LAST.get(_k_sync, 0) >= STOP_SYNC_S:
                    _STOP_SYNC_LAST[_k_sync] = now()
                    self._sync_stop_da_exchange(bot, broker, symbol)
                q("UPDATE positions SET real_upnl=?, real_mark=?, real_margin=?, "
                  "real_leverage=COALESCE(?, real_leverage), "
                  "real_liq_price=COALESCE(?, real_liq_price), real_ts=? "
                  "WHERE bot_id=? AND symbol=?",
                  (real.get("upnl"), real.get("mark_price"), real.get("margin"),
                   real.get("leverage"), real.get("liq_price"), now(),
                   self.bot_id, symbol), commit=True)

            if local and real and abs((local["qty"] or 0) - real["qty"]) > 1e-9:
                q("UPDATE positions SET side=?, qty=?, entry_price=?, updated_at=? "
                  "WHERE bot_id=? AND symbol=?",
                  (real["side"], real["qty"], real["entry_price"], now(),
                   self.bot_id, symbol), commit=True)
                self._native_fail = getattr(self, "_native_fail", None) or set()
                self._native_fail.add(symbol)      # lo stop nativo va rimesso sulla size nuova
                self.log_decision({}, "hold",
                                  f"riconciliazione: {symbol} allineata alla size reale "
                                  f"({real['qty']})")

    def run(self):
        bot = self.bot()
        if not bot:
            return
        try:
            broker = self.make_broker(bot)
            strat_cls = REGISTRY[bot["strategy"]]
            _params = json.loads(bot["params_json"] or "{}")
            from engine.exchange import TAKER_FEE, SPOT_FEE
            _params["_fee_rate"] = (getattr(broker, "fee", None)
                                    or (SPOT_FEE if bot["market"] == "spot" else TAKER_FEE))
            strat = strat_cls(_params)
            self._riconcilia_protetta(bot, broker)
        except Exception as e:
            q("UPDATE bots SET status='error', status_detail=? WHERE id=?",
              (str(e)[:300], self.bot_id), commit=True)
            from engine.notify import notify_async
            notify_async(bot["user_id"], f"⚠️ Bot <b>{bot['name']}</b> error: {str(e)[:200]}",
                         "errors")
            return

        tick = TICK_SECONDS.get(strat.interval, 30)
        category = bot["market"]
        while not self.stop_event.is_set():
            try:
                bot = self.bot()
                if not bot:
                    break
                # Kill switch, tetto di perdita o errore: niente aperture, ma le posizioni
                # gia' aperte si gestiscono fino alla chiusura.
                solo_gestione = bot["status"] != "running"
                if solo_gestione and not self.positions():
                    break
                if self._va_riconciliato(bot, broker):
                    self._riconcilia_protetta(bot, broker)
                # freno per-bot: se ha superato il tetto di perdita, si ferma da solo
                dd = None if solo_gestione else check_bot_drawdown(bot)
                if dd:
                    self.log_decision({}, "killed", f"DRAWDOWN: {dd}", None)
                    if not self.positions():
                        break
                    solo_gestione = True
                if bot["mode"] == "paper":
                    use_testnet = Config.BYBIT_TESTNET
                    net = "testnet" if use_testnet else "mainnet"
                else:
                    krow = q("SELECT testnet, network FROM api_keys WHERE id=?",
                             (bot["api_key_id"],), one=True)
                    net = (krow["network"] or ("testnet" if krow["testnet"] else "mainnet"))                           if krow else "testnet"
                    use_testnet = net == "testnet"

                try:
                    _lim_s = get_limits(bot["user_id"])
                    if int(_lim_s.get("shock_guard") or 0) == 1 and \
                            int(_lim_s.get("shock_active") or 0) == 0 and \
                            time.time() - getattr(self, "_last_shock", 0) > SHOCK_OGNI:
                        self._last_shock = time.time()
                        _kb = fetch_klines("BTCUSDT", "5", 300, category, use_testnet,
                                           _bot_exchange(bot), demo=_bot_demo(bot),
                                           network=net)
                        _sh, _perche = rileva_shock(_kb)
                        if _sh and attiva_shock(bot["user_id"], _perche):
                            log.warning("utente %s: SHOCK rilevato — %s",
                                        bot["user_id"], _perche)
                            self.log_decision({}, "warn",
                                              f"SHOCK di mercato rilevato: {_perche}. "
                                              f"Aperture sospese per le strategie che non "
                                              f"lavorano in alta volatilita'. Le posizioni "
                                              f"aperte restano gestite. La ripresa e' "
                                              f"MANUALE: sblocca da Risk limits",
                                              bot["symbol"])
                            from engine.notify import notify_async as _notify_shock
                            _notify_shock(bot["user_id"],
                                         f"\u26a0\ufe0f <b>SHOCK DI MERCATO</b>\n{_perche}\n\n"
                                         f"Aperture sospese per rotation, scalper, mean "
                                         f"reversion e grid. Trend, swing e DCA restano "
                                         f"attivi.\nLe posizioni gia' aperte continuano a "
                                         f"essere gestite: stop e trailing lavorano.\n\n"
                                         f"<b>La ripresa e' manuale</b>: finche' non "
                                         f"sblocchi da Risk limits quei bot non aprono.",
                                         "risk")
                except Exception as _e_sh:
                    log.warning("shock detector non valutabile: %s", str(_e_sh)[:90])

                open_pos = self.positions()
                auto = bot.get("symbol_mode") == "auto"
                max_pos = max(1, int(bot.get("max_positions") or 1))

                # --- FASE 1: gestisci OGNI posizione aperta (chiusura / aggiorna SL) ---
                for pos in open_pos:
                    if self.stop_event.is_set():
                        break
                    cur_symbol = pos.get("symbol") or bot["symbol"]
                    try:
                        kl = fetch_klines(cur_symbol, strat.interval, strat.needs_klines,
                                          category, use_testnet, _bot_exchange(bot),
                                          demo=_bot_demo(bot),
                                          network=_key_network(bot.get("api_key_id")))
                        if not klines_sufficienti(kl, strat, cur_symbol):
                            self._difendi_senza_candele(bot, broker, pos)
                            continue
                    except KlinesUntrusted as e:
                        self.log_decision({}, "veto", str(e), cur_symbol)
                        log.warning("bot %s: %s", self.bot_id, str(e)[:180])
                        self._difendi_senza_candele(bot, broker, pos)
                        continue
                    except Exception as e:
                        log.warning("bot %s: gestione %s fallita: %s", self.bot_id, cur_symbol, str(e)[:120])
                        self._difendi_senza_candele(bot, broker, pos)
                        continue
                    try:
                        sig = strat.evaluate(kl, pos)
                    except Exception as e:
                        log.exception("bot %s: %s la strategia ha sollevato un errore",
                                      self.bot_id, cur_symbol)
                        if self._warn_once(f"strat-err-{cur_symbol}", cur_symbol):
                            self.log_decision({}, "warn",
                                              f"{cur_symbol}: la strategia ha sollevato un "
                                              f"errore ({type(e).__name__}: {str(e)[:70]}) "
                                              f"— symbol saltato in questo giro, gli altri "
                                              f"proseguono", cur_symbol)
                        continue
                    if (sig.action == "hold"
                            and (pos.get("stop_loss") or pos.get("take_profit"))):
                        _lvp = kl[-1][4] if kl else None
                        if _lvp and _lvp > 0:
                            _sd = pos.get("side")
                            _sl, _tp = pos.get("stop_loss"), pos.get("take_profit")
                            _hit = None
                            if _sd == "long":
                                if _sl and _lvp <= _sl:
                                    _hit = ("SL", _sl)
                                elif _tp and _lvp >= _tp:
                                    _hit = ("TP", _tp)
                            else:
                                if _sl and _lvp >= _sl:
                                    _hit = ("SL", _sl)
                                elif _tp and _lvp <= _tp:
                                    _hit = ("TP", _tp)
                            if _hit:
                                from engine.strategies.base import Signal as _Sig
                                sig = _Sig("close",
                                           f"{_hit[0]} software {_hit[1]:g} colpito "
                                           f"(prezzo {_lvp:g}): il livello a registro "
                                           f"si esegue anche se l'exchange non lo ha "
                                           f"accettato come nativo",
                                           signals={"price": _lvp})
                    price = kl[-1][4]
                    if pos and sig.action != "close":
                        sig = self._uscita_jev(bot, pos, sig, kl, cur_symbol, price) or sig
                    if pos and sig.action != "close":
                        sig = self._protezione_profitto(strat.p, pos, sig, cur_symbol, price) or sig
                    if pos:
                        _sg = sig.signals or {}
                        self.campiona_posizione(
                            pos, price,
                            ind={"rsi": _sg.get("rsi"), "adx": _sg.get("adx"),
                                 "atr": _sg.get("atr"), "pctb": _sg.get("pctb"),
                                 "jev": getattr(self, "_jev_usc_val", {}).get(cur_symbol)},
                            kl=kl)   # il regime lo prende dal Magister da solo
                    if sig.action == "close":
                        _lv = self._verify_level_exit(bot, broker, cur_symbol, pos, sig)
                        if _lv is False:
                            continue
                        try:
                            self.close_position(bot, broker, pos, sig, price)
                        except _PositionRealigned:
                            raise
                        except Exception as e:
                            # una moneta che non si chiude non deve fermare le altre
                            log.exception("bot %s: chiusura %s non riuscita", self.bot_id,
                                          cur_symbol)
                            if self._warn_once(f"chiusura-ko-{cur_symbol}", str(e)[:60]):
                                self.log_decision({}, "warn",
                                                  f"chiusura non riuscita ({str(e)[:120]}): "
                                                  f"posizione ancora aperta, si riprova",
                                                  cur_symbol)
                                self._avvisa_una_volta(
                                    bot, f"chiusura-ko-{cur_symbol}",
                                    f"⚠️ <b>{bot['name']}</b> · {cur_symbol}\nChiusura non "
                                    f"riuscita: {str(e)[:120]}. La posizione e' ancora aperta.")
                    else:
                        if (cur_symbol in getattr(self, "_native_fail", set())
                                and pos.get("stop_loss")):
                            # sola RIPUBBLICAZIONE dei livelli a registro: nessuna
                            # decisione nuova, quindi `pushed_*` non si tocca.
                            self._push_native_stop(bot, broker, cur_symbol,
                                                   pos.get("stop_loss"),
                                                   pos.get("take_profit"),
                                                   pos_side=(pos or {}).get("side"))
                        _sl_pre_all = sig.stop_loss
                        _mov_loggato = False
                        _mx_new = (sig.signals or {}).get("max_raggiunto")
                        _mx_old = pos.get("trail_max")
                        _sl_reg = pos.get("stop_loss")
                        _scost = (abs(sig.stop_loss - _sl_reg) / _sl_reg * 100.0
                                  if (sig.stop_loss and _sl_reg) else None)
                        if (_mx_new and _mx_old and sig.stop_loss
                                and abs(_mx_new - _mx_old) < 1e-12
                                and _scost is not None and _scost < 0.1
                                and sig.stop_loss != _sl_reg):
                            log.info("bot %s: %s stop %s vs %s a registro ma massimo "
                                     "invariato (%s): differenza di arrotondamento, non "
                                     "un movimento — non lo rimando",
                                     self.bot_id, cur_symbol, _fmt_px(sig.stop_loss),
                                     _fmt_px(pos.get("stop_loss")), _fmt_px(_mx_new))
                            sig.stop_loss = pos.get("stop_loss")
                        if sig.stop_loss:
                            _f_all = getattr(broker, "allinea_stop", None)
                            if callable(_f_all):
                                _side = (pos.get("side") or "").strip().lower()
                                if _side in ("long", "short"):
                                    try:
                                        sig.stop_loss = _f_all(cur_symbol, sig.stop_loss,
                                                               _side)
                                    except Exception:
                                        pass
                                else:
                                    log.warning("bot %s: %s lato posizione ignoto (%r) — "
                                                "stop non allineato al tick, il valore "
                                                "mostrato puo' differire da quello "
                                                "sull'exchange", self.bot_id, cur_symbol,
                                                pos.get("side"))
                        if sig.stop_loss and sig.stop_loss != pos.get("stop_loss"):
                            _prec = pos.get("stop_loss")
                            _verso = ("protegge di piu'"
                                      if _prec is None or
                                      ((pos or {}).get("side") == "long") == (sig.stop_loss > _prec)
                                      else "allarga")
                            _ss_ = sig.signals or {}
                            _e_trail = ("max_raggiunto" in _ss_) or ("trail" in _ss_)
                            _mov_loggato = True
                            _mosso_solo_dal_tick = (
                                _prec is not None and _sl_pre_all is not None
                                and abs(_sl_pre_all - _prec) < 1e-12)
                            if _mosso_solo_dal_tick:
                                _tipo, _causa = "stop", "allineamento al tick"
                            elif ("profit_lock" in _ss_
                                  and abs(float(_ss_["profit_lock"]) - float(_sl_pre_all or 0))
                                  < 1e-9 * max(1.0, abs(float(_ss_["profit_lock"])))):
                                _tipo, _causa = "lock", "protezione profitto"
                            elif _e_trail:
                                _tipo, _causa = "trail", "trailing"
                            else:
                                _tipo, _causa = "stop", "ricalcolo della strategia"
                            _mx_ = _ss_.get("max_raggiunto")
                            _det = f"{_causa}, {_verso}"
                            if _e_trail and _mx_:
                                _det = f"{_causa}, massimo {_fmt_px(_mx_)}, {_verso}"
                            self.log_decision(
                                _ss_, _tipo,
                                f"stop {_fmt_px(_prec)} -> {_fmt_px(sig.stop_loss)} "
                                f"({_det}, prezzo {_fmt_px(price)})",
                                cur_symbol)
                            if _mx_new:
                                q("UPDATE positions SET trail_max=? WHERE bot_id=? AND "
                                  "symbol=?", (_mx_new, self.bot_id, cur_symbol),
                                  commit=True)
                            q("UPDATE positions SET stop_loss=?, updated_at=? WHERE bot_id=? AND symbol=?",
                              (sig.stop_loss, now(), self.bot_id, cur_symbol), commit=True)
                            # specchia il trailing anche sullo stop NATIVO exchange:
                            # scatta solo quando lo SL cambia davvero (stessa condizione
                            # della persistenza) -> niente chiamate API a vuoto.
                            # lo STOP e' una decisione della strategia (trailing o
                            # ricalcolo); il TP viene dal registro e si ripubblica soltanto.
                            self._push_native_stop(bot, broker, cur_symbol, sig.stop_loss,
                                                   pos.get("take_profit"),
                                                   sl_da_strategia=True,
                                                   pos_side=(pos or {}).get("side"))
                        # CAMBIO DI STADIO DEL TRAILING (largo<->stretto): loggato UNA volta al
                        # passaggio, non throttled, sia a video (decision log, tipo "trail") sia
                        # su file (log.info -> tradewbot.log). Senza questo il restringimento
                        # sarebbe invisibile.
                        _ss = sig.signals or {}
                        new_tight = 1 if _ss.get("trail") == "tight" else 0
                        if new_tight != (1 if pos.get("trail_tight") else 0):
                            q("UPDATE positions SET trail_tight=? WHERE bot_id=? AND symbol=?",
                              (new_tight, self.bot_id, cur_symbol), commit=True)
                            if new_tight:
                                _da, _a_ = pos.get("stop_loss"), sig.stop_loss
                                if _da is not None and _a_ is not None and abs(_da - _a_) < 1e-12:
                                    _m = (f"trailing -> STRETTO @{_fmt_px(price)}: stop gia' "
                                          f"a {_fmt_px(_a_)}, il ratchet lo tiene (nessuno "
                                          f"spostamento), profitto oltre {_ss.get('trail_th_atr')} ATR")
                                else:
                                    _m = (f"trailing -> STRETTO @{_fmt_px(price)}: stop "
                                          f"{_fmt_px(_da)} -> {_fmt_px(_a_)} "
                                          f"({_ss.get('trail_tight_atr')} ATR), profitto oltre {_ss.get('trail_th_atr')} ATR")
                            else:
                                _m = (f"trailing -> largo @{_fmt_px(price)}: "
                                      f"stop mantenuto a {_fmt_px(sig.stop_loss)} (ratchet)")
                            self.log_decision(_ss, "trail", _m, cur_symbol)
                            log.info("bot %s: %s %s — %s", self.bot_id, cur_symbol,
                                     "TRAIL_TIGHTEN" if new_tight else "TRAIL_WIDEN", _m)
                        _dup = (_mov_loggato and sig.action == "hold"
                                and "trailing" in (sig.reason or "").lower())
                        if not _dup and (sig.action != "hold" or (now() % 300) < tick):
                            self.log_decision(sig.signals, "hold", sig.reason, cur_symbol)

                # --- FASE 2: apertura nuovi slot, se ce ne sono di liberi ---
                open_pos = self.positions()                  # rileggo dopo le chiusure
                held_symbols = {p.get("symbol") or bot["symbol"] for p in open_pos}
                free_slots = 0 if solo_gestione else max_pos - len(open_pos)

                if free_slots <= 0:
                    pass  # tutti gli slot occupati: solo gestione, nessuna apertura
                elif bot.get("magister_paused"):
                    # pausa "soft" di Magister: nessuna NUOVA apertura, ma le posizioni
                    # aperte continuano a essere gestite nella Fase 1 (stop/TP attivi).
                    if not open_pos and (now() % 300) < tick:
                        self.log_decision({}, "hold",
                                          bot.get("magister_note") or "aperture sospese da Magister (regime non adatto)", None)
                elif auto:
                    # flat/slot liberi in auto: raccoglie i segnali sui candidati,
                    # ordina per strength e apre sui migliori (uno per symbol, max free_slots)
                    candidates = scanner.top_symbols(category, bot.get("universe_size") or 30,
                                                     use_testnet, _bot_exchange(bot), net)
                    actionable, scanned = [], 0
                    _scan_t0 = time.time()
                    _held_n = _bad_n = _vkl_n = _untrad_n = _klerr_n = 0
                    blacklist = parse_blacklist(bot.get("symbol_blacklist"))
                    bl_hit = set()
                    min_liq = float(strat.p.get("min_liquidity_musdt", 0) or 0)
                    liq_hit = set()
                    _noncrypto_hit = set()
                    min_pl = float(strat.p.get("min_pos_limit_musdt", 0) or 0)
                    _poslmt_hit = set()
                    _poslmt_vals = []
                    best_prox = 0.0
                    nowt = time.time()
                    for cand in candidates:
                        if self.stop_event.is_set():
                            break
                        if cand["symbol"] in held_symbols:
                            _held_n += 1
                            continue  # già una posizione su questo symbol: skip
                        if cand["symbol"].upper() in blacklist:
                            bl_hit.add(cand["symbol"])
                            continue  # blacklist del bot: mai aprire qui
                        if cand["symbol"] in getattr(self, "_untradable", set()):
                            _untrad_n += 1
                            continue
                        if bot.get("crypto_only") and hasattr(broker, "asset_class"):
                            _ac = broker.asset_class(cand["symbol"])
                            if _ac is not None and _ac != "crypto":
                                _noncrypto_hit.add(cand["symbol"])
                                continue
                        if min_pl > 0 and hasattr(broker, "pos_limit"):
                            try:
                                _pl = broker.pos_limit(cand["symbol"])
                            except Exception as e:
                                log.warning("bot %s: tetto posizione di %s non leggibile "
                                            "(%s) — filtro non applicato a questo giro",
                                            self.bot_id, cand["symbol"], str(e)[:80])
                                _pl = None
                            if _pl is not None:
                                _poslmt_vals.append(_pl)
                            if _pl is not None and _pl < min_pl * 1e6:
                                _poslmt_hit.add(cand["symbol"])
                                continue
                        if (min_liq > 0 and not use_testnet
                                and float(cand.get("turnover") or 0) < min_liq * 1e6):
                            liq_hit.add(cand["symbol"])
                            continue  # book troppo sottile per questo bot
                        bad_ts = self._bad_symbols.get(cand["symbol"])
                        if bad_ts and nowt - bad_ts < 900:
                            _bad_n += 1
                            continue
                        try:
                            kl = fetch_klines(cand["symbol"], strat.interval,
                                              strat.needs_klines, category, use_testnet,
                                              _bot_exchange(bot), demo=_bot_demo(bot),
                                              network=_key_network(bot.get("api_key_id")))
                            if not klines_sufficienti(kl, strat, cand["symbol"]):
                                continue
                            self._bad_symbols.pop(cand["symbol"], None)
                        except KlinesUntrusted as e:
                            _vkl_n += 1
                            self.log_decision({}, "veto", str(e), cand["symbol"])
                            log.warning("bot %s: %s", self.bot_id, str(e)[:180])
                            continue
                        except Exception as e:
                            _klerr_n += 1
                            if not bad_ts:
                                log.warning("bot %s: %s escluso dallo scan per 15 min: %s",
                                            self.bot_id, cand["symbol"], str(e)[:120])
                            self._bad_symbols[cand["symbol"]] = nowt
                            continue
                        scanned += 1
                        best_prox = max(best_prox, strat.proximity(kl))
                        # order book fresco (real-time) solo se il bot usa il filtro imbalance:
                        # è un dato che invecchia in fretta, va preso al momento, non in cache lunga
                        if strat.p.get("ob_imbalance_block", 0):
                            from engine.exchange import get_orderbook_imbalance
                            strat.p["_orderbook"] = get_orderbook_imbalance(
                                cand["symbol"], category, use_testnet,
                                exchange=_bot_exchange(bot), demo=_bot_demo(bot),
                                network=_key_network(bot.get("api_key_id")))
                        sig = strat.evaluate(kl, None)
                        if sig.action in ("open_long", "open_short"):
                            actionable.append((sig.strength, cand["symbol"], sig, kl[-1][4]))
                        elif sig.action == "veto":
                            self.log_decision(sig.signals, "veto", sig.reason, cand["symbol"])
                        else:
                            self._registra_attesa_pctb(sig, cand["symbol"], kl)
                    self.record_proximity(best_prox, fired=bool(actionable))
                    if bl_hit and (now() % 300) < tick:
                        names = ", ".join(sorted(bl_hit))
                        self.log_decision({"blacklist": sorted(bl_hit)}, "veto",
                                          f"BLACKLIST: esclusi dallo scan: {names}")
                        log.info("bot %s: blacklist, esclusi dallo scan: %s", self.bot_id, names)
                    if _noncrypto_hit and (now() % 300) < tick:
                        _n = ", ".join(sorted(_noncrypto_hit))
                        self.log_decision({"non_crypto_excluded": sorted(_noncrypto_hit)},
                                          "veto",
                                          f"SOLO CRYPTO: esclusi dallo scan (azioni/materie "
                                          f"prime dichiarate dal listino exchange): {_n}")
                        log.info("bot %s: filtro solo-crypto, esclusi: %s", self.bot_id, _n)
                    if _poslmt_hit and len(_poslmt_vals) > 1 and len(set(_poslmt_vals)) == 1:
                        _uno = next(iter(set(_poslmt_vals)))
                        if self._warn_once(f"poslmt-piatto-{self.bot_id}", str(_uno)):
                            log.warning(
                                "bot %s: il tetto di posizione e' IDENTICO su tutti i %s "
                                "strumenti esaminati (%s USDT): su questo conto non e' un "
                                "giudizio per strumento ma il limite del livello di conto, "
                                "quindi min_pos_limit_musdt non filtra — o passa tutto o "
                                "blocca tutto. Con la soglia a %s milioni sta bloccando "
                                "tutto.", self.bot_id, len(_poslmt_vals),
                                format(_uno, ",.0f"), min_pl)
                    if _poslmt_hit and (now() % 300) < tick:
                        _n = ", ".join(sorted(_poslmt_hit))
                        self.log_decision({"pos_limit_excluded": sorted(_poslmt_hit),
                                           "min_pos_limit_musdt": min_pl}, "veto",
                                          f"TETTO POSIZIONE: esclusi dallo scan (limite "
                                          f"exchange sotto {min_pl:g}M USDT): {_n}")
                        log.info("bot %s: filtro tetto posizione <%gM, esclusi: %s",
                                 self.bot_id, min_pl, _n)
                    if liq_hit and (now() % 300) < tick:
                        names = ", ".join(sorted(liq_hit))
                        self.log_decision({"liquidity_excluded": sorted(liq_hit),
                                           "min_liquidity_musdt": min_liq}, "veto",
                                          f"LIQUIDITÀ: esclusi dallo scan (turnover 24h sotto "
                                          f"{min_liq:g}M USDT): {names}")
                        log.info("bot %s: filtro liquidità <%gM, esclusi: %s",
                                 self.bot_id, min_liq, names)
                    actionable.sort(key=lambda x: -x[0])
                    n_opened = 0
                    for strength, sym, sig, price in actionable:
                        if n_opened >= free_slots:
                            break
                        if self.stop_event.is_set():
                            break
                        try:
                            if self.open_position(bot, broker, sig, price, sym):
                                n_opened += 1
                        except RiskVeto as v:
                            self.log_decision(sig.signals, "veto", f"RISK: {v}", sym)
                            if getattr(v, "scope", "global") == "global":
                                break      # limite globale (kill switch, perdita giorno, cap posizioni): inutile insistere
                            continue       # veto sul singolo symbol: salto e provo i prossimi candidati
                        except Exception as e:
                            # coppia inesistente/delistata su Bitget (25100 & co.): marcala bad
                            # cosi' lo scanner la esclude per 15 min -> niente flood di ordini
                            # identici respinti a ogni tick.
                            if _is_dead_symbol_err(e):
                                first = sym not in self._bad_symbols
                                self._bad_symbols[sym] = nowt
                                try:    # memoria condivisa: lo scanner non la ripropone piu'.
                                        # Per RETE e solo per Bitget: il registro vive
                                        # nell'adapter Bitget e i codici sono suoi.
                                    if _bot_exchange(bot) == "bitget":
                                        from engine.exchange_bitget import mark_dead_symbol
                                        mark_dead_symbol(sym, demo=(net == "demo"))
                                except Exception:
                                    pass
                                if first:
                                    self.log_decision(sig.signals, "veto",
                                                      "coppia non negoziabile sull'exchange, esclusa dallo scan", sym)
                                    log.warning("bot %s: %s non negoziabile, escluso dallo scan: %s",
                                                self.bot_id, sym, str(e)[:120])
                                continue
                            # robustezza: un errore d'ordine/API su UN symbol non deve abortire
                            # l'intera fase di apertura né far scattare un tick-error. Isolo, loggo, proseguo.
                            self.log_decision(sig.signals, "veto",
                                              f"ERRORE apertura {sym}: {str(e)[:140]}", sym)
                            log.warning("bot %s: apertura fallita su %s, proseguo: %s",
                                        self.bot_id, sym, str(e)[:200])
                            continue
                    _spiegati = (_held_n + len(bl_hit) + len(liq_hit) + _bad_n + _vkl_n
                                 + len(_noncrypto_hit) + len(_poslmt_hit) + _untrad_n
                                 + _klerr_n + scanned)
                    _resto = len(candidates) - _spiegati
                    log.info("bot %s SCAN: universo=%d gia'_in_pos=%d blacklist=%d "
                             "liquidita'=%d tetto_posizione=%d non_crypto=%d "
                             "non_operabili=%d candele_ko=%d esclusi_15m=%d "
                             "veto_candele=%d analizzati=%d non_spiegati=%d segnali=%d "
                             "aperture=%d slot_liberi=%d durata=%.1fs",
                             self.bot_id, len(candidates), _held_n, len(bl_hit),
                             len(liq_hit), len(_poslmt_hit), len(_noncrypto_hit),
                             _untrad_n, _klerr_n, _bad_n, _vkl_n, scanned, _resto,
                             len(actionable), n_opened, free_slots,
                             time.time() - _scan_t0)
                    if candidates and not scanned:
                        # nessun candidato analizzato NON e' un esito normale: il bot non
                        # puo' aprire nulla, e senza una riga esplicita sembra solo che
                        # "non ci siano segnali".
                        _cause = {"gia_in_pos": _held_n, "blacklist": len(bl_hit),
                                  "liquidita": len(liq_hit),
                                  "tetto_posizione": len(_poslmt_hit),
                                  "non_crypto": len(_noncrypto_hit),
                                  "non_operabili": _untrad_n,
                                  "candele_ko": _klerr_n, "esclusi_15m": _bad_n,
                                  "veto_candele": _vkl_n, "non_spiegati": _resto}
                        log.warning("bot %s: NESSUN candidato analizzato su %d "
                                    "dell'universo — il bot non puo' aprire niente. "
                                    "Scartati per: %s", self.bot_id, len(candidates),
                                    ", ".join(f"{k}={v}" for k, v in _cause.items() if v))
                    if n_opened == 0 and not open_pos and (now() % 300) < tick:
                        self.log_decision({"scanned": scanned, "signals": len(actionable)},
                                          "hold", f"scan: {len(actionable)} segnali su {scanned} symbol, nessuna apertura")
                else:
                    # manuale: una sola posizione sul symbol fisso (se slot libero e non già aperta)
                    if bot["symbol"] not in held_symbols:
                        try:
                            kl = fetch_klines(bot["symbol"], strat.interval,
                                              strat.needs_klines, category, use_testnet,
                                              _bot_exchange(bot), demo=_bot_demo(bot),
                                              network=_key_network(bot.get("api_key_id")))
                            if not klines_sufficienti(kl, strat, bot["symbol"]):
                                self._dormi(tick)
                                continue
                        except KlinesUntrusted as e:
                            self.log_decision({}, "veto", str(e), bot["symbol"])
                            log.warning("bot %s: %s", self.bot_id, str(e)[:180])
                            self._dormi(tick)
                            continue
                        # order book fresco anche in MANUALE: prima veniva iniettato solo
                        # nello scan auto -> col filtro imbalance attivo, in manuale il
                        # filtro era silenziosamente spento.
                        if strat.p.get("ob_imbalance_block", 0):
                            from engine.exchange import get_orderbook_imbalance
                            strat.p["_orderbook"] = get_orderbook_imbalance(
                                bot["symbol"], category, use_testnet,
                                exchange=_bot_exchange(bot), demo=_bot_demo(bot),
                                network=_key_network(bot.get("api_key_id")))
                        sig = strat.evaluate(kl, None)
                        price = kl[-1][4]
                        self.record_proximity(strat.proximity(kl),
                                              fired=sig.action in ("open_long", "open_short"))
                        if sig.action in ("open_long", "open_short"):
                            try:
                                self.open_position(bot, broker, sig, price)
                            except RiskVeto as v:
                                self.log_decision(sig.signals, "veto", f"RISK: {v}", bot["symbol"])
                        elif sig.action != "hold" or (now() % 300) < tick:
                            self.log_decision(sig.signals, sig.action, sig.reason, bot["symbol"])

                # equity snapshot (per il grafico storico): somma l'uPnL di TUTTE le posizioni
                if time.time() - self._last_equity > EQUITY_EVERY:
                    upnl = 0.0
                    _all_priced = True
                    for p in self.positions():
                        try:
                            from engine.exchange import last_price
                            px_now = last_price(p.get("symbol") or bot["symbol"], category,
                                                use_testnet, _bot_exchange(bot),
                                                demo=_bot_demo(bot), network=net)
                            if not px_now:
                                _all_priced = False
                                break
                            d = 1 if p["side"] == "long" else -1
                            upnl += (px_now - p["entry_price"]) * p["qty"] * d
                        except Exception:
                            _all_priced = False
                            break
                    if _all_priced:
                        eq = self.realized_equity(bot) + upnl
                        q("INSERT INTO equity_snapshots (bot_id,user_id,ts,equity,unrealized_pnl) "
                          "VALUES (?,?,?,?,?)", (self.bot_id, bot["user_id"], now(), eq, upnl),
                          commit=True)
                        self._last_equity = time.time()
                    else:
                        log.warning("bot %s: snapshot equity saltato, prezzo non "
                                    "disponibile per una posizione", self.bot_id)

                try:
                    from engine import pnl_audit as _pa
                    if _pa.due(self.bot_id):
                        from engine.notify import notify_async as _nax
                        _pa.audit_bot(bot, broker, self.bot_id, notify=_nax)
                except Exception as _ae:
                    log.info("bot %s: audit PnL saltato (%s)", self.bot_id, str(_ae)[:80])

                q("UPDATE bots SET last_heartbeat=?, status_detail=NULL WHERE id=?",
                  (now(), self.bot_id), commit=True)
                self._consec_errors = 0
            except _PositionRealigned as e:
                # riallineamento posizione (non un errore): azzero il contatore, il
                # prossimo tick gestisce col lato corretto. Nessuno stop, nessun allarme.
                self._consec_errors = 0
                log.info("bot %s: posizione %s riallineata, tick rientra pulito",
                         self.bot_id, str(e))
                q("UPDATE bots SET last_heartbeat=?, status_detail=NULL WHERE id=?",
                  (now(), self.bot_id), commit=True)
            except Exception as e:
                from engine.exchange_okx import _EmptyBook as _EB
                if isinstance(e, _EB):
                    log.warning("bot %s: %s — il tick prosegue, il contatore errori NON "
                                "avanza (mercato senza controparte, non un guasto)",
                                self.bot_id, str(e)[:200])
                    q("UPDATE bots SET status_detail=? WHERE id=?",
                      (str(e)[:300], self.bot_id), commit=True)
                    self._dormi(tick)
                    continue
                self._consec_errors += 1
                log.exception("bot %s tick error (%s consecutivi)", self.bot_id,
                              self._consec_errors)
                q("UPDATE bots SET status_detail=? WHERE id=?", (str(e)[:300], self.bot_id),
                  commit=True)
                if self._consec_errors >= MAX_CONSEC_ERRORS:
                    if self._consec_errors > MAX_CONSEC_ERRORS:
                        self._dormi(tick)
                        continue
                    q("UPDATE bots SET status='error' WHERE id=? AND status='running'",
                      (self.bot_id,), commit=True)
                    from engine.notify import notify_async
                    notify_async(bot["user_id"],
                                 f"⚠️ Bot <b>{bot['name']}</b> stopped after "
                                 f"{self._consec_errors} consecutive errors:\n{str(e)[:200]}",
                                 "errors")
                    if not self.positions():
                        break
            self._dormi(tick)


def chiusura_dall_exchange(inst_id: str, account_tag: str = ""):
    """L'exchange ha comunicato la chiusura di `inst_id`: sveglia chi la tiene aperta."""
    try:
        _base = (inst_id or "").split("_")[0]          # BTC-USD_UM_XPERP-1 -> BTC-USD
        _sym = _base.replace("-", "")
        if not _sym:
            return
        _mgr = BotManager._instance
        if _mgr is None:
            return
        for _bid, _run in list(getattr(_mgr, "runners", {}).items()):
            if not _run or not _run.is_alive():
                continue
            _ha = q("SELECT 1 FROM positions WHERE bot_id=? AND symbol=? AND qty>0 "
                    "LIMIT 1", (_bid, _sym), one=True)
            if not _ha:
                continue
            _run._forza_riconcilia = True
            _run.svegliami(f"{_sym} risulta CHIUSA sull'exchange")
    except Exception as e:
        # non deve MAI disturbare il thread del socket
        log.warning("risveglio per chiusura %s fallito: %s", inst_id, str(e)[:120])


def manual_close(bot_id: int, symbol: str = None) -> dict:
    if not trading_active():
        return {"closed": False,
                "detail": "Questa istanza è in STANDBY: non invia ordini all'exchange. "
                          "Promuovila ad ATTIVA dal pannello admin (o usa l'istanza attiva) "
                          "per chiudere la posizione."}
    runner = BotRunner(bot_id)
    bot = runner.bot()
    if not bot:
        raise RuntimeError("bot non trovato")
    from engine.strategies.base import Signal
    from engine.exchange import last_price
    from config import Config as _C
    if bot["mode"] != "live" or not bot.get("api_key_id"):
        use_testnet = _C.BYBIT_TESTNET
        _net = "testnet" if use_testnet else "mainnet"
    else:
        _kr = q("SELECT testnet, network FROM api_keys WHERE id=?",
                (bot["api_key_id"],), one=True)
        _net = (_kr["network"] or ("testnet" if _kr["testnet"] else "mainnet")) if _kr else "testnet"
        use_testnet = _net == "testnet"
    broker = runner.make_broker(bot)
    n = 0
    with _order_lock(bot_id):
        targets = [runner.position(symbol)] if symbol else runner.positions()
        targets = [p for p in targets if p]
        if not targets:
            return {"closed": False, "detail": "nessuna posizione aperta"}
        for pos in targets:
            px = last_price(pos.get("symbol") or bot["symbol"], bot["market"],
                            use_testnet, _bot_exchange(bot),
                            demo=_bot_demo(bot), network=_net)
            runner.close_position(bot, broker, pos, Signal("close", "chiusura manuale"), px)
            n += 1
    return {"closed": True, "n": n}


class BotManager:
    _instance = None
    _lock = threading.Lock()

    def __init__(self):
        self._avvio = threading.RLock()
        self.runners: dict[int, BotRunner] = {}

    @classmethod
    def get(cls) -> "BotManager":
        with cls._lock:
            if cls._instance is None:
                cls._instance = BotManager()
            return cls._instance

    def start_bot(self, bot_id: int):
        with self._avvio:           # due richieste insieme non devono lasciare due motori
            self.stop_bot(bot_id, mark=False)
            q("UPDATE bots SET status='running', status_detail=NULL WHERE id=?", (bot_id,), commit=True)
            r = BotRunner(bot_id)
            self.runners[bot_id] = r
            r.start()

    def stop_bot(self, bot_id: int, mark=True, wait: float = 0.0):
        """wait > 0: aspetta (fino a `wait` secondi) che il thread del runner esca.
        Serve dove dopo lo stop si mandano ordini (chiusura manuale): senza join il
        runner poteva essere a metà tick e chiudere IN PARALLELO -> doppio ordine,
        che con reduce_only viene rifiutato ma resta un errore evitabile."""
        r = self.runners.pop(bot_id, None)
        if r:
            r.stop_event.set()
            if wait > 0 and r.is_alive():
                r.join(timeout=wait)
        if mark:
            q("UPDATE bots SET status='stopped' WHERE id=? AND status IN ('running','error')",
              (bot_id,), commit=True)

    def riprendi_gestione(self, user_id: int = None):
        """Riavvia la sola gestione dei bot fermati dal sistema che hanno posizioni aperte."""
        for row in q("SELECT DISTINCT b.id, b.user_id FROM bots b JOIN positions p "
                     "ON p.bot_id=b.id WHERE b.status IN ('killed','error') AND p.qty>0"):
            vivo = self.runners.get(row["id"])
            if (user_id and row["user_id"] != user_id) or (vivo and vivo.is_alive()):
                continue
            self.runners[row["id"]] = BotRunner(row["id"])
            self.runners[row["id"]].start()

    def resume_running(self):
        """Al boot riavvia i bot che risultavano running."""
        for row in q("SELECT id FROM bots WHERE status='running'"):
            self.start_bot(row["id"])
        self.riprendi_gestione()
        self.start_magister()
        try:
            from engine import ha_sync
            ha_sync.start()   # HA: pull DB primario->standby (no-op se non configurato)
        except Exception as e:
            log.warning("HA sync non avviato: %s", str(e)[:120])

    def start_magister(self):
        """Avvia il daemon di Magister (un solo thread per processo)."""
        if getattr(self, "_magister_thread", None) and self._magister_thread.is_alive():
            return
        self._magister_thread = threading.Thread(target=self._magister_loop,
                                                 daemon=True, name="magister")
        self._magister_thread.start()

    def _magister_loop(self):
        from engine import magister
        last_run = {}   # user_id -> timestamp ultimo run
        _ok_run = {}
        _avvio = time.time()
        TICK = 30       # cadenza base del loop; il rispetto dell'intervallo è per-utente
        while True:
            try:
                nowt = time.time()
                # utenti con Magister abilitato + il loro intervallo personale
                rows = q("SELECT user_id, magister_interval FROM user_settings WHERE magister_enabled=1 "
                         "OR user_id IN (SELECT user_id FROM bots WHERE magister_paused=1)")
                for r in rows:
                    uid = r["user_id"]
                    interval = max(30, int(r["magister_interval"] or 180))
                    if nowt - last_run.get(uid, 0) < interval:
                        continue   # non è ancora il momento per questo utente
                    if magister.magister_active(uid):
                        last_run[uid] = nowt
                        try:
                            if magister.run_for_user(uid) is not False:
                                _ok_run[uid] = nowt
                        except Exception as e:
                            log.warning("magister utente %s: %s", uid, str(e)[:150])
                        _muto_da = nowt - _ok_run.get(uid, _avvio)
                        if _muto_da > MAGISTER_MUTO_S:
                            _ok_run[uid] = nowt      # non ripetere ogni giro
                            log.warning("magister utente %s: nessuna classificazione "
                                        "riuscita da %.0f minuti — i bot non vengono "
                                        "ne' sospesi ne' ripresi", uid, _muto_da / 60)
                            try:
                                from engine.notify import notify_async
                                notify_async(uid,
                                             "⚠️ <b>MAGISTER inattivo</b>\n"
                                             f"Nessuna classificazione del regime riuscita "
                                             f"da {_muto_da/3600:.1f} ore. I bot non "
                                             "vengono sospesi ne' ripresi: le strategie "
                                             "operano senza il filtro di regime.",
                                             "errors")
                            except Exception:
                                pass
                    else:
                        _fermi = q("SELECT id, name, user_id FROM bots WHERE user_id=? "
                                   "AND magister_paused=1", (uid,))
                        if _fermi:
                            q("UPDATE bots SET magister_paused=0, magister_note=NULL "
                              "WHERE user_id=? AND magister_paused=1", (uid,),
                              commit=True)
                            log.warning("Magister non attivo per l'utente %s: tolta la "
                                        "sospensione a %s bot che erano rimasti in "
                                        "pausa (%s)", uid, len(_fermi),
                                        ", ".join(b["name"] for b in _fermi))
                            try:
                                from engine.notify import notify_async
                                notify_async(uid,
                                             "▶️ <b>Magister non attivo</b>\n"
                                             f"Tolta la sospensione a {len(_fermi)} bot "
                                             "che erano rimasti in pausa: "
                                             + ", ".join(b["name"] for b in _fermi)
                                             + ".\nUna pausa decisa dal Magister vale "
                                             "finche' il Magister e' attivo — senza di "
                                             "lui i bot resterebbero fermi per sempre.",
                                             "errors")
                            except Exception:
                                pass
            except Exception as e:
                log.warning("magister loop: %s", str(e)[:150])
            try:
                from engine import recap
                recap.tick()
            except Exception as e:
                log.warning("riepiloghi: %s", str(e)[:150])
            try:
                from engine import ampiezza_alt
                ampiezza_alt.tieni_aggiornato()
            except Exception as e:
                log.warning("indice altcoin: %s", str(e)[:150])
            time.sleep(TICK)
