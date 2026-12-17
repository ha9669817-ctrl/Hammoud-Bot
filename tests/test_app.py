import importlib
import os
import sys

import pytest

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    monkeypatch.delenv("SIGNALBOT_MODE", raising=False)
    for k in ("TICKERALL_API_KEY", "MT5_SERVER", "MT5_ACCOUNT_ID", "MT5_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    sys.modules.pop("app", None)
    app = importlib.import_module("app")
    return app.app.test_client()


H = {"X-Admin-Password": "pw"}


def test_health_and_index(client):
    assert client.get("/health").json == {"ok": True}
    r = client.get("/")
    assert r.status_code == 200 and "سكالب التقاطع" in r.get_data(as_text=True)


def test_state_default_off(client):
    s = client.get("/api/state").json
    assert s["on"] is False and s["mode_ready"] is False and s["symbols"] == {}


def test_admin_routes_need_password(client):
    for method, path in [("post", "/api/bot/toggle"), ("post", "/api/bot/reset-frames"),
                         ("post", "/api/history/start"), ("get", "/api/history/status"),
                         ("get", "/api/history/zip")]:
        assert getattr(client, method)(path, json={}).status_code == 401


def test_toggle_on_refused_without_demo_mode(client):
    r = client.post("/api/bot/toggle", json={"on": True}, headers=H)
    assert r.status_code == 400 and client.get("/api/state").json["on"] is False


def test_history_start_requires_broker(client):
    r = client.post("/api/history/start", json={}, headers=H)
    assert r.status_code == 400


def test_keepalive_noop_without_render_url(client, monkeypatch):
    import app as appmod
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    assert appmod.keepalive_once() is False


def test_boot_does_not_wait_for_hanging_persistence(client, monkeypatch):
    import time as _t
    import app as appmod

    class FakePersist:
        def __init__(self):
            self.state = {"enabled": True, "error": None}
        def restore(self):
            _t.sleep(30)                         # يعلّق
        def start(self):
            pass

    class FakeEx:
        def __init__(self, store): pass

    class FakeBot:
        def __init__(self, *a, **k):
            self.j = object()
            self.state = {}
        def tick(self): pass

    monkeypatch.setattr(appmod, "RESTORE_WAIT_S", 0.2)
    monkeypatch.setattr(appmod.Persist, "from_env", classmethod(lambda cls, f, s: FakePersist()))
    monkeypatch.setattr(appmod, "SignalExecutor", FakeEx)
    monkeypatch.setattr(appmod, "Scalper", FakeBot)
    monkeypatch.setattr(appmod, "NewsFilter", lambda **k: None)
    monkeypatch.setattr(appmod, "_loop", lambda bot: None)
    monkeypatch.setattr(appmod, "Journal", lambda p: object())
    appmod.SB.update(bot=None, persist=None, error=None)
    t0 = _t.time()
    appmod.boot()
    assert _t.time() - t0 < 5
    assert appmod.SB["bot"] is not None and appmod.SB["stage"] == "تعمل"
    assert "لم تنتهِ" in appmod.SB["persist"].state["error"]
    appmod.SB.update(bot=None, persist=None)


def test_stuck_where_reports_blocked_thread(client):
    import threading
    import time as _t
    import app as appmod
    ev = threading.Event()

    def blocked():
        appmod.SB["thread"] = threading.get_ident()
        ev.wait(5)
    appmod.SB.update(bot=None)
    th = threading.Thread(target=blocked, daemon=True)
    appmod.SB["boot_thread"] = th
    th.start()
    _t.sleep(0.2)
    where = appmod._stuck_where()
    ev.set()
    assert where and any("blocked" in ln or "wait" in ln for ln in where)


def test_ensure_started_restarts_after_fork(monkeypatch):
    """بعد fork تبقى SB من الأب بلا خيوط: يجب أن يبدأ التشغيل من جديد في العملية الحالية."""
    import app as A
    monkeypatch.delenv("DISABLE_SCHEDULER", raising=False)
    started = []
    monkeypatch.setattr(A, "boot", lambda: started.append(1))
    monkeypatch.setattr(A, "_keepalive_loop", lambda: None)
    A.SB.update(pid=-1, bot=None, stage="التخزين الدائم")
    A.ensure_started()
    A.SB["boot_thread"].join(2)
    assert started == [1] and A.SB["pid"] == __import__("os").getpid() and A.SB["stage"] == "لم يبدأ"


def test_symbol_toggle_requires_password_and_known_symbol(client, monkeypatch):
    import app as appmod
    r = client.post("/api/bot/symbol", json={"symbol": "XAUUSDm", "on": False})
    assert r.status_code == 401
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    r = client.post("/api/bot/symbol", json={"symbol": "XAUUSDm", "on": False}, headers={"X-Admin-Password": "pw"})
    assert r.status_code == 400                      # البوت لم يبدأ في الاختبار
    assert appmod.sym_on("XAUUSDm") is True and appmod.sym_on("EURUSDm") is False   # اليورو معطّل افتراضياً
    appmod.store.meta_set("scalper_syms", {"EURUSDm": True, "XAUUSDm": False})
    assert appmod.sym_on("EURUSDm") is True and appmod.sym_on("XAUUSDm") is False


def test_frame_endpoint_validates_and_saves(client):
    r = client.post("/api/bot/frame", json={"frame": "H4"}, headers=H)
    assert r.status_code == 400
    r = client.post("/api/bot/frame", json={"frame": "H1"}, headers=H)
    assert r.status_code == 200 and r.get_json()["frame"] == "H1"
    r = client.post("/api/bot/frame", json={"frame": "H1"})
    assert r.status_code in (401, 403)


def test_grid_toggle_needs_password_and_demo_and_is_mutually_exclusive(client, monkeypatch):
    assert client.post("/api/grid/toggle", json={"on": True}).status_code == 401
    assert client.post("/api/grid/toggle", json={"on": True}, headers=H).status_code == 400
    monkeypatch.setenv("SIGNALBOT_MODE", "demo")
    import app as A
    monkeypatch.setattr(A, "boot", lambda: None)
    A.store.meta_set("scalper_on", True)
    r = client.post("/api/grid/toggle", json={"on": True}, headers=H)
    assert r.status_code == 200 and r.json["grid_on"] is True and r.json["on"] is False
    r = client.post("/api/bot/toggle", json={"on": True}, headers=H)
    assert r.json["on"] is True and r.json["grid_on"] is False
