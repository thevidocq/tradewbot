"""API bot, chiavi, risk limits, dashboard. Ogni query filtra su user_id: isolamento tenant."""
import time as _time
import json
from flask import Blueprint, request, jsonify
from db import q, now
from security import login_required, current_user_id, encrypt
from logging_setup import log_bot, log_trade, log_order
from engine.manager import BotManager
from engine.strategies import REGISTRY, STRATEGY_INFO
from engine.risk import (get_limits, daily_realized, trigger_kill_switch,
                         stato_shock as _stato_shock)
from engine.i18n_backend import tr_param, tr_reason, tr_meta

bp = Blueprint("bots", __name__, url_prefix="/api")


class _BadNum(ValueError):
    """Input numerico non valido: l'handler la traduce in 400, non in 500."""


def _num(d, key, default, cast=float):
    """    Prima si faceva `float(d.get("leverage", 1))` diretto: un client che manda
    `leverage: "abc"` o `leverage: {}` faceva sollevare ValueError/TypeError NON gestito
    -> 500 Internal Server Error invece di un 400 pulito. Su un'app esposta un 500 su
    input malformato e' rumore nei log e una brutta figura; con molti campi cosi', e'
    anche una superficie di disturbo. Qui un valore assente/None cade sul default, un
    valore non convertibile diventa _BadNum -> 400 con messaggio chiaro."""
    v = d.get(key)
    if v is None or v == "":
        v = default
    try:
        n = cast(v)
        if n != n or n in (float("inf"), float("-inf")):
            raise ValueError("numero non finito")
        return n
    except (TypeError, ValueError, OverflowError):
        raise _BadNum(f"{key}: valore non numerico")


@bp.errorhandler(_BadNum)
def _bad_num_handler(e):
    return jsonify({"error": str(e)}), 400


def _user_lang() -> str:
    """Lingua dell'utente corrente ('it'/'en') dai settings, default 'it'."""
    try:
        r = q("SELECT lang FROM user_settings WHERE user_id=?", (current_user_id(),), one=True)
        return "en" if (r and r["lang"] == "en") else "it"
    except Exception:
        return "it"

VALID_MARKETS = {"spot", "linear"}


def _validate_params(strategy: str, params: dict) -> str | None:
    """Controlla tipo e segno dei parametri contro i `default_params` della strategia."""
    from engine.strategies import REGISTRY
    cls = REGISTRY.get(strategy)
    if not cls or not isinstance(params, dict):
        return None
    defaults = getattr(cls, "default_params", {}) or {}
    for k, v in params.items():
        if k.startswith("_"):
            continue                      # iniettati dal runner (_fee_rate, _orderbook)
        if k not in defaults:
            return f"parametro sconosciuto per {strategy}: {k}"
        dv = defaults[k]
        if isinstance(dv, bool) or not isinstance(dv, (int, float)):
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return f"{k} non numerico: {v!r}"
        if fv != fv or fv in (float("inf"), float("-inf")):
            return f"{k} non è un numero finito"
        if fv < 0 and k not in (getattr(cls, "signed_params", ()) or ()):
            return (f"{k} non può essere negativo (vale {v}). Nessun parametro qui ha "
                    f"significato sotto zero: il valore di fabbrica è {dv}")
        if fv < 0:
            continue    # con segno: lo zero-check sotto non si applica
        if float(dv) > 1 and fv <= 0:
            return (f"{k} deve essere > 0 (vale {v}). È un periodo o un moltiplicatore, "
                    f"zero non ha significato: il valore di fabbrica è {dv}")
    return None


def _validate_sl_vs_leva(strategy: str, params: dict, leverage, market: str) -> str | None:
    """    Qui si controlla al SALVATAGGIO, dove leva e parametri sono noti insieme (la leva sta
    sul bot, non nei params: per questo il controllo non puo' vivere in
    `_validate_param_combo`). Stesso calcolo del motore di rischio, importato da li' e non
    ricopiato, cosi' i due non possono divergere."""
    if market != "linear":
        return None
    from engine.risk import sl_pct_max
    try:
        sl = float((params or {}).get("sl_pct") or 0)
    except (TypeError, ValueError):
        return None
    tetto = sl_pct_max(leverage)
    if sl > 0 and tetto > 0 and sl > tetto:
        return (f"sl_pct {sl:g}% non è compatibile con la leva {float(leverage):g}x: il "
                f"motore di rischio veta ogni apertura con lo stop oltre il {tetto:.1f}% "
                f"(il buffer di liquidazione a questa leva è {100/float(leverage):.1f}% e "
                f"lo stop deve starci dentro col margine). Abbassa sl_pct sotto "
                f"{tetto:.1f}% oppure riduci la leva.")
    return None


def _validate_param_combo(strategy: str, params: dict) -> str | None:
    """Blocca SOLO le combinazioni di parametri matematicamente contraddittorie (un valore
    rende impossibile l'altro), NON quelle semplicemente selettive. Filtri cumulativi che
    restringono i trade (fee floor alto, RSI estremo, spike) sono leciti: meno trade ma più
    affidabili, scelta dell'utente. Qui si vietano solo le impostazioni incoerenti.
    Ritorna un messaggio d'errore o None se ok."""
    p = params or {}
    if strategy == "dca":
        drop = float(p.get("drop_pct", 2.0) or 0)
        sl = float(p.get("sl_pct", 12.0) or 0)
        # se il calo per comprare >= stop catastrofico, il bot comprerebbe solo dopo che lo
        # stop è già scattato: contraddizione (le due condizioni non possono coesistere).
        if sl > 0 and drop >= sl:
            return (f"DCA incoerente: il calo per comprare (drop {drop}%) deve essere MINORE "
                    f"dello stop catastrofico (sl {sl}%), altrimenti il bot non comprerebbe mai "
                    f"prima di essere stoppato.")
    if strategy == "scalper":
        rmin = float(p.get("rsi_min", 35) or 0)
        rmax = float(p.get("rsi_max", 65) or 0)
        # rsi_min è il pavimento per gli SHORT, rsi_max il tetto per i LONG: invertiti,
        # nessun cross passa mai il filtro RSI e il bot non entra più (in silenzio).
        if rmin >= rmax:
            return (f"Scalper incoerente: rsi_min ({rmin}) deve essere MINORE di rsi_max "
                    f"({rmax}), altrimenti il filtro RSI blocca ogni ingresso.")
    if strategy == "meanrev":
        rlo = float(p.get("rsi_low", 28) or 0)
        rhi = float(p.get("rsi_high", 72) or 0)
        # rsi_low è la soglia di ipervenduto (compra sotto), rsi_high di ipercomprato
        # (vende sopra): invertite, nessun estremo è raggiungibile e il bot resta fermo.
        if rlo >= rhi:
            return (f"MeanRev incoerente: rsi_low ({rlo}) deve essere MINORE di rsi_high "
                    f"({rhi}), altrimenti nessun estremo RSI è mai valido.")
    if strategy == "grid":
        lo = float(p.get("range_low", 0) or 0)
        hi = float(p.get("range_high", 0) or 0)
        if (lo or hi) and hi <= lo:
            return (f"Grid incoerente: range_high ({hi}) deve essere MAGGIORE di range_low "
                    f"({lo}), altrimenti la griglia non ha livelli.")
    if strategy == "trend":
        act = float(p.get("trail_activate_atr", 1.0) or 0)
        tight = float(p.get("trail_tighten_atr", 4.0) or 0)
        # il secondo stadio (stringe) deve stare OLTRE il primo (attiva): invertiti, il
        # trailing stretto governerebbe da subito e il largo non esisterebbe mai —
        # contraddice la semantica dichiarata dei due stadi. tight=0 = stadio singolo, ok.
        if tight > 0 and tight <= act:
            return (f"Trend incoerente: trail_tighten_atr ({tight}) deve essere MAGGIORE di "
                    f"trail_activate_atr ({act}) — il trailing stringe DOPO che si è attivato, "
                    f"non prima. Per lo stadio singolo metti trail_tighten_atr = 0.")
    if strategy == "rotation":
        ent = float(p.get("entry_mom_pct", 10.0) or 0)
        exi = float(p.get("exit_mom_pct", 3.0) or 0)
        lb = float(p.get("lookback_days", 7) or 0)
        # entry <= exit annulla l'isteresi: si entrerebbe e uscirebbe a raffica
        # attorno alla stessa soglia (churn machine) — contraddizione di design.
        if ent <= exi:
            return (f"Rotation incoerente: la soglia d'ingresso (entry {ent}%) deve essere "
                    f"MAGGIORE di quella di uscita (exit {exi}%) — l'isteresi tra le due "
                    f"è ciò che evita il churn attorno a una soglia sola.")
        # la finestra deve stare dentro lo storico caricato (200 candele orarie)
        if lb < 2 or lb > 8:
            return (f"Rotation incoerente: lookback_days ({lb:g}) deve stare tra 2 e 8 — "
                    f"sotto è rumore, sopra servirebbero più candele orarie di quelle "
                    f"caricate (200).")
        trs = float(p.get("trail_start_pct", 14.0) or 0)
        trp = float(p.get("trail_pct", 12.0) or 0)
        ddm = float(p.get("max_drawdown_pct", 25.0) or 0)
        frm = float(p.get("fresh_min_pct", 0.0) or 0)
        if trp > 0 and trs > 0 and trs <= trp:
            _pav = ((1 + trs / 100) * (1 - trp / 100) - 1) * 100
            return (f"Rotation incoerente: l'avvio del trailing (trail_start_pct {trs:g}%) "
                    f"deve essere MAGGIORE della sua distanza (trail_pct {trp:g}%). Così "
                    f"com'è, quando il trailing si accende lo stop nasce a {_pav:+.1f}% "
                    f"dal tuo ingresso: un livello PEGGIORE di quello che avevi, e la "
                    f"posizione non può più chiudere in pari.")
        # 2) si comprerebbe a un prezzo dove il trailing, una volta acceso, sarebbe già
        #    oltre il livello d'uscita: ingresso e uscita si contraddicono.
        if trp > 0 and ddm > 0 and ddm < trp:
            return (f"Rotation incoerente: max_drawdown_pct ({ddm:g}%) è più stretto della "
                    f"distanza del trailing (trail_pct {trp:g}%). Ammetteresti ingressi "
                    f"fin sotto il massimo di {ddm:g}%, ma il trailing esce a {trp:g}% dal "
                    f"massimo: compreresti posizioni già oltre la propria uscita.")
        # 3) pretendere nella finestra recente più di quanto si chiede all'intero periodo
        #    è impossibile per costruzione: la parte non può superare il tutto.
        if frm > 0 and ent > 0 and frm >= ent:
            return (f"Rotation incoerente: fresh_min_pct ({frm:g}%) chiede alla sola "
                    f"finestra recente più di quanto entry_mom_pct ({ent:g}%) chieda "
                    f"all'intero periodo. La parte non può valere più del tutto: nessun "
                    f"simbolo passerebbe mai.")
    if strategy == "swing":
        te = float(p.get("trend_ema", 50) or 0)
        pe = float(p.get("pull_ema", 20) or 0)
        rr = float(p.get("rr_target", 2.5) or 0)
        plb = float(p.get("pull_lookback", 5) or 0)
        swl = float(p.get("swing_lookback", 10) or 0)
        msl = float(p.get("max_sl_atr", 3.0) or 0)
        if pe >= te:
            return (f"Swing incoerente: pull_ema ({pe:g}) deve essere MINORE di trend_ema "
                    f"({te:g}) — la media del pullback deve essere più breve di quella che "
                    f"definisce il trend.")
        if te > 100:
            return (f"Swing incoerente: trend_ema ({te:g}) oltre 100 non ha abbastanza "
                    f"storico (120 candele caricate) per una EMA affidabile.")
        if rr < 1:
            return (f"Swing incoerente: rr_target ({rr:g}) sotto 1 significa rischiare più "
                    f"di quanto si punta a incassare — il profilo rischio/rendimento risulterebbe strutturalmente negativo.")
        if plb < 2 or swl < 3:
            return ("Swing incoerente: pull_lookback minimo 2 e swing_lookback minimo 3 — "
                    "valori inferiori non forniscono una struttura di prezzo analizzabile.")
        if msl <= 0:
            return "Swing incoerente: max_sl_atr deve essere positivo (è il tetto del rischio)."
    return None


