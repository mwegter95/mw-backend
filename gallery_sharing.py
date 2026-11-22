"""Stage (gallery-wall-planner) sharing.

A signed-in user can share one of their spaces (a ``gallery_rooms`` row, any
roomType) or a single wall (a ``gallery_walls`` row) with other accounts by
email, as ``view`` or ``edit``.

What a share covers
  * room share  -> the room row, every wall of the same owner whose
    ``data.roomId`` is that room, and those walls' layouts and paint layers.
  * wall share  -> that wall and its layouts and paint layers.
  The owner's art library is never shared: layouts carry their own image URLs,
  so a collaborator sees the art without it, and adds art from their own library.

How collaboration works
  There is still one copy of the data. Reads and writes a collaborator makes on
  shared things are resolved to the *owner's* rows, so both people see the same
  walls, layouts and paint. Writes are last-write-wins per row (a named layout
  is one row), the same as one person editing on two devices.

Rules worth remembering
  * Only the owner can share, change roles, or delete the shared thing itself.
    A recipient "leaves" instead of deleting. Editors may delete walls *inside*
    a shared room, since that is editing the room.
  * Editors cannot move a shared wall to another room (``roomId`` is kept), so a
    "save as new" by a collaborator can't pull the owner's walls out of the room.
  * A new wall whose ``roomId`` is a room the caller can edit is created under
    the room's owner, so it shows up for everyone in the space.
  * Grants are matched by email at read time, so an invite to someone without an
    account starts working when they register with that address. There is no
    email verification on register, so whoever registers that address first gets
    the invite. Status ("invited"/"joined") only changes once the recipient has
    actually loaded the share, so the owner can't use it to probe which emails
    have accounts.

Everything here is plain functions over a sqlite3 connection (row_factory =
sqlite3.Row) so it can be tested without the Flask app.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

SCHEMA = """
-- Stage sharing: one row per (shared thing, recipient email).
CREATE TABLE IF NOT EXISTS gallery_shares (
    id             TEXT PRIMARY KEY,
    resource_type  TEXT NOT NULL,            -- 'room' | 'wall'
    resource_id    TEXT NOT NULL,
    owner_id       TEXT NOT NULL,            -- users.id of the owner (owner_type is always 'user')
    grantee_email  TEXT NOT NULL,            -- lower-cased; matched against users.email at read time
    role           TEXT NOT NULL DEFAULT 'edit',  -- 'view' | 'edit'
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    accepted_at    TEXT,                     -- first time the recipient loaded it
    UNIQUE (resource_type, resource_id, grantee_email)
);
CREATE INDEX IF NOT EXISTS idx_gallery_shares_grantee ON gallery_shares (grantee_email);
CREATE INDEX IF NOT EXISTS idx_gallery_shares_owner   ON gallery_shares (owner_id, created_at);
"""

ROLES = ("view", "edit")
RANK = {"view": 1, "edit": 2, "owner": 3}
RESOURCE_TABLES = {"room": "gallery_rooms", "wall": "gallery_walls"}
MAX_GRANTS_PER_RESOURCE = 25
MAX_NEW_INVITES_PER_DAY = 30
SHARE_KEY = "_share"           # metadata the API attaches to shared items; never stored

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ShareError(Exception):
    """A request the share API refuses. ``status`` is the HTTP status to return."""

    def __init__(self, message, status=400, code="share_invalid"):
        super().__init__(message)
        self.status = status
        self.code = code


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_email(value):
    return (value or "").strip().lower()


def valid_email(value):
    return bool(_EMAIL_RE.match(value or "")) and len(value) <= 254


def caller_email(user):
    """Email of the signed-in user row, or None for device-token callers."""
    if not user:
        return None
    try:
        return norm_email(user["email"]) or None
    except (KeyError, IndexError, TypeError):
        return None


def _loads(text):
    try:
        value = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def strip_share_keys(data):
    """Drop API-only metadata the client may echo back, so it is never stored."""
    if isinstance(data, dict):
        data.pop(SHARE_KEY, None)
    return data


# ─── Access resolution ────────────────────────────────────────────────────────

@dataclass
class Access:
    status: str                    # 'missing' | 'denied' | 'ok'
    owner_type: str | None = None
    owner_id: str | None = None
    role: str | None = None        # 'owner' | 'edit' | 'view'
    via: str | None = None         # 'own' | 'room' | 'wall'
    share_id: str | None = None
    data: dict = field(default_factory=dict)

    @property
    def ok(self):
        return self.status == "ok"

    @property
    def missing(self):
        return self.status == "missing"

    @property
    def can_edit(self):
        return self.ok and self.role in ("owner", "edit")

    @property
    def is_owner(self):
        return self.ok and self.role == "owner"


def _grant(db, rtype, rid, owner_id, email):
    return db.execute(
        "SELECT id, role FROM gallery_shares WHERE resource_type=? AND resource_id=? "
        "AND owner_id=? AND grantee_email=?",
        (rtype, rid, str(owner_id), email),
    ).fetchone()


def room_access(db, room_id, owner_type, owner_id, email):
    row = db.execute(
        "SELECT owner_type, owner_id, data FROM gallery_rooms WHERE id=?", (room_id,)
    ).fetchone()
    if not row:
        return Access("missing")
    data = _loads(row["data"])
    if row["owner_type"] == owner_type and str(row["owner_id"]) == str(owner_id):
        return Access("ok", row["owner_type"], row["owner_id"], "owner", "own", None, data)
    if not email or row["owner_type"] != "user":
        return Access("denied")
    grant = _grant(db, "room", room_id, row["owner_id"], email)
    if not grant:
        return Access("denied")
    return Access("ok", row["owner_type"], row["owner_id"], grant["role"], "room", grant["id"], data)


def wall_access(db, wall_id, owner_type, owner_id, email):
    row = db.execute(
        "SELECT owner_type, owner_id, data FROM gallery_walls WHERE id=?", (wall_id,)
    ).fetchone()
    if not row:
        return Access("missing")
    data = _loads(row["data"])
    w_ot, w_oi = row["owner_type"], row["owner_id"]
    if w_ot == owner_type and str(w_oi) == str(owner_id):
        return Access("ok", w_ot, w_oi, "owner", "own", None, data)
    if not email or w_ot != "user":
        return Access("denied")

    best = None  # (rank, via_pref, Access)
    direct = _grant(db, "wall", wall_id, w_oi, email)
    if direct:
        best = (RANK[direct["role"]], 0, Access("ok", w_ot, w_oi, direct["role"], "wall", direct["id"], data))
    room_id = data.get("roomId")
    if room_id:
        same_owner_room = db.execute(
            "SELECT 1 FROM gallery_rooms WHERE id=? AND owner_type=? AND owner_id=?",
            (room_id, w_ot, w_oi),
        ).fetchone()
        via_room = _grant(db, "room", room_id, w_oi, email) if same_owner_room else None
        if via_room:
            cand = (RANK[via_room["role"]], 1, Access("ok", w_ot, w_oi, via_room["role"], "room", via_room["id"], data))
            if best is None or cand[:2] > best[:2]:
                best = cand
    return best[2] if best else Access("denied")


def resource_access(db, rtype, rid, owner_type, owner_id, email):
    if rtype == "room":
        return room_access(db, rid, owner_type, owner_id, email)
    if rtype == "wall":
        return wall_access(db, rid, owner_type, owner_id, email)
    raise ShareError("type must be 'room' or 'wall'")


# ─── Grants (owner side) ──────────────────────────────────────────────────────

def owned_resource(db, rtype, rid, user_id):
    """The resource's data if ``user_id`` owns it, else None."""
    table = RESOURCE_TABLES.get(rtype)
    if not table:
        raise ShareError("type must be 'room' or 'wall'")
    row = db.execute(
        f"SELECT data FROM {table} WHERE id=? AND owner_type='user' AND owner_id=?",
        (rid, str(user_id)),
    ).fetchone()
    return _loads(row["data"]) if row else None


