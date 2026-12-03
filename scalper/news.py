"""مرشّح الأخبار: لا دخول قبل/بعد الأخبار عالية التأثير للدولار (يؤثر على الذهب والبتكوين وUS30).

المصدر: تقويم مجاني (ForexFactory عبر faireconomy). إن تعذّر جلبه (ولا توجد نسخة حديثة) نمنع الدخول بدل المخاطرة.
"""
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

URLS = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json",
        "https://cdn-nfs.faireconomy.media/ff_calendar_thisweek.json"]
TV_URL = "https://economic-calendar.tradingview.com/events"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36", "Accept": "application/json"}
REFRESH_S = 1800
STALE_S = 3 * 86400        # التقويم أسبوعي: نسخة محفوظة من هذا الأسبوع ما زالت صالحة


class NewsFilter:
    def __init__(self, before_min=30, after_min=30, currencies=("USD",), fetch=None, now=time.time, cache_file=None):
        self.before, self.after = before_min * 60, after_min * 60
        self.ccy = {c.upper() for c in currencies}
        self.fetch = fetch or self._http
        self.now = now
        self.cache_file = Path(cache_file) if cache_file else None
        self.events, self.loaded_at, self.error = [], None, None

    @staticmethod
    def _tv():
        """مصدر احتياطي: تقويم TradingView (الأهمية 1 = عالية، الدولار = US)."""
        now = datetime.now(timezone.utc)
        r = requests.get(TV_URL, timeout=15, headers={**UA, "Origin": "https://www.tradingview.com"},
                         params={"from": (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                                 "to": (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "countries": "US"})
        r.raise_for_status()
        return [{"title": e.get("title", ""), "country": "USD", "impact": "High", "date": e.get("date")}
                for e in r.json().get("result", []) if e.get("importance") == 1 and e.get("date")]

    @classmethod
    def _http(cls):
        errs = []
        for u in URLS:
            try:
                r = requests.get(u, timeout=15, headers=UA)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                errs.append(f"{u.split('/')[2]}: {type(e).__name__} {str(e)[:60]}")
        try:
            return cls._tv()
        except Exception as e:
            errs.append(f"tradingview: {type(e).__name__} {str(e)[:60]}")
        raise RuntimeError(" | ".join(errs))

    def _load_cache(self):
        try:
            c = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if self.now() - c["at"] < STALE_S:
                self.events, self.loaded_at = [tuple(x) for x in c["events"]], c["at"]
        except Exception:
            pass

    def _save_cache(self):
        if self.cache_file:
            try:
                self.cache_file.write_text(json.dumps({"at": self.loaded_at, "events": self.events}), encoding="utf-8")
            except Exception:
                pass

    def refresh(self, force=False):
        t = self.now()
        if self.loaded_at is None and self.cache_file and not self.events:
            self._load_cache()
        if not force and self.loaded_at is not None and t - self.loaded_at < REFRESH_S and not self.error:
            return
        if not force and self.error and t < getattr(self, "retry_at", 0):
            return
        try:
            ev = []
            for e in self.fetch():
                if str(e.get("impact", "")).lower() != "high" or str(e.get("country", "")).upper() not in self.ccy | {"ALL"}:
                    continue
                d = datetime.fromisoformat(str(e["date"]).replace("Z", "+00:00"))
                ev.append((d.astimezone(timezone.utc).timestamp(), str(e.get("title", ""))[:60], str(e.get("country", ""))))
            self.events, self.loaded_at, self.error = sorted(ev), t, None
            self._save_cache()
        except Exception as ex:
            self.error = f"{type(ex).__name__}: {str(ex)[:220]}"
            self.retry_at = t + 120                    # نعيد المحاولة بعد دقيقتين

    def check(self, ccys=None):
        """(blocked, reason, next_event). blocked=True عند خبر قريب أو إذا لا تقويم موثوق.
        ccys: عملات الرمز المعني (مثلاً {"USD","EUR"} لليورو/دولار)؛ None = كل ما جُلب."""
        self.refresh()
        t = self.now()
        if not self.events and self.error:
            return True, "تعذّر جلب تقويم الأخبار: لا دخول احتياطاً", None
        if self.loaded_at is not None and t - self.loaded_at > STALE_S:
            return True, "تقويم الأخبار قديم: لا دخول احتياطاً", None
        nxt = None
        want = {c.upper() for c in ccys} if ccys else None
        for ts, title, ccy in self.events:
            if want is not None and ccy.upper() not in want and ccy.upper() != "ALL":
                continue
            if ts - self.before <= t <= ts + self.after:
                return True, f"وقت خبر: {title} ({ccy})", {"title": title, "at": ts}
            if ts > t and nxt is None:
                nxt = {"title": title, "at": ts}
        return False, None, nxt
