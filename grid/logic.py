"""منطق «الشبكة الاستراتيجية» (BB Grid Strategic): دوال نقية بلا اتصال بالوسيط. كل القيم المالية بالسنت (USC)."""
import math
import time

BB_PERIOD, BB_STD = 20, 2.0
BASE_LOT, MARTINGALE_MULT, GRID_STEP_PRICE, MAX_LEVELS = 0.05, 1.4, 2.0, 4
BASKET_TP_USC = 500.0
MAX_DD_PCT, EMERGENCY_SL_PCT = 25.0, 40.0
SPIKE_MULT, ATR_PERIOD = 2.5, 14
TRAILING_TRIGGER_USC, TRAILING_LOCK_STEP_USC, TRAILING_JUMP_USC = 150.0, 50.0, 100.0
WHIPSAW_COOLDOWN_SEC = 600
SWING_LOOKBACK = 10


def ema(closes, n):
    if len(closes) < n:
        return closes[-1]
    k, e = 2.0 / (n + 1), sum(closes[:n]) / n
    for p in closes[n:]:
        e = p * k + e * (1 - k)
    return e


def macd(closes):
    return 0.0 if len(closes) < 26 else ema(closes, 12) - ema(closes, 26)


def bollinger(closes, period=BB_PERIOD, k=BB_STD):
    """(upper, sma, lower)؛ الانحراف المعياري للمجتمع (قسمة على period) كما في الكود الأصلي."""
    if len(closes) < period:
        return 0.0, 0.0, 0.0
    w = closes[-period:]
    m = sum(w) / period
    sd = math.sqrt(sum((x - m) ** 2 for x in w) / period)
    return m + k * sd, m, m - k * sd


def atr(highs, lows, closes, period=ATR_PERIOD):
    """ATR بتمهيد Wilder."""
    if len(closes) < period + 1:
        return 0.0
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])) for i in range(1, len(closes))]
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a


def swing_levels(highs, lows, lookback=SWING_LOOKBACK):
    return min(lows[-lookback:]), max(highs[-lookback:])


def classify_trend(h1_closes, m15_closes):
    """UP / EARLY_DOWN (سعر فوق EMA200 على الساعة لكن زخم هابط) / DOWN / EARLY_UP؛ None إن لم تكفِ الشموع."""
    if len(h1_closes) < 200 or len(m15_closes) < 50:
        return None
    if h1_closes[-1] > ema(h1_closes, 200):
        return "EARLY_DOWN" if (macd(h1_closes) < 0 and ema(m15_closes, 20) < ema(m15_closes, 50)) else "UP"
    return "EARLY_UP" if (macd(h1_closes) > 0 and ema(m15_closes, 20) > ema(m15_closes, 50)) else "DOWN"


def entry_signal(price, upper, sma, lower, trend, macd_now, macd_prev, a, swing_low, swing_high):
    """(side, sl, tp) أو (None, None, None). شراء عند الحد السفلي لبولينجر، وبيع عند العلوي، بإذن الترند أو إرهاق الزخم."""
    exhausted_down, exhausted_up = macd_now > macd_prev, macd_now < macd_prev
    if price <= lower and (trend in ("UP", "EARLY_UP") or exhausted_down):
        tp = sma if (sma - price) >= max(1.0, a * 0.8) else upper
        return "buy", swing_low - a * 0.5, tp
    if price >= upper and (trend in ("DOWN", "EARLY_DOWN") or exhausted_up):
        tp = sma if (price - sma) >= max(1.0, a * 0.8) else lower
        return "sell", swing_high + a * 0.5, tp
    return None, None, None


def smart_stop(side, price, a, highs, lows, step=GRID_STEP_PRICE):
    """وقف ذكي: خلف أقرب قاع/قمة مهمة (30 شمعة) + هامش ATR، ويغطي الشبكة كلها.
    المسافة: لا تقل عن 2.5×ATR ولا عن 3 خطوات شبكة، ولا تزيد عن 6×ATR."""
    sw_low, sw_high = min(lows[-30:]), max(highs[-30:])
    base = (price - sw_low) if side == "buy" else (sw_high - price)
    dist = max(base + a * 0.5, 2.5 * a, 3 * step + a * 0.5)
    dist = min(dist, max(6 * a, 3 * step + a * 0.5))
    return price - dist if side == "buy" else price + dist


def levels_for_risk(base_lot, dist, balance_usd, budget_pct=40.0, step=GRID_STEP_PRICE, max_levels=MAX_LEVELS, contract=100.0):
    """أكبر عدد صفقات (1..4) بحيث خسارة الوقف المشترك لا تتجاوز budget_pct% من الرصيد."""
    best = 1
    for n in range(1, max_levels + 1):
        loss = sum(grid_lot(base_lot, l) * (dist - (l - 1) * step) * contract for l in range(1, n + 1))
        if loss <= balance_usd * budget_pct / 100:
            best = n
    return best


def grid_lot(base, level):
    return round(base * MARTINGALE_MULT ** (level - 1), 2)


def grid_add(side, entries, price, step=GRID_STEP_PRICE, max_levels=MAX_LEVELS):
    """المستوى التالي (رقم) إن كان السعر ابتعد step ضد أسوأ دخول، وإلا None."""
    if not entries or len(entries) >= max_levels:
        return None
    if side == "buy" and price <= min(entries) - step:
        return len(entries) + 1
    if side == "sell" and price >= max(entries) + step:
        return len(entries) + 1
    return None


