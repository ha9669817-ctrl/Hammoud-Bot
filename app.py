"""موقع سكالب التقاطع: SMA16/SMA26 ← دخول فوري ← وقف متحرك ← تصعيد الفريم بعد الخسائر (حساب تجريبي فقط)."""
import hmac
import re
import os
import threading
import time
from pathlib import Path

from flask import Flask, Response, jsonify, request

import history
from backtest import jobs as bt_jobs
from grid.bot import GridBot
from broker import SignalExecutor, make_client
from persist import Persist
from scalper.bot import Scalper
from scalper.journal import Journal
from scalper.news import NewsFilter
from store import Store

ROOT = Path(__file__).resolve().parent
DB_PATH = os.getenv("DB_PATH", str(ROOT / "data" / "bot.db"))
DATA_DIR = Path(DB_PATH).resolve().parent
HIST_DIR = DATA_DIR / "history"
DEFAULT_SYMBOLS = "XAUUSDm,BTCUSDm,US30m"
TICK_S, ERROR_WAIT_S = 2, 10
NEW_EVENTS = {"entry", "skip", "trail", "time_exit", "result", "estimate"}
NEW_ERR = {"scalper", "trail", "close", "closed_profit"}

app = Flask(__name__)
store = Store(DB_PATH)

SB = {"bot": None, "grid": None, "grid2": None, "error": None, "persist": None, "stage": "لم يبدأ", "thread": None, "alive": False, "last_tick": None, "loop_error": None}
RESTORE_WAIT_S = 20   # أقصى انتظار لاستعادة السجل من GitHub؛ بعده يبدأ البوت بدونها
_BOOT_LOCK = threading.Lock()


def is_on() -> bool:
    return bool(store.meta_get("scalper_on", False))


def grid_on() -> bool:
    return bool(store.meta_get("grid_on", False))


DEFAULT_OFF = {"EURUSDm"}      # معطّل افتراضياً (أضعف رموز الاختبار)؛ يُشغَّل من الصفحة


def sym_on(symbol: str) -> bool:
    """تشغيل/تعطيل رمز بعينه من الصفحة. الحالة تُحفظ في meta وتُستعاد من GitHub."""
    saved = store.meta_get("scalper_syms", None) or {}
    return bool(saved.get(symbol, symbol not in DEFAULT_OFF))


def frame_mode() -> str:
    """الفريم: auto (يبدأ 5د ويصعد بعد 3 خسائر) أو M5/M15/H1 ثابت. يُحفظ في meta."""
    v = store.meta_get("scalper_frame", "auto")
    return v if v in ("auto", "M5", "M15", "H1") else "auto"


def _env_float(name, default):
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _authorized() -> bool:
    expected = os.getenv("ADMIN_PASSWORD", "")
    given = request.headers.get("X-Admin-Password", "")
    return bool(expected) and hmac.compare_digest(given, expected)


def _deny():
    return jsonify({"error": "كلمة المرور غير صحيحة"}), 401


def _persist_setup():
    """يجهّز التخزين الدائم دون أن يعطّل البوت: الاستعادة في خيط منفصل بمهلة."""
    pz = Persist.from_env(DATA_DIR / "signalbot", store)
    t = threading.Thread(target=pz.restore, daemon=True)
    t.start()
    t.join(RESTORE_WAIT_S)
    if t.is_alive():
        pz.state["error"] = f"الاستعادة لم تنتهِ خلال {RESTORE_WAIT_S} ثانية؛ بدأ البوت بدونها"
    pz.start()
    SB["persist"] = pz


def _log(msg):
    print(f"[boot pid={os.getpid()}] {msg}", flush=True)


