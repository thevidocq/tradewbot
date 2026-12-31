"""Endpoint riservati all'amministratore.

PRINCIPIO DI PRIVACY: l'admin sorveglia l'ATTIVITA' DI SISTEMA, non i dati di trading dei
tester. Qui NON si espongono mai: equity, capitale, PnL, symbol, strategie, parametri, trade,
posizioni, decision log, API keys. Solo: anagrafica utenti, CONTEGGIO bot per utente, numeri
aggregati di sistema e gestione account.
"""
from flask import Blueprint, request, jsonify
from werkzeug.security import generate_password_hash
import secrets
import hmac

from db import q, now
from security import admin_required, current_user_id
from flask import session
from logging_setup import log_admin

bp = Blueprint("admin", __name__, url_prefix="/api/admin")


def get_registration_code() -> str:
    """Il codice di registrazione corrente, o '' se la registrazione è aperta (nessun codice)."""
    r = q("SELECT value FROM app_config WHERE key='registration_code'", one=True)
    return (r["value"] if r and r["value"] else "") if r else ""


@bp.get("/registration-code")
@admin_required
def reg_code_get():
    code = get_registration_code()
    return jsonify({"code": code, "enabled": bool(code)})


@bp.put("/registration-code")
@admin_required
def reg_code_set():
    """Imposta/aggiorna il codice. Se 'generate' true ne crea uno casuale. Se 'disable' true
    o 'code' vuoto, RIMUOVE il gate (registrazione aperta a chiunque)."""
    d = (request.get_json(silent=True) or {})
    if d.get("disable"):
        q("DELETE FROM app_config WHERE key='registration_code'", commit=True)
        log_admin("registration_open", session.get("username","?"))
        return jsonify({"code": "", "enabled": False})
    if d.get("generate"):
        code = secrets.token_urlsafe(8)
    else:
        code = (d.get("code") or "").strip()
        if len(code) < 4:
            return jsonify({"error": "il codice deve avere almeno 4 caratteri"}), 400
    q("INSERT INTO app_config (key, value, updated_at) VALUES ('registration_code', ?, ?) "
      "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
      (code, now()), commit=True)
    log_admin("registration_code_set", session.get("username","?"))
    return jsonify({"code": code, "enabled": True})


@bp.get("/users")
@admin_required
def list_users():
    """Lista utenti con dati NON sensibili + conteggio bot (solo il numero, mai i dettagli)."""
    rows = q("""SELECT u.id, u.username, u.role, u.created_at,
                       u.disabled,
                       (SELECT COUNT(*) FROM bots b WHERE b.user_id=u.id) AS bot_count,
                       (SELECT COUNT(*) FROM bots b WHERE b.user_id=u.id AND b.status='running') AS bots_running
                FROM users u
                ORDER BY u.role='admin' DESC, u.created_at DESC""")
    return jsonify([dict(r) for r in rows])


@bp.get("/overview")
@admin_required
def overview():
    """Dashboard di SISTEMA: numeri aggregati, nessun dato per-utente sensibile."""
    users = q("SELECT COUNT(*) AS c FROM users", one=True)["c"]
    admins = q("SELECT COUNT(*) AS c FROM users WHERE role='admin'", one=True)["c"]
    disabled = q("SELECT COUNT(*) AS c FROM users WHERE disabled=1", one=True)["c"]
    bots_tot = q("SELECT COUNT(*) AS c FROM bots", one=True)["c"]
    bots_run = q("SELECT COUNT(*) AS c FROM bots WHERE status='running'", one=True)["c"]
    bots_err = q("SELECT COUNT(*) AS c FROM bots WHERE status='error'", one=True)["c"]
    jobs_run = q("SELECT COUNT(*) AS c FROM jobs WHERE status IN ('queued','running')", one=True)["c"]
    # registrazioni ultimi 7 giorni (solo conteggio, per la trendline attività)
    since = now() - 7 * 86400
    recent = q("SELECT COUNT(*) AS c FROM users WHERE created_at > ?", (since,), one=True)["c"]
    return jsonify({
        "users_total": users, "admins": admins, "users_disabled": disabled,
        "bots_total": bots_tot, "bots_running": bots_run, "bots_error": bots_err,
        "jobs_active": jobs_run, "new_users_7d": recent,
    })


