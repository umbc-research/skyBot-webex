"""
WebEx API Client Wrapper for SkyBot

Provides a simplified interface to the WebEx Teams SDK.
"""

import base64
import logging
import os
import re

from webexteamssdk import WebexTeamsAPI
from typing import Optional, List

log = logging.getLogger(__name__)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def normalize_room_id(room_id):
    """Convert a bare space UUID (as shown in the WebEx app) to the API's encoded ID.
    Already-encoded IDs and empty values are returned unchanged."""
    if room_id and _UUID_RE.match(room_id.strip()):
        raw = f"ciscospark://us/ROOM/{room_id.strip()}".encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return room_id.strip() if room_id else room_id


class WebExClient:
    """Wrapper around WebEx Teams API for SkyBot operations."""

    def __init__(self, token: str):
        """
        Initialize the WebEx client.

        Args:
            token: WebEx Bot access token
        """
        self.api = WebexTeamsAPI(access_token=token)
        self.bot_id = None
        # Teams the bot must never write to (comma-separated IDs in BLOCKED_TEAM_IDS)
        self.blocked_team_ids = {
            t.strip() for t in os.getenv("BLOCKED_TEAM_IDS", "").split(",") if t.strip()
        }
        # Team that every observing session space is created in (optional)
        self.obs_team_id = os.getenv("WEBEX_OBS_TEAM_ID", "").strip() or None
        self._room_blocked = {}
        self._init_bot_info()

    def _init_bot_info(self):
        """Get the bot's info from the API using the token."""
        try:
            me = self.api.people.me()
            self.bot_id = me.id
            print(f"Bot initialized: {me.displayName} (ID: {self.bot_id})")
        except Exception as e:
            print(f"Warning: Could not get bot info: {e}")

    # === Message Operations ===

    def send_message(
        self,
        room_id: str,
        text: str,
        markdown: str = None,
        parent_id: str = None,
        files: list = None,
        attachments: list = None
    ) -> str:
        """
        Send a message to a space.

        Args:
            room_id: The Space ID to send to
            text: Plain text message
            markdown: Optional markdown-formatted message
            parent_id: Optional parent message ID (for threading)
            files: Optional list of file URLs to attach (images, etc.)
            attachments: Optional content attachments, e.g. an Adaptive Card

        Returns:
            The message ID of the sent message
        """
        if self._is_blocked_room(room_id):
            log.warning("Not posting to space %s: it belongs to a blocked team", room_id)
            return None

        kwargs = {"roomId": room_id, "text": text}
        if markdown:
            kwargs["markdown"] = markdown
        if parent_id:
            kwargs["parentId"] = parent_id
        if files:
            kwargs["files"] = files
        if attachments:
            kwargs["attachments"] = attachments

        message = self.api.messages.create(**kwargs)
        return message.id

    def _is_blocked_room(self, room_id: str) -> bool:
        if not self.blocked_team_ids:
            return False
        if room_id not in self._room_blocked:
            team_id = getattr(self.api.rooms.get(room_id), "teamId", None)
            self._room_blocked[room_id] = team_id in self.blocked_team_ids
        return self._room_blocked[room_id]

    def send_direct_message(self, email: str, text: str, markdown: str = None) -> str:
        """Send a 1:1 direct message to a person by email. Returns the message ID."""
        kwargs = {"toPersonEmail": email, "text": text}
        if markdown:
            kwargs["markdown"] = markdown
        return self.api.messages.create(**kwargs).id

    def get_message(self, message_id: str):
        """Get a message by ID."""
        return self.api.messages.get(message_id)

    # === Space Operations ===

    def create_space(self, title: str) -> str:
        """Create a new space, inside the observing team if WEBEX_OBS_TEAM_ID is set. Returns the Space ID."""
        kwargs = {"title": title}
        if self.obs_team_id:
            kwargs["teamId"] = self.obs_team_id
        return self.api.rooms.create(**kwargs).id

    def find_space_by_title(self, title: str) -> Optional[str]:
        """Return the ID of the space with this exact title (ignoring blocked teams), or None."""
        for room in self.api.rooms.list():
            if room.title == title and getattr(room, "teamId", None) not in self.blocked_team_ids:
                return room.id
        return None

    # === Membership Operations ===

    def leave_space(self, room_id: str):
        """Remove the bot’s own membership from the specified group space."""
        if not self.bot_id:
            raise RuntimeError("SkyBot could not identify its WebEx account.")
        room = self.api.rooms.get(room_id)
        if room.type != "group":
            raise ValueError("Send this command in the group space you want SkyBot to leave.")
        if getattr(room, "teamId", None) in self.blocked_team_ids:
            raise ValueError("SkyBot cannot leave a space in a blocked team.")

        for membership in self.api.memberships.list(roomId=room_id, personId=self.bot_id):
            if membership.personId == self.bot_id and membership.roomId == room_id:
                self.api.memberships.delete(membership.id)
                log.info("SkyBot left space %s", room_id)
                return

    def add_person_to_space(self, room_id: str, email: str) -> bool:
        """
        Add a person to a space.

        Args:
            room_id: The Space ID
            email: The person's email

        Returns:
            True if successful, False otherwise
        """
        try:
            self.api.memberships.create(roomId=room_id, personEmail=email)
            return True
        except Exception as e:
            print(f"Failed to add {email} to space: {e}")
            return False

    def remove_person_from_space(self, room_id: str, email: str) -> bool:
        """Remove a person from a space."""
        try:
            memberships = self.api.memberships.list(roomId=room_id, personEmail=email)
            for membership in memberships:
                self.api.memberships.delete(membership.id)
            return True
        except Exception as e:
            print(f"Failed to remove {email} from space: {e}")
            return False

    # === People Operations ===

    def mention_person(self, email: str) -> str:
        """
        Generate a mention string for a person.

        Args:
            email: The person's email

        Returns:
            Markdown mention string
        """
        return f"<@personEmail:{email}>"

    # === Webhook Operations ===

    def create_webhook(self, name: str, target_url: str, resource: str = "messages", event: str = "created",
                       secret: Optional[str] = None) -> str:
        """
        Create a webhook for receiving events.

        Args:
            name: Webhook name
            target_url: HTTPS URL to receive events
            resource: Resource type (messages, memberships, etc.)
            event: Event type (created, deleted, etc.)
            secret: Secret WebEx uses to sign deliveries

        Returns:
            Webhook ID
        """
        webhook = self.api.webhooks.create(
            name=name,
            targetUrl=target_url,
            resource=resource,
            event=event,
            secret=secret
        )
        return webhook.id

    def list_webhooks(self) -> List:
        """List all webhooks."""
        return list(self.api.webhooks.list())

    def delete_webhook(self, webhook_id: str):
        """Delete a webhook."""
        self.api.webhooks.delete(webhook_id)

    def delete_all_webhooks(self):
        """Delete all existing webhooks (useful for cleanup)."""
        for webhook in self.list_webhooks():
            self.delete_webhook(webhook.id)
            print(f"Deleted webhook: {webhook.name}")

    # === Utility ===

    def is_from_bot(self, person_id: str) -> bool:
        """Check if a message is from the bot itself."""
        return person_id == self.bot_id

    def is_authorized(self, email: str, allowed_emails: List[str]) -> bool:
        """Check if an email is in the authorized list."""
        return email.lower() in [e.lower().strip() for e in allowed_emails]