def _loop(bot):
    SB["alive"] = True
    while True:
        wait = TICK_S
        try:
            for gk in ("grid", "grid2"):
                g = SB.get(gk)
                if g is not None:
                    try:
                        g.tick()
                    except Exception as e:      # فشل الشبكة لا يوقف بوت التقاطع
                        SB[gk + "_error"] = f"{type(e).__name__}: {str(e)[:160]}"
                    else:
                        SB[gk + "_error"] = None
            bot.tick()
            SB.update(last_tick=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), loop_error=None)
        except Exception as e:
            SB["loop_error"] = f"{type(e).__name__}: {str(e)[:160]}"
            wait = ERROR_WAIT_S
        time.sleep(wait)


def boot():
    """يشغّل البوت مرة واحدة. أي فشل يُحفظ ويظهر في اللوحة بدل أن يوقف الموقع."""
    with _BOOT_LOCK:
        if SB["bot"] is not None:
            return
        SB["thread"] = threading.get_ident()
        SB["attempts"] = SB.get("attempts", 0) + 1
        _log(f"بدء التشغيل (محاولة {SB['attempts']})")
        try:
            SB["stage"] = "التخزين الدائم"
            if SB["persist"] is None:
                try:
                    _persist_setup()
                except Exception as e:     # التخزين اختياري: فشله لا يمنع البوت
                    SB["persist"] = SB["persist"] or Persist("", "", "", DATA_DIR / "signalbot", store)
                    SB["persist"].state.update(enabled=False, error=f"{type(e).__name__}: {str(e)[:120]}")
            SB["stage"] = "الاتصال بالوسيط"
            executor = SignalExecutor(store)
            SB["stage"] = "إنشاء البوت"
            symbols = [x.strip() for x in (os.getenv("SCALPER_SYMBOLS") or DEFAULT_SYMBOLS).replace(";", ",").split(",") if x.strip()]
            news = NewsFilter(before_min=_env_float("NEWS_BEFORE_MIN", 30), after_min=_env_float("NEWS_AFTER_MIN", 30),
                              currencies=[c for c in (os.getenv("NEWS_CURRENCIES") or "USD").replace(";", ",").split(",") if c.strip()],
                              cache_file=DATA_DIR / "signalbot" / "news_cache.json")
            bot = Scalper(executor, Journal(DATA_DIR / "signalbot"), symbols, is_on, news=news, sym_on=sym_on, frame_mode=frame_mode,
                          risk_pct=_env_float("RISK_PCT", 25), rr=_env_float("TP_R", 6.0),
                          hold_bars=int(_env_float("HOLD_BARS", 12)), sl_atr=_env_float("SL_ATR", 1.5),
                          trail_mode=(os.getenv("TRAIL_MODE") or "dollar").lower(),
                          trail_act_usd=_env_float("TRAIL_ACT_USD", 6.0), trail_gap_usd=_env_float("TRAIL_GAP_USD", 3.0),
                          early_entry=(os.getenv("EARLY_ENTRY", "1") != "0"),
                          structure=(os.getenv("STRUCTURE_STOPS", "1") != "0"))
            try:
                SB["grid"] = GridBot(executor, bot.j, store, grid_on, symbol=(os.getenv("GRID_SYMBOL") or None),
                                     base_lot=_env_float("GRID_BASE_LOT", 0.05), basket_default=10.0,
                                     usc_mult=({"usd": 100.0, "cent": 1.0}.get((os.getenv("GRID_ACCOUNT") or "").lower())))
            except Exception as e:           # فشل الشبكة لا يمنع بوت التقاطع
                SB["grid_error"] = f"{type(e).__name__}: {str(e)[:160]}"
            try:
                SB["grid2"] = GridBot(executor, bot.j, store, grid_on, symbol=(os.getenv("GRID2_SYMBOL") or "US30m"),
                                      base_lot=_env_float("GRID2_BASE_LOT", 0.1), key="grid2", name="الشبكة · US30", step=None, basket_default=7.0,
                                      usc_mult=({"usd": 100.0, "cent": 1.0}.get((os.getenv("GRID_ACCOUNT") or "").lower())))
            except Exception as e:
                SB["grid2_error"] = f"{type(e).__name__}: {str(e)[:160]}"
            if not store.meta_get("grid_defaults_v3", False):     # طلب المالك: إجمالي السلة بدل 1:3 (ذهب 10$ و US30 7$)
                for gk, usd in (("grid", 10.0), ("grid2", 7.0)):
                    store.meta_set(gk + "_rr", 0.0)
                    store.meta_set(gk + "_basket_tp", usd)
                store.meta_set("grid_defaults_v3", True)
            if not store.meta_get("grid_defaults_v4", False):     # طلب المالك: بلا سيولة/إغلاقات ذاتية، الوقف أو إجمالي السلة فقط
                for gk in ("grid", "grid2"):
                    store.meta_set(gk + "_session", False)
                    store.meta_set(gk + "_safety", False)
                store.meta_set("grid_defaults_v4", True)
            threading.Thread(target=_loop, args=(bot,), daemon=True).start()
            SB.update(bot=bot, error=None, stage="تعمل")
            _log("اكتمل التشغيل")
        except BaseException as e:      # حتى SystemExit: لا يموت الخيط بصمت
            SB["error"] = f"{type(e).__name__}: {str(e)[:200]}"
            SB["stage"] = "فشل: " + SB["stage"]
            _log(SB["error"] + " @ " + SB["stage"])


