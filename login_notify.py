"""แจ้งเตือนการเข้าสู่ระบบเข้ากลุ่ม LINE ผ่าน MOPH Notify (หมอพร้อม) — ตั้งค่าที่หน้า /notify ของแอปนี้

- ปิดไว้เป็นค่าเริ่มต้น · ผู้ดูแล (รายชื่อจาก admins() เช่น env <APP>_NOTIFY_ADMINS หรือผู้ดูแลของแอป) เปิดและใส่ client-key / secret-key ที่หน้า /notify
  ได้จากเครื่องใน รพ. เท่านั้น
- ส่งทันที: ใส่รหัสผิดถึงเกณฑ์ (ต่อชื่อผู้ใช้ / ต่อ IP ในช่วงเวลา) · ผู้ดูแลเข้าระบบ · บัญชีที่เข้าครั้งแรก
  · (ตัวเลือก) ทุกครั้งที่เข้าสำเร็จ
- สรุปรายวัน: จำนวนเข้าสำเร็จ / ผิด และรายชื่อผู้ใช้ของเมื่อวาน ตามเวลาที่ตั้ง
- ชื่อที่พิมพ์ผิดซึ่งไม่ใช่บัญชีจริงแสดงแบบปิดบางส่วน (คนพิมพ์รหัสผ่านลงช่องชื่อผู้ใช้ได้ ต้องไม่หลุดเข้ากลุ่ม)
- เก็บเหตุการณ์และค่าตั้งใน SQLite ไฟล์เดียว (สิทธิ์ 600) ในโฟลเดอร์ data ของแอป ใช้ร่วมกันทุก worker ของ gunicorn
  เก็บเหตุการณ์ 30 วัน · ส่งข้อความในเธรดเบื้องหลัง ไม่ทำให้หน้า login ช้า · คีย์ไม่ลง log และไม่แสดงกลับบนหน้าเว็บ
"""
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request

from flask import abort, render_template_string, request, session

log = logging.getLogger("login_notify")

