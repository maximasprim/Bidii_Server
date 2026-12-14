"""Campaign pictures, videos, winners and poster ideas."""

import io
import json
from datetime import date, timedelta

import pytest
from PIL import Image

from app.services import performance_ai as ai
from app.services import performance_storage as storage
from performance_tests.org import build_world
from performance_tests.test_files import FakeBucket
from performance_tests.test_survey_campaigns import C, body, mine, new, publish


@pytest.fixture()
def w(client, db):
    return build_world(client, db)


class SigningBucket(FakeBucket):
    def create_signed_url(self, path, seconds, opts=None):
        assert path in self.files, path
        return {"signedURL": f"https://x.supabase.co/storage/v1/object/sign/b/{path}?token=t&exp={seconds}"}


@pytest.fixture()
def bucket(monkeypatch):
    b = SigningBucket()
    monkeypatch.setattr(storage, "_client", lambda: b)
    return b


def png(size=(3000, 2000), mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, size, "orange" if mode == "RGB" else (255, 0, 0, 0)).save(out, "PNG")
    return out.getvalue()


MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64


def up(client, w, cid, data, who="hr1", **q):
    qs = "&".join(f"{k}={v}" for k, v in q.items())
    return client.post(f"{C}/{cid}/media?filename=x{'&' + qs if qs else ''}", content=data, headers=w.h[who])


def test_image_is_resized_stored_as_webp_with_a_thumbnail(client, w, bucket):
    cid = new(client, w)
    r = up(client, w, cid, png())
    assert r.status_code == 201, r.text
    m = r.json()
    assert m["kind"] == "image" and m["content_type"] == "image/webp"
    full = [p for p in bucket.files if not p.endswith("_t.webp")]
    thumb = [p for p in bucket.files if p.endswith("_t.webp")]
    assert len(full) == 1 and len(thumb) == 1 and thumb[0] == full[0][:-5] + "_t.webp"
    assert full[0].startswith(f"performance/campaigns/{cid}/")
    f, t = Image.open(io.BytesIO(bucket.files[full[0]])), Image.open(io.BytesIO(bucket.files[thumb[0]]))
    assert f.format == "WEBP" and max(f.size) <= 1600 and t.format == "WEBP" and max(t.size) <= 480
    got = client.get(f"{C}/{cid}/media/{m['id']}", headers=w.h["hr1"])
    assert got.status_code == 200 and got.headers["content-type"] == "image/webp" and got.headers["x-content-type-options"] == "nosniff"


def test_signed_links_for_full_and_thumb(client, w, bucket):
    cid = new(client, w)
    mid = up(client, w, cid, png()).json()["id"]
    full = client.get(f"{C}/{cid}/media/{mid}/url", headers=w.h["hr1"]).json()
    thumb = client.get(f"{C}/{cid}/media/{mid}/url?size=thumb", headers=w.h["hr1"]).json()
    assert full["external"] is False and full["expires_in"] == 3600 and "_t.webp" not in full["url"] and "_t.webp" in thumb["url"]
    assert client.get(f"{C}/{cid}/media/{mid}/url?size=huge", headers=w.h["hr1"]).status_code == 422
    vid = up(client, w, cid, MP4).json()["id"]
    assert client.get(f"{C}/{cid}/media/{vid}/url?size=thumb", headers=w.h["hr1"]).json()["url"].endswith(".mp4?token=t&exp=3600")


def test_signed_links_follow_the_same_access_rule(client, w, bucket):
    cid = new(client, w)
    mid = up(client, w, cid, png((40, 40))).json()["id"]
    assert client.get(f"{C}/{cid}/media/{mid}/url", headers=w.h["lo1"]).status_code == 404  # draft
    publish(client, w, cid)
    assert client.get(f"{C}/{cid}/media/{mid}/url", headers=w.h["lo1"]).status_code == 200
    publish(client, w, cid, "draft")
    assert client.get(f"{C}/{cid}/media/{mid}/url", headers=w.h["lo1"]).status_code == 404