_START_LOCK = threading.Lock()


def ensure_started():
    """يبدأ البوت داخل العملية التي تخدم الطلبات (وليس عند الاستيراد: الخيوط لا تنجو من fork).
    إن تغيّرت العملية أو مات خيط التشغيل قبل الاكتمال نعيد المحاولة (حد أقصى 5)."""
    if os.getenv("DISABLE_SCHEDULER") == "1":
        return
    with _START_LOCK:
        pid = os.getpid()
        if SB.get("pid") != pid:
            global _BOOT_LOCK
            _BOOT_LOCK = threading.Lock()      # قفل موروث من عملية أب قد يكون مقفولاً
            SB.update(bot=None, error=None, persist=None, stage="لم يبدأ", thread=None, attempts=0, pid=pid,
                      boot_thread=None, alive=False)
            _log("عملية جديدة: بدء الخيوط")
            threading.Thread(target=_keepalive_loop, daemon=True).start()
        bt = SB.get("boot_thread")
        if SB["bot"] is None and SB["attempts"] < 5 and (bt is None or not bt.is_alive()):
            if bt is not None:
                _log("خيط التشغيل مات قبل الاكتمال؛ إعادة المحاولة")
            bt = threading.Thread(target=boot, daemon=True)
            SB["boot_thread"] = bt
            bt.start()


@app.before_request
def _before():
    ensure_started()


def _stuck_where():
    """إن علق خيط التشغيل: آخر أسطر مكدّسه (أين توقف بالضبط)."""
    import sys
    import traceback
    ident = SB.get("thread")
    bt = SB.get("boot_thread")
    if SB["bot"] is not None or ident is None or bt is None or not bt.is_alive():
        return None
    frame = sys._current_frames().get(ident)
    if frame is None:
        return None
    return [ln.strip().replace("\n", " ")[:160] for ln in traceback.format_stack(frame)[-3:]]


@app.get("/health")
def health():
    return jsonify({"ok": True})


BT_DIR = DATA_DIR / "backtest"


def _looks_mql(code: str) -> bool:
    c = code[:20000]
    return ("OnTick" in c or "#property" in c or "OnInit(" in c) and "def " not in c


@app.get("/backtest")
def backtest_page():
    return Response((ROOT / "web" / "backtest.html").read_text(encoding="utf-8"), mimetype="text/html")


