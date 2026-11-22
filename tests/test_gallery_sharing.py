"""Stage sharing: the real server.py routes against a temp database.

server.py imports every project blueprint; the ones not already imported are
replaced by empty stubs while it loads, so this test needs only Flask, PyJWT,
bcrypt and cryptography, and never touches data/mw.db.
"""
import datetime
import importlib
import importlib.abc
import importlib.machinery
import json
import sqlite3
import sys
import types

import pytest
from flask import Blueprint

if not hasattr(datetime, "UTC"):  # server.py needs 3.11+; lets the suite run on 3.10 too
    datetime.UTC = datetime.timezone.utc


class _StubFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Serve an empty module for any *_blueprint import nobody has loaded yet."""

    def __init__(self):
        self.created = []

    def find_spec(self, name, path=None, target=None):
        if name.endswith("_blueprint") and name not in sys.modules:
            return importlib.machinery.ModuleSpec(name, self)
        return None

    def create_module(self, spec):
        mod = types.ModuleType(spec.name)
        def _attr(attr, _n=spec.name):
            if attr.startswith("__"):
                raise AttributeError(attr)
            return Blueprint(f"stub_{_n}_{attr}", "flask")
        mod.__getattr__ = _attr
        self.created.append(spec.name)
        return mod

    def exec_module(self, module):
        pass


@pytest.fixture(scope="module")
def server():
    if "server" in sys.modules:
        return sys.modules["server"]
    finder = _StubFinder()
    sys.meta_path.insert(0, finder)
    try:
        mod = importlib.import_module("server")
    finally:
        sys.meta_path.remove(finder)
        for name in finder.created:
            sys.modules.pop(name, None)
    return mod


@pytest.fixture
def app(server, tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    for sub in ("walls", "pieces", "library"):
        (uploads / sub).mkdir(parents=True)
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "mw.db")
    monkeypatch.setattr(server, "UPLOADS_DIR", uploads)
    monkeypatch.setattr(server, "CHUNK_UPLOADS_DIR", tmp_path / "chunks")
    (tmp_path / "chunks").mkdir()
    monkeypatch.setattr(server, "GAS_WEBHOOK_URL", "")
    server.init_db()
    server.app.config["TESTING"] = True
    return server


class Client:
    def __init__(self, server, email=None, device=None):
        self.s = server
        self.c = server.app.test_client()
        self.email = email
        self.device = device
        self.user_id = None
        self.token = None
        if email:
            self.register(email)

    def register(self, email):
        r = self.c.post("/auth/register", json={"email": email, "password": "password123",
                                                  "display_name": email.split("@")[0].title()})
        assert r.status_code == 201, r.get_json()
        body = r.get_json()
        self.token, self.user_id = body["token"], body["user"]["id"]

    @property
    def headers(self):
        h = {}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if self.device:
            h["X-Device-Token"] = self.device
        return h

    def get(self, path, **kw):
        return self.c.get(path, headers=self.headers, **kw)

    def put(self, path, body):
        return self.c.put(path, json=body, headers=self.headers)

    def post(self, path, body=None, **kw):
        return self.c.post(path, json=body, headers=self.headers, **kw)

    def patch(self, path, body):
        return self.c.patch(path, json=body, headers=self.headers)

    def delete(self, path):
        return self.c.delete(path, headers=self.headers)

    def state(self):
        r = self.get("/api/state")
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    def share(self, rtype, rid, email, role="edit"):
        return self.post("/api/shares", {"type": rtype, "id": rid, "email": email, "role": role})


def raw(server, sql, args=()):
    conn = sqlite3.connect(str(server.DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


@pytest.fixture
def space(app):
    """Michael owns a space with two walls, a layout, a paint layer and library art."""
    m = Client(app, "michael@example.com")
    assert m.put("/api/rooms/sp1", {"id": "sp1", "name": "Living room", "roomType": "space",
                                    "surfaces": [{"id": "w1"}, {"id": "w2"}],
                                    "roomScan": {"pointCloud": {"url": "/uploads/walls/sp1_pointcloud.bin"}}}).status_code == 200
    for wid in ("w1", "w2"):
        assert m.put(f"/api/walls/{wid}", {"id": wid, "name": wid.upper(), "width": 120, "height": 96,
                                           "roomId": "sp1"}).status_code == 200
    assert m.put("/api/walls/solo", {"id": "solo", "name": "Hallway", "width": 60, "height": 96}).status_code == 200
    assert m.put("/api/layouts/w1/Plan A", {"pieces": [{"id": "p1", "x": 1, "image": "/uploads/library/a.jpg"}],
                                            "paintLayerIds": ["pl1"]}).status_code == 200
    assert m.put("/api/paint-layers/w1/pl1", {"id": "pl1", "color": "#C4875A", "visible": True}).status_code == 200
    assert m.put("/api/library/lib1", {"id": "lib1", "name": "Print"}).status_code == 200
    return m


def test_space_share_gives_the_recipient_everything_needed_to_load_it(app, space):
    ashley = Client(app, "ashley@example.com")
    r = space.share("room", "sp1", "Ashley@Example.com ")
    assert r.status_code == 201
    assert r.get_json()["share"]["email"] == "ashley@example.com"

    st = ashley.state()
    room = st["rooms"]["sp1"]
    assert room["_summary"] is True and room["name"] == "Living room"
    assert room["_share"]["role"] == "edit" and room["_share"]["ownerName"] == "Michael"
    assert set(st["walls"]) == {"w1", "w2"}                 # the space's walls, not "solo"
    assert st["walls"]["w1"]["_share"]["via"] == "room"
    assert st["layouts"]["w1"]["Plan A"]["pieces"][0]["id"] == "p1"
    assert st["paintLayers"]["w1"]["pl1"]["color"] == "#C4875A"
    assert st["library"] == {}                              # the owner's library stays private
    assert st["sharedWithMe"][0]["name"] == "Living room"
    assert st["sharedWithMe"][0]["isNew"] is True
    assert ashley.state()["sharedWithMe"][0]["isNew"] is False

    full = ashley.get("/api/rooms/sp1")
    assert full.status_code == 200
    assert full.get_json()["surfaces"] == [{"id": "w1"}, {"id": "w2"}]
    assert full.get_json()["_share"]["rootId"] == "sp1"
    assert "sp1" in ashley.get("/api/rooms").get_json()["rooms"]
    assert space.state()["shareCounts"] == {"room:sp1": 1}


def test_editor_changes_land_on_the_owners_rows(app, space):
    ashley = Client(app, "ashley@example.com")
    space.share("room", "sp1", "ashley@example.com")

    assert ashley.put("/api/layouts/w1/Plan A", {"pieces": [{"id": "p1", "x": 40}], "paintLayerIds": []}).status_code == 200
    assert ashley.put("/api/layouts/w2/Ashley idea", {"pieces": [], "paintLayerIds": []}).status_code == 200
    assert ashley.put("/api/paint-layers/w1/pl2", {"id": "pl2", "color": "#000"}).status_code == 200
    echoed = {**ashley.state()["walls"]["w1"], "name": "Fireplace wall", "roomId": "somewhere-else"}
    assert ashley.put("/api/walls/w1", echoed).status_code == 200
    room = ashley.get("/api/rooms/sp1").get_json()
    assert ashley.put("/api/rooms/sp1", {**room, "name": "Living room v2"}).status_code == 200

    owner = space.state()
    assert owner["layouts"]["w1"]["Plan A"]["pieces"][0]["x"] == 40
    assert "Ashley idea" in owner["layouts"]["w2"]
    assert "pl2" in owner["paintLayers"]["w1"]
    assert owner["walls"]["w1"]["name"] == "Fireplace wall"
    assert owner["walls"]["w1"]["roomId"] == "sp1"           # an editor can't move it out of the space
    assert "_share" not in owner["walls"]["w1"]              # API metadata is never stored
    assert owner["rooms"]["sp1"]["name"] == "Living room v2"
    stored = raw(app, "SELECT data FROM gallery_rooms WHERE id='sp1'")[0]["data"]
    assert "_share" not in json.loads(stored)
    # Nothing was written under Ashley's own account.
    assert raw(app, "SELECT COUNT(*) AS n FROM gallery_layouts WHERE owner_id=?", (str(ashley.user_id),))[0]["n"] == 0
    assert raw(app, "SELECT owner_id FROM gallery_walls WHERE id='w1'")[0]["owner_id"] == str(space.user_id)


def test_editor_adding_a_wall_to_a_shared_space_files_it_under_the_owner(app, space):
    ashley = Client(app, "ashley@example.com")
    space.share("room", "sp1", "ashley@example.com")
    assert ashley.put("/api/walls/w3", {"id": "w3", "name": "Window wall", "roomId": "sp1"}).status_code == 200
    assert raw(app, "SELECT owner_id FROM gallery_walls WHERE id='w3'")[0]["owner_id"] == str(space.user_id)
    assert "w3" in space.state()["walls"]
    assert ashley.state()["walls"]["w3"]["_share"]["via"] == "room"
    # A wall pointing at a space she can't edit stays hers.
    assert ashley.put("/api/walls/mine", {"id": "mine", "name": "Mine", "roomId": "not-a-room"}).status_code == 200
    assert raw(app, "SELECT owner_id FROM gallery_walls WHERE id='mine'")[0]["owner_id"] == str(ashley.user_id)


def test_viewer_can_load_but_not_change_anything(app, space):
    viewer = Client(app, "viewer@example.com")
    space.share("room", "sp1", "viewer@example.com", role="view")
    st = viewer.state()
    assert st["walls"]["w1"]["_share"]["role"] == "view"
    assert viewer.get("/api/rooms/sp1").status_code == 200
    assert viewer.get("/api/rooms/sp1/snapshots").status_code == 200
    assert viewer.get("/api/rooms/sp1/mesh").status_code == 200

    for resp in (
        viewer.put("/api/walls/w1", {"id": "w1", "name": "nope"}),
        viewer.put("/api/layouts/w1/Plan A", {"pieces": []}),
        viewer.delete("/api/layouts/w1/Plan A"),
        viewer.put("/api/paint-layers/w1/pl1", {"id": "pl1"}),
        viewer.delete("/api/paint-layers/w1/pl1"),
        viewer.put("/api/rooms/sp1", {"id": "sp1", "name": "nope"}),
        viewer.post("/api/walls/w1/image", {"dataUrl": "data:image/png;base64,AAAA"}),
        viewer.post("/api/walls/w1_inpaint/image", {"dataUrl": "data:image/png;base64,AAAA"}),
        viewer.post("/api/rooms/sp1/snapshots/0", {"snapshot": {"jpeg": "AAAA"}}),
        viewer.get("/api/rooms/sp1/mesh?rebuild=1"),
        viewer.delete("/api/walls/w1"),
        viewer.delete("/api/rooms/sp1"),
    ):
        assert resp.status_code == 403, resp.get_json()
        assert resp.get_json()["code"] == "share_forbidden"
    owner = space.state()
    assert owner["walls"]["w1"]["name"] == "W1"
    assert owner["layouts"]["w1"]["Plan A"]["pieces"][0]["id"] == "p1"
    assert owner["rooms"]["sp1"]["name"] == "Living room"


def test_a_stranger_can_no_longer_take_over_a_wall_by_id(app, space):
    stranger = Client(app, "stranger@example.com")
    device = Client(app, device="dev-123")
    for who in (stranger, device):
        assert who.put("/api/walls/w1", {"id": "w1", "name": "mine now"}).status_code == 403
        assert who.put("/api/rooms/sp1", {"id": "sp1", "name": "mine now"}).status_code == 403
        assert who.put("/api/layouts/w1/Plan A", {"pieces": []}).status_code == 403
        assert who.delete("/api/walls/w1").status_code == 403
        assert who.get("/api/rooms/sp1").status_code == 404
        assert who.get("/api/rooms/sp1/snapshots").status_code == 404
        assert who.state()["walls"] == {}
    row = raw(app, "SELECT owner_id, data FROM gallery_walls WHERE id='w1'")[0]
    assert row["owner_id"] == str(space.user_id) and json.loads(row["data"])["name"] == "W1"
    # Brand-new ids still work for everyone, as before.
    assert stranger.put("/api/walls/fresh", {"id": "fresh", "name": "Fresh"}).status_code == 200
    assert device.put("/api/rooms/fresh-room", {"id": "fresh-room", "name": "R"}).status_code == 200


def test_invite_before_signup_starts_working_when_they_register(app, space):
    r = space.share("room", "sp1", "newbie@example.com")
    assert r.get_json()["share"]["status"] == "invited"
    listed = space.get("/api/shares?type=room&id=sp1").get_json()["shares"]
    assert listed[0]["status"] == "invited" and listed[0]["displayName"] == ""

    newbie = Client(app, "newbie@example.com")
    assert "sp1" in newbie.state()["rooms"]
    listed = space.get("/api/shares?type=room&id=sp1").get_json()["shares"]
    assert listed[0]["status"] == "joined" and listed[0]["displayName"] == "Newbie"


def test_revoke_leave_and_role_changes(app, space):
    ashley = Client(app, "ashley@example.com")
    other = Client(app, "other@example.com")
    share_id = space.share("room", "sp1", "ashley@example.com").get_json()["share"]["id"]

    # Sharing again updates the role instead of duplicating.
    again = space.share("room", "sp1", "ashley@example.com", role="view")
    assert again.status_code == 200 and again.get_json()["created"] is False
    assert ashley.state()["rooms"]["sp1"]["_share"]["role"] == "view"
    assert space.patch(f"/api/shares/{share_id}", {"role": "edit"}).get_json()["share"]["role"] == "edit"
    assert ashley.patch(f"/api/shares/{share_id}", {"role": "edit"}).status_code == 404
    assert other.delete(f"/api/shares/{share_id}").status_code == 404

    assert space.delete(f"/api/shares/{share_id}").get_json()["outcome"] == "revoked"
    assert ashley.state()["walls"] == {}
    assert ashley.put("/api/layouts/w1/Plan A", {"pieces": []}).status_code == 403

    share_id = space.share("room", "sp1", "ashley@example.com").get_json()["share"]["id"]
    assert ashley.delete(f"/api/shares/{share_id}").get_json()["outcome"] == "left"
    assert ashley.state()["rooms"] == {}


def test_who_may_delete_what(app, space):
    ashley = Client(app, "ashley@example.com")
    space.share("room", "sp1", "ashley@example.com")
    space.share("wall", "solo", "ashley@example.com")
    assert ashley.state()["walls"]["solo"]["_share"]["via"] == "wall"

    assert ashley.delete("/api/rooms/sp1").status_code == 403          # leave it instead
    assert ashley.delete("/api/walls/solo").status_code == 403         # the shared thing itself
    assert ashley.delete("/api/walls/w2").status_code == 200           # a wall inside the space
    assert "w2" not in space.state()["walls"]

    assert space.delete("/api/rooms/sp1").status_code == 200
    assert raw(app, "SELECT COUNT(*) AS n FROM gallery_shares WHERE resource_type='room'")[0]["n"] == 0
    assert space.delete("/api/walls/solo").status_code == 200
    assert raw(app, "SELECT COUNT(*) AS n FROM gallery_shares")[0]["n"] == 0
    assert ashley.state()["sharedWithMe"] == []


def test_share_api_validation(app, space):
    ashley = Client(app, "ashley@example.com")
    device = Client(app, device="dev-1")
    assert space.share("room", "sp1", "not-an-email").status_code == 400
    assert space.share("room", "sp1", "michael@example.com").status_code == 400
    assert space.share("room", "sp1", "a@example.com", role="admin").status_code == 400
    assert space.share("sofa", "sp1", "a@example.com").status_code == 400
    assert space.share("room", "nope", "a@example.com").status_code == 403
    assert ashley.share("room", "sp1", "x@example.com").status_code == 403     # not hers to share
    space.share("room", "sp1", "ashley@example.com")
    assert ashley.share("room", "sp1", "x@example.com").status_code == 403     # editors can't re-share
    assert ashley.get("/api/shares?type=room&id=sp1").status_code == 403
    assert device.share("room", "sp1", "x@example.com").status_code == 401
    assert device.get("/api/shares/incoming").status_code == 401
    assert ashley.get("/api/shares/incoming").get_json()["sharedWithMe"][0]["id"] == "sp1"


def test_invite_limits(app, space, monkeypatch):
    import gallery_sharing as gs
    monkeypatch.setattr(gs, "MAX_GRANTS_PER_RESOURCE", 2)
    monkeypatch.setattr(gs, "MAX_NEW_INVITES_PER_DAY", 3)
    assert space.share("room", "sp1", "a@example.com").status_code == 201
    assert space.share("room", "sp1", "b@example.com").status_code == 201
    assert space.share("room", "sp1", "c@example.com").status_code == 409
    assert space.share("wall", "solo", "a@example.com").status_code == 201
    assert space.share("wall", "solo", "d@example.com").status_code == 429


def test_signing_in_claims_spaces_built_while_signed_out(app):
    anon = Client(app, device="dev-anon")
    assert anon.put("/api/rooms/sp9", {"id": "sp9", "name": "Den", "roomType": "space"}).status_code == 200
    assert anon.put("/api/paint-layers/w9/pl9", {"id": "pl9"}).status_code == 200
    r = anon.c.post("/auth/register", json={"email": "late@example.com", "password": "password123",
                                             "device_token": "dev-anon"})
    token = r.get_json()["token"]
    st = anon.c.get("/api/state", headers={"Authorization": f"Bearer {token}"}).get_json()
    assert "sp9" in st["rooms"] and "pl9" in st["paintLayers"]["w9"]
