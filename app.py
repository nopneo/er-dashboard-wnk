"""ER Dashboard — แดชบอร์ดบริหารจัดการห้องฉุกเฉิน (HOSxP)

รันเอง:      python app.py            → http://127.0.0.1:6200/
production:  gunicorn -b 127.0.0.1:6200 app:app หลัง Apache (sub-path เช่น /erdash/) — ห้ามเปิด 0.0.0.0
"""

import functools
import hashlib
import ipaddress
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import date, timedelta
from io import BytesIO

try:
    import fcntl                      # Linux/macOS — ล็อกไฟล์ข้ามโปรเซสของ gunicorn
except ImportError:                   # Windows
    fcntl = None

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session, url_for
from flask.sessions import SecureCookieSessionInterface
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.security import check_password_hash

import cases
import check
import db
import er_quality
import hosxp_gate
import login_notify
import nurse_report
import privacy
import queries
import render
from cache import TTLCache


_PREFIX_RE = re.compile(r"(/[A-Za-z0-9._~-]+)+/?")


class PrefixMiddleware:
    """อ่าน X-Forwarded-Prefix → SCRIPT_NAME และ X-Forwarded-Proto → url_scheme (sub-path หลัง proxy)"""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        # เชื่อ header เฉพาะจาก reverse proxy บนเครื่องเดียวกัน (TRUSTED_PROXIES) — เครื่องที่ต่อพอร์ตแอปตรงแก้ลิงก์ไม่ได้
        trusted = environ.get("REMOTE_ADDR", "") in TRUSTED_PROXIES
        prefix = environ.get("HTTP_X_FORWARDED_PREFIX", "") if trusted else ""
        # รับเฉพาะ path ภายใน เช่น /erdash — กันคนส่ง header ปลอม (//evil.example) ให้ลิงก์ชี้ออกนอกเว็บ
        if prefix and _PREFIX_RE.fullmatch(prefix):
            environ["SCRIPT_NAME"] = prefix.rstrip("/")
            path = environ.get("PATH_INFO", "")
            if path.startswith(prefix):
                environ["PATH_INFO"] = path[len(prefix):] or "/"
        proto = environ.get("HTTP_X_FORWARDED_PROTO") if trusted else None
        if proto in ("http", "https"):
            environ["wsgi.url_scheme"] = proto
        return self.wsgi_app(environ, start_response)


app = Flask(__name__)
app.wsgi_app = PrefixMiddleware(app.wsgi_app)

VERSION = "1.12.1"
ICON_VERSION = "1"
DEV_CONTACT = "นายเผด็จชัย สิงหล โรงพยาบาลวังน้ำเขียว"

_HERE = os.path.dirname(os.path.abspath(__file__))
_hosp_cache = TTLCache(maxsize=1)


def hospital_name():
    """ชื่อโรงพยาบาล: env ER_HOSPITAL_NAME > opdconfig.hospitalname ของ HOSxP > "โรงพยาบาล" """
    env = os.getenv("ER_HOSPITAL_NAME")
    if env:
        return env
    hit = _hosp_cache.get("n", 3600)
    if hit:
        return hit
    try:
        name = (db.fetch_one("select hospitalname from opdconfig limit 1").get("hospitalname") or "").strip()
    except Exception:
        name = ""
    name = name or "โรงพยาบาล"
    _hosp_cache.set("n", name)
    return name


@app.context_processor
def _branding():
    img = lambda n: os.path.exists(os.path.join(_HERE, "static", "img", n))
    return {
        "hospital": hospital_name(),
        "hospital_en": os.getenv("ER_HOSPITAL_NAME_EN", ""),
        "logo_url": url_for("static", filename="img/hospital_logo.png" if img("hospital_logo.png")
                            else "img/logo.png") + "?v=" + ICON_VERSION,
        "hero_url": url_for("static", filename="img/hero.jpg") if img("hero.jpg") else None,
        "version": VERSION,
        "contact": os.getenv("ER_CONTACT", "ผู้ดูแลระบบสารสนเทศของโรงพยาบาล"),
        "dev_contact": os.getenv("ER_DEV_CONTACT", DEV_CONTACT),
        "css_v": VERSION,
    }


#: ทุกอย่างโหลดจากเว็บตัวเองเท่านั้น (ไม่มี CDN) · inline ใช้กับ style/สคริปต์ปุ่มส่งออกในหน้า
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'self'; "
       "form-action 'self'; frame-ancestors 'self'")


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Content-Security-Policy", CSP)
    # cookie ผ่าน https (หลัง proxy) ให้ Secure — เข้าตรง http://<ip>:6200 บน LAN ยังใช้ได้
    if request.is_secure:
        resp.headers.setlist("Set-Cookie", [c if "; Secure" in c else c + "; Secure"
                                            for c in resp.headers.getlist("Set-Cookie")])
    return resp


