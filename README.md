# SkyBot WebEx

A WebEx bot for the UMBC Observatory. Every day it checks the NOAA/ClearOutside cloud-cover
forecast for the next three nights, creates a space for each night we can observe, posts the
shift roster and weather, and lets operators claim, trade and drop shifts from chat.

Commands: send `@skyBot help` in WebEx. Full documentation is in [WIKI.md](WIKI.md) and a
file-by-file overview is in [OVERVIEW.txt](OVERVIEW.txt).
SkyBot replies to an unrecognized command with a short message pointing to `help`.

Every `Obs Ses YYYY-MM-DD` space belongs to **Observatory-General (Staff)**. Add SkyBot
to that team. It resolves the team by name, or you can set `WEBEX_OBS_TEAM_ID` to its
API ID. Before restarting an existing installation, run `migrate_session_spaces.py`
with the bot's Python environment to list legacy spaces, then rerun with `--apply` to
move SkyBot-created standalone spaces with their history. Review any spaces listed for
manual handling. All space moderators must belong to the destination team for a move.

An admin can send `@skyBot archive session` inside the session space. SkyBot requests
moderator access if needed. Once Webex confirms access, SkyBot removes everyone else,
including the requesting admin, and archives the space as its last member. The admin
receives the result by DM. If Webex denies promotion, ask a space moderator to grant it, then run the command again.

Admins can send `@skyBot leave space` inside an old group space to remove SkyBot from it.

The Director (`proutyr1`) can grant or revoke admin access with
`@skyBot admin add username` or `@skyBot admin remove username`. The first change
saves the admin list from `.env` with that change applied. Later changes persist
in `data/admins.csv` and take effect immediately.

When a command asks for a UMBC account, enter the username shown in `operators` or the full
`@umbc.edu` email. For example, `trade 2027-01-02 GS2 jane` and
`trade 2027-01-02 GS2 jane@umbc.edu` select the same assignee. For someone outside UMBC,
use their full Webex email in commands that accept external accounts.

### Finding someone on the team

In Webex, send `@skyBot roster` to see everyone in Observatory-General (Staff). Each person appears
once, including teammates added directly in Webex. Both `roster` and `operators` show Webex first names with usernames in parentheses, such as `Roy (proutyr1)`. If Webex has no first name, SkyBot shows the username alone. For example, `Jane (jane) — Operator · Trainee | Admin`
means Jane is learning to operate the telescope and can manage SkyBot. General members participate in team
activities. External members are guests. Anyone can send `operators` for the telescope crew grouped by training
level, `admins` for bot admins, or `external` for guests.

### Mentioning all telescope operators

An admin can send `@skyBot @operators Who can cover ES2 tonight?` from a group space, or
`@operators Who can cover ES2 tonight?` in a DM to SkyBot. Select SkyBot as the Webex mention
and type `@operators` as ordinary text. SkyBot posts the announcement in **Shift Calling** and
mentions each rostered operator who belongs to that space. All experience levels are included.
SkyBot names anyone missing from the space so an admin can run `permissions true-up`.
Webex notification settings determine whether each person receives an alert.

### Adding a teammate

| Admin command | Spaces SkyBot invites the person to |
|---|---|
| `admin add USERNAME` (Director only) | Observing Plans, Crew Lounge |
| `member add USERNAME` | General, Events, Training, Obs AI, Crew Lounge |
| `operator add USERNAME` | General, Events, Training, Obs AI, Shift Calling, Shift Trading, Observing Plans, Crew Lounge |
| `external add EMAIL` | General, Crew Lounge, Observing Plans, and the existing observing-session spaces in the staff team when first added |

In the server’s `.env`, set `WEBEX_OBSERVING_PLANS_SPACE_ID` and `WEBEX_CREW_LOUNGE_SPACE_ID`
to the IDs from the spaces’ Webex links (the value after `space=`). Add SkyBot to both spaces
and give it moderator access in each moderated space.
After deployment, send `@skyBot permissions true-up` as an admin. SkyBot checks the current
team, operator, admin and guest lists, repairs missing invitations, and reports any failures.
A guest who is also an operator gets both sets of invitations.

Guests can read and post. SkyBot remembers which session spaces existed when the guest was added.
A retry uses those same rooms. Later sessions receive no automatic guest invitations.
Shift eligibility comes from the operator and admin lists.

Admins add a new trainee with `@skyBot operator add username`. To change an existing operator’s
experience, use `@skyBot operator level username LEVEL`. Choose `trainee`, `beginner`,
`intermediate`, or `expert`. For example, `@skyBot operator level jane beginner` moves Jane to Beginner. SkyBot uses `username@umbc.edu`
to add the operator to **Observatory-General (Staff)** as a team member. Joining the team includes General. SkyBot also invites the operator to
Obs AI, Events, Shift Calling, Shift Trading, Training, Observing Plans, and Crew Lounge. Set `WEBEX_TRAINING_SPACE_ID` in
`.env` to the Training space ID from `list_spaces.py`. SkyBot must have permission to invite people to each space. The reply lists
confirmed spaces and any still needed. Repeat `operator add` to retry at the saved roster level. The `operators` command groups the crew by experience:
**Trainee**, **Beginner**, **Intermediate**, and **Expert**. Older `training` entries appear as trainees.
Operators previously marked `trained` or listed without a level appear under **Beginner**. Each shift pair (ES1/ES2, MS1/MS2, GS1/GS2)
needs at least one Intermediate or Expert once both spots are filled. Operators can claim either slot, 1 or 2. Both `roster` and `operators` display this rule.

