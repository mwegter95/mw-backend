"""
Shared bowling sessions — Flask Blueprint
Mounts under /bowling-share on the mw-backend server. Setup and API: BOWLING_SHARE.md.

LaneGuide (the iPhone/Mac app) uploads one session — scorecard, shots, paths,
stats and a web-sized clip per shot — and gets back a private link:

    https://michaelwegter.com/bowling/#<token>

The page is a route in the michaelwegter.com repo that nothing links to; it
reads the session from here by its token. The token is 128 random bits and is
the only way in: there is no listing, and an unknown token is a plain 404.

  LaneGuide ──JWT──▶ PUT session ▶ PUT clip… ▶ POST publish
  Friends   ──token─▶ GET /s/<token> ▶ GET /s/<token>/clips/<clip>.mp4

An upload is a DRAFT until it is published, so an update that stops halfway
leaves the page showing the last complete version.

STORAGE
  mw.db  bowling_shares     one row per shared session (created lazily)
  data/bowling_shares/<token>/<clip>.mp4

AUTH: the shared JWT secret (data/.secret_key) and users table, like
inbox_blueprint.py; only BOWLING_SHARE_OWNER_EMAIL may upload, list or delete.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

import jwt as _jwt
from flask import Blueprint, jsonify, request, send_file

log = logging.getLogger(__name__)

bowling_share_bp = Blueprint("bowling_share", __name__, url_prefix="/bowling-share")

DATA_DIR = Path(__file__).parent / "data"
DB_PATH = DATA_DIR / "mw.db"
SECRET_FILE = DATA_DIR / ".secret_key"
CLIPS_DIR = DATA_DIR / "bowling_shares"

OWNER_EMAIL = (os.environ.get("BOWLING_SHARE_OWNER_EMAIL")
               or os.environ.get("INBOX_OWNER_EMAIL") or "zweetztuph@gmail.com").strip().lower()
PAGE_URL = os.environ.get("BOWLING_SHARE_PAGE_URL") or "https://michaelwegter.com/bowling/"

MAX_SESSION_BYTES = 40 * 1024 * 1024
# Cloudflare refuses request bodies over 100 MB; a web clip is about 5.
MAX_CLIP_BYTES = 95 * 1024 * 1024
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,79}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bowling_shares (
    token        TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL DEFAULT '',
    draft        TEXT,
    live         TEXT,
    created_at   TEXT NOT NULL,
    published_at TEXT
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _query(sql, args=()):
    conn = _db()
    try:
        return conn.execute(sql, args).fetchone()
    finally:
        conn.close()


def _run(sql, args=()):
    conn = _db()
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def _clip_path(token, clip):
    return CLIPS_DIR / token / f"{clip}.mp4"


def _clips_of(session):
    return [s["clip"] for s in session.get("shots", []) if s.get("clip")]


def _missing(token, session):
    return [c for c in _clips_of(session) if not _clip_path(token, c).exists()]


def _share_json(row):
    return {"token": row["token"], "url": f"{PAGE_URL}#{row['token']}", "session_id": row["session_id"],
            "name": row["name"], "published_at": row["published_at"]}


@bowling_share_bp.after_request
def _private(resp):
    """Links are handed out by hand: keep crawlers and shared caches out."""
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


# ─── Owner: LaneGuide uploads ─────────────────────────────────────────────────

def require_owner(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        try:
            secret = SECRET_FILE.read_text().strip()
        except OSError:
            return jsonify({"error": "Sign-in is unavailable on the server right now."}), 503
        auth = request.headers.get("Authorization", "")
        try:
            payload = _jwt.decode(auth[7:] if auth.startswith("Bearer ") else "", secret, algorithms=["HS256"])
        except _jwt.PyJWTError:
            return jsonify({"error": "Sign in to michaelwegter.com again."}), 401
        row = _query("SELECT email FROM users WHERE id=?", (str(payload.get("sub") or ""),))
        if not row:
            return jsonify({"error": "Sign in to michaelwegter.com again."}), 401
        if (row["email"] or "").strip().lower() != OWNER_EMAIL:
            return jsonify({"error": "This account can't share sessions."}), 403
        if any(v is not None and not _ID.match(v) for v in kwargs.values()):
            return jsonify({"error": "Not found"}), 404
        return f(*args, **kwargs)
    return wrapper


def _row(session_id):
    return _query("SELECT * FROM bowling_shares WHERE session_id=?", (session_id,))


@bowling_share_bp.get("/sessions")
@require_owner
def list_shares():
    conn = _db()
    try:
        rows = conn.execute("SELECT * FROM bowling_shares ORDER BY created_at DESC").fetchall()
    finally:
        conn.close()
    return jsonify({"shares": [_share_json(r) for r in rows]})


@bowling_share_bp.get("/sessions/<session_id>")
@require_owner
def get_share(session_id):
    row = _row(session_id)
    return jsonify({"share": _share_json(row) if row else None})


@bowling_share_bp.put("/sessions/<session_id>")
@require_owner
def put_share(session_id):
    """Save the session as a draft. Answers which clips still have to be sent."""
    if (request.content_length or 0) > MAX_SESSION_BYTES:
        return jsonify({"error": "That session is too big to share."}), 413
    d = request.get_json(silent=True)
    if not isinstance(d, dict) or not isinstance(d.get("shots"), list) or not isinstance(d.get("session"), dict):
        return jsonify({"error": "That isn't a LaneGuide session."}), 400
    if not all(isinstance(s, dict) for s in d["shots"]):
        return jsonify({"error": "That isn't a LaneGuide session."}), 400
    if any(not isinstance(c, str) or not _ID.match(c) for c in _clips_of(d)):
        return jsonify({"error": "A clip in that session has a bad name."}), 400
    name = str(d["session"].get("name") or "")[:200]
    # One row per session: sharing it again updates the page behind the same link.
    _run("INSERT INTO bowling_shares (token, session_id, name, draft, created_at) VALUES (?,?,?,?,?) "
         "ON CONFLICT(session_id) DO UPDATE SET draft=excluded.draft",
         (secrets.token_urlsafe(16), session_id, name, json.dumps(d), _now()))
    row = _row(session_id)
    return jsonify({"share": _share_json(row), "missing_clips": _missing(row["token"], d)})


@bowling_share_bp.put("/sessions/<session_id>/clips/<clip>")
@require_owner
def put_clip(session_id, clip):
    row = _row(session_id)
    if not row or not row["draft"]:
        return jsonify({"error": "Start the share again."}), 409
    if clip not in _clips_of(json.loads(row["draft"])):
        return jsonify({"error": "That clip isn't in this session."}), 404
    length = request.content_length
    if not length:
        return jsonify({"error": "The clip was empty."}), 400
    if length > MAX_CLIP_BYTES:
        return jsonify({"error": "That clip is too big."}), 413
    path = _clip_path(row["token"], clip)
    path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(path.parent).free < length + MIN_FREE_BYTES:
        return jsonify({"error": "The server is out of disk space."}), 507
    # Under a temporary name until it is whole, so a dropped connection never
    # leaves half a clip that looks finished.
    part = path.with_name(f"{clip}.{secrets.token_hex(4)}.part")
    try:
        got = 0
        with part.open("wb") as out:
            while chunk := request.stream.read(1 << 20):
                out.write(chunk)
                got += len(chunk)
        with part.open("rb") as f:
            head = f.read(12)
        if got != length or head[4:8] != b"ftyp":
            return jsonify({"error": "The clip didn't arrive whole."}), 400
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
    return jsonify({"ok": True})


@bowling_share_bp.post("/sessions/<session_id>/publish")
@require_owner
def publish(session_id):
    row = _row(session_id)
    if not row or not row["draft"]:
        return jsonify({"error": "Start the share again."}), 409
    session = json.loads(row["draft"])
    missing = _missing(row["token"], session)
    if missing:
        return jsonify({"error": f"{len(missing)} clips haven't been uploaded yet.", "missing_clips": missing}), 409
    name = str(session["session"].get("name") or "")[:200]
    _run("UPDATE bowling_shares SET live=draft, draft=NULL, name=?, published_at=? WHERE session_id=?",
         (name, _now(), session_id))
    # Clips of shots that are no longer in the session.
    keep = set(_clips_of(session))
    folder = CLIPS_DIR / row["token"]
    for f in folder.glob("*.mp4") if folder.exists() else ():
        if f.stem not in keep:
            try:
                f.unlink()
            except OSError:   # Windows: somebody is watching it; the next update gets it
                log.info("[bowling-share] kept %s, in use", f.name)
    return jsonify({"share": _share_json(_row(session_id))})


@bowling_share_bp.delete("/sessions/<session_id>")
@require_owner
def delete_share(session_id):
    """Stop sharing: the link dies at once, then the clips go."""
    row = _row(session_id)
    if row:
        _run("DELETE FROM bowling_shares WHERE session_id=?", (session_id,))
        shutil.rmtree(CLIPS_DIR / row["token"], ignore_errors=True)
    return jsonify({"ok": True})


# ─── Anyone with the link ─────────────────────────────────────────────────────

def _live(token):
    if not _TOKEN.match(token):
        return None
    return _query("SELECT token, live, published_at FROM bowling_shares WHERE token=? AND live IS NOT NULL", (token,))


@bowling_share_bp.get("/s/<token>")
def view(token):
    row = _live(token)
    if not row:
        return jsonify({"error": "This link isn't working. It may have been turned off."}), 404
    return jsonify({**json.loads(row["live"]), "published_at": row["published_at"]})


@bowling_share_bp.get("/s/<token>/clips/<clip>.mp4")
def view_clip(token, clip):
    if not _ID.match(clip) or not _live(token) or not _clip_path(token, clip).exists():
        return jsonify({"error": "Not found"}), 404
    # conditional: answers Range requests, which iOS needs to play video at all.
    resp = send_file(_clip_path(token, clip).resolve(), mimetype="video/mp4", conditional=True,
                     as_attachment="dl" in request.args, download_name=f"laneguide-{clip}.mp4")
    # The viewer's own browser may keep it; Cloudflare may not.
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp
