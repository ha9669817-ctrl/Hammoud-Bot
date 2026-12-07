import json
import time

import pytest

from scalper import logic as L
from scalper.bot import Scalper
from scalper.journal import Journal
from scalper.news import NewsFilter

SPEC = {"tick_size": 0.01, "tick_value_account": 1.0, "volumeStep": 0.01, "volumeMin": 0.01, "volumeMax": 100, "digits": 2}


# ---------------- المنطق ----------------
def test_cross_up_down_and_none():
    flat = [100.0] * 40
    assert "buy" in {L.cross_signal(flat + [101, 103, 106, 110], n) for n in range(40, 44)}
    assert "sell" in {L.cross_signal(flat + [99, 97, 94, 90], n) for n in range(40, 44)}
    assert L.cross_signal(flat) is None


def test_cross_uses_sma16_vs_sma26():
    closes = [10.0] * 30 + [10, 10, 10, 20]       # الأخيرة ترفع السريع فوق البطيء مرة واحدة
    sigs = [L.cross_signal(closes[:n]) for n in range(27, len(closes) + 1)]
    assert sigs.count("buy") == 1 and sigs[-1] == "buy"


def test_size_scales_with_balance_and_refuses_oversized():
    lots_small, _, r = L.size_trade(SPEC, 30, 20, 4.0)
    lots_big, _, _ = L.size_trade(SPEC, 300, 20, 4.0)
    assert r is None and lots_small == 0.01 and lots_big == 0.15
    lots, loss, why = L.size_trade(SPEC, 30, 20, 40.0)       # أصغر لوت سيخسر 40$ مقابل 6$ مطلوبة
    assert lots is None and "تُرك" in why


def test_stop_target_is_one_to_two():
    sl, tp = L.stop_and_target("buy", 100.0, 3.0, 2.0)
    assert (sl, tp) == (97.0, 106.0)
    sl, tp = L.stop_and_target("sell", 100.0, 3.0, 2.0)
    assert (sl, tp) == (103.0, 94.0)


def test_ladder_stop():
    assert L.ladder_stop("buy", 100, 98, 100.9) is None                        # أقل من نصف المخاطرة (1.0)
    assert L.ladder_stop("buy", 100, 98, 101.0) == pytest.approx(100.5)         # نصف المخاطرة: يؤمَّن نصف الربح
    assert L.ladder_stop("buy", 100, 98, 104.0) == pytest.approx(102.0)
    assert L.ladder_stop("sell", 100, 102, 97.0) == pytest.approx(98.5)


def test_frame_escalation_three_losses_and_step_down_on_win():
    tf, losses = 0, 0
    for _ in range(2):
        tf, losses, _ = L.after_trade(tf, losses, -1)
    assert (tf, losses) == (0, 2)
    tf, losses, _ = L.after_trade(tf, losses, -1)
    assert (tf, losses) == (1, 0)                       # 3 خسائر ← M15
    for _ in range(3):
        tf, losses, _ = L.after_trade(tf, losses, -1)
    assert tf == 2                                      # ← H1
    for _ in range(3):
        tf, losses, _ = L.after_trade(tf, losses, -1)
    assert tf == 2                                      # الساعة هي الحد الأقصى
    tf, losses, res = L.after_trade(tf, 2, 5)
    assert (tf, losses, res) == (1, 0, "win")           # ربح ← ينزل فريماً واحداً فقط
    tf, _, _ = L.after_trade(0, 0, 5)
    assert tf == 0


# ---------------- الأخبار ----------------
def _news(events, now):
    return NewsFilter(30, 30, ("USD",), fetch=lambda: events, now=lambda: now)