def _display_name_for(db, email):
    row = db.execute("SELECT display_name FROM users WHERE email=?", (email,)).fetchone()
    return (row["display_name"] or "") if row else ""


def _grant_dict(db, row):
    joined = bool(row["accepted_at"])
    return {
        "id": row["id"],
        "type": row["resource_type"],
        "resourceId": row["resource_id"],
        "email": row["grantee_email"],
        "role": row["role"],
        "status": "joined" if joined else "invited",
        # Only reveal the account's name once that person has opened the share.
        "displayName": _display_name_for(db, row["grantee_email"]) if joined else "",
        "createdAt": row["created_at"],
        "acceptedAt": row["accepted_at"],
    }


def list_grants(db, rtype, rid, user_id):
    if owned_resource(db, rtype, rid, user_id) is None:
        raise ShareError("Only the owner can see who this is shared with", 403, "share_forbidden")
    rows = db.execute(
        "SELECT * FROM gallery_shares WHERE resource_type=? AND resource_id=? AND owner_id=? "
        "ORDER BY created_at, grantee_email",
        (rtype, rid, str(user_id)),
    ).fetchall()
    return [_grant_dict(db, r) for r in rows]


def upsert_grant(db, rtype, rid, user, email, role="edit"):
    """Create or update a grant. Returns (grant_dict, created, resource_data)."""
    email = norm_email(email)
    role = (role or "edit").strip().lower()
    user_id = str(user["id"])
    if rtype not in RESOURCE_TABLES:
        raise ShareError("type must be 'room' or 'wall'")
    if role not in ROLES:
        raise ShareError("role must be 'view' or 'edit'")
    if not valid_email(email):
        raise ShareError("Enter a valid email address")
    if email == caller_email(user):
        raise ShareError("That's your own account")
    resource = owned_resource(db, rtype, rid, user_id)
    if resource is None:
        raise ShareError("Only the owner can share this", 403, "share_forbidden")

    now = now_iso()
    existing = db.execute(
        "SELECT * FROM gallery_shares WHERE resource_type=? AND resource_id=? AND grantee_email=?",
        (rtype, rid, email),
    ).fetchone()
    if existing:
        db.execute("UPDATE gallery_shares SET role=?, updated_at=? WHERE id=?", (role, now, existing["id"]))
        db.commit()
        row = db.execute("SELECT * FROM gallery_shares WHERE id=?", (existing["id"],)).fetchone()
        return _grant_dict(db, row), False, resource

    (count,) = db.execute(
        "SELECT COUNT(*) FROM gallery_shares WHERE resource_type=? AND resource_id=?", (rtype, rid)
    ).fetchone()
    if count >= MAX_GRANTS_PER_RESOURCE:
        raise ShareError(f"This is already shared with {MAX_GRANTS_PER_RESOURCE} people", 409, "share_limit")
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    (recent,) = db.execute(
        "SELECT COUNT(*) FROM gallery_shares WHERE owner_id=? AND created_at > ?", (user_id, since)
    ).fetchone()
    if recent >= MAX_NEW_INVITES_PER_DAY:
        raise ShareError("Too many new invites today. Try again tomorrow.", 429, "share_rate_limited")

    share_id = uuid.uuid4().hex
    db.execute(
        "INSERT INTO gallery_shares (id, resource_type, resource_id, owner_id, grantee_email, role, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (share_id, rtype, rid, user_id, email, role, now, now),
    )
    db.commit()
    row = db.execute("SELECT * FROM gallery_shares WHERE id=?", (share_id,)).fetchone()
    return _grant_dict(db, row), True, resource


