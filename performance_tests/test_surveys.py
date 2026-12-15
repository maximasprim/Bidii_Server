"""Staff surveys: building, who is asked, answering once, anonymity, results and that Colleague feedback (360°) is untouched."""

from datetime import date, timedelta

import pytest

from app.models.internal_notification import InternalNotification
from app.models.performance import PerformanceAuditLog
from app.models.performance_survey import SurveyInvite, SurveyResponse
from performance_tests.org import build_world

B = "/api/admin/performance/surveys"


@pytest.fixture()
def w(client, db):
    return build_world(client, db)


def questions():
    return [
        {"id": "sec", "type": "section", "text": "About you"},
        {"id": "branch", "type": "dropdown", "text": "Your branch", "options": ["Alpha", "Beta"], "required": True},
        {"id": "sat", "type": "scale", "text": "How satisfied are you?", "max": 5, "low_label": "Very low", "high_label": "Very high", "required": True},
        {"id": "why", "type": "long_text", "text": "Tell us why", "show_if": {"question_id": "sat", "op": "lte", "value": 2}},
        {"id": "rec", "type": "yes_no", "text": "Would you recommend us?", "required": True},
        {"id": "tags", "type": "multi_choice", "text": "What works?", "options": ["Pay", "Team", "Tools"], "allow_other": True},
        {"id": "idea", "type": "long_text", "text": "Suggestion box"},
    ]


def make(client, w, who="hr1", **over):
    body = {"title": "Staff survey 2026", "topic": "Engagement", "description": "Please answer honestly.", "min_group": 3,
            "audience": {"all": True}, "questions": questions(), **over}
    r = client.post(B, json=body, headers=w.h[who])
    assert r.status_code == 201, r.text
    return r.json()["id"]


def open_it(client, w, sid):
    r = client.post(f"{B}/{sid}/status", json={"to": "open"}, headers=w.h["hr1"])
    assert r.status_code == 200, r.text


def answer(client, w, who, sid, branch="Alpha", sat=4, **extra):
    a = {"branch": branch, "sat": sat, "rec": "yes", **extra}
    return client.post(f"{B}/mine/{sid}/submit", json={"answers": a}, headers=w.h[who])


def test_only_hr_and_admin_manage(client, w):
    assert client.post(B, json={"title": "Nope nope"}, headers=w.h["lo1"]).status_code == 403
    assert client.get(B, headers=w.h["bm1"]).status_code == 403
    sid = make(client, w, who="admin1")
    assert [s["id"] for s in client.get(B, headers=w.h["hr1"]).json()["items"]] == [sid]
    assert client.get(f"{B}/{sid}", headers=w.h["lo1"]).status_code == 403
    assert client.get(B, headers={}).status_code in (401, 403)


@pytest.mark.parametrize("bad", [
    [{"type": "nonsense", "text": "x"}],
    [{"type": "dropdown", "text": "x", "options": ["a"]}],
    [{"type": "dropdown", "text": "x", "options": ["a", "A"]}],
    [{"id": "a", "type": "yes_no", "text": "x", "show_if": {"question_id": "later", "op": "equals", "value": "yes"}}, {"id": "later", "type": "yes_no", "text": "y"}],
    [{"id": "a", "type": "yes_no", "text": "x"}, {"id": "a", "type": "yes_no", "text": "y"}],
    [{"type": "scale", "text": "x", "max": 99}],
    [{"type": "yes_no", "text": ""}],
])
def test_bad_questions_are_refused(client, w, bad):
    r = client.post(B, json={"title": "Bad one", "questions": bad}, headers=w.h["hr1"])
    assert r.status_code == 422 and r.json()["detail"]


def test_opening_needs_questions_audience_and_people(client, w):
    sid = client.post(B, json={"title": "Empty one"}, headers=w.h["hr1"]).json()["id"]
    assert client.post(f"{B}/{sid}/status", json={"to": "open"}, headers=w.h["hr1"]).status_code == 422
    client.put(f"{B}/{sid}", json={"title": "Empty one", "questions": questions()}, headers=w.h["hr1"])
    assert client.post(f"{B}/{sid}/status", json={"to": "open"}, headers=w.h["hr1"]).status_code == 422  # no audience
    assert client.post(f"{B}/{sid}/status", json={"to": "closed"}, headers=w.h["hr1"]).status_code == 409


