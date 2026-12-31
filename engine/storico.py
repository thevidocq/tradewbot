"""PERCHE' MENSILE: un verdetto non deve cambiare a ogni trade (rifare tante prove ogni notte
trova risultati per caso); un mese e' abbastanza lungo da essere stabile e abbastanza corto
da seguire il mercato.

LIMITE SCRITTO: un veto acceso toglie i trade proprio nelle fasi che blocca, e lo storico
di quelle fasi si svuota. Finche' i veti restano in solo registro i dati si raccolgono.

DATI DI MERCATO: gli stessi del cancello (mercato pubblico globale di OKX, BTC e 39 alt
sull'ora, `cancello.fase_paniere`), uguali per tutti e senza chiavi. Il calcolo gira in
background; `leggi()` non aspetta mai la rete."""
import calendar
import json
import math
import threading
import time
from collections import defaultdict

FINESTRA_GIORNI = 90
MIN_TRADE = 10
TAGLIO = 3
SOGLIA_BTC = 25.0
TTL_ERRORE = 3600
H, Q = 3_600_000, 4 * 3_600_000
FASI = ("favorevole", "avanzata", "nessun_trend", "ribasso_iniziale", "ribasso_avanzato")
STATI_BTC = ("salita", "laterale", "discesa")

_in_corso = set()
_errori = {}
_lock = threading.Lock()


def mese(ts: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(ts))


def prova(voci: list, meta: float) -> dict:
    """Funzione pura."""
    p = sorted(x[1] for x in voci)
    a = sum(x[1] for x in voci if x[0] < meta)
    b = sum(x[1] for x in voci if x[0] >= meta)
    n = len(p)
    senza = sum(p[TAGLIO:-TAGLIO]) if n >= MIN_TRADE else None
    if n >= MIN_TRADE and senza > 0 and a > 0 and b > 0:
        esito = "OK"
    elif n >= MIN_TRADE and senza < 0 and a < 0 and b < 0:
        esito = "NO"
    else:
        esito = "?"
    return {"esito": esito, "n": n, "pnl": round(sum(p), 2),
            "senza": None if senza is None else round(senza, 2), "a": round(a, 2), "b": round(b, 2)}


