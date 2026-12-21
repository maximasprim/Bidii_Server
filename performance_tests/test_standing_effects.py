"""The warning / celebration visuals are an HR / admin setting; staff only receive the on/off value."""

from performance_tests.org import build_world

BASE = "/api/admin/performance"


def test_effects_are_on_by_default_and_hr_can_switch_them_off(client, db):
    w = build_world(client, db)
    me = client.get(BASE + "/me", headers=w.h["hr1"])
    assert me.status_code == 200 and me.json()["standing_effects"] is True

    cfg = client.get(BASE + "/config", headers=w.h["hr1"]).json()["config"]
    assert cfg["standing_effects"] is True
    r = client.put(BASE + "/config", json={"config": {**cfg, "standing_effects": False}}, headers=w.h["hr1"])
    assert r.status_code == 200, r.text
    assert client.get(BASE + "/me", headers=w.h["hr1"]).json()["standing_effects"] is False


def test_it_must_be_true_or_false(client, db):
    w = build_world(client, db)
    cfg = client.get(BASE + "/config", headers=w.h["hr1"]).json()["config"]
    r = client.put(BASE + "/config", json={"config": {**cfg, "standing_effects": "maybe"}}, headers=w.h["hr1"])
    assert r.status_code in (400, 422)
