"""A "Staff (own performance only)" login that is given the Overview, Loan Applications and Tasks menus sees only its OWN work in them."""

from app.models.admin_user import AdminUser
from app.models.contact import ContactMessage, ContactSubject
from app.models.loan_application import LoanApplication
from performance_tests.org import build_world


def _loan(db, **kw):
    data = dict(
        product_slug="check-off-loans", product_name="Check Off Loans", tier_id="t", tier_label="Salary Advance",
        amount=1000.0, term_value=1, term_unit="months", estimated_installment=1.0,
        full_name="Jane Wanjiku", id_number="12345678", phone="0712 345 678", email="jane@example.com",
        monthly_income="50000", location="Nairobi", county="Nairobi",
    )
    data.update(kw)
    row = LoanApplication(**data)
    db.add(row)
    db.commit()
    return row.id


def _setup(client, db):
    w = build_world(client, db)
    me = db.query(AdminUser).filter_by(username="gm").one()  # role "staff"
    other = db.query(AdminUser).filter_by(username="lo1").one()
    mine = _loan(db, assigned_loan_officer_id=me.id, full_name="Mine One", amount=500.0)
    theirs = _loan(db, assigned_loan_officer_id=other.id, full_name="Not Mine", amount=9000.0)
    unassigned = _loan(db, full_name="Nobody Yet", amount=7000.0)
    db.add(ContactMessage(name="C", email="c@example.com", phone="0700000000", subject=list(ContactSubject)[0], message="hello there"))
    db.commit()
    r = client.put("/api/admin/role-permissions/staff", json={"allowed_menus": ["/admin", "/admin/loan-applications", "/admin/tasks"]}, headers=w.h["admin1"])
    assert r.status_code == 200, r.text
    return w, mine, theirs, unassigned


def test_loan_applications_list_shows_only_the_persons_own(client, db):
    w, mine, theirs, unassigned = _setup(client, db)
    r = client.get("/api/admin/loan-applications", headers=w.h["gm"])
    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()["items"]] == [mine]


def test_overview_counts_only_their_own_and_hides_organisation_wide_figures(client, db):
    w, *_ = _setup(client, db)
    s = client.get("/api/admin/stats", headers=w.h["gm"]).json()
    assert s["total_loan_applications"] == 1 and s["total_amount_requested_all_time"] == 500.0
    assert s["total_contacts"] == 0 and s["total_career_applications"] == 0
    assert sum(p["count"] for p in s["loan_applications_by_product"]) == 1


def test_an_admin_still_sees_everything(client, db):
    w, *_ = _setup(client, db)
    assert client.get("/api/admin/stats", headers=w.h["admin1"]).json()["total_loan_applications"] == 3
    assert len(client.get("/api/admin/loan-applications", headers=w.h["admin1"]).json()["items"]) == 3


def test_they_cannot_open_the_notes_or_change_someone_elses_application(client, db):
    w, mine, theirs, _ = _setup(client, db)
    assert client.get(f"/api/admin/loan-applications/{theirs}/notes", headers=w.h["gm"]).status_code in (403, 404)
    r = client.patch(f"/api/admin/loan-applications/{theirs}", json={"status": "approved"}, headers=w.h["gm"])
    assert r.status_code in (403, 404)


def test_tasks_are_their_own(client, db):
    w, *_ = _setup(client, db)
    mine = client.post("/api/admin/tasks", json={"title": "My own task"}, headers=w.h["gm"]).json()["data"]["id"]
    client.post("/api/admin/tasks", json={"title": "Someone else's"}, headers=w.h["lo1"])
    items = client.get("/api/admin/tasks", params={"scope": "all"}, headers=w.h["gm"]).json()["items"]
    assert [i["id"] for i in items] == [mine]