def tabella(trade: list) -> dict:
    """Funzione pura. `trade` = [{aperto, pnl, strategia, fase, btc}] (fase e btc gia'
    calcolati, None = sconosciuti e quindi esclusi). Caselle per fase + BTC e per strategia
    + fase, ciascuna con le sue prove."""
    voci = [t for t in trade if t.get("fase") in FASI and t.get("btc") in STATI_BTC]
    if not voci:
        return {"n": 0, "combinazioni": {}, "strategie": {}}
    tempi = sorted(t["aperto"] for t in voci)
    meta = tempi[len(tempi) // 2]
    comb, strat = defaultdict(list), defaultdict(lambda: defaultdict(list))
    for t in voci:
        comb[f"{t['fase']}|{t['btc']}"].append((t["aperto"], t["pnl"]))
        strat[t["strategia"]][t["fase"]].append((t["aperto"], t["pnl"]))
    return {"n": len(voci), "dal": tempi[0], "al": tempi[-1],
            "combinazioni": {k: prova(v, meta) for k, v in comb.items()},
            "strategie": {s: {f: prova(v, meta) for f, v in d.items()} for s, d in strat.items()}}


def stato_btc_4h(c4: list, adx4: dict, ts_ms: int) -> str | None:
    """BTC a 4 ore all'apertura di un trade: l'ultima candela 4h CHIUSA prima di `ts_ms`."""
    k = (ts_ms // Q - 1) * Q
    v = adx4.get(k)
    if not v:
        return None
    adx, pdi, mdi = v
    if adx < SOGLIA_BTC:
        return "laterale"
    return "salita" if pdi > mdi else "discesa"


def _trade(user_id: int, dal: float) -> list:
    from db import q
    out = []
    for a in q("SELECT b.strategy strategia, a.ts aperto, "
               "(SELECT SUM(c.realized_pnl) FROM trades c WHERE c.trade_group_id=a.trade_group_id "
               " AND c.realized_pnl IS NOT NULL) pnl, "
               "(SELECT MAX(c.ts) FROM trades c WHERE c.trade_group_id=a.trade_group_id "
               " AND c.realized_pnl IS NOT NULL) chiuso "
               "FROM trades a JOIN bots b ON b.id=a.bot_id WHERE b.user_id=? AND a.realized_pnl IS NULL "
               "AND a.trade_group_id IS NOT NULL AND a.ts >= ?", (user_id, int(dal))):
        if a["pnl"] is not None and a["chiuso"]:
            out.append({"aperto": float(a["aperto"]), "pnl": float(a["pnl"]), "strategia": a["strategia"]})
    return out


def soglie_utente(user_id: int) -> dict:
    """ADX dell'indice (impostazione del Magister, di fabbrica 25) e alt surriscaldate
    (dai suoi bot, `ampiezza_alt.soglia_surriscaldate`; None = filtro spento)."""
    from db import q
    from engine.ampiezza_alt import soglia_surriscaldate
    r = q("SELECT magister_bussola_adx FROM user_settings WHERE user_id=?", (user_id,), one=True)
    return {"adx": float((r["magister_bussola_adx"] if r else 25) or 25),
            "alt": soglia_surriscaldate(user_id)}


def ricalcola(user_id: int) -> dict:
    """Scarica i dati di mercato, assegna lo stato a ogni trade e costruisce la tabella."""
    from engine.exchange_okx import okx_history
    from engine.ampiezza_alt import paniere, adx_di_serie
    from engine import cancello as _ca
    adesso = time.time()
    sg = soglie_utente(user_id)
    trade = _trade(user_id, adesso - FINESTRA_GIORNI * 86400)
    if not trade:
        return {"n": 0, "combinazioni": {}, "strategie": {}, "soglie": sg}
    ore = int((adesso - min(t["aperto"] for t in trade)) / 3600) + 10 * 24
    adesso_ms = adesso * 1000
    kb = [k for k in okx_history("BTCUSDT", "60", ore, network="mainnet") if k[0] + H <= adesso_ms]
    btc_h = {k[0]: k[4] for k in kb}
    alt = {}
    for sim in _ca.ALT:
        try:
            serie = okx_history(sim + "USDT", "60", ore, network="mainnet")
            if len(serie) > 500:
                alt[sim] = [x for x in serie if x[0] + H <= adesso_ms]
        except Exception:
            continue
    if len(alt) < 20:
        raise RuntimeError(f"alt lette {len(alt)} su {len(_ca.ALT)}: troppo poche per l'indice")
    chiu = {a: {k[0]: k[4] for k in v} for a, v in alt.items()}
    ind = {ts: (adx, pdi, mdi) for ts, adx, pdi, mdi in adx_di_serie(paniere(alt))}
    gruppi = defaultdict(list)
    for cand in kb:
        gruppi[cand[0] // Q].append(cand)
    c4 = [(b * Q, max(x[2] for x in v), min(x[3] for x in v), v[-1][4]) for b, v in sorted(gruppi.items()) if len(v) == 4]
    adx4 = {ts: (adx, pdi, mdi) for ts, adx, pdi, mdi in adx_di_serie(c4)}
    for t in trade:
        ts = int(t["aperto"] * 1000)
        t["fase"] = _ca.fase_paniere((ts // H - 1) * H, ind, btc_h, chiu, sg["adx"], sg["alt"])
        t["btc"] = stato_btc_4h(c4, adx4, ts)
    return dict(tabella(trade), soglie=sg)


def _lavora(user_id: int):
    from db import q
    from engine import health
    try:
        dati = ricalcola(user_id)
        adesso = time.time()
        q("INSERT INTO momento_storico (user_id, ts, mese, dati) VALUES (?, ?, ?, ?) "
          "ON CONFLICT(user_id) DO UPDATE SET ts=excluded.ts, mese=excluded.mese, dati=excluded.dati",
          (user_id, int(adesso), mese(adesso), json.dumps(dati)), commit=True)
        with _lock:
            _errori.pop(user_id, None)
        health.record("storico", True)
    except Exception as e:                                      # mai un errore verso la card
        with _lock:
            _errori[user_id] = (time.time(), str(e)[:150])
        health.record("storico", False, str(e)[:150])
    finally:
        with _lock:
            _in_corso.discard(user_id)


def leggi(user_id: int, attendi: bool = False) -> dict:
    """L'ultimo storico dell'utente, subito: {dati, ts, in_corso, errore}. Se manca o e' di un
    mese precedente avvia il ricalcolo in background (con `attendi` lo aspetta: test)."""
    from db import q
    adesso = time.time()
    r = q("SELECT ts, mese, dati FROM momento_storico WHERE user_id=?", (user_id,), one=True)
    with _lock:
        err = _errori.get(user_id)
        try:
            _cambiate = r is not None and (json.loads(r["dati"]) or {}).get("soglie") != soglie_utente(user_id)
        except Exception:
            _cambiate = False
        dovuto = ((r is None or r["mese"] != mese(adesso) or _cambiate)
                  and not (err and adesso - err[0] < TTL_ERRORE))
        parti = dovuto and user_id not in _in_corso
        if parti:
            _in_corso.add(user_id)
    if parti:
        t = threading.Thread(target=_lavora, args=(user_id,), name=f"storico-{user_id}", daemon=True)
        t.start()
        if attendi:
            t.join(900)
            r = q("SELECT ts, mese, dati FROM momento_storico WHERE user_id=?", (user_id,), one=True)
    with _lock:
        err = _errori.get(user_id)
        corso = user_id in _in_corso
    return {"dati": json.loads(r["dati"]) if r else None, "ts": int(r["ts"]) if r else None,
            "in_corso": corso, "errore": err[1] if err else None}


def letture(dati: dict | None) -> dict:
    """{strategia: {fase: +1 | -1}} dalle caselle che reggono (OK / NO)."""
    out = {}
    for s, d in ((dati or {}).get("strategie") or {}).items():
        v = {f: (1 if x["esito"] == "OK" else -1) for f, x in d.items() if x["esito"] in ("OK", "NO")}
        if v:
            out[s] = v
    return out


def giorni_al_ricalcolo(adesso: float) -> int:
    """Giorni al primo del mese prossimo (UTC), per la riga della card."""
    g = time.gmtime(adesso)
    anno, m = (g.tm_year + (g.tm_mon == 12), 1 if g.tm_mon == 12 else g.tm_mon + 1)
    primo = calendar.timegm((anno, m, 1, 0, 0, 0, 0, 0, 0))
    return max(0, math.ceil((primo - adesso) / 86400))
