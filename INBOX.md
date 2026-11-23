# Inbox dashboard

A private, calmer way to read Gmail at **michaelwegter.com/apps/inbox**, wired into the Gmail triage Apps
Script (`~/Desktop/Projects/email-automate-google-script`). The script stays the only thing that touches Gmail.
This blueprint (`inbox_blueprint.py`, logic in `inbox_core.py`) keeps the dashboard's state and runs triage batches.

```
Browser (michaelwegter.com) ──JWT──▶ api.michaelwegter.com/inbox/* ──signed JSON──▶ Apps Script web app ──▶ Gmail
                                              ▲                                         │
                                              └────────── /inbox/ingest ◀── signed ─────┘  (batches applied from the Sheet)
```

## Setup (once)

1. **Apps Script.** Open the triage project at script.google.com.
   - Replace `email-automator.gs` with the repo's version, and add `dashboard-api.gs` as a new file.
   - Under Project Settings, tick "Show appsscript.json", then paste the repo's `appsscript.json`. It adds one scope, for calling the dashboard.
   - Run `setupDashboard()` once and approve the new permission. The execution log prints `GMAIL_SCRIPT_SECRET=…` and the web app URL.
   - Deploy → Manage deployments → ✏️ on the existing web app → Version: **New version** → Deploy. The `/exec` URL doesn't change.
2. **Server `.env`** (on the Surface, next to `server.py`):
   ```
   GMAIL_SCRIPT_URL=https://script.google.com/macros/s/…/exec
   GMAIL_SCRIPT_SECRET=<from setupDashboard()>
   ```
   Optional: `INBOX_OWNER_EMAIL` (default zweetztuph@gmail.com) and `INBOX_TZ` (default America/Chicago).
   `tzdata` was added to requirements.txt so local days work on Windows.
3. Push. `run-server.ps1` picks up the change, installs `tzdata` and restarts.
4. Open the dashboard → Settings → **Connection**. Both rows should be green. Then:
   - add family and close contacts;
   - paste the triage prompt you use with Claude if you'd rather keep it (`{{labels}}` and `{{people}}` are filled in for you);
   - **Import from the Rollup sheet** to bring in history.

## How sorting works

This server never calls an AI itself. Every path ends in the script's same apply core.

| Way | What happens |
|---|---|
| **Copy for Claude** (default) | `/triage/export` returns the prompt plus the same `---EMAIL-n---` blocks the Sheet export uses. Copy them into Claude, then paste Claude's JSON back; it goes to `/triage/apply` (fences, prose and curly quotes are tolerated). An optional review comes first. |
| **Sort on wegter-pc** | The browser takes the same export to LM Studio on wegter-pc, 8 emails per call and up to 4 calls at once (`inbox_local_ai.py` at `jobs.michaelwegter.com/jobs/local-ai`), asks it for the batch note, then posts everything to `/triage/apply` with `source: wegter-pc` (reviewed by default). The Surface never talks to wegter-pc, and LM Studio stays on localhost. |
| **The Sheet / old web page** | Unchanged. After each apply the script signs and POSTs the batch to `/inbox/ingest`. |

Each export remembers who sent what. That way the review shows sender and subject, and family and close contacts (Settings) are marked personal and kept in the inbox, whatever Claude or Gemma said.

### wegter-pc (optional)

`jobscout_server.py` now also serves `inbox_local_ai.py`, so wegter-pc picks it up on its next pull. It uses Job Scout's LM Studio settings (`JOBS_AI_API_BASE`, `JOBS_AI_MODEL`) and sign-in check, and only `INBOX_OWNER_EMAIL` may use it.

