"""ER คุณภาพ (/quality) — รวมผล · ความยาว SQL · เฉพาะ LAN · Data Audit ที่เกี่ยวข้อง · ไม่ต่อฐานข้อมูลจริง"""

import re

import pytest

import app as app_mod
import build_dist
import check
import db
import er_quality as q

D1, D2 = "2026-10-01", "2026-11-30"
OUTSIDE = {"environ_base": {"REMOTE_ADDR": "8.8.8.8"}}


def _row(ym, lvl, **kw):
    base = {k: 0 for k in ("n", "los_n", "los_s", "m20_ok", "m20_n", "m20_s", "m70_ok", "m70_n", "m30_ok", "m30_n",
                           "rx_n", "rx_s", "any_issue", "same_t", "has_leave", *(i[0] for i in q.ISSUES))}
    return {"ym": ym, "lvl": lvl, **base, **kw}


CORE = [_row("2026-10", 1, n=10, los_n=10, los_s=900.0, m20_ok=9, m20_n=10, m20_s=50.0, no_exit=0),
        _row("2026-10", None, n=2, no_flag=2, any_issue=2),
        _row("2026-11", 1, n=30, los_n=10, los_s=300.0, m20_ok=15, m20_n=30, m20_s=150.0, same_t=20, no_exit=7,
             any_issue=7)]
ORDERS = [{"lab_n": 4, "lab_s": 100.0, "labr_n": 0, "labr_s": None, "xr_n": 0, "xr_s": None, "xe_n": 0, "xe_s": None}]


@pytest.fixture
def web(fake_db, monkeypatch):
    def fetch(sql, args=None):                  # แอปดึงทีละเดือน — คืนเฉพาะแถวของเดือนในคำสั่งนั้น
        ym = re.search(r"between '(\d{4}-\d\d)", sql)[1]
        if "group by ym" in sql:
            return [r for r in CORE if r["ym"] == ym]
        return ORDERS if ym == "2026-10" else []
    monkeypatch.setattr(q, "fetch", fetch)
    return app_mod.app.test_client()


def test_totals_are_weighted_not_average_of_averages(web):
    r = q._compute(D1, D2, "all")
    assert r["total"]["n"] == 42 and r["total"]["los"] == 60.0             # 1200/20 ไม่ใช่ (90+30)/2 ของกลุ่มที่ไม่เท่ากัน
    assert r["total"]["spans"]["m20"]["pct"] == 60.0                       # 24/40
    assert [m["label"] for m in r["months"]] == ["ต.ค. 69", "พ.ย. 69"]
    assert [x["level"] for x in r["levels"]] == [1, None]                  # ไม่ระบุระดับอยู่ท้าย
    assert next(i for i in r["issues"] if i["key"] == "no_exit")["months"] == [0, 7]
    assert r["any_issue"]["n"] == 9


def test_range_is_split_by_month_without_gap_or_overlap():
    assert q._month_spans("2026-01-31", "2026-03-02") == [
        ("2026-01-31", "2026-01-31"), ("2026-02-01", "2026-02-28"), ("2026-03-01", "2026-03-02")]
    assert q._month_spans("2026-12-05", "2026-12-05") == [("2026-12-05", "2026-12-05")]
    assert len(q._month_spans("2025-10-01", "2026-09-30")) == 12


def test_nothing_measurable_is_none_not_zero(web):
    r = q._compute(D1, D2, "all")
    assert r["total"]["spans"]["m70"]["pct"] is None                       # 0% แปลว่าไม่ทันเลย — คนละเรื่องกับไม่มีข้อมูล
    steps = {s["key"]: s for s in r["steps"]}
    assert steps["labr"]["avg"] is None and steps["lab"]["avg"] == 25.0


def test_notes_warn_about_weak_data(web):
    notes = " ".join(q._compute(D1, D2, "all")["notes"])
    assert "47.6%" in notes and "leave_datetime" in notes and "เปิด visit พอดี" in notes


@pytest.mark.parametrize("shift", ["all", "C"])
def test_sql_binds_and_fits_ssh_mode(shift):
    for make in (q._core_sql, q._orders_sql):
        sql = " ".join(db._bind(make(D1, D2, shift), q.P).split())
        assert len(sql) < 3900 and "--" not in sql and "%(" not in sql
        assert ("08:01:00" in sql) == (shift == "C")


def test_sql_returns_no_patient_identifiers():
    for make in (q._core_sql, q._orders_sql):
        assert not re.search(r"\bhn\b|\bpname\b|\bfname\b", make(D1, D2, "all"))


def test_page_renders_for_lan(web):
    r = web.get(f"/quality?d1={D1}&d2={D2}")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "60.0" in html and "อ่านก่อนใช้ตัวเลข" in html and "ไม่ระบุระดับ" in html


def test_page_without_visits(fake_db):
    assert "ไม่มีผู้ป่วย ER ในช่วงที่เลือก" in app_mod.app.test_client().get("/quality").get_data(as_text=True)


def test_page_is_lan_only(web, monkeypatch):
    monkeypatch.setenv("ER_CHECK_OPEN", "1")                               # เปิด /check ให้คนนอกได้ แต่ไม่รวมหน้านี้
    assert web.get("/quality", **OUTSIDE).status_code == 403
    assert web.get("/quality?public=1").status_code == 403


def test_dashboard_link_only_on_lan(web):
    assert "/quality" in web.get("/").get_data(as_text=True)
    assert "/quality" not in web.get("/", **OUTSIDE).get_data(as_text=True)
    assert "/quality" not in web.get("/?public=1").get_data(as_text=True)


def test_dist_includes_module():
    assert "er_quality.py" in build_dist.FILES


# ---------------------------------------------------------------- Data Audit

def _flags(monkeypatch, rows):
    names = {"1": "กลับบ้าน", "2": "Refer", "3": "Admit", "7": "ปฏิเสธ"}
    monkeypatch.setattr(check, "_lookup", lambda *a: names)
    monkeypatch.setattr(check, "fetch", lambda sql, args=None: [dict(zip(("code", "flag", "n"), r)) for r in rows])
    return check._q_flags({})


def test_flags_ok_and_reports_refuse_counted_as_home(monkeypatch):
    r = _flags(monkeypatch, [(1, "H", 90), (3, "A", 8), (2, "R", 2), (7, "H", 3)])
    assert r["status"] == "ok" and "7 ปฏิเสธ" in r["found"]


def test_flags_blank_or_swapped_are_flagged(monkeypatch):
    r = _flags(monkeypatch, [(1, None, 90), (3, "A", 8)])
    assert r["status"] == "bad" and "ควรเป็น H" in r["found"] and r["fix"]
    assert _flags(monkeypatch, [(1, "H", 90), (3, "R", 8)])["status"] == "bad"


def _col(name, pct, dep):
    return {"col": name, "n": pct, "pct": pct, "deps": [{"code": "x", "name": dep, "pct": 90}]}


def test_pharmacy_column_suggests_the_one_pharmacy_presses(monkeypatch):
    monkeypatch.setattr(check, "fetch_one", lambda *a: {"n": 100, "k": 60})
    good = check._q_pharmacy({}, [_col("service6", 60, "ห้องจ่ายยา")])
    assert good["status"] == "ok" and good["fix"] is None
    bad = check._q_pharmacy({}, [_col("service6", 60, "ห้องบัตร"), _col("service16", 50, "ห้องจ่ายยา")])
    assert bad["status"] == "warn" and "ER_ST_PHARMACY_COL=service16" in bad["fix"]
