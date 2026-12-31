#!/usr/bin/env python3
"""Reset password da riga di comando (dentro il container o sul host col venv).
Uso: python3 reset_password.py <username> <nuova_password>
"""
import os
import sys
import sqlite3
from werkzeug.security import generate_password_hash

if len(sys.argv) != 3:
    sys.exit("Uso: python3 reset_password.py <username> <nuova_password>")
username, newpass = sys.argv[1], sys.argv[2]
if len(newpass) < 8:
    sys.exit("La password deve avere almeno 8 caratteri")
db = os.environ.get("DB_PATH", "/app/data/cryptobot.db")
conn = sqlite3.connect(db)
cur = conn.execute("UPDATE users SET password_hash=? WHERE username=?",
                   (generate_password_hash(newpass), username))
conn.commit()
if cur.rowcount == 0:
    sys.exit(f"Utente '{username}' non trovato in {db}")
print(f"Password di '{username}' aggiornata.")