DEFAULT_BASE_URL = "https://morpromt2f.moph.go.th"
KEEP_DAYS = 30
TIMEOUT_S = 15
DEFAULTS = {
    "enabled": "0", "client_key": "", "secret_key": "", "base_url": DEFAULT_BASE_URL,
    "fail_alert": "1", "fail_n": "5", "fail_min": "15",
    "admin_login": "1", "first_login": "1", "every_login": "0",
    "summary": "1", "summary_time": "07:30", "last_error": "", "last_ok": "",
}
TH_MONTHS = ["", "ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]

_cfg = {}
_ticker_started = False
_lock = threading.Lock()


# ---------------------------------------------------------------- ตั้งค่า / ฐานข้อมูล
def init(app, *, data_dir, title, current_user, from_lan, admins, is_admin=None, known_user=None,
         sender=None, csrf_token=None):
    """current_user() -> ชื่อผู้ใช้ที่ login อยู่ / None · from_lan() -> bool · is_admin() -> bool (ผู้ดูแลของแอป)
    csrf_token() -> token ของแอป (ใช้เมื่อแอปตรวจช่อง csrf ทุก POST เอง)
    known_user(name) -> bool (ชื่อนี้เป็นบัญชีจริง — แสดงเต็ม) · admins() -> ชื่อผู้ดูแลหน้านี้ (สตริงคั่น , หรือ list)"""
    _cfg.update(path=os.path.join(data_dir, "login_notify.sqlite"), title=title, current_user=current_user,
                from_lan=from_lan, is_admin=is_admin, known_user=known_user, admins=admins,
                sender=sender or send_moph, csrf_token=csrf_token)
    try:
        os.makedirs(data_dir, mode=0o700, exist_ok=True)
    except OSError:
        pass
    try:                                 # เปิดไว้แล้ว (เริ่มบริการใหม่) → เริ่มตัวส่งสรุปรายวันเลย ไม่ต้องรอมีคน login
        if get_settings()["enabled"] == "1":
            _start_ticker()
    except Exception:  # noqa: BLE001
        pass
    app.add_url_rule("/notify", "login_notify_page", _page, methods=["GET", "POST"])
    app.jinja_env.globals["login_notify_allowed"] = _allowed


def _conn():
    path = _cfg["path"]
    new = not os.path.exists(path)
    c = sqlite3.connect(path, timeout=10)
    if new:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    c.executescript("""
        create table if not exists settings (k text primary key, v text not null);
        create table if not exists events (id integer primary key, ts real not null, kind text not null,
            user text, ip text, via text, admin integer not null default 0);
        create index if not exists events_ts on events(ts);
        create table if not exists sent (k text primary key, ts real not null);
    """)
    return c


def get_settings():
    with _conn() as c:
        rows = dict(c.execute("select k, v from settings").fetchall())
    return {k: rows.get(k, v) for k, v in DEFAULTS.items()}


def _set(values):
    with _conn() as c:
        c.executemany("insert into settings(k, v) values (?, ?) on conflict(k) do update set v = excluded.v",
                      [(k, str(v)) for k, v in values.items()])


def _int(v, default, lo, hi):
    try:
        return min(max(int(v), lo), hi)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- บันทึกเหตุการณ์ (เรียกจากหน้า login)
def record(kind, user, ip, via=None, admin=False):
    """kind: "ok" เข้าสำเร็จ · "new" เข้าสำเร็จครั้งแรก (สร้างบัญชีจาก HOSxP) · "fail" รหัสผิด — ไม่ทำให้ login ล้ม"""
    if not _cfg:
        return
    try:
        s = get_settings()
        if s["enabled"] != "1" or not (s["client_key"] and s["secret_key"]):
            return                       # ปิดอยู่ = ไม่เก็บอะไรเลย (ไม่มีตารางโตค้าง ไม่มีเธรดค้าง)
        _start_ticker()
        now = time.time()
        user = (user or "")[:64]
        with _conn() as c:
            c.execute("insert into events(ts, kind, user, ip, via, admin) values (?, ?, ?, ?, ?, ?)",
                      (now, kind, user, ip or "", via or "", int(bool(admin))))
        for text in _immediate(kind, user, ip or "", via, admin, s, now):
            _send_async(text, s)
    except Exception as e:  # noqa: BLE001 — การแจ้งเตือนต้องไม่ทำให้ login ใช้ไม่ได้
        log.warning("login_notify record failed: %s", type(e).__name__)


def _claim(key, now):
    """จองการส่งครั้งเดียวข้าม worker (INSERT OR IGNORE เป็น atomic ใน SQLite)"""
    with _conn() as c:
        return c.execute("insert or ignore into sent(k, ts) values (?, ?)", (key, now)).rowcount == 1


def _immediate(kind, user, ip, via, admin, s, now):
    out = []
    head = f"🔐 [{_cfg['title']}]"
    when = _thai_dt(now)
    via_txt = {"hosxp": "รหัส HOSxP", "hosxp_new": "รหัส HOSxP", "passkey": "passkey"}.get(via or "", "รหัสของแอป")
    if kind == "fail" and s["fail_alert"] == "1":
        n, mins = _int(s["fail_n"], 5, 2, 100), _int(s["fail_min"], 15, 1, 1440)
        since = now - mins * 60
        bucket = int(now // (mins * 60))
        with _conn() as c:
            by_user = c.execute("select count(*) from events where kind='fail' and user=? and ts>=?",
                                (user, since)).fetchone()[0] if user else 0
            by_ip = c.execute("select count(*) from events where kind='fail' and ip=? and ts>=?",
                              (ip, since)).fetchone()[0] if ip else 0
            tried = [r[0] for r in c.execute("select distinct user from events where kind='fail' and ip=? and ts>=? "
                                             "order by user limit 10", (ip, since))] if ip else []
        if by_user >= n and _claim(f"fail:u:{user}:{bucket}", now):
            out.append(f"{head} ⚠️ ใส่รหัสผิด {by_user} ครั้งใน {mins} นาที\nผู้ใช้: {mask(user)}\nIP: {ip or '-'}\n{when}")
        if by_ip >= n and _claim(f"fail:ip:{ip}:{bucket}", now) and not (by_user >= n and len(tried) <= 1):
            names = ", ".join(mask(t) for t in tried) or "-"
            out.append(f"{head} ⚠️ IP {ip} ใส่รหัสผิด {by_ip} ครั้งใน {mins} นาที\nชื่อที่ลอง: {names}\n{when}")
        return out
    if kind not in ("ok", "new"):
        return out
    if kind == "new" and s["first_login"] == "1":
        out.append(f"{head} 🆕 ผู้ใช้เข้าครั้งแรก (สร้างบัญชีให้อัตโนมัติ)\nผู้ใช้: {user}\nด้วย: {via_txt}\nIP: {ip or '-'}\n{when}")
    elif admin and s["admin_login"] == "1":
        out.append(f"{head} 👤 ผู้ดูแลเข้าระบบ\nผู้ใช้: {user}\nด้วย: {via_txt}\nIP: {ip or '-'}\n{when}")
    elif s["every_login"] == "1":
        out.append(f"{head} ✅ เข้าระบบ\nผู้ใช้: {user}\nด้วย: {via_txt}\nIP: {ip or '-'}\n{when}")
    return out


def mask(name):
    """ชื่อที่ไม่ใช่บัญชีจริงแสดงแค่ 2 ตัวแรก — อาจเป็นรหัสผ่านที่พิมพ์ผิดช่อง"""
    name = name or ""
    if not name:
        return "(ว่าง)"
    kn = _cfg.get("known_user")
    try:
        if kn and kn(name):
            return name
    except Exception:  # noqa: BLE001
        pass
    return f"{name[:2]}***({len(name)} ตัว)"


# ---------------------------------------------------------------- สรุปรายวัน
def _start_ticker():
    global _ticker_started
    with _lock:
        if _ticker_started:
            return
        _ticker_started = True
    threading.Thread(target=_ticker, name="login-notify-summary", daemon=True).start()


def _ticker():
    while True:
        try:
            maybe_send_summary()
        except Exception as e:  # noqa: BLE001
            log.warning("login_notify summary failed: %s", type(e).__name__)
        time.sleep(60)


def maybe_send_summary(now=None):
    """ถึงเวลาสรุปของวันนี้แล้วและยังไม่มี worker ไหนส่ง → ส่งสรุปของเมื่อวาน (และล้างเหตุการณ์เก่า)"""
    now = now or time.time()
    s = get_settings()
    with _conn() as c:
        c.execute("delete from events where ts < ?", (now - KEEP_DAYS * 86400,))
        c.execute("delete from sent where ts < ?", (now - KEEP_DAYS * 86400,))
    if s["enabled"] != "1" or s["summary"] != "1" or not (s["client_key"] and s["secret_key"]):
        return False
    lt = time.localtime(now)
    try:
        hh, mm = (int(x) for x in s["summary_time"].split(":"))
    except ValueError:
        hh, mm = 7, 30
    if (lt.tm_hour, lt.tm_min) < (hh, mm):
        return False
    today0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    if not _claim(f"summary:{time.strftime('%Y-%m-%d', lt)}", now):
        return False
    _send_async(summary_text(today0 - 86400, today0), s)
    return True


def summary_text(t0, t1):
    with _conn() as c:
        ok = c.execute("select user, count(*) from events where kind in ('ok','new') and ts>=? and ts<? "
                       "group by user order by count(*) desc, user", (t0, t1)).fetchall()
        fails = c.execute("select count(*), count(distinct ip) from events where kind='fail' and ts>=? and ts<?",
                          (t0, t1)).fetchone()
        new = c.execute("select count(*) from events where kind='new' and ts>=? and ts<?", (t0, t1)).fetchone()[0]
    lt = time.localtime(t0)
    day = f"{lt.tm_mday} {TH_MONTHS[lt.tm_mon]} {(lt.tm_year + 543) % 100:02d}"
    total = sum(n for _, n in ok)
    lines = [f"📊 [{_cfg['title']}] สรุปการเข้าระบบ {day}",
             f"เข้าสำเร็จ {total} ครั้ง · {len(ok)} คน" + (f" (ใหม่ {new})" if new else ""),
             f"รหัสผิด {fails[0]} ครั้ง จาก {fails[1]} IP"]
    if ok:
        shown = ", ".join(f"{u} ×{n}" if n > 1 else u for u, n in ok[:30])
        lines.append("ผู้ใช้: " + shown + (f" และอีก {len(ok) - 30} คน" if len(ok) > 30 else ""))
    return "\n".join(lines)


# ---------------------------------------------------------------- ส่งข้อความ
def _send_async(text, s):
    threading.Thread(target=_send, args=(text, dict(s)), daemon=True).start()


def _send(text, s):
    try:
        _cfg["sender"](text, s["base_url"] or DEFAULT_BASE_URL, s["client_key"], s["secret_key"])
        _set({"last_ok": _thai_dt(time.time()), "last_error": ""})
        return None
    except Exception as e:  # noqa: BLE001
        msg = str(e) if isinstance(e, NotifyError) else type(e).__name__
        _set({"last_error": f"{_thai_dt(time.time())} {msg}"[:300]})
        log.warning("login_notify send failed: %s", msg)
        return msg


class NotifyError(Exception):
    """ส่งไม่สำเร็จ (ข้อความไม่มีคีย์)"""


def send_moph(text, base_url, client_key, secret_key):
    """POST {base_url}/api/notify/send (คู่มือ MOPH Notify) — API ตอบ HTTP 200 แม้ผิดพลาด จึงดู message_code/status ใน body"""
    if not base_url.startswith("https://"):
        raise NotifyError("base_url ต้องเป็น https://")
    body = json.dumps({"messages": [{"type": "text", "text": text[:4900]}]}).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/api/notify/send", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "client-key": client_key,
                                          "secret-key": secret_key})

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):   # ไม่ส่งคีย์ต่อไปปลายทางที่ redirect ไป
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        raise NotifyError(f"MOPH Notify ตอบ HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise NotifyError(f"เชื่อมต่อ MOPH Notify ไม่ได้ ({type(e).__name__})") from None
    raw = data.get("message_code", data.get("status")) if isinstance(data, dict) else None
    try:
        code = int(raw)
    except (TypeError, ValueError):
        code = 200
    if code != 200:
        hint = {401: "client-key หรือ secret-key ไม่ถูกต้อง"}.get(code, str(data.get("message", ""))[:80])
        raise NotifyError(f"MOPH Notify ปฏิเสธ (รหัส {code}) {hint}".strip())


def _thai_dt(ts):
    lt = time.localtime(ts)
    return f"{lt.tm_mday} {TH_MONTHS[lt.tm_mon]} {(lt.tm_year + 543) % 100:02d} {lt.tm_hour:02d}:{lt.tm_min:02d} น."


# ---------------------------------------------------------------- หน้าตั้งค่า /notify
def _admins():
    v = _cfg["admins"]() if callable(_cfg["admins"]) else _cfg["admins"]
    items = v.split(",") if isinstance(v, str) else (v or ())
    return {str(x).strip() for x in items if str(x).strip()}


def listed_admin(user):
    """ชื่อนี้อยู่ในรายชื่อผู้ดูแลหน้าแจ้งเตือน (ใช้เป็น "ผู้ดูแลเข้าระบบ" ของแอปที่ไม่มีบทบาทผู้ดูแลเอง)"""
    try:
        return bool(user) and user in _admins()
    except Exception:  # noqa: BLE001
        return False


def _allowed():
    """เปิดหน้าตั้งค่าได้: เครื่องใน รพ. + login อยู่ + เป็นผู้ดูแล (ชื่อใน env หรือผู้ดูแลของแอป)"""
    try:
        if not _cfg or not _cfg["from_lan"]():
            return False
        user = _cfg["current_user"]()
        if not user:
            return False
        return user in _admins() or bool(_cfg["is_admin"] and _cfg["is_admin"]())
    except Exception:  # noqa: BLE001
        return False


def _csrf():
    if _cfg.get("csrf_token"):          # แอปที่ตรวจ csrf ทุก POST เอง (ช่องชื่อ csrf) — ใช้ token ของแอป
        return _cfg["csrf_token"]()
    if "ln_csrf" not in session:
        session["ln_csrf"] = secrets.token_urlsafe(24)
    return session["ln_csrf"]


def _page():
    if not _allowed():
        abort(403)
    msg, err = None, None
    if request.method == "POST":
        want = _cfg["csrf_token"]() if _cfg.get("csrf_token") else session.get("ln_csrf", "")
        if not want or not hmac.compare_digest(want, request.form.get("csrf", "")):
            abort(400)
        f = request.form
        t = f.get("summary_time", "07:30").strip()
        if len(t) != 5 or t[2] != ":" or not (t[:2] + t[3:]).isdigit() or int(t[:2]) > 23 or int(t[3:]) > 59:
            t = "07:30"
        base = f.get("base_url", "").strip() or DEFAULT_BASE_URL
        if not base.startswith("https://"):
            base = DEFAULT_BASE_URL
        vals = {k: "1" if f.get(k) else "0"
                for k in ("enabled", "fail_alert", "admin_login", "first_login", "every_login", "summary")}
        vals.update(fail_n=_int(f.get("fail_n"), 5, 2, 100), fail_min=_int(f.get("fail_min"), 15, 1, 1440),
                    summary_time=t, base_url=base)
        for k in ("client_key", "secret_key"):          # ช่องว่าง = คงค่าเดิม
            v = f.get(k, "").strip()
            if v:
                vals[k] = v[:200]
        if f.get("clear_keys"):
            vals.update(client_key="", secret_key="", enabled="0")
        _set(vals)                                      # ปุ่มทดสอบก็บันทึกค่าที่กรอกก่อน
        if vals.get("enabled") == "1":
            _start_ticker()
        log.info("login_notify settings changed by %s", _cfg["current_user"]())
        msg = "บันทึกแล้ว"
        if f.get("action") == "test":
            s = get_settings()
            if not (s["client_key"] and s["secret_key"]):
                msg, err = None, "ยังไม่ได้ใส่ client-key / secret-key"
            else:
                e = _send(f"🔔 [{_cfg['title']}] ทดสอบการแจ้งเตือนการเข้าระบบ โดย {_cfg['current_user']()}", s)
                msg, err = (None, "บันทึกแล้ว แต่ส่งไม่สำเร็จ: " + e) if e else ("บันทึกแล้ว และส่งข้อความทดสอบแล้ว ดูในกลุ่ม LINE", None)
    s = get_settings()
    return render_template_string(PAGE, s=s, title=_cfg["title"], csrf=_csrf(), msg=msg, err=err,
                                  has_keys=bool(s["client_key"] and s["secret_key"]),
                                  home=(request.script_root or "") + "/")


PAGE = """<!doctype html><html lang="th"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>แจ้งเตือนการเข้าระบบ · {{ title }}</title><style>
body{font-family:system-ui,"Sarabun",sans-serif;background:#f4f6f8;margin:0;padding:24px;color:#222}
.card{background:#fff;max-width:640px;margin:0 auto;padding:24px 28px;border-radius:12px;box-shadow:0 2px 12px #0001}
h1{font-size:1.25rem;margin:0 0 4px}h2{font-size:1rem;margin:22px 0 8px;border-top:1px solid #eee;padding-top:16px}
.muted{color:#666;font-size:.88rem}label{display:block;margin:8px 0}input[type=text],input[type=password],input[type=number],input[type=time]
{padding:7px;border:1px solid #ccd;border-radius:7px;font-size:.95rem}input.w{width:100%;box-sizing:border-box}
input[type=number]{width:70px}.ok{background:#e6f6ea;color:#14532d;padding:8px 10px;border-radius:8px}
.err{background:#fde8e8;color:#9b1c1c;padding:8px 10px;border-radius:8px}
button{padding:9px 16px;border:0;border-radius:8px;background:#1f6feb;color:#fff;font-size:.95rem;cursor:pointer;margin-right:8px}
button.alt{background:#eef2f7;color:#223}</style></head><body><div class="card">
<h1>แจ้งเตือนการเข้าระบบ — {{ title }}</h1>
<p class="muted">ส่งเข้ากลุ่ม LINE ผ่าน MOPH Notify (หมอพร้อม) · ตั้งค่าเฉพาะแอปนี้ · <a href="{{ home }}">← กลับ</a></p>
{% if msg %}<p class="ok">{{ msg }}</p>{% endif %}{% if err %}<p class="err">{{ err }}</p>{% endif %}
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<label><input type="checkbox" name="enabled" value="1" {{ 'checked' if s.enabled == '1' }}> <b>เปิดการแจ้งเตือน</b></label>
<h2>กลุ่มที่จะส่ง (MOPH Notify)</h2>
<p class="muted">client-key / secret-key ของกลุ่มจาก MOPH Notify · {{ 'มีคีย์อยู่แล้ว — เว้นว่างเพื่อใช้ค่าเดิม' if has_keys else 'ยังไม่ได้ใส่คีย์' }}</p>
<label>client-key<input class="w" type="password" name="client_key" autocomplete="off"></label>
<label>secret-key<input class="w" type="password" name="secret_key" autocomplete="off"></label>
<label>base URL<input class="w" type="text" name="base_url" value="{{ s.base_url }}"></label>
{% if has_keys %}<label><input type="checkbox" name="clear_keys" value="1"> ลบคีย์ (และปิดการแจ้งเตือน)</label>{% endif %}
<h2>ส่งทันที</h2>
<label><input type="checkbox" name="fail_alert" value="1" {{ 'checked' if s.fail_alert == '1' }}>
 ใส่รหัสผิด ≥ <input type="number" name="fail_n" min="2" max="100" value="{{ s.fail_n }}"> ครั้ง ใน
 <input type="number" name="fail_min" min="1" max="1440" value="{{ s.fail_min }}"> นาที (ต่อชื่อผู้ใช้ หรือต่อ IP)</label>
<label><input type="checkbox" name="admin_login" value="1" {{ 'checked' if s.admin_login == '1' }}> ผู้ดูแลเข้าระบบ</label>
<label><input type="checkbox" name="first_login" value="1" {{ 'checked' if s.first_login == '1' }}> ผู้ใช้เข้าครั้งแรก (บัญชีที่สร้างอัตโนมัติจาก HOSxP)</label>
<label><input type="checkbox" name="every_login" value="1" {{ 'checked' if s.every_login == '1' }}> ทุกครั้งที่มีคนเข้าสำเร็จ <span class="muted">(ข้อความเยอะ — ปกติใช้สรุปรายวันแทน)</span></label>
<h2>สรุปรายวัน</h2>
<label><input type="checkbox" name="summary" value="1" {{ 'checked' if s.summary == '1' }}> ส่งสรุปของเมื่อวานทุกวันเวลา
 <input type="time" name="summary_time" value="{{ s.summary_time }}"></label>
<p class="muted">ชื่อที่พิมพ์ผิดซึ่งไม่ใช่บัญชีจริงจะแสดงแค่ 2 ตัวแรก (กันรหัสผ่านที่พิมพ์ผิดช่องหลุดเข้ากลุ่ม)</p>
<p><button type="submit" name="action" value="save">บันทึก</button>
<button class="alt" type="submit" name="action" value="test">ส่งข้อความทดสอบ</button></p>
<p class="muted">ส่งสำเร็จล่าสุด: {{ s.last_ok or '-' }}{% if s.last_error %}<br>ผิดพลาดล่าสุด: {{ s.last_error }}{% endif %}</p>
</form></div></body></html>"""