#: ช่วงวันที่ยาวสุดที่ดึงได้ต่อครั้ง — กันการดึงหลายปีจนฐานข้อมูล HOSxP ช้าทั้งโรงพยาบาล
MAX_DAYS = int(os.getenv("ER_MAX_DAYS", "366"))


def _parse_date(v):
    try:
        return date.fromisoformat(v)
    except (TypeError, ValueError):
        return None


def _range(max_days, default_d1):
    """(d1, d2) ที่ผ่านการตรวจแล้ว — ถูกต่อเข้า SQL จึงรับเฉพาะวันที่ที่ parse ได้"""
    today = date.today()
    d1 = _parse_date(request.args.get("d1")) or default_d1
    d2 = _parse_date(request.args.get("d2")) or today
    d2 = min(d2, today)
    d1 = min(d1, d2)
    if (d2 - d1).days >= max_days:
        d1 = d2 - timedelta(days=max_days - 1)
    return d1.isoformat(), d2.isoformat()


def _params():
    """(d1, d2, shift) ที่ผ่านการตรวจแล้ว — ค่าเหล่านี้ถูกต่อเข้า SQL จึงรับเฉพาะรูปแบบที่รู้จัก"""
    d1, d2 = _range(MAX_DAYS, date.today().replace(day=1))
    shift = request.args.get("shift") or "all"
    if shift not in queries.SHIFTS:
        shift = "all"
    return d1, d2, shift


def _public_view():
    """คนนอก รพ. → ช่วงวันที่ปัดเป็นเดือนเต็ม และบล็อก CPR ช่องเล็กแสดง "<5" (privacy.py)
    public=1 = บังคับโหมดสาธารณะ (ใช้ตอนส่งออกไฟล์ให้คนนอก เพราะ chromium เรียกหน้าเว็บจาก 127.0.0.1 ซึ่งนับเป็นคนใน)"""
    if not privacy.enabled():
        return False
    return request.args.get("public") == "1" or not _from_lan()


def _view_params():
    """(d1, d2, shift, public) ของหน้าแดชบอร์ด"""
    d1, d2, shift = _params()
    public = _public_view()
    if public:
        d1, d2 = privacy.month_window(d1, d2)
    return d1, d2, shift, public


def _view_data(d1, d2, shift, public):
    data = queries.build(d1, d2, shift)
    return privacy.public_ctx(data) if public else data


@app.route("/")
@hosxp_gate.login_required
def dashboard():
    d1, d2, shift, public = _view_params()
    return render_template("dashboard.html", d=_view_data(d1, d2, shift, public), presets=_fy_presets(),
                           print_mode=request.args.get("print") == "1", public_view=public)


@app.route("/api/data.json")
@hosxp_gate.login_required
def api_data():
    d1, d2, shift, public = _view_params()
    return jsonify(_view_data(d1, d2, shift, public))


def _fy_start(today=None):
    today = today or date.today()
    return date(today.year - (0 if today.month >= 10 else 1), 10, 1)


def _fy_label(fy):
    """ปีงบประมาณ (พ.ศ.) ของปีที่เริ่มวันที่ fy — 1 ต.ค. 2568 → ปีงบ 2569"""
    return f"ปีงบ {fy.year + 544}"


def _fy_presets(today=None, years=3):
    """ปุ่มลัดดูรายปีงบประมาณ (1 ต.ค. – 30 ก.ย.) — ปีปัจจุบันถึงวันนี้ แล้วย้อนหลัง"""
    today = today or date.today()
    fy, out = _fy_start(today), []
    for i in range(years):
        d1 = fy.replace(year=fy.year - i)
        d2 = today if i == 0 else d1.replace(year=d1.year + 1) - timedelta(days=1)
        out.append({"label": _fy_label(d1), "d1": d1.isoformat(), "d2": d2.isoformat()})
    return out


def _nurse_params():
    """ค่าเริ่มต้น = ตั้งแต่ต้นปีงบประมาณที่แล้ว (เห็นปีเต็ม 1 ปี + ปีปัจจุบัน)"""
    fy = _fy_start()
    return _range(nurse_report.MAX_DAYS, fy.replace(year=fy.year - 1))