def test_video_links_store_no_file(client, w, bucket):
    cid = new(client, w)
    r = client.post(f"{C}/{cid}/media-link", json={"url": "https://youtu.be/abc123", "caption": "Highlights"}, headers=w.h["hr1"])
    assert r.status_code == 201 and r.json()["kind"] == "link" and r.json()["url"] == "https://youtu.be/abc123"
    assert bucket.files == {}
    mid = r.json()["id"]
    assert client.get(f"{C}/{cid}/media/{mid}/url", headers=w.h["hr1"]).json() == {"url": "https://youtu.be/abc123", "external": True, "expires_in": None}
    assert client.get(f"{C}/{cid}", headers=w.h["hr1"]).json()["media"][0]["kind"] == "link"
    assert client.delete(f"{C}/{cid}/media/{mid}", headers=w.h["hr1"]).status_code == 200


@pytest.mark.parametrize("url", ["http://youtu.be/x", "https://evil.example/video", "javascript:alert(1)", "https://youtube.com.evil.com/x", "https://youtu.be/a b", ""])
def test_bad_video_links_are_refused(client, w, bucket, url):
    cid = new(client, w)
    assert client.post(f"{C}/{cid}/media-link", json={"url": url}, headers=w.h["hr1"]).status_code == 422


def test_video_link_needs_manage(client, w, bucket):
    cid = new(client, w)
    assert client.post(f"{C}/{cid}/media-link", json={"url": "https://youtu.be/x"}, headers=w.h["lo1"]).status_code == 403


def test_a_large_video_is_accepted_up_to_80mb(client, w, bucket):
    cid = new(client, w)
    big = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * (30 * 1024 * 1024)
    assert up(client, w, cid, big).status_code == 201


def test_photo_from_a_phone_is_much_smaller_after_processing(client, w, bucket):
    im = Image.effect_noise((2400, 1600), 40).convert("RGB")
    raw = io.BytesIO()
    im.save(raw, "JPEG", quality=92)
    cid = new(client, w)
    assert up(client, w, cid, raw.getvalue()).status_code == 201
    full = next(p for p in bucket.files if not p.endswith("_t.webp"))
    assert len(bucket.files[full]) < len(raw.getvalue())


def test_transparent_png_is_accepted(client, w, bucket):
    cid = new(client, w)
    assert up(client, w, cid, png((50, 50), "RGBA")).status_code == 201


@pytest.mark.parametrize("data,code", [(b"MZ" + b"\x00" * 200, 415), (b"GIF89a" + b"\x00" * 50, 415), (b"\xff\xd8\xff" + b"junk" * 40, 415), (b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 30, 415)])
def test_bad_files_are_refused(client, w, bucket, data, code):
    cid = new(client, w)
    assert up(client, w, cid, data).status_code == code
    assert bucket.files == {}


def test_video_is_accepted_and_limited(client, w, bucket):
    cid = new(client, w)
    assert up(client, w, cid, MP4).json()["kind"] == "video"
    assert up(client, w, cid, WEBM).status_code == 201
    r = up(client, w, cid, MP4)
    assert r.status_code == 422 and "2 videos" in r.text


def test_picture_cap(client, w, bucket):
    cid = new(client, w)
    for _ in range(10):
        assert up(client, w, cid, png((40, 40))).status_code == 201
    assert up(client, w, cid, png((40, 40))).status_code == 422


def test_only_managers_can_change_media(client, w, bucket):
    cid = new(client, w)
    assert up(client, w, cid, png((40, 40)), who="lo1").status_code == 403
    mid = up(client, w, cid, png((40, 40))).json()["id"]
    assert client.delete(f"{C}/{cid}/media/{mid}", headers=w.h["lo1"]).status_code == 403
    assert client.put(f"{C}/{cid}/media/{mid}", json={"caption": "x"}, headers=w.h["lo1"]).status_code == 403


def test_caption_and_delete_remove_the_file(client, w, bucket):
    cid = new(client, w)
    mid = up(client, w, cid, png((40, 40)), caption="Opening%20day").json()
    assert mid["caption"] == "Opening day"
    assert client.put(f"{C}/{cid}/media/{mid['id']}", json={"caption": "  Kick   off "}, headers=w.h["hr1"]).json()["caption"] == "Kick off"
    assert client.delete(f"{C}/{cid}/media/{mid['id']}", headers=w.h["hr1"]).status_code == 200
    assert bucket.files == {}


