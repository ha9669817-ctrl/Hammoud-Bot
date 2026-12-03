"""منطق السكالب النقي (بلا شبكة ولا وقت): التقاطع، ATR، حجم الصفقة، الوقف المتحرك، وتصعيد الفريم."""
from decimal import ROUND_DOWN, Decimal

FRAMES = ["M5", "M15", "H1"]                 # من الأسرع إلى الأبطأ (الساعة هي الحد الأقصى)
FRAME_SEC = {"M5": 300, "M15": 900, "H1": 3600}
FAST, SLOW = 16, 26                          # SMA على الإغلاق، بلا إزاحة (من إعدادات المستخدم)
ATR_N = 14
LOSSES_TO_ESCALATE = 3
LOCK_R = 0.1                                 # بعد +1R يُؤمَّن الدخول + 0.1R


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


def ladder_stop(side, entry, sl0, best):
    """سُلّم R: بعد 1R يُؤمَّن الدخول+0.1R، وبعد kR يُؤمَّن (k-1)R. يعيد None إن لم يبلغ +1R."""
    risk = abs(entry - sl0)
    if risk <= 0:
        return None
    gain = (best - entry) if side == "buy" else (entry - best)
    k = int(gain // risk)
    if k < 1:
        return None
    r = LOCK_R if k == 1 else k - 1
    return entry + r * risk if side == "buy" else entry - r * risk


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
