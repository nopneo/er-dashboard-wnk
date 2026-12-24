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


def _pol(ym, lvl, adm=0, **kw):
    return {"ym": ym, "lvl": lvl, "adm": adm, "n": 0, "s5_n": 0, "doc_ok": 0,
            **{f"{k}_{x}": 0 for k, *_ in q.POLICY for x in ("n", "ok", "s")}, **kw}


#: ค่าจากฐานในโหมด ssh เป็น str — ใส่ปนไว้ให้ตรวจด้วย
POLICY = [_pol("2026-10", "1", n="10", p20_n="10", p20_ok="6", p20_s="100.0", doc_ok="2", s5_n="5"),
          _pol("2026-11", 2, 1, n=10, p20_n=10, p20_ok=8, p20_s=300.0, doc_ok=5, p30_n=8, p30_ok=2, p30_s=400.0),
          _pol("2026-11", 3, n=20, p20_n=20, p20_ok=10, p20_s=400.0, doc_ok=15, p30_n=2, p30_ok=2, p30_s=20.0),
          _pol("2026-11", None, n=2, p20_n=2, p20_ok=2, p20_s=2.0)]


def _ref(lvl, icd, n, ok, *s, name="โรค"):
    return {"lvl": lvl, "icd10": icd, "name": name, "n": n, "ok_n": ok, **dict(zip(("r1_s", "r2_s", "r3_s", "r4_s"), s))}


REFER = [_ref(1, "I64", 4, 4, 0, 40, 200, 160, name="Stroke"), _ref(2, "I64", "3", "2", "12", "20", "100", "200", name="Stroke"),
         _ref(3, "S099", 9, 1, 0, 5, 50, 5), _ref(3, "", 2, 0, 0, 0, 0, 0, name=None)]
ORDERS = [{"lvl": 1, "lab_n": 4, "lab_s": 100.0, "labr_n": 0, "labr_s": None, "xr_n": 0, "xr_s": None, "xe_n": 0, "xe_s": None}]


@pytest.fixture
def web(fake_db, monkeypatch):
    def fetch(sql, args=None):                  # แอปดึงทีละเดือน — คืนเฉพาะแถวของเดือนในคำสั่งนั้น
        ym = re.search(r"between '(\d{4}-\d\d)", sql)[1]
        if "r4_s" in sql:
            return REFER if ym == "2026-11" else []
        if "t_out" in sql:
            return [r for r in POLICY if r["ym"] == ym]
        if "group by ym" in sql:
            return [r for r in CORE if r["ym"] == ym]
        return ORDERS if ym == "2026-10" else []
    monkeypatch.setattr(q, "fetch", fetch)
    monkeypatch.setattr(q, "_policy_rows", lambda rows, waits: rows)     # แถวตัวอย่างรวมยอดแล้ว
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
    assert q.queries.month_spans("2026-01-31", "2026-03-02") == [
        ("2026-01-31", "2026-01-31"), ("2026-02-01", "2026-02-28"), ("2026-03-01", "2026-03-02")]
    assert q.queries.month_spans("2026-12-05", "2026-12-05") == [("2026-12-05", "2026-12-05")]
    assert len(q.queries.month_spans("2025-10-01", "2026-09-30")) == 12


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
    doctor = lambda d1, d2, s: q.queries.doctor_sql(q._where(d1, d2, s))
    for make in (q._core_sql, q._orders_sql, q._policy_sql, q._refer_sql, doctor):
        sql = " ".join(db._bind(make(D1, D2, shift), q.P).split())
        assert len(sql) < 3900 and "--" not in sql and "%(" not in sql
        assert ("08:01:00" in sql) == (shift == "C")


def test_sql_returns_no_patient_identifiers():
    for make in (q._core_sql, q._orders_sql, q._policy_sql, q._refer_sql):
        assert not re.search(r"\bhn\b|\bpname\b|\bfname\b", make(D1, D2, "all"))


def test_page_renders_for_lan(web):
    r = web.get(f"/quality?d1={D1}&d2={D2}")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "60.0" in html and "อ่านก่อนใช้ตัวเลข" in html and "ไม่ระบุระดับ" in html


# ---------------------------------------------------------------- นโยบายกระทรวง 2570

