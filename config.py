import os

class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "")
    DEBUG = os.environ.get("DEBUG", "0") == "1"
    DB_PATH = os.environ.get("DB_PATH", "/app/data/cryptobot.db")
    # Chiave Fernet per cifrare le API key Bybit a riposo. Obbligatoria.
    FERNET_KEY = os.environ.get("FERNET_KEY", "")

    # --- Email (SMTP) per l'invio del codice d'accesso all'approvazione ---
    SMTP_HOST = os.environ.get("SMTP_HOST", "")
    SMTP_PORT = int(os.environ.get("SMTP_PORT", "587") or 587)
    SMTP_USER = os.environ.get("SMTP_USER", "")
    SMTP_PASS = os.environ.get("SMTP_PASS", "")
    SMTP_FROM = os.environ.get("SMTP_FROM", "") or os.environ.get("SMTP_USER", "")
    SMTP_FROM_NAME = os.environ.get("SMTP_FROM_NAME", "TRADEWBOT")
    # URL pubblico dell'app (per il link di registrazione nell'email)
    APP_PUBLIC_URL = os.environ.get("APP_PUBLIC_URL", "")
    # Origine della landing statica autorizzata a chiamare l'endpoint pubblico (CORS)

    LANDING_ORIGIN = os.environ.get("LANDING_ORIGIN", "https://tradewbot.com")
    # Binding app
    BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")
    BIND_PORT = int(os.environ.get("BIND_PORT", "5000") or 5000)
    # 'local' = solo same-origin via proxy nginx (CORS disattivato). 'cors' = cross-origin pubblico.
    ACCESS_ENDPOINT_MODE = os.environ.get("ACCESS_ENDPOINT_MODE", "local").strip().lower()
    # limiti anti-abuso richieste d'accesso
    ACCESS_MAX_PER_IP = int(os.environ.get("ACCESS_MAX_PER_IP", "5") or 5)
    ACCESS_MAX_GLOBAL_HOUR = int(os.environ.get("ACCESS_MAX_GLOBAL_HOUR", "50") or 50)
    ACCESS_ALERT_THROTTLE = int(os.environ.get("ACCESS_ALERT_THROTTLE", "300") or 300)
    # Default: testnet. Mettere a 0 solo quando si va live consapevolmente.
    BYBIT_TESTNET = os.environ.get("BYBIT_TESTNET", "0") == "1"
    # HA / Disaster Recovery: due istanze, ma SOLO una attiva trada (active-passive).
    # HA_ENABLED=1 -> l'istanza parte in STANDBY (trading OFF) e va promossa a mano dal
    # pannello admin. In modalita' singola istanza (default) parte ATTIVA come sempre.
    # HA_API_KEY protegge l'endpoint di heartbeat /api/ha/ping usato per il monitoraggio
    # cross-istanza (vuota = endpoint heartbeat disabilitato).
    HA_ENABLED = os.environ.get("HA_ENABLED", "0") == "1"
    HA_API_KEY = os.environ.get("HA_API_KEY", "")
    # Sync DB primario->standby (snapshot pull): URL base dell'istanza ATTIVA da cui lo
    # standby scarica lo snapshot del DB; cadenza in secondi; verifica TLS del peer.
    # HA_PEER_URL: URL base dell'istanza ATTIVA da cui lo standby scarica lo snapshot.
    HA_PEER_URL = os.environ.get("HA_PEER_URL", "")
    HA_SYNC_SECONDS = int(os.environ.get("HA_SYNC_SECONDS", "60") or 60)
    # HA_VERIFY_TLS default 1 (ON): lo snapshot del DB (con le API key cifrate) non deve
    # viaggiare su un canale MITM-abile. Metti 0 SOLO se i due nodi usano certificati
    # self-signed senza CA interna e accetti il rischio (link istanza<->istanza).
    HA_VERIFY_TLS = os.environ.get("HA_VERIFY_TLS", "1") == "1"
    # WebSocket per i prezzi real-time (fallback REST automatico). 0 per disattivare.
    WS_ENABLED = os.environ.get("WS_ENABLED", "1") == "1"
    # NOTA: LLM (provider/url/chiave/modello/timeout/temperatura), intervallo del Magister e
    # impostazioni del news feed sono ora PER-UTENTE (tabella user_settings), configurabili da
    # ogni utente nelle Impostazioni dell'app. Non sono più variabili d'ambiente globali: ogni
    # tester usa il proprio LLM e i propri parametri, in isolamento.
    # --- Job system (backtest/walk-forward in background) ---
    # quanti job possono girare contemporaneamente. Ogni job in esecuzione occupa al massimo
    # 1 core CPU mentre lavora (zero da fermo). Default 2: su una macchina a 4 core lascia
    # sempre margine per bot, Magister e interfaccia. Alzalo se aumenti i core del server.
    BACKTEST_WORKERS = max(1, min(int(os.environ.get("BACKTEST_WORKERS", "2")), 8))
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # In produzione (HTTPS) il cookie di sessione deve viaggiare SOLO su connessione cifrata.
    # In DEBUG (sviluppo locale su http) resta off, altrimenti il login non funziona in locale.
    SESSION_COOKIE_SECURE = os.environ.get("COOKIE_SECURE",
                                           "0" if os.environ.get("DEBUG") == "1" else "1") == "1"

    @staticmethod
    def validate():
        if not Config.DEBUG and not Config.SECRET_KEY:
            raise SystemExit("SECRET_KEY mancante: impostarla via env. Uscita.")
        if not Config.FERNET_KEY:
            raise SystemExit("FERNET_KEY mancante: generarla con scripts in README. Uscita.")
