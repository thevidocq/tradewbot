"""DB SQLite WAL con connessioni thread-local (pattern _PooledSqliteConn validato su DMTLK)."""
import json as _json
import sqlite3
import threading
import time
from config import Config

_local = threading.local()


def safe_json_dumps(obj) -> str:
    """    `json.dumps` di Python accetta NaN/Infinity ed emette i letterali `NaN`/`Infinity`, che
    NON sono JSON valido: il parser del frontend (JS `JSON.parse`) li rifiuta e il dato
    diventa illeggibile. Capita coi RISULTATI calcolati (return_pct, drawdown di un
    backtest): una divisione degenere produce inf e finisce nel result_json del job. Con
    `allow_nan=False` un non-finito solleva ValueError invece di scrivere JSON rotto; qui
    lo si intercetta e si ripiega bonificando i valori a None, cosi' il salvataggio non
    fallisce e il frontend legge un `null` onesto invece di crashare."""
    try:
        return _json.dumps(obj, allow_nan=False)
    except (ValueError, TypeError):
        def _clean(x):
            if isinstance(x, float):
                return x if (x == x and x not in (float("inf"), float("-inf"))) else None
            if isinstance(x, dict):
                return {k: _clean(v) for k, v in x.items()}
            if isinstance(x, (list, tuple)):
                return [_clean(v) for v in x]
            return x
        return _json.dumps(_clean(obj), allow_nan=False)

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

