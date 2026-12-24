"""เวลารอพบแพทย์ — สูตรเดียวที่แดชบอร์ดและหน้า ER คุณภาพใช้ร่วมกัน"""

import er_quality
import queries

T0 = "2026-10-01 09:00:00"


def _r(**kw):
    return {"vn": "1", "t0": T0, "win": "14400", "hpi": None,
            **{f"{k}{i}": None for k, xs in queries.DOCTOR_SOURCES for i in range(len(xs))}, **kw}


def test_earliest_source_wins_including_orders_moved_to_an():
    w = queries.doctor_wait(_r(st0="1800", lab0="900", lab1="600", rx0="1200"))
    assert w == {"sec": 600, "src": {"st", "lab", "rx"}}
    assert queries.doctor_wait(_r()) == {"sec": None, "src": set()}


def test_hpi_counts_from_visit_open_and_stops_at_admit():
    w = queries.doctor_wait(_r(st0="1800", hpi="รายงานแพทย์ at 09.05"))
    assert w["sec"] == 300 and w["src"] == {"st", "hpi"}
    assert queries.doctor_wait(_r(win="1200", hpi="รายงานแพทย์ at 09.30"))["sec"] is None      # หลัง Admit


def test_hpi_after_midnight():
    assert queries.doctor_wait(_r(t0="2026-10-01 23:50:00", hpi="รายงานแพทย์ at 00.05"))["sec"] == 900


def test_dashboard_and_quality_give_the_same_wait(fake_db, monkeypatch):
    doctor = [_r(vn="1", lab1="600"), _r(vn="2", hpi="รายงานแพทย์ at 09.20"), _r(vn="3")]

    def fetch(sql, args=None):
        if "t_out" in sql:
            return [{"vn": v, "ym": "2026-10", "lvl": 2, "adm": 0, "res": None, "t_out": None} for v in "123"]
        if "t_s5" in sql:
            return doctor
        return [{"vn": v, "lvl": 2, "dch": 1, "elig": 1, "rv": 0, "ct": "non"} for v in "123"]
    monkeypatch.setattr(queries, "fetch", fetch)
    monkeypatch.setattr(er_quality, "fetch", fetch)
    dash = queries._kpi_raw("2026-10-01", "2026-10-31", "all")
    qual = er_quality._policy(er_quality._fetch_policy("2026-10-01", "2026-10-31", "all"))["spans"]["p20"]
    assert (dash["d2d_n"], dash["d2d"], dash["d2d_hpi"]) == (2, 15.0, 1)
    assert (qual["n"], qual["avg"], qual["pct"]) == (2, 15.0, 100.0)
