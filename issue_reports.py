"""Threaded issue intake for the UMBC Observatory's Request Tracker queue."""

from dataclasses import asdict, dataclass, field
import base64
from html import escape
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from threading import Lock
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import UUID

import requests

from ai_gateway import GatewayError
from events_manager import CARD_SCHEMA
from webex_client import SESSION_TITLE
from wiki_pages import PAGES_ROOT, find_excerpts

ISSUE_HELP = """**Report an observatory problem**

Anyone can report an equipment, software, or observing problem in a space SkyBot belongs to. Start a new post for each issue.

1. Select the @skyBot mention and describe what you tried and what happened. For example, send `@skyBot issue The east mirror door stayed shut when I clicked Open Mirrors.`
2. Answer SkyBot in the same thread. Mention it every time, for example `@skyBot No sound, movement, or error message.` SkyBot keeps your updates together and shows you the revised draft.
3. Review the draft. Send `@skyBot issue submit` to file it in CSST-Observatory. SkyBot replies with a card showing the RT ticket number, summary, and link. To discard the draft before filing, send `@skyBot issue cancel`.

The ticket includes your Webex email, your report messages, and links to the opening message and space. If the issue happened during an observing session, SkyBot links the session automatically when you report from its dated space. From elsewhere, include the session link or its name, such as `Obs Ses 2026-12-29`."""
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
    def __init__(self, token, webhook_url):
        self.webhook_url = webhook_url
        self.headers = {"Authorization": f"token {token}", "Accept": "application/json"}

    def webex_link(self, space_uuid, message_uuid=None):
        # RT accepts HTTPS anchors. The service hands the UUIDs to the Webex app.
        url = urlsplit(self.webhook_url)
        if url.scheme != "https" or not url.hostname or url.username is not None:
            raise ValueError("Set WEBHOOK_URL to the public HTTPS webhook address.")
        params = {"space": str(UUID(space_uuid))}
        if message_uuid:
            params["message"] = str(UUID(message_uuid))
        return urlunsplit((url.scheme, url.netloc, url.path, urlencode(params), ""))

    def create(self, report, space_link, post_link, opening_id):
        source_author = report.original_author or report.reporter
        attribution = f"Reported by: {escape(report.reporter)} (Webex)"
        if source_author != report.reporter:
            attribution += f"<br>Original poster: {escape(source_author)}"
        session = SPACE_LINK.fullmatch(report.session_link)
        session_url = self.webex_link(session[1]) if session else None
        label = "Observing session space" if session_url == space_link else "Space"
        content = [
            f"<p>{attribution}</p>",
            f'<p>{label}: <a href="{escape(space_link)}">{escape(report.space_title)}</a><br>'
            f'<a href="{escape(post_link)}">Open original message</a></p>',
        ]
        if session_url and session_url != space_link:
            content.append(f'<p><a href="{session_url}">Open observing session</a></p>')
        content.extend(("<p><strong>Issue summary</strong></p>", f"<pre>{escape(report.summary)}</pre>",
                        "<p><strong>Original Webex messages</strong></p>"))
        if report.original_text:
            content.append(f"<p>{escape(source_author)}</p><pre>{escape(report.original_text)}</pre>")
        first_detail = True
        for turn in report.conversation:
            if "reporter" not in turn:
                continue
            # Earlier drafts stored just the detail following the issue command.
            same_root = turn.get("message_id") == opening_id
            if first_detail and "message_id" not in turn and report.original_author == report.reporter:
                original = re.sub(r"^(?:@?skybot\s+)?issue\s+", "", report.original_text, flags=re.I)
                same_root = original == turn["reporter"]
            first_detail = False
            if same_root and report.original_text:
                continue
            message = turn.get("webex_text", turn["reporter"])
            content.append(f"<p>{escape(report.reporter)}</p><pre>{escape(message)}</pre>")
        response = requests.post(
            RT_SITE + "/REST/2.0/ticket", headers=self.headers, timeout=(5, 30), allow_redirects=False,
            json={"Queue": RT_QUEUE, "Subject": report.subject, "ContentType": "text/html",
                  "RefersTo": post_link, "Content": "\n".join(content)},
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

    def find(self, reference, post_link, previous_link):
        # Previous releases put the thread reference in the subject.
        query = (f"Queue = '{RT_QUEUE}' AND (RefersTo = '{post_link}' OR RefersTo = '{previous_link}' "
                 f"OR Subject LIKE '[{reference}]')")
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
    opening_message_id: str = ""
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

    def _thread_path(self, room, root):
        digest = hashlib.sha256(f"{room}/{root}".encode()).hexdigest()
        return self.directory / (digest + ".json")

    def accepts_update(self, room, parent, reporter):
        """An ordinary addressed reply belongs only to its owner's open draft."""
        if not parent:
            return False
        try:
            state = json.loads(self._thread_path(room, parent).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        return state["phase"] == "open" and state["reporter"].casefold() == reporter.casefold()

    def handle(self, room, message_id, parent, reporter, text, guardrails, webex_text, explicit):
        root = parent or message_id
        def reply(message, attachments=None):
            sent = self.client.send_message(room, message, parent_id=root, attachments=attachments)
            if not sent:
                raise RuntimeError("Webex did not confirm the thread reply")

        if not self.rt or not self.gateway or not guardrails:
            reply("Issue reporting is awaiting RT or AI configuration. Ask an admin to check SkyBot.")
            return

        path = self._thread_path(room, root)
        reference = "SkyBot-" + path.stem[:24]  # Recovery for tickets created by older versions.
        command = text.strip().casefold() if explicit else ""
        with self.lock:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                report = Report(**json.loads(path.read_text(encoding="utf-8")))
            except FileNotFoundError:
                if not explicit or not text or command in ("submit", "cancel"):
                    reply("Start an issue with @skyBot issue followed by a description of what happened. "
                          "For an example, send @skyBot help issue.")
                    return
                title = self.client.space_title(room)
                report = Report(reporter, opening_message_id=message_id, space_title=title or "Webex space",
                                original_author=reporter, original_text=self.gateway.redact(webex_text))
                if SESSION_TITLE.fullmatch(report.space_title):
                    report.session_link = "webexteams://im?space=" + webex_uuid(room, "ROOM")
            if reporter.casefold() != report.reporter.casefold():
                reply("The person who opened this report can update it. Start a new post for a separate issue.")
                return
            if message_id in report.seen:
                return
            opening_id = report.opening_message_id or root
            space_uuid = webex_uuid(room, "ROOM")
            message_uuid = webex_uuid(opening_id, "MESSAGE")
            space_link = self.rt.webex_link(space_uuid)
            post_link = self.rt.webex_link(space_uuid, message_uuid)
            report.seen.append(message_id)
            if report.phase == "open" and text and command not in ("cancel", "submit"):
                detail = self.gateway.redact(text)
                report.conversation.append({"reporter": detail, "message_id": message_id,
                                            "webex_text": self.gateway.redact(webex_text)})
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
                    previous_link = f"https://web.webex.com/spaces/{space_uuid}?activityId={message_uuid}"
                    report.number = self.rt.find(reference, post_link, previous_link) or ""
                except (requests.RequestException, ValueError, TypeError, KeyError):
                    reply(f"Could not verify the RT result. Ask an admin to check the ticket for {post_link} in RT.")
                    return
                if report.number:
                    report.phase = "filed"
                    report.save(path)
                elif command != "submit" or report.phase != "unconfirmed":
                    report.phase = "unconfirmed"
                    report.save(path)
                    reply(f"RT has not confirmed a ticket. Check RT for the original Webex message link {post_link}. If no ticket exists, "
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
                self._discuss(report, path, text if command != "submit" else "", guardrails, reply)
                return
            if report.session_needed and not report.session_link:
                reply("Which observing session was affected? Reply with @skyBot issue followed by its Webex "
                      "space link or Obs Ses YYYY-MM-DD. For a correction, use @skyBot issue no session.")
                return

            report.subject = " ".join(report.subject.split()[:5])[:60].rstrip()
            report.phase = "filing"
            report.save(path)
            try:
                report.number = self.rt.create(report, space_link, post_link, opening_id)
            except RTRejected as error:
                report.phase = "open"
                report.save(path)
                reply(f"{error} After it’s resolved, reply here with @skyBot issue submit.")
                return
            except (requests.RequestException, ValueError):
                reply("RT did not confirm creation. Reply with @skyBot issue to check for the ticket linked to the original message.")
                return
            report.phase = "filed"
            report.save(path)
            self._post_card(report, path, reply)

    def _discuss(self, report, path, text, guardrails, reply):
        if not report.original_text and not report.conversation:
            reply("What problem should the ticket describe? Reply here with @skyBot issue and a short description.")
            return
        # Resolve the latest reporter-provided reference before showing the revised draft.
        if text:
            self._session_reference(text, report)
            report.save(path)
        try:
            context = [{"original_post": report.original_text}]
            for turn in report.conversation:
                if report.opening_message_id and turn.get("message_id") == report.opening_message_id:
                    continue
                speaker = "reporter" if "reporter" in turn else "skybot"
                context.append({speaker: turn[speaker]})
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
        if question:
            prompt += "\n" + question
        if report.session_link:
            prompt += "\nObserving session: " + report.session_link
        else:
            prompt += ("\nThis report needs its session link." if report.session_needed else
                       "\nIf this happened during a session, include its link or observing date.")
        prompt += ("\nMention @skyBot in each thread reply so I can read your updates. Use @skyBot issue submit to file, "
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