-- impostazioni globali dell'istanza (key-value), gestite dall'amministratore
CREATE TABLE IF NOT EXISTS app_config (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    label TEXT NOT NULL,
    key_enc TEXT NOT NULL,
    secret_enc TEXT NOT NULL,
    testnet INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_limits (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    max_daily_loss_pct REAL NOT NULL DEFAULT 3.0,
    max_leverage REAL NOT NULL DEFAULT 3.0,
    shock_guard INTEGER NOT NULL DEFAULT 0,
    shock_active INTEGER NOT NULL DEFAULT 0,
    shock_since INTEGER,
    shock_reason TEXT,
    shock_snooze_until INTEGER NOT NULL DEFAULT 0,
    max_position_pct REAL NOT NULL DEFAULT 10.0,
    max_open_positions INTEGER NOT NULL DEFAULT 5,
    total_capital_budget REAL NOT NULL DEFAULT 0,
    kill_switch INTEGER NOT NULL DEFAULT 0,
    kill_switch_reason TEXT,
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS bots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    strategy TEXT NOT NULL,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL DEFAULT 'spot',          -- spot | linear (perp)
    leverage REAL NOT NULL DEFAULT 1.0,
    mode TEXT NOT NULL DEFAULT 'paper',           -- paper | live
    api_key_id INTEGER REFERENCES api_keys(id),
    capital REAL NOT NULL DEFAULT 1000.0,         -- capitale allocato al bot
    params_json TEXT NOT NULL DEFAULT '{}',
    llm_advisor INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'stopped',       -- stopped | running | error | killed
    status_detail TEXT,
    last_heartbeat INTEGER,
    max_positions INTEGER NOT NULL DEFAULT 1,      -- slot posizioni parallele (1-3), simboli diversi
    max_exposure_usdt REAL NOT NULL DEFAULT 0,     -- tetto esposizione aggregata (0 = solo cap globale)
    sl_cooldown_hours REAL NOT NULL DEFAULT 8,     -- ore di blocco rientro sulla stessa moneta dopo uno stop-loss (0 = off)
    symbol_blacklist TEXT,                          -- symbol esclusi per questo bot (CSV, uppercase), mai aperti
    min_margin_pct REAL NOT NULL DEFAULT 0,         -- pavimento margine per posizione (% capitale, 0 = off)
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bots_user ON bots(user_id);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER NOT NULL REFERENCES bots(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    ts INTEGER NOT NULL,
    side TEXT NOT NULL,                            -- buy | sell
    qty REAL NOT NULL,
    price REAL,
                                                   -- (chiusa sull'exchange fra due tick e
                                                   -- lo storico non risponde). Il NULL e'
                                                   -- la verita'; un NOT NULL qui faceva
                                                   -- FALLIRE la riconciliazione in loop.
    fee REAL NOT NULL DEFAULT 0,
    realized_pnl REAL,
    reason TEXT,
    paper INTEGER NOT NULL DEFAULT 1,
    exchange_order_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_bot ON trades(bot_id, ts);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER NOT NULL REFERENCES bots(id),
    user_id INTEGER NOT NULL,
    side TEXT,                                     -- long | short | NULL=flat
    qty REAL NOT NULL DEFAULT 0,
    entry_price REAL,
    stop_loss REAL,
    take_profit REAL,
    opened_at INTEGER,
    updated_at INTEGER,
    symbol TEXT,
    trail_tight INTEGER NOT NULL DEFAULT 0,        -- stadio trailing: 0=largo 1=stretto (per log del cambio)
    trail_max REAL,
    pushed_sl REAL,
    pushed_tp REAL,
    sl_ext INTEGER NOT NULL DEFAULT 0,
    tp_ext INTEGER NOT NULL DEFAULT 0,
    UNIQUE(bot_id, symbol)                         -- una posizione per (bot, symbol)
);
CREATE INDEX IF NOT EXISTS idx_positions_bot ON positions(bot_id);

CREATE TABLE IF NOT EXISTS pnl_audit (
    trade_id INTEGER PRIMARY KEY REFERENCES trades(id),
    bot_id INTEGER,
    symbol TEXT,
    db_pnl REAL,
    ex_pnl REAL,
    diff REAL,
    checked_at INTEGER NOT NULL,
    diverges INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pnl_audit_bot ON pnl_audit(bot_id);

CREATE TABLE IF NOT EXISTS closed_hist_used (
    pos_id TEXT PRIMARY KEY,
    bot_id INTEGER,
    symbol TEXT,
    used_at INTEGER NOT NULL
);

-- Ordini d'apertura inviati e non ancora scritti come trade e posizione. La riga nasce prima
-- dell'invio e sparisce a scrittura avvenuta: se resta, l'esito va chiesto all'exchange.
CREATE TABLE IF NOT EXISTS ordini_apertura (
    client_id TEXT PRIMARY KEY,
    bot_id INTEGER NOT NULL REFERENCES bots(id),
    symbol TEXT NOT NULL,
    ts INTEGER NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    ref_price REAL,
    stop_loss REAL,
    take_profit REAL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_ordini_apertura ON ordini_apertura(bot_id, symbol);

CREATE TABLE IF NOT EXISTS sl_cooldown (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER NOT NULL REFERENCES bots(id),
    user_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    stopped_at INTEGER NOT NULL,                   -- quando è scattato lo stop-loss
    UNIQUE(bot_id, symbol)                         -- un solo cooldown attivo per (bot, symbol)
);
CREATE INDEX IF NOT EXISTS idx_sl_cooldown_bot ON sl_cooldown(bot_id);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER NOT NULL REFERENCES bots(id),
    ts INTEGER NOT NULL,
    signals_json TEXT NOT NULL,
    decision TEXT NOT NULL,                        -- open_long|open_short|close|hold|veto|trail|stop|warn
    reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_bot ON decisions(bot_id, ts);

CREATE TABLE IF NOT EXISTS magister_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    ts INTEGER NOT NULL,
    regime TEXT NOT NULL,                          -- trend|range|high_vol|low_vol
    action TEXT NOT NULL,                          -- pause|resume|hold|advice
    bot_id INTEGER,                                -- bot interessato (NULL = generale)
    bot_name TEXT,
    detail TEXT NOT NULL,                          -- spiegazione leggibile
    llm_used INTEGER NOT NULL DEFAULT 0,
    adx REAL,
    atr_pct REAL,
    bb_width_pct REAL
);
CREATE INDEX IF NOT EXISTS idx_magister_user ON magister_log(user_id, ts);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id INTEGER NOT NULL REFERENCES bots(id),
    user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    equity REAL NOT NULL,
    unrealized_pnl REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_equity_bot ON equity_snapshots(bot_id, ts);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    tg_bot_token_enc TEXT,
    tg_chat_id TEXT,
    tg_notify_trades INTEGER NOT NULL DEFAULT 1,
    tg_notify_kill INTEGER NOT NULL DEFAULT 1,
    tg_notify_errors INTEGER NOT NULL DEFAULT 1,
    tg_notify_magister INTEGER NOT NULL DEFAULT 1,
    cryptopanic_token_enc TEXT,
    magister_enabled INTEGER NOT NULL DEFAULT 0,
    magister_mode TEXT NOT NULL DEFAULT 'advisor',   -- advisor | autonomous
    magister_interval INTEGER NOT NULL DEFAULT 180,
    llm_provider TEXT NOT NULL DEFAULT '',
    llm_base_url TEXT NOT NULL DEFAULT '',
    llm_api_key_enc TEXT,
    llm_model TEXT NOT NULL DEFAULT '',
    llm_timeout INTEGER NOT NULL DEFAULT 60,
    llm_temperature REAL NOT NULL DEFAULT 0,
    news_enabled INTEGER NOT NULL DEFAULT 0,
    news_interval INTEGER NOT NULL DEFAULT 3600,
    news_max_searches INTEGER NOT NULL DEFAULT 3,
    jev_mode TEXT NOT NULL DEFAULT '',
    jev_api_key_enc TEXT,
    jev_model TEXT NOT NULL DEFAULT 'jev-latest',
    jev_min_prob REAL NOT NULL DEFAULT 0.5,
    jev_timeout INTEGER NOT NULL DEFAULT 5,
    updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS daily_pnl (
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,                             -- YYYY-MM-DD UTC
    realm TEXT NOT NULL DEFAULT 'paper',
    realized REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day, realm)
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,                      -- per-tenant: ogni utente vede solo i suoi
    kind TEXT NOT NULL,                            -- 'backtest' | 'walkforward' | 'optimize'
    status TEXT NOT NULL DEFAULT 'queued',         -- queued|running|done|error|cancelled
    label TEXT,                                    -- descrizione leggibile (es. "scalper BTCUSDT 60g")
    params_json TEXT,                              -- input del job (strategy, symbol, ...)
    progress REAL NOT NULL DEFAULT 0,              -- 0..100
    progress_msg TEXT,                             -- "finestra 3 di 6"
    result_json TEXT,                             -- output (il risultato del backtest/wf)
    error TEXT,
    seen INTEGER NOT NULL DEFAULT 0,               -- 0 = non ancora visto (per il campanello)
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id, created_at);
CREATE TABLE IF NOT EXISTS llm_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER, bot_id INTEGER, strategy TEXT, symbol TEXT,
    ts INTEGER, kind TEXT,                 -- 'veto' | 'mod_down' | 'mod_up'
    sentiment TEXT, reason TEXT,
    side TEXT, price REAL, stop_loss REAL, take_profit REAL,
    outcome TEXT, outcome_ts INTEGER, outcome_detail TEXT
);
CREATE TABLE IF NOT EXISTS recaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,                    -- 'daily' | 'weekly'
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recaps_user_ts ON recaps(user_id, ts);
CREATE TABLE IF NOT EXISTS llm_calibration (
    user_id INTEGER, scope TEXT, ts INTEGER, stats_json TEXT, note TEXT,
    PRIMARY KEY (user_id, scope)
);
CREATE TABLE IF NOT EXISTS access_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL,
    name TEXT,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending|approved|rejected
    code TEXT,                                 -- codice monouso emesso all'approvazione
    code_used INTEGER NOT NULL DEFAULT 0,
    ip TEXT,
    created_at INTEGER NOT NULL,
    decided_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_access_status ON access_requests(status, created_at);

CREATE TABLE IF NOT EXISTS exchange_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    exchange TEXT NOT NULL,
    account TEXT NOT NULL,
    network TEXT NOT NULL,
    channel TEXT NOT NULL,          -- positions | orders | account
    inst_id TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exev_ts ON exchange_events(ts);
CREATE INDEX IF NOT EXISTS idx_exev_inst ON exchange_events(exchange, inst_id, ts);

CREATE TABLE IF NOT EXISTS momento_storico (
    user_id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    mese TEXT NOT NULL,
    dati TEXT NOT NULL
);
"""

# migrazioni additive per DB esistenti (ALTER idempotenti)
MIGRATIONS = [
    "ALTER TABLE bots ADD COLUMN sentiment_filter INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE bots ADD COLUMN symbol_mode TEXT NOT NULL DEFAULT 'manual'",
    "ALTER TABLE bots ADD COLUMN universe_size INTEGER NOT NULL DEFAULT 10",
    "ALTER TABLE positions ADD COLUMN symbol TEXT",
    "ALTER TABLE positions ADD COLUMN trail_tight INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE positions ADD COLUMN trail_max REAL",
    "ALTER TABLE risk_limits ADD COLUMN shock_guard INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE risk_limits ADD COLUMN shock_active INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE risk_limits ADD COLUMN shock_since INTEGER",
    "ALTER TABLE risk_limits ADD COLUMN shock_reason TEXT",
    "ALTER TABLE risk_limits ADD COLUMN shock_snooze_until INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE positions ADD COLUMN pushed_sl REAL",
    "ALTER TABLE positions ADD COLUMN pushed_tp REAL",
    "ALTER TABLE positions ADD COLUMN sl_ext INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE positions ADD COLUMN tp_ext INTEGER NOT NULL DEFAULT 0",
    "UPDATE positions SET pushed_sl=stop_loss WHERE pushed_sl IS NULL AND stop_loss IS NOT NULL",
    "UPDATE positions SET pushed_tp=take_profit WHERE pushed_tp IS NULL AND take_profit IS NOT NULL",
    "UPDATE positions SET pushed_tp=NULL WHERE pushed_tp IS NOT NULL "
    "AND take_profit IS NOT NULL AND pushed_tp = take_profit",
    "ALTER TABLE trades ADD COLUMN symbol TEXT",
    "ALTER TABLE trades ADD COLUMN llm_note TEXT",
    "ALTER TABLE api_keys ADD COLUMN network TEXT",
    "ALTER TABLE api_keys ADD COLUMN exchange TEXT NOT NULL DEFAULT 'bybit'",
    "ALTER TABLE api_keys ADD COLUMN passphrase_enc TEXT",
    "ALTER TABLE bots ADD COLUMN proximity_json TEXT",
    "ALTER TABLE bots ADD COLUMN symbol_blacklist TEXT",
    "ALTER TABLE bots ADD COLUMN min_margin_pct REAL NOT NULL DEFAULT 0",
    "ALTER TABLE risk_limits ADD COLUMN total_capital_budget REAL NOT NULL DEFAULT 0",
    "ALTER TABLE bots ADD COLUMN max_daily_loss_pct REAL NOT NULL DEFAULT 0",
    "ALTER TABLE bots ADD COLUMN max_abs_loss_pct REAL NOT NULL DEFAULT 0",
    "ALTER TABLE bots ADD COLUMN magister_paused INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE bots ADD COLUMN magister_note TEXT",
    "ALTER TABLE user_settings ADD COLUMN magister_enabled INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN magister_mode TEXT NOT NULL DEFAULT 'advisor'",
    "ALTER TABLE user_settings ADD COLUMN tg_notify_magister INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE bots ADD COLUMN max_positions INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE bots ADD COLUMN max_exposure_usdt REAL NOT NULL DEFAULT 0",
    "ALTER TABLE bots ADD COLUMN sl_cooldown_hours REAL NOT NULL DEFAULT 8",
    "ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0",
    # --- LLM per-utente (ognuno configura il proprio provider) ---
    "ALTER TABLE user_settings ADD COLUMN llm_provider TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE user_settings ADD COLUMN llm_base_url TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE user_settings ADD COLUMN llm_api_key_enc TEXT",
    "ALTER TABLE user_settings ADD COLUMN llm_model TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE trades ADD COLUMN trade_group_id TEXT",
    "ALTER TABLE positions ADD COLUMN trade_group_id TEXT",
    "ALTER TABLE bots ADD COLUMN news_sentiment_filter INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN magister_dual_opinion INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE user_settings ADD COLUMN lang TEXT NOT NULL DEFAULT 'it'",
    "ALTER TABLE user_settings ADD COLUMN onboarding_done INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE access_requests ADD COLUMN lang TEXT NOT NULL DEFAULT 'it'",
    "ALTER TABLE user_settings ADD COLUMN llm_timeout INTEGER NOT NULL DEFAULT 60",
    "ALTER TABLE user_settings ADD COLUMN llm_temperature REAL NOT NULL DEFAULT 0",
    # --- Magister: intervallo di valutazione per-utente (secondi) ---
    "ALTER TABLE user_settings ADD COLUMN magister_interval INTEGER NOT NULL DEFAULT 180",
    # --- News feed per-utente ---
    "ALTER TABLE user_settings ADD COLUMN news_enabled INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN news_interval INTEGER NOT NULL DEFAULT 3600",
    "ALTER TABLE user_settings ADD COLUMN news_max_searches INTEGER NOT NULL DEFAULT 3",
    "ALTER TABLE trades ADD COLUMN fee_uscita_corretta INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN magister_bussola INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN magister_eventi INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN magister_cancello INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN magister_bussola_adx REAL NOT NULL DEFAULT 25",
    "ALTER TABLE user_settings ADD COLUMN recap_daily INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN recap_weekly INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN recap_daily_last INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN recap_weekly_last INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE user_settings ADD COLUMN jev_mode TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE user_settings ADD COLUMN jev_api_key_enc TEXT",
    "ALTER TABLE user_settings ADD COLUMN jev_model TEXT NOT NULL DEFAULT 'jev-latest'",
    "ALTER TABLE user_settings ADD COLUMN jev_min_prob REAL NOT NULL DEFAULT 0.5",
    "ALTER TABLE user_settings ADD COLUMN jev_timeout INTEGER NOT NULL DEFAULT 5",
    "ALTER TABLE bots ADD COLUMN magister_preset TEXT",
    "ALTER TABLE bots ADD COLUMN magister_orig_params TEXT",
    # toggle per-tenant, OFF di default: la ricalibrazione automatica dell'aggressività
    # è opt-in (autonomia in più, non redditività garantita: va accesa consapevolmente).
    "ALTER TABLE user_settings ADD COLUMN magister_recalibrate INTEGER NOT NULL DEFAULT 0",
    # preset applicato, per la riga di log (visibile nella cronologia Magister)
    "ALTER TABLE magister_log ADD COLUMN preset TEXT",
    "ALTER TABLE magister_log ADD COLUMN adx REAL",
    "ALTER TABLE magister_log ADD COLUMN atr_pct REAL",
    "ALTER TABLE magister_log ADD COLUMN bb_width_pct REAL",
    "ALTER TABLE positions ADD COLUMN real_margin REAL",
    "ALTER TABLE positions ADD COLUMN real_leverage REAL",
    "ALTER TABLE positions ADD COLUMN real_liq_price REAL",
    "ALTER TABLE positions ADD COLUMN real_upnl REAL",
    "ALTER TABLE positions ADD COLUMN real_mark REAL",
    "ALTER TABLE positions ADD COLUMN real_ts INTEGER",
    "ALTER TABLE bots ADD COLUMN crypto_only INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE positions ADD COLUMN adopted INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE positions ADD COLUMN entry_src TEXT",
    "ALTER TABLE positions ADD COLUMN pos_id TEXT",
    "ALTER TABLE trades ADD COLUMN pos_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_trades_posid ON trades(pos_id)",
    "ALTER TABLE user_settings ADD COLUMN magister_confirm_min INTEGER NOT NULL DEFAULT 60",
    "ALTER TABLE positions ADD COLUMN mfe_pct REAL",
    "ALTER TABLE positions ADD COLUMN mae_pct REAL",
    "ALTER TABLE positions ADD COLUMN diary_json TEXT",
    "ALTER TABLE trades ADD COLUMN mfe_pct REAL",
    "ALTER TABLE trades ADD COLUMN mae_pct REAL",
    "ALTER TABLE trades ADD COLUMN diary_json TEXT",
    "ALTER TABLE trades ADD COLUMN escursione_tf TEXT",
]


def get_db() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(Config.DB_PATH, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        conn.execute("PRAGMA cache_size=-65536")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA mmap_size=268435456")
        _local.conn = conn
    return conn


def _migrate_positions_multi(conn):
    """Ricostruisce la tabella positions per supportare PIÙ posizioni per bot.
    Il vecchio schema aveva bot_id come PRIMARY KEY (una sola riga per bot).
    Il nuovo ha un id autoincrement + UNIQUE(bot_id, symbol). Idempotente:
    se la tabella è già nel formato nuovo, non fa nulla."""
    # la tabella è già nuova se ha una colonna 'id'
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(positions)").fetchall()]
    if "id" in cols:
        return  # già migrata
    # ricostruzione: rinomino, creo nuova, copio i dati (solo posizioni vive), elimino vecchia
    conn.executescript("""
        ALTER TABLE positions RENAME TO positions_old;
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id INTEGER NOT NULL REFERENCES bots(id),
            user_id INTEGER NOT NULL,
            side TEXT, qty REAL NOT NULL DEFAULT 0,
            entry_price REAL, stop_loss REAL, take_profit REAL,
            opened_at INTEGER, updated_at INTEGER, symbol TEXT,
            UNIQUE(bot_id, symbol)
        );
        INSERT INTO positions (bot_id,user_id,side,qty,entry_price,stop_loss,take_profit,opened_at,updated_at,symbol)
            SELECT bot_id,user_id,side,qty,entry_price,stop_loss,take_profit,opened_at,updated_at,symbol
            FROM positions_old WHERE qty > 0;
        DROP TABLE positions_old;
        CREATE INDEX IF NOT EXISTS idx_positions_bot ON positions(bot_id);
    """)


def _backfill_trend_trailing(conn):
    """Migrazione DATI idempotente: scrive ESPLICITAMENTE i parametri del trailing a due
    stadi (trail_tighten_atr, atr_trail_tight) nei bot 'trend' esistenti che ancora non li
    hanno nel params_json. Motivo di progetto: la feature non deve dipendere da un default
    'silenzioso' nel codice (che cambierebbe il comportamento di bot già configurati senza
    lasciarne traccia). Dopo questa migrazione ogni bot trend ha i suoi valori SALVATI e
    visibili nel pannello, e la sua configurazione resta riproducibile tra i deploy. Non
    sovrascrive valori già impostati dall'utente (idempotente)."""
    import json as _json
    rows = conn.execute("SELECT id, params_json FROM bots WHERE strategy='trend'").fetchall()
    for r in rows:
        try:
            p = _json.loads(r["params_json"] or "{}")
        except Exception:
            p = {}
        changed = False
        if "trail_tighten_atr" not in p:
            p["trail_tighten_atr"] = 4.0; changed = True
        if "atr_trail_tight" not in p:
            p["atr_trail_tight"] = 1.2; changed = True
        if changed:
            conn.execute("UPDATE bots SET params_json=? WHERE id=?", (_json.dumps(p), r["id"]))


