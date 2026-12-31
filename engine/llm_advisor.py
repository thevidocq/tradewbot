"""Client LLM condiviso (_llm_config, _llm_call) e filtro news per bot.

Chi lo usa oggi: il Magister (conferma del cambio di regime), il feed notizie del
Magister, e il pulsante di prova nelle impostazioni."""
import json
import logging
import urllib.request
from engine.safe_http import safe_urlopen

log = logging.getLogger("llm")

def _llm_config(user_id: int) -> dict | None:
    """Config LLM dell'utente dal DB (opzione 1: per-utente puro, nessun fallback all'env).
    Ritorna None se l'utente non ha configurato base_url+model: in tal caso l'LLM è
    trasparente (nessuna chiamata, nessun veto), esattamente come prima quando era assente."""
    if not user_id:
        return None
    from db import q
    from security import decrypt
    r = q("SELECT llm_provider, llm_base_url, llm_api_key_enc, llm_model, "
          "llm_timeout, llm_temperature FROM user_settings WHERE user_id=?",
          (user_id,), one=True)
    if not r or not r["llm_base_url"] or not r["llm_model"]:
        return None
    try:
        api_key = decrypt(r["llm_api_key_enc"]) if r["llm_api_key_enc"] else ""
    except Exception:
        api_key = ""
    prov = (r["llm_provider"] or "").lower()
    if prov not in ("openai", "anthropic"):
        prov = "anthropic" if "anthropic" in (r["llm_base_url"] or "") else "openai"
    return {"provider": prov, "base_url": r["llm_base_url"], "api_key": api_key,
            "model": r["llm_model"], "timeout": int(r["llm_timeout"] or 60),
            "temperature": float(r["llm_temperature"] or 0)}


def _llm_call(prompt: str, max_tokens=200, system: str = None,
              temperature: float = None, user_id: int = None) -> str | None:
    """Chiama l'LLM CONFIGURATO DALL'UTENTE (user_id)."""
    cfg = _llm_config(user_id)
    if not cfg:
        return None
    temp = cfg["temperature"] if temperature is None else temperature
    if cfg["provider"] == "anthropic":
        payload = {
            "model": cfg["model"],
            "max_tokens": max_tokens,
            "temperature": temp,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            payload["system"] = system
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{cfg['base_url'].rstrip('/')}/v1/messages", data=body,
            headers={"Content-Type": "application/json",
                     "x-api-key": cfg["api_key"],
                     "anthropic-version": "2023-06-01"})
    else:
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        body = json.dumps({
            "model": cfg["model"],
            "messages": msgs,
            "max_tokens": max_tokens,
            "temperature": temp,
        }).encode()
        req = urllib.request.Request(
            f"{cfg['base_url'].rstrip('/')}/chat/completions", data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {cfg['api_key']}"})
    from engine import health
    try:
        with safe_urlopen(req, timeout=cfg["timeout"]) as r:
            data = json.loads(r.read().decode())
        health.record("llm", True)
        if cfg["provider"] == "anthropic":
            return "".join(b.get("text", "") for b in data.get("content", [])
                           if b.get("type") == "text").strip()
        return data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        health.record("llm", False, str(e)[:150])
        log.warning("LLM non raggiungibile: %s", e)
        return None
