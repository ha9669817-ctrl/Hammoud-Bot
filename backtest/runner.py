"""تشغيل بوت بايثون على محاكي الاختبار التاريخي داخل عملية منفصلة معزولة.

الاستعمال: python -I runner.py <job_dir>
يقرأ job.json (الإعدادات) و bot.py (الكود) و data.csv (شموع M1: time,open,high,low,close)، ويكتب progress.json ثم result.json.
العزل (بأفضل جهد): بيئة فارغة، حدود CPU/ذاكرة، قطع الشبكة والعمليات الفرعية، وزمن افتراضي بدل الساعة الحقيقية.
"""
import csv
import json
import logging
import os
import resource
import socket
import sys
import time as _time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from backtest import stats as S  # noqa: E402
from backtest.sim import Engine, Market, Obj, StopBacktest, TF_SEC  # noqa: E402

REAL_TIME, REAL_SLEEP = _time.time, _time.sleep


def load_csv(path):
    t, o, h, l, c = [], [], [], [], []
    with open(path, newline="", encoding="utf-8") as f:
        r = csv.reader(f)
        head = next(r)
        for row in r:
            if len(row) < 5:
                continue
            t.append(_ts(row[0])); o.append(float(row[1])); h.append(float(row[2])); l.append(float(row[3])); c.append(float(row[4]))
    order = sorted(range(len(t)), key=t.__getitem__)
    return Market([t[i] for i in order], [o[i] for i in order], [h[i] for i in order], [l[i] for i in order], [c[i] for i in order])


def _ts(v):
    v = v.strip()
    try:
        x = float(v)
        return x / 1000.0 if x > 1e11 else x
    except ValueError:
        from datetime import datetime, timezone
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def sandbox():
    def blocked(*a, **k):
        raise PermissionError("الشبكة والعمليات الفرعية محظورة في الاختبار التاريخي")
    for name in ("socket", "create_connection", "getaddrinfo", "gethostbyname"):
        setattr(socket, name, blocked)
    import subprocess
    subprocess.Popen = blocked
    os.system = blocked
    os.popen = blocked
    for fn in ("fork", "execv", "execve", "spawnv", "posix_spawn"):
        if hasattr(os, fn):
            setattr(os, fn, blocked)
    resource.setrlimit(resource.RLIMIT_CPU, (600, 600))
    resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
    resource.setrlimit(resource.RLIMIT_FSIZE, (50 << 20, 50 << 20))


def install_shim(eng):
    """وحدة tickerall مزيفة تعيد شموع المحاكي وتنفذ الأوامر عليه."""
    pkg, errs = types.ModuleType("tickerall"), types.ModuleType("tickerall.errors")

    class TickerallError(Exception):
        pass

    class TickerallAuthError(TickerallError):
        pass

    class TickerallServiceUnavailableError(TickerallError):
        pass

    for n, c in (("TickerallError", TickerallError), ("TickerallAuthError", TickerallAuthError),
                 ("TickerallServiceUnavailableError", TickerallServiceUnavailableError)):
        setattr(errs, n, c)
        setattr(pkg, n, c)

    class Sessions:
        def start(self, **kw):
            return Obj(account_id="BT-1", accountId="BT-1", status="connected")

        def keep_alive(self, **kw):
            return Obj(ok=True)

    class Accounts:
        def get(self, account_id=None, **kw):
            return eng.account_view()

    class Candles:
        def get(self, account_id=None, symbol=None, count=100, timeframe="M1", **kw):
            if symbol:
                eng.symbol = symbol
            return eng.candles(str(timeframe).upper(), int(count))

    class Orders:
        def place(self, account_id=None, type="market", symbol=None, side="buy", volume=0.01, stop_loss=None, take_profit=None,
                  comment="", **kw):
            return eng.place(side, volume, stop_loss, take_profit, comment, symbol)

    class Positions:
        def close(self, account_id=None, ticket=None, **kw):
            return eng.close(ticket)

        def modify(self, account_id=None, ticket=None, stop_loss=None, take_profit=None, **kw):
            return eng.modify(ticket, stop_loss, take_profit)

        def list(self, account_id=None, **kw):
            return eng.positions_view()

    class Tickerall:
        def __init__(self, *a, **kw):
            self.sessions, self.accounts, self.candles = Sessions(), Accounts(), Candles()
            self.orders, self.positions = Orders(), Positions()

    pkg.Tickerall = Tickerall
    pkg.errors = errs
    sys.modules["tickerall"], sys.modules["tickerall.errors"] = pkg, errs