@bp.post("/users")
@admin_required
def create_user():
    """Crea un account tester. Se la password non è fornita, ne genera una da consegnare."""
    d = (request.get_json(silent=True) or {})
    username = (d.get("username") or "").strip()
    if len(username) < 3:
        return jsonify({"error": "username minimo 3 caratteri"}), 400
    if q("SELECT id FROM users WHERE username=?", (username,), one=True):
        return jsonify({"error": "username già in uso"}), 409
    pw = d.get("password") or ""
    generated = False
    if not pw:
        pw = secrets.token_urlsafe(9)
        generated = True
    elif len(pw) < 8:
        return jsonify({"error": "password minimo 8 caratteri"}), 400
    uid = q("INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
            (username, generate_password_hash(pw), "user", now()), commit=True)
    q("INSERT OR IGNORE INTO risk_limits (user_id, updated_at) VALUES (?,?)", (uid, now()), commit=True)
    # la password in chiaro torna SOLO ora, una volta, perché l'admin la consegni al tester
    log_admin("create_user", session.get("username","?"), f"user#{uid}", username)
    return jsonify({"ok": True, "id": uid, "username": username,
                    "password": pw if generated else None, "generated": generated})


@bp.post("/users/<int:user_id>/reset-password")
@admin_required
def reset_password(user_id):
    """Reset password di un utente. Genera una nuova password da consegnare."""
    u = q("SELECT id, role FROM users WHERE id=?", (user_id,), one=True)
    if not u:
        return jsonify({"error": "utente non trovato"}), 404
    if u["role"] == "admin" and user_id != current_user_id():
        return jsonify({"error": "non puoi resettare la password di un altro admin"}), 403
    pw = secrets.token_urlsafe(9)
    q("UPDATE users SET password_hash=? WHERE id=?",
      (generate_password_hash(pw), user_id), commit=True)
    log_admin("reset_password", session.get("username","?"), f"user#{user_id}")
    return jsonify({"ok": True, "password": pw})


@bp.post("/users/<int:user_id>/disable")
@admin_required
def set_disabled(user_id):
    """Disattiva/riattiva un account. Un account disattivato non può più fare login.
    Disattivando, i suoi bot in esecuzione vengono fermati (non eliminati)."""
    d = (request.get_json(silent=True) or {})
    disabled = 1 if d.get("disabled", True) else 0
    u = q("SELECT id, role FROM users WHERE id=?", (user_id,), one=True)
    if not u:
        return jsonify({"error": "utente non trovato"}), 404
    if u["role"] == "admin":
        return jsonify({"error": "non puoi disattivare un account amministratore"}), 403
    q("UPDATE users SET disabled=? WHERE id=?", (disabled, user_id), commit=True)
    if disabled:
        # fermo i bot in esecuzione dell'utente disattivato (senza toccarne i dati)
        try:
            from engine.manager import BotManager
            mgr = BotManager.get()
            for b in q("SELECT id FROM bots WHERE user_id=? AND status='running'", (user_id,)):
                try:
                    mgr.stop_bot(b["id"])
                except Exception:
                    pass
        except Exception:
            pass
        q("UPDATE bots SET status='stopped' WHERE user_id=? AND status IN ('running','error')",
          (user_id,), commit=True)
    log_admin("disable" if disabled else "enable", session.get("username","?"), f"user#{user_id}")
    return jsonify({"ok": True, "disabled": bool(disabled)})


