"""AI Advisor: it only ever knows what the person could already open, names never reach the provider, chats are private."""

import json

import pytest

from app.services import advisor
from performance_tests.org import build_world

CHAT = "/api/admin/advisor/chat"


class FakeProvider:
    """Plays a script of JSON replies and records every prompt it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.prompts = []

    def _complete_json(self, *, system_prompt, user_prompt, model, timeout_seconds):
        self.prompts.append(user_prompt)
        return json.dumps(self.script.pop(0))


@pytest.fixture
def fake(monkeypatch):
    holder = {}

    def install(script):
        p = FakeProvider(script)
        holder["p"] = p
        monkeypatch.setattr(advisor, "is_available", lambda: True)
        monkeypatch.setattr(advisor, "provider_name", lambda: "openai")
        monkeypatch.setattr(advisor, "get_provider", lambda name: p)
        monkeypatch.setattr(advisor, "default_model_for", lambda name: "m")
        return p

    return install


def test_it_is_off_by_default(client, db):
    w = build_world(client, db)
    assert client.get("/api/admin/advisor/status", headers=w.h["lo1"]).json() == {"enabled": False}
    assert client.post(CHAT, headers=w.h["lo1"], json={"message": "hi"}).status_code == 503


def test_anonymous_is_refused(client):
    assert client.post(CHAT, json={"message": "hi"}).status_code in (401, 403)


def test_a_lookup_then_an_answer_is_saved_as_a_conversation(client, db, fake):
    w = build_world(client, db)
    p = fake([{"tool": "my_access", "args": {}}, {"answer": "You can open My Performance."}])
    r = client.post(CHAT, headers=w.h["lo1"], json={"message": "Where do I see my score?"})
    assert r.status_code == 200 and r.json()["reply"] == "You can open My Performance."
    assert "My Performance" in p.prompts[1]  # the lookup result reached the model
    cid = r.json()["conversation_id"]
    d = client.get(f"/api/admin/advisor/conversations/{cid}", headers=w.h["lo1"]).json()
    assert [m["role"] for m in d["messages"]] == ["user", "assistant"]
    assert client.get("/api/admin/advisor/conversations", headers=w.h["lo1"]).json()["items"][0]["id"] == cid


def test_staff_names_never_reach_the_provider_but_the_reply_shows_them(client, db, fake):
    w = build_world(client, db)
    p = fake([{"tool": "my_team_performance", "args": {}}, {"answer": "PERSON_1 needs a target set."}])
    r = client.post(CHAT, headers=w.h["bm1"], json={"message": "How is my team doing?"})
    assert r.status_code == 200
    sent = "".join(p.prompts)
    assert "Officer One" not in sent and "Officer Two" not in sent and "Branch Manager" not in sent  # no staff name in anything sent out
    assert "PERSON_1" in p.prompts[1]
    assert "PERSON_" not in r.json()["reply"] and r.json()["reply"].startswith("Officer")  # restored for the person
    # and the next turn still sends only codes
    p.script += [{"answer": "ok"}]
    client.post(CHAT, headers=w.h["bm1"], json={"conversation_id": r.json()["conversation_id"], "message": "And Officer One?"})
    assert "Officer One" not in p.prompts[-1] and "PERSON_1" in p.prompts[-1]


def test_a_login_without_the_menu_is_refused_the_lookup(client, db, fake):
    w = build_world(client, db)
    p = fake([{"tool": "overview_figures", "args": {}}, {"answer": "That isn't available to you."}])
    # the staff-performance-only login has no Overview menu
    client.post(CHAT, headers=w.h["ceo"], json={"message": "Show me the loan figures"})
    assert "not_available" in p.prompts[1] and "total_loan_applications" not in p.prompts[1]


def test_an_unknown_lookup_is_not_run(client, db, fake):
    w = build_world(client, db)
    p = fake([{"tool": "delete_everything", "args": {}}, {"answer": "Sorry."}])
    client.post(CHAT, headers=w.h["lo1"], json={"message": "x"})
    assert "no lookup called" in p.prompts[1]


def test_chats_are_private(client, db, fake):
    w = build_world(client, db)
    fake([{"answer": "hello"}])
    cid = client.post(CHAT, headers=w.h["lo1"], json={"message": "hi"}).json()["conversation_id"]
    assert client.get(f"/api/admin/advisor/conversations/{cid}", headers=w.h["lo2"]).status_code == 404
    assert client.delete(f"/api/admin/advisor/conversations/{cid}", headers=w.h["lo2"]).status_code == 404
    fake([{"answer": "x"}])
    assert client.post(CHAT, headers=w.h["lo2"], json={"conversation_id": cid, "message": "hi"}).status_code == 404
    assert client.delete(f"/api/admin/advisor/conversations/{cid}", headers=w.h["lo1"]).status_code == 204
    assert client.get("/api/admin/advisor/conversations", headers=w.h["lo1"]).json()["items"] == []


def test_it_remembers_only_when_asked_and_the_person_can_clear_it(client, db, fake):
    w = build_world(client, db)
    fake([{"answer": "ok", "remember": "Prefers short answers"}])
    client.post(CHAT, headers=w.h["lo1"], json={"message": "What is a KPI?"})  # not asked to remember
    assert client.get("/api/admin/advisor/memory", headers=w.h["lo1"]).json()["items"] == []
    fake([{"answer": "ok", "remember": "Prefers short answers"}, {"answer": "ok", "remember": "My password is hunter2hunter2"}])
    client.post(CHAT, headers=w.h["lo1"], json={"message": "Please remember I like short answers"})
    items = client.get("/api/admin/advisor/memory", headers=w.h["lo1"]).json()["items"]
    assert [i["note"] for i in items] == ["Prefers short answers"]
    client.post(CHAT, headers=w.h["lo1"], json={"message": "Remember my password"})  # secrets are never kept
    assert len(client.get("/api/admin/advisor/memory", headers=w.h["lo1"]).json()["items"]) == 1
    assert client.get("/api/admin/advisor/memory", headers=w.h["lo2"]).json()["items"] == []  # someone else's notes are not mine
    assert client.delete(f"/api/admin/advisor/memory/{items[0]['id']}", headers=w.h["lo2"]).status_code == 404
    assert client.delete("/api/admin/advisor/memory", headers=w.h["lo1"]).status_code == 204
    assert client.get("/api/admin/advisor/memory", headers=w.h["lo1"]).json()["items"] == []


def test_a_provider_failure_gives_a_clean_error_and_saves_nothing(client, db, fake, monkeypatch):
    from app.services.ai_providers.base import AIProviderError

    w = build_world(client, db)
    p = fake([])

    def boom(**kw):
        raise AIProviderError("down")

    p._complete_json = boom
    r = client.post(CHAT, headers=w.h["lo1"], json={"message": "hi"})
    assert r.status_code == 502
    assert client.get("/api/admin/advisor/conversations", headers=w.h["lo1"]).json()["items"] == []