def set_role(db, share_id, user, role):
    role = (role or "").strip().lower()
    if role not in ROLES:
        raise ShareError("role must be 'view' or 'edit'")
    row = db.execute("SELECT * FROM gallery_shares WHERE id=?", (share_id,)).fetchone()
    if not row or row["owner_id"] != str(user["id"]):
        raise ShareError("Share not found", 404, "share_not_found")
    db.execute("UPDATE gallery_shares SET role=?, updated_at=? WHERE id=?", (role, now_iso(), share_id))
    db.commit()
    return _grant_dict(db, db.execute("SELECT * FROM gallery_shares WHERE id=?", (share_id,)).fetchone())


def remove_grant(db, share_id, user):
    """Owner revokes, or the recipient leaves. Returns 'revoked' or 'left'."""
    row = db.execute("SELECT * FROM gallery_shares WHERE id=?", (share_id,)).fetchone()
    if not row:
        raise ShareError("Share not found", 404, "share_not_found")
    if row["owner_id"] == str(user["id"]):
        outcome = "revoked"
    elif row["grantee_email"] == caller_email(user):
        outcome = "left"
    else:
        raise ShareError("Share not found", 404, "share_not_found")
    db.execute("DELETE FROM gallery_shares WHERE id=?", (share_id,))
    db.commit()
    return outcome


def delete_resource_shares(db, rtype, rid):
    """Call when the owner deletes a room or wall (caller commits)."""
    db.execute("DELETE FROM gallery_shares WHERE resource_type=? AND resource_id=?", (rtype, rid))


def share_counts(db, user_id):
    """{'room:<id>': n, 'wall:<id>': n} for everything this user has shared."""
    rows = db.execute(
        "SELECT resource_type, resource_id, COUNT(*) AS n FROM gallery_shares WHERE owner_id=? "
        "GROUP BY resource_type, resource_id",
        (str(user_id),),
    ).fetchall()
    return {f"{r['resource_type']}:{r['resource_id']}": r["n"] for r in rows}


# ─── What a recipient sees ────────────────────────────────────────────────────

def _owner_info(db, owner_id, cache):
    if owner_id not in cache:
        row = db.execute("SELECT email, display_name FROM users WHERE id=?", (owner_id,)).fetchone()
        email = row["email"] if row else ""
        cache[owner_id] = {"name": (row["display_name"] if row else "") or email.split("@")[0], "email": email}
    return cache[owner_id]


def share_meta(db, acc, root_type, root_id):
    """The ``_share`` dict for one resource reached through ``acc`` (not the owner)."""
    owner = _owner_info(db, str(acc.owner_id), {})
    return {
        "shareId": acc.share_id, "role": acc.role, "via": acc.via,
        "rootType": root_type, "rootId": root_id,
        "ownerName": owner["name"], "ownerEmail": owner["email"],
    }


