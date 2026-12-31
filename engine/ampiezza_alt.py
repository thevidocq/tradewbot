"""COME SI USA: parametro `alt_breadth_max` delle strategie che aprono long sulle alt. Se la
quota e' pari o superiore alla soglia, le aperture LONG su alt vengono rinviate. Non
tocca short, BTC ed ETH, ne' le posizioni aperte. Di fabbrica: 60 su rotation, 0
(spento) altrove.

NON RALLENTA MAI UN'APERTURA. Il calcolo (41 serie di candele orarie) gira in un thread,
al massimo ogni 30 minuti per exchange; il controllo legge solo l'ultimo valore pronto.
Se il valore non c'e' ancora, o e' troppo vecchio, il filtro non blocca e lo scrive."""
import time
import logging
import threading

log = logging.getLogger("ampiezza_alt")

N_ALT = 40              # alt nell'indice
ORE_7G = 168            # finestra: 7 giorni di candele orarie
MIN_ALT = 8             # sotto questo numero di serie valide l'indice non e' affidabile
TTL = 1800              # 30 minuti fra un calcolo e l'altro, al massimo
MARGINE_ORA = 60
MAX_ETA = 3 * 3600      # oltre 3 ore un valore non si usa piu' per bloccare
RIPROVA = 300           # dopo un calcolo fallito, non si riprova prima di 5 minuti

_cache = {}             # (exchange, rete) -> dict
_in_corso = set()
_tentativo = {}         # (exchange, rete) -> istante dell'ultimo calcolo avviato
_lock = threading.Lock()


def calcola(btc: list, alt: dict) -> dict | None:
    """Funzione pura. `btc` e ogni valore di `alt` sono chiusure orarie in ordine
    cronologico, con l'ULTIMA candela gia' esclusa se ancora in formazione.
    Ritorna {pct, n, btc_7g} o None se i dati non bastano."""
    if not btc or len(btc) < ORE_7G + 1:
        return None
    b7 = (btc[-1] / btc[-1 - ORE_7G] - 1) * 100
    rend = []
    for ch in alt.values():
        if ch and len(ch) >= ORE_7G + 1 and ch[-1 - ORE_7G] > 0:
            rend.append((ch[-1] / ch[-1 - ORE_7G] - 1) * 100)
    if len(rend) < MIN_ALT:
        return None
    return {"pct": 100.0 * sum(1 for r in rend if r > b7) / len(rend),
            "n": len(rend), "btc_7g": b7}


def calcola_orario(btc_kl: list, alt_kl: dict) -> dict | None:
    """    `calcola` confronta l'ultima chiusura di ogni serie con quella di 168 posizioni prima:
    giusto solo se tutte le serie finiscono alla stessa ora e non hanno buchi. Ma le candele
    si scaricano una dopo l'altra (se a meta' scocca l'ora, le ultime hanno un'ora in piu') e
    a una moneta puo' mancare un'ora: il suo rendimento a 7 giorni usciva sfasato rispetto a
    quello di BTC. Qui l'ora di riferimento e' l'ultima chiusa di BTC: di ogni alt servono la
    chiusura a quell'ora e quella di 168 ore prima, altrimenti la moneta resta fuori.
    `btc_kl` e i valori di `alt_kl` sono candele orarie CHIUSE [ts, o, h, l, c, ...]."""
    try:
        b = {int(k[0]): float(k[4]) for k in btc_kl or []}
    except (TypeError, ValueError, IndexError):
        return None
    if not b:
        return None
    t1 = max(b)
    t0 = t1 - ORE_7G * ORA_MS
    if t0 not in b or b[t0] <= 0:
        return None
    b7 = (b[t1] / b[t0] - 1) * 100
    rend = []
    for kl in (alt_kl or {}).values():
        c1 = c0 = None
        for k in kl or []:
            try:
                ts = int(k[0])
                if ts == t1:
                    c1 = float(k[4])
                elif ts == t0:
                    c0 = float(k[4])
            except (TypeError, ValueError, IndexError):
                continue
        if c1 and c0 and c0 > 0:
            rend.append((c1 / c0 - 1) * 100)
    if len(rend) < MIN_ALT:
        return None
    return {"pct": 100.0 * sum(1 for r in rend if r > b7) / len(rend),
            "n": len(rend), "btc_7g": b7}


ADX_PERIODO = 14
ORA_MS = 3600 * 1000    # distanza fra due candele orarie consecutive (timestamp in ms)
BUSSOLA_ORE = 300       # candele orarie per alt: il livellamento di Wilder si assesta in
                        # ~100 candele, con 300 il valore e' stabile e vicino alla misura


