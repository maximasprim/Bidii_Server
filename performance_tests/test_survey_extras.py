"""Survey add-ons: CSV export, reminders, templates, sidebar count."""

import csv
import io

import pytest

from app.models.internal_notification import InternalNotification
from app.services import email_sender
from app.services import performance_channels as ch
from performance_tests.org import build_world
from performance_tests.test_surveys import B, answer, make, open_it, questions

TPL = f"{B}/templates"


@pytest.fixture()
def w(client, db):
    return build_world(client, db)


def rows(text):
    return list(csv.reader(io.StringIO(text.lstrip("﻿"))))


def test_csv_export_matches_screen_and_hides_small_groups(client, w):
    sid = make(client, w)
    open_it(client, w, sid)
    answer(client, w, "lo1", sid)
    r = client.get(f"{B}/{sid}/results.csv", headers=w.h["hr1"])
    assert r.status_code == 409  # only one answer: still hidden, so not exportable
    for who in ("lo2", "lo3"):
        assert answer(client, w, who, sid, idea="=HYPERLINK(\"http://x\")").status_code == 200
    r = client.get(f"{B}/{sid}/results.csv?breakdown_by=branch", headers=w.h["hr1"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    data = rows(r.text)
    flat = [c for row in data for c in row]
    assert "Average" in flat and "'=HYPERLINK(\"http://x\")" in flat  # formula text is defused
    assert any(row[:1] == ["Compared by"] for row in data)
    for name in ("Officer One", "Officer Two", "Officer Three", "lo1"):  # anonymous: no person anywhere in the file
        assert name not in r.text
    assert client.get(f"{B}/{sid}/results.csv", headers=w.h["lo1"]).status_code == 403


def test_reminder_goes_to_pending_only_once_a_day(client, db, w, monkeypatch):
    sent = []
    monkeypatch.setattr(ch, "email_configured", lambda: True)
    monkeypatch.setattr(email_sender, "send_email", lambda **kw: sent.append(kw))
    sid = make(client, w)
    assert client.post(f"{B}/{sid}/remind", headers=w.h["hr1"]).status_code == 409  # not open yet
    open_it(client, w, sid)
    answer(client, w, "lo1", sid)
    before = db.query(InternalNotification).count()
    r = client.post(f"{B}/{sid}/remind", headers=w.h["hr1"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reminded"] >= 1
    assert db.query(InternalNotification).count() - before == body["reminded"]
    mine = db.query(InternalNotification).filter(InternalNotification.message.like("Reminder:%")).all()
    assert w.p.lo1.admin_user_id not in {n.recipient_admin_id for n in mine}  # already answered: not nagged
    assert all("Officer" not in n.message for n in mine)
    assert client.post(f"{B}/{sid}/remind", headers=w.h["hr1"]).status_code == 409  # once a day
    assert client.get(f"{B}/{sid}/participation", headers=w.h["hr1"]).json()["can_remind"] is False
    assert client.post(f"{B}/{sid}/remind", headers=w.h["lo1"]).status_code == 403


def test_reminder_when_everyone_answered(client, w):
    sid = make(client, w, audience={"profile_ids": [w.p.lo1.id]})
    open_it(client, w, sid)
    answer(client, w, "lo1", sid)
    assert client.post(f"{B}/{sid}/remind", headers=w.h["hr1"]).status_code == 409


def test_templates_builtin_custom_and_delete(client, w):
    items = client.get(TPL, headers=w.h["hr1"]).json()["items"]
    ids = {i["id"] for i in items}
    assert {"builtin:engagement", "builtin:pulse", "builtin:training", "builtin:suggestions"} <= ids
    assert client.get(TPL, headers=w.h["lo1"]).status_code == 403
    r = client.post(f"{B}/from-template", json={"template_id": "builtin:engagement", "title": "Staff survey 2027"}, headers=w.h["hr1"])
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["status"] == "draft" and len(s["survey_questions"]) == 15
    branch = next(q for q in s["survey_questions"] if q["id"] == "branch")
    assert "Alpha" in branch["options"] and "fill" not in branch  # real branch names went in
    assert next(q for q in s["survey_questions"] if q["id"] == "why")["show_if"]["question_id"] == "support"
    # it can be opened like any survey once an audience is chosen
    s["audience"] = {"all": True}
    put = client.put(f"{B}/{s['id']}", json={"title": s["title"], "audience": s["audience"], "questions": s["survey_questions"], "min_group": 5}, headers=w.h["hr1"])
    assert put.status_code == 200, put.text
    open_it(client, w, s["id"])
    # save as a template, use it, delete it
    sv = client.post(f"{B}/{s['id']}/save-template", json={"name": "My engagement"}, headers=w.h["hr1"])
    assert sv.status_code == 201
    tid = sv.json()["id"]
    assert any(i["id"] == tid and not i["builtin"] for i in client.get(TPL, headers=w.h["hr1"]).json()["items"])
    again = client.post(f"{B}/from-template", json={"template_id": tid, "title": "From mine"}, headers=w.h["hr1"])
    assert again.status_code == 201 and len(again.json()["survey_questions"]) == 15
    assert client.delete(f"{TPL}/{tid}", headers=w.h["hr1"]).status_code == 200
    assert client.delete(f"{TPL}/builtin:pulse", headers=w.h["hr1"]).status_code == 404
    assert client.post(f"{B}/from-template", json={"template_id": tid, "title": "Gone now"}, headers=w.h["hr1"]).status_code == 404


def test_every_builtin_template_is_valid(client, w):
    for t in client.get(TPL, headers=w.h["hr1"]).json()["items"]:
        r = client.post(f"{B}/from-template", json={"template_id": t["id"], "title": "Check " + t["name"]}, headers=w.h["hr1"])
        assert r.status_code == 201, (t["id"], r.text)


def test_waiting_count_for_badge(client, w):
    sid = make(client, w)
    assert client.get(f"{B}/mine/count", headers=w.h["lo1"]).json() == {"waiting": 0}
    open_it(client, w, sid)
    assert client.get(f"{B}/mine/count", headers=w.h["lo1"]).json() == {"waiting": 1}
    answer(client, w, "lo1", sid)
    assert client.get(f"{B}/mine/count", headers=w.h["lo1"]).json() == {"waiting": 0}


def test_builtin_template_can_be_edited_and_reset(client, w):
    one = client.get(f"{TPL}/builtin:pulse", headers=w.h["hr1"])
    assert one.status_code == 200 and one.json()["edited"] is False
    qs = one.json()["template_questions"]
    qs.append({"id": "extra", "type": "short_text", "text": "One more thing?"})
    put = client.put(f"{TPL}/builtin:pulse", json={"name": "Pulse (ours)", "description": "d", "topic": "Pulse", "intro": "Hi", "questions": qs}, headers=w.h["hr1"])
    assert put.status_code == 200, put.text
    assert put.json()["edited"] is True and put.json()["questions"] == 6
    items = client.get(TPL, headers=w.h["hr1"]).json()["items"]
    assert [i["id"] for i in items].count("builtin:pulse") == 1  # shown once, not twice
    me = next(i for i in items if i["id"] == "builtin:pulse")
    assert me["name"] == "Pulse (ours)" and me["builtin"] is True and me["edited"] is True
    made = client.post(f"{B}/from-template", json={"template_id": "builtin:pulse", "title": "Using my edit"}, headers=w.h["hr1"])
    assert len(made.json()["survey_questions"]) == 6
    assert client.put(f"{TPL}/builtin:pulse", json={"name": "Empty one", "questions": []}, headers=w.h["hr1"]).status_code == 422
    assert client.put(f"{TPL}/builtin:nope", json={"name": "Nope nope", "questions": qs}, headers=w.h["hr1"]).status_code == 404
    assert client.put(f"{TPL}/builtin:pulse", json={"name": "x", "questions": qs}, headers=w.h["lo1"]).status_code == 403
    assert client.delete(f"{TPL}/builtin:pulse", headers=w.h["hr1"]).status_code == 200  # restore the original
    back = client.get(f"{TPL}/builtin:pulse", headers=w.h["hr1"]).json()
    assert back["edited"] is False and back["questions"] == 5 and back["name"] == "Quick pulse check"


def test_editing_a_custom_template(client, w):
    sid = make(client, w)
    tid = client.post(f"{B}/{sid}/save-template", json={"name": "Mine mine"}, headers=w.h["hr1"]).json()["id"]
    got = client.get(f"{TPL}/{tid}", headers=w.h["hr1"]).json()
    assert got["builtin"] is False
    got["template_questions"].append({"id": "more", "type": "long_text", "text": "Anything else?"})
    r = client.put(f"{TPL}/{tid}", json={"name": "Mine renamed", "questions": got["template_questions"]}, headers=w.h["hr1"])
    assert r.status_code == 200 and r.json()["name"] == "Mine renamed"


def test_a_role_can_be_stopped_from_taking_surveys(client, w):
    """The "Answer staff surveys" permission: on for everyone, untick it for a role and they don't see or get surveys."""
    P = "/api/admin/performance/permissions"
    assert "surveys.take" in client.get("/api/admin/performance/permissions/me", headers=w.h["lo1"]).json()["capabilities"]
    off = client.put(P, json={"role": "loan_officer", "capability": "surveys.take", "allowed": False}, headers=w.h["admin1"])
    assert off.status_code == 200, off.text
    assert "surveys.take" not in client.get("/api/admin/performance/permissions/me", headers=w.h["lo1"]).json()["capabilities"]
    sid = make(client, w)
    # not counted in the audience, not invited, and the staff pages are closed to them
    prev = client.post(f"{B}/audience-preview", json={"audience": {"all": True}}, headers=w.h["hr1"]).json()
    assert prev["without_login"] >= 1
    assert client.get(f"{B}/{sid}/participation", headers=w.h["hr1"]).status_code == 200
    open_it(client, w, sid)
    for url in (f"{B}/mine", f"{B}/mine/count", f"{B}/mine/{sid}"):
        assert client.get(url, headers=w.h["lo1"]).status_code == 403
    assert answer(client, w, "lo1", sid).status_code == 403
    # others are unaffected
    assert client.get(f"{B}/mine/count", headers=w.h["hr1"]).status_code == 200  # another role is unaffected
    # ticking it back restores everything
    assert client.put(P, json={"role": "loan_officer", "capability": "surveys.take", "allowed": True}, headers=w.h["admin1"]).status_code == 200
    assert client.get(f"{B}/mine/count", headers=w.h["lo1"]).status_code == 200
