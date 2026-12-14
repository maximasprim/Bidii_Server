"""Campaigns on the Surveys area: HR/admin publish, staff read."""

from datetime import date, timedelta

import pytest

from app.models.internal_notification import InternalNotification
from performance_tests.org import build_world
from performance_tests.test_surveys import B, answer, make, open_it

C = f"{B}/campaigns"


@pytest.fixture()
def w(client, db):
    return build_world(client, db)


def body(**over):
    return {"title": "Savings week", "summary": "Save a little every payday.", "body": "Line one.\nLine two.", "theme": "green", "audience": {"all": True}, **over}


def new(client, w, who="hr1", **over):
    r = client.post(C, json=body(**over), headers=w.h[who])
    assert r.status_code == 201, r.text
    return r.json()["id"]


def publish(client, w, cid, to="published"):
    r = client.post(f"{C}/{cid}/status", json={"to": to}, headers=w.h["hr1"])
    assert r.status_code == 200, r.text
    return r.json()


def mine(client, w, who):
    r = client.get(f"{C}/mine", headers=w.h[who])
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_only_hr_and_admin_manage(client, w):
    assert client.post(C, json=body(), headers=w.h["lo1"]).status_code == 403
    assert client.get(C, headers=w.h["lo1"]).status_code == 403
    cid = new(client, w, who="admin1")
    assert client.put(f"{C}/{cid}", json=body(), headers=w.h["lo1"]).status_code == 403
    assert client.post(f"{C}/{cid}/status", json={"to": "published"}, headers=w.h["lo1"]).status_code == 403
    assert client.delete(f"{C}/{cid}", headers=w.h["lo1"]).status_code == 403


@pytest.mark.parametrize("over", [
    {"title": "ab"}, {"theme": "neon"}, {"starts_on": "2026-05-10", "ends_on": "2026-05-01"},
    {"link_label": "Open", "link_url": None}, {"link_label": None, "link_url": "https://x.org"},
    {"link_label": "Go", "link_url": "javascript:alert(1)"}, {"link_label": "Go", "link_url": "//evil.example"}, {"link_label": "Go", "link_url": "http://plain.example"},
    {"survey_id": "no-such-survey"}, {"audience": {"all": False}},
])
def test_bad_campaigns_are_refused(client, w, over):
    assert client.post(C, json=body(**over), headers=w.h["hr1"]).status_code == 422


def test_good_links_are_kept(client, w):
    cid = new(client, w, link_label="Read the policy", link_url="/admin/tasks")
    cid2 = new(client, w, link_label="More", link_url="https://example.org/page")
    assert client.get(f"{C}/{cid}", headers=w.h["hr1"]).json()["link_url"] == "/admin/tasks"
    assert client.get(f"{C}/{cid2}", headers=w.h["hr1"]).json()["link_url"] == "https://example.org/page"


def test_a_draft_is_invisible_to_staff_until_published_and_can_be_taken_back(client, w):
    cid = new(client, w)
    assert mine(client, w, "lo1") == []
    out = publish(client, w, cid)
    assert out["status"] == "live"
    items = mine(client, w, "lo1")
    assert [i["title"] for i in items] == ["Savings week"] and items[0]["body"] == "Line one.\nLine two."
    publish(client, w, cid, "draft")
    assert mine(client, w, "lo1") == []


def test_publishing_needs_something_to_show(client, w):
    cid = new(client, w, summary=None, body=None)
    assert client.post(f"{C}/{cid}/status", json={"to": "published"}, headers=w.h["hr1"]).status_code == 422


def test_dates_decide_when_it_shows(client, w):
    today = date.today()
    soon = new(client, w, title="Starts soon", starts_on=(today + timedelta(days=3)).isoformat())
    old = new(client, w, title="Finished", ends_on=(today - timedelta(days=1)).isoformat())
    now = new(client, w, title="Running", starts_on=today.isoformat(), ends_on=today.isoformat())
    for cid in (soon, old, now):
        publish(client, w, cid)
    assert [i["title"] for i in mine(client, w, "lo1")] == ["Running"]
    states = {i["title"]: i["status"] for i in client.get(C, headers=w.h["hr1"]).json()["items"]}
    assert states == {"Starts soon": "scheduled", "Finished": "ended", "Running": "live"}


def test_audience_limits_who_sees_it(client, w):
    cid = new(client, w, audience={"all": False, "profile_ids": [w.p.lo1.id]})
    publish(client, w, cid)
    assert len(mine(client, w, "lo1")) == 1
    assert mine(client, w, "lo2") == []


def test_pinned_comes_first(client, w):
    a = new(client, w, title="First made")
    b = new(client, w, title="Second made", pinned=True)
    publish(client, w, a)
    publish(client, w, b)
    assert [i["title"] for i in mine(client, w, "lo1")] == ["Second made", "First made"]


def test_bell_goes_out_once(client, db, w):
    cid = new(client, w)
    before = db.query(InternalNotification).count()
    first = publish(client, w, cid)
    assert first["notified"] >= 1
    after = db.query(InternalNotification).count()
    assert after - before == first["notified"]
    publish(client, w, cid, "draft")
    again = publish(client, w, cid)
    assert again["notified"] == 0 and db.query(InternalNotification).count() == after
    quiet = new(client, w, title="Quiet one", notify=False)
    assert publish(client, w, quiet)["notified"] == 0


def test_linked_survey_shows_my_state(client, w):
    sid = make(client, w)
    cid = new(client, w, survey_id=sid)
    publish(client, w, cid)
    assert mine(client, w, "lo1")[0]["my_survey"] is None  # the survey is still a draft: nothing to take yet
    open_it(client, w, sid)
    item = mine(client, w, "lo1")[0]
    assert item["my_survey"]["state"] == "todo" and item["my_survey"]["id"] == sid and item["survey_title"]
    assert answer(client, w, "lo1", sid).status_code == 200
    assert mine(client, w, "lo1")[0]["my_survey"]["state"] == "done"
    assert mine(client, w, "lo2")[0]["my_survey"]["state"] == "todo"


def test_edit_and_delete(client, w):
    cid = new(client, w)
    publish(client, w, cid)
    r = client.put(f"{C}/{cid}", json=body(title="Savings month", summary=None, body=None), headers=w.h["hr1"])
    assert r.status_code == 422  # a live campaign can't be emptied
    r = client.put(f"{C}/{cid}", json=body(title="Savings month"), headers=w.h["hr1"])
    assert r.status_code == 200 and r.json()["title"] == "Savings month"
    assert client.delete(f"{C}/{cid}", headers=w.h["hr1"]).status_code == 200
    assert client.get(f"{C}/{cid}", headers=w.h["hr1"]).status_code == 404
    assert mine(client, w, "lo1") == []


def test_a_role_without_the_surveys_permission_cannot_read_campaigns(client, w):
    P = "/api/admin/performance/permissions"
    cid = new(client, w)
    publish(client, w, cid)
    assert client.put(P, json={"role": "loan_officer", "capability": "surveys.take", "allowed": False}, headers=w.h["admin1"]).status_code == 200
    assert client.get(f"{C}/mine", headers=w.h["lo1"]).status_code == 403
    assert len(mine(client, w, "hr1")) == 1