# ---- รหัสเข้าดูรายงานพยาบาลตรวจแทนแพทย์ (มีชื่อพยาบาลรายคน)
# ไม่ตั้ง ER_NP_PASS_HASH = ปิดหน้ารายงาน · ต้องการเปิดโดยไม่ใช้รหัส (เช่นใช้เฉพาะใน LAN) ตั้ง ER_NP_OPEN=1
# เก็บเฉพาะ hash: python -c "from werkzeug.security import generate_password_hash as g; print(g(input(), method='pbkdf2:sha256'))"
NP_PASS_HASH = os.getenv("ER_NP_PASS_HASH", "").strip()
#: เปลี่ยนรหัส = tag เปลี่ยน → session เดิมใช้ไม่ได้ทันที
_NP_TAG = hashlib.sha256(NP_PASS_HASH.encode()).hexdigest()[:16]
NP_OPEN = not NP_PASS_HASH and os.getenv("ER_NP_OPEN") == "1"
NP_LOGIN_HOURS = int(os.getenv("ER_NP_LOGIN_HOURS", "12"))
NP_MAX_FAIL = 10
NP_FAIL_WINDOW = 900
_np_fail = TTLCache(maxsize=512)
#: เพดานรวมทุก IP — รหัสกลางตัวเดียวเปิดจากอินเทอร์เน็ตได้ ผู้โจมตีที่มีหลาย IP เลี่ยงเพดานต่อ IP ได้
#: ผิดรวมครบเท่านี้ใน NP_FAIL_WINDOW → พักการ login ทุกคน (นับแยกต่อ worker ของ gunicorn)
NP_MAX_FAIL_ALL = int(os.getenv("ER_NP_MAX_FAIL_ALL", "30"))
_np_fail_all = []
_np_fail_lock = threading.Lock()


def _np_global_fails(add=False):
    """จำนวนครั้งที่ใส่รหัสผิดรวมทุก IP ใน NP_FAIL_WINDOW วินาทีล่าสุด (add=True = นับเพิ่มหนึ่งครั้งก่อน)"""
    now = time.time()
    with _np_fail_lock:
        _np_fail_all[:] = [t for t in _np_fail_all if now - t < NP_FAIL_WINDOW]
        if add:
            _np_fail_all.append(now)
        return len(_np_fail_all)

# gunicorn หลาย worker ต้องใช้ key เดียวกัน — ไม่ตั้ง ER_SECRET_KEY ก็ derive จาก hash ของรหัส
app.secret_key = (os.getenv("ER_SECRET_KEY")
                  or (hashlib.sha256(("erdash-session:" + NP_PASS_HASH).encode()).hexdigest() if NP_PASS_HASH
                      else secrets.token_hex(32)))
class _SessionInterface(SecureCookieSessionInterface):
    """cookie ติด Secure เมื่อคำขอเข้ามาทาง https (หลัง Apache = X-Forwarded-Proto จาก proxy ที่ไว้ใจ)
    เข้าตรงแบบ http บนเครื่องตัวเอง (ทดสอบ) ยังใช้ได้"""

    def get_cookie_secure(self, app):
        return request.is_secure or super().get_cookie_secure(app)


app.session_interface = _SessionInterface()
app.config.update(SESSION_COOKIE_NAME="erdash_session",   # ไม่ชนกับ cookie "session" ของแอปอื่นในโดเมนเดียวกัน
                  SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=NP_LOGIN_HOURS))
_np_token = URLSafeTimedSerializer(app.secret_key, salt="nurse-export")
_hx_render = URLSafeTimedSerializer(app.secret_key, salt="hosxp-render")


def _render_bypass():
    """chromium ของปุ่มส่งออก (เปิดหน้าเองจากเครื่องนี้) ผ่านด่าน HOSxP ได้ด้วยโทเคนอายุ 3 นาที
    — เฉพาะคำขอตรงจาก loopback ที่ไม่ผ่าน Apache/cloudflared (ไม่มี X-Forwarded-For / CF-Connecting-IP)"""
    if (request.remote_addr not in ("127.0.0.1", "::1") or request.headers.get("X-Forwarded-For")
            or request.headers.get("CF-Connecting-IP")):
        return False
    try:
        return _hx_render.loads(request.args.get("rt", ""), max_age=180) == "render"
    except BadSignature:
        return False


