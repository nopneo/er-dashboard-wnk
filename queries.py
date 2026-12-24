"""รวม SQL ทุกบล็อกของ ER Dashboard (อ้างอิงสคีมา HOSxP)

ตัวเลขทุกตัวมาจากฐานข้อมูลจริง เป็นยอดรวมเท่านั้น (ไม่มี HN/ชื่อผู้ป่วยออกจากฐาน)

กติกาเดียวกับแอป ER Shift (สรุปเวร ER):
  - ผู้ป่วย ER = er_regist ที่มี enter_er_time · เวรนับจากเวลาเข้า ER
      00:00–08:00 ดึก (D) · 08:01–16:00 เช้า (C) · 16:01–23:59 บ่าย (B)
  - ระดับ = er_emergency_level_id ถ้าว่างใช้ er_emergency_type.export_code
  - Trauma = มีรหัส ICD-10 กลุ่ม S/T · จราจร = กลุ่ม V · รับบริการ = er_pt_type 4 (ER_SVC_PT_TYPES)
  - EMS = ovst.ovstist 04 (ALS) / 06 (FR) (ER_EMS_ALS_CODES / ER_EMS_FR_CODES)

รหัสของ HOSxP ที่แต่ละโรงพยาบาลตั้งไม่เหมือนกัน (ovstist, er_dch_type, er_pt_type, diagtype, แผนก)
ตั้งได้ด้วย env ER_* (ค่าเริ่มต้น = รหัสมาตรฐานของ HOSxP) ส่งเข้า SQL เป็นพารามิเตอร์ P ทุกคำสั่ง
— จึงต้องเขียน % ที่เป็นตัวอักษรใน SQL เป็น %% · ตรวจว่าตรงกับข้อมูลจริงที่หน้า /check (check.py)

เวลาที่ใช้ได้จริงของ รพ.วังน้ำเขียว (ตรวจข้อมูล พ.ค.–ต.ค. 2569):
  - er_regist.doctor_tx_time / finish_time เป็นค่าตั้งต้น (+5 / +10 นาทีทุกราย) ใช้วัดไม่ได้
  - door_to_doctor_second, triage_datetime, leave_datetime ฯลฯ ว่างเกือบทั้งหมด
  - เวลารอพบแพทย์ = จากเปิด visit ถึงเร็วที่สุดของ กดเริ่มตรวจ (service5) / สั่ง Lab / สั่ง X-ray / สั่งยา / HPI
    — ใช้ doctor_times() ร่วมกับหน้า ER คุณภาพ
  - เวลา admit = ipt.regdate+regtime · เวลา refer = referout.refer_date+refer_time
"""

import os
import re
import statistics
import threading
import time as _time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from db import fetch, fetch_one, num

# ---------------------------------------------------------------- helpers

SHIFTS = {"all": "ทุกเวร", "D": "เวรดึก", "C": "เวรเช้า", "B": "เวรบ่าย"}
SHIFT_TIME = {"D": "00:00–08:00", "C": "08:01–16:00", "B": "16:01–23:59"}


# ------------------------------------------------- รหัสของ HOSxP (ตั้งได้ด้วย env)

_CODE_RE = re.compile(r"[0-9A-Za-z]{1,5}")
#: env ที่รูปแบบผิด (ใช้ค่าเริ่มต้นแทน) — แสดงที่หน้า /check
CODE_ERRORS = []


def _codes(name, default, ints=False):
    """รหัสคั่นด้วยจุลภาคจาก env → tuple (รับเฉพาะตัวอักษร/ตัวเลข ไม่เกิน 5 ตัว)"""
    raw = os.getenv(name, "").strip()
    items = [c.strip() for c in (raw or default).split(",") if c.strip()]
    ok = [c for c in items if _CODE_RE.fullmatch(c) and (c.isdigit() or not ints)]
    if raw and len(ok) != len(items):
        CODE_ERRORS.append(f"{name}={raw}")
    return tuple(dict.fromkeys(int(c) if ints else c for c in (ok or default.split(","))))


#: ovst.ovstist — ประเภทการมา
WALKIN_CODES = _codes("ER_WALKIN_CODES", "01,05")          # ลงทะเบียนเอง / Kiosk
APPT_CODES = _codes("ER_APPT_CODES", "02")                 # มาตามนัด
REFER_IN_CODES = _codes("ER_REFER_IN_CODES", "03")         # รับส่งต่อ
EMS_ALS_CODES = _codes("ER_EMS_ALS_CODES", "04")
EMS_FR_CODES = _codes("ER_EMS_FR_CODES", "06")
#: ovstdiag.diagtype ของโรคหลัก (principal diagnosis)
PDX_DIAGTYPE = _codes("ER_PDX_DIAGTYPE", "1")[0]
#: er_regist.er_pt_type — รับบริการอื่น ๆ (ทำแผล ฉีดยา) · ชันสูตรศพ (รายงานพยาบาลนับเป็นงานบริการ)
SVC_PT_TYPES = _codes("ER_SVC_PT_TYPES", "4", ints=True)
AUTOPSY_PT_TYPES = _codes("ER_AUTOPSY_PT_TYPES", "6", ints=True)
#: er_regist.er_dch_type — การจำหน่ายจาก ER · เสียชีวิต (4, 6) รวมใน "อื่น ๆ"
DCH = {k: _codes(f"ER_DCH_{k.upper()}", d, ints=True) for k, d in (
    ("home", "1"), ("admit", "3"), ("refer", "2"), ("obs", "5"), ("refuse", "7"), ("escape", "8"))}

#: รหัสแผนก ER ของ HOSxP · 999 = สถานะ "กลับบ้าน" ไม่ใช่แผนก
ER_DEPCODE = _codes("ER_DEPCODE", "011")[0]
NOT_DEPT = _codes("ER_NOT_DEPCODES", "999")

#: กลับมาซ้ำต้องเป็น "โรคหรืออาการเดิม" = โรคหลักครั้งนี้กับครั้งก่อนมี ICD-10 ตรงกัน N ตัวแรก
#: (3 = กลุ่มรหัสเดียวกัน เช่น J06.0 กับ J06.9 · 4-6 เข้มขึ้น · 0 = ไม่ดูโรค นับทุกครั้งที่กลับมาภายใน 48 ชม. แบบ 1.5.x)
def _match_len(raw):
    """(จำนวนตัวแรกของ ICD-10 ที่ต้องตรงกัน, ค่า env รูปแบบผิดหรือไม่) — ผิด = ใช้ 3"""
    raw = raw.strip()
    ok = raw.isdigit() and int(raw) <= 6
    return (int(raw) if ok else 3), bool(raw) and not ok


REVISIT_MATCH_LEN, _bad = _match_len(os.getenv("ER_REVISIT_MATCH_LEN", ""))
if _bad:
    CODE_ERRORS.append(f"ER_REVISIT_MATCH_LEN={os.getenv('ER_REVISIT_MATCH_LEN')}")

#: Fast track (บล็อก 19-22) — ICD-10 ขึ้นต้นด้วยรหัสเหล่านี้ (ไม่มีจุด เช่น I210)
#: STEMI รวม I21.9 / I22 เพราะ ER มักลงรหัส MI ไม่ระบุชนิด · ไม่รวม NSTEMI (I21.4)
FT_ICD = {k: _codes(f"ER_FT_{k.upper()}_ICD", d) for k, d in (
    ("stroke", "I60,I61,I62,I63,I64"), ("stemi", "I210,I211,I212,I213,I219,I22"),
    ("hi", "S00,S01,S02,S03,S04,S05,S06,S07,S08,S09"), ("tbi", "S06"))}
#: หัตถการ ER (er_oper_code.icd9cm) — ICD-9-CM เป็นรหัสกลาง ไม่ขึ้นกับเลขหัตถการของแต่ละ รพ.
FT_ICD9 = {k: _codes(f"ER_FT_{k.upper()}_ICD9", d) for k, d in (
    ("ecg", "8952"), ("cpr", "9960"), ("defib", "9962"))}
#: ยาละลายลิ่มเลือด — จับจากชื่อยา/ชื่อสามัญ (icode ของแต่ละ รพ. ไม่เหมือนกัน)
FT_LYTIC_RE = "streptokinase|alteplase|tenecteplase"

#: พารามิเตอร์ของทุกคำสั่ง SQL ในโมดูลนี้ (และรายงานพยาบาล)
P = {
    "walkin": WALKIN_CODES, "appt": APPT_CODES, "refer_in": REFER_IN_CODES,
    "ems_als": EMS_ALS_CODES, "ems_fr": EMS_FR_CODES, "ems": EMS_ALS_CODES + EMS_FR_CODES,
    "pdx": PDX_DIAGTYPE, "svc": SVC_PT_TYPES,
    **{f"dch_{k}": v for k, v in DCH.items()},
    "dch_ar": DCH["refer"] + DCH["admit"], "dch_ama": DCH["refuse"] + DCH["escape"],
    "er_dep": ER_DEPCODE, "not_dep": (ER_DEPCODE,) + NOT_DEPT, "rv_len": REVISIT_MATCH_LEN,
    **{f"ft_{k}": "^(" + "|".join(v) + ")" for k, v in FT_ICD.items()},
    **{f"ft_{k}": v for k, v in FT_ICD9.items()},
    "ft_lytic": FT_LYTIC_RE,
}


