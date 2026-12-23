"""My colleagues: a names-and-job-titles directory for every staff login. No figures of any kind, and only the caller's own line, team and unit."""

from performance_tests.org import build_world

URL = "/api/admin/performance/colleagues"
FORBIDDEN = {"score", "target", "status", "email", "phone", "login", "username", "rating", "category", "kpi", "id", "employee_no", "pip"}


def _keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _keys(v)
    elif isinstance(o, list):
        for i in o:
            yield from _keys(i)


def test_an_officer_sees_their_line_team_and_unit_by_name_and_title_only(client, db):
    w = build_world(client, db)
    d = client.get(URL, headers=w.h["lo1"]).json()
    assert d["has_profile"] and d["me_name"] == "Officer One" and d["unit_name"]
    assert [p["name"] for p in d["reporting_line"]][:2] == ["Branch Manager One", "General Manager"]
    names = {p["name"] for p in d["my_team"]} | {p["name"] for p in d["my_unit"]}
    assert "Officer Two" in names  # same manager and same branch
    assert "Officer Three" not in names and "Branch Manager Two" not in names  # other branch: not shown
    assert not (set(_keys(d)) & FORBIDDEN), set(_keys(d)) & FORBIDDEN


def test_a_manager_sees_the_people_who_report_to_them(client, db):
    w = build_world(client, db)
    d = client.get(URL, headers=w.h["bm1"]).json()
    assert {p["name"] for p in d["my_team"] if p["relation"] == "reports_to_me"} == {"Officer One", "Officer Two"}


def test_someone_without_a_staff_profile_gets_an_empty_directory(client, db):
    w = build_world(client, db)
    d = client.get(URL, headers=w.h["hr1"]).json()
    assert d["has_profile"] is False and d["reporting_line"] == [] and d["my_team"] == [] and d["my_unit"] == []


def test_anonymous_callers_are_refused(client):
    assert client.get(URL).status_code in (401, 403)