def paniere(alt: dict, minimo: int = MIN_ALT, copertura: float = 0.8) -> list:
    """Paniere a peso uguale. `alt` = {simbolo: [[ts, o, h, l, c, v], ...]} candele orarie
    CHIUSE in ordine cronologico. Ritorna [(ts, massimo, minimo, chiusura)] del paniere.

    Per ogni ora: media tagliata (vedi sotto) dei rendimenti logaritmici di chiusura,
    massimo e minimo di ogni alt rispetto alla SUA chiusura dell'ora precedente."""
    import math
    per_ora = {}
    n_alt = 0
    for kl in alt.values():
        prec, prec_ts, letta = None, None, False
        for k in kl or []:
            try:
                ts, hi, lo, cl = int(k[0]), float(k[2]), float(k[3]), float(k[4])
            except (TypeError, ValueError, IndexError):
                prec, prec_ts = None, None
                continue
            letta = True
            contiguo = prec_ts is not None and ts - prec_ts == ORA_MS
            if contiguo and prec and prec > 0 and hi > 0 and lo > 0 and cl > 0:
                per_ora.setdefault(ts, []).append((math.log(hi / prec), math.log(lo / prec),
                                                   math.log(cl / prec)))
            prec, prec_ts = cl, ts
        n_alt += letta
    serve = max(minimo, math.ceil(copertura * n_alt))
    out, livello = [], 100.0
    for ora in sorted(per_ora):
        r = per_ora[ora]
        if len(r) < serve:
            continue
        taglio = len(r) // 10
        if taglio:
            r = sorted(r, key=lambda x: x[2])[taglio:-taglio]
        n = len(r)
        base = livello
        livello = base * math.exp(sum(x[2] for x in r) / n)
        out.append((ora, base * math.exp(sum(x[0] for x in r) / n),
                    base * math.exp(sum(x[1] for x in r) / n), livello))
    return out


def adx_di_serie(candele: list, periodo: int = ADX_PERIODO) -> list:
    """[(ts, adx, pdi, mdi)], solo
    dalle candele in cui l'ADX e' gia' definito (prima i valori non sono assestati)."""
    if len(candele) < periodo * 3:
        return []
    tr, pdm, mdm = [], [], []
    for i in range(1, len(candele)):
        _, hi, lo, _c = candele[i]
        _, phi, plo, pcl = candele[i - 1]
        su, giu = hi - phi, plo - lo
        tr.append(max(hi - lo, abs(hi - pcl), abs(lo - pcl)))
        pdm.append(su if su > giu and su > 0 else 0.0)
        mdm.append(giu if giu > su and giu > 0 else 0.0)
    atr, ap, am = sum(tr[:periodo]), sum(pdm[:periodo]), sum(mdm[:periodo])
    dxs, adx, out = [], None, []
    for k in range(periodo, len(tr)):
        atr = atr - atr / periodo + tr[k]
        ap = ap - ap / periodo + pdm[k]
        am = am - am / periodo + mdm[k]
        pdi = 100 * ap / atr if atr else 0.0
        mdi = 100 * am / atr if atr else 0.0
        dx = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0
        dxs.append(dx)
        if len(dxs) == periodo:
            adx = sum(dxs) / periodo
        elif len(dxs) > periodo:
            adx = (adx * (periodo - 1) + dx) / periodo
        if adx is not None:
            out.append((candele[k + 1][0], adx, pdi, mdi))   # tr[k] e' la candela k+1
    return out


def adx_di(candele: list, periodo: int = ADX_PERIODO) -> tuple | None:
    """(ADX, +DI, -DI) di Wilder sull'ultima candela. `candele` = [(ts, h, l, c)].
    None se le candele non bastano (servono almeno 3 periodi)."""
    s = adx_di_serie(candele, periodo)
    return s[-1][1:] if s else None


SERIE_DI_ORE = 48


def bussola(alt: dict) -> dict | None:
    """Stato della bussola dal paniere:"""
    s = adx_di_serie(paniere(alt))
    if not s:
        return None
    _, adx, pdi, mdi = s[-1]
    return {"adx": round(adx, 2), "pdi": round(pdi, 2), "mdi": round(mdi, 2),
            "serie": [[int(t), round(p, 2), round(m, 2)] for t, _a, p, m in s[-SERIE_DI_ORE:]]}


FLUSSO_ORE = 4
FLUSSO_BASE = 24


