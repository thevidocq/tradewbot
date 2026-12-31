"""v641 — ordini con esito incerto, chiusure parziali, kill switch, limiti di rischio, dati.

Motore, adapter OKX e database sono quelli veri; l'exchange e' simulato in memoria."""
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

print("T1 risposta persa sull'ordine di apertura")
def perdi_post(ex):
    def h(m, p, pa, bo):
        if m == "POST" and p.endswith("/trade/order"):
            ex.esegui(bo); return {"code": "http", "msg": "Read timed out", "data": None}
    return h
ex = Ex(); r, b = nuovo(1); ex.hook = perdi_post(ex)
check("ordine ritrovato con l'identificativo: apertura normale", apri(r, b, ex) is True)
check("una sola posizione, a registro e con stop nativo",
      riga(1, "BTCUSD") and abs(riga(1, "BTCUSD")["qty"] - pos(ex)) < 1e-9 and len(ex.algos) == 1, (riga(1, "BTCUSD"), pos(ex), ex.algos))
check("nessuna traccia in sospeso", q("SELECT COUNT(*) c FROM ordini_apertura", one=True)["c"] == 0)

print("T2 exchange muto anche in rilettura")
svuota(); ex = Ex(); r, b = nuovo(2); fn = perdi_post(ex)
ex.hook = lambda m, p, pa, bo: fn(m, p, pa, bo) or ({"code": "http", "msg": "timeout", "data": None} if m == "GET" and p.endswith("/trade/order") else None)
check("non dichiara aperto", apri(r, b, ex) is False)
check("traccia salvata e utente avvisato", q("SELECT COUNT(*) c FROM ordini_apertura", one=True)["c"] == 1 and any("non ha confermato" in n for n in note))
q0 = pos(ex)
check("al giro dopo NON manda un secondo ordine", apri(r, b, ex) is False and pos(ex) == q0, pos(ex))
ex.hook = None; r2 = M.BotRunner(2); r2.reconcile(b, broker(ex))          # come dopo un riavvio
p2 = riga(2, "BTCUSD")
check("tornato leggibile: posizione presa in carico", p2 and abs(p2["qty"] - q0) < 1e-9 and p2["stop_loss"] == 95.0, p2)
check("con stop nativo e un solo trade d'apertura", len(ex.algos) == 1 and len(trades(2)) == 1, (ex.algos, trades(2)))

print("T3 ordine mai arrivato e ordine rifiutato")
svuota(); ex = Ex(); r, b = nuovo(3)
ex.hook = lambda m, p, pa, bo: {"code": "http", "msg": "conn refused", "data": None} if m == "POST" and p.endswith("/trade/order") else None
try: apri(r, b, ex); e = ""
except RuntimeError as x: e = str(x)
check("mai arrivato: errore chiaro, nessuna traccia", "non arrivato" in e and q("SELECT COUNT(*) c FROM ordini_apertura", one=True)["c"] == 0, e)
ex.hook = lambda m, p, pa, bo: {"code": "1", "data": [{"sCode": "51000", "sMsg": "Parameter error"}]} if m == "POST" and p.endswith("/trade/order") else None
try: apri(r, b, ex); e = ""
except RuntimeError as x: e = str(x)
check("rifiuto vero: resta un rifiuto", "rifiutato" in e and pos(ex) == 0, e)

print("T4 chiusura riempita in parte")
svuota(); ex = Ex(); r, b = nuovo(4); ex.apri("BTCUSD", 10, 100, 110); posdb(4, "BTCUSD", 10.0, 100.0, 95.0); ex.parziale = 4
r.close_position(b, broker(ex), r.position("BTCUSD"), Signal("close", "uscita"), 110)
check("ritenta fino a chiudere tutto", pos(ex) == 0 and riga(4, "BTCUSD") is None, (pos(ex), riga(4, "BTCUSD")))
svuota(); ex = Ex(); ex.apri("BTCUSD", 10, 100, 110); posdb(4, "BTCUSD", 10.0, 100.0, 95.0)
n = {"n": 0}
def una(m, p, pa, bo):
    if m == "POST" and p.endswith("/trade/order"):
        n["n"] += 1; ex.parziale = 4
        if n["n"] > 1: return {"code": "1", "data": [{"sCode": "51000", "sMsg": "no liquidity"}]}
