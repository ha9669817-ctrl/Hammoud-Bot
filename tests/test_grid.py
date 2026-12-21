import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from grid import logic as G  # noqa: E402
from grid.bot import GridBot  # noqa: E402
from scalper.journal import Journal  # noqa: E402


# ---------------- المنطق ----------------
def test_bollinger_and_atr_basic():
    closes = [100.0] * 19 + [110.0]
    up, mid, lo = G.bollinger(closes)
    assert mid == pytest.approx(100.5) and up > mid > lo
    assert G.atr([2.0] * 30, [1.0] * 30, [1.5] * 30) == pytest.approx(1.0)
    assert G.atr([1.0], [1.0], [1.0]) == 0.0


def test_classify_trend_four_states():
    up = [100 + i * 0.1 for i in range(250)]
    dn = [200 - i * 0.1 for i in range(250)]
    assert G.classify_trend(up, up[-60:]) == "UP"
    assert G.classify_trend(dn, dn[-60:]) == "DOWN"
    assert G.classify_trend(up[:100], up[-60:]) is None
    h1_up_but_falling = up[:240] + [up[239] - 0.5 * k for k in range(1, 11)]       # فوق EMA200 لكن MACD سلبي
    assert G.classify_trend(h1_up_but_falling, dn[-60:]) == "EARLY_DOWN"


def test_entry_signal_buy_sell_and_none():
    side, sl, tp = G.entry_signal(95.0, 110.0, 100.0, 96.0, "UP", 0.0, 0.0, 2.0, 94.0, 105.0)
    assert side == "buy" and sl == pytest.approx(93.0) and tp == 100.0
    side, sl, tp = G.entry_signal(112.0, 110.0, 100.0, 96.0, "DOWN", 0.0, 0.0, 2.0, 94.0, 111.0)
    assert side == "sell" and sl == pytest.approx(112.0) and tp == 100.0
    assert G.entry_signal(95.0, 110.0, 100.0, 96.0, "DOWN", 0.0, 0.1, 2.0, 94.0, 105.0)[0] is None   # ترند هابط بلا إرهاق


def test_grid_add_and_lots():
    assert G.grid_add("buy", [100.0], 97.9) == 2 and G.grid_add("buy", [100.0], 98.5) is None
    assert G.grid_add("sell", [100.0, 102.0], 104.1) == 3
    assert G.grid_add("buy", [1, 2, 3, 4], 0) is None                      # بلغ الحد الأقصى
    assert [G.grid_lot(0.05, n) for n in (1, 2, 3)] == [0.05, 0.07, 0.1]


def test_trail_stop_price_steps_and_direction():
    assert G.trail_stop_price("buy", 100.0, 0.05, 140.0, 0.0) is None
    new = G.trail_stop_price("buy", 100.0, 0.05, 160.0, 99.0)             # يقفل 50 سنت = 0.5$ على 0.05 لوت = 0.1 سعر
    assert new == pytest.approx(100.1)
    assert G.trail_stop_price("sell", 100.0, 0.05, 160.0, 0.0) == pytest.approx(99.9)


def test_basket_action():
    P = lambda s, p: {"side": s, "profit": p}      # noqa: E731
    assert G.basket_action([P("buy", 300), P("buy", 250)], 90, 100) == "tp"
    assert G.basket_action([P("buy", 50), P("sell", -400)], 101, 100) == "buys"
    assert G.basket_action([P("sell", 50)], 99, 100) == "sells"
    assert G.basket_action([P("buy", -10)], 101, 100) is None and G.basket_action([], 1, 1) is None


# ---------------- البوت ----------------
class Store:
    def __init__(self):
        self.d = {}

    def meta_get(self, k, default=None):
        return self.d.get(k, default)

    def meta_set(self, k, v):
        self.d[k] = v


class FakeClient:
    def __init__(self, ex): self.ex = ex
    def account_info(self): return {"balance": self.ex.balance, "equity": self.ex.equity, "currency": "USD"}