def test_news_blocks_around_high_impact_usd():
    t0 = 1_800_000_000
    from datetime import datetime, timezone
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat()
    ev = [{"title": "NFP", "country": "USD", "impact": "High", "date": iso(t0)},
          {"title": "Minor", "country": "USD", "impact": "Low", "date": iso(t0 + 4000)},
          {"title": "EUR thing", "country": "EUR", "impact": "High", "date": iso(t0 + 4000)}]
    assert _news(ev, t0 - 20 * 60).check()[0] is True       # قبل الخبر بـ20 دقيقة
    assert _news(ev, t0 + 29 * 60).check()[0] is True       # بعده بـ29 دقيقة
    assert _news(ev, t0 - 40 * 60).check()[0] is False
    assert _news(ev, t0 + 31 * 60).check()[0] is False
    assert _news(ev, t0 + 4000).check()[0] is False         # لا تأثير للدرجة المنخفضة ولا لعملة أخرى


def test_news_fail_closed_when_feed_down():
    def boom():
        raise RuntimeError("down")
    n = NewsFilter(fetch=boom, now=lambda: 1000.0)
    blocked, why, _ = n.check()
    assert blocked and "تعذّر" in why


# ---------------- البوت (وسيط مزيّف) ----------------
class FakeEx:
    def __init__(self):
        self.price = 100.0
        self.rows = {}
        self.pos = {}
        self.placed, self.modified, self.closed, self.profit = [], [], [], {}
        self.next = 1000
        self.client = type("C", (), {"account_info": lambda s: {"balance": 30.0}})()

    def candle_rows(self, tf, count, symbol=None):
        self.price = self.rows[tf][-1][4] if not self.pos else self.price
        return self.rows[tf]

    def _spec(self, s):
        return SPEC

    def price_digits(self, s):
        return 2

    def place_sized(self, s, side, lots, sl, tp):
        self.next += 1
        self.placed.append((s, side, lots, sl, tp))
        self.pos[self.next] = {"ticket": self.next, "symbol": s, "openPrice": self.price, "stopLoss": sl, "side": side, "profit": 0.0}
        return self.next

    def positions_raw(self):
        return list(self.pos.values())

    def bars_for(self, s, since):
        return [(self.price, self.price)], 1.0, self.price

    def modify_sl(self, ticket, sl):
        self.modified.append((ticket, sl))
        self.pos[ticket]["stopLoss"] = sl

    def close_position(self, ticket):
        self.closed.append(ticket)
        self.pos.pop(ticket, None)
        self.profit[ticket] = -0.5

    def closed_profit(self, ticket, since):
        return self.profit.get(ticket)

    def usd_per_price(self, symbol, lots):
        return 100.0 * lots


def _rows_cross_up(n=60, base=100.0):
    rows, t = [], 1_700_000_000.0
    for i in range(n):
        c = base if i < n - 2 else base + 10                      # آخر شمعة مكتملة (n-2) تقطع صعوداً
        rows.append((t + i * 300, c, c + 0.5, c - 0.5, c))
    return rows


@pytest.fixture()
def env(tmp_path):
    ex = FakeEx()
    j = Journal(tmp_path)
    clock = {"t": 1_700_100_000.0}
    on = {"v": True}
    bot = Scalper(ex, j, ["XAUUSDm"], lambda: on["v"], news=None, now=lambda: clock["t"], hold_bars=3, rr=2.0, early_entry=False, structure=False, trail_mode="gap")
    return ex, j, bot, clock, on


def _events(j, name):
    return [e for e in j.read("events.jsonl") if e["event"] == name]


def test_entry_on_cross_with_sized_lot_and_1_to_2(env):
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    assert len(ex.placed) == 1
    s, side, lots, sl, tp = ex.placed[0]
    assert side == "buy" and lots * 260 <= 6.5 and lots >= 0.01       # لوت من الرصيد: ~6$ مخاطرة (20% من 30$)
    assert (tp - ex.rows["M5"][-1][4]) == pytest.approx(2 * (ex.rows["M5"][-1][4] - sl), abs=0.02)
    bot.tick()
    assert len(ex.placed) == 1                      # صفقة واحدة لكل رمز، ولا إعادة دخول على نفس الشمعة


def test_disabled_bot_does_not_enter_but_manages(env):
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    on["v"] = False
    bot.tick()
    assert ex.placed == []