ex.hook = una; r.close_position(b, broker(ex), r.position("BTCUSD"), Signal("close", "uscita"), 110)
t = trades(4)[-1]
check("resta aperta la parte non chiusa", riga(4, "BTCUSD")["qty"] == 6.0 and pos(ex) == 6.0, riga(4, "BTCUSD"))
check("a registro solo i 4 chiusi", t["qty"] == 4 and abs(t["realized_pnl"] - 39.58) < 0.01, t)
check("stop nativo da rimettere sulla size nuova", "BTCUSD" in r._native_fail)
ex.hook = None; ex.parziale = None; ex.storico = False
r.close_position(b, broker(ex), r.position("BTCUSD"), Signal("close", "uscita"), 110)
tot = sum(x["realized_pnl"] or 0 for x in trades(4))
check("chiusa la seconda parte, il totale torna (98,95)", abs(tot - 98.95) < 0.01, tot)

print("T5 kill switch")
svuota(); ex = Ex(); r, b = nuovo(5); ex.apri("BTCUSD", 10, 100, 100); posdb(5, "BTCUSD", 10.0, 100.0, 95.0)
q("UPDATE bots SET status='killed' WHERE id=5", commit=True); viste = []
def ev(self, k, p): viste.append(1); return Signal("hold", "x", stop_loss=95.0, signals={})
gira(r, broker(ex), {"BTCUSD": 100.0}, giri=3, eval_=ev)
check("un bot fermato dal sistema gestisce ancora la posizione", len(viste) == 3, len(viste))
q("DELETE FROM positions", commit=True); r = M.BotRunner(5); viste.clear(); gira(r, broker(Ex()), {"BTCUSD": 100.0}, giri=3, eval_=ev)
check("senza posizioni si ferma subito", not viste)
r, b = nuovo(6); q("UPDATE risk_limits SET kill_switch=1", commit=True)
check("kill premuto durante i controlli: ordine non inviato", r._fermato_nel_frattempo(b, Signal("open_long", "x", signals={}), "BTCUSD") is True)
q("UPDATE risk_limits SET kill_switch=0", commit=True)
import app as A
from blueprints import bots as B
svuota(); ex = Ex(); ex.apri("BTCUSD", 10, 100, 100); ex.apri("ETHUSD", 5, 100, 100); posdb(5, "BTCUSD", 10.0, 100.0, 95.0); posdb(6, "ETHUSD", 5.0, 100.0, 95.0)
M.BotRunner.make_broker = lambda self, bt: broker(ex)
import engine.exchange as E; E.last_price = lambda *a, **k: 100.0
B.current_user_id = lambda: 1
M.BotManager.riprendi_gestione = lambda self, u=None: note.append("ripresa")
with A.app.test_request_context():
    j = B.kill_all.__wrapped__().get_json()
check("Kill all chiude le posizioni", j["ok"] and j["chiuse"] == 2 and not ex.pos, (j, ex.pos))
q("UPDATE risk_limits SET kill_switch=0", commit=True)
svuota(); ex = Ex(); ex.apri("BTCUSD", 10, 100, 100); posdb(5, "BTCUSD", 10.0, 100.0, 95.0)
ex.hook = lambda m, p, pa, bo: {"code": "1", "data": [{"sCode": "51000", "sMsg": "errore"}]} if m == "POST" and p.endswith("/trade/order") else None
with A.app.test_request_context():
    j = B.kill_all.__wrapped__().get_json()
check("se una non si chiude lo dice e la rimette in gestione", not j["ok"] and j["errori"][0]["symbol"] == "BTCUSD" and "ripresa" in note, j)
q("UPDATE risk_limits SET kill_switch=0", commit=True)

print("T6 stop nativo")
svuota(); ex = Ex(); r, b = nuovo(7); ex.apri("BTCUSD", 10, 100, 100); posdb(7, "BTCUSD", 10.0, 100.0, 95.0)
r._sync_stop_da_exchange(b, broker(ex), "BTCUSD")
check("stop sparito dall'exchange: segnato da rimettere", "BTCUSD" in getattr(r, "_native_fail", ()))
broker(ex).set_trading_stop("BTCUSD", 95.0, None, pos_side="long")
q("UPDATE positions SET stop_loss=109 WHERE bot_id=7", commit=True); r._native_fail = set(); r._sync_stop_da_exchange(b, broker(ex), "BTCUSD")
check("il trailing deciso non viene cancellato da quello vecchio", riga(7, "BTCUSD")["stop_loss"] == 109 and "BTCUSD" in r._native_fail, riga(7, "BTCUSD"))
ex.pos[MAP["BTCUSD"]["instId"]]["markPx"] = "90"; r._difendi_senza_candele(b, broker(ex), r.position("BTCUSD"))
check("candele inaffidabili e mark oltre lo stop: chiude", not ex.pos)

