"""Motore sentiment di mercato da fonti esterne reali.

Fonti:
- Fear & Greed Index (alternative.me, gratuito, nessuna chiave)
- Funding rate + open interest dal ticker Bybit (posizionamento della folla)
- Headline news da CryptoPanic (opzionale, token gratuito per-utente)

REGOLA FERREA: il sentiment può solo VETARE un'apertura, mai generarla.
Cache 15 minuti. Ogni fonte è best-effort: se una fonte non risponde si
procede con le altre; se non risponde nessuna, nessun veto (trasparente)."""
import json
import logging
import time
import urllib.request
from engine.safe_http import safe_urlopen
import urllib.parse

from db import q
from security import decrypt
from engine.exchange import MAINNET

log = logging.getLogger("sentiment")

TTL = 900  # 15 min
_cache: dict = {}   # (symbol, user_id) -> (ts, snapshot, verdict)

# soglie regole deterministiche
FNG_EUPHORIA = 85
FNG_PANIC = 15
FUNDING_HOT = 0.0008   # 0.08% per 8h = posizionamento molto sbilanciato


def _http_json(url: str, timeout=10) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "cryptobot/1.0"})
    with safe_urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def fetch_fear_greed() -> int | None:
    try:
        d = _http_json("https://api.alternative.me/fng/?limit=1")
        return int(d["data"][0]["value"])
    except Exception as e:
        log.warning("fear&greed non disponibile: %s", e)
        return None


def fetch_funding_oi(symbol: str, exchange: str = "bybit", network: str = "",
                     demo: bool = False) -> dict:
    if exchange == "okx":
        from engine.exchange_okx import okx_funding_oi
        return okx_funding_oi(symbol, network=network, demo=demo)
    try:
        qs = urllib.parse.urlencode({"category": "linear", "symbol": symbol})
        d = _http_json(f"{MAINNET}/v5/market/tickers?{qs}")
        t = d["result"]["list"][0]
        return {"funding_rate": float(t.get("fundingRate") or 0),
                "open_interest": float(t.get("openInterest") or 0),
                "price_24h_pct": float(t.get("price24hPcnt") or 0) * 100}
    except Exception as e:
        log.warning("ticker bybit non disponibile: %s", e)
        return {}


def fetch_headlines(user_id: int, symbol: str) -> list[str]:
    """Max 10 titoli."""
    row = q("SELECT cryptopanic_token_enc FROM user_settings WHERE user_id=?",
            (user_id,), one=True)
    if not row or not row["cryptopanic_token_enc"]:
        return []
    try:
        token = decrypt(row["cryptopanic_token_enc"])
        currency = symbol.replace("USDT", "").replace("USDC", "") or "BTC"
        qs = urllib.parse.urlencode({"auth_token": token, "currencies": currency,
                                     "kind": "news", "public": "true"})
        d = _http_json(f"https://cryptopanic.com/api/v1/posts/?{qs}")
        return [p["title"] for p in d.get("results", [])[:10]]
    except Exception as e:
        log.warning("cryptopanic non disponibile: %s", e)
        return []


def _rule_verdict(snapshot: dict) -> tuple[str, str]:
    """Regole contrarian sugli estremi. Veto solo su condizioni chiare."""
    fng = snapshot.get("fear_greed")
    fr = snapshot.get("funding_rate")
    if fng is not None and fr is not None:
        if fng >= FNG_EUPHORIA and fr >= FUNDING_HOT:
            return ("block_long", f"euforia (F&G {fng}) + funding {fr*100:.3f}%: "
                                  "long affollati, apertura long bloccata")
        if fng <= FNG_PANIC and fr <= -FUNDING_HOT:
            return ("block_short", f"panico (F&G {fng}) + funding {fr*100:.3f}%: "
                                   "short affollati, apertura short bloccata")
    return ("ok", "nessuna condizione estrema")


def get_sentiment(user_id: int, symbol: str, exchange: str = "bybit",
                  network: str = "", demo: bool = False) -> dict:
    """Snapshot + verdetto, cache 15 min."""
    key = (symbol, user_id, exchange, network, bool(demo))
    nowt = time.time()
    hit = _cache.get(key)
    if hit and nowt - hit[0] < TTL:
        return {"snapshot": hit[1], **hit[2]}
    from engine import health
    snapshot = {"fear_greed": fetch_fear_greed(),
                **fetch_funding_oi(symbol, exchange, network, demo)}
    _fng = snapshot.get("fear_greed") is not None
    _fnd = "funding_rate" in snapshot
    if _fng and _fnd:
        _msg = "fonti raggiungibili"
    elif _fnd:
        _msg = "funding ok, Fear & Greed giù"
    elif _fng:
        _msg = f"funding {exchange} non disponibile: nessun veto possibile"
    else:
        _msg = "tutte le fonti giù"
    health.record("sentiment", _fng and _fnd, _msg)
    # (fetch_headlines rimosso dal flusso: le headline servivano solo all'LLM, ora staccato)
    # NOTA: il sentiment usa SOLO le regole deterministiche. L'LLM è stato staccato dai bot
    # (resta solo sul Magister) per avere fonti coerenti e prevedibili: il filtro sentiment
    # applica soglie secche (Fear&Greed, funding, OI), niente lettura LLM delle headline.
    verdict = _rule_verdict(snapshot)
    engine = "rules"
    out = {"verdict": verdict[0], "reason": verdict[1], "engine": engine}
    if len(_cache) > 200:
        _cache.clear()
    _cache[key] = (nowt, snapshot, out)
    return {"snapshot": snapshot, **out}


def sentiment_veto(user_id: int, symbol: str, action: str, exchange: str = "bybit",
                   network: str = "", demo: bool = False) -> str | None:
    """Ritorna il motivo del veto, o None. action: open_long | open_short."""
    s = get_sentiment(user_id, symbol, exchange, network, demo)
    v = s["verdict"]
    tag = "SENTIMENT-LLM" if s.get("engine") == "llm" else "SENTIMENT-REGOLE"
    if v == "block_all":
        return f"{tag}: {s['reason']}"
    if v == "block_long" and action == "open_long":
        return f"{tag}: {s['reason']}"
    if v == "block_short" and action == "open_short":
        return f"{tag}: {s['reason']}"
    return None


def riga_registro(user_id: int, symbol: str, exchange: str = "bybit",
                  network: str = "", demo: bool = False) -> str:
    s = get_sentiment(user_id, symbol, exchange, network, demo)
    sn = s.get("snapshot") or {}
    fng, fr, oi = sn.get("fear_greed"), sn.get("funding_rate"), sn.get("open_interest")
    return (f"sentiment {symbol}: "
            f"F&G {fng if fng is not None else '--'} \u00b7 "
            f"funding {f'{fr * 100:+.4f}%' if fr is not None else '--'} \u00b7 "
            f"OI {f'{oi:,.0f}' if oi is not None else '--'} \u00b7 "
            f"{s.get('reason', '')}")