- Each call carries at most 12 emails and finishes in under 90 seconds, inside Cloudflare's 100-second limit.
- A strict JSON schema limits the model to the exact email ids it was sent, and to labels, importance and two flags. It writes **no per-email summary**: the dashboard shows each email's own subject and opening text (the list prefers `snippet` over any stored `summary`). The default prompt no longer asks Claude for one either; only the batch gets a summary. Generating those summaries was most of the time each call took.
- **Several calls at once.** Up to `INBOX_AI_PARALLEL` calls (default 4, at most 8) run together, and LM Studio batches them on the GPU. `/health` reports `parallel`, and the page sends that many. A wegter-pc that doesn't report it is treated as one at a time. Past the limit, a call gets 409 and the page waits. The first failing call stops the rest.
- **LM Studio settings for this** (model loader → Show advanced settings): *Max Concurrent Predictions* at least `INBOX_AI_PARALLEL` (its default is 4, LM Studio 0.4.0+), and a *Context Length* of about 32768. Set these as the model's defaults (My Models → the gear next to the model). Settings picked only in the load dialog last until the model is unloaded. After an LM Studio restart or update, or when a model loaded on demand by an API call sits idle past its TTL (60 minutes by default), the next load uses the defaults instead.
- **The context is shared, and overrunning it stops every running call.** LM Studio's unified KV cache gives the calls running together one pool the size of the loaded context. When they overrun it, llama.cpp aborts all of them with `Context size has been exceeded.` (seen 2026-11-22: four calls failed together). So:
  - `/health` reads the loaded `context_length` and `parallel` from LM Studio's own `GET /api/v1/models` and reports `context`, `loaded`, and `parallel` (never more than LM Studio takes). The drawer shows the context.
  - The page sends only as many groups at once as fit in 85% of that context, counting each group at 3 characters a token plus the most it may write. If the context only fits one, it says so after the sort.
  - LM Studio's errors come back as codes: `context_full` (the shared pool overran), `context_small` (one group alone is too long), `lmstudio_failed` (its HTML "Internal Server Error", often while it loads or reloads the model; the page tries once more after 5 s).
  - On `context_full` or `context_small` with several groups running, the page drops to one group at a time and retries those groups, then says to raise the context. With one group running, it stops and shows LM Studio's message.
- If wegter-pc is asleep or LM Studio is closed, the dashboard says so and Copy for Claude still works.

## Read, unread and the daily counts

Triage marks most mail read in Gmail, so Gmail's read state can't tell whether you've actually looked at an email.
**Read** here means opened in the dashboard (`read_at`).

- **Highlights stay unread.** An important or personal email that triage keeps in the inbox is labeled but left unread in Gmail, so it stays bold until you open it here or mark it read (both mark it read in Gmail too). Archived highlights and everything else are marked read as before. The server decides this at the moment a batch is applied (after any review edits) and sends an explicit `keep_unread` for every email; Settings → "Keep highlights unread until you open them" turns it off. Sheet batches follow the same rule inside the script.
- The script remembers those threads and leaves them out of every export and the "waiting" count, so they aren't sorted again. New mail in the thread brings it back to be sorted. Sorted mail you mark unread here is remembered the same way.
- **Gmail and the dashboard stay matched.** Every Gmail counts check (every 10 minutes while the page is visible, and on Refresh) also asks the script which threads from the last 45 days are unread and which are in the inbox: a few searches, no per-thread reads. Sorted mail from that window is then matched. Read in Gmail → read here, and it counts for today. Archived in Gmail → out of the inbox. Marked unread in Gmail, or a reply arrived → unread here again. When that changes anything, the page reloads its list and counts.
- Opening an email here saves the read before Gmail is asked to mark the thread read, which takes a few seconds. So Highlights, or any other view opened meanwhile, already shows it read. If Gmail can't be told, the read still counts, and the row keeps saying the thread is unread in Gmail.
- Mark unread clears `read_at` and marks the thread unread in Gmail.
- A row looks unread only while it's waiting on you: unopened and still in the inbox, a highlight, or unread in Gmail. Mail triage archived and marked read never looks unread, and label counts follow the same rule.

Daily counts come from `inbox_events` by local day: sorted, read (distinct emails), and archived/trashed.

## API (owner JWT unless noted)

