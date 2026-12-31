"""FONTE: il calendario settimanale pubblico di ForexFactory (JSON, gratuito, senza chiave,
usato da molti strumenti di trading). Nessuna AI: sono dati gia' ordinati (ora, paese,
impatto) e la regola e' fissa, quindi il risultato e' sempre uguale e verificabile.
Si tengono solo gli eventi USA ad alto impatto (`PAESE`, `IMPATTO`): sono quelli che
muovono le cripto. Eventi alla stessa ora (CPI e CPI core) diventano uno solo.

REGOLA: da `PRIMA_MIN` minuti prima a `DOPO_MIN` minuti dopo un evento c'e' la FINESTRA.
  - veto acceso (Magister + interruttore): nessuna nuova apertura, per nessun bot. Le
    posizioni aperte restano gestite, stop compresi. Finita la finestra si riparte da soli;
  - veto spento: si apre come sempre, ma la causale del trade dice "evento USA vicino",
    cosi' tra un mese quei trade si misurano a parte (decide la misura, non l'intuito).

LETTURA: mai durante il tick. `leggi()` restituisce subito l'ultimo dato e, se e' vecchio,
avvia la rilettura in background (una alla volta). Ogni `TTL` secondi, `TTL_ERRORE` dopo
un errore: il sito chiede di non interrogarlo spesso. Senza dato non si blocca niente."""
import json
import threading
import time
import urllib.request
from datetime import datetime

URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
PAESE = "USD"
IMPATTO = "High"
PRIMA_MIN = 30
DOPO_MIN = 60
TTL = 3 * 3600
TTL_ERRORE = 900
TIMEOUT = 15

_stato = {"ts": 0.0, "eventi": [], "errore": None, "tentato": 0.0}
_lock = threading.Lock()
_in_corso = False


def analizza(dati) -> list:
    """Funzione pura: dal JSON del calendario agli eventi USA ad alto impatto, ordinati.
    [{ts, titolo, previsto, precedente}]; eventi alla stessa ora uniti in uno."""
    gruppi = {}
    for e in dati or []:
        try:
            if str(e.get("country", "")).upper() != PAESE or str(e.get("impact", "")) != IMPATTO:
                continue
            quando = int(datetime.fromisoformat(str(e["date"])).timestamp())
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        titolo = str(e.get("title") or "").strip() or "?"
        g = gruppi.setdefault(quando, {"ts": quando, "titoli": [], "previsto": [], "precedente": []})
        if titolo not in g["titoli"]:
            g["titoli"].append(titolo)
            g["previsto"].append(str(e.get("forecast") or "").strip())
            g["precedente"].append(str(e.get("previous") or "").strip())
    out = []
    for ts in sorted(gruppi):
        gr = gruppi[ts]
        out.append({"ts": ts, "titolo": ", ".join(gr["titoli"]),
                    "previsto": " / ".join(x for x in gr["previsto"] if x),
                    "precedente": " / ".join(x for x in gr["precedente"] if x)})
    return out


def finestra(eventi: list, adesso: float) -> dict | None:
    """L'evento la cui finestra contiene `adesso` (il piu' vicino se piu' d'uno), con
    inizio e fine; None se fuori da ogni finestra."""
    dentro = [e for e in eventi or [] if e["ts"] - PRIMA_MIN * 60 <= adesso <= e["ts"] + DOPO_MIN * 60]
    if not dentro:
        return None
    e = min(dentro, key=lambda x: abs(x["ts"] - adesso))
    fine = max(x["ts"] for x in dentro) + DOPO_MIN * 60
    return dict(e, inizio=e["ts"] - PRIMA_MIN * 60, fine=fine)


def prossimi(eventi: list, adesso: float, n: int = 5) -> list:
    """Gli eventi non ancora usciti dalla loro finestra, in ordine, al massimo `n`."""
    return [e for e in eventi or [] if e["ts"] + DOPO_MIN * 60 >= adesso][:n]


def ora_it(ts: float) -> str:
    """HH:MM in ora italiana, come il resto dell'app."""
    from engine.orario import completo
    return completo(ts)[12:17]


def _scarica():
    global _in_corso
    from engine import health
    from engine.safe_http import safe_urlopen
    try:
        req = urllib.request.Request(URL, headers={"User-Agent": "TradewBot/1.0", "Accept": "application/json"})
        with safe_urlopen(req, timeout=TIMEOUT) as r:
            eventi = analizza(json.loads(r.read().decode("utf-8", "replace")))
        with _lock:
            _stato.update(ts=time.time(), eventi=eventi, errore=None)
        health.record("eventi", True)
    except Exception as e:                                     # mai un errore verso il tick
        with _lock:
            _stato["errore"] = str(e)[:150]
        health.record("eventi", False, str(e)[:150])
    finally:
        with _lock:
            _in_corso = False


def leggi(attendi: bool = False) -> dict:
    """L'ultimo calendario letto, subito. Se e' scaduto avvia la rilettura in background
    (con `attendi` la aspetta: solo per i test e per il primo avvio a mano)."""
    global _in_corso
    adesso = time.time()
    with _lock:
        eta = TTL_ERRORE if _stato["errore"] else TTL
        parti = (not _in_corso) and adesso - max(_stato["ts"], _stato["tentato"]) >= eta
        if parti:
            _in_corso = True
            _stato["tentato"] = adesso
    if parti:
        t = threading.Thread(target=_scarica, name="eventi-macro", daemon=True)
        t.start()
        if attendi:
            t.join(TIMEOUT + 5)
    with _lock:
        return {"ts": _stato["ts"], "eventi": list(_stato["eventi"]), "errore": _stato["errore"],
                "in_corso": _in_corso, "tentato": _stato["tentato"]}


def minuti_aggiornamento(d: dict, adesso: float) -> int:
    """    0 = lettura in corso o dovuta adesso."""
    import math
    if d.get("in_corso"):
        return 0
    if d.get("errore"):
        prossimo = float(d.get("tentato") or 0) + TTL_ERRORE
    elif not d.get("ts"):
        return 0
    else:
        prossimo = float(d["ts"]) + TTL
    return max(0, math.ceil((prossimo - adesso) / 60))
