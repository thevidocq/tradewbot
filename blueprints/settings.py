"""Impostazioni per-utente: Telegram (token cifrato), CryptoPanic, preview sentiment."""
from flask import Blueprint, request, jsonify
from db import q, now
from security import login_required, current_user_id, encrypt, decrypt
from config import Config

bp = Blueprint("settings", __name__, url_prefix="/api/settings")


def _ensure_row(uid: int):
    q("INSERT OR IGNORE INTO user_settings (user_id, updated_at) VALUES (?,?)",
      (uid, now()), commit=True)


@bp.get("")
@login_required
def get_settings():
    uid = current_user_id()
    _ensure_row(uid)
    s = dict(q("SELECT * FROM user_settings WHERE user_id=?", (uid,), one=True))
    # i segreti non escono mai: solo flag di presenza
    out = {
        "tg_configured": bool(s["tg_bot_token_enc"]),
        "tg_chat_id": s["tg_chat_id"],
        "tg_notify_trades": bool(s["tg_notify_trades"]),
        "tg_notify_kill": bool(s["tg_notify_kill"]),
        "tg_notify_errors": bool(s["tg_notify_errors"]),
        "tg_notify_magister": bool(s["tg_notify_magister"]),
        "cryptopanic_configured": bool(s["cryptopanic_token_enc"]),
        "magister_enabled": bool(s["magister_enabled"]),
        "magister_mode": s["magister_mode"] or "advisor",
        "magister_recalibrate": bool(s["magister_recalibrate"]),
        "lang": s["lang"] or "it",
        "onboarding_done": bool(s["onboarding_done"]),
        "magister_interval": int(s["magister_interval"] or 180),
        "magister_confirm_min": int(s["magister_confirm_min"] or 60),

        # LLM per-utente: la api_key non esce mai (solo flag di presenza)
        "llm_provider": s["llm_provider"] or "",
        "llm_base_url": s["llm_base_url"] or "",
        "llm_model": s["llm_model"] or "",
        "llm_timeout": int(s["llm_timeout"] or 60),
        "llm_temperature": float(s["llm_temperature"] or 0),
        "llm_key_configured": bool(s["llm_api_key_enc"]),
        "llm_configured": bool(s["llm_base_url"] and s["llm_model"]),
        # News per-utente
        "news_enabled": bool(s["news_enabled"]),
        "news_interval": int(s["news_interval"] or 3600),
        "news_max_searches": int(s["news_max_searches"] or 3),
    }
    try:
        out.update({"recap_daily": bool(s["recap_daily"]), "recap_weekly": bool(s["recap_weekly"])})
    except (IndexError, KeyError, TypeError, ValueError):
        out.update({"recap_daily": False, "recap_weekly": False})
    try:
        out.update({"magister_bussola": bool(s["magister_bussola"]),
                    "magister_bussola_adx": float(s["magister_bussola_adx"] or 25)})
    except (IndexError, KeyError, TypeError, ValueError):
        out.update({"magister_bussola": False, "magister_bussola_adx": 25.0})
    try:
        out["magister_eventi"] = bool(s["magister_eventi"])
    except (IndexError, KeyError, TypeError, ValueError):
        out["magister_eventi"] = False
    try:
        out["magister_cancello"] = bool(s["magister_cancello"])
    except (IndexError, KeyError, TypeError, ValueError):
        out["magister_cancello"] = False
    try:
        out.update({
            "jev_mode": s["jev_mode"] or "",
            "jev_model": s["jev_model"] or "jev-latest",
            "jev_min_prob": float(s["jev_min_prob"] if s["jev_min_prob"] is not None else 0.5),
            "jev_timeout": int(s["jev_timeout"] or 5),
            "jev_key_configured": bool(s["jev_api_key_enc"]),
        })
    except (IndexError, KeyError, TypeError, ValueError):
        out.update({"jev_mode": "", "jev_model": "jev-latest", "jev_min_prob": 0.5,
                    "jev_timeout": 5, "jev_key_configured": False})
    return jsonify(out)


