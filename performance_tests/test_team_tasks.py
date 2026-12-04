"""
The team view of the Tasks page: a manager can see (view only) the tasks of the people in their own reporting line, and - if allowed - give
them tasks. Both are off until someone ticks them in Roles & Permissions, and both stay inside the person's own team.

World (performance_tests/org.py):  gm -> bm1 -> lo1, lo2   and   gm -> bm2 -> lo3;  gm also manages region North (which holds Alpha).
"""

from app.models.admin_user import AdminUser
from app.models.task import Task
from performance_tests.org import build_world

import pytest

TASKS = "/api/admin/tasks"
PERF = "/api/admin/performance"


@pytest.fixture(autouse=True)
def no_housekeeping(monkeypatch):
    """Listing tasks normally runs a background pass that creates automatic tasks (appraisal reminders and so on) depending on the clock.
    These tests are about who can see which task, so they switch it off and only ever see the tasks they create."""
    monkeypatch.setattr("app.routers.admin_tasks.maybe_run_housekeeping", lambda db: None)


def uid(db, username):
    return db.query(AdminUser).filter_by(username=username).one().id


def add_task(client, w, db, assignee, title, **extra):
    body = {"title": title, "assigned_to_id": uid(db, assignee) if assignee else None, **extra}
    r = client.post(TASKS, json=body, headers=w.h["admin1"])
    assert r.status_code == 201, r.text
    return r.json()["data"]["id"]


def tick(client, w, role, cap, allowed=True):
    r = client.put(f"{PERF}/permissions", json={"role": role, "capability": cap, "allowed": allowed}, headers=w.h["admin1"])
    assert r.status_code == 200, r.text


def team_titles(client, w, who, **params):
    r = client.get(TASKS, params={"scope": "team", "page_size": 100, **params}, headers=w.h[who])
    assert r.status_code == 200, r.text
    return sorted(t["title"] for t in r.json()["items"])


def world_with_tasks(client, db):
    w = build_world(client, db)
    ids = {
        "lo1": add_task(client, w, db, "lo1", "lo1 task"),
        "lo2": add_task(client, w, db, "lo2", "lo2 task"),
        "lo3": add_task(client, w, db, "lo3", "lo3 task"),
        "bm1": add_task(client, w, db, "bm1", "bm1 own task"),
        "bm2": add_task(client, w, db, "bm2", "bm2 task"),
        "none": add_task(client, w, db, None, "nobody's task"),
    }
    return w, ids


# ---------------------------------------------------------------- off by default

def test_nothing_changes_until_someone_ticks_it(client, db):
    w, ids = world_with_tasks(client, db)
    for who in ("bm1", "gm", "lo1", "hr1", "ceo"):
        acc = client.get(f"{TASKS}/team-access", headers=w.h[who]).json()
        assert acc["can_view"] is False and acc["can_assign"] is False and acc["members"] == [], who
        assert client.get(TASKS, params={"scope": "team"}, headers=w.h[who]).status_code == 403
        assert client.get(f"{TASKS}/workload/team", headers=w.h[who]).status_code == 403
    assert client.get(f"{TASKS}/{ids['lo1']}", headers=w.h["bm1"]).status_code == 404  # still not theirs to see
    # their own lists are exactly what they were
    mine = client.get(TASKS, params={"scope": "all"}, headers=w.h["bm1"]).json()["items"]
    assert [t["title"] for t in mine] == ["bm1 own task"]


def test_the_new_permissions_are_in_the_matrix_and_off_everywhere(client, db):
    w = build_world(client, db)
    d = client.get(f"{PERF}/permissions", headers=w.h["admin1"]).json()
    assert "Tasks" in d["groups"]
    for key in ("tasks.view_team", "tasks.assign_team"):
        cap = next(c for c in d["capabilities"] if c["key"] == key)
        assert cap["group"] == "Tasks" and cap["menu"] == "/admin/tasks" and cap["sensitive"] is False
        assert cap["default_roles"] == ["admin"]
        lm = cap["cells"]["line_manager"]
        assert lm["locked"] is False and lm["allowed"] is False  # can be given to line managers, but isn't
        assert all(not cell["allowed"] for role, cell in cap["cells"].items() if role not in ("admin",))


# ---------------------------------------------------------------- view the team