#: ใน รพ. ต้อง login ด้วยชื่อ/รหัส HOSxP ก่อนดูทุกหน้า (นอก รพ. หน้าสาธารณะ/รายงานพยาบาลตามเดิม) · ER_HOSXP_LOGIN=0 = ปิด
#: รายงานพยาบาล / รายชื่อเคส ยังต้องใส่รหัส ER_NP_PASS_HASH เพิ่มอีกชั้นเหมือนเดิม
#: ต้องมี ER_SECRET_KEY หรือ ER_NP_PASS_HASH (key เดียวกันทุก worker) ไม่งั้นหน้าในเครือข่ายปิด (503)
hosxp_gate.init(app, fetch_one=lambda sql, args: db.fetch_one(sql, args), from_lan=lambda: _from_lan(),
                secret_key=app.secret_key if (os.getenv("ER_SECRET_KEY") or NP_PASS_HASH) else "",
                cookie_name="erdash_session", title="ER Dashboard",
                enabled=os.getenv("ER_HOSXP_LOGIN", "1") == "1", bypass=_render_bypass,
                events=lambda kind, user, ip: login_notify.record(kind, user, ip, via="hosxp",
                                                                   admin=login_notify.listed_admin(user)),
                client_ip=lambda: _client_ip())
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=max(NP_LOGIN_HOURS, hosxp_gate.SESSION_HOURS))
#: แจ้งเตือนการเข้าระบบเข้ากลุ่ม LINE (MOPH Notify) — ตั้งค่าที่ /notify (ปิดไว้เป็นค่าเริ่มต้น)
#: เปิดหน้าตั้งค่าได้: ชื่อผู้ใช้ HOSxP ใน ER_NOTIFY_ADMINS · เฉพาะเครื่องใน รพ. · เก็บค่าที่ ER_DATA_DIR (ค่าเริ่มต้น ./data)
def _hosxp_has(name):
    row = db.fetch_one("select loginname as u from opduser where loginname = %s limit 1", (name,))
    return str(row.get("u") or "") == name


login_notify.init(app, data_dir=os.getenv("ER_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"),
                  title="ER Dashboard", current_user=hosxp_gate.current_user, from_lan=lambda: _from_lan(),
                  admins=lambda: os.getenv("ER_NOTIFY_ADMINS", ""), known_user=_hosxp_has)


def _np_ok():
    """ผ่านรหัสแล้ว หรือเป็น chromium ของปุ่มส่งออกที่ถือ token อายุสั้น"""
    if NP_OPEN or (NP_PASS_HASH and session.get("np") == _NP_TAG):
        return True
    if not NP_PASS_HASH:
        return False
    try:
        return _np_token.loads(request.args.get("t", ""), max_age=120) == _NP_TAG
    except BadSignature:
        return False


#: เครื่อง reverse proxy ที่เชื่อ header IP ของผู้ใช้ได้ — คนอื่นส่ง header ปลอมมาเลี่ยงการนับรหัสผิดไม่ได้
TRUSTED_PROXIES = {x.strip() for x in os.getenv("ER_TRUSTED_PROXIES", "127.0.0.1,::1").split(",") if x.strip()}

#: ช่วง IP ของ Cloudflare (https://www.cloudflare.com/ips/) — เชื่อ CF-Connecting-IP เฉพาะคำขอที่มาจากช่วงนี้จริง
_CF_DEFAULT = ("173.245.48.0/20,103.21.244.0/22,103.22.200.0/22,103.31.4.0/22,141.101.64.0/18,108.162.192.0/18,"
               "190.93.240.0/20,188.114.96.0/20,197.234.240.0/22,198.41.128.0/17,162.158.0.0/15,104.16.0.0/13,"
               "104.24.0.0/14,172.64.0.0/13,131.0.72.0/22,2400:cb00::/32,2606:4700::/32,2803:f800::/32,"
               "2405:b500::/32,2405:8100::/32,2a06:98c0::/29,2c0f:f248::/32")


def _nets(spec):
    out = []
    for x in spec.split(","):
        try:
            out.append(ipaddress.ip_network(x.strip(), strict=False))
        except ValueError:
            pass
    return out


CF_NETS = _nets(os.getenv("ER_CF_RANGES", _CF_DEFAULT))


def _is_cf(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in CF_NETS)


def _client_ip():
    """IP ผู้ใช้สำหรับนับรหัสผิด

    ค่าท้ายสุดของ X-Forwarded-For คือเครื่องที่ต่อเข้า Apache จริง (Apache ต่อท้ายเอง ผู้ใช้ปลอมไม่ได้)
    ถ้าเครื่องนั้นเป็น Cloudflare จึงเชื่อ CF-Connecting-IP — คนใน LAN ที่เข้า Apache ตรงส่ง CF-Connecting-IP ปลอม
    เพื่อเปลี่ยน IP หลบการพักรหัสไม่ได้
    """
    peer = request.remote_addr
    if peer not in TRUSTED_PROXIES:
        return peer
    xff = [x.strip() for x in request.headers.get("X-Forwarded-For", "").split(",") if x.strip()]
    hop = xff[-1] if xff else peer
    cf = request.headers.get("CF-Connecting-IP", "").strip()
    return cf if cf and _is_cf(hop) else hop


