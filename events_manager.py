"""
Events board for SkyBot WebEx.

Posts event "cards" to the dedicated Events space (mimicking Discord's event tab)
and mirrors each event to Google Calendar. For observatory events - open houses,
tours, timesheet reminders, etc. - NOT observing sessions.
"""

import datetime
from typing import List, Optional

from webex_client import WebExClient
from gcal_client import GoogleCalendarClient


class EventsManager:
    def __init__(self, client: WebExClient, events_space_id: Optional[str], gcal: GoogleCalendarClient):
        self.client = client
        self.events_space_id = events_space_id
        self.gcal = gcal

    def publish_event(
        self,
        title: str,
        start: datetime.datetime,
        end: datetime.datetime,
        location: str = "UMBC Observatory",
        description: str = "",
        attendee_emails: Optional[List[str]] = None,
        calendar: bool = True,
    ) -> Optional[str]:
        """Post a card to the Events space and (when calendar=True) create a matching
        Google Calendar event. Set calendar=False when the calendar side is already
        handled elsewhere (e.g. a recurring series). Returns the event ID or None."""
        event_id = self.gcal.create_event(title, start, end, description, attendee_emails) if calendar else None
        self._post_card(title, start, end, location, description)
        return event_id

    def cancel_event(self, title: str, start: datetime.datetime, end: datetime.datetime) -> int:
        """Delete matching calendar events in the window and post a cancellation card."""
        deleted = self.gcal.delete_events_in_window(start, end, title)
        self._post_card(f"~~{title}~~ CANCELLED", start, end, note="Event cancelled.")
        return deleted

    def _post_card(self, title, start, end, location: str = "UMBC Observatory", description: str = "", note: str = ""):
        if not self.events_space_id:
            return
        # Windows strftime has no %-I; use %I and strip the leading zero.
        try:
            start_t = start.strftime("%I:%M %p").lstrip("0")
            end_t = end.strftime("%I:%M %p").lstrip("0")
        except Exception:
            start_t, end_t = str(start), str(end)
        lines = [
            f"📅 **{title}**",
            f"{start.strftime('%a %b %d, %Y')} · {start_t} – {end_t}",
        ]
        if location:
            lines.append(f"📍 {location}")
        if description:
            lines += ["", description]
        if note:
            lines += ["", f"_{note}_"]
        md = "\n".join(lines)
        self.client.send_message(self.events_space_id, md, markdown=md)