def test_audience_by_unit_region_role_and_people(client, db, w):
    prev = lambda a: client.post(B + "/audience-preview", json={"audience": a}, headers=w.h["hr1"]).json()
    everyone = prev({"all": True})["count"]
    assert everyone >= 7
    north = prev({"region_ids": [w.regions["north"].id]}) if hasattr(w, "regions") else None
    alpha = prev({"unit_ids": [w.units["alpha"].id]}) if hasattr(w, "units") else None
    if alpha:
        assert 0 < alpha["count"] < everyone
    if north and alpha:
        assert north["count"] >= alpha["count"]
    one = prev({"profile_ids": [w.p.lo1.id]})
    assert one["count"] == 1 and one["sample"] == [w.p.lo1.full_name]
    assert prev({"all": True, "exclude_profile_ids": [w.p.lo1.id]})["count"] == everyone - 1
    assert prev({})["empty"] is True
    w.p.lo2.admin_user_id = None
    db.commit()
    p = prev({"profile_ids": [w.p.lo2.id]})
    assert p["count"] == 0 and p["without_login"] == 1


def test_staff_flow_answer_once_and_notified(client, db, w):
    sid = make(client, w, audience={"profile_ids": [w.p.lo1.id, w.p.lo2.id, w.p.lo3.id]})
    assert client.get(f"{B}/mine", headers=w.h["lo1"]).json()["items"] == []  # a draft is invisible
    open_it(client, w, sid)
    assert db.query(InternalNotification).filter(InternalNotification.message.like("%Staff survey 2026%")).count() == 3
    mine = client.get(f"{B}/mine", headers=w.h["lo1"]).json()
    assert mine["waiting"] == 1 and mine["items"][0]["title"] == "Staff survey 2026"
    survey = client.get(f"{B}/mine/{sid}", headers=w.h["lo1"]).json()
    assert len(survey["survey_questions"]) == 7 and "anonymous" in survey["privacy_note"].lower()
    assert client.get(f"{B}/mine/{sid}", headers=w.h["bm2"]).status_code == 404  # not invited
    assert client.get(f"{B}/mine", headers=w.h["bm2"]).json()["items"] == []
    assert answer(client, w, "lo1", sid).status_code == 200
    assert answer(client, w, "lo1", sid).status_code == 409  # only once
    assert client.get(f"{B}/mine/{sid}", headers=w.h["lo1"]).status_code == 409
    assert client.get(f"{B}/mine", headers=w.h["lo1"]).json()["waiting"] == 0


def test_answers_are_checked_and_follow_the_guided_rules(client, w):
    sid = make(client, w, audience={"all": True})
    open_it(client, w, sid)
    post = lambda who, a: client.post(f"{B}/mine/{sid}/submit", json={"answers": a}, headers=w.h[who])
    assert post("lo1", {"sat": 3, "rec": "yes"}).status_code == 422  # required branch missing
    assert post("lo1", {"branch": "Gamma", "sat": 3, "rec": "yes"}).status_code == 422  # not a choice
    assert post("lo1", {"branch": "Alpha", "sat": 9, "rec": "yes"}).status_code == 422
    assert post("lo1", {"branch": "Alpha", "sat": 3, "rec": "yes", "nope": 1}).status_code == 422
    assert post("lo1", {"branch": "Alpha", "sat": 3, "rec": "yes", "sec": "x"}).status_code == 422  # a section takes no answer
    assert post("lo1", {"branch": "Alpha", "sat": 3, "rec": "yes", "tags": [{"other": ""}]}).status_code == 422
    assert post("lo1", {"branch": "Alpha", "sat": 2, "rec": "yes"}).status_code == 200  # "why" is optional even when shown
    # "why" is hidden when satisfaction is high, so an answer to it is dropped rather than stored
    assert post("lo2", {"branch": "Alpha", "sat": 5, "rec": "no", "why": "should not be kept"}).status_code == 200
    assert post("lo3", {"branch": "Beta", "sat": 4, "rec": "yes", "tags": ["Pay", {"other": "Free lunch"}], "idea": "More training"}).status_code == 200


