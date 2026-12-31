from flask import Blueprint, request, session, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from security import impronta_password
from db import q, now
from logging_setup import log_auth, log_security
import os, time, threading, hmac

bp = Blueprint("auth", __name__, url_prefix="/api/auth")

_RL_LOCK = threading.Lock()
_RL_FAILS: dict[str, list[float]] = {}
_RL_WINDOW = max(30.0, float(os.environ.get("AUTH_RL_WINDOW", "300")))   # default 5 min
_RL_MAX = max(1, int(os.environ.get("AUTH_RL_MAX", "8")))                # per (utente, IP)
_RL_IP_MAX = max(_RL_MAX, int(os.environ.get("AUTH_RL_IP_MAX", "40")))   # per IP (backstop)
_RL_UTENTE_MAX = max(_RL_MAX, 50)                                        # per utente, da ogni IP


# validità dei codici monouso (giorni da quando la richiesta è stata approvata)
CODE_TTL_DAYS = max(1, int(os.environ.get("ACCESS_CODE_TTL_DAYS", "14")))


def _client_ip() -> str:
    from security import ip_cliente
    return ip_cliente()


def _rl_blocked(key: str, max_fails: int = None) -> bool:
    """True se la chiave ha superato max_fails (default _RL_MAX) nella finestra.
    Chiavi: 'ip:<ip>' (secchio largo) e 'usr:<username>|<ip>' (secchio stretto)."""
    lim = max_fails if max_fails is not None else _RL_MAX
    nowt = time.time()
    with _RL_LOCK:
        fails = [t for t in _RL_FAILS.get(key, []) if nowt - t < _RL_WINDOW]
        if fails:
            _RL_FAILS[key] = fails
        else:
            _RL_FAILS.pop(key, None)   # niente chiavi vuote: il dict non cresce per sempre
        return len(fails) >= lim


def _rl_record_fail(key: str):
    with _RL_LOCK:
        _RL_FAILS.setdefault(key, []).append(time.time())


def _rl_reset(key: str):
    with _RL_LOCK:
        _RL_FAILS.pop(key, None)


def _rl_user_key(uname: str, ip: str) -> str:
    return f"usr:{(uname or '').strip().lower()}|{ip}"


@bp.post("/register")
def register():
    from db import q_rowcount
    ip = _client_ip()
    # stesso anti-bruteforce del login: senza, il codice FISSO (scelto a mano,
    # potenzialmente debole) era indovinabile a raffica. I monouso sono al sicuro
    # per entropia (token_urlsafe(8) = 64 bit), ma il limite non guasta.
    if _rl_blocked(f"reg:{ip}"):
        log_security("rate_limit_register", f"ip={ip}")
        return jsonify({"error": "troppi tentativi: riprova tra qualche minuto"}), 429
    d = (request.get_json(silent=True) or {})
    username = (d.get("username") or "").strip()
    password = d.get("password") or ""
    if len(username) < 3 or len(password) < 8:
        return jsonify({"error": "username min 3 caratteri, password min 8"}), 400
    # gate di registrazione: codice globale (admin) OPPURE codice monouso da approvazione
    from blueprints.admin import get_registration_code, get_invite_only, reg_cap_reached
    required_code = get_registration_code()
    invite_only = get_invite_only()
    provided = (d.get("code") or "").strip()
    # username occupato PRIMA di toccare il codice: niente codici bruciati a vuoto
    if q("SELECT id FROM users WHERE username=?", (username,), one=True):
        return jsonify({"error": "username già in uso"}), 409
    if reg_cap_reached():
        log_security("register_cap_reached", f"ip={ip} user={username}")
        return jsonify({"error": "Registrazioni al momento chiuse: è stato raggiunto il "
                                 "numero massimo di account. Riprova più avanti o contatta "
                                 "l'amministratore."}), 403
    # confronto a tempo costante: '==' su stringhe è un timing oracle sul codice fisso
    code_ok = bool(required_code and provided
                   and hmac.compare_digest(provided, required_code))
    burned = False
    if (required_code or invite_only) and not code_ok and provided:
        # burn ATOMICO del monouso: UPDATE condizionato + rowcount, non SELECT-poi-UPDATE
        # (il TOCTOU permetteva due registrazioni concorrenti con lo stesso codice).
        # Scadenza: il codice vale CODE_TTL_DAYS giorni dall'approvazione.
        q("UPDATE access_requests SET code_used=1 WHERE code=? AND status='approved' "
          "AND code_used=0 AND decided_at >= ?",
          (provided, now() - CODE_TTL_DAYS * 86400), commit=True)
        burned = q_rowcount() == 1
        code_ok = burned
    if (required_code or invite_only) and not code_ok:
        _rl_record_fail(f"reg:{ip}")   # tentativo di codice errato: conta per il rate limit
        log_security("register_bad_code", f"ip={ip} user={username}")
        return jsonify({"error": "codice di registrazione mancante, errato o scaduto"}), 403
    try:
        uid = q("INSERT INTO users (username, password_hash, created_at) VALUES (?,?,?)",
                (username, generate_password_hash(password), now()), commit=True)
    except Exception:
        if burned:   # non lasciare il codice bruciato se la creazione utente fallisce
            q("UPDATE access_requests SET code_used=0 WHERE code=?", (provided,), commit=True)
        raise
    q("INSERT OR IGNORE INTO risk_limits (user_id, updated_at) VALUES (?,?)",
      (uid, now()), commit=True)
    _lg = d.get("lang") if d.get("lang") in ("it", "en") else None
    if burned:
        _req = q("SELECT lang FROM access_requests WHERE code=?", (provided,), one=True)
        if _req is not None and _req["lang"] in ("it", "en"):
            _lg = _req["lang"]
    if _lg in ("it", "en"):
        q("INSERT INTO user_settings (user_id, lang, updated_at) VALUES (?,?,?) "
          "ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang",
          (uid, _lg, now()), commit=True)
    _rl_reset(f"reg:{ip}")
    session["user_id"] = uid
    session["username"] = username
    session["role"] = "user"
    session["pw"] = impronta_password(q("SELECT password_hash FROM users WHERE id=?", (uid,),
                                        one=True)["password_hash"])
    log_auth("register", username, uid, ok=True)
    return jsonify({"ok": True, "username": username})


