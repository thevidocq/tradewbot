"""Classe base Strategy + indicatori. Le strategie sono plugin registrati nel registry."""
import time
import logging
from dataclasses import dataclass

log = logging.getLogger("strategy")
# Scarto medio stimato, per lato, fra prezzo atteso e prezzo eseguito. Lo usano il costo
# minimo delle strategie e il backtest.
SLITTAMENTO = 0.0005
_ATTESE_VISTE = {}


def ultima_in_formazione(klines: list, minuti, adesso: float = None) -> bool:
    m = TIMEFRAME_MINUTES.get(str(minuti)) if not isinstance(minuti, (int, float)) else minuti
    if not m or not klines:
        return True
    try:
        return float(klines[-1][0]) / 1000.0 + m * 60 > (adesso or time.time())
    except (TypeError, ValueError, IndexError):
        return True


def solo_chiuse(klines: list, minuti, adesso: float = None) -> list:
    """Copia nuova in ogni caso."""
    kl = list(klines or [])
    return kl[:-1] if kl and ultima_in_formazione(kl, minuti, adesso) else kl


# Timeframe candele supportati (Bybit, minuti). Usato per il param 'timeframe' configurabile
# e dal backtest/walk-forward per slice temporali. Solo intervalli al minuto (int valido).
TIMEFRAME_MINUTES = {"1": 1, "3": 3, "5": 5, "15": 15, "30": 30, "60": 60, "120": 120, "240": 240}


# ---------- indicatori (su liste di close, niente numpy per tenere l'immagine leggera) ----------

