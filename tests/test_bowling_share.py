"""Shared bowling sessions: the blueprint on its own Flask app, with a temp database."""
import sqlite3

import jwt
import pytest
from flask import Flask

import bowling_share_blueprint as bs

SID = "BC8682C5-6F24-41D6-961A-C7C0C93D9BC8"
MP4 = b"\x00\x00\x00\x18ftypisom" + b"x" * 5000
SECRET = "s" * 40


def session(*clips, name="Practice"):
    return {"session": {"name": name}, "players": [], "shots": [{"id": str(i), "clip": c} for i, c in enumerate(clips)]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "DB_PATH", tmp_path / "mw.db")
    monkeypatch.setattr(bs, "SECRET_FILE", tmp_path / ".secret_key")
    monkeypatch.setattr(bs, "CLIPS_DIR", tmp_path / "bowling_shares")
    monkeypatch.setattr(bs, "MIN_FREE_BYTES", 0)
    (tmp_path / ".secret_key").write_text(SECRET)
    conn = sqlite3.connect(tmp_path / "mw.db")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
    conn.execute("INSERT INTO users VALUES (1, ?), (2, 'someone@else.com')", (bs.OWNER_EMAIL,))
    conn.commit()
    conn.close()
    app = Flask(__name__)
    app.register_blueprint(bs.bowling_share_bp)
    return app.test_client()


def auth(user=1):
    return {"Authorization": "Bearer " + jwt.encode({"sub": str(user)}, SECRET, algorithm="HS256")}


def put(client, body, sid=SID):
    return client.put(f"/bowling-share/sessions/{sid}", json=body, headers=auth())


def put_clip(client, clip, data=MP4):
    return client.put(f"/bowling-share/sessions/{SID}/clips/{clip}", data=data, headers=auth())


def publish(client):
    return client.post(f"/bowling-share/sessions/{SID}/publish", headers=auth())


def shared(client, *clips):
    r = put(client, session(*clips)).get_json()
    for c in r["missing_clips"]:
        assert put_clip(client, c).status_code == 200
    assert publish(client).status_code == 200
    return r["share"]["token"]


def test_only_the_owner_can_upload_list_or_delete(client):
    for headers, code in ((None, 401), ({"Authorization": "Bearer junk"}, 401), (auth(2), 403), (auth(9), 401)):
        for method, path in (("get", ""), ("get", f"/{SID}"), ("put", f"/{SID}"), ("delete", f"/{SID}"),
                             ("put", f"/{SID}/clips/a"), ("post", f"/{SID}/publish")):
            assert getattr(client, method)(f"/bowling-share/sessions{path}", headers=headers).status_code == code


def test_nothing_is_visible_until_every_clip_is_up_and_it_is_published(client):
    r = put(client, session("aaa", "bbb")).get_json()
    token = r["share"]["token"]
    assert r["share"]["url"].endswith(f"/bowling/#{token}") and len(token) >= 22
    assert r["missing_clips"] == ["aaa", "bbb"]
    put_clip(client, "aaa")
    assert client.get(f"/bowling-share/s/{token}").status_code == 404
    assert client.get(f"/bowling-share/s/{token}/clips/aaa.mp4").status_code == 404
    assert publish(client).status_code == 409
    put_clip(client, "bbb")
    assert publish(client).status_code == 200
    r = client.get(f"/bowling-share/s/{token}")
    assert r.status_code == 200 and r.get_json()["session"]["name"] == "Practice"
    assert "noindex" in r.headers["X-Robots-Tag"] and r.headers["Cache-Control"] == "no-store"


def test_clips_stream_in_ranges_and_download(client):
    token = shared(client, "aaa")
    url = f"/bowling-share/s/{token}/clips/aaa.mp4"
    r = client.get(url, headers={"Range": "bytes=0-1"})
    assert r.status_code == 206 and r.data == MP4[:2] and r.headers["Content-Range"] == f"bytes 0-1/{len(MP4)}"
    assert r.headers["Cache-Control"].startswith("private")
    assert client.get(url).data == MP4
    assert "attachment" in client.get(url + "?dl=1").headers["Content-Disposition"]


def test_update_keeps_the_link_and_sends_only_new_clips(client):
    token = shared(client, "aaa", "bbb")
    r = put(client, session("bbb", "ccc", name="Renamed")).get_json()
    assert r["share"]["token"] == token and r["missing_clips"] == ["ccc"]
    # Half-way through the update the old version still stands, whole.
    live = client.get(f"/bowling-share/s/{token}").get_json()
    assert live["session"]["name"] == "Practice"
    assert client.get(f"/bowling-share/s/{token}/clips/aaa.mp4").status_code == 200
    put_clip(client, "ccc")
    publish(client)
    assert client.get(f"/bowling-share/s/{token}").get_json()["session"]["name"] == "Renamed"
    assert client.get(f"/bowling-share/s/{token}/clips/aaa.mp4").status_code == 404


def test_stop_sharing_kills_the_link_and_the_clips(client):
    token = shared(client, "aaa")
    assert client.delete(f"/bowling-share/sessions/{SID}", headers=auth()).status_code == 200
    assert client.get(f"/bowling-share/s/{token}").status_code == 404
    assert client.get(f"/bowling-share/s/{token}/clips/aaa.mp4").status_code == 404
    assert not (bs.CLIPS_DIR / token).exists()
    assert shared(client, "aaa") != token   # sharing again makes a new link


def test_bad_uploads_are_refused(client):
    assert put(client, {"nope": 1}).status_code == 400
    assert put(client, session("../../evil")).status_code == 400
    assert put(client, session("aaa"), sid="..%2F..").status_code in (400, 404)
    put(client, session("aaa"))
    assert put_clip(client, "zzz").status_code == 404
    assert put_clip(client, "aaa", b"not a video, just text").status_code == 400
    assert put_clip(client, "aaa", b"").status_code == 400
    assert not list(bs.CLIPS_DIR.rglob("*.*"))


def test_unknown_tokens_are_plain_404s(client):
    shared(client, "aaa")
    for t in ("x", "A" * 22, "..", "%2e%2e"):
        assert client.get(f"/bowling-share/s/{t}").status_code == 404
