"""
Session Manager for SkyBot WebEx

Creates one WebEx space per observing night and posts status updates to it.
"""

import datetime
from typing import Optional, List, Dict
from webex_client import WebExClient


class SessionManager:
    """Creates and updates the per-night observing session spaces."""

    DATE_FORMAT = "%Y-%m-%d"

    def __init__(self, client: WebExClient):
        self.client = client

    @classmethod
    def space_title(cls, date: datetime.date) -> str:
        return f"Obs Ses {date.strftime(cls.DATE_FORMAT)}"

    def create_session_space(
        self,
        date: datetime.date,
        operator_message: str,
        operator_emails: List[str]
    ) -> str:
        """
        Create a new space for an observing session (inside the observatory staff team).

        Args:
            date: The date of the observing session
            operator_message: Initial message with operator assignments
            operator_emails: List of operator emails to add to the space

        Returns:
            The space ID of the new session space
        """
        title = self.space_title(date)

        space_id = self.client.create_space(title)
        print(f"Created session space: {title} (ID: {space_id})")

        # Add operators as members
        for email in operator_emails:
            self.client.add_person_to_space(space_id, email)

        # Post operator assignments
        self.client.send_message(space_id, operator_message, markdown=operator_message)

        return space_id

    def post_to_session(self, space_id: str, text: str, markdown: str = None) -> str:
        """Post an update to a session space."""
        return self.client.send_message(room_id=space_id, text=text, markdown=markdown)

    def post_weather_update(self, space_id: str, weather_text: str) -> str:
        """Post a weather update to a session space."""
        return self.post_to_session(space_id, weather_text, weather_text)

    def post_status_go(self, space_id: str) -> str:
        """Post a GO status to a session space."""
        return self.post_to_session(space_id, "Status: GO", "**Status: GO**")

    def post_status_cancelled(self, space_id: str, reason: str = None) -> str:
        """Post a CANCELLED status to a session space."""
        text = "Status: CANCELLED"
        if reason:
            text += f" - {reason}"
        return self.post_to_session(space_id, text, f"**{text}**")

    def post_status_looks_bad(self, space_id: str) -> str:
        """Post a 'looks bad' warning to a session space."""
        return self.post_to_session(
            space_id,
            "Looks bad for observing session",
            "**Looks bad for observing session**"
        )

    def post_observing_hours(self, space_id: str, hours_text: str) -> str:
        """Post observing hours to a session space."""
        return self.post_to_session(space_id, hours_text, f"**{hours_text}**")

    def post_uncancelled(self, space_id: str) -> str:
        """Post an uncancellation notice to a session space."""
        return self.post_to_session(space_id, "Observing session has been uncancelled.", "**Observing session has been uncancelled.**")


class SessionStateManager:
    """Manages session state persistence (replaces threads.csv)."""

    def __init__(self, filepath: str = "data/sessions.csv"):
        self.filepath = filepath
        self.sessions_by_date = {}

    def write_sessions(self):
        """Write current session states to sessions.csv"""
        today = datetime.date.today()
        tracked_dates = [today + datetime.timedelta(days=i) for i in range(4)]
        self.sessions_by_date = {
            date: self.sessions_by_date[date]
            for date in tracked_dates if date in self.sessions_by_date
        }
        with open(self.filepath, "w") as f:
            for date in tracked_dates:
                session = self.sessions_by_date.get(date, {})
                parent_id = session.get('parent_id') or ''
                is_clear = '1' if session.get('is_clear') else '0'
                is_cancelled = '1' if session.get('is_cancelled') else '0'
                archived = '1' if session.get('archived') else '0'
                f.write(f"{parent_id},{date},{is_clear},{is_cancelled},{archived}\n")

    def read_sessions(self):
        """Read session states from sessions.csv"""
        try:
            with open(self.filepath, "r") as f:
                self.sessions_by_date = {}
                for line in f.read().splitlines():
                    if not line.strip():
                        continue
                    parent_id, date, is_clear, is_cancelled, *archived = line.split(',')
                    self.sessions_by_date[datetime.date.fromisoformat(date)] = {
                        'parent_id': parent_id or None,
                        'is_clear': is_clear == '1',
                        'is_cancelled': is_cancelled == '1',
                        'archived': archived == ['1'],
                    }
        except FileNotFoundError:
            # Initialize with empty state
            self.write_sessions()

    def get_session_for_day(self, day: int) -> Dict:
        """
        Get session info for a specific day.

        Args:
            day: 1=tonight, 2=tomorrow, 3=day after tomorrow

        Returns:
            Dict with parent_id, is_clear, is_cancelled
        """
        date = datetime.date.today() + datetime.timedelta(days=day - 1)
        session = self.sessions_by_date.get(date, {})
        return {
            'parent_id': session.get('parent_id'),
            'is_clear': session.get('is_clear', False),
            'is_cancelled': session.get('is_cancelled', False),
            'date': date,
            'archived': session.get('archived', False),
        }

    def set_session_for_day(
        self,
        day: int,
        parent_id: str = None,
        is_clear: bool = None,
        is_cancelled: bool = None,
        archived: bool = None
    ):
        """Update session info for a specific day."""
        date = datetime.date.today() + datetime.timedelta(days=day - 1)
        session = self.sessions_by_date.setdefault(date, {})
        if parent_id is not None:
            session['parent_id'] = parent_id
        if archived is not None:
            session['archived'] = archived
            if archived:
                session['parent_id'] = None
        if is_clear is not None:
            session['is_clear'] = is_clear
        if is_cancelled is not None:
            session['is_cancelled'] = is_cancelled

    def find_day_by_parent_id(self, parent_id: str) -> Optional[int]:
        """Find which day a parent_id belongs to (returns 1-4 or None)."""
        for day in range(1, 5):
            if self.get_session_for_day(day)['parent_id'] == parent_id:
                return day
        return None
