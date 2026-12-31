"""Sizing della posizione: l'upgrade più importante della v6.

Prima: size fissa (90% del cap per-posizione), uguale per ogni trade.
Ora: **risk-based sizing** (fixed fractional), lo standard professionale:

    qty = (capitale * risk_pct%) / distanza_dallo_stop

Significa: ogni trade rischia la STESSA frazione di capitale (default 1%)
indipendentemente dalla volatilità. Stop largo (mercato volatile) -> size piccola;
stop stretto -> size più grande. È il meccanismo per cui una serie di stop loss
consecutivi non ammazza il conto: 10 stop di fila = -10%, non -50%.

Il cap di margine dell'utente (max_position_pct) resta come tetto invalicabile.
Senza stop loss (alcune strategie spot) si torna al sizing a margine fisso.
Condiviso da runner live e backtest: parità garantita.
"""


# Il margine minimo puo' alzare la size, ma la perdita allo stop non deve superare questo
# multiplo del rischio previsto. Oltre, il pavimento viene ridotto.
PAVIMENTO_RISCHIO_MAX = 1.5


def max_position_margin(total_capital: float, max_position_pct: float, safety: float = 1.0) -> float:
    """Tetto di margine per UNA posizione = max_position_pct% del capitale TOTALE del bot.
    `safety` < 1 lascia un cuscinetto (il sizing usa 0.9 per non stare mai al limite esatto;
    la validazione di rischio usa 1.0 come hard-cap). Unico punto di verità del tetto: lo
    usano sia il sizing (sizing.py) sia il controllo di rischio (risk.py), così non possono
    più divergere come prima (un tempo il sizing usava la base SLOT e la validazione la base
    TOTALE)."""
    return total_capital * (max_position_pct * safety) / 100


def position_qty(slot_capital: float, total_capital: float, leverage: float, price: float,
                 stop_loss: float | None, max_position_pct: float,
                 risk_pct: float = 1.0,
                 score: float | None = None,
                 conviction_mult: float = 1.0,
                 min_margin_pct: float = 0.0,
                 fee_rate: float = 0.0) -> float:
    """Quantità della posizione (risk-based). Se è attivo il conviction sizing (score non
    None e conviction_mult > 1), il rischio effettivo è modulato dalla QUALITÀ del setup:

        risk_effettivo = risk_pct * (1 + (conviction_mult - 1) * score)

    Setup mediocre (score basso) -> rischio vicino al base; setup ottimo (score alto) ->
    rischio fino a risk_pct * conviction_mult. Resta SEMPRE sotto il tetto di margine
    (max_position_pct) e dentro il clamp di rischio: il conviction alza solo entro la
    fascia consentita, non puo' mai far saltare i limiti.

    BASE DELLE PERCENTUALI (entrambe obbligatorie ed esplicite, niente fallback nascosti):
    - `slot_capital` = capitale dello SLOT (totale / n_slot). Su questo lavora il RISCHIO
      (risk_pct): ogni posizione concorrente rischia una frazione del suo slot, così N
      posizioni concorrenti non moltiplicano il rischio target.
    - `total_capital` = capitale TOTALE del bot. Su questo lavorano il TETTO
      (max_position_pct) e il PAVIMENTO (min_margin_pct): sono "% del capitale del bot",
      non dello slot. Min e max sono quindi coerenti tra loro e con la validazione min<=max.
    Nel backtest single-stream (una posizione alla volta) i due coincidono: si passa lo
    stesso valore per entrambi.

    min_margin_pct > 0: pavimento di margine = total_capital * min_margin_pct%. Se la
    quantità risk-based comporta un margine inferiore, viene ALZATA fino al minimo (evita
    posizioni-polvere). NB: su trade a stop largo fa rischiare piu' del target. Il tetto
    di margine vince comunque sempre: il pavimento non lo sfonda mai.
    """
    leverage = max(float(leverage), 1.0)
    try:
        price = float(price)
    except (TypeError, ValueError):
        return 0.0
    if price <= 0:
        return 0.0
    margin_cap = max_position_margin(total_capital, max_position_pct, safety=0.9)  # mai al limite esatto
    qty_cap = (margin_cap * leverage) / price
    qty_floor = 0.0
    if min_margin_pct and min_margin_pct > 0:
        qty_floor = (total_capital * min_margin_pct / 100 * leverage) / price   # % del capitale TOTALE
    eff_risk = risk_pct
    if score is not None and conviction_mult and conviction_mult > 1.0:
        s = 0.0 if score < 0 else 1.0 if score > 1 else score
        eff_risk = risk_pct * (1 + (conviction_mult - 1) * s)
    if stop_loss and abs(price - stop_loss) > 1e-12:
        risk_amount = slot_capital * max(min(eff_risk, 5.0), 0.1) / 100   # rischio sullo SLOT
        loss_per_unit = abs(price - stop_loss) + (price + stop_loss) * max(fee_rate, 0.0)
        qty_risk = risk_amount / loss_per_unit
        # pavimento minimo, ma il rischio e il tetto di margine vincono sempre
        qty_floor = min(qty_floor, qty_risk * PAVIMENTO_RISCHIO_MAX)
        return round(min(max(min(qty_risk, qty_cap), qty_floor), qty_cap), 6)
    return round(qty_cap, 6)
