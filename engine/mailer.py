"""Invio email transazionali via SMTP (best-effort).

La configurazione SMTP viene letta PRIMA dal DB (app_config, modificabile da pannello admin),
con fallback alle variabili d'ambiente (.env). Un errore SMTP non fa crashare la richiesta:
si logga e si ritorna False.
"""
import smtplib, ssl
from email.message import EmailMessage
from email.utils import formataddr
from config import Config

try:
    from logging_setup import log
except Exception:
    import logging; log = logging.getLogger("mailer")


def get_smtp_config() -> dict:
    """Config SMTP effettiva: DB (app_config) se presente, altrimenti .env."""
    cfg = {}
    try:
        from db import q
        rows = q("SELECT key, value FROM app_config WHERE key LIKE 'smtp_%'")
        cfg = {r["key"]: r["value"] for r in rows}
    except Exception:
        cfg = {}
    host = cfg.get("smtp_host") or Config.SMTP_HOST
    try:
        port = int(cfg.get("smtp_port") or Config.SMTP_PORT or 587)
    except Exception:
        port = 587
    user = cfg.get("smtp_user") or Config.SMTP_USER
    frm = cfg.get("smtp_from") or Config.SMTP_FROM or user
    frm_name = cfg.get("smtp_from_name") or Config.SMTP_FROM_NAME or "TRADEWBOT"
    enc = cfg.get("smtp_pass_enc")
    if enc:
        try:
            from security import decrypt
            pw = decrypt(enc)
        except Exception:
            pw = ""
    else:
        pw = Config.SMTP_PASS
    return {"host": host, "port": port, "user": user, "password": pw,
            "from": frm, "from_name": frm_name}


def send_email(to: str, subject: str, text: str, html: str | None = None) -> bool:
    c = get_smtp_config()
    if not (c["host"] and c["from"]):
        log.warning("SMTP non configurato: email a %s non inviata", to)
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((c["from_name"], c["from"]))
    msg["To"] = to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    try:
        ctx = ssl.create_default_context()
        if c["port"] == 465:
            with smtplib.SMTP_SSL(c["host"], c["port"], context=ctx, timeout=20) as srv:
                if c["user"]:
                    srv.login(c["user"], c["password"])
                srv.send_message(msg)
        else:
            with smtplib.SMTP(c["host"], c["port"], timeout=20) as srv:
                srv.starttls(context=ctx)
                if c["user"]:
                    srv.login(c["user"], c["password"])
                srv.send_message(msg)
        log.info("email inviata a %s", to)
        return True
    except Exception as e:
        log.error("invio email fallito a %s: %s", to, e)
        return False


def _access_template(lang: str = "it"):
    """Ritorna (subject, body) dal DB se personalizzati per la lingua, altrimenti (None, None)."""
    try:
        from db import q
        suffix = "_en" if lang == "en" else ""
        rows = q(f"SELECT key, value FROM app_config WHERE key IN "
                 f"('access_email_subject{suffix}','access_email_body{suffix}')")
        m = {r["key"]: r["value"] for r in rows}
        return (m.get(f"access_email_subject{suffix}") or None), (m.get(f"access_email_body{suffix}") or None)
    except Exception:
        return None, None


def send_access_email(to: str, code: str, lang: str = "it") -> bool:
    url = Config.APP_PUBLIC_URL or ""
    _base = (url.rstrip("/") + "/") if url else ""
    reg = (_base + "?lang=" + lang) if _base else "l'app TRADEWBOT"
    # se l'admin ha personalizzato il testo, uso quello con i segnaposto {{code}} {{link}}
    subj_t, body_t = _access_template(lang)
    if subj_t and body_t:
        subject = subj_t.replace("{{code}}", code).replace("{{link}}", reg)
        text = body_t.replace("{{code}}", code).replace("{{link}}", reg)
        return send_email(to, subject, text)
    if lang == "en":
        subject = "Your TRADEWBOT access"
        text = (
            "Hello,\n\n"
            "your access request to TRADEWBOT has been approved.\n\n"
            f"Registration code (single-use): {code}\n\n"
            "How to register:\n"
            f"1) Go to {reg}\n"
            "2) Create your account (username + password)\n"
            "3) Enter the code above when prompted\n\n"
            "The code is personal and can be used only once.\n\n"
            "See you soon,\nthe TRADEWBOT team"
        )
        html = (
            "<div style=\"font-family:Arial,sans-serif;color:#1a1a1a;line-height:1.5\">"
            "<p>Hello,</p>"
            "<p>your access request to <b>TRADEWBOT</b> has been approved.</p>"
            "<p>Registration code (single-use):</p>"
            f"<p style=\"font-size:20px;font-weight:bold;letter-spacing:1px\">{code}</p>"
            "<p><b>How to register:</b></p>"
            f"<ol><li>Go to <a href=\"{reg}\">{reg}</a></li>"
            "<li>Create your account (username + password)</li>"
            "<li>Enter the code above when prompted</li></ol>"
            "<p style=\"color:#666;font-size:13px\">The code is personal and can be used only once.</p>"
            "<p>See you soon,<br>the TRADEWBOT team</p></div>"
        )
        return send_email(to, subject, text, html)
    subject = "Il tuo accesso a TRADEWBOT"
    text = (
        "Ciao,\n\n"
        "la tua richiesta di accesso a TRADEWBOT e' stata approvata.\n\n"
        f"Codice di registrazione (monouso): {code}\n\n"
        "Come registrarti:\n"
        f"1) Vai su {reg}\n"
        "2) Crea il tuo account (username + password)\n"
        "3) Inserisci il codice qui sopra quando richiesto\n\n"
        "Il codice e' personale e puo' essere usato una sola volta.\n\n"
        "A presto,\nil team TRADEWBOT"
    )
    html = (
        "<div style=\"font-family:Arial,sans-serif;color:#1a1a1a;line-height:1.5\">"
        "<p>Ciao,</p>"
        "<p>la tua richiesta di accesso a <b>TRADEWBOT</b> e' stata approvata.</p>"
        "<p>Codice di registrazione (monouso):</p>"
        f"<p style=\"font-size:20px;font-weight:bold;letter-spacing:1px\">{code}</p>"
        "<p><b>Come registrarti:</b></p>"
        f"<ol><li>Vai su <a href=\"{reg}\">{reg}</a></li>"
        "<li>Crea il tuo account (username + password)</li>"
        "<li>Inserisci il codice qui sopra quando richiesto</li></ol>"
        "<p style=\"color:#666;font-size:13px\">Il codice e' personale e puo' essere usato una sola volta.</p>"
        "<p>A presto,<br>il team TRADEWBOT</p></div>"
    )
    return send_email(to, subject, text, html)
