"""v643 — PnL recuperato, capitale dopo le perdite, filtri senza dato, statistiche, accesso, backtest.

Motore, adapter OKX, API e database veri; exchange simulato in memoria."""
import json, os, sys, tempfile, time
os.environ.setdefault("SECRET_KEY", "test123456789")
os.environ.setdefault("FERNET_KEY", "A" * 43 + "=")
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db; db.init_db()
from db import q
import engine.exchange_okx as X, engine.manager as M, engine.risk as R, engine.ws_feed as W
import engine.notify as N
from engine.sizing import position_qty
from engine.strategies.base import Signal
X.time.sleep = lambda s: None
X._pub_get = lambda *a, **k: {"code": "0", "data": []}      # nessuna rete
note = []
N.notify_async = lambda uid, t, *a, **k: note.append(t)
OKN = [0, 0]
def check(nome, ok, extra=""):
    OKN[0 if ok else 1] += 1
    print(f"  {'OK  ' if ok else 'FAIL'} {nome}  {'' if ok else extra}")
def ent(b): return {"instId": f"{b}-USD_UM_XPERP-310328", "family": f"{b}-USD",
    "contract_val": 1.0, "qty_step": 0.01, "min_qty": 0.01, "tick_size": 0.01}
MAP = {f"{b}USD": ent(b) for b in ("BTC", "ETH", "SOL", "XRP")}
X.xperp_map = lambda base, demo=False: MAP
class Ex:
    def __init__(s):
        s.pos, s.algos, s.hist, s.orders, s.log = {}, [], [], {}, []
        s.n = 0; s.hook = None; s.cl = {}
    def apri(s, sym, qty, px, mark=None, eta=0):
        s.n += 1; i = MAP[sym]["instId"]
        s.pos[i] = {"instId": i, "instType": "FUTURES", "pos": str(qty), "posSide": "net", "avgPx": str(px),
            "markPx": str(mark or px), "cTime": str(int(time.time()*1000)-eta*1000), "posId": f"P{s.n}",
            "mgnMode": "isolated", "lever": "3", "upl": "0", "liqPx": "1"}
        return s.pos[i]
    def req(s, method, path, params=None, body=None):
        s.log.append((method, path, body))
        if s.hook:
            r = s.hook(method, path, params, body)
            if r is not None: return r
        ok = lambda d: {"code": "0", "data": d}
        if path.endswith("/account/positions"): return ok([dict(p) for p in s.pos.values()])
        if path.endswith("/positions-history"):
            return ok(sorted(s.hist, key=lambda r: -int(r["uTime"]))[:int(params["limit"])])
        if path.endswith("orders-algo-pending"):
            return ok([a for a in s.algos if a["ordType"] == params["ordType"]])
        if path.endswith("orders-algo-history"): return ok([])
        if path.endswith("/trade/order-algo"):
            s.n += 1; a = dict(body, algoId=f"A{s.n}", cTime=str(int(time.time()*1000)+s.n)); s.algos.append(a)
            return ok([{"algoId": a["algoId"], "sCode": "0"}])
        if path.endswith("cancel-algos"):
            ids = {b["algoId"] for b in body}; s.algos = [a for a in s.algos if a["algoId"] not in ids]; return ok([{"sCode": "0"}])
        if path.endswith("/account/config"): return ok([{"posMode": "net_mode", "acctLv": "2"}])
        if path.endswith("/account/balance"): return ok([{"totalEq": "10000", "details": [{"ccy": "USDC", "availBal": "10000", "availEq": "10000", "eq": "10000"}, {"ccy": "USD", "availBal": "10000", "availEq": "10000", "eq": "10000"}]}])
        if path.endswith("/trade/order") and method == "POST": return ok([s.esegui(body)])
        if path.endswith("/trade/order"):
            o = s.orders.get(params.get("ordId") or s.cl.get(params.get("clOrdId")))
            return ok([o]) if o else {"code": "51603", "msg": "Order does not exist", "data": []}
        if path.endswith("cancel-order"): return ok([{"sCode": "0"}])
        return ok([{}])
    parziale = None; storico = True; funding = 0.0
    def esegui(s, b):
        s.n += 1; oid = f"O{s.n}"; i = b["instId"]; sz = float(b["sz"]); d = 1 if b["side"] == "buy" else -1
        fill = min(sz, s.parziale) if s.parziale else sz
        p = s.pos.get(i); mk = float(p["markPx"]) if p else s.px
        if b.get("reduceOnly"):
            q0 = float(p["pos"]); r = q0 + d*fill
            if abs(r) < 1e-9: s.chiudi(i, mk)
            else: p["pos"] = str(r)
        elif p: 
            q0=float(p["pos"]); p["avgPx"]=str((q0*float(p["avgPx"])+d*fill*mk)/(q0+d*fill)); p["pos"]=str(q0+d*fill)
        else:
            sym = [k for k, v in MAP.items() if v["instId"] == i][0]; s.apri(sym, d*fill, mk)
        s.orders[oid] = {"ordId": oid, "accFillSz": str(fill), "avgPx": str(mk), "fee": str(-mk*fill*0.0005), "state": "filled"}
        s.cl[b.get("clOrdId")] = oid
        return {"ordId": oid, "sCode": "0"}
    px = 100.0
    def chiudi(s, i, px, tot=None):
        p = s.pos.pop(i); qn = float(tot or p["pos"]); e = float(p["avgPx"])
        fee = -(e+px)*abs(qn)*0.0005; g = (px-e)*qn
        rec = {"instId": i, "uTime": str(int(time.time()*1000)+1500), "cTime": p["cTime"], "posId": p["posId"], "pnl": str(g),
            "fee": str(fee), "fundingFee": str(s.funding), "realizedPnl": str(g+fee+s.funding), "closeAvgPx": str(px),
            "openAvgPx": str(e), "closeTotalPos": str(abs(qn)), "direction": "long" if qn > 0 else "short"}
        if s.storico: s.hist.append(rec)
        return rec