def ema(values: list[float], period: int) -> list[float]:
    """EMA con seed SMA: i primi `period-1` punti ripetono il primo valore (placeholder),
    il punto `period-1` e' la SMA, poi smoothing standard. Evita il bias del warm-up
    che falsava i primi ~3*period valori partendo da values[0]."""
    n = len(values)
    if n == 0:
        return []
    if n < period:
        # non abbastanza dati: EMA classica come fallback (best-effort)
        k = 2 / (period + 1)
        out = [values[0]]
        for v in values[1:]:
            out.append(v * k + out[-1] * (1 - k))
        return out
    k = 2 / (period + 1)
    seed = sum(values[:period]) / period
    out = [values[0]] * (period - 1) + [seed]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(values: list[float], period: int = 14) -> float:
    """RSI di Wilder (1978):"""
    if len(values) < period + 1:
        return 50.0
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [d if d > 0 else 0.0 for d in deltas]
    losses = [-d if d < 0 else 0.0 for d in deltas]
    # seed: media semplice sui primi `period`, poi smoothing di Wilder
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    for i in range(period, len(deltas)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
    if avg_l == 0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return 100 - 100 / (1 + rs)


def rsi_series(values: list[float], period: int = 14) -> list[float]:
    """Serie RSI di Wilder per ogni barra (serve alle divergenze). Allineata a `values`
    dopo le prime `period` barre; le iniziali sono riempite con 50 (neutro)."""
    n = len(values)
    if n < period + 1:
        return [50.0] * n
    deltas = [values[i] - values[i - 1] for i in range(1, n)]
    gains = [d if d > 0 else 0.0 for d in deltas]
    losses = [-d if d < 0 else 0.0 for d in deltas]
    out = [50.0] * (period)
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    def _val(g, l):
        if l == 0:
            return 100.0 if g > 0 else 50.0
        return 100 - 100 / (1 + g / l)
    out.append(_val(avg_g, avg_l))
    for i in range(period, len(deltas)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        out.append(_val(avg_g, avg_l))
    return out


def macd(values: list[float], fast: int = 12, slow: int = 26, signal: int = 9):
    """MACD classico (Appel): linea = EMA12 - EMA26, segnale = EMA9 della linea,
    istogramma = linea - segnale. Ritorna (macd_line, signal_line, hist) come ultimi valori
    + la serie dell'istogramma per leggere il momentum (crescente/calante)."""
    if len(values) < slow + signal:
        return 0.0, 0.0, 0.0, [0.0, 0.0]
    ef = ema(values, fast)
    es = ema(values, slow)
    line = [ef[i] - es[i] for i in range(len(values))]
    sigl = ema(line, signal)
    hist = [line[i] - sigl[i] for i in range(len(values))]
    return line[-1], sigl[-1], hist[-1], hist


def rsi_divergence(klines: list, lookback: int = 30, period: int = 14) -> str | None:
    """Rileva divergenze prezzo/RSI sugli ultimi `lookback` barre.
    - 'bullish': prezzo fa un minimo piu' basso ma l'RSI fa un minimo piu' alto
      (la spinta ribassista si esaurisce -> possibile rialzo)
    - 'bearish': prezzo fa un massimo piu' alto ma l'RSI un massimo piu' basso
      (la spinta rialzista si esaurisce -> possibile ribasso)
    Ritorna 'bullish' | 'bearish' | None. Confronta gli ultimi due estremi locali."""
    closes = [k[4] for k in klines]
    if len(closes) < lookback + period:
        return None
    rs = rsi_series(closes, period)
    window = closes[-lookback:]
    rwin = rs[-lookback:]
    # estremi locali con CONFERMA A 2 CANDELE per lato: un pivot a 1 candela
    # scatta su ogni micro-oscillazione e generava divergenze di puro rumore.
    lows = [i for i in range(2, len(window) - 2)
            if window[i] < window[i - 1] and window[i] < window[i - 2]
            and window[i] < window[i + 1] and window[i] < window[i + 2]]
    highs = [i for i in range(2, len(window) - 2)
             if window[i] > window[i - 1] and window[i] > window[i - 2]
             and window[i] > window[i + 1] and window[i] > window[i + 2]]
    if len(lows) >= 2:
        a, b = lows[-2], lows[-1]
        if window[b] < window[a] and rwin[b] > rwin[a]:
            return "bullish"
    if len(highs) >= 2:
        a, b = highs[-2], highs[-1]
        if window[b] > window[a] and rwin[b] < rwin[a]:
            return "bearish"
    return None


def bollinger(values: list[float], period: int = 20, mult: float = 2.0):
    if len(values) < period:
        m = sum(values) / len(values)
        return m, m, m
    win = values[-period:]
    m = sum(win) / period
    var = sum((v - m) ** 2 for v in win) / period
    sd = var ** 0.5
    return m - mult * sd, m, m + mult * sd


def donchian(highs: list[float], lows: list[float], period: int = 20):
    return max(highs[-period:]), min(lows[-period:])


def fmt_px(v) -> str:
    """    Il fisso ':.2f' azzerava i prezzi sub-centesimo dei meme coin (PEPE 0.0027
    diventava 'Donchian high 0.00' nel log)."""
    import math
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    if v == 0:
        return "0"
    a = abs(v)
    if a >= 1:
        return f"{v:.2f}"
    dec = min(12, 3 - int(math.floor(math.log10(a))))   # 4 cifre significative
    return f"{v:.{dec}f}"


def vol_ratio(klines: list, lookback: int = 20, skip_last: int = 1) -> float:
    """Volume della candela di riferimento vs media delle precedenti `lookback`."""
    off = 1 + max(0, int(skip_last))
    if len(klines) < lookback + off:
        return 1.0
    cur = klines[-off][5]
    hist = [k[5] for k in klines[-lookback - off:-off]]
    avg = sum(hist) / len(hist)
    return cur / avg if avg > 0 else 1.0


def true_ranges(klines: list) -> list[float]:
    trs = []
    for i in range(1, len(klines)):
        h, l, pc = klines[i][2], klines[i][3], klines[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return trs


def atr(klines: list, period: int = 14) -> float:
    """ATR di Wilder: seed = media dei primi TR, poi smoothing esponenziale.
    Coincide coi valori di TradingView, a differenza della media semplice."""
    trs = true_ranges(klines)
    if len(trs) < period:
        return sum(trs) / len(trs) if trs else 0.0
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a


def squeeze_on(klines: list, period: int = 20, mult_bb: float = 2.0, mult_kc: float = 1.5) -> bool:
    """Squeeze TTM: True quando le bande di Bollinger stanno DENTRO i canali di Keltner,
    cioè la volatilità è compressa (una 'molla carica'). Valutato sull'ultima candela
    chiusa (la live in formazione è esclusa)."""
    sub = klines[:-1]
    closes = [k[4] for k in sub]
    if len(closes) < period + 1:
        return False
    lo_bb, _m, up_bb = bollinger(closes, period, mult_bb)
    mid_kc = ema(closes, period)[-1]
    a = atr(sub, period)
    if a <= 0:
        return False
    return up_bb < (mid_kc + mult_kc * a) and lo_bb > (mid_kc - mult_kc * a)


def squeezed_recently(klines: list, lookback: int = 6, period: int = 20,
                      mult_bb: float = 2.0, mult_kc: float = 1.5) -> bool:
    """True se c'è stato uno squeeze in una qualsiasi delle ultime `lookback` candele
    chiuse. Serve a confermare che un breakout è il RILASCIO di una compressione
    precedente, non una rottura qualunque nata nel rumore."""
    n = len(klines)
    for i in range(max(1, lookback)):
        sub = klines[:n - i] if i else klines
        if len(sub) < period + 2:
            continue
        if squeeze_on(sub, period, mult_bb, mult_kc):
            return True
    return False


def adx(klines: list, period: int = 14) -> float:
    """ADX di Wilder: forza del trend (0-100), indipendente dalla direzione.
    < 20 = mercato laterale/senza trend (rumore), > 25 = trend solido.
    Serve come filtro: evita di tradare breakout/cross nel rumore."""
    if len(klines) < period * 2 + 1:
        return 0.0
    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, len(klines)):
        up = klines[i][2] - klines[i - 1][2]      # high diff
        dn = klines[i - 1][3] - klines[i][3]      # low diff
        plus_dm.append(up if (up > dn and up > 0) else 0.0)
        minus_dm.append(dn if (dn > up and dn > 0) else 0.0)
        h, l, pc = klines[i][2], klines[i][3], klines[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))

    def wilder_smooth(xs):
        s = sum(xs[:period])
        out = [s]
        for x in xs[period:]:
            s = s - s / period + x
            out.append(s)
        return out

    if len(trs) < period:
        return 0.0
    str_ = wilder_smooth(trs)
    sp = wilder_smooth(plus_dm)
    sm = wilder_smooth(minus_dm)
    dxs = []
    for tr, p, m in zip(str_, sp, sm):
        if tr == 0:
            continue
        pdi = 100 * p / tr
        mdi = 100 * m / tr
        denom = pdi + mdi
        dxs.append(100 * abs(pdi - mdi) / denom if denom else 0.0)
    if len(dxs) < period:
        return sum(dxs) / len(dxs) if dxs else 0.0
    # ADX = media smussata del DX
    a = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        a = (a * (period - 1) + dx) / period
    return a


def _clamp01(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def signal_score(klines: list, direction: str, sig: dict | None = None) -> tuple[float, dict]:
    """Punteggio 0..1 sulla QUALITÀ di un setup, da più fattori indipendenti.

    NON è un generatore di segnali: lo si calcola DOPO che la strategia ha già deciso di
    aprire (direction = 'long'|'short'), per modulare convinzione (sizing). Un punteggio
    alto = setup con più fattori a favore; basso = setup mediocre da rischiare meno.

    Fattori (ognuno 0..1):
      - trend (ADX): trend più forte = breakout/continuazioni più affidabili.
      - rsi: momentum NELLA direzione del trade (FIX del bug storico: prima premiava lo
             "spazio di movimento" e dava punteggio alto a un long mentre l'RSI crollava).
      - macd: istogramma coerente con la direzione (poco sensibile al rumore).
      - volatility: ATR in una fascia "sana" (né morto né caotico).
      - entry_pen: penalità PURA se entri sull'estremo già esaurito; si attenua in trend
                   forte (sulla banda in trend è cavalcata, non esaurimento).

    Pesi PRUDENTI, non ottimizzati su dati storici (si tarano in demo nel tempo).
    """
    out = {}
    is_long = direction == "long"
    closes = [k[4] for k in klines]
    if len(closes) < 30:
        return 0.5, {"note": "storia insufficiente, score neutro"}

    # --- trend_strength (ADX) ---
    adx_v = adx(klines)
    f_trend = _clamp01((adx_v - 12) / 28)        # 12 = rumore, 40 = trend molto forte
    out["trend"] = round(f_trend, 3)

    # --- rsi_alignment (FIX: momentum nella direzione giusta) ---
    rs = rsi_series(closes)
    if len(rs) >= 3:
        r_now = rs[-1]; slope = rs[-1] - rs[-3]
        if is_long:
            level = _clamp01((r_now - 50) / 25)   # 50->0, 75->1
            mom = _clamp01(0.5 + slope / 10)
        else:
            level = _clamp01((50 - r_now) / 25)
            mom = _clamp01(0.5 - slope / 10)
        f_rsi = 0.6 * level + 0.4 * mom
    else:
        f_rsi = 0.5
    out["rsi"] = round(f_rsi, 3)

    # --- macd_alignment (istogramma coerente, poco sensibile al rumore) ---
    try:
        _ml, _sl, hist, _hs = macd(closes)
        denom = abs(closes[-1]) * 0.01 + 1e-9
        f_macd = _clamp01(0.5 + (hist if is_long else -hist) / denom)
    except Exception:
        f_macd = 0.5
    out["macd"] = round(f_macd, 3)

    # --- volatility_fit (ATR% in fascia sana ~0.1%..1.2%) ---
    atr_v = atr(klines)
    atr_pct = atr_v / closes[-1] * 100 if closes[-1] else 0
    if atr_pct <= 0:
        f_vol = 0.3
    elif atr_pct < 0.1:
        f_vol = _clamp01(atr_pct / 0.1) * 0.6
    elif atr_pct <= 1.2:
        f_vol = 1.0
    else:
        f_vol = _clamp01(1 - (atr_pct - 1.2) / 2)
    out["volatility"] = round(f_vol, 3)

    # --- entry_penalty (penalità pura 0.5..1.0, attenuata in trend forte) ---
    try:
        lo, mid, up = bollinger(closes)       # bollinger ritorna (lower, mid, upper)
        px_now = closes[-1]
        band = (up - lo) or 1e-9
        pos = (px_now - lo) / band            # 0 = banda bassa, 1 = banda alta
        if is_long:
            raw_pen = 1.0 if pos <= 0.85 else _clamp01(1 - (pos - 0.85) / 0.15) * 0.5 + 0.5
        else:
            raw_pen = 1.0 if pos >= 0.15 else _clamp01(pos / 0.15) * 0.5 + 0.5
        entry_pen = raw_pen + (1 - raw_pen) * f_trend   # in trend forte la penalità svanisce
    except Exception:
        entry_pen = 1.0
    out["entry_pen"] = round(entry_pen, 3)

    # --- combinazione: contesto (long/short uguale) + direzione, poi penalità ---
    context = 0.6 * f_trend + 0.4 * f_vol
    aligned = 0.6 * f_rsi + 0.4 * f_macd
    score = round(_clamp01((0.45 * context + 0.55 * aligned) * entry_pen), 3)
    out["context"] = round(context, 3); out["aligned"] = round(aligned, 3)
    out["score"] = score
    return score, out


def vwap(klines: list, lookback: int = 0) -> float:
    """VWAP: prezzo medio ponderato per il volume. Riferimento istituzionale,
    spartiacque tra zona compratori/venditori. lookback=0 = tutta la finestra.
    Usa il typical price (H+L+C)/3 per candela."""
    ks = klines[-lookback:] if lookback else klines
    num = den = 0.0
    for k in ks:
        tp = (k[2] + k[3] + k[4]) / 3
        num += tp * k[5]
        den += k[5]
    return num / den if den else (ks[-1][4] if ks else 0.0)


def volume_delta(klines: list, lookback: int = 20) -> float:
    """Proxy di volume delta su candela: stima netta compratori-venditori usando
    la posizione del close nel range (close vicino al massimo = pressione d'acquisto).
    Normalizzato -1..+1 sulla finestra. NB: senza dati tick e' una stima, non il delta reale."""
    ks = klines[-lookback - 1:-1] if len(klines) > lookback + 1 else klines[:-1] or klines
    signed = 0.0
    tot = 0.0
    for k in ks:
        rng = k[2] - k[3]
        if rng <= 0:
            continue
        # close position: -1 (sul minimo) .. +1 (sul massimo)
        pos = ((k[4] - k[3]) - (k[2] - k[4])) / rng
        signed += pos * k[5]
        tot += k[5]
    return signed / tot if tot else 0.0


def confirmation_veto(klines: list, direction: str, p: dict, sig: dict) -> str | None:
    """Filtri di conferma unificati per le aperture. Ritorna il motivo del veto
    (stringa) o None se l'apertura e' confermata. Tutti OFF di default: si attivano
    impostando il relativo parametro nel wizard. direction = 'long' | 'short'.
    Annota i valori calcolati in sig per il decision log.

    Filtri disponibili:
      adx_min        > 0  : ADX (forza trend) deve superare la soglia (no rumore laterale)
      use_vwap_filter 1   : opera solo dal lato giusto del VWAP
      min_vol_delta  > 0  : pressione compratori/venditori coerente col lato (volume delta)
      trend_ema      > 0  : prezzo dal lato giusto della EMA di tendenza (filtro direzionale)
      rsi_block_extreme 1 : non comprare ipercomprato (>70) / non vendere ipervenduto (<30)
      use_macd       1    : l'istogramma MACD deve confermare il momentum del lato
      use_divergence 1    : blocca se c'e' una divergenza RSI contraria al lato
    """
    is_long = direction == "long"

    if p.get("adx_min", 0) > 0:
        ax = adx(klines)
        sig["adx"] = round(ax, 1)
        if ax < p["adx_min"]:
            return f"ADX {ax:.0f} < {p['adx_min']}: mercato senza trend"

    if p.get("use_vwap_filter", 0):
        vw = vwap(klines, 60)
        sig["vwap"] = round(vw, 4)
        px = klines[-1][4]
        if is_long and px < vw:
            return "long sotto VWAP: contro la pressione dominante"
        if not is_long and px > vw:
            return "short sopra VWAP: contro la pressione dominante"

    if p.get("min_vol_delta", 0) > 0:
        vd = volume_delta(klines)
        sig["vol_delta"] = round(vd, 2)
        thr = p["min_vol_delta"]
        if is_long and vd < thr:
            return f"volume delta {vd:+.2f} < +{thr}: pressione d'acquisto debole"
        if not is_long and vd > -thr:
            return f"volume delta {vd:+.2f} > -{thr}: pressione di vendita debole"

    if p.get("trend_ema", 0) > 0:
        te = ema([k[4] for k in klines], int(p["trend_ema"]))[-1]
        sig["trend_ema"] = round(te, 4)
        px = klines[-1][4]
        if is_long and px < te:
            return f"prezzo sotto EMA{int(p['trend_ema'])}: trend di fondo ribassista"
        if not is_long and px > te:
            return f"prezzo sopra EMA{int(p['trend_ema'])}: trend di fondo rialzista"

    if p.get("rsi_block_extreme", 0):
        rv = sig.get("rsi")
        if rv is None:
            rv = rsi([k[4] for k in klines]); sig["rsi"] = round(rv, 1)
        if is_long and rv > 70:
            return f"RSI {rv:.0f} > 70: gia' ipercomprato, no long"
        if not is_long and rv < 30:
            return f"RSI {rv:.0f} < 30: gia' ipervenduto, no short"

    if p.get("use_macd", 0):
        _closes = [k[4] for k in klines]
        if len(_closes) >= 35:   # 26 (slow) + 9 (signal)
            line, sigl, hist, hser = macd(_closes)
            sig["macd_hist"] = round(hist, 5)
            # momentum: istogramma dal lato giusto e non in inversione contraria
            rising = len(hser) >= 2 and hser[-1] > hser[-2]
            if is_long and (hist < 0 or not rising):
                return f"MACD non conferma il long (hist {hist:+.4f}, momentum {'su' if rising else 'giu'})"
            if not is_long and (hist > 0 or rising):
                return f"MACD non conferma lo short (hist {hist:+.4f}, momentum {'su' if rising else 'giu'})"

    if p.get("use_divergence", 0):
        dv = rsi_divergence(klines)
        if dv:
            sig["divergence"] = dv
        # blocca solo se la divergenza e' CONTRARIA al lato che vorremmo aprire
        if is_long and dv == "bearish":
            return "divergenza ribassista RSI: spinta rialzista in esaurimento"
        if not is_long and dv == "bullish":
            return "divergenza rialzista RSI: spinta ribassista in esaurimento"

    # order book imbalance (veto difensivo): se la liquidita' nei primi livelli e'
    # pesantemente contro il lato che vorremmo aprire, e' rischioso entrare ora.
    # ob_imbalance_block e' la soglia (0 = off, es. 0.6 = blocca se >60% contro).
    # Aggregato sui primi livelli per attenuare lo spoofing; usato SOLO come veto.
    obt = p.get("ob_imbalance_block", 0)
    if obt and obt > 0:
        ob = p.get("_orderbook")   # iniettato dal runner (best-effort, puo' mancare)
        if ob and ob.get("imbalance") is not None:
            imb = ob["imbalance"]
            sig["ob_imbalance"] = imb
            if is_long and imb <= -obt:
                return (f"order book sbilanciato in vendita ({imb:+.2f}): "
                        f"muro di offerte contro il long")
            if not is_long and imb >= obt:
                return (f"order book sbilanciato in acquisto ({imb:+.2f}): "
                        f"muro di domande contro lo short")

    return None


# ---------- contratto strategia ----------

@dataclass
class Signal:
    action: str            # open_long | open_short | close | hold
    reason: str
    stop_loss: float | None = None
    take_profit: float | None = None
    signals: dict | None = None   # snapshot indicatori per il decision log
    strength: float = 1.0         # forza del segnale (per il ranking in auto mode)
    score: float | None = None    # qualità del setup 0..1 (conviction sizing); None = non valutato
    ref_price: float | None = None


class Strategy:
    """Base. params arriva dal params_json del bot, position è la riga positions (o None)."""
    name = "base"
    interval = "1"        # timeframe candele (default; override per-bot via param 'timeframe')
    default_cooldown_hours = 8.0   # cooldown post-stop di default (override per strategia)
    needs_klines = 200
    signed_params: tuple = ()
    default_params: dict = {}

    def __init__(self, params: dict):
        self.p = {**self.default_params, **(params or {})}
        # timeframe configurabile per-bot: se il param 'timeframe' è valido, sovrascrive
        # l'intervallo di classe SOLO su questa istanza (l'accesso di classe resta il default).
        # Meno trade su timeframe alti = meno commissioni. Default = intervallo della strategia.
        tf = str(self.p.get("timeframe") or "").strip()
        if tf and tf in TIMEFRAME_MINUTES:
            self.interval = tf

    def signal_klines(self, klines: list) -> list:
        """Candele su cui calcolare i SEGNALI D'INGRESSO.

        Con confirm_on_close=1 (live) si esclude la candela IN FORMAZIONE: la
        decisione avviene sulla candela CHIUSA. Motivo: un cross EMA o un RSI
        estremo calcolati sulla candela live possono apparire e sparire dentro la
        stessa candela (repaint intrabar), mentre il backtest valuta sempre al
        close di ogni barra -> senza questo, il live non replica il backtest PER
        COSTRUZIONE e il walk-forward valida un comportamento diverso da quello
        che gira davvero.

        Nel backtest (_closed_candles=1, iniettato da run_backtest) le candele
        sono già tutte chiuse: nessun taglio, parità esatta.

        La GESTIONE della posizione (SL/TP/trailing/heal) resta sempre sul prezzo
        live: la reattività della rete di sicurezza non si tocca."""
        if (self.p.get("confirm_on_close", 0) and not self.p.get("_closed_candles")
                and len(klines) > 2):
            _chiusa = not ultima_in_formazione(klines, str(self.interval))
            if _chiusa:
                if _ATTESE_VISTE.get(self.name) != klines[-1][0]:
                    _ATTESE_VISTE[self.name] = klines[-1][0]
                    log.info("%s: candela nuova non ancora arrivata dall'exchange, si "
                             "decide sull'ultima chiusa (aperta %s)", self.name,
                             time.strftime("%d/%m/%Y %H:%M:%S UTC",
                                           time.gmtime(float(klines[-1][0]) / 1000)))
                return list(klines)
            return klines[:-1]
        return klines

    def signal_vol_ratio(self, klines: list, ks: list) -> float:
        """        - Serie segnale tutta CHIUSA (backtest via _closed_candles, oppure live con
          confirm_on_close che ha tagliato la forming): la candela segnale è ks[-1]
          -> skip_last=0. Prima si misurava sempre klines[-2]: in live col
          confirm_on_close era giusto per caso, in backtest si misurava la candela
          PRIMA del segnale (parità rotta).
        - Live senza confirm_on_close (ks is klines, ultima in formazione): volume
          parziale non confrontabile -> comportamento storico, ultima chiusa [-2]."""
        if self.p.get("_closed_candles") or ks is not klines:
            return vol_ratio(ks, skip_last=0)
        return vol_ratio(klines)

    def tp_floor(self, entry: float) -> float:
        """Distanza minima del take-profit dall'entry perché il trade sia profittevole
        al netto delle commissioni di roundtrip (apertura + chiusura). Restituisce una
        distanza di PREZZO (non un livello). 0 se non c'è fee configurata."""
        fee = float(self.p.get("_fee_rate", 0) or 0)
        if fee <= 0 or entry <= 0:
            return 0.0
        mult = float(self.p.get("min_tp_fee_mult", 1.5))   # margine sopra il pareggio fee
        # roundtrip ~ 2x fee sul nozionale -> in termini di prezzo: entry * fee * 2
        # e in ogni caso non sotto il costo intero, slittamento compreso: altrimenti il trade
        # perderebbe anche arrivando al target
        return max(entry * fee * 2 * mult, entry * 2 * (fee + SLITTAMENTO) * 1.1)

    def tp_ok(self, entry: float, tp_distance: float) -> tuple[bool, float, str]:
        """Valuta un TP proposto (come distanza di prezzo) contro il pavimento fee.
        Ritorna (accettabile, tp_distance_effettiva, motivo_se_rifiutato).
        - Se il TP proposto copre già il pavimento: ok, invariato.
        - Se è sotto ma il pavimento è ragionevolmente raggiungibile (<= 2.5x il TP
          proposto): ok, alzato al pavimento.
        - Se il pavimento è troppo lontano rispetto a quanto la volatilità può dare:
          rifiuto (il trade nascerebbe già mangiato dalle fee)."""
        floor = self.tp_floor(entry)
        if floor <= 0 or tp_distance >= floor:
            return True, tp_distance, ""
        # il TP proposto è sotto il pavimento: posso alzarlo solo se non è irrealistico
        if floor <= tp_distance * 2.5:
            return True, floor, ""
        pct = floor / entry * 100
        return False, tp_distance, (f"TP irraggiungibile: per coprire le fee servirebbe "
                                    f"un TP a {pct:.2f}% ma la volatilità ne consente solo "
                                    f"{tp_distance/entry*100:.2f}% — trade evitato")

    def tp_covers_fee(self, entry: float, tp_distance: float) -> tuple[bool, str]:
        """Variante per target FISSI e non spostabili (es. la media di Bollinger del mean
        reversion). A differenza di tp_ok, qui il TP non si può "alzare": o la distanza
        copre il pavimento fee, o il trade non vale la pena e si veta. Ritorna (ok, motivo)."""
        floor = self.tp_floor(entry)
        if floor <= 0 or tp_distance >= floor:
            return True, ""
        return False, (f"target troppo vicino per le fee: il rientro vale "
                       f"{tp_distance/entry*100:.2f}% ma servirebbe almeno "
                       f"{floor/entry*100:.2f}% per coprire le commissioni — trade evitato")

    def evaluate(self, klines: list, position: dict | None) -> Signal:
        raise NotImplementedError

    def proximity(self, klines: list) -> float:
        """Quanto l'engine è vicino a generare un segnale di apertura, da 0 a 1.
        0 = lontano, 1 = sta per scattare (o appena scattato). Serve solo alla
        visualizzazione 'engine vivo': non influenza in alcun modo le decisioni.
        Default neutro 0.5; ogni strategia lo specializza sul proprio trigger."""
        return 0.5
