"""سجل الأحداث والصفقات وحالة البوت (ملفات صغيرة تُحفظ في GitHub عبر persist.py)."""
import json
import time
from pathlib import Path


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Journal:
    def __init__(self, folder):
        self.dir = Path(folder)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _append(self, name, obj):
        with open(self.dir / name, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def event(self, name, **kw):
        self._append("events.jsonl", {"at": _now(), "event": name, "v": 2, **kw})

    def trade(self, rec):
        self._append("trades.jsonl", {"at": _now(), **rec})

    def read(self, name, last=None):
        p = self.dir / name
        if not p.exists():
            return []
        rows = []
        for x in p.read_text(encoding="utf-8").splitlines():
            if x.strip():
                try:
                    rows.append(json.loads(x))
                except ValueError:
                    pass
        return rows[-last:] if last else rows

    def load_state(self):
        p = self.dir / "state.json"
        try:
            return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except ValueError:
            return {}

    def save_state(self, st):
        (self.dir / "state.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
