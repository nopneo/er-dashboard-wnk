"""ER คุณภาพ (/quality) — เวลาใน ER และเกณฑ์ 20-70-30 นาที แยกเดือน / ระดับ / ขั้นตอน + ความครบของการลงเวลา

สูตรตามชุดคำสั่ง SQL "งาน ER คุณภาพ" (ฉบับ 23 ธ.ค. 2569) ข้อ 4, 5, 6, 9 เพื่อให้เทียบกับ K-Chart ได้
จึงตั้งใจให้ "ต่างจากหน้าแดชบอร์ด" 3 เรื่อง — อย่าแก้ให้เหมือนกัน:
  - เริ่มจับเวลาที่เปิด visit (ovst.vstdate + vsttime) ไม่ใช่เวลาเข้า ER
  - นับทุก visit ใน er_regist รวมที่ยังไม่คัดกรอง / ไม่ลงเวลาเข้า ER
  - การจำหน่ายดูจาก er_dch_type.er_flag (H กลับบ้าน / A Admit / R Refer) ไม่ใช่รหัส ER_DCH_*

ช่วงเวลา
  20  = มาถึง → เข้า ER
  70  = เข้า ER → สั่งยาครั้งแรก (กลับบ้าน, Refer) / เวลา Admit
  30  = สั่งยาครั้งแรก → ห้องยา (กลับบ้าน) / ออกใบส่งต่อ (Refer)
  ออกจาก ER = leave_datetime ถ้าไม่มีใช้ ห้องยา / Admit / ออกใบส่งต่อ ตามการจำหน่าย
เวลาที่ติดลบหรือยาวผิดปกติไม่นำมาคิด ทุกตัวเลขจึงต้องแสดงคู่กับจำนวนรายที่ใช้คิด
แสดงเฉพาะจำนวนนับและค่าเฉลี่ย ไม่มีข้อมูลรายคน
"""

import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import queries
from cache import TTLCache
from db import fetch, num

#: คอลัมน์ service_time ที่ห้องยากดจ่ายยา — แต่ละ รพ. ตั้งค่า HOSxP ต่างกัน
_col = os.getenv("ER_ST_PHARMACY_COL", "service6")
ST_PHARMACY = _col if re.fullmatch(r"service\d{1,2}", _col) else "service6"
if ST_PHARMACY != _col:
    queries.CODE_ERRORS.append(f"ER_ST_PHARMACY_COL={_col}")

#: ค่า er_dch_type.er_flag ของแต่ละกลุ่ม
FLAG = {k: queries._codes(f"ER_FLAG_{k.upper()}", d) for k, d in (("home", "H"), ("admit", "A"), ("refer", "R"))}
P = {**queries.P, **{f"fl_{k}": v for k, v in FLAG.items()}}

#: เวลาที่ยังยอมรับ (นาที) — เกินนี้หรือติดลบถือว่าลงเวลาผิด
MAX_M20, MAX_M = 240, 1440
#: ความครบของเวลาออกจาก ER ต่ำกว่านี้ (%) → เตือนว่ายังไม่ควรสรุปผล
COVER_WARN = 80.0
#: เวลาเข้า ER ตรงกับเวลาเปิด visit พอดีเกินเท่านี้ (%) → สงสัยว่าเป็นค่าที่ระบบเติมให้
SAME_WARN = 30.0

#: ช่วงของเกณฑ์: (key, เป้าหมาย นาที, ยาวสุดที่ยอมรับ, ความหมาย)
SPANS = [("m20", 20, MAX_M20, "มาถึง → เข้า ER"),
         ("m70", 70, MAX_M, "เข้า ER → สั่งยา / Admit"),
         ("m30", 30, MAX_M, "สั่งยา → ห้องยา / ส่งต่อ")]

