"""หน้ารายผู้ป่วยต้องเข้าระบบด้วยชื่อ/รหัส HOSxP (เฉพาะเครื่องใน รพ.)

- ผู้ใช้ HOSxP ที่ไม่ได้ถูกปิด (account_disable) เข้าได้ทุกคน — ตรวจสดกับ hos.opduser ทุกครั้งที่ login (hosxp_auth)
- แอปไม่เก็บรหัสผ่าน ไม่เขียน HOSxP · session อยู่ได้ SESSION_HOURS ชั่วโมง แล้วต้อง login ใหม่
- login ได้เฉพาะจาก LAN (หน้าที่ป้องกันก็เปิดได้เฉพาะ LAN อยู่แล้ว) · ผิดเกิน MAX_FAILS ครั้งใน WINDOW_S วินาทีต่อชื่อ/ต่อ IP = รอ
- ไม่ได้ตั้ง secret key = หน้าที่ป้องกันปิด (503) แทนที่จะเปิดโดยไม่ต้อง login
- บันทึกการ login และการเปิดหน้ารายผู้ป่วย (ชื่อผู้ใช้ + path) ลง log ของแอป
"""
import functools
import hmac
import logging
import secrets
import threading
import time
from datetime import timedelta

from flask import current_app, redirect, render_template_string, request, session, url_for

import hosxp_auth

log = logging.getLogger("hosxp_gate")

SESSION_HOURS = 8
MAX_FAILS = 5
WINDOW_S = 15 * 60

_fails = {}
_lock = threading.Lock()

PAGE = """<!doctype html>
<html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>เข้าสู่ระบบ · {{ title }}</title>
<style>
body{font-family:system-ui,"Sarabun",sans-serif;background:#f4f6f8;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}
.card{background:#fff;padding:28px 32px;border-radius:12px;box-shadow:0 2px 12px #0001;width:min(360px,90vw)}
h1{font-size:1.2rem;margin:0 0 4px}p{color:#555;font-size:.9rem;margin:4px 0 14px}
label{display:block;margin:10px 0 4px;font-size:.9rem}input{width:100%;box-sizing:border-box;padding:9px;border:1px solid #ccd;border-radius:8px;font-size:1rem}
button{margin-top:16px;width:100%;padding:10px;border:0;border-radius:8px;background:#1f6feb;color:#fff;font-size:1rem;cursor:pointer}
.err{background:#fde8e8;color:#9b1c1c;padding:8px 10px;border-radius:8px;font-size:.9rem}a{color:#1f6feb}
</style></head><body><form class="card" method="post">
<h1>{{ title }}</h1><p>หน้านี้มีข้อมูลรายผู้ป่วย · ใช้ชื่อและรหัสเดียวกับโปรแกรม HOSxP</p>
{% if error %}<div class="err">{{ error }}</div>{% endif %}
<input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="next" value="{{ next }}">
<label>ชื่อผู้ใช้ HOSxP<input name="username" autocomplete="username" autocapitalize="none" required autofocus></label>
<label>รหัสผ่าน HOSxP<input name="password" type="password" autocomplete="current-password" required></label>
<button type="submit">เข้าสู่ระบบ</button>
<p style="margin-top:14px"><a href="{{ home }}">← กลับแดชบอร์ด</a></p>
</form></body></html>"""


def init(app, *, fetch_one, from_lan, secret_key, cookie_name, title, enabled=True, bypass=None, events=None,
         client_ip=None):
    """ผูก /login /logout และตั้งค่า session · fetch_one(sql, args) -> dict · from_lan() -> bool
    bypass() -> bool = คำขอภายในที่ผ่านได้โดยไม่ login (เช่น chromium ที่แอปเปิดเองตอนส่งออกไฟล์)
    events(kind, user, ip) = แจ้งผล login ("ok" / "fail") ให้ระบบแจ้งเตือน (login_notify)
    client_ip() -> IP ผู้ใช้จริงหลัง proxy (ไม่ส่ง = REMOTE_ADDR ซึ่งหลัง Apache คือ 127.0.0.1 ของทุกคน)"""
    if secret_key:
        app.secret_key = secret_key
    app.config.update(SESSION_COOKIE_NAME=cookie_name, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS))
    app.extensions["hosxp_gate"] = {"fetch_one": fetch_one, "from_lan": from_lan, "enabled": enabled,
                                    "ready": bool(secret_key), "title": title, "bypass": bypass,
                                    "events": events, "client_ip": client_ip}
    app.add_url_rule("/login", "hosxp_login", _login, methods=["GET", "POST"])
    app.add_url_rule("/logout", "hosxp_logout", _logout, methods=["POST"])
    app.jinja_env.globals.update(hosxp_user=current_user, hosxp_csrf=_csrf)


def _cfg():
    return current_app.extensions["hosxp_gate"]


