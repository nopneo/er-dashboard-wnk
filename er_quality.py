"""ER คุณภาพ (/quality) — เวลาใน ER และเกณฑ์ 20-70-30 นาที แยกเดือน / ระดับ / ขั้นตอน + ความครบของการลงเวลา

สูตรตามชุดคำสั่ง SQL "งาน ER คุณภาพ" (ฉบับ 23 ธ.ค. 2569) ข้อ 4, 5, 6, 8, 9 เพื่อให้เทียบกับ K-Chart ได้
จึงตั้งใจให้ "ต่างจากหน้าแดชบอร์ด" 3 เรื่อง — อย่าแก้ให้เหมือนกัน:
  - เริ่มจับเวลาที่เปิด visit (ovst.vstdate + vsttime) ไม่ใช่เวลาเข้า ER
  - นับทุก visit ใน er_regist รวมที่ยังไม่คัดกรอง / ไม่ลงเวลาเข้า ER
  - การจำหน่ายดูจาก er_dch_type.er_flag (H กลับบ้าน / A Admit / R Refer) ไม่ใช่รหัส ER_DCH_*

ช่วงเวลา
  20  = มาถึง → เข้า ER
  70  = เข้า ER → สั่งยาครั้งแรก (กลับบ้าน, Refer) / เวลา Admit
  30  = สั่งยาครั้งแรก → ห้องยา (กลับบ้าน) / ออกใบส่งต่อ (Refer)
  ออกจาก ER = leave_datetime ถ้าไม่มีใช้ ห้องยา / Admit / ออกใบส่งต่อ ตามการจำหน่าย

อีกชุดหนึ่งคือ 20-70-30 ตามนโยบายกระทรวงสาธารณสุข ปี 2570 (_policy_sql) — ชื่อเหมือนกันแต่จับเวลาคนละจุด ห้ามนำมาปนกัน
  20  = มาถึง → พบแพทย์ (เร็วสุดของ กดเริ่มตรวจ / สั่ง Lab / สั่ง X-ray / สั่งยา แบบเดียวกับแดชบอร์ด แต่นับจากมาถึง)
  70  = พบแพทย์ → ได้ผล Lab และ X-ray ครบ (เฉพาะรายที่มีผลก่อนออกจาก ER)
  30  = ได้ผลครบ → ออกจาก ER (HOSxP ไม่มีเวลาตัดสินใจ จึงรวมเวลารอเตียง / รอยาไว้ด้วย)
  120 = มาถึง → ออกจาก ER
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

#: ช่วงของนโยบายกระทรวง ปี 2570 — รูปแบบเดียวกับ SPANS
POLICY = [("p20", 20, queries.D2D_MAX, "มาถึง → พบแพทย์"),
          ("p70", 70, MAX_M, "พบแพทย์ → ได้ผล Lab / X-ray ครบ"),
          ("p30", 30, MAX_M, "ได้ผลครบ → ออกจาก ER"),
          ("p120", 120, MAX_M, "มาถึง → ออกจาก ER")]

#: ตัวเลือกระดับบนหน้าเว็บ: key → (ชื่อ, ระดับที่นับ) · None = ทุกระดับรวมที่ไม่ระบุ
LEVELS = {"all": ("ทุกระดับ", None), "12": ("ระดับ 1–2", (1, 2)), "3": ("ระดับ 3", (3,))}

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


#: ขั้นก่อน Refer (ข้อ 8): (key, ชื่อ, จาก, ถึง) — ทุกขั้นคิดจากผู้ป่วยกลุ่มเดียวกัน (เวลาครบและเรียงถูก) จึงบวกกันได้เท่ากับเวลารวม
REFER_STEPS = [("r1", "รอเข้า ER", "t0", "t_enter"), ("r2", "รอคำสั่งแรก", "t_enter", "t_first"),
               ("r3", "รอผล Lab", "t_first", "t_res"), ("r4", "ตัดสินใจ / เตรียมส่ง", "t_res", "t_ref")]
#: จำนวนโรคที่แสดง · เวลาครบน้อยกว่านี้ (ราย) = ยังไม่ควรสรุป
REFER_TOP, REFER_MIN = 10, 5
#: เกณฑ์ของบล็อก "แนวทางลดเวลารอ" — เป็นค่าที่แอปตั้งไว้ ไม่ใช่เกณฑ์กระทรวง: ร้อยละที่ทันเวลาอย่างน้อย · นาทีเฉลี่ยก่อน Refer ไม่เกิน
GOAL_PCT = min(max(int(os.getenv("ER_QUALITY_GOAL_PCT", "80")), 1), 99)
GOAL_REFER = max(int(os.getenv("ER_QUALITY_REFER_MAX", "90")), 1)
#: ผู้ป่วยน้อยกว่านี้ไม่สร้างข้อเสนอ · เกินเกณฑ์กี่เท่าจึงเป็น "เร่งด่วน" · ไม่ระบุระดับเกินกี่ %
ADVICE_MIN, ADVICE_HIGH, NOLEVEL_PCT = 20, 1.5, 1.0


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


def _visits(d1, d2, shift, policy=False):
    """subquery: 1 แถวต่อ visit — t0, t_enter, t_exit, t_rx … (อยู่ในฐานข้อมูล ไม่ดึงรายคนออกมา)
    policy=True: แทนเวลาสั่งยาด้วย vn / an / เวลากดเริ่มตรวจ ที่ชุดนโยบายกระทรวงใช้"""
    extra = f"e.enter_er_time t_enter, {_RX}"
    if policy:
        extra = (f"e.vn, (select min(i.an) from ipt i where i.vn = e.vn) an, "
                 f"timestamp(o.vstdate, s.{queries.ST_DOCTOR}) + interval (s.{queries.ST_DOCTOR} < o.vsttime) day t_s5")
    return f"""(
      select b.*{"" if policy else ", " + _least('rx')},
        case when flag in ('H', 'A', 'R') then coalesce(t_leave,
          case flag when 'H' then t_s6 when 'A' then t_admit else t_refer end) end t_exit
      from (
        select e.vstdate, e.er_emergency_level_id lvl,
          case when d.er_flag in %(fl_home)s then 'H' when d.er_flag in %(fl_admit)s then 'A'
               when d.er_flag in %(fl_refer)s then 'R' else coalesce(d.er_flag, '') end flag,
          timestamp(o.vstdate, o.vsttime) t0, e.leave_datetime t_leave,
          timestamp(o.vstdate, s.{ST_PHARMACY}) + interval (s.{ST_PHARMACY} < o.vsttime) day t_s6,
          (select min(timestamp(i.regdate, i.regtime)) from ipt i where i.vn = e.vn) t_admit,
          (select min(timestamp(r.refer_date, r.refer_time)) from referout r where r.vn = e.vn) t_refer,
          {extra}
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
                     for k, mx in (("los", MAX_M), ("rx", MAX_M), *((k, mx) for k, _, mx, _ in SPANS)))
    issues = ", ".join(f"sum(ifnull({c}, 0)) {k}" for k, _, c in ISSUES)
    anyi = " or ".join(f"ifnull({c}, 0)" for _, _, c in ISSUES)
    return f"""
      select date_format(vstdate, '%%Y-%%m') ym, lvl, count(*) n, {avgs}, {spans},
        {issues}, sum({anyi}) any_issue,
        sum(ifnull(t_enter = t0, 0)) same_t, sum(t_leave is not null) has_leave
      from (
        select v.*, {_mins('t0', 't_exit')} los, {_mins('t0', 't_enter')} m20, {_mins('t0', 't_rx')} rx,
          {_mins('t_enter', "case flag when 'A' then t_admit when 'H' then t_rx when 'R' then t_rx end")} m70,
          {_mins('t_rx', "case flag when 'H' then t_s6 when 'R' then t_refer end")} m30
        from {_visits(d1, d2, shift)} v
      ) m group by ym, lvl"""


def _orders_sql(d1, d2, shift):
    """ข้อ 6 — นาทีจากมาถึงถึงสั่ง / ได้ผล Lab และ X-ray (เฉพาะรายที่มีคำสั่งนั้น) แยกระดับ"""
    cols = ", ".join(f"sum({k} between 0 and {MAX_M}) {k}_n, sum(if({k} between 0 and {MAX_M}, {k}, 0)) {k}_s"
                     for k in ORDER_KEYS)
    mins = ", ".join(f"{_mins('t0', f't_{k}')} {k}" for k in ORDER_KEYS)
    return f"""
      select lvl, {cols} from (
        select lvl, {mins} from (
          select lvl, t0, {", ".join(_least(k) for k in ORDER_KEYS)} from (
            select e.er_emergency_level_id lvl, timestamp(o.vstdate, o.vsttime) t0, {", ".join(_ORDERS)}
            from er_regist e join ovst o on o.vn = e.vn {_where(d1, d2, shift)}
          ) b
        ) v
      ) m group by lvl"""


def _pick_time(fn, table, ts, an, cond, join=""):
    """เวลาแรก (min) / สุดท้าย (max) ตามเงื่อนไข จากรายการที่ผูก VN และที่ย้ายไปผูก AN ตอน Admit"""
    return [f"(select {fn}({ts}) from {table} x {join} where x.{c} = b.{k} and {ts} {cond})"
            for c, k in (("vn", "vn"), (an, "an"))]


#: กัน MariaDB ยุบ subquery รวมกับชั้นนอก (จะค้นเวลาพบแพทย์ / ผลตรวจซ้ำทุกจุดที่อ้างถึง จนเกิน 60 วิ)
#: ดึงทีละเดือน จำนวนแถวจึงไม่มีทางถึงเพดานนี้
_ONCE = "limit 99999"


def _policy_sql(d1, d2, shift):
    """20-70-30 ตามนโยบายกระทรวง ปี 2570 — รวมต่อเดือน ระดับ และ Admit หรือไม่"""
    first = "between t0 and td"
    doc = [f"if(t_s5 {first}, t_s5, null)",
           *_pick_time("min", "lab_head", "timestamp(order_date, order_time)", "vn", first),
           *_pick_time("min", "xray_report", "timestamp(request_date, request_time)", "an", first),
           *_pick_time("min", "opitemrece", "timestamp(rxdate, rxtime)", "an", first,
                       "join drugitems g using (icode)")]
    res = [*_pick_time("max", "lab_head", "timestamp(report_date, report_time)", "vn", "<= te"),
           *_pick_time("max", "xray_report", "timestamp(examined_date, examined_time)", "an", "<= te")]
    sums = ", ".join(f"sum({k} between 0 and {mx}) {k}_n, sum({k} between 0 and {t}) {k}_ok, "
                     f"sum(if({k} between 0 and {mx}, {k}, 0)) {k}_s" for k, t, mx, _ in POLICY)
    target = ", ".join(str(queries.D2D_TARGET[lv]) for lv in range(1, 6))
    return f"""
      select ym, lvl, flag = 'A' adm, count(*) n, {sums}, sum(p20 between 0 and elt(lvl, {target})) doc_ok,
        sum(t_s5 between t0 and td) s5_n
      from (
        select c.*, {_mins('t0', 'doc')} p20, {_mins('doc', 'res')} p70,
          {_mins('res', 't_exit')} p30, {_mins('t0', 't_exit')} p120
        from (
          select b.*, nullif(least({", ".join(f"ifnull({x}, tz)" for x in doc)}), tz) doc,
            nullif(greatest({", ".join(f"ifnull({x}, t0)" for x in res)}), t0) res
          from (
            select a.*, t0 + interval 9 day tz, ifnull(t_exit, t0 + interval 1 day) te,
              least(t0 + interval {queries.D2D_MAX} minute, ifnull(t_admit, t0 + interval 1 day)) td
            from (
              select date_format(vstdate, '%%Y-%%m') ym, v.* from {_visits(d1, d2, shift, policy=True)} v {_ONCE}
            ) a {_ONCE}
          ) b {_ONCE}
        ) c
      ) m group by ym, lvl, adm"""


def _refer_sql(d1, d2, shift):
    """ข้อ 8 — เวลาแต่ละขั้นก่อนออกใบส่งต่อ รวมต่อโรคหลักและระดับ (เฉพาะที่จำหน่ายแบบ Refer)"""
    def first(table, ts, join=""):
        return (f"(select min({ts}) from {table} x {join} where x.vn = e.vn "
                f"and {ts} >= timestamp(o.vstdate, o.vsttime))")
    sums = ", ".join(f"sum(if(ok, {_mins(a, b)}, 0)) {k}_s" for k, _, a, b in REFER_STEPS)
    return f"""
      select lvl, icd10, (select max(ifnull(nullif(c.tname, ''), c.name)) from icd101 c where c.code = m.icd10) name,
        count(*) n, sum(ok) ok_n, {sums}
      from (
        select w.*, ifnull(t0 <= t_enter and t_enter <= t_first and t_first <= t_res and t_res <= t_ref
          and {_mins('t0', 't_ref')} <= {MAX_M}, 0) ok
        from (
          select v.*, least(coalesce(lab, xr, rx), coalesce(xr, lab, rx), coalesce(rx, lab, xr)) t_first,
            (select max(timestamp(report_date, report_time)) from lab_head x where x.vn = v.vn
              and timestamp(report_date, report_time) between t0 and t_ref) t_res
          from (
            select e.vn, e.er_emergency_level_id lvl, timestamp(o.vstdate, o.vsttime) t0, e.enter_er_time t_enter,
              ifnull((select min(g.icd10) from ovstdiag g where g.vn = e.vn and g.diagtype = %(pdx)s), '') icd10,
              (select min(timestamp(r.refer_date, r.refer_time)) from referout r where r.vn = e.vn) t_ref,
              {first("lab_head", _LAB_T)} lab, {first("xray_report", _XR_T)} xr,
              {first("opitemrece", "timestamp(x.rxdate, x.rxtime)", "join drugitems g on g.icode = x.icode")} rx
            from er_regist e join ovst o on o.vn = e.vn join er_dch_type d on d.er_dch_type = e.er_dch_type
            {_where(d1, d2, shift)} and d.er_flag in %(fl_refer)s {_ONCE}
          ) v {_ONCE}
        ) w {_ONCE}
      ) m group by lvl, icd10"""


# ---------------------------------------------------------------- รวมผล

def _refer(rows):
    """10 โรคที่ Refer มากสุด + อื่น ๆ + ยังไม่ลงโรคหลัก (ไม่จัดอันดับ) + รวม · slow = ขั้นที่ใช้เวลานานสุด"""
    def pack(rs, code, name, rank=None):
        t = lambda k: sum(num(r.get(k)) for r in rs)
        ok = t("ok_n")
        steps = {k: round(t(f"{k}_s") / ok, 1) if ok else None for k, *_ in REFER_STEPS}
        return {"rank": rank, "code": code, "name": name, "n": t("n"), "ok": ok, "few": ok < REFER_MIN, "steps": steps,
                "total": round(sum(t(f"{k}_s") for k, *_ in REFER_STEPS) / ok, 1) if ok else None,
                "slow": max(steps, key=steps.get) if ok >= REFER_MIN else None}
    by = {}
    for r in rows:
        by.setdefault(r["icd10"] or "", []).append(r)
    blank = by.pop("", [])
    ranked = sorted(by.items(), key=lambda x: (-sum(num(r["n"]) for r in x[1]), x[0]))
    items = [pack(rs, code, rs[0]["name"] or code, i) for i, (code, rs) in enumerate(ranked[:REFER_TOP], 1)]
    rest = ranked[REFER_TOP:]
    if rest:
        items.append(pack([r for _, rs in rest for r in rs], None, f"อื่น ๆ ({len(rest)} โรค)"))
    if blank:
        items.append(pack(blank, None, "ยังไม่ลงโรคหลัก"))
    return {"items": items, "total": pack(rows, None, "รวมทุกโรค")}


def passed(pct, n):
    """ถึงเป้าที่แอปตั้งไว้หรือไม่ (หน้าเว็บแสดงสีเขียว) — น้อยกว่า REFER_MIN ราย ยังไม่ตัดสิน"""
    return pct is not None and n >= REFER_MIN and pct >= GOAL_PCT


def _spans(t, n, defs):
    """ร้อยละที่ทัน / นาทีเฉลี่ย / จำนวนที่ใช้คิด ของแต่ละช่วง · t = ฟังก์ชันรวมยอดของคอลัมน์"""
    out = {}
    for k, target, _, _ in defs:
        ok, base = t(f"{k}_ok"), t(f"{k}_n")
        out[k] = {"target": target, "ok": ok, "n": base, "cover": queries._pct(base, n),
                  "pct": queries._pct(ok, base) if base else None,
                  "avg": round(t(f"{k}_s") / base, 1) if base else None}
    return out


def _policy(rows):
    """สรุปชุดนโยบายกระทรวง — doc = ร้อยละที่พบแพทย์ทันเกณฑ์ของระดับตัวเอง (ไม่นับรายที่ไม่ระบุระดับ)"""
    t = lambda k: sum(num(r.get(k)) for r in rows)
    known = [r for r in rows if _level(r["lvl"]) in queries.D2D_TARGET]
    base = sum(num(r.get("p20_n")) for r in known)
    adm = [r for r in rows if num(r.get("adm"))]
    n, a30 = t("n"), sum(num(r.get("p30_n")) for r in adm)
    return {"n": n, "spans": _spans(t, n, POLICY),
            "doc": {"n": base, "pct": queries._pct(sum(num(r.get("doc_ok")) for r in known), base) if base else None},
            "admit30": {"n": a30, "pct": queries._pct(sum(num(r.get("p30_ok")) for r in adm), a30) if a30 else None},
            "pressed_pct": queries._pct(t("s5_n"), n)}


def _summary(rows):
    """รวมหลายแถว (เดือน × ระดับ) เป็นสรุปเดียว · ไม่มีรายที่คิดได้ = None (หน้าเว็บแสดง –)"""
    t = lambda k: sum(num(r.get(k)) for r in rows)
    n, los_n = t("n"), t("los_n")
    out = {"n": n, "los_n": los_n, "los_cover": queries._pct(los_n, n),
           "los": round(t("los_s") / los_n, 1) if los_n else None, "spans": _spans(t, n, SPANS)}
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
                   "— ร้อยละที่ทัน 20 นาทีของสูตร K-Chart อาจสูงกว่าความจริง")
    return out


