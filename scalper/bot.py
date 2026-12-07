"""بوت السكالب: تقاطع SMA16/SMA26 على الإغلاق، فريم يتصعّد بعد 3 خسائر متتالية، لا دخول وقت الأخبار.

لكل رمز: صفقة واحدة كحد أقصى. الوقف = 1.5×ATR والهدف ضعفه (ربح 2 مقابل خسارة 1) مع وقف متحرك بسُلّم R،
وقف الفجوة: عند ربح 1R يُؤمَّن الدخول، وعند 2R يلاحق السعر بفارق 1R؛ الهدف بعيد (6R) احتياطاً.
HOLD_BARS=12: الصفقة الراكدة (لم يُؤمَّن دخولها) تُغلق بسعر السوق بعد هذا العدد من شموع فريمها؛ 0 = بلا حد. حساب تجريبي فقط (يفرضه الوسيط في broker.py).
"""
import time

from . import logic as L

TICK_CHECK_S = 20          # أقل فاصل بين فحصين للشموع لكل رمز
CLOSE_WAIT_S = 240         # ننتظر سجل الوسيط حتى 4 دقائق قبل أن نقدّر ربح صفقة أُغلقت


def _pick(d, *keys):
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def news_ccys(symbol):
    """عملات الأخبار المؤثرة على الرمز: الدولار للكل، ويضاف اليورو لزوج اليورو."""
    u = symbol.upper()
    return {"USD", "EUR"} if u.startswith("EURUSD") else {"USD"}


def _closed_error(e):
    m = str(e)
    return "POSITION_CLOSED" in m or "10036" in m