def test_policy_totals_levels_and_months(web):
    r = q._compute(D1, D2, "all")
    p = r["policy"]
    assert p["n"] == 42 and p["spans"]["p20"]["pct"] == 61.9 and p["spans"]["p20"]["avg"] == 19.1   # 26/42 · 802/42
    assert p["doc"] == {"n": 40, "pct": 55.0}                              # ไม่ระบุระดับ = ไม่มีเกณฑ์ให้เทียบ
    assert p["admit30"] == {"n": 8, "pct": 25.0} and p["spans"]["p30"]["pct"] == 40.0
    assert p["spans"]["p70"]["pct"] is None and p["spans"]["p70"]["avg"] is None
    assert [m["n"] for m in r["policy_months"]] == [10, 32]
    one = next(x for x in r["policy_levels"] if x["level"] == 1)
    assert one["target"] == 5 and one["doc"]["pct"] == 20.0


def test_level_filter_applies_to_every_part(web):
    r = q._compute(D1, D2, "all", "12")
    assert r["total"]["n"] == 40 and r["policy"]["n"] == 20                # ไม่รวมระดับ 3 / ไม่ระบุ
    assert next(s for s in r["steps"] if s["key"] == "lab")["n"] == 4
    r = q._compute(D1, D2, "all", "3")
    assert r["policy"]["n"] == 20 and next(s for s in r["steps"] if s["key"] == "lab")["n"] == 0


def test_changing_level_does_not_query_again(web, monkeypatch):
    monkeypatch.setattr(q.queries, "CACHE_TTL", 60)
    real, calls = q.fetch, []
    monkeypatch.setattr(q, "fetch", lambda *a: calls.append(1) or real(*a))
    q._cache._data.clear()
    stamps = {q.build(D1, D2, "all", lv)["generated_at"] for lv in q.LEVELS}
    q._cache._data.clear()
    assert len(calls) == 8 and len(stamps) == 1                            # 4 คำสั่ง × 2 เดือน ครั้งเดียว


def test_policy_targets_match_dashboard():
    v = [{"vn": str(i), "ym": "2026-10", "lvl": lv, "adm": 0, "res": None, "t_out": None} for i, lv in enumerate((1, 2, 3, 4, 5, None))]
    on = {str(i): {"sec": m * 60, "src": {"st"}} for i, m in enumerate((5, 10, 30, 60, 120, 1))}
    late = {k: {**w, "sec": w["sec"] + 1} for k, w in on.items()}
    assert sum(r["doc_ok"] for r in q._policy_rows(v, on)) == 5            # ไม่ระบุระดับ = ไม่มีเกณฑ์ให้เทียบ
    assert sum(r["doc_ok"] for r in q._policy_rows(v, late)) == 0


def test_heavy_subqueries_stay_materialised():
    assert q._policy_sql(D1, D2, "all").count(q._ONCE) == 3                # เอาออกแล้วคำสั่งช้าเกิน 60 วิ
    assert q.queries.doctor_sql("").count(q._ONCE) == 2


def test_policy_rows_spans_and_limits():
    v = {"vn": 7, "ym": "2026-10", "lvl": "2", "adm": "1", "res": "4800", "t_out": "6600"}     # str = โหมด ssh
    r, = q._policy_rows([v], {"7": {"sec": 600, "src": {"hpi"}}})
    assert (r["lvl"], r["adm"], r["n"], r["s5_n"], r["doc_ok"]) == (2, 1, 1, 0, 1)
    assert [(r[f"{k}_n"], r[f"{k}_ok"], r[f"{k}_s"]) for k in ("p20", "p70", "p30", "p120")] == [
        (1, 1, 10), (1, 1, 70), (1, 1, 30), (1, 1, 110)]
    r, = q._policy_rows([{**v, "res": 300}], {"7": {"sec": 600, "src": {"st"}}})               # ผลก่อนพบแพทย์ = ไม่นำมาคิด
    assert r["p70_n"] == 0 and r["p30_n"] == 1
    r, = q._policy_rows([v], {})
    assert r["n"] == 1 and r["p20_n"] == r["p70_n"] == 0 and r["p120_n"] == 1


def test_last_year_handles_leap_day():
    assert q._last_year("2028-02-29") == "2027-02-28" and q._last_year("2026-10-01") == "2025-10-01"


def test_compare_uses_same_period_last_year(web, monkeypatch):
    now = q._load(D1, D2, "all")
    old = ([_row("2025-10", 1, n=5, los_n=5, los_s=100.0, m20_ok=1, m20_n=5)], [],
           [_pol("2025-10", 1, n=5, p20_n=5, p20_ok=1, p20_s=200.0)], [])
    seen = []
    monkeypatch.setattr(q, "_rows", lambda d1, d2, s: seen.append((d1, d2)) or ((now if d1 == D1 else old), "x"))
    c = q.build(D1, D2, compare=True)["compare"]
    assert seen == [(D1, D2), ("2025-10-01", "2025-11-30")] and c["n"] == 5
    first = c["groups"][0]["rows"][0]
    assert (first["before"], first["now"], first["diff"]) == (20.0, 61.9, 41.9)
    assert next(r for r in c["groups"][0]["rows"] if "ผล" in r["label"])["diff"] is None     # ปีก่อนไม่มีข้อมูล ≠ 0
    assert "compare" not in q.build(D1, D2)


