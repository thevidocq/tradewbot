"""Nessun LLM: i conti li fa il bot sui suoi dati, il testo e' fisso. Funziona anche senza
crediti, e ogni numero e' ricostruibile dal database.

SETTIMANALE (lunedi' alle 08:00, sulla settimana appena chiusa):
  - per strategia: trade, netto, commissioni, lordo, vincenti, E-ratio, confronto con la
    settimana prima
  - miglior e peggior trade
  - come stanno lavorando i freni introdotti in questi giorni: protezione del profitto,
    fascia d'ingresso del trend, target di meanrev troppo vicini alle commissioni

Ogni riepilogo inviato si salva nella tabella `recaps`, cosi' resta la storia.
Invio: una volta sola per giorno o settimana, anche se il container si riavvia (l'ultimo
invio e' scritto nel DB, non in memoria)."""
import html
import time
import logging
from datetime import datetime, timedelta, timezone, tzinfo

from db import q

log = logging.getLogger("recap")


class _Roma(tzinfo):
    """Ora italiana calcolata a mano, per quando il sistema non ha i fusi orari."""

    @staticmethod
    def _ultima_domenica(anno: int, mese: int) -> datetime:
        d = datetime(anno, mese, 31 if mese in (3, 10) else 30, tzinfo=timezone.utc)
        return d - timedelta(days=(d.weekday() + 1) % 7)

    def _legale(self, utc: datetime) -> bool:
        ini = self._ultima_domenica(utc.year, 3).replace(hour=1)
        fin = self._ultima_domenica(utc.year, 10).replace(hour=1)
        return ini <= utc < fin

    def utcoffset(self, dt):
        if dt is None:
            return timedelta(hours=1)
        # dt e' un'ora locale: si stima l'UTC con +1 e si decide
        utc = (dt.replace(tzinfo=None) - timedelta(hours=1)).replace(tzinfo=timezone.utc)
        return timedelta(hours=2 if self._legale(utc) else 1)

    def dst(self, dt):
        return self.utcoffset(dt) - timedelta(hours=1)

    def tzname(self, dt):
        return "CEST" if self.dst(dt) else "CET"

    def fromutc(self, dt):
        utc = dt.replace(tzinfo=timezone.utc)
        return (dt + timedelta(hours=2 if self._legale(utc) else 1)).replace(tzinfo=self)


try:
    from zoneinfo import ZoneInfo
    FUSO = ZoneInfo("Europe/Rome")
except Exception:                                  # sistema senza fusi orari
    FUSO = _Roma()


def _h(x) -> str:
    """Testo di un utente (nome del bot, simbolo) reso sicuro per l'HTML di Telegram."""
    return html.escape(str(x if x is not None else ""), quote=False)
ORA_INVIO = 8                  # 08:00 ora italiana, tutti e due
GIORNO_SETTIMANALE = 0         # lunedi'


def _chiusi(user_id: int, da: int, a: int) -> list:
    """Trade chiusi nell'intervallo, con commissioni del giro completo e MFE/MAE."""
    return q("""
      SELECT b.name AS bot, b.strategy, cl.symbol, cl.realized_pnl AS pnl, cl.ts,
             COALESCE((SELECT SUM(t.fee) FROM trades t
                       WHERE t.trade_group_id = cl.trade_group_id
                         AND cl.trade_group_id IS NOT NULL), cl.fee) AS fee,
             cl.mfe_pct AS mfe, cl.mae_pct AS mae
      FROM trades cl JOIN bots b ON b.id = cl.bot_id
      WHERE b.user_id = ? AND cl.realized_pnl IS NOT NULL AND cl.paper = 0
        AND cl.ts >= ? AND cl.ts < ?
      ORDER BY cl.ts""", (user_id, da, a)) or []


def _conta(user_id: int, da: int, a: int, cond: str) -> int:
    r = q("SELECT COUNT(*) AS n FROM decisions d JOIN bots b ON b.id = d.bot_id "
          "WHERE b.user_id = ? AND d.ts >= ? AND d.ts < ? AND " + cond,
          (user_id, da, a), one=True)
    return int(r["n"]) if r else 0


def _somma(rows: list) -> dict:
    net = sum(float(r["pnl"] or 0) for r in rows)
    fee = sum(abs(float(r["fee"] or 0)) for r in rows)
    vinc = sum(1 for r in rows if float(r["pnl"] or 0) > 0)
    mfe = sum(max(0.0, float(r["mfe"] or 0)) for r in rows if r["mfe"] is not None)
    mae = sum(abs(min(0.0, float(r["mae"] or 0))) for r in rows if r["mae"] is not None)
    return {"n": len(rows), "netto": net, "fee": fee, "lordo": net + fee, "vinc": vinc,
            "eratio": (mfe / mae) if mae else None}