@bp.put("")
@login_required
def put_settings():
    uid = current_user_id()
    _ensure_row(uid)
    d = (request.get_json(silent=True) or {})
    sets, vals = [], []
    if d.get("tg_bot_token"):
        sets.append("tg_bot_token_enc=?"); vals.append(encrypt(d["tg_bot_token"].strip()))
    if d.get("tg_bot_token") == "" and "tg_bot_token" in d:
        sets.append("tg_bot_token_enc=NULL")
    if "tg_chat_id" in d:
        sets.append("tg_chat_id=?"); vals.append((d["tg_chat_id"] or "").strip())
    for f in ("tg_notify_trades", "tg_notify_kill", "tg_notify_errors", "tg_notify_magister"):
        if f in d:
            sets.append(f"{f}=?"); vals.append(1 if d[f] else 0)
    if d.get("cryptopanic_token"):
        sets.append("cryptopanic_token_enc=?"); vals.append(encrypt(d["cryptopanic_token"].strip()))
    if d.get("cryptopanic_token") == "" and "cryptopanic_token" in d:
        sets.append("cryptopanic_token_enc=NULL")
    if "magister_enabled" in d:
        # Magister richiede che l'UTENTE abbia configurato il proprio LLM
        if d["magister_enabled"]:
            has_llm = q("SELECT 1 FROM user_settings WHERE user_id=? AND llm_base_url!='' "
                        "AND llm_model!=''", (uid,), one=True)
            # considero anche un eventuale LLM passato nella STESSA richiesta
            incoming_llm = d.get("llm_base_url") and d.get("llm_model")
            if not has_llm and not incoming_llm:
                return jsonify({"error": "Magister richiede che tu configuri prima il tuo LLM "
                                         "nelle impostazioni"}), 400
        sets.append("magister_enabled=?"); vals.append(1 if d["magister_enabled"] else 0)
    if "magister_mode" in d:
        mode = d["magister_mode"] if d["magister_mode"] in ("advisor", "autonomous") else "advisor"
        sets.append("magister_mode=?"); vals.append(mode)
    if "magister_recalibrate" in d:
        sets.append("magister_recalibrate=?"); vals.append(1 if d["magister_recalibrate"] else 0)
    if "lang" in d:
        _lg = d["lang"] if d["lang"] in ("it", "en") else "it"
        sets.append("lang=?"); vals.append(_lg)
    if "onboarding_done" in d:
        sets.append("onboarding_done=?"); vals.append(1 if d["onboarding_done"] else 0)
    if "magister_bussola" in d:
        sets.append("magister_bussola=?"); vals.append(1 if d["magister_bussola"] else 0)
    if "magister_cancello" in d:
        sets.append("magister_cancello=?"); vals.append(1 if d["magister_cancello"] else 0)
    if "magister_eventi" in d:
        sets.append("magister_eventi=?"); vals.append(1 if d["magister_eventi"] else 0)
    if "magister_bussola_adx" in d:
        try:
            _ba = float(d["magister_bussola_adx"])
        except (TypeError, ValueError):
            return jsonify({"error": "soglia della bussola non valida"}), 400
        sets.append("magister_bussola_adx=?"); vals.append(max(15.0, min(_ba, 50.0)))
    for _k in ("recap_daily", "recap_weekly"):
        if _k in d:
            sets.append(f"{_k}=?"); vals.append(1 if d[_k] else 0)
    if "magister_interval" in d:
        iv = max(30, min(int(d["magister_interval"] or 180), 3600))
        sets.append("magister_interval=?"); vals.append(iv)
    if "magister_confirm_min" in d:
        from engine.magister import CONFIRM_MIN_FLOOR, CONFIRM_MIN_CEIL
        _raw = d["magister_confirm_min"]
        try:
            cm = int(_raw) if str(_raw).strip() != "" else 60
        except (TypeError, ValueError):
            cm = 60
        cm = max(CONFIRM_MIN_FLOOR, min(cm, CONFIRM_MIN_CEIL))
        sets.append("magister_confirm_min=?"); vals.append(cm)
    # --- LLM per-utente ---
    if "llm_provider" in d:
        prov = d["llm_provider"] if d["llm_provider"] in ("anthropic", "openai", "") else ""
        sets.append("llm_provider=?"); vals.append(prov)
    if "llm_base_url" in d:
        sets.append("llm_base_url=?"); vals.append((d["llm_base_url"] or "").strip())
    if "llm_model" in d:
        sets.append("llm_model=?"); vals.append((d["llm_model"] or "").strip())
    if d.get("llm_api_key"):
        sets.append("llm_api_key_enc=?"); vals.append(encrypt(d["llm_api_key"].strip()))
    if d.get("llm_api_key") == "" and "llm_api_key" in d:
        sets.append("llm_api_key_enc=NULL")
    if "jev_mode" in d:
        modo = d["jev_mode"] if d["jev_mode"] in ("passivo", "attivo", "completo", "") else ""
        sets.append("jev_mode=?"); vals.append(modo)
    if "jev_model" in d:
        sets.append("jev_model=?"); vals.append((d["jev_model"] or "jev-latest").strip() or "jev-latest")
    if d.get("jev_api_key"):
        sets.append("jev_api_key_enc=?"); vals.append(encrypt(d["jev_api_key"].strip()))
    if d.get("jev_api_key") == "" and "jev_api_key" in d:
        sets.append("jev_api_key_enc=NULL")
    if "jev_min_prob" in d:
        try:
            _p = float(d["jev_min_prob"])
        except (TypeError, ValueError):
            _p = 0.5
        sets.append("jev_min_prob=?"); vals.append(max(0.0, min(_p, 1.0)))
    if "jev_timeout" in d:
        try:
            _t = int(float(d["jev_timeout"]))
        except (TypeError, ValueError):
            _t = 5
        sets.append("jev_timeout=?"); vals.append(max(1, min(_t, 15)))
    if "llm_timeout" in d:
        sets.append("llm_timeout=?"); vals.append(max(5, min(int(d["llm_timeout"] or 60), 300)))
    if "llm_temperature" in d:
        sets.append("llm_temperature=?"); vals.append(max(0.0, min(float(d["llm_temperature"] or 0), 2.0)))
    # --- News per-utente ---
    if "news_enabled" in d:
        sets.append("news_enabled=?"); vals.append(1 if d["news_enabled"] else 0)
    if "news_interval" in d:
        sets.append("news_interval=?"); vals.append(max(300, min(int(d["news_interval"] or 3600), 86400)))
    if "news_max_searches" in d:
        sets.append("news_max_searches=?"); vals.append(max(1, min(int(d["news_max_searches"] or 3), 10)))
    if not sets:
        return jsonify({"error": "nessun campo valido"}), 400
    sets.append("updated_at=?"); vals.append(now())
    q(f"UPDATE user_settings SET {', '.join(sets)} WHERE user_id=?",
      (*vals, uid), commit=True)
    return jsonify({"ok": True})