def flusso(alt_kl: dict) -> list:
    """    Per ogni moneta: volume medio orario delle ultime FLUSSO_ORE candele chiuse diviso il
    volume medio delle FLUSSO_BASE ore precedenti. E' un rapporto della moneta con se'
    stessa, quindi non dipende dall'unita' (OKX da' il volume in contratti, diversi da
    moneta a moneta). Diviso poi per la mediana del paniere: cosi' un'ora in cui tutto il
    mercato si sveglia non fa sembrare "in entrata" ogni moneta. flusso = +80 vuol dire
    volume recente l'80% sopra il proprio normale, piu' del resto del mercato.
    Accanto, il prezzo nelle stesse ore: volume in su col prezzo in su = soldi che
    entrano, volume in su col prezzo in giu' = soldi che escono.
    Usa le candele gia' scaricate per l'indice: nessuna chiamata in piu'."""
    import statistics
    righe = []
    serve = FLUSSO_ORE + FLUSSO_BASE + 1
    for s, kl in (alt_kl or {}).items():
        if not kl or len(kl) < serve:
            continue
        try:
            v = [float(k[5]) for k in kl[-(FLUSSO_ORE + FLUSSO_BASE):]]
            base = sum(v[:FLUSSO_BASE]) / FLUSSO_BASE
            rec = sum(v[FLUSSO_BASE:]) / FLUSSO_ORE
            ora, prima = float(kl[-1][4]), float(kl[-1 - FLUSSO_ORE][4])
        except (TypeError, ValueError, IndexError):
            continue
        if base <= 0 or prima <= 0:
            continue
        righe.append({"symbol": s, "rapporto": rec / base, "prezzo": (ora / prima - 1) * 100})
    if len(righe) < MIN_ALT:
        return []
    med = statistics.median(r["rapporto"] for r in righe)
    if med <= 0:
        return []
    out = [{"symbol": r["symbol"], "flusso": (r["rapporto"] / med - 1) * 100,
            "prezzo": r["prezzo"]} for r in righe]
    out.sort(key=lambda r: -r["flusso"])
    return out


def decimo(x: float) -> str:
    """"non mi piace quando i
    numeri non sono esatti al decimo")."""
    import math
    v = float(x)
    t = math.floor(abs(v) * 10 + 1e-9) / 10
    return f"{-t if v < 0 else t:.1f}"


def in_salita(b: dict | None, soglia: float) -> bool:
    """Alt in salita confermata: ADX del paniere >= soglia e +DI sopra -DI."""
    return bool(b) and b["adx"] >= soglia and b["pdi"] > b["mdi"]


def _base(simbolo: str) -> str:
    s = (simbolo or "").upper().replace("-SWAP", "").replace("_UMCBL", "")
    for suff in ("-USDT", "-USDC", "-USD", "USDT", "USDC", "USD"):
        if s.endswith(suff):
            return s[: -len(suff)]
    return s


def e_btc_o_eth(simbolo: str) -> bool:
    """BTC ed ETH non sono alt: il filtro non li riguarda."""
    return _base(simbolo) in ("BTC", "ETH")


def solo_crypto(simboli: list, exchange: str, network: str) -> list:
    """Solo strumenti crypto."""
    if (exchange or "").lower() != "okx":
        return simboli
    try:
        from engine.exchange_okx import is_xperp_network, xperp_map, base_for, _XPERP_TRADFI
        if not is_xperp_network(network):
            return simboli
        m = xperp_map(base_for(network), (network or "").lower().startswith("demo"))
        fuori = []
        for s in simboli:
            cat = str((m.get(s) or {}).get("inst_category") or "")
            if cat:
                if cat == "1":
                    fuori.append(s)
            elif _base(s) not in _XPERP_TRADFI:
                fuori.append(s)
        return fuori
    except Exception:
        from engine.exchange_okx import _XPERP_TRADFI
        return [s for s in simboli if _base(s) not in _XPERP_TRADFI]


def _chiusure_chiuse(kl: list) -> list:
    """Chiusure delle candele COMPLETE (orarie)."""
    from engine.strategies.base import solo_chiuse
    return [float(k[4]) for k in solo_chiuse(kl, 60)]


