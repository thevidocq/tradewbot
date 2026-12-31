"""v642 — trend a tenuta lunga: stop fisso, durata massima, solo acquisti."""
import os, sys, tempfile, time
os.environ.setdefault("SECRET_KEY", "test123456789"); os.environ.setdefault("FERNET_KEY", "A" * 43 + "=")
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db; db.init_db()
from engine.strategies import REGISTRY
from engine import presets as P
from engine.strategies import param_help
from engine.i18n_backend import PARAM_EN
from blueprints.bots import _validate_params, _validate_sl_vs_leva, _validate_param_combo
T = REGISTRY["trend"]; N = [0, 0]
def check(n, ok, d=""):
    N[0 if ok else 1] += 1; print(f"  {'OK  ' if ok else 'FAIL'} {n}  {'' if ok else d}")
def serie(finale, n=120, passo=900000, vol=5.0):
    t = int(time.time() * 1000) - (n - 1) * passo - 60000      # ultima candela in corso
    k = [[t + i * passo, 100, 100.4, 99.6, 100 + (0.1 if i % 2 else -0.1), 1.0] for i in range(n)]
    k[-2][1:] = [100, max(finale, 100) + .1, min(finale, 100) - .1, finale, vol]
    k[-1][1:] = [finale, finale + .05, finale - .05, finale, 1.0]
    return k
libero = dict(adx_min=0, htf_filter=0, use_macd=0, min_breakout_atr=0, max_breakout_atr=0)
pos = lambda lato="long", sl=95.0, ore=1: {"side": lato, "entry_price": 100.0, "stop_loss": sl, "opened_at": int(time.time() - ore * 3600)}

print("T1 spento di fabbrica: comportamento identico")
base = T(dict(libero))
check("tre parametri a zero", all(T.default_params[k] == 0 for k in ("sl_pct", "max_hold_hours", "long_only")))
r = base.evaluate(serie(101.2), None); r2 = base.evaluate(serie(98.8), None)
check("apre long e short", (r.action, r2.action) == ("open_long", "open_short"), (r, r2))
check("stop in ATR", abs((101.2 - r.stop_loss) - 2.5 * r.signals["atr"]) < .01, r)
check("il trailing lavora", base.evaluate(serie(110.0), pos()).stop_loss > 95)

print("T2 tenuta lunga")
s = T(dict(libero, sl_pct=5, max_hold_hours=168, long_only=1))
r = s.evaluate(serie(101.2), None)
check("stop al 5% dal prezzo", r.action == "open_long" and abs(r.stop_loss - 101.2 * .95) < 1e-6, r)
r = s.evaluate(serie(98.8), None); check("niente short", r.action == "hold" and "solo acquisti" in r.reason, r)
r = s.evaluate(serie(110.0), pos()); check("in guadagno lo stop non si muove", r.action == "hold" and r.stop_loss == 95.0, r)
r = s.evaluate(serie(94.9), pos()); check("stop raggiunto: chiude, riconosciuto come SL", r.action == "close" and r.reason.startswith("SL "), r)
check("167 ore: resta", s.evaluate(serie(103.0), pos(ore=167)).action == "hold")
r = s.evaluate(serie(103.0), pos(ore=168.1)); check("168 ore: chiude", r.action == "close" and "durata massima" in r.reason, r)
r = s.evaluate(serie(103.0), pos(sl=None)); check("stop mancante: ricalcolato dall'ingresso", r.stop_loss == 95.0, r)
c = T(dict(libero, sl_pct=5)); check("short con stop fisso", abs(c.evaluate(serie(98.8), None).stop_loss - 98.8 * 1.05) < 1e-6)
check("short: chiude sopra lo stop", c.evaluate(serie(105.2), pos("short", 105.0)).action == "close")
check("durata massima anche col trailing", T(dict(libero, max_hold_hours=10)).evaluate(serie(103.0), pos(ore=11)).action == "close")

print("T3 backtest: il tempo e' quello delle candele")
b = T(dict(libero, sl_pct=5, max_hold_hours=10, _closed_candles=True)); k = [[x[0] - 90 * 86400000] + x[1:] for x in serie(103.0)]
fine = k[-1][0] / 1000 + 900
check("9 ore: resta", b.evaluate(k, dict(pos(), opened_at=fine - 9 * 3600)).action == "hold")
check("10 ore: chiude", b.evaluate(k, dict(pos(), opened_at=fine - 10 * 3600)).action == "close")

print("T4 preset, validazione, documentazione")
p = next(x for x in P.presets_for("trend") if x["id"] == "tenuta"); pr = p["params"]
check("preset accettato dalla validazione a leva 5", not (_validate_params("trend", pr) or _validate_param_combo("trend", pr) or _validate_sl_vs_leva("trend", pr, 5, "linear")))
check("fuori dall'asse di rischio: il Magister non lo tocca", p["risk_axis"] is None and P.axis_of_params("trend", {**T.default_params, **pr}, T.default_params) is None, P.axis_of_params("trend", {**T.default_params, **pr}, T.default_params))
check("un bot trend esistente mantiene il suo asse", P.axis_of_params("trend", {"require_squeeze": 0}, T.default_params) == "standard")
h = param_help("trend"); check("descrizioni IT ed EN", all(k in h and h[k] in PARAM_EN for k in ("sl_pct", "max_hold_hours", "long_only")))
H = open("static/index.html", encoding="utf-8").read()
check("Help IT ed EN", "{h:'Tenuta lunga del trend'" in H and '"Tenuta lunga del trend": [' in H)
print(f"\n{N[0]} OK, {N[1]} FAIL"); sys.exit(1 if N[1] else 0)
