"""مرشّح الأخبار: لا دخول قبل/بعد الأخبار عالية التأثير للدولار (يؤثر على الذهب والبتكوين وUS30).

المصدر: تقويم مجاني (ForexFactory عبر faireconomy). إن تعذّر جلبه (ولا توجد نسخة حديثة) نمنع الدخول بدل المخاطرة.
"""
import time
from datetime import datetime, timezone

import requests

URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
REFRESH_S = 1800
STALE_S = 6 * 3600


class NewsFilter:
    def __init__(self, before_min=30, after_min=30, currencies=("USD",), fetch=None, now=time.time):
        self.before, self.after = before_min * 60, after_min * 60
        self.ccy = {c.upper() for c in currencies}
        self.fetch = fetch or self._http
        self.now = now
        self.events, self.loaded_at, self.error = [], None, None

    @staticmethod
    def _http():
        r = requests.get(URL, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        return r.json()

    def refresh(self, force=False):
        t = self.now()
        if not force and self.loaded_at is not None and t - self.loaded_at < REFRESH_S:
            return
        try:
            ev = []
            for e in self.fetch():
                if str(e.get("impact", "")).lower() != "high" or str(e.get("country", "")).upper() not in self.ccy | {"ALL"}:
                    continue
                d = datetime.fromisoformat(str(e["date"]).replace("Z", "+00:00"))
                ev.append((d.astimezone(timezone.utc).timestamp(), str(e.get("title", ""))[:60], str(e.get("country", ""))))
            self.events, self.loaded_at, self.error = sorted(ev), t, None
        except Exception as ex:
            self.error = f"{type(ex).__name__}: {str(ex)[:100]}"
            self.loaded_at = t - REFRESH_S + 120      # نعيد المحاولة بعد دقيقتين

    def check(self):
        """(blocked, reason, next_event). blocked=True عند خبر قريب أو إذا لا تقويم موثوق."""
        self.refresh()
        t = self.now()
        if not self.events and self.error:
            return True, "تعذّر جلب تقويم الأخبار: لا دخول احتياطاً", None
        if self.loaded_at is not None and t - self.loaded_at > STALE_S and self.error:
            return True, "تقويم الأخبار قديم: لا دخول احتياطاً", None
        nxt = None
        for ts, title, ccy in self.events:
            if ts - self.before <= t <= ts + self.after:
                return True, f"وقت خبر: {title} ({ccy})", {"title": title, "at": ts}
            if ts > t and nxt is None:
                nxt = {"title": title, "at": ts}
        return False, None, nxt