def _shift_case(col):
    return (f"case when time({col}) < '08:01:00' then 'D' "
            f"when time({col}) < '16:01:00' then 'C' else 'B' end")


SHIFT_CASE = _shift_case("e.enter_er_time")
LEVEL = "coalesce(e.er_emergency_level_id, least(et.export_code, 5), 5)"
TRAUMA = "exists(select 1 from ovstdiag x where x.vn = e.vn and x.icd10 regexp '^[STV]')"
SVC = "ifnull(e.er_pt_type, 0) in %(svc)s"
#: ประเภทเคสของ visit (บล็อก 3 และ 5 ใช้เกณฑ์เดียวกัน): รับบริการ / จราจร (ICD V) / Trauma ทั่วไป (S, T) / Non-trauma
CASE_TYPE = (f"case when {SVC} then 'svc' "
             "when exists(select 1 from ovstdiag x where x.vn = e.vn and x.icd10 like 'V%%') then 'traf' "
             "when exists(select 1 from ovstdiag x where x.vn = e.vn and x.icd10 regexp '^[ST]') then 'tr' "
             "else 'non' end")
CASE_KEYS = ("non", "tr", "traf", "svc")

FROM = ("from er_regist e join ovst o on o.vn = e.vn "
        "left join er_emergency_type et on et.er_emergency_type = e.er_emergency_type ")

# ---- เวลารอพบแพทย์ = เปิด visit (ovst) → "การกระทำแรกของแพทย์" คือเวลาที่เร็วที่สุดของ
#   กดเริ่มตรวจ (service_time.service5) · สั่ง Lab (lab_head) · สั่ง X-ray (xray_report) · สั่งยา (opitemrece+drugitems)
#   · เวลาที่พยาบาลจดใน HPI — รวมคำสั่งที่ย้ายไปผูก AN ตอน Admit
# เริ่มที่เปิด visit ไม่ใช่เวลาเข้า ER: รายที่ลงเวลาเข้า ER ช้า ส่วนใหญ่มีคำสั่งแพทย์ก่อนเวลานั้นแล้ว
# ER มักกดเริ่มตรวจตอนเปิดชาร์ตลงบันทึก (ช้ากว่าสั่ง Lab ครั้งแรกเฉลี่ย ~20 นาที) จึงใช้ปุ่มเดียวไม่ได้
# นับเฉพาะ 0–240 นาทีหลังเปิด visit และไม่เกินเวลา Admit (เกิน 4 ชม. = ลืมกด)
D2D_MAX = 240

#: คอลัมน์ service_time ที่ ER กด "เริ่มตรวจ" — แต่ละ รพ. ตั้งค่า HOSxP ต่างกัน (รพ.วังน้ำเขียว = service5)
_col = os.getenv("ER_ST_DOCTOR_COL", "service5")
ST_DOCTOR = _col if re.fullmatch(r"service\d{1,2}", _col) else "service5"

#: กัน MariaDB ยุบ subquery รวมกับชั้นนอก (จะค้นเวลาซ้ำทุกจุดที่อ้างถึงจนเกิน 60 วิ) — ดึงทีละเดือน แถวจึงไม่ถึงเพดานนี้
ONCE = "limit 99999"


def pick_time(fn, table, ts, an, cond, join=""):
    """เวลาแรก (min) / สุดท้าย (max) ตามเงื่อนไข จากรายการที่ผูก VN และที่ย้ายไปผูก AN ตอน Admit"""
    return [f"(select {fn}({ts}) from {table} x {join} where x.{c} = b.{k} and {ts} {cond})"
            for c, k in (("vn", "vn"), (an, "an"))]


#: แหล่งของเวลาพบแพทย์: (key, นิพจน์เวลา) — lab_head ของผู้ป่วยในเก็บ AN ไว้ในคอลัมน์ vn
_IN = "between t0 and td"
DOCTOR_SOURCES = [
    ("st", [f"if(t_s5 {_IN}, t_s5, null)"]),
    ("lab", pick_time("min", "lab_head", "timestamp(order_date, order_time)", "vn", _IN)),
    ("xray", pick_time("min", "xray_report", "timestamp(request_date, request_time)", "an", _IN)),
    ("rx", pick_time("min", "opitemrece", "timestamp(rxdate, rxtime)", "an", _IN, "join drugitems g using (icode)")),
]


def doctor_sql(where):
    """1 แถวต่อ visit: วินาทีจากเปิด visit ถึงแต่ละแหล่ง (คอลัมน์ <key>0 = ผูก VN, <key>1 = ผูก AN) + ข้อความ HPI ที่มีคำว่าแพทย์"""
    cols = ", ".join(f"timestampdiff(second, t0, {x}) {k}{i}" for k, xs in DOCTOR_SOURCES for i, x in enumerate(xs))
    return f"""
      select vn, t0, timestampdiff(second, t0, td) win, hpi, {cols}
      from (
        select a.*, least(t0 + interval {D2D_MAX} minute, ifnull(t_admit, t0 + interval 1 day)) td
        from (
          select e.vn, timestamp(o.vstdate, o.vsttime) t0, (select min(i.an) from ipt i where i.vn = e.vn) an,
            (select min(timestamp(i.regdate, i.regtime)) from ipt i where i.vn = e.vn) t_admit,
            timestamp(o.vstdate, s.{ST_DOCTOR}) + interval (s.{ST_DOCTOR} < o.vsttime) day t_s5,
            case when {_HPI_LIKE} then replace(replace(replace(sc.hpi, char(13), ' '), char(10), ' '), char(9), ' ') end hpi
          from er_regist e join ovst o on o.vn = e.vn
          left join service_time s on s.vn = e.vn left join opdscreen sc on sc.vn = e.vn {where} {ONCE}
        ) a {ONCE}
      ) b"""


def doctor_wait(r):
    """แถวจาก doctor_sql → {"sec": วินาทีที่รอพบแพทย์ (None = ไม่มีเวลา), "src": แหล่งที่มีเวลา}"""
    by = {}
    for k, xs in DOCTOR_SOURCES:
        v = [num(r[f"{k}{i}"]) for i in range(len(xs)) if r.get(f"{k}{i}") not in (None, "")]
        if v:
            by[k] = min(v)
    h = hpi_minutes(_dt(r["t0"]), r["hpi"]) if r.get("hpi") and r.get("t0") else None
    if h is not None and h * 60 <= num(r["win"]):
        by["hpi"] = h * 60
    return {"sec": min(by.values(), default=None), "src": set(by)}


def month_spans(d1, d2):
    """แบ่งช่วงวันที่เป็นรายเดือน — ทั้งปีงบในคำสั่งเดียวเกิน ER_DB_TIMEOUT (60 วิ)"""
    a, end, out = date.fromisoformat(d1), date.fromisoformat(d2), []
    while a <= end:
        b = min((a.replace(day=1) + timedelta(days=31)).replace(day=1) - timedelta(days=1), end)
        out.append((a.isoformat(), b.isoformat()))
        a = b + timedelta(days=1)
    return out


def doctor_times(d1, d2, shift):
    """{vn: doctor_wait} ของทุก visit ใน er_regist — สูตรเดียวที่ทั้งแดชบอร์ดและหน้า ER คุณภาพใช้"""
    sc = "" if shift == "all" else f" and ({SHIFT_CASE}) = '{shift}'"
    with ThreadPoolExecutor(max_workers=2) as ex:       # ไม่เปิดการเชื่อมต่อพร้อมกันมาก — บล็อกอื่นรันคู่กันอยู่
        parts = ex.map(lambda s: fetch(doctor_sql(f"where e.vstdate between '{s[0]}' and '{s[1]}'{sc}"), P),
                       month_spans(d1, d2))
        return {str(r["vn"]): doctor_wait(r) for rows in parts for r in rows}


FROM_ST = FROM + "left join service_time s on s.vn = e.vn "

#: ลงทะเบียนเข้า ER แต่ ER ไม่ได้คัดกรอง (ไม่มีระดับความเร่งด่วนหรือประเภทผู้ป่วย) = ส่งมาผิด ไม่นับทุกบล็อก
#: (รพ.วังน้ำเขียว ~30 ราย/เดือน เกือบทั้งหมดไม่มีผลการจำหน่ายจาก ER)
SCREENED = "e.er_emergency_level_id is not null and e.er_pt_type is not null"


def _no_z(alias):
    return (f"not exists(select 1 from ovstdiag z where z.vn = {alias}.vn and z.diagtype = %(pdx)s "
            f"and z.icd10 like 'Z%%')")