def test_line_manager_tick_gives_each_manager_their_own_team_only(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")

    acc = client.get(f"{TASKS}/team-access", headers=w.h["bm1"]).json()
    assert acc["can_view"] is True and acc["can_assign"] is False and acc["team_size"] == 2
    assert sorted(m["username"] for m in acc["members"]) == ["lo1", "lo2"]
    assert team_titles(client, w, "bm1") == ["lo1 task", "lo2 task"]  # not lo3, not their own, not unassigned

    assert team_titles(client, w, "bm2") == ["lo3 task"]
    # the general manager sees everyone below them, but not themselves
    acc = client.get(f"{TASKS}/team-access", headers=w.h["gm"]).json()
    assert sorted(m["username"] for m in acc["members"]) == ["bm1", "bm2", "lo1", "lo2", "lo3"]
    assert team_titles(client, w, "gm") == ["bm1 own task", "bm2 task", "lo1 task", "lo2 task", "lo3 task"]


def test_someone_with_nobody_reporting_to_them_gets_nothing(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")
    acc = client.get(f"{TASKS}/team-access", headers=w.h["lo1"]).json()
    assert acc["can_view"] is False  # a line-manager tick only counts for people who manage someone
    assert client.get(TASKS, params={"scope": "team"}, headers=w.h["lo1"]).status_code == 403


def test_a_role_tick_is_still_limited_to_the_persons_own_team(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "loan_officer", "tasks.view_team")  # every loan officer login: bm1, bm2, lo1..lo3
    assert team_titles(client, w, "bm2") == ["lo3 task"]  # NOT every task in the organisation
    assert team_titles(client, w, "lo1") == []  # allowed, but nobody reports to lo1
    assert client.get(f"{TASKS}/team-access", headers=w.h["lo1"]).json()["can_view"] is True
    assert client.get(f"{TASKS}/team-access", headers=w.h["hr1"]).json()["can_view"] is False  # a different role


def test_team_filters_summary_and_assignee(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")
    client.patch(f"{TASKS}/{ids['lo2']}", json={"status": "done"}, headers=w.h["admin1"])
    assert team_titles(client, w, "bm1", status="open") == ["lo1 task"]
    assert team_titles(client, w, "bm1", assignee=uid(db, "lo2")) == ["lo2 task"]
    assert team_titles(client, w, "bm1", assignee=uid(db, "lo3")) == []  # filtering can't reach outside the team
    s = client.get(f"{TASKS}/summary", params={"scope": "team"}, headers=w.h["bm1"]).json()
    assert s["scope"] == "team" and s["tasks"]["total"] == 2 and s["tasks"]["open"] == 1
    assert client.get(f"{TASKS}/summary", params={"scope": "team"}, headers=w.h["lo1"]).status_code == 403


def test_the_existing_views_are_untouched_by_the_team_view(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")
    tick(client, w, "line_manager", "tasks.assign_team")
    for scope in ("mine", "all", "created"):
        got = client.get(TASKS, params={"scope": scope}, headers=w.h["bm1"]).json()["items"]
        assert {t["title"] for t in got} <= {"bm1 own task"}, scope  # still only their own
    assert client.get(TASKS, params={"scope": "unassigned"}, headers=w.h["bm1"]).json()["items"] == []
    assert client.get(f"{TASKS}/workload", headers=w.h["bm1"]).status_code == 403  # the admin-only table stays admin-only
    admin = client.get(f"{TASKS}/workload", headers=w.h["admin1"]).json()
    assert admin["unassigned_open_tasks"] == 1 and {p["username"] for p in admin["people"]} >= {"lo1", "lo3"}


# ---------------------------------------------------------------- view only

def test_a_team_task_can_be_opened_but_not_changed(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")

    r = client.get(f"{TASKS}/{ids['lo1']}", headers=w.h["bm1"])
    assert r.status_code == 200
    d = r.json()
    assert d["read_only"] is True and d["can_edit"] is False and d["can_delete"] is False and d["can_reassign"] is False

    assert client.patch(f"{TASKS}/{ids['lo1']}", json={"status": "done"}, headers=w.h["bm1"]).status_code == 403
    assert client.patch(f"{TASKS}/{ids['lo1']}", json={"note": "hurry up"}, headers=w.h["bm1"]).status_code == 403
    assert client.patch(f"{TASKS}/{ids['lo1']}", json={"title": "renamed"}, headers=w.h["bm1"]).status_code == 403
    assert client.delete(f"{TASKS}/{ids['lo1']}", headers=w.h["bm1"]).status_code == 403
    task = db.get(Task, ids["lo1"])
    db.refresh(task)
    assert task.status == "todo" and task.title == "lo1 task"

    # outside the team it is still "not found", exactly as before
    assert client.get(f"{TASKS}/{ids['lo3']}", headers=w.h["bm1"]).status_code == 404
    assert client.patch(f"{TASKS}/{ids['lo3']}", json={"status": "done"}, headers=w.h["bm1"]).status_code == 404
    assert client.delete(f"{TASKS}/{ids['lo3']}", headers=w.h["bm1"]).status_code == 404
    assert client.get(f"{TASKS}/{ids['none']}", headers=w.h["bm1"]).status_code == 404  # unassigned tasks stay admin-only

    # the person it belongs to still works it as before, and their own tasks are not read-only
    own = client.get(f"{TASKS}/{ids['lo1']}", headers=w.h["lo1"]).json()
    assert own["read_only"] is False
    assert client.patch(f"{TASKS}/{ids['lo1']}", json={"status": "in_progress"}, headers=w.h["lo1"]).status_code == 200


def test_an_ordinary_person_still_cannot_open_anyone_elses_task(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")
    assert client.get(f"{TASKS}/{ids['lo2']}", headers=w.h["lo1"]).status_code == 404
    assert client.patch(f"{TASKS}/{ids['lo2']}", json={"status": "done"}, headers=w.h["lo1"]).status_code == 404


# ---------------------------------------------------------------- workload

def test_team_workload_covers_only_the_team(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")
    client.patch(f"{TASKS}/{ids['lo1']}", json={"due_date": "2020-01-01"}, headers=w.h["admin1"])
    d = client.get(f"{TASKS}/workload/team", headers=w.h["bm1"]).json()
    assert d["unassigned_open_tasks"] is None  # the unassigned pool is an admin matter
    assert [p["username"] for p in d["people"]] == ["lo1", "lo2"] or [p["username"] for p in d["people"]] == ["lo2", "lo1"]
    lo1 = next(p for p in d["people"] if p["username"] == "lo1")
    assert lo1["open_tasks"] == 1 and lo1["overdue"] == 1
    assert "lo3" not in {p["username"] for p in d["people"]}


def test_deactivated_people_leave_the_pickers_but_their_open_tasks_stay_visible(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")
    db.query(AdminUser).filter_by(username="lo2").update({"is_active": False})
    db.commit()
    acc = client.get(f"{TASKS}/team-access", headers=w.h["bm1"]).json()
    assert [m["username"] for m in acc["members"]] == ["lo1"]
    assert team_titles(client, w, "bm1") == ["lo1 task", "lo2 task"]  # a leaver's open work still needs somebody to notice it


def test_an_admin_with_a_team_can_use_it_too(client, db):
    w, ids = world_with_tasks(client, db)
    acc = client.get(f"{TASKS}/team-access", headers=w.h["admin1"]).json()
    assert acc["can_view"] is True and acc["members"] == []  # admin1 has no profile, so no team
    assert team_titles(client, w, "admin1") == []  # (admins use "All tasks"; the team tab is for managers)


# ---------------------------------------------------------------- assign

def test_giving_a_task_to_your_team(client, db):
    w, ids = world_with_tasks(client, db)
    body = {"title": "Reconcile the till", "assigned_to_id": uid(db, "lo1")}
    assert client.post(TASKS, json=body, headers=w.h["bm1"]).status_code == 403  # off by default, exactly as before

    tick(client, w, "line_manager", "tasks.assign_team")
    r = client.post(TASKS, json=body, headers=w.h["bm1"])
    assert r.status_code == 201, r.text
    created = r.json()["data"]
    assert created["assigned_to_id"] == uid(db, "lo1") and created["created_by_id"] == uid(db, "bm1")

    for outsider in ("lo3", "admin1", "gm", "bm1"):  # another team, an admin, their own manager
        r = client.post(TASKS, json={"title": "x", "assigned_to_id": uid(db, outsider)}, headers=w.h["bm1"])
        if outsider == "bm1":
            assert r.status_code == 201  # themselves: always allowed
        else:
            assert r.status_code == 403, outsider
    assert client.post(TASKS, json={"title": "mine"}, headers=w.h["bm1"]).json()["data"]["assigned_to_id"] == uid(db, "bm1")

    db.query(AdminUser).filter_by(username="lo2").update({"is_active": False})
    db.commit()
    assert client.post(TASKS, json={"title": "x", "assigned_to_id": uid(db, "lo2")}, headers=w.h["bm1"]).status_code == 400

    # assigning does not give them the right to change it afterwards (they created it, so that part is as it always was)
    tid = created["id"]
    assert client.patch(f"{TASKS}/{tid}", json={"assigned_to_id": uid(db, "lo2")}, headers=w.h["bm1"]).status_code == 403  # reassign is admin-only


def test_assign_without_view_does_not_reveal_anyones_tasks(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.assign_team")
    acc = client.get(f"{TASKS}/team-access", headers=w.h["bm1"]).json()
    assert acc["can_assign"] is True and acc["can_view"] is False
    assert client.get(TASKS, params={"scope": "team"}, headers=w.h["bm1"]).status_code == 403
    assert client.get(f"{TASKS}/{ids['lo1']}", headers=w.h["bm1"]).status_code == 404


def test_turning_it_off_takes_effect_immediately(client, db):
    w, ids = world_with_tasks(client, db)
    tick(client, w, "line_manager", "tasks.view_team")
    assert team_titles(client, w, "bm1") == ["lo1 task", "lo2 task"]
    tick(client, w, "line_manager", "tasks.view_team", allowed=False)
    assert client.get(TASKS, params={"scope": "team"}, headers=w.h["bm1"]).status_code == 403
    assert client.get(f"{TASKS}/{ids['lo1']}", headers=w.h["bm1"]).status_code == 404