def _advice(r):
    """ข้อเสนอท้ายหน้า (แบบบล็อก 17 ของ OPD Dashboard) — ขึ้นเฉพาะเรื่องที่ไม่ถึงเกณฑ์ของช่วงที่เลือก เรียงเรื่องที่ห่างเกณฑ์มากก่อน
    ratio ของร้อยละ = ส่วนที่ไม่ทัน ÷ ส่วนที่ยอมให้ไม่ทัน (เกณฑ์ 80% ทำได้ 60% = 40/20 = 2 เท่า)"""
    out, sp = [], r["policy"]["spans"]
    miss = lambda pct: (100 - pct) / (100 - GOAL_PCT)
    low = lambda x: x["pct"] is not None and x["n"] >= ADVICE_MIN and x["pct"] < GOAL_PCT

    def add(key, title, ratio, evidence, actions, track):
        out.append({"key": key, "title": title, "ratio": round(ratio, 2), "level": "high" if ratio >= ADVICE_HIGH else "mid",
                    "evidence": evidence, "actions": actions, "track": track})

    sick = [x for x in r["policy_levels"] if x["level"] in (1, 2) and x["doc"]["n"]]
    n = sum(x["doc"]["n"] for x in sick)
    if n:
        doc = {"n": n, "pct": round(sum(x["doc"]["pct"] * x["doc"]["n"] for x in sick) / n, 1)}
        if low(doc):
            add("doc12", "ให้ผู้ป่วยระดับ 1–2 พบแพทย์ทันเกณฑ์", miss(doc["pct"]),
                f"ทันเกณฑ์ {doc['pct']}% ของ {n:,} ราย · " + " · ".join(
                    f"ระดับ {x['level']} (≤ {x['target']} นาที) {x['doc']['pct']}%" for x in sick),
                ["แจ้งแพทย์ทันทีที่คัดกรองได้ระดับ 1–2 ไม่รอทำบัตรหรือซักประวัติจบ",
                 "กำหนดแพทย์ผู้รับผิดชอบระดับ 1–2 ทุกเวร และผู้สำรองเมื่อติดหัตถการ",
                 "กดเริ่มตรวจเมื่อแพทย์ถึงตัวผู้ป่วย และทบทวนรายที่เกินเกณฑ์ว่ารอจริงหรือลงเวลาช้า"],
                f"ระดับ 1–2 พบแพทย์ทันเกณฑ์ ≥ {GOAL_PCT}% (หัวข้อ 2)")
    if low(sp["p20"]):
        add("p20", "ลดเวลารอพบแพทย์", miss(sp["p20"]["pct"]),
            f"พบแพทย์ใน 20 นาที {sp['p20']['pct']}% ของ {sp['p20']['n']:,} ราย · เฉลี่ย {sp['p20']['avg']} นาที",
            ["แยกช่องทางผู้ป่วยระดับ 4–5 ออกจากผู้ป่วยฉุกเฉิน หรือส่งตรวจ OPD ในเวลาราชการ",
             "ดูว่าเวรใดรอนานสุด (ตัวเลือกเวรด้านบน) แล้วจัดแพทย์ให้ตรงช่วงที่ผู้ป่วยมาก",
             "ให้พยาบาลเริ่มตรวจตามแนวทางที่ตกลงกับแพทย์ไว้ เช่น EKG หรือเจาะเลือด ระหว่างรอ"],
            f"พบแพทย์ใน 20 นาที ≥ {GOAL_PCT}% (หัวข้อ 1)")
    if low(sp["p70"]):
        add("p70", "ลดเวลารอผลตรวจ", miss(sp["p70"]["pct"]),
            f"ได้ผลใน 70 นาที {sp['p70']['pct']}% ของ {sp['p70']['n']:,} ราย · เฉลี่ย {sp['p70']['avg']} นาที",
            ["ตกลงกับห้อง Lab และ X-ray ให้มีคิวด่วนของ ER พร้อมเวลารายงานผล",
             "ส่งสิ่งส่งตรวจทันที ไม่รอรวมรอบ และแจ้งผลวิกฤตทางโทรศัพท์",
             "ใช้ชุดคำสั่งตรวจตามกลุ่มอาการ ลดการสั่งเพิ่มหลายรอบ"],
            f"ได้ผลใน 70 นาที ≥ {GOAL_PCT}% (หัวข้อ 1)")
    if low(sp["p30"]):
        adm = r["policy"]["admit30"]
        add("p30", "ตัดสินใจและย้ายออกจาก ER ให้เร็วหลังได้ผล", miss(sp["p30"]["pct"]),
            f"ออกจาก ER ใน 30 นาทีหลังได้ผล {sp['p30']['pct']}% ของ {sp['p30']['n']:,} ราย · เฉลี่ย {sp['p30']['avg']} นาที"
            + (f" · เฉพาะ Admit {adm['pct']}% ของ {adm['n']:,} ราย" if adm["n"] else ""),
            ["แจ้งแพทย์ทันทีที่ผลครบ ไม่รอให้แพทย์เปิดดูเอง",
             "จองเตียงล่วงหน้าเมื่อคาดว่าจะ Admit และตกลงเวลารับผู้ป่วยกับหอผู้ป่วย",
             "เตรียมใบส่งต่อและประสานโรงพยาบาลปลายทางไปพร้อมกับรอผล"],
            f"ออกจาก ER ใน 30 นาทีหลังได้ผล ≥ {GOAL_PCT}% (หัวข้อ 1)")
    if low(sp["p120"]):
        add("p120", "ลดเวลารวมใน ER ให้ไม่เกิน 2 ชั่วโมง", miss(sp["p120"]["pct"]),
            f"จบใน 2 ชั่วโมง {sp['p120']['pct']}% ของ {sp['p120']['n']:,} ราย · เฉลี่ย {sp['p120']['avg']} นาที",
            ["ทบทวนผู้ป่วยที่อยู่ครบ 90 นาทีทุกราย ว่ารออะไรอยู่",
             "ย้ายผู้ป่วยสังเกตอาการไปพื้นที่สังเกตอาการหรือหอผู้ป่วย"],
            f"จบใน 2 ชั่วโมง ≥ {GOAL_PCT}% (หัวข้อ 1)")
    ref = r["refer"]["total"]
    if ref["ok"] >= REFER_MIN and ref["total"] > GOAL_REFER:
        name = {k: label for k, label, _, _ in REFER_STEPS}
        dx = [x for x in r["refer"]["items"] if x["rank"] and not x["few"]]
        worst = max(dx, key=lambda x: x["total"], default=None)
        add("refer", "ลดเวลาก่อนส่งต่อผู้ป่วย", ref["total"] / GOAL_REFER,
            f"เฉลี่ย {ref['total']} นาที จาก {ref['ok']:,} รายที่เวลาครบ (Refer ทั้งหมด {ref['n']:,}) · "
            f"นานสุดที่ขั้น{name[ref['slow']]} {ref['steps'][ref['slow']]} นาที"
            + (f" · โรคที่นานสุด {worst['code']} {worst['total']} นาที ({worst['ok']} ราย)" if worst else ""),
            ["Stroke / STEMI: ประสานส่งต่อทันทีที่วินิจฉัยได้ ส่งผล Lab ตามไปภายหลังถ้าปลายทางยอมรับ",
             "ตกลงกับโรงพยาบาลปลายทางว่า Lab ใดจำเป็นก่อนส่งในแต่ละโรค",
             "เตรียมรถ ทีม และเอกสารส่งต่อตั้งแต่เริ่มสงสัย ไม่รอผลครบ"],
            f"เวลาก่อน Refer เฉลี่ย ≤ {GOAL_REFER} นาที (หัวข้อ 7)")
    total = r["total"]
    if total["n"] >= ADVICE_MIN and total["los_cover"] < GOAL_PCT:
        gap = next(i for i in r["issues"] if i["key"] == "no_exit")
        add("data", "ลงเวลาใน HOSxP ให้ครบ โดยเฉพาะเวลาออกจาก ER", GOAL_PCT / max(total["los_cover"], 1),
            f"มีเวลาออกที่ใช้ได้ {total['los_cover']}% · กลับบ้านแต่ไม่มีเวลาออก {gap['n']:,} ราย"
            + (f" · เวลาเข้า ER ตรงกับเวลาเปิด visit {r['same_pct']}%" if r["same_pct"] > SAME_WARN else ""),
            ["ลงเวลาออกจาก ER ทุกราย รวมผู้ป่วยทำแผล ฉีดยา และรับบริการอื่น",
             "แก้เวลาเข้า ER ให้ตรงเวลาจริง ไม่ใช้ค่าที่ระบบเติมให้",
             "หัวหน้าเวรตรวจรายที่เวลาไม่ครบก่อนส่งเวร"],
            f"มีเวลาออกที่ใช้ได้ ≥ {GOAL_PCT}% (หัวข้อ 8)")
    none = next((x["n"] for x in r["policy_levels"] if x["level"] is None), 0)
    pct = queries._pct(none, total["n"]) if total["n"] else 0
    if none >= REFER_MIN and pct >= NOLEVEL_PCT:
        add("nolevel", "ลงระดับคัดกรองให้ครบ และเปิด visit ให้ตรงแผนก", min(pct / NOLEVEL_PCT, ADVICE_HIGH - .1),
            f"ไม่ระบุระดับ {none:,} ราย ({pct}% ของผู้ป่วย)",
            ["ER ลงระดับคัดกรองทุกรายที่รับไว้",
             "ห้องบัตรเลือกแผนก OPD ถ้าผู้ป่วยไม่ได้เข้า ER",
             "ถ้าคัดกรองแล้วส่งไป OPD ให้ยกเลิกทะเบียน ER ด้วย"],
            f"ไม่ระบุระดับ < {NOLEVEL_PCT:g}% (หัวข้อ 2)")
    out.sort(key=lambda x: -x["ratio"])
    return {"items": out, "goal": GOAL_PCT, "time": sp["p120"], "doc": r["policy"]["doc"]}


