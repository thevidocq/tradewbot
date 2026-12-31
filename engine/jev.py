"""COS'E'. Jev NON e' un LLM e non sostituisce il provider LLM dell'utente: non scrive
testo, quindi non puo' fare il lavoro del Magister (che deve produrre valori nuovi e la
motivazione scritta). Prende uno STATO e DOMANDE TIPIZZATE, e risponde con una
probabilita' calibrata. Un solo endpoint: POST https://api.typesafe.ai/v1/systemone.

DEGRADO. Chiave assente, rete giu', risposta malformata, timeout: il giudizio manca e
l'apertura PROSEGUE (nessun veto). Un servizio esterno appena nato non deve poter
fermare il bot restando muto."""
import json
import time
import logging
import urllib.request

from engine.safe_http import safe_urlopen

log = logging.getLogger("jev")

ENDPOINT = "https://api.typesafe.ai/v1/systemone"
MODELLO_DEFAULT = "jev-latest"
CACHE_TTL = 60          # s: stesso simbolo+lato entro un minuto = stessa risposta
MACRO_TTL = 300         # s: l'ADX di BTC/ETH cambia lentamente, 5 minuti bastano
TIMEOUT_MAX = 15        # s: oltre non ha senso, siamo dentro il tick

MODI_ACCESI = ("passivo", "attivo", "completo")

STRATEGIE_ESCLUSE = ("meanrev", "grid", "dca")
MODI_VETO = ("attivo", "completo")        # veta le aperture
MODO_USCITA = "completo"                  # l'unico che chiude le posizioni

_cache = {}             # (user_id, symbol, side, strategia) -> (ts, prob)
CACHE_MAX = 500         # oltre si svuota: e' una cache di un minuto, non un archivio
_macro_cache = {}       # (exchange, network) -> (ts, dict adx macro)

PAUSA_DOPO_ERRORE = 60  # s
_fermo_fino = 0.0

DOMANDE_INGRESSO = {
    "fase": {
        "type": "score",
        "instructions": "At what stage is the price move that this trade would join?",
        "criteria": [
            "Just starting: the move is young, price is still near where it began and "
            "momentum is building",
            "Well under way: a clear move has already happened and is still progressing",
            "Stretched or exhausted: price has already moved far and fast, momentum is "
            "extreme or fading",
        ],
    },
    "qualita": {
        "type": "score",
        "instructions": "How clean is the setup for entering on the indicated side?",
        "criteria": [
            "Messy: conflicting indicators, choppy price, an isolated sudden spike or "
            "thin volume",
            "Mixed: some confirmation, but also clear warning signs",
            "Clean: indicators agree, orderly price action and volume confirming the "
            "direction",
        ],
    },
    "rischio": {
        "type": "score",
        "instructions": ("How exposed is this trade to a quick reversal against it, "
                         "given the wider market and positioning described?"),
        "criteria": [
            "Low exposure: the wider market and positioning support the trade's direction",
            "Moderate exposure: the context is neutral or mixed",
            "High exposure: the wider market, crowded positioning or overheated altcoins "
            "work against the trade",
        ],
    },
}
# Come ogni risposta diventa "favorevole" su 0-1, e quanto pesa nel voto finale. I pesi
# sono nostri e stanno qui: si cambiano nel codice, non riscrivendo le domande.
ORIENTAMENTO = {"fase": -1, "qualita": +1, "rischio": -1}   # +1: livello alto = buono
PESI = {"fase": 0.4, "qualita": 0.3, "rischio": 0.3}
FIDUCIA_MIN = 0.3   # in attivo, sotto questa fiducia media il voto non blocca: Jev e' incerto

DOMANDA = DOMANDE_INGRESSO


DOMANDA_USCITA = {
    "prosegue": {
        "type": "noul",
        "instructions": (
            "A leveraged position is open on the indicated side. Given the current market "
            "indicators and how the position has evolved, is the favourable move still "
            "continuing, or has it run out and is price turning against the position? "
            "Judge only the market conditions described."
        ),
        "criteria": {
            "true": "The favourable move is continuing: the market still supports the "
                    "position",
            "false": "The move has run out or is reversing: price is turning against the "
                     "position",
        },
    }
}