def test_page_level_and_compare(web):
    html = web.get(f"/quality?d1={D1}&d2={D2}&level=12&cmp=1").get_data(as_text=True)
    assert "ระดับ 1–2" in html and "เทียบช่วงเดียวกันของปีก่อน" in html and "level=12" in html
    html = web.get(f"/quality?d1={D1}&d2={D2}&level=zz").get_data(as_text=True)
    assert "61.9%" in html and "เทียบช่วงเดียวกันของปีก่อน" not in html


# ---------------------------------------------------------------- ก่อน Refer รายโรค

def test_refer_merges_levels_ranks_and_marks_slowest_step(web):
    r = q._compute(D1, D2, "all")["refer"]
    assert [(x["rank"], x["code"], x["n"]) for x in r["items"]] == [(1, "S099", 9), (2, "I64", 7), (None, None, 2)]
    stroke = r["items"][1]
    assert stroke["ok"] == 6 and stroke["steps"] == {"r1": 2.0, "r2": 10.0, "r3": 50.0, "r4": 60.0}
    assert stroke["total"] == 122.0 and stroke["slow"] == "r4" and not stroke["few"]
    assert r["items"][0]["few"] and r["items"][0]["slow"] is None          # เวลาครบ 1 ราย — ไม่ชี้ว่าช้าที่ไหน
    assert r["items"][2]["name"] == "ยังไม่ลงโรคหลัก" and r["items"][2]["total"] is None
    assert r["total"]["n"] == 18 and r["total"]["ok"] == 7


def test_refer_follows_level_filter_and_groups_the_rest(web):
    assert [x["code"] for x in q._compute(D1, D2, "all", "12")["refer"]["items"]] == ["I64"]
    r = q._refer([_ref(1, f"A{i:02d}", 20 - i, 0, 0, 0, 0, 0) for i in range(12)])
    assert len(r["items"]) == 11 and r["items"][-1]["name"] == "อื่น ๆ (2 โรค)" and r["items"][-1]["n"] == 19


def test_page_shows_refer_table(web, fake_db):
    html = web.get(f"/quality?d1={D1}&d2={D2}").get_data(as_text=True)
    assert "เวลาก่อน Refer แยกรายโรค" in html and "Stroke" in html and "122.0" in html


# ---------------------------------------------------------------- แนวทางลดเวลารอ

def _res(p20=90.0, p70=90.0, p30=90.0, p120=90.0, cover=95.0, doc=((1, 40, 90.0), (2, 60, 90.0)), none=0, ref=(0, None)):
    sp = lambda t, p: {"target": t, "pct": p, "n": 100, "avg": 30.0}
    ok, total = ref
    return {"policy": {"spans": {"p20": sp(20, p20), "p70": sp(70, p70), "p30": sp(30, p30), "p120": sp(120, p120)},
                       "doc": {"n": 100, "pct": 90.0}, "admit30": {"n": 0, "pct": None}},
            "policy_levels": [{"level": lv, "target": 5 * lv, "n": n, "doc": {"n": n, "pct": p}} for lv, n, p in doc]
            + ([{"level": None, "target": None, "n": none, "doc": {"n": 0, "pct": None}}] if none else []),
            "refer": {"items": [], "total": {"n": 30, "ok": ok, "total": total, "slow": "r3", "steps": {"r3": 50.0}}},
            "total": {"n": 200, "los_cover": cover}, "issues": [{"key": "no_exit", "n": 9}], "same_pct": 0}


def test_advice_only_when_below_goal_and_sorted_by_gap():
    assert q._advice(_res())["items"] == []
    items = q._advice(_res(p20=69.0, p30=50.0, cover=66.0, doc=((1, 40, 50.0), (2, 60, 40.0))))["items"]
    assert [(x["key"], x["level"]) for x in items] == [("doc12", "high"), ("p30", "high"), ("p20", "high"), ("data", "mid")]
    assert items[0]["ratio"] == 2.8 and "44.0% ของ 100 ราย" in items[0]["evidence"]          # ถ่วงน้ำหนักตามจำนวนราย


