"""محفوظ فقط (غير مربوط ولا مفعّل): النسخة المطوّرة للذهب ساعة = MACD ∪ Squeeze + فلتر Supertrend(10,3) + EMA200.
الإشارة: أي من (تقاطع MACD) أو (انفلات Squeeze) باتجاه EMA200، ولا تُقبل إلا إذا وافقها اتجاه Supertrend.
الإدارة (إطار المستخدم): وقف أدنى/أعلى 10 شمعات (0.5..4×ATR) + هدف 1:2  (MODE="rr2")، والبديل MODE="ladder"
(نفس الوقف لكن بدل الهدف: وقف متدرّج بعد 1R) وأرقامه أفضل.
نتائج 3 فترات على الذهب (تكلفة 3% ATR):  rr2: PF 1.35/1.35/1.97 (72 صفقة) | ladder: PF 1.55/2.12/2.10 (79 صفقة، ربح 62%).
مقارنة بـ MACD وحده (ladder): 2.35/1.42/1.11 (119 صفقة، ربح 54%). الصفقات أقل لكن أثبت.
تحذير: اختيار الفلتر تم من ~60 توليفة بعينة صغيرة (12-30 صفقة للفترة) -> احتمال الصدفة قائم. لا يُفعّل إلا بموافقة صريحة."""
import numpy as np
from . import indicators as ind
from . import saved_macd_gold as _macd, saved_squeeze_gold as _sq

SYMBOL, TF, ENABLED, MODE = "XAUUSDm", "1h", False, "rr2"

def supertrend_state(d, per=10, mult=3.0):
    atr = ind.atr(d, per).to_numpy(); hl2 = ((d["high"] + d["low"]) / 2).to_numpy(); cl = d["close"].to_numpy(); n = len(d)
    up, dn, tr = np.zeros(n), np.zeros(n), np.ones(n)
    for i in range(n):
        if np.isnan(atr[i]): up[i] = dn[i] = hl2[i]; continue
        u, dd = hl2[i] - mult * atr[i], hl2[i] + mult * atr[i]; u1, d1 = (up[i-1], dn[i-1]) if i else (u, dd)
        up[i] = max(u, u1) if (i and cl[i-1] > u1) else u; dn[i] = min(dd, d1) if (i and cl[i-1] < d1) else dd
        t = tr[i-1] if i else 1; tr[i] = 1 if (t == -1 and cl[i] > d1) else (-1 if (t == 1 and cl[i] < u1) else t)
    return tr

def signal(d):
    m, q = _macd.signal(d), _sq.signal(d); s = np.where(m != 0, m, q)
    st = supertrend_state(d); s = s.copy(); s[s != st] = 0; return s

stop_target = _sq.stop_target      # نفس الوقف 10 شمعات + هدف 1:2