class FakeEx:
    symbol = "XAUUSDm"

    def __init__(self):
        self.balance = self.equity = 50.0
        self.client = FakeClient(self)
        self.pos, self.placed, self.closed, self.modified, self.n = [], [], [], [], 0
        self.rows = {}

    def positions_raw(self): return list(self.pos)
    def price_digits(self, s): return 2
    def candle_rows(self, tf, count, symbol=None): return self.rows[tf][-count:]

    def place_sized(self, symbol, side, lots, sl, tp=None):
        self.n += 1
        self.placed.append((side, lots, sl, tp))
        self.pos.append({"ticket": 500 + self.n, "symbol": symbol, "side": side, "volume": lots, "openPrice": 100.0, "stopLoss": sl, "profit": 0.0})
        return 500 + self.n

    def close_position(self, ticket):
        self.closed.append(ticket)
        self.pos = [p for p in self.pos if p["ticket"] != ticket]

    def modify_sl(self, ticket, sl): self.modified.append((ticket, sl))


def _m5_dip(n=60):
    """هدوء ثم هبوط حاد في الشمعة الأخيرة تحت الحد السفلي لبولينجر دون أن تكون شاذة."""
    rows = []
    for i in range(n):
        c = 100.0 + (0.2 if i % 2 else -0.2)
        rows.append((1_700_000_000 + i * 300, c, c + 0.5, c - 0.5, c))
    rows[-1] = (rows[-1][0], 100.0, 100.3, 98.3, 98.5)
    return rows


@pytest.fixture
def env(tmp_path):
    ex, st, clock, on = FakeEx(), Store(), {"t": 1_700_100_000.0}, {"v": True}
    st.meta_set("grid_session", False); st.meta_set("grid_rr", 0); st.meta_set("grid_safety", True)
    ex.rows["M5"] = _m5_dip()
    ex.rows["H1"] = [(i, 1, 1, 1, 100.0 + i * 0.1) for i in range(250)]
    ex.rows["M15"] = [(i, 1, 1, 1, 100.0 + i * 0.1) for i in range(250)]
    bot = GridBot(ex, Journal(tmp_path), st, lambda: on["v"], now=lambda: clock["t"])
    return ex, st, bot, clock, on


def _step(clock, bot, dt=5):
    clock["t"] += dt
    bot.tick()


def test_entry_buy_on_lower_band_with_uptrend(env):
    ex, st, bot, clock, on = env
    _step(clock, bot)
    assert ex.placed and ex.placed[0][0] == "buy" and ex.placed[0][1] == 0.05
    assert ex.placed[0][2] < 98.3 and ex.placed[0][3] > 98.5               # وقف تحت القاع وهدف عند المتوسط
    assert bot.tickets == {"501"} and st.d["grid_state"]["tickets"] == ["501"]


def test_disabled_bot_opens_nothing_but_manages_existing(env):
    ex, st, bot, clock, on = env
    on["v"] = False
    _step(clock, bot)
    assert ex.placed == []
    on["v"] = True
    _step(clock, bot)
    on["v"] = False
    ex.pos[0]["profit"] = 6.0                                              # 6$ = 600 سنت ≥ هدف السلة 500
    ex.rows["M5"][-1] = (ex.rows["M5"][-1][0], 100.0, 100.3, 99.9, 100.1)   # شمعة عادية
    _step(clock, bot)
    assert ex.closed == [501]                                              # أُغلقت صفقته رغم الإيقاف


def test_usd_account_converts_profit_to_cents_and_trails(env):
    ex, st, bot, clock, on = env
    _step(clock, bot)
    ex.rows["M5"][-1] = (ex.rows["M5"][-1][0], 100.0, 100.3, 99.9, 100.1)
    ex.pos[0]["profit"] = 1.6                                              # 1.6$ = 160 سنت ≥ 150 ← تريلينغ
    _step(clock, bot)
    assert ex.modified and ex.modified[0][0] == 501 and ex.modified[0][1] == pytest.approx(100.1)


def test_drawdown_breaker_closes_all_and_starts_cooldown(env):
    ex, st, bot, clock, on = env
    _step(clock, bot)
    ex.equity = 30.0                                                       # هبوط 40% عن القمة 50 ≥ 25%
    _step(clock, bot)
    assert ex.closed == [501] and bot.cooldown_until > clock["t"]
    ex.rows["M5"] = _m5_dip()
    _step(clock, bot)
    assert len(ex.placed) == 1                                             # لا دخول أثناء التهدئة


