# SkyBot WebEx — Developer Wiki

UMBC Observatory bot for WebEx. Manages observing session spaces, weather checks, and shift scheduling.

---

## Table of Contents

1. [Architecture Overview](#1-architecture-overview)
2. [How Messages Flow](#2-how-messages-flow)
3. [Scheduled Jobs](#3-scheduled-jobs)
4. [Session Lifecycle](#4-session-lifecycle)
5. [Session State Persistence](#5-session-state-persistence)
6. [Commands Reference](#6-commands-reference)
7. [Authorization](#7-authorization)
8. [Configuration & Environment](#8-configuration--environment)
9. [Data Files](#9-data-files)
10. [Shared Modules](#10-shared-modules)
11. [Recovery Procedures](#11-recovery-procedures)
12. [WebEx-Specific Quirks](#12-webex-specific-quirks)
13. [Known Gaps vs Discord Bot](#13-known-gaps-vs-discord-bot)

---

## 1. Architecture Overview

```
webex_main.py       — SkyBotWebEx class: all command logic, scheduled tasks, session management
webex_client.py     — Thin wrapper around webexteamssdk (send messages, manage spaces/members)
session_manager.py  — SessionManager: posts to session spaces
                    — SessionStateManager: reads/writes sessions.csv (tracks active sessions)
events_manager.py   — EventsManager: posts event cards to the Events space
                      (observatory events: open house, tours, timesheets — NOT observing sessions)
webhook_server.py   — Flask app: receives incoming WebEx webhook POSTs, routes to bot
WeatherCompiler.py  — Fetches NOAA + ClearOutside data, computes cloud cover forecasts
ScheduleReader.py   — Reads/writes one weekly schedule file (one per schedule cycle)
rosters.py          — Reads the operator roster and saves roster files atomically
ai_gateway.py       — Sends text requests to the UMBC LiteLLM gateway
wiki_pages.py       — Searches the local DokuWiki page tree
htmlParser.py       — Scrapes NOAA and ClearOutside HTML pages
list_spaces.py      — Utility: prints all teams/spaces the bot is in (for finding space IDs)
create_events_space.py — Utility: creates the standalone "Events" space (idempotent)
test_scheduled_jobs.py — Offline logic checks for the scheduled jobs (fake weather/client/dates)
```

**Entry point:** `webex_main.py → main()` starts Flask (blocks main thread) and APScheduler (background thread). The webhook server and scheduler run concurrently.

**Process model:** Single process. Flask serves the webhook endpoint on the main thread; APScheduler runs scheduled jobs on a background thread. No async — everything is synchronous.

**Instance lock:** `main()` calls `_acquire_instance_lock()` which binds a loopback socket on port 47382. If a second instance tries to start, it fails to bind and exits immediately. This prevents double-posting from concurrent scheduler runs (e.g. if the bot is started twice without stopping the first).

---

## 2. How Messages Flow

```
WebEx cloud
  │  POST /webhook  (message created event)
  ▼
webhook_server.py → webhook_handler()
  │  1. Verifies the WebEx signature and checks for a message creation event
  │  2. Ignores messages from the bot itself (checks personId vs bot_id)
  │  3. Fetches the full message via get_message(message_id)
  │  4. Uses the sender, space, message text and parentId from the fetched message
  ▼
webex_main.py → SkyBotWebEx.handle_message()
  │  1. Strips "skybot " prefix if present
  │  2. Bare "skybot" → treated as "help"
  │  3. Dispatches to _cmd_* method based on command text
  ▼
_cmd_* method → WebExClient.send_message() → WebEx API
```

**Threading note:** `parentId` is passed through the whole chain. When the bot is mentioned inside a session space (which is itself a top-level room), `parentId` is None and `room_id` is the session space ID. The bot uses `room_id` to identify which session space a command came from.

---

## 3. Scheduled Jobs

All jobs run via APScheduler `BackgroundScheduler` with `CronTrigger`. Times are **UTC**.

### daily_check — 12:05 UTC every day

1. Fetches the latest forecast and calls `_check_session(day, wc)` for tonight and the next two nights.
2. Writes updated state to `sessions.csv` using each session's date.
3. Posts a 3-line GO/Looks bad/Cancelled summary to the Shift Calling space (`WEBEX_SHIFT_CALLING_SPACE_ID`).

An admin can run the same check on demand with `@skyBot check sessions`. The bot acknowledges the request and replies with the three-night summary or an error in the same space or thread.

**`_check_session(day, wc)` logic:**
```
should_cancel = (day == 1) OR (session date is Sat/Sun AND today is Fri or later)

If no session space exists for this day:
    If weather is clear AND not manually cancelled → create session space
    Else → mark is_clear=False; if should_cancel → also mark is_cancelled=True
If session space already exists (and not cancelled):
    Post weather update inside the space
    If still clear → post Status: GO + observing hours
    If now cloudy AND should_cancel → post Status: CANCELLED, mark is_cancelled=True
    If now cloudy (days 2-3, weekday) → post "Looks bad"
```

The `should_cancel` rule mirrors Discord's `checkThread`: bad weather on the day of
the session cancels it outright, and weekend sessions are cancelled from Friday on
(no further daily checks would happen before them).

### obs_sess_check — 15:05 UTC every day

Checks only **day 1** (tonight).

```
If today's session is marked clear AND a space exists:
    Post weather update (ccForecast) inside the session space
    If still clear → post observing hours
    If now cloudy → post Status: CANCELLED inside space, mark is_cancelled=True
    Post "YYYY-MM-DD evening check: GO/Cancelled" to the Shift Calling space
    Append "YYYYMMDD GO" or "YYYYMMDD NO-GO" to report.txt (mirrors Discord's log)
Write sessions.csv
```

**Note:** The 15:05 check can cancel but cannot create — it only acts if a session space already exists.

### timesheets_reminder — Mondays 08:00 (self-gated to biweekly)

Posts a **TIMESHEETS DUE** card (with the Add to Google Calendar button) to the Events space every other Monday. The cron fires every Monday; the method gates itself to biweekly:

```
today.weekday() != 0                          → skip (not Monday)
((today - TIMESHEETS_ANCHOR).days // 7) % 2    → 0 = due week, 1 = off week
```

`TIMESHEETS_ANCHOR = 2026-08-24` (a known due Monday, from the original Discord event).
To shift the cadence, change the anchor to any due Monday.

WebEx messages can't recur natively, so the weekly cron job posts each occurrence's card.

---

## 4. Session Lifecycle

### Creation (automatic)
1. `daily_check` runs at 12:05.
2. `WeatherCompiler.ccAverage(day)` returns a boolean array; index 0 is True if there is a ≥4-consecutive-hour block with <30% cloud cover.
3. If clear: `_create_session_thread(day, wc)` is called.
   - Looks up that night's shift schedule from its cycle's schedule via `ScheduleReader.getSchedule(weekday)`.
   - Builds operator message with `<@personEmail:x@umbc.edu>` mentions.
   - Creates a new WebEx Space titled `Obs Ses YYYY-MM-DD` inside Observatory-General (Staff).
   - Adds each scheduled operator as a space member.
   - Posts operator assignments.
   - Posts initial weather forecast (`ccForecast`).
   - Posts shift roster to `WEBEX_SHIFT_TRADING_SPACE_ID`.
   - If any shift is unassigned, posts an "Open shifts needing coverage" callout to the
     Shift Trading space (`_needed_shifts`) — WebEx has no operator role to ping.
4. `state.set_session_for_day(day, parent_id=space_id, is_clear=True)` stores the space ID.

### Creation (manual)
Command: `create session YYYY-MM-DD` (admins only).
- Date must be today, tomorrow, or day after (days 1–3).
- Checks that no space already exists for that day.
- Calls same `_create_session_thread` logic as automatic creation.

### Daily update (existing session)
On subsequent `daily_check` runs: if a space already exists and is not cancelled, posts updated weather + GO/Looks bad status inside the space.

If a staff-team space titled `Obs Ses YYYY-MM-DD` already exists but isn't recorded in `sessions.csv`, the check adopts it (records its ID) and posts the update there instead of creating a duplicate. `create session` does the same.

### Evening update
`obs_sess_check` at 15:05 re-checks tonight only and posts an updated forecast + observing hours or cancels.

### Cancellation (manual)
Command: `cancel` — must be sent **from inside** the session space (not from the main observing space).

1. `find_day_by_parent_id(room_id)` finds which day this space belongs to.
2. Sets `is_cancelled=True`, `is_clear=False`.
3. Posts Status: CANCELLED inside the session space.
4. Writes `sessions.csv`.

**Archiving:** skyBot does NOT auto-archive cancelled session spaces (decision 2026-08-20).
Admins send `@skyBot archive session` inside the session space. SkyBot verifies the staff team and dated session title, then requests moderator access if needed. If Webex denies promotion, a space moderator must promote SkyBot before an admin retries. SkyBot removes every other space membership, including the requesting admin, and checks that only SkyBot remains before archiving. SkyBot needs its moderator membership to send the archive request. These removals apply only to the session space. If a removal fails, the space stays open and completed removals stay in effect. An admin can rejoin the space and retry. SkyBot sends the result by DM. Archived dates within the tracking window are skipped by weather checks and session creation.

### Cancellation (automatic — weather)
- `daily_check` at 12:05: if weather turns bad and `should_cancel` applies (day-of session, or weekend session from Friday on), posts Status: CANCELLED in the space and sets `is_cancelled=True`.
- `obs_sess_check` at 15:05: if cloud cover is too high, calls `post_status_cancelled()` on the session space, sets `is_cancelled=True`, and reports "Cancelled" to the Shift Calling space.

### Uncancellation
Command: `uncancel` — must be sent from inside the session space.

1. Sets `is_cancelled=False`, `is_clear=True`.
2. Posts "Observing session has been uncancelled." inside the space.
3. Re-posts the current operator schedule (so members can see who's on after any trades).
4. @-mentions the schedule coordinator (`SCHEDULE_COORDINATOR_EMAIL`) to recreate the
   calendar shifts (skyBot does not manage shift calendar events itself — see Section 13).
5. Writes `sessions.csv`.

---

## 5. Session State Persistence

**File:** `data/sessions.csv`

**Format:** 4 rows (one per day slot), columns: `space_id,date,is_clear,is_cancelled,archived`

```
Y2lzY29zcGFyazov...,2026-06-29,1,0,0   ← day 1 (today)
,2026-06-30,0,0,0                        ← day 2 (empty space_id = no session)
,2026-07-01,0,0,0
,2026-07-02,0,0,0
```

**`SessionStateManager` internals:**
- Session records are keyed by date. Saving retains tonight and the next three nights.
- `get_session_for_day(day)`: returns dict with `parent_id`, `is_clear`, `is_cancelled`, `archived`, `date`. `day` is 1-indexed.
- `set_session_for_day(day, ...)`: updates only the fields explicitly passed (None = no change).
- `find_day_by_parent_id(space_id)`: returns 1–4 or None. Used by cancel/uncancel to identify which day's session a command came from.

**On startup:** `read_sessions()` uses the date on each row to load `sessions.csv`. If the file is missing, it creates it with all-empty state.

---

## 6. Commands Reference

### General commands (anyone can use)

| Command | What it does |
|---|---|
| `ping` | Shows the hostname, `skybot.service`, and the current service start time from systemd. A manual run reports that service timing is unavailable |
| `help` | Plain-language guide for everyone: weather, sessions/shifts, what the bot does automatically |
| `help issue` or `issue help` | Shows the reporting guide and a worked example. Available inside an open draft. |
| `issue DESCRIPTION` | Starts a support ticket draft. Mention SkyBot in each reply in the same thread to add observations or corrections. |
| `issue submit` | Files the reporter’s displayed draft in CSST-Observatory and returns a card with the RT ticket number and link. |
| `issue cancel` | Discards the reporter’s unfiled draft in that thread. |
| `help admins` | Lists all admin commands |
| `graph` | Sends the NOAA 48-hour weather forecast image |
| `details` | Posts cloud cover tables (18:00–05:00) for the next 3 nights as one message |
| `details today` | Same but only tonight |
| `details extended` | Cloud cover 18:00–10:00 (includes morning hours) |
| `schedule` / `schedule next` / `schedule YYYY-MM-DD` | Shows the weekly schedule for this cycle, the next cycle, or the cycle containing that date, as a grid of usernames (MS columns only while midnight shifts run), plus one-night changes from `claim`/`trade`/`drop`. Anyone can run it; only this cycle and the next can be shown |
| `roster` | Everyone on the live Observatory-General (Staff) team, once per account. Shows first name (username) and roles. |
| `operators` | First names and usernames of telescope operators grouped by experience: trainee, beginner, intermediate, and expert. |
| `admins` | People with permission to manage SkyBot. |
| `external` | Guests on the staff team registered with `external add`. |
| `sessions` | Lists session status (GO/Cancelled/Pending/None) for today + next 3 days |

All general commands work from any space the bot is in. Wherever a command asks for a UMBC
username, the full `@umbc.edu` address works too. A bare username denotes a UMBC account.
Use the full address to identify an outside account on commands that accept one.

An unrecognized command gets a short reply pointing to `help`.

### Issue Reporting

Start a report with `@skyBot issue DESCRIPTION` in any space SkyBot can use. The person who
sends this message owns the draft. SkyBot uses the details in that command and the reporter’s
subsequent addressed replies in the same thread. In a group space, select the SkyBot mention
on every update. The reporter can reply naturally, for example `@skyBot Only the east door is affected.`
The bot combines these observations with earlier questions and answers and can consult local
DokuWiki pages. Only `@skyBot issue submit` files the displayed draft. Use `@skyBot issue cancel`
to discard it.

RT receives a short subject, summary, reporter attribution, and plain-text copies of the human
report messages with credentials redacted. The space and the opening command are clickable links.
When applicable, include the observing session’s link or `Obs Ses YYYY-MM-DD`. In a dated session
space the source space doubles as the session link. The threaded receipt includes the RT number,
summary and an Open ticket button.

RT links use the public HTTPS address from `WEBHOOK_URL`. A browser GET on the existing
webhook path with a space UUID and optional message UUID redirects to the Webex app.
The reader needs access to the destination space. For an older ticket containing
`https://web.webex.com/spaces/SPACE_UUID?activityId=MESSAGE_UUID`, the equivalent app
link is `webexteams://im?space=SPACE_UUID&message=MESSAGE_UUID`.

Drafts and receipts persist in `data/issue_reports/`. New tickets use RT’s `RefersTo` link to
the opening issue message for recovery after an interrupted submission. SkyBot can also find
older tickets by their subject reference. Send `@skyBot issue` in the thread to check an
uncertain result. If no match is found, check RT before sending `@skyBot issue submit` again.

### Obs AI

In **Obs AI**, send `@skyBot ask QUESTION` to ask the UMBC AI gateway. SkyBot checks
the exact configured WebEx space ID before making any gateway request. Any member of
that space can use the command. Each question includes the current session statuses,
shift assignments for tonight and the next two nights (usernames only), and SkyBot's
command help.

Answers render in WebEx Markdown. The footer shows input, output, and total tokens when the gateway provides
usage data. Input includes the question, instructions, and reference text sent to the
model. If the gateway leaves out the total, SkyBot adds the input and output counts.

Send `@skyBot ask usage` in **Obs AI** to see the last successful run's cost and the configured
API key's current UMBC AI Gateway cycle spend in US dollars and cents. The command makes no model
call. SkyBot reads the last run cost from its transcript and the cycle spend and budget from
`GET /key/info`. The running spend covers all calls made with that key and can lag the latest
call while the gateway records it. When the gateway supplies a positive cycle budget, the command
shows how much of it has been used as an amount and a percentage. Figures show as unavailable
when the necessary usage data or configured budget cycle is missing.

SkyBot searches regular `.txt` DokuWiki pages in `/var/www/html/data/pages/` and
includes relevant excerpts with their page IDs. Include a page ID in double brackets,
such as `[[observing:setup]]`, to search that page specifically. The SkyBot service account
needs read access to the page files and traversal access to their directories.

Create `genai/guardrails.md` from the example or write your own UTF-8 instructions.
SkyBot reads it on each request and waits for a readable, nonempty file before
contacting the gateway. The file is ignored by git. The model receives text only and
has no access to files or tools. SkyBot refuses symlinks for the guardrails and wiki
page files, removes the configured gateway key, WebEx token, and recognizable
credential fields from model input and replies, and leaves questions out of the
command log. The gateway key goes in the request's HTTPS authorization header.

SkyBot records each gateway exchange in `data/obs_ai.jsonl`, with a UTC timestamp,
username, redacted question, full redacted answer or gateway error, and token usage
and run cost when available. The file is git-ignored and created with mode `0600`. Log write errors
go to the service log, and SkyBot still sends the reply.

**`skybot` prefix:** In group spaces, users @mention the bot, which WebEx strips. The bot also explicitly accepts a `skybot` prefix and strips it. Bare `skybot` with no command → `help`.

### Admin-only commands

Require the sender's WebEx account to have admin access.

| Command | What it does |
|---|---|
| `check sessions` | Runs the 12:05 weather and session check on demand for tonight and the next two nights, with the usual session creation, cancellation, and Shift Calling updates |
| `archive session` | Request moderator access, remove all other members and archive the current dated session space in Observatory-General (Staff) |
| `create session YYYY-MM-DD` | Manually creates a session space for today/tomorrow/day after |
| `trade YYYY-MM-DD SHIFT USERNAME\|EMAIL` | Trades a shift for that night (shift owner, or any admin); updates the roster, space membership, posts announcement |
| `claim YYYY-MM-DD SHIFT` | Operators and admins can take an open shift for themselves (see below) |
| `drop YYYY-MM-DD SHIFT` | Give up a shift so coverage is requested (shift owner, or any admin); see "Shift changes" |
| `cancel` | Cancels today's session (must be sent from inside the session space) |
| `uncancel` | Uncancels a cancelled session (must be sent from inside the session space) |
| `leave space` | Removes SkyBot from the group space where an admin sends the command |
| `auto ms` | Midnight shifts follow the handbook calendar (the default); persists to config.csv |
| `enable ms` / `disable ms` | Force midnight shifts on or off for every night until `auto ms`; persists to config.csv |
| `schedule [next\|YYYY-MM-DD] DAY SHIFT USERNAME` | Updates the weekly schedule of this cycle (or the next cycle, or the cycle containing that date); e.g. `schedule next mon ES1 broslin1` |
| `hours USERNAME YYYY-MM-DD` | DMs the admin a shift breakdown and total for the Sunday–Saturday week containing the date |
| `@operators MESSAGE` | Posts an announcement in Shift Calling mentioning every rostered operator present, including trainees. In a group, mention SkyBot first and type `@operators` literally. In a DM, start with `@operators`. |
| `permissions true-up` | Checks the live team, operator roster, admins and guest list. Everyone receives a Crew Lounge invite. Operators, admins and guests also receive Observing Plans invites. Restores missing memberships, preserves existing access and reports failures by username and space. |
| `external remove EMAIL` | Fully removes a registered guest, including their original guest rooms still visible to SkyBot. |
| `member remove USERNAME` or `member remove EMAIL` | Fully removes a teammate, including someone added directly in Webex. Revokes the staff team membership, configured roster spaces, visible observing sessions, and all SkyBot roles. |
| `member add USERNAME` | Adds the UMBC user to the staff team and General, Events, Training, Obs AI, and Crew Lounge. Repeat to retry missing invitations. |
| `external add EMAIL` | Adds the guest to the staff team, General, Crew Lounge, Observing Plans, and existing observing-session spaces. Guests can post. Retries use the rooms from the first add. Future sessions receive no automatic guest invitations. |
| `operator add USERNAME` | Starts a new operator as a trainee and adds them to Observatory-General (Staff) using `USERNAME@umbc.edu`. Joining includes General. SkyBot also invites them to Obs AI, Events, Shift Calling, Shift Trading, Training, Observing Plans, and Crew Lounge. Repeat to retry missing memberships at the existing roster level. |
| `operator remove USERNAME` | Removes a trained operator or trainee from the roster. They keep their Webex team membership and existing assignments. |
| `operator level USERNAME trainee\|beginner\|intermediate\|expert` | Changes an operator's level |
| `link session YYYY-MM-DD SPACE_ID` | Re-links the bot to an existing session space (recovery if sessions.csv is out of sync) |
| `event add\|cancel YYYY-MM-DD HH:MM[-HH:MM] <title>` | Adds or cancels an observatory event (open house, tour, etc.) on the Events space |

Send `@skyBot leave space` inside the old group space. The space and its messages stay in
WebEx. The command skips blocked teams. Use it on spaces SkyBot no longer needs to update.
If SkyBot is still tracking a session linked to that space, it will keep the saved space ID.

### Director-only commands

| Command | What it does |
|---|---|
| `admin add USERNAME` | Gives `USERNAME@umbc.edu` admin access and invites them to Observing Plans and Crew Lounge |
| `admin remove USERNAME` | Revokes admin access. For an existing admin outside UMBC, supply the full email address |

### `event add` / `event cancel` command detail

Format: `event add|cancel YYYY-MM-DD HH:MM[-HH:MM] <title>`

- Time may be a single start (`18:00`, defaults to a 1-hour event) or a range (`18:00-20:00`).
- Title is everything after the time (spaces allowed).
- **add:** posts an Adaptive Card to the Events space (`WEBEX_EVENTS_SPACE_ID`) showing the title,
  when, and where, with an **Add to Google Calendar** button. The button just opens a Google
  Calendar link with the event filled in (no Google account or API access is needed on the bot's
  side). Times are read as `America/New_York` (`EVENT_TIMEZONE` in `events_manager.py`). Clients that
  can't show cards see a one-line text version. Without the Events space set the command still
  confirms, but no card is posted.
- **cancel:** posts a red "CANCELLED" card with no button. The earlier card is not removed.
- The title keeps the capitalization you typed.
- For observatory happenings only — NOT observing sessions. The biweekly TIMESHEETS DUE
  reminder ([Section 3](#3-scheduled-jobs)) uses the same path automatically.

### `trade` command detail

Format: `trade YYYY-MM-DD SHIFT USERNAME|EMAIL`

Valid shifts: ES1, ES2, MS1, MS2, GS1, GS2. Date must be within the next 3 days and have an existing session space.

Behavior:
1. Verifies sender owns the shift OR is an admin (mods can trade any shift). Not limited to admins otherwise.
2. Removes old operator from the session space if they have no other shifts that day.
3. Adds new operator to the session space.
4. Posts announcement with @mentions inside the session space.
5. Re-posts the full updated operator schedule in the session space.
6. Confirms the trade in the channel where the command was sent.

### `claim` command detail

Format: `claim YYYY-MM-DD SHIFT` — usable by operators of any level and by admins. SkyBot matches roster emails case-insensitively. Works from any space the bot is in. The open-shift callout in Shift Trading shows the exact command. Trades can go to anyone eligible to claim.

Nobody can hold both shifts of a pair on the same night (ES1/ES2, MS1/MS2, GS1/GS2), since the two overlap in time; `claim` and `trade` refuse it, including trades by admins. Shifts from different pairs (for example GS1 and ES2) are allowed. The same rule applies to the repeating weekly `schedule` command, which refuses to put a username on both shifts of a pair on the same weekday.

Each pair needs at least one Intermediate or Expert once both spots are filled. Operators can claim either slot, 1 or 2. Both `roster` and `operators` display this rule. Weekly schedule edits check the recurring
assignments and any upcoming one-night changes they affect. Claims and trades check who's assigned
on the requested night. Changing someone to `trainee` or `beginner` requires fixing any conflicting upcoming
assignments in the current or next cycle first.

Only open shifts ("Operator needed") can be claimed; an assigned shift is refused with a pointer to `trade`. The sender is added to the session space, an announcement is posted there with the updated roster, and the sender gets a confirmation.

### Shift hours (`shifts.py`)

Shift hours follow the UMBC Observatory Handbook, Appendix A. `shifts.py` holds it as plain data: `CLASSES` (for each class of night, the ES1 start time, when the night ends, and each shift's start offset and length, in local clock time) and `TRANSITIONS` (the calendar of when the class changes). There is no sunrise/sunset calculation and no rounding: the class for a date comes only from the calendar. The session roster, the "Updated schedule" re-post, and the open-shift callout show each shift's hours, for example `ES1 (16:00-21:00)`.

| Class | Starts (closest Monday to) | ES1 starts | Ends | Midnight shifts |
|---|---|---|---|---|
| 9-10 hours | 26 May | 19:30 | 06:00 | no |
| 11 hours | 26 Aug and 28 Apr | 18:45 | 06:30 | no |
| 12 hours | 23 Sep and 24 Mar | 18:00 | 07:00 | no |
| 13 hours | 28 Oct and 24 Feb | 17:00 | 07:00 | yes |
| 14-15 hours | 25 Nov | 16:00 | 07:30 | yes |

Each change takes effect on the Monday closest to its date every year (Monday to Thursday round back, Friday to Sunday round forward). These are the dates in the handbook's Table 2, so FY2025 matches it exactly, and later years shift by at most three days. For example, in 2025 the 11-hour class begins Monday 25 Aug instead of Tuesday 26 Aug. To change the calendar or the hours, edit `TRANSITIONS` or `CLASSES`.

Midnight shifts follow the same calendar in `auto` mode (the default): MS1/MS2 appear in the roster, open-shift list and shift log only during the 13-hour and 14-15-hour classes (late October to late March). `enable ms` / `disable ms` force them on or off for every night, and `auto ms` returns to the default.

### Shift changes: `drop`, the change log, and admin DMs

`drop YYYY-MM-DD SHIFT` gives up a shift (for tonight and the next two nights, like `trade`/`claim`). The shift's owner can drop their own, and an admin can drop anyone's. The shift becomes open ("Operator needed"), the person is removed from the session space unless they hold another shift that night, and a **Coverage needed** notice with the exact `claim` command is posted in the session space and in Shift Trading.

Every change to a shift is recorded in `data/shift_changes.csv` (git-ignored) and sent as a WebEx direct message to every admin except the one who made it. That covers `claim`, `trade`, `drop`, and edits to the repeating weekly schedule with `schedule`. Columns:

| Column | Meaning |
|---|---|
| `time` | When the change was made (server local time) |
| `when` | The night (YYYY-MM-DD), or `every Mon (cycle 2026-12-21)` etc. for a weekly schedule change |
| `shift` | ES1, ES2, MS1, MS2, GS1, GS2 |
| `action` | `claim`, `trade`, `drop` or `schedule` |
| `old_operator` / `new_operator` | Email, blank when the shift was or became open |
| `by` | Who ran the command |

A problem writing the log or sending a DM is logged and never stops the command. A DM that WebEx rejects is reported in the service log.

### One-night overrides

Trades and claims apply to that night only; the weekly schedule is unchanged. Overrides are stored in `data/shift_overrides.csv` (`date,shift_index,email`), survive restarts, and are dropped once the date passes. The roster, open-shift callouts, and the "Updated schedule" post all include them.

### Shift log (`data/shift_log.csv`)

A CSV for reporting on shifts that could have been held. Every night, one row per shift (MS1/MS2 only on nights that have midnight shifts):

| Column | Values |
|---|---|
| `date` | Night (YYYY-MM-DD) |
| `shift` | ES1, ES2, MS1, MS2, GS1, GS2 |
| `operator` | Email, blank if nobody is assigned |
| `weather_call` | `GO` or `CANCELLED` (the session's final status) |
| `outcome` | `staffed` (GO, operator assigned), `unfilled` (GO, nobody signed up), `cancelled` (session cancelled, whether by weather or manually) |
| `missed` | `1` for `unfilled` and `cancelled`, `0` for `staffed` |

Rows for tonight are rewritten whenever tonight's status changes (the 12:05 check, the 15:05 check, `cancel`, `uncancel`, `create session`, and any `claim`/`trade` for tonight), so the last write before midnight is the final record. Nights the bot never saw (for example, it was down for the whole day) have no rows. The file is git-ignored; copy it off the server for reporting. A failure to write it is logged and never interrupts a command or job.

For example, `hours h188 2026-12-12` reports December 6–12. Each overnight shift belongs to its observing date, including Saturday shifts that end on Sunday morning. The report uses completed handbook windows for shifts logged as staffed, excludes missed shifts, and counts overlapping time once in the total. A staffed shift without handbook hours is listed separately and contributes no hours. The log records assignments and session status. It does not track actual attendance.

### Schedule cycles and the `schedule` command

The schedule is kept per **schedule cycle**: about a month (four or five weeks), starting on a Monday. The cycles are the rows of the handbook's Table 2 (`CYCLES` in `shifts.py`), each starting on the Monday closest to its date every year. Each cycle has its own weekly schedule, so an edit applies only to that cycle. A cycle that was never filled in has every shift open ("Operator needed"); a new cycle does **not** start as a copy of the last one.

Format: `schedule [next|YYYY-MM-DD] DAY SHIFT USERNAME` (admins only)

- Cycle (optional): leave it out for this cycle, `next` for the next cycle, or any date inside a cycle. Only this cycle and the next one can be edited, so schedules can be prepared before a cycle starts.
- DAY: mon/tue/wed/thu/fri/sat/sun (or full name)
- SHIFT: ES1/ES2/MS1/MS2/GS1/GS2
- USERNAME is the short username from `operators`, such as `broslin1`.
- Each fully staffed pair on a weekday needs an Intermediate or Expert, and each person can hold only one shift in the pair.

Edits are saved immediately to that cycle's file in `data/schedules/` (named by the cycle's first night) and take effect for any session space created afterwards. Anyone can view with `schedule`, `schedule next`, or `schedule YYYY-MM-DD`.

**Running out of schedule:** the daily summary adds a reminder when this cycle ends within 5 days and nobody is scheduled for the next cycle yet (`schedule next ...`), and when the current cycle has nobody scheduled at all. It repeats every day until the schedule is filled in.

**First run after upgrading:** the old single `data/schedule.csv` seeds the current cycle once, so existing assignments carry on; later cycles start empty. That file is not used again.

---

## 7. Authorization

The Director is `proutyr1@umbc.edu` and always has admin access. Only that
account can grant or revoke access from WebEx. The `admins` command lists the
current admins by username.

SkyBot uses the comma-separated `ADMINS` emails in `.env` until the Director
makes the first change. SkyBot then saves the updated list to the git-ignored
`data/admins.csv` and reads that file on later startups. Every WebEx change takes
effect immediately.

```
ADMINS=admin1@umbc.edu,admin2@umbc.edu,coordinator@umbc.edu
```

SkyBot generates a webhook secret when registering with WebEx at startup and verifies
the signature on every delivery. Authorization uses the sender email from the message
fetched through the WebEx API. Email matching is case-insensitive.

**`_check_admin(email, room_id, parent_id)`:** Called at the top of every admin command. Sends a permission error and returns False if not authorized; returns True if authorized. The command body only runs if it returns True.

This replaces Discord's role-based system. WebEx has no roles — all spaces are independent, so authorization must be done by email list.

---

## 8. Configuration & Environment

**File:** `.env` (copy from `.env.example` for a fresh deployment)

| Variable | Purpose |
|---|---|
| `WEBEX_BOT_TOKEN` | Bot access token from developer.webex.com |
| `WEBEX_SHIFT_CALLING_SPACE_ID` | "Shift Calling" space: daily check summaries and evening check status posts |
| `WEBEX_SHIFT_TRADING_SPACE_ID` | Space where shift rosters are posted when a session space is created |
| `WEBEX_EVENTS_SPACE_ID` | "Events" space for observatory event cards (open house, tours, timesheets); cards skipped if unset |
| `WEBEX_CREW_LOUNGE_SPACE_ID` | Crew Lounge space for all members. Accepts a bare UUID or API space ID. |
| `WEBEX_OBSERVING_PLANS_SPACE_ID` | Observing Plans space for operators, admins, and external members. Accepts a bare UUID or API space ID. |
| `WEBEX_TRAINING_SPACE_ID` | Training space for general members and operators. Use `list_spaces.py` to find the ID. |
| `RT_TOKEN` | RT API token with create and read access in CSST-Observatory. Set this in the service environment. |
| `OBS_AI_SPACE` | Exact WebEx space ID allowed to use `ask`. Use `list_spaces.py` after adding SkyBot to Obs AI |
| `GATEWAY` | HTTPS base URL for the LiteLLM gateway, for example `https://gateway.aws.genai.umbc.edu` |
| `APIKEY` | Gateway API key, kept in the server's `.env` |
| `AI_MODEL` | Gateway model ID. SkyBot can infer it if the key has access to exactly one named model |
| `WEBEX_OBS_TEAM_ID` | Optional API ID of Observatory-General (Staff). Without it SkyBot resolves the exact team name among its teams |
| `BLOCKED_TEAM_IDS` | Comma-separated team IDs the bot must never write to (posts to spaces in those teams are skipped and logged; those spaces are never adopted) |
| `WEBHOOK_URL` | Full public HTTPS URL that forwards to the bot's `/webhook` (e.g. `https://obs-web.rs.umbc.edu/webhook`); the bot registers it with WebEx exactly as written |
| `FLASK_PORT` | Port Flask listens on (default: 8080) |
| `ADMINS` | Comma-separated emails used until the Director saves the first admin change |
| `SCHEDULE_COORDINATOR_EMAIL` | Email of schedule coordinator (default: coordinator@umbc.edu) |
| `PERMANENT_SPACE_MEMBERS` | Comma-separated emails always added as members to every new session space |
| `DST_ACTIVE` | `True`/`False` — adjusts sunrise/sunset calculations for DST (default: True) |

**Runtime config file:** `data/config.csv` (created on first run, not tracked in git)

Single key-value used to persist the midnight shift mode across restarts (`auto`, `on` or `off`):
```
midnight_shifts_mode,auto
```
Read on startup by `_read_config()`. Written by `enable ms` / `disable ms` / `auto ms` via `_write_config()`. A leftover `midnight_shifts_enabled` line from older versions is ignored.

---

## 9. Data Files

All in `data/`.

### `sessions.csv`
Tracks active session spaces. 4 rows × 5 columns: `space_id,date,is_clear,is_cancelled,archived`. Written after every state change. See [Section 5](#5-session-state-persistence).

### `data/schedules/<cycle start date>.csv`
One file per schedule cycle, created by the bot and not tracked in git. Each is 7 days × 6 shifts = 42 data rows, separated by day-header rows.

Format per day:
```
MON
username1,email1@umbc.edu
username2,email2@umbc.edu
...  (6 shift rows: ES1, ES2, MS1, MS2, GS1, GS2)
```

If a shift is unassigned, the line is `1,1`. Read when the bot first needs that cycle; rewritten by the `schedule` command. The old `data/schedule.csv` is only the one-time seed for the current cycle.

### Team roster and external members

Anyone can use the four directory commands. For example, `Riley (riley) — General member` on `roster` means Riley
belongs to the team. `Jane (jane) — Operator · Trainee | Admin` means Jane is learning telescope operations
and can manage SkyBot. External members are guests. Both `roster` and `operators` use the username alone if Webex does not supply a first name. SkyBot reads current team
membership from Webex, so someone added in Webex appears on the roster too. The separate `operators`
and `admins` lists show who has those roles in SkyBot. Long listings arrive as a single text attachment. Operator announcements include only rostered
operators with active access to Shift Calling and omit pending removals. SkyBot reports missing
usernames to the sender. If the mention list exceeds the Webex message size limit, the remaining
mentions appear in replies in the same thread.

SkyBot saves each guest's email and the IDs of their original observing spaces in the git-ignored
`data/external_members.csv`. The session list includes existing rooms named `Obs Ses YYYY-MM-DD`
in the staff team that SkyBot can see. Repeating the add retries memberships for the original rooms
that are still open. A successful add grants ordinary posting access.

Only the Director can fully remove another admin. Roster removals protect the Director.
Use `operator remove` or `admin remove` for a role change while someone stays on the team.
Full removals process spaces first, then the team and saved roles. A failure can leave partial changes.
Retry the same removal command after checking the Webex error. Review remaining scheduled shifts
and permanent session invitations separately. `permissions true-up` repairs access according to current
rosters, including only the original visible session rooms for a guest. It preserves extra access and
Webex moderator roles. SkyBot records pending and completed removals in the git-ignored
`data/member_removals.csv`. True-up skips pending removals. A prior shift assignment or permanent
invitation cannot automatically add the person to a newly created session after removal.
Use a roster add command to enroll a returning teammate.

### `data/operator_roster.csv`

SkyBot creates this git-ignored file on its first startup with the existing entries
in `data/operators.csv`. The seed needs one UMBC username per row. Both files accept
an optional level (`trainee`, `beginner`, `intermediate`, or `expert`). The roster displays
`training` as **Trainee**. Older `trained` rows and rows with no level appear as **Beginner**.
An admin can assign experience with `operator level USERNAME LEVEL`.
SkyBot derives each email as `username@umbc.edu` and ignores email columns in older
files. The live roster is saved as `username,level`. Changes made through `operator add`, `operator level`, and `operator remove`
are saved immediately and survive restarts. Use `operators` to view the usernames by level.

### `config.csv`
See [Section 8](#8-configuration--environment).

---

## 10. Shared Modules

These live in this repository next to `webex_main.py`; the bot imports them directly.

### `WeatherCompiler.py`

Instantiated fresh per use (`wc = WeatherCompiler()`) — each instantiation fetches live data from NOAA and ClearOutside.

Key methods:
- `ccAverage(day)` — Returns a boolean array. Index 0 = True if there is a ≥4-consecutive-hour clear block (cloud cover <30%) from sunset to sunrise. Used to decide GO/no-GO.
- `ccForecast(day, extended)` — Returns a formatted markdown code block table of cloud cover by hour (NOAA + ClearOutside + temperature). `extended=True` adds 05:00–10:00 morning hours.
- `sunriseTime(date)` / `sunsetTime(date)` — Returns datetime. Used for observing window calculations.
- `getSunrise(day)` / `getSunset(day)` — Returns hour int, DST-adjusted.

**Performance note:** Each `WeatherCompiler()` instantiation makes 5 HTTP requests (3 NOAA pages + 1 ClearOutside + 1 temp page). Creating it once per scheduled job (not per command) is intentional.

### `ScheduleReader.py`

- `ScheduleReader(schedule_path, operators_path)` — one instance per cycle file.
- `readScheduleFile()` — Loads the schedule file into `self.schedule[day][shift]` = `[username, email]`.
- `getSchedule(weekday)` — Returns the 6-shift list for a given weekday (0=Monday).
- `changeSchedule(command)` — Parses a `skybot schedule ...` string, validates, rewrites the schedule file.

- `hasAssignments()` — True if anyone is scheduled; `writeBlank()` — writes a file with every shift open.

### `htmlParser.py`

Scrapes NOAA digital forecast pages and ClearOutside. Called internally by `WeatherCompiler.__init__()`. Not called directly by the bot.

---

## 11. Recovery Procedures

### Bot restarted / sessions.csv out of sync

**Symptom:** Bot starts up but `sessions.csv` has wrong or stale space IDs, or an empty file.

**Fix options:**
1. Use `link session YYYY-MM-DD SPACE_ID` to re-link the bot to an existing space (find the space ID from the WebEx app URL or via `list_spaces.py`).
2. Manually edit `sessions.csv`. Format: `space_id,YYYY-MM-DD,is_clear(1/0),is_cancelled(1/0),archived(1/0)`.
3. Use `create session YYYY-MM-DD` to create a fresh session space for the affected date (loses the old space but creates a new correct one).

### Wrong space IDs in .env

Run `list_spaces.py` (standalone utility in `skybot-webex/`) to list all spaces and teams the bot is currently a member of. Update `.env` accordingly.

### Webhook stopped working (URL changed)

1. Get the new public URL (it must end in `/webhook`).
2. Update `WEBHOOK_URL` in `.env`.
3. Restart the bot — on startup it calls `delete_all_webhooks()` then `create_webhook()` with the new URL automatically.


### Bot is not receiving messages

Check in order:
1. Is the bot process running? Flask will log incoming POST requests.
2. Is the `WEBHOOK_URL` reachable from the internet? Test by hitting `{WEBHOOK_URL}/health`.
3. Is the webhook registered? The bot prints the webhook ID on startup. If missing, check for a `WEBHOOK_URL not set` warning.
4. Is the bot a member of the space where messages are being sent?
5. If a command fails, the bot replies in chat with a short reason and the traceback goes to the service log. Every command is logged: `skybot <cmd> called from space <ID> by user <email>`, then `... delivered ...` when the handler finishes, or `... FAILED ...` (with a traceback) / `... not recognized ...`. Follow it with `sudo journalctl -u skybot -f`. A `called` line with no matching `delivered` line means the command didn't complete.

### Session space was created manually (outside the bot)

The bot has no knowledge of manually created spaces. Either:
1. Use `link session YYYY-MM-DD SPACE_ID` to link the bot to the manually-created space.
2. Use `create session YYYY-MM-DD` inside the observing space to have the bot create its own space (the old manually-created one will be orphaned).

### Midnight shift setting lost after restart

`enable ms` / `disable ms` / `auto ms` persist to `data/config.csv`. If the file is missing, or has no `midnight_shifts_mode` line, the bot uses `auto`. Re-run the command to restore a forced setting.

---

## 12. WebEx-Specific Quirks

### @mention format

WebEx mentions are `<@personEmail:user@umbc.edu>` — not a user ID, an email. This is what `WebExClient.mention_person(email)` generates. Works in both markdown and plain text fields of the API.

### Webhook payload doesn't include message text

WebEx only sends event metadata in webhook payloads (IDs, not content). The bot must make a second API call (`get_message(message_id)`) to fetch the actual message text. This adds ~200ms latency per message but is unavoidable.

### Bot ignores its own messages

The bot fetches its own user ID (`me.id`) on startup and skips any webhook event where `personId == bot_id`. This prevents the bot from responding to itself.

### `skybot` prefix stripping

In group spaces, WebEx strips the @mention from the message text before delivering it. So a user sending `@skyBot ping` arrives as `ping`. The bot also handles the prefix explicitly: if the message starts with `skybot ` it strips it, so `skybot ping` and `ping` both work. Bare `skybot` (no command) becomes `help`.

### Session spaces are real spaces, not threads

Unlike Discord (which used forum threads), each observing session gets a full independent WebEx Space. This means:
- Session spaces are created and adopted in Observatory-General (Staff). Run `migrate_session_spaces.py` and then `migrate_session_spaces.py --apply` to move historical SkyBot-created standalone sessions. For a legacy linked space, SkyBot verifies the dated title and moves it into the staff team when first used. Teams listed in `BLOCKED_TEAM_IDS` are also never posted to or adopted from; messages to spaces in those teams are skipped and logged.
- Space IDs (not message IDs) are stored in `sessions.csv`.
- `cancel` and `uncancel` identify the session by matching `room_id` (where the message was sent) against stored space IDs.

### No role system

WebEx has no role/group mentions. Where Discord pinged an operator role, skyBot instead
posts an "Open shifts needing coverage" callout to the Shift Trading space when a session
is created with unfilled shifts. All authorization is handled by email lists in `.env`.

---

## 13. Known Gaps vs Discord Bot

The following features exist in the Discord bot (`main.py`) but are not yet implemented in the WebEx version. See `TODO.txt` (Gap Audit section) for full details.

| Feature | Status |
|---|---|
| Day-of auto-cancellation in daily_check | **Implemented** — day 1 bad weather now cancels, not just "Looks bad" |
| Weekend/Friday auto-cancellation | **Implemented** — matches Discord; remove if meeting decides weekend sessions happen |
| Google Calendar — observatory events (open house/tours/timesheets) | **Removed** — `event add` and the timesheets reminder post to the Events space only |
| Google Calendar — session/shift events | **Intentionally not ported** — coordinator manages shift calendar manually; uncancel pings them |
| Per-shift partial cancellation (ES/MS/GS) | **Dropped** — followed from the decision above |
| Coordinator ping on uncancel | **Implemented** — `_cmd_uncancel` @-mentions `SCHEDULE_COORDINATOR_EMAIL` |
| Weather cancel alert to ops/engineering space | Backlog — user to set up the space |
| "Operator needed" group ping | **Implemented (different mechanism)** — open-shifts callout to the Shift Trading space |
| obs_sess_check status update to sessions space | **Implemented** — evening check result posts to Shift Calling space |
| Session re-linking command (`set thread` equiv.) | **Implemented** — `link session YYYY-MM-DD SPACE_ID` |
| GO/NO-GO report log (report.txt) | **Implemented** — `obs_sess_check()` appends to `report.txt` |
| Email notifications to observatory@umbc.edu | Not implemented |
| Permanent space members on session creation | **Implemented** — `PERMANENT_SPACE_MEMBERS` env var |
