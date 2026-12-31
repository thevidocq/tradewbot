"""Impianto di logging centralizzato di TRADEWBOT.

Obiettivi:
- formato uniforme con timestamp, livello, logger e messaggio;
- output su STDOUT (per `docker logs`) E su FILE con rotazione (storico persistente);
- file separati per livello di interesse:
    * tradewbot.log  -> tutto da INFO in su (vista completa)
    * errors.log      -> solo WARNING/ERROR/CRITICAL (per trovare i problemi a colpo d'occhio)
    * audit.log       -> eventi di business/azioni utente (audit trail leggibile)
- helper dedicati per eventi ricorrenti (bot, trade, ordini, azioni utente, sicurezza),
  con una facility (logger) coerente per ciascun dominio.

REGOLA DI PRIVACY: non si loggano MAI segreti (API key, secret, password, token Telegram).
Gli helper accettano solo identificatori e dati non sensibili.
"""
import logging
import logging.handlers
import os

_CONFIGURED = False

# directory dei log accanto al database (persistente nel volume Docker)
def _log_dir() -> str:
    db = os.environ.get("DB_PATH", "/app/data/cryptobot.db")
    base = os.path.dirname(db) or "."
    d = os.path.join(base, "logs")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = base  # fallback: accanto al db
    return d


class _MaxLevelFilter(logging.Filter):
    """Lascia passare solo i record FINO a un certo livello (per separare INFO da errori)."""
    def __init__(self, max_level):
        super().__init__()
        self.max_level = max_level

    def filter(self, record):
        return record.levelno <= self.max_level


def setup_logging():
    """Configura il logging globale. Idempotente: chiamabile più volte senza duplicare handler."""
    global _CONFIGURED
    if _CONFIGURED:
        return
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)-14s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S")

    root = logging.getLogger()
    root.setLevel(level)
    # rimuovo eventuali handler preesistenti (es. da basicConfig) per non duplicare
    for h in list(root.handlers):
        root.removeHandler(h)

    # 1) STDOUT — per `docker logs`
    sh = logging.StreamHandler()
    sh.setLevel(level)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    log_dir = _log_dir()
    # dimensione e numero di backup configurabili
    max_bytes = int(os.environ.get("LOG_MAX_BYTES", str(5 * 1024 * 1024)))   # 5 MB
    backups = int(os.environ.get("LOG_BACKUPS", "5"))

    # 2) FILE completo (tutto da `level` in su) con rotazione
    fh = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "tradewbot.log"),
        maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    fh.setLevel(level)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # 3) FILE solo errori (WARNING+) con rotazione
    eh = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "errors.log"),
        maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    eh.setLevel(logging.WARNING)
    eh.setFormatter(fmt)
    root.addHandler(eh)

    # 4) FILE audit — riceve SOLO i log inviati al logger "audit" (eventi business/utente)
    audit_logger = logging.getLogger("audit")
    audit_logger.setLevel(logging.INFO)
    audit_logger.propagate = True  # continua ad andare anche su stdout + tradewbot.log
    ah = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "audit.log"),
        maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    ah.setLevel(logging.INFO)
    ah.setFormatter(fmt)
    # l'handler audit lo metto sul logger "audit" così solo i suoi record finiscono in audit.log
    audit_logger.addHandler(ah)

    ex_logger = logging.getLogger("exchange")
    ex_level = getattr(logging, os.environ.get("EXCHANGE_LOG_LEVEL", "INFO").upper(),
                       logging.INFO)
    ex_logger.setLevel(ex_level)
    ex_logger.propagate = False
    xh = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "exchange.log"),
        maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    xh.setLevel(ex_level)
    xh.setFormatter(fmt)
    ex_logger.addHandler(xh)

    # silenzio un po' il rumore di librerie troppo verbose
    for noisy in ("urllib3", "pybit", "werkzeug", "pybit._websocket_stream"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True
    logging.getLogger("startup").info(
        "logging configurato — livello %s, file in %s (tradewbot.log, errors.log, audit.log)",
        level_name, log_dir)


# ---------------------------------------------------------------------------
# Helper di dominio. Ognuno usa una facility (logger) dedicata e coerente.
# I parametri sono SEMPRE non sensibili (id, nomi, numeri): mai chiavi/segreti.
# ---------------------------------------------------------------------------
_audit = logging.getLogger("audit")


def _u(user_id):
    return f"user#{user_id}" if user_id is not None else "user#?"


# --- azioni utente / autenticazione ---
def log_auth(action: str, username: str, user_id=None, ok: bool = True, detail: str = ""):
    """login/logout/register/password/disabled. `username` è un identificatore, non un segreto."""
    lvl = logging.INFO if ok else logging.WARNING
    _audit.log(lvl, "AUTH %s %s %s%s", action, _u(user_id), username,
               f" — {detail}" if detail else "")


# --- ciclo di vita dei bot ---
def log_bot(action: str, bot_id, user_id=None, detail: str = "", level=logging.INFO):
    """create/start/stop/delete/update di un bot."""
    _audit.log(level, "BOT %s bot#%s %s%s", action, bot_id, _u(user_id),
               f" — {detail}" if detail else "")


# --- eventi di trading (apertura/chiusura/stop/kill) ---
def log_trade(event: str, bot_id, symbol: str, detail: str = "", user_id=None,
              level=logging.INFO):
    """OPEN/CLOSE/STOP_LOSS/TAKE_PROFIT/KILL. detail: numeri non sensibili (qty, prezzo, pnl)."""
    _audit.log(level, "TRADE %s bot#%s %s %s%s", event, bot_id, symbol, _u(user_id),
               f" — {detail}" if detail else "")


# --- ordini verso l'exchange ---
def log_order(event: str, bot_id, symbol: str, side: str = "", detail: str = "",
              ok: bool = True):
    """ordine inviato/eseguito/rifiutato. Mai chiavi: solo bot, symbol, side, esito."""
    lvl = logging.INFO if ok else logging.WARNING
    _audit.log(lvl, "ORDER %s bot#%s %s %s%s", event, bot_id, symbol, side,
               f" — {detail}" if detail else "")


# --- azioni amministrative ---
def log_admin(action: str, admin_user: str, target: str = "", detail: str = ""):
    _audit.log(logging.INFO, "ADMIN %s by %s %s%s", action, admin_user, target,
               f" — {detail}" if detail else "")


# --- eventi di sicurezza (rate limit, accessi negati) ---
def log_security(event: str, detail: str = ""):
    logging.getLogger("security").warning("SECURITY %s%s", event,
                                           f" — {detail}" if detail else "")
