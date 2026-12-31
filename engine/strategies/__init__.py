"""Implementazione dei 5 profili bot."""
import math as _math
import time
from .base import (Strategy, Signal, ema, rsi, bollinger, donchian, atr,
                    vol_ratio, adx, vwap, volume_delta, confirmation_veto, fmt_px,
                    macd, rsi_divergence, signal_score, squeezed_recently)


class Scalper(Strategy):
    name = "scalper"
    interval = "1"
    default_cooldown_hours = 1.0   # 1m timeframe, molti trade: cooldown breve
    default_params = {"alt_breadth_max": 0,
                      "lock_trigger_pct": 0, "lock_stop_pct": 0.5,
                      "reentry_new_bar": 1,
                      "ema_fast": 5, "ema_slow": 13,
                      "atr_tp": 3.0, "atr_sl": 2.0,
                      "timeframe": 5,
                      "rsi_min": 35, "rsi_max": 65, "min_vol_ratio": 1.1, "htf_filter": 1,
                      "adx_min": 20, "use_vwap_filter": 0, "min_vol_delta": 0,
                      "trend_ema": 0, "rsi_block_extreme": 1, "use_macd": 1, "use_divergence": 0,
                      "min_tp_fee_mult": 1.5, "ob_imbalance_block": 0,
                      "exit_min_hold_bars": 3, "confirm_on_close": 1,
                      "min_liquidity_musdt": 20,
                      "min_pos_limit_musdt": 0,
                      "conviction_sizing": 1, "conviction_mult": 1.5}

    def evaluate(self, klines, position):
        closes = [k[4] for k in klines]
        px = closes[-1]
        ef = ema(closes, self.p["ema_fast"])
        es = ema(closes, self.p["ema_slow"])
        r = rsi(closes)
        a = atr(klines)
        sig = {"price": px, "ema_fast": round(ef[-1], 4), "ema_slow": round(es[-1], 4),
               "rsi": round(r, 1), "atr": round(a, 4)}

        if position:
            sl, tp = position.get("stop_loss"), position.get("take_profit")
            # SELF-HEAL dello stop: una posizione senza SL (importata dalla
            # riconciliazione dopo un riavvio) non deve MAI restare nuda a leva.
            # Ricalcolo lo stop dall'ATR corrente e lo ritorno nei Signal di hold,
            # così il manager lo persiste al primo tick.
            if not sl and a > 0:
                sl = px - a * self.p["atr_sl"] if position["side"] == "long" \
                    else px + a * self.p["atr_sl"]
                sig["sl_healed"] = round(sl, 6)
            # Hold minimo: per le prime N candele dopo l'entrata NON esco sull'incrocio
            # opposto (era il 68% di trade chiusi in pochi secondi per micro-perdita+fee).
            # Do respiro al trade per arrivare al TP. SL e TP restano SEMPRE attivi: la
            # rete di sicurezza non si tocca, freno solo l'uscita discrezionale da incrocio.
            min_hold = int(self.p.get("exit_min_hold_bars", 0) or 0)
            bar_s = int(self.interval) * 60 if str(self.interval).isdigit() else 60
            opened = position.get("opened_at") or 0
            _adesso = (float(klines[-1][0]) / 1000.0 + bar_s
                       if self.p.get("_closed_candles") else time.time())
            young = min_hold > 0 and opened and (_adesso - opened) < min_hold * bar_s
            if position["side"] == "long":
                if sl and px <= sl: return Signal("close", f"SL {fmt_px(sl)} colpito (prezzo {fmt_px(px)})", signals=sig)
                if tp and px >= tp: return Signal("close", f"TP {fmt_px(tp)} colpito (prezzo {fmt_px(px)})", signals=sig)
                if ef[-1] < es[-1]:
                    if young: return Signal("hold", f"incrocio opposto ignorato: hold minimo {min_hold} candele", stop_loss=sl, signals=sig)
                    return Signal("close", "EMA cross contrario", signals=sig)
            else:
                if sl and px >= sl: return Signal("close", f"SL {fmt_px(sl)} colpito (prezzo {fmt_px(px)})", signals=sig)
                if tp and px <= tp: return Signal("close", f"TP {fmt_px(tp)} colpito (prezzo {fmt_px(px)})", signals=sig)
                if ef[-1] > es[-1]:
                    if young: return Signal("hold", f"incrocio opposto ignorato: hold minimo {min_hold} candele", stop_loss=sl, signals=sig)
                    return Signal("close", "EMA cross contrario", signals=sig)
            return Signal("hold", "posizione aperta, nessun trigger", stop_loss=sl, signals=sig)

        # --- SEGNALI D'INGRESSO su candela CHIUSA (confirm_on_close): niente cross
        # che appaiono e spariscono intrabar, parità col backtest. La gestione della
        # posizione (sopra) resta sul prezzo live. px resta live: si apre a mercato ORA.
        ks = self.signal_klines(klines)
        if ks is not klines:
            closes = [k[4] for k in ks]
            ef = ema(closes, self.p["ema_fast"]); es = ema(closes, self.p["ema_slow"])
            r = rsi(closes); a = atr(ks)
            sig.update({"ema_fast": round(ef[-1], 4), "ema_slow": round(es[-1], 4),
                        "rsi": round(r, 1), "atr": round(a, 4), "signal_candle": "closed"})

        cross_up = ef[-2] <= es[-2] and ef[-1] > es[-1]
        cross_dn = ef[-2] >= es[-2] and ef[-1] < es[-1]
        if a <= 0:
            return Signal("hold", "ATR nullo", signals=sig)
        _apm = float(self.p.get("atr_pct_min", 0) or 0)
        if _apm > 0 and px > 0:
            _atr_pct = a / px * 100.0
            sig["atr_pct"] = round(_atr_pct, 3)
            if _atr_pct < _apm:
                return Signal("hold", f"volatilita' troppo bassa per uno stop sano "
                                      f"(ATR {_atr_pct:.2f}% < {_apm:.2f}%): salto",
                              signals=sig)
        if (cross_up or cross_dn) and self.p.get("min_vol_ratio", 0) > 0:
            vr = self.signal_vol_ratio(klines, ks)
            sig["vol_ratio"] = round(vr, 2)
            if vr < self.p["min_vol_ratio"]:
                return Signal("hold", f"cross senza conferma volume (ratio {vr:.2f} "
                                      f"< {self.p['min_vol_ratio']})", signals=sig)
        if cross_up and r < self.p["rsi_max"]:
            veto = confirmation_veto(ks, "long", self.p, sig)
            if veto:
                return Signal("hold", f"long bloccato: {veto}", signals=sig)
            ok, tp_dist, why = self.tp_ok(px, a * self.p["atr_tp"])
            if not ok:
                return Signal("veto", why, signals=sig)
            sc, _sd = signal_score(ks, "long", sig); sig.update(_sd)
            return Signal("open_long", f"EMA cross up, RSI {r:.0f}",
                          stop_loss=px - a * self.p["atr_sl"],
                          take_profit=px + tp_dist, signals=sig,
                          strength=abs(ef[-1] - es[-1]) / a, score=sc)
        if cross_dn and r > self.p["rsi_min"]:
            veto = confirmation_veto(ks, "short", self.p, sig)
            if veto:
                return Signal("hold", f"short bloccato: {veto}", signals=sig)
            ok, tp_dist, why = self.tp_ok(px, a * self.p["atr_tp"])
            if not ok:
                return Signal("veto", why, signals=sig)
            sc, _sd = signal_score(ks, "short", sig); sig.update(_sd)
            return Signal("open_short", f"EMA cross down, RSI {r:.0f}",
                          stop_loss=px + a * self.p["atr_sl"],
                          take_profit=px - tp_dist, signals=sig,
                          strength=abs(ef[-1] - es[-1]) / a, score=sc)
        return Signal("hold", "nessun cross", signals=sig)

    def proximity(self, klines):
        closes = [k[4] for k in klines]
        if len(closes) < self.p["ema_slow"] + 2:
            return 0.0
        ef = ema(closes, self.p["ema_fast"]); es = ema(closes, self.p["ema_slow"])
        a = atr(klines)
        if a <= 0:
            return 0.0
        # gap fra le EMA in unità di ATR: piccolo = stanno per incrociare = segnale vicino
        gap = abs(ef[-1] - es[-1]) / a
        # avvicinamento: gap che si stringe rispetto alla candela prima
        closing = (abs(ef[-2] - es[-2]) / a) > gap if len(ef) > 1 else False
        base = max(0.0, 1.0 - min(gap / 1.5, 1.0))   # gap 0 -> 1.0, gap>=1.5 ATR -> 0
        return min(1.0, base * (1.15 if closing else 0.85))