def test_staff_see_media_only_when_campaign_is_theirs_and_live(client, w, bucket):
    cid = new(client, w)
    mid = up(client, w, cid, png((40, 40))).json()["id"]
    assert client.get(f"{C}/{cid}/media/{mid}", headers=w.h["lo1"]).status_code == 404  # draft
    publish(client, w, cid)
    assert client.get(f"{C}/{cid}/media/{mid}", headers=w.h["lo1"]).status_code == 200
    item = mine(client, w, "lo1")[0]
    assert [m["id"] for m in item["media"]] == [mid]
    publish(client, w, cid, "draft")
    assert client.get(f"{C}/{cid}/media/{mid}", headers=w.h["lo1"]).status_code == 404


def test_chosen_audience_blocks_files_for_others(client, w, bucket):
    cid = new(client, w, audience={"all": False, "profile_ids": [w.p.lo1.id]})
    mid = up(client, w, cid, png((40, 40))).json()["id"]
    publish(client, w, cid)
    assert client.get(f"{C}/{cid}/media/{mid}", headers=w.h["lo1"]).status_code == 200
    assert client.get(f"{C}/{cid}/media/{mid}", headers=w.h["bm1"]).status_code == 404


def test_campaign_with_only_a_picture_can_be_published(client, w, bucket):
    cid = new(client, w, summary=None, body=None)
    r = client.post(f"{C}/{cid}/status", json={"to": "published"}, headers=w.h["hr1"])
    assert r.status_code == 422
    up(client, w, cid, png((40, 40)))
    assert client.post(f"{C}/{cid}/status", json={"to": "published"}, headers=w.h["hr1"]).status_code == 200


def test_cannot_remove_last_content_of_a_live_campaign(client, w, bucket):
    cid = new(client, w, summary=None, body=None)
    mid = up(client, w, cid, png((40, 40))).json()["id"]
    publish(client, w, cid)
    assert client.delete(f"{C}/{cid}/media/{mid}", headers=w.h["hr1"]).status_code == 422
    assert len(bucket.files) == 2  # the picture and its thumbnail


def test_deleting_a_campaign_removes_its_files(client, w, bucket):
    cid = new(client, w)
    up(client, w, cid, png((40, 40)))
    wid = client.post(f"{C}/{cid}/winners", json={"name": "Ruiru branch"}, headers=w.h["hr1"]).json()["id"]
    up(client, w, cid, png((40, 40)), winner_id=wid)
    assert len(bucket.files) == 4
    assert client.delete(f"{C}/{cid}", headers=w.h["hr1"]).status_code == 200
    assert bucket.files == {}


# ---- winners ------------------------------------------------------------------------------------------------------


def test_winners_with_photos(client, w, bucket):
    cid = new(client, w)
    r = client.post(f"{C}/{cid}/winners", json={"name": "  Ruiru   branch ", "award": "Branch of the week", "note": "Most savings accounts opened."}, headers=w.h["hr1"])
    assert r.status_code == 201 and r.json()["name"] == "Ruiru branch"
    wid = r.json()["id"]
    assert up(client, w, cid, png((60, 60)), winner_id=wid).status_code == 201
    assert up(client, w, cid, MP4, winner_id=wid).status_code == 422  # photos only
    assert up(client, w, cid, png((60, 60)), winner_id="nope").status_code == 404
    for _ in range(3):
        up(client, w, cid, png((60, 60)), winner_id=wid)
    assert up(client, w, cid, png((60, 60)), winner_id=wid).status_code == 422  # 4 max
    got = client.get(f"{C}/{cid}", headers=w.h["hr1"]).json()
    assert got["media"] == [] and len(got["winners"][0]["photos"]) == 4
    assert client.put(f"{C}/{cid}/winners/{wid}", json={"name": "Nyeri branch"}, headers=w.h["hr1"]).json()["name"] == "Nyeri branch"
    assert client.delete(f"{C}/{cid}/winners/{wid}", headers=w.h["hr1"]).status_code == 200
    assert bucket.files == {}


def test_winner_name_needed_and_staff_cannot_add(client, w, bucket):
    cid = new(client, w)
    assert client.post(f"{C}/{cid}/winners", json={"name": " "}, headers=w.h["hr1"]).status_code == 422
    assert client.post(f"{C}/{cid}/winners", json={"name": "Ruiru"}, headers=w.h["lo1"]).status_code == 403


