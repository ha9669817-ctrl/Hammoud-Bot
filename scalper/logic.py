"""منطق السكالب النقي (بلا شبكة ولا وقت): التقاطع، ATR، حجم الصفقة، الوقف المتحرك، وتصعيد الفريم."""
from decimal import ROUND_DOWN, Decimal

FRAMES = ["M5", "M15", "H1"]                 # من الأسرع إلى الأبطأ (الساعة هي الحد الأقصى)
FRAME_SEC = {"M5": 300, "M15": 900, "H1": 3600}
FAST, SLOW = 16, 26                          # SMA على الإغلاق، بلا إزاحة (من إعدادات المستخدم)
ATR_N = 14
LOSSES_TO_ESCALATE = 3
ARM1_R, ARM2_R, GAP_R, BE_R = 1.0, 2.0, 1.0, 0.02   # وقف الفجوة: عند 1R يُؤمَّن الدخول، وعند 2R يلاحق بفارق 1R
ACT_R = 0.5                                  # يبدأ الوقف المتحرك بعد ربح = نصف المخاطرة
KEEP_FRAC = 0.5                              # ويؤمّن نصف أقصى ربح


def sma(values, n):
    out = [None] * len(values)
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def atr(highs, lows, closes, n=ATR_N):
    """ATR بمتوسط بسيط للمدى الحقيقي لآخر n شمعة (يكفي لتحديد مسافة الوقف)."""
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    if len(trs) < n:
        return None
    return sum(trs[-n:]) / n


def cross_signal(closes, i=None):
    """'buy' إذا قطع الخط السريع (16) البطيء (26) صعوداً عند الشمعة i، 'sell' للعكس، وإلا None."""
    i = len(closes) - 1 if i is None else i
    if i < SLOW:
        return None
    f, s = sma(closes[: i + 1], FAST), sma(closes[: i + 1], SLOW)
    if f[i - 1] is None or s[i - 1] is None:
        return None
    if f[i - 1] <= s[i - 1] and f[i] > s[i]:
        return "buy"
    if f[i - 1] >= s[i - 1] and f[i] < s[i]:
        return "sell"
    return None


def risk_per_lot(spec, dist):
    tick_size = spec.get("tick_size") or spec.get("tickSize")
    tick_value = spec.get("tick_value_account") or spec.get("tickValueAccount")
    contract = spec.get("contract_size") or spec.get("contractSize")
    if tick_size and tick_value:
        return dist / float(tick_size) * float(tick_value)
    return dist * float(contract or 100)


def size_trade(spec, balance, risk_pct, dist, max_over=2.0):
    """يعيد (lots, risk_money, reason). اللوت يتناسب مع الرصيد؛ إن كان أصغر لوت يخسر أكثر من max_over×المخاطرة
    المطلوبة فلا ندخل (reason نص السبب) بدل أن نخاطر بأكثر مما حددت."""
    step = float(spec.get("volumeStep") or spec.get("volume_step") or 0.01)
    vmin = float(spec.get("volumeMin") or spec.get("volume_min") or step)
    vmax = float(spec.get("volumeMax") or spec.get("volume_max") or 0) or None
    want = balance * risk_pct / 100.0
    rpl = risk_per_lot(spec, dist)
    if balance <= 0 or rpl <= 0:
        return None, 0.0, "لا رصيد أو مسافة وقف صفرية"
    lots = float((Decimal(str(want / rpl)) / Decimal(str(step))).to_integral_value(rounding=ROUND_DOWN) * Decimal(str(step)))
    if lots < vmin:
        lots = vmin
    if vmax:
        lots = min(lots, vmax)
    loss = lots * rpl
    if loss > max_over * want:
        return None, loss, f"أصغر لوت يخسر {loss:.2f}$ عند الوقف (المطلوب {want:.2f}$): تُرك"
    return round(lots, 8), loss, None


def stop_and_target(side, price, dist, rr):
    sign = 1 if side == "buy" else -1
    return price - sign * dist, price + sign * rr * dist


SW_BARS, SW_BUF, SW_MIN, SW_MAX, SW_FALLBACK = 12, 0.25, 0.8, 3.0, 2.0   # وقف خلف آخر 12 شمعة + 0.25 ATR، ضمن 0.8..3 ATR
TP_LOOKBACK, TP_MIN_R, TP_FALLBACK_R = 60, 1.5, 3.0     # هدف: أقرب قمة/قاع (بروز) يعطي >= 1.5R، وإلا 3R