def shared_with_me(db, user, mark_seen=True):
    """Everything shared with ``user``.

    Returns {"walls", "layouts", "paintLayers", "rooms", "sharedWithMe"} in the same
    shapes as /api/state, every wall and room carrying a ``_share`` dict:
    {shareId, role, via, rootType, rootId, ownerName, ownerEmail}. Rooms are full
    data; the caller decides whether to summarize them.
    """
    empty = {"walls": {}, "layouts": {}, "paintLayers": {}, "rooms": {}, "sharedWithMe": []}
    email = caller_email(user)
    if not email:
        return empty
    user_id = str(user["id"])
    grants = db.execute(
        "SELECT * FROM gallery_shares WHERE grantee_email=? AND owner_id != ? ORDER BY created_at",
        (email, user_id),
    ).fetchall()
    if not grants:
        return empty

    owners, rooms, walls, wall_owner, incoming = {}, {}, {}, {}, []
    owner_walls = {}  # owner_id -> [(wall_id, data)]

    def meta(g, via, owner):
        return {
            "shareId": g["id"], "role": g["role"], "via": via,
            "rootType": g["resource_type"], "rootId": g["resource_id"],
            "ownerName": owner["name"], "ownerEmail": owner["email"],
        }

    def add_wall(wall_id, data, m, owner_id):
        current = walls.get(wall_id)
        if current:
            old = current[SHARE_KEY]
            better = (RANK[m["role"]], m["via"] == "room") > (RANK[old["role"]], old["via"] == "room")
            if not better:
                return
        walls[wall_id] = {**data, SHARE_KEY: m}
        wall_owner[wall_id] = owner_id

    for g in grants:
        owner_id = g["owner_id"]
        owner = _owner_info(db, owner_id, owners)
        table = RESOURCE_TABLES.get(g["resource_type"])
        if not table:
            continue
        row = db.execute(
            f"SELECT data FROM {table} WHERE id=? AND owner_type='user' AND owner_id=?",
            (g["resource_id"], owner_id),
        ).fetchone()
        if not row:
            continue  # the owner deleted it; the grant is cleaned up with it
        data = _loads(row["data"])
        if g["resource_type"] == "room":
            m = meta(g, "room", owner)
            rooms[g["resource_id"]] = {**data, SHARE_KEY: m}
            if owner_id not in owner_walls:
                owner_walls[owner_id] = [
                    (r["id"], _loads(r["data"]))
                    for r in db.execute(
                        "SELECT id, data FROM gallery_walls WHERE owner_type='user' AND owner_id=?", (owner_id,)
                    ).fetchall()
                ]
            for wall_id, wdata in owner_walls[owner_id]:
                if wdata.get("roomId") == g["resource_id"]:
                    add_wall(wall_id, wdata, m, owner_id)
        else:
            add_wall(g["resource_id"], data, meta(g, "wall", owner), owner_id)
        incoming.append({
            "shareId": g["id"], "type": g["resource_type"], "id": g["resource_id"],
            "name": data.get("name") or ("Untitled space" if g["resource_type"] == "room" else "Untitled wall"),
            "role": g["role"], "ownerName": owner["name"], "ownerEmail": owner["email"],
            "sharedAt": g["created_at"], "isNew": not g["accepted_at"],
        })

    layouts, paint = {}, {}
    for wall_id, owner_id in wall_owner.items():
        for r in db.execute(
            "SELECT name, pieces, paint_layer_ids FROM gallery_layouts WHERE wall_id=? AND owner_type='user' AND owner_id=?",
            (wall_id, owner_id),
        ).fetchall():
            try:
                pieces = json.loads(r["pieces"])
            except (TypeError, ValueError):
                pieces = []
            try:
                plids = json.loads(r["paint_layer_ids"]) if r["paint_layer_ids"] else []
            except (TypeError, ValueError):
                plids = []
            layouts.setdefault(wall_id, {})[r["name"]] = {"pieces": pieces, "paintLayerIds": plids}
        for r in db.execute(
            "SELECT layer_id, data FROM gallery_paint_layers WHERE wall_id=? AND owner_type='user' AND owner_id=?",
            (wall_id, owner_id),
        ).fetchall():
            paint.setdefault(wall_id, {})[r["layer_id"]] = _loads(r["data"])

    if mark_seen and any(i["isNew"] for i in incoming):
        db.execute(
            "UPDATE gallery_shares SET accepted_at=? WHERE grantee_email=? AND accepted_at IS NULL",
            (now_iso(), email),
        )
        db.commit()

    return {"walls": walls, "layouts": layouts, "paintLayers": paint, "rooms": rooms, "sharedWithMe": incoming}