def _gruppi(rows: list, chiave: str) -> dict:
    """{valore della chiave: righe}, nell'ordine in cui arrivano."""
    out = {}
    for x in rows:
        out.setdefault(x[chiave], []).append(x)
    return out


def _eur(x: float) -> str:
    return f"{x:+.2f}"


def _aperte(user_id: int) -> list:
    return q("""SELECT b.name AS bot, p.symbol, p.side, p.entry_price, p.qty
                FROM positions p JOIN bots b ON b.id = p.bot_id
                WHERE b.user_id = ? AND p.qty != 0""", (user_id,)) or []


def giornaliero(user_id: int, adesso: int = None) -> str:
    a = int(adesso or time.time())
    da = a - 86400
    rows = _chiusi(user_id, da, a)
    from engine.orario import completo as _ts
    righe = [f"<b>📊 Riepilogo giornaliero</b> · {_ts(a)}"]
    tot = _somma(rows)
    if rows:
        righe.append(f"Chiusi {tot['n']} trade: netto <b>{_eur(tot['netto'])}</b> USDT, "
                     f"commissioni {tot['fee']:.2f}, vincenti {tot['vinc']}/{tot['n']}")
        for bot, g in sorted(_gruppi(rows, "bot").items()):
            s = _somma(g)
            righe.append(f"  {_h(bot)}: {s['n']} trade, {_eur(s['netto'])} (fee {s['fee']:.2f})")
    else:
        righe.append("Nessun trade chiuso nelle ultime 24 ore.")

    aperte = _aperte(user_id)
    simboli = sorted({p["symbol"] for p in aperte if p["symbol"]})
    try:
        from engine import tecnico
        quadro = tecnico.quadro(user_id, simboli)
    except Exception as e:
        log.warning("riepilogo: quadro tecnico non letto (%s)", e)
        quadro = {}
    if aperte:
        righe.append("\n<b>Posizioni aperte</b>")
        for p in aperte:
            px = (quadro.get(p["symbol"]) or {}).get("prezzo")
            ent = float(p["entry_price"] or 0)
            if px and ent:
                v = (px / ent - 1) * 100 * (1 if p["side"] == "long" else -1)
                righe.append(f"  {_h(p['symbol'])} {p['side']} dal {ent:.6g}: {v:+.2f}% ({_h(p['bot'])})")
            else:
                righe.append(f"  {_h(p['symbol'])} {p['side']} dal {ent:.6g} ({_h(p['bot'])})")

    lock = _conta(user_id, da, a, "d.decision = 'lock'")
    saldo = _conta(user_id, da, a, "d.reason LIKE '%SALDO: saldo exchange insufficiente%'")
    mag = q("SELECT COUNT(*) AS n FROM magister_log WHERE user_id = ? AND ts >= ? AND ts < ? "
            "AND action IN ('pause', 'resume')", (user_id, da, a), one=True)
    try:
        from engine.magister import stato_applicato, REGIME_LABELS
        reg = (stato_applicato(user_id) or {}).get("applied_regime")
        reg = REGIME_LABELS.get(reg, reg) if reg else None
    except Exception:
        reg = None
    fatti = []
    if lock:
        fatti.append(f"protezione del profitto scattata {lock} volte")
    if saldo:
        fatti.append(f"{saldo} aperture rinviate per saldo insufficiente")
    if mag and mag["n"]:
        fatti.append(f"Magister: {mag['n']} pause o riprese di bot")
    if reg:
        fatti.append(f"regime attuale: {_h(reg)}")
    try:
        from engine import ampiezza_alt
        from engine.magister import _riferimento_macro
        _ex, _net = _riferimento_macro(user_id)[:2]
        _d_alt = ampiezza_alt.valore(user_id, _ex, _net, attendi=True)
        fatti.append("alt: " + _h(ampiezza_alt.testo_breve(_d_alt)))
        _cb = q("SELECT magister_enabled, magister_bussola, magister_bussola_adx FROM "
                "user_settings WHERE user_id=?", (user_id,), one=True)
        _sb = float((_cb["magister_bussola_adx"] if _cb else 25) or 25)
        _on = bool(_cb and _cb["magister_enabled"] and _cb["magister_bussola"])
        fatti.append("Indice Altcoin: " + _h(ampiezza_alt.testo_bussola(
            _d_alt, _sb, ampiezza_alt.soglia_surriscaldate(user_id)))
                     + ("" if _on else " (filtro non attivo sui bot)"))
    except Exception as e:
        log.warning("riepilogo: indice delle alt non letto (%s)", e)
    if fatti:
        righe.append("\n<b>Fatti del giorno</b>\n  " + "\n  ".join(fatti))
    return "\n".join(righe)


