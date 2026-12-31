"""Utente:  i PROPRI bot (solo configurazione, niente runtime), user_settings
         (senza segreti) e risk_limits.
Admin:   la configurazione di sistema che gestisce (registrazione, SMTP senza
         password, template email di approvazione).

I SEGRETI non sono MAI inclusi nel file (chiavi API, token LLM/Telegram/CryptoPanic,
password SMTP): vanno reinseriti dopo l'import. Questo rende il file sicuro da
conservare e indipendente dal FERNET_KEY. Oltre alle colonne elencate, viene scartata
d'ufficio QUALSIASI colonna che finisce in `_enc`: cosi' un segreto aggiunto in futuro
non puo' finire nel backup per dimenticanza.

L'import e' ADDITIVO e prudente: i bot arrivano in stato 'stopped' (mai in
trading), senza chiave API collegata; i nomi in conflitto vengono rinominati per
non sovrascrivere nulla. Rispetta il modello privacy: l'admin non vede/tocca i
dati di trading degli utenti (ognuno fa il backup dei propri)."""
from flask import Blueprint, request, jsonify, session
from db import q, now
from security import login_required, current_user_id, current_user_role

bp = Blueprint("backup", __name__, url_prefix="/api/backup")

BACKUP_VERSION = 2   # v2: export completo per costruzione (v1 resta importabile)

# --- COSA NON ESPORTARE (tutto il resto e' configurazione e va nel backup) ---
# bots: identita' + stato runtime. NB magister_paused/magister_note sono stato deciso
# dal Magister a runtime, non configurazione dell'utente.
_BOT_SKIP = {"id", "user_id", "api_key_id", "status", "status_detail",
             "last_heartbeat", "created_at", "magister_paused", "magister_note"}
# user_settings: identita' + segreti (piu' la regola *_enc, vedi _export_row)
_US_DROP = {"user_id", "updated_at", "tg_bot_token_enc",
            "cryptopanic_token_enc", "llm_api_key_enc"}
# risk_limits: identita' + kill switch (stato runtime, non un limite configurato)
_RL_SKIP = {"user_id", "updated_at", "kill_switch", "kill_switch_reason"}
# app_config (admin): segreti + runtime
_ADMIN_SKIP = {"smtp_pass_enc", "access_alert_ts"}


def _table_cols(table: str) -> list:
    """Colonne REALI della tabella (PRAGMA), non una lista cablata che invecchia."""
    return [r["name"] for r in q(f"PRAGMA table_info({table})")]


def _cfg_cols(table: str, skip: set) -> list:
    """Colonne di configurazione: tutte tranne le escluse e tranne i segreti (*_enc)."""
    return [c for c in _table_cols(table) if c not in skip and not c.endswith("_enc")]


def _export_row(row, cols: list) -> dict:
    if row is None:
        return {}
    keys = row.keys()
    return {c: row[c] for c in cols if c in keys}


@bp.get("/export")
@login_required
def export_backup():
    base = {"app": "tradewbot", "backup_version": BACKUP_VERSION, "exported_at": now()}

    if current_user_role() == "admin":
        rows = q("SELECT key, value FROM app_config")
        cfg = {r["key"]: r["value"] for r in rows
               if r["key"] not in _ADMIN_SKIP and not r["key"].endswith("_enc")}
        base.update({"kind": "admin", "config": cfg})
        return jsonify(base)

    uid = current_user_id()
    bot_cols = _cfg_cols("bots", _BOT_SKIP)
    bots = [_export_row(b, bot_cols)
            for b in q("SELECT * FROM bots WHERE user_id=? ORDER BY id", (uid,))]

    settings = _export_row(q("SELECT * FROM user_settings WHERE user_id=?", (uid,), one=True),
                           _cfg_cols("user_settings", _US_DROP))
    risk = _export_row(q("SELECT * FROM risk_limits WHERE user_id=?", (uid,), one=True),
                       _cfg_cols("risk_limits", _RL_SKIP))

    # chiavi API: solo PROMEMORIA di cosa ricreare (mai i segreti). La rete va letta dalla
    # colonna `network`: prima si deduceva da `testnet` e una chiave Bitget 'demo' veniva
    # esportata come 'main' (Bitget non ha testnet). Aggiunto anche l'exchange.
    keys_info = [{"label": k["label"], "exchange": k["exchange"] or "bybit",
                  "network": k["network"] or ("testnet" if k["testnet"] else "mainnet")}
                 for k in q("SELECT label, exchange, network, testnet FROM api_keys "
                            "WHERE user_id=? ORDER BY id", (uid,))]

    base.update({"kind": "user", "username": session.get("username"),
                 "bots": bots, "settings": settings, "risk": risk,
                 "api_keys_info": keys_info})
    return jsonify(base)