#: visit ที่นับในอัตรากลับมาซ้ำ — ไม่นับรับบริการ (er_pt_type 4), มาตามนัด (ovstist 02) และโรคหลักรหัส Z
#: (ทำแผล ตัดไหม ฉีดยา วัคซีน ติดตามอาการ) ทั้งครั้งนี้และครั้งก่อน
ELIG = f"(not {SVC} and ifnull(o.ovstist, '') not in %(appt)s and {_no_z('e')})"
#: โรคหลักของ visit ครั้งนี้ (a) กับครั้งก่อน (b) ตรงกัน %(rv_len)s ตัวแรก — ไม่มีโรคหลักที่ครั้งใดครั้งหนึ่ง = ไม่นับเป็นกลับมาซ้ำ
_SAME_DX = ("and exists(select 1 from ovstdiag a join ovstdiag b on left(b.icd10, %(rv_len)s) = left(a.icd10, %(rv_len)s) "
            "where a.vn = e.vn and a.diagtype = %(pdx)s and b.vn = p.vn and b.diagtype = %(pdx)s "
            "and ifnull(a.icd10, '') <> '') ")
#: กลับมา ER ซ้ำภายใน 48 ชม. หลัง ER visit ก่อนหน้าที่เข้าเกณฑ์เดียวกัน และเป็นโรคหรืออาการเดิม (ER_REVISIT_MATCH_LEN)
def _revisit_where(match_len):
    """เงื่อนไขของ ER visit ก่อนหน้า (po / p) ที่ทำให้ visit ปัจจุบัน (e / o) เป็นการกลับมาซ้ำ — ใช้ร่วมกับรายชื่อเคส (cases.py)"""
    return ("po.hn = o.hn and p.vn <> e.vn and ifnull(p.er_pt_type, 0) not in %(svc)s "
            "and p.er_emergency_level_id is not null and ifnull(po.ovstist, '') not in %(appt)s "
            f"and {_no_z('p')} "
            "and po.vstdate between e.vstdate - interval 2 day and e.vstdate "
            "and p.enter_er_time < e.enter_er_time "
            "and p.enter_er_time >= e.enter_er_time - interval 48 hour "
            + (_SAME_DX if match_len else ""))


def _revisit_sql(match_len):
    return "exists(select 1 from ovst po join er_regist p on p.vn = po.vn where " + _revisit_where(match_len) + ")"


REVISIT = _revisit_sql(REVISIT_MATCH_LEN)


def _th(text):
    """ข้อความไทยใน SQL เป็น hex แบบ tis-620 — ส่งตรงเป็น UTF-8 แล้วเพี้ยน (โหมด ssh) ฐาน HOSxP เก็บเป็น tis-620"""
    return f"convert(X'{text.encode('tis-620').hex()}' using tis620)"


# ---- เวลาพบแพทย์จากบันทึกพยาบาลใน HPI (opdscreen.hpi) เช่น "รายงานแพทย์ at 09.15", "10.30 น. แพทย์ ..."
# ไม่ใช้ "dr" ภาษาอังกฤษ — ตรงกับ drip / drink / Dressing
_HPI_KW = r"(?:รายงานแพทย์|แจ้งแพทย์|พบแพทย์|ตามแพทย์|แพทย์|[Cc]onsult)"
_HPI_T = r"(?:[01]?\d|2[0-3])\s*[.:]\s*[0-5]\d"
_HPI_RE = re.compile(
    _HPI_KW + r"[^0-9]{0,30}?" + _HPI_T                                  # รายงานแพทย์ at 09.15
    + r"|" + _HPI_T + r"(?:\s*[,/]\s*" + _HPI_T + r")*\s*(?:น\.?)?[^0-9]{0,20}?" + _HPI_KW)   # 13.46, 14.00 น. รายงานแพทย์
_HPI_TIME = re.compile(r"([01]?\d|2[0-3])\s*[.:]\s*([0-5]\d)")
_HPI_LIKE = f"(sc.hpi like concat('%%', {_th('แพทย์')}, '%%') or sc.hpi like '%%onsult%%')"


def hpi_minutes(start, hpi):
    """นาทีจากเปิด visit ถึงเวลาแรกที่พยาบาลจดว่ารายงาน/พบแพทย์ใน HPI (0–D2D_MAX) ไม่พบ = None"""
    if not hpi:
        return None
    best = None
    for m in _HPI_RE.finditer(hpi):
        for hh, mm in _HPI_TIME.findall(m.group(0)):
            t = start.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            d = int((t - start).total_seconds() / 60)          # ตัดเศษแบบ timestampdiff
            if d < -60:                                        # จดเวลาหลังเที่ยงคืน
                d += 1440
            if 0 <= d <= D2D_MAX and (best is None or d < best):
                best = d
    return best

#: เป้าหมายเวลาพบแพทย์ (นาที) ตามระดับความเร่งด่วน
D2D_TARGET = {1: 5, 2: 10, 3: 30, 4: 60, 5: 120}
D2D_TARGET_LABEL = {1: "ทันที", 2: "≤ 10 นาที", 3: "≤ 30 นาที", 4: "≤ 60 นาที", 5: "≤ 120 นาที"}
LEVEL_NAME = {1: "Resuscitation", 2: "Emergency", 3: "Urgent", 4: "Semi-urgent", 5: "Non-urgent"}
LEVEL_COLOR = {1: "#b91c1c", 2: "#ef4444", 3: "#f59e0b", 4: "#22a06b", 5: "#3b82f6"}

#: ER → Admit/Refer เกินกี่นาทีถือว่าค้างใน ER นาน
BOARDING_MIN = int(os.getenv("ER_BOARDING_MIN", "120"))


def _where(d1, d2, shift, screened=True):
    sc = "" if shift == "all" else f" and ({SHIFT_CASE}) = '{shift}' "
    ok = f" and {SCREENED} " if screened else ""
    return f"where e.vstdate between '{d1}' and '{d2}' and e.enter_er_time is not null {sc}{ok}"


def _pct(part, whole, digits=1):
    return round(part * 100.0 / whole, digits) if whole else 0.0


def _delta(cur, prev):
    if not prev:
        return None
    return round((cur - prev) * 100.0 / prev, 1)


def _days(d1, d2):
    return (date.fromisoformat(d2) - date.fromisoformat(d1)).days + 1


def _prev_range(d1, d2):
    span = _days(d1, d2)
    p2 = date.fromisoformat(d1) - timedelta(days=1)
    return (p2 - timedelta(days=span - 1)).isoformat(), p2.isoformat()


# ---------------------------------------------------------------- 1. KPI

_vmemo, _vmemo_lock = {}, threading.Lock()


def _visits(d1, d2, shift):
    """รายเคส (ไม่มี HN) สำหรับ KPI + Triage — คำนวณเวลาพบแพทย์ครั้งเดียว รวมเวลาจาก HPI
    บล็อก 1 และ 3 รันพร้อมกัน จึงล็อกต่อช่วงวันที่ให้ยิงฐานข้อมูลครั้งเดียว"""
    key = (d1, d2, shift)
    with _vmemo_lock:
        ent = _vmemo.setdefault(key, {"lock": threading.Lock(), "t": 0.0, "rows": None})
        while len(_vmemo) > 16:
            _vmemo.pop(next(iter(_vmemo)))
    with ent["lock"]:
        if ent["rows"] is not None and _time.time() - ent["t"] < 60:
            return ent["rows"]
        rows = []
        waits = doctor_times(d1, d2, shift)
        for r in fetch(f"""
            select e.vn, {LEVEL} lvl, e.er_dch_type dch, {ELIG} elig, ({ELIG} and {REVISIT}) rv, {CASE_TYPE} ct
            {FROM} {_where(d1, d2, shift)}""", P):
            w = waits.get(str(r["vn"])) or {"sec": None, "src": ()}
            rows.append({"lvl": int(num(r["lvl"], 5)), "dch": int(num(r["dch"], 0)), "ct": r.get("ct") or "non",
                         "d2d": None if w["sec"] is None else w["sec"] / 60,
                         "elig": bool(num(r["elig"])), "rv": bool(num(r["rv"])), "hpi": "hpi" in w["src"]})
        ent.update(rows=rows, t=_time.time())
        return rows


def _kpi_raw(d1, d2, shift):
    v = _visits(d1, d2, shift)
    d2d = [x["d2d"] for x in v if x["d2d"] is not None]
    return {"n": len(v), "l1": sum(x["lvl"] == 1 for x in v), "l2": sum(x["lvl"] == 2 for x in v),
            "admit": sum(x["dch"] in DCH["admit"] for x in v), "refer": sum(x["dch"] in DCH["refer"] for x in v),
            "d2d": sum(d2d) / len(d2d) if d2d else 0, "d2d_n": len(d2d),
            "d2d_hpi": sum(x["hpi"] for x in v),
            "nelig": sum(x["elig"] for x in v), "rv": sum(x["elig"] and x["rv"] for x in v)}


