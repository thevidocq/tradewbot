"""Client HTTP con protezione anti-SSRF, condiviso da tutte le chiamate server-side
verso URL che l'UTENTE può controllare (base_url dell'LLM per-utente in primis).

Minaccia: un tester imposta il base_url dell'LLM a http://169.254.169.254/ (metadata
cloud), http://127.0.0.1:5000/api/... o un IP interno, e usa il server come proxy verso
la rete privata / verso se stesso. Difese:

  1. Solo schema http/https (niente file://, gopher://, ftp://...).
  2. Risoluzione DNS ANTICIPATA di tutti gli IP dell'host: se uno qualsiasi è privato/
     loopback/link-local/riservato -> blocco. Così un DNS che punta a 127.0.0.1 non passa.
  3. VALVOLA DI SCARICO: SSRF_ALLOW_HOSTS (da .env, lista separata da virgole) elenca gli
     host interni legittimi (es. un LLM self-hosted tipo 'ollama.lan' o '10.0.0.5'). Un
     host in allowlist salta il controllo IP privato — e solo quello.
  4. Validazione a OGNI redirect (stesso opener): un 302 verso un IP interno viene ribloccato.

NB: la finestra di DNS-rebinding tra la nostra risoluzione e quella di urllib resta
teoricamente aperta (non pinniamo il socket all'IP validato: urllib non lo consente
pulitamente). Per il nostro modello di minaccia — tester semi-fidati, non attaccante
di rete attivo — schema+DNS-check+allowlist+redirect-guard è una difesa proporzionata.
"""
import ipaddress
import os
import socket
import urllib.request
import urllib.error
from urllib.parse import urlparse

from logging_setup import log_security


def _allow_hosts() -> set:
    raw = os.environ.get("SSRF_ALLOW_HOSTS", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def _ip_is_forbidden(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True   # non parsabile = non fidato
    # blocca tutto ciò che non è pubblico instradabile
    return (addr.is_private or addr.is_loopback or addr.is_link_local
            or addr.is_multicast or addr.is_reserved or addr.is_unspecified)


def validate_url(url: str) -> str:
    """Ritorna l'host validato o solleva ValueError. Usata sia prima della richiesta
    sia a ogni redirect."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"schema non consentito: {parsed.scheme or '(vuoto)'}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("host mancante nell'URL")
    if host in _allow_hosts():
        return host   # host interno esplicitamente autorizzato: salta il check IP
    # risolvi TUTTI gli indirizzi (IPv4+IPv6) e verificali uno per uno
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise ValueError(f"host non risolvibile: {e}")
    ips = {info[4][0] for info in infos}
    if not ips:
        raise ValueError("nessun IP risolto per l'host")
    for ip in ips:
        if _ip_is_forbidden(ip):
            raise ValueError(f"IP non consentito per {host}: {ip} "
                             "(rete privata/loopback/riservata)")
    return host


class _NoRedirectValidatedHandler(urllib.request.HTTPRedirectHandler):
    """Rivalida la destinazione a ogni redirect: un 302 verso un IP interno viene bloccato."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            validate_url(newurl)
        except ValueError as e:
            raise urllib.error.HTTPError(newurl, code,
                                         f"redirect SSRF bloccato: {e}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_NoRedirectValidatedHandler())


def safe_urlopen(req_or_url, timeout: float = 30):
    """Drop-in per urllib.request.urlopen, ma con validazione anti-SSRF dell'URL
    (e di ogni redirect). Accetta un Request o una stringa URL. Solleva ValueError
    se l'URL non è consentito (il chiamante logga e degrada come già fa sugli errori)."""
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else req_or_url
    try:
        validate_url(url)
    except ValueError as e:
        log_security("ssrf_blocked", f"url={(urlparse(url).hostname or '?')} motivo={e}")
        raise
    try:
        return _opener.open(req_or_url, timeout=timeout)
    except urllib.error.HTTPError as e:
        try:
            _corpo = e.read(2000).decode("utf-8", "replace").strip()
        except Exception:
            _corpo = ""
        if _corpo:
            _corpo = " ".join(_corpo.split())[:400]
            e.msg = f"{e.msg} — risposta del server: {_corpo}"
        raise