def _backfill_confirm_on_close(conn):
    """Migrazione DATI idempotente:"""
    import json as _json
    rows = conn.execute("SELECT id, params_json FROM bots "
                        "WHERE strategy IN ('scalper','meanrev','trend','dca')").fetchall()
    for r in rows:
        try:
            p = _json.loads(r["params_json"] or "{}")
        except Exception:
            p = {}
        if "confirm_on_close" not in p:
            p["confirm_on_close"] = 0
            conn.execute("UPDATE bots SET params_json=? WHERE id=?",
                         (_json.dumps(p), r["id"]))


def _backfill_min_liquidity(conn):
    """scrive ESPLICITAMENTE min_liquidity_musdt=0
    nei bot ESISTENTI delle strategie AUTO-capaci che non hanno la chiave."""
    import json as _json
    rows = conn.execute("SELECT id, params_json FROM bots "
                        "WHERE strategy IN ('scalper','meanrev','trend','dca')").fetchall()
    fixed = 0
    for r in rows:
        try:
            p = _json.loads(r["params_json"] or "{}")
        except Exception:
            continue
        if "min_liquidity_musdt" not in p:
            p["min_liquidity_musdt"] = 0
            conn.execute("UPDATE bots SET params_json=? WHERE id=?",
                         (_json.dumps(p), r["id"]))
            fixed += 1
    if fixed:
        conn.commit()

