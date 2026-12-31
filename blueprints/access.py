"""Endpoint PUBBLICO per le richieste d'accesso dalla landing."""
import re
from flask import Blueprint, request, jsonify, make_response
from db import q, now
from config import Config

bp = Blueprint("access", __name__, url_prefix="/api/access")

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# limiti (default prudenti; regolabili via env)
MAX_PER_IP_HOUR = int(getattr(Config, "ACCESS_MAX_PER_IP", 5) or 5)
MAX_GLOBAL_HOUR = int(getattr(Config, "ACCESS_MAX_GLOBAL_HOUR", 50) or 50)
ALERT_THROTTLE = int(getattr(Config, "ACCESS_ALERT_THROTTLE", 300) or 300)


def _cors_enabled() -> bool:
    return Config.ACCESS_ENDPOINT_MODE == "cors"


def _allowed(origin: str):
    if not _cors_enabled():
        return None
    allowed = set()
    lo = (Config.LANDING_ORIGIN or "").rstrip("/")
    if lo:
        allowed.add(lo)
        if lo.startswith("https://") and "://www." not in lo:
            allowed.add(lo.replace("https://", "https://www.", 1))
    return origin if origin in allowed else None


def _cors(resp, origin):
    ao = _allowed(origin)
    if ao:
        resp.headers["Access-Control-Allow-Origin"] = ao
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


def _real_ip() -> str:
    return (request.headers.get("CF-Connecting-IP")
            or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr or "")


def _cleanup_old():
    try:
        q("DELETE FROM access_requests WHERE status='pending' AND created_at < ?",
          (now() - 30 * 86400,), commit=True)
    except Exception:
        pass


def _alert_admin(email, name):
    """Avvisa il primo admin via Telegram, con throttle su app_config."""
    try:
        last = q("SELECT value FROM app_config WHERE key='access_alert_ts'", one=True)
        last_ts = int(last["value"]) if last and last["value"] else 0
        if now() - last_ts < ALERT_THROTTLE:
            return
        from engine.notify import send_telegram
        admin = q("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1", one=True)
        if admin:
            msg = "New TRADEWBOT access request\nEmail: " + email + (("\nName: " + name) if name else "")
            send_telegram(admin["id"], msg)
            q("INSERT INTO app_config (key, value, updated_at) VALUES ('access_alert_ts', ?, ?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
              (str(now()), now()), commit=True)
    except Exception:
        pass


@bp.route("/request", methods=["POST", "OPTIONS"])
def access_request():
    origin = request.headers.get("Origin", "")
    if request.method == "OPTIONS":
        return _cors(make_response("", 204), origin)

    d = request.get_json(force=True, silent=True) or {}

    if (d.get("company") or "").strip():
        return _cors(jsonify({"ok": True}), origin)  # finto ok, non inseriamo

    ip = _real_ip()
    hour_ago = now() - 3600

    # rate-limit persistente per-IP
    try:
        c_ip = q("SELECT COUNT(*) AS c FROM access_requests WHERE ip=? AND created_at>?",
                 (ip, hour_ago), one=True)["c"]
    except Exception:
        c_ip = 0
    if c_ip >= MAX_PER_IP_HOUR:
        return _cors(jsonify({"error": "troppe richieste, riprova piu' tardi"}), origin), 429

    # tetto globale/ora (anti-diluizione DB anche con IP distribuiti)
    try:
        c_all = q("SELECT COUNT(*) AS c FROM access_requests WHERE created_at>?",
                  (hour_ago,), one=True)["c"]
    except Exception:
        c_all = 0
    if c_all >= MAX_GLOBAL_HOUR:
        return _cors(jsonify({"error": "servizio temporaneamente non disponibile"}), origin), 429

    email = (d.get("email") or "").strip().lower()
    name = (d.get("name") or "").strip()[:80]
    note = (d.get("note") or "").strip()[:500]
    if not _EMAIL_RE.match(email) or len(email) > 120:
        return _cors(jsonify({"error": "email non valida"}), origin), 400

    # dedup: blocca una nuova richiesta se per quell'email ne esiste gia' una
    # PENDING (in attesa) o APPROVED (gia' approvata -> ha gia' un codice/monouso e
    # verosimilmente gia' un account). Prima si guardava solo 'pending', percio' una
    # email gia' approvata poteva reinviare la richiesta all'infinito. Le 'rejected'
    # restano libere di ri-candidarsi. L'account e' raggiungibile SOLO tramite una
    # richiesta approvata, quindi questo copre anche il caso "email con account".
    dup = q("SELECT id FROM access_requests WHERE email=? AND status IN ('pending','approved')",
            (email,), one=True)
    if not dup:
        # lingua: esplicita dal payload, altrimenti derivata dall'Accept-Language del
        # browser del richiedente (cosi' la landing esistente non richiede modifiche)
        _lang = d.get("lang") if d.get("lang") in ("it", "en") else None
        if _lang is None:
            _al = (request.headers.get("Accept-Language") or "en").lower()
            _lang = "it" if _al.startswith("it") else "en"
        q("INSERT INTO access_requests (email, name, note, status, ip, created_at, lang) "
          "VALUES (?,?,?, 'pending', ?, ?, ?)", (email, name, note, ip, now(), _lang), commit=True)
        _alert_admin(email, name)
        _cleanup_old()

    # risposta identica anche su duplicato/bot: non riveliamo lo stato interno
    return _cors(jsonify({"ok": True}), origin)
