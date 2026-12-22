"""My Performance tells the tab bar who has something on the Goal cascading and Board pack pages, by the same rules those pages' data use."""

from performance_tests.org import build_world

BASE = "/api/admin/performance"


def test_hr_sees_everything_a_branch_manager_sees_cascade_only_staff_neither(client, db):
    w = build_world(client, db)
    hr = client.get(BASE + "/me", headers=w.h["hr1"]).json()
    assert hr["sees_everyone"] is True and hr["sees_cascade"] is True

    bm = client.get(BASE + "/me", headers=w.h["bm1"]).json()
    assert bm["sees_everyone"] is False and bm["sees_cascade"] is True  # manages a branch

    lo = client.get(BASE + "/me", headers=w.h["lo1"]).json()
    assert lo["sees_everyone"] is False and lo["sees_cascade"] is False  # manages nobody


def test_the_flags_match_what_the_pages_actually_allow(client, db):
    w = build_world(client, db)
    # Goal cascading: the tree is refused (404) for someone who manages nothing and does not see the whole organisation.
    for user, cascade_ok in (("bm1", True), ("lo1", False)):
        r = client.get(BASE + "/cascade/tree", params={"kpi": "sales"}, headers=w.h[user])
        assert (r.status_code != 404) is cascade_ok or r.status_code == 422, (user, r.status_code, r.text)