class TrendFollowing(Strategy):
    """Breakout Donchian 20 su 15m con filtro EMA 50, trailing stop ATR."""
    name = "trend"
    interval = "15"
    default_cooldown_hours = 8.0   # 15m, segue trend: se stoppa il trend è rotto, sta fuori
    default_params = {"alt_breadth_max": 0,
                      "lock_trigger_pct": 0, "lock_stop_pct": 0.5,
                      "reentry_new_bar": 1,
                      "donchian": 20, "ema_filter": 50, "atr_trail": 2.5,
                      "trail_activate_atr": 1.0,
                      "trail_tighten_atr": 4.0, "atr_trail_tight": 1.2,
                      "min_vol_ratio": 1.2, "htf_filter": 1, "adx_min": 25,
                      "use_vwap_filter": 0, "min_vol_delta": 0,
                      "use_macd": 1, "use_divergence": 0,
                      "require_squeeze": 0, "squeeze_lookback": 6,
                      "confirm_on_close": 1,
                      "min_breakout_atr": 0.5, "max_breakout_atr": 1.5,
                      # Tenuta lunga, spenta di fabbrica: stop fisso in % al posto del
                      # trailing in ATR, durata massima e solo acquisti.
                      "sl_pct": 0, "max_hold_hours": 0, "long_only": 0,
                      "trend_ema": 0, "rsi_block_extreme": 0, "ob_imbalance_block": 0,
                      "min_liquidity_musdt": 20,
                      "min_pos_limit_musdt": 0,
                      "conviction_sizing": 1, "conviction_mult": 1.5}

    def _tenuta_lunga(self, klines, position, px: float, sig: dict):
        """Gestione con stop fisso in percentuale: niente trailing.

        Il trailing in ATR segue da vicino il prezzo e chiude i trend sul primo
        ritracciamento. Qui lo stop resta dov'e' e la posizione si chiude per stop o per
        durata massima. La protezione del profitto, se accesa, la applica il motore."""
        lato, entry = position["side"], position.get("entry_price") or px
        verso = 1 if lato == "long" else -1
        sl = position.get("stop_loss") or entry * (1 - verso * float(self.p["sl_pct"]) / 100)
        if (px - sl) * verso <= 0:
            return Signal("close", f"SL {fmt_px(sl)} colpito (prezzo {fmt_px(px)})", signals=sig)
        ore, aperta = self._ore_max(), position.get("opened_at") or 0
        if ore > 0 and aperta:
            durata = (self._adesso(klines) - aperta) / 3600.0
            sig["ore_aperta"] = round(durata, 1)
            if durata >= ore:
                return Signal("close", f"durata massima raggiunta ({ore:g} ore)", signals=sig)
        return Signal("hold", "trend attivo, stop fisso", stop_loss=sl, signals=sig)

    def _ore_max(self) -> float:
        return float(self.p.get("max_hold_hours", 0) or 0)

    def _adesso(self, klines) -> float:
        """Adesso in secondi; nel backtest e' la chiusura dell'ultima candela."""
        if not self.p.get("_closed_candles"):
            return time.time()
        minuti = int(self.interval) if str(self.interval).isdigit() else 15
        return float(klines[-1][0]) / 1000.0 + minuti * 60

    def _stop_iniziale(self, px: float, a: float, lato: str) -> float:
        pct = float(self.p.get("sl_pct", 0) or 0)
        distanza = px * pct / 100 if pct > 0 else a * self.p["atr_trail"]
        return px - distanza if lato == "long" else px + distanza

    def _fuori_fascia(self, px: float, livello: float, a: float, lato: str,
                      sig: dict) -> str | None:
        """        Troppo vicino = rottura che non ha forza, rientra e prende lo stop. Troppo
        lontano = si compra la cima della candela di breakout. Ritorna il motivo del
        rifiuto, o None se l'ingresso sta nella fascia."""
        if not a or a <= 0:
            return None
        dist = ((px - livello) if lato == "long" else (livello - px)) / a
        sig["breakout_atr"] = round(dist, 2)
        mn = float(self.p.get("min_breakout_atr", 0) or 0)
        mx = float(self.p.get("max_breakout_atr", 0) or 0)
        nome = "breakout" if lato == "long" else "breakdown"
        if mn > 0 and dist < mn:
            return (f"{nome} troppo vicino al livello: {dist:.2f} ATR < {mn:g} "
                    f"(rottura senza forza, di solito rientra)")
        if mx > 0 and dist > mx:
            return (f"{nome} troppo lontano dal livello: {dist:.2f} ATR > {mx:g} "
                    f"(si comprerebbe la cima della candela)")
        return None

    def evaluate(self, klines, position):
        closes = [k[4] for k in klines]
        highs = [k[2] for k in klines]
        lows = [k[3] for k in klines]
        px = closes[-1]
        hi, lo = donchian(highs[:-1], lows[:-1], self.p["donchian"])
        ef = ema(closes, self.p["ema_filter"])[-1]
        a = atr(klines)
        sig = {"price": px, "donchian_hi": round(hi, 4), "donchian_lo": round(lo, 4),
               "ema50": round(ef, 4), "atr": round(a, 4)}

        if position and float(self.p.get("sl_pct", 0) or 0) > 0:
            return self._tenuta_lunga(klines, position, px, sig)
        if position and self._ore_max() > 0 and position.get("opened_at") and \
                self._adesso(klines) - position["opened_at"] >= self._ore_max() * 3600:
            return Signal("close", f"durata massima raggiunta ({self._ore_max():g} ore)", signals=sig)
        if position:
            # trailing stop con SOGLIA DI ATTIVAZIONE: il trailing si stringe solo DOPO
            # che il trade è in profitto di `trail_activate_atr` ATR. Fino ad allora resta
            # lo stop iniziale largo, così un normale pullback post-breakout non taglia il
            # trade sul nascere e il trend ha spazio per svilupparsi.
            # TRAILING A DUE STADI: quando il profitto supera `trail_tighten_atr` ATR (uno
            # spike/movimento grosso), il trailing passa da `atr_trail` (largo) a
            # `atr_trail_tight` (stretto) per BLINDARE il guadagno: su un pump che poi
            # ritraccia non si ridà indietro quasi tutto. trail_tighten_atr=0 = disattivato
            # (trailing a stadio singolo, comportamento classico).
            trail = a * self.p["atr_trail"]
            entry = position.get("entry_price") or px
            activate = a * self.p.get("trail_activate_atr", 1.0)
            tighten = self.p.get("trail_tighten_atr", 0) or 0
            if position["side"] == "long":
                profit = px - entry
                in_profit = profit >= activate
                # secondo stadio: molto in profitto -> trailing stretto (il più stretto dei due)
                eff_trail = min(trail, a * self.p.get("atr_trail_tight", 1.2)) \
                    if (tighten > 0 and profit >= a * tighten) else trail
                is_tight = bool(tighten > 0 and in_profit and profit >= a * tighten) \
                    or bool(position.get("trail_tight"))
                sig["trail"] = "tight" if is_tight else "wide"   # stadio per il log del manager
                if is_tight:
                    sig["trail_th_atr"] = round(tighten, 2); sig["trail_tight_atr"] = self.p.get("atr_trail_tight", 1.2)
                if in_profit:
                    new_sl = px - eff_trail
                    sl = max(position.get("stop_loss") or 0, new_sl)
                else:
                    sl = position.get("stop_loss") or (px - trail)   # resta lo stop iniziale
                if px <= sl:
                    return Signal("close", f"trailing stop @{fmt_px(px)}", signals=sig)
                return Signal("hold", "trend attivo" if in_profit else "trend in sviluppo",
                              stop_loss=sl, signals=sig)
            else:
                profit = entry - px
                in_profit = profit >= activate
                eff_trail = min(trail, a * self.p.get("atr_trail_tight", 1.2)) \
                    if (tighten > 0 and profit >= a * tighten) else trail
                is_tight = bool(tighten > 0 and in_profit and profit >= a * tighten) \
                    or bool(position.get("trail_tight"))
                sig["trail"] = "tight" if is_tight else "wide"   # stadio per il log del manager
                if is_tight:
                    sig["trail_th_atr"] = round(tighten, 2); sig["trail_tight_atr"] = self.p.get("atr_trail_tight", 1.2)
                if in_profit:
                    new_sl = px + eff_trail
                    sl = min(position.get("stop_loss") or 1e18, new_sl)
                else:
                    sl = position.get("stop_loss") or (px + trail)
                if px >= sl:
                    return Signal("close", f"trailing stop @{fmt_px(px)}", signals=sig)
                return Signal("hold", "trend attivo" if in_profit else "trend in sviluppo",
                              stop_loss=sl, signals=sig)

        ks = self.signal_klines(klines)
        px_sig = px
        if ks is not klines:
            closes = [k[4] for k in ks]
            highs = [k[2] for k in ks]; lows = [k[3] for k in ks]
            hi, lo = donchian(highs[:-1], lows[:-1], self.p["donchian"])
            ef = ema(closes, self.p["ema_filter"])[-1]
            a = atr(ks)
            px_sig = closes[-1]
            sig.update({"donchian_hi": round(hi, 4), "donchian_lo": round(lo, 4),
                        "ema50": round(ef, 4), "atr": round(a, 4),
                        "signal_candle": "closed"})
        if a <= 0:
            return Signal("hold", "ATR nullo", signals=sig)
        if (px_sig > hi or px_sig < lo) and self.p.get("min_vol_ratio", 0) > 0:
            vr = self.signal_vol_ratio(klines, ks)
            sig["vol_ratio"] = round(vr, 2)
            if vr < self.p["min_vol_ratio"]:
                return Signal("hold", f"breakout senza volume (ratio {vr:.2f} "
                                      f"< {self.p['min_vol_ratio']}): probabile falso",
                              signals=sig)
        # SQUEEZE BREAKOUT (opzionale): se richiesto, il breakout vale solo se nasce da
        # una compressione di volatilità recente (Bollinger dentro Keltner). Filtra le
        # rotture "pigre" nel rumore e tiene solo le molle cariche che esplodono.
        if (px_sig > hi or px_sig < lo) and self.p.get("require_squeeze", 0):
            sqz = squeezed_recently(ks, int(self.p.get("squeeze_lookback", 6) or 6))
            sig["squeeze_recent"] = 1 if sqz else 0
            if not sqz:
                return Signal("hold", "breakout senza compressione precedente "
                                      "(require_squeeze: nessuno squeeze recente)",
                              signals=sig)
        if px_sig > hi and px_sig > ef:
            _fuori = self._fuori_fascia(px, hi, a, "long", sig)
            if _fuori:
                return Signal("hold", _fuori, signals=sig)
            veto = confirmation_veto(ks, "long", self.p, sig)
            if veto:
                return Signal("hold", f"breakout long bloccato: {veto}", signals=sig)
            sc, _sd = signal_score(ks, "long", sig); sig.update(_sd)
            return Signal("open_long", f"breakout Donchian high {fmt_px(hi)}",
                          stop_loss=self._stop_iniziale(px, a, "long"), signals=sig,
                          strength=(px_sig - hi) / a, score=sc)
        if px_sig < lo and px_sig < ef and int(self.p.get("long_only", 0) or 0):
            return Signal("hold", "rottura al ribasso ignorata: solo acquisti", signals=sig)
        if px_sig < lo and px_sig < ef:
            _fuori = self._fuori_fascia(px, lo, a, "short", sig)
            if _fuori:
                return Signal("hold", _fuori, signals=sig)
            veto = confirmation_veto(ks, "short", self.p, sig)
            if veto:
                return Signal("hold", f"breakdown short bloccato: {veto}", signals=sig)
            sc, _sd = signal_score(ks, "short", sig); sig.update(_sd)
            return Signal("open_short", f"breakdown Donchian low {fmt_px(lo)}",
                          stop_loss=self._stop_iniziale(px, a, "short"), signals=sig,
                          strength=(lo - px_sig) / a, score=sc)
        return Signal("hold", "nessun breakout", signals=sig)

    def proximity(self, klines):
        if len(klines) < self.p["donchian"] + 2:
            return 0.0
        highs = [k[2] for k in klines]; lows = [k[3] for k in klines]
        px = klines[-1][4]
        hi, lo = donchian(highs[:-1], lows[:-1], self.p["donchian"])
        rng = hi - lo
        if rng <= 0:
            return 0.0
        # vicinanza al bordo più prossimo del canale: sul bordo = breakout imminente
        d = min(abs(hi - px), abs(px - lo)) / rng
        return max(0.0, 1.0 - min(d / 0.15, 1.0))   # entro il 15% del range dal bordo