@bp.before_request
def _block_admin_from_trading():
    """L'amministratore non deve MAI accedere a dati o funzioni di trading: sono dati personali
    dei tester. Tutti gli endpoint di questo blueprint (bot, chiavi, dashboard, risk, status,
    news, job) sono quindi vietati all'admin, che ha una sua area separata (/api/admin)."""
    from flask import session
    if session.get("role") == "admin":
        return jsonify({"error": "l'amministratore non ha accesso ai dati di trading"}), 403


def own_bot(bot_id: int):
    row = q("SELECT * FROM bots WHERE id=? AND user_id=?",
            (bot_id, current_user_id()), one=True)
    return dict(row) if row else None


def _user_llm_status(uid: int) -> dict:
    """Stato LLM dell'utente (per status/dashboard). Nessun segreto, solo presenza/model."""
    s = q("SELECT llm_provider, llm_base_url, llm_model FROM user_settings WHERE user_id=?",
          (uid,), one=True)
    if not s or not s["llm_base_url"] or not s["llm_model"]:
        return {"configured": False, "model": None, "provider": None}
    prov = (s["llm_provider"] or "").lower()
    if prov not in ("openai", "anthropic"):
        prov = "anthropic" if "anthropic" in (s["llm_base_url"] or "") else "openai"
    return {"configured": True, "model": s["llm_model"], "provider": prov}


# ---------- strategie ----------

@bp.get("/parametri")
@login_required
def parametri_catalogo():
    """Tabella d'insieme di tutti i parametri: nome, descrizione, chi li usa, default."""
    from engine.strategies import catalogo_parametri
    lang = _user_lang()
    out = []
    for _v in catalogo_parametri():
        _d = _v["descrizione"]
        out.append({**_v, "descrizione": tr_param(_d, lang) if lang == "en" else _d})
    return jsonify(out)


@bp.get("/strategies")
@login_required
def strategies():
    lang = _user_lang()
    out = []
    for n, c in REGISTRY.items():
        info = dict(STRATEGY_INFO.get(n, {}))
        from engine.strategies import param_help
        info["param_info"] = param_help(n)
        if lang == "en" and info.get("param_info"):
            info["param_info"] = {k: tr_param(v, lang) for k, v in info["param_info"].items()}
        if lang == "en":
            for _f in ("description", "timeframe", "best_market", "risk_label"):
                if info.get(_f):
                    info[_f] = tr_meta(info[_f], lang)
        out.append({"name": n, "interval": c.interval, "default_params": c.default_params,
                    "default_cooldown_hours": getattr(c, "default_cooldown_hours", 8.0),
                    **info})
    return jsonify(out)


@bp.get("/presets")
@login_required
def presets():
    """Preset di strategia dal backend (unica fonte di verità, engine/presets.py).
    Il frontend li carica da qui invece di duplicarli nel JSX."""
    from engine.presets import STRATEGY_PRESETS
    return jsonify(STRATEGY_PRESETS)


# ---------- API keys ----------

from engine.exchanges import (public_meta, is_enabled, valid_networks,
                              make_live_broker, DEFAULT_EXCHANGE, needs_passphrase)


@bp.get("/exchanges")
@login_required
def exchanges():
    """Exchange supportati (per la UI): id, label, enabled, network. Nessun segreto."""
    return jsonify(public_meta())


@bp.get("/keys")
@login_required
def list_keys():
    rows = q("SELECT id, label, testnet, network, exchange, created_at FROM api_keys WHERE user_id=?",
             (current_user_id(),))
    out = []
    for r in rows:
        d = dict(r)
        d["network"] = d["network"] or ("testnet" if d["testnet"] else "mainnet")
        d["exchange"] = d.get("exchange") or DEFAULT_EXCHANGE
        out.append(d)
    return jsonify(out)


@bp.post("/keys")
@login_required
def add_key():
    d = (request.get_json(silent=True) or {})
    if not d.get("key") or not d.get("secret"):
        return jsonify({"error": "key e secret obbligatori"}), 400
    exchange = (d.get("exchange") or DEFAULT_EXCHANGE).strip().lower()
    if not is_enabled(exchange):
        return jsonify({"error": f"exchange '{exchange}' non ancora operativo (in arrivo)"}), 400
    network = d.get("network") or ("testnet" if d.get("testnet", True) else "mainnet")
    if network not in valid_networks(exchange):
        return jsonify({"error": f"network '{network}' non valida per {exchange}"}), 400
    passphrase = (d.get("passphrase") or "").strip()
    if needs_passphrase(exchange) and not passphrase:
        return jsonify({"error": f"{exchange} richiede anche la passphrase (3 credenziali)"}), 400
    # verifica REALE della chiave PRIMA di salvarla, via interfaccia broker (niente
    # session pybit grezza qui): un errore d'ambiente esce con messaggio chiaro subito.
    verified, warning = False, None
    try:
        br = make_live_broker(exchange, d["key"].strip(), d["secret"].strip(),
                              "linear", network, passphrase)
        ok, msg, rejected = br.verify_credentials()
        if ok:
            verified = True
        elif rejected:
            hint = ("Demo Trading ha chiavi SUE, create dentro l'ambiente demo "
                    "(avatar -> Demo Trading -> API)." if network == "demo" and exchange == "bybit"
                    else "Verifica di averla creata su testnet.bybit.com." if network == "testnet"
                    else "Verifica chiave, secret e passphrase." if needs_passphrase(exchange)
                    else "Verifica chiave e secret.")
            return jsonify({"error": f"chiave NON valida sulla rete '{network}' "
                                     f"({(msg or '')[:120]}). {hint}"}), 400
        else:
            warning = f"chiave salvata ma non verificabile ora: {(msg or '')[:120]}"
    except Exception as e:
        warning = f"chiave salvata ma non verificabile ora: {str(e)[:120]}"
    kid = q("INSERT INTO api_keys (user_id,label,key_enc,secret_enc,passphrase_enc,testnet,network,exchange,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (current_user_id(), d.get("label") or "default", encrypt(d["key"].strip()),
             encrypt(d["secret"].strip()), encrypt(passphrase) if passphrase else None,
             1 if network == "testnet" else 0, network, exchange, now()),
            commit=True)
    return jsonify({"ok": True, "id": kid, "verified": verified, "warning": warning})


@bp.delete("/keys/<int:key_id>")
@login_required
def del_key(key_id):
    owns = q("SELECT id FROM api_keys WHERE id=? AND user_id=?",
             (key_id, current_user_id()), one=True)
    if not owns:
        return jsonify({"error": "chiave non trovata"}), 404
    in_use = q("SELECT id FROM bots WHERE api_key_id=? AND user_id=?",
               (key_id, current_user_id()), one=True)
    if in_use:
        return jsonify({"error": "chiave usata da un bot, rimuoverla prima dal bot"}), 409
    q("DELETE FROM api_keys WHERE id=? AND user_id=?", (key_id, current_user_id()), commit=True)
    return jsonify({"ok": True})


# ---------- risk limits ----------

@bp.get("/risk")
@login_required
def risk_get():
    lim = get_limits(current_user_id())
    lim["daily_realized"] = daily_realized(current_user_id())
    lim["shock_snooze_min"] = _stato_shock(current_user_id())["tregua_min"]
    return jsonify(lim)


@bp.put("/risk")
@login_required
def risk_put():
    d = (request.get_json(silent=True) or {})
    fields = {}
    for f, lo, hi in (("max_daily_loss_pct", 0.1, 100), ("max_leverage", 1, 25),
                      ("max_position_pct", 1, 100), ("max_open_positions", 1, 50),
                      ("total_capital_budget", 0, 1_000_000_000)):
        if f in d:
            try:
                v = float(d[f])
            except (TypeError, ValueError):
                return jsonify({"error": f"{f} non numerico"}), 400
            if not lo <= v <= hi:
                return jsonify({"error": f"{f} fuori range [{lo},{hi}]"}), 400
            fields[f] = v
    if "shock_guard" in d:
        fields["shock_guard"] = 1 if d["shock_guard"] else 0
        if not fields["shock_guard"]:
            fields["shock_active"] = 0
            fields["shock_since"] = None
            fields["shock_reason"] = None
    _sbloccato = False
    if d.get("shock_unlock"):
        # SBLOCCO MANUALE. E' l'unico modo di riprendere: dopo uno strappo il mercato puo'
        # sembrare calmo e ricominciare subito dopo, e un rientro automatico rimetterebbe
        # i bot dentro proprio li'. La scelta e' dell'utente e la fa qui, consapevolmente.
        from engine.risk import sblocca_shock
        sblocca_shock(current_user_id())
        _sbloccato = True
    if "kill_switch" in d and not d["kill_switch"]:
        fields["kill_switch"] = 0
        fields["kill_switch_reason"] = None
    if not fields:
        # Lo sblocco da solo e' una richiesta completa e riuscita: si esce di qui, non
        # dall'errore. Il resto della funzione scrive `fields`, che qui e' vuoto: una
        # UPDATE con zero colonne sarebbe SQL malformato.
        if _sbloccato:
            return jsonify({"ok": True})
        return jsonify({"error": "nessun campo valido"}), 400
    sets = ", ".join(f"{k}=?" for k in fields)
    get_limits(current_user_id())          # INSERT OR IGNORE: garantisce la riga
    q(f"UPDATE risk_limits SET {sets}, updated_at=? WHERE user_id=?",
      (*fields.values(), now(), current_user_id()), commit=True)
    saved = get_limits(current_user_id())
    for k, v in fields.items():
        if k in saved and isinstance(v, (int, float)) and saved[k] is not None:
            if abs(float(saved[k]) - float(v)) > 1e-9:
                return jsonify({"error": f"{k} non risulta salvato (letto {saved[k]}, "
                                         f"atteso {v})"}), 500
    return jsonify({"ok": True})


def _capital_check(uid, new_capital, exclude_bot=None):
    """Verifica che il capitale di un bot stia nel residuo libero (budget totale
    dichiarato − già allocato agli altri bot). Ritorna un messaggio d'errore o None.
    budget = 0 -> nessun tetto (illimitato), si controlla solo che sia > 0."""
    try:
        new_capital = float(new_capital)
    except (TypeError, ValueError):
        return "capitale non numerico"
    if new_capital <= 0:
        return "il capitale deve essere maggiore di 0"
    budget = get_limits(uid).get("total_capital_budget") or 0
    if budget <= 0:
        return None
    if exclude_bot:
        row = q("SELECT COALESCE(SUM(capital),0) c FROM bots WHERE user_id=? AND id<>?",
                (uid, exclude_bot), one=True)
    else:
        row = q("SELECT COALESCE(SUM(capital),0) c FROM bots WHERE user_id=?", (uid,), one=True)
    allocated = float(row["c"])
    available = budget - allocated
    if new_capital > available + 1e-6:
        return (f"capitale {new_capital:.0f} > disponibile {available:.0f} USDT "
                f"(budget {budget:.0f} − già allocato {allocated:.0f})")
    return None


@bp.get("/capital-status")
@login_required
def capital_status():
    """Stato allocazione capitale per la validazione in creazione/modifica bot.
    available = None quando non c'è budget (illimitato)."""
    uid = current_user_id()
    budget = get_limits(uid).get("total_capital_budget") or 0
    exclude = request.args.get("exclude_bot", type=int)
    if exclude:
        row = q("SELECT COALESCE(SUM(capital),0) c FROM bots WHERE user_id=? AND id<>?",
                (uid, exclude), one=True)
    else:
        row = q("SELECT COALESCE(SUM(capital),0) c FROM bots WHERE user_id=?", (uid,), one=True)
    allocated = round(float(row["c"]), 2)
    available = round(budget - allocated, 2) if budget > 0 else None
    return jsonify({"budget": round(budget, 2), "allocated": allocated, "available": available,
                    "max_position_pct": get_limits(uid).get("max_position_pct")})


