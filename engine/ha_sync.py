"""HA — sincronizzazione DB primario -> standby via SNAPSHOT PULL (active-passive).

Modello: l'istanza ATTIVA e' la fonte di verita'. La standby, a intervalli, SCARICA uno
snapshot consistente del DB dall'attiva e lo applica al proprio DB locale. Lo standby e' di
fatto in sola scrittura "usa e getta" (non trada): il suo DB viene sovrascritto a ogni sync,
quindi eventuali scritture locali non sono durature — per progetto.

Punti chiave di sicurezza:
- Snapshot CONSISTENTE: si usa `VACUUM INTO`, che produce una copia integra anche mentre il
  primario sta scrivendo. Niente copia "a caldo" del file con WAL a meta'.
- Applicazione ONLINE: si usa la backup API di sqlite3 (snap.backup(live)), che rimpiazza il
  contenuto del DB live senza fare swap del file sotto le connessioni aperte.
- Solo la standby scarica: se questa istanza e' ATTIVA, il pull e' un no-op (l'attiva non si
  allinea da nessuno). L'endpoint che serve lo snapshot a sua volta risponde solo se ATTIVA.
- RPO = intervallo di sync (default 60s). Il buco residuo e' coperto dalla riconciliazione
  contro Bybit che la nuova attiva esegue al promote (l'exchange e' la verita', non il DB).
"""
import os
import ssl
import time
import tempfile
import sqlite3
import logging
import threading
import urllib.request

from config import Config

log = logging.getLogger("ha_sync")

SNAPSHOT_PATH = "/api/admin/ha/db-snapshot"


def make_snapshot(dest_path: str) -> None:
    """Crea uno snapshot CONSISTENTE del DB live in `dest_path` (che non deve esistere).
    `VACUUM INTO` e' sicuro anche durante le scritture del primario."""
    con = sqlite3.connect(Config.DB_PATH)
    try:
        con.execute("VACUUM INTO ?", (dest_path,))
    finally:
        con.close()


def _valid_sqlite(path: str) -> bool:
    """Verifica che il file scaricato sia un DB SQLite integro prima di applicarlo."""
    try:
        c = sqlite3.connect(path)
        try:
            row = c.execute("PRAGMA quick_check").fetchone()
        finally:
            c.close()
        return bool(row) and row[0] == "ok"
    except Exception:
        return False


def _restore_into_live(snap_path: str) -> None:
    """Applica lo snapshot al DB live tramite backup API (online, niente swap di file).
    busy_timeout assorbe eventuali lock transitori di scritture locali sullo standby."""
    snap = sqlite3.connect(snap_path)
    dest = sqlite3.connect(Config.DB_PATH, timeout=30)
    try:
        dest.execute("PRAGMA busy_timeout=30000")
        snap.backup(dest)
    finally:
        dest.close()
        snap.close()


def pull_once() -> bool:
    """Scarica lo snapshot dal peer ATTIVO e lo applica. Ritorna True se applicato.
    No-op se questa istanza e' ATTIVA o se manca la configurazione del peer."""
    from engine.manager import trading_active
    if trading_active():
        return False                      # l'attiva non si sincronizza da nessuno
    if not (Config.HA_PEER_URL and Config.HA_API_KEY):
        return False

    url = Config.HA_PEER_URL.rstrip("/") + SNAPSHOT_PATH
    data_dir = os.path.dirname(Config.DB_PATH) or "."
    tmp = tempfile.mktemp(suffix=".db", dir=data_dir)   # stesso fs del DB -> backup veloce
    ctx = None
    if url.lower().startswith("https") and not Config.HA_VERIFY_TLS:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        req = urllib.request.Request(url, headers={"X-HA-Key": Config.HA_API_KEY})
        with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
            if getattr(resp, "status", 200) != 200:
                log.warning("HA sync: snapshot non disponibile dal peer (HTTP %s)", resp.status)
                return False
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
        if not _valid_sqlite(tmp):
            log.error("HA sync: snapshot scaricato non valido, scartato")
            return False
        _restore_into_live(tmp)
        log.info("HA sync: DB allineato dal primario (%d byte)", os.path.getsize(tmp))
        return True
    except Exception as e:
        log.warning("HA sync: pull fallito: %s", str(e)[:160])
        return False
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _loop() -> None:
    interval = max(15, int(Config.HA_SYNC_SECONDS or 60))
    log.info("HA sync avviato: pull ogni %ss da %s", interval, Config.HA_PEER_URL)
    while True:
        try:
            if Config.HA_ENABLED and Config.HA_PEER_URL:
                pull_once()
        except Exception as e:
            log.warning("HA sync loop: %s", str(e)[:160])
        time.sleep(interval)


def start():
    """Avvia il loop di sync in un daemon thread. No-op se HA o il peer non sono configurati."""
    if not (Config.HA_ENABLED and Config.HA_PEER_URL and Config.HA_API_KEY):
        return None
    t = threading.Thread(target=_loop, daemon=True, name="ha_sync")
    t.start()
    return t