class MeanReversion(Strategy):
    """RSI estremo + banda di Bollinger su 5m, target la media."""
    name = "meanrev"
    interval = "5"
    default_cooldown_hours = 3.0   # 5m, se l'estremo è andato oltre lo stop, aspetta
    default_params = {"alt_breadth_max": 0,
                      "lock_trigger_pct": 0, "lock_stop_pct": 0.5,
                      "reentry_new_bar": 1,
                      "rsi_low": 28, "rsi_high": 72, "bb_period": 20, "atr_sl": 1.5,
                      "confirm_on_close": 1,
                      "htf_filter": 0, "htf_bias": 0, "adx_max": 25, "min_vol_delta": 0,
                      "use_divergence": 1, "min_tp_fee_mult": 1.5,
                      "spike_pct": 0, "spike_lookback": 3,
                      "min_liquidity_musdt": 20,
                      "min_pos_limit_musdt": 0,
                      "conviction_sizing": 1, "conviction_mult": 1.5}

    def evaluate(self, klines, position):
        closes = [k[4] for k in klines]
        px = closes[-1]
        lo, mid, hi = bollinger(closes, self.p["bb_period"])
        r = rsi(closes)
        a = atr(klines)
        sig = {"price": px, "bb_low": round(lo, 4), "bb_mid": round(mid, 4),
               "bb_high": round(hi, 4), "rsi": round(r, 1)}

        if position:
            sl = position.get("stop_loss")
            # SELF-HEAL dello stop: posizione senza SL (importata dalla riconciliazione)
            # -> ricalcolato dall'ATR corrente e persistito dal manager al primo tick.
            if not sl and a > 0:
                sl = px - a * self.p["atr_sl"] if position["side"] == "long" \
                    else px + a * self.p["atr_sl"]
                sig["sl_healed"] = round(sl, 6)
            if position["side"] == "long":
                if sl and px <= sl: return Signal("close", f"SL {fmt_px(sl)} colpito (prezzo {fmt_px(px)})", signals=sig)
                if px >= mid: return Signal("close", f"rientro alla media {fmt_px(mid)}", signals=sig)
            else:
                if sl and px >= sl: return Signal("close", f"SL {fmt_px(sl)} colpito (prezzo {fmt_px(px)})", signals=sig)
                if px <= mid: return Signal("close", f"rientro alla media {fmt_px(mid)}", signals=sig)
            return Signal("hold", "in attesa del rientro", stop_loss=sl, signals=sig)

        # --- SEGNALI D'INGRESSO su candela CHIUSA (confirm_on_close): l'estremo deve
        # essersi CONSOLIDATO al close, non essere un picco intrabar che rientra.
        # px_sig decide, px live resta l'ancora di SL/target (si apre a mercato ORA).
        ks = self.signal_klines(klines)
        px_sig = px
        if ks is not klines:
            closes = [k[4] for k in ks]
            lo, mid, hi = bollinger(closes, self.p["bb_period"])
            r = rsi(closes); a = atr(ks)
            px_sig = closes[-1]
            sig.update({"bb_low": round(lo, 4), "bb_mid": round(mid, 4),
                        "bb_high": round(hi, 4), "rsi": round(r, 1),
                        "signal_candle": "closed"})

        if px_sig < lo and r < self.p["rsi_low"]:
            sv = self._spike_veto(ks, "long", sig)
            if sv: return Signal("hold", sv, signals=sig)
            v = self._mr_veto(ks, "long", sig)
            if v: return Signal("hold", f"long bloccato: {v}", signals=sig)
            # pavimento TP anti-fee: il target è la media di Bollinger, FISSA (non
            # spostabile). Se la distanza px->mid non copre il roundtrip delle commissioni,
            # il rientro alla media è troppo piccolo per ripagare le fee. Non si apre.
            ok, why = self.tp_covers_fee(px, mid - px)
            if not ok:
                return Signal("veto", why, signals=sig)
            # mean reversion scommette CONTRO il movimento: lo score multi-fattore (che
            # premia il trend) non si applica. Uso l'estremo dell'RSI come qualità del
            # setup: più l'RSI è basso (ipervenduto), più il rientro è probabile.
            sc = max(0.0, min(1.0, (self.p["rsi_low"] - r) / 20 + 0.4)); sig["score"] = round(sc, 3)
            sig["score_basis"] = "meanrev"; sig["rsi_val"] = round(r, 1)
            return Signal("open_long", f"sotto BB low, RSI {r:.0f}",
                          stop_loss=px - a * self.p["atr_sl"], take_profit=mid, signals=sig,
                          strength=(self.p["rsi_low"] - r) / 10 + 1, score=sc)
        if px_sig > hi and r > self.p["rsi_high"]:
            sv = self._spike_veto(ks, "short", sig)
            if sv: return Signal("hold", sv, signals=sig)
            v = self._mr_veto(ks, "short", sig)
            if v: return Signal("hold", f"short bloccato: {v}", signals=sig)
            ok, why = self.tp_covers_fee(px, px - mid)
            if not ok:
                return Signal("veto", why, signals=sig)
            sc = max(0.0, min(1.0, (r - self.p["rsi_high"]) / 20 + 0.4)); sig["score"] = round(sc, 3)
            sig["score_basis"] = "meanrev"; sig["rsi_val"] = round(r, 1)
            return Signal("open_short", f"sopra BB high, RSI {r:.0f}",
                          stop_loss=px + a * self.p["atr_sl"], take_profit=mid, signals=sig,
                          strength=(r - self.p["rsi_high"]) / 10 + 1, score=sc)
        return Signal("hold", "dentro le bande", signals=sig)

    def _spike_veto(self, klines, direction, sig):
        """Filtro 'dump/pump violento': se spike_pct > 0, entra SOLO se negli ultimi
        spike_lookback candele il prezzo si è mosso CONTRO di almeno spike_pct% (un crollo
        per il long sul rimbalzo, una salita verticale per lo short). Sotto questa soglia
        l'eccesso è troppo blando: niente trade. Default off (spike_pct=0): comportamento
        invariato. Serve a trasformare la mean reversion in cacciatrice di soli eccessi
        estremi: pochi trade, ma sugli sfoghi veri."""
        thr = float(self.p.get("spike_pct", 0) or 0)
        if thr <= 0:
            return None
        lb = max(1, int(self.p.get("spike_lookback", 3) or 3))
        if len(klines) < lb + 1:
            return None
        px = klines[-1][4]
        ref = klines[-1 - lb][4]   # close di lb candele fa
        if ref <= 0:
            return None
        move = (px - ref) / ref * 100.0   # variazione % nella finestra
        sig["spike_move"] = round(move, 2)
        if direction == "long":
            # voglio un CROLLO: move molto negativo
            if move > -thr:
                return f"spike insufficiente: {move:+.1f}% in {lb} candele (serve <= -{thr:.1f}%)"
        else:
            # voglio una SALITA verticale: move molto positivo
            if move < thr:
                return f"spike insufficiente: {move:+.1f}% in {lb} candele (serve >= +{thr:.1f}%)"
        return None

    def _mr_veto(self, klines, direction, sig):
        # adx_max: mean reversion e' controtrend, un trend forte e' pericoloso
        if self.p.get("adx_max", 0) > 0:
            ax = adx(klines); sig["adx"] = round(ax, 1)
            if ax > self.p["adx_max"]:
                return f"ADX {ax:.0f} > {self.p['adx_max']}: trend troppo forte per il controtrend"
        # volume delta coerente col rimbalzo atteso
        if self.p.get("min_vol_delta", 0) > 0:
            vd = volume_delta(klines); sig["vol_delta"] = round(vd, 2)
            thr = self.p["min_vol_delta"]
            if direction == "long" and vd < thr:
                return f"volume delta {vd:+.2f} < +{thr}: nessun segno di rimbalzo"
            if direction == "short" and vd > -thr:
                return f"volume delta {vd:+.2f} > -{thr}: nessun segno di inversione"
        # divergenza: per il mean reversion e' la conferma migliore (slancio esausto).
        # Per un long su ipervenduto VOGLIO una divergenza rialzista; se manca o e'
        # contraria, niente trade.
        if self.p.get("use_divergence", 0):
            dv = rsi_divergence(klines)
            if dv: sig["divergence"] = dv
            if direction == "long" and dv == "bearish":
                return "divergenza ribassista: il rimbalzo non e' supportato"
            if direction == "short" and dv == "bullish":
                return "divergenza rialzista: l'inversione non e' supportata"
        return None

    def proximity(self, klines):
        closes = [k[4] for k in klines]
        if len(closes) < self.p["bb_period"] + 1:
            return 0.0
        r = rsi(closes)
        # quanto l'RSI è vicino a una delle soglie di ingresso (oversold/overbought)
        if r <= 50:
            d = (r - self.p["rsi_low"]) / max(50 - self.p["rsi_low"], 1)
        else:
            d = (self.p["rsi_high"] - r) / max(self.p["rsi_high"] - 50, 1)
        return max(0.0, 1.0 - min(max(d, 0.0), 1.0))