def _month_spans(d1, d2):
    """แบ่งช่วงวันที่เป็นรายเดือน — ทั้งปีงบในคำสั่งเดียวเกิน ER_DB_TIMEOUT (60 วิ)"""
    a, end, out = date.fromisoformat(d1), date.fromisoformat(d2), []
    while a <= end:
        b = min((a.replace(day=1) + timedelta(days=31)).replace(day=1) - timedelta(days=1), end)
        out.append((a.isoformat(), b.isoformat()))
        a = b + timedelta(days=1)
    return out


def _load(d1, d2, shift):
    """แถวรวมต่อเดือน × ระดับ (core, orders, policy) และต่อโรค × ระดับ (refer) — ทุกระดับ จึงเปลี่ยนตัวเลือกระดับได้โดยไม่ต้องถามฐานใหม่"""
    spans = _month_spans(d1, d2)
    with ThreadPoolExecutor(max_workers=3) as ex:
        jobs = [[ex.submit(fetch, make(a, b, shift), P) for a, b in spans]
                for make in (_core_sql, _orders_sql, _policy_sql, _refer_sql)]
        return tuple([r for f in fs for r in f.result()] for fs in jobs)


def _pick(data, level):
    want = LEVELS[level][1]
    return data if want is None else tuple([r for r in rows if _level(r["lvl"]) in want] for rows in data)


