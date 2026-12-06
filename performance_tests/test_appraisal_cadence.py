"""
Some jobs are appraised every quarter (the default, exactly as before), some every 6 months, some once a year. The job role says which, and
that decides which appraisal is "expected" and when it counts as overdue. Starting an appraisal for any period stays possible.
"""

from datetime import date

import pytest

from app.models.performance import Appraisal, PerformanceRole
from app.services import performance_insights as ins
from app.services import performance_ops as ops
from performance_tests.org import build_org

BASE = "/api/admin/performance"
LIMIT = 30


@pytest.fixture()
def org(client, db):
    return build_org(client, db)


def finalise(db, profile, key):
    from app.services.performance_periods import parse_period

    p = parse_period(key)
    db.add(Appraisal(profile_id=profile.id, period_key=key, period_start=p.start, period_end=p.end, role_id=profile.performance_role_id,
                     role_version_id="v", status="finalised", signoff_chain=[]))
    db.commit()


def set_cadence(db, org, value):
    org.role.appraisal_cadence = value
    db.commit()


def test_nothing_changes_until_a_cadence_is_set(db, org):
    ids = [org.p.lo1.id]
    # 15 Feb 2026: last quarter (2025-Q4) ended 31 Dec, due 30 Jan, so 16 days late.
    assert ins._overdue_days(db, ids, date(2026, 2, 15), LIMIT) == {org.p.lo1.id: 16}  # noqa: SLF001
    assert ins._overdue_days(db, ids, date(2026, 1, 20), LIMIT) == {}  # noqa: SLF001  still inside the window
    finalise(db, org.p.lo1, "2025-Q4")
    assert ins._overdue_days(db, ids, date(2026, 2, 15), LIMIT) == {}  # noqa: SLF001


def test_a_yearly_job_is_not_chased_every_quarter(db, org):
    set_cadence(db, org, "year")
    ids = [org.p.lo1.id]
    assert ins._overdue_days(db, ids, date(2026, 1, 20), LIMIT) == {}  # noqa: SLF001  year just ended, still inside the 30 days
    assert ins._overdue_days(db, ids, date(2026, 2, 15), LIMIT) == {org.p.lo1.id: 16}  # noqa: SLF001  due 30 Jan, so 16 days late
    finalise(db, org.p.lo1, "2025")
    # Quarters keep ending through the year, but a yearly job has nothing more to do until the year is over.
    for day in (date(2026, 2, 15), date(2026, 5, 10), date(2026, 11, 1), date(2027, 1, 15)):
        assert ins._overdue_days(db, ids, day, LIMIT) == {}, day  # noqa: SLF001
    assert ins._overdue_days(db, ids, date(2027, 2, 10), LIMIT) == {org.p.lo1.id: 11}  # noqa: SLF001  now 2026 is missing


def test_a_half_yearly_job(db, org):
    set_cadence(db, org, "half")
    ids = [org.p.lo1.id]
    assert ins.overdue_periods(db, ids, date(2026, 4, 10), LIMIT)[org.p.lo1.id][1].key == "2025-H2"
    finalise(db, org.p.lo1, "2025-H2")
    assert ins.overdue_periods(db, ids, date(2026, 4, 10), LIMIT) == {}  # the quarter just ended does not count for this job
    assert ins.overdue_periods(db, ids, date(2026, 7, 20), LIMIT) == {}  # 2026-H1 ended 30 Jun, due 30 Jul
    assert ins.overdue_periods(db, ids, date(2026, 8, 15), LIMIT)[org.p.lo1.id][1].key == "2026-H1"


def test_a_finalised_year_appraisal_covers_the_quarters_in_it(db, org):
    finalise(db, org.p.lo1, "2025")
    assert ins._overdue_days(db, [org.p.lo1.id], date(2026, 2, 15), LIMIT) == {}  # noqa: SLF001


def test_each_person_follows_their_own_jobs_cadence(db, org):
    from app.models.performance import StaffProfile

    yearly = PerformanceRole(key="customer_service", name="Customer Service", kind="appraisal", appraisal_cadence="year")
    db.add(yearly)
    db.flush()
    cs = db.get(StaffProfile, org.p.lo2.id)
    cs.performance_role_id = yearly.id
    db.commit()
    finalise(db, cs, "2025")  # the yearly person is up to date
    late = ins.overdue_periods(db, [org.p.lo1.id, org.p.lo2.id], date(2026, 5, 10), LIMIT)
    assert set(late) == {org.p.lo1.id}  # the quarterly officer is behind, the yearly customer-service person is not
    assert late[org.p.lo1.id][1].key == "2026-Q1"


def test_reminder_wording(db, org, monkeypatch):
    def message(today):
        items = ops.due_items(db, today)
        return [i["message"] for i in items.get(org.p.lo1.admin_user_id, []) if "appraisal" in i["message"]]

    assert message(date(2026, 5, 10)) == ["Your appraisal for last quarter is overdue."]  # unchanged for the default
    set_cadence(db, org, "year")
    assert message(date(2026, 3, 1)) == ["Your annual appraisal for 2025 is overdue."]
    set_cadence(db, org, "half")
    (text,) = message(date(2026, 5, 10))
    assert text.startswith("Your appraisal for ") and "H2" in text and text.endswith("is overdue.")


def test_setting_the_cadence_over_the_api(client, db, org):
    h = org.h["admin1"]
    rid = client.post(f"{BASE}/roles", json={"name": "Customer Service", "appraisal_cadence": "year"}, headers=h).json()["data"]["id"]
    assert db.get(PerformanceRole, rid).appraisal_cadence == "year"
    listed = {r["id"]: r for r in client.get(f"{BASE}/roles", headers=h).json()["items"]}
    assert listed[rid]["appraisal_cadence"] == "year"
    assert listed[org.role.id]["appraisal_cadence"] is None  # untouched roles stay quarterly

    assert client.patch(f"{BASE}/roles/{rid}", json={"appraisal_cadence": "half"}, headers=h).status_code == 200
    assert client.patch(f"{BASE}/roles/{rid}", json={"appraisal_cadence": "monthly"}, headers=h).status_code == 422
    assert client.patch(f"{BASE}/roles/{rid}", json={"appraisal_cadence": None}, headers=h).status_code == 200
    db.expire_all()
    assert db.get(PerformanceRole, rid).appraisal_cadence is None


def test_only_those_who_may_edit_roles_can_set_it(client, db, org):
    r = client.patch(f"{BASE}/roles/{org.role.id}", json={"appraisal_cadence": "year"}, headers=org.h["lo1"])
    assert r.status_code == 403