def test_winners_stay_visible_for_a_while_after_the_end_date(client, w, bucket):
    today = date.today()
    cid = new(client, w, starts_on=(today - timedelta(days=20)).isoformat(), ends_on=(today - timedelta(days=3)).isoformat())
    publish(client, w, cid)
    assert mine(client, w, "lo1") == []  # ended, no winners
    client.post(f"{C}/{cid}/winners", json={"name": "Ruiru"}, headers=w.h["hr1"])
    assert [i["id"] for i in mine(client, w, "lo1")] == [cid]
    old = new(client, w, starts_on=(today - timedelta(days=90)).isoformat(), ends_on=(today - timedelta(days=60)).isoformat())
    publish(client, w, old)
    client.post(f"{C}/{old}/winners", json={"name": "Ruiru"}, headers=w.h["hr1"])
    assert old not in [i["id"] for i in mine(client, w, "lo1")]  # past the 30 days


# ---- poster ideas -------------------------------------------------------------------------------------------------


def test_poster_ideas_fall_back_to_rules_without_ai(client, w, monkeypatch):
    monkeypatch.setattr(ai, "complete_json", lambda s, u: (_ for _ in ()).throw(ai.AIUnavailable("none")))
    cid = new(client, w)
    r = client.post(f"{C}/{cid}/poster-ideas", headers=w.h["hr1"])
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "rules" and len(d["ideas"]) == 3 and d["note"]
    assert d["ideas"][0]["headline"] == "Savings week" and {i["layout"] for i in d["ideas"]} == {"bold", "split", "frame"}


def test_poster_ideas_from_ai_are_checked(client, w, monkeypatch):
    seen = {}

    def fake(system, user):
        seen["user"] = user
        return json.dumps({"ideas": [{"headline": "Save a little, win a lot", "tagline": "Join us <b>this week</b>", "cta": "Join in", "theme": "purple", "layout": "split"},
                                      {"headline": "x" * 200, "tagline": "", "cta": "", "theme": "pink", "layout": "weird"}, "junk", {"tagline": "no headline"}]}), "p", "m"

    monkeypatch.setattr(ai, "complete_json", fake)
    cid = new(client, w)
    d = client.post(f"{C}/{cid}/poster-ideas", headers=w.h["hr1"]).json()
    assert d["source"] == "ai" and len(d["ideas"]) == 2
    assert "<" not in d["ideas"][0]["tagline"] and d["ideas"][0]["theme"] == "purple"
    assert len(d["ideas"][1]["headline"]) <= 60 and d["ideas"][1]["theme"] == "green" and d["ideas"][1]["layout"] == "bold"
    assert "Savings week" in seen["user"]


def test_poster_ideas_with_bad_ai_answer_fall_back(client, w, monkeypatch):
    monkeypatch.setattr(ai, "complete_json", lambda s, u: ("not json", "p", "m"))
    cid = new(client, w)
    assert client.post(f"{C}/{cid}/poster-ideas", headers=w.h["hr1"]).json()["source"] == "rules"


def test_poster_ideas_need_manage(client, w):
    cid = new(client, w)
    assert client.post(f"{C}/{cid}/poster-ideas", headers=w.h["lo1"]).status_code == 403


# ---- rounds: months / periods and final winners ----------------------------------------------------------------------


def rnd(client, w, cid, label="January 2026", kind="period", who="hr1"):
    return client.post(f"{C}/{cid}/rounds", json={"label": label, "kind": kind}, headers=w.h[who])


def winner(client, w, cid, name="Ruiru branch", round_id=None):
    r = client.post(f"{C}/{cid}/winners", json={"name": name, "round_id": round_id}, headers=w.h["hr1"])
    assert r.status_code == 201, r.text
    return r.json()