#: เรื่องที่ทำให้ตัวเลขไม่ครบ (ข้อ 9): (key, ชื่อ, เงื่อนไข) — 1 รายติดได้หลายเรื่อง
ISSUES = [
    ("no_exit", "กลับบ้านแต่ไม่มีเวลาออก", "flag = 'H' and t_exit is null"),
    ("no_enter", "ไม่ได้ลงเวลาเข้า ER", "t_enter is null"),
    ("no_flag", "ยังไม่บันทึกประเภทจำหน่าย", "flag = ''"),
    ("no_s6", "มียาแต่ไม่มีเวลาห้องยาหรือเวลาส่งต่อ", "flag in ('H', 'R') and t_rx is not null and m30 is null"),
    ("bad20", "เวลาเข้า ER ก่อนเปิดบัตร หรือห่างเกิน 4 ชั่วโมง", f"m20 not between 0 and {MAX_M20}"),
    ("bad70", "สั่งยาหรือ Admit ก่อนเวลาเข้า ER", f"m70 not between 0 and {MAX_M}"),
    ("bad30", "ออกจาก ER ก่อนเวลาสั่งยา", f"m30 not between 0 and {MAX_M}"),
    ("badlos", "เวลาออกจาก ER ย้อน หรือเกิน 24 ชั่วโมง", f"los not between 0 and {MAX_M}"),
]

#: ขั้นตอน (ข้อ 6) เรียงตามที่แสดง: (key, ชื่อ) — lab…xe มาจาก _orders_sql ที่เหลือมาจาก _core_sql
STEPS = [("m20", "เข้า ER"), ("lab", "สั่ง Lab"), ("labr", "ได้ผล Lab แรก"), ("xr", "สั่ง X-ray"),
         ("xe", "ถ่าย X-ray เสร็จ"), ("rx", "สั่งยา"), ("los", "ออกจาก ER")]
ORDER_KEYS = ("lab", "labr", "xr", "xe")


# ---------------------------------------------------------------- คำสั่ง SQL
# โหมด ssh ส่งทั้งคำสั่งเป็นบรรทัดเดียว: ห้ามใส่ comment ใน SQL และต้องสั้นกว่า ~4 KB (test คุมไว้)

def _first(alias, table, ts, key, an, join="", before=None):
    """เวลาแรกของรายการที่ผูก VN (<alias>_v) และรายการที่ย้ายไปผูก AN ตอน Admit (<alias>_a)
    — ฝั่ง AN นับเฉพาะที่สั่งก่อนเวลา Admit"""
    return (f"(select min({ts}) from {table} x {join} where x.{key} = e.vn) {alias}_v, "
            f"(select min({ts}) from ipt i join {table} x on x.{an} = i.an {join} "
            f"where i.vn = e.vn and {before or ts} <= timestamp(i.regdate, i.regtime)) {alias}_a")


def _least(alias):
    return f"least(coalesce({alias}_v, {alias}_a), coalesce({alias}_a, {alias}_v)) t_{alias}"


_RX = _first("rx", "opitemrece", "timestamp(x.rxdate, x.rxtime)", "vn", "an",
             join="join drugitems g on g.icode = x.icode")
_LAB_T, _XR_T = "timestamp(x.order_date, x.order_time)", "timestamp(x.request_date, x.request_time)"
#: lab_head ของผู้ป่วยในเก็บ AN ไว้ในคอลัมน์ vn
_ORDERS = [_first("lab", "lab_head", _LAB_T, "vn", "vn"),
           _first("labr", "lab_head", "timestamp(x.report_date, x.report_time)", "vn", "vn", before=_LAB_T),
           _first("xr", "xray_report", _XR_T, "vn", "an"),
           _first("xe", "xray_report", "timestamp(x.examined_date, x.examined_time)", "vn", "an", before=_XR_T)]


def _where(d1, d2, shift):
    sc = "" if shift == "all" else f" and ({queries.SHIFT_CASE}) = '{shift}'"
    return f"where e.vstdate between '{d1}' and '{d2}'{sc}"


def _visits(d1, d2, shift):
    """subquery: 1 แถวต่อ visit — t0, t_enter, t_exit, t_rx … (อยู่ในฐานข้อมูล ไม่ดึงรายคนออกมา)"""
    return f"""(
      select b.*, {_least('rx')},
        case when flag in ('H', 'A', 'R') then coalesce(t_leave,
          case flag when 'H' then t_s6 when 'A' then t_admit else t_refer end) end t_exit
      from (
        select e.vstdate, e.er_emergency_level_id lvl,
          case when d.er_flag in %(fl_home)s then 'H' when d.er_flag in %(fl_admit)s then 'A'
               when d.er_flag in %(fl_refer)s then 'R' else coalesce(d.er_flag, '') end flag,
          timestamp(o.vstdate, o.vsttime) t0, e.enter_er_time t_enter, e.leave_datetime t_leave,
          timestamp(o.vstdate, s.{ST_PHARMACY}) + interval (s.{ST_PHARMACY} < o.vsttime) day t_s6,
          (select min(timestamp(i.regdate, i.regtime)) from ipt i where i.vn = e.vn) t_admit,
          (select min(timestamp(r.refer_date, r.refer_time)) from referout r where r.vn = e.vn) t_refer,
          {_RX}
        from er_regist e join ovst o on o.vn = e.vn
        left join er_dch_type d on d.er_dch_type = e.er_dch_type
        left join service_time s on s.vn = e.vn {_where(d1, d2, shift)}
      ) b
    )"""