@bp.delete("/users/<int:user_id>")
@admin_required
def delete_user(user_id):
    """Elimina DEFINITIVAMENTE un utente e tutti i suoi dati (bot, trade, log, chiavi,
    impostazioni, job). Non si può eliminare un account amministratore."""
    u = q("SELECT id, role FROM users WHERE id=?", (user_id,), one=True)
    if not u:
        return jsonify({"error": "utente non trovato"}), 404
    if u["role"] == "admin":
        return jsonify({"error": "non puoi eliminare un account amministratore"}), 403
    # fermo eventuali bot in esecuzione prima di cancellare
    try:
        from engine.manager import BotManager
        mgr = BotManager.get()
        for b in q("SELECT id FROM bots WHERE user_id=? AND status='running'", (user_id,)):
            try:
                mgr.stop_bot(b["id"])
            except Exception:
                pass
    except Exception:
        pass
    # cancellazione a cascata di tutti i dati dell'utente
    bot_ids = [r["id"] for r in q("SELECT id FROM bots WHERE user_id=?", (user_id,))]
    for bid in bot_ids:
        for tbl in ("trades", "positions", "decisions", "equity_snapshots", "ordini_apertura"):
            try:
                q(f"DELETE FROM {tbl} WHERE bot_id=?", (bid,), commit=True)
            except Exception:
                pass
    for tbl in ("bots", "api_keys", "user_settings", "risk_limits", "jobs",
                "daily_pnl", "magister_log", "sl_cooldown"):
        try:
            q(f"DELETE FROM {tbl} WHERE user_id=?", (user_id,), commit=True)
        except Exception:
            pass
    q("DELETE FROM users WHERE id=?", (user_id,), commit=True)
    log_admin("delete_user", session.get("username","?"), f"user#{user_id}")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# HA (active-passive): stato + switch manuale ATTIVA/STANDBY di QUESTA istanza.
# Il trading vero passa solo se l'istanza e' ATTIVA (gate nel manager). Lo switch e'
# LOCALE: ogni nodo ha il suo pannello e promuove/degrada se stesso. Niente stato HA nel
# DB replicato (una replica in ritardo potrebbe mentire sul ruolo).
# ---------------------------------------------------------------------------
import socket as _socket
from config import Config as _Cfg


@bp.get("/ha/status")
@admin_required
def ha_status():
    from engine.manager import trading_active
    return jsonify({
        "ha_enabled": bool(_Cfg.HA_ENABLED),
        "active": bool(trading_active()),
        "hostname": _socket.gethostname(),
    })


@bp.post("/ha/promote")
@admin_required
def ha_promote():
    """Promuove QUESTA istanza ad ATTIVA (trading ON). Conferma esplicita obbligatoria:
    due istanze ATTIVE insieme = ordini doppi su Bybit."""
    from engine.manager import set_trading_active
    d = request.get_json(silent=True) or {}
    if not d.get("confirm"):
        return jsonify({"error": "confirm_required",
                        "warn": "Promuovi SOLO se l'altra istanza e' sicuramente in STANDBY o spenta. "
                                "Due istanze attive = ordini doppi su Bybit."}), 409
    set_trading_active(True)
    log_admin("ha_promote", session.get("username", "?"), "", "istanza -> ATTIVA (trading ON)")
    return jsonify({"active": True})


@bp.post("/ha/demote")
@admin_required
def ha_demote():
    """Degrada QUESTA istanza a STANDBY (trading OFF). Le posizioni restano sull'exchange;
    da qui non parte piu' alcun ordine."""
    from engine.manager import set_trading_active
    set_trading_active(False)
    log_admin("ha_demote", session.get("username", "?"), "", "istanza -> STANDBY (trading OFF)")
    return jsonify({"active": False})


@bp.post("/ha/ping")
def ha_ping():
    """Heartbeat cross-istanza protetto da HA_API_KEY (header X-HA-Key). NON usa la sessione
    admin: serve perche' l'altra istanza/uno script possa interrogare lo stato. Se HA_API_KEY
    e' vuota l'endpoint e' disabilitato (404)."""
    key = _Cfg.HA_API_KEY
    if not key:
        return jsonify({"error": "ha_heartbeat_disabled"}), 404
    if not hmac.compare_digest(request.headers.get("X-HA-Key", ""), key):
        return jsonify({"error": "forbidden"}), 403
    from engine.manager import trading_active
    return jsonify({"active": bool(trading_active()), "hostname": _socket.gethostname()})


