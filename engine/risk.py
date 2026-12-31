"""Risk engine: ogni ordine passa da qui. Nessuna eccezione.

Regole:
- kill switch utente attivo -> blocco totale
- perdita giornaliera oltre soglia -> kill switch automatico: niente nuove aperture, le
  posizioni aperte restano gestite dal bot fino alla chiusura
- leva oltre il cap utente -> blocco
- size oltre max_position_pct del capitale bot -> blocco
- numero posizioni aperte oltre il cap -> blocco
- buffer di liquidazione: stimato a 1/leva, richiesto SL entro il 60% del buffer
"""
import os
import re
import datetime
from db import q, now, q_rowcount
from engine.strategies.base import atr


SL_BUFFER_FRAC = 0.6


def sl_pct_max(leverage: float) -> float:
    """Massimo `sl_pct` ammesso dal motore di rischio a questa leva (0 = nessun limite)."""
    try:
        lv = float(leverage or 0)
    except (TypeError, ValueError):
        return 0.0
    return (SL_BUFFER_FRAC * 100.0 / lv) if lv > 1 else 0.0


class RiskVeto(Exception):
    """scope='global': limite a livello utente/bot (kill switch, perdita giornaliera, cap
    posizioni, leva) -> inutile provare altri symbol nello stesso giro di scan.
    scope='symbol': veto sul singolo symbol (margine, doppia esposizione, SL) -> si salta
    quel symbol e si prova il prossimo. Default 'global' (comportamento conservativo)."""
    def __init__(self, message, scope="global"):
        super().__init__(message)
        self.scope = scope


def get_limits(user_id: int) -> dict:
    row = q("SELECT * FROM risk_limits WHERE user_id=?", (user_id,), one=True)
    if not row:
        q("INSERT OR IGNORE INTO risk_limits (user_id, updated_at) VALUES (?,?)",
          (user_id, now()), commit=True)
        row = q("SELECT * FROM risk_limits WHERE user_id=?", (user_id,), one=True)
    return dict(row)


SHOCK_ATR_MULT = float(os.getenv("SHOCK_ATR_MULT", "5.0") or 5.0)
SHOCK_LOOKBACK = int(os.getenv("SHOCK_LOOKBACK", "3") or 3)   # candele brevi da guardare
SHOCK_ATR_LONG_MULT = float(os.getenv("SHOCK_ATR_LONG_MULT", "8.0") or 8.0)
SHOCK_LONG_LOOKBACK = int(os.getenv("SHOCK_LONG_LOOKBACK", "288") or 288)  # 24h di candele 5m
# Sotto questa quantita' di candele la mediana non e' piu' "la volatilita' tipica del
# giorno" ma di poche ore, e con poche ore si torna al difetto di partenza. Meglio non
# applicare il secondo criterio che applicarlo su una base che non regge: senza, il
# comportamento e' esattamente quello di prima, che e' il verso prudente di degradare.
SHOCK_LONG_MIN = int(os.getenv("SHOCK_LONG_MIN", "100") or 100)
SHOCK_SNOOZE_MIN = int(os.getenv("SHOCK_SNOOZE_MIN", "15") or 15)
SHOCK_SNOOZE_OVERRIDE = float(os.getenv("SHOCK_SNOOZE_OVERRIDE", "2.0") or 2.0)


_FRASE_ATR = "volte il suo ATR"
_FRASE_ATR_LUNGO = "volte la volatilita' tipica del giorno"


def _volatilita_tipica(klines: list) -> float | None:
    """Mediana dei true range dell'ultimo giorno. None se le candele non bastano."""
    if not klines or len(klines) <= SHOCK_LONG_MIN:
        return None
    finestra = klines[-SHOCK_LONG_LOOKBACK - 1:-1] if SHOCK_LONG_LOOKBACK > 0 else klines[:-1]
    if len(finestra) < SHOCK_LONG_MIN:
        return None
    trs = []
    prec = None
    for k in finestra:
        try:
            alto, basso = float(k[2]), float(k[3])
        except (TypeError, ValueError, IndexError):
            return None
        if prec is None:
            trs.append(alto - basso)
        else:
            trs.append(max(alto - basso, abs(alto - prec), abs(basso - prec)))
        try:
            prec = float(k[4])
        except (TypeError, ValueError, IndexError):
            return None
    trs = [t for t in trs if t is not None and t >= 0]
    if len(trs) < SHOCK_LONG_MIN:
        return None
    trs.sort()
    m = len(trs) // 2
    med = trs[m] if len(trs) % 2 else (trs[m - 1] + trs[m]) / 2
    return med if med > 0 else None


