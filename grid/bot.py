"""«الشبكة الاستراتيجية»: بوت بولينجر + شبكة مضاعفة على الذهب (تجريبي فقط). قيمه بالسنت وتُحوَّل لعملة الحساب.

يدير صفقاته وحدها (بتتبع أرقام التذاكر) فلا يلمس صفقات بوت التقاطع. عند إيقافه يكمل إدارة صفقاته المفتوحة ولا يفتح جديدة.
"""
import time

from . import logic as G

POLL_S = 3.0           # أقل فاصل بين دورتين (طلبات الوسيط محدودة)
TREND_EVERY_S = 60.0
FAIL_BACKOFF_S = 30.0


def _pick(d, *keys):
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


class GridBot:
    NAME = "الشبكة الاستراتيجية"

    def __init__(self, executor, journal, store, is_enabled, symbol=None, now=time.time, base_lot=G.BASE_LOT, usc_mult=None,
                 key="grid", name=None, step=G.GRID_STEP_PRICE, max_loss_streak=3, basket_default=None):
        self.key, self.NAME, self.fixed_step, self.max_streak = key, name or self.NAME, step, max_loss_streak
        self.basket_default = basket_default
        self.ex, self.j, self.store, self.is_enabled, self.now = executor, journal, store, is_enabled, now
        self._symbol = symbol
        self._lot0 = base_lot
        self._mult = usc_mult
        saved = store.meta_get(f"{key}_state", None) or {}
        self.tickets = set(str(x) for x in saved.get("tickets", []))
        self.peak = float(saved.get("peak") or 0.0)
        self.cooldown_until = float(saved.get("cooldown_until") or 0.0)
        self.pnl = float(saved.get("pnl") or 0.0)
        self.wins, self.losses = int(saved.get("wins") or 0), int(saved.get("losses") or 0)
        self.day, self.day_start = saved.get("day"), saved.get("day_start")
        self.streak, self.step = int(saved.get("streak") or 0), float(saved.get("step") or self.fixed_step or 2.0)
        self.day_profit = 0.0
        self.cap = int(saved.get("cap") or G.MAX_LEVELS)
        self.last_profit = {str(k): float(v) for k, v in (saved.get("last_profit") or {}).items()}
        self._h1c, self._m15c = [], []
        self.trend, self._trend_t, self._last, self._fail_until, self._miss = "NONE", 0.0, 0.0, 0.0, {}
        self.state = {"decision": "—", "error": None, "positions": [], "basket": 0.0, "dd": 0.0, "price": None, "bands": None}

    def _setting(self, key, default, lo, hi):
        try:
            v = float(self.store.meta_get(key, None))
            return v if lo <= v <= hi else default
        except (TypeError, ValueError):
            return default

    @property
    def basket_tp(self):          # بالدولار
        return self._setting(f"{self.key}_basket_tp", self.basket_default or G.BASKET_TP_USC / 100.0, 0.1, 100000)

    @property
    def daily_target(self):       # بالدولار، 0 = بلا هدف يومي
        return self._setting(f"{self.key}_daily_target", 0.0, 0, 100000)

    @property
    def rr(self):                 # نسبة الهدف إلى الوقف (3 = 1:3)، 0 = الهدف القديم عند المتوسط
        return self._setting(f"{self.key}_rr", 0.0, 0, 10)

    @property
    def safety(self):             # إغلاقات البوت الذاتية (قاطع دروداون/طوارئ/إغلاق جهة عند المتوسط): افتراضياً مطفأة
        return self.store.meta_get(f"{self.key}_safety", False) is True

    @property
    def guard(self):              # منع الدخول عكس الفريمات: افتراضياً مطفأ
        return self.store.meta_get(f"{self.key}_guard", False) is True

    @property
    def own_on(self):
        return self.store.meta_get(f"{self.key}_enabled", True) is not False

    @property
    def session_filter(self):
        return self.store.meta_get(f"{self.key}_session", False) is True

    @property
    def kind(self):
        return "index" if str(self.symbol).upper().startswith(("US", "DJ", "WS", "NAS", "SPX")) else "gold"

    @property
    def contract(self):
        try:
            v = float(self.ex.usd_per_price(self.symbol, 1.0))
            return v if v > 0 else 100.0
        except Exception:
            return 100.0

    @property
    def base_lot(self):
        v = self.store.meta_get(f"{self.key}_lot", None)
        try:
            return round(float(v), 2) if v and float(v) > 0 else self._lot0
        except (TypeError, ValueError):
            return self._lot0

    # ---------- مساعدات ----------
    @property
    def symbol(self):
        return self._symbol or self.ex.symbol

    @property
    def mult(self):
        """كم سنتاً في وحدة الحساب: 100 لحساب دولاري، 1 لحساب سنتي."""
        if self._mult is None:
            cur = str(self.ex.client.account_info().get("currency") or "").upper()
            self._mult = 1.0 if ("USC" in cur or "CENT" in cur) else 100.0
        return self._mult

    def _save(self):
        self.store.meta_set(f"{self.key}_state", {"tickets": sorted(self.tickets), "peak": self.peak, "cooldown_until": self.cooldown_until,
                                           "pnl": round(self.pnl, 2), "wins": self.wins, "losses": self.losses,
                                           "last_profit": self.last_profit, "cap": self.cap,
                                           "day": self.day, "day_start": self.day_start,
                                           "streak": self.streak, "step": self.step})

    def _norm(self, p):
        side_raw = str(_pick(p, "side", "type", "direction") or "").lower()
        return {"ticket": _pick(p, "ticket", "id", "positionId"), "key": str(_pick(p, "ticket", "id", "positionId")),
                "side": "buy" if "buy" in side_raw else "sell",
                "entry": _f(_pick(p, "openPrice", "open_price", "priceOpen", "price_open", "entry_price")),
                "sl": _f(_pick(p, "stopLoss", "stop_loss", "sl")), "tp": _f(_pick(p, "takeProfit", "take_profit", "tp")),
                "vol": _f(_pick(p, "volume", "lots", "lot")),
                "profit": _f(_pick(p, "profit", "floatingProfit", "unrealizedProfit")) * self.mult}

    def _my_positions(self):
        raw = {str(_pick(p, "ticket", "id", "positionId")): p for p in self.ex.positions_raw()}
        mine = [self._norm(raw[t]) for t in self.tickets if t in raw]
        for t in list(self.tickets):
            if t in raw:
                self._miss.pop(t, None)
            else:                                         # أُغلقت (وقف/هدف/يدوي): بعد غيابين متتاليين نسجّل آخر ربح معروف كتقدير
                self._miss[t] = self._miss.get(t, 0) + 1
                if self._miss[t] >= 2:
                    self._miss.pop(t, None)
                    self._closed(t)
        return mine

    def _closed(self, ticket):
        self.tickets.discard(ticket)
        pr = self.last_profit.pop(ticket, 0.0)
        self.pnl += pr
        self.wins, self.losses = self.wins + (pr > 0), self.losses + (pr <= 0)
        self.streak = 0 if pr > 0 else self.streak + 1
        if self.max_streak and self.streak >= self.max_streak:
            self.store.meta_set(f"{self.key}_enabled", False)
            self.j.event("grid_autostop", symbol=self.symbol, losses=self.streak)
            self.streak = 0
        self.j.event("grid_result", ticket=ticket, profit_usc=round(pr, 1), src="estimate")
        self.j.trade({"bot": "grid", "key": self.key, "symbol": self.symbol, "ticket": ticket, "profit_usc": round(pr, 1), "src": "estimate"})
        self._save()

    def _close(self, p, why):
        try:
            self.ex.close_position(p["ticket"])
            self.j.event("grid_close", ticket=p["ticket"], side=p["side"], why=why, profit_usc=round(p["profit"], 1))
        except Exception as e:
            self.j.event("error", where="grid", error=f"إغلاق {p['ticket']}: {str(e)[:120]}")

    def _open(self, side, lot, sl, tp, kind):
        if self.now() < self._fail_until:
            return False
        try:
            digits = self.ex.price_digits(self.symbol)
            ticket = self.ex.place_sized(self.symbol, side, lot, round(sl, digits), round(tp, digits) if tp else None)
            self.tickets.add(str(ticket))
            self._save()
            self.j.event(f"grid_{kind}", symbol=self.symbol, side=side, lots=lot, sl=round(sl, digits), tp=round(tp, digits) if tp else None)
            return True
        except Exception as e:
            self._fail_until = self.now() + FAIL_BACKOFF_S
            self.j.event("error", where="grid", error=f"فتح {side} {lot}: {str(e)[:140]}")
            self.state["error"] = f"فشل الفتح: {str(e)[:100]}"
            return False

    def _liquidity(self, poss, enabled, t, highs, lows, closes, price, a, sma):
        """سحب سيولة قوي (في افتتاح لندن/نيويورك) يؤكده فريمان على الأقل: يغلق الصفقات المعاكسة ويدخل فوراً مع السيولة."""
        burst = G.session_burst(t, self.kind)
        if not burst:
            return False
        d = G.liquidity_sweep(highs, lows, closes, a)
        if not d or not G.mtf_confirms(d, closes, self._m15c, self._h1c):
            return False
        against = [p for p in poss if p["side"] != d]
        if against:
            self.j.event("grid_close", why=f"{burst}: سحب سيولة {d} قوي عكس الصفقات، إغلاق والدخول معه")
            for p in against:
                self._close(p, "liquidity")
        elif poss:
            return False                                   # صفقاتنا أصلاً مع السيولة
        if not enabled or (self.daily_target > 0 and self.day_profit >= self.daily_target) or t < self.cooldown_until:
            return bool(against)
        if self.fixed_step is None:
            self.step = round(1.5 * a, 2)
        sl = G.smart_stop(d, price, a, highs, lows, self.step)
        dist = abs(price - sl)
        rr = self.rr or 2.0                                # هدف أوضح من المتوسط لأن الدخول مع زخم
        tp = price + dist * rr if d == "buy" else price - dist * rr
        bal = _f(self.ex.client.account_info().get("balance")) / (1 if self.mult == 100 else 100)
        self.cap = G.levels_for_risk(self.base_lot, dist, bal, step=self.step, contract=self.contract)
        self.state["decision"] = f"{burst}: سحب سيولة {d}، دخول مع السيولة · وقف {dist:.1f} · هدف 1:{rr:g}"
        self._open(d, self.base_lot, sl, tp, "liquidity")
        return True

    # ---------- دورة واحدة ----------
    def tick(self):
        t = self.now()
        if t - self._last < POLL_S:
            return
        self._last = t
        enabled = bool(self.is_enabled()) and self.own_on
        if not enabled and not self.tickets:
            self.state["decision"] = "متوقف"
            return
        info = self.ex.client.account_info()
        equity, balance = _f(info.get("equity")), _f(info.get("balance"))
        poss = self._my_positions()
        for p in poss:
            self.last_profit[p["key"]] = p["profit"]
        self.state.update(positions=[dict({k: p[k] for k in ("ticket", "side", "entry", "sl", "tp", "vol")}, profit=round(p["profit"], 1)) for p in poss],
                          basket=round(sum(p["profit"] for p in poss), 1), error=None)

        # 1) قاطع الدروداون (على قمة الرصيد)
        self.peak = max(self.peak, equity)
        bal_usd = balance / (1 if self.mult == 100 else 100)
        day = time.strftime("%Y-%m-%d", time.gmtime(t + 3 * 3600))      # يوم الرياض
        if self.day != day or self.day_start is None:
            self.day, self.day_start = day, bal_usd
            self._save()
        self.day_profit = round(bal_usd - self.day_start, 2)
        dd = (self.peak - equity) / self.peak * 100 if self.peak > 0 else 0.0
        self.state["dd"] = round(dd, 2)
        if self.safety and dd >= G.MAX_DD_PCT and poss:
            self.j.event("grid_close", why=f"قاطع الدروداون {dd:.1f}%")
            for p in poss:
                self._close(p, "dd")
            self.peak = equity
            self.cooldown_until = t + G.WHIPSAW_COOLDOWN_SEC
            self._save()
            return

        # 2) تريلينغ + حماية السلة الطارئة
        for p in poss:
            new = G.trail_stop_price(p["side"], p["entry"], p["vol"], p["profit"], p["sl"], self.contract, self.step * 0.1)
            if new is not None:
                try:
                    digits = self.ex.price_digits(self.symbol)
                    self.ex.modify_sl(p["ticket"], round(new, digits))
                    self.j.event("grid_trail", ticket=p["ticket"], new=round(new, digits), profit_usc=round(p["profit"], 1))
                except Exception as e:
                    self.j.event("error", where="grid", error=f"تريلينغ: {str(e)[:120]}")
        total = sum(p["profit"] for p in poss)
        if self.safety and poss and total < 0 and abs(total) >= balance * self.mult * G.EMERGENCY_SL_PCT / 100.0:
            self.j.event("grid_close", why=f"حماية السلة الطارئة {total:.0f}")
            for p in poss:
                self._close(p, "emergency")
            self.cooldown_until = t + G.WHIPSAW_COOLDOWN_SEC
            self._save()
            return

        # 3) الترند كل دقيقة
        if t - self._trend_t > TREND_EVERY_S:
            self._trend_t = t
            h1 = [r[4] for r in self.ex.candle_rows("H1", 250, self.symbol)]
            m15 = [r[4] for r in self.ex.candle_rows("M15", 250, self.symbol)]
            tr = G.classify_trend(h1, m15)
            if tr:
                self.trend = tr
            self._h1c, self._m15c = h1, m15

        # 4) شموع M5
        rows = self.ex.candle_rows("M5", 60, self.symbol)
        if len(rows) < 30:
            self.state["decision"] = "شموع غير كافية"
            return
        highs, lows, closes = [r[2] for r in rows], [r[3] for r in rows], [r[4] for r in rows]
        price = closes[-1]
        upper, sma, lower = G.bollinger(closes)
        a = G.atr(highs, lows, closes)
        self.state.update(price=price, bands=[round(lower, 2), round(sma, 2), round(upper, 2)], trend=self.trend)
        if self.session_filter and self._liquidity(poss, enabled, t, highs, lows, closes, price, a, sma):
            return
        if (highs[-1] - lows[-1]) > a * G.SPIKE_MULT:
            self.state["decision"] = "شمعة شاذة: تجاهل"
            return

        # 5) جني السلة
        act = None if self.rr > 0 else G.basket_action([{"side": p["side"], "profit": p["profit"]} for p in poss], price, sma, self.basket_tp * 100)
        if act in ("buys", "sells") and not self.safety:
            act = None                                   # لا إغلاق عند المتوسط: فقط الوقف أو إجمالي السلة
        if act:
            self.j.event("grid_close", why=f"سلة: {act}")
            for p in poss:
                if act == "tp" or p["side"] == act[:-1]:
                    self._close(p, act)
            return

        if not enabled:
            self.state["decision"] = "متوقف (تُدار الصفقات المفتوحة فقط)"
            return
        if self.daily_target > 0 and self.day_profit >= self.daily_target:
            self.state["decision"] = f"تحقق الهدف اليومي ({self.day_profit}$): توقف حتى الغد"
            return
        if self._miss:
            self.state["decision"] = "تحقق من إغلاق صفقة قبل أي دخول"
            return
        if t < self.cooldown_until:
            self.state["decision"] = f"تهدئة بعد خسارة: {int(self.cooldown_until - t)}ث"
            return

        swing_low, swing_high = G.swing_levels(highs, lows)
        macd_now, macd_prev = G.macd(closes), G.macd(closes[:-1])
        if not poss:
            if self.session_filter:                       # معلومة فقط: لا تمنع الدخول
                ok, why = G.session_state(t, self.kind)
                self.state["session"] = why + (" · سوق راكد" if G.is_flat(highs, lows) else "")
            side, sl, tp = G.entry_signal(price, upper, sma, lower, self.trend, macd_now, macd_prev, a, swing_low, swing_high)
            if side:
                want = 1 if side == "buy" else -1
                votes = [G.frame_vote(closes), G.frame_vote(self._m15c), G.frame_vote(self._h1c)]
                if self.guard and sum(1 for v in votes if v == -want) >= 2:
                    self.state["decision"] = f"تخطي {side}: الفريمات (5د/15د/1س) عكس الصفقة"
                    return
                self.state["decision"] = f"دخول {side} @ {price:.2f}"
                if self.fixed_step is None:
                    self.step = round(1.5 * a, 2)
                sl = G.smart_stop(side, price, a, highs, lows, self.step)
                info = self.ex.client.account_info()
                bal = _f(info.get("balance")) / (1 if self.mult == 100 else 100)
                self.cap = G.levels_for_risk(self.base_lot, abs(price - sl), bal, step=self.step, contract=self.contract)
                tp_d, sl_d = abs(tp - price), abs(price - sl)
                if sl_d * G.MIN_RR > tp_d:                       # قاعدة: الهدف أكبر من الوقف (≥ 1.5×)
                    sl_d = tp_d / G.MIN_RR
                    if sl_d < 0.7 * a:
                        self.state["decision"] = "تخطي: الهدف قريب، ما يتسع لوقف منطقي بنسبة 1:1.5"
                        return
                    sl = price - sl_d if side == "buy" else price + sl_d
                    self.cap = max(1, min(self.cap, 1 + int(sl_d * 0.8 / self.step)))   # الشبكة فقط ما دام الوقف يغطيها
                self.state["decision"] += f" · وقف {abs(price - sl):.1f} · حتى {self.cap} صفقات"
                if self.rr > 0:
                    d = abs(price - sl) * self.rr
                    tp = price + d if side == "buy" else price - d
                    self.state["decision"] += f" · هدف 1:{self.rr:g}"
                self._open(side, self.base_lot, sl, tp, "entry")
            else:
                self.state["decision"] = f"انتظار (الترند {self.trend})"
        else:
            side = poss[0]["side"]
            same = [p for p in poss if p["side"] == side]
            lvl = G.grid_add(side, [p["entry"] for p in same], price, step=self.step, max_levels=self.cap)
            if lvl:
                sl = next((p["sl"] for p in same if p["sl"]), 0) or G.smart_stop(side, price, a, highs, lows, self.step)
                self.state["decision"] = f"تعزيز الشبكة المستوى {lvl}"
                tp_add = next((p["tp"] for p in same if p["tp"]), 0) if self.rr > 0 else 0
                self._open(side, G.grid_lot(self.base_lot, lvl), sl, tp_add or sma, "add")
            else:
                self.state["decision"] = f"{len(same)} صفقة مفتوحة"

    def view(self):
        return {"name": self.NAME, "symbol": self.symbol, "trend": self.trend, "peak": round(self.peak, 2), "pnl": round(self.pnl, 1), "pnl_usd": round(self.pnl / 100.0, 2), "basket_usd": round(self.state.get("basket", 0) / 100.0, 2), "session_filter": self.session_filter, "session": self.state.get("session"),
                "wins": self.wins, "losses": self.losses, "key": self.key, "own_on": self.own_on, "streak": self.streak, "step": round(self.step, 2), "rr": self.rr, "base_lot": self.base_lot, "basket_tp": self.basket_tp, "daily_target": self.daily_target, "day_profit": self.day_profit, "cap": self.cap,
                "cooldown": max(0, int(self.cooldown_until - self.now())), **self.state}
