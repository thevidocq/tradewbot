"""Filtro multi-timeframe (MTF): non aprire mai contro il timeframe superiore.

Regola: long solo se sul TF superiore il prezzo è sopra la EMA50,
short solo se sotto. Mappa: 1m -> 15m, 5m -> 1h, 15m -> 4h.

- Live: una chiamata klines extra sul TF superiore (con la solita cache 10s).
- Backtest: ricampionamento delle stesse candele (parità di logica).
- Best-effort: dati HTF non disponibili o storia insufficiente = filtro
  trasparente, mai bloccante per un problema tecnico.
"""
from engine.strategies.base import ema

HTF_MAP = {"1": "15", "3": "30", "5": "60", "15": "240", "30": "240",
           "60": "240", "120": "D", "240": "D"}     # TF live da chiedere a Bybit
HTF_FACTOR = {"1": 15, "3": 10, "5": 12, "15": 16, "30": 8, "60": 4,
              "120": 12, "240": 6}                    # fattore di ricampionamento backtest
MIN_HTF_BARS = 60


def _direction(closes: list[float]) -> str:
    e50 = ema(closes, 50)[-1]
    return "up" if closes[-1] > e50 else "down"


def _slope(closes: list[float], bars: int = 5) -> float:
    """Pendenza relativa della EMA50 sulle ultime `bars` candele del TF superiore.
    Positiva = trend su, negativa = giù, vicino a 0 = piatto (mercato indeciso)."""
    e = ema(closes, 50)
    if len(e) < bars + 1 or e[-bars - 1] == 0:
        return 0.0
    return (e[-1] - e[-bars - 1]) / abs(e[-bars - 1])


def _check(closes: list[float], action: str, htf_label: str) -> str | None:
    if len(closes) < MIN_HTF_BARS:
        return None  # storia insufficiente: trasparente
    d = _direction(closes)
    slope = _slope(closes)
    FLAT = 0.0015   # sotto questa pendenza il TF superiore è considerato piatto/indeciso
    if action == "open_long":
        if d == "down":
            return f"MTF: timeframe {htf_label} ribassista (prezzo sotto EMA50), long bloccato"
        if slope < FLAT:
            return f"MTF: timeframe {htf_label} senza spinta rialzista (EMA50 piatta), long bloccato"
    if action == "open_short":
        if d == "up":
            return f"MTF: timeframe {htf_label} rialzista (prezzo sopra EMA50), short bloccato"
        if slope > -FLAT:
            return f"MTF: timeframe {htf_label} senza spinta ribassista (EMA50 piatta), short bloccato"
    return None


def confirm_live(symbol: str, interval: str, action: str,
                 category: str, testnet: bool, exchange: str = "bybit",
                 demo: bool = False, network: str = "") -> str | None:
    """Ritorna motivo del veto o None. Chiamato dal runner prima dell'apertura."""
    htf = HTF_MAP.get(interval)
    if not htf:
        return None
    from engine.exchange import get_klines
    try:
        kl = get_klines(symbol, htf, 120, category, testnet, exchange,
                        demo=demo, network=network)
    except Exception:
        return None  # best-effort
    _lbl = {"240": "4h", "D": "1D"}.get(htf, f"{htf}m")
    return _check([k[4] for k in kl], action, _lbl)


def resample(klines: list, factor: int) -> list:
    out = []
    for i in range(0, len(klines) - factor + 1, factor):
        chunk = klines[i:i + factor]
        out.append([chunk[0][0], chunk[0][1],
                    max(c[2] for c in chunk), min(c[3] for c in chunk),
                    chunk[-1][4], sum(c[5] for c in chunk)])
    return out


def confirm_backtest(history: list, interval: str, action: str) -> str | None:
    """Stessa regola, su candele ricampionate dallo storico del backtest."""
    factor = HTF_FACTOR.get(interval)
    if not factor:
        return None
    htf = resample(history, factor)
    return _check([k[4] for k in htf], action, f"x{factor}")


def _bias_check(closes: list[float], action: str, htf_label: str) -> str | None:
    if len(closes) < MIN_HTF_BARS:
        return None  # storia insufficiente: trasparente
    d = _direction(closes)
    slope = _slope(closes)
    FLAT = 0.0015
    if action == "open_short" and d == "up" and slope >= FLAT:
        return (f"HTF bias: timeframe {htf_label} chiaramente rialzista "
                f"(prezzo sopra EMA50, pendenza {slope:+.4f}), short controtendenza bloccato")
    if action == "open_long" and d == "down" and slope <= -FLAT:
        return (f"HTF bias: timeframe {htf_label} chiaramente ribassista "
                f"(prezzo sotto EMA50, pendenza {slope:+.4f}), long controtendenza bloccato")
    return None