@bp.post("/import")
@login_required
def import_backup():
    data = request.get_json(silent=True) or {}
    if data.get("app") != "tradewbot" or "kind" not in data:
        return jsonify({"error": "file di backup non valido"}), 400
    try:
        if int(data.get("backup_version") or 0) > BACKUP_VERSION:
            return jsonify({"error": "backup creato con una versione piu' recente dell'app"}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "file di backup non valido"}), 400

    role = current_user_role()
    kind = data.get("kind")
    if role == "admin" and kind != "admin":
        return jsonify({"error": "questo e' un backup utente: importalo da un account utente"}), 400
    if role != "admin" and kind != "user":
        return jsonify({"error": "questo e' un backup admin: importalo dall'account amministratore"}), 400

    # ---------------- import ADMIN ----------------
    if kind == "admin":
        cfg = data.get("config") or {}
        n = 0
        for k, v in cfg.items():
            if v is None or k in _ADMIN_SKIP or str(k).endswith("_enc"):
                continue
            q("INSERT INTO app_config (key, value, updated_at) VALUES (?,?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
              (str(k), str(v), now()), commit=True)
            n += 1
        return jsonify({"ok": True, "kind": "admin", "restored_keys": n})

    # ---------------- import UTENTE ----------------
    uid = current_user_id()

    # settings (colonne reali della tabella, NON da una riga che potrebbe non
    # esistere ancora: altrimenti per un utente senza user_settings l'import
    # verrebbe saltato del tutto)
    us_cols = set(_cfg_cols("user_settings", _US_DROP))
    settings = data.get("settings") or {}
    set_cols = [c for c in settings if c in us_cols]
    if set_cols:
        q("INSERT OR IGNORE INTO user_settings (user_id, updated_at) VALUES (?,?)",
          (uid, now()), commit=True)
        assign = ", ".join(f"{c}=?" for c in set_cols) + ", updated_at=?"
        q(f"UPDATE user_settings SET {assign} WHERE user_id=?",
          tuple([settings[c] for c in set_cols] + [now(), uid]), commit=True)

    # risk_limits
    rl_cols = set(_cfg_cols("risk_limits", _RL_SKIP))
    risk = data.get("risk") or {}
    risk_cols = [c for c in risk if c in rl_cols]
    if risk_cols:
        q("INSERT OR IGNORE INTO risk_limits (user_id, updated_at) VALUES (?,?)",
          (uid, now()), commit=True)
        assign = ", ".join(f"{c}=?" for c in risk_cols) + ", updated_at=?"
        q(f"UPDATE risk_limits SET {assign} WHERE user_id=?",
          tuple([risk[c] for c in risk_cols] + [now(), uid]), commit=True)

    # bot (additivi, in stato 'stopped', senza chiave API, no overwrite).
    # Le colonne accettate si ricavano dalla tabella: un backup v2 porta tutta la
    # configurazione, un backup v1 ne porta meno e viene importato lo stesso.
    bot_cols_ok = set(_cfg_cols("bots", _BOT_SKIP))
    existing_names = {r["name"] for r in q("SELECT name FROM bots WHERE user_id=?", (uid,))}
    imported = 0
    for b in (data.get("bots") or []):
        cols = [c for c in b if c in bot_cols_ok]
        if "name" not in cols:
            continue
        name = str(b.get("name") or "bot")
        newname, i = name, 2
        while newname in existing_names:
            newname = f"{name} (import {i})"
            i += 1
        existing_names.add(newname)
        vals = [(newname if c == "name" else b.get(c)) for c in cols]
        insert_cols = ["user_id"] + cols + ["status", "created_at"]
        ph = ",".join("?" * len(insert_cols))
        q(f"INSERT INTO bots ({','.join(insert_cols)}) VALUES ({ph})",
          tuple([uid] + vals + ["stopped", now()]), commit=True)
        imported += 1

    return jsonify({"ok": True, "kind": "user", "imported_bots": imported,
                    "settings_restored": bool(set_cols), "risk_restored": bool(risk_cols)})