| Method | Path | |
|---|---|---|
| GET | `/inbox/health` | public |
| GET | `/inbox/summary` | today, 14 days, highlight counts, labels, pins, latest/running batch, cached Gmail counts (no Apps Script call) |
| GET | `/inbox/messages?view=highlights\|recent\|sorted\|pinned\|inbox\|all&label=&q=&limit=&offset=` | `recent` = sorted in the last 7 days, newest sort first (`unread`, the old name, still answers) |
| GET | `/inbox/messages?view=highlights\|recent\|sorted&sort=b12,b3:1729000000-1729000420` | only mail from those sorts, newest sort first (other views ignore `sort`). In Highlights, a chosen sort shows all its highlights, read or old |
| GET | `/inbox/sorts?view=highlights\|recent\|sorted&limit=&offset=` | the sorts to choose from, newest first: `key`, `at`, `source`, `count`, `in_inbox`, `highlights`, `summary`. A sort is one batch; imported history is split into its separate runs (sort times more than 10 minutes apart). `recent` = the last 7 days; `highlights` = sorts that have any |
| GET | `/inbox/live?refresh=1` | Gmail's inbox right now, merged with dashboard state (cached 45 s) |
| GET | `/inbox/status?refresh=1` | inbox unread + waiting to sort, and matches recent mail to Gmail's read and inbox state (cached 5 min). `synced` = rows changed by this check, `changed_at` = when Gmail last changed something |
| GET | `/inbox/thread/<id>?refresh=1` | full thread, cached 30 min, stale copy if Gmail is unreachable |
| POST | `/inbox/actions` `{ids, action, labels?}` | read, unread, pin, unpin, archive, inbox, star, unstar, trash, add_labels, remove_labels |
| GET/PUT | `/inbox/settings` | prompt, people, labels, batch_size, query, review_first, keep_people_in_inbox, keep_highlights_unread, block_images |
| GET | `/inbox/labels` | Gmail labels + labels used by triage |
| POST | `/inbox/triage/export` `{limit?}` | `text` to paste into Claude; `prompt` + `blocks` for wegter-pc |
| POST | `/inbox/triage/apply` `{json}` or `{actions, summary}`, `source`, `review?` | 202 + applying batch, or 201 + review batch |
| GET | `/inbox/triage/batches`, `/inbox/triage/batches/<id>` | |
| POST | `/inbox/triage/batches/<id>/apply` `{actions?, skip?}` / `…/discard` | finish a review |
| POST | `/inbox/import` | Rollup sheet → history (incremental) |
| GET | `/inbox/connection` | ping the script |
| POST | `/inbox/ingest` | **HMAC** from Apps Script: `X-Inbox-Timestamp`, `X-Inbox-Signature` = hex HMAC-SHA256(secret, ts + "." + body) |

Calls to the script are signed the same way (`{"ts","payload","sig"}`, five-minute window, replays refused). Both
sides send ASCII-only JSON, so signatures never depend on text encoding.

## Troubleshooting

When a Gmail call fails, the dashboard shows the reason in a red banner, and Settings → Connection shows it too.
Apps Script failures come back as **424**, never 502/504. Cloudflare replaces any 502/504 from the server with its
own page, which has no CORS headers, so the browser would only report "CORS error".

| Message | Fix |
|---|---|
| Dashboard API is off | Run `setupDashboard()` in the Apps Script editor. |
| Bad signature | `GMAIL_SCRIPT_SECRET` doesn't match the script's secret. Copy the `GMAIL_SCRIPT_SECRET=` line from `setupDashboard()` again and restart the server. |
| Google refused the request (HTTP 401/403) | The web app's "Who has access" isn't "Anyone". Deploy → Manage deployments → ✏️ → Who has access: Anyone → Deploy. To keep your existing link private, add a second deployment set to Anyone for the dashboard only, and put its URL in `GMAIL_SCRIPT_URL`. |
| GMAIL_SCRIPT_URL is the test URL / has an account segment | Use the deployment's Web app URL: `https://script.google.com/macros/s/…/exec`, with no `/dev` and no `/u/0/`. |
| Sent back a web page instead of JSON | The web app wasn't redeployed after adding `dashboard-api.gs` (Manage deployments → edit → New version), or its access isn't "Anyone". |
| Timestamp outside the allowed window | The server's clock is off by more than 5 minutes. |
| Couldn't reach Apps Script | Check `GMAIL_SCRIPT_URL` ends in `/exec`. |
| Gmail's daily limit is used up ("Service invoked too many times for one day: gmail") | Apps Script gives a personal Google account 20,000 Gmail reads a day across all of its scripts, and frees them up within 24 hours. The dashboard checks Gmail every 10 minutes and only while its tab is visible, the server caches those numbers for 5 minutes (the live inbox for 2), and after a quota error it stops background calls for 30 minutes and shows the last counts. The script reads remembered highlights in one batch, not one read each. If it still happens, look for other scripts on the account that read Gmail (script.google.com → My Projects → Triggers). |
| A new feature says "Can't reach the server" while the rest of the dashboard works | The Surface is still running the previous version, so the new route 404s and the browser reports the failed CORS preflight as unreachable. Check the run-server window for a failed auto-deploy pull (local changes or a diverged branch), or run `git pull` there and restart run-server.ps1. |

## Tests

- `python -m pytest tests/test_inbox.py tests/test_inbox_local_ai.py`: the blueprint against a fake script, and the wegter-pc endpoint against a fake LM Studio.
- In the script repo, `node --test tests/run-tests.js` runs the real `.gs` files under Node with fake Gmail and Sheets.
- `node tests/gas-sim.js serve 8765` stands in for the deployed web app, for end-to-end runs.