def bias_live(symbol: str, interval: str, action: str,
              category: str, testnet: bool, exchange: str = "bybit",
              demo: bool = False, network: str = "") -> str | None:
    """Ritorna motivo del veto o None."""
    htf = HTF_MAP.get(interval)
    if not htf:
        return None
    from engine.exchange import get_klines
    try:
        kl = get_klines(symbol, htf, 120, category, testnet, exchange,
                        demo=demo, network=network)
    except Exception:
        return None  # best-effort
    _lbl = {"240": "4h", "D": "1D"}.get(htf, f"{htf}m")
    return _bias_check([k[4] for k in kl], action, _lbl)


def bias_backtest(history: list, interval: str, action: str) -> str | None:
    """Stessa regola del bias, su candele ricampionate (parità live/backtest)."""
    factor = HTF_FACTOR.get(interval)
    if not factor:
        return None
    htf = resample(history, factor)
    return _bias_check([k[4] for k in htf], action, f"x{factor}")


ADX_HTF_MIN_BARS = 29        # adx() di Wilder a periodo 14 vuole almeno 2*14+1 candele


def _adx_htf_check(klines: list, soglia: float, htf_label: str, azione: str = None):
    """(valore | None, riga di registro, bloccato: bool)."""
    from engine.strategies.base import adx
    if len(klines) < ADX_HTF_MIN_BARS:
        return (None, f"ADX {htf_label}: storia insufficiente ({len(klines)} candele, "
                      f"ne servono {ADX_HTF_MIN_BARS}) - filtro NON applicato", False)
    v = adx(klines)
    if v < soglia:
        return (v, f"ADX {htf_label} {v:.1f} < {soglia:g}: timeframe superiore senza forza, "
                   f"apertura bloccata", True)
    if azione in ("open_long", "open_short"):
        from engine.ampiezza_alt import adx_di
        try:
            r = adx_di([(k[0], k[2], k[3], k[4]) for k in klines])
        except (TypeError, ValueError, IndexError):
            r = None
        if not r:
            return (v, f"ADX {htf_label} {v:.1f} >= {soglia:g}: timeframe superiore con "
                       f"forza; direzione non calcolabile, controllo sul verso NON "
                       f"applicato, apertura ammessa", False)
        _, pdi, mdi = r
        lungo = azione == "open_long"
        if (pdi > mdi) != lungo:
            return (v, f"ADX {htf_label} {v:.1f} >= {soglia:g} ma il trend e' "
                       f"{'al ribasso' if lungo else 'al rialzo'} (+DI {pdi:.1f} / -DI "
                       f"{mdi:.1f}): {'long' if lungo else 'short'} contro il timeframe "
                       f"superiore, apertura bloccata", True)
        return (v, f"ADX {htf_label} {v:.1f} >= {soglia:g}, trend "
                   f"{'al rialzo' if lungo else 'al ribasso'} (+DI {pdi:.1f} / -DI "
                   f"{mdi:.1f}): timeframe superiore con forza e dalla parte giusta, "
                   f"apertura ammessa", False)
    return (v, f"ADX {htf_label} {v:.1f} >= {soglia:g}: timeframe superiore con forza, "
               f"apertura ammessa", False)


def adx_htf_live(symbol: str, interval: str, soglia: float,
                 category: str, testnet: bool, exchange: str = "bybit",
                 demo: bool = False, network: str = "", azione: str = None):
    """ADX sul TF superiore del bot, live."""
    htf = HTF_MAP.get(interval)
    if not htf:
        return (None, f"ADX timeframe superiore: nessun TF superiore per {interval} "
                      f"- filtro NON applicato", False)
    _lbl = {"240": "4h", "D": "1D"}.get(htf, f"{htf}m")
    from engine.exchange import get_klines
    try:
        kl = get_klines(symbol, htf, 120, category, testnet, exchange,
                        demo=demo, network=network)
    except Exception as e:
        return (None, f"ADX {_lbl}: candele non disponibili da {exchange} "
                      f"({type(e).__name__}) - filtro NON applicato", False)
    return _adx_htf_check(kl or [], float(soglia), _lbl, azione)


def adx_htf_backtest(history: list, interval: str, soglia: float,
                     azione: str = None) -> bool:
    """Stessa regola su candele ricampionate. True = apertura bloccata."""
    factor = HTF_FACTOR.get(interval)
    if not factor:
        return False
    return _adx_htf_check(resample(history, factor), float(soglia), f"x{factor}",
                          azione)[2]