def rileva_shock(klines: list) -> tuple[bool, str]:
    """True + descrizione se le ultime candele mostrano uno strappo anomalo.

    `klines` sono candele BREVI di BTC (5 minuti). Si confronta il movimento delle ultime
    `SHOCK_LOOKBACK` con l'ATR dello stesso timeframe: se lo supera di SHOCK_ATR_MULT
    volte, e' uno shock.

    Guarda il movimento in ENTRAMBE le direzioni: uno strappo al rialzo e' pericoloso
    quanto uno al ribasso per chi ha posizioni short, e la tabella del Magister mette in
    pausa per volatilita', non per direzione.

    Dati insufficienti o incoerenti -> (False, ""): non sapere non e' uno shock, e un
    falso allarme fermerebbe i bot senza motivo.
    """
    n = max(2, SHOCK_LOOKBACK)
    if not klines or len(klines) < 20:
        return False, ""
    try:
        a = atr(klines[:-1], 14)
        px = float(klines[-1][4])
        base = float(klines[-n - 1][4])
    except (TypeError, ValueError, IndexError):
        return False, ""
    if not px or px <= 0 or not base or base <= 0:
        return False, ""
    if a is None or a < 0:
        return False, ""
    if a == 0:
        return ((px != base),
                f"BTC {(px - base) / base * 100:+.2f}% da un mercato fermo (volatilita' nulla)")
    mossa = px - base
    volte = abs(mossa) / a
    _tipica = _volatilita_tipica(klines)
    volte_lungo = abs(mossa) / _tipica if _tipica else 0.0
    _breve_ok = volte >= SHOCK_ATR_MULT
    _lungo_ok = bool(_tipica) and volte_lungo >= SHOCK_ATR_LONG_MULT
    if not _breve_ok and not _lungo_ok:
        return False, ""
    _min = n * int(klines[-1][0] - klines[-2][0]) // 60000 if len(klines) > 1 else n
    _marg_breve = volte / SHOCK_ATR_MULT if _breve_ok and SHOCK_ATR_MULT else 0.0
    _marg_lungo = volte_lungo / SHOCK_ATR_LONG_MULT if _lungo_ok and SHOCK_ATR_LONG_MULT else 0.0
    if _marg_lungo > _marg_breve:
        _misura = f"{volte_lungo:.1f} {_FRASE_ATR_LUNGO}"
    else:
        _misura = f"{volte:.1f} {_FRASE_ATR}"
    return True, (f"BTC {mossa / base * 100:+.2f}% in {_min} minuti ({_misura})")


