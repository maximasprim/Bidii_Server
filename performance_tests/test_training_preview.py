"""Previewing a training file inside the page: same access rule as opening it, and it is never sent as a download."""

import pytest

from app.services import training_storage as storage
from performance_tests.org import build_world

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
B = "/api/admin/training"


class FakeBucket:
    def __init__(self):
        self.files = {}

    def upload(self, path, data, opts):
        self.files[path] = data

    def download(self, path):
        return self.files[path]

    def remove(self, paths):
        for p in paths:
            self.files.pop(p, None)

    def create_signed_url(self, path, seconds, opts=None):
        return {"signedURL": f"https://files.example/{path}"}


@pytest.fixture()
def bucket(monkeypatch):
    b = FakeBucket()
    monkeypatch.setattr(storage, "_client", lambda: b)
    return b


def test_preview_is_inline_private_and_follows_the_audience(client, db, bucket):
    w = build_world(client, db)
    r = client.post(B, data={"title": "Handbook", "category": "rules", "audience_roles": '["hr"]'}, files={"file": ("h.pdf", PDF, "application/pdf")}, headers=w.h["hr1"])
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    ok = client.get(f"{B}/{mid}/preview", headers=w.h["hr1"])
    assert ok.status_code == 200 and ok.content == PDF and ok.headers["content-type"] == "application/pdf"
    assert ok.headers["content-disposition"] == "inline" and "no-store" in ok.headers["cache-control"]
    assert client.get(f"{B}/{mid}/preview").status_code in (401, 403)
    # someone the material is not meant for cannot see it, exactly like "access"
    assert client.get(f"{B}/{mid}/access", headers=w.h["lo1"]).status_code == client.get(f"{B}/{mid}/preview", headers=w.h["lo1"]).status_code == 404


def test_a_link_has_nothing_to_preview(client, db, bucket):
    w = build_world(client, db)
    r = client.post(B, data={"title": "Policy site", "category": "rules", "kind": "link", "external_url": "https://example.com"}, headers=w.h["hr1"])
    assert r.status_code == 201, r.text
    assert client.get(f"{B}/{r.json()['id']}/preview", headers=w.h["hr1"]).status_code == 404