def nurse_required(view):
    @functools.wraps(view)
    def wrapped(*a, **kw):
        if not _np_ok():
            return redirect(url_for("nurse_login", d1=request.args.get("d1"), d2=request.args.get("d2")))
        return view(*a, **kw)
    return wrapped


@app.route("/nurse/login", methods=["GET", "POST"])
def nurse_login():
    if NP_OPEN:
        return redirect(url_for("nurse"))
    if not NP_PASS_HASH:            # ยังไม่ได้ตั้งรหัส — ปิดรายงานไว้ก่อน ไม่ให้ชื่อบุคลากรเปิดดูได้ทั่วไป
        return render_template("nurse_login.html", error=None, back={}, closed=True), 403
    src = request.form if request.method == "POST" else request.args
    back = {k: v.isoformat() for k in ("d1", "d2") if (v := _parse_date(src.get(k)))}
    if src.get("next") in cases.KINDS:          # มาจากหน้ารายชื่อเคส (/cases/<kind>) — ใส่รหัสแล้วกลับไปที่นั่น
        back["next"] = src.get("next")
        if src.get("shift") in queries.SHIFTS:
            back["shift"] = src.get("shift")
    error = None
    if request.method == "POST":
        ip = _client_ip()
        fails = _np_fail.get(ip, NP_FAIL_WINDOW) or 0
        if fails >= NP_MAX_FAIL or (NP_MAX_FAIL_ALL and _np_global_fails() >= NP_MAX_FAIL_ALL):
            error = "ใส่รหัสผิดหลายครั้ง กรุณารอ 15 นาทีแล้วลองใหม่"
        elif check_password_hash(NP_PASS_HASH, request.form.get("passcode", "").strip()):
            hx = {k: v for k, v in session.items() if k.startswith("hx_")}   # คง login HOSxP ไว้
            session.clear()
            session.update(hx)
            session.permanent = True
            session["np"] = _NP_TAG
            if "next" in back:
                return redirect(url_for("cases_page", kind=back["next"], **{k: v for k, v in back.items() if k != "next"}))
            return redirect(url_for("nurse", **back))
        else:
            _np_fail.set(ip, fails + 1)
            _np_global_fails(add=True)
            app.logger.warning("nurse login failed from %s", ip)
            time.sleep(1)                      # ชะลอการเดารหัส
            error = "รหัสไม่ถูกต้อง"
    return render_template("nurse_login.html", error=error, back=back, closed=False,
                           gate_title="รายชื่อเคสสำหรับทบทวน" if "next" in back else None), (401 if error else 200)


@app.route("/nurse/logout")
def nurse_logout():
    session.pop("np", None)
    return redirect(url_for("dashboard"))


def _nurse_presets():
    today, fy = date.today(), _fy_start()
    prev = fy.replace(year=fy.year - 1)
    last_m = today.replace(day=1) - timedelta(days=1)
    out = [
        (_fy_label(fy), fy, today),
        (_fy_label(prev), prev, fy - timedelta(days=1)),
        ("2 ปีงบล่าสุด", prev, today),
        # ถอย 330 วันจากวันที่ 1 ของเดือนล่าสุด ตกในเดือนที่ 11 ก่อนหน้าเสมอ
        ("12 เดือนที่ครบ", (last_m.replace(day=1) - timedelta(days=330)).replace(day=1), last_m),
        ("3 ปีงบ", prev.replace(year=prev.year - 1), today),
    ]
    return [{"label": l, "d1": a.isoformat(), "d2": b.isoformat()} for l, a, b in out]


@app.route("/nurse")
@hosxp_gate.login_required
@nurse_required
def nurse():
    d1, d2 = _nurse_params()
    return render_template("nurse.html", d=nurse_report.build(d1, d2), presets=_nurse_presets(),
                           print_mode=request.args.get("print") == "1", locked=bool(NP_PASS_HASH))


