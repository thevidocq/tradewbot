"""quando i bot hanno guadagnato e quando hanno perso."""
import time

SOGLIA_BTC = 25          # ADX 4h di BTC: la soglia della card ADX
FINESTRA_BTC = 120       # candele 4h: la finestra della riga 4h della card ADX
TTL = 600                # una lettura di BTC ogni 10 minuti per exchange e rete
_cache = {}

# strategie che, con l'Indice attivo, aprono long sulle alt solo in Fase Iniziale
LONG_IN_PAUSA = ("rotation", "trend")


def stato_btc(candele: list) -> dict | None:
    """Funzione pura."""
    from engine.ampiezza_alt import adx_di, decimo
    from engine.strategies import base as _base
    w = list(candele)[-FINESTRA_BTC:]
    r = adx_di(w)
    if not r:
        return None
    _, pdi, mdi = r
    adx = _base.adx([(c[0], 0.0, c[1], c[2], c[3]) for c in w])
    if float(decimo(adx)) < SOGLIA_BTC:
        st = "laterale"
    else:
        st = "salita" if pdi > mdi else "discesa"
    return {"stato": st, "adx": round(adx, 2), "pdi": round(pdi, 2), "mdi": round(mdi, 2)}


def classifica(indice: str, btc: str | None, dati: dict | None) -> str:
    """Funzione pura: favorevole / neutro / sfavorevole dalla casella fase + BTC dello
    storico mensile (`storico.tabella`); nd se manca un dato o lo storico."""
    if not indice or indice == "nd" or not btc or not dati:
        return "nd"
    esito = ((dati.get("combinazioni") or {}).get(f"{indice}|{btc}") or {}).get("esito")
    return "favorevole" if esito == "OK" else "sfavorevole" if esito == "NO" else "neutro"


SOLO_LONG = ("rotation", "dca")      # strategie che non aprono mai short


def nome_breve(nome: str) -> str:
    """Nome del bot senza le etichette di servizio (AUTO, exchange, REAL/OK)."""
    via = {"AUTO", "OKX", "BYBIT", "BITGET", "BINANCE", "REAL", "OK", "PAPER", "DEMO"}
    parole = [w for w in (nome or "").replace("-", " ").split() if w.upper() not in via]
    return " ".join(parole) or (nome or "?")


def stato_bot(strategia: str, par: dict, magister_pausa: bool, ctx: dict) -> dict:
    """cosa puo' fare il bot ADESSO, con le stesse regole del motore."""
    from engine.magister import SUITABILITY
    if magister_pausa:
        return {"stato": "fermo", "motivi": ["Magister"], "verso": 0}
    if ctx.get("shock") and SUITABILITY.get(strategia, {}).get("high_vol") == "pause":
        return {"stato": "fermo", "motivi": ["shock"], "verso": 0}
    if ctx.get("evento"):
        return {"stato": "fermo", "motivi": ["evento"], "verso": 0}
    da_laterale = SUITABILITY.get(strategia, {}).get("trend") == "pause"
    canc = ctx.get("cancello") if ctx.get("cancello_attivo") and not da_laterale else None
    if canc == 0:
        return {"stato": "fermo", "motivi": ["cancello"], "verso": 0}
    indice = ctx.get("indice") or "nd"
    no_long, no_short = [], []
    if ctx.get("indice_attivo") and strategia in LONG_IN_PAUSA and indice not in ("favorevole", "avanzata"):
        no_long.append("Indice Altcoin")
    try:
        soglia_alt = float(par.get("alt_breadth_max") or 0)
    except (TypeError, ValueError):
        soglia_alt = 0.0
    if soglia_alt > 0 and ctx.get("pct") is not None and ctx["pct"] >= soglia_alt:
        no_long.append("alt surriscaldate")
    if canc == 1 and strategia not in SOLO_LONG:
        no_short.append("cancello")              # chi apre solo long non perde niente
    if canc == -1:
        no_long.append("cancello")
    if strategia in SOLO_LONG:
        no_short.append("solo long")
    if int(par.get("btc_align") or 0):
        v = ctx.get("ema50")
        if v != "su":
            no_long.append("BTC 4h")
        if v != "giu":
            no_short.append("BTC 4h")
    modo = int(par.get("short_alt") or 0)
    if modo >= 2 or (modo == 1 and indice != "ribassista"):
        no_short.append("short_alt")
    if no_long and no_short:
        stato, motivi = "fermo", list(dict.fromkeys(no_long + [m for m in no_short if m != "solo long"]))
    elif no_long:
        stato, motivi = "solo_short", no_long
    elif no_short:
        stato, motivi = "solo_long", [m for m in no_short if m != "solo long"]
    else:
        stato, motivi = "opera", []
    fase = ctx.get("fase") or indice
    verso = (ctx.get("letture") or {}).get(strategia, {}).get(fase, 0) if stato == "opera" or (
        stato == "solo_long" and strategia in SOLO_LONG and not motivi) else 0
    if stato == "solo_long" and strategia in SOLO_LONG and not motivi:
        stato = "opera"          # una strategia solo long che apre i suoi long opera per intero
    return {"stato": stato, "motivi": motivi, "verso": verso}


def btc_4h(user_id) -> dict | None:
    """Stato di BTC a 4 ore per l'exchange di riferimento dell'utente (quello del Magister),
    con una lettura ogni TTL secondi. None se non si legge."""
    from engine.magister import _riferimento_macro
    from engine.exchange import get_klines
    from engine import ampiezza_alt as _aa
    from engine.strategies.base import solo_chiuse
    ex, net, demo, macro = _riferimento_macro(user_id)
    c = _cache.get((ex, net))
    adesso = time.time()
    if c and adesso - c[0] < TTL and (adesso - 60) // 14400 == (c[0] - 60) // 14400:
        return c[1]
    btc = next((s_ex for s, s_ex in macro if _aa._base(s) == "BTC"), None)
    if not btc:
        return None
    kl = solo_chiuse(get_klines(btc, "240", FINESTRA_BTC + 2, "linear", False, exchange=ex, demo=demo,
                                network=net) or [], 240)
    r = stato_btc([(k[0], float(k[2]), float(k[3]), float(k[4])) for k in kl])
    if r is not None:
        r["ema50"] = verso_ema50([float(k[4]) for k in kl])
    _cache[(ex, net)] = (time.time(), r)
    return r


def verso_ema50(chiuse: list) -> str | None:
    """la regola di `btc_align`,
    uguale a `BotRunner._btc_direzione` (120 candele chiuse, almeno 60)."""
    from engine.strategies.base import ema
    if len(chiuse) < 60:
        return None
    return "su" if chiuse[-1] > ema(chiuse, 50)[-1] else "giu"