@bp.post("/risk/kill")
@login_required
def kill_all():
    trigger_kill_switch(current_user_id(), "Kill switch manuale")
    mgr = BotManager.get()
    bots_ = [r["id"] for r in q("SELECT id FROM bots WHERE user_id=?", (current_user_id(),))]
    vivi = [mgr.runners.get(b) for b in bots_]
    for bid in bots_:
        mgr.stop_bot(bid, mark=False)
    for r in vivi:                      # un'apertura gia' in corso deve finire di scriversi
        if r and r.is_alive():
            r.join(timeout=5)
    from engine.manager import manual_close
    # Fermare i bot non chiude niente: le posizioni si chiudono qui, una per una. Quella che
    # non si chiude viene riportata e torna in gestione al suo bot.
    chiuse, errori = 0, []
    for p in q("SELECT bot_id, symbol FROM positions WHERE user_id=? AND qty>0",
               (current_user_id(),)):
        try:
            manual_close(p["bot_id"], p["symbol"])
        except Exception as e:
            errori.append({"symbol": p["symbol"], "errore": str(e)[:160]})
        ancora = q("SELECT 1 FROM positions WHERE bot_id=? AND symbol=? AND qty>0",
                   (p["bot_id"], p["symbol"]), one=True)
        if not ancora:
            chiuse += 1
        elif not errori or errori[-1]["symbol"] != p["symbol"]:
            errori.append({"symbol": p["symbol"], "errore": "posizione ancora aperta"})
    if errori:
        mgr.riprendi_gestione(current_user_id())
    return jsonify({"ok": not errori, "chiuse": chiuse, "errori": errori})


# ---------- bots ----------

REAL_MAX_AGE = 90


def _prices(cache, symbol, market, tn, exchange="bybit", demo=False, network=""):
    """Cache per-richiesta:"""
    key = (symbol, market, tn, exchange, bool(demo), network or "")
    if key in cache:
        return cache[key]
    from engine.exchange import ticker_prices
    tp = ticker_prices(symbol, market, tn, exchange, demo=demo, network=network)
    if tp:
        out = (tp["mark"], tp["last"])
    else:
        try:
            from engine.manager import fetch_klines
            px = fetch_klines(symbol, "1", 2, market, tn, exchange, demo=demo,
                              network=network)[-1][4]
            out = (None, px)
        except Exception:
            out = (None, None)
    cache[key] = out
    return out


_live_pos_cache: dict = {}
_LIVE_POS_TTL = 3.0


def _live_position(b, symbol):
    """{'upnl','mark_price','margin','leverage','liq_price'} REALI dall'exchange, o None.
    Best-effort: se l'exchange non risponde si ritorna None e chi chiama ricade sul dato
    salvato dal runner o sul calcolo. Mai un numero inventato."""
    try:
        if b.get("mode") == "paper" or not b.get("api_key_id"):
            return None
        key = (b["id"], symbol)
        nowt = _time.time()
        hit = _live_pos_cache.get(key)
        if hit and nowt - hit[0] < _LIVE_POS_TTL:
            return hit[1]
        out = None
        kr = q("SELECT * FROM api_keys WHERE id=?", (b["api_key_id"],), one=True)
        if kr:
            from engine.exchanges import make_live_broker
            from security import decrypt
            network = kr["network"] or ("testnet" if kr["testnet"] else "mainnet")
            ex = (kr["exchange"] if "exchange" in kr.keys() else None) or "bybit"
            _pp = kr["passphrase_enc"] if "passphrase_enc" in kr.keys() else None
            br = make_live_broker(ex, decrypt(kr["key_enc"]), decrypt(kr["secret_enc"]),
                                  b["market"], network,
                                  decrypt(_pp) if _pp else "")
            out = br.get_position(symbol)
        _live_pos_cache[key] = (nowt, out)
        return out
    except Exception:
        # nessun dato live: chi chiama ripiega sullo snapshot del runner o sul calcolo.
        # Volutamente silenzioso e TOTALE (anche sugli errori di programmazione): questa
        # e' una comodita' della dashboard, non deve mai poter far cadere l'endpoint.
        return None


def _bot_equity(b, positions, mark_cache):
    """Calcola (equity, realized, fee, live_upnl) di un bot in modo coerente.
    Usa mark_cache condivisa così lo stesso symbol dà lo stesso prezzo ovunque.
    Scrive mark_price/upnl/upnl_pct dentro ogni dict di `positions`."""
    from config import Config
    agg = q("SELECT COALESCE(SUM(COALESCE(realized_pnl,0)),0) AS p, "
            "COALESCE(SUM(COALESCE(fee,0)),0) AS f FROM trades WHERE bot_id=?",
            (b["id"],), one=True)
    if b["mode"] == "paper":
        tn = Config.BYBIT_TESTNET
        bx = "bybit"
        bd = False
        _net = ""
    else:
        kr = q("SELECT testnet, exchange, network FROM api_keys WHERE id=?",
               (b["api_key_id"],), one=True)
        tn = bool(kr["testnet"]) if kr else True
        bx = (kr["exchange"] if kr and kr["exchange"] else "bybit")
        _net = (kr["network"] or ("testnet" if kr["testnet"] else "mainnet")) if kr else "mainnet"
        bd = _net != "mainnet"
    live_upnl = 0.0
    for p in positions:
        sym = p.get("symbol") or b["symbol"]
        mk, last = _prices(mark_cache, sym, b["market"], tn, bx, demo=bd,
                           network=_net)
        _live = _live_position(b, sym)
        if _live and _live.get("upnl") is not None:
            _rup, _rmk = _live["upnl"], _live.get("mark_price")
            p["real_margin"] = _live.get("margin") or p.get("real_margin")
            p["real_leverage"] = _live.get("leverage") or p.get("real_leverage")
            p["real_liq_price"] = _live.get("liq_price") or p.get("real_liq_price")
            _src = "exchange"
        else:
            _rt = p.get("real_ts") or 0
            _fresh = _rt and (now() - _rt) <= REAL_MAX_AGE
            _rup = p.get("real_upnl") if _fresh else None
            _rmk = p.get("real_mark") if _fresh else None
            _src = "exchange (runner)"
        if _rup is not None:
            p["mark_price"] = _rmk if _rmk else mk
            p["last_price"] = last if last is not None else _rmk
            p["upnl"] = round(_rup, 2)
            _base = p["entry_price"] * p["qty"]
            p["upnl_pct"] = round(_rup / _base * 100, 2) if _base else None
            _lev = float(p.get("real_leverage") or b.get("leverage") or 0)
            p["upnl_pct_margin"] = (round(p["upnl_pct"] * _lev, 2)
                                    if p["upnl_pct"] is not None and _lev > 0 else None)
            p["upnl_src"] = _src
            live_upnl += _rup
            continue
        if not mk:
            p["mark_price"] = None; p["last_price"] = last if last else None
            p["upnl"] = None; p["upnl_pct"] = None
            p["upnl_src"] = "mark non disponibile"
            continue
        d = 1 if p["side"] == "long" else -1
        up = (mk - p["entry_price"]) * p["qty"] * d
        p["mark_price"] = mk
        p["last_price"] = last
        p["upnl"] = round(up, 2)
        p["upnl_pct"] = round((mk - p["entry_price"]) / p["entry_price"] * 100 * d, 2)
        _lev = float(p.get("real_leverage") or b.get("leverage") or 0)
        p["upnl_pct_margin"] = round(p["upnl_pct"] * _lev, 2) if _lev > 0 else None
        p["upnl_src"] = "calcolato"
        live_upnl += up
    equity = b["capital"] + agg["p"] + live_upnl
    return round(equity, 2), round(agg["p"], 2), round(agg["f"], 2), round(live_upnl, 2)


@bp.get("/bots")
@login_required
def list_bots():
    uid = current_user_id()
    rows = q("SELECT * FROM bots WHERE user_id=? ORDER BY id DESC", (uid,))
    out = []
    mark_cache = {}
    from engine.magister import SUITABILITY as _SUIT
    _shock_on = int(get_limits(uid).get("shock_active") or 0) == 1
    for r in rows:
        b = dict(r)
        b["shock_paused"] = 1 if (_shock_on and _SUIT.get(b["strategy"], {})
                                  .get("high_vol") == "pause") else 0
        all_pos = q("SELECT side, qty, entry_price, stop_loss, take_profit, sl_ext, tp_ext, symbol, opened_at, "
                    "real_margin, real_leverage, real_liq_price, real_upnl, real_mark, real_ts, "
                    "adopted, entry_src FROM positions "
                    "WHERE bot_id=? AND qty>0 ORDER BY opened_at", (b["id"],))
        positions = [dict(p) for p in all_pos]
        try:
            b["proximity"] = json.loads(b.get("proximity_json") or "[]")
        except (ValueError, TypeError):
            b["proximity"] = []
        equity, realized, fee, live_upnl = _bot_equity(b, positions, mark_cache)
        b["positions"] = positions
        b["position"] = positions[0] if positions else None
        from engine.manager import _bot_exchange as _bx, _key_network as _kn
        b["exchange"] = _bx(b)
        try:
            b["network"] = _kn(b.get("api_key_id")) or ""
        except Exception:
            b["network"] = ""
        b["exposure"] = round(sum((p["qty"] or 0) * (p["entry_price"] or 0) for p in positions), 2)
        b["realized_pnl"] = realized
        b["equity"] = equity
        b["unrealized_pnl"] = live_upnl
        # win rate: solo trade CHIUSI (con PnL realizzato non nullo)
        wr = q("""SELECT
                    SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN realized_pnl < 0 THEN 1 ELSE 0 END) AS losses,
                    SUM(CASE WHEN realized_pnl IS NOT NULL AND realized_pnl <> 0 THEN 1 ELSE 0 END) AS closed
                  FROM trades WHERE bot_id=?""", (b["id"],), one=True)
        closed = wr["closed"] or 0
        b["wins"] = wr["wins"] or 0
        b["losses"] = wr["losses"] or 0
        b["closed_trades"] = closed
        b["win_rate"] = round(b["wins"] / closed * 100, 1) if closed else None
        out.append(b)
    return jsonify(out)


def _norm_blacklist(raw) -> str:
    """Normalizza la blacklist symbol in CSV ordinato UPPERCASE (no spazi/duplicati/vuoti).
    Accetta stringa CSV o lista. '' = nessuna blacklist."""
    if not raw:
        return ""
    items = raw if isinstance(raw, list) else str(raw).replace(";", ",").split(",")
    return ",".join(sorted({str(s).strip().upper() for s in items if s and str(s).strip()}))


def _check_min_margin(uid, min_margin_pct):
    """Il pavimento di margine (% capitale) non puo' superare il tetto max_position_pct,
    altrimenti sarebbe contraddittorio (minimo > massimo). Ritorna un messaggio o None."""
    try:
        mm = float(min_margin_pct or 0)
    except (TypeError, ValueError):
        return "margine minimo non numerico"
    if mm < 0:
        return "il margine minimo non puo' essere negativo"
    if mm == 0:
        return None
    cap = get_limits(uid).get("max_position_pct") or 0
    if mm > cap:
        return (f"margine minimo {mm:.1f}% > tetto posizione {cap:.0f}% "
                f"(max % capitale per posizione nei Risk limits)")
    return None