class Grid(Strategy):
    """Griglia semplificata long-only spot: compra sui livelli bassi, vende sui alti.
    v1: una posizione per volta, livello più vicino. range definito dai params."""
    name = "grid"
    interval = "5"
    default_cooldown_hours = 0.0   # accumulo a griglia: il cooldown romperebbe la logica
    default_params = {"lock_trigger_pct": 0, "lock_stop_pct": 0.5,
                      "reentry_new_bar": 0,
                      "range_low": 0, "range_high": 0, "levels": 10}

    def evaluate(self, klines, position):
        px = klines[-1][4]
        lo, hi, n = self.p["range_low"], self.p["range_high"], max(self.p["levels"], 2)
        sig = {"price": px, "range_low": lo, "range_high": hi}
        if not lo or not hi or hi <= lo:
            return Signal("hold", "range griglia non configurato (range_low/range_high)", signals=sig)
        step = (hi - lo) / n
        if position:
            target = position["entry_price"] + step
            if px >= target:
                return Signal("close", f"livello griglia superiore {fmt_px(target)}", signals=sig)
            if px < lo - step:
                return Signal("close", f"uscito sotto il range, stop @{fmt_px(px)}", signals=sig)
            return Signal("hold", "in attesa del livello superiore", signals=sig)
        if lo <= px <= hi:
            k = int((px - lo) / step)
            level = lo + k * step
            in_zone = (px - level) < step * 0.25
            # acquisto SOLO sul tocco del livello IN DISCESA (candela precedente sopra
            # la zona del livello). Prima si comprava anche ATTRAVERSANDO il livello in
            # salita, e dopo un TP si ricomprava subito lo stesso livello appena venduto
            # (churn ai bordi, cooldown 0): la griglia compra i ribassi, vende i rialzi.
            prev = klines[-2][4] if len(klines) > 1 else px
            from_above = prev > level + step * 0.25
            sig["grid_level"] = round(level, 6)
            if in_zone and from_above and k < n:
                return Signal("open_long",
                              f"tocco in discesa del livello {fmt_px(level)} (L{k})",
                              stop_loss=lo - step, signals=sig)
        return Signal("hold", "nessun livello toccato in discesa", signals=sig)


