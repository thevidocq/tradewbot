"""Sistema di job in background per TRADEWBOT.

I backtest/walk-forward (e in futuro l'ottimizzazione) possono durare da secondi a minuti.
Eseguirli sincroni bloccherebbe l'interfaccia. Questo modulo li mette in coda e li fa girare
su un pool di worker thread, con stato PERSISTENTE su DB (sopravvivono al riavvio).

Principi:
- PER-TENANT: ogni job ha un user_id; le API filtrano sempre per utente. Un utente non vede
  né tocca i job di un altro.
- PERSISTENTE: lo stato vive nella tabella `jobs`. Al riavvio, i job 'running' rimasti a metà
  vengono marcati 'error' (il processo che li eseguiva è morto) e quelli 'queued' ripartono.
- POOL CONFIGURABILE: BACKTEST_WORKERS worker. Ogni worker pesca un job 'queued' e lo esegue.
- NON blocca i bot: i worker sono thread separati come i bot; col default basso (2) restano
  core liberi per bot/Magister/interfaccia.

I job pesanti (ottimizzazione completa) useranno lo stesso sistema in una fase successiva.
"""
import os
import json
import threading
import time
import queue as _queue

from db import q, get_db, safe_json_dumps
from config import Config

import logging
log = logging.getLogger("jobs")

_pool_started = False
_pool_lock = threading.Lock()
_wake = threading.Event()


def _now() -> int:
    return int(time.time())


# --- registry degli handler: kind -> funzione(job_id, params, progress_cb) -> dict risultato ---
_HANDLERS = {}


def register_handler(kind: str, fn):
    _HANDLERS[kind] = fn


def enqueue(user_id: int, kind: str, label: str, params: dict) -> int:
    """Mette un job in coda. Ritorna il job_id. Per-tenant: il job è legato a user_id."""
    jid = q("INSERT INTO jobs (user_id, kind, status, label, params_json, created_at) "
            "VALUES (?,?,'queued',?,?,?)",
            (user_id, kind, label, json.dumps(params or {}), _now()), commit=True)
    _wake.set()
    return jid


JOB_MAX_RUNTIME_S = int(os.getenv("JOB_MAX_RUNTIME_S", str(3 * 3600)))   # 3h di default


def _reap_stuck_jobs():
    """Marca 'error' i job 'running' da piu' di JOB_MAX_RUNTIME_S."""
    try:
        cutoff = _now() - JOB_MAX_RUNTIME_S
        conn = get_db()
        cur = conn.execute(
            "UPDATE jobs SET status='error', error=?, finished_at=? "
            "WHERE status='running' AND started_at IS NOT NULL AND started_at < ?",
            (f"interrotto: oltre il tempo massimo ({JOB_MAX_RUNTIME_S}s)", _now(), cutoff))
        conn.commit()
        if cur.rowcount:
            log.warning("reaper: %d job bloccati da >%ds -> error", cur.rowcount,
                        JOB_MAX_RUNTIME_S)
    except Exception as e:
        log.warning("reap stuck jobs fallito: %s", e)


def _claim_next_job():
    """Atomicamente prende il prossimo job 'queued' e lo marca 'running'. Ritorna la riga o None.
    L'atomicità (UPDATE ... WHERE status='queued') evita che due worker prendano lo stesso job."""
    _reap_stuck_jobs()
    conn = get_db()
    # cerco il più vecchio job queued
    row = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
    if not row:
        return None
    # provo a 'prenderlo': l'UPDATE condizionato è la guardia di concorrenza
    cur = conn.execute("UPDATE jobs SET status='running', started_at=? "
                       "WHERE id=? AND status='queued'", (_now(), row["id"]))
    conn.commit()
    if cur.rowcount == 0:
        return None   # un altro worker l'ha preso un attimo prima
    return conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()


def _update_progress(job_id: int, progress: float, msg: str = None):
    q("UPDATE jobs SET progress=?, progress_msg=? WHERE id=?",
      (max(0.0, min(100.0, progress)), msg, job_id), commit=True)


