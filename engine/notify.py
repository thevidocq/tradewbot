"""Notifiche Telegram per-utente. Token cifrato a riposo, invio best-effort:
un errore Telegram non deve MAI bloccare il loop di trading."""
import json
import logging
import threading
import urllib.request
import urllib.parse

from db import q
from security import decrypt

log = logging.getLogger("notify")


# Le notifiche Telegram sono in inglese (canale pubblico), la UI web resta in italiano.
# tr() traduce SOLO i frammenti dinamici (motivi dei trade, motivi di kill/drawdown,
# etichette di regime) che nascono in italiano e sono condivisi con la UI: la scaffolding
# dei messaggi è già scritta in inglese ai punti d'invio. Frasi lunghe prima delle corte.
_TR_PAIRS = [
    ("perdita giornaliera", "daily loss"), ("Perdita giornaliera", "Daily loss"),
    ("perdita totale", "total loss"), ("Perdita totale", "Total loss"),
    ("del capitale", "of capital"), ("Kill switch manuale", "Manual kill switch"),
    ("aperture sospese da Magister", "openings paused by Magister"),
    # motivi trade
    ("SL di emergenza", "emergency SL"), ("SL colpito", "SL hit"), ("TP colpito", "TP hit"),
    ("SL nativo eseguito su Bybit", "native SL executed on Bybit"),
    ("TP nativo eseguito su Bybit", "native TP executed on Bybit"),
    ("il software aveva visto", "the software had seen"),
    ("sullo spike, poi rientrato", "on the spike, then reversed"),
    ("posizione già chiusa dallo stop nativo prima del tuo ordine di chiusura manuale",
     "position already closed by the native stop before your manual close order"),
    ("EMA cross contrario", "opposite EMA cross"), ("rientro alla media", "back to mean"),
    ("sotto BB low", "below BB low"), ("sopra BB high", "above BB high"),
    ("livello griglia superiore", "upper grid level"),
    ("uscito sotto il range, stop", "exited below range, stop"),
    ("acquisto su livello griglia", "buy at grid level"),
    ("dal massimo locale", "from local high"), ("raggiunto", "reached"),
    # etichette di regime
    ("trend direzionale", "directional trend"), ("lateralizzazione", "ranging"),
    ("alta volatilità", "high volatility"), ("bassa volatilità piatta", "flat low volatility"),
]


def tr(text):
    """Traduce IT->EN i frammenti noti. Usata solo nel percorso notifica Telegram."""
    if not text:
        return text
    for it, en in _TR_PAIRS:
        text = text.replace(it, en)
    return text


def _settings(user_id: int) -> dict | None:
    row = q("SELECT * FROM user_settings WHERE user_id=?", (user_id,), one=True)
    return dict(row) if row else None


def _send(token: str, chat_id: str, text: str):
    # Telegram limita i messaggi a 4096 caratteri: splitto in parti su confini di riga
    # (così non taglio a metà parola/frase). Ogni parte è un messaggio separato.
    parts = _split_for_telegram(text, 4000)
    for part in parts:
        body = urllib.parse.urlencode({"chat_id": chat_id, "text": part,
                                       "parse_mode": "HTML"}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=body)
        with urllib.request.urlopen(req, timeout=10) as r:
            resp = json.loads(r.read().decode())
        if not resp.get("ok"):
            raise RuntimeError(resp.get("description", "errore Telegram"))


def _split_for_telegram(text: str, limit: int = 4000) -> list[str]:
    """Divide un testo lungo in parti <= limit, spezzando preferibilmente su a-capo."""
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        # se la singola riga supera il limite, la spezzo a forza
        while len(line) > limit:
            if cur:
                parts.append(cur); cur = ""
            parts.append(line[:limit]); line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur); cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts


def _md_to_html(text: str) -> str:
    """Converte il markdown base (**grassetto**) in HTML per Telegram (<b>), che usiamo con
    parse_mode=HTML."""
    import re
    # prima neutralizzo eventuali < > & che romperebbero l'HTML di Telegram
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # **bold** -> <b>bold</b>
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    # header markdown (## Titolo) -> <b>Titolo</b> (Telegram non ha gli header)
    text = re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    return text


def send_telegram(user_id: int, text: str, kind: str = "trades") -> bool:
    """kind: trades | kill | errors. Ritorna True se inviato."""
    s = _settings(user_id)
    if not s or not s.get("tg_bot_token_enc") or not s.get("tg_chat_id"):
        return False
    if kind != "recap":
        flag = {"trades": "tg_notify_trades", "kill": "tg_notify_kill",
                "errors": "tg_notify_errors", "magister": "tg_notify_magister"}.get(kind, "tg_notify_trades")
        if not s.get(flag):
            return False
    from engine import health
    try:
        _send(decrypt(s["tg_bot_token_enc"]), s["tg_chat_id"], text)
        health.record("telegram", True)
        return True
    except Exception as e:
        health.record("telegram", False, str(e)[:150])
        log.warning("telegram user %s: %s", user_id, e)
        return False


def notify_async(user_id: int, text: str, kind: str = "trades"):
    """Invio in thread separato: il trading loop non aspetta Telegram."""
    threading.Thread(target=send_telegram, args=(user_id, text, kind),
                     daemon=True).start()