def broker(ex):
    b = X.OKXBroker("k", "s", "linear", network="mainnet_eea", passphrase="p")
    b._ws_ch_tried = True; b._ws_ch = None; b._request = ex.req
    b.last_price = lambda sym: float(ex.pos[MAP[sym]["instId"]]["markPx"]) if MAP[sym]["instId"] in ex.pos else ex.px
    return b
q("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'u','x',1)", commit=True)
q("INSERT INTO api_keys (id,user_id,label,key_enc,secret_enc,testnet,created_at) VALUES (1,1,'k','x','x',0,1)", commit=True)
q("UPDATE api_keys SET network='mainnet_eea', exchange='okx' WHERE id=1", commit=True)
def bot(i, strat="trend", sym="BTCUSD", auto=True, params=None, maxp=3):
    q("INSERT INTO bots (id,user_id,name,strategy,symbol,market,leverage,mode,api_key_id,capital,params_json,status,max_positions,sl_cooldown_hours,created_at) VALUES (?,1,?,?,?,'linear',3,'live',1,1000,?,'running',?,0,1)",
      (i, f"b{i}", strat, sym, json.dumps(params or {}), maxp), commit=True)
    q("UPDATE bots SET symbol_mode=? WHERE id=?", ("auto" if auto else "manual", i), commit=True)
    r = M.BotRunner(i); return r, r.bot()
def posdb(i, sym, qty, entry, sl, tp=None, side="long", eta=3600, tg=None):
    t = int(time.time()) - eta; tg = tg or f"tg{i}{sym}"
    q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,reason,paper,symbol,trade_group_id) VALUES (?,1,?,?,?,?,?,'open',0,?,?)",
      (i, t, "buy" if side == "long" else "sell", qty, entry, qty*entry*0.0005, sym, tg), commit=True)
    q("INSERT INTO positions (bot_id,user_id,side,qty,entry_price,stop_loss,take_profit,opened_at,updated_at,symbol,trade_group_id,pushed_sl) VALUES (?,1,?,?,?,?,?,?,?,?,?,?)",
      (i, side, qty, entry, sl, tp, t, t, sym, tg, sl), commit=True)
def riga(i, sym):
    r = q("SELECT side,qty,entry_price,stop_loss,take_profit FROM positions WHERE bot_id=? AND symbol=?", (i, sym), one=True); return dict(r) if r else None