def _correggi_fee_uscita(conn):
    """    Le chiusure registrate quando stop o take profit scattano sull'exchange (le uniche
    righe di chiusura reali senza `exchange_order_id`) portavano la commissione
    dell'intera posizione, mentre quella d'ingresso era gia' nella riga d'apertura (vedi
    `commissione_uscita` in engine/manager.py). Qui si toglie, riga per riga, la somma
    delle commissioni d'ingresso dello stesso trade, mai sotto zero, e si marca la riga
    con `fee_uscita_corretta = 1`: una seconda esecuzione non trova piu' niente da fare.
    Il PnL non si tocca: era gia' giusto, arriva netto dall'exchange.
    Righe senza trade collegato: si marcano senza cambiarle (non c'e' un ingresso certo
    da togliere)."""
    righe = conn.execute(
        "SELECT id, fee, trade_group_id FROM trades WHERE realized_pnl IS NOT NULL "
        "AND paper = 0 AND exchange_order_id IS NULL AND fee_uscita_corretta = 0 "
        # solo le causali del percorso delle chiusure avvenute sull'exchange: una riga
        # con una causale diversa, anche senza numero d'ordine, non si tocca
        "AND (reason LIKE '%nativo eseguito su%' OR reason LIKE 'chiusa sull''exchange%' "
        "OR reason LIKE 'chiusa dallo stop nativo%')").fetchall()
    for r in righe:
        nuova = r["fee"]
        if r["trade_group_id"] and r["fee"] is not None:
            ing = conn.execute("SELECT SUM(fee) AS f, COUNT(*) AS n FROM trades "
                               "WHERE trade_group_id=? AND realized_pnl IS NULL",
                               (r["trade_group_id"],)).fetchone()
            if ing and ing["n"]:
                nuova = max(0.0, abs(float(r["fee"])) - abs(float(ing["f"] or 0)))
        conn.execute("UPDATE trades SET fee=?, fee_uscita_corretta=1 WHERE id=?", (nuova, r["id"]))
    if righe:
        conn.commit()