def stato_shock(user_id: int) -> dict:
    """Stato corrente della sospensione per shock: acceso?, attivo?, da quando, perche'."""
    lim = get_limits(user_id)
    _tregua = int(lim.get("shock_snooze_until") or 0)
    return {"on": int(lim.get("shock_guard") or 0) == 1,
            "attivo": int(lim.get("shock_active") or 0) == 1,
            "da": lim.get("shock_since"),
            "motivo": lim.get("shock_reason") or "",
            "tregua_fino": _tregua if _tregua > now() else 0,
            "tregua_min": max(0, (_tregua - now() + 59) // 60) if _tregua > now() else 0}


def intensita_shock(motivo: str) -> float:
    """    Il motivo lo scrive `rileva_shock` ed e' sempre nella forma "... (7.2 volte il suo
    ATR)". Si rilegge da li' invece di allargare la firma: e' l'unico posto che serve.
    Zero se il motivo non contiene un numero — e zero non scavalca mai nessuna tregua,
    che e' il verso prudente: nel dubbio la tregua RESTA."""
    m = re.search(rf"([\d.]+)\s+{re.escape(_FRASE_ATR)}", motivo or "")
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return 0.0
    m = re.search(rf"([\d.]+)\s+{re.escape(_FRASE_ATR_LUNGO)}", motivo or "")
    if m and SHOCK_ATR_LONG_MULT:
        try:
            return float(m.group(1)) * SHOCK_ATR_MULT / SHOCK_ATR_LONG_MULT
        except ValueError:
            return 0.0
    # "da un mercato fermo (volatilita' nulla)": ATR zero, qualunque movimento e' un
    # multiplo infinito. E' il caso piu' anomalo che esista: scavalca sempre.
    if "mercato fermo" in (motivo or ""):
        return float("inf")
    return 0.0


def attiva_shock(user_id: int, motivo: str) -> bool:
    """Sospende le aperture. True solo al PASSAGGIO di stato (per notificare una volta)."""
    st = stato_shock(user_id)
    if not st["on"] or st["attivo"]:
        return False
    _scavalca = (SHOCK_SNOOZE_OVERRIDE > 0
                 and intensita_shock(motivo) >= SHOCK_ATR_MULT * SHOCK_SNOOZE_OVERRIDE)
    if _scavalca:
        q("UPDATE risk_limits SET shock_active=1, shock_since=?, shock_reason=?, "
          "updated_at=? WHERE user_id=? AND shock_active=0 AND shock_guard=1",
          (now(), motivo, now(), user_id), commit=True)
    else:
        q("UPDATE risk_limits SET shock_active=1, shock_since=?, shock_reason=?, "
          "updated_at=? WHERE user_id=? AND shock_active=0 AND shock_guard=1 "
          "AND COALESCE(shock_snooze_until,0) <= ?",
          (now(), motivo, now(), user_id, now()), commit=True)
    return q_rowcount() > 0


def sblocca_shock(user_id: int) -> bool:
    """Riattiva le aperture."""
    st = stato_shock(user_id)
    if not st["attivo"]:
        return False
    q("UPDATE risk_limits SET shock_active=0, shock_since=NULL, shock_reason=NULL, "
      "shock_snooze_until=?, updated_at=? WHERE user_id=?",
      (now() + SHOCK_SNOOZE_MIN * 60, now(), user_id), commit=True)
    return True


def _today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def record_realized_pnl(user_id: int, pnl: float, realm: str = "mainnet"):
    """Prima c'era una riga sola per
    (utente, giorno):"""
    q("""INSERT INTO daily_pnl (user_id, day, realm, realized) VALUES (?,?,?,?)
         ON CONFLICT(user_id, day, realm) DO UPDATE SET realized = realized + excluded.realized""",
      (user_id, _today(), realm, pnl), commit=True)


def daily_realized(user_id: int, realm: str | None = None) -> float:
    """Perdita/utile realizzato oggi."""
    if realm:
        row = q("SELECT realized FROM daily_pnl WHERE user_id=? AND day=? AND realm=?",
                (user_id, _today(), realm), one=True)
    else:
        row = q("SELECT COALESCE(SUM(realized),0) AS realized FROM daily_pnl "
                "WHERE user_id=? AND day=?", (user_id, _today()), one=True)
    return row["realized"] if row else 0.0


def perdita_aperta(user_id: int, realm: str) -> float:
    """    Letture piu' vecchie di dieci minuti non contano:"""
    row = q(f"""SELECT COALESCE(SUM(p.real_upnl),0) AS u FROM positions p
                JOIN bots b ON b.id=p.bot_id LEFT JOIN api_keys k ON k.id=b.api_key_id
                WHERE b.user_id=? AND p.qty>0 AND COALESCE(p.real_ts,0)>=?
                  AND {_REALM_SQL} = ?""", (user_id, now() - 600, realm), one=True)
    return float(row["u"] or 0) if row else 0.0


def total_capital(user_id: int, realm: str | None = None, solo_attivi: bool = False) -> float:
    """    `solo_attivi`: esclude i bot fermi che oggi non hanno operato e non hanno posizioni.
    Il loro capitale non e' a rischio e alzerebbe la soglia del kill switch."""
    if realm:
        row = q(f"""SELECT COALESCE(SUM(b.capital),0) AS c FROM bots b
                    LEFT JOIN api_keys k ON k.id=b.api_key_id
                    WHERE b.user_id=? AND {_REALM_SQL} = ?""" + (f"""
                      AND (b.status='running'
                           OR EXISTS(SELECT 1 FROM positions p WHERE p.bot_id=b.id AND p.qty>0)
                           OR EXISTS(SELECT 1 FROM trades t WHERE t.bot_id=b.id
                                     AND t.ts>={now() // 86400 * 86400}))""" if solo_attivi else ""),
                (user_id, realm), one=True)
    else:
        row = q("SELECT COALESCE(SUM(capital),0) AS c FROM bots WHERE user_id=?",
                (user_id,), one=True)
    return max(row["c"], 1.0)


def trigger_kill_switch(user_id: int, reason: str):
    import logging
    q("UPDATE risk_limits SET kill_switch=1, kill_switch_reason=?, updated_at=? "
      "WHERE user_id=? AND COALESCE(kill_switch,0)=0",
      (reason, now(), user_id), commit=True)
    primo = q_rowcount() > 0
    q("UPDATE bots SET status='killed', status_detail=? WHERE user_id=? AND status='running'",
      (reason, user_id), commit=True)
    if not primo:
        return                      # gia' scattato: fermare si', riannunciare no
    logging.getLogger("risk").warning("KILL_SWITCH user#%s — %s", user_id, reason)
    from engine.notify import notify_async, tr
    notify_async(user_id, f"🛑 <b>KILL SWITCH TRIGGERED</b>\n{tr(reason)}\n"
                          "All bots have been stopped: no new entries. Open positions stay "
                          "managed until they close. Manual re-enable only from Risk limits.",
                 "kill")


def check_daily_loss(user_id: int, realm: str | None = None) -> bool:
    """True se il kill switch è scattato ora."""
    lim = get_limits(user_id)
    if lim["kill_switch"]:
        return True
    if realm:
        realms = [realm]
    else:
        # tutte le reti con chiavi dell'utente (mainnet_eea, mainnet_us...), non un elenco fisso
        realms = {"mainnet", "demo", "paper"} | {
            r["network"] for r in q("SELECT DISTINCT network FROM api_keys WHERE user_id=? "
                                    "AND COALESCE(network,'')<>''", (user_id,))}
    for rl in realms:
        loss = daily_realized(user_id, rl) + min(0.0, perdita_aperta(user_id, rl))
        if loss >= 0:
            continue
        cap = total_capital(user_id, rl, solo_attivi=True)
        if abs(loss) / cap * 100 >= lim["max_daily_loss_pct"]:
            trigger_kill_switch(user_id, f"Perdita giornaliera {abs(loss):.2f} USDT "
                                         f">= {lim['max_daily_loss_pct']}% del capitale "
                                         f"nel comparto {rl} ({cap:.2f} USDT)")
            return True
    return False


def bot_pnl(bot_id: int, day_only: bool) -> float:
    """PnL realizzato del singolo bot: solo oggi (day_only) o totale (assoluto)."""
    if day_only:
        start = datetime.datetime.now(datetime.timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0)
        ts0 = int(start.timestamp())
        row = q("SELECT COALESCE(SUM(COALESCE(realized_pnl,0)),0) AS p FROM trades "
                "WHERE bot_id=? AND ts >= ?", (bot_id, ts0), one=True)
    else:
        row = q("SELECT COALESCE(SUM(COALESCE(realized_pnl,0)),0) AS p FROM trades "
                "WHERE bot_id=?", (bot_id,), one=True)
    return row["p"] if row else 0.0


def stop_bot_drawdown(bot: dict, reason: str):
    """Ferma il SINGOLO bot (non l'intero conto) per drawdown. Stato 'killed'
    cosi' resta fermo finche' non lo riavvia l'utente."""
    q("UPDATE bots SET status='killed', status_detail=? WHERE id=? AND status='running'",
      (reason, bot["id"]), commit=True)
    from engine.notify import notify_async, tr
    notify_async(bot["user_id"], f"🛑 <b>{bot['name']}</b> stopped\n{tr(reason)}\n"
                 "Only this bot was stopped; the others keep running.", "kill")


def check_bot_drawdown(bot: dict) -> str | None:
    """Controlla i tetti di perdita del singolo bot. Ritorna il motivo se ha
    superato un limite (e ferma il bot), altrimenti None. Limiti a 0 = disattivati."""
    cap = max(bot.get("capital") or 0, 1.0)
    daily_cap = bot.get("max_daily_loss_pct") or 0
    abs_cap = bot.get("max_abs_loss_pct") or 0
    if daily_cap > 0:
        d = bot_pnl(bot["id"], day_only=True)
        if d < 0 and abs(d) / cap * 100 >= daily_cap:
            reason = (f"perdita giornaliera {abs(d):.2f} USDT >= {daily_cap}% "
                      f"del capitale ({cap:.0f})")
            stop_bot_drawdown(bot, reason)
            return reason
    if abs_cap > 0:
        t = bot_pnl(bot["id"], day_only=False)
        if t < 0 and abs(t) / cap * 100 >= abs_cap:
            reason = (f"perdita totale {abs(t):.2f} USDT >= {abs_cap}% "
                      f"del capitale ({cap:.0f})")
            stop_bot_drawdown(bot, reason)
            return reason
    return None


_REALM_SQL = ("(CASE WHEN b.mode='paper' OR b.api_key_id IS NULL THEN 'paper' "
              "ELSE COALESCE(NULLIF(k.network,''), "
              "CASE WHEN k.testnet=1 THEN 'testnet' ELSE 'mainnet' END) END)")


def bot_realm(bot: dict) -> str:
    """'paper', oppure la rete della chiave."""
    if (bot.get("mode") or "") == "paper" or not bot.get("api_key_id"):
        return "paper"
    r = q("SELECT network, testnet FROM api_keys WHERE id=?", (bot["api_key_id"],), one=True)
    if not r:
        return "paper"
    return (r["network"] or ("testnet" if r["testnet"] else "mainnet"))


# Posizioni nello stesso verso su monete diverse sono quasi una posizione sola: quando BTC
# strappa vanno a stop insieme. Zero disattiva il singolo limite.
MAX_STESSO_VERSO = int(os.getenv("MAX_STESSO_VERSO", "4") or 0)
MAX_STESSO_VERSO_NUOVE = int(os.getenv("MAX_STESSO_VERSO_NUOVE", "2") or 0)
STESSO_VERSO_FINESTRA_S = int(os.getenv("STESSO_VERSO_FINESTRA_S", "1800") or 1800)


def _controlla_stessa_direzione(user_id: int, bot: dict, realm: str, action: str):
    """Veto se il conto ha gia' troppe posizioni, o troppe aperture recenti, nello stesso verso."""
    if bot.get("api_key_id") is None:
        return
    lato = "long" if action == "open_long" else "short"
    base = f"""SELECT COUNT(*) AS c FROM positions p JOIN bots b ON b.id=p.bot_id
               LEFT JOIN api_keys k ON k.id=b.api_key_id
               WHERE b.user_id=? AND p.qty>0 AND p.side=? AND {_REALM_SQL}=? AND b.api_key_id=?"""
    arg = (user_id, lato, realm, bot["api_key_id"])
    n = q(base, arg, one=True)["c"]
    if MAX_STESSO_VERSO and n >= MAX_STESSO_VERSO:
        raise RiskVeto(f"gia' {n} posizioni {lato} aperte sul conto (massimo "
                       f"{MAX_STESSO_VERSO} nello stesso verso)", scope="symbol")
    lato_ord = "buy" if lato == "long" else "sell"
    m = q("""SELECT COUNT(*) AS c FROM trades t JOIN bots b ON b.id=t.bot_id
             WHERE b.user_id=? AND b.api_key_id=? AND t.side=? AND t.ts>=?
               AND t.realized_pnl IS NULL AND COALESCE(t.reason,'') NOT LIKE 'chiusa sull%'""",
          (user_id, bot["api_key_id"], lato_ord, now() - STESSO_VERSO_FINESTRA_S), one=True)["c"]
    if MAX_STESSO_VERSO_NUOVE and m >= MAX_STESSO_VERSO_NUOVE:
        raise RiskVeto(f"{m} aperture {lato} negli ultimi {STESSO_VERSO_FINESTRA_S // 60} minuti "
                       f"(massimo {MAX_STESSO_VERSO_NUOVE}): si evita di concentrare il rischio",
                       scope="symbol")


def validate_open(user_id: int, bot: dict, qty: float, price: float,
                  stop_loss: float | None, symbol: str | None = None,
                  exclude_bot: int | None = None, action: str | None = None):
    lim = get_limits(user_id)
    if lim["kill_switch"]:
        raise RiskVeto(f"Kill switch attivo: {lim['kill_switch_reason']}")
    if check_daily_loss(user_id):
        raise RiskVeto("Kill switch: limite perdita giornaliera raggiunto")
    if bot["leverage"] > lim["max_leverage"]:
        raise RiskVeto(f"Leva {bot['leverage']}x oltre il cap utente {lim['max_leverage']}x")
    notional = qty * price
    margin = notional / max(bot["leverage"], 1.0)
    from engine.sizing import max_position_margin
    if margin > max_position_margin(bot["capital"], lim["max_position_pct"], safety=1.0):
        raise RiskVeto(f"Margine {margin:.2f} oltre il {lim['max_position_pct']}% "
                       f"del capitale bot ({bot['capital']:.2f})", scope="symbol")
    realm = bot_realm(bot)
    if symbol:
        dup = q(f"""SELECT p.bot_id FROM positions p JOIN bots b ON b.id=p.bot_id
                    LEFT JOIN api_keys k ON k.id=b.api_key_id
                    WHERE b.user_id=? AND p.qty > 0 AND p.symbol=? AND p.bot_id != ?
                      AND {_REALM_SQL} = ?""",
                (user_id, symbol, exclude_bot or -1, realm), one=True)
        if dup:
            raise RiskVeto(f"posizione su {symbol} già aperta dal bot #{dup['bot_id']} "
                           f"({realm}): esposizione doppia sullo stesso symbol vietata",
                           scope="symbol")
    _akid = bot.get("api_key_id")
    if _akid is None:
        # paper: nessuna chiave; ogni bot paper e' isolato -> conta solo le SUE posizioni
        open_count = q("""SELECT COUNT(*) AS c FROM positions p
                          WHERE p.bot_id=? AND p.qty > 0""",
                       (bot.get("id") or exclude_bot or -1,), one=True)["c"]
    else:
        open_count = q(f"""SELECT COUNT(*) AS c FROM positions p JOIN bots b ON b.id=p.bot_id
                           LEFT JOIN api_keys k ON k.id=b.api_key_id
                           WHERE b.user_id=? AND p.qty > 0 AND {_REALM_SQL} = ?
                             AND b.api_key_id = ?""",
                       (user_id, realm, _akid), one=True)["c"]
    if action in ("open_long", "open_short"):
        _controlla_stessa_direzione(user_id, bot, realm, action)
    if open_count >= lim["max_open_positions"]:
        raise RiskVeto(f"Posizioni aperte ({open_count}) al cap "
                       f"({lim['max_open_positions']}) su questo conto ({realm})")
    if bot["market"] == "linear" and bot["leverage"] > 1:
        # buffer liquidazione stimato ~ prezzo/leva; SL obbligatorio dentro il 60% del buffer
        if not stop_loss:
            raise RiskVeto("Posizione a leva senza stop loss: vietato", scope="symbol")
        buffer = price / bot["leverage"]   # ~ distanza dalla liquidazione
        if abs(price - stop_loss) > buffer * SL_BUFFER_FRAC:
            raise RiskVeto("Stop loss troppo lontano rispetto al buffer di liquidazione", scope="symbol")
    if stop_loss and action in ("open_long", "open_short"):
        if action == "open_short" and stop_loss <= price:
            raise RiskVeto(f"Stop loss {stop_loss:g} SOTTO l'ingresso {price:g} su uno SHORT: "
                           f"la posizione resterebbe senza protezione (lo stop di uno short "
                           f"va SOPRA l'ingresso)", scope="symbol")
        if action == "open_long" and stop_loss >= price:
            raise RiskVeto(f"Stop loss {stop_loss:g} SOPRA l'ingresso {price:g} su un LONG: "
                           f"la posizione resterebbe senza protezione (lo stop di un long "
                           f"va SOTTO l'ingresso)", scope="symbol")