@bp.post("/telegram/test")
@login_required
def telegram_test():
    from engine.notify import send_telegram
    ok = send_telegram(current_user_id(),
                       "✅ TRADEWBOT: notifiche Telegram configurate correttamente.",
                       "trades")
    if not ok:
        return jsonify({"error": "invio fallito: verifica token, chat ID e che le notifiche "
                                 "trade siano attive"}), 400
    return jsonify({"ok": True})


@bp.get("/sentiment/<symbol>")
@login_required
def sentiment_preview(symbol):
    """Preview del sentiment corrente per un symbol (per la UI)."""
    from engine.sentiment import get_sentiment
    return jsonify(get_sentiment(current_user_id(), symbol.upper()))


@bp.post("/jev/test")
@login_required
def jev_test():
    """Prova la chiave Jev con una domanda finta ma della stessa forma di quelle vere."""
    from engine.jev import _config, chiedi_ingresso
    uid = current_user_id()
    cfg = _config(uid)
    if not cfg:
        return jsonify({"error": "Jev non configurato: scegli un modo (passivo o attivo) "
                                 "e inserisci la chiave, poi salva e riprova"}), 400
    g = chiedi_ingresso(uid, {"strumento": "BTCUSD", "lato": "long", "strategia": "trend",
                              "indicatori": {"adx": 31.4, "adx_htf": 27.9, "rsi": 58.2,
                                             "price_vs_slow_ma_pct": 1.8}}, cfg, forza=True)
    if g is None:
        return jsonify({"error": "Jev configurato ma non raggiungibile. Verifica la chiave "
                                 "e che l'accesso sia attivo su console.typesafe.ai"}), 502
    return jsonify({"ok": True, "model": cfg["model"], "prob": round(g["voto"], 3),
                    "fiducia": round(g["fiducia"], 3),
                    "parti": {k: round(g[k], 3) for k in ("fase", "qualita", "rischio")},
                    "mode": cfg["mode"], "min_prob": cfg["min_prob"]})


@bp.post("/llm/test")
@login_required
def llm_test():
    from engine.llm_advisor import _llm_call, _llm_config
    uid = current_user_id()
    cfg = _llm_config(uid)
    if not cfg:
        return jsonify({"error": "LLM non configurato: imposta provider, base URL e modello "
                                 "nelle impostazioni, poi riprova"}), 400
    out = _llm_call("Rispondi solo con la parola: ok", max_tokens=10, user_id=uid)
    if out is None:
        return jsonify({"error": "LLM configurato ma non raggiungibile. Verifica base URL, "
                                 "chiave e modello. Se usi Ollama in Docker: OLLAMA_HOST=0.0.0.0 "
                                 "sull'host e /v1 finale nella base URL"}), 502
    return jsonify({"ok": True, "model": cfg["model"], "reply": out[:80]})
