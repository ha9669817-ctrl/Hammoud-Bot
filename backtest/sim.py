"""محاكي سوق للاختبار التاريخي: يعيد شموع M1 بزمن افتراضي ويحاكي الصفقات والوقف والهدف وحسابين (دولاري/سنتي).

الزمن افتراضي: time.sleep(x) في البوت يقدّم الساعة x ثانية والسوق يتحرك معها، فيعمل كود البوت كما هو.
مسار السعر داخل شمعة الدقيقة: open ← (low ثم high للشمعة الصاعدة، وعكسه للهابطة) ← close.
عند لمس الوقف والهدف في نفس الفاصل يُفترض أن الوقف أولاً (تقدير متحفظ).
"""
import bisect

import numpy as np

TF_SEC = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}


class StopBacktest(BaseException):
    """تُرفع لإنهاء تشغيل البوت؛ ترث BaseException حتى لا يبتلعها `except Exception` داخل البوت."""


class Obj:
    """كائن بخصائص ومفاتيح معاً (البوتات تقرأ getattr أو ['key'] أو .get)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)

    def __getitem__(self, k):
        return self.__dict__[k]

    def get(self, k, default=None):
        return self.__dict__.get(k, default)

    def __contains__(self, k):
        return k in self.__dict__

    def keys(self):
        return self.__dict__.keys()

    def __iter__(self):
        return iter(self.__dict__)


class Market:
    def __init__(self, t, o, h, l, c):
        self.t, self.o, self.h, self.l, self.c = (np.asarray(x, dtype=float) for x in (t, o, h, l, c))
        self.n = len(self.t)
        self._frames = {}

    def frame(self, tf):
        """تجميع M1 إلى فريم أكبر: (start_ts, o, h, l, c, first_idx, last_idx) لكل شمعة."""
        if tf in self._frames:
            return self._frames[tf]
        sec = TF_SEC[tf]
        gid = (self.t // sec).astype(np.int64)
        edges = np.flatnonzero(np.diff(gid)) + 1
        starts = np.concatenate(([0], edges))
        ends = np.concatenate((edges, [self.n])) - 1
        fr = {
            "ts": gid[starts] * sec,
            "o": self.o[starts],
            "h": np.maximum.reduceat(self.h, starts),
            "l": np.minimum.reduceat(self.l, starts),
            "c": self.c[ends],
            "first": starts, "last": ends,
        }
        self._frames[tf] = fr
        return fr


def path_points(o, h, l, c):
    return (o, l, h, c) if c >= o else (o, h, l, c)


class Engine:
    def __init__(self, market, start_idx, account_type="usd", balance=1000.0, spread=0.30, contract=100.0,
                 symbol="XAUUSD", point=0.01, min_lot=0.01, lot_step=0.01, max_lot=100.0, leverage=500.0):
        self.m = market
        self.k0 = start_idx
        self.t0 = float(market.t[start_idx])
        self.t_end = float(market.t[-1]) + 60.0
        self.now = self.t0
        self.cent = account_type == "cent"
        self.mult = 100.0 if self.cent else 1.0
        self.balance = float(balance)
        self.start_balance = float(balance)
        self.spread, self.contract, self.symbol, self.point = spread, contract, symbol, point
        self.min_lot, self.lot_step, self.max_lot = min_lot, lot_step, max_lot
        self.positions = []
        self.closed = []
        self.equity_curve = []
        self._next_ticket = 1000
        self._last_rec = -1e18
        self.peak_eq = self.balance
        self.max_dd_abs = 0.0
        self.max_dd_pct = 0.0
        self.blown = False
        self.log = []
        self.leverage = max(1.0, float(leverage))
        self._objs = {}
        self._k = 0

    # ---------- السعر ----------
    def _bar_index(self, t):
        k = self._k
        tt = self.m.t
        if tt[k] <= t and (k + 1 >= self.m.n or t < tt[k + 1]):
            return k
        k = min(self.m.n - 1, max(0, bisect.bisect_right(tt, t) - 1))
        if t >= self.now:
            self._k = k
        return k

    def mid_at(self, t):
        k = self._bar_index(t)
        pts = path_points(self.m.o[k], self.m.h[k], self.m.l[k], self.m.c[k])
        f = min(0.999999, max(0.0, (t - self.m.t[k]) / 60.0)) * 3
        seg = int(f)
        a, b = pts[seg], pts[seg + 1]
        return a + (b - a) * (f - seg)

    def bid_ask(self):
        mid = self.mid_at(self.now)
        return mid - self.spread / 2, mid + self.spread / 2

    def _extremes(self, t_from, t_to):
        """أدنى وأعلى سعر وسطي بين زمنين: من المسار داخل كل شمعة."""
        lo = hi = self.mid_at(t_from)
        k0, k1 = self._bar_index(t_from), self._bar_index(t_to)
        for k in range(k0, k1 + 1):
            pts = path_points(self.m.o[k], self.m.h[k], self.m.l[k], self.m.c[k])
            for j, p in enumerate(pts):
                tp = self.m.t[k] + 20.0 * j
                if t_from <= tp <= t_to:
                    lo, hi = min(lo, p), max(hi, p)
        e = self.mid_at(t_to)
        return min(lo, e), max(hi, e)

    # ---------- الزمن ----------
    def advance(self, dt):
        if self.blown or self.now >= self.t_end - 1:
            raise StopBacktest()
        new = min(self.now + max(dt, 0.0), self.t_end - 1)
        lo, hi = self._extremes(self.now, new)
        self.now = new
        half = self.spread / 2
        for p in list(self.positions):
            if p["side"] == "buy":
                bid_lo, bid_hi = lo - half, hi - half
                if p["sl"] and bid_lo <= p["sl"]:
                    self._close(p, p["sl"], "sl")
                elif p["tp"] and bid_hi >= p["tp"]:
                    self._close(p, p["tp"], "tp")
            else:
                ask_lo, ask_hi = lo + half, hi + half
                if p["sl"] and ask_hi >= p["sl"]:
                    self._close(p, p["sl"], "sl")
                elif p["tp"] and ask_lo <= p["tp"]:
                    self._close(p, p["tp"], "tp")
        self._record()
        if self.now >= self.t_end - 1:
            raise StopBacktest()

    # ---------- الحساب ----------
    def _pl(self, p, px):
        d = (px - p["entry"]) if p["side"] == "buy" else (p["entry"] - px)
        return d * self.contract * p["volume"] * self.mult

    def floating(self):
        bid, ask = self.bid_ask()
        return sum(self._pl(p, bid if p["side"] == "buy" else ask) for p in self.positions)

    def equity(self):
        return self.balance + self.floating()

    def margin_used(self):
        """الهامش المستخدم بعملة الحساب: حجم العقد × السعر ÷ الرافعة (×100 في الحساب السنتي)."""
        mid = self.mid_at(self.now)
        return sum(p["volume"] * self.contract * mid / self.leverage for p in self.positions) * self.mult

    def _record(self, force=False):
        eq = self.equity()
        self.peak_eq = max(self.peak_eq, eq)
        dd = self.peak_eq - eq
        if dd > self.max_dd_abs:
            self.max_dd_abs = dd
        if self.peak_eq > 0:
            self.max_dd_pct = max(self.max_dd_pct, dd / self.peak_eq * 100.0)
        if force or self.now - self._last_rec >= 60.0:
            self._last_rec = self.now
            self.equity_curve.append((self.now, round(self.balance, 4), round(eq, 4)))
        mu = self.margin_used() if self.positions else 0.0
        if self.positions and not self.blown and (eq <= 0 or eq < 0.2 * mu):          # Stop Out عند هامش 20%
            for p in list(self.positions):
                bid, ask = self.bid_ask()
                self._close(p, bid if p["side"] == "buy" else ask, "stopout")
            self.blown = True

    def positions_view(self):
        bid, ask = self.bid_ask()
        out = []
        for p in self.positions:
            px = bid if p["side"] == "buy" else ask
            out.append(Obj(ticket=p["ticket"], id=p["ticket"], symbol=p.get("symbol", self.symbol), side=p["side"], type=p["side"],
                           volume=p["volume"], entry_price=p["entry"], open_price=p["entry"], price_open=p["entry"],
                           stop_loss=p["sl"] or 0.0, take_profit=p["tp"] or 0.0, sl=p["sl"] or 0.0, tp=p["tp"] or 0.0,
                           profit=self._pl(p, px), current_price=px, comment=p.get("comment", "")))
        return out

    def account_view(self):
        eq = self.equity()
        info = Obj(balance=self.balance, equity=eq, margin=self.margin_used(), free_margin=eq - self.margin_used(), currency="USC" if self.cent else "USD")
        return Obj(account=info, info=info, balance=self.balance, equity=eq, positions=self.positions_view())

    # ---------- الأوامر ----------
    def place(self, side, volume, sl=None, tp=None, comment="", symbol=None):
        if symbol:
            self.symbol = symbol
        side = str(side).lower()
        if side not in ("buy", "sell"):
            raise ValueError(f"اتجاه غير معروف: {side}")
        volume = float(volume)
        if volume < self.min_lot - 1e-12 or volume > self.max_lot + 1e-12:
            raise ValueError(f"حجم غير صالح {volume}")
        volume = round(round(volume / self.lot_step) * self.lot_step, 8)
        bid, ask = self.bid_ask()
        px = ask if side == "buy" else bid
        sl, tp = (float(sl) if sl else None), (float(tp) if tp else None)
        if side == "buy" and ((sl and sl >= px) or (tp and tp <= px)) or side == "sell" and ((sl and sl <= px) or (tp and tp >= px)):
            raise ValueError("وقف/هدف في جهة خاطئة (Invalid stops)")
        need = volume * self.contract * px / self.leverage * self.mult
        if self.equity() - self.margin_used() < need:
            raise ValueError(f"NO_MONEY: الهامش لا يكفي (يلزم {need:.2f}، متاح {self.equity() - self.margin_used():.2f})")
        self._next_ticket += 1
        p = dict(ticket=self._next_ticket, symbol=self.symbol, side=side, volume=volume, entry=px, sl=sl, tp=tp, open_t=self.now, comment=comment)
        self.positions.append(p)
        return Obj(ticket=p["ticket"], order_id=p["ticket"], id=p["ticket"], status="filled", price=px)

    def modify(self, ticket, sl=None, tp=None):
        p = self._find(ticket)
        bid, ask = self.bid_ask()
        px = bid if p["side"] == "buy" else ask
        if sl:
            if (p["side"] == "buy" and sl >= px) or (p["side"] == "sell" and sl <= px):
                raise ValueError("وقف في جهة خاطئة (Invalid stops)")
            p["sl"] = float(sl)
        if tp:
            p["tp"] = float(tp)
        return Obj(ok=True)

    def close(self, ticket):
        p = self._find(ticket)
        bid, ask = self.bid_ask()
        self._close(p, bid if p["side"] == "buy" else ask, "manual")
        return Obj(ok=True)

    def close_all(self, reason="end"):
        for p in list(self.positions):
            bid, ask = self.bid_ask()
            self._close(p, bid if p["side"] == "buy" else ask, reason)

    def _find(self, ticket):
        for p in self.positions:
            if str(p["ticket"]) == str(ticket):
                return p
        raise ValueError(f"الصفقة {ticket} غير موجودة")

    def _close(self, p, px, reason):
        profit = self._pl(p, px)
        self.balance += profit
        self.positions.remove(p)
        self.closed.append(dict(ticket=p["ticket"], side=p["side"], volume=p["volume"], open_t=p["open_t"], close_t=self.now,
                                entry=p["entry"], exit=px, sl=p["sl"], tp=p["tp"], profit=profit, reason=reason))

    # ---------- الشموع ----------
    def _objs_for(self, tf):
        if tf not in self._objs:
            fr = self.m.frame(tf)
            self._objs[tf] = [Obj(time=t, open=o, high=h, low=l, close=c, volume=0.0, tick_volume=0.0)
                              for t, o, h, l, c in zip(fr["ts"].tolist(), fr["o"].tolist(), fr["h"].tolist(), fr["l"].tolist(), fr["c"].tolist())]
        return self._objs[tf]

    def candles(self, tf, count):
        tf = tf if tf in TF_SEC else "M1"
        k = self._bar_index(self.now)
        mid = self.mid_at(self.now)
        fr = self.m.frame(tf)
        gi = int(np.searchsorted(fr["first"], k, side="right")) - 1          # شمعة الفريم الجارية
        out = self._objs_for(tf)[max(0, gi - count + 1):gi]
        f0 = int(fr["first"][gi])
        hi = max(float(self.m.h[f0:k].max()) if k > f0 else mid, float(self.m.o[k]), mid)
        lo = min(float(self.m.l[f0:k].min()) if k > f0 else mid, float(self.m.o[k]), mid)
        out.append(Obj(time=float(fr["ts"][gi]), open=float(self.m.o[f0]), high=hi, low=lo, close=float(mid), volume=0.0, tick_volume=0.0))
        return out[-count:]
