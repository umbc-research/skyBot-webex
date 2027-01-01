"""
WebEx API Client Wrapper for SkyBot

Provides a simplified interface to the WebEx Teams SDK.
"""

import base64
from datetime import date
from functools import cached_property
import logging
import os
import re

from webexteamssdk import ApiError, WebexTeamsAPI
from typing import Optional, List

log = logging.getLogger(__name__)
SESSION_TITLE = re.compile(r"Obs Ses ([0-9]{4}-[0-9]{2}-[0-9]{2})")
STAFF_TEAM = "Observatory-General (Staff)"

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
        if self.is_blocked_room(room_id):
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

    def is_blocked_room(self, room_id: str) -> bool:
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

    def space_title(self, room_id):
        return self.api.rooms.get(room_id).title

    def get_message(self, message_id: str):
        """Get a message by ID."""
        return self.api.messages.get(message_id)

    # === Space Operations ===

    @cached_property
    def obs_team_id(self):
        configured = os.getenv("WEBEX_OBS_TEAM_ID", "").strip()
        teams = [self.api.teams.get(configured)] if configured else self.api.teams.list()
        matches = [team.id for team in teams if team.name == STAFF_TEAM]
        if len(matches) != 1 or not matches[0] or matches[0] in self.blocked_team_ids:
            raise ValueError(f"SkyBot needs access to {STAFF_TEAM}. Check WEBEX_OBS_TEAM_ID and BLOCKED_TEAM_IDS.")
        return matches[0]

    def create_space(self, title: str) -> str:
        return self.api.rooms.create(title=title, teamId=self.obs_team_id).id

    def find_space_by_title(self, title: str) -> Optional[str]:
        for room in self.api.rooms.list(teamId=self.obs_team_id):
            if room.title == title and room.teamId == self.obs_team_id:
                return room.id
        # A legacy session can outlive its entry in sessions.csv.
        if self.bot_id:
            for room in self.api.rooms.list(type="group"):
                if room.title == title and room.teamId is None and room.creatorId == self.bot_id:
                    self.ensure_session_team(room.id, title)
                    return room.id
        return None

    def ensure_session_team(self, room_id: str, title: str):
        """Verify a linked session, moving a legacy standalone session into the staff team."""
        room = self.api.rooms.get(room_id)
        if room.type != "group" or room.title != title:
            raise ValueError(f"The session space must be named {title}.")
        if room.teamId is None:
            room = self.api.rooms.update(room_id, title=title, teamId=self.obs_team_id)
        if room.teamId != self.obs_team_id:
            raise ValueError(f"{title} must belong to {STAFF_TEAM}.")

    def archive_session(self, room_id: str) -> date:
        room = self.api.rooms.get(room_id)
        match = SESSION_TITLE.fullmatch(room.title or "")
        if room.type != "group" or room.teamId != self.obs_team_id or not match:
            raise ValueError(f"Send archive session inside an Obs Ses space in {STAFF_TEAM}.")
        session_date = date.fromisoformat(match[1])
        # Finish paging before deleting memberships so removals cannot shift later pages.
        members = list(self.api.memberships.list(roomId=room_id))
        own = next((m for m in members if m.roomId == room_id and m.personId == self.bot_id), None)
        if not self.bot_id or own is None:
            raise ValueError("SkyBot could not find its membership in this session space.")
        if not own.isModerator:
            try:
                promoted = self.api.memberships.update(own.id, isModerator=True)
            except ApiError as exc:
                if exc.status_code == 403:
                    raise ValueError(
                        "Webex denied SkyBot moderator access. Ask a space moderator to promote "
                        "SkyBot, then retry archive session."
                    ) from exc
                raise
            if promoted.id != own.id or promoted.isModerator is not True:
                raise ValueError("Webex did not confirm SkyBot's promotion. No members were removed.")
        for member in members:
            if member.roomId == room_id and member.personId != self.bot_id:
                self.api.memberships.delete(member.id)

        remaining = list(self.api.memberships.list(roomId=room_id))
        if len(remaining) != 1 or remaining[0].roomId != room_id or remaining[0].personId != self.bot_id:
            raise RuntimeError("SkyBot could not verify it was the only member left. Retry archive session.")
        if not remaining[0].isModerator:
            raise ValueError("SkyBot lost moderator access before it could archive this space.")
        # SkyBot must still be a moderator when it archives the team room.
        self.api.rooms.delete(room_id)
        return session_date

    # === Membership Operations ===

    def _staff_member_ids(self):
        return {member.personEmail.strip().lower(): member.personId
                for member in self.api.team_memberships.list(teamId=self.obs_team_id)
                if member.personId != self.bot_id and member.personEmail}

    def staff_member_emails(self):
        """Read the current staff team directory, omitting SkyBot itself."""
        return set(self._staff_member_ids())

    def roster_first_names(self, emails=None):
        """Return email -> first name for the team, or for the requested operator accounts."""
        try:
            members = self._staff_member_ids()
        except Exception:
            if emails is None:
                raise  # The team roster itself is unavailable.
            log.exception("Could not look up staff team names for the operator roster")
            return {}
        names = dict.fromkeys(members if emails is None else emails, "")
        ids = list(dict.fromkeys(members[email] for email in names if members.get(email)))
        by_id = {}
        # Webex accepts up to 85 IDs in one People request.
        for offset in range(0, len(ids), 85):
            try:
                for person in self.api.people.list(id=",".join(ids[offset:offset + 85])):
                    by_id[person.id] = person.firstName or ""
            except Exception:
                log.exception("Could not look up first names for a group of staff team members")
        for email in names:
            if email in members:
                names[email] = by_id.get(members[email], "")
            else:
                # An operator can be on the local roster before the team invitation succeeds.
                try:
                    people = self.api.people.list(email=email)
                    names[email] = next((p.firstName or "" for p in people
                                         if email in {e.lower() for e in p.emails or []}), "")
                except Exception:
                    log.exception("Could not look up a first name for an operator")
        return names

    def space_member_emails(self, room_id):
        """Return the email addresses Webex lists as members of this space."""
        return {(member.personEmail or "").strip().lower()
                for member in self.api.memberships.list(roomId=room_id)
                if member.roomId == room_id and member.personEmail}

    def staff_session_spaces(self):
        """List existing dated observing rooms in the staff team."""
        return {room.id: room.title for room in self.api.rooms.list(teamId=self.obs_team_id)
                if room.teamId == self.obs_team_id and SESSION_TITLE.fullmatch(room.title or "")}

    def ensure_staff_team_member(self, email: str):
        """Add a person to the staff team, preserving any existing team role."""
        team_id = self.obs_team_id
        memberships = self.api.team_memberships
        if any((member.personEmail or "").lower() == email.lower() for member in memberships.list(teamId=team_id)):
            return
        memberships.create(teamId=team_id, personEmail=email, isModerator=False)

    def remove_staff_team_member(self, email: str):
        """Revoke only the matching membership in the configured staff team."""
        team_id = self.obs_team_id
        memberships = self.api.team_memberships
        for member in list(memberships.list(teamId=team_id)):
            if member.teamId == team_id and (member.personEmail or "").lower() == email.lower():
                if member.personId == self.bot_id:
                    raise ValueError("SkyBot cannot remove itself with a roster command.")
                memberships.delete(member.id)

    def ensure_space_member(self, room_id: str, email: str) -> bool:
        """Keep an existing membership or invite the person to this space."""
        if self.is_blocked_room(room_id):
            raise ValueError("SkyBot cannot invite members to a blocked team.")
        memberships = self.api.memberships
        if any(memberships.list(roomId=room_id, personEmail=email)):
            return False
        memberships.create(roomId=room_id, personEmail=email)
        return True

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
            if self.is_blocked_room(room_id):
                raise ValueError("SkyBot cannot remove members from a blocked team.")
            memberships = list(self.api.memberships.list(roomId=room_id, personEmail=email))
            for membership in memberships:
                if membership.roomId == room_id and (membership.personEmail or "").lower() == email.lower():
                    if membership.personId == self.bot_id:
                        raise ValueError("SkyBot cannot remove itself with a roster command.")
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