@bp.post("/bots")
@login_required
def create_bot():
    d = (request.get_json(silent=True) or {})
    uid = current_user_id()
    strategy = d.get("strategy")
    if strategy not in REGISTRY:
        return jsonify({"error": f"strategia sconosciuta: {strategy}"}), 400
    market = d.get("market", "spot")
    if market not in VALID_MARKETS:
        return jsonify({"error": "market deve essere spot o linear"}), 400
    leverage = _num(d, "leverage", 1)
    if market == "spot" and leverage != 1:
        return jsonify({"error": "leva disponibile solo su linear (perp)"}), 400
    lim = get_limits(uid)
    if leverage > lim["max_leverage"]:
        return jsonify({"error": f"leva oltre il cap utente ({lim['max_leverage']}x)"}), 400
    mode = d.get("mode", "paper")
    if mode not in ("paper", "live"):
        return jsonify({"error": "mode deve essere paper o live"}), 400
    symbol_mode = d.get("symbol_mode", "manual")
    if symbol_mode not in ("manual", "auto"):
        return jsonify({"error": "symbol_mode deve essere manual o auto"}), 400
    if symbol_mode == "auto" and strategy == "grid":
        return jsonify({"error": "la grid richiede un range di prezzo per symbol: "
                                 "non compatibile con la selezione automatica"}), 400
    universe_size = max(1, min(int(d.get("universe_size", 30) or 30), 60))
    api_key_id = d.get("api_key_id")
    if mode == "live":
        if not api_key_id or not q("SELECT id FROM api_keys WHERE id=? AND user_id=?",
                                   (api_key_id, uid), one=True):
            return jsonify({"error": "bot live richiede una API key valida"}), 400
    try:
        params = json.dumps(d.get("params") or {})
    except (TypeError, ValueError):
        return jsonify({"error": "params non serializzabili"}), 400
    par_err = _validate_params(strategy, d.get("params") or {})
    if par_err:
        return jsonify({"error": par_err}), 400
    combo_err = _validate_param_combo(strategy, d.get("params") or {})
    if combo_err:
        return jsonify({"error": combo_err}), 400
    sl_err = _validate_sl_vs_leva(strategy, d.get("params") or {}, leverage, market)
    if sl_err:
        return jsonify({"error": sl_err}), 400
    symbol = (d.get("symbol") or "BTCUSDT").upper()
    if symbol_mode == "manual":
        from engine.exchange import get_klines
        from config import Config
        if mode == "paper":
            use_testnet = Config.BYBIT_TESTNET
            bx = "bybit"
            net = "testnet" if use_testnet else "mainnet"
        else:
            krow = q("SELECT testnet, network, exchange FROM api_keys WHERE id=? AND user_id=?",
                     (api_key_id, uid), one=True)
            net = (krow["network"] or ("testnet" if krow["testnet"] else "mainnet"))                   if krow else "testnet"
            use_testnet = net == "testnet"
            bx = (krow["exchange"] if krow and krow["exchange"] else "bybit")
        try:
            from engine.exchanges import is_demo_network
            get_klines(symbol, "1", 2, market, use_testnet, bx,
                       demo=is_demo_network(net) if mode != "paper" else False, network=net)
        except Exception as e:
            return jsonify({"error": f"symbol non valido: {e}"}), 400
    daily_dd = max(0.0, _num(d, "max_daily_loss_pct", 0))
    abs_dd = max(0.0, _num(d, "max_abs_loss_pct", 0))
    # slot posizioni parallele: solo in auto ha senso >1; clamp 1..5
    max_positions = max(1, min(int(d.get("max_positions", 1) or 1), 5))
    if symbol_mode != "auto":
        max_positions = 1   # in manuale il symbol è fisso: una sola posizione
    max_exposure = max(0.0, _num(d, "max_exposure_usdt", 0))
    _strat_cls = REGISTRY.get(strategy)
    _strat_cd = getattr(_strat_cls, "default_cooldown_hours", 8.0) if _strat_cls else 8.0
    sl_cd = max(0.0, float(d.get("sl_cooldown_hours", _strat_cd) if d.get("sl_cooldown_hours") is not None else _strat_cd))
    _cap = _num(d, "capital", 1000)
    _cap_err = _capital_check(uid, _cap)
    if _cap_err:
        return jsonify({"error": f"Capitale: {_cap_err}"}), 400
    _mm = max(0.0, _num(d, "min_margin_pct", 0))
    _mm_err = _check_min_margin(uid, _mm)
    if _mm_err:
        return jsonify({"error": f"Margine minimo: {_mm_err}"}), 400
    bid = q("""INSERT INTO bots (user_id,name,strategy,symbol,market,leverage,mode,api_key_id,
               capital,params_json,llm_advisor,sentiment_filter,news_sentiment_filter,symbol_mode,universe_size,
               max_daily_loss_pct,max_abs_loss_pct,max_positions,max_exposure_usdt,sl_cooldown_hours,
               crypto_only,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, d.get("name") or f"{strategy}-{'AUTO' if symbol_mode=='auto' else d.get('symbol','')}",
             strategy, symbol, market, leverage, mode,
             api_key_id, _cap, params,
             1 if d.get("llm_advisor") else 0,
             1 if d.get("sentiment_filter") else 0,
             0,
             symbol_mode, universe_size, daily_dd, abs_dd, max_positions, max_exposure, sl_cd,
             1 if d.get("crypto_only") else 0, now()), commit=True)
    q("UPDATE bots SET pnl_base=0 WHERE id=?", (bid,), commit=True)
    _bl = _norm_blacklist(d.get("symbol_blacklist"))
    if _bl or _mm:
        q("UPDATE bots SET symbol_blacklist=?, min_margin_pct=? WHERE id=?", (_bl, _mm, bid), commit=True)
    log_bot("create", bid, current_user_id(),
            detail=f"{strategy} {symbol} {mode} lev={leverage}")
    return jsonify({"ok": True, "id": bid})


@bp.put("/bots/<int:bot_id>")
@login_required
def update_bot(bot_id):
    b = own_bot(bot_id)
    if not b:
        return jsonify({"error": "bot non trovato"}), 404
    if b["status"] == "running":
        return jsonify({"error": "fermare il bot prima di modificarlo"}), 409
    d = (request.get_json(silent=True) or {})
    _new_params = d.get("params", json.loads(b["params_json"]))
    par_err = _validate_params(b["strategy"], _new_params if isinstance(_new_params, dict) else {})
    if par_err:
        return jsonify({"error": par_err}), 400
    combo_err = _validate_param_combo(b["strategy"], _new_params if isinstance(_new_params, dict) else {})
    if combo_err:
        return jsonify({"error": combo_err}), 400
    params = json.dumps(_new_params)
    _cap = _num(d, "capital", b["capital"])
    _cap_err = _capital_check(current_user_id(), _cap, exclude_bot=bot_id)
    if _cap_err:
        return jsonify({"error": f"Capitale: {_cap_err}"}), 400
    # slot: solo per bot auto, clamp 1..5
    if b["symbol_mode"] == "auto":
        max_positions = max(1, min(int(d.get("max_positions", b.get("max_positions", 1)) or 1), 5))
        universe_size = max(1, min(int(d.get("universe_size", b.get("universe_size", 30)) or 30), 60))
    else:
        max_positions = 1
        universe_size = b.get("universe_size", 30)
    max_exposure = max(0.0, _num(d, "max_exposure_usdt", b.get("max_exposure_usdt", 0)))
    sl_cd = max(0.0, float(d.get("sl_cooldown_hours", b.get("sl_cooldown_hours", 8)) or 0))
    _bl = _norm_blacklist(d.get("symbol_blacklist", b.get("symbol_blacklist")))
    _mm = max(0.0, float(d.get("min_margin_pct", b.get("min_margin_pct") or 0) or 0))
    _mm_err = _check_min_margin(current_user_id(), _mm)
    if _mm_err:
        return jsonify({"error": f"Margine minimo: {_mm_err}"}), 400
    # leva: stessa validazione della creazione, altrimenti in modifica si poteva
    # superare il cap del risk engine (by-pass). Il mercato non cambia in modifica,
    # quindi si valuta contro b["market"].
    _lev = float(d.get("leverage", b["leverage"]))
    if b["market"] == "spot" and _lev != 1:
        return jsonify({"error": "leva disponibile solo su linear (perp)"}), 400
    if _lev < 1:
        return jsonify({"error": "leva minima 1x"}), 400
    _lim = get_limits(current_user_id())
    if _lev > _lim["max_leverage"]:
        return jsonify({"error": f"leva oltre il cap utente ({_lim['max_leverage']}x)"}), 400
    sl_err = _validate_sl_vs_leva(b["strategy"],
                                  _new_params if isinstance(_new_params, dict) else {},
                                  _lev, b["market"])
    if sl_err:
        return jsonify({"error": sl_err}), 400
    q("""UPDATE bots SET name=?, capital=?, leverage=?, llm_advisor=?, sentiment_filter=?, news_sentiment_filter=?, params_json=?,
         max_daily_loss_pct=?, max_abs_loss_pct=?, max_positions=?, max_exposure_usdt=?, sl_cooldown_hours=?,
         universe_size=?, symbol_blacklist=?, min_margin_pct=?, crypto_only=?
         WHERE id=? AND user_id=?""",
      (d.get("name", b["name"]), _cap,
       _lev, 1 if d.get("llm_advisor", b["llm_advisor"]) else 0,
       1 if d.get("sentiment_filter", b.get("sentiment_filter")) else 0,
       0,
       params,
       max(0.0, float(d.get("max_daily_loss_pct", b["max_daily_loss_pct"]) or 0)),
       max(0.0, float(d.get("max_abs_loss_pct", b["max_abs_loss_pct"]) or 0)),
       max_positions, max_exposure, sl_cd,
       universe_size, _bl, _mm,
       1 if d.get("crypto_only", b.get("crypto_only")) else 0,
       bot_id, current_user_id()), commit=True)
    if abs(_cap - float(b["capital"] or 0)) > 1e-9 or d.get("conferma_capitale"):
        # capitale deciso adesso: le perdite precedenti non riducono piu' la size
        q("UPDATE bots SET pnl_base=(SELECT COALESCE(SUM(COALESCE(realized_pnl,0)),0) FROM trades "
          "WHERE bot_id=?) WHERE id=?", (bot_id, bot_id), commit=True)
    log_bot("update", bot_id, current_user_id())
    return jsonify({"ok": True})


@bp.delete("/bots/<int:bot_id>")
@login_required
def delete_bot(bot_id):
    b = own_bot(bot_id)
    if not b:
        return jsonify({"error": "bot non trovato"}), 404
    if b["status"] == "running":
        return jsonify({"error": "fermare il bot prima di eliminarlo"}), 409
    pos = q("SELECT qty FROM positions WHERE bot_id=? AND qty>0", (bot_id,), one=True)
    if pos:
        return jsonify({"error": "bot con posizione aperta: chiuderla prima"}), 409
    for t in ("decisions", "equity_snapshots", "trades", "positions"):
        q(f"DELETE FROM {t} WHERE bot_id=?", (bot_id,), commit=True)
    q("DELETE FROM ordini_apertura WHERE bot_id=?", (bot_id,), commit=True)
    q("DELETE FROM bots WHERE id=? AND user_id=?", (bot_id, current_user_id()), commit=True)
    log_bot("delete", bot_id, current_user_id(), detail=b.get("name",""))
    return jsonify({"ok": True})


@bp.post("/bots/<int:bot_id>/start")
@login_required
def start_bot(bot_id):
    b = own_bot(bot_id)
    if not b:
        return jsonify({"error": "bot non trovato"}), 404
    lim = get_limits(current_user_id())
    if lim["kill_switch"]:
        return jsonify({"error": f"kill switch attivo: {lim['kill_switch_reason']}. "
                                 "Disattivarlo nei risk limits prima di ripartire."}), 409
    BotManager.get().start_bot(bot_id)
    log_bot("start", bot_id, current_user_id(), detail=b.get("name",""))
    return jsonify({"ok": True})


@bp.post("/bots/<int:bot_id>/close")
@login_required
def close_bot_position(bot_id):
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    from engine.manager import manual_close
    try:
        sym = (request.get_json(silent=True) or {}).get("symbol")
        return jsonify({"ok": True, **manual_close(bot_id, sym)})
    except Exception as e:
        return jsonify({"error": f"chiusura fallita: {e}"}), 500


@bp.post("/bots/<int:bot_id>/stop")
@login_required
def stop_bot(bot_id):
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    BotManager.get().stop_bot(bot_id)
    log_bot("stop", bot_id, current_user_id())
    return jsonify({"ok": True})


# ---------- dettaglio: equity, trades, decisions ----------

RANGE_SECONDS = {"24h": 86400, "7d": 86400 * 7, "30d": 86400 * 30, "all": None}


def _range_filter():
    rng = request.args.get("range", "7d")
    secs = RANGE_SECONDS.get(rng, RANGE_SECONDS["7d"])
    since = (now() - secs) if secs else 0
    bucket = max(300, (secs or 86400 * 365) // 200)   # ~200 punti per curva
    return since, bucket


@bp.get("/bots/<int:bot_id>/equity")
@login_required
def bot_equity(bot_id):
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    since, bucket = _range_filter()
    rows = q("""SELECT MIN(ts) AS ts, AVG(equity) AS equity, AVG(unrealized_pnl) AS unrealized_pnl
                FROM equity_snapshots WHERE bot_id=? AND ts > ?
                GROUP BY ts/? ORDER BY ts""", (bot_id, since, bucket))
    return jsonify([dict(r) for r in rows])


@bp.get("/bots/<int:bot_id>/trades")
@login_required
def bot_trades(bot_id):
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    rows = q("SELECT * FROM trades WHERE bot_id=? ORDER BY ts DESC LIMIT 200", (bot_id,))
    out = []
    for r in rows:
        d = dict(r)
        d["ha_percorso"] = bool(d.pop("diary_json", None))
        out.append(d)
    return jsonify(out)


@bp.get("/bots/<int:bot_id>/trades/<int:trade_id>/percorso")
@login_required
def bot_trade_percorso(bot_id, trade_id):
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    t = q("SELECT * FROM trades WHERE id=? AND bot_id=?", (trade_id, bot_id), one=True)
    if not t or t["realized_pnl"] is None:
        return jsonify({"error": "trade di chiusura non trovato"}), 404
    t = dict(t)
    try:
        punti = json.loads(t.pop("diary_json") or "[]")
    except (TypeError, ValueError):
        punti = []
    # l'apertura: stesso gruppo se c'e', altrimenti l'ultima apertura prima della chiusura
    ap = None
    if t.get("trade_group_id"):
        ap = q("SELECT ts, price, reason, side, qty FROM trades WHERE bot_id=? AND "
               "trade_group_id=? AND realized_pnl IS NULL ORDER BY ts LIMIT 1",
               (bot_id, t["trade_group_id"]), one=True)
    if not ap:
        ap = q("SELECT ts, price, reason, side, qty FROM trades WHERE bot_id=? AND symbol=? "
               "AND realized_pnl IS NULL AND ts<=? ORDER BY ts DESC LIMIT 1",
               (bot_id, t["symbol"], t["ts"]), one=True)
    lato = "long" if t["side"] == "sell" else "short"      # chiude un long vendendo
    return jsonify({
        "id": t["id"], "symbol": t["symbol"], "side": lato,
        "entry_price": ap["price"] if ap else None,
        "opened_at": ap["ts"] if ap else (punti[0]["t"] if punti else None),
        "ingresso": ap["reason"] if ap else None,
        "exit_price": t["price"], "closed_at": t["ts"],
        "qty": (ap["qty"] if ap and ap["qty"] else t["qty"]),
        "realized_pnl": t["realized_pnl"], "motivo": t["reason"],
        "mfe_pct": t.get("mfe_pct"), "mae_pct": t.get("mae_pct"),
        "escursione_tf": t.get("escursione_tf"),
        "punti": [{"t": p_.get("t"), "esc": p_.get("esc"), "px": p_.get("px"),
                   "sl": p_.get("sl"), "reg": p_.get("reg")} for p_ in punti],
    })


@bp.get("/bots/<int:bot_id>/positions")
@login_required
def bot_positions(bot_id):
    """solo le posizioni
    aperte del bot con mark e uPnL."""
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    b = dict(q("SELECT * FROM bots WHERE id=?", (bot_id,), one=True))
    rows = q("SELECT side, qty, entry_price, stop_loss, take_profit, symbol, opened_at, "
             "real_margin, real_leverage, real_liq_price, real_upnl, real_mark, real_ts, "
             "adopted, entry_src, sl_ext, tp_ext "
             "FROM positions WHERE bot_id=? AND qty>0 ORDER BY opened_at", (bot_id,))
    positions = [dict(p) for p in rows]
    equity, _r, _f, live_upnl = _bot_equity(b, positions, {})
    return jsonify({"positions": positions, "equity": equity,
                    "unrealized_pnl": live_upnl,
                    "exposure": round(sum((p["qty"] or 0) * (p["entry_price"] or 0)
                                          for p in positions), 2)})


@bp.get("/bots/<int:bot_id>/analitica/<path:symbol>")
@login_required
def bot_analitica_posizione(bot_id, symbol):
    """Analitica di una posizione aperta: stato, escursione, tesi d'ingresso."""
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    p = q("SELECT * FROM positions WHERE bot_id=? AND symbol=? AND qty>0",
          (bot_id, symbol), one=True)
    if not p:
        return jsonify({"error": "posizione non aperta"}), 404
    p = dict(p)
    try:
        diario = json.loads(p.pop("diary_json") or "[]")
    except (TypeError, ValueError):
        diario = []
    _b = dict(q("SELECT * FROM bots WHERE id=?", (bot_id,), one=True))
    _riga = dict(p)
    _bot_equity(_b, [_riga], {})
    entry = p.get("entry_price") or 0
    sl = p.get("stop_loss") or 0
    verso = 1.0 if p.get("side") == "long" else -1.0
    ultimo = diario[-1] if diario else {}
    px = p.get("real_mark") or ultimo.get("px") or entry
    rischio = abs(entry - sl) if (entry and sl) else 0
    esc_ora = ((px - entry) / entry * 100.0 * verso) if entry else None
    r_mult = (((px - entry) * verso) / rischio) if rischio else None
    dist = lambda liv: (abs(liv - px) / px * 100.0) if (liv and px) else None
    atr_ora = ultimo.get("atr")
    return jsonify({
        "symbol": p["symbol"], "side": p["side"], "qty": p["qty"],
        "entry_price": entry, "stop_loss": sl, "take_profit": p.get("take_profit"),
        "opened_at": p.get("opened_at"),
        "prezzo": _riga.get("mark_price") or px,
        "upnl": _riga.get("upnl"),
        "upnl_pct": _riga.get("upnl_pct"),
        "upnl_pct_margin": _riga.get("upnl_pct_margin"),
        "escursione_ora": round(esc_ora, 3) if esc_ora is not None else None,
        "r_multiple": round(r_mult, 2) if r_mult is not None else None,
        "dist_stop_pct": round(dist(sl), 3) if dist(sl) is not None else None,
        "dist_target_pct": (round(dist(p.get("take_profit")), 3)
                            if dist(p.get("take_profit")) is not None else None),
        "dist_stop_atr": (round(abs(sl - px) / atr_ora, 2)
                          if (sl and atr_ora) else None),
        "mfe_pct": p.get("mfe_pct"), "mae_pct": p.get("mae_pct"),
        "trail_max": p.get("trail_max"),
        "liq_price": p.get("real_liq_price"),
        "indicatori": {k: ultimo.get(k) for k in ("rsi", "adx", "atr", "pctb")},
        "regime_ora": _regime_ora(_b.get("user_id")),
        "regime_ingresso": (diario[0].get("reg") if diario else None),
        "ingresso": _tesi_ingresso(bot_id, p["symbol"], p.get("opened_at")),
        "punti": diario,
    })


def _regime_ora(user_id):
    """Il regime APPLICATO dal Magister, o None se non e' attivo."""
    try:
        from engine.magister import stato_applicato
        return stato_applicato(user_id).get("applied_regime")
    except Exception:
        return None


def _tesi_ingresso(bot_id: int, symbol: str, opened_at):
    """La ragione con cui il bot e' entrato, ripescata dal trade di apertura."""
    try:
        r = q("SELECT reason, ts FROM trades WHERE bot_id=? AND symbol=? "
              "AND realized_pnl IS NULL AND ts<=? ORDER BY ts DESC LIMIT 1",
              (bot_id, symbol, (opened_at or 0) + 120), one=True)
        return {"reason": r["reason"], "ts": r["ts"]} if r else None
    except Exception:
        return None


@bp.get("/bots/<int:bot_id>/decisions/symbols")
@login_required
def bot_decision_symbols(bot_id):
    """simboli distinti di TUTTO lo storico decisioni."""
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    syms = set()
    for r in q("SELECT DISTINCT json_extract(signals_json,'$.symbol') AS s "
               "FROM decisions WHERE bot_id=? AND s IS NOT NULL AND s <> ''",
               (bot_id,)):
        if r["s"]:
            syms.add(str(r["s"]).strip().upper())
    # righe storiche: il simbolo sta nel prefisso "[SYMBOL] ..." della reason
    for r in q("SELECT DISTINCT substr(reason, 2, instr(reason, ']') - 2) AS s "
               "FROM decisions WHERE bot_id=? AND reason LIKE '[%' "
               "AND instr(reason, ']') > 2", (bot_id,)):
        if r["s"] and len(str(r["s"])) <= 20:
            syms.add(str(r["s"]).strip().upper())
    return jsonify(sorted(syms))


@bp.get("/bots/<int:bot_id>/decisions")
@login_required
def bot_decisions(bot_id):
    if not own_bot(bot_id):
        return jsonify({"error": "bot non trovato"}), 404
    before_id = request.args.get("before_id", type=int)
    symbol = (request.args.get("symbol") or "").strip().upper()
    sql = ("SELECT id, ts, signals_json, decision, reason FROM decisions "
           "WHERE bot_id=?")
    args = [bot_id]
    if before_id:
        sql += " AND id < ?"
        args.append(before_id)
    if symbol:
        sql += " AND (json_extract(signals_json,'$.symbol')=? OR reason LIKE ?)"
        args += [symbol, f"[{symbol}]%"]
    sql += " ORDER BY id DESC LIMIT 100"
    rows = q(sql, tuple(args))
    lang = _user_lang()
    out = []
    for r in rows:
        d = dict(r)
        if lang == "en" and d.get("reason"):
            d["reason"] = tr_reason(d["reason"], lang)
        out.append(d)
    return jsonify(out)


def _comparto(uid) -> tuple:
    """(id dei bot da sommare, etichetta)."""
    from engine.risk import _REALM_SQL
    gruppi, g = {"reale": [], "demo": [], "paper": []}, "paper"
    for r in q(f"SELECT b.id, {_REALM_SQL} AS r FROM bots b LEFT JOIN api_keys k "
               "ON k.id=b.api_key_id WHERE b.user_id=?", (uid,)):
        g = "paper" if r["r"] == "paper" else "reale" if r["r"].startswith("mainnet") else "demo"
        gruppi[g].append(r["id"])
    chiesto = request.args.get("comparto")
    if chiesto == "tutti":
        return sum(gruppi.values(), []), "tutti"
    if chiesto in gruppi:
        return gruppi[chiesto], chiesto
    primo = next((nome for nome in gruppi if gruppi[nome]), "reale")
    return gruppi[primo], primo


def _realizzato_oggi(ids) -> float:
    r = q(f"SELECT COALESCE(SUM(realized_pnl),0) AS p FROM trades WHERE bot_id IN {_in(ids)} "
          "AND ts>=?", (now() // 86400 * 86400,), one=True)
    return round(r["p"] or 0.0, 4)


def _in(ids) -> str:
    return "(" + ",".join(str(int(i)) for i in ids) + ")"


@bp.get("/dashboard")
@login_required
def dashboard():
    uid = current_user_id()
    _ids, _comp = _comparto(uid)
    lim = get_limits(uid)
    bots = q("SELECT status, COUNT(*) AS c FROM bots WHERE user_id=? GROUP BY status", (uid,))
    since, bucket = _range_filter()
    _righe = q(f"""SELECT ts/? AS b, bot_id, AVG(equity) AS equity, MIN(ts) AS ts
                  FROM equity_snapshots WHERE user_id=? AND ts > ? AND bot_id IN {_in(_ids)}
                  GROUP BY b, bot_id ORDER BY b""", (bucket, uid, since))
    _per_bucket, _ultimo = {}, {}
    for r in _righe:
        _per_bucket.setdefault(r["b"], {"ts": r["ts"], "bots": {}})
        _per_bucket[r["b"]]["bots"][r["bot_id"]] = r["equity"]
        _per_bucket[r["b"]]["ts"] = min(_per_bucket[r["b"]]["ts"], r["ts"])
    eq = []
    for _b in sorted(_per_bucket):
        _ultimo.update(_per_bucket[_b]["bots"])      # aggiorna solo chi ha parlato
        eq.append({"ts": _per_bucket[_b]["ts"], "total": sum(_ultimo.values())})
    # equity totale = SOMMA delle equity per-bot, calcolate con lo STESSO helper e la
    # STESSA cache prezzi usata dalle card. Una sola fonte di verità: il totale è per
    # costruzione uguale alla somma delle card, non un secondo calcolo separato.
    all_bots = q(f"SELECT * FROM bots WHERE user_id=? AND id IN {_in(_ids)}", (uid,))
    mark_cache = {}
    cap = 0.0
    tot = 0.0
    for r in all_bots:
        b = dict(r)
        cap += b["capital"] or 0
        pos = [dict(p) for p in q("SELECT side, qty, entry_price, symbol FROM positions "
                                  "WHERE bot_id=? AND qty>0", (b["id"],))]
        equity, _, _, _ = _bot_equity(b, pos, mark_cache)
        tot += equity
    return jsonify({
        "total_equity": round(tot, 2),
        "total_capital": round(cap, 2),
        "total_pnl": round(tot - cap, 2),
        "comparto": _comp, "misto": len(_ids) < q("SELECT COUNT(*) AS n FROM bots WHERE user_id=?",
                                                  (uid,), one=True)["n"],
        "daily_realized": _realizzato_oggi(_ids),
        "kill_switch": bool(lim["kill_switch"]),
        "kill_switch_reason": lim["kill_switch_reason"],
        "shock_active": bool(lim["shock_active"]),
        "shock_reason": lim["shock_reason"],
        "shock_snooze_min": _stato_shock(current_user_id())["tregua_min"],
        "bot_counts": {r["status"]: r["c"] for r in bots},
        "equity_curve": eq,
    })


@bp.get("/news")
@login_required
def latest_news():
    """Ultima news macro in cache (recuperata dal Magister). Read-only: non innesca ricerche.
    Vuoto se la feature è off, il provider non è Anthropic, o non c'è ancora un refresh."""
    try:
        from engine import news_feed
        n = news_feed.cached_news(current_user_id())
    except Exception:
        n = None
    return jsonify(n or {})


# ---------- backtest ----------

def _bt_rete(d: dict) -> str | None:
    """Ritorna un errore (stringa) o None."""
    if (d.get("exchange") or "bybit") != "okx":
        d.pop("network", None)
        return None
    from engine.exchanges import valid_networks
    net = (d.get("network") or "").strip()
    if net:
        if net not in valid_networks("okx"):
            return f"rete OKX sconosciuta: {net}"
        return None
    from engine.magister import exchange_dei_bot
    uid = current_user_id()
    _okx = [c for c in exchange_dei_bot(uid) if c["exchange"] == "okx"]
    if _okx:
        net = _okx[0]["network"]
    else:
        _k = q("SELECT network, testnet FROM api_keys WHERE user_id=? AND exchange='okx' "
               "ORDER BY id LIMIT 1", (uid,), one=True)
        net = ((_k["network"] or ("testnet" if _k["testnet"] else "mainnet")) if _k
               else "mainnet")
    d["network"] = net
    return None


def _bt_label(d):
    s = d.get("strategy", "?")
    sym = (d.get("symbol") or "BTCUSDT").upper()
    _ex = (d.get("exchange") or "bybit").upper()
    _net = f" {d['network']}" if d.get("network") else ""
    return f"{s} · {sym} · {d.get('days', 30)}g · {_ex}{_net}"


@bp.post("/backtest")
@login_required
def backtest():
    """Lancia un backtest come JOB in background. Ritorna subito il job_id.
    Il risultato si recupera via GET /jobs/<id> quando lo stato è 'done'."""
    from engine.jobs import enqueue
    d = (request.get_json(silent=True) or {})
    if d.get("strategy") not in REGISTRY:
        return jsonify({"error": "strategia sconosciuta"}), 400
    _e = _bt_rete(d)
    if _e:
        return jsonify({"error": _e}), 400
    d["max_position_pct"] = get_limits(current_user_id())["max_position_pct"]
    jid = enqueue(current_user_id(), "backtest", "Backtest · " + _bt_label(d), d)
    return jsonify({"job_id": jid, "status": "queued"})


@bp.post("/walkforward")
@login_required
def walkforward():
    """Lancia una walk-forward come JOB in background. Ritorna subito il job_id."""
    from engine.jobs import enqueue
    d = (request.get_json(silent=True) or {})
    if d.get("strategy") not in REGISTRY:
        return jsonify({"error": "strategia sconosciuta"}), 400
    _e = _bt_rete(d)
    if _e:
        return jsonify({"error": _e}), 400
    d["max_position_pct"] = get_limits(current_user_id())["max_position_pct"]
    jid = enqueue(current_user_id(), "walkforward", "Walk-Forward · " + _bt_label(d), d)
    return jsonify({"job_id": jid, "status": "queued"})


@bp.post("/walkforward_full")
@login_required
def walkforward_full():
    """Lancia la walk-forward COMPLETA (con ri-ottimizzazione) come job in background."""
    from engine.jobs import enqueue
    from engine.walkforward_full import OPT_GRID
    d = (request.get_json(silent=True) or {})
    if d.get("strategy") not in REGISTRY:
        return jsonify({"error": "strategia sconosciuta"}), 400
    if d.get("strategy") not in OPT_GRID:
        return jsonify({"error": "questa strategia non ha parametri ottimizzabili "
                        "(es. grid). Usa la walk-forward semplice."}), 400
    _e = _bt_rete(d)
    if _e:
        return jsonify({"error": _e}), 400
    is_auto = (d.get("symbol") or "").upper() == "AUTO"
    n_auto = max(1, min(int(d.get("universe_size", 30) or 30), 60))
    label = (f"Walk-Forward AUTO · {d.get('strategy') or '?'} · top {n_auto} per liquidità") \
        if is_auto else ("Walk-Forward COMPLETA · " + _bt_label(d))
    d["max_position_pct"] = get_limits(current_user_id())["max_position_pct"]
    jid = enqueue(current_user_id(), "walkforward_full", label, d)
    return jsonify({"job_id": jid, "status": "queued"})


# ---------- job system (per-tenant) ----------

@bp.get("/jobs")
@login_required
def jobs_list():
    from engine.jobs import list_jobs
    return jsonify(list_jobs(current_user_id()))


@bp.get("/jobs/<int:job_id>")
@login_required
def jobs_get(job_id):
    from engine.jobs import get_job
    j = get_job(current_user_id(), job_id)
    if not j:
        return jsonify({"error": "job non trovato"}), 404
    return jsonify(j)


@bp.get("/jobs/unseen")
@login_required
def jobs_unseen():
    """Conteggio per il campanello: job finiti non ancora visti."""
    from engine.jobs import unseen_count
    return jsonify({"unseen": unseen_count(current_user_id())})


@bp.post("/jobs/seen")
@login_required
def jobs_seen():
    """Segna come visti i job finiti (tutti, o uno specifico via ?id=)."""
    from engine.jobs import mark_seen
    jid = request.args.get("id", type=int)
    mark_seen(current_user_id(), jid)
    return jsonify({"ok": True})


@bp.post("/jobs/<int:job_id>/cancel")
@login_required
def jobs_cancel(job_id):
    from engine.jobs import cancel_job
    ok = cancel_job(current_user_id(), job_id)
    return jsonify({"ok": ok})


# ---------- stato sincronizzazioni ----------

@bp.get("/status")
@login_required
def sync_status():
    from engine import health, ws_feed
    from engine import okx_private_ws as _okx_ws
    from config import Config
    uid = current_user_id()
    snap = health.snapshot()
    hist = health.history()
    bots = q("SELECT id, name, status, last_heartbeat FROM bots WHERE user_id=?", (uid,))
    running = [b for b in bots if b["status"] == "running"]
    stale = [{"id": b["id"], "name": b["name"], "age_s": now() - b["last_heartbeat"]}
             for b in running
             if b["last_heartbeat"] and now() - b["last_heartbeat"] > 120]
    us = q("SELECT tg_bot_token_enc, cryptopanic_token_enc FROM user_settings WHERE user_id=?",
           (uid,), one=True)
    return jsonify({
        "bybit_rest": snap.get("bybit_rest"),
        "bybit_ws": {"enabled": Config.WS_ENABLED,
                     "feeds": ws_feed.feeds_status(),
                     **(snap.get("bybit_ws") or {})},
        "okx_ws_priv": {"enabled": _okx_ws.enabled(),
                        "channels": _okx_ws.channels_status(),
                        **(snap.get("okx_ws_priv") or {})},
        "llm": {**_user_llm_status(uid), **(snap.get("llm") or {})},
        "sentiment": snap.get("sentiment"),
        "telegram": {"configured": bool(us and us["tg_bot_token_enc"]),
                     **(snap.get("telegram") or {})},
        "bots_running": len(running),
        "bots_total": len(bots),
        "stale_bots": stale,
        "history": hist,
        "ts": now(),
    })


# ---------- export CSV ----------

def _csv_escape(v):
    s = "" if v is None else str(v)
    if any(ch in s for ch in (",", '"', "\n")):
        s = '"' + s.replace('"', '""') + '"'
    return s


@bp.get("/bots/<int:bot_id>/export")
@login_required
def export_bot(bot_id):
    from flask import Response
    import datetime as _dt
    bot = q("SELECT * FROM bots WHERE id=? AND user_id=?",
            (bot_id, current_user_id()), one=True)
    if not bot:
        return jsonify({"error": "bot non trovato"}), 404
    what = request.args.get("what", "trades")
    iso = lambda ts: _dt.datetime.utcfromtimestamp(ts).isoformat() + "Z" if ts else ""
    lines = [f"# TRADEWBOT export — bot: {bot['name']}",
             f"# strategia: {bot['strategy']} | mercato: {bot['market']} | leva: {bot['leverage']}x "
             f"| mode: {bot['mode']} | symbol: {bot['symbol_mode'] or 'manual'}/{bot['symbol']}",
             f"# params: {bot['params_json']}",
             f"# capitale: {bot['capital']} | generato: {iso(now())}"]
    if what == "decisions":
        rows = q("SELECT ts, decision, reason FROM decisions WHERE bot_id=? ORDER BY id",
                 (bot_id,))
        lines.append("ts_utc,decision,reason")
        for r in rows:
            lines.append(",".join(_csv_escape(x) for x in (iso(r["ts"]), r["decision"],
                                                           r["reason"])))
        fname = f"tradewbot-{bot['name']}-decisions.csv"
    else:
        rows = q("SELECT * FROM trades WHERE bot_id=? ORDER BY id", (bot_id,))
        lines.append("ts_utc,symbol,side,qty,price,realized_pnl,fee,order_id,reason,llm_note")
        for r in rows:
            lines.append(",".join(_csv_escape(x) for x in (
                iso(r["ts"]), r["symbol"], r["side"], r["qty"], r["price"],
                r["realized_pnl"], r["fee"], r["exchange_order_id"], r["reason"],
                r["llm_note"])))
        fname = f"tradewbot-{bot['name']}-trades.csv"
    return Response("\n".join(lines) + "\n", mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---------- statistiche ----------

@bp.get("/statistics")
@login_required
def statistics():
    """Metriche aggregate e per-bot, serie mensili e giornaliere, calcolate dai
    trade chiusi (realized_pnl non nullo). Tutto filtrato per utente."""
    uid = current_user_id()
    bots = q("SELECT id, name, strategy, mode FROM bots WHERE user_id=?", (uid,))
    _ids, _comp = _comparto(uid)

    def commissioni(filtro, args):
        # ingresso e uscita stanno su due righe: si sommano tutte, non solo le chiusure
        r = q(f"SELECT COALESCE(SUM(fee),0) AS f FROM trades WHERE {filtro}", tuple(args), one=True)
        return round(r["f"] or 0.0, 2)

    def metrics(where_bot=None):
        cond = "user_id=? AND realized_pnl IS NOT NULL AND realized_pnl <> 0"
        args = [uid]
        if where_bot is not None:
            cond += " AND bot_id=?"
            args.append(where_bot)
        else:
            cond += f" AND bot_id IN {_in(_ids)}"
        rows = q(f"""SELECT realized_pnl AS p, fee, ts FROM trades WHERE {cond}""", tuple(args))
        if not rows:
            return {"closed": 0, "wins": 0, "losses": 0, "win_rate": None,
                    "net_pnl": 0.0, "gross_profit": 0.0, "gross_loss": 0.0,
                    "profit_factor": None, "fees": 0.0, "best": 0.0, "worst": 0.0,
                    "avg_win": None, "avg_loss": None}
        wins = [r["p"] for r in rows if r["p"] > 0]
        losses = [r["p"] for r in rows if r["p"] < 0]
        gp, gl = sum(wins), -sum(losses)
        return {
            "closed": len(rows), "wins": len(wins), "losses": len(losses),
            "win_rate": round(len(wins) / len(rows) * 100, 1) if rows else None,
            "net_pnl": round(sum(r["p"] for r in rows), 2),
            "gross_profit": round(gp, 2), "gross_loss": round(gl, 2),
            "profit_factor": round(gp / gl, 2) if gl > 0 else None,
            "fees": commissioni("bot_id=?", [where_bot]) if where_bot is not None
                    else commissioni(f"user_id=? AND bot_id IN {_in(_ids)}", [uid]),
            "best": round(max(r["p"] for r in rows), 2),
            "worst": round(min(r["p"] for r in rows), 2),
            "avg_win": round(gp / len(wins), 2) if wins else None,
            "avg_loss": round(-gl / len(losses), 2) if losses else None,
        }

    def series(fmt, where_bot=None):
        cond = "t.user_id=? AND t.realized_pnl IS NOT NULL AND t.realized_pnl <> 0"
        args = [uid]
        if where_bot is not None:
            cond += " AND t.bot_id=?"
            args.append(where_bot)
        else:
            cond += f" AND t.bot_id IN {_in(_ids)}"
        rows = q(f"""SELECT strftime('{fmt}', t.ts, 'unixepoch') AS period,
                       ROUND(SUM(t.realized_pnl),2) AS pnl,
                       ROUND(SUM(CASE WHEN t.realized_pnl>0 THEN t.realized_pnl ELSE 0 END),2) AS gross_profit,
                       ROUND(SUM(CASE WHEN t.realized_pnl<0 THEN t.realized_pnl ELSE 0 END),2) AS gross_loss,
                       ROUND(SUM(t.qty * t.price / COALESCE(NULLIF(b.leverage,0),1)),2) AS margin_used,
                       SUM(CASE WHEN t.realized_pnl>0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN t.realized_pnl<0 THEN 1 ELSE 0 END) AS losses,
                       COUNT(*) AS trades
                     FROM trades t JOIN bots b ON b.id = t.bot_id
                     WHERE {cond}
                     GROUP BY period ORDER BY period""", tuple(args))
        return [dict(r) for r in rows]

    def by_symbol():
        # PnL realizzato aggregato per simbolo (su tutti i bot dell'utente), dai trade
        # chiusi. Serve a capire quali coppie rendono e quali fanno perdere nel complesso.
        rows = q(f"""SELECT symbol,
                       ROUND(SUM(realized_pnl),2) AS net_pnl,
                       SUM(CASE WHEN realized_pnl>0 THEN 1 ELSE 0 END) AS wins,
                       SUM(CASE WHEN realized_pnl<0 THEN 1 ELSE 0 END) AS losses,
                       COUNT(*) AS closed
                     FROM trades
                     WHERE user_id=? AND realized_pnl IS NOT NULL AND realized_pnl <> 0
                       AND bot_id IN {_in(_ids)}
                       AND symbol IS NOT NULL
                     GROUP BY symbol""", (uid,))
        out = []
        for r in rows:
            d = dict(r)
            d["fees"] = commissioni(f"user_id=? AND symbol=? AND bot_id IN {_in(_ids)}",
                                    [uid, d["symbol"]])
            tot = (d["wins"] or 0) + (d["losses"] or 0)
            d["win_rate"] = round((d["wins"] or 0) / tot * 100, 1) if tot else None
            out.append(d)
        # ordino per PnL netto decrescente: in cima i migliori, in fondo i peggiori
        out.sort(key=lambda x: x["net_pnl"], reverse=True)
        return out

    per_bot = []
    for b in bots:
        m = metrics(b["id"])
        per_bot.append({**dict(b), **m,
                        "monthly": series('%Y-%m', b["id"]),
                        "daily": series('%Y-%m-%d', b["id"])})

    return jsonify({
        "overall": metrics(),
        "comparto": _comp, "misto": len(_ids) < len(bots),
        "senza_pnl": q(f"SELECT COUNT(*) AS n FROM trades WHERE bot_id IN {_in(_ids)} AND "
                       "realized_pnl IS NULL AND reason LIKE 'chiusa sull%'", one=True)["n"],
        "monthly": series('%Y-%m'),
        "daily": series('%Y-%m-%d'),
        "per_bot": per_bot,
        "by_symbol": by_symbol(),
        "generated": now(),
    })


@bp.get("/statistics/recent_trades")
@login_required
def statistics_recent_trades():
    """Ogni trade:"""
    uid = current_user_id()
    try:
        hours = int(request.args.get("hours", 12))
    except (TypeError, ValueError):
        hours = 12
    hours = max(1, min(48, hours))
    since = now() - hours * 3600
    bots = q("SELECT id, name, strategy FROM bots WHERE user_id=? ORDER BY id", (uid,))
    rows = q("""SELECT bot_id, symbol, side, ROUND(realized_pnl,4) AS pnl,
                       CASE WHEN ts > 100000000000 THEN ts/1000 ELSE ts END AS ts
                FROM trades
                WHERE user_id=? AND realized_pnl IS NOT NULL AND realized_pnl <> 0
                  AND (CASE WHEN ts > 100000000000 THEN ts/1000 ELSE ts END) >= ?
                ORDER BY ts""", (uid, since))
    by_bot = {}
    for r in rows:
        by_bot.setdefault(r["bot_id"], []).append(
            {"symbol": r["symbol"], "side": r["side"],
             "pnl": r["pnl"], "ts": r["ts"]})
    out = []
    for b in bots:
        tr = by_bot.get(b["id"], [])
        if not tr:
            continue   # solo bot con attività nella finestra
        out.append({"id": b["id"], "name": b["name"], "strategy": b["strategy"],
                    "trades": tr,
                    "net": round(sum(t["pnl"] for t in tr), 2)})
    return jsonify({"hours": hours, "bots": out,
                    "server_now": now()})


@bp.get("/statistics/export")
@login_required
def statistics_export():
    """Export CSV di una serie statistica. what = monthly | daily ; bot_id opzionale."""
    from flask import Response
    uid = current_user_id()
    what = request.args.get("what", "monthly")
    fmt = '%Y-%m-%d' if what == "daily" else '%Y-%m'
    bid = request.args.get("bot_id", type=int)
    cond = "user_id=? AND realized_pnl IS NOT NULL AND realized_pnl <> 0"
    args = [uid]
    label = "tutti-i-bot"
    if bid:
        b = q("SELECT name FROM bots WHERE id=? AND user_id=?", (bid, uid), one=True)
        if not b:
            return jsonify({"error": "bot non trovato"}), 404
        cond += " AND bot_id=?"
        args.append(bid)
        label = b["name"]
    rows = q(f"""SELECT strftime('{fmt}', ts, 'unixepoch') AS period,
                   ROUND(SUM(realized_pnl),2) AS pnl,
                   SUM(CASE WHEN realized_pnl>0 THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN realized_pnl<0 THEN 1 ELSE 0 END) AS losses,
                   COUNT(*) AS trades, ROUND(SUM(fee),4) AS fees
                 FROM trades WHERE {cond}
                 GROUP BY period ORDER BY period""", tuple(args))
    lines = [f"# TRADEWBOT statistiche {what} — {label}",
             "periodo,pnl_netto,vincenti,perdenti,trade_totali,commissioni"]
    for r in rows:
        lines.append(",".join(str(x) for x in (r["period"], r["pnl"], r["wins"],
                                                r["losses"], r["trades"], r["fees"])))
    fname = f"tradewbot-stats-{what}-{label}.csv"
    return Response("\n".join(lines) + "\n", mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---------- Magister ----------

@bp.get("/magister/log")
@login_required
def magister_log():
    """Log delle decisioni di Magister per l'utente (ultimi 100)."""
    uid = current_user_id()
    rows = q("SELECT ts, regime, action, bot_name, detail, llm_used, preset FROM magister_log "
             "WHERE user_id=? ORDER BY ts DESC LIMIT 100", (uid,))
    lang = _user_lang()
    out = []
    for r in rows:
        d = dict(r)
        if lang == "en" and d.get("detail"):
            d["detail"] = tr_reason(d["detail"], lang)
        out.append(d)
    return jsonify(out)


@bp.get("/adx-panel")
@login_required
def adx_panel():
    """15m (finestra del Magister) e 4h su BTC/ETH,
    dalle candele vere."""
    from engine.magister import serie_adx
    from config import Config
    uid = current_user_id()
    from engine.magister import exchange_dei_bot
    scelte = exchange_dei_bot(uid)
    voluto = request.args.get("ref") or ""
    sel = next((c for c in scelte if c["ref"] == voluto), scelte[0] if scelte else None)
    if sel:
        out = serie_adx(uid, Config.BYBIT_TESTNET, sel["exchange"], sel["network"])
        out["ref"] = sel["ref"]
    else:           # nessun bot con chiave: si mostra il riferimento del regime
        out = serie_adx(uid, Config.BYBIT_TESTNET)
        out["ref"] = None
    out["scelte"] = scelte
    out["soglia_15m"] = 25          # `_quant_regime`: trend da ADX >= 25
    out["soglia_4h"] = 25           # stessa convenzione: sotto 25 niente trend solido
    return jsonify(out)


@bp.post("/magister/recap/<kind>")
@login_required
def magister_recap_ora(kind):
    if kind not in ("daily", "weekly"):
        return jsonify({"error": "tipo di riepilogo non valido"}), 400
    from engine import recap
    try:
        testo = recap.invia(current_user_id(), kind)
    except Exception as e:
        return jsonify({"error": f"riepilogo non costruito: {str(e)[:150]}"}), 500
    return jsonify({"ok": True, "text": testo})


@bp.get("/magister/recap")
@login_required
def magister_recap_storia():
    rows = q("SELECT ts, kind, text FROM recaps WHERE user_id=? ORDER BY ts DESC LIMIT 20",
             (current_user_id(),)) or []
    return jsonify([dict(r) for r in rows])


@bp.get("/magister/livelli")
@login_required
def magister_livelli():
    """volume profile (7 o 30 giorni, candele
    dell'exchange dell'utente) e ordini in attesa vicino al prezzo sommati da OKX globale,
    Bybit e Binance (book pubblici, cache 60 s)."""
    from engine import livelli_btc as _lb
    uid = current_user_id()
    try:
        giorni = 30 if int(request.args.get("giorni", 7)) >= 30 else 7
    except (TypeError, ValueError):
        giorni = 7
    out = {"giorni": giorni, "profilo": None, "muri": None, "exchange": {}}
    try:
        out["profilo"] = _lb.profilo_btc(uid, giorni)
    except Exception as e:
        import logging
        logging.getLogger("livelli_btc").warning("profilo: %s", str(e)[:120])
    try:
        b = _lb.book_aggregato()
        out.update({"muri": b.get("muri"), "exchange": b.get("exchange") or {}, "ts": b.get("ts")})
    except Exception as e:
        import logging
        logging.getLogger("livelli_btc").warning("book: %s", str(e)[:120])
    return jsonify(out)


@bp.get("/magister/flusso")
@login_required
def magister_flusso():
    """per ogni alt del paniere, volume delle
    ultime 4 ore rispetto alle 24 precedenti, confrontato col resto del mercato, e prezzo
    nelle stesse ore."""
    from engine import ampiezza_alt as _aa
    from engine.magister import _riferimento_macro
    uid = current_user_id()
    out = {"righe": [], "ts": None, "ore": _aa.FLUSSO_ORE, "base": _aa.FLUSSO_BASE,
           "indice_min": None}
    try:
        ex, net = _riferimento_macro(uid)[:2]
        d = _aa.valore(uid, ex, net)
    except Exception:
        d = None
    if d:
        out.update({"righe": d.get("flusso") or [], "ts": d.get("ts"),
                    "indice_min": _aa.minuti_indice(d)})
    return jsonify(out)


@bp.get("/magister/bussola")
@login_required
def magister_bussola():
    from engine import ampiezza_alt as _aa
    from engine.magister import _riferimento_macro
    uid = current_user_id()
    cfg = q("SELECT magister_enabled, magister_bussola, magister_bussola_adx FROM user_settings "
            "WHERE user_id=?", (uid,), one=True)
    soglia = float((cfg["magister_bussola_adx"] if cfg else 25) or 25)
    out = {"attiva": bool(cfg and cfg["magister_enabled"] and cfg["magister_bussola"]),
           "magister": bool(cfg and cfg["magister_enabled"]), "soglia": soglia,
           "stato": "nd", "bussola": None, "pct": None, "prossimo_min": None,
           "indice_min": None}
    try:
        ex, net = _riferimento_macro(uid)[:2]
        d = _aa.valore(uid, ex, net)
    except Exception:
        d = None
    if d:
        b = d.get("bussola")
        out.update({"pct": round(d["pct"], 1), "prossimo_min": _aa.minuti_al_ricalcolo(d),
                    "bussola": b})
        if b:
            out["indice_min"] = _aa.minuti_indice(d)
            out["su"] = _aa.in_salita(b, soglia)
            out["stato"] = _aa.fase_indice(d, soglia, _aa.soglia_surriscaldate(uid))
    return jsonify(out)


@bp.get("/magister/momento")
@login_required
def magister_momento():
    """Solo da guardare."""
    from engine import ampiezza_alt as _aa
    from engine import momento as _mo
    from engine.magister import _riferimento_macro
    from engine.manager import params_bot
    from engine.orario import completo
    uid = current_user_id()
    cfg = q("SELECT magister_enabled, magister_bussola, magister_bussola_adx FROM user_settings "
            "WHERE user_id=?", (uid,), one=True)
    soglia = float((cfg["magister_bussola_adx"] if cfg else 25) or 25)
    attivo = bool(cfg and cfg["magister_enabled"] and cfg["magister_bussola"])
    indice, fase, pct, agg = "nd", "nd", None, None
    try:
        ex, net = _riferimento_macro(uid)[:2]
        d = _aa.valore(uid, ex, net)
        if d:
            pct = d.get("pct")
            agg = _aa.minuti_indice(d)
            if d.get("bussola"):
                indice = _aa.stato_indice(d, soglia, _aa.soglia_surriscaldate(uid))
                fase = _aa.fase_indice(d, soglia, _aa.soglia_surriscaldate(uid))
    except Exception:
        pass
    try:
        btc = _mo.btc_4h(uid)
    except Exception:
        btc = None
    lim = q("SELECT shock_guard, shock_active FROM risk_limits WHERE user_id=?", (uid,), one=True)
    shock = bool(lim and int(lim["shock_guard"] or 0) == 1 and int(lim["shock_active"] or 0) == 1)
    from engine import eventi as _ev, cancello as _ca
    vt = q("SELECT magister_enabled, magister_eventi, magister_cancello FROM user_settings WHERE user_id=?",
           (uid,), one=True)
    mag = bool(vt and vt["magister_enabled"])
    try:
        evento = bool(mag and vt["magister_eventi"] and _ev.finestra(_ev.leggi()["eventi"], _time.time()))
    except Exception:
        evento = False
    try:
        _cs = _ca.leggi()["cancello"]
        if not _ca.valido(_cs, _time.time()):
            _cs = None
    except Exception:
        _cs = None
    from engine import storico as _st
    try:
        sto = _st.leggi(uid)
    except Exception:
        sto = {"dati": None, "ts": None, "in_corso": False, "errore": "storico non leggibile"}
    ctx = {"indice": indice, "fase": fase, "indice_attivo": attivo, "pct": pct, "shock": shock,
           "letture": _st.letture(sto["dati"]),
           "ema50": btc and btc.get("ema50"), "evento": evento,
           "cancello": _cs["stato"] if _cs else None, "cancello_attivo": bool(mag and vt["magister_cancello"])}
    bot = []
    for r in q("SELECT name, strategy, params_json, magister_paused FROM bots WHERE user_id=? "
               "AND status='running' ORDER BY name", (uid,)):
        try:
            st = _mo.stato_bot(r["strategy"], params_bot(r["strategy"], r["params_json"]),
                               bool(r["magister_paused"]), ctx)
        except Exception:
            continue
        bot.append(dict(st, nome=_mo.nome_breve(r["name"]), strategia=r["strategy"]))
    _tutti = all(b["stato"] == "fermo" and "cancello" in b["motivi"] or "Magister" in b["motivi"]
                 for b in bot)
    blocco = ("evento" if evento else "cancello" if (ctx["cancello_attivo"] and ctx["cancello"] == 0
                                                     and _tutti) else None)
    dsto = sto["dati"] or {}
    return jsonify({"momento": _mo.classifica(fase, btc and btc["stato"], sto["dati"]), "blocco": blocco,
                    "storico": {"n": dsto.get("n", 0), "giorni": _st.FINESTRA_GIORNI,
                                "calcolato": completo(sto["ts"])[:5] if sto["ts"] else None,
                                "in_corso": sto["in_corso"], "errore": sto["errore"],
                                "prossimo_giorni": _st.giorni_al_ricalcolo(_time.time())},
                    "indice": fase, "btc": btc, "soglia_btc": _mo.SOGLIA_BTC, "bot": bot,
                    "agg_min": agg})


@bp.get("/magister/eventi")
@login_required
def magister_eventi():
    """    Legge l'ultimo dato pronto; se e' vecchio la rilettura parte in background."""
    from engine import eventi as _ev
    uid = current_user_id()
    cfg = q("SELECT magister_enabled, magister_eventi FROM user_settings WHERE user_id=?", (uid,), one=True)
    d = _ev.leggi()
    adesso = _time.time()
    fin = _ev.finestra(d["eventi"], adesso)
    return jsonify({"attivo": bool(cfg and cfg["magister_enabled"] and cfg["magister_eventi"]),
                    "magister": bool(cfg and cfg["magister_enabled"]),
                    "eventi": [dict(e, ora=_ev.ora_it(e["ts"]), giorno=_giorno_it(e["ts"]))
                               for e in _ev.prossimi(d["eventi"], adesso)],
                    "finestra": dict(fin, fine_ora=_ev.ora_it(fin["fine"])) if fin else None,
                    "prima_min": _ev.PRIMA_MIN, "dopo_min": _ev.DOPO_MIN,
                    "letto": int(d["ts"]) or None, "errore": d["errore"],
                    "agg_min": _ev.minuti_aggiornamento(d, adesso)})


@bp.get("/magister/cancello")
@login_required
def magister_cancello():
    """    Legge l'ultimo stato pronto; se e' di ieri il ricalcolo parte in background."""
    from engine import cancello as _ca
    from engine.orario import completo
    uid = current_user_id()
    cfg = q("SELECT magister_enabled, magister_cancello FROM user_settings WHERE user_id=?", (uid,), one=True)
    d = _ca.leggi()
    c = d["cancello"]
    out = {"attivo": bool(cfg and cfg["magister_enabled"] and cfg["magister_cancello"]),
           "magister": bool(cfg and cfg["magister_enabled"]),
           "letto": int(d["ts"]) or None, "errore": d["errore"], "in_corso": d["in_corso"],
           "agg_min": _ca.minuti_aggiornamento(d, _time.time()),
           "n_rottura": _ca.N_ROTTURA, "n_chiusura": _ca.N_CHIUSURA}
    out["vecchio"] = bool(c) and not _ca.valido(c, _time.time())
    if c:
        _cambio = completo((c["dal"] + 1) * _ca.Q / 1000)
        out.update(stato=c["stato"], sopra=c["sopra"], sotto=c["sotto"], chiude=c["chiude"],
                   fase_alt=c.get("fase_chiusura"),
                   dal=_cambio[:5] + " " + _cambio[12:17])
    return jsonify(out)


def _giorno_it(ts: float) -> str:
    """'oggi', 'domani' o il giorno della settimana, in ora italiana."""
    from engine.orario import completo
    giorni = ["lun", "mar", "mer", "gio", "ven", "sab", "dom"]
    d = completo(ts)[:10]; oggi = completo(_time.time())[:10]; dom = completo(_time.time() + 86400)[:10]
    if d == oggi:
        return "oggi"
    if d == dom:
        return "domani"
    g, m, a = (int(x) for x in d.split("/"))
    import datetime as _dt
    return giorni[_dt.date(a, m, g).weekday()]


@bp.get("/magister/status")
@login_required
def magister_status():
    """Stato corrente che Magister vede: regime macro, indicatori chiave, lettura
    sintetica del mercato. Non richiede LLM (è la parte quantitativa)."""
    from engine.magister import (_macro_regime, REGIME_LABELS, MACRO_SYMBOLS,
                                 magister_active, stato_applicato)
    from config import Config
    uid = current_user_id()
    use_testnet = Config.BYBIT_TESTNET
    try:
        regime, snaps = _macro_regime(use_testnet, uid)
    except Exception:
        regime, snaps = "unknown", {}
    from engine.magister import _riferimento_macro
    _mx, _mn, _md, _msym = _riferimento_macro(uid)
    # quanti bot dell'utente sono gestiti / in pausa da Magister
    paused = q("SELECT COUNT(*) n FROM bots WHERE user_id=? AND magister_paused=1", (uid,), one=True)["n"]
    running = q("SELECT COUNT(*) n FROM bots WHERE user_id=? AND status='running'", (uid,), one=True)["n"]
    notes = {
        "trend": "Il mercato si muove in modo direzionale: le strategie che seguono il trend "
                 "(trend, scalper) lavorano col vento in poppa; mean reversion e grid rischiano "
                 "di andare controcorrente.",
        "range": "Il mercato lateralizza senza direzione chiara: mean reversion e grid trovano "
                 "il loro terreno; lo scalper tende a sprecare operazioni (e commissioni) sul rumore.",
        "high_vol": "Alta volatilità: movimenti ampi e veloci. Il trend following può cavalcare gli "
                    "strappi, ma scalper e mean reversion sono esposti a falsi segnali e stop frequenti.",
        "low_vol": "Bassa volatilità, mercato piatto e compresso: poche occasioni reali. Lo scalper "
                   "soprattutto fatica a coprire le commissioni; meglio attendere espansione.",
        "unknown": "Dati di mercato non disponibili al momento: Magister attende prima di agire.",
    }
    _app = stato_applicato(uid)
    _app_lbl = (tr_meta(REGIME_LABELS.get(_app["applied_regime"], _app["applied_regime"]),
                        _user_lang()) if _app["applied_regime"] else None)
    _cand_lbl = (tr_meta(REGIME_LABELS.get(_app["candidate_regime"], _app["candidate_regime"]),
                         _user_lang()) if _app["candidate_regime"] else None)
    try:
        from engine import ampiezza_alt as _aa
        _alt = _aa.valore(uid, _mx, _mn)
        _rs_ix = q("SELECT magister_bussola_adx FROM user_settings WHERE user_id=?", (uid,), one=True)
        _soglia_ix = float((_rs_ix["magister_bussola_adx"] if _rs_ix else 25) or 25)
        _alt_out = ({"pct": round(_alt["pct"], 1), "n": _alt["n"],
                     "btc_7g": round(_alt["btc_7g"], 2),
                     "prossimo_min": _aa.minuti_al_ricalcolo(_alt),
                     "indice_min": (_aa.minuti_indice(_alt) if _alt.get("bussola")
                                    else None),
                     "quota_min": _aa.minuti_indice(_alt),
                     "bussola": _alt.get("bussola"),
                     "stato": _aa.fase_indice(_alt, _soglia_ix, _aa.soglia_surriscaldate(uid))}
                    if _alt else None)
    except Exception:
        _alt_out = None
    return jsonify({
        "alt": _alt_out,
        "regime": regime,
        "regime_label": tr_meta(REGIME_LABELS.get(regime, regime), _user_lang()),
        "note": tr_meta(notes.get(regime, ""), _user_lang()),
        "snapshots": snaps,
        "macro_symbols": MACRO_SYMBOLS,
        "macro_exchange": _mx, "macro_network": _mn,
        "macro_symbols_ex": [x[1] for x in _msym],
        "active": magister_active(uid),
        "managed_running": running,
        "paused_by_magister": paused,
        "llm_configured": _user_llm_status(uid)["configured"],
        "applied_regime": _app["applied_regime"],
        "applied_regime_label": _app_lbl,
        "applied_source": _app["applied_source"],
        "candidate_regime_label": _cand_lbl,
        "confirming": _app["confirming"],
        "confirm_count": _app["confirm_count"],
        "confirm_cycles": _app["confirm_cycles"],
        "confirm_seconds_left": _app["confirm_seconds_left"],
        "in_sync": (not _app["applied_regime"]) or _app["applied_regime"] == regime,
    })