class DCA(Strategy):
    """Accumulo long-only spot: entry su drop %, max safety orders, TP %.
    Niente martingala infinita: safety orders limitati e size fissa."""
    name = "dca"
    interval = "15"
    default_cooldown_hours = 24.0  # lo stop DCA è catastrofico (sl_pct largo): se scatta, stai fuori a lungo
    default_params = {"lock_trigger_pct": 0, "lock_stop_pct": 0.5,
                      "reentry_new_bar": 1,
                      "drop_pct": 2.0, "tp_pct": 5.0, "sl_pct": 10.0,
                      "confirm_on_close": 1, "min_liquidity_musdt": 20}

    def evaluate(self, klines, position):
        closes = [k[4] for k in klines]
        px = closes[-1]
        ref = max(closes[-20:])
        if not px or px <= 0 or not ref or ref <= 0:
            return Signal("hold", "prezzi non validi (zero o negativi): nessuna "
                                  "decisione su dati non affidabili",
                          signals={"price": px, "ref_high": ref})
        drop = (ref - px) / ref * 100
        sig = {"price": px, "ref_high": round(ref, 4), "drop_pct": round(drop, 2)}

        if position:
            entry = position.get("entry_price")
            if not entry or entry <= 0:
                return Signal("hold", "entry price mancante: gain non calcolabile, "
                              "gestione affidata allo stop", signals=sig)
            gain = (px - entry) / entry * 100
            if gain >= self.p["tp_pct"]:
                return Signal("close", f"TP {self.p['tp_pct']}% raggiunto", signals=sig)
            if gain <= -self.p["sl_pct"]:
                return Signal("close", f"SL di emergenza {self.p['sl_pct']}%", signals=sig)
            # nota: i safety order additivi arrivano in v2 (richiede qty variabile)
            return Signal("hold", f"PnL {gain:.2f}%", signals=sig)

        ks = self.signal_klines(klines)
        drop_sig = drop
        if ks is not klines:
            closes_s = [k[4] for k in ks]
            ref_s = max(closes_s[-20:])
            drop_sig = (ref_s - closes_s[-1]) / ref_s * 100 if ref_s > 0 else 0.0
            sig.update({"ref_high": round(ref_s, 4), "drop_pct": round(drop_sig, 2),
                        "signal_candle": "closed"})

        if drop_sig >= self.p["drop_pct"]:
            return Signal("open_long", f"drop {drop_sig:.1f}% dal massimo locale",
                          stop_loss=px * (1 - self.p["sl_pct"] / 100), signals=sig,
                          strength=drop_sig / max(self.p["drop_pct"], 0.1))
        return Signal("hold", "drop insufficiente", signals=sig)