def _last_year(d):
    d = date.fromisoformat(d)
    try:
        return d.replace(year=d.year - 1).isoformat()
    except ValueError:                  # 29 ก.พ.
        return d.replace(year=d.year - 1, day=28).isoformat()


def _compare(now, before, d1, d2):
    """ช่วงที่เลือกเทียบช่วงเดียวกันของปีก่อน — ต่าง = จุดร้อยละ หรือนาที"""
    def row(label, unit, pick):
        (a, an), (b, bn) = pick(before), pick(now)
        return {"label": label, "unit": unit, "before": a, "before_n": an, "now": b, "now_n": bn,
                "diff": None if a is None or b is None else round(b - a, 1)}
    span = lambda part, k, f: lambda x: (x[part]["spans"][k][f], x[part]["spans"][k]["n"])
    out = []
    for part, head, defs in (("policy", "นโยบายกระทรวง 2570", POLICY), ("total", "สูตร K-Chart", SPANS)):
        rows = [row(f"{desc} ≤ {t} นาที", "%", span(part, k, "pct")) for k, t, _, desc in defs]
        rows += [row(f"{desc} (เฉลี่ย)", "นาที", span(part, k, "avg")) for k, t, _, desc in defs]
        out.append({"head": head, "rows": rows})
    out[0]["rows"].insert(1, row("พบแพทย์ทันเกณฑ์ของระดับ", "%", lambda x: (x["policy"]["doc"]["pct"], x["policy"]["doc"]["n"])))
    return {"label": queries._thai_range(d1, d2), "n": before["total"]["n"], "groups": out}