CHIAVI_EN = {
    "strumento": "instrument", "lato": "side", "strategia": "strategy",
    "indicatori": "indicators", "mercato": "market",
    "posizionamento": "positioning", "posizione": "position",
    "var_24h_pct": "change_24h_pct",
    "variazione_da_ingresso_pct": "change_from_entry_pct",
    "massimo_favorevole_pct": "max_favourable_excursion_pct",
    "massimo_contrario_pct": "max_adverse_excursion_pct",
    "minuti_aperta": "minutes_open",
    "distanza_stop_pct": "distance_to_stop_pct",
    "distanza_tp_pct": "distance_to_take_profit_pct",
    "stop_oltre_ingresso": "stop_beyond_entry",
    "percorso_pct": "path_pct",
    "adx_ingresso": "adx_at_entry", "adx_ora": "adx_now",
    "regime_ingresso": "regime_at_entry", "regime_ora": "regime_now",
    "qualita_corsa": "run_quality", "mom_pct": "momentum_pct",
    "max_raggiunto": "max_reached", "veto_qualita": "quality_veto",
}
VALORI_EN = {"stretto": "tight", "largo": "wide"}


def _in_inglese(x):
    """Copia dello stato con chiavi (e i pochi valori testuali nostri) in inglese."""
    if isinstance(x, dict):
        return {CHIAVI_EN.get(k, k): _in_inglese(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_in_inglese(v) for v in x]
    if isinstance(x, str):
        return VALORI_EN.get(x, x)
    return x


def _config(user_id: int) -> dict | None:
    """Impostazioni Jev dell'utente. None = spento (nessuna chiamata)."""
    if not user_id:
        return None
    from db import q
    from security import decrypt
    r = q("SELECT jev_mode, jev_api_key_enc, jev_model, jev_min_prob, jev_timeout "
          "FROM user_settings WHERE user_id=?", (user_id,), one=True)
    if not r:
        return None
    modo = (r["jev_mode"] or "").strip().lower()
    if modo not in MODI_ACCESI:
        return None
    if not r["jev_api_key_enc"]:
        return None
    try:
        chiave = decrypt(r["jev_api_key_enc"])
    except Exception:
        return None
    if not chiave:
        return None
    try:
        soglia = float(r["jev_min_prob"])
    except (TypeError, ValueError):
        soglia = 0.5
    try:
        timeout = int(r["jev_timeout"] or 5)
    except (TypeError, ValueError):
        timeout = 5
    return {"mode": modo, "api_key": chiave,
            "model": (r["jev_model"] or MODELLO_DEFAULT).strip() or MODELLO_DEFAULT,
            "min_prob": max(0.0, min(soglia, 1.0)),
            "timeout": max(1, min(timeout, TIMEOUT_MAX))}


def adx_macro(user_id: int, exchange: str = None, network: str = None) -> dict:
    """il clima generale del mercato."""
    ck = (exchange or "", network or "")
    hit = _macro_cache.get(ck)
    nowt = time.time()
    if hit and nowt - hit[0] < MACRO_TTL:
        return hit[1]
    fuori = {}
    try:
        from engine.magister import _riferimento_macro
        from engine.exchange import get_klines
        from engine.strategies.base import adx
        _ex, _net, _demo, _simboli = _riferimento_macro(user_id, exchange, network)
        for sym, sym_ex in _simboli:
            etichetta = "btc" if sym.upper().startswith("BTC") else (
                "eth" if sym.upper().startswith("ETH") else sym.lower())
            for tf, nome in (("15", "15m"), ("240", "4h")):
                try:
                    kl = get_klines(sym_ex, tf, 60, "linear", False,
                                    exchange=_ex, demo=_demo, network=_net)
                    if kl and len(kl) >= 29:
                        fuori[f"adx_{etichetta}_{nome}"] = round(float(adx(kl)), 2)
                except Exception:
                    continue
    except Exception as e:
        log.warning("ADX macro per Jev non letto: %s", e)
    _macro_cache[ck] = (nowt, fuori)
    return fuori


def posizionamento(user_id: int, symbol: str, exchange: str = None,
                   network: str = None, demo: bool = False) -> dict:
    """    PERCHE'. Gli indicatori della strategia dicono cosa ha fatto il PREZZO; il funding e
    l'open interest dicono come e' POSIZIONATO il mercato su quella moneta: un funding
    positivo alto e' affollamento di long, e un momentum comprato dentro l'affollamento
    e' il caso classico che ritraccia. E' informazione ortogonale a quella che Jev ha
    gia', ed e' l'unico pezzo del sentiment che cambia da moneta a moneta (il Fear &
    Greed e' unico per tutto il mercato, e infatti va nel blocco macro).

    COSTO ZERO. Lo stesso snapshot lo ha gia' letto il veto sentiment poche righe prima,
    con cache 15 minuti: qui si riusa, non si chiama l'exchange una seconda volta."""
    fuori = {}
    try:
        from engine.sentiment import get_sentiment
        snap = (get_sentiment(user_id, symbol, exchange or "bybit",
                              network or "", bool(demo)) or {}).get("snapshot") or {}
        if snap.get("funding_rate") is not None:
            # in percentuale, come lo si legge nel decision log
            fuori["funding_pct"] = round(float(snap["funding_rate"]) * 100, 4)
        if snap.get("open_interest") is not None:
            fuori["open_interest"] = round(float(snap["open_interest"]), 2)
        if snap.get("fear_greed") is not None:
            fuori["fear_greed"] = int(snap["fear_greed"])
        if snap.get("price_24h_pct") is not None:
            fuori["var_24h_pct"] = round(float(snap["price_24h_pct"]), 2)
    except Exception as e:
        log.warning("posizionamento per Jev non letto (%s): %s", symbol, e)
    return fuori


ASSOLUTI = {"price", "atr", "ema_fast", "ema_slow", "ema50", "ema_trend", "donchian_hi",
            "donchian_lo", "macd", "macd_hist", "risk_dist", "entry_price", "stop_loss",
            "take_profit", "sl", "tp", "vwap", "bb_upper", "bb_lower", "bb_mid"}
CONFIGURAZIONE = {"entry_thr", "exit_thr", "lookback_days"}


def _relativi(sig: dict) -> dict:
    """Le stesse informazioni dei prezzi assoluti, rese confrontabili: percentuali sul
    prezzo corrente. Calcolate dal codice, come raccomandano TypeSafe e i progetti piu'
    curati: cio' che si puo' calcolare non si chiede al modello."""
    out = {}
    try:
        px = float(sig.get("price") or 0)
    except (TypeError, ValueError):
        px = 0.0
    if px <= 0:
        return out
    def num(k):
        try:
            v = sig.get(k)
            return float(v) if v is not None and not isinstance(v, bool) else None
        except (TypeError, ValueError):
            return None
    if num("atr"):
        out["atr_pct_of_price"] = round(num("atr") / px * 100, 4)
    if num("macd_hist") is not None:
        out["macd_hist_pct_of_price"] = round(num("macd_hist") / px * 100, 4)
    for k, nome in (("ema_fast", "fast_ma"), ("ema_slow", "slow_ma"), ("ema50", "ma50"),
                    ("ema_trend", "trend_ma"), ("vwap", "vwap")):
        if num(k):
            out[f"price_vs_{nome}_pct"] = round((px / num(k) - 1) * 100, 4)
    if num("donchian_hi"):
        out["price_vs_channel_high_pct"] = round((px / num("donchian_hi") - 1) * 100, 4)
    if num("donchian_lo"):
        out["price_vs_channel_low_pct"] = round((px / num("donchian_lo") - 1) * 100, 4)
    if num("risk_dist"):
        out["stop_distance_pct"] = round(num("risk_dist") / px * 100, 4)
    return out


def _stato(symbol: str, side: str, strategia: str, signals: dict,
           macro: dict = None, posiz: dict = None, alt: dict = None) -> dict:
    """Lo stato che mandiamo: SOLO numeri di mercato, nessun dato del conto.

    Dai signals della strategia prendiamo le voci scalari (gli indicatori: adx, rsi,
    atr_pct, adx_htf, ...). Le chiavi che sanno di conto restano fuori per costruzione,
    non per fiducia: lista nera esplicita piu' filtro sui tipi.
    """
    vietate = ("saldo", "balance", "equity", "capital", "qty", "size", "leva",
               "leverage", "margin", "pnl", "user", "key", "api")
    indicatori = {}
    for k, v in (signals or {}).items():
        kl = str(k).lower()
        if any(b in kl for b in vietate):
            continue
        if kl in ASSOLUTI or kl in CONFIGURAZIONE or kl.startswith("jev") or kl == "alt_7g":
            continue
        if isinstance(v, bool):
            indicatori[k] = v
        elif isinstance(v, (int, float)):
            indicatori[k] = round(float(v), 6)
        elif isinstance(v, str) and len(v) <= 40:
            indicatori[k] = v
    indicatori.update(_relativi(signals or {}))
    stato = {"strumento": symbol, "lato": "long" if "long" in (side or "") else "short",
             "strategia": strategia, "indicatori": indicatori}
    if macro or (posiz or {}).get("fear_greed") is not None:
        stato["mercato"] = dict(macro or {})
        if (posiz or {}).get("fear_greed") is not None:
            stato["mercato"]["fear_greed"] = posiz["fear_greed"]
    if alt:
        stato.setdefault("mercato", {})
        stato["mercato"]["altcoins_beating_btc_7d_pct"] = round(float(alt["pct"]), 1)
        stato["mercato"]["btc_change_7d_pct"] = round(float(alt["btc_7g"]), 2)
    _p = {k: v for k, v in (posiz or {}).items() if k != "fear_greed"}
    if _p:
        stato["posizionamento"] = _p
    return stato


def _chiama(stato: dict, cfg: dict, domande: dict, forza: bool = False) -> dict | None:
    """Una richiesta a Jev con una o piu' domande."""
    global _fermo_fino
    if not forza and time.time() < _fermo_fino:
        return None
    body = json.dumps({"state": _in_inglese(stato), "model": cfg["model"],
                       "questions": domande}).encode()
    req = urllib.request.Request(
        ENDPOINT, data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cfg['api_key']}"})
    from engine import health
    try:
        with safe_urlopen(req, timeout=cfg["timeout"]) as r:
            data = json.loads(r.read().decode())
        risposte = data.get("answers") or {}
        if not all(k in risposte for k in domande):
            raise ValueError("risposta incompleta: mancano " +
                             ", ".join(k for k in domande if k not in risposte))
        health.record("jev", True)
        return risposte
    except Exception as e:
        # 429/529 (rate limit, sovraccarico): NON si riprova dentro il tick, si rinuncia
        # al giudizio. Un retry con attesa qui bloccherebbe il loop del bot.
        health.record("jev", False, str(e)[:150])
        log.warning("Jev non raggiungibile: %s — pausa di %ds", e, PAUSA_DOPO_ERRORE)
        _fermo_fino = time.time() + PAUSA_DOPO_ERRORE
        return None


def chiedi(user_id: int, stato: dict, cfg: dict,
           domanda: dict = None, forza: bool = False) -> float | None:
    """Una domanda Noul (si'/no): ritorna la probabilita' 0-1 o None. Resta per la
    domanda d'uscita, usata solo in modo 'completo'."""
    domanda = domanda or DOMANDA_USCITA
    risposte = _chiama(stato, cfg, domanda, forza)
    if risposte is None:
        return None
    try:
        prob = (risposte.get(next(iter(domanda))) or {}).get("noul")
        return max(0.0, min(float(prob), 1.0)) if prob is not None else None
    except (TypeError, ValueError):
        return None


def voto(risposte: dict) -> dict | None:
    """    Ogni `score` va da 0 al livello piu' alto: si porta su 0-1 dividendo per il livello
    piu' alto, e si orienta in modo che 1 sia sempre favorevole al trade. Il voto e' la
    media pesata (PESI); la fiducia e' la media delle fiducie, e dice quanto Jev e'
    concentrato sulle sue risposte (non se ha ragione). None se manca qualcosa."""
    parti, fid = {}, []
    for k, dom in DOMANDE_INGRESSO.items():
        r = risposte.get(k) or {}
        try:
            top = len(dom["criteria"]) - 1
            x = max(0.0, min(float(r["score"]) / top, 1.0))
            fid.append(max(0.0, min(float(r.get("confidence", 0.0)), 1.0)))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None
        parti[k] = x if ORIENTAMENTO[k] > 0 else 1.0 - x
    tot = sum(PESI.values())
    return {"voto": sum(PESI[k] * parti[k] for k in parti) / tot,
            "fiducia": sum(fid) / len(fid), **parti}


def chiedi_ingresso(user_id: int, stato: dict, cfg: dict,
                    forza: bool = False) -> dict | None:
    """Le tre domande d'ingresso in UNA richiesta (le domande di una richiesta sono
    valutate in parallelo: costano token, non tempo). Ritorna il risultato di `voto`."""
    risposte = _chiama(stato, cfg, DOMANDE_INGRESSO, forza)
    return voto(risposte) if risposte is not None else None


def _riga(g: dict, soglia: float, coda: str) -> str:
    """Riga corta per il registro (si legge su telefono): voto, le tre parti orientate
    (1 = favorevole), fiducia, esito."""
    return (f"voto {g['voto']:.2f} \u00b7 fase {g['fase']:.2f} qualit\u00e0 {g['qualita']:.2f} "
            f"rischio {g['rischio']:.2f} \u00b7 fiducia {g['fiducia']:.2f} \u00b7 "
            f"soglia {soglia:.2f} \u00b7 {coda}")


def giudizio(user_id: int, symbol: str, side: str, strategia: str,
             signals: dict, exchange: str = None, network: str = None,
             demo: bool = False) -> tuple[float | None, str, bool]:
    """(voto, riga per il decision log, bloccato).

    bloccato e' True SOLO in modo 'attivo' o 'completo', SOLO con un voto letto davvero
    sotto soglia, e SOLO se Jev e' abbastanza sicuro (fiducia media >= FIDUCIA_MIN):
    giudizio mancante o incerto = si prosegue."""
    if (strategia or "").lower() in STRATEGIE_ESCLUSE:
        return None, "", False
    cfg = _config(user_id)
    if not cfg:
        return None, "", False
    ck = (user_id, symbol, side, strategia)
    hit = _cache.get(ck)
    nowt = time.time()
    if hit and nowt - hit[0] < CACHE_TTL:
        g = hit[1]
    else:
        try:
            from engine import ampiezza_alt
            _alt = ampiezza_alt.valore(user_id, exchange, network)
        except Exception:
            _alt = None
        g = chiedi_ingresso(user_id, _stato(
            symbol, side, strategia, signals,
            adx_macro(user_id, exchange, network),
            posizionamento(user_id, symbol, exchange, network, demo), _alt), cfg)
        if g is not None:
            if len(_cache) > CACHE_MAX:
                _cache.clear()
            _cache[ck] = (nowt, g)
    if g is None:
        return None, "nessuna risposta dal modello \u2014 giudizio NON applicato, apertura consentita", False
    if isinstance(signals, dict):
        signals.update({"jev_fase": round(g["fase"], 3), "jev_qualita": round(g["qualita"], 3),
                        "jev_rischio": round(g["rischio"], 3), "jev_fiducia": round(g["fiducia"], 3)})
    soglia = cfg["min_prob"]
    v = g["voto"]
    if cfg["mode"] not in MODI_VETO:
        return v, _riga(g, soglia, "passivo, non blocca"), False
    if v < soglia and g["fiducia"] < FIDUCIA_MIN:
        return v, _riga(g, soglia, "sotto soglia ma incerto, apertura ammessa"), False
    if v < soglia:
        return v, _riga(g, soglia, "apertura bloccata"), True
    return v, _riga(g, soglia, "apertura ammessa"), False


PERCORSO_PUNTI = 10     # punti del percorso mandati a Jev, spalmati su tutta la vita


def _dettaglio_uscita(pos: dict, price: float, signals: dict,
                      diario: list) -> dict:
    out = {}
    try:
        px = float(price or 0)
    except (TypeError, ValueError):
        px = 0.0
    lato = "long" if pos.get("side") == "long" else "short"
    # distanza da stop e take profit: POSITIVA = spazio che resta prima di toccarli
    if px:
        for k, nome in (("stop_loss", "distanza_stop_pct"),
                        ("take_profit", "distanza_tp_pct")):
            try:
                lv = float(pos.get(k) or 0)
            except (TypeError, ValueError):
                lv = 0.0
            if not lv:
                continue
            # un'unica espressione, nessun ramo che lasci `d` indefinita (test_v447)
            _dist = (((px - lv) if lato == "long" else (lv - px)) if k == "stop_loss"
                     else ((lv - px) if lato == "long" else (px - lv)))
            out[nome] = round(_dist / px * 100.0, 3)
        try:
            entry = float(pos.get("entry_price") or 0)
            sl = float(pos.get("stop_loss") or 0)
            if entry and sl:
                # lo stop ha gia' superato l'ingresso: il trade non puo' piu' chiudere
                # in perdita (al netto di gap e fee)
                out["stop_oltre_ingresso"] = (sl > entry) if lato == "long" else (sl < entry)
        except (TypeError, ValueError):
            pass
    if pos.get("trail_tight") is not None:
        out["trailing"] = "stretto" if int(pos.get("trail_tight") or 0) else "largo"
    punti = [x for x in (diario or []) if isinstance(x, dict) and x.get("esc") is not None]
    if punti:
        # PERCORSO: punti spalmati su TUTTA la vita del trade, primo e ultimo compresi.
        # Gli ultimi N punti del diario coprirebbero pochi minuti (il bot campiona a
        # ogni tick): la forma di un'ora di trade non si vede in un quarto d'ora.
        n = len(punti)
        if n <= PERCORSO_PUNTI:
            scelti = punti
        else:
            passo = (n - 1) / (PERCORSO_PUNTI - 1)
            scelti = [punti[round(i * passo)] for i in range(PERCORSO_PUNTI)]
        out["percorso_pct"] = [round(float(x["esc"]), 3) for x in scelti]
        primo, ultimo = punti[0], punti[-1]
        if primo.get("adx") is not None:
            out["adx_ingresso"] = primo["adx"]
        _adx_ora = (signals or {}).get("adx")
        if _adx_ora is None:
            _adx_ora = ultimo.get("adx")
        if _adx_ora is not None:
            try:
                out["adx_ora"] = round(float(_adx_ora), 1)
            except (TypeError, ValueError):
                pass
        if primo.get("reg"):
            out["regime_ingresso"] = primo["reg"]
        if ultimo.get("reg"):
            out["regime_ora"] = ultimo["reg"]
    return out


def giudizio_uscita(user_id: int, pos: dict, price: float, strategia: str,
                    signals: dict, exchange: str = None, network: str = None,
                    demo: bool = False,
                    diario: list = None) -> tuple[float | None, str, bool]:
    """    `chiudi` e' True SOLO in modo 'completo' e SOLO con una probabilita' letta davvero
    sotto soglia. Giudizio mancante = la posizione resta com'e': un servizio esterno
    muto non chiude niente."""
    if (strategia or "").lower() in STRATEGIE_ESCLUSE:
        return None, "", False
    cfg = _config(user_id)
    if not cfg or cfg.get("mode") != MODO_USCITA:
        return None, "", False
    symbol = pos.get("symbol") or ""
    lato = "long" if pos.get("side") == "long" else "short"
    try:
        entry = float(pos.get("entry_price") or 0)
    except (TypeError, ValueError):
        entry = 0.0
    posizione = {"lato": lato}
    if entry and price:
        verso = 1.0 if lato == "long" else -1.0
        posizione["variazione_da_ingresso_pct"] = round(
            (float(price) - entry) / entry * 100.0 * verso, 3)
    for k, nome in (("mfe_pct", "massimo_favorevole_pct"),
                    ("mae_pct", "massimo_contrario_pct")):
        if pos.get(k) is not None:
            try:
                posizione[nome] = round(float(pos[k]), 3)
            except (TypeError, ValueError):
                pass
    if pos.get("opened_at"):
        try:
            posizione["minuti_aperta"] = int((time.time() - int(pos["opened_at"])) / 60)
        except (TypeError, ValueError):
            pass
    stato = _stato(symbol, "open_" + lato, strategia, signals,
                   adx_macro(user_id, exchange, network),
                   posizionamento(user_id, symbol, exchange, network, demo))
    posizione.update(_dettaglio_uscita(pos, price, signals, diario))
    stato["posizione"] = posizione
    prob = chiedi(user_id, stato, cfg, DOMANDA_USCITA)
    if prob is None:
        return None, ("uscita \u00b7 nessuna risposta dal modello \u2014 giudizio NON "
                      "applicato, posizione invariata"), False
    soglia = cfg["min_prob"]
    sotto = prob < soglia
    if cfg["mode"] != MODO_USCITA:
        _chi = "passivo" if cfg["mode"] == "passivo" else "uscita non attiva"
        return prob, (f"uscita \u00b7 movimento {prob:.2f} \u00b7 soglia {soglia:.2f} "
                      f"\u00b7 {_chi}, non chiude"), False
    if sotto:
        return prob, (f"uscita \u00b7 movimento {prob:.2f} sotto soglia {soglia:.2f} "
                      f"\u00b7 chiusura anticipata"), True
    return prob, (f"uscita \u00b7 movimento {prob:.2f} sopra soglia {soglia:.2f} "
                  f"\u00b7 resta aperta"), False
