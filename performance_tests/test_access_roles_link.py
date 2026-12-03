"""
Custom dashboard roles x the Staff Performance module: a job role can name a default access role for new logins, a custom role
can be given Staff Performance permissions (or copy another role's), and the two role systems stay separate.
"""

from app.models.performance import PerformancePermissionGrant, PerformanceRole, StaffProfile
from app.models.admin_user import AdminUser
from app.services import performance_permissions as perm
from performance_tests.conftest import add_user, token_headers

RP = "/api/admin/role-permissions"
PERF = "/api/admin/performance"


def _admin(client, db):
    return token_headers(add_user(db, "admin1", "admin"))


def _access_role(client, h, **body):
    body.setdefault("label", "Customer Service")
    r = client.post(RP, json=body, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["data"]["role"]


def _job_role(client, h, name="Customer Service Officer", **extra):
    r = client.post(f"{PERF}/roles", json={"name": name, **extra}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["data"]["id"] if "data" in r.json() else r.json()["id"]


def _new_login(client, h, **body):
    body = {"username": "grace", "password": "longenough123", **body}
    return client.post("/api/admin/users", json=body, headers=h)


def test_job_role_can_name_a_default_access_role(client, db):
    h = _admin(client, db)
    key = _access_role(client, h)
    r = client.post(f"{PERF}/roles", json={"name": "Customer Service Officer", "default_access_role": key}, headers=h)
    assert r.status_code == 201, r.text
    listing = client.get(f"{PERF}/roles", headers=h).json()
    row = next(x for x in (listing.get("items") or listing["roles"]) if x["name"] == "Customer Service Officer")
    assert row["default_access_role"] == key and row["default_access_role_label"] == "Customer Service"


def test_default_access_role_must_exist_and_never_be_admin(client, db):
    h = _admin(client, db)
    for bad in ("admin", "no_such_role"):
        r = client.post(f"{PERF}/roles", json={"name": "Some Job", "default_access_role": bad}, headers=h)
        assert r.status_code == 422, (bad, r.text)
    rid = _job_role(client, h, "Another Job")
    assert client.patch(f"{PERF}/roles/{rid}", json={"default_access_role": "admin"}, headers=h).status_code == 422
    key = _access_role(client, h)
    assert client.patch(f"{PERF}/roles/{rid}", json={"default_access_role": key}, headers=h).status_code == 200
    assert client.patch(f"{PERF}/roles/{rid}", json={"default_access_role": None}, headers=h).status_code == 200  # can be cleared


def test_new_login_for_a_job_role_gets_its_default_access_and_the_right_job(client, db):
    h = _admin(client, db)
    key = _access_role(client, h, allowed_menus=["/admin/contacts"])
    rid = _job_role(client, h, default_access_role=key)
    r = _new_login(client, h, full_name="Grace Wanjiru", performance_role_id=rid)
    assert r.status_code == 201, r.text
    assert r.json()["data"]["role"] == key  # no role typed: the job role's default was used
    user = db.query(AdminUser).filter_by(username="grace").one()
    profile = db.query(StaffProfile).filter_by(admin_user_id=user.id).one()
    assert profile.performance_role_id == rid  # starts as Customer Service Officer, not "General staff"

    users = client.get("/api/admin/users", headers=h).json()["items"]
    row = next(u for u in users if u["username"] == "grace")
    assert row["role_label"] == "Customer Service" and row["job_role_name"] == "Customer Service Officer"
    assert row["suggested_role"] == key


def test_explicit_role_wins_and_missing_default_is_an_error_not_admin(client, db):
    h = _admin(client, db)
    key = _access_role(client, h)
    with_default = _job_role(client, h, "With Default", default_access_role=key)
    without = _job_role(client, h, "Without Default")

    r = _new_login(client, h, username="agnes1", performance_role_id=with_default, role="hr")
    assert r.status_code == 201 and r.json()["data"]["role"] == "hr"  # what you pick beats the suggestion

    r = _new_login(client, h, username="agnes2", performance_role_id=without)
    assert r.status_code == 422 and "default access role" in r.json()["detail"]
    assert db.query(AdminUser).filter_by(username="agnes2").count() == 0  # nothing half-created

    assert _new_login(client, h, username="agnes3", performance_role_id="nope").status_code == 404
    assert _new_login(client, h, username="agnes4").json()["data"]["role"] == "admin"  # unchanged old default


def test_copy_from_copies_performance_permissions_but_never_the_sensitive_ones(client, db):
    h = _admin(client, db)
    key = _access_role(client, h, label="HR Assistant", copy_from="hr")
    granted = {g.capability for g in db.query(PerformancePermissionGrant).filter_by(role=key, allowed=True)}
    hr_has = perm.effective_for_role(db, "hr")
    expected = {k for k in hr_has if not perm.BY_KEY[k].sensitive}
    assert granted == expected and granted  # everything HR can do, except the sensitive ones...
    assert {k for k in hr_has if perm.BY_KEY[k].sensitive}.isdisjoint(granted)  # ...which must be granted on purpose


def test_custom_role_shows_in_the_permission_matrix_and_grants_take_effect(client, db):
    h = _admin(client, db)
    key = _access_role(client, h, allowed_menus=["/admin/performance"])
    matrix = client.get(f"{PERF}/permissions", headers=h).json()
    assert key in matrix["roles"]
    cap = next(c for c in matrix["capabilities"] if c["key"] == "staff.manage")
    assert cap["cells"][key]["allowed"] is False  # a new role starts with nothing

    user = add_user(db, "grace", key)
    uh = token_headers(user)
    assert client.get(f"{PERF}/staff/linkable-users", headers=uh).status_code == 403
    r = client.put(f"{PERF}/permissions", json={"role": key, "capability": "staff.manage", "allowed": True}, headers=h)
    assert r.status_code == 200, r.text
    assert client.get(f"{PERF}/staff/linkable-users", headers=uh).status_code == 200  # immediately

    assert client.put(f"{PERF}/permissions", json={"role": "ghost_role", "capability": "staff.manage", "allowed": True}, headers=h).status_code == 422


def test_deleting_a_custom_role_cleans_up_after_itself(client, db):
    h = _admin(client, db)
    key = _access_role(client, h, copy_from="hr")
    rid = _job_role(client, h, default_access_role=key)
    assert db.query(PerformancePermissionGrant).filter_by(role=key).count() > 0

    assert client.delete(f"{RP}/{key}", headers=h).status_code == 204
    db.expire_all()
    assert db.query(PerformancePermissionGrant).filter_by(role=key).count() == 0
    assert db.get(PerformanceRole, rid).default_access_role is None  # the job role simply loses its suggestion


def test_the_two_role_systems_stay_separate(client, db):
    h = _admin(client, db)
    key = _access_role(client, h)
    job_names = [r["name"] for r in (lambda j: j.get("items") or j["roles"])(client.get(f"{PERF}/roles", headers=h).json())]
    assert "Customer Service" not in job_names  # an access role is not a job role...
    _job_role(client, h, "Customer Service")
    catalog = [i["key"] for i in client.get(f"{RP}/roles", headers=h).json()["items"]]
    assert catalog.count(key) == 1 and "customer_service2" not in catalog  # ...and a job role is not an access role
