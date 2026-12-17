"""
One-off utility: create the "Events" space (mimics the Discord event tab) as a
standalone space (not in any team). Idempotent - prints the existing space ID if it already
exists. Copy the printed ID into WEBEX_EVENTS_SPACE_ID in .env.
"""

import os
import dotenv
from webexteamssdk import WebexTeamsAPI

dotenv.load_dotenv()

SPACE_TITLE = "Events"

api = WebexTeamsAPI(access_token=os.getenv("WEBEX_BOT_TOKEN"))

# Reuse if a space with this title already exists
for room in api.rooms.list():
    if room.title == SPACE_TITLE:
        print(f"Already exists: {SPACE_TITLE}\nWEBEX_EVENTS_SPACE_ID={room.id}")
        raise SystemExit(0)

room = api.rooms.create(title=SPACE_TITLE)
print(f"Created: {SPACE_TITLE}\nWEBEX_EVENTS_SPACE_ID={room.id}")