@app.post("/api/backtest/run")
def backtest_run():
    if not _authorized():
        return _deny()
    b = request.get_json(silent=True) or {}
    code = str(b.get("code") or "")
    if not code.strip():
        return jsonify({"error": "الصق كود البوت أولاً"}), 400
    if _looks_mql(code):
        return jsonify({"error": "هذا كود MQL5 (MT5) ولا يمكن تشغيله على الخادم. أرسله لي في المحادثة وأحوّله لبايثون ثم الصقه هنا."}), 400
    try:
        compile(code, "bot.py", "exec")
    except SyntaxError as e:
        return jsonify({"error": f"خطأ في صياغة الكود: السطر {e.lineno}: {e.msg}"}), 400
    try:
        cfg = {
            "account_type": "cent" if b.get("account_type") == "cent" else "usd",
            "balance": float(b.get("balance") or 0), "spread": float(b.get("spread") if b.get("spread") not in (None, "") else 0.3),
            "contract": float(b.get("contract") or 100), "symbol": str(b.get("symbol") or "XAUUSD")[:20],
            "symbol_data": str(b.get("symbol_data") or "XAUUSDm")[:20], "days": max(1, min(60, int(b.get("days") or 20))),
            "warmup_bars": int(b.get("warmup_bars") or 15000), "min_lot": float(b.get("min_lot") or 0.01), "leverage": max(1.0, float(b.get("leverage") or 500)),
        }
    except (TypeError, ValueError):
        return jsonify({"error": "قيم الإعدادات غير صحيحة"}), 400
    if cfg["balance"] <= 0 or cfg["spread"] < 0 or cfg["contract"] <= 0:
        return jsonify({"error": "الرصيد والعقد يجب أن يكونا موجبين"}), 400
    csv_text = b.get("csv") if b.get("csv") else None
    csv_path = None
    if b.get("saved_file"):
        name = str(b["saved_file"])
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.csv", name) or not (HIST_DIR / name).is_file():
            return jsonify({"error": "الملف المحفوظ غير موجود"}), 400
        csv_path = HIST_DIR / name
    client = make_client(store) if csv_text is None and csv_path is None else None
    try:
        jid = bt_jobs.start(BT_DIR, code, cfg, csv_text, client, csv_path)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "id": jid})


@app.get("/api/backtest/history")
def backtest_history():
    if not _authorized():
        return _deny()
    return jsonify({"jobs": bt_jobs.history(BT_DIR)})


@app.get("/api/backtest/<jid>")
def backtest_get(jid):
    if not _authorized():
        return _deny()
    d = bt_jobs.get(BT_DIR, jid)
    return (jsonify(d), 200) if d else (jsonify({"error": "غير موجود"}), 404)


@app.get("/")
def index():
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    return Response(html, mimetype="text/html")


@app.get("/api/state")
def state():
    bot = SB["bot"]
    out = {
        "pid": os.getpid(),
        "boot_attempts": SB.get("attempts", 0),
        "on": is_on(),
        "mode_ready": os.getenv("SIGNALBOT_MODE", "").lower() == "demo",
        "boot_error": SB["error"],
        "boot_stage": SB["stage"],
        "boot_stuck": _stuck_where(),
        "loop_error": SB.get("loop_error"),
        "last_tick": SB.get("last_tick"),
        "balance": bot.state.get("balance") if bot else None,
        "news": bot.state.get("news") if bot else None,
        "symbols": bot.view() if bot else {},
        "bot_error": bot.state.get("error") if bot else None,
        "settings": ({"frame_mode": frame_mode(), "risk_pct": bot.risk_pct, "rr": bot.rr, "trail": bot.trail_mode, "trail_act": bot.trail_act_usd, "trail_gap": bot.trail_gap_usd, "early": bot.early_entry, "structure": bot.structure, "hold_bars": bot.hold_bars, "sl_atr": bot.sl_atr,
                      "frames": "M5 → M15 → H1", "fast": 16, "slow": 26} if bot else None),
        "persist": SB["persist"].state if SB["persist"] else {"enabled": False, "error": "لم يبدأ"},
        "version": (os.getenv("RENDER_GIT_COMMIT") or "")[:7] or "محلي",
        "events": [e for e in (bot.j.read("events.jsonl", last=400) if bot else [])
                   if e.get("v") == 2 and (e.get("event") in NEW_EVENTS or (e.get("event") == "error" and e.get("where") in NEW_ERR))][-100:][::-1],
        "trades": [t for t in (bot.j.read("trades.jsonl", last=60) if bot else []) if t.get("bot") != "grid"][-30:][::-1],
        "grid_on": grid_on(),
        "grid": (dict(SB["grid"].view(), error=SB.get("grid_error") or SB["grid"].state.get("error")) if SB.get("grid") else None),
        "grid2": (dict(SB["grid2"].view(), error=SB.get("grid2_error") or SB["grid2"].state.get("error")) if SB.get("grid2") else None),
        "grid_events": [e for e in (bot.j.read("events.jsonl", last=400) if bot else [])
                        if e.get("v") == 2 and (str(e.get("event", "")).startswith("grid_") or (e.get("event") == "error" and e.get("where") == "grid"))][-30:][::-1],
        "grid_trades": [t for t in (bot.j.read("trades.jsonl", last=100) if bot else []) if t.get("bot") == "grid"][-15:][::-1],
    }
    return jsonify(out)