def kpi_summary(d1, d2, shift):
    p1, p2 = _prev_range(d1, d2)
    # ช่วงปัจจุบันกับช่วงก่อนหน้าเป็นคนละ query กัน — ยิงพร้อมกัน (ช่วงปีงบ ~7 วิ ต่อช่วง เดิมรอต่อกัน ~14 วิ)
    with ThreadPoolExecutor(max_workers=1) as ex:
        prev_f = ex.submit(_kpi_raw, p1, p2, shift)
        cur = _kpi_raw(d1, d2, shift)
        prev = prev_f.result()
    days = _days(d1, d2)
    n = cur["n"]
    l12 = cur["l1"] + cur["l2"]
    rv_rate, rv_prev = _pct(cur["rv"], cur["nelig"]), _pct(prev["rv"], prev["nelig"])
    d2d, d2d_prev = round(cur["d2d"], 1), round(prev["d2d"], 1)
    return {
        "period": {"d1": d1, "d2": d2, "prev_d1": p1, "prev_d2": p2, "days": days},
        "visits": n, "visits_delta": _delta(n, prev["n"]),
        "per_day": round(n / days, 1) if days else 0,
        "l1": cur["l1"], "l2": cur["l2"], "l12": l12, "l12_pct": _pct(l12, n),
        "admit": cur["admit"], "admit_pct": _pct(cur["admit"], n),
        "refer": cur["refer"], "refer_pct": _pct(cur["refer"], n),
        "d2d": d2d, "d2d_delta": _delta(d2d, d2d_prev),
        "d2d_n": cur["d2d_n"], "d2d_cover": _pct(cur["d2d_n"], n), "d2d_hpi": cur["d2d_hpi"],
        "revisit": cur["rv"], "revisit_rate": rv_rate, "revisit_delta": _delta(rv_rate, rv_prev),
        "revisit_base": cur["nelig"], "revisit_match_len": REVISIT_MATCH_LEN,
    }


# ------------------------------------------------ 2. แนวโน้มรายเดือน