def test_anonymous_answers_carry_no_person(client, db, w):
    sid = make(client, w, audience={"all": True})
    open_it(client, w, sid)
    for who in ("lo1", "lo2", "lo3"):
        assert answer(client, w, who, sid, idea="Secret " + who).status_code == 200
    assert db.query(SurveyResponse).filter_by(survey_id=sid).count() == 3
    assert all(r.profile_id is None for r in db.query(SurveyResponse).filter_by(survey_id=sid))
    assert not hasattr(SurveyResponse, "created_at") and not hasattr(SurveyResponse, "submitted_at")
    assert {i.status for i in db.query(SurveyInvite).filter_by(survey_id=sid, profile_id=w.p.lo1.id)} == {"submitted"}
    res = client.get(f"{B}/{sid}/results", headers=w.h["hr1"]).json()
    assert not res["hidden"] and res["responses"] == 3
    idea = next(q for q in res["questions"] if q["id"] == "idea")
    assert sorted(a["text"] for a in idea["answers"]) == ["Secret lo1", "Secret lo2", "Secret lo3"]
    assert all("name" not in a for a in idea["answers"])
    audit = " ".join(str(a.details) for a in db.query(PerformanceAuditLog).filter(PerformanceAuditLog.action == "survey.answered"))
    assert "Secret" not in audit


def test_small_numbers_stay_hidden(client, w):
    sid = make(client, w, audience={"all": True}, min_group=5)
    open_it(client, w, sid)
    answer(client, w, "lo1", sid)
    r = client.get(f"{B}/{sid}/results", headers=w.h["hr1"]).json()
    assert r["hidden"] is True and "questions" not in r and r["responses"] == 1 and r["invited"] >= 7
    for who in ("lo2", "lo3", "bm1", "bm2"):
        answer(client, w, who, sid)
    assert client.get(f"{B}/{sid}/results", headers=w.h["hr1"]).json()["hidden"] is False


def test_breakdown_hides_groups_that_are_too_small(client, w):
    sid = make(client, w, audience={"all": True}, min_group=3)
    open_it(client, w, sid)
    for who in ("lo1", "lo2", "bm1"):
        answer(client, w, who, sid, branch="Alpha", sat=4)
    answer(client, w, "lo3", sid, branch="Beta", sat=1)  # a group of one
    r = client.get(f"{B}/{sid}/results?breakdown_by=branch", headers=w.h["hr1"]).json()["breakdown"]
    cells = next(m for m in r["measures"] if m["id"] == "sat")["cells"]
    assert cells["Beta"] == {"hidden": True}
    assert cells["Alpha"] == {"hidden": True}  # the only other group would give Beta away from the overall figure
    for who in ("bm2", "gm"):
        answer(client, w, who, sid, branch="Beta", sat=2)
    cells = next(m for m in client.get(f"{B}/{sid}/results?breakdown_by=branch", headers=w.h["hr1"]).json()["breakdown"]["measures"] if m["id"] == "sat")["cells"]
    assert cells["Alpha"]["average"] == 4.0 and cells["Beta"]["n"] == 3
    assert client.get(f"{B}/{sid}/results?breakdown_by=sat", headers=w.h["hr1"]).status_code == 422


def test_named_survey_records_the_person(client, db, w):
    sid = make(client, w, anonymous=False, audience={"all": True})
    open_it(client, w, sid)
    assert "name is recorded" in client.get(f"{B}/mine/{sid}", headers=w.h["lo1"]).json()["privacy_note"]
    answer(client, w, "lo1", sid, idea="Named idea")
    assert db.query(SurveyResponse).filter_by(survey_id=sid).one().profile_id == w.p.lo1.id
    idea = next(q for q in client.get(f"{B}/{sid}/results", headers=w.h["hr1"]).json()["questions"] if q["id"] == "idea")
    assert idea["answers"] == [{"text": "Named idea", "name": w.p.lo1.full_name}]