@bp.get("/ha/db-snapshot")
def ha_db_snapshot():
    """Serve uno snapshot CONSISTENTE del DB (VACUUM INTO) allo standby. Protetto da
    HA_API_KEY (header X-HA-Key). Risponde SOLO se questa istanza e' ATTIVA: la standby
    non deve mai essere fonte di verita'."""
    key = _Cfg.HA_API_KEY
    if not key:
        return jsonify({"error": "ha_heartbeat_disabled"}), 404
    if not hmac.compare_digest(request.headers.get("X-HA-Key", ""), key):
        return jsonify({"error": "forbidden"}), 403
    from engine.manager import trading_active
    if not trading_active():
        return jsonify({"error": "not_active",
                        "detail": "questa istanza e' in STANDBY: non e' la fonte di verita'"}), 409
    import os as _os
    import tempfile as _tf
    import time as _time
    from flask import send_file, after_this_request
    from engine.ha_sync import make_snapshot
    data_dir = _os.path.dirname(_Cfg.DB_PATH) or "."
    try:
        import glob as _glob
        for old in _glob.glob(_os.path.join(data_dir, "tmp*.db")):
            try:
                if _time.time() - _os.path.getmtime(old) > 3600:
                    _os.remove(old)
            except OSError:
                pass
    except Exception:
        pass
    _fd, snap = _tf.mkstemp(suffix=".db", dir=data_dir)   # mkstemp: niente race del vecchio mktemp
    _os.close(_fd)
    try:
        make_snapshot(snap)
    except Exception as e:
        try:
            _os.remove(snap)
        except OSError:
            pass
        return jsonify({"error": "snapshot_failed", "detail": str(e)[:160]}), 500

    @after_this_request
    def _cleanup(resp):
        try:
            _os.remove(snap)
        except OSError:
            pass
        return resp

    return send_file(snap, as_attachment=True, download_name="tradewbot-snapshot.db",
                     mimetype="application/octet-stream")


# ============================ RICHIESTE D'ACCESSO ============================

def get_invite_only() -> bool:
    r = q("SELECT value FROM app_config WHERE key='invite_only'", one=True)
    return bool(r and r["value"] == "1")


@bp.get("/invite-only")
@admin_required
def invite_only_get():
    return jsonify({"invite_only": get_invite_only()})


@bp.put("/invite-only")
@admin_required
def invite_only_set():
    d = (request.get_json(silent=True) or {})
    val = "1" if d.get("enabled") else "0"
    q("INSERT INTO app_config (key, value, updated_at) VALUES ('invite_only', ?, ?) "
      "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
      (val, now()), commit=True)
    log_admin("invite_only_" + ("on" if val == "1" else "off"), session.get("username", "?"))
    return jsonify({"invite_only": val == "1"})


def get_reg_cap() -> int:
    """Numero massimo di utenti registrabili (0 = nessun limite / disattivato).
    Conta solo gli utenti NON admin: l'admin di sistema non occupa uno slot."""
    r = q("SELECT value FROM app_config WHERE key='max_registrations'", one=True)
    try:
        return int(r["value"]) if r and r["value"] else 0
    except (ValueError, TypeError):
        return 0


def reg_cap_reached() -> bool:
    """True se il cap è attivo (>0) ed è stato raggiunto dagli utenti non-admin."""
    cap = get_reg_cap()
    if cap <= 0:
        return False
    n = q("SELECT COUNT(*) AS c FROM users WHERE role!='admin'", one=True)["c"]
    return n >= cap


@bp.get("/registration-cap")
@admin_required
def reg_cap_get():
    cap = get_reg_cap()
    used = q("SELECT COUNT(*) AS c FROM users WHERE role!='admin'", one=True)["c"]
    return jsonify({"enabled": cap > 0, "cap": cap, "used": used})


