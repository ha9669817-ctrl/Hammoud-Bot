import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backtest.sim import Engine, Market, StopBacktest  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BOT = '''
import time
from tickerall import Tickerall
api = Tickerall(api_key="x")
acc = api.sessions.start(broker="mt5", server="s", account=1, password="x").account_id
done = False
while True:
    st = api.accounts.get(acc)
    px = api.candles.get(account_id=acc, symbol="XAUUSD", count=5, timeframe="M5")[-1].close
    if not done and not st.positions:
        api.orders.place(account_id=acc, type="market", symbol="XAUUSD", side="BUY", volume=0.01, stop_loss=px-5, take_profit=px+2)
        done = True
    time.sleep(10)
'''


def market(n=400, step=0.02, start=2000.0):
    t = 1_700_000_000 + np.arange(n) * 60
    c = start + np.arange(n) * step
    o = np.r_[c[0], c[:-1]]
    return Market(t, o, np.maximum(o, c) + 0.01, np.minimum(o, c) - 0.01, c)


def test_tp_hit_profit_usd_vs_cent():
    res = {}
    for kind in ("usd", "cent"):
        e = Engine(market(), 50, kind, 1000.0, spread=0.0)
        e.place("buy", 0.01, sl=1990.0, tp=e.bid_ask()[1] + 1.0)
        with pytest.raises(StopBacktest):
            while True:
                e.advance(10)
        res[kind] = e.closed[0]["profit"]
        assert e.closed[0]["reason"] == "tp"
    assert res["usd"] == pytest.approx(1.0, abs=0.05)          # 0.01 لوت × 100 أونصة × 1$
    assert res["cent"] == pytest.approx(res["usd"] * 100, rel=1e-6)


def test_sl_first_and_margin_rejection_and_stopout():
    t = 1_700_000_000 + np.arange(200) * 60
    c = np.r_[np.full(100, 2000.0), np.linspace(2000.0, 1900.0, 100)]
    m = Market(t, np.r_[c[0], c[:-1]], c + 0.01, c - 0.01, c)
    e = Engine(m, 50, "usd", 100.0, spread=0.0, leverage=100)
    with pytest.raises(ValueError, match="NO_MONEY"):
        e.place("buy", 1.0)                                   # يلزم 2000$ هامش
    e.place("buy", 0.05, sl=None, tp=None)                    # هامش 100$ = كل الرصيد، ثم هبوط حاد
    with pytest.raises(StopBacktest):
        while True:
            e.advance(30)
    assert e.blown and e.closed[-1]["reason"] == "stopout"


def test_candles_are_causal_and_forming_last():
    e = Engine(market(), 100, "usd", 1000.0, spread=0.0)
    e.advance(125)                                            # دقيقتان وخمس ثوانٍ بعد البداية
    cs = e.candles("M5", 10)
    assert len(cs) == 10 and cs[-1].time <= e.now
    assert cs[-1].close == pytest.approx(e.mid_at(e.now))
    assert all(c.time < cs[-1].time for c in cs[:-1])
    assert cs[-1].high <= market().h[100:110].max() + 1e-9      # لا نرى المستقبل


def _job(tmp_path, code, balance=1000, kind="usd", warm=200):
    m = market(1200, 0.05)
    with open(tmp_path / "data.csv", "w") as f:
        f.write("time,open,high,low,close\n")
        for i in range(m.n):
            f.write(f"{m.t[i]},{m.o[i]},{m.h[i]},{m.l[i]},{m.c[i]}\n")
    (tmp_path / "bot.py").write_text(code, encoding="utf-8")
    (tmp_path / "job.json").write_text(json.dumps({"account_type": kind, "balance": balance, "spread": 0.1, "warmup_bars": warm}))
    p = subprocess.run([sys.executable, "-I", str(ROOT / "backtest" / "runner.py"), str(tmp_path)], capture_output=True, text=True, timeout=120)
    return json.loads((tmp_path / "result.json").read_text(encoding="utf-8")), p


def test_runner_runs_tickerall_style_bot_and_reports_stats(tmp_path):
    r, p = _job(tmp_path, BOT)
    assert r["state"] == "done" and r["error"] is None, p.stderr
    s = r["stats"]
    assert s["trades"] == 1 and s["wins"] == 1 and s["win_rate"] == 100.0
    assert s["net"] > 0 and r["trades"][0]["reason"] == "tp"
    assert len(r["equity"]) >= 2 and r["price"]


def test_runner_blocks_network_and_reports_code_error(tmp_path):
    r, p = _job(tmp_path, "import socket\nsocket.create_connection(('example.com', 80))\n")
    assert r["state"] == "done" and "PermissionError" in (r["error"] or "")
    r2, _ = _job(tmp_path, "raise ValueError('boom')\n")
    assert "ValueError: boom" in r2["error"]


def test_app_endpoint_validates_and_runs_end_to_end(tmp_path, monkeypatch):
    import importlib
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    sys.modules.pop("app", None)
    app = importlib.import_module("app")
    c = app.app.test_client()
    H = {"X-Admin-Password": "pw"}
    assert c.post("/api/backtest/run", json={"code": BOT}).status_code == 401
    assert "MQL5" in c.post("/api/backtest/run", json={"code": "void OnTick(){}\n#property copyright 'x'"}, headers=H).get_json()["error"]
    assert "صياغة" in c.post("/api/backtest/run", json={"code": "def x(:"}, headers=H).get_json()["error"]
    assert c.get("/backtest").status_code == 200
    m = market(1200, 0.05)
    csv = "time,open,high,low,close\n" + "\n".join(f"{m.t[i]},{m.o[i]},{m.h[i]},{m.l[i]},{m.c[i]}" for i in range(m.n))
    r = c.post("/api/backtest/run", json={"code": BOT, "csv": csv, "balance": 500, "account_type": "cent", "warmup_bars": 200}, headers=H)
    assert r.status_code == 200
    jid = r.get_json()["id"]
    for _ in range(100):
        d = c.get(f"/api/backtest/{jid}", headers=H).get_json()
        if d["state"] in ("done", "error"):
            break
        time.sleep(0.3)
    assert d["state"] == "done" and d["stats"]["currency"] == "USC" and d["stats"]["trades"] == 1
    assert c.get(f"/api/backtest/{jid}").status_code == 401
    assert any(j["id"] == jid for j in c.get("/api/backtest/history", headers=H).get_json()["jobs"])


def test_position_symbol_follows_bot_symbol_and_history_timeframes_extended():
    import history
    from backtest.runner import install_shim
    e = Engine(market(), 50, "usd", 1000.0, spread=0.0, symbol="XAUUSD")
    install_shim(e)
    import tickerall
    api = tickerall.Tickerall(api_key="x")
    api.candles.get(account_id="BT-1", symbol="XAUUSD.c", count=3, timeframe="M1")
    api.orders.place(account_id="BT-1", type="market", symbol="XAUUSD.c", side="BUY", volume=0.01)
    assert [p.symbol for p in api.accounts.get("BT-1").positions] == ["XAUUSD.c"]
    assert {"1m", "30m", "4h"} <= set(history.HIST_TF)