def _compute(d1, d2, shift, level="all"):
    return _assemble(_load(d1, d2, shift), d1, d2, level)


def _assemble(data, d1, d2, level="all"):
    rows, orders, policy, refer = _pick(data, level)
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
    p_total = _policy(policy)
    out = {
        "total": total,
        "policy": p_total,
        "refer": _refer(refer),
        "policy_months": [{"label": _month_label(ym), **_policy([r for r in policy if r["ym"] == ym])} for ym in months],
        "policy_levels": [{"level": lv, "name": queries.LEVEL_NAME.get(lv, "ไม่ระบุระดับ" if lv is None else ""),
                           "color": queries.LEVEL_COLOR.get(lv, "#94a3b8"),
                           "target": queries.D2D_TARGET.get(lv),
                           **_policy([r for r in policy if _level(r["lvl"]) == lv])} for lv in levels],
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
        "period_label": queries._thai_range(d1, d2),
    }
    out["advice"] = _advice(out)
    return out


# ---------------------------------------------------------------- มุมมองกราฟ

CHART_X, CHART_Y = (46, 300), (12, 146)     # พื้นที่วาดใน viewBox 320 × 170


def _nice(v):
    """ขอบบนของแกนที่หารลงตัว (นาที / ราย)"""
    return next((m for m in (10, 20, 40, 60, 80, 100, 120, 160, 200, 240, 300, 400, 600, 800, 1000, 1500) if v <= m), v)