def _mins(a, b):
    return f"timestampdiff(second, {a}, {b}) / 60"


def _core_sql(d1, d2, shift):
    """ข้อ 4, 5, 9 ในคำสั่งเดียว — รวมต่อเดือนและระดับ แล้วค่อยบวกกันใน Python"""
    spans = ", ".join(f"sum({k} between 0 and {t}) {k}_ok" for k, t, _, _ in SPANS)
    avgs = ", ".join(f"sum({k} between 0 and {mx}) {k}_n, sum(if({k} between 0 and {mx}, {k}, 0)) {k}_s"
                     for k, mx in (("los", MAX_M), ("m20", MAX_M20), ("rx", MAX_M)))
    issues = ", ".join(f"sum(ifnull({c}, 0)) {k}" for k, _, c in ISSUES)
    anyi = " or ".join(f"ifnull({c}, 0)" for _, _, c in ISSUES)
    return f"""
      select date_format(vstdate, '%%Y-%%m') ym, lvl, count(*) n, {avgs}, {spans},
        sum(m70 between 0 and {MAX_M}) m70_n, sum(m30 between 0 and {MAX_M}) m30_n, {issues}, sum({anyi}) any_issue,
        sum(ifnull(t_enter = t0, 0)) same_t, sum(t_leave is not null) has_leave
      from (
        select v.*, {_mins('t0', 't_exit')} los, {_mins('t0', 't_enter')} m20, {_mins('t0', 't_rx')} rx,
          {_mins('t_enter', "case flag when 'A' then t_admit when 'H' then t_rx when 'R' then t_rx end")} m70,
          {_mins('t_rx', "case flag when 'H' then t_s6 when 'R' then t_refer end")} m30
        from {_visits(d1, d2, shift)} v
      ) m group by ym, lvl"""


def _orders_sql(d1, d2, shift):
    """ข้อ 6 — นาทีจากมาถึงถึงสั่ง / ได้ผล Lab และ X-ray (เฉพาะรายที่มีคำสั่งนั้น)"""
    cols = ", ".join(f"sum({k} between 0 and {MAX_M}) {k}_n, sum(if({k} between 0 and {MAX_M}, {k}, 0)) {k}_s"
                     for k in ORDER_KEYS)
    mins = ", ".join(f"{_mins('t0', f't_{k}')} {k}" for k in ORDER_KEYS)
    return f"""
      select {cols} from (
        select {mins} from (
          select t0, {", ".join(_least(k) for k in ORDER_KEYS)} from (
            select timestamp(o.vstdate, o.vsttime) t0, {", ".join(_ORDERS)}
            from er_regist e join ovst o on o.vn = e.vn {_where(d1, d2, shift)}
          ) b
        ) v
      ) m"""


# ---------------------------------------------------------------- รวมผล

def _summary(rows):
    """รวมหลายแถว (เดือน × ระดับ) เป็นสรุปเดียว · ไม่มีรายที่คิดได้ = None (หน้าเว็บแสดง –)"""
    t = lambda k: sum(num(r.get(k)) for r in rows)
    n, los_n = t("n"), t("los_n")
    out = {"n": n, "los_n": los_n, "los_cover": queries._pct(los_n, n),
           "los": round(t("los_s") / los_n, 1) if los_n else None, "spans": {}}
    for k, target, _, _ in SPANS:
        ok, base = t(f"{k}_ok"), t(f"{k}_n")
        out["spans"][k] = {"target": target, "ok": ok, "n": base, "cover": queries._pct(base, n),
                           "pct": queries._pct(ok, base) if base else None}
    return out


def _month_label(ym):
    y, m = ym.split("-")
    return f"{queries.TH_MONTH[int(m) - 1]} {(int(y) + 543) % 100:02d}"


def _level(v):
    return None if v is None or v == "" else int(num(v))