def settimanale(user_id: int, adesso: int = None) -> str:
    a = int(adesso or time.time())
    da, prima = a - 7 * 86400, a - 14 * 86400
    rows = _chiusi(user_id, da, a)
    prec = _chiusi(user_id, prima, da)
    righe = [f"<b>📅 Riepilogo settimanale</b> · "
             f"{datetime.fromtimestamp(da, FUSO):%d/%m} → {datetime.fromtimestamp(a, FUSO):%d/%m}"]
    tot, totp = _somma(rows), _somma(prec)
    righe.append(f"Netto <b>{_eur(tot['netto'])}</b> USDT su {tot['n']} trade "
                 f"(settimana prima {_eur(totp['netto'])} su {totp['n']}).")
    righe.append(f"Commissioni {tot['fee']:.2f}: prima delle commissioni {_eur(tot['lordo'])}.")
    per, perp = _gruppi(rows, "strategy"), _gruppi(prec, "strategy")
    if per:
        righe.append("\n<b>Per strategia</b>")
        for st, g in sorted(per.items()):
            s, sp = _somma(g), _somma(perp.get(st, []))
            er = f", E-ratio {s['eratio']:.2f}" if s["eratio"] else ""
            righe.append(f"  {st}: {s['n']} trade, netto {_eur(s['netto'])}, lordo "
                         f"{_eur(s['lordo'])}, vincenti {s['vinc']}/{s['n']}{er} "
                         f"(prima {_eur(sp['netto'])})")
        best = max(rows, key=lambda x: float(x["pnl"] or 0))
        worst = min(rows, key=lambda x: float(x["pnl"] or 0))
        righe.append(f"\nMiglior trade: {_h(best['symbol'])} {_eur(float(best['pnl']))} ({_h(best['bot'])})")
        righe.append(f"Peggior trade: {_h(worst['symbol'])} {_eur(float(worst['pnl']))} ({_h(worst['bot'])})")
    freni = [
        ("protezione del profitto scattata", "d.decision = 'lock'"),
        ("trend: breakout scartati fuori fascia",
         "(d.reason LIKE '%troppo vicino al livello%' OR d.reason LIKE '%troppo lontano dal livello%')"),
        ("meanrev: target troppo vicini alle commissioni", "d.reason LIKE '%target troppo vicino per le fee%'"),
        ("aperture rinviate per saldo insufficiente", "d.reason LIKE '%SALDO: saldo exchange insufficiente%'"),
    ]
    fr = [(t, _conta(user_id, da, a, c)) for t, c in freni]
    fr = [(t, n) for t, n in fr if n]
    if fr:
        righe.append("\n<b>I freni al lavoro</b>")
        righe += [f"  {t}: {n}" for t, n in fr]
    return "\n".join(righe)


def _salva(user_id: int, kind: str, text: str):
    q("INSERT INTO recaps (user_id, ts, kind, text) VALUES (?,?,?,?)",
      (user_id, int(time.time()), kind, text), commit=True)


def invia(user_id: int, kind: str) -> str:
    """Costruisce, salva e manda il riepilogo. Ritorna il testo."""
    from engine.notify import notify_async
    testo = giornaliero(user_id) if kind == "daily" else settimanale(user_id)
    _salva(user_id, kind, testo)
    notify_async(user_id, testo, "recap")
    return testo


def _scadenza(kind: str, adesso: datetime) -> datetime:
    """L'ultimo istante di invio previsto non successivo ad `adesso`."""
    oggi = adesso.replace(hour=ORA_INVIO, minute=0, second=0, microsecond=0)
    if kind == "daily":
        return oggi if adesso >= oggi else oggi - timedelta(days=1)
    giorni = (adesso.weekday() - GIORNO_SETTIMANALE) % 7
    t = oggi - timedelta(days=giorni)
    return t if adesso >= t else t - timedelta(days=7)


def tick(adesso: float = None):
    """Chiamato dal daemon del Magister a ogni giro. Manda cio' che e' in scadenza."""
    ora = datetime.fromtimestamp(adesso or time.time(), FUSO)
    utenti = q("SELECT user_id, recap_daily, recap_weekly, recap_daily_last, "
               "recap_weekly_last FROM user_settings "
               "WHERE recap_daily = 1 OR recap_weekly = 1") or []
    for u in utenti:
        for kind, on, last in (("daily", u["recap_daily"], u["recap_daily_last"]),
                               ("weekly", u["recap_weekly"], u["recap_weekly_last"])):
            if not on:
                continue
            dovuto = int(_scadenza(kind, ora).timestamp())
            if int(last or 0) >= dovuto:
                continue
            # prima si segna, poi si manda: un errore nell'invio non deve far ripartire
            # lo stesso riepilogo a ogni giro del daemon
            q(f"UPDATE user_settings SET recap_{kind}_last = ? WHERE user_id = ?",
              (int(ora.timestamp()), u["user_id"]), commit=True)
            try:
                invia(u["user_id"], kind)
            except Exception as e:
                log.warning("riepilogo %s utente %s: %s", kind, u["user_id"], e)