def visit_trend(d2, shift, months=9):
    end = date.fromisoformat(d2).replace(day=1)
    start = end
    for _ in range(months - 1):
        start = (start - timedelta(days=1)).replace(day=1)
    last = (end + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    rows = fetch(f"""
        select date_format(e.vstdate, '%%Y-%%m') ym, count(*) n, sum({TRAUMA}) tr,
               sum(e.er_dch_type in %(dch_admit)s) admit
        {FROM} {_where(start.isoformat(), last.isoformat(), shift)} group by ym""", P)
    by = {r["ym"]: r for r in rows}
    out, cur = [], start
    for _ in range(months):
        r = by.get(cur.strftime("%Y-%m"), {})
        n, tr = num(r.get("n")), num(r.get("tr"))
        out.append({"label": TH_MONTH[cur.month - 1], "visits": n,
                    "trauma": tr, "nontrauma": n - tr, "admit": num(r.get("admit"))})
        cur = (cur + timedelta(days=31)).replace(day=1)
    return out


# ------------------------------------------- 3. ระดับความเร่งด่วน (Triage)

def triage(d1, d2, shift):
    v = _visits(d1, d2, shift)
    total = len(v)
    items = []
    for lv in range(1, 6):
        g = [x for x in v if x["lvl"] == lv]
        times = [x["d2d"] for x in g if x["d2d"] is not None]
        n, d2d_n = len(g), len(times)
        d2d = round(sum(times) / d2d_n, 1) if d2d_n else None
        r = {"ar": sum(x["dch"] in P["dch_ar"] for x in g)}
        ct = Counter(x["ct"] for x in g)
        tgt = D2D_TARGET[lv]
        status = ("flat" if d2d is None else "good" if d2d <= tgt
                  else "watch" if d2d <= tgt * 1.5 else "bad")
        items.append({"level": lv, "name": LEVEL_NAME[lv], "color": LEVEL_COLOR[lv],
                      "value": n, "pct": _pct(n, total), "d2d": d2d, "d2d_cover": _pct(d2d_n, n),
                      "target": D2D_TARGET_LABEL[lv], "status": status,
                      "ar_pct": _pct(num(r.get("ar")), n), "types": {k: ct.get(k, 0) for k in CASE_KEYS}})
    # ลงทะเบียน ER แต่ไม่ได้คัดกรอง — ไม่นับในทุกบล็อก แสดงจำนวนไว้ให้รู้ว่าตัดออกไปเท่าไร
    missing = num(fetch_one(f"select count(*) c from er_regist e {_where(d1, d2, shift, screened=False)} "
                            f"and not ({SCREENED})", P).get("c"))
    ct = Counter(x["ct"] for x in v)
    return {"total": total, "items": items, "missing": missing, "missing_pct": _pct(missing, total + missing),
            "types": {k: ct.get(k, 0) for k in CASE_KEYS}}


# ------------------------------------------------------ 4. Disposition

#: er_dch_type ของ HOSxP (รหัสตาม DCH) — เสียชีวิต (4, 6) รวมใน "อื่น ๆ" ตามที่ตกลงไว้ว่าไม่แสดงบนแดชบอร์ด
DISPOSITION = [
    ("home", "กลับบ้าน", DCH["home"], "#22a06b"),
    ("admit", "Admit", DCH["admit"], "#ef4444"),
    ("refer", "ส่งต่อ (Refer)", DCH["refer"], "#3b82f6"),
    ("obs", "สังเกตอาการ", DCH["obs"], "#f59e0b"),
    ("refuse", "ปฏิเสธการรักษา", DCH["refuse"], "#8b5cf6"),
    ("escape", "หนีกลับ", DCH["escape"], "#ec4899"),
]


def disposition(d1, d2, shift):
    rows = fetch(f"select e.er_dch_type t, count(*) n from er_regist e {_where(d1, d2, shift)} group by t", P)
    by = {int(num(r["t"], -1)): num(r["n"]) for r in rows}
    total = sum(by.values())
    items = []
    for key, label, codes, color in DISPOSITION:
        v = sum(by.get(c, 0) for c in codes)
        items.append({"key": key, "label": label, "value": v, "pct": _pct(v, total), "color": color})
    other = total - sum(i["value"] for i in items)
    if other > 0:
        items.append({"key": "other", "label": "อื่น ๆ / ยังไม่ระบุ", "value": other,
                      "pct": _pct(other, total), "color": "#94a3b8"})
    return {"total": total, "items": items}


# ------------------------------------------------------ 5. ประเภทผู้ป่วย

def case_type(d1, d2, shift):
    r = fetch_one(f"""
        select count(*) n,
          sum({SVC}) svc,
          sum(not {SVC} and exists(select 1 from ovstdiag x where x.vn = e.vn and x.icd10 like 'V%%')) traf,
          sum(not {SVC} and not exists(select 1 from ovstdiag x where x.vn = e.vn and x.icd10 like 'V%%')
              and exists(select 1 from ovstdiag x where x.vn = e.vn and x.icd10 regexp '^[ST]')) tr
        from er_regist e {_where(d1, d2, shift)}""", P)
    n = num(r.get("n"))
    svc, traf, tr = num(r.get("svc")), num(r.get("traf")), num(r.get("tr"))
    items = [("Non-trauma", n - svc - traf - tr, "#ef4444"),
             ("Trauma ทั่วไป", tr, "#f59e0b"),
             ("อุบัติเหตุจราจร", traf, "#7c2d12"),
             ("รับบริการ", svc, "#3b82f6")]
    return {"total": n, "items": [{"label": l, "value": v, "pct": _pct(v, n), "color": c}
                                  for l, v, c in items]}


# ---------------------------------------------------- 6. มาถึงรายชั่วโมง

def arrivals_by_hour(d1, d2, shift):
    rows = fetch(f"select hour(e.enter_er_time) h, count(*) n from er_regist e "
                 f"{_where(d1, d2, shift)} group by h", P)
    by = {int(num(r["h"])): num(r["n"]) for r in rows}
    days = _days(d1, d2)
    hours = []
    for h in range(24):
        sh = "D" if h < 8 else "C" if h < 16 else "B"
        v = by.get(h, 0)
        hours.append({"h": h, "value": v, "avg": round(v / days, 1), "shift": sh})
    peak = max(hours, key=lambda x: x["value"])
    return {"hours": hours, "peak": peak, "max": peak["value"] or 1}


# ------------------------------------------------------- 7. ภาระงานรายเวร

def shift_load(d1, d2):
    """ทุกเวรเสมอ (ไม่ขึ้นกับตัวกรองเวร) · admit/refer นับตามเวลาเข้า ER"""
    rows = fetch(f"""
        select {SHIFT_CASE} sh, count(*) n, sum({LEVEL} <= 2) l12, sum({TRAUMA}) tr,
               sum(e.er_dch_type in %(dch_admit)s) admit, sum(e.er_dch_type in %(dch_refer)s) refer,
               sum(o.ovstist in %(ems)s) ems
        {FROM} {_where(d1, d2, 'all')} group by sh""", P)
    by = {r["sh"]: r for r in rows}
    days = _days(d1, d2)
    out = []
    for sh in ("D", "C", "B"):
        r = by.get(sh, {})
        n = num(r.get("n"))
        out.append({"shift": sh, "name": SHIFTS[sh], "time": SHIFT_TIME[sh], "value": n,
                    "per_shift": round(n / days, 1), "l12": num(r.get("l12")),
                    "trauma": num(r.get("tr")), "admit": num(r.get("admit")),
                    "refer": num(r.get("refer")), "ems": num(r.get("ems"))})
    total = sum(x["value"] for x in out)
    for x in out:
        x["pct"] = _pct(x["value"], total)
    return out


# ---------------------------------------------- 8. เวลา ER → Admit / Refer

def time_to_disposition(d1, d2, shift):
    w = _where(d1, d2, shift)
    a = fetch_one(f"""
        select count(*) n, avg(m) m, sum(m > {BOARDING_MIN}) over_n from (
          select timestampdiff(minute, e.enter_er_time, timestamp(i.regdate, i.regtime)) m
          from er_regist e join ipt i on i.vn = e.vn {w} and e.er_dch_type in %(dch_admit)s
            and i.regtime is not null
        ) x where m between 0 and 1440""", P)
    r = fetch_one(f"""
        select count(*) n, avg(m) m, sum(m > {BOARDING_MIN}) over_n from (
          select timestampdiff(minute, e.enter_er_time,
                 (select min(timestamp(r.refer_date, r.refer_time)) from referout r where r.vn = e.vn)) m
          from er_regist e {w} and e.er_dch_type in %(dch_refer)s
        ) x where m between 0 and 1440""", P)

    def pack(x):
        n = num(x.get("n"))
        return {"n": n, "avg": round(num(x.get("m"))), "over": num(x.get("over_n")),
                "over_pct": _pct(num(x.get("over_n")), n)}
    return {"admit": pack(a), "refer": pack(r), "cutoff": BOARDING_MIN}


# ------------------------------------------------- 9. โปรไฟล์ผู้ป่วย ER

#: กลุ่มของ ovst.ovstist ในบล็อกโปรไฟล์ — รหัสอื่นรวมเป็น "อื่น ๆ"
ARRIVAL = [("ลงทะเบียนเอง / Kiosk", WALKIN_CODES, "#ef4444"),
           ("EMS ALS/FR", EMS_ALS_CODES + EMS_FR_CODES, "#f59e0b"),
           ("มาตามนัด", APPT_CODES, "#3b82f6"),
           ("รับส่งต่อ (Refer in)", REFER_IN_CODES, "#8b5cf6")]
#: กลุ่มที่แสดงยอดแยกย่อยใต้แถว เช่น "ALS 200 / FR 315"
ARRIVAL_PARTS = {"EMS ALS/FR": [("ALS", EMS_ALS_CODES), ("FR", EMS_FR_CODES)]}


def patient_profile(d1, d2, shift):
    w = _where(d1, d2, shift)
    rows = fetch(f"select o.ovstist t, count(*) n {FROM} {w} group by t", P)
    by = {r["t"]: num(r["n"]) for r in rows}
    total = sum(by.values())
    arrival = []
    for label, codes, color in ARRIVAL:
        v = sum(by.get(c, 0) for c in codes)
        item = {"label": label, "value": v, "pct": _pct(v, total), "color": color}
        if label in ARRIVAL_PARTS:
            item["parts"] = [{"label": n, "value": sum(by.get(c, 0) for c in cs)}
                             for n, cs in ARRIVAL_PARTS[label]]
        arrival.append(item)
    other = total - sum(i["value"] for i in arrival)
    if other > 0:
        arrival.append({"label": "อื่น ๆ", "value": other, "pct": _pct(other, total), "color": "#94a3b8"})

    ages = fetch_one(f"""
        select count(*) total,
          sum(timestampdiff(year, pt.birthday, e.vstdate) <= 14) a1,
          sum(timestampdiff(year, pt.birthday, e.vstdate) between 15 and 40) a2,
          sum(timestampdiff(year, pt.birthday, e.vstdate) between 41 and 60) a3,
          sum(timestampdiff(year, pt.birthday, e.vstdate) between 61 and 80) a4,
          sum(timestampdiff(year, pt.birthday, e.vstdate) > 80) a5
        {FROM} join patient pt on pt.hn = o.hn {w} and pt.birthday is not null""", P)
    a_total = num(ages.get("total"))
    age_items = [{"label": l, "value": num(ages.get(k)), "color": c} for l, k, c in (
        ("0-14 ปี", "a1", "#22a06b"), ("15-40 ปี", "a2", "#3b82f6"), ("41-60 ปี", "a3", "#8b5cf6"),
        ("61-80 ปี", "a4", "#f59e0b"), ("> 80 ปี", "a5", "#ef4444"))]
    for it in age_items:
        it["pct"] = _pct(it["value"], a_total)

    dx = fetch(f"""
        select d.icd10, ifnull(nullif(c.tname, ''), ifnull(c.name, d.icd10)) name, count(*) cnt
        from er_regist e join ovst o on o.vn = e.vn
             join ovstdiag d on d.vn = e.vn and d.diagtype = %(pdx)s
             left join icd101 c on c.code = d.icd10
             left join er_emergency_type et on et.er_emergency_type = e.er_emergency_type
        {w} and not {SVC}
        group by d.icd10, name order by cnt desc limit 5""", P)
    dx_items = [{"label": r["name"], "code": r["icd10"], "value": num(r["cnt"])} for r in dx]
    top = max((i["value"] for i in dx_items), default=1) or 1
    for it in dx_items:
        it["bar"] = _pct(it["value"], top)
    return {"total": total, "arrival": arrival, "ages": age_items, "dx": dx_items}


# ------------------------------------------------------ 11. คุณภาพบริการ ER

def quality(d1, d2, shift):
    r = fetch_one(f"""
        select count(*) n,
          sum(o.ovstist in %(ems_als)s) ems_als, sum(o.ovstist in %(ems_fr)s) ems_fr,
          sum(o.ovstist in %(refer_in)s) refer_in,
          sum(e.er_dch_type in %(dch_ama)s) ama, sum(e.er_dch_type in %(dch_refuse)s) refuse,
          sum(e.er_dch_type in %(dch_escape)s) escape,
          sum(not exists(select 1 from ovstdiag d where d.vn = e.vn and d.diagtype = %(pdx)s)) no_pdx,
          sum(e.er_dch_type is null) no_dch,
          sum({LEVEL} = 1 and e.er_dch_type in %(dch_ar)s) l1_ar, sum({LEVEL} = 1) l1
        {FROM} {_where(d1, d2, shift)}""", P)
    n = num(r.get("n"))
    v = {k: num(x) for k, x in r.items()}
    return {
        "total": n,
        "ems": v["ems_als"] + v["ems_fr"], "ems_als": v["ems_als"], "ems_fr": v["ems_fr"],
        "ems_pct": _pct(v["ems_als"] + v["ems_fr"], n),
        "refer_in": v["refer_in"], "refer_in_pct": _pct(v["refer_in"], n),
        "ama": v["ama"], "ama_pct": _pct(v["ama"], n), "refuse": v["refuse"], "escape": v["escape"],
        "no_pdx": v["no_pdx"], "no_pdx_pct": _pct(v["no_pdx"], n),
        "no_dch": v["no_dch"], "no_dch_pct": _pct(v["no_dch"], n),
    }


# --------------------------------------------------- 12. ส่งต่อไปที่ไหน

def refer_destinations(d1, d2, shift, limit=5):
    rows = fetch(f"""
        select r.refer_hospcode hc, h.name, count(distinct e.vn) n
        from er_regist e join referout r on r.vn = e.vn
             left join hospcode h on h.hospcode = r.refer_hospcode
        {_where(d1, d2, shift)} and e.er_dch_type in %(dch_refer)s
        group by r.refer_hospcode, h.name order by n desc""", P)
    items = [{"label": x["name"] or x["hc"] or "ไม่ระบุ", "code": x["hc"] or "-", "value": num(x["n"])}
             for x in rows]
    total = sum(i["value"] for i in items)
    shown = items[:limit]
    if len(items) > limit:
        shown.append({"label": "อื่น ๆ", "code": "-", "value": sum(i["value"] for i in items[limit:])})
    top = max((i["value"] for i in shown), default=1) or 1
    for it in shown:
        it["bar"] = _pct(it["value"], top)
        it["pct"] = _pct(it["value"], total)
    return {"items": shown, "total": total}


# ------------------------------- 13-14. 10 อันดับโรค Refer / Admit · 15. สาเหตุการบาดเจ็บ

def _rank(rows, total, limit):
    items = [{"label": x["name"] or x["code"], "code": x["code"], "value": num(x["n"])} for x in rows]
    top = max((i["value"] for i in items), default=1) or 1
    for i, it in enumerate(items[:limit], 1):
        it["rank"] = i
        it["bar"] = _pct(it["value"], top)
        it["pct"] = _pct(it["value"], total)
    return {"items": items[:limit], "total": total}


def top_dx_by_dch(d1, d2, shift, dch, limit=10):
    """โรคหลัก (pdx ที่ ER ลง) ของผู้ป่วยที่จำหน่ายจาก ER แบบนั้น (dch = "refer" / "admit")"""
    key = "dch_refer" if dch == "refer" else "dch_admit"
    w = f"{_where(d1, d2, shift)} and e.er_dch_type in %({key})s"
    rows = fetch(f"""
        select d.icd10 code, ifnull(nullif(c.tname, ''), c.name) name, count(distinct e.vn) n
        from er_regist e join ovstdiag d on d.vn = e.vn and d.diagtype = %(pdx)s
             left join icd101 c on c.code = d.icd10
        {w}
        group by d.icd10, name order by n desc limit {int(limit)}""", P)
    total = num(fetch_one(f"select count(*) c from er_regist e {w}", P).get("c"))
    return _rank(rows, total, limit)


def injury_causes(d1, d2, shift, limit=10):
    """สาเหตุภายนอก (ICD-10 V01-Y98 ระดับ 3 หลัก) ของผู้บาดเจ็บ
    ไม่นับมารับบริการ/ติดตาม (er_pt_type 4 หรือโรคหลักเป็นรหัส Z เช่น มาฉีดวัคซีนพิษสุนัขบ้าเข็มถัดไป)"""
    base = (f"{_where(d1, d2, shift)} and not {SVC} and not exists(select 1 from ovstdiag p "
            "where p.vn = e.vn and p.diagtype = %(pdx)s and p.icd10 like 'Z%%')")
    rows = fetch(f"""
        select left(d.icd10, 3) code, ifnull(nullif(c.tname, ''), c.name) name, count(distinct e.vn) n
        from er_regist e join ovstdiag d on d.vn = e.vn and d.icd10 regexp '^[V-Y]'
             left join icd101 c on c.code = left(d.icd10, 3)
        {base}
        group by code, name order by n desc limit {int(limit)}""", P)
    total = num(fetch_one(f"""
        select count(*) c from er_regist e {base}
          and exists(select 1 from ovstdiag d where d.vn = e.vn and d.icd10 regexp '^[V-Y]')""", P).get("c"))
    return _rank(rows, total, limit)


# ------------------------------------------------- 16. ส่งมาจาก OPD / แผนกอื่น

def from_opd(d1, d2, shift, limit=5):
    """visit ที่ลงทะเบียนครั้งแรกที่แผนกอื่น (ovst.main_dep) แล้วส่งมา ER"""
    rows = fetch(f"""
        select o.main_dep dep, k.department name, count(*) n, sum({LEVEL} <= 2) l12,
               sum(e.er_dch_type in %(dch_ar)s) ar
        {FROM} left join kskdepartment k on k.depcode = o.main_dep
        {_where(d1, d2, shift)} and o.main_dep is not null and o.main_dep not in %(not_dep)s
        group by o.main_dep, k.department order by n desc""", P)
    total = num(fetch_one(f"select count(*) c from er_regist e {_where(d1, d2, shift)}", P).get("c"))
    n = sum(num(r["n"]) for r in rows)
    items = [{"label": r["name"] or r["dep"], "code": r["dep"], "value": num(r["n"])} for r in rows[:limit]]
    if len(rows) > limit:
        items.append({"label": "แผนกอื่น ๆ", "code": "-", "value": sum(num(r["n"]) for r in rows[limit:])})
    top = max((i["value"] for i in items), default=1) or 1
    for it in items:
        it["bar"] = _pct(it["value"], top)
    l12 = sum(num(r["l12"]) for r in rows)
    ar = sum(num(r["ar"]) for r in rows)
    return {"n": n, "pct": _pct(n, total), "l12": l12, "l12_pct": _pct(l12, n),
            "ar": ar, "ar_pct": _pct(ar, n), "items": items}


# ------------------------------------------- 17. เคสสีแดงอยู่ ER เกิน 60 นาที

RED_MAX_MIN = int(os.getenv("ER_RED_MAX_MIN", "60"))


def red_over(d1, d2, shift):
    """ระดับ 1 (สีแดง) ที่ Admit/Refer — นาทีจากเข้า ER ถึงลงทะเบียน admit / เวลาส่งต่อ
    ใช้เวลา admit/refer ซึ่งบันทึกจริง (ไม่ใช่เวลากดเริ่มตรวจ)"""
    r = fetch_one(f"""
        select count(*) n, sum(m > {RED_MAX_MIN}) over_n, avg(m) avg_m, max(m) max_m,
               sum(dch in %(dch_admit)s and m > {RED_MAX_MIN}) over_admit,
               sum(dch in %(dch_refer)s and m > {RED_MAX_MIN}) over_refer
        from (select e.er_dch_type dch,
                case when e.er_dch_type in %(dch_admit)s then timestampdiff(minute, e.enter_er_time,
                       (select min(timestamp(i.regdate, i.regtime)) from ipt i where i.vn = e.vn))
                     else timestampdiff(minute, e.enter_er_time,
                       (select min(timestamp(x.refer_date, x.refer_time)) from referout x where x.vn = e.vn)) end m
              {FROM} {_where(d1, d2, shift)} and {LEVEL} = 1 and e.er_dch_type in %(dch_ar)s) t
        where m between 0 and 1440""", P)
    n, over = num(r.get("n")), num(r.get("over_n"))
    return {"n": n, "over": over, "pct": _pct(over, n), "avg": round(num(r.get("avg_m"))),
            "max": num(r.get("max_m")), "over_admit": num(r.get("over_admit")),
            "over_refer": num(r.get("over_refer")), "cutoff": RED_MAX_MIN}


# ------------------------------------------------------ 18. อุบัติเหตุหมู่ (MCI)

MCI_MIN = int(os.getenv("ER_MCI_MIN", "5"))
MCI_WINDOW = int(os.getenv("ER_MCI_WINDOW", "60"))
#: กลุ่มสาเหตุภายนอก — ผู้บาดเจ็บกลุ่มเดียวกันมาพร้อมกันจึงนับเป็นเหตุเดียว ("อื่น ๆ" ปนหลายสาเหตุ ไม่นับ)
MCI_GROUPS = {"traf": "อุบัติเหตุจราจร", "animal": "สัตว์/แมลงกัดต่อย", "assault": "ถูกทำร้ายร่างกาย",
              "poison": "สารพิษ", "burn": "ไฟไหม้/ความร้อน", "fall": "พลัดตกหกล้ม"}
_CAUSE_GROUP = """case when c like 'V%%' then 'traf' when c between 'W00' and 'W19' then 'fall'
       when c between 'W50' and 'W64' or c between 'X20' and 'X29' then 'animal'
       when c between 'X85' and 'Y09' then 'assault'
       when c between 'X40' and 'X49' or c between 'X60' and 'X69' then 'poison'
       when c between 'X00' and 'X19' then 'burn' else 'other' end"""


def _dt(v):
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))