def _finish(job_id: int, result: dict):
    q("UPDATE jobs SET status='done', progress=100, result_json=?, finished_at=?, seen=0 "
      "WHERE id=?", (safe_json_dumps(result), _now(), job_id), commit=True)


def _fail(job_id: int, err: str):
    q("UPDATE jobs SET status='error', error=?, finished_at=?, seen=0 WHERE id=?",
      (str(err)[:500], _now(), job_id), commit=True)


def _worker_loop(idx: int):
    while True:
        job = _claim_next_job()
        if job is None:
            _wake.wait(timeout=5)   # niente lavoro: dormo finché non mi svegliano o 5s
            _wake.clear()
            continue
        jid = job["id"]
        kind = job["kind"]
        handler = _HANDLERS.get(kind)
        if not handler:
            _fail(jid, f"nessun handler per il job '{kind}'")
            continue
        try:
            params = json.loads(job["params_json"] or "{}")
            cb = lambda p, m=None, _j=jid: _update_progress(_j, p, m)
            result = handler(jid, params, cb)
            _finish(jid, result)
            log.info("job %s (%s) completato", jid, kind)
        except Exception as e:
            log.warning("job %s (%s) fallito: %s", jid, kind, e)
            _fail(jid, str(e))


def _recover_stale_jobs():
    """Al boot: i job 'running' rimasti da un processo morto vanno marcati error; i 'queued'
    restano e ripartono."""
    try:
        conn = get_db()
        cur = conn.execute("UPDATE jobs SET status='error', error='interrotto da riavvio "
                           "server', finished_at=? WHERE status='running'", (_now(),))
        conn.commit()
        if cur.rowcount:
            log.info("recuperati %d job 'running' orfani -> error", cur.rowcount)
    except Exception as e:
        log.warning("recover stale jobs fallito: %s", e)


def start_pool():
    """Avvia il pool di worker (una sola volta per processo)."""
    global _pool_started
    with _pool_lock:
        if _pool_started:
            return
        _recover_stale_jobs()
        n = Config.BACKTEST_WORKERS
        for i in range(n):
            t = threading.Thread(target=_worker_loop, args=(i,), daemon=True,
                                 name=f"jobworker-{i}")
            t.start()
        _pool_started = True
        # se ci sono job queued rimasti dal boot, sveglio i worker
        _wake.set()
        log.info("job pool avviato: %d worker", n)


# --- API per i blueprint (sempre per-tenant) ---

def list_jobs(user_id: int, limit: int = 50) -> list:
    rows = q("SELECT id, kind, status, label, progress, progress_msg, error, seen, "
             "created_at, started_at, finished_at FROM jobs WHERE user_id=? "
             "ORDER BY id DESC LIMIT ?", (user_id, limit))
    return [dict(r) for r in rows]


def get_job(user_id: int, job_id: int) -> dict | None:
    row = q("SELECT * FROM jobs WHERE id=? AND user_id=?", (job_id, user_id), one=True)
    if not row:
        return None
    d = dict(row)
    if d.get("result_json"):
        try:
            d["result"] = json.loads(d["result_json"])
        except Exception:
            d["result"] = None
    d.pop("result_json", None)
    if d.get("params_json"):
        try:
            d["params"] = json.loads(d["params_json"])
        except Exception:
            d["params"] = None
    d.pop("params_json", None)
    return d


def unseen_count(user_id: int) -> int:
    """Quanti job finiti (done/error) non ancora visti: per il campanello."""
    row = q("SELECT COUNT(*) AS c FROM jobs WHERE user_id=? AND seen=0 "
            "AND status IN ('done','error')", (user_id,), one=True)
    return row["c"] if row else 0


def mark_seen(user_id: int, job_id: int = None):
    """Segna come visti i job finiti (tutti, o uno specifico). Per-tenant."""
    if job_id is not None:
        q("UPDATE jobs SET seen=1 WHERE id=? AND user_id=?", (job_id, user_id), commit=True)
    else:
        q("UPDATE jobs SET seen=1 WHERE user_id=? AND status IN ('done','error')",
          (user_id,), commit=True)