def _aggiorna(user_id, exchange, network, chiave):
    try:
        from engine.magister import _riferimento_macro
        from engine.scanner import top_symbols
        from engine.exchange import get_klines
        ex, net, demo, macro = _riferimento_macro(user_id, exchange, network)
        btc_ex = next((s_ex for s, s_ex in macro if _base(s) == "BTC"), None)
        if not btc_ex:
            return
        prec = _cache.get(chiave)
        ora = ora_paniere()
        if prec and prec.get("ora") == ora and prec.get("simboli"):
            univ = list(prec["simboli"])
        else:
            cand = top_symbols("linear", 60, False, exchange=ex, network=net) or []
            univ = [c["symbol"] for c in cand if c.get("symbol") and not e_btc_o_eth(c["symbol"])]
            univ = solo_crypto(univ, ex, net)[:N_ALT]
        from engine.strategies.base import solo_chiuse
        leggi = lambda s: solo_chiuse(get_klines(s, "60", BUSSOLA_ORE, "linear", False,
                                                 exchange=ex, demo=demo, network=net), 60)
        btc_kl = leggi(btc_ex)
        alt_kl = {}
        for s in univ:
            try:
                alt_kl[s] = leggi(s)
            except Exception:
                continue            # una moneta che non si legge non ferma l'indice
        dato = calcola_orario(btc_kl, alt_kl)
        if dato:
            dato["bussola"] = bussola(alt_kl)
            try:
                dato["flusso"] = flusso(alt_kl)
            except Exception:
                dato["flusso"] = []
            dato.update({"ts": time.time(), "exchange": ex, "rete": net,
                         "ora": ora, "simboli": univ})
            _cache[chiave] = dato
            log.info("alt surriscaldate: %.0f%% delle alt ha battuto BTC in 7 giorni (%d alt, %s)",
                     dato["pct"], dato["n"], ex)
    except Exception as e:
        log.warning("indice alt non calcolato: %s", str(e)[:150])
    finally:
        with _lock:
            _in_corso.discard(chiave)


def valore(user_id, exchange=None, network=None, attendi: bool = False) -> dict | None:
    """Ultimo indice pronto per l'exchange dei bot. Se e' scaduto ne avvia il ricalcolo
    in background; con `attendi=True` (riepiloghi, pagina Magister) lo calcola subito."""
    _net = (network or "").lower()
    if _net.startswith("demo"):
        _net = _net.replace("demo", "mainnet", 1)
    chiave = ((exchange or "").lower(), _net)
    dato = _cache.get(chiave)
    scaduto = not dato or prossimo_ricalcolo(dato) <= time.time()
    if scaduto:
        # Un exchange che non risponde non deve produrre un calcolo a ogni giro di ogni
        # bot: dopo un tentativo si aspetta RIPROVA secondi prima del successivo.
        with _lock:
            parte = (chiave not in _in_corso
                     and time.time() - _tentativo.get(chiave, 0) >= RIPROVA)
            if parte:
                _in_corso.add(chiave)
                _tentativo[chiave] = time.time()
        if parte:
            if attendi:
                _aggiorna(user_id, exchange, network, chiave)
            else:
                threading.Thread(target=_aggiorna, args=(user_id, exchange, network, chiave),
                                 daemon=True, name="ampiezza-alt").start()
        dato = _cache.get(chiave)
    if dato and time.time() - dato["ts"] > MAX_ETA:
        return None             # troppo vecchio per bloccare qualcosa
    return dato


