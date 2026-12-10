"""Staff leaderboard: who may see it, what it shows, the filters, and that nothing private leaks."""

from datetime import date

import pytest

from app.models.performance import KpiEntry
from app.services.performance_targets import set_target
from app.services.performance_time import today_nairobi
from performance_tests.conftest import add_user, token_headers
from performance_tests.org import build_world

BASE = "/api/admin/performance/reports"
CONFIG = "/api/admin/performance/config"
YEAR = today_nairobi().year - 1
ROW_KEYS = {"rank", "name", "role_name", "unit_name", "score", "category", "achievement_pct", "is_me"}


@pytest.fixture()
def world(client, db, monkeypatch):
    w = build_world(client, db)
    # lo1 beats lo3 beats lo2; Alpha = lo1 + lo2, Beta (region South) = lo3
    for p, val in ((w.p.lo1, 120), (w.p.lo2, 60), (w.p.lo3, 100)):
        set_target(db, p, "sales", date(YEAR, 1, 1), 100, "seed target", "hr1")
        for m in (1, 2, 3):
            db.add(KpiEntry(profile_id=p.id, kpi_key="sales", month=date(YEAR, m, 1), value=val, status="verified", source="manual", entered_by_username="x"))
    db.commit()
    return w


def board(client, w, who, **params):
    params.setdefault("period", f"{YEAR}-Q1")
    return client.get(f"{BASE}/leaderboard", params=params, headers=w.h[who])


def turn_on(client, w, on=True):
    r = client.put(CONFIG, json={"config": {"show_peer_rankings": on}}, headers=w.h["admin1"])
    assert r.status_code == 200, r.text


def small_groups_ok(monkeypatch, n=2):
    monkeypatch.setattr("app.services.performance_reports.SMALL_UNIT", n)


def names(resp):
    return [r["name"] for r in resp.json()["items"]]


def test_hidden_from_staff_until_the_setting_is_on(client, world):
    for who in ("lo1", "bm1", "gm"):
        r = board(client, world, who)
        assert r.status_code == 200 and r.json() == {"enabled": False}
    turn_on(client, world)
    assert board(client, world, "lo1").json()["enabled"] is True
    turn_on(client, world, False)
    assert board(client, world, "lo1").json() == {"enabled": False}


def test_admin_hr_and_executive_always_see_it(client, world):
    for who in ("admin1", "hr1", "ceo"):
        d = board(client, world, who, role_id="all").json()
        assert d["enabled"] is True and d["total"] == 3


def test_requires_a_signed_in_user_with_the_menu(client, world):
    assert client.get(f"{BASE}/leaderboard").status_code in (401, 403)


def test_ranking_order_me_and_no_private_fields(client, world, monkeypatch):
    small_groups_ok(monkeypatch, 3)
    turn_on(client, world)
    d = board(client, world, "lo2").json()
    assert [r["name"] for r in d["items"]] == ["Officer One", "Officer Three", "Officer Two"]
    assert [r["rank"] for r in d["items"]] == [1, 2, 3]
    assert d["me"]["rank"] == 3 and d["me"]["of"] == 3
    assert [r["is_me"] for r in d["items"]] == [False, False, True]
    for r in d["items"]:
        assert set(r) == ROW_KEYS  # no kpis, status, attention, profile ids
    assert "kpis" not in d and "profile_id" not in str(d)


def test_people_on_the_same_score_share_a_place(client, db, world, monkeypatch):
    small_groups_ok(monkeypatch, 3)
    turn_on(client, world)
    for m in (1, 2, 3):
        e = db.query(KpiEntry).filter_by(profile_id=world.p.lo3.id, month=date(YEAR, m, 1)).one()
        e.value = 120
    db.commit()
    d = board(client, world, "lo2").json()
    assert [r["rank"] for r in d["items"]] == [1, 1, 3]


def test_small_group_is_not_ranked_for_staff_but_is_for_admin(client, world):
    turn_on(client, world)
    d = board(client, world, "lo1").json()  # only 3 people in the role, below the default of 4
    assert d["too_small"] is True and d["items"] == [] and d["me"] is None
    a = board(client, world, "admin1", role_id="all").json()
    assert a["too_small"] is False and len(a["items"]) == 3


