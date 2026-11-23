"""محفوظ فقط (غير مربوط بالموقع): MACD ساعة + فلتر EMA200 على الذهب.
نتيجة الاختبار (3 فترات، وقف متدرّج 2×ATR، تكلفة 3% ATR): PF 2.02 / 1.78 / 1.33، متوسط +0.19R..+0.45R.
فشل على EURUSD/USDJPY/US100/US30 -> للذهب فقط. لم يُختبر حياً. لا يُفعّل إلا بموافقة صريحة."""
import numpy as np
from . import indicators as ind

SYMBOL, TF = "XAUUSDm", "1h"
ATR_RISK = 2.0          # الوقف = 2×ATR
LADDER = "بعد 1R -> دخول+0.1R ؛ بعد kR -> (k-1)R"

def _cross_over(a, b):
    a, b = np.asarray(a), np.asarray(b); o = np.zeros(len(a), bool)
    o[1:] = (a[:-1] <= b[:-1]) & (a[1:] > b[1:]); return o

def signal(d):
    """d: DataFrame أعمدته open/high/low/close بإطار الساعة. يرجع مصفوفة +1 شراء / -1 بيع / 0."""
    c = d["close"]; macd = ind.ema(c, 12) - ind.ema(c, 26); sg = ind.ema(macd, 9)
    s = np.zeros(len(d)); s[_cross_over(macd, sg)] = 1; s[_cross_over(sg, macd)] = -1
    e200 = ind.ema(c, 200).to_numpy(); cl = c.to_numpy()
    s[(s == 1) & (cl < e200)] = 0; s[(s == -1) & (cl > e200)] = 0
    return s