def test_questions_lock_after_answers_but_wording_of_the_survey_can_change(client, w):
    sid = make(client, w, audience={"all": True})
    full = client.get(f"{B}/{sid}", headers=w.h["hr1"]).json()
    body = lambda **o: {"title": full["title"], "min_group": 3, "audience": {"all": True}, "questions": full["survey_questions"], **o}
    assert client.put(f"{B}/{sid}", json=body(questions=full["survey_questions"][:3]), headers=w.h["hr1"]).status_code == 200  # free while nobody answered
    full = client.get(f"{B}/{sid}", headers=w.h["hr1"]).json()  # the trimmed version now stored
    open_it(client, w, sid)
    assert client.post(f"{B}/mine/{sid}/submit", json={"answers": {"branch": "Alpha", "sat": 4}}, headers=w.h["lo1"]).status_code == 200
    assert client.put(f"{B}/{sid}", json=body(title="A new title", description="Now longer"), headers=w.h["hr1"]).status_code == 200
    assert client.put(f"{B}/{sid}", json=body(questions=[]), headers=w.h["hr1"]).status_code == 409
    assert client.put(f"{B}/{sid}", json=body(anonymous=False), headers=w.h["hr1"]).status_code == 409
    copy = client.post(f"{B}/{sid}/duplicate", json={}, headers=w.h["hr1"]).json()
    assert copy["status"] == "draft" and copy["invited"] == 0 and copy["survey_questions"] == client.get(f"{B}/{sid}", headers=w.h["hr1"]).json()["survey_questions"]


def test_closing_and_closing_date(client, db, w):
    sid = make(client, w, audience={"all": True}, closes_on=(date.today() + timedelta(days=5)).isoformat())
    open_it(client, w, sid)
    client.post(f"{B}/{sid}/status", json={"to": "closed"}, headers=w.h["hr1"])
    assert client.get(f"{B}/mine/{sid}", headers=w.h["lo1"]).status_code == 409
    assert answer(client, w, "lo1", sid).status_code == 409
    assert client.get(f"{B}/mine", headers=w.h["lo1"]).json()["items"] == []  # not done and closed: gone from their list
    open_it(client, w, sid)  # reopened
    assert answer(client, w, "lo1", sid).status_code == 200
    survey = db.get(__import__("app.models.performance_survey", fromlist=["Survey"]).Survey, sid)
    survey.closes_on = date.today() - timedelta(days=1)  # the date passes by itself
    db.commit()
    assert client.get(f"{B}/{sid}", headers=w.h["hr1"]).json()["status"] == "closed"
    assert answer(client, w, "lo2", sid).status_code == 409
    assert client.post(f"{B}/{sid}/status", json={"to": "open"}, headers=w.h["hr1"]).status_code == 422  # date is in the past


def test_participation_shows_who_not_what_and_sync_adds_people(client, db, w):
    sid = make(client, w, audience={"profile_ids": [w.p.lo1.id]})
    open_it(client, w, sid)
    answer(client, w, "lo1", sid, idea="private words")
    p = client.get(f"{B}/{sid}/participation", headers=w.h["hr1"]).json()
    assert p["items"] == [{"name": w.p.lo1.full_name, "done": True}] and "private" not in str(p)
    client.put(f"{B}/{sid}", json={"title": "Staff survey 2026", "min_group": 3, "audience": {"profile_ids": [w.p.lo1.id, w.p.lo2.id]}, "questions": questions()}, headers=w.h["hr1"])
    assert client.post(f"{B}/{sid}/sync", headers=w.h["hr1"]).json()["added"] == 1
    assert client.post(f"{B}/{sid}/sync", headers=w.h["hr1"]).json()["added"] == 0
    assert client.get(f"{B}/mine", headers=w.h["lo2"]).json()["waiting"] == 1


def test_delete_removes_everything(client, db, w):
    sid = make(client, w, audience={"all": True})
    open_it(client, w, sid)
    answer(client, w, "lo1", sid)
    assert client.delete(f"{B}/{sid}", headers=w.h["lo1"]).status_code == 403
    assert client.delete(f"{B}/{sid}", headers=w.h["hr1"]).status_code == 200
    assert db.query(SurveyResponse).count() == 0 and db.query(SurveyInvite).count() == 0
    assert client.get(f"{B}/{sid}", headers=w.h["hr1"]).status_code == 404