def test_filters_by_branch_region_role_and_category(client, world, monkeypatch):
    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    alpha = board(client, world, "lo1", level="organisation", unit_id=world.alpha.id).json()
    assert names_of(alpha) == ["Officer One", "Officer Two"] and [r["rank"] for r in alpha["items"]] == [1, 2]
    south = board(client, world, "lo1", level="organisation", region_id=world.south.id).json()
    assert names_of(south) == ["Officer Three"]
    north = board(client, world, "lo1", level="organisation", region_id=world.north.id).json()
    assert names_of(north) == ["Officer One", "Officer Two"]
    both = board(client, world, "lo1", level="organisation", unit_id=world.alpha.id, region_id=world.south.id).json()
    assert both["items"] == []
    other_role = board(client, world, "lo1", level="organisation", role_id="not-a-role").json()
    assert other_role["items"] == [] and other_role["total"] == 0

    full = board(client, world, "lo1", level="organisation").json()
    top = full["items"][0]["category"]["key"]
    only = board(client, world, "lo1", level="organisation", category=top).json()
    assert only["items"] and all(r["category"]["key"] == top for r in only["items"])
    assert only["total"] == full["total"]  # filtering by category never re-ranks people
    assert [r["rank"] for r in only["items"]] == [r["rank"] for r in full["items"] if r["category"]["key"] == top]
    assert board(client, world, "lo1", level="organisation", category="nonsense").status_code == 422


def test_defaults_to_own_role_and_filter_options_are_offered(client, world, monkeypatch):
    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    d = board(client, world, "lo1", level="organisation").json()
    assert d["filters"]["role_id"] == world.role.id
    assert {o["name"] for o in d["options"]["units"]} == {"Alpha", "Beta"}
    assert {o["name"] for o in d["options"]["regions"]} == {"North", "South"}
    assert [c["key"] for c in d["scale"]["categories"]]
    assert board(client, world, "lo1", level="organisation", role_id="all").json()["filters"]["role_id"] == "all"


def test_people_who_left_or_are_unscored_are_not_listed(client, db, world, monkeypatch):
    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    world.p.lo2.status = "exited"
    db.commit()
    d = board(client, world, "lo1", level="organisation").json()
    assert names_of(d) == ["Officer One", "Officer Three"]  # no entries for the managers, so they are not ranked either


def test_staff_without_a_profile_is_told_so(client, db, world):
    turn_on(client, world)
    user = add_user(db, "nobody", "staff")
    db.commit()
    r = client.get(f"{BASE}/leaderboard", params={"period": f"{YEAR}-Q1"}, headers=token_headers(user))
    assert r.status_code in (403, 404)


def test_limit_keeps_the_top_rows_but_still_reports_my_position(client, world, monkeypatch):
    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    d = board(client, world, "lo2", level="organisation", limit=1).json()
    assert names_of(d) == ["Officer One"] and d["me"]["rank"] == 3 and d["total"] == 3


def test_existing_report_routes_are_unchanged(client, world):
    me = client.get(f"{BASE}/me", params={"period": f"{YEAR}-Q1"}, headers=world.h["lo1"])
    assert me.status_code == 200 and me.json()["person"]["headline"]["pct"] == 120
    assert client.get(f"{BASE}/organisation", params={"period": f"{YEAR}-Q1"}, headers=world.h["lo1"]).status_code == 404


def names_of(resp_json):
    return [r["name"] for r in resp_json["items"]]


# ---- compare-with levels and the job-role limit -------------------------------------------------------------------------


def test_levels_team_branch_region_organisation(client, world, monkeypatch):
    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    # lo1 and lo2 share a line manager and a branch (Alpha, in North); lo3 is alone in Beta (South)
    team = board(client, world, "lo1", level="team").json()
    assert names_of(team) == ["Officer One", "Officer Two"] and team["filters"]["level"] == "team" and team["me"]["rank"] == 1
    assert names_of(board(client, world, "lo1", level="branch").json()) == ["Officer One", "Officer Two"]
    assert names_of(board(client, world, "lo1", level="region").json()) == ["Officer One", "Officer Two"]
    assert names_of(board(client, world, "lo1", level="organisation").json()) == ["Officer One", "Officer Three", "Officer Two"]
    assert names_of(board(client, world, "lo3", level="team").json()) == ["Officer Three"]
    assert names_of(board(client, world, "lo3", level="region").json()) == ["Officer Three"]
    # going up changes how I rank: second in my branch, third in the organisation
    assert board(client, world, "lo2", level="branch").json()["me"] == {**board(client, world, "lo2", level="branch").json()["me"], "rank": 2, "of": 2}
    assert board(client, world, "lo2", level="organisation").json()["me"]["rank"] == 3


