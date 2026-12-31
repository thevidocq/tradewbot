"""News feed macro/crypto per il Magister — SOLO provider Anthropic.

Usa il web search nativo dell'API Anthropic: Haiku cerca da solo news recenti su fonti
autorevoli di settore e produce un sommario sintetico CON CITAZIONI delle fonti. Il
sommario viene poi iniettato nel prompt di conferma del regime del Magister, così la
decisione tiene conto anche del contesto reale, non solo dei grafici."""
import json
import time
import urllib.request
from engine.safe_http import safe_urlopen

from config import Config
from engine.llm_advisor import _llm_config

import logging
log = logging.getLogger("news_feed")

# cache per-utente: {user_id: (timestamp, summary)}
_cache: dict[int, tuple[float, str]] = {}

_SYSTEM = (
    "Sei un analista macro per un sistema di trading crypto. Cerca sul web le notizie più "
    "recenti e rilevanti (ultime 24-48h) che possono influenzare il mercato crypto: politica "
    "monetaria (Fed, tassi, inflazione), regolamentazione, eventi macro, movimenti di grandi "
    "player, hack/exploit rilevanti, sentiment generale. "
    "Cerca e includi ANCHE: (a) il valore attuale del Crypto Fear & Greed Index (0-100) con "
    "la sua classificazione (es. 'Fear', 'Greed'); (b) un quadro tecnico sintetico di BTC ed "
    "ETH: prezzo attuale, variazione %, e se citati livelli chiave di supporto/resistenza o "
    "indicatori (RSI, medie mobili, trend). "
    "USA SOLO FONTI AUTOREVOLI DI SETTORE (testate finanziarie e crypto riconosciute, agenzie "
    "di stampa, fonti ufficiali, aggregatori dati affidabili come CoinGecko/CoinMarketCap per "
    "i prezzi e alternative.me per il Fear & Greed): evita blog anonimi, forum, account social "
    "non verificati e contenuti promozionali, per non diffondere fake news o pump pubblicitari. "
    "VINCOLO DI LUNGHEZZA: il sommario deve stare in MASSIMO 1500 caratteri totali (verrà "
    "inviato anche via messaggistica con limiti rigidi). Sii sintetico e fattuale, vai al "
    "sodo, niente preamboli. Organizzalo in brevi sezioni (Macro, Sentiment/Fear&Greed, "
    "Tecnico BTC/ETH). Scrivi in italiano, CITA SEMPRE le fonti tra parentesi (nome della "
    "testata). Se non trovi un dato, ometti quella parte. Non dare consigli di trading: solo "
    "il quadro informativo."
)

_PROMPT = (
    "Qual è il contesto di notizie macro e crypto più rilevante in questo momento per "
    "valutare il clima di mercato? Includi il Crypto Fear & Greed Index attuale e un quadro "
    "tecnico sintetico di Bitcoin ed Ethereum (prezzo, variazione, livelli/indicatori se "
    "disponibili). Riassumi i fatti principali con le fonti."
)


def _clean_summary(text: str) -> str:
    """Rimuove SOLO il preambolo che il modello a volte emette prima della ricerca
    (es. "Cercherò le notizie..."), lasciando intatta la struttura markdown (## sezioni,
    **grassetti**) che la UI usa per formattare il riquadro in modo leggibile."""
    if not text:
        return ""
    import re
    # il preambolo è una frase introduttiva incollata alla prima intestazione "## ...".
    # Se troviamo "...testo introduttivo.## TITOLO", tagliamo fino al primo "##".
    m = re.search(r"#{1,6}\s*\S", text)
    if m and m.start() > 0:
        head = text[:m.start()]
        head_low = head.lower()
        # taglio solo se è davvero un preambolo (frase introduttiva breve, non contenuto)
        if ("cerc" in head_low or "analizz" in head_low or "fornir" in head_low
                or len(head.strip()) < 200):
            text = text[m.start():]
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _trim_to_sentence(text: str) -> str:
    """Rete di sicurezza anti-troncamento: se la risposta è stata tagliata dal limite
    di token, la riporta all'ultima frase/punto-elenco COMPLETO, così il riquadro non
    finisce mai a metà parola (es. 'guadagno dell'1,'). Meglio un taglio netto che un
    moncone illeggibile."""
    if not text:
        return text
    import re
    s = text.rstrip()
    # ultima chiusura di frase: . ! ? eventualmente seguita da virgolette/parentesi
    matches = list(re.finditer(r"[.!?][\"'»)\]]*(?=\s|$)", s))
    if matches:
        end = matches[-1].end()
        trimmed = s[:end].rstrip()
        # taglio solo il moncone finale, non gran parte del testo
        if len(trimmed) >= len(s) * 0.6:
            return trimmed
    # nessuna frase chiusa utile: tolgo almeno l'ultima riga spezzata
    lines = s.split("\n")
    if len(lines) > 1:
        return "\n".join(lines[:-1]).rstrip()
    return s


def _contesto_tecnico(user_id: int) -> str:
    """"il dato CPI arriva
    con BTC a ridosso della resistenza a 118.000" invece di una notizia sospesa nel vuoto."""
    try:
        from engine import tecnico
        q = tecnico.quadro(user_id)
        if not q:
            return ""
        testo = tecnico.testo(q).replace("<b>", "").replace("</b>", "")
        return ("\n\nLIVELLI TECNICI CALCOLATI DAL BOT (candele 4h e pivot giornalieri, "
                "non da cercare ne' correggere): usali per collegare le notizie ai prezzi "
                "che contano, in una frase, senza fare previsioni.\n" + testo)
    except Exception:
        return ""