def test_rounds_group_winners_and_stay_hidden_until_announced(client, w, bucket):
    cid = new(client, w)
    publish(client, w, cid)
    jan = rnd(client, w, cid).json()
    assert jan["announced"] is False and jan["kind"] == "period"
    wj = winner(client, w, cid, "Ruiru branch", jan["id"])
    assert wj["round_id"] == jan["id"]
    pid = up(client, w, cid, png((40, 40)), winner_id=wj["id"]).json()["id"]
    hr = client.get(f"{C}/{cid}", headers=w.h["hr1"]).json()
    assert hr["winners"] == [] and hr["rounds"][0]["winners"][0]["name"] == "Ruiru branch"  # HR sees the draft round
    s = mine(client, w, "lo1")[0]
    assert s["rounds"] == [] and s["winners"] == []  # staff do not
    assert client.get(f"{C}/{cid}/media/{pid}/url", headers=w.h["lo1"]).status_code == 404
    assert client.get(f"{C}/{cid}/media/{pid}", headers=w.h["lo1"]).status_code == 404
    assert client.get(f"{C}/{cid}/media/{pid}/url", headers=w.h["hr1"]).status_code == 200


def test_announcing_shows_the_round_and_rings_the_bell_once(client, db, w, bucket):
    from app.models.internal_notification import InternalNotification
    cid = new(client, w)
    publish(client, w, cid)
    jan = rnd(client, w, cid).json()
    assert client.post(f"{C}/{cid}/rounds/{jan['id']}/announce", headers=w.h["hr1"]).status_code == 422  # nobody in it yet
    wj = winner(client, w, cid, "Ruiru branch", jan["id"])
    pid = up(client, w, cid, png((40, 40)), winner_id=wj["id"]).json()["id"]
    before = db.query(InternalNotification).count()
    r = client.post(f"{C}/{cid}/rounds/{jan['id']}/announce", headers=w.h["hr1"])
    assert r.status_code == 200 and r.json()["announced"] is True and r.json()["notified"] >= 1
    assert db.query(InternalNotification).count() - before == r.json()["notified"]
    s = mine(client, w, "lo1")[0]
    assert [x["label"] for x in s["rounds"]] == ["January 2026"] and s["rounds"][0]["winners"][0]["name"] == "Ruiru branch"
    assert client.get(f"{C}/{cid}/media/{pid}/url", headers=w.h["lo1"]).status_code == 200
    again = client.post(f"{C}/{cid}/rounds/{jan['id']}/announce", headers=w.h["hr1"]).json()
    assert again["notified"] == 0
    assert client.post(f"{C}/{cid}/rounds/{jan['id']}/unannounce", headers=w.h["hr1"]).json()["announced"] is False
    assert mine(client, w, "lo1")[0]["rounds"] == []


def test_final_round_rules_and_names(client, w):
    cid = new(client, w)
    assert rnd(client, w, cid, "Final winners", "final").status_code == 201
    assert rnd(client, w, cid, "Overall", "final").status_code == 422  # one final only
    assert rnd(client, w, cid, "final WINNERS").status_code == 422  # same name
    assert rnd(client, w, cid, "x").status_code == 422
    assert rnd(client, w, cid, "February", "weird").status_code == 422
    assert rnd(client, w, cid, "February", who="lo1").status_code == 403


def test_a_winner_can_move_between_rounds_and_out(client, w):
    cid = new(client, w)
    jan, feb = rnd(client, w, cid, "January").json(), rnd(client, w, cid, "February").json()
    wj = winner(client, w, cid, "Ruiru", jan["id"])
    r = client.put(f"{C}/{cid}/winners/{wj['id']}", json={"name": "Ruiru", "round_id": feb["id"]}, headers=w.h["hr1"])
    assert r.json()["round_id"] == feb["id"]
    got = client.get(f"{C}/{cid}", headers=w.h["hr1"]).json()
    assert {x["label"]: len(x["winners"]) for x in got["rounds"]} == {"January": 0, "February": 1}
    client.put(f"{C}/{cid}/winners/{wj['id']}", json={"name": "Ruiru"}, headers=w.h["hr1"])
    got = client.get(f"{C}/{cid}", headers=w.h["hr1"]).json()
    assert [x["name"] for x in got["winners"]] == ["Ruiru"] and all(x["winners"] == [] for x in got["rounds"])
    assert client.put(f"{C}/{cid}/winners/{wj['id']}", json={"name": "Ruiru", "round_id": "nope"}, headers=w.h["hr1"]).status_code == 404


