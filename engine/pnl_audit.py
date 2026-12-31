import logging
import os
import time

from db import q

log = logging.getLogger("pnl_audit")

# ogni quanto un bot ricontrolla i suoi trade (secondi)
AUDIT_INTERVAL_S = int(os.getenv("PNL_AUDIT_INTERVAL_S", "900"))       # 15 min
# finestra di trade da ricontrollare
AUDIT_WINDOW_S = int(os.getenv("PNL_AUDIT_WINDOW_S", "86400"))         # 24 h
AUDIT_ABS_TOL = float(os.getenv("PNL_AUDIT_ABS_TOL", "0.10"))          # USDT
AUDIT_REL_TOL = float(os.getenv("PNL_AUDIT_REL_TOL", "0.05"))          # 5%

_last_run: dict = {}      # bot_id -> ts ultimo giro


def due(bot_id: int) -> bool:
    """True se questo bot deve rifare il controllo adesso."""
    return (time.time() - _last_run.get(bot_id, 0)) >= AUDIT_INTERVAL_S


def _diverges(db_pnl: float, ex_pnl: float) -> bool:
    d = abs(db_pnl - ex_pnl)
    if d <= AUDIT_ABS_TOL:
        return False
    base = max(abs(ex_pnl), 1e-9)
    return (d / base) > AUDIT_REL_TOL


def completa_chiusure(bot: dict, broker, bot_id: int) -> int:
    """Completa le chiusure rimaste senza PnL perche' lo storico era in ritardo.

    Si scrive solo il numero dell'exchange e solo se il riscontro e' unico: stesso `posId`,
    oppure stessa size, lato e durata di un record che nessun'altra posizione ha usato."""
    from engine.manager import _hist_row_matches
    from engine.risk import record_realized_pnl, bot_realm, _today
    fatte, storico = 0, {}
    for t in q("SELECT * FROM trades WHERE bot_id=? AND paper=0 AND realized_pnl IS NULL "
               "AND reason LIKE 'chiusa sull%' AND ts>=? ORDER BY ts DESC LIMIT 20",
               (bot_id, int(time.time()) - 30 * 86400)):
        sym = t["symbol"]
        if sym not in storico:
            try:
                storico[sym] = broker.get_closed_pnl(sym, 100) or []
            except Exception as e:
                log.info("bot %s: storico %s non leggibile (%s)", bot_id, sym, str(e)[:80])
                storico[sym] = []
        ap = q("SELECT ts FROM trades WHERE trade_group_id=? AND id<? ORDER BY id LIMIT 1",
               (t["trade_group_id"], t["id"]), one=True)
        lato, trovati = ("long" if t["side"] == "sell" else "short"), []
        for h in storico[sym]:
            pid = str(h.get("posId") or "")
            if t["pos_id"]:
                ok = pid == str(t["pos_id"])
            else:
                quando = int(h.get("updatedTime") or 0) // 1000
                ok = bool(ap) and ap["ts"] <= quando <= t["ts"] + 60 \
                    and _hist_row_matches(h, t["qty"], lato, ap["ts"])[0] \
                    and not (pid and q("SELECT 1 FROM closed_hist_used WHERE pos_id=? UNION "
                                       "SELECT 1 FROM trades WHERE pos_id=? LIMIT 1",
                                       (pid, pid), one=True))
            if ok and h.get("closedPnl") is not None:
                trovati.append(h)
        if len(trovati) != 1:
            continue
        h, pnl = trovati[0], float(trovati[0]["closedPnl"])
        q("UPDATE trades SET realized_pnl=?, price=COALESCE(?,price), pos_id=COALESCE(pos_id,?), "
          "reason=reason || ' · PnL recuperato dallo storico' WHERE id=? AND realized_pnl IS NULL",
          (pnl, float(h["avgExitPrice"]) if h.get("avgExitPrice") else None,
           h.get("posId"), t["id"]), commit=True)
        if time.strftime("%Y-%m-%d", time.gmtime(t["ts"])) == _today():
            record_realized_pnl(bot["user_id"], pnl, bot_realm(bot))
        log.warning("bot %s: %s chiusura #%s completata, PnL %+.4f", bot_id, sym, t["id"], pnl)
        fatte += 1
    return fatte


