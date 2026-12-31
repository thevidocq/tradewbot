import logging
import os
from flask import Flask, send_from_directory, request, jsonify, make_response
from config import Config
from db import init_db
from engine.manager import BotManager
from logging_setup import setup_logging

setup_logging()
log = logging.getLogger("app")


def _seed_admin():
    """Crea un utente admin al primo avvio se non ne esiste già uno.
    Password da ADMIN_PASSWORD, altrimenti generata casuale e stampata UNA volta nei log.
    L'admin ha role='admin': vede solo gestione utenti e attività di sistema, mai trading."""
    import os, secrets
    from db import q, now
    from werkzeug.security import generate_password_hash
    log = logging.getLogger("admin")
    existing = q("SELECT id FROM users WHERE role='admin'", one=True)
    if existing:
        return
    username = (os.environ.get("ADMIN_USERNAME") or "admin").strip()
    # se l'username scelto è già preso da un utente non-admin, non sovrascrivo: avviso e basta
    clash = q("SELECT id, role FROM users WHERE username=?", (username,), one=True)
    if clash:
        log.warning("ADMIN: l'username '%s' è già in uso da un utente non-admin: "
                    "imposta ADMIN_USERNAME su un nome diverso per creare l'admin.", username)
        return
    pw = os.environ.get("ADMIN_PASSWORD") or ""
    generated = False
    if not pw:
        pw = secrets.token_urlsafe(12)
        generated = True
    uid = q("INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)",
            (username, generate_password_hash(pw), "admin", now()), commit=True)
    q("INSERT OR IGNORE INTO risk_limits (user_id, updated_at) VALUES (?,?)", (uid, now()), commit=True)
    if generated:
        log.warning("=" * 64)
        log.warning("ADMIN CREATO — username: %s", username)
        log.warning("ADMIN password (generata, SALVALA e cambiala al primo accesso): %s", pw)
        log.warning("=" * 64)
    else:
        log.info("ADMIN creato — username: %s (password da ADMIN_PASSWORD)", username)


def create_app():
    Config.validate()
    app = Flask(__name__, static_folder="static")
    from werkzeug.routing import IntegerConverter, ValidationError as _RouteError

    class _BoundedInt(IntegerConverter):
        _SQLITE_MAX = 2 ** 63 - 1

        def to_python(self, value):
            v = super().to_python(value)
            if v > self._SQLITE_MAX:
                raise _RouteError()
            return v

    app.url_map.converters["int"] = _BoundedInt
    app.config.from_object(Config)
    # durata massima della sessione (default Flask = a vita fino a chiusura browser):
    # scadenza esplicita così un cookie rubato non vale per sempre. 7 giorni, override via env.
    import datetime as _dt
    app.permanent_session_lifetime = _dt.timedelta(
        days=int(os.environ.get("SESSION_LIFETIME_DAYS", "7") or 7))

    @app.before_request
    def _mark_permanent():
        from flask import session as _s
        _s.permanent = True
    init_db()
    _seed_admin()

    from blueprints.auth import bp as auth_bp
    from blueprints.bots import bp as bots_bp
    from blueprints.settings import bp as settings_bp
    from blueprints.admin import bp as admin_bp
    from blueprints.access import bp as access_bp
    from blueprints.backup import bp as backup_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(bots_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(access_bp)
    app.register_blueprint(backup_bp)

    @app.get("/")
    def index():
        resp = make_response(send_from_directory("static", "index.html"))
        # l'HTML dell'app non va mai cachato dal browser: contiene il codice JSX inline,
        # e una copia stale serve la UI vecchia anche dopo un deploy (+ purge Cloudflare).
        # Il client deve rivalidare a ogni caricamento. (I file statici versionati restano
        # cachabili normalmente.)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        tv = "https://*.tradingview.com"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            f"script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdnjs.cloudflare.com {tv}; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
            "img-src 'self' data: https:; "
            f"connect-src 'self' {tv} wss://*.tradingview.com; "
            f"frame-src {tv}; "
            "font-src 'self' data: https://cdnjs.cloudflare.com; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    @app.errorhandler(Exception)
    def _unhandled(e):
        # eccezioni non gestite: le logghiamo con stacktrace (errors.log) e rispondiamo 500
        # senza esporre dettagli interni all'utente. Gli HTTPException (404/403/...) passano.
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return e
        log.exception("ERRORE NON GESTITO su %s %s", request.method, request.path)
        return jsonify({"error": "errore interno del server"}), 500

    # riprende i bot che erano running prima del riavvio
    BotManager.get().resume_running()
    # avvia il pool di worker per i job (backtest/walk-forward in background)
    from engine.jobs import start_pool
    start_pool()
    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=Config.DEBUG)