def test_ignores_foreign_positions_and_records_closed_result(env):
    ex, st, bot, clock, on = env
    ex.pos.append({"ticket": 999, "symbol": "XAUUSDm", "side": "sell", "volume": 0.01, "openPrice": 90.0, "profit": -50.0})
    ex.rows["M5"][-1] = (ex.rows["M5"][-1][0], 100.0, 100.3, 99.9, 100.1)
    _step(clock, bot)
    assert ex.placed == [] and bot.tickets == set()                        # صفقة بوت آخر لا تُدار
    ex.rows["M5"] = _m5_dip()
    _step(clock, bot)
    assert bot.tickets == {"501"}
    ex.pos = [p for p in ex.pos if p["ticket"] == 999]                     # أُغلقت صفقتنا (وقف/هدف)
    _step(clock, bot)
    assert bot.tickets == {"501"} and len(ex.placed) == 1                  # غياب واحد لا يكفي ولا دخول مكرر
    ex.rows["M5"][-1] = (ex.rows["M5"][-1][0], 100.0, 100.3, 99.9, 100.1)
    _step(clock, bot)
    assert bot.tickets == set() and bot.view()["wins"] + bot.view()["losses"] == 1


def test_lot_setting_and_smart_stop():
    from grid import logic as G
    hi, lo = [101.0] * 40, [99.0] * 40
    sl = G.smart_stop("buy", 100.0, 0.5, hi, lo)
    assert 100.0 - sl >= 6.25 and sl < 99.0                 # يغطي الشبكة (3 خطوات) وخلف القاع
    assert G.smart_stop("sell", 100.0, 0.5, hi, lo) >= 106.25
    assert G.levels_for_risk(0.05, 8.0, 48) == 1            # رصيد صغير: صفقة واحدة
    assert G.levels_for_risk(0.05, 8.0, 5000) == 4


def test_lot_setting_from_store(env):
    ex, st, bot, clock, on = env
    assert bot.base_lot == 0.05
    st.meta_set("grid_lot", 0.1)
    assert bot.base_lot == 0.1


def test_basket_tp_and_daily_target_settings(env):
    from grid import logic as G
    ex, st, bot, clock, on = env
    assert bot.basket_tp == 5.0 and bot.daily_target == 0
    st.meta_set("grid_basket_tp", 12); st.meta_set("grid_daily_target", 20)
    assert bot.basket_tp == 12 and bot.daily_target == 20
    pos = [{"side": "buy", "profit": 600.0}]
    assert G.basket_action(pos, 1.0, 9.0, 1200) is None and G.basket_action(pos, 1.0, 9.0) == "tp"


def test_three_consecutive_losses_stop_only_that_bot(env):
    ex, st, bot, clock, on = env
    assert bot.own_on
    for i in range(3):
        bot.tickets.add(f"x{i}"); bot.last_profit[f"x{i}"] = -50.0
        bot._closed(f"x{i}")
    assert not bot.own_on and bot.streak == 0
    st.meta_set(f"{bot.key}_enabled", True)
    bot.tickets.add("w"); bot.last_profit["w"] = 40.0; bot._closed("w")
    assert bot.own_on and bot.streak == 0


def test_second_bot_has_own_state_and_atr_step(env):
    from grid.bot import GridBot
    ex, st, bot, clock, on = env
    b2 = GridBot(ex, bot.j, st, lambda: True, symbol="US30m", key="grid2", step=None, now=lambda: clock["t"])
    st.meta_set("grid2_lot", 0.3)
    assert b2.base_lot == 0.3 and bot.base_lot != 0.3 and b2.fixed_step is None


def test_session_filter_and_flat_detection():
    import calendar
    from grid import logic as G
    ts = lambda d, h, m=0: calendar.timegm((2026, 12, d, h, m, 0))
    assert G.session_state(ts(21, 3))[0] is False            # الاثنين 3 فجراً: آسيا
    assert G.session_state(ts(21, 7, 5))[0] is False         # أول دقائق لندن
    assert G.session_state(ts(21, 9)) == (True, "لندن")
    assert G.session_state(ts(21, 14))[1] == "تداخل لندن/نيويورك"
    assert G.session_state(ts(21, 21))[0] is False
    assert G.session_state(ts(25, 19, 30))[0] is False       # الجمعة المتأخرة
    assert G.session_state(ts(19, 10))[0] is False           # سبت
    assert G.session_state(ts(21, 10), "index")[0] is False and G.session_state(ts(21, 15), "index")[0] is True
    wide = [2.0] * 48 + [0.5] * 12
    assert G.is_flat([r for r in wide], [0.0] * 60) is True and G.is_flat([2.0] * 60, [0.0] * 60) is False


def test_session_awareness_never_blocks_entry(env):
    ex, st, bot, clock, on = env
    st.meta_set("grid_session", True)                 # 22:00 UTC خارج الجلسة، ومع ذلك يدخل
    _step(clock, bot)
    assert len(ex.placed) == 1


