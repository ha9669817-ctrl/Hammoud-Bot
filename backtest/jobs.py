"""إدارة مهام الاختبار التاريخي: تجهيز البيانات، تشغيل runner في عملية معزولة، تتبّع الحالة، وتنظيف القديم."""
import csv
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "runner.py"
MAX_CODE, MAX_CSV, KEEP_JOBS, TIMEOUT_S = 300_000, 25_000_000, 12, 900
_LOCK = threading.Lock()
_ACTIVE = {"id": None}


def _w(path, obj):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _status(job, **kw):
    _w(job / "status.json", kw)


def fetch_m1(executor, symbol, days, job, deadline_s=240):
    """يجلب شموع M1 بنوافذ متتالية للخلف (1000 شمعة لكل طلب). يعيد (rows, ملاحظة)."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    rows, cur, t_start, empty = {}, end, time.time(), 0
    while cur > start and time.time() - t_start < deadline_s:
        win = timedelta(minutes=1000)
        got = executor.candles_between(symbol, "M1", cur - win, cur, 1000)
        if got:
            for r in got:
                rows[r[0]] = r
            empty = 0
        else:
            empty += 1
            if empty >= 6:       # عطلة طويلة أو لا بيانات أقدم
                break
        cur -= win
        _status(job, state="fetching", message=f"جلب الشموع: {len(rows)} شمعة", progress=min(0.99, 1 - (cur - start) / (end - start)))
    out = sorted(rows.values())
    return [r for r in out if r[0] >= start.timestamp()]


def write_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time", "open", "high", "low", "close"])
        w.writerows(rows)


def start(base, code, cfg, csv_text=None, executor=None):
    """يبدأ مهمة جديدة ويعيد معرّفها. مهمة واحدة نشطة في كل مرة."""
    if len(code) > MAX_CODE:
        raise ValueError("الكود كبير جداً")
    if csv_text is not None and len(csv_text) > MAX_CSV:
        raise ValueError("ملف CSV كبير جداً (الحد 25MB)")
    if csv_text is None and executor is None:
        raise ValueError("لا مصدر بيانات: ابدأ البوت أولاً أو ارفع CSV")
    with _LOCK:
        if _ACTIVE["id"] and _alive(_ACTIVE["id"]):
            raise ValueError("يوجد اختبار يعمل الآن، انتظر انتهاءه")
        jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        job = Path(base) / jid
        job.mkdir(parents=True, exist_ok=True)
        (job / "bot.py").write_text(code, encoding="utf-8")
        _w(job / "job.json", cfg)
        _status(job, state="queued", message="في الانتظار", progress=0)
        _ACTIVE["id"] = jid
        _THREADS[jid] = threading.Thread(target=_run, args=(job, cfg, csv_text, executor), daemon=True)
        _THREADS[jid].start()
    _cleanup(Path(base))
    return jid


_THREADS = {}


def _alive(jid):
    t = _THREADS.get(jid)
    return bool(t and t.is_alive())


def _run(job, cfg, csv_text, executor):
    try:
        if csv_text is not None:
            (job / "data.csv").write_text(csv_text, encoding="utf-8")
        else:
            rows = fetch_m1(executor, cfg["symbol_data"], int(cfg["days"]), job)
            if len(rows) < 500:
                raise RuntimeError(f"الوسيط أعاد {len(rows)} شمعة فقط؛ ارفع ملف CSV أو قلّل المدة")
            write_csv(job / "data.csv", rows)
        _status(job, state="running", message="يعمل الاختبار", progress=0)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONHASHSEED": "0"}      # بلا أسرار الخادم
        proc = subprocess.Popen([sys.executable, "-I", str(RUNNER), str(job)], cwd=str(job), env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            _, err = proc.communicate(timeout=TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError("انتهت المهلة (15 دقيقة): قلّل المدة أو بسّط الكود")
        if not (job / "result.json").exists():
            raise RuntimeError("توقفت العملية دون نتيجة: " + (err or "")[-300:])
    except Exception as e:  # noqa: BLE001
        _w(job / "result.json", {"state": "error", "error": str(e)})


def get(base, jid):
    job = Path(base) / jid
    if not job.is_dir() or "/" in jid or ".." in jid:
        return None
    res = job / "result.json"
    if res.exists():
        d = json.loads(res.read_text(encoding="utf-8"))
        d["id"] = jid
        return d
    for name in ("progress.json", "status.json"):
        f = job / name
        if f.exists():
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                d["id"] = jid
                return d
            except ValueError:
                pass
    return {"state": "queued", "id": jid}


def history(base):
    out = []
    for d in sorted(Path(base).glob("*-*-*"), reverse=True)[:KEEP_JOBS]:
        r = d / "result.json"
        if r.exists():
            try:
                j = json.loads(r.read_text(encoding="utf-8"))
                out.append({"id": d.name, "state": j.get("state"), "net": (j.get("stats") or {}).get("net"),
                            "trades": (j.get("stats") or {}).get("trades"), "win_rate": (j.get("stats") or {}).get("win_rate"),
                            "currency": (j.get("stats") or {}).get("currency"), "error": j.get("error")})
            except ValueError:
                pass
    return out


def _cleanup(base):
    dirs = sorted([d for d in Path(base).glob("*-*-*") if d.is_dir()], reverse=True)
    for d in dirs[KEEP_JOBS:]:
        shutil.rmtree(d, ignore_errors=True)