def trail_stop_price(side, entry, volume, profit_usc, current_sl, contract=100.0, min_move=0.20):
    """وقف متدرج: بعد ربح 150 سنت يقفل 50 سنت لكل 100 سنت إضافية. يعيد وقفاً جديداً أو None."""
    if profit_usc < TRAILING_TRIGGER_USC:
        return None
    lock = int((profit_usc - 50.0) // TRAILING_JUMP_USC) * TRAILING_LOCK_STEP_USC
    if lock <= 0 or volume <= 0:
        return None
    diff = (lock / 100.0) / (volume * contract)          # سعر = دولار ÷ (لوت × حجم العقد 100)
    if side == "buy":
        new = entry + diff
        return new if new > current_sl + min_move else None
    new = entry - diff
    return new if (current_sl == 0 or new < current_sl - min_move) else None


def basket_action(positions, price, sma, tp_usc=BASKET_TP_USC):
    """'tp' (إغلاق الكل)، 'buys' أو 'sells' (إغلاق جهة واحدة عند المتوسط)، أو None. positions: [{side, profit}] بالسنت."""
    if not positions:
        return None
    if sum(p["profit"] for p in positions) >= tp_usc:
        return "tp"
    buys = [p for p in positions if p["side"] == "buy"]
    sells = [p for p in positions if p["side"] == "sell"]
    if buys and price >= sma and sum(p["profit"] for p in buys) > 0:
        return "buys"
    if sells and price <= sma and sum(p["profit"] for p in sells) > 0:
        return "sells"
    return None


# ---------- وعي بالوقت (UTC؛ الأوقات تقريبية وتتحرك ساعة مع التوقيت الصيفي) ----------
SESSIONS = {
    "gold": (7 * 60 + 15, 20 * 60),        # لندن 07:00 → إغلاق نيويورك 20:00 (نتخطى أول 15 د من الافتتاح)
    "index": (13 * 60 + 35, 20 * 60),      # افتتاح نيويورك لمؤشر US30 (نتخطى أول 5 د)
}


def session_state(ts, kind="gold"):
    """(مسموح, السبب). يمنع الدخول الجديد خارج السيولة، في عطلة الأسبوع، وآخر ساعات الجمعة."""
    t = time.gmtime(ts)
    wd, mins = t.tm_wday, t.tm_hour * 60 + t.tm_min          # الاثنين=0
    if wd >= 5 or (wd == 4 and mins >= 19 * 60):
        return False, "عطلة الأسبوع/آخر الجمعة"
    lo, hi = SESSIONS.get(kind, SESSIONS["gold"])
    if mins < lo:
        return False, f"خارج السيولة: يفتح {lo // 60:02d}:{lo % 60:02d} UTC"
    if mins >= hi:
        return False, "انتهت جلسة نيويورك: بلا دخول جديد"
    label = "تداخل لندن/نيويورك" if (kind == "gold" and 12 * 60 <= mins < 16 * 60) else ("نيويورك" if mins >= 13 * 60 else "لندن")
    return True, label


def is_flat(highs, lows, recent=12):
    """سوق راكد: متوسط مدى آخر 12 شمعة أقل من نصف متوسط المدى الأطول."""
    rng = [h - l for h, l in zip(highs, lows)]
    if len(rng) < recent + 20:
        return False
    return (sum(rng[-recent:]) / recent) < 0.5 * (sum(rng) / len(rng))


MIN_RR = 1.5
BURST_MIN = 90
BURST_STARTS = {"gold": (7 * 60, 13 * 60 + 30), "index": (13 * 60 + 30,)}


def session_burst(ts, kind="gold"):
    """اسم افتتاح السيولة إن كنا في أول 90 دقيقة منه، وإلا None (UTC، تقريبي)."""
    t = time.gmtime(ts)
    if t.tm_wday >= 5:
        return None
    mins = t.tm_hour * 60 + t.tm_min
    for st in BURST_STARTS.get(kind, ()):
        if 0 <= mins - st < BURST_MIN:
            return "افتتاح لندن" if st < 12 * 60 else "افتتاح نيويورك"
    return None


def flips_with_liquidity(side, trend, price, sma, macd_now, macd_prev):
    """صفقتنا عكس الاتجاه والزخم يؤكد الاتجاه الجديد؟"""
    if side == "sell" and trend in ("UP", "EARLY_UP"):
        return macd_now > macd_prev and price > sma
    if side == "buy" and trend in ("DOWN", "EARLY_DOWN"):
        return macd_now < macd_prev and price < sma
    return False


def liquidity_sweep(highs, lows, closes, a, lookback=20, min_mult=1.2, max_mult=4.0):
    """سحب سيولة قوي على الشمعة الجارية: كسر أعلى/أدنى 20 شمعة بشمعة كبيرة وإغلاق خلف المستوى.
    يعيد اتجاه السيولة 'buy' (كسر للأعلى) أو 'sell' (كسر للأسفل) أو None."""
    if len(closes) < lookback + 2 or a <= 0:
        return None
    rng = highs[-1] - lows[-1]
    if not (min_mult * a <= rng <= max_mult * a):
        return None
    if closes[-1] > max(highs[-1 - lookback:-1]):
        return "buy"
    if closes[-1] < min(lows[-1 - lookback:-1]):
        return "sell"
    return None


def frame_vote(closes):
    """+1 صاعد / -1 هابط / 0 غير واضح لفريم واحد (السعر مقابل EMA20 وزخم MACD)."""
    if len(closes) < 40:
        return 0
    e, m, mp = ema(closes, 20), macd(closes), macd(closes[:-1])
    if closes[-1] > e and m >= mp:
        return 1
    if closes[-1] < e and m <= mp:
        return -1
    return 0


def mtf_confirms(direction, m5, m15, h1, need=2):
    """هل ≥ need من الفريمات (M5/M15/H1) تؤيد اتجاه السيولة؟"""
    want = 1 if direction == "buy" else -1
    return sum(1 for c in (m5, m15, h1) if frame_vote(c) == want) >= need