def current_user():
    """ชื่อผู้ใช้ HOSxP ที่ login อยู่ (None = ยังไม่ login)"""
    exp = session.get("hx_exp", 0)
    return session.get("hx_user") if exp > time.time() else None


def _ip():
    fn = _cfg().get("client_ip")
    try:
        return (fn() if fn else request.remote_addr) or ""
    except Exception:  # noqa: BLE001
        return request.remote_addr or ""


def _csrf():
    if "hx_csrf" not in session:
        session["hx_csrf"] = secrets.token_urlsafe(24)
    return session["hx_csrf"]


def _csrf_ok():
    want = session.get("hx_csrf")
    return bool(want) and hmac.compare_digest(want, request.form.get("csrf", ""))


def _safe_next(nxt):
    root = request.script_root or ""
    if not nxt or "\\" in nxt or any(ord(c) < 0x20 for c in nxt) or nxt.startswith("//"):
        return None
    return nxt if nxt.startswith(root + "/") and not nxt.startswith(root + "//") else None


def _throttled(keys):
    now = time.time()
    with _lock:
        for k in list(_fails):
            _fails[k] = [t for t in _fails[k] if now - t < WINDOW_S]
            if not _fails[k]:
                del _fails[k]
        return any(len(_fails.get(k, ())) >= MAX_FAILS for k in keys)


def _fail(keys):
    with _lock:
        for k in keys:
            _fails.setdefault(k, []).append(time.time())


def _not_ready():
    return ("ยังไม่ได้ตั้ง secret key ของแอป — หน้ารายผู้ป่วยปิดไว้ก่อน (แจ้งผู้ดูแลระบบ)", 503,
            {"Content-Type": "text/plain; charset=utf-8"})


def _login():
    cfg = _cfg()
    if not cfg["ready"]:
        return _not_ready()
    if not cfg["from_lan"]():
        return ("เข้าสู่ระบบได้เฉพาะเครื่องในเครือข่ายของโรงพยาบาล", 403,
                {"Content-Type": "text/plain; charset=utf-8"})
    nxt = request.values.get("next", "")
    home = (request.script_root or "") + "/"
    error, status = None, 200
    if request.method == "POST":
        username = request.form.get("username", "").strip()[:64]
        password = request.form.get("password", "")
        keys = ("u:" + username.lower(), "ip:" + _ip())
        if not _csrf_ok():
            error, status = "หน้านี้หมดอายุ กรุณาลองใหม่", 400
        elif _throttled(keys):
            error, status = f"ใส่รหัสผิดหลายครั้งเกินไป ลองใหม่ในอีก {WINDOW_S // 60} นาที", 429
        elif name := hosxp_auth.check(username, password, cfg["fetch_one"]):   # ชื่อตาม HOSxP ไม่ใช่ตามที่พิมพ์
            session.clear()
            session.permanent = True
            session["hx_user"] = name
            session["hx_exp"] = time.time() + SESSION_HOURS * 3600
            log.info("login (HOSxP) user=%s ip=%s", name, _ip())
            _event("ok", name)
            return redirect(_safe_next(nxt) or home)
        else:
            _fail(keys)
            log.info("login failed user=%s ip=%s", username, _ip())
            _event("fail", username)
            error = "ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง"
    resp = current_app.make_response((render_template_string(
        PAGE, title=cfg["title"], error=error, csrf=_csrf(), next=nxt, home=home), status))
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _event(kind, username):
    fn = _cfg().get("events")
    if fn:
        try:
            fn(kind, username, _ip())
        except Exception as e:  # noqa: BLE001 — การแจ้งเตือนต้องไม่ทำให้ login ใช้ไม่ได้
            log.warning("login event hook failed: %s", type(e).__name__)


def _logout():
    if _csrf_ok():
        session.clear()
    return redirect((request.script_root or "") + "/")


def login_required(view):
    """ใส่กับหน้ารายผู้ป่วย: ยังไม่ login → ไปหน้า login แล้วกลับมาที่เดิม · ปิดฟีเจอร์ (enabled=False) = ผ่าน"""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        cfg = _cfg()
        if not cfg["enabled"] or not cfg["from_lan"]():
            return view(*args, **kwargs)      # นอก LAN: ให้หน้าเดิมตัดสิน (ปฏิเสธอยู่แล้ว)
        if not cfg["ready"]:
            return _not_ready()
        if cfg.get("bypass") and cfg["bypass"]():
            return view(*args, **kwargs)
        user = current_user()
        if not user:
            if request.path.startswith("/api/"):
                return ("ต้องเข้าสู่ระบบ", 401, {"Content-Type": "text/plain; charset=utf-8"})
            return redirect(url_for("hosxp_login", next=request.script_root + request.full_path.rstrip("?")))
        log.info("view user=%s path=%s", user, request.path)
        return view(*args, **kwargs)
    return wrapped
