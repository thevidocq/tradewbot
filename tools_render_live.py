"""Uso: python3 tools_render_live.py static/index.html
Stampa una riga JSON per lingua (it, en) con l'esito di tools_render_check.js."""
import os, sys, json, time, socket, tempfile, threading, subprocess

os.environ["DB_PATH"] = tempfile.mktemp(suffix="_render.db")
os.environ.setdefault("SECRET_KEY", "prova-render")
from cryptography.fernet import Fernet
os.environ.setdefault("FERNET_KEY", Fernet.generate_key().decode())
import logging
logging.disable(logging.CRITICAL)
import db
db.init_db()
from db import q
from werkzeug.security import generate_password_hash
q("INSERT INTO users (id, username, password_hash, created_at) VALUES (7,'prova',?,0)",
  (generate_password_hash("Prova!2026x"),), commit=True)
q("INSERT INTO user_settings (user_id, onboarding_done) VALUES (7, 1)", commit=True) \
    if "onboarding_done" in [r["name"] for r in q("PRAGMA table_info(user_settings)")] else \
    q("INSERT INTO user_settings (user_id) VALUES (7)", commit=True)
q("INSERT INTO bots (id,user_id,name,strategy,symbol,market,created_at,status,capital,leverage) "
  "VALUES (70,7,'rot-prova','rotation','AUTO','linear',0,'stopped',100,5)", commit=True)
from app import app
from werkzeug.serving import make_server
s = socket.socket(); s.bind(("127.0.0.1", 0)); porta = s.getsockname()[1]; s.close()
srv = make_server("127.0.0.1", porta, app, threaded=True)
threading.Thread(target=srv.serve_forever, daemon=True).start()
time.sleep(0.5)
import urllib.request
def login():
    req = urllib.request.Request(f"http://127.0.0.1:{porta}/api/auth/login",
                                 data=json.dumps({"username": "prova", "password": "Prova!2026x"}).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    r = urllib.request.urlopen(req, timeout=10)
    return "; ".join(c.split(";")[0] for c in r.headers.get_all("Set-Cookie") or [])
cookie = login()
for lingua in ("it", "en"):
    q("UPDATE user_settings SET lang=? WHERE user_id=7", (lingua,), commit=True)
    env = dict(os.environ, BASE_URL=f"http://127.0.0.1:{porta}", COOKIE=cookie,
               ATTESA_MS=os.environ.get("ATTESA_MS", "6000"))
    r = subprocess.run(["node", "tools_render_check.js", sys.argv[1], lingua], env=env,
                       capture_output=True, text=True, timeout=120)
    riga = (r.stdout.strip().splitlines() or ["{}"])[-1]
    print(riga)
srv.shutdown()
