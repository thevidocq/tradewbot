# TradewBot R1 "Cocomelon"

Piattaforma multi-exchange per il trading automatico di criptovalute.

- **Backend:** Python, Flask, SQLite
- **Frontend:** React in un solo file (`static/index.html`)
- **Exchange:** OKX (X-Perp EEA inclusi), Bitget, Bybit
- **Esecuzione:** Docker, un thread per bot

## Avvio

```bash
cp .env.example .env      # impostare SECRET_KEY e FERNET_KEY
sudo chown -R 10001 data  # il container gira come utente non root
docker compose up -d --build
```

L'app risponde su `127.0.0.1:5050`, da esporre tramite reverse proxy HTTPS.

## Struttura

| Percorso | Contenuto |
|---|---|
| `app.py`, `config.py`, `db.py` | avvio, configurazione, database |
| `blueprints/` | API |
| `engine/manager.py` | ciclo dei bot, aperture e chiusure |
| `engine/risk.py`, `engine/sizing.py` | limiti di rischio e dimensionamento |
| `engine/strategies/` | strategie e indicatori |
| `engine/exchange*.py` | collegamento agli exchange |
| `engine/magister.py` | regime di mercato |
| `engine/backtest.py` | backtest |

## Avvertenza

Il trading con leva può causare la perdita del capitale impiegato.
