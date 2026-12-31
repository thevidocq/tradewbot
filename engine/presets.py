"""Preset di strategia — UNICA fonte di verità (prima vivevano solo nel frontend).

Ogni preset è un override PARZIALE dei default_params della strategia: cambia solo i
parametri rilevanti per lo stile, il resto resta ai default. 'desc' spiega cosa cambia
e cosa si sacrifica (mostrata in UI).

Questo modulo è servito al frontend via GET /api/presets: un solo posto da aggiornare,
niente più divergenza tra Python e JSX."""

STRATEGY_PRESETS = {
    "scalper": [
        {"id": "conservativo", "label": "Conservativo", "risk_axis": "conservativo",
         "desc": "Filtri più stretti (ADX, volume, RSI) e hold più lungo prima di uscire "
                 "dall\u2019incrocio: meno trade, meno falsi segnali, meno whipsaw. "
                 "Sacrifici opportunità in cambio di qualità.",
         "params": {"adx_min": 28, "min_vol_ratio": 1.3, "rsi_min": 40, "rsi_max": 60,
                    "use_macd": 1, "htf_filter": 1, "min_tp_fee_mult": 2.0,
                    "exit_min_hold_bars": 5}},
        {"id": "standard", "label": "Standard", "risk_axis": "standard",
         "desc": "I valori predefiniti, bilanciati. Il punto di partenza neutro.",
         "params": {"exit_min_hold_bars": 3}},
        {"id": "aggressivo", "label": "Aggressivo", "risk_axis": "aggressivo",
         "desc": "Filtri più larghi e uscita più reattiva: più trade, entra ed esce più "
                 "facilmente. Conferma MACD spenta: il MACD (12/26) è più lento del cross "
                 "(9/21), aspettarlo fa entrare tardi — qui si privilegia il timing e il "
                 "rumore lo filtrano ADX, volume e conferma al close. In cambio più falsi "
                 "segnali. Adatto solo a mercati molto liquidi.",
         "params": {"adx_min": 14, "min_vol_ratio": 1.0, "rsi_min": 30, "rsi_max": 70,
                    "use_macd": 0,
                    "htf_filter": 0, "exit_min_hold_bars": 1}},
    ],
    "trend": [
        {"id": "conservativo", "label": "Conservativo", "risk_axis": "conservativo",
         "desc": "ADX alto e trailing largo: segue solo trend forti e dà spazio alla "
                 "corsa. Meno trade, ma evita i falsi breakout.",
         "params": {"adx_min": 30, "atr_trail": 3.0, "min_vol_ratio": 1.4,
                    "trail_activate_atr": 1.5, "htf_filter": 1, "require_squeeze": 0}},
        {"id": "standard", "label": "Standard", "risk_axis": "standard",
         "desc": "I valori predefiniti, bilanciati.",
         "params": {"require_squeeze": 0}},
        {"id": "aggressivo", "label": "Aggressivo", "risk_axis": "aggressivo",
         "desc": "ADX basso e trailing stretto: entra prima sui movimenti, esce prima. "
                 "Più trade ma più whipsaw (falsi breakout che rientrano).",
         "params": {"adx_min": 18, "atr_trail": 2.0, "trail_activate_atr": 0.5,
                    "min_vol_ratio": 1.0, "htf_filter": 0, "require_squeeze": 0}},
        {"id": "squeeze", "label": "Squeeze breakout", "risk_axis": None,
         "desc": "Entra SOLO sui breakout che esplodono da una compressione di volatilità "
                 "(squeeze: Bollinger dentro Keltner). Molti meno trade, ma punta alle "
                 "\"molle cariche\" che partono con forza, scartando le rotture pigre nate "
                 "nel rumore. È sinergico col Magister, che la compressione la rileva già "
                 "a livello di regime.",
         "params": {"require_squeeze": 1, "squeeze_lookback": 6, "adx_min": 25,
                    "min_vol_ratio": 1.3, "htf_filter": 1}},
        {"id": "tenuta", "label": "Long a tenuta lunga", "risk_axis": None,
         "desc": "Solo acquisti, stop fisso al 5% e posizione tenuta fino a 7 giorni, senza "
                 "trailing. Lascia correre i trend che il trailing chiude presto, in cambio di "
                 "stop più frequenti e slot occupati più a lungo. Da provare prima in paper.",
         "params": {"long_only": 1, "sl_pct": 5, "max_hold_hours": 168, "lock_trigger_pct": 0,
                    "adx_min": 30, "min_vol_ratio": 1.4, "htf_filter": 1,
                    "require_squeeze": 0}},
    ],
    "meanrev": [
        {"id": "conservativo", "label": "Conservativo", "risk_axis": "conservativo",
         "desc": "RSI più estremi, stop più largo e soglia anti-fee alta: aspetta estremi "
                 "netti e rientri alla media abbastanza ampi da ripagare le commissioni. "
                 "Meno operazioni, con riduzione delle micro-posizioni erose dalle commissioni.",
         "params": {"rsi_low": 22, "rsi_high": 78, "atr_sl": 2.0, "adx_max": 20,
                    "use_divergence": 1, "htf_bias": 1, "min_tp_fee_mult": 3.0}},
        {"id": "standard", "label": "Standard", "risk_axis": "standard",
         "desc": "Bilanciato, con una soglia anti-fee un filo più prudente del minimo: "
                 "evita i rientri più risicati.",
         "params": {"min_tp_fee_mult": 2.0}},
        {"id": "aggressivo", "label": "Aggressivo", "risk_axis": "aggressivo",
         "desc": "RSI meno estremi e soglia anti-fee bassa: più trade sui rientri, ma "
                 "molti rimbalzi falliscono e alcuni guadagni sono risicati dopo le "
                 "commissioni. Più rischio di prendere coltelli che cadono.",
         "params": {"rsi_low": 32, "rsi_high": 68, "atr_sl": 1.2, "adx_max": 30,
                    "use_divergence": 0, "min_tp_fee_mult": 1.3}},
        {"id": "spike", "label": "Spike hunter", "risk_axis": None, "risky": True,
         "desc": "RISCHIOSO. Reagisce agli spike di prezzo (movimenti violenti tipo pump "
                 "improvvisi) cercando il rientro verso la media. Attenzione: dopo uno "
                 "spike il prezzo può CONTINUARE nella stessa direzione — è il modo più "
                 "rapido di \"prendere un coltello che cade\". Stop largo obbligatorio.",
         "params": {"spike_pct": 5, "spike_lookback": 3, "atr_sl": 2.5, "rsi_low": 25,
                    "rsi_high": 75, "use_divergence": 1, "min_tp_fee_mult": 2.5}},
    ],
    "dca": [
        {"id": "prudente", "label": "Prudente", "risk_axis": "conservativo",
         "desc": "Drop più ampio tra gli acquisti e stop catastrofico più vicino: accumula "
                 "più lentamente, rischia meno capitale prima di arrendersi.",
         "params": {"drop_pct": 3.0, "tp_pct": 4.0, "sl_pct": 8.0}},
        {"id": "standard", "label": "Standard", "risk_axis": "standard",
         "desc": "I valori predefiniti.", "params": {}},
        {"id": "aggressivo", "label": "Aggressivo", "risk_axis": "aggressivo",
         "desc": "Drop stretto e più ordini di sicurezza: media il prezzo più "
                 "aggressivamente in discesa. Più capitale impegnato, stop il più lontano "
                 "dei tre (ma dentro il tetto del motore di rischio): se sbaglia il "
                 "fondo, perdita maggiore.",
         "params": {"drop_pct": 1.5, "tp_pct": 5.5, "sl_pct": 11.0}},
    ],
    "rotation": [
        {"id": "conservativo", "label": "Conservativo", "risk_axis": "conservativo",
         "desc": "Finestra lunga e soglia d'ingresso alta: seleziona solo gli asset che "
                 "mostrano momentum da giorni. Trailing STRETTO (10% sotto il massimo, "
                 "acceso a +14%): pavimento garantito +2,6%, restituisce poco quando la "
                 "corsa finisce ma esce anche sui ritracciamenti normali. Meno rotazioni, "
                 "meno falsi segnali.",
         "params": {"lookback_days": 8, "entry_mom_pct": 15.0, "exit_mom_pct": 0.0,
                    "sl_pct": 8.0, "trail_pct": 10.0, "trail_start_pct": 14.0,
                    "fresh_hours": 36, "fresh_min_pct": 2.0,
                    "max_spike_share_pct": 50.0, "max_drawdown_pct": 15.0}},
        {"id": "standard", "label": "Standard", "risk_axis": "standard",
         "desc": "L'equilibrio di fabbrica: momentum a 7 giorni, entra sopra il 10%. "
                 "Trailing 12% sotto il massimo, acceso a +14%: pavimento +0,3%, cioe' "
                 "circa il prezzo d'ingresso. Il punto di partenza per il walk-forward.",
         "params": {"lookback_days": 7, "entry_mom_pct": 10.0, "exit_mom_pct": 0.0,
                    "sl_pct": 10.0, "trail_pct": 12.0, "trail_start_pct": 14.0,
                    "fresh_hours": 24, "fresh_min_pct": 0.0,
                    "max_spike_share_pct": 60.0, "max_drawdown_pct": 25.0}},
        {"id": "aggressivo", "label": "Aggressivo", "risk_axis": "aggressivo",
         "desc": "Finestra corta e soglia bassa: intercetta le rotazioni nella fase "
                 "iniziale. Trailing LARGO (18% sotto il massimo, acceso a +22%): lascia "
                 "respirare le corse lunghe e non esce sui ritracciamenti, ma restituisce "
                 "molto quando finisce e il pavimento e' appena sopra il pari. Stop "
                 "d'emergenza piu' lontano. Piu' operazioni e piu' falsi segnali — "
                 "indicato solo con filtro liquidita' attivo e in rotazione conclamata.",
         "params": {"lookback_days": 4, "entry_mom_pct": 6.0, "exit_mom_pct": 0.0,
                    "sl_pct": 11.0, "trail_pct": 18.0, "trail_start_pct": 22.0,
                    "fresh_hours": 12, "fresh_min_pct": -3.0,
                    "max_spike_share_pct": 80.0, "max_drawdown_pct": 35.0}},
    ],
    "swing": [
        {"id": "conservativo", "label": "Conservativo", "risk_axis": "conservativo",
         "desc": "Trend più maturo (EMA 80) e target più vicino (2R): entra solo nelle "
                 "correnti consolidate e incassa prima. Meno segnali, rischio strutturale "
                 "più compatto.",
         "params": {"trend_ema": 80, "pull_lookback": 6, "rr_target": 2.0,
                    "max_sl_atr": 2.5}},
        {"id": "standard", "label": "Standard", "risk_axis": "standard",
         "desc": "La configurazione predefinita: trend EMA50, pullback recente, target 2.5R. "
                 "Il punto di partenza per il walk-forward.",
         "params": {"trend_ema": 50, "pull_lookback": 5, "rr_target": 2.5,
                    "max_sl_atr": 3.0}},
        {"id": "aggressivo", "label": "Aggressivo", "risk_axis": "aggressivo",
         "desc": "Trend giovane (EMA 40), pullback strettissimo e target lungo (3R): "
                 "intercetta gli swing nella fase iniziale con obiettivi più ambiziosi. Più falsi "
                 "trigger — da usare con filtro liquidità alto.",
         "params": {"trend_ema": 40, "pull_lookback": 4, "rr_target": 3.0,
                    "max_sl_atr": 3.5}},
    ],
}