def _trend_panel(label, unit, points, goal=None):
    """กราฟเส้นรายเดือน 1 ตัวชี้วัด · points = [(ชื่อเดือน, ค่า, จำนวนราย)] · เดือนที่ไม่มีค่า = เส้นขาด ไม่ลากข้าม"""
    (x1, x2), (y1, y2) = CHART_X, CHART_Y
    vals = [v for _, v, _ in points if v is not None]
    top = 100 if unit == "%" else _nice(max(vals, default=10))
    step = (x2 - x1) / max(len(points) - 1, 1)
    ypos = lambda v: round(y2 - (y2 - y1) * v / top, 1)
    every = 1 if len(points) <= 6 else 2 if len(points) <= 12 else -(-len(points) // 6)
    last = max((i for i, p in enumerate(points) if p[1] is not None), default=None)
    pts, lines, run = [], [], []
    for i, (name, v, n) in enumerate(points):
        x = round(x1 + step * i, 1)
        pts.append({"x": x, "y": None if v is None else ypos(v), "v": v, "n": n, "label": name, "last": i == last,
                    "show": (len(points) - 1 - i) % every == 0})
        if v is None:
            lines.append(run)
            run = []
        else:
            run.append(f"{x},{ypos(v)}")
    lines.append(run)
    return {"label": label, "unit": unit, "pts": pts, "step": round(step, 1), "goal_y": None if goal is None else ypos(goal),
            "lines": [" ".join(r) for r in lines if len(r) > 1],
            "grid": [{"y": ypos(top * f), "label": f"{top * f:g}"} for f in (0, .5, 1)]}


def _level_panel(label, unit, rows, goal=None):
    """แท่งแยกระดับ 1 ตัวชี้วัด · rows = [(แถวระดับ, ค่า, จำนวนราย)]"""
    top = 100 if unit == "%" else max((v for _, v, _ in rows if v is not None), default=0) or 1
    return {"label": label, "unit": unit, "goal": goal,
            "rows": [{"level": x["level"], "name": x["name"], "color": x["color"], "v": v, "n": n,
                      "w": None if v is None else round(v * 100 / top, 1), "few": n < REFER_MIN,
                      "ok": goal is not None and passed(v, n)} for x, v, n in rows]}


def charts(r):
    """ข้อมูลวาดกราฟจากผลของ build() — ไม่คำนวณตัวชี้วัดใหม่ ตัวเลขจึงตรงกับตารางเสมอ"""
    span = lambda k, f="pct": lambda x: (x["spans"][k][f], x["spans"][k]["n"])
    policy = [("พบแพทย์ทันเกณฑ์ของระดับ", "%", lambda x: (x["doc"]["pct"], x["doc"]["n"]))]
    policy += [(f"{name} ≤ {t} นาที", "%", span(k)) for (k, t, _, _), name in zip(POLICY, ("รอแพทย์", "รอผล", "หลังได้ผล", "รวม"))]
    kchart = [("เวลาใน ER เฉลี่ย (นาที)", " นาที", lambda x: (x["los"], x["los_n"]))]
    kchart += [(f"ทัน {t} นาที", "%", span(k)) for k, t, _, _ in SPANS]
    goal = lambda unit, on: GOAL_PCT if on and unit == "%" else None
    level = lambda rows, defs, on: [_level_panel(lb, u, [(x, *f(x)) for x in rows], goal(u, on)) for lb, u, f in defs]
    trend = lambda rows, defs, on: [_trend_panel(lb, u, [(x["label"], *f(x)) for x in rows], goal(u, on)) for lb, u, f in defs]
    multi = len(r["months"]) > 1
    smax = max((s["avg"] or 0 for s in r["steps"]), default=0) or 1
    imax = max((i["n"] for i in r["issues"]), default=0) or 1
    ref = [*r["refer"]["items"], {**r["refer"]["total"], "sum": True}]
    rmax = max((x["total"] or 0 for x in ref), default=0) or 1
    name = lambda x: f"{x['rank']}. {x['name']}" if x["rank"] else x["name"]
    return {
        "policy_levels": level(r["policy_levels"], policy, True), "k_levels": level(r["levels"], kchart, False),
        "policy_months": trend(r["policy_months"], policy, True) if multi else None,
        "k_months": trend(r["months"], kchart, False) if multi else None,
        "steps": [{"label": s["label"], "v": s["avg"], "w": round((s["avg"] or 0) * 100 / smax, 1), "note": f"{s['n']:,} ราย"}
                  for s in r["steps"]],
        "issues": [{"label": i["label"], "v": i["n"], "w": round(i["n"] * 100 / imax, 1), "note": f"{i['pct']}%"}
                   for i in sorted(r["issues"], key=lambda i: -i["n"]) if i["n"]],
        "refer": {"rows": [{"label": name(x), "note": " · ".join(filter(None, [x["code"], f"{x['ok']:,} จาก {x['n']:,} ราย"])),
                            "few": x["few"], "sum": x.get("sum"), "total": x["total"],
                            "segs": [{"label": lb, "v": x["steps"][k], "w": round(x["steps"][k] * 100 / rmax, 2)}
                                     for k, lb, _, _ in REFER_STEPS]} for x in ref if x["total"] is not None],
                  "skipped": [f"{x['code'] or x['name']} ({x['n']:,} ราย)" for x in ref if x["total"] is None and x["n"]]},
    }


_cache = TTLCache(maxsize=16)


def build(d1, d2, shift="all", level="all", compare=False):
    data, as_of = _rows(d1, d2, shift)
    out = {**_assemble(data, d1, d2, level), "generated_at": as_of}
    if compare:
        p1, p2 = _last_year(d1), _last_year(d2)
        before = _assemble(_rows(p1, p2, shift)[0], p1, p2, level)
        out["compare"] = _compare(out, before, p1, p2)
    return out


def _rows(d1, d2, shift):
    """(แถวรวม, เวลาที่ดึงจริง) จากแคช หรือดึงใหม่ในคิว build_slot"""
    key = (d1, d2, shift)
    ttl = queries._ttl(key) if queries.CACHE_TTL else 0
    hit = _cache.get(key, ttl)
    if hit is not None:
        return hit
    with queries.build_slot():
        hit = _cache.get(key, ttl)      # ระหว่างรอ อาจมีคนคำนวณช่วงเดียวกันเสร็จแล้ว
        if hit is None:
            hit = (_load(d1, d2, shift), queries._thai_datetime())
            _cache.set(key, hit)
        return hit