print("T7 rischio")
f = lambda mm: position_qty(500, 1000, 5, 100, 96, 100, 1.0, min_margin_pct=mm)
check("il margine minimo non supera 1,5 volte il rischio", f(60) * 4 <= 5 * 1.5 + 1e-6 and f(60) > f(0), (f(60), f(0)))
svuota(); ex = Ex(); r, b = nuovo(8)
for rif, px in ((100, 98), (100, 102)):
    s = Signal("open_long", "x", stop_loss=95.0, take_profit=110.0, signals={}, ref_price=float(rif))
    check(f"livelli portati a {px} prima della size", r._riancora(s, float(px), "BTCUSD") and abs(px - s.stop_loss - 5) < 1e-9 and abs(s.take_profit - px - 10) < 1e-9, s)
check("prezzo troppo lontano dal segnale: non apre", r._riancora(Signal("open_long", "x", stop_loss=95.0, signals={}, ref_price=100.0), 96.0, "BTCUSD") is False)
posdb(8, "ETHUSD", 28.0, 100.0, 95.0)
check("margine totale oltre il capitale: non apre", r._veto_capitale(b, Signal("open_long", "x", signals={}), "BTCUSD", 3.0, 100.0) is True)
check("dentro il capitale: passa", r._veto_capitale(b, Signal("open_long", "x", signals={}), "BTCUSD", 1.0, 100.0) is False)
svuota(); esiti = []
for i, sy in enumerate(("BTCUSD", "ETHUSD", "SOLUSD")):
    ex = Ex(); r, b = nuovo(20 + i); esiti.append(apri(r, b, ex, sy, "short", 105.0))
check("terza apertura nello stesso verso in 30 minuti: veto", esiti[:2] == [True, True] and "VETO" in str(esiti[2]), esiti)
r, b = nuovo(30); check("il verso opposto resta libero", apri(r, b, Ex(), "XRPUSD", "long") is True)

print("T8 perdita giornaliera")
svuota(); q("DELETE FROM daily_pnl", commit=True); q("UPDATE risk_limits SET max_daily_loss_pct=3", commit=True); q("DELETE FROM bots", commit=True)
nuovo(40); R.record_realized_pnl(1, -50, "mainnet_eea")
check("vale anche per mainnet_eea senza indicare la rete", R.check_daily_loss(1) is True)
q("UPDATE risk_limits SET kill_switch=0", commit=True); q("DELETE FROM daily_pnl", commit=True); q("UPDATE bots SET status='running'", commit=True)
posdb(40, "BTCUSD", 1.0, 100.0, 95.0); q("UPDATE positions SET real_upnl=-40, real_ts=?", (int(time.time()),), commit=True)
check("conta la perdita delle posizioni aperte", R.check_daily_loss(1, "mainnet_eea") is True)
q("UPDATE risk_limits SET kill_switch=0", commit=True); q("UPDATE positions SET real_upnl=-20", commit=True)
nuovo(41); q("UPDATE bots SET status='stopped', capital=50000 WHERE id=41", commit=True)
check("sotto soglia non scatta", R.check_daily_loss(1, "mainnet_eea") is False)
q("UPDATE positions SET real_upnl=-40", commit=True)
check("il capitale dei bot fermi non alza la soglia", R.check_daily_loss(1, "mainnet_eea") is True)

print("T9 candele e listino")
k = ("X", "15", "linear", False, "okx", "n"); m = 900000
W._buffers[k] = {"klines": [[i * m, 1, 1, 1, 1, 1] for i in range(10)], "updated": time.time(), "inst": ""}
W._merge(k, [[10 * m, 2, 2, 2, 2, 2]]); check("candela successiva: aggiunta", len(W._buffers[k]["klines"]) == 11)
W._merge(k, [[13 * m, 2, 2, 2, 2, 2]]); check("candele mancanti: buffer scartato", k not in W._buffers)
import importlib.util
sp = importlib.util.spec_from_file_location("okx_puro", X.__file__); P = importlib.util.module_from_spec(sp); sp.loader.exec_module(P)
buona = {"BTCUSD": {"instId": "I"}}; P._xperp_cache[("h", False)] = (time.time() - 4000, buona)
P._pub_get = lambda *a, **k: {"code": "50013", "data": []}
check("listino in errore: resta l'ultimo buono", P.xperp_map("h") == buona and time.time() - P._xperp_cache[("h", False)][0] > 3000)
P._xperp_cache.clear(); P.xperp_map("h"); n = []
P._pub_get = lambda *a, **k: n.append(1) or {"code": "50013", "data": []}
P.xperp_map("h"); check("nessuna raffica: errore ricordato per poco", not n)
P._xperp_cache[("h", False)] = (P._xperp_cache[("h", False)][0] - 21, {}); P.xperp_map("h"); check("dopo 20 secondi riprova", len(n) == 1)
print(f"\n{OKN[0]} OK, {OKN[1]} FAIL"); sys.exit(1 if OKN[1] else 0)