@app.post("/api/bot/toggle")
def toggle():
    if not _authorized():
        return _deny()
    on = bool((request.get_json(silent=True) or {}).get("on"))
    if on and os.getenv("SIGNALBOT_MODE", "").lower() != "demo":
        return jsonify({"error": "SIGNALBOT_MODE ليس demo في Render: التنفيذ مقفل"}), 400
    store.meta_set("scalper_on", on)
    if on:
        store.meta_set("grid_on", False)         # قفل متبادل: بوت واحد نشط
        boot()
    return jsonify({"ok": True, "on": on, "grid_on": grid_on(), "boot_error": SB["error"]})


@app.post("/api/grid/settings")
def grid_settings():
    if not _authorized():
        return _deny()
    d = request.get_json(silent=True) or {}
    k = d.get("key") or "grid"
    if k not in ("grid", "grid2"):
        return jsonify({"error": "بوت غير معروف"}), 400
    try:
        if d.get("lot") is not None:
            lot = round(float(d["lot"]), 2)
            if not 0.01 <= lot <= 5:
                return jsonify({"error": "اللوت بين 0.01 و 5"}), 400
            store.meta_set(k + "_lot", lot)
        if d.get("rr") not in (None, ""):
            rr = float(d["rr"])
            if not 0 <= rr <= 10:
                return jsonify({"error": "النسبة بين 0 و 10"}), 400
            store.meta_set(k + "_rr", rr)
        if d.get("session") is not None:
            store.meta_set(k + "_session", bool(d["session"]))
        for key, name, lo in (("basket_tp", k + "_basket_tp", 0.1), ("daily_target", k + "_daily_target", 0)):
            if d.get(key) not in (None, ""):
                v = float(d[key])
                if v < lo or v > 100000:
                    return jsonify({"error": "قيمة خارج المدى"}), 400
                store.meta_set(name, v)
    except (TypeError, ValueError):
        return jsonify({"error": "قيمة غير صحيحة"}), 400
    return jsonify({"ok": True, "lot": store.meta_get(k + "_lot", None)})


@app.post("/api/grid/sym")
def grid_sym():
    """تشغيل/إيقاف بوت رمز واحد (بعد الإيقاف الذاتي بسبب 3 خسائر)."""
    if not _authorized():
        return _deny()
    d = request.get_json(silent=True) or {}
    k = d.get("key")
    if k not in ("grid", "grid2"):
        return jsonify({"error": "بوت غير معروف"}), 400
    store.meta_set(k + "_enabled", bool(d.get("on")))
    return jsonify({"ok": True, "key": k, "on": bool(d.get("on"))})


@app.post("/api/grid/toggle")
def grid_toggle():
    if not _authorized():
        return _deny()
    on = bool((request.get_json(silent=True) or {}).get("on"))
    if on and os.getenv("SIGNALBOT_MODE", "").lower() != "demo":
        return jsonify({"error": "SIGNALBOT_MODE ليس demo في Render: التنفيذ مقفل"}), 400
    store.meta_set("grid_on", on)
    if on:
        store.meta_set("scalper_on", False)      # قفل متبادل: يتوقف بوت التقاطع عن الدخول (يكمل إدارة صفقته المفتوحة)
        boot()
    return jsonify({"ok": True, "grid_on": on, "on": is_on(), "boot_error": SB["error"]})