def test_liquidity_sweep_and_mtf_vote():
    import calendar
    from grid import logic as G
    ts = calendar.timegm((2026, 12, 21, 8, 0, 0))
    assert G.session_burst(ts) == "افتتاح لندن" and G.session_burst(ts + 3 * 3600) is None
    hi, lo, cl = [101.0] * 30, [99.0] * 30, [100.0] * 30
    hi[-1], lo[-1], cl[-1] = 104.0, 100.2, 103.8              # كسر للأعلى بشمعة كبيرة
    assert G.liquidity_sweep(hi, lo, cl, 1.0) == "buy"
    cl[-1] = 100.5
    assert G.liquidity_sweep(hi, lo, cl, 1.0) is None
    up = [100 + i * 0.5 for i in range(80)]
    assert G.frame_vote(up) == 1 and G.mtf_confirms("buy", up, up, [1.0] * 80) is True and G.mtf_confirms("sell", up, up, up) is False


def test_liquidity_closes_opposite_and_enters_fast(env):
    import calendar
    ex, st, bot, clock, on = env
    st.meta_set("grid_session", True)
    clock["t"] = calendar.timegm((2026, 12, 21, 8, 0, 0))
    ex.pos.append({"ticket": 700, "symbol": "XAUUSDm", "side": "sell", "volume": 0.05, "openPrice": 100.0, "profit": 1.0})
    bot.tickets.add("700")
    rows = [(i, 100, 101.0, 99.0, 100.0) for i in range(59)] + [(59, 100.0, 104.0, 99.5, 103.8)]
    ex.rows["M5"] = rows
    up = [(i, 1, 1, 1, 100.0 + i * 0.5) for i in range(250)]
    ex.rows["H1"] = ex.rows["M15"] = up
    for _ in range(2):
        _step(clock, bot, dt=61)
    assert 700 in ex.closed and any(o[0] == "buy" for o in ex.placed)


def test_rr_target_is_multiple_of_stop_and_basket_close_disabled(env):
    ex, st, bot, clock, on = env
    st.meta_set("grid_rr", 3.0)
    assert bot.rr == 3.0
    _step(clock, bot)
    sl, tp = ex.placed[0][2], ex.placed[0][3]
    entry = ex.rows["M5"][-1][4]
    assert abs((tp - entry) / (entry - sl) - 3.0) < 0.05


def test_symbol_kind_gold_is_not_index(env):
    ex, st, bot, clock, on = env
    assert bot.kind == "gold"
    from grid.bot import GridBot
    assert GridBot(ex, bot.j, st, lambda: True, symbol="US30m", key="g9").kind == "index"


def test_basket_defaults_per_bot(env):
    ex, st, bot, clock, on = env
    from grid.bot import GridBot
    g = GridBot(ex, bot.j, st, lambda: True, symbol="XAUUSDm", key="g8", basket_default=10.0)
    u = GridBot(ex, bot.j, st, lambda: True, symbol="US30m", key="g9", basket_default=7.0)
    assert g.basket_tp == 10.0 and u.basket_tp == 7.0 and g.rr == 0


def test_buy_skipped_when_two_frames_are_bearish(env):
    ex, st, bot, clock, on = env
    st.meta_set("grid_guard", True)
    dn = [(i, 1, 1, 1, 400.0 - i * 0.5) for i in range(250)]
    ex.rows["M15"] = dn                                  # M15 + M5 (الهابط) ضد الشراء
    _step(clock, bot, dt=61)
    assert ex.placed == [] and "الفريمات" in bot.state["decision"]


def test_target_is_at_least_1_5x_the_stop(env):
    ex, st, bot, clock, on = env
    _step(clock, bot)
    side, lots, sl, tp = ex.placed[0]
    entry = ex.rows["M5"][-1][4]
    assert abs(tp - entry) >= 1.5 * abs(entry - sl) - 0.01


def test_no_self_initiated_closes_by_default(env):
    ex, st, bot, clock, on = env
    st.meta_set("grid_safety", False)
    ex.balance = ex.equity = 100.0
    ex.pos.append({"ticket": 501, "symbol": "XAUUSDm", "side": "buy", "volume": 0.05, "openPrice": 100.0, "profit": -80.0})
    bot.tickets.add("501")
    _step(clock, bot)
    assert ex.closed == []                              # الدروداون الكبير لا يغلق شيئاً: الوقف أو إجمالي السلة فقط
