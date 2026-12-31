"""REGOLA (candele da 4 ore di BTC, UTC, solo chiuse; numeri fissati PRIMA dei dati):
  - si APRE al rialzo quando una candela 4h chiude sopra il massimo delle 20 precedenti
    (~3 giorni) E l'Indice Altcoin e' in Fase Iniziale alla chiusura di quella candela (le
    alt seguono: la rottura e' del mercato, non di BTC da solo); al ribasso, specularmente,
    sotto il minimo con l'indice in Ribasso Iniziale;
  - si CHIUDE quando una candela chiude sotto il minimo delle 10 precedenti (~2 giorni;
    sopra il massimo, se era aperto al ribasso): il prezzo e' tornato nel range;
  - aperto: i bot aprono solo nella sua direzione; chiuso: nessuna apertura."""
import threading
import time

N_ROTTURA = 20
N_CHIUSURA = 10
GIORNI = 60                  # giorni di BTC e di alt per ricostruire lo stato (prima lettura)
Q = 4 * 3_600_000            # una candela da 4 ore, in ms
SOGLIA_INDICE = 20.0         # soglia ADX del paniere usata nella misura
SOGLIA_ALT = 60.0            # alt surriscaldate (Fase Avanzata)
SOGLIA_CROLLO = 40.0         # alt gia' crollate (Ribasso Avanzato)
MARGINE = 600                # secondi dopo la chiusura 4h prima di ricalcolare
TTL_ERRORE = 1800
ALT = ["SOL", "XRP", "DOGE", "ADA", "LINK", "AVAX", "SUI", "LTC", "DOT", "NEAR", "ENA", "AAVE", "ZEC", "INJ",
       "WLD", "BCH", "UNI", "TRX", "HBAR", "APT", "ARB", "OP", "FIL", "ATOM", "ETC", "TIA", "SEI", "PEPE", "WIF",
       "ONDO", "CRV", "LDO", "HYPE", "TAO", "PENGU", "FET", "ICP", "ALGO", "XLM"]
H, G = 3_600_000, 86_400_000

_stato = {"ts": 0.0, "cancello": None, "errore": None, "tentato": 0.0}
_lock = threading.Lock()
_in_corso = False


def fase_paniere(ts: int, ind: dict, btc_h: dict, chiu: dict, soglia: float = None,
                 soglia_alt: float | None = SOGLIA_ALT) -> str | None:
    """Funzione pura: fase dell'Indice Altcoin all'ora `ts` (ms), dalle serie gia' pronte.
    Stesse regole di `ampiezza_alt.fase_indice` con le soglie della misura."""
    if soglia is None:
        soglia = SOGLIA_INDICE
    if ts not in ind or ts not in btc_h or ts - 168 * H not in btc_h:
        return None
    adx, pdi, mdi = ind[ts]
    b7 = btc_h[ts] / btc_h[ts - 168 * H] - 1
    r = [c[ts] / c[ts - 168 * H] - 1 for c in chiu.values() if ts in c and ts - 168 * H in c]
    if len(r) < 8:
        return None
    q = 100 * sum(x > b7 for x in r) / len(r)
    if adx >= soglia and pdi > mdi:
        return "favorevole" if (soglia_alt is None or q < soglia_alt) else "avanzata"
    if adx >= soglia and mdi > pdi:
        return "ribasso_iniziale" if q > SOGLIA_CROLLO else "ribasso_avanzato"
    return "nessun_trend"