def prossimo_ricalcolo(dato: dict) -> float:
    """il PRIMO fra 30 minuti dal calcolo e
    la chiusura della candela oraria successiva (piu' un minuto di margine)."""
    ts = float(dato["ts"])
    prossima_ora = (int(ts) // 3600 + 1) * 3600 + MARGINE_ORA
    if ts >= prossima_ora - 3600:          # calcolato dopo il margine dell'ora in corso
        return min(ts + TTL, prossima_ora)
    return min(ts + TTL, prossima_ora - 3600)


def minuti_al_ricalcolo(dato: dict, adesso: float = None) -> int:
    """Minuti che mancano al prossimo ricalcolo (0 = scaduto, il ricalcolo e' in corso o
    parte alla prossima richiesta). Arrotondato per eccesso: "fra 1 min" finche' manca
    anche un solo secondo, mai "fra 0 min" su un valore ancora valido."""
    import math
    resto = prossimo_ricalcolo(dato) - (adesso or time.time())
    return max(0, math.ceil(resto / 60))

def ora_paniere(adesso: float = None) -> int:
    """cambia al primo ricalcolo
    dopo la chiusura della candela oraria (xx:00 + MARGINE_ORA), come `minuti_indice`."""
    return int(((adesso or time.time()) - MARGINE_ORA) // 3600)


def minuti_indice(dato: dict, adesso: float = None) -> int:
    """    Indice e quota delle alt sopra BTC usano solo candele orarie chiuse:"""
    import math
    t = float(dato["ts"]) - MARGINE_ORA
    prossimo = (int(t) // 3600 + 1) * 3600 + MARGINE_ORA
    return max(0, math.ceil((prossimo - (adesso or time.time())) / 60))


def tieni_aggiornato():
    """per ogni utente con l'Indice
    Altcoin attivo chiede il dato, cosi' il ricalcolo parte da solo appena scade (allo
    scoccare dell'ora) invece di aspettare la scheda della home o il primo tentativo
    d'apertura di un bot, che userebbe ancora il dato vecchio."""
    from db import q
    from engine.magister import _riferimento_macro
    for u in q("SELECT user_id FROM user_settings WHERE magister_enabled = 1 "
               "AND magister_bussola = 1") or []:
        try:
            ex, net = _riferimento_macro(u["user_id"])[:2]
            valore(u["user_id"], ex, net)
        except Exception as e:
            log.warning("indice altcoin: aggiornamento utente %s non avviato (%s)",
                        u["user_id"], str(e)[:100])


def riga(dato: dict, soglia: float, bloccato: bool) -> str:
    """Riga per il registro delle decisioni."""
    base = (f"alt surriscaldate: {dato['pct']:.0f}% delle alt ha battuto BTC negli ultimi "
            f"7 giorni (su {dato['n']}, soglia {soglia:.0f}%)")
    if bloccato:
        return base + ": il rialzo delle alt e' gia' avvenuto, apertura long rinviata"
    return base + ": apertura consentita"


def soglia_surriscaldate(user_id) -> float | None:
    import json as _json
    from db import q
    from engine.strategies import REGISTRY
    righe = q("SELECT strategy, params_json FROM bots WHERE user_id=? "
              "AND strategy IN ('rotation','trend')", (user_id,)) or []
    if not righe:
        return 60.0
    valori = []
    for r in righe:
        try:
            par = _json.loads(r["params_json"] or "{}")
        except (TypeError, ValueError):
            par = {}
        cls = REGISTRY.get(r["strategy"])
        v = par.get("alt_breadth_max", cls.default_params.get("alt_breadth_max", 0) if cls else 0)
        try:
            v = float(v or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            valori.append(v)
    return min(valori) if valori else None


def stato_indice(dato: dict | None, soglia: float, soglia_alt: float | None = 60.0) -> str:
    """    "favorevole" (in salita e non surriscaldate:"""
    b = (dato or {}).get("bussola")
    if not b:
        return "nd"
    if in_salita(b, soglia):
        if soglia_alt is None:          # i bot non usano il filtro delle alt surriscaldate
            return "favorevole"
        return "favorevole" if dato["pct"] < soglia_alt else "avanzata"
    return "ribassista" if b["mdi"] > b["pdi"] and b["adx"] >= soglia else "nessun_trend"


SOGLIA_CROLLO = 40.0


def fase_indice(dato: dict | None, soglia: float, soglia_alt: float | None = 60.0) -> str:
    """Per tutto il resto identico a `stato_indice`."""
    st = stato_indice(dato, soglia, soglia_alt)
    if st != "ribassista":
        return st
    return "ribasso_iniziale" if float(dato["pct"]) > SOGLIA_CROLLO else "ribasso_avanzato"


NOMI_STATO = {"favorevole": "Fase Iniziale", "avanzata": "Fase Avanzata",
              "nessun_trend": "Nessun Trend", "ribassista": "Trend Ribassista",
              "ribasso_iniziale": "Ribasso Iniziale", "ribasso_avanzato": "Ribasso Avanzato",
              "nd": "In Attesa di Dati"}


def testo_bussola(dato: dict | None, soglia: float, soglia_alt: float | None = 60.0) -> str:
    """Una riga per il riepilogo giornaliero: stato dell'Indice Altcoin e i suoi numeri."""
    st = fase_indice(dato, soglia, soglia_alt)
    b = (dato or {}).get("bussola")
    if not b:
        return NOMI_STATO[st]
    return f"{NOMI_STATO[st]} (ADX 1h {decimo(b['adx'])}, soglia {soglia:.0f})"


def testo_breve(dato: dict | None) -> str:
    """Una riga per il riepilogo giornaliero e la pagina Magister."""
    if not dato:
        return "indice delle alt non disponibile"
    stato = ("surriscaldate" if dato["pct"] >= 60 else
             "in linea con BTC" if dato["pct"] >= 40 else "piu' deboli di BTC")
    return (f"{dato['pct']:.0f}% delle alt ha battuto BTC negli ultimi 7 giorni: {stato} "
            f"(BTC {dato['btc_7g']:+.1f}%)")