def trades(i): return [dict(r) for r in q("SELECT side,qty,price,fee,realized_pnl,reason FROM trades WHERE bot_id=? ORDER BY id", (i,))]
def kl(px): return [[int(time.time()*1000)-60000*(300-k), px, px*1.001, px*0.999, px, 1.0] for k in range(300)]
def gira(r, b, prezzi, giri=1, eval_=None, tra=None):
    """Esegue il run() VERO per N giri."""
    r.make_broker = lambda bt: b
    M.fetch_klines = lambda s, *a, **k: kl(prezzi[s])
    M.scanner.top_symbols = lambda *a, **k: []
    c = {"n": 0}
    def dormi(s):
        c["n"] += 1
        if tra: tra(c["n"])
        if c["n"] >= giri: r.stop_event.set()
    r._dormi = dormi
    if eval_:
        S = M.REGISTRY[r.bot()["strategy"]]; old = S.evaluate; S.evaluate = eval_
        try: r.run()
        finally: S.evaluate = old
    else: r.run()

VETI = ("_veto_jev", "_veto_evento", "_veto_cancello", "_veto_contesto", "_veto_bussola_alt",
        "_veto_alt_surriscaldate", "_veto_adx_htf", "_veto_ingresso_tardivo")
def nuovo(i, **k):
    r, b = bot(i, **k)
    for v in VETI: setattr(r, v, lambda *a, **kw: False)
    return r, b
def apri(r, b, ex, sym="BTCUSD", lato="long", sl=95.0, px=100.0, **k):
    s = Signal("open_" + lato, "prova", stop_loss=sl, strength=1.0, signals={"price": px}, **k)
    try: return r.open_position(b, broker(ex), s, px, sym)
    except R.RiskVeto as v: return f"VETO {v}"
def pos(ex, sym="BTCUSD"): return float((ex.pos.get(MAP[sym]["instId"]) or {}).get("pos") or 0)
def svuota():
    q("DELETE FROM trades", commit=True); q("DELETE FROM positions", commit=True); note.clear()
    q("UPDATE bots SET status='stopped'", commit=True)
q("INSERT OR IGNORE INTO risk_limits (user_id, updated_at) VALUES (1,1)", commit=True)
q("UPDATE risk_limits SET max_position_pct=100, max_open_positions=8, max_leverage=5, max_daily_loss_pct=50", commit=True)

import random
import app as A
from blueprints import bots as B
from engine import pnl_audit as PA, magister as MG, cancello as CA, eventi as EV
from engine.backtest import run_backtest
from engine.walkforward import verdetto_oos
from engine import walkforward_full as WF, presets as PR
from engine.strategies import REGISTRY
from werkzeug.security import generate_password_hash
P0 = lambda i: q("SELECT * FROM positions WHERE bot_id=?", (i,), one=True)
app = A.app; app.config["SESSION_COOKIE_SECURE"] = False

print("T1 una scrittura fallita non blocca il database")
import threading
try: q("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'x','x',1)", commit=True)
except Exception: pass
esito = []
th = threading.Thread(target=lambda: esito.append(q("UPDATE users SET created_at=2 WHERE id=1", commit=True))); t0 = time.time(); th.start(); th.join()
check("un altro thread scrive subito", len(esito) == 1 and time.time() - t0 < 2, time.time() - t0)

print("T2 chiusura senza PnL completata dopo")
svuota(); ex = Ex(); r, b = nuovo(1); ex.apri("BTCUSD", 10, 100, 94, eta=3600); posdb(1, "BTCUSD", 10.0, 100.0, 95.0)
ex.storico = False; rec = ex.chiudi(MAP["BTCUSD"]["instId"], 94.0); r.reconcile(b, broker(ex))
t = trades(1)[-1]; check("storico in ritardo: chiusa senza PnL", t["realized_pnl"] is None and t["reason"].startswith("chiusa sull"), t)
check("non viene scambiata per un'apertura", r._e_nostra("BTCUSD") is False)
q("DELETE FROM daily_pnl", commit=True); PA.completa_chiusure(b, broker(ex), 1)
check("finche' manca il record non si inventa niente", trades(1)[-1]["realized_pnl"] is None)
ex.hist.append(rec); n = PA.completa_chiusure(b, broker(ex), 1); t = trades(1)[-1]
check("arrivato il record: PnL dell'exchange", n == 1 and abs(t["realized_pnl"] - float(rec["realizedPnl"])) < 1e-6, (n, t))
check("conta nella perdita di oggi, una volta sola", abs(R.daily_realized(1) - t["realized_pnl"]) < 1e-6 and PA.completa_chiusure(b, broker(ex), 1) == 0)