def presets_for(strategy: str) -> list:
    return STRATEGY_PRESETS.get(strategy, [])


def preset_by_axis(strategy: str, axis: str) -> dict | None:
    """Preset di un dato livello di rischio (conservativo/standard/aggressivo) per la
    strategia. None se la strategia non ha quel livello. Usato dal Magister."""
    for p in presets_for(strategy):
        if p.get("risk_axis") == axis:
            return p
    return None


def axis_of_params(strategy: str, params: dict, defaults: dict | None = None) -> str | None:
    """Riconosce su quale livello di rischio è un bot. Ritorna l'id dell'asse
    (conservativo/standard/aggressivo) o None se è custom / preset di intenzione.

    Riconoscimento CORRETTO (serve `defaults` = default_params della strategia):
    un bot è sul preset X se e solo se i suoi params coincidono ESATTAMENTE con
    (default_params + override di X) su TUTTE le chiavi. Il match parziale sui soli
    override non basta: lo standard scalper ha override {exit_min_hold_bars:3}, ma 3 è
    anche il default, quindi QUALSIASI custom che non tocca quella chiave sembrerebbe
    'standard'. Confrontando l'intera config coi default+override si distingue davvero
    un preset da una configurazione personalizzata, e il Magister non tocca i custom."""
    # preset di intenzione (Squeeze/Spike): riconosciuti a parte, fuori dall'asse
    for p in presets_for(strategy):
        if p.get("risk_axis") is None:
            keys = list(p["params"].keys())
            if keys and all(_num(params.get(k)) == _num(p["params"][k]) for k in keys):
                return None

    if defaults is not None:
        # match COMPLETO: params == defaults + override del preset, su tutte le chiavi
        for p in presets_for(strategy):
            if p.get("risk_axis") is None:
                continue
            expected = {**defaults, **p["params"]}
            allk = set(expected) | set(params)
            if all(_num(params.get(k, defaults.get(k))) == _num(expected.get(k))
                   for k in allk):
                return p["risk_axis"]
        return None   # non combacia con nessun preset -> custom

    # --- fallback legacy (defaults non noti): match parziale sugli override ---
    for p in presets_for(strategy):
        if p.get("risk_axis") is None:
            continue
        keys = list(p["params"].keys())
        if keys and all(_num(params.get(k)) == _num(p["params"][k]) for k in keys):
            return p["risk_axis"]
    return None


def is_intention_preset(strategy: str, params: dict) -> bool:
    """True se il bot è su un preset di INTENZIONE (Squeeze/Spike): il Magister non lo
    ricalibra e non lo porta mai su un livello di rischio."""
    for p in presets_for(strategy):
        if p.get("risk_axis") is None:
            keys = list(p["params"].keys())
            if keys and all(_num(params.get(k)) == _num(p["params"][k]) for k in keys):
                return True
    return False


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return v
