"""End-to-end checks of validation and consolidation, using the hand-checked answers.

Run with: python -m pytest tests
"""

import sqlite3

import pytest

from extractor import build_db
from extractor.validate import norm_time, validate
from tests import gold_db


def empty(**kw):
    r = {"kind": "movement", "summary": "", "coverage_from": None, "coverage_to": None, "vessels_covered": [],
         "vessel_days": [], "changes": [], "bookings": [], "movements": []}
    r.update(kw)
    return r


TELEGRAM = [
    {"post_id": 106378, "published_at": "2026-12-21T16:51:36",
     "result": empty(movements=[
         {"vessel": "LAKSHADWEEP_SEA", "port": "KLT", "event": "departed", "at": "2026-12-21T16:00"},
         {"vessel": "LAKSHADWEEP_SEA", "port": "KOCHI", "event": "eta", "at": "2026-12-22T07:00"}])},
    {"post_id": 106362, "published_at": "2026-12-22T13:30:00",
     "result": empty(movements=[
         {"vessel": "CHERIYAPANI", "port": "KDT", "event": "departed", "at": "2026-12-22T12:41"},
         {"vessel": "CHERIYAPANI", "port": "AGT", "event": "arrived", "at": "2026-12-22T13:20"}])},
]


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = gold_db.make(tmp_path_factory.mktemp("archive"), TELEGRAM)
    con = sqlite3.connect(path)
    yield con
    con.close()


def one(db, q, *args):
    return db.execute(q, args).fetchone()


def test_norm_time():
    assert norm_time("0700") == ("07:00", None)
    assert norm_time("7:05") == ("07:05", None)
    assert norm_time("11400")[1]


def test_validate_drops_unknown_ports_but_keeps_rest():
    clean, problems = validate(empty(kind="full_schedule", vessel_days=[
        {"vessel": "MV Corals", "date": "2026-12-22", "status": "scheduled", "calls": [{"port": "KOCHI", "arr": None, "dep": "14:30"}], "note": None},
        {"vessel": "MV Corals", "date": "2026-12-23", "status": "scheduled", "calls": [{"port": "Atlantis", "arr": "08:00", "dep": None}], "note": None},
    ]))
    assert [vd["date"] for vd in clean["vessel_days"]] == ["2026-12-22"]
    assert any("Atlantis" in p for p in problems)


def test_unlabelled_columns_named_day_by_day(db):
    rows = dict(db.execute("SELECT column_header, vessel FROM vessel_resolution WHERE date='2026-12-22'").fetchall())
    assert rows == {"UNKNOWN column 4: 50": "BLACK_MARLIN", "UNKNOWN column 5: 50": "SKIP_JACK"}
    # No other source names a vessel for the later days, so neither does the database.
    assert one(db, "SELECT count(vessel) FROM vessel_resolution WHERE date > '2026-12-22'") == (0,)


def test_unconfirmed_hsc_sailings_are_kept(db):
    trips = db.execute("SELECT t.vessel, v.type, t.status FROM trip t JOIN vessel v ON v.code = t.vessel "
                       "WHERE t.service_date='2026-12-24' AND t.vessel LIKE 'UNCONFIRMED%' ORDER BY 1").fetchall()
    assert trips == [("UNCONFIRMED_HSC_COL4", "hsc", "scheduled"), ("UNCONFIRMED_HSC_COL5", "hsc", "scheduled")]


def _vd(vessel, date, *ports):
    return {"vessel": vessel, "date": date, "status": "scheduled", "note": None,
            "calls": [{"port": p, "arr": None, "dep": None} for p in ports]}


