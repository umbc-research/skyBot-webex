# SkyBot WebEx

A WebEx bot for the UMBC Observatory. Every day it checks the NOAA/ClearOutside cloud-cover
forecast for the next three nights, creates a space for each night we can observe, posts the
shift roster and weather, and lets operators claim, trade and drop shifts from chat.

Commands: send `@skyBot help` in WebEx. Full documentation is in [WIKI.md](WIKI.md) and a
file-by-file overview is in [OVERVIEW.txt](OVERVIEW.txt).
SkyBot replies to an unrecognized command with a short message pointing to `help`.

Admins can send `@skyBot leave space` inside an old group space to remove SkyBot from it.

The Director (`proutyr1`) can grant or revoke admin access with
`@skyBot admin add username` or `@skyBot admin remove username`. The first change
saves the admin list from `.env` with that change applied. Later changes persist
in `data/admins.csv` and take effect immediately.

Admins can add someone with `@skyBot operator add username training` and update
their level with `@skyBot operator level username trained`. SkyBot uses `username@umbc.edu`
as the email address. The `roster` command lists
Operators and Operators in Training. Each shift pair (ES1/ES2, MS1/MS2, GS1/GS2)
can have at most one Operator in Training.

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

Follow the log with `sudo journalctl -u <service name> -f`.

## Tests

```
python test_scheduled_jobs.py
```

The checks run offline with fake weather, dates and WebEx clients.
