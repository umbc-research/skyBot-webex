"""Move SkyBot-created standalone Obs Ses spaces into Observatory-General (Staff)."""

import argparse
from datetime import date
import os

import dotenv

from webex_client import SESSION_TITLE, STAFF_TEAM, WebExClient


def migrate(client, apply):
    if not client.bot_id:
        raise ValueError("SkyBot could not identify its Webex account.")
    destination = client.obs_team_id
    pending = 0
    # Finish pagination before moving rooms, which may change the listing order.
    for room in list(client.api.rooms.list(type="group")):
        match = SESSION_TITLE.fullmatch(room.title or "")
        if not match or room.teamId == destination:
            continue
        try:
            date.fromisoformat(match[1])
        except ValueError:
            continue
        if room.teamId or room.creatorId != client.bot_id:
            print(f"Review manually: {room.title} ({room.id}), team {room.teamId or 'none'}")
            pending += 1
        elif apply:
            try:
                client.ensure_session_team(room.id, room.title)
                print(f"Moved {room.title} ({room.id}) to {STAFF_TEAM}")
            except Exception as error:
                print(f"Could not move {room.title} ({room.id}): {error}")
                pending += 1
        else:
            print(f"Would move {room.title} ({room.id}) to {STAFF_TEAM}")
    return pending


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Move the listed SkyBot-created standalone spaces.")
    args = parser.parse_args()
    dotenv.load_dotenv()
    raise SystemExit(bool(migrate(WebExClient(os.environ["WEBEX_BOT_TOKEN"]), args.apply)))