print("T3 capitale dopo le perdite")
svuota(); r, b = nuovo(2); b = dict(b, capital=1000.0, pnl_base=0)
f = lambda pnl: (q("DELETE FROM trades", commit=True), q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,realized_pnl,paper) VALUES (2,1,1,'sell',1,1,?,0)", (pnl,), commit=True), r.capitale_per_size(b))[-1]
check("perdite: la size scende", f(-300) == 700); check("guadagni: non sale da sola", f(300) == 1000)
b["pnl_base"] = -300; check("capitale riconfermato: si riparte da li'", f(-300) == 1000)
b2 = dict(b, pnl_base=0); f(-900); note.clear()
check("capitale quasi esaurito: non apre", apri(r, b2, Ex()) is False and "aperture sospese" in q("SELECT reason FROM decisions WHERE bot_id=2 ORDER BY id DESC LIMIT 1", one=True)["reason"])

print("T4 prezzo peggiorato durante i controlli")
svuota(); r, b = nuovo(3); ex = Ex(); ex.px = 101.5
check("1,5 contro su uno stop da 5: non apre", apri(r, b, ex) is False and not ex.pos)
ex = Ex(); ex.px = 99.0; check("prezzo migliorato: apre", apri(r, b, ex) is True)
check("seconda apertura sulla stessa moneta: nessun ordine", apri(r, b, ex) is False and pos(ex) > 0 and len(trades(3)) == 1)

print("T5 filtri accesi senza dato")
svuota(); q("INSERT OR IGNORE INTO user_settings (user_id) VALUES (1)", commit=True)
q("UPDATE user_settings SET magister_enabled=1, magister_cancello=1, magister_eventi=1 WHERE user_id=1", commit=True)
CA.leggi = lambda *a: {"cancello": None}; EV.leggi = lambda *a: {"eventi": [], "ts": 0}
V0 = M.BotRunner
r, b = V0(3), dict(b); s = Signal("open_long", "x", signals={})
check("cancello senza stato: rinvia e lo scrive", V0._veto_cancello(r, b, s, "BTCUSD") is True and "non disponibile" in q("SELECT reason FROM decisions ORDER BY id DESC LIMIT 1", one=True)["reason"])
check("meanrev non e' toccato dal cancello", V0._veto_cancello(r, dict(b, strategy="meanrev"), s, "BTCUSD") is False)
check("eventi senza calendario: passa ma lo scrive", V0._veto_evento(r, b, s, "BTCUSD") is False and "calendario non disponibile" in q("SELECT reason FROM decisions ORDER BY id DESC LIMIT 1", one=True)["reason"])
q("UPDATE user_settings SET magister_cancello=0", commit=True); check("cancello spento: non interviene", V0._veto_cancello(r, b, s, "BTCUSD") is False)
MG._macro_regime = lambda *a: ("unknown", {}); MG._state.clear(); check("Magister senza dati: lo dichiara", MG.run_for_user(1) is False and q("SELECT detail FROM magister_log ORDER BY id DESC LIMIT 1", one=True)["detail"].startswith("regime non classificabile"))

print("T6 accesso")
q("UPDATE users SET password_hash=?, role='user' WHERE id=1", (generate_password_hash("vecchia123"),), commit=True)
c1, c2 = app.test_client(), app.test_client(); ent = lambda c, p, **h: c.post("/api/auth/login", json={"username": "u", "password": p}, headers=h).status_code
check("due accessi", ent(c1, "vecchia123") == ent(c2, "vecchia123") == 200)
check("cambio password", c1.put("/api/auth/password", json={"current": "vecchia123", "new": "nuova12345"}).status_code == 200)
check("chi ha cambiato resta dentro, l'altra sessione cade", c1.get("/api/dashboard").status_code == 200 and c2.get("/api/dashboard").status_code == 401)
check("intestazione falsa: il blocco scatta lo stesso", [ent(app.test_client(), "no", **{"CF-Connecting-IP": f"9.9.9.{i}", "X-Real-IP": "8.8.8.8"}) for i in range(12)][-1] == 429)
q("UPDATE bots SET magister_paused=1 WHERE id=3", commit=True); c1.put("/api/settings", json={"magister_enabled": False})
check("Magister spento: i bot in pausa ripartono", q("SELECT magister_paused p FROM bots WHERE id=3", one=True)["p"] == 0)
check("il Magister si accende senza LLM", c1.put("/api/settings", json={"magister_enabled": True}).status_code == 200)