def test_news_block_prevents_entry(env, tmp_path):
    ex, j, bot, clock, on = env
    t = clock["t"]
    from datetime import datetime, timezone
    bot.news = _news([{"title": "FOMC", "country": "USD", "impact": "High",
                       "date": datetime.fromtimestamp(t + 600, timezone.utc).isoformat()}], t)
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    assert ex.placed == [] and _events(j, "skip")[0]["reason"].startswith("وقت خبر")


def test_ladder_fraction_mode_still_available_trailing_after_1r_and_never_back(env):
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    tk = ex.next
    d = bot.sym["XAUUSDm"]
    risk = abs(d["entry"] - d["sl0"])
    ex.price = d["entry"] + 1.2 * risk
    clock["t"] += 3
    bot.tick()
    assert ex.modified and ex.modified[-1][1] == pytest.approx(d["entry"] + 0.02 * risk, abs=0.02)      # وقف الفجوة: تأمين الدخول عند 1R
    ex.price = d["entry"] + 0.3 * risk                # رجوع السعر: الوقف لا يرجع
    clock["t"] += 3
    n = len(ex.modified)
    bot.tick()
    assert len(ex.modified) == n and d["stop"] >= d["entry"]


def test_time_exit_closes_and_loss_counts(env):
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    tk = ex.next
    clock["t"] += 3 * 300 + 5                          # تجاوز 3 شموع M5
    bot.tick()
    assert ex.closed == [tk] and _events(j, "time_exit")
    clock["t"] += 3
    bot.tick()                                         # يكتشف الإغلاق ويقرأ الربح (-0.5)
    d = bot.sym["XAUUSDm"]
    assert d["ticket"] is None and d["losses"] == 1 and d["tf"] == 0 and d["losses_total"] == 1
    assert j.read("trades.jsonl")[-1]["result"] == "loss"


def test_three_losses_raise_frame_and_state_persists(env, tmp_path):
    ex, j, bot, clock, on = env
    for k in range(3):
        ex.rows["M5"] = _rows_cross_up(base=100 + k)
        ex.rows["M5"] = [(t + k * 100000, o, h, l, c) for t, o, h, l, c in ex.rows["M5"]]
        clock["t"] += 100
        bot.tick()
        assert ex.next and bot.sym["XAUUSDm"]["ticket"] is not None
        clock["t"] += 3 * 300 + 5
        bot.tick()
        clock["t"] += 3
        bot.tick()
    assert bot.sym["XAUUSDm"]["tf"] == 1 and bot.sym["XAUUSDm"]["losses"] == 0
    bot2 = Scalper(ex, Journal(tmp_path), ["XAUUSDm"], lambda: True, news=None)
    assert bot2.sym["XAUUSDm"]["tf"] == 1
    assert json.loads((tmp_path / "state.json").read_text())["symbols"]["XAUUSDm"]["tf"] == 1


def test_oversized_min_lot_is_skipped_not_forced(env):
    ex, j, bot, clock, on = env
    rows = _rows_cross_up()
    rows = [(t, o * 100, h * 100, l * 100, c * 100) for t, o, h, l, c in rows]   # ATR كبير: أصغر لوت أكبر من اللازم
    ex.rows["M5"] = rows
    bot.tick()
    assert ex.placed == [] and "تُرك" in bot.sym["XAUUSDm"]["decision"]


def test_news_uses_disk_cache_when_feed_fails(tmp_path):
    from datetime import datetime, timezone
    t0 = 1_800_000_000
    ev = [{"title": "CPI", "country": "USD", "impact": "High", "date": datetime.fromtimestamp(t0 + 7200, timezone.utc).isoformat()}]
    cf = tmp_path / "news.json"
    ok = NewsFilter(fetch=lambda: ev, now=lambda: t0, cache_file=cf)
    assert ok.check()[0] is False and cf.exists()

    def boom():
        raise RuntimeError("down")
    later = NewsFilter(fetch=boom, now=lambda: t0 + 7200 - 600, cache_file=cf)       # بعد إعادة تشغيل والمصدر معطّل
    blocked, why, _ = later.check()
    assert blocked and "وقت خبر" in why                                               # يعرف الخبر من النسخة المحفوظة
    assert NewsFilter(fetch=boom, now=lambda: t0 + 10, cache_file=cf).check()[0] is False