def mass_casualty(d1, d2, shift):
    """ผู้บาดเจ็บสาเหตุกลุ่มเดียวกัน ≥ MCI_MIN ราย เข้า ER ภายใน MCI_WINDOW นาที (หน้าต่างเลื่อน)"""
    rows = fetch(f"""
        select t, lvl, dch, c, {_CAUSE_GROUP} g from (
          select e.enter_er_time t, {LEVEL} lvl, e.er_dch_type dch,
            (select min(left(d.icd10, 3)) from ovstdiag d where d.vn = e.vn and d.icd10 regexp '^[V-Y]') c
          {FROM} {_where(d1, d2, shift)} and not {SVC}) x
        where c is not null order by t""", P)
    by = {}
    for r in rows:
        if r["g"] in MCI_GROUPS:
            by.setdefault(r["g"], []).append((_dt(r["t"]), int(num(r["lvl"], 5)), int(num(r["dch"], 0)), r["c"]))
    events = []
    for g, v in by.items():
        i = 0
        while i < len(v):
            j = i
            while j + 1 < len(v) and (v[j + 1][0] - v[i][0]).total_seconds() <= MCI_WINDOW * 60:
                j += 1
            if j - i + 1 >= MCI_MIN:
                grp = v[i:j + 1]
                codes = {}
                for x in grp:
                    codes[x[3]] = codes.get(x[3], 0) + 1
                icd = " · ".join(f"{c}×{k}" if k > 1 else c
                                 for c, k in sorted(codes.items(), key=lambda kv: (-kv[1], kv[0])))
                events.append({"start": grp[0][0], "end": grp[-1][0], "n": len(grp), "group": MCI_GROUPS[g],
                               "icd": icd,
                               "l12": sum(1 for x in grp if x[1] <= 2),
                               "admit": sum(1 for x in grp if x[2] in DCH["admit"]),
                               "refer": sum(1 for x in grp if x[2] in DCH["refer"])})
                i = j + 1
            else:
                i += 1
    events.sort(key=lambda x: x["start"], reverse=True)
    for ev in events:
        ev["when"] = f"{_thai_date(ev['start'].date())} {ev['start']:%H:%M}–{ev['end']:%H:%M}"
        del ev["start"], ev["end"]
    return {"count": len(events), "patients": sum(x["n"] for x in events), "events": events[:8],
            "more": max(len(events) - 8, 0), "min": MCI_MIN, "window": MCI_WINDOW}


