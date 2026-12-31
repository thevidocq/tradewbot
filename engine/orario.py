"""Il fuso e' quello dei riepiloghi (`engine.recap.FUSO`, con il paracadute per i sistemi
senza database dei fusi): il server ragiona in UTC, l'utente legge in ora italiana.
I log tecnici del server restano in UTC con il loro formato: non sono letti dall'utente."""
from datetime import datetime

FORMATO = "%d/%m/%Y, %H:%M:%S"


def completo(ts: float) -> str:
    from engine.recap import FUSO
    return datetime.fromtimestamp(float(ts), FUSO).strftime(FORMATO)