def _migrate_trades_price_nullable(conn):
    """`trades.price` deve accettare NULL."""
    cols = conn.execute("PRAGMA table_info(trades)").fetchall()
    price_col = next((c for c in cols if c[1] == "price"), None)
    if price_col is None or not price_col[3]:      # colonna assente o gia' nullable
        return
    conn.execute("ALTER TABLE trades RENAME TO trades_old_v331")
    conn.execute("""CREATE TABLE trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bot_id INTEGER NOT NULL REFERENCES bots(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        ts INTEGER NOT NULL,
        side TEXT NOT NULL,
        qty REAL NOT NULL,
        price REAL,
        fee REAL NOT NULL DEFAULT 0,
        realized_pnl REAL,
        reason TEXT,
        paper INTEGER NOT NULL DEFAULT 1,
        exchange_order_id TEXT,
        symbol TEXT,
        trade_group_id TEXT
    )""")
    conn.execute("""INSERT INTO trades (id,bot_id,user_id,ts,side,qty,price,fee,
                    realized_pnl,reason,paper,exchange_order_id,symbol,trade_group_id)
                    SELECT id,bot_id,user_id,ts,side,qty,price,fee,realized_pnl,reason,
                    paper,exchange_order_id,symbol,trade_group_id FROM trades_old_v331""")
    conn.execute("DROP TABLE trades_old_v331")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_bot ON trades(bot_id, ts)")
    conn.commit()