def cancel_job(user_id: int, job_id: int) -> bool:
    """Cancella un job SOLO se è ancora in coda (queued). Un job già running non si interrompe
    a metà in modo pulito qui (semplicità). Per-tenant."""
    conn = get_db()
    cur = conn.execute("UPDATE jobs SET status='cancelled', finished_at=? "
                       "WHERE id=? AND user_id=? AND status='queued'", (_now(), job_id, user_id))
    conn.commit()
    return cur.rowcount > 0


# --- handler dei job: traducono i params in chiamate al motore esistente ---

def _dimensioni(params: dict) -> dict:
    """Tetto per posizione dell'utente e slot: servono a dimensionare come il motore."""
    return {"max_position_pct": float(params.get("max_position_pct") or 0) or None,
            "n_slot": max(1, min(int(params.get("max_positions") or 1), 5))}


def _h_backtest(job_id, params, progress):
    from engine.backtest import run_backtest
    if not params.get("strategy"):
        raise ValueError("parametri job incompleti: manca la strategia")
    progress(10, "scarico storico…")
    res = run_backtest(
        params["strategy"], params.get("params") or {},
        (params.get("symbol") or "BTCUSDT").upper(),
        days=max(1, min(int(params.get("days", 30)), 90)),
        market=params.get("market", "linear"),
        leverage=max(1.0, min(float(params.get("leverage", 1)), 25.0)),
        capital=max(10.0, float(params.get("capital", 1000))),
        min_margin_pct=float(params.get("min_margin_pct", 0) or 0),
        exchange=(params.get("exchange") or "bybit"),
        network=(params.get("network") or ""), **_dimensioni(params))
    progress(100, "fatto")
    return res


def _h_walkforward(job_id, params, progress):
    from engine.walkforward import run_walkforward
    if not params.get("strategy"):
        raise ValueError("parametri job incompleti: manca la strategia")
    progress(10, "scarico storico…")
    res = run_walkforward(
        params["strategy"], params.get("params") or {},
        (params.get("symbol") or "BTCUSDT").upper(),
        days=max(2, min(int(params.get("days", 60)), 90)),
        market=params.get("market", "linear"),
        leverage=max(1.0, min(float(params.get("leverage", 1)), 25.0)),
        capital=max(10.0, float(params.get("capital", 1000))),
        min_margin_pct=float(params.get("min_margin_pct", 0) or 0),
        n_windows=max(2, min(int(params.get("n_windows", 6)), 12)),
        exchange=(params.get("exchange") or "bybit"),
        network=(params.get("network") or ""), **_dimensioni(params))
    progress(100, "fatto")
    return res