def test_every_level_is_listed_with_how_many_people_it_has(client, world, monkeypatch):
    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    d = board(client, world, "lo1").json()
    assert [(l["key"], l["available"], l["people"]) for l in d["levels"]] == [
        ("team", True, 2), ("branch", True, 2), ("region", True, 2), ("organisation", True, 3)]
    assert [l["label"] for l in d["levels"]] == ["My team", "My branch", "My region", "Whole organisation"]


def test_default_level_is_the_narrowest_one_with_enough_people(client, world, monkeypatch):
    turn_on(client, world)
    small_groups_ok(monkeypatch, 2)
    assert board(client, world, "lo1").json()["filters"]["level"] == "team"
    small_groups_ok(monkeypatch, 3)
    assert board(client, world, "lo1").json()["filters"]["level"] == "organisation"  # team, branch and region all have only 2
    small_groups_ok(monkeypatch, 4)
    d = board(client, world, "lo1").json()
    assert d["filters"]["level"] == "organisation" and d["too_small"] is True  # nobody is big enough: wider isn't possible


def test_levels_a_person_has_no_place_in_are_marked_unavailable(client, db, world, monkeypatch):
    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    d = board(client, world, "admin1", role_id="all").json()  # an admin has no profile: no team, branch or region of their own
    assert [l["available"] for l in d["levels"]] == [False, False, False, True] and d["filters"]["level"] == "organisation"
    nothing = board(client, world, "admin1", role_id="all", level="team").json()
    assert nothing["unavailable"] is True and nothing["items"] == []
    world.p.lo1.manager_id = None
    db.commit()
    assert board(client, world, "lo1").json()["levels"][0]["available"] is False


def test_the_job_role_limit_decides_who_is_offered_the_leaderboard(client, db, world, monkeypatch):
    from app.models.performance import PerformanceRole

    small_groups_ok(monkeypatch, 1)
    turn_on(client, world)
    other = db.query(PerformanceRole).filter(PerformanceRole.key == "branch_admin").first()
    r = client.put(CONFIG, json={"config": {"show_peer_rankings": True, "leaderboard_roles": [other.id]}}, headers=world.h["admin1"])
    assert r.status_code == 200 and r.json()["data"]["config"]["leaderboard_roles"] == [other.id]
    assert board(client, world, "lo1").json() == {"enabled": False}  # loan officers are not on the list
    for who in ("admin1", "hr1", "ceo"):
        assert board(client, world, who, role_id="all").json()["enabled"] is True
    client.put(CONFIG, json={"config": {"show_peer_rankings": True, "leaderboard_roles": [world.role.id, other.id]}}, headers=world.h["admin1"])
    assert board(client, world, "lo1").json()["enabled"] is True
    client.put(CONFIG, json={"config": {"show_peer_rankings": True, "leaderboard_roles": []}}, headers=world.h["admin1"])
    assert board(client, world, "lo1").json()["enabled"] is True  # empty list = every job role
    client.put(CONFIG, json={"config": {"show_peer_rankings": False, "leaderboard_roles": [world.role.id]}}, headers=world.h["admin1"])
    assert board(client, world, "lo1").json() == {"enabled": False}  # the main switch still wins


def test_the_role_limit_setting_is_validated(client, world):
    for bad in ("loan_officer", [1, 2], [""], ["x" * 40]):
        r = client.put(CONFIG, json={"config": {"leaderboard_roles": bad}}, headers=world.h["admin1"])
        assert r.status_code in (400, 422), bad
    r = client.put(CONFIG, json={"config": {"leaderboard_roles": ["a", "a", "b"]}}, headers=world.h["admin1"])
    assert r.status_code == 200 and r.json()["data"]["config"]["leaderboard_roles"] == ["a", "b"]
    assert client.get(CONFIG, headers=world.h["hr1"]).json()["config"]["leaderboard_roles"] == ["a", "b"]