def _llm_search_anthropic(max_searches: int, user_id: int = None) -> str | None:
    """Chiamata Anthropic col tool web_search usando l'LLM CONFIGURATO DALL'UTENTE.
    Ritorna il sommario testuale con citazioni, o None su qualsiasi problema (fail-safe).
    Il news feed funziona solo con provider anthropic (web_search è una sua feature)."""
    cfg = _llm_config(user_id)
    if not cfg or cfg["provider"] != "anthropic":
        return None
    payload = {
        "model": cfg["model"],
        # respiro sufficiente a chiudere le 4 sezioni con citazioni entro i ~1500 char
        # richiesti; se nonostante questo il modello sfora, _trim_to_sentence taglia netto.
        "max_tokens": 1100,
        "temperature": 0,
        "system": _SYSTEM,
        "messages": [{"role": "user", "content": _PROMPT + _contesto_tecnico(user_id)}],
        "tools": [{
            "type": "web_search_20250305",
            "name": "web_search",
            "max_uses": max_searches,
        }],
    }
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"{cfg['base_url'].rstrip('/')}/v1/messages", data=body,
        headers={"Content-Type": "application/json",
                 "x-api-key": cfg["api_key"],
                 "anthropic-version": "2023-06-01"})
    from engine import health
    try:
        # timeout più ampio: il web search aggiunge latenza (ricerca + sintesi)
        timeout = max(cfg["timeout"], 60)
        with safe_urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
        health.record("news_feed", True)
        # Quando il modello usa web_search, emette un PRIMO blocco di testo prima della
        # ricerca (un preambolo tipo "Cercherò le notizie...") e POI, dopo i risultati,
        # il blocco con l'analisi vera. Concatenarli tutti incolla il preambolo all'analisi.
        # Prendiamo quindi SOLO i blocchi di testo che vengono DOPO l'ultimo uso di tool:
        # è lì che sta la sintesi finale.
        content = data.get("content", [])
        last_tool = -1
        for i, b in enumerate(content):
            if b.get("type") in ("server_tool_use", "web_search_tool_result", "tool_use"):
                last_tool = i
        tail = content[last_tool + 1:] if last_tool >= 0 else content
        text = "".join(b.get("text", "") for b in tail
                       if b.get("type") == "text").strip()
        # fallback: se per qualche motivo la coda è vuota, prendo l'ultimo blocco testo
        if not text:
            texts = [b.get("text", "") for b in content if b.get("type") == "text"]
            text = (texts[-1] if texts else "").strip()
        summary = _clean_summary(text)
        # se il modello è stato tagliato dal limite token, chiudo all'ultima frase intera
        if summary and data.get("stop_reason") == "max_tokens":
            summary = _trim_to_sentence(summary)
        return summary or None
    except Exception as e:
        health.record("news_feed", False, str(e)[:150])
        log.warning("news feed non disponibile: %s", e)
        return None


def cached_news(user_id: int) -> dict | None:
    """Ritorna la news in cache SENZA rinfrescare (per la UI). {summary, ts} o None.
    Non innesca ricerche web: legge solo quello che il Magister ha già recuperato."""
    hit = _cache.get(user_id)
    if not hit:
        return None
    return {"summary": hit[1], "ts": int(hit[0])}


def get_news_summary(user_id: int) -> str | None:
    """Ritorna il sommario news per l'utente, dalla cache se fresco, altrimenti lo rinfresca.
    None se: feature disattivata, provider non Anthropic, o ricerca fallita (fail-safe).

    Ritorna una tupla-flag implicita: il chiamante (Magister) usa il testo se non None.
    Quando rinfresca davvero (non da cache), è il momento giusto per notificare via Telegram:
    per distinguerlo, vedi refresh_if_due()."""
    summary, _is_fresh = refresh_if_due(user_id)
    return summary


def _news_settings(user_id: int) -> dict:
    """Impostazioni news per-utente dal DB (enabled, interval, max_searches)."""
    from db import q
    r = q("SELECT news_enabled, news_interval, news_max_searches "
          "FROM user_settings WHERE user_id=?", (user_id,), one=True)
    if not r:
        return {"enabled": False, "interval": 3600, "max_searches": 3}
    return {"enabled": bool(r["news_enabled"]),
            "interval": max(300, int(r["news_interval"] or 3600)),
            "max_searches": max(1, int(r["news_max_searches"] or 3))}


def refresh_if_due(user_id: int) -> tuple[str | None, bool]:
    """Come get_news_summary ma ritorna anche se è stato un refresh REALE (True) o una
    lettura da cache (False). Il Magister usa il flag per notificare via Telegram solo sui
    refresh veri, non a ogni ciclo. Impostazioni e LLM sono per-utente."""
    cfg = _news_settings(user_id)
    if not cfg["enabled"]:
        return None, False
    # il news feed richiede un LLM Anthropic configurato dall'utente (web search nativo)
    lcfg = _llm_config(user_id)
    if not lcfg or lcfg["provider"] != "anthropic":
        return None, False
    nowt = time.time()
    hit = _cache.get(user_id)
    if hit and (nowt - hit[0]) < cfg["interval"]:
        return hit[1], False   # ancora fresco: dalla cache, nessun refresh
    # refresh
    summary = _llm_search_anthropic(cfg["max_searches"], user_id=user_id)
    if summary:
        _cache[user_id] = (nowt, summary)
        return summary, True
    # ricerca fallita: se ho una cache vecchia la riuso comunque (meglio di niente), ma non
    # è un refresh nuovo; altrimenti None
    if hit:
        return hit[1], False
    return None, False