def _migrate_daily_pnl_realm(conn):
    """    Conseguenza sul kill switch:"""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(daily_pnl)")]
    if not cols or "realm" in cols:
        return
    conn.execute("ALTER TABLE daily_pnl RENAME TO daily_pnl_old")
    conn.execute("""CREATE TABLE daily_pnl (
        user_id INTEGER NOT NULL,
        day TEXT NOT NULL,
        realm TEXT NOT NULL DEFAULT 'paper',
        realized REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day, realm)
    )""")
    conn.execute("INSERT INTO daily_pnl (user_id, day, realm, realized) "
                 "SELECT user_id, day, 'mainnet', realized FROM daily_pnl_old")
    conn.execute("DROP TABLE daily_pnl_old")
    conn.commit()


def _aggiungi_pnl_base(conn):
    """Colonna `pnl_base`: PnL gia' realizzato quando il capitale del bot e' stato deciso.

    La size si riduce con le perdite successive a quel momento. Ai bot esistenti si da' il
    PnL di oggi: si parte dal capitale che l'utente vede, non dalle perdite gia' assorbite."""
    if any(r[1] == "pnl_base" for r in conn.execute("PRAGMA table_info(bots)")):
        return
    conn.execute("ALTER TABLE bots ADD COLUMN pnl_base REAL")
    conn.execute("UPDATE bots SET pnl_base=(SELECT COALESCE(SUM(COALESCE(t.realized_pnl,0)),0) "
                 "FROM trades t WHERE t.bot_id=bots.id)")