@app.post("/api/bot/symbol")
def set_symbol():
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True) or {}
    symbol = str(body.get("symbol") or "")
    bot = SB["bot"]
    if bot is None or symbol not in bot.sym:
        return jsonify({"error": "رمز غير معروف أو البوت لم يبدأ"}), 400
    saved = dict(store.meta_get("scalper_syms", None) or {})
    saved[symbol] = bool(body.get("on"))
    store.meta_set("scalper_syms", saved)
    return jsonify({"ok": True, "symbol": symbol, "on": saved[symbol]})


@app.post("/api/bot/frame")
def set_frame():
    if not _authorized():
        return _deny()
    fr = str((request.get_json(silent=True) or {}).get("frame") or "")
    if fr not in ("auto", "M5", "M15", "H1"):
        return jsonify({"error": "فريم غير مدعوم (auto, M5, M15, H1)"}), 400
    store.meta_set("scalper_frame", fr)
    return jsonify({"ok": True, "frame": fr})


@app.post("/api/bot/reset-frames")
def reset_frames():
    if not _authorized():
        return _deny()
    if SB["bot"] is None:
        return jsonify({"error": "البوت لم يبدأ"}), 400
    SB["bot"].reset_frames()
    return jsonify({"ok": True})


# ------------------------------------------------------------------ سحب الشموع
@app.post("/api/history/start")
def history_start():
    if not _authorized():
        return _deny()
    body = request.get_json(silent=True) or {}
    client = make_client(store)
    if client is None:
        return jsonify({"error": "الوسيط غير مضبوط بعد. أضف بيانات الحساب في Render"}), 400
    intervals = body.get("intervals") or ["1h", "1d"]
    if any(i not in history.HIST_TF for i in intervals):
        return jsonify({"error": "فريمات غير صالحة"}), 400
    try:
        days = int(body.get("days") or 365)
    except (TypeError, ValueError):
        return jsonify({"error": "عدد الأيام غير صالح"}), 400
    if not 1 <= days <= 400:
        return jsonify({"error": "عدد الأيام يجب أن يكون بين 1 و 400"}), 400
    symbols = body.get("symbols") or ["XAUUSDm"]
    if isinstance(symbols, str):
        symbols = [s.strip() for s in symbols.split(",") if s.strip()]
    if not history.begin(client, HIST_DIR, symbols, intervals, days):
        return jsonify({"error": "يوجد سحب قيد التنفيذ"}), 409
    return jsonify({"ok": True})


@app.get("/api/history/status")
def history_status():
    if not _authorized():
        return _deny()
    return jsonify(history.snapshot(HIST_DIR))


@app.get("/api/history/file/<name>")
def history_file(name):
    if not _authorized():
        return _deny()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.csv", name) or not (HIST_DIR / name).is_file():
        return jsonify({"error": "غير موجود"}), 404
    return Response((HIST_DIR / name).read_bytes(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={name}"})


@app.get("/api/history/zip")
def history_zip():
    if not _authorized():
        return _deny()
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(HIST_DIR.glob("*.csv")) if HIST_DIR.exists() else []:
            z.write(f, arcname=f.name)
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": "attachment; filename=history.zip"})


KEEPALIVE_S = 240   # أقل بكثير من 15 دقيقة (مهلة نوم Render المجاني)


def keepalive_once() -> bool:
    """يزور /health عبر العنوان العام ليُحسب ذلك طلباً واردًا فلا ينام الموقع."""
    base = (os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if not base:
        return False
    try:
        import requests
        requests.get(base + "/health", timeout=15)
        return True
    except Exception:
        return False


def _keepalive_loop():
    while True:
        time.sleep(KEEPALIVE_S)
        keepalive_once()