def test_no_money_is_skipped_with_clear_reason_not_error(env):
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()

    def deny(*a, **k):
        raise RuntimeError("422 NO_MONEY Broker rejected the order: NO_MONEY (retcode 10019)")
    ex.place_sized = deny
    bot.tick()
    assert bot.sym["XAUUSDm"]["ticket"] is None and "الهامش" in bot.sym["XAUUSDm"]["decision"]
    assert _events(j, "skip") and not _events(j, "error")


def test_default_time_exit_is_12_bars_for_stalled_trades(tmp_path):
    ex = FakeEx()
    clock = {"t": 1_700_100_000.0}
    bot = Scalper(ex, Journal(tmp_path), ["XAUUSDm"], lambda: True, now=lambda: clock["t"], early_entry=False, structure=False, trail_mode="gap")      # الافتراضي 12 شمعة
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    assert len(ex.placed) == 1
    clock["t"] += 3 * 300 + 5                          # 15 دقيقة (السلوك القديم المبكر): لا إغلاق الآن
    bot.tick()
    assert ex.closed == [] and bot.sym["XAUUSDm"]["ticket"] is not None
    clock["t"] += 9 * 300                              # بعد 12 شمعة (ساعة): الصفقة الراكدة تُغلق
    bot.tick()
    assert len(ex.closed) == 1


def test_waits_for_broker_profit_instead_of_guessing_loss(env):
    """الخطأ الذي ظهر: صفقة رابحة سُجّلت خسارة لأن سجل الوسيط تأخر. الآن ننتظر ثم نستعمل الربح الحقيقي."""
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    tk = ex.next
    ex.pos.pop(tk)                                     # أُغلقت من الوسيط (وقف/هدف) والسجل لم يصل بعد
    for _ in range(20):                                # 40 ثانية بلا سجل: لا نتيجة ولا تغيير فريم
        clock["t"] += 2
        bot.tick()
    d = bot.sym["XAUUSDm"]
    assert d["ticket"] is not None and d["losses_total"] == 0 and d["losses"] == 0
    ex.profit[tk] = 2.97                               # وصل السجل: ربح حقيقي
    clock["t"] += 2
    bot.tick()
    assert d["ticket"] is None and d["wins"] == 1 and d["pnl"] == 2.97 and d["losses"] == 0
    assert j.read("trades.jsonl")[-1]["src"] == "broker"


def test_estimate_uses_last_price_when_broker_record_never_comes(env):
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    tk = ex.next
    d = bot.sym["XAUUSDm"]
    ex.price = d["entry"] + 1.0                        # السعر في صالحنا (شراء) عند آخر قراءة
    ex.pos[tk]["profit"] = 2.97                        # الربح العائم الذي يعرضه الوسيط للمركز
    clock["t"] += 3
    bot.tick()
    ex.pos.pop(tk)
    clock["t"] += 300                                  # تجاوز مهلة الانتظار والسجل لم يصل
    bot.tick()
    clock["t"] += 300
    bot.tick()
    assert d["ticket"] is None and d["wins"] == 1 and j.read("trades.jsonl")[-1]["src"] == "estimate"
    assert j.read("trades.jsonl")[-1]["profit"] == 2.97 and _events(j, "estimate")


def test_eurusd_also_blocked_by_eur_news_but_gold_is_not():
    from datetime import datetime, timezone
    from scalper.bot import news_ccys
    t0 = 1_800_000_000
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat()
    n = NewsFilter(30, 30, ("USD", "EUR"), fetch=lambda: [{"title": "ECB Rate", "country": "EUR", "impact": "High", "date": iso(t0)}],
                   now=lambda: t0 - 600)
    assert n.check(news_ccys("EURUSDm"))[0] is True
    assert n.check(news_ccys("XAUUSDm"))[0] is False