# ------------------------------------- 19-22. Fast track: Stroke · STEMI · Head injury · CPR
# ช่อง fast track ของ HOSxP (er_regist.stroke_needle_datetime, ecg_performed_datetime, door_to_needle_second …)
# ว่างหรือเป็น 0 ทั้งหมดที่ รพ.วังน้ำเขียว — จึงวัดจากเวลาที่บันทึกจริง:
#   ECG = เวลาเริ่มหัตถการ ER (er_regist_oper.begin_time) · ยาละลายลิ่มเลือด = เวลาสั่งยา (opitemrece)
#   DIDO (door-in-door-out) = เข้า ER → เวลาส่งต่อ (referout) · GCS = er_nursing_detail (แบบบันทึกอุบัติเหตุ)
#   CPR = หัตถการ ICD-9 99.60 · ROSC ประมาณจาก "CPR แล้วได้ส่งต่อ/Admit" (ไม่มีเวลา ROSC ในระบบ)

FT_ECG_MIN = int(os.getenv("ER_FT_ECG_MIN", "10"))
FT_D2N_MIN = int(os.getenv("ER_FT_D2N_MIN", "30"))
FT_STEMI_DIDO_MIN = int(os.getenv("ER_FT_STEMI_DIDO_MIN", "30"))
FT_STROKE_DIDO_MIN = int(os.getenv("ER_FT_STROKE_DIDO_MIN", "60"))


def _oper(key):
    return ("er_regist_oper x join er_oper_code c on c.er_oper_code = x.er_oper_code "
            f"where x.vn = e.vn and replace(c.icd9cm, '.', '') in %(ft_{key})s")


def _dx(key):
    return f"exists(select 1 from ovstdiag d where d.vn = e.vn and d.icd10 regexp %(ft_{key})s)"


# begin_time เก็บเป็น TIME ของวันมา — ข้ามเที่ยงคืนต้องบวก 1 วัน (แบบเดียวกับ service_time)
_ECG_RAW = "timestampdiff(minute, e.enter_er_time, timestamp(date(e.enter_er_time), x.begin_time))"
_ECG_M = f"(case when {_ECG_RAW} < -60 then {_ECG_RAW} + 1440 else {_ECG_RAW} end)"


def _median(v):
    return round(statistics.median(v)) if v else None


def _ft_time(v, target):
    """มัธยฐานนาที + % ที่ทันเป้า + สถานะเทียบเป้า (แบบเดียวกับบล็อก 3)"""
    m = _median(v)
    return {"median": m, "n": len(v), "target": target, "ok_pct": _pct(sum(x <= target for x in v), len(v)),
            "status": "flat" if m is None else "good" if m <= target else "watch" if m <= target * 1.5 else "bad"}


def _gcs(r):
    """GCS รวม 3-15 · ไม่ได้บันทึก (0/0/0) หรือพิมพ์ผิด (E > 4, V > 5, M > 6) = None"""
    e, v, m = (num(r.get(k), None) for k in ("ge", "gv", "gm"))
    if None in (e, v, m) or not (1 <= e <= 4 and 1 <= v <= 5 and 1 <= m <= 6):
        return None
    return int(e + v + m)


def fast_track(d1, d2, shift):
    rows = fetch(f"""
        select {_dx('stroke')} stroke, {_dx('stemi')} stemi, {_dx('hi')} hi, {_dx('tbi')} tbi,
          exists(select 1 from {_oper('cpr')}) cpr, exists(select 1 from {_oper('defib')}) defib,
          e.er_dch_type dch, o.ovstist in %(ems)s ems,
          (select min(case when {_ECG_M} between 0 and {D2D_MAX} then {_ECG_M} end)
             from {_oper('ecg')} and x.begin_time is not null) ecg,
          (select min(timestampdiff(minute, e.enter_er_time, timestamp(x.rxdate, x.rxtime)))
             from opitemrece x join drugitems di on di.icode = x.icode
             where x.vn = e.vn and timestamp(x.rxdate, x.rxtime) >= e.enter_er_time
               and lower(concat(di.name, ' ', ifnull(di.generic_name, ''))) regexp %(ft_lytic)s) lytic,
          (select min(timestampdiff(minute, e.enter_er_time, timestamp(r.refer_date, r.refer_time)))
             from referout r where r.vn = e.vn) refer_m,
          nd.gcs_e ge, nd.gcs_v gv, nd.gcs_m gm
        {FROM} left join er_nursing_detail nd on nd.vn = e.vn {_where(d1, d2, shift)}
        having stroke or stemi or hi or cpr""", P)

    def grp(k):
        return [r for r in rows if num(r.get(k))]

    def mins(g, k, hi=1440):
        return [num(r[k]) for r in g if r.get(k) not in (None, "") and 0 <= num(r[k]) <= hi]

    def disp(g):
        dch = [int(num(r.get("dch"), 0)) for r in g]
        n, ref = len(g), sum(x in DCH["refer"] for x in dch)
        return {"n": n, "ems": sum(bool(num(r.get("ems"))) for r in g), "refer": ref, "refer_pct": _pct(ref, n),
                "admit": sum(x in DCH["admit"] for x in dch)}

    st, mi, hi, cpr = grp("stroke"), grp("stemi"), grp("hi"), grp("cpr")
    refer = lambda g: [r for r in g if int(num(r.get("dch"), 0)) in DCH["refer"]]
    gcs = [_gcs(r) for r in hi]
    rosc = sum(int(num(r.get("dch"), 0)) in P["dch_ar"] for r in cpr)
    return {
        "stroke": {**disp(st), "dido": _ft_time(mins(refer(st), "refer_m"), FT_STROKE_DIDO_MIN)},
        "stemi": {**disp(mi), "ecg": _ft_time(mins(mi, "ecg"), FT_ECG_MIN),
                  "lytic": len(mins(mi, "lytic")), "d2n": _ft_time(mins(mi, "lytic"), FT_D2N_MIN),
                  "dido": _ft_time(mins(refer(mi), "refer_m"), FT_STEMI_DIDO_MIN)},
        "hi": {**disp(hi), "tbi": len(grp("tbi")),
               "mild": sum(g is not None and g >= 13 for g in gcs),
               "moderate": sum(g is not None and 9 <= g <= 12 for g in gcs),
               "severe": sum(g is not None and g <= 8 for g in gcs),
               "no_gcs": sum(g is None for g in gcs), "gcs_pct": _pct(sum(g is not None for g in gcs), len(gcs))},
        "cpr": {**disp(cpr), "rosc": rosc, "rosc_pct": _pct(rosc, len(cpr)),
                "defib": sum(bool(num(r.get("defib"))) for r in cpr)},
    }


# ------------------------------------------------------ 10. Alert & Action