class MomentumRotation(Strategy):
    """compra la FORZA e la tiene finché dura."""
    name = "rotation"
    interval = "60"
    default_cooldown_hours = 4.0
    default_params = {"alt_breadth_max": 60,
                      "lock_trigger_pct": 1.5, "lock_stop_pct": 0.5,
                      "lookback_days": 7, "entry_mom_pct": 10.0,
                      "sl_pct": 10.0, "confirm_on_close": 1,
                      "trail_pct": 12.0, "trail_start_pct": 14.0,
                      "exit_mom_pct": 0.0,
                      "min_liquidity_musdt": 20,
                      "min_pos_limit_musdt": 0,
                      "conviction_sizing": 1, "conviction_mult": 1.5,
                      "reentry_new_bar": 1,
                      "fresh_hours": 24, "fresh_min_pct": 0.0,
                      "max_spike_share_pct": 60.0,
                      "max_drawdown_pct": 25.0,
                      "htf_adx_filter": 1, "htf_adx_min": 25,
                      "htf_adx_dir": 1,
                      "entry_max_pctb": 0.5,
                      "entry_at_close": 1}
    signed_params = ("fresh_min_pct",)

    def _momentum_pct(self, closes: list) -> float | None:
        """Rendimento % sulle ultime lookback_days*24 chiusure orarie.
        None se lo storico non basta (filtro trasparente: nessun segnale)."""
        bars = int(self.p["lookback_days"]) * 24
        if bars < 1 or len(closes) < bars + 1:
            return None
        base = closes[-bars - 1]
        return (closes[-1] - base) / base * 100 if base > 0 else None

    def proximity(self, klines):
        """        Prima rotation non l'aveva e riceveva lo 0,5 fisso della classe base: la linea era
        sempre piatta su "nessun setup", qualunque cosa facesse il mercato. Qui si usa lo
        stesso slancio con cui la strategia decide (`_momentum_pct`) rapportato alla soglia
        d'ingresso: a soglia raggiunta la linea tocca 0,83, cioe' oltre la riga del
        "segnale vicino" (0,82); a meta' strada vale circa 0,4. Slancio negativo o storico
        insufficiente: 0. I filtri sulla qualita' della corsa non entrano: la barra dice
        quanto si e' vicini alla soglia, non se il trade passera' tutti i controlli."""
        try:
            mom = self._momentum_pct([k[4] for k in klines])
            soglia = float(self.p.get("entry_mom_pct") or 0)
        except (TypeError, ValueError, KeyError):
            return 0.0
        if mom is None or soglia <= 0 or mom <= 0:
            return 0.0
        return min(mom / soglia, 1.2) / 1.2

    def _qualita_corsa(self, ks: list, mom: float):
        """        `_momentum_pct` confronta due close a distanza di N giorni: fra i due c'e' il
        vuoto. Una salita graduale e uno spike di un'ora gia' rientrato producono lo
        stesso numero, e la strategia apriva su entrambi. Peggio: quando piu' simboli
        superano la soglia il manager ordina per `strength` (= momentum/soglia) e apre
        sul PIU' ALTO, cioe' seleziona apposta il movimento piu' esteso.

        Ritorna (ok, motivo, qualita' 0..1). `qualita'` modula lo score usato per la
        graduatoria: a parita' di soglia superata, chi e' salito in modo ordinato e
        ancora vivo passa davanti a chi ha fatto una candela e si e' fermato.

        Ogni controllo si spegne col suo parametro a 0, e chi non ha abbastanza storia
        per essere giudicato NON viene bocciato: si dichiara e si passa oltre."""
        closes = [k[4] for k in ks]
        _bars = int(self.p["lookback_days"]) * 24
        _win = ks[-_bars:] if _bars > 0 and len(ks) > _bars else ks
        highs = [k[2] for k in _win]
        q = 1.0

        _fh = int(self.p.get("fresh_hours") or 0)
        _fh_chiesto = _fh
        if _fh > 0 and _bars > 0:
            _fh = min(_fh, _bars)
        _nota_fh = (f" (finestra limitata a {_fh}h: {_fh_chiesto}h superava il lookback "
                    f"di {int(self.p['lookback_days'])}g)" if _fh_chiesto > _fh else "")
        if _fh > 0 and len(closes) > _fh:
            _base = closes[-_fh - 1]
            if _base > 0:
                _fresh = (closes[-1] - _base) / _base * 100
                _soglia = float(self.p.get("fresh_min_pct") or 0.0)
                if _fresh < _soglia:
                    return (False,
                            f"corsa arenata: {_fresh:+.1f}% nelle ultime {_fh}h "
                            f"(minimo {_soglia:g}%) — il momentum a "
                            f"{int(self.p['lookback_days'])}g e' gia' storia"
                            + _nota_fh, 0.0)
                q *= 0.8 + 0.2 * min(1.0, max(0.0, _fresh - _soglia) / 5.0)

        # 2) CONCENTRAZIONE — trend o pump di una candela?
        # Quota del guadagno totale arrivata nelle ultime `fresh_hours`. Se quasi tutto
        # e' successo in poche ore non e' un trend che prosegue, e' uno sfogo.
        _ms = float(self.p.get("max_spike_share_pct") or 0.0)
        if _ms > 0 and _fh > 0 and len(closes) > _fh and mom and mom > 0:
            _base = closes[-_fh - 1]
            if _base > 0:
                _rec = (closes[-1] - _base) / _base * 100
                _lt = _math.log1p(mom / 100.0)
                _share = (max(0.0, _math.log1p(_rec / 100.0)) / _lt * 100) if _lt > 0 else 0.0
                if _share > _ms:
                    return (False,
                            f"spike, non trend: il {_share:.0f}% del +{mom:.0f}% e' "
                            f"arrivato nelle ultime {_fh}h (tetto {_ms:g}%)"
                            + _nota_fh, 0.0)
                q *= min(1.0, 1.0 - _share / 200.0)

        # 3) RIENTRO DAL MASSIMO — il ritorno e' gia' cominciato?
        # Da solo spingerebbe a comprare esattamente sul picco, che e' l'errore opposto:
        # per questo il default e' largo e va usato INSIEME al controllo 2, non al posto.
        _md = float(self.p.get("max_drawdown_pct") or 0.0)
        if _md > 0 and highs:
            _hi = max(highs)
            if _hi > 0:
                _dd = (_hi - closes[-1]) / _hi * 100
                if _dd > _md:
                    return (False,
                            f"rientro gia' in corso: {_dd:.1f}% sotto il massimo "
                            f"{_hi:.8g} del periodo (tetto {_md:g}%)", 0.0)
                q *= min(1.0, 1.0 - _dd / (2.0 * _md))

        return True, "", max(0.0, min(1.0, q))

    def evaluate(self, klines, position):
        closes = [k[4] for k in klines]
        px = closes[-1]
        mom_live = self._momentum_pct(closes)
        sig = {"price": px, "lookback_days": int(self.p["lookback_days"]),
               "mom_pct": round(mom_live, 2) if mom_live is not None else None,
               "entry_thr": self.p["entry_mom_pct"], "exit_thr": self.p["exit_mom_pct"],
               "score_basis": "momentum"}

        # ---- GESTIONE POSIZIONE (sempre sul prezzo live, regola di casa) ----
        if position:
            entry = position.get("entry_price")
            if not entry or entry <= 0:
                return Signal("hold", "entry price mancante: gain non calcolabile, "
                              "gestione affidata allo stop", signals=sig)
            gain = (px - entry) / entry * 100
            sig["gain_pct"] = round(gain, 2)
            # SL di emergenza software (lo stop nativo su Bybit resta la rete vera)
            if self.p["sl_pct"] > 0 and gain <= -self.p["sl_pct"]:
                return Signal("close", f"SL di emergenza {self.p['sl_pct']:g}%", signals=sig)
            # self-heal: posizione riconciliata senza stop -> lo ricalcolo e persisto
            if self.p["sl_pct"] > 0 and not position.get("stop_loss"):
                return Signal("hold", "SL mancante: ripristinato",
                              stop_loss=px * (1 - self.p["sl_pct"] / 100), signals=sig)
            _tp = float(self.p.get("trail_pct") or 0)
            _tstart = float(self.p.get("trail_start_pct") or 0)
            if _tp > 0:
                # il massimo raggiunto DA QUANDO la posizione e' aperta: si ricava dalle
                # candele, non da uno stato in memoria che un riavvio azzererebbe.
                # Il massimo va preso DALL'APERTURA in poi, non su una finestra fissa:
                # un massimo precedente all'ingresso non e' un guadagno da proteggere.
                # `opened_at` e' in secondi, le candele hanno il timestamp in ms.
                _op = (position.get("opened_at") or 0) * 1000
                _barre = [k for k in klines if not _op or (k[0] or 0) >= _op] or klines[-2:]
                _hi = max([k[2] for k in _barre] + [px, entry])
                sig["max_raggiunto"] = round(_hi, 8)
                if gain >= _tstart:
                    _new_sl = _hi * (1 - _tp / 100)
                    _cur = position.get("stop_loss") or 0
                    _liv = max(_new_sl, _cur)
                    if _liv > 0 and px <= _liv:
                        return Signal("close",
                                      f"SL trailing {_liv:.8g} colpito "
                                      f"(massimo {_hi:.8g}, {_tp:g}% sotto: "
                                      f"prezzo {px:.8g})", signals=sig)
                    # RATCHET: lo stop sale e non scende MAI. Se il prezzo ritraccia il
                    # livello resta dov'era — e' tutto il senso del trailing.
                    if _new_sl > _cur:
                        _da = f"{_cur:.8g}" if _cur else "nessuno"
                        return Signal("hold",
                                      f"trailing: massimo {_hi:.8g}, stop {_da} -> "
                                      f"{_new_sl:.8g} ({_tp:g}% sotto il massimo)",
                                      stop_loss=_new_sl, signals=sig)
            if mom_live is None:
                return Signal("hold", "storico insufficiente per il momentum", signals=sig)
            if self.p["exit_mom_pct"] > 0 and mom_live < self.p["exit_mom_pct"]:
                return Signal("close",
                              f"momentum esaurito ({mom_live:+.1f}% in "
                              f"{int(self.p['lookback_days'])}g, soglia di uscita "
                              f"{self.p['exit_mom_pct']:g}%): slot liberato",
                              signals=sig)
            return Signal("hold", f"momentum vivo ({mom_live:+.1f}%)",
                          stop_loss=position.get("stop_loss"), signals=sig)

        # ---- INGRESSO su candela CHIUSA (confirm_on_close, regola di casa) ----
        ks = self.signal_klines(klines)
        mom_sig = mom_live
        if ks is not klines:
            mom_sig = self._momentum_pct([k[4] for k in ks])
            sig["mom_pct"] = round(mom_sig, 2) if mom_sig is not None else None
            sig["signal_candle"] = "closed"
        if mom_sig is None:
            return Signal("hold", "storico insufficiente per il momentum", signals=sig)
        if mom_sig >= self.p["entry_mom_pct"]:
            entry_thr = max(self.p["entry_mom_pct"], 0.1)
            _ok, _perche, _qual = self._qualita_corsa(ks, mom_sig)
            sig["qualita_corsa"] = round(_qual, 3)
            if not _ok:
                sig["veto_qualita"] = _perche
                return Signal("hold",
                              f"momentum {mom_sig:+.1f}% sopra soglia ma {_perche}",
                              signals=sig)
            _pb, _pb_txt = None, ""
            _blo, _bmid, _bhi = bollinger(closes, 20, 2)
            if _blo is not None and _bhi is not None and _bhi > _blo:
                _pb = (px - _blo) / (_bhi - _blo)
                sig["pctb"] = round(_pb, 3)
            _pb_max = float(self.p.get("entry_max_pctb") or 0)
            if _pb_max > 0:
                sig["pctb_max"] = _pb_max
                if _pb is None:
                    _pb_txt = ", %B non calcolabile: filtro NON applicato"
                elif _pb >= _pb_max:
                    sig["veto_pctb"] = round(_pb, 3)
                    return Signal("hold",
                                  f"momentum {mom_sig:+.1f}% sopra soglia ma prezzo alto "
                                  f"nelle bande (%B {_pb:.2f}, massimo {_pb_max:g}): si "
                                  f"aspetta un ritracciamento", signals=sig)
                else:
                    _pb_txt = f", %B {_pb:.2f} sotto {_pb_max:g}"
            sc = max(0.0, min(1.0, mom_sig / (3.0 * entry_thr)))
            return Signal("open_long",
                          f"momentum {mom_sig:+.1f}% in {int(self.p['lookback_days'])}g "
                          f"(soglia {self.p['entry_mom_pct']:g}%, "
                          f"qualita' corsa {_qual:.2f}{_pb_txt})",
                          stop_loss=px * (1 - self.p["sl_pct"] / 100) if self.p["sl_pct"] > 0 else None,
                          signals=sig, strength=(mom_sig / entry_thr) * _qual,
                          score=sc * _qual)
        return Signal("hold", f"momentum sotto soglia ({mom_sig:+.1f}%)", signals=sig)