@app.route("/nurse.xlsx")
@hosxp_gate.login_required
@nurse_required
def nurse_xlsx():
    d1, d2 = _nurse_params()
    blob = nurse_report.to_xlsx(nurse_report.build(d1, d2), hospital_name())
    return send_file(BytesIO(blob), as_attachment=True, download_name=f"er_nurse_{d1}_{d2}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


class _RenderLock:
    """เรนเดอร์ทีละงานทั้งเครื่อง — chromium กินแรมสูง (ล็อกไฟล์ข้าม worker ของ gunicorn)"""

    def __init__(self, path):
        self._path = path
        self._thread = threading.Lock()
        self._fd = None

    def acquire(self, timeout):
        deadline = time.monotonic() + timeout
        got = self._thread.acquire(timeout=timeout) if timeout > 0 else self._thread.acquire(blocking=False)
        if not got:
            return False
        if fcntl is None:
            return True
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    self._thread.release()
                    return False
                time.sleep(0.5)

    def release(self):
        if self._fd is not None:
            fd, self._fd = self._fd, None
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self._thread.release()


_render_lock = _RenderLock(os.path.join(tempfile.gettempdir(), "er_dashboard_render.lock"))
EXPORT_WAIT = int(os.getenv("ER_EXPORT_WAIT", "0"))
EXPORT_CACHE_TTL = int(os.getenv("ER_EXPORT_CACHE_TTL", "300"))
_export_cache = TTLCache(maxsize=8)
EXPORT_ENABLED = os.getenv("ER_EXPORT", "1") != "0"
MIME = {"png": "image/png", "jpg": "image/jpeg", "pdf": "application/pdf"}


@app.context_processor
def _export_flag():
    return {"export_enabled": EXPORT_ENABLED}


@app.route("/export.<fmt>")
@hosxp_gate.login_required
def export(fmt):
    """ส่งออกหน้าแดชบอร์ดเป็น PNG / JPG / PDF ด้วย chromium headless (เรียกหน้าเดิมด้วย ?print=1)"""
    if fmt not in MIME or not EXPORT_ENABLED:
        return {"error": "รองรับเฉพาะ png, jpg, pdf" if EXPORT_ENABLED else "ปิดการส่งออกไฟล์"}, 404

    if request.args.get("page") == "nurse":       # รายงานพยาบาลตรวจแทนแพทย์
        if not _np_ok():
            return redirect(url_for("nurse_login", d1=request.args.get("d1"), d2=request.args.get("d2")))
        d1, d2 = _nurse_params()
        qs = urllib.parse.urlencode({"d1": d1, "d2": d2, "print": "1", "t": _np_token.dumps(_NP_TAG),
                                     "rt": _hx_render.dumps("render")})
        url = f"http://127.0.0.1:{os.getenv('PORT', '6200')}/nurse?{qs}"
        name = f"er_nurse_{d1}_{d2}.{fmt}"
    else:
        d1, d2, shift, public = _view_params()
        qs = urllib.parse.urlencode({"d1": d1, "d2": d2, "shift": shift, "print": "1",
                                     **({"public": "1"} if public else {}), "rt": _hx_render.dumps("render")})
        url = f"http://127.0.0.1:{os.getenv('PORT', '6200')}/?{qs}"
        name = f"er_{d1}_{d2}{'' if shift == 'all' else '_' + shift}.{fmt}" + ("|public" if public else "")
    cache_key = name                                            # ไฟล์ของคนนอกต้องไม่ได้ฉบับเต็มจาก cache
    name = name.split("|")[0]
    blob = _export_cache.get(cache_key, EXPORT_CACHE_TTL)
    if blob is not None:
        return send_file(BytesIO(blob), mimetype=MIME[fmt], as_attachment=True, download_name=name)
    if not _render_lock.acquire(timeout=EXPORT_WAIT):
        return ({"error": "กำลังส่งออกไฟล์ของผู้ใช้อื่นอยู่ ลองใหม่ในอีกครู่"}, 503, {"Retry-After": "30"})
    try:
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, name)
            render.render_to(fmt, url, out)
            blob = open(out, "rb").read()
        _export_cache.set(cache_key, blob)
        return send_file(BytesIO(blob), mimetype=MIME[fmt], as_attachment=True, download_name=name)
    except Exception as e:
        app.logger.exception("export failed")
        return {"error": f"ส่งออกไม่สำเร็จ: {type(e).__name__}"}, 500
    finally:
        _render_lock.release()


#: เครือข่ายเพิ่มเติมที่นับเป็น "ใน รพ." นอกจาก IP ภายใน (เช่น IP สาธารณะของ รพ. เมื่อเข้าผ่าน Cloudflare)
LAN_NETS = _nets(os.getenv("ER_LAN_NETS", ""))
#: IP ภายในมาตรฐาน — ระบุเอง ไม่ใช้ ip.is_private ที่นับช่วงสาธารณะบางช่วงเป็น private ด้วย
#: (เช่น 198.18.0.0/15, 203.0.113.0/24)
PRIVATE_NETS = _nets("10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128,fc00::/7")


