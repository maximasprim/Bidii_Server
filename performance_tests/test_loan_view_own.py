"""A custom role can be given the loan view "Only applications assigned to them"."""

from app.models.admin_user import AdminUser
from app.models.loan_application import LoanApplication
from performance_tests.conftest import add_user, token_headers
from performance_tests.org import build_world
from performance_tests.test_staff_own_scope import _loan


def _custom(client, db, w):
    r = client.post("/api/admin/role-permissions", json={"label": "Desk Staff", "loan_view": "own", "allowed_menus": ["/admin", "/admin/loan-applications"]}, headers=w.h["admin1"])
    assert r.status_code == 201, r.text
    key = r.json()["data"]["role"]
    a = add_user(db, "wendy", key)
    b = add_user(db, "xavier", key)
    return a, b, token_headers(a)


def test_own_view_shows_only_applications_assigned_to_that_person(client, db):
    w = build_world(client, db)
    me, other, h = _custom(client, db, w)
    mine = _loan(db, assigned_loan_officer_id=me.id, full_name="Mine")
    _loan(db, assigned_loan_officer_id=other.id, full_name="Theirs")
    _loan(db, full_name="Nobody")
    assert [i["id"] for i in client.get("/api/admin/loan-applications", headers=h).json()["items"]] == [mine]
    assert client.get("/api/admin/stats", headers=h).json()["total_loan_applications"] == 1


def test_an_unknown_loan_view_is_still_refused(client, db):
    w = build_world(client, db)
    r = client.post("/api/admin/role-permissions", json={"label": "Odd Role", "loan_view": "everything"}, headers=w.h["admin1"])
    assert r.status_code == 422
