"""Threaded issue intake for the UMBC Observatory's Request Tracker queue."""

from dataclasses import asdict, dataclass, field
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from threading import Lock
from uuid import UUID

import requests

from ai_gateway import GatewayError
from events_manager import CARD_SCHEMA
from webex_client import SESSION_TITLE
from wiki_pages import PAGES_ROOT, find_excerpts

RT_SITE = "https://rt.umbc.edu"
RT_QUEUE = "CSST-Observatory"
SPACE_LINK = re.compile(r"(?:webexteams://im\?space=|https://web\.webex\.com/spaces/)"
                        r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b", re.I)
SESSION_DATE = re.compile(r"\b(?:obs ses|session(?: on)?)\s+(\d{4}-\d{2}-\d{2})\b", re.I)


def webex_uuid(resource_id, kind):
    """Extract a UUID from a Webex API ID for a native space or message link."""
    if len(resource_id) != 36:
        uri = base64.urlsafe_b64decode(resource_id + "=" * (-len(resource_id) % 4)).decode("ascii")
        prefix, separator, resource_id = uri.rpartition(f"/{kind}/")
        if not separator or not prefix.startswith("ciscospark://"):
            raise ValueError("Unexpected Webex resource ID")
    return str(UUID(resource_id))


class RTRejected(Exception):
    """RT definitively rejected the request before creating a ticket."""


class RequestTracker:
    def __init__(self, token):
        self.headers = {"Authorization": f"token {token}", "Accept": "application/json"}

    def create(self, reference, report, space_link, post_link):
        source_author = report.original_author or "Unavailable to SkyBot"
        content = (f"Reported by: {report.reporter} (Webex)\nOriginal poster: {source_author}\n"
                   f"Space: {report.space_title} — {space_link}\nOriginal message: {post_link}\n\n{report.summary}")
        if report.original_text:
            content += f"\n\nOriginal post:\n{report.original_text}"
        if report.session_link:
            content += f"\n\nObserving session: {report.session_link}"
        content += f"\n\nWebex reference: {reference}"
        response = requests.post(
            RT_SITE + "/REST/2.0/ticket", headers=self.headers, timeout=(5, 30), allow_redirects=False,
            json={"Queue": RT_QUEUE, "Subject": f"{report.subject} [{reference}]", "ContentType": "text/plain",
                  "Content": content},
        )
        if response.status_code in (400, 401, 403, 404, 422, 429):
            raise RTRejected(f"RT rejected the ticket (HTTP {response.status_code}).")
        if response.status_code not in (200, 201):
            raise ValueError("RT did not confirm creation")
        result = response.json()
        number = str(result.get("id", "")) if isinstance(result, dict) else ""
        if not number.isascii() or not number.isdigit():
            raise ValueError("RT did not return a ticket number")
        return number

    def find(self, reference):
        # reference is generated locally from the Webex thread ID.
        query = f"Queue = '{RT_QUEUE}' AND Subject LIKE '[{reference}]'"
        response = requests.get(RT_SITE + "/REST/2.0/tickets", params={"query": query},
                                headers=self.headers, timeout=(5, 30), allow_redirects=False)
        if response.status_code != 200:
            raise ValueError("RT lookup failed")
        rows = response.json()["items"]
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError("Ambiguous RT lookup")
        if not rows:
            return None
        number = str(rows[0]["id"])
        if not number.isascii() or not number.isdigit():
            raise ValueError("Invalid RT lookup")
        return number


@dataclass
class Report:
    reporter: str
    conversation: list = field(default_factory=list)
    seen: list = field(default_factory=list)
    subject: str = ""
    summary: str = ""
    discussed: bool = False
    space_title: str = ""
    original_author: str = ""
    original_text: str = ""
    session_link: str = ""
    session_needed: bool = False
    phase: str = "open"
    number: str = ""

    def save(self, path):
        # Commit each transition before sending a potentially non-repeatable RT request.
        pending = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
        try:
            with pending:
                json.dump(asdict(self), pending, ensure_ascii=False)
                pending.flush()
                os.fsync(pending.fileno())
            os.replace(pending.name, path)
        finally:
            if os.path.exists(pending.name):
                os.unlink(pending.name)


class IssueReports:
    def __init__(self, directory, client, gateway, rt):
        self.directory = Path(directory)
        self.client = client
        self.gateway = gateway
        self.rt = rt
        # The service has a single-instance lock; webhook handlers run on separate threads.
        self.lock = Lock()

    def _session_reference(self, text, report):
        """Take links from the reporter or resolve a named observing night in the staff team."""
        if text.strip().casefold().rstrip(".") == "no session":
            report.session_link = ""
            report.session_needed = False
            return
        links = set(SPACE_LINK.findall(text.lower())) if (
            report.session_needed or "session" in text.casefold() or SPACE_LINK.fullmatch(text.strip())
        ) else set()
        dates = set(SESSION_DATE.findall(text))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text.strip()):
            dates.add(text.strip())
        if not links and not dates:
            return
        # A new reference replaces an older one, even when it needs clarification.
        report.session_link = ""
        report.session_needed = True
        if len(links) == 1:
            uuid = links.pop()
        elif not links and len(dates) == 1:
            title = "Obs Ses " + dates.pop()
            try:
                sessions = self.client.staff_session_spaces()
            except Exception:
                logging.getLogger(__name__).warning("Could not look up session %s", title, exc_info=True)
                return  # The reporter can still supply the session link directly.
            matches = [rid for rid, name in sessions.items() if name == title]
            if len(matches) != 1:
                return
            uuid = webex_uuid(matches[0], "ROOM")
        else:
            return
        report.session_link = "webexteams://im?space=" + uuid
        report.session_needed = False

    def handle(self, room, message_id, parent, reporter, text, guardrails):
        root = parent or message_id
        def reply(message, attachments=None):
            sent = self.client.send_message(room, message, parent_id=root, attachments=attachments)
            if not sent:
                raise RuntimeError("Webex did not confirm the thread reply")

        if not self.rt or not self.gateway or not guardrails:
            reply("Issue reporting is awaiting RT or AI configuration. Ask an admin to check SkyBot.")
            return

        digest = hashlib.sha256(f"{room}/{root}".encode()).hexdigest()
        reference = "SkyBot-" + digest[:24]
        path = self.directory / (digest + ".json")
        command = text.strip().casefold()
        with self.lock:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                report = Report(**json.loads(path.read_text(encoding="utf-8")))
            except FileNotFoundError:
                if command in ("submit", "cancel") or (not parent and not text):
                    reply("There is no issue draft here. Reply to the problem post with @skyBot issue, "
                          "or start a new post with @skyBot issue DESCRIPTION.")
                    return
                report = Report(reporter)
            if not report.space_title:
                title, post = self.client.issue_source(room, root)
                report.space_title = title or "Webex space"
                if post:
                    report.original_author = post.personEmail or ""
                    report.original_text = self.gateway.redact(post.text or "")
                elif not parent:
                    report.original_author = reporter
                    report.original_text = self.gateway.redact(text)
                if SESSION_TITLE.fullmatch(report.space_title):
                    report.session_link = "webexteams://im?space=" + webex_uuid(room, "ROOM")
                elif parent and report.original_text:
                    self._session_reference(report.original_text, report)
            if reporter.casefold() != report.reporter.casefold():
                reply("The original reporter can add details to this report. Start a new post for a separate issue.")
                return
            if message_id in report.seen:
                return
            report.seen.append(message_id)
            if report.phase == "open" and text and command not in ("cancel", "submit"):
                detail = self.gateway.redact(text)
                if not report.original_author:
                    author = re.search(r"^Original poster:[ \t]*([^\n]+)", detail, re.I | re.M)
                    if author and author[1].strip():
                        report.original_author = f"{author[1].strip()} (identified by {reporter})"
                report.conversation.append({"reporter": detail})
                report.subject = report.summary = ""  # A correction supersedes the prior draft.
            report.save(path)

            if report.phase == "sent":
                reply(f"This thread was filed as RT #{report.number}.")
                return
            if report.phase == "cancelled":
                reply("This report was cancelled. Start a new post to report an issue.")
                return
            if report.phase in ("filing", "unconfirmed"):
                try:
                    report.number = self.rt.find(reference) or ""
                except (requests.RequestException, ValueError, TypeError, KeyError):
                    reply(f"Could not verify the RT result. Ask an admin to check {reference} in RT.")
                    return
                if report.number:
                    report.phase = "filed"
                    report.save(path)
                elif command != "submit" or report.phase != "unconfirmed":
                    report.phase = "unconfirmed"
                    report.save(path)
                    reply(f"RT has not confirmed a ticket. Check RT for {reference}. If no ticket exists, "
                          "reply here with @skyBot issue submit to try again.")
                    return
            if report.phase == "filed":
                self._post_card(report, path, reply)
                return

            if command == "cancel":
                report.phase = "cancelled"
                report.save(path)
                reply("Issue report cancelled.")
                return
            if command != "submit" or not report.discussed or not report.summary:
                self._discuss(report, path, text, guardrails, reply)
                return
            if not report.original_author:
                reply("Before filing, reply with @skyBot issue Original poster: NAME so RT credits the source.")
                return
            if report.session_needed and not report.session_link:
                reply("Which observing session was affected? Reply with @skyBot issue followed by its Webex "
                      "space link or Obs Ses YYYY-MM-DD. For a correction, use @skyBot issue no session.")
                return

            space_link = "webexteams://im?space=" + webex_uuid(room, "ROOM")
            post_link = space_link + "&message=" + webex_uuid(root, "MESSAGE")
            report.phase = "filing"
            report.save(path)
            try:
                report.number = self.rt.create(reference, report, space_link, post_link)
            except RTRejected as error:
                report.phase = "open"
                report.save(path)
                reply(f"{error} After it’s resolved, reply here with @skyBot issue submit.")
                return
            except (requests.RequestException, ValueError):
                reply(f"RT did not confirm creation. Reply with @skyBot issue to look up {reference}.")
                return
            report.phase = "filed"
            report.save(path)
            self._post_card(report, path, reply)

    def _discuss(self, report, path, text, guardrails, reply):
        if not report.original_text and not report.conversation:
            reply("I can link to that post, but Webex did not provide its text. "
                  "Reply with @skyBot issue, describe what happened, and include a line “Original poster: NAME”.")
            return
        # Resolve the latest reporter-provided reference before showing the revised draft.
        if text and text.casefold() != "submit":
            self._session_reference(text, report)
            report.save(path)
        try:
            context = [{"original_post": report.original_text}] + report.conversation
            recent = [turn["reporter"] for turn in report.conversation if "reporter" in turn][-2:]
            excerpts = find_excerpts(Path(PAGES_ROOT), " ".join([report.original_text, *recent]))
            subject, summary, question, session_related = self.gateway.issue_draft(context, guardrails, excerpts)
        except GatewayError as error:
            reply(f"{error} Reply here with @skyBot issue to refresh your draft.")
            return
        report.subject, report.summary = subject, summary
        if session_related and not report.session_link and text.casefold().strip().rstrip(".") != "no session":
            report.session_needed = True
        prompt = f"Draft: {summary}"
        if not report.original_author:
            prompt += "\nWebex did not provide the author. Include a line “Original poster: NAME” in your next update."
        if question:
            prompt += "\n" + question
        if report.session_link:
            prompt += "\nObserving session: " + report.session_link
        else:
            prompt += ("\nThis report needs its session link." if report.session_needed else
                       "\nIf this happened during a session, include its link or observing date.")
        prompt += ("\nReply with @skyBot issue DETAILS to update the draft, @skyBot issue submit to file, "
                   "or @skyBot issue cancel to discard.")
        reply(prompt)
        report.conversation.append({"skybot": prompt})
        report.discussed = True
        report.save(path)

    @staticmethod
    def _post_card(report, path, reply):
        title = f"RT #{report.number} · {report.subject}"
        card = {"$schema": CARD_SCHEMA, "type": "AdaptiveCard", "version": "1.3",
                "body": [{"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True},
                         {"type": "TextBlock", "text": report.summary, "wrap": True}],
                "actions": [{"type": "Action.OpenUrl", "title": "Open ticket in RT",
                             "url": f"{RT_SITE}/Ticket/Display.html?id={report.number}"}]}
        reply(f"{title}\n{report.summary}", [{"contentType": "application/vnd.microsoft.card.adaptive",
                                            "content": card}])
        report.phase = "sent"
        report.save(path)