def calcola(candele: list, fase_di) -> dict | None:
    """Funzione pura. `candele` = [(indice, alto, basso, chiusura)] CHIUSE, in ordine
    (indice = numero della candela, per il 4 ore `ts_ms // Q`); `fase_di(indice)` = fase
    dell'indice alla chiusura di quella candela (None se non nota). Ripercorre le candele
    con la regola del cancello e restituisce lo stato dopo l'ultima:
    {stato: 1 | -1 | 0, dal, candela, sopra, sotto, chiude}. `sopra`/`sotto` sono i
    livelli di apertura per la prossima candela, `chiude` quello di chiusura se e' aperto."""
    if len(candele) < N_ROTTURA + 2:
        return None
    kk = [x[0] for x in candele]; hh = [x[1] for x in candele]; ll = [x[2] for x in candele]; cc = [x[3] for x in candele]
    cur, dal = 0, kk[N_ROTTURA]
    for i in range(N_ROTTURA + 1, len(kk)):
        if cur == 1 and cc[i] < min(ll[i - N_CHIUSURA:i]):
            cur, dal = 0, kk[i]
        elif cur == -1 and cc[i] > max(hh[i - N_CHIUSURA:i]):
            cur, dal = 0, kk[i]
        if cur == 0:
            lato = 1 if cc[i] > max(hh[i - N_ROTTURA:i]) else -1 if cc[i] < min(ll[i - N_ROTTURA:i]) else 0
            if lato:
                f = fase_di(kk[i])
                if (lato == 1 and f == "favorevole") or (lato == -1 and f == "ribasso_iniziale"):
                    cur, dal = lato, kk[i]
    n = len(kk)
    return {"stato": cur, "dal": dal, "candela": kk[-1],
            "sopra": max(hh[n - N_ROTTURA:n]), "sotto": min(ll[n - N_ROTTURA:n]),
            "chiude": (min(ll[n - N_CHIUSURA:n]) if cur == 1 else max(hh[n - N_CHIUSURA:n]) if cur == -1 else None)}