@bp.post("/login")
def login():
    ip = _client_ip()
    d = (request.get_json(silent=True) or {})
    uname = (d.get("username") or "").strip()
    ukey = _rl_user_key(uname, ip)
    if _rl_blocked(ukey):
        log_security("rate_limit_login", f"utente+ip, user={uname or '?'} ip={ip}")
        return jsonify({"error": "troppi tentativi falliti per questo utente: "
                                 "riprova tra qualche minuto"}), 429
    if _rl_blocked(f"ip:{ip}", _RL_IP_MAX):
        log_security("rate_limit_login", f"ip-wide, ip={ip}")
        return jsonify({"error": "troppi tentativi falliti: riprova tra qualche minuto"}), 429
    # tetto per solo utente: ferma i tentativi distribuiti su molti indirizzi
    if _rl_blocked(f"utente:{uname.lower()}", _RL_UTENTE_MAX):
        log_security("rate_limit_login", f"utente, user={uname or '?'} ip={ip}")
        return jsonify({"error": "troppi tentativi falliti per questo utente: "
                                 "riprova tra qualche minuto"}), 429
    row = q("SELECT * FROM users WHERE username=?", (uname,), one=True)
    if not row or not check_password_hash(row["password_hash"], d.get("password") or ""):
        _rl_record_fail(ukey)
        _rl_record_fail(f"utente:{uname.lower()}")
        _rl_record_fail(f"ip:{ip}")
        log_auth("login", uname or "?", None, ok=False, detail=f"credenziali errate ip={ip}")
        return jsonify({"error": "credenziali non valide"}), 401
    if row["disabled"]:
        log_auth("login", uname, row["id"], ok=False, detail="account disattivato")
        return jsonify({"error": "account disattivato: contatta l'amministratore"}), 403
    _rl_reset(ukey)
    _rl_reset(f"utente:{uname.lower()}")
    session["user_id"] = row["id"]
    session["username"] = row["username"]
    session["role"] = row["role"]
    session["pw"] = impronta_password(row["password_hash"])
    log_auth("login", row["username"], row["id"], ok=True,
             detail=("admin" if row["role"] == "admin" else ""))
    return jsonify({"ok": True, "username": row["username"], "role": row["role"]})


@bp.post("/logout")
def logout():
    uid = session.get("user_id"); uname = session.get("username")
    session.clear()
    if uid:
        log_auth("logout", uname or "?", uid, ok=True)
    return jsonify({"ok": True})


@bp.get("/registration-required")
def registration_required():
    """Pubblico:"""
    from blueprints.admin import get_registration_code, get_invite_only
    return jsonify({"code_required": bool(get_registration_code() or get_invite_only())})


@bp.get("/me")
def me():
    if "user_id" not in session:
        return jsonify({"authenticated": False})
    row = q("SELECT username, role, disabled FROM users WHERE id=?",
            (session["user_id"],), one=True)
    if row is None or row["disabled"]:
        session.clear()
        return jsonify({"authenticated": False})
    return jsonify({"authenticated": True, "username": row["username"],
                    "role": row["role"]})


@bp.put("/password")
def change_password():
    if "user_id" not in session:
        return jsonify({"error": "non autenticato"}), 401
    d = (request.get_json(silent=True) or {})
    row = q("SELECT * FROM users WHERE id=?", (session["user_id"],), one=True)
    if not row or not check_password_hash(row["password_hash"], d.get("current") or ""):
        return jsonify({"error": "password attuale errata"}), 400
    new = d.get("new") or ""
    if len(new) < 8:
        return jsonify({"error": "la nuova password deve avere almeno 8 caratteri"}), 400
    nuovo_hash = generate_password_hash(new)
    q("UPDATE users SET password_hash=? WHERE id=?", (nuovo_hash, session["user_id"]), commit=True)
    session["pw"] = impronta_password(nuovo_hash)       # questa resta aperta, le altre no
    return jsonify({"ok": True})