### Removing a teammate

Use `@skyBot external remove EMAIL` for a registered guest or `@skyBot member remove USERNAME`
for any UMBC teammate. The latter also accepts a full Webex email. These commands remove staff team
membership, access to roster-managed spaces and any SkyBot roles. If an invitation or removal fails,
the reply identifies the space to check. Repeat the same command after correcting Webex permissions.
Only the Director can fully remove another admin. Roster removal commands protect `proutyr1`.
Review future shift assignments and `PERMANENT_SPACE_MEMBERS` when someone leaves. SkyBot skips
automatic session invitations for that person until you onboard them again. True-up skips pending removals.

Admins can use `@skyBot operator remove username` to remove a trained operator or trainee
from the roster. They keep their Webex team membership and any existing shift assignments.

An admin can send `@skyBot hours h188 2026-12-12` to get a DM listing h188’s completed
shifts and total handbook hours for December 6–12. Any date in that Sunday–Saturday week
gives the same report. Hours come from the staffed shift log.

## Issue Reporting

Anyone can report equipment, software, or observing problems in a space SkyBot participates in.
Send `@skyBot help issue` for a walkthrough, including while a draft is open.
Start with a description in the message that mentions SkyBot, for example
`@skyBot issue The east mirror door doesn’t move when I click Open Mirrors.`
SkyBot replies in the thread and can consult the observatory wiki to ask a follow-up.
**Mention SkyBot in every update** so Webex delivers it. You can answer in ordinary language.

| In the report thread | What happens |
|---|---|
| `@skyBot No sound or movement, and no error message.` | SkyBot remembers this detail alongside the opening description and updates the draft. |
| `@skyBot issue submit` | Files the displayed draft in **CSST-Observatory** and posts a card with the RT number and summary. |
| `@skyBot issue cancel` | Discards the draft before filing. |

The ticket includes a short subject, the reporter's original messages in plain text, and links to
the opening issue message and its space. These links open the Webex app. If your browser asks,
choose **Open Webex** and use the account that belongs to that space. In a dated session space, the space link identifies
the observing session. For a session reported elsewhere, include the session link or `Obs Ses YYYY-MM-DD`.
Drafts survive a SkyBot restart. Use a separate thread for each issue.

**Server setup.** Set `RT_TOKEN` in the service’s `.env` to a token with create and read access in
CSST-Observatory. The feature reuses `GATEWAY`, `APIKEY`, `AI_MODEL`, and `genai/guardrails.md`.
Restart `skybot` after deploying.

## Obs AI

1. Add SkyBot to the **Obs AI** WebEx space. Use the UUID after `space=` in its WebEx link,
   or run `list_spaces.py` to get its space ID.
2. Set `OBS_AI_SPACE`, `GATEWAY`, and `APIKEY` in the server's `.env`.
   Use `https://gateway.aws.genai.umbc.edu` for `GATEWAY`. If the key can use more than one model,
   set `AI_MODEL` to the model ID you want.
3. Create `genai/guardrails.md` in the SkyBot directory. You can start with
   `genai/guardrails.example.md` and replace the sample instructions with your own.
4. Restart SkyBot to load `.env`, then send `@skyBot ask What is a meridian flip?` in **Obs AI**.
   SkyBot reads the guardrails file for each request, so edits to that file take effect immediately.

Obs AI can explain current session statuses, upcoming assignments, and SkyBot commands.
It searches readable DokuWiki pages under `/var/www/html/data/pages/`. Include a page ID
such as `[[observing:setup]]` in your question to focus on a particular page.
Answers render as WebEx Markdown with token counts when available. Send `@skyBot ask usage`
in **Obs AI** to see the last run's cost and the configured API key's current UMBC AI Gateway
cycle spend in US dollars and cents. When the gateway reports a budget, the command also shows
the budget and percentage used.
SkyBot keeps a redacted transcript of gateway prompts, responses, and errors in `data/obs_ai.jsonl`.

## Setup

```
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # then fill in the bot token, space IDs and admins
python webex_main.py
```

The bot receives messages through a WebEx webhook, so `WEBHOOK_URL` must be a public HTTPS URL
that forwards `/webhook` to the bot's port (`FLASK_PORT`, default 8080). On startup the bot
registers the webhook and configures WebEx to sign deliveries.

## Running as a service

Example systemd unit (adjust the user and paths). `PYTHONUNBUFFERED=1` makes log lines appear
in `journalctl` right away.

```
[Unit]
Description=SkyBot WebEx bot
After=network.target

[Service]
User=<service user>
WorkingDirectory=/path/to/skyBot
ExecStart=/path/to/venv/bin/python webex_main.py
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

Send `@skyBot ping` to see the hostname and when systemd started the current `skybot.service` process, including the server’s time zone. Follow its log with `sudo journalctl -u skybot -f`.

## Tests

```
python test_scheduled_jobs.py
```

The checks run offline with fake weather, dates and WebEx clients.