def init_db():
    conn = get_db()
    conn.executescript(SCHEMA)
    for mig in MIGRATIONS:
        try:
            conn.execute(mig)
        except sqlite3.OperationalError:
            pass  # colonna già presente
    try:
        _migrate_positions_multi(conn)
    except sqlite3.OperationalError:
        pass
    try:
        _migrate_daily_pnl_realm(conn)
    except sqlite3.OperationalError:
        pass
    try:
        _migrate_trades_price_nullable(conn)
    except sqlite3.OperationalError:
        pass
    try:
        _backfill_trend_trailing(conn)
    except sqlite3.OperationalError:
        pass
    try:
        _backfill_confirm_on_close(conn)
        _backfill_min_liquidity(conn)
    except sqlite3.OperationalError:
        pass
    try:
        _correggi_fee_uscita(conn)
    except sqlite3.OperationalError:
        pass
    _aggiungi_pnl_base(conn)
    for ind in ("idx_equity_utente ON equity_snapshots(user_id, ts)",
                "idx_trades_gruppo ON trades(trade_group_id)",
                "idx_trades_utente ON trades(user_id, ts)"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS {ind}")
    conn.commit()


def q(sql, args=(), one=False, commit=False):
    conn = get_db()
    try:
        cur = conn.execute(sql, args)
        if commit:
            conn.commit()
    except Exception:
        # Una scrittura fallita lascia la transazione aperta e tiene il blocco sul database:
        # senza rollback nessun altro bot potrebbe piu' scrivere.
        if conn.in_transaction:
            conn.rollback()
        raise
    if commit:
        _local.last_rowcount = cur.rowcount
        return cur.lastrowid
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def q_rowcount() -> int:
    """Numero di righe toccate dall'ultimo q(..., commit=True) DI QUESTO THREAD."""
    return getattr(_local, "last_rowcount", 0)


def now() -> int:
    return int(time.time())
