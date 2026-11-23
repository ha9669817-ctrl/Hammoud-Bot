"""محفوظ فقط (غير مربوط ولا مفعّل): Squeeze Momentum [LazyBear] ساعة + فلتر EMA200 — للذهب فقط.
القواعد: دخول عند انفلات الضغط (BB داخل KC ثم يخرج) باتجاه إشارة val، وبشرط الاتجاه مع EMA200.
الإدارة: وقف عند أدنى/أعلى 10 شمعات (محصور بين 0.5×ATR و4×ATR)، هدف 1:2.
الاختبار (3 فترات، تكلفة 3% ATR): أضعف PF = 1.31 (55 صفقة) وفشل على EURUSD/USDJPY/US100/US30.
احتمال الصدفة قائم (24 توليفة، والذهب كان صاعداً). لا يُفعّل إلا بموافقة صريحة."""
import numpy as np
import pandas as pd
from . import indicators as ind

SYMBOL, TF, ENABLED = "XAUUSDm", "1h", False
SWING_BARS, MIN_ATR, MAX_ATR, RR = 10, 0.5, 4.0, 2.0

def signal(d):
    c = d["close"]; n = 20
    bas = c.rolling(n).mean(); dev = 1.5 * c.rolling(n).std(ddof=0)
    tr = pd.concat([d["high"] - d["low"], (d["high"] - c.shift()).abs(), (d["low"] - c.shift()).abs()], axis=1).max(axis=1)
    rm = tr.rolling(n).mean()
    on = (((bas - dev) > (bas - rm * 1.5)) & ((bas + dev) < (bas + rm * 1.5))).to_numpy()
    mid = ((d["high"].rolling(n).max() + d["low"].rolling(n).min()) / 2 + bas) / 2
    y = (c - mid).to_numpy(); val = np.full(len(d), np.nan); x = np.arange(n)
    for i in range(n - 1, len(d)):
        w = y[i - n + 1:i + 1]
        if not np.isnan(w).any():
            b, a = np.polyfit(x, w, 1); val[i] = a + b * (n - 1)
    s = np.zeros(len(d)); rel = np.zeros(len(d), bool); rel[1:] = on[:-1] & ~on[1:]
    s[rel & (val > 0)] = 1; s[rel & (val < 0)] = -1
    e200 = ind.ema(c, 200).to_numpy(); cl = c.to_numpy()
    s[(s == 1) & (cl < e200)] = 0; s[(s == -1) & (cl > e200)] = 0
    return s

def stop_target(d, i, side):
    """وقف/هدف لصفقة إشارتها على الشمعة i (الدخول عند افتتاح التالية)."""
    a = ind.atr(d).to_numpy()[i]; e = float(d["open"].iloc[i + 1]) if i + 1 < len(d) else float(d["close"].iloc[i])
    sw = d["low"].iloc[i - SWING_BARS + 1:i + 1].min() if side == 1 else d["high"].iloc[i - SWING_BARS + 1:i + 1].max()
    risk = min(max(abs(e - sw), MIN_ATR * a), MAX_ATR * a)
    return e - side * risk, e + side * RR * risk