print("T7 statistiche: reale e paper separati, commissioni intere")
svuota(); q("DELETE FROM bots", commit=True); nuovo(1); nuovo(2); q("UPDATE bots SET mode='paper', api_key_id=NULL WHERE id=2", commit=True)
for bid, pnl in ((1, -10), (2, 100)):
    for i, (p, pn) in enumerate(((0, None), (1, pnl))):
        q("INSERT INTO trades (bot_id,user_id,ts,side,qty,price,fee,realized_pnl,paper,symbol,trade_group_id) VALUES (?,1,?,?,1,1,0.5,?,?,'X',?)", (bid, int(time.time()), "buy", pn, bid - 1, f"g{bid}"), commit=True)
s = c1.get("/api/statistics").get_json(); o = s["overall"]
check("il totale e' solo reale", o["net_pnl"] == -10 and s["comparto"] == "reale", o); check("commissioni di ingresso e uscita", o["fees"] == 1.0 and s["by_symbol"][0]["fees"] == 1.0, o)
check("il bot paper resta visibile da solo", next(x for x in s["per_bot"] if x["id"] == 2)["net_pnl"] == 100)
check("comparto a scelta", c1.get("/api/statistics?comparto=paper").get_json()["overall"]["net_pnl"] == 100)
d = c1.get("/api/dashboard").get_json(); check("dashboard: solo reale", d["total_pnl"] == -10 and d["daily_realized"] == -10 and d["comparto"] == "reale", d["total_pnl"])

print("T8 costi e preset")
st = REGISTRY["meanrev"]({"_fee_rate": 0.0005, "min_tp_fee_mult": 1.5}); check("il target copre commissioni e slittamento", st.tp_floor(100) >= 0.2 and not st.tp_covers_fee(100, 0.18)[0])
sw = REGISTRY["swing"].default_params; check("swing standard = valori di fabbrica", PR.axis_of_params("swing", dict(sw), sw) == "standard")

print("T9 backtest")
class Finta:
    interval = "60"; needs_klines = 20; default_params = {}; p = {}
    def __init__(s, p): s.p = dict(p)
    def evaluate(s, k, pos_):
        if pos_: return Signal("hold", "x", stop_loss=pos_["stop_loss"], signals={})
        return Signal("open_long", "x", stop_loss=k[-1][4] * .95, signals={}) if len(k) and k[-1][5] == 9 else Signal("hold", "x", signals={})
import engine.backtest as BT; BT.REGISTRY = {**REGISTRY, "finta": Finta}
k = [[i * 3600000, 100, 100, 100, 100, 9 if i == 30 else 1] for i in range(60)]; k[35][1:5] = [80, 80, 80, 80]
for x in k[36:]: x[1:5] = [80] * 4
bt = lambda **a: run_backtest("finta", {}, "X", klines=k, include_funding=False, apply_lot_rules=False, leverage=5, **a)
t = bt()["trades"][0]; check("candela aperta oltre lo stop: esce all'apertura", t["exit"] <= 80, t)
check("slittamento in ingresso", abs(t["entry"] - 100.05) < 1e-6, t)
q1, q2 = bt(max_position_pct=80)["trades"][0]["qty"], bt(max_position_pct=80, n_slot=2)["trades"][0]["qty"]
check("size identica al motore", abs(q1 - position_qty(1000, 1000, 5, 100.05, 95.05, 80, 1.0, fee_rate=BT.fee_rate_for("bybit", "linear"))) < 1e-3 and abs(q2 - q1 / 2) < 1e-3, (q1, q2))
random.seed(7); falsi = 0
for _ in range(400):
    w = [[random.gauss(0, 1) for _ in range(10)] for _ in range(6)]; tot = [sum(x) for x in w]
    falsi += verdetto_oos(tot, sum(w, []), sum(tot))[0] == "regge"
check("'Robusto' dal caso sotto il 5%", falsi / 400 < .05, falsi / 400)
check("campione piccolo: non giudica", verdetto_oos([5, 6], [1] * 50, 11)[0] == "scarso")
buoni = [random.gauss(.6, 1) for _ in range(60)]; check("un vantaggio vero viene riconosciuto", verdetto_oos([sum(buoni[i:i + 10]) for i in range(0, 60, 10)], buoni, sum(buoni))[0] == "regge")
print(f"\n{OKN[0]} OK, {OKN[1]} FAIL"); sys.exit(1 if OKN[1] else 0)