@bp.put("/registration-cap")
@admin_required
def reg_cap_set():
    """Abilita/disabilita il limite di registrazioni e ne imposta il numero massimo.
    enabled=false -> rimuove il limite. enabled=true richiede cap >= 1."""
    d = (request.get_json(silent=True) or {})
    if not d.get("enabled"):
        q("DELETE FROM app_config WHERE key='max_registrations'", commit=True)
        log_admin("registration_cap_off", session.get("username", "?"))
        return jsonify({"enabled": False, "cap": 0})
    try:
        cap = int(d.get("cap") or 0)
    except (ValueError, TypeError):
        cap = 0
    if cap < 1:
        return jsonify({"error": "il limite deve essere almeno 1"}), 400
    q("INSERT INTO app_config (key, value, updated_at) VALUES ('max_registrations', ?, ?) "
      "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
      (str(cap), now()), commit=True)
    log_admin(f"registration_cap_set_{cap}", session.get("username", "?"))
    used = q("SELECT COUNT(*) AS c FROM users WHERE role!='admin'", one=True)["c"]
    return jsonify({"enabled": True, "cap": cap, "used": used})


@bp.get("/access/requests")
@admin_required
def access_list():
    status = request.args.get("status")
    if status:
        rows = q("SELECT id,email,name,note,status,code,code_used,created_at,decided_at,lang "
                 "FROM access_requests WHERE status=? ORDER BY created_at DESC", (status,))
    else:
        rows = q("SELECT id,email,name,note,status,code,code_used,created_at,decided_at,lang "
                 "FROM access_requests ORDER BY created_at DESC")
    return jsonify([dict(r) for r in rows])


@bp.post("/access/<int:rid>/approve")
@admin_required
def access_approve(rid):
    row = q("SELECT * FROM access_requests WHERE id=?", (rid,), one=True)
    if not row:
        return jsonify({"error": "richiesta non trovata"}), 404
    # riuso il codice esistente solo se già usato (registrazione avvenuta, informativo)
    # o ancora VALIDO (non scaduto): un codice scaduto e mai usato viene rigenerato
    # con decided_at fresco, altrimenti l'email conterrebbe un codice morto.
    from blueprints.auth import CODE_TTL_DAYS
    fresh = bool(row["decided_at"]) and (now() - row["decided_at"]) < CODE_TTL_DAYS * 86400
    if row["status"] == "approved" and row["code"] and (row["code_used"] or fresh):
        code = row["code"]
    else:
        code = secrets.token_urlsafe(8)
        q("UPDATE access_requests SET status='approved', code=?, code_used=0, decided_at=? WHERE id=?",
          (code, now(), rid), commit=True)
    emailed = False
    try:
        from engine.mailer import send_access_email
        emailed = send_access_email(row["email"], code, (row["lang"] if "lang" in row.keys() else None) or "it")
    except Exception:
        emailed = False
    log_admin("access_approve", session.get("username", "?"))
    return jsonify({"ok": True, "code": code, "emailed": emailed, "email": row["email"]})


@bp.post("/access/<int:rid>/reject")
@admin_required
def access_reject(rid):
    q("UPDATE access_requests SET status='rejected', decided_at=? WHERE id=?", (now(), rid), commit=True)
    log_admin("access_reject", session.get("username", "?"))
    return jsonify({"ok": True})


# ============================ CONFIG EMAIL (SMTP) ============================

@bp.get("/smtp-config")
@admin_required
def smtp_config_get():
    from engine.mailer import get_smtp_config
    c = get_smtp_config()
    return jsonify({"host": c["host"], "port": c["port"], "user": c["user"],
                    "from": c["from"], "from_name": c["from_name"],
                    "has_password": bool(c["password"])})


