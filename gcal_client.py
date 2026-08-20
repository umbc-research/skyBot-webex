"""
Google Calendar client for SkyBot WebEx.

Replaces the Discord bot's indirect calendar sync (which deleted Discord scheduled
events that a third-party integration mirrored to Google Calendar). Here we talk to
the Google Calendar API directly with a service account.

Disabled gracefully: if GOOGLE_SERVICE_ACCOUNT_FILE / GOOGLE_CALENDAR_ID are unset
(or the libraries aren't installed), is_enabled is False and every method is a no-op,
so the bot runs fine without calendar credentials. Mirrors how popscope is optional.

Setup:
  1. Create a Google Cloud service account, enable the Google Calendar API.
  2. Download its JSON key, point GOOGLE_SERVICE_ACCOUNT_FILE at it.
  3. Share the target calendar with the service account's email (Make changes to events).
  4. Set GOOGLE_CALENDAR_ID (the calendar's ID, e.g. observatory@umbc.edu or a group cal id).
"""

import datetime
from typing import List, Optional

TIMEZONE = "America/New_York"  # ponytail: observatory is fixed at UMBC; make configurable only if it moves


class GoogleCalendarClient:
    def __init__(self, service_account_file: Optional[str], calendar_id: Optional[str]):
        self.calendar_id = calendar_id
        self.service = None

        if not service_account_file or not calendar_id:
            print("Google Calendar: not configured (calendar features disabled)")
            return
        try:
            from google.oauth2 import service_account
            from googleapiclient.discovery import build

            creds = service_account.Credentials.from_service_account_file(
                service_account_file,
                scopes=["https://www.googleapis.com/auth/calendar.events"],
            )
            self.service = build("calendar", "v3", credentials=creds, cache_discovery=False)
            print(f"Google Calendar: connected (calendar {calendar_id})")
        except Exception as e:
            print(f"Google Calendar: init failed, features disabled: {e}")
            self.service = None

    @property
    def is_enabled(self) -> bool:
        return self.service is not None

    def create_event(
        self,
        summary: str,
        start: datetime.datetime,
        end: datetime.datetime,
        description: str = "",
        attendee_emails: Optional[List[str]] = None,
        recurrence: Optional[List[str]] = None,
        event_id: Optional[str] = None,
    ) -> Optional[str]:
        """Create an event. Attendees get a Google Calendar invite (the notification).
        recurrence: list of RRULE strings for a repeating series (e.g. every other Monday).
        event_id: fixed id for idempotent creation - re-inserting the same id returns the
        existing event instead of duplicating (a 409). Returns the event ID, or None if
        disabled/failed."""
        if not self.is_enabled:
            return None
        body = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start.isoformat(), "timeZone": TIMEZONE},
            "end": {"dateTime": end.isoformat(), "timeZone": TIMEZONE},
        }
        if attendee_emails:
            body["attendees"] = [{"email": e} for e in attendee_emails]
        if recurrence:
            body["recurrence"] = recurrence
        if event_id:
            body["id"] = event_id
        try:
            # sendUpdates=all so attendees actually receive the invite email
            event = self.service.events().insert(
                calendarId=self.calendar_id, body=body, sendUpdates="all"
            ).execute()
            return event.get("id")
        except Exception as e:
            if event_id and getattr(getattr(e, "resp", None), "status", None) == 409:
                return event_id  # already exists - idempotent create, not an error
            print(f"Google Calendar: create_event failed: {e}")
            return None

    def delete_events_in_window(
        self,
        start: datetime.datetime,
        end: datetime.datetime,
        summary_contains: Optional[str] = None,
    ) -> int:
        """Delete events overlapping [start, end]. If summary_contains is given, only
        delete events whose summary contains it. Returns count deleted.

        Mirrors the Discord bot's approach of matching events by name/time window
        rather than tracking event IDs, so no extra persistence is needed."""
        if not self.is_enabled:
            return 0
        deleted = 0
        try:
            resp = self.service.events().list(
                calendarId=self.calendar_id,
                timeMin=start.isoformat() + self._offset(),
                timeMax=end.isoformat() + self._offset(),
                singleEvents=True,
            ).execute()
            for event in resp.get("items", []):
                if summary_contains and summary_contains not in event.get("summary", ""):
                    continue
                self.service.events().delete(
                    calendarId=self.calendar_id, eventId=event["id"], sendUpdates="all"
                ).execute()
                deleted += 1
        except Exception as e:
            print(f"Google Calendar: delete_events_in_window failed: {e}")
        return deleted

    @staticmethod
    def _offset() -> str:
        # Calendar list() needs tz-aware RFC3339. Our datetimes are naive local (Eastern);
        # append the current Eastern UTC offset. ponytail: -04:00/-05:00 by DST.
        # Approximate via local machine offset; tune if the host isn't in Eastern.
        return datetime.datetime.now().astimezone().strftime("%z")[:3] + ":00"