def _notes(total, same_pct, has_leave):
    """ข้อควรระวังก่อนอ่านตัวเลข — สร้างจากข้อมูลจริงของช่วงที่เลือก"""
    out = []
    if not total["n"]:
        return out
    if total["los_cover"] < COVER_WARN:
        out.append(f"เวลาใน ER คิดจากผู้ป่วยเพียง {total['los_cover']}% ({total['los_n']:,} จาก {total['n']:,} ราย) "
                   "ที่เหลือไม่มีเวลาออกที่ใช้ได้ — ยังไม่ควรใช้สรุปผลงาน")
    if not has_leave:
        out.append("ไม่มีการลงเวลาออกจาก ER (leave_datetime) เลย จึงใช้เวลาห้องยา / Admit / ออกใบส่งต่อแทน")
    if same_pct > SAME_WARN:
        out.append(f"{same_pct}% ของผู้ป่วยมีเวลาเข้า ER ตรงกับเวลาเปิด visit พอดี อาจเป็นค่าที่ระบบเติมให้ "
                   "— ร้อยละที่ทัน 20 นาทีอาจสูงกว่าความจริง")
    return out


def _month_spans(d1, d2):
    """แบ่งช่วงวันที่เป็นรายเดือน — ทั้งปีงบในคำสั่งเดียวเกิน ER_DB_TIMEOUT (60 วิ)"""
    a, end, out = date.fromisoformat(d1), date.fromisoformat(d2), []
    while a <= end:
        b = min((a.replace(day=1) + timedelta(days=31)).replace(day=1) - timedelta(days=1), end)
        out.append((a.isoformat(), b.isoformat()))
        a = b + timedelta(days=1)
    return out


def _compute(d1, d2, shift):
    spans = _month_spans(d1, d2)
    with ThreadPoolExecutor(max_workers=3) as ex:
        core_f = [ex.submit(fetch, _core_sql(a, b, shift), P) for a, b in spans]
        orders_f = [ex.submit(fetch, _orders_sql(a, b, shift), P) for a, b in spans]
        rows = [r for f in core_f for r in f.result()]
        orders = [r for f in orders_f for r in f.result()]
    total = _summary(rows)
    n = total["n"]
    months = sorted({r["ym"] for r in rows})
    by_month = {ym: [r for r in rows if r["ym"] == ym] for ym in months}
    levels = sorted({_level(r["lvl"]) for r in rows}, key=lambda v: (v is None, v or 0))
    tot = lambda rs, k: sum(num(r.get(k)) for r in rs)
    same_pct = queries._pct(tot(rows, "same_t"), n)
    steps = []
    for k, label in STEPS:
        src = orders if k in ORDER_KEYS else rows
        cnt = tot(src, f"{k}_n")
        steps.append({"key": k, "label": label, "n": cnt, "pct": queries._pct(cnt, n),
                      "avg": round(tot(src, f"{k}_s") / cnt, 1) if cnt else None})
    return {
        "total": total,
        "months": [{"label": _month_label(ym), **_summary(by_month[ym])} for ym in months],
        "levels": [{"level": lv, "name": queries.LEVEL_NAME.get(lv, "ไม่ระบุระดับ" if lv is None else ""),
                    "color": queries.LEVEL_COLOR.get(lv, "#94a3b8"),
                    **_summary([r for r in rows if _level(r["lvl"]) == lv])} for lv in levels],
        "steps": steps,
        "issues": [{"key": k, "label": label, "n": tot(rows, k), "pct": queries._pct(tot(rows, k), n),
                    "months": [tot(by_month[ym], k) for ym in months]} for k, label, _ in ISSUES],
        "any_issue": {"n": tot(rows, "any_issue"), "pct": queries._pct(tot(rows, "any_issue"), n),
                      "months": [tot(by_month[ym], "any_issue") for ym in months]},
        "same_pct": same_pct,
        "notes": _notes(total, same_pct, tot(rows, "has_leave")),
        "period_label": queries._thai_range(d1, d2), "generated_at": queries._thai_datetime(),
    }


_cache = TTLCache(maxsize=16)


def build(d1, d2, shift="all"):
    key = (d1, d2, shift)
    ttl = queries._ttl(key) if queries.CACHE_TTL else 0
    hit = _cache.get(key, ttl)
    if hit is not None:
        return hit
    with queries.build_slot():
        hit = _cache.get(key, ttl)      # ระหว่างรอ อาจมีคนคำนวณช่วงเดียวกันเสร็จแล้ว
        if hit is None:
            hit = _compute(d1, d2, shift)
            _cache.set(key, hit)
        return hit
