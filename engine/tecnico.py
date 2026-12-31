"""Per ogni moneta:
  - prezzo e variazione 24h
  - TENDENZA sul 4h: prezzo rispetto a EMA50 e EMA200, e l'ADX 4h per la forza
  - RSI 4h (ipercomprato / ipervenduto)
  - SUPPORTI e RESISTENZE: i minimi e i massimi di swing del 4h (un massimo e' uno
    swing se e' il piu' alto fra le 3 candele prima e le 3 dopo), raggruppati quando
    distano meno di mezzo ATR. Piu' volte il prezzo ha girato su quella zona, piu' la
    zona conta: lo dice il numero di "tocchi"
  - PIVOT del giorno (formula classica sulla candela giornaliera di ieri): P, R1, R2,
    S1, S2. Sono i livelli che guardano in tanti, e per questo spesso funzionano

Cosa NON e': un segnale. Nessun bot lo usa per decidere. E' un quadro per chi guarda.

Le candele si leggono sullo stesso exchange e sulla stessa rete dei bot (come il
Magister, `_riferimento_macro`), mai sul demo."""
import time
import logging

log = logging.getLogger("tecnico")

SWING = 3              # candele per lato per riconoscere un massimo/minimo di swing
CACHE_TTL = 300        # s: i livelli sul 4h cambiano lentamente
MAX_LIVELLI = 3        # supporti e resistenze da mostrare per lato

_cache = {}            # (exchange, network, symbol) -> (ts, dict)


def _swing(kl: list) -> tuple[list, list]:
    """Massimi e minimi di swing sulle candele CHIUSE (4h)."""
    from engine.strategies.base import solo_chiuse
    chiuse = solo_chiuse(kl, 240)
    alti, bassi = [], []
    for i in range(SWING, len(chiuse) - SWING):
        h, lo = float(chiuse[i][2]), float(chiuse[i][3])
        finestra = chiuse[i - SWING:i + SWING + 1]
        if h >= max(float(k[2]) for k in finestra):
            alti.append(h)
        if lo <= min(float(k[3]) for k in finestra):
            bassi.append(lo)
    return alti, bassi


def _zone(livelli: list, tolleranza: float) -> list:
    """Raggruppa livelli vicini in zone: (prezzo medio, tocchi)."""
    zone = []
    for x in sorted(livelli):
        if zone and x - zone[-1][-1] <= tolleranza:
            zone[-1].append(x)
        else:
            zone.append([x])
    return [(sum(z) / len(z), len(z)) for z in zone]


def pivot_classico(giornaliera: list) -> dict | None:
    """Pivot sulla candela giornaliera CHIUSA piu' recente (quella di ieri)."""
    from engine.strategies.base import solo_chiuse
    chiuse = solo_chiuse(giornaliera, 1440)
    if not chiuse:
        return None
    _, _, h, lo, c = [float(x) for x in chiuse[-1][:5]]
    p = (h + lo + c) / 3
    return {"P": p, "R1": 2 * p - lo, "S1": 2 * p - h, "R2": p + (h - lo), "S2": p - (h - lo)}