def test_advice_skips_small_groups_and_handles_refer_and_no_level():
    assert q._advice(_res(doc=((1, 5, 0.0),)))["items"] == []                                  # 5 ราย น้อยเกินไป
    assert q._advice(_res(ref=(4, 200.0)))["items"] == []
    items = q._advice(_res(ref=(10, 108.0), none=12))["items"]
    assert [(x["key"], x["level"]) for x in items] == [("nolevel", "mid"), ("refer", "mid")]


def test_page_shows_advice(web, fake_db):
    html = web.get(f"/quality?d1={D1}&d2={D2}").get_data(as_text=True)
    assert "แนวทางลดเวลารอ — สรุปจากข้อมูลช่วงนี้" in html and "ไม่ใช่เกณฑ์กระทรวง" in html and "🎯 ติดตาม" in html


def test_charts_use_the_same_numbers_as_tables(web):
    r = q.build(D1, D2, "all")
    c = q.charts(r)
    assert [[x["v"] for x in p["rows"]] for p in c["policy_levels"][1:]] == \
        [[x["spans"][k]["pct"] for x in r["policy_levels"]] for k, *_ in q.POLICY]
    assert [x["v"] for x in c["k_levels"][0]["rows"]] == [x["los"] for x in r["levels"]]
    assert [x["v"] for x in c["steps"]] == [s["avg"] for s in r["steps"]]
    assert sorted(x["v"] for x in c["issues"]) == sorted(i["n"] for i in r["issues"] if i["n"])
    for x in c["refer"]["rows"]:
        assert sum(s["w"] for s in x["segs"]) <= 101                       # แท่งไม่ล้นช่อง
    assert all(0 <= x["w"] <= 100 for p in c["policy_levels"] + c["k_levels"] for x in p["rows"] if x["w"] is not None)


def test_trend_breaks_the_line_where_a_month_has_no_value():
    p = q._trend_panel("ก", "%", [("a", 50.0, 9), ("b", 60.0, 9), ("c", None, 0), ("d", 0.0, 9), ("e", 100.0, 9)], 80)
    assert len(p["lines"]) == 2 and p["pts"][2]["y"] is None
    assert p["pts"][3]["y"] == q.CHART_Y[1] and p["pts"][4]["y"] == q.CHART_Y[0] and p["pts"][4]["last"]


def test_page_chart_view_and_toggle(web):
    table = web.get(f"/quality?d1={D1}&d2={D2}&level=12").get_data(as_text=True)
    chart = web.get(f"/quality?d1={D1}&d2={D2}&level=12&view=chart").get_data(as_text=True)
    assert 'id="q-tip"' not in table and 'class="hb' not in table
    assert 'id="q-tip"' in chart and 'class="hb' in chart and "ไม่ใช่เกณฑ์กระทรวง" in chart
    assert 'name="view" value="chart"' in chart                            # กด "ดูข้อมูล" แล้วยังอยู่มุมมองกราฟ
    on = re.search(r'class="q-view".*?</div>', chart, re.S)[0]
    assert "view=chart" in on and on.count("level=12") == 2 and on.count('aria-current="true"') == 1


def test_chart_view_without_visits_and_outside_lan(fake_db):
    c = app_mod.app.test_client()
    assert "ไม่มีผู้ป่วย ER ในช่วงที่เลือก" in c.get("/quality?view=chart").get_data(as_text=True)
    assert c.get("/quality?view=chart", **OUTSIDE).status_code == 403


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


def test_passed_needs_goal_and_enough_patients():
    assert q.passed(80.0, 5) and not q.passed(79.9, 500)
    assert not q.passed(100.0, 4) and not q.passed(None, 0)


def test_only_policy_values_that_reach_the_goal_are_green(web, monkeypatch):
    get = lambda goal, view="": (monkeypatch.setattr(q, "GOAL_PCT", goal),
                                 web.get(f"/quality?d1={D1}&d2={D2}{view}").get_data(as_text=True))[1]
    r = q.build(D1, D2, "all")
    vals = lambda x: [x["doc"], *x["spans"].values()]
    n = lambda rows, goal: sum(v["pct"] is not None and v["n"] >= q.REFER_MIN and v["pct"] >= goal for x in rows for v in vals(x))
    for goal in (50, 80):
        html = get(goal)
        assert html.count('class="q-card ok"') == n([r["policy"]], goal)
        assert html.count('<td class="ok">') == n(r["policy_levels"] + r["policy_months"], goal)
        assert get(goal, "&view=chart").count('class="hb ok"') == n(r["policy_levels"], goal)
    assert n(r["policy_levels"], 50) > n(r["policy_levels"], 80)           # ข้อมูลทดสอบมีทั้งผ่านและไม่ผ่าน