class Prog:
    def __init__(self, job, eng):
        self.job, self.eng, self.last, self.logs = job, eng, 0.0, []

    def tick(self, force=False):
        nowr = REAL_TIME()
        if not force and nowr - self.last < 0.4:
            return
        self.last = nowr
        e = self.eng
        frac = (e.now - e.t0) / max(1.0, e.t_end - e.t0)
        d = {"state": "running", "progress": round(min(1.0, frac), 4), "trades": len(e.closed), "balance": round(e.balance, 2),
             "equity": round(e.equity(), 2), "open": len(e.positions), "logs": self.logs[-80:],
             "curve": S.downsample([(x[0], x[2]) for x in e.equity_curve], 120)}
        tmp = self.job / "progress.json.tmp"
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, self.job / "progress.json")


class PrintToLog:
    """يحوّل print() في كود البوت إلى سجل الاختبار بدل stdout."""

    def __init__(self, prog):
        self.prog, self.buf = prog, ""

    def write(self, text):
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                logging.getLogger("print").info(line.strip())
        return len(text)

    def flush(self):
        pass


class LogH(logging.Handler):
    def __init__(self, prog):
        super().__init__()
        self.prog = prog

    def emit(self, rec):
        from datetime import datetime, timezone
        ts = datetime.fromtimestamp(self.prog.eng.now, timezone.utc).strftime("%m-%d %H:%M:%S")
        self.prog.logs.append(f"{ts}  {rec.levelname[0]}  {rec.getMessage()}"[:300])
        if len(self.prog.logs) > 1500:
            del self.prog.logs[:500]


def main(job):
    cfg = json.loads((job / "job.json").read_text(encoding="utf-8"))
    code = (job / "bot.py").read_text(encoding="utf-8")
    mk = load_csv(job / "data.csv")
    warm = min(int(cfg.get("warmup_bars", 15000)), mk.n // 2)
    eng = Engine(mk, warm, cfg.get("account_type", "usd"), float(cfg.get("balance", 1000)), float(cfg.get("spread", 0.3)),
                 float(cfg.get("contract", 100)), cfg.get("symbol", "XAUUSD"), float(cfg.get("point", 0.01)),
                 float(cfg.get("min_lot", 0.01)), float(cfg.get("lot_step", 0.01)), leverage=float(cfg.get("leverage", 500)))
    prog = Prog(job, eng)
    root = logging.getLogger()
    root.addHandler(LogH(prog))
    root.setLevel(logging.INFO)
    sys.stdout = sys.stderr = PrintToLog(prog)
    install_shim(eng)
    time_mod = _time
    time_mod.time = lambda: eng.now
    time_mod.monotonic = lambda: eng.now

    def vsleep(s=0):
        eng.advance(float(s))
        prog.tick()
    time_mod.sleep = vsleep
    root.info("بدأ الاختبار: %d شمعة M1، تسخين %d، حساب %s، رصيد %s", mk.n, warm, "سنتي" if eng.cent else "دولاري", cfg.get("balance"))
    err = None
    sandbox()
    try:
        ns = {"__name__": "__main__", "__file__": "bot.py"}
        exec(compile(code, "bot.py", "exec"), ns)
    except StopBacktest:
        pass
    except SystemExit:
        pass
    except BaseException as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        root.error("توقف الكود بخطأ: %s", err)
    eng.close_all("end")
    eng._record(force=True)
    ch = S.downsample([(x[0], x[2]) for x in eng.equity_curve], 1200)
    bal = S.downsample([(x[0], x[1]) for x in eng.equity_curve], 1200)
    m5 = mk.frame("M5")
    pad = max(3600.0, (eng.now - eng.t0) * 0.03)
    idx = [i for i in range(len(m5["ts"])) if eng.t0 - pad <= m5["ts"][i] <= eng.now + pad]
    ps = S.downsample(idx, 700)
    price = [[float(m5["ts"][i]), float(m5["o"][i]), float(m5["h"][i]), float(m5["l"][i]), float(m5["c"][i])] for i in ps]
    trades = [dict(t, open_t=round(t["open_t"]), close_t=round(t["close_t"])) for t in eng.closed][-3000:]
    res = {"state": "done", "error": err, "stats": S.compute(eng), "equity": ch, "balance": bal, "price": price, "trades": trades,
           "logs": prog.logs[-400:], "t0": eng.t0, "t1": eng.now, "cfg": {k: cfg.get(k) for k in ("account_type", "balance", "spread", "symbol", "contract")}}
    (job / "result.json").write_text(json.dumps(res), encoding="utf-8")
    prog.tick(force=True)


if __name__ == "__main__":
    jd = Path(sys.argv[1])
    try:
        main(jd)
    except BaseException as e:  # noqa: BLE001
        (jd / "result.json").write_text(json.dumps({"state": "error", "error": f"{type(e).__name__}: {e}"}), encoding="utf-8")
