"""H4 Zone Retest (تحويل لبايثون من H4_Zone_Retest_M5_Fixed.mq5) — شراء فقط كما في النسخة الأصلية (جهة البيع معطّلة بتعليق).

الفكرة: منطقة = أعلى/أدنى شمعة اليوم السابق. شمعة M5 تغلق فوق أعلى المنطقة بجسم قوي ← ننتظر عودة السعر للمنطقة (إعادة اختبار)
ثم شراء بشرط EMA50/EMA200 على الساعة. وقف 1.5×ATR(H1) وهدف 3×ATR، وتريلينغ بعد 200 نقطة وتعادل بعد 300 نقطة.
غير منفّذ هنا: فلتر الأخبار (يحتاج تقويم MT5)، فحص السبريد (لا يتوفر في المحاكي).
"""
import time
from datetime import datetime, timezone
from tickerall import Tickerall

api = Tickerall(api_key="x")
SYMBOL = "XAUUSD.c"
LOTS = 0.10
POINT = 0.01
SPREAD = 0.30                       # لتقدير bid من سعر الإغلاق
SESSION = (7, 22)                   # ساعات السيرفر (UTC هنا)، USE_SESSION=False لإلغائه
USE_SESSION = True
MAX_WAIT_S = 24 * 3600
BODY_PCT, MIN_BREAK_POINTS = 50.0, 200.0
EMA_FAST, EMA_SLOW = 50, 200
ATR_N, SL_MULT, TP_MULT = 14, 1.5, 3.0
TRAIL_START, TRAIL_STEP, BE_POINTS = 200.0, 100.0, 300.0
POLL_S = 5


def ema(closes, n):
    if len(closes) < n:
        return None
    k, e = 2.0 / (n + 1), sum(closes[:n]) / n
    for p in closes[n:]:
        e = p * k + e * (1 - k)
    return e


def atr_sma(c, n):                  # ATR في MT5 = متوسط بسيط لـ TR على الشموع المغلقة
    trs = [max(c[i].high - c[i].low, abs(c[i].high - c[i - 1].close), abs(c[i].low - c[i - 1].close)) for i in range(1, len(c))]
    return sum(trs[-n:]) / n if len(trs) >= n else None


acc = api.sessions.start(broker="mt5", server="x", account=1, password="x").account_id
zone_day, zone_hi, zone_lo = None, 0.0, 0.0
waiting, break_t, last_m5 = False, 0.0, None

while True:
    try:
        now = time.time()
        hour = datetime.fromtimestamp(now, timezone.utc).hour
        if USE_SESSION and not (SESSION[0] <= hour <= SESSION[1]):
            time.sleep(POLL_S)
            continue
        st = api.accounts.get(acc)
        mine = [p for p in st.positions if p.symbol == SYMBOL]
        m1 = api.candles.get(account_id=acc, symbol=SYMBOL, count=2, timeframe="M1")
        price = m1[-1].close
        bid, ask = price - SPREAD / 2, price + SPREAD / 2

        # منطقة اليوم السابق
        d1 = api.candles.get(account_id=acc, symbol=SYMBOL, count=3, timeframe="D1")
        if len(d1) >= 2 and d1[-2].time != zone_day:
            zone_day, zone_hi, zone_lo = d1[-2].time, d1[-2].high, d1[-2].low
            waiting = False

        # شمعة M5 جديدة: فحص الاختراق
        m5 = api.candles.get(account_id=acc, symbol=SYMBOL, count=3, timeframe="M5")
        if len(m5) >= 2 and zone_hi > 0 and m5[-1].time != last_m5:
            last_m5 = m5[-1].time
            c = m5[-2]
            body, rng = abs(c.close - c.open) / POINT, (c.high - c.low) / POINT
            ok = (rng > 0 and body >= BODY_PCT / 100.0 * rng) or body >= MIN_BREAK_POINTS
            if c.close > zone_hi and c.open <= zone_hi and ok:
                waiting, break_t = True, now
        if waiting and now - break_t > MAX_WAIT_S:
            waiting = False

        # إعادة الاختبار والدخول (شراء فقط)
        if waiting and zone_hi > 0:
            h1 = api.candles.get(account_id=acc, symbol=SYMBOL, count=260, timeframe="H1")
            closed = [x.close for x in h1[:-1]]
            ef, es = ema(closed, EMA_FAST), ema(closed, EMA_SLOW)
            trend_ok = ef is not None and es is not None and h1[-1].close > ef and h1[-1].close > es
            if trend_ok and bid <= zone_hi:
                if mine:
                    waiting = False
                else:
                    a = atr_sma(h1[:-1], ATR_N)
                    if a:
                        sl, tp = zone_hi - SL_MULT * a, zone_hi + TP_MULT * a
                        try:
                            api.orders.place(account_id=acc, type="market", symbol=SYMBOL, side="BUY", volume=LOTS,
                                             stop_loss=round(sl, 2), take_profit=round(tp, 2), comment="H4ZoneRetest")
                        except Exception as e:
                            print("فشل الدخول:", e)
                        waiting = False

        # تريلينغ + تعادل
        for p in mine:
            profit_pts = (bid - p.entry_price) / POINT
            sl, tp = p.stop_loss, p.take_profit
            if profit_pts > TRAIL_START:
                new_sl = bid - TRAIL_STEP * POINT
                if new_sl > sl + POINT:
                    api.positions.modify(acc, ticket=p.ticket, stop_loss=round(new_sl, 2), take_profit=tp)
                    sl = new_sl
            if profit_pts >= BE_POINTS and sl < p.entry_price:
                api.positions.modify(acc, ticket=p.ticket, stop_loss=round(p.entry_price, 2), take_profit=tp)
    except Exception as e:
        print("Error:", e)
    time.sleep(POLL_S)
