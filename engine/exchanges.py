"""Il "mapping" che disaccoppia l'app da Bybit: ogni exchange e' una voce con label,
network supportati e la factory del broker. Aggiungere un CEX = aggiungere una voce
qui + un adapter che implementa l'interfaccia broker (market_order, get_position,
set_trading_stop, set_leverage, get_available_balance, get_closed_pnl,
verify_credentials).

Fase 1: Bybit e' l'adapter di riferimento. Bitget e' operativo (enabled=True) su
demo e mainnet: la sicurezza non e' data dal blocco della rete ma dai gate del
motore (leva riletta dal conto + veto, PnL/prezzi letti dall'exchange)."""

EXCHANGES = {
    "bybit": {
        "label": "Bybit",
        "enabled": True,
        "networks": [
            ("mainnet", "Mainnet (SOLDI VERI)"),
            ("demo",    "Demo Trading (soldi finti, prezzi reali)"),
            ("testnet", "Testnet"),
        ],
    },
    "bitget": {
        "label": "Bitget",
        "enabled": True,
        "needs_passphrase": True,  # Bitget usa 3 credenziali (key+secret+passphrase)
        "networks": [
            ("mainnet", "Mainnet (SOLDI VERI)"),
            ("demo",    "Demo Trading (soldi finti, prezzi reali)"),
        ],
    },
    "okx": {
        "label": "OKX",
        "enabled": True,
        "needs_passphrase": True,  # OKX usa 3 credenziali (key+secret+passphrase)
        "networks": [
            ("demo",        "Demo — Global (www.okx.com)"),
            ("demo_eea",    "Demo — Europa/EEA (eea.okx.com)"),
            ("demo_us",     "Demo — USA (us.okx.com)"),
            ("mainnet",     "Mainnet Global (SOLDI VERI)"),
            ("mainnet_eea", "Mainnet Europa/EEA (SOLDI VERI)"),
            ("mainnet_us",  "Mainnet USA (SOLDI VERI)"),
        ],
    },
}

DEFAULT_EXCHANGE = "bybit"


def is_demo_network(network: str) -> bool:
    """L'ambiente di questa rete NON e' quello reale? Regola UNICA del progetto.

        manager._bot_demo   ->  network != "mainnet"        (per le letture di PREZZO)
        OKXBroker.__init__  ->  network.startswith("demo")  (per gli ORDINI)

    La regola sta qui e solo qui: chiunque debba sapere se una rete e' reale la chiede a
    questa funzione. Due regole per lo stesso fatto sono due regole che prima o poi
    divergono — e questa e' la quinta volta che succede in questo progetto (F44)."""
    return not str(network or "").startswith("mainnet")


def needs_passphrase(exchange: str) -> bool:
    m = EXCHANGES.get(exchange or DEFAULT_EXCHANGE) or {}
    return bool(m.get("needs_passphrase"))


def exchange_ids() -> list:
    return list(EXCHANGES.keys())


def is_enabled(exchange: str) -> bool:
    m = EXCHANGES.get(exchange or DEFAULT_EXCHANGE)
    return bool(m and m.get("enabled"))


def valid_networks(exchange: str) -> set:
    m = EXCHANGES.get(exchange or DEFAULT_EXCHANGE) or {}
    return {n for n, _ in m.get("networks", [])}


def public_meta() -> list:
    """Metadati per la UI (nessun segreto): lista exchange con label/enabled/network."""
    out = []
    for ex_id, m in EXCHANGES.items():
        out.append({
            "id": ex_id,
            "label": m["label"],
            "enabled": bool(m.get("enabled")),
            "needs_passphrase": bool(m.get("needs_passphrase")),
            "networks": [{"value": v, "label": lbl} for v, lbl in m.get("networks", [])],
        })
    return out


def make_live_broker(exchange: str, api_key: str, api_secret: str,
                     category: str, network: str, passphrase: str = ""):
    """Factory del broker LIVE per l'exchange dato. Unico punto in cui si sceglie
    l'implementazione: il resto dell'app resta agnostico."""
    ex = exchange or DEFAULT_EXCHANGE
    meta = EXCHANGES.get(ex)
    if meta is None:
        raise RuntimeError(f"exchange sconosciuto: '{ex}'")
    if not meta.get("enabled"):
        raise RuntimeError(f"exchange '{meta['label']}' non ancora operativo (in arrivo)")
    if ex == "bybit":
        from engine.exchange import LiveBroker
        return LiveBroker(api_key, api_secret, category, network)
    if ex == "bitget":
        from engine.exchange_bitget import BitgetBroker
        return BitgetBroker(api_key, api_secret, category, network, passphrase)
    if ex == "okx":
        from engine.exchange_okx import OKXBroker
        return OKXBroker(api_key, api_secret, category, network, passphrase)
    raise RuntimeError(f"adapter per '{ex}' non implementato")