def candele_4h(orarie: list) -> list:
    """Funzione pura:"""
    gruppi = {}
    for k in orarie:
        gruppi.setdefault(int(k[0] // Q), []).append(k)
    return [(b, max(x[2] for x in v), min(x[3] for x in v), sorted(v, key=lambda x: x[0])[-1][4])
            for b, v in sorted(gruppi.items()) if len(v) == 4]


MAX_RITARDO = 1              # candele 4h di ritardo tollerate (il ricalcolo dopo la chiusura)


def valido(st: dict | None, adesso: float) -> bool:
    """    Se lo scarico fallisce per ore, `leggi()` continua a restituire l'ultimo stato buono:
    senza questo controllo un cancello di ieri continuava a bloccare o a far passare le
    aperture di oggi. Uno stato vecchio non decide niente: come senza dato, non si blocca."""
    if not st or st.get("candela") is None:
        return False
    ultima_chiusa = int(adesso * 1000 // Q) - 1
    return int(st["candela"]) >= ultima_chiusa - MAX_RITARDO


def permesso(stato: int, lato: int) -> tuple:
    """Funzione pura: (consentito, motivo) per un'apertura sul `lato` (1 long, -1 short)."""
    if stato == 0:
        return False, "cancello chiuso"
    if stato != lato:
        return False, "contro il cancello " + ("al rialzo" if stato == 1 else "al ribasso")
    return True, ""


_serie = {}                  # simbolo -> {ts: candela oraria}: si scaricano solo le ore nuove


def _aggiorna_serie(sym: str, adesso_ms: float) -> list:
    """Candele orarie CHIUSE di `sym` sugli ultimi `GIORNI` giorni. La prima volta tutte, poi
    solo le ore mancanti (piu' 3 di sicurezza): una richiesta invece di una ventina."""
    from engine.exchange_okx import okx_history
    s = _serie.get(sym)
    if s:
        mancano = int((adesso_ms - max(s)) // H) + 3
        nuove = okx_history(sym, "60", min(mancano, GIORNI * 24), network="mainnet")
    else:
        s = {}
        nuove = okx_history(sym, "60", GIORNI * 24, network="mainnet")
    for cand in nuove:
        if cand[0] + H <= adesso_ms:
            s[cand[0]] = cand
    limite = adesso_ms - GIORNI * 24 * H
    s = {t: v for t, v in s.items() if t >= limite}
    _serie[sym] = s
    return [s[t] for t in sorted(s)]


def _scarica():
    global _in_corso
    from engine import health
    from engine.ampiezza_alt import paniere, adx_di_serie
    try:
        adesso_ms = time.time() * 1000
        kb = _aggiorna_serie("BTCUSDT", adesso_ms)
        btc_h = {k[0]: k[4] for k in kb}
        alt = {}
        for sim in ALT:
            try:
                serie = _aggiorna_serie(sim + "USDT", adesso_ms)
                if len(serie) > 500:
                    alt[sim] = serie
            except Exception:
                continue
        if len(alt) < 20:
            raise RuntimeError(f"alt lette {len(alt)} su {len(ALT)}: troppo poche per l'indice")
        chiu = {a: {k[0]: k[4] for k in v} for a, v in alt.items()}
        ind = {ts: (adx, pdi, mdi) for ts, adx, pdi, mdi in adx_di_serie(paniere(alt))}
        # la fase alla chiusura di una candela 4h = quella dell'ultima ora della candela
        fase_di = lambda b: fase_paniere(b * Q + 3 * H, ind, btc_h, chiu)
        r = calcola(candele_4h(kb), fase_di)
        if r is None:
            raise RuntimeError(f"candele 4h di BTC troppo poche ({len(kb)} ore lette)")
        r["fase_chiusura"] = fase_di(r["candela"])
        with _lock:
            _stato.update(ts=time.time(), cancello=r, errore=None)
        health.record("cancello", True)
    except Exception as e:                                      # mai un errore verso il tick
        with _lock:
            _stato["errore"] = str(e)[:150]
        health.record("cancello", False, str(e)[:150])
    finally:
        with _lock:
            _in_corso = False


def scaduto(letto: float, adesso: float) -> bool:
    """Funzione pura: il dato va rifatto se e' di una candela 4h precedente a quella in corso
    (con `MARGINE` secondi dopo la chiusura, perche' la candela si chiuda sul server)."""
    return (adesso - MARGINE) // 14400 > (letto - MARGINE) // 14400


def leggi(attendi: bool = False) -> dict:
    """L'ultimo stato del cancello, subito. Se e' della candela 4h prima avvia il ricalcolo in background
    (con `attendi` lo aspetta: solo test e diagnosi)."""
    global _in_corso
    adesso = time.time()
    with _lock:
        if _stato["errore"] and _stato["cancello"] is None:
            dovuto = adesso - _stato["tentato"] >= TTL_ERRORE
        elif _stato["errore"]:
            dovuto = adesso - _stato["tentato"] >= TTL_ERRORE and scaduto(_stato["ts"], adesso)
        else:
            dovuto = _stato["ts"] == 0 or scaduto(_stato["ts"], adesso)
        parti = dovuto and not _in_corso and adesso - _stato["tentato"] >= 60
        if parti:
            _in_corso = True
            _stato["tentato"] = adesso
    if parti:
        t = threading.Thread(target=_scarica, name="cancello-mercato", daemon=True)
        t.start()
        if attendi:
            t.join(600)
    with _lock:
        return {"ts": _stato["ts"], "cancello": dict(_stato["cancello"]) if _stato["cancello"] else None,
                "errore": _stato["errore"], "in_corso": _in_corso, "tentato": _stato["tentato"]}


def minuti_aggiornamento(d: dict, adesso: float) -> int:
    """0 = in corso o dovuto adesso."""
    import math
    if d.get("in_corso"):
        return 0
    if d.get("errore"):
        prossimo = float(d.get("tentato") or 0) + TTL_ERRORE
    elif not d.get("ts"):
        return 0
    else:
        prossimo = ((adesso - MARGINE) // 14400 + 1) * 14400 + MARGINE
    return max(0, math.ceil((prossimo - adesso) / 60))