def analizza(kl4h: list, kl1d: list = None) -> dict | None:
    """Quadro tecnico da candele 4h (almeno ~60) e, se ci sono, giornaliere."""
    from engine.strategies.base import ema, atr, adx, rsi
    if not kl4h or len(kl4h) < 60:
        return None
    ch = [float(k[4]) for k in kl4h]
    px = ch[-1]
    a = atr(kl4h, 14) or 0
    e50 = ema(ch, 50)[-1]
    e200 = ema(ch, 200)[-1] if len(ch) >= 200 else None
    forza = adx(kl4h)
    if e200 is not None and px > e50 > e200:
        tend = "rialzista"
    elif e200 is not None and px < e50 < e200:
        tend = "ribassista"
    elif px > e50:
        tend = "sopra la media 50"
    else:
        tend = "sotto la media 50"
    alti, bassi = _swing(kl4h)
    zone = _zone(alti + bassi, max(a * 0.5, px * 0.001))
    sup = sorted([z for z in zone if z[0] < px], key=lambda z: -z[0])[:MAX_LIVELLI]
    res = sorted([z for z in zone if z[0] > px], key=lambda z: z[0])[:MAX_LIVELLI]
    var24 = (px / ch[-7] - 1) * 100 if len(ch) >= 7 else None   # 6 candele da 4h = 24h
    return {
        "prezzo": px,
        "var24h_pct": var24,
        "tendenza": tend,
        "adx_4h": forza,
        "rsi_4h": rsi(ch, 14),
        "ema50": e50, "ema200": e200, "atr_4h": a,
        "supporti": [{"livello": z[0], "distanza_pct": (z[0] / px - 1) * 100, "tocchi": z[1]}
                     for z in sup],
        "resistenze": [{"livello": z[0], "distanza_pct": (z[0] / px - 1) * 100, "tocchi": z[1]}
                       for z in res],
        "pivot": pivot_classico(kl1d) if kl1d else None,
    }


def quadro(user_id: int, simboli: list = None) -> dict:
    """{simbolo: analisi} per BTC, ETH e i simboli passati (es. le posizioni aperte).

    Mai un'eccezione: un simbolo che non si legge semplicemente manca."""
    fuori = {}
    try:
        from engine.magister import _riferimento_macro
        from engine.exchange import get_klines
        ex, net, demo, macro = _riferimento_macro(user_id)
    except Exception as e:
        log.warning("quadro tecnico: riferimento non risolto (%s)", e)
        return fuori
    elenco = [s_ex for _, s_ex in macro]
    for s in (simboli or []):
        if s and s not in elenco:
            elenco.append(s)
    for s_ex in elenco:
        nome = s_ex
        ck = (ex, net, s_ex)
        hit = _cache.get(ck)
        if hit and time.time() - hit[0] < CACHE_TTL:
            fuori[nome] = hit[1]
            continue
        try:
            k4 = get_klines(s_ex, "240", 220, "linear", False, exchange=ex, demo=demo, network=net)
            try:
                k1d = get_klines(s_ex, "D", 5, "linear", False, exchange=ex, demo=demo, network=net)
            except Exception:
                k1d = None
            an = analizza(k4, k1d)
            if an:
                _cache[ck] = (time.time(), an)
                fuori[nome] = an
        except Exception as e:
            log.warning("quadro tecnico %s: %s", nome, str(e)[:120])
    return fuori


def _p(x: float) -> str:
    """Prezzo leggibile: piu' cifre per le monete da pochi centesimi."""
    if x is None:
        return "-"
    if x >= 1000:
        return f"{x:,.0f}".replace(",", ".")
    if x >= 1:
        return f"{x:.3f}"
    return f"{x:.5f}"


def testo(q: dict) -> str:
    """Il quadro in righe per Telegram (HTML semplice)."""
    righe = []
    for nome, a in q.items():
        v = a.get("var24h_pct")
        righe.append(f"<b>{nome}</b> {_p(a['prezzo'])}"
                     + (f" ({v:+.1f}% ~24h)" if v is not None else ""))
        righe.append(f"  tendenza 4h: {a['tendenza']} · ADX {a['adx_4h']:.0f} · "
                     f"RSI {a['rsi_4h']:.0f}")
        if a["resistenze"]:
            righe.append("  resistenze: " + ", ".join(
                f"{_p(r['livello'])} ({r['distanza_pct']:+.1f}%, {r['tocchi']}x)"
                for r in a["resistenze"]))
        if a["supporti"]:
            righe.append("  supporti: " + ", ".join(
                f"{_p(s['livello'])} ({s['distanza_pct']:+.1f}%, {s['tocchi']}x)"
                for s in a["supporti"]))
        pv = a.get("pivot")
        if pv:
            righe.append(f"  pivot oggi: S1 {_p(pv['S1'])} · P {_p(pv['P'])} · R1 {_p(pv['R1'])}")
    return "\n".join(righe)