def audit_bot(bot: dict, broker, bot_id: int, notify=None) -> list:
    """Confronta i trade chiusi di recente col registro dell'exchange.

    Ritorna la lista delle divergenze NUOVE (gia' registrate a DB e notificate).
    Best-effort e silenzioso sugli errori: e' un controllo, non deve poter fermare un
    bot ne' interferire col trading. Solo live: sul paper non esiste una controparte.
    """
    _last_run[bot_id] = time.time()
    out = []
    if bot.get("mode") != "live" or not getattr(broker, "get_closed_pnl", None):
        return out
    completa_chiusure(bot, broker, bot_id)
    since = int(time.time()) - AUDIT_WINDOW_S
    rows = q("SELECT id, symbol, qty, realized_pnl, ts, side, reason, price, pos_id FROM trades "
             "WHERE bot_id=? AND ts>=? AND paper=0 AND realized_pnl IS NOT NULL "
             "AND symbol IS NOT NULL ORDER BY ts DESC LIMIT 50",
             (bot_id, since))
    if not rows:
        return out
    # gia' controllati: un trade si esamina una volta sola (il verdetto non cambia)
    done = {r["trade_id"] for r in
            q("SELECT trade_id FROM pnl_audit WHERE bot_id=?", (bot_id,))}
    hist_cache = {}
    for r in rows:
        if r["id"] in done:
            continue
        sym = r["symbol"]
        if sym not in hist_cache:
            try:
                _h = broker.get_closed_pnl(sym, 30)
                hist_cache[sym] = [] if _h is None else _h
            except Exception as e:
                log.info("bot %s: storico %s non leggibile per l'audit (%s)",
                         bot_id, sym, str(e)[:80])
                hist_cache[sym] = []
        best, best_dt = None, None
        _mio_pos = (r["pos_id"] or "").strip() if r["pos_id"] else ""
        if _mio_pos:
            for h in hist_cache[sym]:
                if str(h.get("posId") or "") == _mio_pos:
                    best, best_dt = h, 0
                    break
            if best is None:
                continue
        for h in ([] if best is not None else hist_cache[sym]):
            try:
                hts = int(h.get("updatedTime") or 0) // 1000
            except (TypeError, ValueError):
                continue
            dt = abs(hts - int(r["ts"] or 0))
            if dt > 900:                      # oltre 15 min non e' la stessa chiusura
                continue
            hq = h.get("qty")
            if hq is not None and r["qty"]:
                try:
                    if abs(float(hq) - abs(float(r["qty"]))) > abs(float(r["qty"])) * 0.001:
                        continue
                except (TypeError, ValueError):
                    pass
            _px_ex = h.get("avgExitPrice")
            _px_db = r["price"]
            if _px_ex and _px_db:
                try:
                    if abs(float(_px_ex) - float(_px_db)) > abs(float(_px_db)) * 0.0005:
                        continue          # e' un'ALTRA chiusura, non la nostra
                except (TypeError, ValueError):
                    pass
            elif dt > 60:
                continue                  # senza prezzo, solo chiusure quasi simultanee
            if best_dt is None or dt < best_dt:
                best, best_dt = h, dt
        if best is None:
            continue                          # nessun riscontro: non e' una divergenza
        try:
            ex_pnl = float(best.get("closedPnl"))
        except (TypeError, ValueError):
            continue
        db_pnl = float(r["realized_pnl"])
        bad = _diverges(db_pnl, ex_pnl)
        try:
            q("INSERT OR IGNORE INTO pnl_audit (trade_id,bot_id,symbol,db_pnl,ex_pnl,"
              "diff,checked_at,diverges) VALUES (?,?,?,?,?,?,?,?)",
              (r["id"], bot_id, sym, db_pnl, ex_pnl, db_pnl - ex_pnl,
               int(time.time()), 1 if bad else 0), commit=True)
        except Exception as e:
            log.warning("bot %s: audit non registrato (%s)", bot_id, str(e)[:80])
        if not bad:
            continue
        out.append({"trade_id": r["id"], "symbol": sym, "db": db_pnl, "ex": ex_pnl,
                    "diff": db_pnl - ex_pnl, "reason": r["reason"]})
        log.error("bot %s: DIVERGENZA PnL su %s (trade #%s): a registro %+.4f, "
                  "sull'exchange %+.4f (scarto %+.4f) — reason: %s",
                  bot_id, sym, r["id"], db_pnl, ex_pnl, db_pnl - ex_pnl,
                  str(r["reason"])[:120])
        if notify:
            try:
                notify(bot["user_id"],
                       f"🧮 <b>{bot['name']}</b> · PnL divergente su {sym}\n"
                       f"A registro <b>{db_pnl:+.2f}</b> · sull'exchange "
                       f"<b>{ex_pnl:+.2f}</b> (scarto {db_pnl - ex_pnl:+.2f})\n"
                       f"Il numero dell'exchange e' quello vero: controlla il trade "
                       f"#{r['id']}. Nessuna correzione automatica.", "errors")
            except Exception:
                pass
    return out
