# Stage: sharing spaces and walls

Stage (the gallery-wall-planner front end) lets a signed-in user share a **space**
(a `gallery_rooms` row) or a **single wall** (a `gallery_walls` row) with other
accounts by email, as **Can edit** or **Can view**. Logic: `gallery_sharing.py`.
Routes: `server.py` (gallery section). Tests: `tests/test_gallery_sharing.py`.

## What a share covers

| Shared | Recipient gets |
|---|---|
| Space | the room row (summary in `/api/state`, full on `GET /api/rooms/<id>`), every wall of the same owner with `data.roomId` = that room, their layouts and paint layers, and the room's scan files (point cloud, snapshots, mesh) |
| Wall | that wall, its layouts and paint layers |

The owner's **art library is never shared**. Layouts carry their own image URLs, so
art already on the walls shows up anyway; the recipient adds art from their own library.

## How it works

- **One copy of the data.** Every gallery route resolves the wall/room to its owner
  (`_wall_acc` / `_room_acc` → `gs.wall_access` / `gs.room_access`) and reads or writes
  the **owner's** rows. Both people see the same walls, layouts and paint.
- **Last write wins** per row (one named layout is one row), the same as one person
  on two devices. Saving under your own layout name avoids clobbering.
- Shared items in `/api/state` and `GET /api/rooms*` carry `_share`:
  `{shareId, role, via: 'room'|'wall', rootType, rootId, ownerName, ownerEmail}`.
  The server strips `_share` from anything sent back, so it is never stored.
- `/api/state` also returns `sharedWithMe` (list, `isNew` once per share) and
  `shareCounts` (`{"room:<id>": n}` for what the caller has shared).
- Grants match on **email at read time**, so an invite to an address with no account
  starts working when someone registers with it. Register has no email verification,
  so whoever registers that address first gets it.
- The owner's list shows *Invited* until the recipient has actually loaded the share,
  then *Has opened it* plus their name, so the share form can't be used to probe which
  emails have accounts.

## Who can do what

| | Owner | Editor | Viewer | Anyone else |
|---|---|---|---|---|
| Load it | ✓ | ✓ | ✓ | 404 |
| Change walls, layouts, paint, photos, the space, scan files | ✓ | ✓ | 403 | 403 |
| Add a wall to a shared space (filed under the owner) | ✓ | ✓ | – | – |
| Delete a wall inside a shared space | ✓ | ✓ | 403 | 403 |
| Delete the shared space / shared wall itself | ✓ | 403 (leave) | 403 (leave) | 403 |
| Move a wall to another space (`roomId`) | ✓ | kept as-is | – | – |
| Share, change roles, revoke | ✓ | – | – | – |
| Leave (`DELETE /api/shares/<id>`) | – | ✓ | ✓ | – |

403s carry `{"code": "share_forbidden"}`; the front end shows one notice for them.

## API (signed-in users only)

| Method | Path | Body / query | Notes |
|---|---|---|---|
| GET | `/api/shares` | `?type=room\|wall&id=<id>` | owner only: who has access |
| POST | `/api/shares` | `{type, id, email, role, notify}` | create (201) or change role (200); invite email when `notify` and new |
| PATCH | `/api/shares/<id>` | `{role}` | owner only |
| DELETE | `/api/shares/<id>` | | owner → `revoked`, recipient → `left` |
| GET | `/api/shares/incoming` | | same list as `sharedWithMe` |

Limits: 25 people per space/wall, 30 new invites per owner per day (the invite email
goes out through the Apps Script webhook, `GAS_WEBHOOK_URL`, from your own Gmail).
Deleting a space or wall deletes its shares.

`STAGE_APP_URL` (optional) is the link in invite emails; default
`https://michaelwegter.com/apps/gallery-wall`.

## Changed along the way

- **PUT no longer transfers ownership.** `PUT /api/walls|rooms/<id>` used
  `ON CONFLICT … SET owner_type=excluded.owner_type, owner_id=excluded.owner_id`, so
  anyone (even a bare device token) who knew an id could take over a wall or space.
  Existing rows now keep their owner; non-owners without edit access get 403.
  Side effect: if a login token expires mid-session, the app falls back to its device
  token, and those writes to the account's walls now fail instead of quietly moving
  the wall to the device.
- **Scan, snapshot and mesh routes check access** when the room row exists. Before a
  room row exists (a scan still uploading) they behave as before.
- **Signing in now claims spaces and paint layers** built while signed out
  (`_claim_device` only moved walls, layouts and library before).

## Not covered

- `/uploads/...` files (wall photos, art, point clouds) are still served to anyone with
  the URL, as before. Revoking a share stops new loads through the API but doesn't
  un-share a URL someone already has. Closing that needs signed or authenticated
  file URLs.
- No live sync: a collaborator's changes appear on the next load. The ↻ next to
  "Shared by …" in the header reloads.
- "Save as new" of a shared space is refused in the front end (it would reuse the
  owner's wall ids).