class SwingTrading(Strategy):
    """    Setup (long; lo short è speculare):
      1. TREND: chiusura sopra la EMA lenta (trend_ema) E lenta in salita —
         si opera solo nella direzione della corrente.
      2. PULLBACK: nelle ultime pull_lookback candele il prezzo è venuto a
         toccare la EMA veloce (pull_ema) — il respiro che offre l'ingresso.
      3. TRIGGER: la candela corrente CHIUDE sopra il massimo della precedente
         — il respiro è finito, il trend riparte. RSI non in ipercomprato
         (non si insegue l'estremo).
    Stop sulla STRUTTURA: sotto il minimo dello swing (swing_lookback candele)
    meno un cuscino in ATR, con tetto massimo di distanza (max_sl_atr) per
    non regalare rischio. Target a rr_target volte il rischio (nativo su
    Bybit, come lo stop). Uscita anticipata solo se il trend si inverte
    (chiusura oltre la EMA lenta dal lato sbagliato): il resto lo fanno i
    livelli nativi — lo swing non si gestisce a ogni tick, si lascia lavorare.
    Timeframe FISSO 4h: cambiare la base cambierebbe il mestiere (per il
    breakout veloce c'è Trend, per l'orario c'è Rotation). Pochissimi trade:
    le fee, che dissanguano lo scalping, qui quasi spariscono."""
    name = "swing"
    interval = "240"
    needs_klines = 120
    default_cooldown_hours = 12.0
    default_params = {"alt_breadth_max": 0,
                      "lock_trigger_pct": 0, "lock_stop_pct": 0.5,
                      "reentry_new_bar": 1,
                      "trend_ema": 50, "pull_ema": 20, "pull_lookback": 5,
                      "swing_lookback": 10, "atr_pad": 0.5, "rr_target": 1.5,
                      "max_sl_atr": 2.0, "rsi_block": 1,
                      "adx_min": 20, "max_ext_atr": 1.5,
                      "btc_align": 1, "short_alt": 1,
                      "fib_filter": 0, "fib_min": 0.382, "fib_max": 0.618, "fib_lookback": 30,
                      "confirm_on_close": 1, "min_liquidity_musdt": 20,
                      "min_pos_limit_musdt": 0,
                      "conviction_sizing": 1, "conviction_mult": 1.5}

    def evaluate(self, klines, position):
        closes = [k[4] for k in klines]
        px = closes[-1]
        te = int(self.p["trend_ema"]); pe = int(self.p["pull_ema"])
        a = atr(klines, 14)
        _ks = self.signal_klines(klines)
        _c = [k[4] for k in _ks]
        px_s = _c[-1]
        ema_t = ema(_c, te)[-1]
        sig = {"price": px, "ema_trend": round(ema_t, 6), "atr": round(a, 6),
               "score_basis": "trend+struttura"}

        # ---- GESTIONE POSIZIONE: solo inversione di struttura; il resto è nativo ----
        if position:
            if not position.get("stop_loss"):
                # self-heal: posizione riconciliata senza stop -> struttura ricalcolata
                lows = [k[3] for k in klines]
                heal = min(lows[-int(self.p["swing_lookback"]):]) - self.p["atr_pad"] * a
                if position["side"] == "short":
                    highs = [k[2] for k in klines]
                    heal = max(highs[-int(self.p["swing_lookback"]):]) + self.p["atr_pad"] * a
                return Signal("hold", "SL mancante: ripristinato sulla struttura",
                              stop_loss=heal, signals=sig)
            if position["side"] == "long" and px_s < ema_t:
                return Signal("close", f"inversione di struttura: chiusura sotto EMA{te}",
                              signals=sig)
            if position["side"] == "short" and px_s > ema_t:
                return Signal("close", f"inversione di struttura: chiusura sopra EMA{te}",
                              signals=sig)
            return Signal("hold", "swing in corso: gestione affidata ai livelli nativi",
                          stop_loss=position.get("stop_loss"), signals=sig)

        # ---- INGRESSO su candela CHIUSA (confirm_on_close, regola di casa) ----
        ks = _ks
        c = [k[4] for k in ks]; h = [k[2] for k in ks]; lo = [k[3] for k in ks]
        cx = c[-1]
        et_s = ema(c, te); et, et_prev = et_s[-1], et_s[-4]
        ep = ema(c, pe)[-1]
        pl = int(self.p["pull_lookback"]); swl = int(self.p["swing_lookback"])
        r = rsi(c, 14)
        sig["rsi"] = round(r, 1)
        ax = adx(ks[-100:]) if float(self.p.get("adx_min", 0) or 0) > 0 else None
        if ax is not None:
            sig["adx"] = round(ax, 1)
        a_s = atr(ks, 14)
        estensione = abs(cx - et) / a_s if a_s > 0 else 0.0
        sig["ext_atr"] = round(estensione, 2)
        def _fibonacci(lato):
            """Stesso calcolo della misura:"""
            if not int(self.p.get("fib_filter", 0) or 0):
                return None
            fl = max(10, int(self.p.get("fib_lookback", 30) or 30))
            fin = ks[-fl:]
            alto, basso = max(k[2] for k in fin), min(k[3] for k in fin)
            if alto <= basso:
                return "ritracciamento non misurabile"
            if lato == "long":
                rit = (alto - min(k[3] for k in ks[-pl:])) / (alto - basso)
            else:
                rit = (max(k[2] for k in ks[-pl:]) - basso) / (alto - basso)
            sig["fib_rit"] = round(rit, 3)
            lo_f, hi_f = float(self.p.get("fib_min", 0.382)), float(self.p.get("fib_max", 0.618))
            if rit < lo_f:
                return f"ritracciamento {rit * 100:.1f}% sotto {lo_f * 100:.1f}%: troppo presto"
            if rit > hi_f:
                return f"ritracciamento {rit * 100:.1f}% oltre {hi_f * 100:.1f}%: trend probabilmente finito"
            return None

        def _contesto():
            """None se trend forte e prezzo vicino alla EMA lenta, altrimenti il perche'."""
            if ax is not None and ax < float(self.p["adx_min"]):
                return f"trend debole: ADX {ax:.1f} sotto {self.p['adx_min']:g}"
            mx = float(self.p.get("max_ext_atr", 0) or 0)
            if mx > 0 and estensione > mx:
                return (f"prezzo troppo lontano dalla EMA{te}: {estensione:.2f} ATR oltre "
                        f"{mx:g}, ingresso in ritardo")
            return None
        if ks is not klines:
            sig["signal_candle"] = "closed"

        def _entry(side):
            if side == "long":
                if not (cx > et and et > et_prev):
                    return None, "niente trend long"
                if min(lo[-pl:]) > ep:
                    return None, "nessun pullback sulla EMA veloce"
                if cx <= h[-2]:
                    return None, "trigger assente (chiusura sotto il massimo precedente)"
                if self.p.get("rsi_block") and r >= 70:
                    return None, "RSI in ipercomprato: ingresso bloccato"
                _ctx = _contesto() or _fibonacci("long")
                if _ctx:
                    return None, _ctx
                stop = min(lo[-swl:]) - self.p["atr_pad"] * a
                dist = cx - stop
                if dist > self.p["max_sl_atr"] * a:
                    stop = cx - self.p["max_sl_atr"] * a
                    dist = cx - stop
                if dist <= 0:
                    return None, "struttura degenere"
                tp = cx + self.p["rr_target"] * dist
                return ("open_long", stop, tp, dist), None
            else:
                if not (cx < et and et < et_prev):
                    return None, "niente trend short"
                if max(h[-pl:]) < ep:
                    return None, "nessun pullback sulla EMA veloce"
                if cx >= lo[-2]:
                    return None, "trigger assente (chiusura sopra il minimo precedente)"
                if self.p.get("rsi_block") and r <= 30:
                    return None, "RSI in ipervenduto: ingresso bloccato"
                _ctx = _contesto() or _fibonacci("short")
                if _ctx:
                    return None, _ctx
                stop = max(h[-swl:]) + self.p["atr_pad"] * a
                dist = stop - cx
                if dist > self.p["max_sl_atr"] * a:
                    stop = cx + self.p["max_sl_atr"] * a
                    dist = stop - cx
                if dist <= 0:
                    return None, "struttura degenere"
                tp = cx - self.p["rr_target"] * dist
                return ("open_short", stop, tp, dist), None

        _bloccato = None
        for side in ("long", "short"):
            hit, _why = _entry(side)
            if not hit and _why and not _why.startswith(("niente trend", "nessun pullback",
                                                          "trigger assente")):
                _bloccato = f"setup swing {side} bloccato: {_why}"
            if hit:
                action, stop, tp, dist = hit
                trend_q = max(0.0, min(1.0, abs(cx - et) / (4.0 * a) if a > 0 else 0))
                risk_q = max(0.0, min(1.0, 1.5 - dist / (self.p["max_sl_atr"] * a) if a > 0 else 0))
                sc = max(0.0, min(1.0, 0.55 * trend_q + 0.45 * risk_q))
                sig["risk_dist"] = round(dist, 6)
                return Signal(action,
                              f"swing {('long' if action.endswith('long') else 'short')}: "
                              f"pullback su EMA{pe} nel trend EMA{te}, trigger confermato "
                              f"(rischio {dist:.4g}, target {self.p['rr_target']:g}R)",
                              stop_loss=stop, take_profit=tp, signals=sig,
                              strength=1.0 + trend_q, score=sc,
                              ref_price=cx)
        return Signal("hold", _bloccato or "nessun setup swing", signals=sig)


