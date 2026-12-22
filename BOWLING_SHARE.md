# Shared bowling sessions

LaneGuide's **Share to michaelwegter.com** puts one session on a private page:
`https://michaelwegter.com/bowling/#<token>`.

| Piece | Where |
|---|---|
| Upload and storage | `bowling_share_blueprint.py` (this repo), tests in `tests/test_bowling_share.py` |
| The page | `src/bowling/` in `michaelwegter.com` |
| The app side | `LaneGuide/WebShare/` in `lane-trax-replica-lane-guide` |

## Who can see it

Anyone with the link, nobody without it. The token is 128 random bits, nothing on
the site links to the page, it is marked `noindex`, and there is no public list. The
token sits after the `#`, which browsers never send to GitHub Pages; it does appear
in this server's request log. Friends don't sign in, so a forwarded link works too.
**Stop sharing** in the app kills the link and deletes the clips; sharing again
makes a new link.

`#<token>/p/<first 8 of the player id>` opens on one bowler, `…/s/<shot number>` on one shot.
These choose what opens first; every link shows the whole session.

## API (`/bowling-share`)

Owner only (`Authorization: Bearer <JWT from /auth/login>`, and the account must be
`BOWLING_SHARE_OWNER_EMAIL`, default `INBOX_OWNER_EMAIL`, default zweetztuph@gmail.com):

| Method | Path | |
|---|---|---|
| GET | `/sessions` | everything shared |
| GET | `/sessions/<session id>` | `{share}` or `{share: null}` |
| PUT | `/sessions/<session id>` | save a draft; answers `missing_clips` |
| PUT | `/sessions/<session id>/clips/<clip>` | one MP4, raw body, up to 95 MB |
| POST | `/sessions/<session id>/publish` | put the draft live (409 while clips are missing) |
| DELETE | `/sessions/<session id>` | stop sharing |

With the link: `GET /s/<token>` (JSON) and `GET /s/<token>/clips/<clip>.mp4` (`?dl=1` downloads).

Clips are in `data/bowling_shares/<token>/`, about 5 MB each. No `.env` change is needed.
