"""Cifratura API key a riposo + decoratori auth con isolamento tenant."""
from functools import wraps
from flask import session, jsonify
from cryptography.fernet import Fernet
from config import Config

_fernet = None

def fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(Config.FERNET_KEY.encode())
    return _fernet

def encrypt(s: str) -> str:
    return fernet().encrypt(s.encode()).decode()

def decrypt(s: str) -> str:
    return fernet().decrypt(s.encode()).decode()


def _session_user_valid() -> bool:
    """True se la sessione punta a un utente che esiste ANCORA nel DB e non e'
    disattivato."""
    uid = session.get("user_id")
    if uid is None:
        return False
    try:
        from db import q
        row = q("SELECT disabled, role FROM users WHERE id=?", (uid,), one=True)
    except Exception:
        # errore DB transitorio: non buttiamo fuori tutti (fail-open sul check)
        return True
    if row is None:
        return False          # utente sparito -> sessione orfana
    try:
        if row["disabled"]:
            return False      # account disattivato dopo il login
    except Exception:
        pass
    try:
        _db_role = row["role"] or "user"
        if session.get("role") != _db_role:
            session["role"] = _db_role
            try:
                from logging_setup import log_security
                log_security("role_resync", f"uid={uid} sessione->{_db_role}")
            except Exception:
                pass
    except Exception:
        pass
    return True


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "non autenticato"}), 401
        if not _session_user_valid():
            session.clear()
            return jsonify({"error": "sessione non valida: effettua di nuovo il login"}), 401
        return f(*args, **kwargs)
    return wrapper


def current_user_id() -> int:
    return session["user_id"]


def current_user_role() -> str:
    return session.get("role", "user")


def admin_required(f):
    """Richiede sessione autenticata CON role=admin. Restituisce 403 altrimenti."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "non autenticato"}), 401
        if not _session_user_valid():
            session.clear()
            return jsonify({"error": "sessione non valida: effettua di nuovo il login"}), 401
        if session.get("role") != "admin":
            return jsonify({"error": "accesso riservato all'amministratore"}), 403
        return f(*args, **kwargs)
    return wrapper


def block_admin(f):
    """Vieta l'accesso all'admin: gli endpoint di trading non devono essere usati dall'admin,
    che non deve avere né vedere dati di trading. Restituisce 403 se l'utente è admin."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        if session.get("role") == "admin":
            return jsonify({"error": "operazione non disponibile per l'amministratore"}), 403
        return f(*args, **kwargs)
    return wrapper