REGISTRY = {c.name: c for c in (Scalper, TrendFollowing, MeanReversion, Grid, DCA,
                                MomentumRotation, SwingTrading)}

# Descrizioni dei parametri: vedi engine/param_docs.py (fonte unica, IT/EN).
PARAM_DOC_COMUNI = {}  # riempito in fondo da engine.param_docs


# metadati per il wizard UI: descrizioni in italiano semplice
STRATEGY_INFO = {
    "scalper": {
        "label": "Scalper",
        "description": "Tanti trade piccoli e veloci su candele da 1 minuto. Entra sugli "
                       "incroci delle medie mobili veloci, esce con take profit e stop loss "
                       "stretti. Funziona meglio in mercati liquidi e nervosi.",
        "timeframe": "1 minuto",
        "best_market": "Perpetual con leva bassa (2-3x)",
        "risk_label": "Alto ritmo, rischio per singolo trade basso",
        "param_info": {},
    },
    "trend": {
        "label": "Trend following",
        "description": "Cavalca i movimenti direzionali su candele da 15 minuti. Entra alla "
                       "rottura dei massimi/minimi recenti (canale Donchian) e segue il trend "
                       "con uno stop che si muove dietro al prezzo. Pochi trade, ma lunghi.",
        "timeframe": "15 minuti",
        "best_market": "Perpetual, leva media (3-5x)",
        "risk_label": "Trade lunghi, sopporta oscillazioni intermedie",
        "param_info": {},
    },
    "meanrev": {
        "label": "Mean reversion",
        "description": "Compra gli eccessi di ribasso e vende gli eccessi di rialzo su candele "
                       "da 5 minuti, puntando al ritorno verso la media. Entra quando prezzo e "
                       "RSI sono su valori estremi. Funziona nei mercati laterali, soffre i trend forti.",
        "timeframe": "5 minuti",
        "best_market": "Spot o perpetual con leva bassa",
        "risk_label": "Controcorrente: stop loss essenziale",
        "param_info": {},
    },
    "grid": {
        "label": "Grid",
        "description": "Compra e rivende dentro un intervallo di prezzo che definisci tu, "
                       "a livelli regolari. Guadagna dalle oscillazioni in un mercato laterale. "
                       "RICHIEDE di impostare il range: senza, resta fermo.",
        "timeframe": "5 minuti",
        "best_market": "Solo spot, niente leva",
        "risk_label": "Rischio se il prezzo esce dal range verso il basso",
        "param_info": {},
    },
    "dca": {
        "label": "DCA",
        "description": "Accumula sui ribassi: compra quando il prezzo scende di una certa "
                       "percentuale dal massimo recente e rivende con un piccolo profitto. "
                       "Strategia lenta e paziente, adatta ad accumulo spot.",
        "timeframe": "15 minuti",
        "best_market": "Solo spot, niente leva",
        "risk_label": "Basso ritmo, esposizione prolungata nei ribassi lunghi",
        "param_info": {},
    },
    "rotation": {
        "label": "Momentum Rotation",
        "description": "Compra la forza: entra long sulle monete che hanno reso di più "
                       "negli ultimi N giorni e le tiene finché il momentum resta vivo. "
                       "In AUTO multi-posizione ruota da sola: quando una gamba esaurisce "
                       "la spinta esce e libera lo slot al migliore del momento. Pochi "
                       "trade, fee leggere. Il suo habitat è la rotazione settoriale "
                       "(BTC laterale, alt che tirano a turno).",
        "timeframe": "1 ora (fisso)",
        "best_market": "Futures linear in AUTO multi-posizione (3-5 slot)",
        "risk_label": "Medio: cavalca trend maturi, soffre le inversioni brusche di regime",
        "param_info": {},
    },
    "swing": {
        "label": "Swing Trading",
        "description": "L'approccio classico sul 4 ore: acquista il ritracciamento dentro "
                       "un trend stabilito (pullback sulla EMA veloce, trigger di ripartenza), "
                       "stop sotto la struttura dello swing, target a multipli del rischio, "
                       "tenuta di giorni. Long e short. Pochissimi trade, fee quasi irrilevanti. "
                       "Habitat: mercati che respirano dentro un trend. Nemico: il laterale "
                       "senza direzione, dove i trigger sono falsi.",
        "timeframe": "4 ore (fisso)",
        "best_market": "Futures linear, singolo symbol o AUTO con pochi slot",
        "risk_label": "Medio-basso di frequenza, medio di ampiezza: stop larghi ma strutturali",
        "param_info": {},
    },
}


def param_help(strategy: str) -> dict:
    """Descrizioni dei parametri per l'interfaccia, per la strategia indicata."""
    from engine.param_docs import testo
    _cls = REGISTRY.get(strategy)
    out = {}
    for _p in (_cls.default_params if _cls else {}):
        _t = testo(strategy, _p)
        if _t:
            out[_p] = _t
    return out


def catalogo_parametri() -> list:
    """Tabella d'insieme di tutti i parametri: chi li usa e con quale default."""
    _tutti = {}
    for _st, _cls in REGISTRY.items():
        for _p, _d in (_cls.default_params or {}).items():
            _v = _tutti.setdefault(_p, {"nome": _p, "strategie": {}, "descrizione": ""})
            _v["strategie"][_st] = _d
            if not _v["descrizione"]:
                _v["descrizione"] = param_help(_st).get(_p, "")
    return sorted(_tutti.values(), key=lambda x: (-len(x["strategie"]), x["nome"]))


from engine.param_docs import COMUNI as _DOC_COMUNI  # noqa: E402
PARAM_DOC_COMUNI.update({_k: _v[0] for _k, _v in _DOC_COMUNI.items()})