def _from_lan():
    """คำขอนี้มาจากเครื่องใน รพ. หรือไม่ — ใช้ IP ผู้ใช้ตัวเดียวกับที่นับรหัสผิด (_client_ip)
    ซึ่งเชื่อ header เฉพาะจาก proxy ที่ไว้ใจ / Cloudflare จริง จึงปลอม X-Forwarded-For เพื่อเข้าหน้าเฉพาะ LAN ไม่ได้

    มี CF-Connecting-IP = มาผ่าน Cloudflare (ใส่ให้ทุกคำขอ คนข้างนอกลบไม่ได้) → นับเป็น LAN เฉพาะ IP ใน ER_LAN_NETS
    เพราะ cloudflared บนเครื่องเดียวกันต่อเข้ามาจาก 127.0.0.1 — ถ้า X-Forwarded-For หาย _client_ip ได้ 127.0.0.1
    และ IP ภายในใน X-Forwarded-For อาจเป็นค่าที่ผู้ใช้ส่งมาเอง จึงเชื่อ "IP ภายใน / loopback" เฉพาะคำขอที่ไม่ผ่าน Cloudflare
    (คนใน LAN ใส่ CF-Connecting-IP เองได้ แต่มีแต่จะทำให้ตัวเองเข้าไม่ได้)"""
    try:
        ip = ipaddress.ip_address((_client_ip() or "").strip())
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if any(ip in n for n in LAN_NETS):
        return True
    if request.headers.get("CF-Connecting-IP", "").strip():
        return False
    return any(ip in n for n in PRIVATE_NETS)


def _check_allowed():
    """หน้าตรวจข้อมูล (/check) บอกโครงสร้างรหัสของ HOSxP — ค่าเริ่มต้นเปิดเฉพาะใน LAN · ER_CHECK_OPEN=1 = เปิดทุกที่"""
    return os.getenv("ER_CHECK_OPEN", "0") == "1" or _from_lan()


@app.context_processor
def _audit_flags():
    # ผู้ดูแลตรวจข้อมูลที่หน้า /check แล้ว → ไม่ต้องแสดงแถบเตือนบนแดชบอร์ด
    return {"data_audited": os.getenv("ER_DATA_AUDITED", "0") == "1", "check_allowed": _check_allowed(),
            "cases_allowed": _cases_available() and _from_lan(), "quality_allowed": _from_lan()}


# ---- รายชื่อเคสสำหรับทบทวน (/cases/<kind>) — มี HN และชื่อผู้ป่วย (นามสกุลตัดบางส่วน)
# เปิดได้เฉพาะเครื่องใน LAN + ผ่านรหัสเดียวกับรายงานพยาบาล (ER_NP_PASS_HASH) + บันทึกการเปิดดูลง log (ไม่มี HN/ชื่อใน log)
#: ใช้ stderr ตรง ๆ — gunicorn ส่งต่อให้ journald (journalctl -u <บริการ> | grep CASES) โดยไม่ต้องเขียนไฟล์ในโฟลเดอร์แอป
audit_log = logging.getLogger("erdash.audit")
if not audit_log.handlers:
    _h = logging.StreamHandler(sys.stderr)
    _h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    audit_log.addHandler(_h)
    audit_log.setLevel(logging.INFO)
    audit_log.propagate = False


def _cases_available():
    """ตั้งรหัสรายงานพยาบาลแล้ว (หรือเปิดโดยไม่ใช้รหัสด้วย ER_NP_OPEN=1 เฉพาะ LAN) — ไม่ตั้ง = ปิดรายชื่อเคสไว้"""
    return bool(NP_PASS_HASH) or NP_OPEN


def _np_session_ok():
    """ผ่านรหัสแล้วใน session นี้ — ไม่รับ token ส่งออกอายุสั้นของรายงานพยาบาล (รายชื่อเคสไม่มีการส่งออก)"""
    return NP_OPEN or bool(NP_PASS_HASH and session.get("np") == _NP_TAG)


@app.route("/cases/<kind>")
@hosxp_gate.login_required
def cases_page(kind):
    if kind not in cases.KINDS:
        abort(404)
    block = ("lan" if not _from_lan() or request.args.get("public") == "1"
             else None if _cases_available() else "closed")
    if block:
        audit_log.info("CASES denied kind=%s reason=%s ip=%s", kind, block, _client_ip())
        resp = app.make_response((render_template("cases.html", kind=kind, kinds=cases.KINDS, block=block), 403))
    elif not _np_session_ok():
        return redirect(url_for("nurse_login", next=kind, d1=request.args.get("d1"), d2=request.args.get("d2"),
                                shift=request.args.get("shift")))
    else:
        d1, d2 = _range(92, date.today().replace(day=1))
        shift = request.args.get("shift") if request.args.get("shift") in queries.SHIFTS else "all"
        with queries.build_slot():
            data = cases.get(kind, d1, d2, shift)
        audit_log.info("CASES view kind=%s range=%s..%s shift=%s rows=%d ip=%s user=%s", kind, d1, d2, shift,
                       len(data["rows"]), _client_ip(), hosxp_gate.current_user() or "-")
        resp = app.make_response(render_template("cases.html", kind=kind, kinds=cases.KINDS, block=None, d=data,
                                                 d1=d1, d2=d2, shift=shift, shifts=queries.SHIFTS,
                                                 red_cutoff=queries.RED_MAX_MIN, level_color=queries.LEVEL_COLOR))
    resp.headers["Cache-Control"] = "no-store"          # ข้อมูลส่วนบุคคล — ห้ามเก็บใน cache ของเบราว์เซอร์/proxy
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