def test_rename_and_delete_round_removes_its_winners_and_files(client, w, bucket):
    cid = new(client, w)
    jan = rnd(client, w, cid, "January").json()
    wj = winner(client, w, cid, "Ruiru", jan["id"])
    up(client, w, cid, png((40, 40)), winner_id=wj["id"])
    assert len(bucket.files) == 2
    assert client.put(f"{C}/{cid}/rounds/{jan['id']}", json={"label": "Jan 2026"}, headers=w.h["hr1"]).json()["label"] == "Jan 2026"
    assert client.delete(f"{C}/{cid}/rounds/{jan['id']}", headers=w.h["hr1"]).status_code == 200
    got = client.get(f"{C}/{cid}", headers=w.h["hr1"]).json()
    assert got["rounds"] == [] and got["winners"] == [] and bucket.files == {}


def test_ended_campaign_shows_only_announced_winners(client, w):
    today = date.today()
    cid = new(client, w, starts_on=(today - timedelta(days=20)).isoformat(), ends_on=(today - timedelta(days=3)).isoformat())
    publish(client, w, cid)
    jan = rnd(client, w, cid, "January").json()
    winner(client, w, cid, "Ruiru", jan["id"])
    assert mine(client, w, "lo1") == []  # winners exist but nothing is announced
    client.post(f"{C}/{cid}/rounds/{jan['id']}/announce", headers=w.h["hr1"])
    assert [i["id"] for i in mine(client, w, "lo1")] == [cid]


def test_round_winner_cap_and_campaign_delete(client, w, bucket):
    cid = new(client, w)
    jan = rnd(client, w, cid, "January").json()
    for i in range(12):
        winner(client, w, cid, f"Winner {i}", jan["id"])
    assert client.post(f"{C}/{cid}/winners", json={"name": "One more", "round_id": jan["id"]}, headers=w.h["hr1"]).status_code == 422
    winner(client, w, cid, "Loose one")  # another group has its own allowance
    assert client.delete(f"{C}", headers=w.h["hr1"]).status_code in (404, 405)
    assert client.delete(f"{C}/{cid}", headers=w.h["hr1"]).status_code == 200


def test_rounds_can_be_reordered_and_staff_follow_that_order(client, w):
    cid = new(client, w)
    publish(client, w, cid)
    ids = {}
    for label in ("January", "February", "March"):
        r = rnd(client, w, cid, label).json()
        ids[label] = r["id"]
        winner(client, w, cid, f"{label} winner", r["id"])
        client.post(f"{C}/{cid}/rounds/{r['id']}/announce", headers=w.h["hr1"])
    fin = rnd(client, w, cid, "Final winners", "final").json()
    winner(client, w, cid, "Overall", fin["id"])
    client.post(f"{C}/{cid}/rounds/{fin['id']}/announce", headers=w.h["hr1"])

    def labels(who):
        got = (client.get(f"{C}/{cid}", headers=w.h[who]).json() if who == "hr1" else mine(client, w, who)[0])
        return [r["label"] for r in got["rounds"]]

    assert [l for l in labels("hr1") if l != "Final winners"] == ["March", "February", "January"]  # the newest round is on top
    order = [fin["id"], ids["January"], ids["February"], ids["March"]]
    assert client.put(f"{C}/{cid}/rounds/order", json={"ids": order}, headers=w.h["hr1"]).status_code == 200
    assert [l for l in labels("lo1") if l != "Final winners"] == ["January", "February", "March"]
    # stale or wrong lists, and permissions
    assert client.put(f"{C}/{cid}/rounds/order", json={"ids": order[:-1]}, headers=w.h["hr1"]).status_code == 422
    assert client.put(f"{C}/{cid}/rounds/order", json={"ids": order + [order[0]]}, headers=w.h["hr1"]).status_code == 422
    assert client.put(f"{C}/{cid}/rounds/order", json={"ids": ["nope"] * 4}, headers=w.h["hr1"]).status_code == 422
    assert client.put(f"{C}/{cid}/rounds/order", json={"ids": order}, headers=w.h["lo1"]).status_code == 403
    # a round added later goes to the top
    apr = rnd(client, w, cid, "April").json()
    assert labels("hr1")[0] == "April"
