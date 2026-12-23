"""login_notify: แจ้งเตือนการเข้าระบบผ่าน MOPH Notify — เกณฑ์รหัสผิด, ผู้ดูแล, เข้าครั้งแรก, สรุปรายวัน, ปิดชื่อ, หน้าตั้งค่า"""
import re
import time

import pytest
from flask import Flask

import login_notify as ln


@pytest.fixture
def env(tmp_path, monkeypatch):
    sent = []
    state = {"user": "boss", "lan": True, "admin": False}
    monkeypatch.setattr(ln, "_send_async", lambda text, s: sent.append(text))
    monkeypatch.setattr(ln, "_start_ticker", lambda: None)
    app = Flask(__name__)
    app.secret_key = "t"
    ln._cfg.clear()
    ln.init(app, data_dir=str(tmp_path), title="Test App", current_user=lambda: state["user"],
            from_lan=lambda: state["lan"], admins=lambda: "boss, other", is_admin=lambda: state["admin"],
            known_user=lambda n: n in ("nurse1", "boss"), sender=lambda *a: sent.append(("SENT",) + a[:1]))
    return app, sent, state


def _on(**kw):
    ln._set({"enabled": "1", "client_key": "ck", "secret_key": "sk", **kw})


def test_off_by_default_sends_nothing(env):
    _, sent, _ = env
    for _ in range(10):
        ln.record("fail", "nurse1", "192.168.70.5")
    ln.record("new", "nurse2", "192.168.70.5")
    assert sent == []
    with ln._conn() as c:                                          # ปิดอยู่ = ไม่เก็บเหตุการณ์ (ตารางไม่โตค้าง)
        assert c.execute("select count(*) from events").fetchone()[0] == 0


def test_fail_threshold_per_user_once_per_window(env):
    _, sent, _ = env
    _on()
    for _ in range(4):
        ln.record("fail", "nurse1", "192.168.70.5")
    assert sent == []
    ln.record("fail", "nurse1", "192.168.70.5")
    ln.record("fail", "nurse1", "192.168.70.5")
    assert len(sent) == 1 and "ใส่รหัสผิด 5 ครั้ง" in sent[0] and "nurse1" in sent[0]


def test_fail_threshold_per_ip_masks_unknown_names(env):
    _, sent, _ = env
    _on()
    for name in ("mypassword123", "a1", "b2", "c3", "nurse1"):
        ln.record("fail", name, "10.0.0.9")
    assert len(sent) == 1 and "IP 10.0.0.9" in sent[0]
    assert "mypassword123" not in sent[0] and "my***(13 ตัว)" in sent[0] and "nurse1" in sent[0]


def test_admin_and_first_login(env):
    _, sent, _ = env
    _on()
    ln.record("ok", "nurse1", "192.168.70.5")
    assert sent == []
    ln.record("ok", "boss", "192.168.70.5", via="hosxp", admin=True)
    ln.record("new", "nurse2", "192.168.70.5", via="hosxp_new")
    assert "ผู้ดูแลเข้าระบบ" in sent[0] and "รหัส HOSxP" in sent[0]
    assert "เข้าครั้งแรก" in sent[1] and "nurse2" in sent[1]


def test_every_login_option(env):
    _, sent, _ = env
    _on(every_login="1")
    ln.record("ok", "nurse1", "192.168.70.5")
    assert len(sent) == 1 and "เข้าระบบ" in sent[0]


def test_daily_summary_once(env):
    _, sent, _ = env
    _on(summary_time="07:30")
    lt = time.localtime()
    today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    with ln._conn() as c:
        for ts, kind, u in ((today0 - 3600, "ok", "nurse1"), (today0 - 3500, "ok", "nurse1"),
                            (today0 - 3400, "new", "nurse2"), (today0 - 3300, "fail", "x")):
            c.execute("insert into events(ts, kind, user, ip) values (?, ?, ?, ?)", (ts, kind, u, "1.2.3.4"))
    assert ln.maybe_send_summary(today0 + 7 * 3600) is False            # ยังไม่ถึงเวลา
    assert ln.maybe_send_summary(today0 + 8 * 3600) is True
    assert ln.maybe_send_summary(today0 + 9 * 3600) is False            # ส่งครั้งเดียวต่อวัน
    assert "เข้าสำเร็จ 3 ครั้ง · 2 คน (ใหม่ 1)" in sent[0] and "nurse1 ×2" in sent[0] and "รหัสผิด 1 ครั้ง" in sent[0]


def test_page_access(env):
    app, _, state = env
    c = app.test_client()
    assert c.get("/notify").status_code == 200
    state["user"] = "nurse1"
    assert c.get("/notify").status_code == 403
    state["admin"] = True
    assert c.get("/notify").status_code == 200
    state["lan"] = False
    assert c.get("/notify").status_code == 403
    state.update(lan=True, user=None)
    assert c.get("/notify").status_code == 403


def test_page_saves_keeps_keys_and_never_shows_them(env):
    app, sent, _ = env
    c = app.test_client()
    tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/notify").get_data(as_text=True)).group(1)
    c.post("/notify", data={"csrf": tok, "enabled": "1", "client_key": "CK-SECRET", "secret_key": "SK-SECRET",
                            "fail_alert": "1", "fail_n": "3", "fail_min": "10", "summary_time": "06:00"})
    s = ln.get_settings()
    assert (s["enabled"], s["client_key"], s["fail_n"], s["summary_time"]) == ("1", "CK-SECRET", "3", "06:00")
    html = c.post("/notify", data={"csrf": tok, "enabled": "1", "action": "test"}).get_data(as_text=True)
    assert ln.get_settings()["secret_key"] == "SK-SECRET"                # ช่องว่าง = คงค่าเดิม
    assert "CK-SECRET" not in html and "SK-SECRET" not in html
    assert sent and sent[-1][0] == "SENT" and "ส่งข้อความทดสอบแล้ว" in html


def test_page_requires_csrf(env):
    app, _, _ = env
    assert app.test_client().post("/notify", data={"enabled": "1"}).status_code == 400


def test_record_never_raises(env, monkeypatch):
    monkeypatch.setattr(ln, "_conn", lambda: (_ for _ in ()).throw(OSError("disk")))
    ln.record("fail", "x", "1.2.3.4")


def test_send_moph_rejects_non_https():
    with pytest.raises(ln.NotifyError):
        ln.send_moph("x", "http://example.invalid", "a", "b")


def test_app_csrf_token_is_used_when_given(env, monkeypatch):
    app, _, _ = env
    monkeypatch.setitem(ln._cfg, "csrf_token", lambda: "APP-TOKEN")
    c = app.test_client()
    assert 'value="APP-TOKEN"' in c.get("/notify").get_data(as_text=True)
    assert c.post("/notify", data={"csrf": "APP-TOKEN", "action": "save", "fail_n": "4"}).status_code == 200
    assert ln.get_settings()["fail_n"] == "4"
    assert c.post("/notify", data={"csrf": "nope", "action": "save"}).status_code == 400