def test_trailing_works_from_broker_floating_profit_even_if_candles_fail(env):
    """سبب شكوى المستخدم المحتمل: شموع الدقيقة لا تصل لبعض الرموز فلا يتحدّث أعلى سعر ولا يتحرك الوقف."""
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    tk = ex.next
    d = bot.sym["XAUUSDm"]
    ex.bars_for = lambda s, since: ([], None, None)           # لا شموع دقيقة
    risk = abs(d["entry"] - d["sl0"])
    ex.pos[tk]["profit"] = 2.5 * risk * 100 * d["lots"]       # ربح عائم = 2.5R
    clock["t"] += 3
    bot.tick()
    assert ex.modified and ex.modified[-1][1] == pytest.approx(d["entry"] + 1.5 * risk, abs=0.02)      # أعلى 2.5R - فجوة 1R


def test_gap_stop_rules():
    assert L.gap_stop("buy", 100, 98, 101.9) is None                      # أقل من 1R
    assert L.gap_stop("buy", 100, 98, 102.0) == pytest.approx(100.04)       # 1R: يؤمَّن الدخول
    assert L.gap_stop("buy", 100, 98, 103.9) == pytest.approx(100.04)       # بين 1R و2R يبقى
    assert L.gap_stop("buy", 100, 98, 104.0) == pytest.approx(102.0)        # 2R: يلاحق بفارق 1R
    assert L.gap_stop("buy", 100, 98, 110.0) == pytest.approx(108.0)
    assert L.gap_stop("sell", 100, 102, 96.0) == pytest.approx(98.0)


def test_armed_trade_is_not_closed_by_time_but_stalled_one_is(env):
    ex, j, bot, clock, on = env
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    tk = ex.next
    d = bot.sym["XAUUSDm"]
    risk = abs(d["entry"] - d["sl0"])
    ex.price = d["entry"] + 1.2 * risk                  # ربح 1.2R: يُؤمَّن الدخول
    clock["t"] += 3
    bot.tick()
    assert d["stop"] >= d["entry"]
    clock["t"] += 10 * 300                              # أطول من المدة بكثير
    bot.tick()
    assert ex.closed == []                              # المؤمَّنة تُترك للوقف


def test_disabled_symbol_does_not_enter(tmp_path):
    ex = FakeEx()
    bot = Scalper(ex, Journal(tmp_path), ["XAUUSDm"], lambda: True, sym_on=lambda s: False, now=lambda: 1_700_100_000.0, early_entry=False, structure=False, trail_mode="gap")
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    assert ex.placed == [] and "معطّل" in bot.sym["XAUUSDm"]["decision"] and bot.view()["XAUUSDm"]["enabled"] is False


def test_early_entry_enters_on_forming_bar_once(tmp_path):
    ex = FakeEx()
    bot = Scalper(ex, Journal(tmp_path), ["XAUUSDm"], lambda: True, now=lambda: 1_700_100_000.0, structure=False)      # الدخول المبكر افتراضي
    rows = _rows_cross_up(n=60)
    ex.rows["M5"] = rows[:-2] + [rows[-2][:1] + (100.0, 100.5, 99.5, 100.0)] + [rows[-1]]     # التقاطع يقع على الشمعة الأخيرة الجارية
    ex.rows["M5"][-1] = (rows[-1][0], 100.0, 110.5, 99.5, 110.0)
    bot.tick()
    assert len(ex.placed) == 1 and ex.placed[0][1] == "buy"


def test_structure_levels_buy_stop_below_swing_low_and_target_at_swing_high():
    highs = [100.0] * 20 + [100, 102, 110, 102, 100] + [100] * 5 + [101, 101.5]
    lows = [h - 1 for h in highs]
    lows[-4] = 96.0                                   # قاع حديث
    price, a = 101.0, 2.0
    sl, tp, r, why = L.structure_levels("buy", price, highs, lows, a)
    assert why is None and abs(sl - (96.0 - 0.25 * a)) < 1e-9
    assert abs(tp - 110.0) < 1e-9 and r > 1.5