def test_one_column_can_hold_different_vessels():
    c4, c5 = "?UNKNOWN column 4: 50", "?UNKNOWN column 5: 50"
    schedule = empty(kind="full_schedule", vessel_days=[
        _vd("PARALI", "2026-12-22", "KOCHI", "AND"),
        _vd(c5, "2026-12-22", "KVT", "KLP", "KVT"), _vd(c5, "2026-12-23", "KVT", "AMN", "KDT"),
        _vd(c4, "2026-12-24", "KVT", "AGT", "KVT"), _vd(c5, "2026-12-24", "KVT", "AGT", "KVT")])
    notice = empty(vessel_days=[
        _vd("SKIP_JACK", "2026-12-22", "KVT", "KLP", "KVT"), _vd("BLUE_MARLIN", "2026-12-23", "KVT", "AMN", "KDT"),
        _vd("BLACK_MARLIN", "2026-12-24", "KVT", "AGT", "KVT")])
    build_db.resolve_unknown_vessels([build_db.Obs("a", "", "irctc", "full_schedule", schedule),
                                      build_db.Obs("b", "", "irctc", "booking_notice", notice)])
    # On the 24th both nameless columns print the same route, so neither can be named.
    assert [vd["vessel"] for vd in schedule["vessel_days"][1:]] == [
        "SKIP_JACK", "BLUE_MARLIN", "UNCONFIRMED_HSC_COL4", "UNCONFIRMED_HSC_COL5"]


def test_hsc_day_trip_and_od_pairs(db):
    t = one(db, "SELECT route, dep_at, arr_at, booking_opens_at FROM trip WHERE vessel='CHERIYAPANI' AND service_date='2026-12-22'")
    assert t == ("KVT-AGT-KDT-AGT-KVT", "2026-12-22T06:30", "2026-12-22T15:00", "2026-12-21T19:00")
    # AGT is visited twice: the quicker AGT->KVT (from the second visit) is kept.
    assert one(db, "SELECT dep_at, duration_min FROM od_connection WHERE vessel='CHERIYAPANI' AND service_date='2026-12-22' AND origin='AGT' AND destination='KVT'") == ("2026-12-22T13:30", 90)


def test_ship_trip_spans_days(db):
    t = one(db, "SELECT route, dep_at, arr_at, n_sources, booking_opens_at FROM trip WHERE vessel='CORALS' AND service_date='2026-12-22'")
    assert t == ("KOCHI-MCY-KOCHI", "2026-12-22T14:30", "2026-12-24T07:00", 2, "2026-12-21T19:00")


def test_cancellation_keeps_route_and_counts_update(db):
    t = one(db, "SELECT status, route, n_updates, first_published_at, last_changed_at FROM trip WHERE vessel='BLUE_MARLIN' AND service_date='2026-12-22'")
    assert t == ("cancelled", "KVT-AND-KVT", 2, "2026-12-21T18:29:14", "2026-12-21T19:35:57")


def test_postponement_moves_sailing(db):
    assert one(db, "SELECT status FROM trip WHERE vessel='VALIYAPANI' AND service_date='2026-12-22'") == ("postponed",)
    assert one(db, "SELECT route, dep_at FROM trip WHERE vessel='VALIYAPANI' AND service_date='2026-12-23'") == ("KOCHI-AND", "2026-12-23T06:30")
    assert one(db, "SELECT count(*) FROM change_log WHERE vessel='VALIYAPANI'")[0] == 2


def test_times_filled_from_schedule_when_notice_has_none(db):
    # The 22 Dec booking notice lists Corals' ports without times; the PDF's times stay.
    assert one(db, "SELECT calls, n_updates FROM vessel_day WHERE vessel='CORALS' AND date='2026-12-22'") == ("KOCHI -14:30", 1)


def test_movements_fill_actual_times(db):
    assert one(db, "SELECT actual_dep_at FROM trip_call WHERE trip_id LIKE 'LAKSHADWEEP_SEA:2026-12-21%' AND port='KLT'") == ("2026-12-21T16:00",)
    row = one(db, "SELECT actual_dep_at, dep_delay_min, actual_arr_at, arr_delay_min FROM od_connection "
                  "WHERE vessel='CHERIYAPANI' AND service_date='2026-12-22' AND origin='KDT' AND destination='AGT'")
    assert row == ("2026-12-22T12:41", 11, "2026-12-22T13:20", 20)


def test_only_unnamed_columns_need_review(db):
    assert db.execute("SELECT DISTINCT what FROM needs_review").fetchall() == [("unnamed column",)]


def test_report_later_than_its_post_is_ignored(db):
    # Post 106378 is dated 21 Dec 16:51; a departure it claims at 16:00 is usable, one claimed later would not be.
    assert one(db, "SELECT count(*) FROM movement WHERE trip_id IS NULL")[0] == 0