def _h_walkforward_full(job_id, params, progress):
    from engine.walkforward_full import run_walkforward_full
    if not params.get("strategy"):
        raise ValueError("parametri job incompleti: manca la strategia")
    symbol = (params.get("symbol") or "BTCUSDT").upper()

    # --- MODALITÀ AUTO: cicla sui top N symbol per liquidità del mercato ---
    if symbol == "AUTO":
        from engine.scanner import top_symbols
        market = params.get("market", "linear")
        n = max(1, min(int(params.get("universe_size", 10)), 20))
        try:
            _wf_ex = (params.get("exchange") or "bybit")
            tops = top_symbols(market if market in ("linear", "spot") else "linear", n,
                               exchange=_wf_ex, network=(params.get("network") or None))
        except Exception as e:
            raise ValueError(f"impossibile recuperare i symbol più liquidi: {e}")
        syms = [t["symbol"].upper() for t in (tops or []) if t.get("symbol")][:n]
        if not syms:
            raise ValueError("impossibile recuperare i symbol più liquidi dal mercato "
                             "(API non disponibile): riprova o indica un symbol specifico")
        results = []
        for idx, sym in enumerate(syms):
            base = 100.0 * idx / len(syms)
            def sub_progress(p, m=None, _b=base, _n=len(syms), _i=idx, _s=sym):
                progress(_b + p / _n, f"[{_i+1}/{_n}] {_s}: {m or ''}")
            progress(base, f"[{idx+1}/{len(syms)}] {sym}: avvio…")
            try:
                r = run_walkforward_full(
                    params["strategy"], params.get("params") or {}, sym,
                    days=max(2, min(int(params.get("days", 90)), 90)),
                    market=market,
                    leverage=max(1.0, min(float(params.get("leverage", 1)), 25.0)),
                    capital=max(10.0, float(params.get("capital", 1000))),
                    min_margin_pct=float(params.get("min_margin_pct", 0) or 0),
                    n_windows=max(2, min(int(params.get("n_windows", 5)), 8)),
                    progress=sub_progress, exchange=(params.get("exchange") or "bybit"),
                    network=(params.get("network") or ""), tentativi=len(syms),
                    **_dimensioni(params))
                avg_tr = (sum(w["test_trades"] for w in r["windows"]) / len(r["windows"])
                          if r["windows"] else 0)
                results.append({
                    "symbol": sym, "ok": True,
                    "verdict": r["verdict"], "verdict_label": r["verdict_label"],
                    "total_return_pct": r["total_return_pct"],
                    "avg_return_pct": r["avg_return_pct"],
                    "std_return_pct": r["std_return_pct"],
                    "windows_positive": r["windows_positive"], "n_windows": r["n_windows"],
                    "avg_trades": round(avg_tr, 1),
                    "suggested_params": r.get("suggested_params", {}),
                    "full": r,
                })
                log.info("WF AUTO [%d/%d] %s: %s (%.2f%%, %d/%d fin, %.1f op/fin)",
                         idx + 1, len(syms), sym, r["verdict"], r["total_return_pct"],
                         r["windows_positive"], r["n_windows"], round(avg_tr, 1))
            except Exception as e:
                results.append({"symbol": sym, "ok": False, "error": str(e)[:200]})
                log.warning("WF AUTO [%d/%d] %s scartato: %s", idx + 1, len(syms), sym, str(e)[:150])
        progress(100, "fatto")
        # ordino: prima gli strumenti robusti CON campione adeguato, poi il resto.
        # il campione insufficiente (avg_trades < 6) declassa, coerente con la UI.
        rank = {"regge": 0, "fragile": 1, "non_regge": 2, "scarso": 3}
        def _sortkey(x):
            if not x["ok"]:
                return (9, 9, 0)
            insufficient = (x.get("avg_trades") or 0) < 6
            base_rank = rank.get(x.get("verdict"), 5)
            # se campione insufficiente, spingo in basso (come 'non_regge')
            eff_rank = max(base_rank, 2) if insufficient else base_rank
            return (0, eff_rank, -(x.get("total_return_pct") or -999))
        results.sort(key=_sortkey)
        return {
            "mode": "auto", "strategy": params["strategy"],
            "n_symbols": len(syms), "results": results,
        }

    # --- modalità singola coppia (comportamento normale) ---
    progress(5, "preparo l'ottimizzazione…")
    res = run_walkforward_full(
        params["strategy"], params.get("params") or {},
        symbol,
        days=max(2, min(int(params.get("days", 90)), 90)),
        market=params.get("market", "linear"),
        leverage=max(1.0, min(float(params.get("leverage", 1)), 25.0)),
        capital=max(10.0, float(params.get("capital", 1000))),
        min_margin_pct=float(params.get("min_margin_pct", 0) or 0),
        n_windows=max(2, min(int(params.get("n_windows", 5)), 8)),
        progress=progress, exchange=(params.get("exchange") or "bybit"),
        network=(params.get("network") or ""), **_dimensioni(params))
    progress(100, "fatto")
    return res


register_handler("backtest", _h_backtest)
register_handler("walkforward", _h_walkforward)
register_handler("walkforward_full", _h_walkforward_full)