def alerts(kpi, tri, ttd, q, load, red=None, mci=None, ft=None):
    out = []
    if red and red["over"] > 0:
        out.append({"level": "high", "issue": f"สีแดงอยู่ ER เกิน {red['cutoff']} นาที {red['over']} ราย "
                                              f"({red['pct']}% ของระดับ 1 ที่ Admit/Refer)",
                    "where": "ER", "status": "เร่งดำเนินการ",
                    "action": "ทบทวนเคส / เร่งประสาน Admit-Refer ผู้ป่วยวิกฤต"})
    if mci and mci["count"] > 0:
        out.append({"level": "mid", "issue": f"อุบัติเหตุหมู่ {mci['count']} ครั้ง ({mci['patients']} ราย)",
                    "where": "ER", "status": "ทบทวน", "action": "ทบทวนการรับมือ (After Action Review)"})
    # fast track — มัธยฐานเกินเป้า (เวลาที่บันทึกจริง: สั่งยา / ส่งต่อ) · โรคละแถว
    for key, name, parts, action in (
            ("stemi", "STEMI", (("d2n", "ได้ยาละลายลิ่มเลือด"), ("dido", "ส่งต่อ (DIDO)")),
             "ทบทวน STEMI fast track (อ่าน ECG → ให้ยา / ประสานส่งต่อ)"),
            ("stroke", "Stroke", (("dido", "ส่งต่อ (DIDO)"),), "ทบทวน Stroke fast track (ประสานส่งต่อ)")):
        late = [(lbl, ft[key][k]) for k, lbl in parts if ft and ft[key][k]["status"] in ("watch", "bad")]
        if late:
            txt = " · ".join(f"{lbl} มัธยฐาน {t['median']} นาที (เป้า ≤ {t['target']}, {t['n']} ราย)" for lbl, t in late)
            out.append({"level": "high" if any(t["status"] == "bad" for _, t in late) else "mid",
                        "issue": f"{name} {txt}", "where": "ER", "status": "ทบทวน", "action": action})
    # เวลาพบแพทย์มาจากเวลาที่บันทึกในระบบ ไม่ใช่เวลาตรวจจริง — แสดงเป็นข้อสังเกตด้านการบันทึกเท่านั้น
    late = [it for it in tri["items"][:2] if it["status"] in ("watch", "bad") and it["d2d"] is not None]
    if late:
        txt = " · ".join(f"ระดับ {it['level']} {it['d2d']} นาที" for it in late)
        out.append({"level": "info", "issue": f"เวลาพบแพทย์ตามที่บันทึก {txt}",
                    "where": "บันทึก ER", "status": "ข้อสังเกต",
                    "action": "กดเริ่มตรวจใน HOSxP ทันทีที่แพทย์พบผู้ป่วย ให้เวลาตรงกับจริง"})
    if kpi["revisit_rate"] > 5:
        out.append({"level": "high" if kpi["revisit_rate"] > 10 else "mid",
                    "issue": f"กลับมา ER ซ้ำใน 48 ชม. {'ด้วยโรคเดิม ' if REVISIT_MATCH_LEN else ''}{kpi['revisit']} ราย ({kpi['revisit_rate']}%)",
                    "where": "ER", "status": "ติดตาม", "action": "ทบทวนเคสกลับมาซ้ำ (Unplanned return)"})
    if ttd["admit"]["over"] > 0:
        out.append({"level": "mid", "issue": f"รอ Admit เกิน {ttd['cutoff']} นาที {ttd['admit']['over']} ราย",
                    "where": "ER → IPD", "status": "เฝ้าระวัง", "action": "ประสานเตียง / เร่งรับเข้าหอผู้ป่วย"})
    if ttd["refer"]["over"] > 0:
        out.append({"level": "mid", "issue": f"รอ Refer เกิน {ttd['cutoff']} นาที {ttd['refer']['over']} ราย",
                    "where": "ER → ศูนย์ส่งต่อ", "status": "เฝ้าระวัง", "action": "ทบทวนขั้นตอนประสานส่งต่อ"})
    if q["ama"] > 0:
        out.append({"level": "mid", "issue": f"ปฏิเสธการรักษา {q['refuse']} ราย · หนีกลับ {q['escape']} ราย",
                    "where": "ER", "status": "ติดตาม", "action": "ติดตามผู้ป่วย / บันทึกเหตุผล"})
    if tri["missing_pct"] > 5:
        out.append({"level": "info", "issue": f"ลงทะเบียน ER แต่ไม่ได้คัดกรอง {tri['missing']} ราย ({tri['missing_pct']}%) — ไม่นับในรายงาน",
                    "where": "บันทึก ER", "status": "ข้อสังเกต",
                    "action": "ส่งผิดแผนกให้ยกเลิก/ย้าย visit · มารักษาจริงให้ลงระดับและประเภท"})
    if kpi["d2d_cover"] < 80:
        out.append({"level": "info", "issue": f"มีเวลาพบแพทย์ {kpi['d2d_cover']}% ของราย",
                    "where": "บันทึก ER", "status": "ข้อสังเกต", "action": "กดเริ่มตรวจใน HOSxP ทุกราย"})
    busiest = max(load, key=lambda x: x["per_shift"]) if load else None
    if busiest and busiest["per_shift"] >= 25:
        out.append({"level": "mid", "issue": f"{busiest['name']} เฉลี่ย {busiest['per_shift']} ราย/เวร",
                    "where": "อัตรากำลัง", "status": "ทบทวน", "action": "พิจารณาเสริมกำลังช่วงพีค"})
    if not out:
        out.append({"level": "ok", "issue": "ไม่พบประเด็นเกินเกณฑ์เฝ้าระวัง",
                    "where": "-", "status": "ปกติ", "action": "ติดตามตามรอบปกติ"})
    # ข้อสังเกตด้านการบันทึกไว้ท้ายตาราง ให้ประเด็นที่ต้องทำก่อนอยู่บนสุด
    out.sort(key=lambda a: {"high": 0, "mid": 1, "info": 2}.get(a["level"], 3))
    return out[:7]


# ------------------------------------------------------------- ประกอบร่าง

CACHE_TTL = int(os.getenv("ER_CACHE_TTL", "120"))
#: ช่วงวันที่ยาว (เกิน LONG_RANGE_DAYS วัน เช่น รายไตรมาส/ปีงบ) คำนวณนาน (~14 วิ ต่อปีงบ) และใช้ดูภาพรวม
#: ไม่ต้องสดระดับนาที → เก็บแคชนานกว่า (ER_LONG_CACHE_TTL วินาที, ค่าเริ่มต้น 30 นาที)
LONG_RANGE_DAYS = int(os.getenv("ER_LONG_RANGE_DAYS", "31"))
LONG_CACHE_TTL = int(os.getenv("ER_LONG_CACHE_TTL", "1800"))
_cache = {}


def _ttl(key):
    d1, d2 = key[0], key[1]
    try:
        span = _days(d1, d2)
    except (TypeError, ValueError):
        return CACHE_TTL
    return max(CACHE_TTL, LONG_CACHE_TTL) if span > LONG_RANGE_DAYS else CACHE_TTL

#: จำนวนช่วงวันที่ที่คำนวณใหม่พร้อมกันได้ต่อโปรเซส — กันคนยิงช่วงวันที่ไม่ซ้ำรัว ๆ จน HOSxP ช้าทั้งโรงพยาบาล
MAX_BUILDS = max(1, int(os.getenv("ER_MAX_BUILDS", "2")))
BUILD_WAIT = int(os.getenv("ER_BUILD_WAIT", "60"))
_build_slots = threading.BoundedSemaphore(MAX_BUILDS)


class Busy(Exception):
    """มีงานคำนวณค้างอยู่เต็มแล้ว — ให้ผู้ใช้ลองใหม่"""


@contextmanager
def build_slot():
    """คิวคำนวณใหม่ (ใช้ร่วมกับรายงานพยาบาล) — รอเกิน BUILD_WAIT วินาที = Busy"""
    if not _build_slots.acquire(timeout=BUILD_WAIT):
        raise Busy()
    try:
        yield
    finally:
        _build_slots.release()


def _cached(key):
    hit = _cache.get(key) if CACHE_TTL else None
    if hit and _time.time() - hit[0] < _ttl(key):
        return hit[1]
    return None


def build(d1=None, d2=None, shift="all"):
    today = date.today()
    d2 = d2 or today.isoformat()
    d1 = d1 or today.replace(day=1).isoformat()
    key = (d1, d2, shift)
    hit = _cached(key)
    if hit is not None:
        return hit
    with build_slot():
        hit = _cached(key)          # ระหว่างรอ อาจมีคนคำนวณช่วงเดียวกันเสร็จแล้ว
        return hit if hit is not None else _build(d1, d2, shift, key)


def _build(d1, d2, shift, key):

    # ยิงทุกบล็อกพร้อมกัน — ต่างคนต่างเปิด connection ของตัวเอง
    jobs = {
        "kpi": (kpi_summary, d1, d2, shift),
        "trend": (visit_trend, d2, shift),
        "triage": (triage, d1, d2, shift),
        "dispo": (disposition, d1, d2, shift),
        "case": (case_type, d1, d2, shift),
        "hourly": (arrivals_by_hour, d1, d2, shift),
        "load": (shift_load, d1, d2),
        "ttd": (time_to_disposition, d1, d2, shift),
        "profile": (patient_profile, d1, d2, shift),
        "quality": (quality, d1, d2, shift),
        "refer": (refer_destinations, d1, d2, shift),
        "refer_dx": (top_dx_by_dch, d1, d2, shift, "refer"),
        "admit_dx": (top_dx_by_dch, d1, d2, shift, "admit"),
        "injury": (injury_causes, d1, d2, shift),
        "opd": (from_opd, d1, d2, shift),
        "red": (red_over, d1, d2, shift),
        "mci": (mass_casualty, d1, d2, shift),
        "ft": (fast_track, d1, d2, shift),
    }
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {k: ex.submit(f, *a) for k, (f, *a) in jobs.items()}
        data = {k: f.result() for k, f in futs.items()}

    data.update({
        "generated_at": _thai_datetime(),
        "period_label": _thai_range(d1, d2),
        "d1": d1, "d2": d2, "shift": shift, "shift_name": SHIFTS[shift], "shifts": SHIFTS,
        "alerts": alerts(data["kpi"], data["triage"], data["ttd"], data["quality"], data["load"],
                         data["red"], data["mci"], data["ft"]),
    })
    if CACHE_TTL:
        _cache[key] = (_time.time(), data)
        while len(_cache) > 32:
            _cache.pop(next(iter(_cache)))
    return data


TH_MONTH = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.",
            "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]


def _thai_date(d):
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d.day} {TH_MONTH[d.month - 1]} {d.year + 543}"


def _thai_range(d1, d2):
    a, b = date.fromisoformat(d1), date.fromisoformat(d2)
    if a.month == b.month and a.year == b.year:
        return f"วันที่ {a.day} - {b.day} {TH_MONTH[b.month - 1]} {b.year + 543}"
    return f"{_thai_date(a)} - {_thai_date(b)}"


def _thai_datetime():
    n = datetime.now()
    return f"{_thai_date(n.date())} เวลา {n:%H:%M} น."