def structure_levels(side, price, highs, lows, a, rr_cap=6.0):
    """وقف وهدف من هيكل السوق: الوقف خلف آخر قاع (شراء) / قمة (بيع) من آخر 12 شمعة بمسافة أمان،
    والهدف عند أقرب قمة/قاع سابق (بروز بشمعتين من كل جانب) يعطي >= 1.5R وبحد أقصى rr_cap.
    يعيد (sl, tp, tp_r, None): لا يتخطى الصفقة أبداً، إن كان الهيكل بعيداً يختار أقرب بروز مناسب أو وقف 2×ATR."""
    sign = 1 if side == "buy" else -1
    ext = min(lows[-SW_BARS:]) if sign == 1 else max(highs[-SW_BARS:])
    sl = ext - sign * SW_BUF * a
    dist = sign * (price - sl)
    if dist > SW_MAX * a:
        # آخر قاع/قمة بعيد: نبحث عن أقرب بروز (قاع/قمة محلي) يعطي وقفاً ضمن الحد، وإلا وقف احتياطي 2×ATR
        series = lows if sign == 1 else highs
        found = None
        for k in range(len(series) - 3, max(1, len(series) - 41), -1):
            v = series[k]
            piv = all(v < series[k + d] and v < series[k - d] for d in (1, 2)) if sign == 1 else all(v > series[k + d] and v > series[k - d] for d in (1, 2))
            cand = v - sign * SW_BUF * a
            cd = sign * (price - cand)
            if piv and SW_MIN * a <= cd <= SW_MAX * a:
                found = cand
                break
        sl = found if found is not None else price - sign * SW_FALLBACK * a
        dist = sign * (price - sl)
    if dist < SW_MIN * a:
        sl, dist = price - sign * SW_MIN * a, SW_MIN * a
    series, lo = (highs, max(2, len(highs) - TP_LOOKBACK)) if sign == 1 else (lows, max(2, len(lows) - TP_LOOKBACK))
    cands = []
    for k in range(lo, len(series) - 2):
        v = series[k]
        piv = all(v > series[k + d] and v > series[k - d] for d in (1, 2)) if sign == 1 else all(v < series[k + d] and v < series[k - d] for d in (1, 2))
        gain = sign * (v - price)
        if piv and gain >= TP_MIN_R * dist:
            cands.append(gain)
    r = min(min(cands) / dist, rr_cap) if cands else TP_FALLBACK_R
    return sl, price + sign * r * dist, r, None


def ladder_stop(side, entry, sl0, best, act=ACT_R, keep=KEEP_FRAC):
    """وقف متحرك بنسبة من الربح: بعد أن يبلغ الربح act×R (نصف المخاطرة) يُؤمَّن keep (50%) من أقصى ربح بلغه السعر.
    يرتفع مع السعر ولا يرجع. يعيد None قبل بلوغ act."""
    risk = abs(entry - sl0)
    if risk <= 0:
        return None
    gain = (best - entry) if side == "buy" else (entry - best)
    if gain < act * risk:
        return None
    return entry + keep * gain if side == "buy" else entry - keep * gain


def gap_stop(side, entry, sl0, best, arm1=ARM1_R):
    """وقف الفجوة: عند ربح 1R يُؤمَّن الدخول (+0.02R)، وعند 2R يلاحق السعر بفارق ثابت 1R حتى يتذبذب براحته."""
    risk = abs(entry - sl0)
    if risk <= 0:
        return None
    sign = 1 if side == "buy" else -1
    gain = sign * (best - entry)
    if gain >= ARM2_R * risk:
        return best - sign * GAP_R * risk
    if gain >= arm1 * risk:
        return entry + sign * BE_R * risk
    return None


def min_lot(spec):
    step = float(spec.get("volumeStep") or spec.get("volume_step") or 0.01)
    return float(spec.get("volumeMin") or spec.get("volume_min") or step)


def dollar_trail(side, entry, best, act_px, gap_px):
    """وقف بالدولار: بعد أن يبلغ الربح act_px (ما يعادل 5-6$ على أقل لوت) يلاحق أفضل سعر بفارق gap_px (3$ على أقل لوت).
    المسافتان بالسعر فتنطبقان بنفس القيمة على كل اللوتات، وتُحسب لكل رمز من مواصفاته."""
    sign = 1 if side == "buy" else -1
    if act_px <= 0 or sign * (best - entry) < act_px:
        return None
    return best - sign * gap_px


def trail_stop(mode, side, entry, sl0, best, arm1=ARM1_R):
    return gap_stop(side, entry, sl0, best, arm1) if mode == "gap" else ladder_stop(side, entry, sl0, best)


def better_stop(side, old, new):
    return old is None or (new > old if side == "buy" else new < old)


def after_trade(tf_idx, losses, profit):
    """يحدّث (فريم, خسائر متتالية) بعد صفقة: ربح ينزل فريماً ويصفّر العدّاد، و3 خسائر تصعّد فريماً (حتى الساعة)."""
    if profit > 0:
        return max(0, tf_idx - 1), 0, "win"
    losses += 1
    if losses >= LOSSES_TO_ESCALATE:
        return min(len(FRAMES) - 1, tf_idx + 1), 0, "loss"
    return tf_idx, losses, "loss"