class Scalper:
    def __init__(self, executor, journal, symbols, is_enabled, news=None, now=time.time, sym_on=None, frame_mode=None,
                 risk_pct=25.0, rr=6.0, hold_bars=12, sl_atr=1.5, trail_mode="dollar", early_entry=True, trail_act_usd=6.0, trail_gap_usd=3.0, structure=True):
        self.ex, self.j, self.is_enabled, self.news, self.now = executor, journal, is_enabled, news, now
        self.risk_pct, self.rr, self.hold_bars, self.sl_atr = risk_pct, rr, hold_bars, sl_atr
        self.trail_mode = trail_mode
        self.trail_act_usd, self.trail_gap_usd = trail_act_usd, trail_gap_usd
        self.sym_on = sym_on or (lambda s: True)
        self.frame_mode = frame_mode or (lambda: "auto")     # auto = يصعد بعد 3 خسائر، أو فريم ثابت يحدده المستخدم
        self.early_entry = early_entry
        self.structure = structure
        saved = journal.load_state().get("symbols", {})
        self.sym = {}
        for s in symbols:
            base = {"tf": 0, "losses": 0, "ticket": None, "last_bar": None, "decision": "لم يبدأ", "entries": 0,
                    "wins": 0, "losses_total": 0, "pnl": 0.0, "_last": 0.0, "_retry": 0, "error": None}
            base.update({k: v for k, v in saved.get(s, {}).items() if not k.startswith("_")})
            self.sym[s] = base
        self.state = {"running": False, "error": None, "last_check": None, "balance": None, "news": None}
        self._bal = (0.0, None)

    # ---------- حفظ ----------
    def _save(self):
        self.j.save_state({"symbols": {s: {k: v for k, v in d.items() if not k.startswith("_")} for s, d in self.sym.items()}})

    def tickets(self):
        return {str(d["ticket"]) for d in self.sym.values() if d["ticket"] is not None}

    def balance(self):
        t = self.now()
        if t - self._bal[0] > 20 or self._bal[1] is None:
            self._bal = (t, float(self.ex.client.account_info().get("balance") or 0))
        return self._bal[1]

    # ---------- دورة واحدة ----------
    def tick(self):
        t = self.now()
        blocked, why, nxt = (False, None, None)
        if self.news is not None:
            blocked, why, nxt = self.news.check()
        self.state["news"] = {"blocked": blocked, "reason": why, "next": nxt, "error": getattr(self.news, "error", None)}
        errs = []
        for s, d in self.sym.items():
            try:
                nb, nw = blocked, why
                if self.news is not None:
                    nb, nw, _ = self.news.check(news_ccys(s))
                self._symbol(s, d, t, nb, nw)
                d["error"] = None
            except Exception as e:
                d["error"] = f"{type(e).__name__}: {str(e)[:120]}"
                errs.append(f"{s}: {d['error']}")
                self.j.event("error", where="scalper", symbol=s, error=str(e)[:160])
        self.state.update(running=True, error="؛ ".join(errs) or None, last_check=time.strftime("%H:%M:%S", time.gmtime(t)))
        try:
            self.state["balance"] = self.balance()
        except Exception:
            pass

    def _symbol(self, s, d, t, news_blocked, news_why):
        if d["ticket"] is not None:
            return self._manage(s, d, t)
        if not self.is_enabled():
            d["decision"] = "متوقف"
            return
        if not self.sym_on(s):
            d["decision"] = "الرمز معطّل (تُدار صفقته المفتوحة فقط)"
            return
        if t - d["_last"] < TICK_CHECK_S:
            return
        d["_last"] = t
        fm = self.frame_mode()
        if fm in L.FRAMES:
            d["tf"] = L.FRAMES.index(fm)                    # فريم ثابت من اختيار المستخدم (بلا تصعيد تلقائي)
        tf = L.FRAMES[d["tf"]]
        rows = self.ex.candle_rows(tf, 150, s)
        if len(rows) < L.SLOW + L.ATR_N + 2:
            raise RuntimeError(f"شموع {tf} غير كافية ({len(rows)})")
        # دخول مبكر: يُفحص التقاطع على الشمعة الجارية بسعرها الحالي بدل انتظار إغلاقها
        i = len(rows) - 1 if self.early_entry else len(rows) - 2
        bar_ts = rows[i][0]
        if bar_ts == d["last_bar"]:
            return
        if not self.early_entry:
            d["last_bar"] = bar_ts
        closes = [r[4] for r in rows[: i + 1]]
        side = L.cross_signal(closes)
        if not side:
            d["decision"] = f"{tf}: لا تقاطع"
            return
        d["last_bar"] = bar_ts                              # إشارة واحدة لكل شمعة
        if news_blocked:
            d["decision"] = f"{tf}: تقاطع {side} لكن {news_why}"
            self.j.event("skip", symbol=s, side=side, reason=news_why)
            return
        a = L.atr([r[2] for r in rows[: i + 1]], [r[3] for r in rows[: i + 1]], closes)
        if not a:
            raise RuntimeError("ATR غير متاح")
        price, dist = rows[-1][4], self.sl_atr * a
        sl_s = tp_s = tp_r = None
        if self.structure:
            sl_s, tp_s, tp_r, why = L.structure_levels(side, price, [r[2] for r in rows], [r[3] for r in rows], a, self.rr)
            if why:
                d["decision"] = f"{tf}: {why}"
                self.j.event("skip", symbol=s, side=side, reason=why)
                return
            dist = abs(price - sl_s)
        spec = self.ex._spec(s)
        lots, risk, reason = L.size_trade(spec, self.balance(), self.risk_pct, dist)
        if reason:
            d["decision"] = f"{tf}: {reason}"
            self.j.event("skip", symbol=s, side=side, reason=reason)
            return
        dg = self.ex.price_digits(s)
        sl, tp = (sl_s, tp_s) if self.structure else L.stop_and_target(side, price, dist, self.rr)
        try:
            ticket = self.ex.place_sized(s, side, lots, round(sl, dg), round(tp, dg))
        except Exception as e:
            if "NO_MONEY" in str(e) or "10019" in str(e):
                d["decision"] = f"{tf}: الهامش لا يكفي لفتح {lots} لوت على {s}"
                self.j.event("skip", symbol=s, side=side, reason=d["decision"])
                return
            raise
        d.update(ticket=ticket, side=side, entry=price, sl0=round(sl, dg), stop=round(sl, dg), tp=round(tp, dg),
                 best=price, open_ts=t, arm1=(min(L.ARM1_R, tp_r / 2) if tp_r else L.ARM1_R), tf_open=tf, lots=lots, since=None, entries=d["entries"] + 1, _retry=0,
                 decision=f"{tf}: دخل {side} لوت {lots} وقف {sl:.5g} هدف {tp:.5g}")
        self.j.event("entry", symbol=s, ticket=ticket, side=side, tf=tf, lots=lots, price=price, sl=sl, tp=tp, risk=round(risk, 2))
        self._save()

    # ---------- إدارة صفقة مفتوحة ----------
    def _pos(self, ticket):
        for p in self.ex.positions_raw():
            if str(_pick(p, "ticket", "id", "positionId")) == str(ticket):
                return p
        return None

    def _manage(self, s, d, t):
        pos = self._pos(d["ticket"])
        if pos is None:
            return self._finish(s, d, t)
        d["_retry"] = 0
        op = _pick(pos, "openPrice", "open_price", "priceOpen", "price_open")
        sl = _pick(pos, "stopLoss", "stop_loss", "sl")
        if op is not None and not d.get("synced"):
            d["entry"], d["synced"] = float(op), True
            if sl not in (None, 0, "0", ""):
                d["sl0"] = d["stop"] = float(sl)
        if sl not in (None, 0, "0", "") and L.better_stop(d["side"], d["stop"], float(sl)):
            d["stop"] = float(sl)
        # أعلى/أدنى سعر منذ آخر فحص
        bars, last_ts, close = self.ex.bars_for(s, d.get("since") or d["open_ts"])
        for hi, lo in bars:
            d["best"] = max(d["best"], hi) if d["side"] == "buy" else min(d["best"], lo)
        if last_ts:
            d["since"] = last_ts
        if close is not None:
            d["last_price"] = close
        fp = _pick(pos, "profit", "unrealizedProfit", "unrealized_profit")
        if fp is not None:
            try:
                d["last_profit"] = float(fp) + float(_pick(pos, "swap") or 0)
            except (TypeError, ValueError):
                pass
        # مصدر ثانٍ لأعلى سعر: الربح العائم الذي يعرضه الوسيط (لا يعتمد على شموع الدقيقة)
        px = None
        if d.get("last_profit") is not None and d.get("lots"):
            try:
                upp = self.ex.usd_per_price(s, d["lots"])
                if upp > 0:
                    px = d["entry"] + (1 if d["side"] == "buy" else -1) * d["last_profit"] / upp
                    d["best"] = max(d["best"], px) if d["side"] == "buy" else min(d["best"], px)
            except Exception:
                px = None
        if close is None:
            close = px
        # وقف متحرك
        if self.trail_mode == "dollar":
            upp = self.ex.usd_per_price(s, L.min_lot(self.ex._spec(s)))      # دولار لكل 1.0 حركة على أقل لوت
            new = L.dollar_trail(d["side"], d["entry"], d["best"], self.trail_act_usd / upp, self.trail_gap_usd / upp) if upp > 0 else None
        else:
            new = L.trail_stop(self.trail_mode, d["side"], d["entry"], d["sl0"], d["best"], d.get("arm1", L.ARM1_R))
        if new is not None:
            new = round(new, self.ex.price_digits(s))        # نقارن بالقيمة المقرّبة حتى لا نعدّل بنفس الرقم مراراً
        if new is not None and L.better_stop(d["side"], d["stop"], new):
            ok_price = close is None or (d["side"] == "buy" and new < close) or (d["side"] == "sell" and new > close)
            if ok_price:
                try:
                    self.ex.modify_sl(d["ticket"], new)
                    self.j.event("trail", symbol=s, ticket=d["ticket"], old=d["stop"], new=new)
                    d["stop"] = new
                except Exception as e:
                    if not _closed_error(e):
                        self.j.event("error", where="trail", ticket=d["ticket"], error=str(e)[:160])
        # لا تطول الصفقة
        limit = self.hold_bars * L.FRAME_SEC[d.get("tf_open", "M5")]
        armed = (d["stop"] >= d["entry"]) if d["side"] == "buy" else (d["stop"] <= d["entry"])
        # المدة تُغلق الصفقة الراكدة فقط؛ الصفقة التي أُمّن دخولها يديرها الوقف المتحرك دون حد زمني
        if self.hold_bars and not armed and t - d["open_ts"] >= limit and not d.get("closing"):
            try:
                self.ex.close_position(d["ticket"])
                d["closing"] = True
                self.j.event("time_exit", symbol=s, ticket=d["ticket"], held_s=int(t - d["open_ts"]))
            except Exception as e:
                if _closed_error(e):
                    d["closing"] = True
                elif t - d.get("_close_err", 0) > 60:
                    d["_close_err"] = t
                    self.j.event("error", where="close", ticket=d["ticket"], error=str(e)[:160])
        d["decision"] = f"صفقة {d['side']} مفتوحة #{d['ticket']} ({d.get('tf_open')})"
        self._save()

    def _finish(self, s, d, t):
        """المركز لم يعد مفتوحاً: نقرأ ربحه من سجل الوسيط ثم نحدّث الفريم."""
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(d["open_ts"] - 120))
        profit = None
        try:
            profit = self.ex.closed_profit(d["ticket"], since)
        except Exception as e:
            self.j.event("error", where="closed_profit", ticket=d["ticket"], error=str(e)[:160])
        src = "broker"
        if profit is None:
            d.setdefault("_fin_t", t)
            if t - d["_fin_t"] < CLOSE_WAIT_S:
                return                                     # سجل الوسيط لم يظهر بعد: ننتظر ولا نخمّن
            src = "estimate"
            dbg = getattr(getattr(self.ex, "client", None), "history_debug", None)
            if d.get("last_profit") is not None:
                profit = d["last_profit"]              # آخر ربح عائم رأيناه للمركز قبل إغلاقه (أدق من السعر)
            else:
                try:
                    upp = self.ex.usd_per_price(s, d.get("lots") or 0)
                    sign = 1 if d["side"] == "buy" else -1
                    profit = sign * (d.get("last_price", d["entry"]) - d["entry"]) * upp
                except Exception:
                    profit = 0.0
            self.j.event("estimate", symbol=s, ticket=d["ticket"], profit=round(profit, 2), history=dbg)
        d.pop("_fin_t", None)
        old_tf = L.FRAMES[d["tf"]]
        d["tf"], d["losses"], res = L.after_trade(d["tf"], d["losses"], profit)
        d["wins" if res == "win" else "losses_total"] += 1
        d["pnl"] = round(d["pnl"] + profit, 2)
        new_tf = L.FRAMES[d["tf"]]
        self.j.trade({"symbol": s, "ticket": d["ticket"], "side": d["side"], "tf": old_tf, "profit": round(profit, 2),
                      "result": res, "next_tf": new_tf, "held_s": int(t - d["open_ts"]), "src": src})
        self.j.event("result", symbol=s, ticket=d["ticket"], profit=round(profit, 2), result=res, tf_from=old_tf, tf_to=new_tf,
                     losses_in_row=d["losses"], src=src)
        for k in ("ticket", "closing", "synced"):
            d[k] = None if k == "ticket" else False
        d["decision"] = f"انتهت الصفقة {res} ({profit:+.2f}$) → الفريم التالي {new_tf}"
        self._save()

    # ---------- للواجهة ----------
    def view(self):
        out = {}
        for s, d in self.sym.items():
            out[s] = {"enabled": bool(self.sym_on(s)), "tf": L.FRAMES[d["tf"]], "losses_in_row": d["losses"], "decision": d["decision"], "error": d.get("error"),
                      "entries": d["entries"], "wins": d["wins"], "losses": d["losses_total"], "pnl": d["pnl"],
                      "open": None if d["ticket"] is None else {"ticket": d["ticket"], "side": d.get("side"), "entry": d.get("entry"),
                                                              "stop": d.get("stop"), "tp": d.get("tp"), "lots": d.get("lots"),
                                                              "age_s": int(self.now() - d.get("open_ts", self.now()))}}
        return out

    def reset_frames(self):
        for d in self.sym.values():
            d["tf"], d["losses"] = 0, 0
        self._save()
