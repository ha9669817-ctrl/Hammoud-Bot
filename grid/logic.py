"""منطق «الشبكة الاستراتيجية» (BB Grid Strategic): دوال نقية بلا اتصال بالوسيط. كل القيم المالية بالسنت (USC)."""
import math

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
