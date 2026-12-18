"""
Events board for SkyBot WebEx.

Posts event cards to the dedicated Events space (mimicking Discord's event tab). Each card is a
WebEx Adaptive Card with an "Add to Google Calendar" button: the button just opens a Google
Calendar link with the event filled in, so no Google account or API access is needed.
For observatory events - open houses, tours, timesheet reminders, etc. - NOT observing sessions.
"""

import datetime
from typing import Optional
from urllib.parse import quote, urlencode

from webex_client import WebExClient

EVENT_TIMEZONE = "America/New_York"  # the times people type are observatory local time
CARD_SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"


def google_calendar_link(title: str, start: datetime.datetime, end: datetime.datetime,
                         location: str = "", description: str = "") -> str:
    """A link that opens Google Calendar's "add event" page with the event filled in."""
    params = {
        "action": "TEMPLATE",
        "text": title,
        "dates": f"{start:%Y%m%dT%H%M%S}/{end:%Y%m%dT%H%M%S}",
        "ctz": EVENT_TIMEZONE,
    }
    if location:
        params["location"] = location
    if description:
        params["details"] = description
    return "https://calendar.google.com/calendar/render?" + urlencode(params, quote_via=quote)


def when_text(start: datetime.datetime, end: datetime.datetime) -> str:
    """'Tue Sep 15, 2026 · 6:00 PM – 8:00 PM' (strftime has no portable no-padding hour, so strip the zero)."""
    return (f"{start:%a %b %d, %Y} · {start.strftime('%I:%M %p').lstrip('0')}"
            f" – {end.strftime('%I:%M %p').lstrip('0')}")


def build_card(title: str, start: datetime.datetime, end: datetime.datetime,
               location: str = "UMBC Observatory", description: str = "", cancelled: bool = False) -> dict:
    body = [{
        "type": "TextBlock",
        "text": f"CANCELLED: {title}" if cancelled else title,
        "weight": "Bolder",
        "size": "Large",
        "wrap": True,
        **({"color": "Attention"} if cancelled else {}),
    }]
    facts = [{"title": "When", "value": when_text(start, end)}]
    if location:
        facts.append({"title": "Where", "value": location})
    body.append({"type": "FactSet", "facts": facts})
    if description:
        body.append({"type": "TextBlock", "text": description, "wrap": True})
    if cancelled:
        body.append({"type": "TextBlock", "text": "This event has been cancelled.", "wrap": True})

    card = {"$schema": CARD_SCHEMA, "type": "AdaptiveCard", "version": "1.3", "body": body}
    if not cancelled:
        card["actions"] = [{
            "type": "Action.OpenUrl",
            "title": "Add to Google Calendar",
            "url": google_calendar_link(title, start, end, location, description),
        }]
    return card


class EventsManager:
    def __init__(self, client: WebExClient, events_space_id: Optional[str]):
        self.client = client
        self.events_space_id = events_space_id

    def publish_event(
        self,
        title: str,
        start: datetime.datetime,
        end: datetime.datetime,
        location: str = "UMBC Observatory",
        description: str = "",
    ):
        """Post an event card, with an Add to Google Calendar button, to the Events space."""
        self._post(build_card(title, start, end, location, description),
                   f"📅 {title} - {when_text(start, end)}")

    def cancel_event(self, title: str, start: datetime.datetime, end: datetime.datetime):
        """Post a cancellation card for an event."""
        self._post(build_card(title, start, end, location="", cancelled=True),
                   f"CANCELLED: {title} - {when_text(start, end)}")

    def _post(self, card: dict, fallback_text: str):
        """`fallback_text` is what clients that can't show cards display."""
        if not self.events_space_id:
            return
        attachment = {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}
        self.client.send_message(self.events_space_id, fallback_text, attachments=[attachment])