def _quality_presets():
    m1 = date.today().replace(day=1)
    last = m1 - timedelta(days=1)
    return [{"label": "เดือนนี้", "d1": m1.isoformat(), "d2": date.today().isoformat()},
            {"label": "เดือนที่แล้ว", "d1": last.replace(day=1).isoformat(), "d2": last.isoformat()}] + _fy_presets(years=2)


@app.route("/quality")
@hosxp_gate.login_required
def quality_page():
    """ER คุณภาพ (เวลาใน ER · 20-70-30 · ความครบของเวลา) — เฉพาะจำนวนนับ แต่แยกระดับ/เรื่องจนช่องเล็กได้ จึงเปิดเฉพาะ LAN"""
    if not _from_lan() or request.args.get("public") == "1":
        return render_template("quality.html", lan_only=True), 403
    d1, d2, shift = _params()
    level = request.args.get("level") if request.args.get("level") in er_quality.LEVELS else "all"
    compare = request.args.get("cmp") == "1"        # ดึงข้อมูลเพิ่มอีกเท่าตัว จึงทำเมื่อกดเท่านั้น
    view = "chart" if request.args.get("view") == "chart" else "table"
    q = er_quality.build(d1, d2, shift, level, compare)
    return render_template("quality.html", q=q, d1=d1, d2=d2, shift=shift, view=view,
                           ch=er_quality.charts(q) if view == "chart" and q["total"]["n"] else None,
                           level=level, compare=compare, levels=er_quality.LEVELS, policy_defs=er_quality.POLICY,
                           refer_steps=er_quality.REFER_STEPS, refer_min=er_quality.REFER_MIN, passed=er_quality.passed,
                           shifts=queries.SHIFTS, presets=_quality_presets(), pharmacy_col=er_quality.ST_PHARMACY,
                           span_defs=er_quality.SPANS, lan_only=False)


@app.route("/check")
@hosxp_gate.login_required
def check_page():
    """Data Audit — รหัสที่แอปใช้เทียบกับข้อมูลของ รพ. นี้ (ค่าเริ่มต้น 30 วันล่าสุด) · เฉพาะจำนวนนับ"""
    if not _check_allowed():
        return render_template("check.html", lan_only=True), 403
    d1, d2 = _range(92, date.today() - timedelta(days=29))
    with queries.build_slot():
        c = check.audit(d1, d2)
    return render_template("check.html", c=c, d1=d1, d2=d2, period=queries._thai_range(d1, d2),
                           q=queries, lan_only=False)


@app.route("/manifest.webmanifest")
def manifest():
    ic = lambda f: url_for("static", filename="icon/" + f) + "?v=" + ICON_VERSION
    resp = jsonify({
        "name": "ER Dashboard — " + hospital_name(),
        "short_name": "ER Dashboard",
        "description": "แดชบอร์ดบริหารจัดการห้องฉุกเฉิน",
        "start_url": url_for("dashboard"),
        "scope": url_for("dashboard"),
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#fff1f1",
        "theme_color": "#b91c1c",
        "icons": [
            {"src": ic("icon-192.png"), "sizes": "192x192", "type": "image/png"},
            {"src": ic("icon-512.png"), "sizes": "512x512", "type": "image/png"},
            {"src": ic("icon-192-maskable.png"), "sizes": "192x192",
             "type": "image/png", "purpose": "maskable"},
            {"src": ic("icon-512-maskable.png"), "sizes": "512x512",
             "type": "image/png", "purpose": "maskable"},
        ],
    })
    resp.mimetype = "application/manifest+json"
    return resp


@app.errorhandler(queries.Busy)
def _busy(_e):
    return ({"error": "ระบบกำลังประมวลผลคำขออื่นอยู่ ลองใหม่ในอีกครู่"}, 503, {"Retry-After": "30"})


@app.route("/healthz")
def healthz():
    return {"status": "ok"}


if __name__ == "__main__":
    debug = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(host="127.0.0.1" if debug else os.getenv("ER_HOST", "0.0.0.0"),
            port=int(os.getenv("PORT", "6200")), debug=debug)
