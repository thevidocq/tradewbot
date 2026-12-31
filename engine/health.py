"""Registro health dei servizi integrati. In-memory, thread-safe, zero overhead.
Ogni modulo registra l'esito delle proprie chiamate; il footer UI legge lo snapshot."""
import time
import threading

_lock = threading.Lock()
_state: dict = {}
_history: dict = {}   # service -> [(ts, 1|0), ...] ultimi N campioni
_HIST_MAX = 60


def record(service: str, ok: bool, detail: str = ""):
    with _lock:
        now = int(time.time())
        _state[service] = {"ok": bool(ok), "detail": str(detail)[:200], "ts": now}
        h = _history.setdefault(service, [])
        h.append((now, 1 if ok else 0))
        if len(h) > _HIST_MAX:
            del h[:len(h) - _HIST_MAX]


def snapshot() -> dict:
    with _lock:
        return {k: dict(v) for k, v in _state.items()}


def history() -> dict:
    with _lock:
        return {k: [v for _, v in pts] for k, pts in _history.items()}