@bp.put("/smtp-config")
@admin_required
def smtp_config_set():
    from security import encrypt
    d = (request.get_json(silent=True) or {})
    def setk(k, v):
        q("INSERT INTO app_config (key, value, updated_at) VALUES (?, ?, ?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
          (k, v, now()), commit=True)
    setk("smtp_host", (d.get("host") or "").strip())
    setk("smtp_port", str(d.get("port") or 587))
    setk("smtp_user", (d.get("user") or "").strip())
    setk("smtp_from", (d.get("from") or "").strip())
    setk("smtp_from_name", (d.get("from_name") or "TRADEWBOT").strip())
    pw = d.get("password")
    if pw:  # aggiorno la password solo se fornita (altrimenti resta quella salvata)
        setk("smtp_pass_enc", encrypt(pw))
    log_admin("smtp_config_update", session.get("username", "?"))
    return jsonify({"ok": True})


@bp.post("/smtp-test")
@admin_required
def smtp_test():
    d = (request.get_json(silent=True) or {})
    to = (d.get("to") or "").strip()
    if not to:
        return jsonify({"error": "indirizzo destinatario mancante"}), 400
    from engine.mailer import send_email
    ok = send_email(to, "Test TRADEWBOT", "Se leggi questo, l'SMTP di TRADEWBOT funziona.")
    return jsonify({"ok": ok})


# ===================== TEMPLATE EMAIL DI APPROVAZIONE =====================

DEFAULT_ACCESS_SUBJECT_EN = "Your TRADEWBOT access"
DEFAULT_ACCESS_BODY_EN = (
    "Hello,\n\n"
    "your access request to TRADEWBOT has been approved.\n\n"
    "Registration code (single-use): {{code}}\n\n"
    "How to register:\n"
    "1) Go to {{link}}\n"
    "2) Create your account (username + password)\n"
    "3) Enter the code above when prompted\n\n"
    "The code is personal and can be used only once.\n\n"
    "See you soon,\nthe TRADEWBOT team"
)
DEFAULT_ACCESS_SUBJECT = "Il tuo accesso a TRADEWBOT"
DEFAULT_ACCESS_BODY = (
    "Ciao,\n\n"
    "la tua richiesta di accesso a TRADEWBOT e' stata approvata.\n\n"
    "Codice di registrazione (monouso): {{code}}\n\n"
    "Come registrarti:\n"
    "1) Vai su {{link}}\n"
    "2) Crea il tuo account (username + password)\n"
    "3) Inserisci il codice qui sopra quando richiesto\n\n"
    "Il codice e' personale e puo' essere usato una sola volta.\n\n"
    "A presto,\nil team TRADEWBOT"
)


@bp.get("/access-email-template")
@admin_required
def access_email_get():
    rows = q("SELECT key, value FROM app_config WHERE key IN "
             "('access_email_subject','access_email_body',"
             "'access_email_subject_en','access_email_body_en')")
    m = {r["key"]: r["value"] for r in rows}
    return jsonify({
        "it": {"subject": m.get("access_email_subject") or DEFAULT_ACCESS_SUBJECT,
               "body": m.get("access_email_body") or DEFAULT_ACCESS_BODY,
               "custom": bool(m.get("access_email_subject") or m.get("access_email_body"))},
        "en": {"subject": m.get("access_email_subject_en") or DEFAULT_ACCESS_SUBJECT_EN,
               "body": m.get("access_email_body_en") or DEFAULT_ACCESS_BODY_EN,
               "custom": bool(m.get("access_email_subject_en") or m.get("access_email_body_en"))},
    })


@bp.put("/access-email-template")
@admin_required
def access_email_set():
    d = (request.get_json(silent=True) or {})
    def setk(k, v):
        q("INSERT INTO app_config (key, value, updated_at) VALUES (?, ?, ?) "
          "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
          (k, v, now()), commit=True)
    _lg = d.get("lang") if d.get("lang") in ("it", "en") else "it"
    _sfx = "_en" if _lg == "en" else ""
    setk(f"access_email_subject{_sfx}", (d.get("subject") or "").strip())
    setk(f"access_email_body{_sfx}", (d.get("body") or "").strip())
    log_admin("access_email_template", session.get("username", "?"))
    return jsonify({"ok": True})
