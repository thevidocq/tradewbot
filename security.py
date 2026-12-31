"""Cifratura API key a riposo + decoratori auth con isolamento tenant."""
from functools import wraps
from flask import request, session, jsonify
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
        row = q("SELECT disabled, role, password_hash FROM users WHERE id=?", (uid,), one=True)
    except Exception:
        # errore DB transitorio: non buttiamo fuori tutti (fail-open sul check)
        return True
    if row is None:
        return False          # utente sparito -> sessione orfana
    if session.get("pw") != impronta_password(row["password_hash"]):
        return False          # password cambiata dopo questo accesso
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


def impronta_password(password_hash: str) -> str:
    """Legge la sessione alla password con cui e' stata aperta: cambiandola, le sessioni
    precedenti decadono. E' un'impronta dell'hash, non della password."""
    import hashlib
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:20]


_CLOUDFLARE = ("173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 141.101.64.0/18 "
               "108.162.192.0/18 190.93.240.0/20 188.114.96.0/20 197.234.240.0/22 "
               "198.41.128.0/17 162.158.0.0/15 104.16.0.0/13 104.24.0.0/14 172.64.0.0/13 "
               "131.0.72.0/22 2400:cb00::/32 2606:4700::/32 2803:f800::/32 2405:b500::/32 "
               "2405:8100::/32 2a06:98c0::/29 2c0f:f248::/32").split()


def ip_cliente() -> str:
    """IP del client per i limiti di frequenza.

    `CF-Connecting-IP` e il primo valore di `X-Forwarded-For` li puo' scrivere chiunque: il
    primo vale solo se la richiesta arriva davvero da Cloudflare, il secondo mai. L'indirizzo
    affidabile e' quello visto dal nostro proxy (`X-Real-IP`, o l'ultimo aggiunto alla catena)."""
    import ipaddress
    catena = [x.strip() for x in request.headers.get("X-Forwarded-For", "").split(",") if x.strip()]
    vicino = (request.headers.get("X-Real-IP") or "").strip() or (catena[-1] if catena else "") \
        or request.remote_addr or "?"
    cf = (request.headers.get("CF-Connecting-IP") or "").strip()
    try:
        ip = ipaddress.ip_address(vicino)
        if cf and (ip.is_loopback or any(ip in ipaddress.ip_network(n) for n in _CLOUDFLARE
                                         if ipaddress.ip_network(n).version == ip.version)):
            return str(ipaddress.ip_address(cf))
    except ValueError:
        pass
    return vicino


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