def test_structure_levels_never_skips_far_stop_uses_nearer_pivot_or_atr_fallback():
    n = 40
    highs = [100.0] * n; lows = [99.0] * n; lows[-3] = 80.0            # آخر قاع بعيد جداً، بلا بروز مناسب
    sl, tp, r, why = L.structure_levels("buy", 100.0, highs, lows, 2.0)
    assert why is None and abs((100.0 - sl) - L.SW_FALLBACK * 2.0) < 1e-9
    lows2 = list(lows); lows2[-20] = 96.0; lows2[-19] = lows2[-21] = 98.0    # بروز أقرب وضمن الحد
    sl2, _, _, why2 = L.structure_levels("buy", 100.0, highs, lows2, 2.0)
    assert why2 is None and abs(sl2 - (96.0 - 0.25 * 2.0)) < 1e-9
    lows3 = [99.9] * n
    sl3, tp3, r3, _ = L.structure_levels("buy", 100.0, highs, lows3, 2.0)
    assert abs((100.0 - sl3) - 0.8 * 2.0) < 1e-9 and r3 == L.TP_FALLBACK_R


def test_gap_stop_arms_earlier_with_smaller_arm1():
    assert L.gap_stop("buy", 100, 98, 101.2, arm1=0.5) is not None
    assert L.gap_stop("buy", 100, 98, 101.2) is None


def test_bot_uses_structure_levels_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "structure_levels", lambda side, price, h, l, a, rr: (price - 3.0, price + 4.5, 1.5, None))
    ex = FakeEx()
    bot = Scalper(ex, Journal(tmp_path), ["XAUUSDm"], lambda: True, now=lambda: 1_700_100_000.0, early_entry=False)
    ex.rows["M5"] = _rows_cross_up(n=60)
    bot.tick()
    d = bot.sym["XAUUSDm"]
    assert len(ex.placed) == 1 and d["sl0"] < d["entry"] < d["tp"] and abs(d["arm1"] - 0.75) < 1e-9


def test_fixed_frame_mode_overrides_auto_escalation(tmp_path):
    ex = FakeEx()
    bot = Scalper(ex, Journal(tmp_path), ["XAUUSDm"], lambda: True, now=lambda: 1_700_100_000.0, early_entry=False, structure=False, trail_mode="gap",
                  frame_mode=lambda: "H1")
    ex.rows["H1"] = _rows_cross_up(n=60)
    bot.tick()
    assert bot.sym["XAUUSDm"]["tf"] == 2 and len(ex.placed) == 1


def test_dollar_trail_activates_at_act_and_follows_with_gap():
    assert L.dollar_trail("buy", 100.0, 105.9, 6.0, 3.0) is None
    assert abs(L.dollar_trail("buy", 100.0, 108.0, 6.0, 3.0) - 105.0) < 1e-9
    assert abs(L.dollar_trail("sell", 100.0, 92.0, 6.0, 3.0) - 95.0) < 1e-9


def test_bot_dollar_trail_follows_3_behind_after_6_in_min_lot_price_units(env):
    ex, j, bot, clock, on = env
    bot.trail_mode = "dollar"
    ex.rows["M5"] = _rows_cross_up()
    bot.tick()
    tk = ex.next
    d = bot.sym["XAUUSDm"]
    ex.bars_for = lambda s, since: ([], None, None)
    ex.pos[tk]["profit"] = 5.0 * 100 * d["lots"]            # حركة 5 بالسعر: قبل التفعيل (6)
    clock["t"] += 3
    bot.tick()
    assert not ex.modified
    ex.pos[tk]["profit"] = 8.0 * 100 * d["lots"]            # حركة 8: الوقف عند 8-3 = 5 فوق الدخول
    clock["t"] += 3
    bot.tick()
    assert ex.modified and ex.modified[-1][1] == pytest.approx(d["entry"] + 5.0, abs=0.02)
