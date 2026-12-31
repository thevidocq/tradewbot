"""Magister — direttore d'orchestra dei bot.

Classifica il regime di mercato (quantitativamente dagli indicatori, con conferma
finale LLM) e mette in pausa / riprende i bot dell'utente in base alla loro idoneità
al regime corrente."""
import os
import time

from db import q, now, q_rowcount
from config import Config
from engine.strategies.base import adx, atr, bollinger, ema, vwap
from engine.exchange import get_klines

import logging
log = logging.getLogger("magister")

# proxy del clima generale: il regime macro si legge su questi, non per-symbol
MACRO_SYMBOLS = ["BTCUSDT", "ETHUSDT"]
# L'intervallo di valutazione del Magister è ora PER-UTENTE (user_settings.magister_interval).
                                                # (vedi config.py); default 180s. È la leva
                                                # principale sul costo delle API LLM.
CONFIRM_MINUTES = int(os.getenv("MAGISTER_CONFIRM_MINUTES", "60") or 60)


CONFIRM_MIN_FLOOR = 5
CONFIRM_MIN_CEIL = 360       # e oltre sei ore i bot resterebbero fermi su un regime morto


def _confirm_cycles(interval_s: int, confirm_min: int = None) -> int:
    """Quanti cicli valgono la finestra di conferma con l'intervallo di QUESTO utente.

    Minimo 2 cicli: sotto non e' piu' isteresi. Massimo 200: con un intervallo di 30
    secondi un'ora sarebbe 120 cicli, ed e' giusto cosi', ma il tetto evita che una
    configurazione strana faccia crescere il contatore senza limite."""
    iv = max(30, min(int(interval_s or 180), 3600))
    cm = CONFIRM_MINUTES if confirm_min is None else int(confirm_min)
    cm = max(CONFIRM_MIN_FLOOR, min(cm, CONFIRM_MIN_CEIL))
    return max(2, min(200, (cm * 60) // iv))
COOLDOWN = 300               # min secondi tra due azioni sullo stesso bot

# idoneità strategia → regime. 'active' = può operare, 'pause' = da mettere in pausa
SUITABILITY = {
    "trend":   {"trend": "active", "range": "pause",  "high_vol": "active", "low_vol": "pause"},
    "scalper": {"trend": "active", "range": "pause",  "high_vol": "pause",  "low_vol": "pause"},
    "meanrev": {"trend": "pause",  "range": "active", "high_vol": "pause",  "low_vol": "active"},
    "grid":    {"trend": "pause",  "range": "active", "high_vol": "pause",  "low_vol": "active"},
    "dca":     {"trend": "active", "range": "active", "high_vol": "active", "low_vol": "active"},
    "rotation": {"trend": "active", "range": "pause",  "high_vol": "pause", "low_vol": "pause"},
    # swing: mestiere di trend sul 4h — nel laterale i trigger mentono (pause), nella
    #   volatilità alta gli stop strutturali larghi sono fatti apposta (active).
    "swing":   {"trend": "active", "range": "pause",  "high_vol": "active", "low_vol": "pause"},
}

REGIME_LABELS = {
    "trend": "trend direzionale",
    "range": "lateralizzazione",
    "high_vol": "alta volatilità",
    "low_vol": "bassa volatilità piatta",
}

# stato in-memory per l'isteresi: user_id -> {"regime":..., "count":..., "last_action":{bot_id:ts}}
_state: dict[int, dict] = {}


def _quant_regime(klines: list) -> tuple[str, dict]:
    """Classificazione quantitativa del regime da una serie di candele.
    Ritorna (regime, snapshot_indicatori)."""
    closes = [k[4] for k in klines]
    px = closes[-1]
    ax = adx(klines)
    a = atr(klines)
    lo, mid, up = bollinger(closes, 20)
    bb_width = (up - lo) / mid * 100 if mid else 0.0     # ampiezza bande in %
    atr_pct = a / px * 100 if px else 0.0                 # volatilità relativa
    snap = {"adx": round(ax, 1), "bb_width_pct": round(bb_width, 2),
            "atr_pct": round(atr_pct, 2), "price": round(px, 4)}

    # soglie: trend forte se ADX alto; alta vol se ATR% sopra soglia; range se ADX basso
    if atr_pct >= 1.5:
        regime = "high_vol"
    elif ax >= 25:
        regime = "trend"
    elif ax < 18 and bb_width < 2.5:
        regime = "low_vol"
    else:
        regime = "range"
    return regime, snap


def exchange_dei_bot(user_id: int) -> list:
    """    Ordinati per bot attivi, poi bot totali: il primo e' dove l'utente opera di piu'.
    La rete si risolve come `_key_network` del manager (NULL -> flag testnet), cioe' come
    la vedono i bot quando tradano. Regola UNICA per il regime del Magister e per la card
    ADX della dashboard."""
    if not user_id:
        return []
    try:
        righe = q("SELECT k.exchange AS ex, COALESCE(k.network, CASE WHEN k.testnet THEN "
                  "'testnet' ELSE 'mainnet' END) AS net, "
                  "SUM(CASE WHEN b.status='running' THEN 1 ELSE 0 END) AS attivi, "
                  "COUNT(*) AS totali FROM bots b JOIN api_keys k ON k.id=b.api_key_id "
                  "WHERE b.user_id=? AND k.user_id=? AND k.exchange IS NOT NULL "
                  "GROUP BY k.exchange, net ORDER BY attivi DESC, totali DESC, k.exchange",
                  (user_id, user_id))
    except Exception:
        return []
    return [{"ref": f"{r['ex']}|{r['net']}", "exchange": r["ex"], "network": r["net"],
             "attivi": r["attivi"], "totali": r["totali"]} for r in righe]


def _exchange_utente(user_id: int) -> tuple[str, str, bool]:
    """Exchange, rete e flag demo su cui si legge il regime macro."""
    if not user_id:
        return ("bybit", "", False)
    _bot = exchange_dei_bot(user_id)
    if _bot:
        _net = _bot[0]["network"] or ""
        return (_bot[0]["exchange"], _net, _net.startswith("demo"))
    try:
        r = q("SELECT exchange, network FROM api_keys WHERE user_id=? "
              "ORDER BY id LIMIT 1", (user_id,), one=True)
    except Exception:
        r = None
    if not r or not r["exchange"]:
        return ("bybit", "", False)
    _net = r["network"] or ""
    return (r["exchange"], _net, _net.startswith("demo"))


def _snap_repr(regime: str, snaps: dict) -> dict:
    """    `_macro_regime` vota fra BTC ed ETH e restituisce uno snapshot per ciascuno. Nel
    registro ne va uno solo: si prende quello del symbol che ha VOTATO il regime
    vincente, non il primo che capita — altrimenti si archivierebbero indicatori che
    dicono un'altra cosa rispetto alla riga a cui sono accanto, e la taratura futura
    partirebbe da numeri scollegati dalla decisione."""
    for s in (snaps or {}).values():
        if s.get("regime") == regime:
            return s
    return next(iter((snaps or {}).values()), {})


def _riferimento_macro(user_id: int = None, exchange: str = None, network: str = None):
    """Dove si legge il clima macro: (exchange, rete, demo, [(simbolo, simbolo_exchange)])."""
    if exchange:
        _ex, _net = exchange, (network or "")
        _demo = _net.startswith("demo")
    else:
        _ex, _net, _demo = _exchange_utente(user_id)
    if _demo:
        _demo = False
        _net = _net.replace("demo", "mainnet") if _net else ""
    _sym_map = {"BTCUSDT": "BTCUSD", "ETHUSDT": "ETHUSD"}
    return _ex, _net, _demo, [
        (sym, _sym_map.get(sym, sym) if _ex == "okx" and "eea" in (_net or "") else sym)
        for sym in MACRO_SYMBOLS]


PRUDENZA = ("range", "high_vol", "low_vol", "trend")


def combina_regimi(votes: dict) -> str:
    """Fase con piu' voti; in pareggio la piu' prudente secondo PRUDENZA. Una fase
    sconosciuta conta come la meno prudente di tutte (non vince mai un pareggio)."""
    rango = lambda r: PRUDENZA.index(r) if r in PRUDENZA else len(PRUDENZA)
    return max(votes, key=lambda r: (votes[r], -rango(r)))


def _macro_regime(use_testnet: bool, user_id: int = None) -> tuple[str, dict]:
    """Regime macro letto su BTC/ETH (proxy del clima generale). Vota a maggioranza."""
    _ex, _net, _demo, _simboli = _riferimento_macro(user_id)
    votes, snaps = {}, {}
    _errori = []
    for sym, _s in _simboli:
        try:
            kl = get_klines(_s, "15", 200, "linear", use_testnet, exchange=_ex,
                            demo=_demo, network=_net)
            if len(kl) < 60:
                _errori.append(f"{_s}: solo {len(kl)} candele")
                continue
            r, s = _quant_regime(kl)
            votes[r] = votes.get(r, 0) + 1
            snaps[sym] = {**s, "regime": r}
        except Exception as e:
            _errori.append(f"{_s}: {str(e)[:60]}")
            log.warning("magister: macro %s non disponibile su %s: %s",
                        _s, _ex, str(e)[:120])
    if not votes:
        log.warning("magister: REGIME NON CLASSIFICABILE su %s (%s) — nessun bot verra' "
                    "messo in pausa ne' ripreso finche' i dati macro non tornano",
                    _ex, "; ".join(_errori) or "nessun dato")
        return "unknown", {}
    return combina_regimi(votes), snaps


def _log(user_id, regime, action, bot, detail, llm_used, notify=False, preset=None,
         snap=None):
    _s = snap or {}
    q("INSERT INTO magister_log (user_id, ts, regime, action, bot_id, bot_name, detail, "
      "llm_used, preset, adx, atr_pct, bb_width_pct) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
      (user_id, now(), regime, action, bot["id"] if bot else None,
       bot["name"] if bot else None, detail, 1 if llm_used else 0, preset,
       _s.get("adx"), _s.get("atr_pct"), _s.get("bb_width_pct")), commit=True)
    # le azioni che cambiano lo stato dei bot (e i consigli) vanno anche su Telegram
    if notify:
        from engine.notify import notify_async
        prefix = {"pause": "⏸️ MAGISTER · pause", "resume": "▶️ MAGISTER · resume",
                  "advice": "💡 MAGISTER · advice",
                  "recalibrate": "⚙️ MAGISTER · ricalibra"}.get(action, "🎩 MAGISTER")
        notify_async(user_id, f"<b>{prefix}</b>\n{detail}", "magister")


def _notify_group(user_id, kind, autonomous, rlabel, bots, note):
    """Una SOLA notifica Telegram per i bot toccati nello stesso ciclo, invece di
    un messaggio per bot."""
    from engine.notify import notify_async, tr
    n = len(bots)
    elenco = "\n".join(f"• {b['name']} ({b['strategy']})" for b in bots)
    quanti = "this bot" if n == 1 else f"these {n} bots"
    rlabel = tr(rlabel)
    if kind == "pause":
        if autonomous:
            prefix = "⏸️ MAGISTER · pause"
            head = (f"Paused openings on {quanti} — {rlabel} regime. "
                    f"Open positions stay managed (stop/TP still active).")
        else:
            prefix = "💡 MAGISTER · advice"
            head = f"Would pause openings on {quanti} — {rlabel} regime:"
    else:  # resume
        if autonomous:
            prefix = "▶️ MAGISTER · resume"
            head = f"Resumed {quanti} — {rlabel} regime favorable again."
        else:
            prefix = "💡 MAGISTER · advice"
            head = f"Would resume {quanti} — {rlabel} regime favorable again:"
    body = f"<b>{prefix}</b>\n{head}\n{elenco}"
    if note:
        body += f"\n\n{note}"
    notify_async(user_id, body, "magister")


REGIME_TO_AXIS = {
    "high_vol": "conservativo",   # rumore, poco segnale pulito -> stringi i filtri
    "low_vol":  "conservativo",   # piatto, movimenti deboli -> non forzare
    "range":    "standard",       # né carne né pesce -> resta neutro
    "trend":    "aggressivo",     # segnale direzionale forte -> puoi osare (se idoneo)
}
# strategie a cui è concesso salire ad "aggressivo" in trend; le altre si fermano a standard
TREND_AGGRESSIVE_OK = {"trend", "scalper"}


def _target_axis(regime: str, strategy: str) -> str | None:
    axis = REGIME_TO_AXIS.get(regime)
    if axis == "aggressivo" and strategy not in TREND_AGGRESSIVE_OK:
        return "standard"
    return axis


def _recalibrate_bot(user_id, regime, b, target_axis, note, llm_used, autonomous, st_advice=None):
    """Porta UN bot al preset del livello `target_axis`, se ha senso. Ritorna il bot se
    ha (o avrebbe, in modalità advisor) cambiato preset, altrimenti None."""
    from engine import presets as P
    import json as _json

    strat = b["strategy"]
    if target_axis is None or not P.presets_for(strat):
        return None
    try:
        cur = _json.loads(b["params_json"] or "{}")
    except Exception:
        cur = {}
    # default della strategia: servono ad axis_of_params per distinguere lo standard a
    # override vuoto (DCA sui default) da una config custom, così il Magister non scambia
    # mai dei parametri personalizzati per "standard" e non li stravolge.
    from engine.strategies import REGISTRY as _REG
    _defs = getattr(_REG.get(strat), "default_params", {}) if _REG.get(strat) else {}

    # preset di intenzione (Squeeze/Spike): off-limits
    if P.is_intention_preset(strat, cur):
        return None

    already = b["magister_preset"]                      # asse messo dal Magister (o None)
    user_axis = P.axis_of_params(strat, cur, _defs)     # asse "naturale" del bot ora

    # dov'è ORA il bot sull'asse: se l'ha calibrato il Magister vale 'already',
    # altrimenti l'asse riconosciuto dai params dell'utente
    current_axis = already or user_axis
    if current_axis == target_axis:
        return None                                    # già dove deve stare

    # se il bot non è su NESSUN preset noto e non l'ha toccato il Magister, è una config
    # custom dell'utente: non la sovrascriviamo (rispetto della scelta manuale)
    if already is None and user_axis is None:
        return None

    target = P.preset_by_axis(strat, target_axis)
    if not target:
        return None

    # ha una posizione aperta? allora NON si ricalibra ora (il cambio si applica da flat)
    has_pos = q("SELECT 1 FROM positions WHERE bot_id=? AND qty!=0 LIMIT 1",
                (b["id"],), one=True)
    if has_pos:
        return None

    rlabel = REGIME_LABELS.get(regime, regime)
    from_lbl = current_axis or "custom"
    detail = (f"{b['name']} ({strat}): preset {from_lbl} → {target_axis} — regime {rlabel}. "
              f"Ricalibrazione dell'aggressività; le nuove impostazioni valgono dalla "
              f"prossima apertura. {note}")

    if not autonomous:
        # modalità advisor: nessuna scrittura, solo consiglio. DEDUP come il resto del
        # loop: accodo/loggo solo se è un consiglio NUOVO per questo bot (altrimenti a
        # ogni ciclo, ogni ~3 min, ripeterei lo stesso suggerimento a log e Telegram).
        akey = f"recal:{target_axis}"
        changed = st_advice.get(b["id"]) != akey if st_advice is not None else True
        if st_advice is not None:
            st_advice[b["id"]] = akey
        if changed:
            _log(user_id, regime, "advice", b,
                 f"CONSIGLIO: porterei {b['name']} ({strat}) da {from_lbl} a {target_axis} — regime {rlabel}. {note}",
                 llm_used, preset=target_axis)
            return b
        return None

    # --- autonomo: applica ---
    # se il Magister aveva già ricalibrato questo bot (already) ma i params ATTUALI non
    # coincidono più con quel preset, vuol dire che nel frattempo l'UTENTE li ha modificati
    # a mano. In quel caso il Magister molla la presa: azzera il proprio stato SENZA
    # toccare i params dell'utente. Non è più roba sua.
    if already is not None and P.axis_of_params(strat, cur, _defs) != already:
        q("UPDATE bots SET magister_preset=NULL, magister_orig_params=NULL WHERE id=?",
          (b["id"],), commit=True)
        _log(user_id, regime, "recalibrate", b,
             f"{b['name']} ({strat}): configurazione modificata manualmente dall'utente, "
             f"il Magister rilascia la gestione del preset (params invariati).",
             llm_used, preset=None)
        return None

    # backup dei params originali dell'utente SOLO alla prima ricalibrazione
    orig = b["magister_orig_params"]
    if orig is None:
        orig = b["params_json"] or "{}"

    # se stiamo tornando all'asse ORIGINALE dell'utente, ripristina i suoi params esatti
    # e azzera lo stato Magister (il bot torna "suo")
    orig_axis = P.axis_of_params(strat, _json.loads(orig or "{}"), _defs)
    if target_axis == orig_axis:
        new_params = orig
        q("UPDATE bots SET params_json=?, magister_preset=NULL, magister_orig_params=NULL WHERE id=?",
          (new_params, b["id"]), commit=True)
        detail = (f"{b['name']} ({strat}): preset ripristinato a {target_axis} (originale "
                  f"dell'utente) — regime {rlabel}. {note}")
    else:
        merged = {**_json.loads(orig or "{}"), **target["params"]}
        new_params = _json.dumps(merged)
        q("UPDATE bots SET params_json=?, magister_preset=?, magister_orig_params=? WHERE id=?",
          (new_params, target_axis, orig, b["id"]), commit=True)

    _log(user_id, regime, "recalibrate", b, detail, llm_used, preset=target_axis)
    if st_advice is not None:
        st_advice.pop(b["id"], None)   # azione compiuta: pulisci la memoria dei consigli
    return b


def _notify_recal(user_id, autonomous, regime, bots, note):
    """Una sola notifica Telegram per le ricalibrazioni dello stesso ciclo."""
    from engine.notify import notify_async, tr
    from engine import presets as P
    rlabel = tr(REGIME_LABELS.get(regime, regime))
    n = len(bots)
    quanti = "1 bot" if n == 1 else f"{n} bots"
    righe = []
    for b in bots:
        tgt = _target_axis(regime, b["strategy"])
        righe.append(f"• {b['name']} ({b['strategy']}) → {tgt}")
    elenco = "\n".join(righe)
    if autonomous:
        prefix = "⚙️ MAGISTER · ricalibra"
        head = (f"Recalibrated aggressiveness on {quanti} — {rlabel} regime. "
                f"New settings apply from the next entry (open trades unchanged).")
    else:
        prefix = "💡 MAGISTER · advice"
        head = f"Would recalibrate {quanti} — {rlabel} regime:"
    body = f"<b>{prefix}</b>\n{head}\n{elenco}"
    if note:
        body += f"\n\n{note}"
    notify_async(user_id, body, "magister")


def run_for_user(user_id: int):
    """Un ciclo di Magister per un utente."""
    st = _state.setdefault(user_id, {"regime": None, "count": 0, "last_action": {},
                                     "last_advice": {}})
    if "applied_regime" not in st:
        try:
            _r = q("SELECT regime FROM magister_log WHERE user_id=? "
                   "AND action IN ('pause','resume','advice') ORDER BY id DESC LIMIT 1",
                   (user_id,), one=True)
            st["applied_regime"] = _r["regime"] if _r else None
            if st["applied_regime"]:
                log.info("magister: regime applicato recuperato dal registro dopo "
                         "riavvio (%s)", st["applied_regime"])
        except Exception:
            st["applied_regime"] = None      # il registro aiuta, non e' un requisito

    # rete: quale ambiente? uso testnet se la prima chiave live dell'utente è testnet,
    # altrimenti mainnet; per il regime macro va benissimo mainnet (dati pubblici)
    use_testnet = Config.BYBIT_TESTNET

    regime, snaps = _macro_regime(use_testnet, user_id)
    _snapr = _snap_repr(regime, snaps)
    if regime == "unknown":
        if now() - st.get("muto_scritto", 0) >= 1800:
            st["muto_scritto"] = now()
            _log(user_id, regime, "hold", None,
                 "regime non classificabile: dati di mercato non disponibili. I bot restano "
                 "nell'ultima disposizione.", False, snap=_snapr)
        return False

    _ivl, _cmin = 180, None
    try:
        _rs = q("SELECT magister_interval, magister_confirm_min FROM user_settings "
                "WHERE user_id=?", (user_id,), one=True)
        if _rs:
            _ivl = _rs["magister_interval"] or 180
            _cmin = _rs["magister_confirm_min"]
    except Exception:
        pass          # default 180s: e' il valore di fabbrica, non un'invenzione
    _cicli = _confirm_cycles(_ivl, _cmin)

    if st["regime"] is None:
        try:
            _iste = 0
            for _riga in q("SELECT regime FROM magister_log WHERE user_id=? "
                           "ORDER BY id DESC LIMIT ?", (user_id, _cicli)):
                if _riga["regime"] != regime:
                    break
                _iste += 1
            if _iste:
                st["regime"], st["count"] = regime, _iste
                log.info("magister: contatore isteresi recuperato dal registro "
                         "(%s x%s) dopo riavvio", regime, _iste)
        except Exception:
            pass          # il registro e' un aiuto, non un requisito: si riparte da zero
    if regime == st["regime"]:
        st["count"] += 1
    else:
        st["regime"] = regime
        st["count"] = 1
    _da_confermare = regime != st.get("applied_regime")
    if _da_confermare and st["count"] < _cicli:
        _log(user_id, regime, "hold", None,
             f"cambio di regime in conferma: da "
             f"{REGIME_LABELS.get(st.get('applied_regime'), st.get('applied_regime') or '?')} "
             f"a {REGIME_LABELS.get(regime, regime)} — {st['count']}/{_cicli} cicli "
             f"({_ivl}s l'uno). I bot restano come sono finche' non si conferma.",
             False, snap=_snapr)
        return

    # news feed (solo Anthropic, se attivo): rinfresca su ritmo suo (cache), non a ogni ciclo.
    # Sul refresh REALE manda una notifica Telegram così l'utente è informato del clima.
    # IMPORTANTE: le news sono SOLO informative (flash news + Telegram). NON entrano nel
    # ragionamento che porta ai consigli/pause: le decisioni del Magister restano puramente
    # quantitative (regime tecnico), per non intrecciare in modo opaco news e decisioni.
    try:
        from engine import news_feed
        _news, fresh = news_feed.refresh_if_due(user_id)
        if _news and fresh:
            from engine.notify import notify_async, _md_to_html
            try:
                from engine import tecnico
                _tq = tecnico.testo(tecnico.quadro(user_id))
            except Exception:
                _tq = ""
            notify_async(user_id, f"<b>📰 MAGISTER · macro news</b>\n{_md_to_html(_news)}"
                         + (f"\n\n<b>Livelli tecnici</b>\n{_tq}" if _tq else ""), "magister")
    except Exception:
        pass   # fail-safe: le news non devono mai bloccare il Magister

    _da_decidere = regime != st.get("applied_regime")
    llm_used = False
    if _da_decidere:
        note = (f"regime '{REGIME_LABELS.get(regime, regime)}' confermato dalla finestra di "
                f"{_cicli} letture coerenti (classificazione quantitativa ADX/ATR/Bollinger)")
    else:
        note = (f"riallineamento: regime '{REGIME_LABELS.get(regime, regime)}' gia' in vigore, "
                f"il bot era fuori dal ciclo quando e' stato applicato (fermo, modificato o nuovo)")
    st["applied_regime"] = regime

    mode_row = q("SELECT magister_mode, magister_recalibrate FROM user_settings WHERE user_id=?",
                 (user_id,), one=True)
    autonomous = (mode_row and mode_row["magister_mode"] == "autonomous")
    recalibrate_on = bool(mode_row and mode_row["magister_recalibrate"])

    # bot dell'utente ATTIVI (running). Magister tocca solo questi + quelli che ha
    # già messo in pausa lui (per poterli riprendere).
    bots = q("SELECT * FROM bots WHERE user_id=? AND (status='running' OR magister_paused=1)",
             (user_id,))
    nowt = time.time()
    rlabel = REGIME_LABELS.get(regime, regime)
    # accumulo i bot toccati in QUESTO ciclo: una sola notifica Telegram per gruppo
    # invece di un messaggio per bot (che ripeteva lo stesso ragionamento N volte).
    pending_pause, pending_resume = [], []
    pending_recal = []
    for b in bots:
        suit = SUITABILITY.get(b["strategy"], {}).get(regime, "active")
        last = st["last_action"].get(b["id"], 0)
        if nowt - last < COOLDOWN:
            continue

        # CASO 1: bot attivo ma non idoneo al regime -> mettere in pausa
        if suit == "pause" and b["status"] == "running" and not b["magister_paused"]:
            src = "regola quantitativa" if not llm_used else "regime"
            detail = (f"{b['name']} ({b['strategy']}): aperture sospese — {src}: {rlabel}. "
                      f"Questa strategia non rende in questo contesto; le posizioni già "
                      f"aperte restano gestite (stop/TP attivi). {note}")
            if autonomous:
                q("UPDATE bots SET magister_paused=1, magister_note=? WHERE id=? AND status='running' AND magister_paused=0",
                  (f"aperture sospese da Magister — {rlabel}", b["id"]), commit=True)
                if q_rowcount() > 0:
                    _log(user_id, regime, "pause", b, detail, llm_used, notify=False, snap=_snapr)
                    st["last_action"][b["id"]] = nowt
                    st["last_advice"].pop(b["id"], None)
                    pending_pause.append(b)
            else:
                # modalità consiglio: accodo solo se è un consiglio NUOVO per questo bot
                # (evita di ripetere lo stesso suggerimento ad ogni ciclo)
                akey = f"pause:{rlabel}"
                changed = st["last_advice"].get(b["id"]) != akey
                st["last_advice"][b["id"]] = akey
                if not changed and not _da_decidere:
                    continue
                _log(user_id, regime, "advice", b,
                     f"CONSIGLIO: sospenderei le aperture di {b['name']} ({b['strategy']}) — regime {rlabel}. {note}",
                     llm_used, notify=False, snap=_snapr)
                if changed:
                    pending_pause.append(b)

        # CASO 2: bot messo in pausa DA MAGISTER e ora di nuovo idoneo -> riprendere
        elif suit == "active" and b["magister_paused"]:
            detail = (f"{b['name']} ({b['strategy']}) riattivato — regime: {rlabel} "
                      f"di nuovo favorevole. {note}")
            if autonomous:
                # toglie la sospensione SOLO se l'aveva messa lui (magister_paused=1).
                # Non vincolo a status='running': lo stato del bot è ortogonale alla
                # sospensione, e dopo un riavvio un bot poteva non essere 'running' al
                # momento giusto, lasciando il flag bloccato a 1 nonostante il log "resume".
                q("UPDATE bots SET magister_paused=0, magister_note=NULL "
                  "WHERE id=? AND magister_paused=1", (b["id"],), commit=True)
                if q_rowcount() > 0:
                    # ha davvero ripreso: logga e accoda alla notifica di gruppo
                    _log(user_id, regime, "resume", b, detail, llm_used, notify=False, snap=_snapr)
                    st["last_action"][b["id"]] = nowt
                    st["last_advice"].pop(b["id"], None)
                    pending_resume.append(b)
            else:
                akey = f"resume:{rlabel}"
                changed = st["last_advice"].get(b["id"]) != akey
                st["last_advice"][b["id"]] = akey
                if not changed and not _da_decidere:
                    continue
                _log(user_id, regime, "advice", b,
                     f"CONSIGLIO: riattiverei {b['name']} ({b['strategy']}) — regime {rlabel} favorevole. {note}",
                     llm_used, notify=False, snap=_snapr)
                if changed:
                    pending_resume.append(b)

        # CASO 3: bot ATTIVO e idoneo al regime -> ricalibra l'AGGRESSIVITÀ (copilota).
        # Solo se il toggle è acceso. Non interferisce con pause/resume: agisce sui bot
        # che restano operativi, cambiando SOLO il livello di rischio del preset.
        if (_da_decidere and recalibrate_on and suit == "active" and b["status"] == "running"
                and not b["magister_paused"]):
            tgt = _target_axis(regime, b["strategy"])
            touched = _recalibrate_bot(user_id, regime, b, tgt, note, llm_used, autonomous,
                                       st_advice=st["last_advice"])
            if touched is not None:
                if autonomous:
                    st["last_action"][b["id"]] = nowt
                pending_recal.append(b)

    # notifiche aggregate: un solo messaggio Telegram per gruppo (pausa / ripresa)
    if pending_pause:
        _notify_group(user_id, "pause", autonomous, rlabel, pending_pause, note)
    if pending_resume:
        _notify_group(user_id, "resume", autonomous, rlabel, pending_resume, note)
    if pending_recal:
        _notify_recal(user_id, autonomous, regime, pending_recal, note)
    if not _da_decidere and not (pending_pause or pending_resume):
        _log(user_id, regime, "hold", None,
             f"regime invariato ({rlabel}): nessuna azione", False, snap=_snapr)


def stato_applicato(user_id: int) -> dict:
    """Il regime che COMANDA i bot adesso, e quanto manca al prossimo cambio."""
    st = _state.get(user_id) or {}
    applicato = st.get("applied_regime")
    fonte = "motore"
    if not applicato:
        fonte = "registro"
        try:
            r = q("SELECT regime FROM magister_log WHERE user_id=? "
                  "AND action IN ('pause','resume') ORDER BY id DESC LIMIT 1",
                  (user_id,), one=True)
            applicato = r["regime"] if r else None
        except Exception:
            applicato = None
            fonte = "sconosciuta"
    _ivl, _cmin = 180, None
    try:
        _rs = q("SELECT magister_interval, magister_confirm_min FROM user_settings "
                "WHERE user_id=?", (user_id,), one=True)
        if _rs:
            _ivl = _rs["magister_interval"] or 180
            _cmin = _rs["magister_confirm_min"]
    except Exception:
        pass
    cicli = _confirm_cycles(_ivl, _cmin)
    conteggio = int(st.get("count") or 0)
    candidato = st.get("regime")
    # "in conferma" solo se c'e' davvero un cambio in ballo: se il regime letto e' gia'
    # quello applicato non c'e' niente da confermare, e dirlo sarebbe la stessa
    # imprecisione che ha generato la confusione.
    in_conferma = bool(applicato and candidato and candidato != applicato)
    return {
        "applied_regime": applicato,
        "applied_source": fonte,
        "candidate_regime": candidato if in_conferma else None,
        "confirming": in_conferma,
        "confirm_count": conteggio if in_conferma else 0,
        "confirm_cycles": cicli,
        "confirm_seconds_left": (max(0, cicli - conteggio) * _ivl) if in_conferma else 0,
    }


def magister_active(user_id: int) -> bool:
    """True se il Magister e' abilitato per l'utente."""
    row = q("SELECT magister_enabled FROM user_settings WHERE user_id=?", (user_id,), one=True)
    return bool(row and row["magister_enabled"])


SERIE_ADX = {"15": (200, 48), "240": (120, 12)}      # tf -> (finestra, punti)
SERIE_ADX_MESE = ("240", 120, 180)                    # (tf, finestra, punti) -> chiave "240_30g"
SOGLIA_TREND_MESE = 25


def _serie(kl: list, finestra: int, punti: int) -> list:
    out = []
    for fine in range(len(kl) - punti + 1, len(kl) + 1):
        if fine < finestra:
            continue            # prima di li' non c'e' una finestra piena: niente punto
        from engine.ampiezza_alt import decimo
        out.append({"ts": kl[fine - 1][0], "adx": float(decimo(adx(kl[fine - finestra:fine])))})
    return out


def serie_adx(user_id: int = None, use_testnet: bool = False,
              exchange: str = None, network: str = None) -> dict:
    _ex, _net, _demo, _simboli = _riferimento_macro(user_id, exchange, network)
    out = {"exchange": _ex, "network": _net, "tf": {}}
    tf_m, fin_m, pun_m = SERIE_ADX_MESE
    mese = []
    for tf, (finestra, punti) in SERIE_ADX.items():
        righe = []
        for sym, _s in _simboli:
            serve = fin_m + pun_m if tf == tf_m else finestra + punti
            try:
                kl = get_klines(_s, tf, serve, "linear", use_testnet,
                                exchange=_ex, demo=_demo, network=_net) or []
                pts = _serie(kl, finestra, punti)
                if not pts:
                    righe.append({"symbol": _s, "errore":
                                  f"solo {len(kl)} candele, ne servono {finestra}"})
                else:
                    righe.append({"symbol": _s, "adx": pts[-1]["adx"], "serie": pts})
                if tf == tf_m:
                    pm = _serie(kl, fin_m, pun_m)
                    mese.append({"symbol": _s, "adx": pm[-1]["adx"], "serie": pm,
                                 "quota_trend": 100.0 * sum(1 for x in pm if x["adx"] >= SOGLIA_TREND_MESE)
                                 / len(pm)} if pm else
                                {"symbol": _s, "errore": f"solo {len(kl)} candele per il mese"})
            except Exception as e:
                righe.append({"symbol": _s, "errore": str(e)[:80]})
                if tf == tf_m:
                    mese.append({"symbol": _s, "errore": str(e)[:80]})
        out["tf"][tf] = righe
    out["tf"]["240_30g"] = mese
    return out
