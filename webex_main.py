"""
SkyBot WebEx - Main Entry Point

Observatory session management bot for WebEx.
"""

import os
import sys
import csv
import json
import html
import re
import secrets
import shutil
import socket
import subprocess
import datetime
import logging
from decimal import Decimal, DecimalException
from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

import dotenv
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from webex_client import STAFF_TEAM, WebExClient, normalize_room_id
from ai_gateway import AIGateway, GatewayError
from wiki_pages import PAGES_ROOT, find_excerpts
from rosters import OPERATOR_LEVELS, TRAINEE, member_email, operator_email, read_operators, save_roster, umbc_username
from session_manager import SessionManager, SessionStateManager
from events_manager import EventsManager
from issue_reports import ISSUE_HELP, IssueReports, RequestTracker
from webhook_server import app, set_bot

# Store directories
WEBEX_DIR = os.path.dirname(os.path.abspath(__file__))

from WeatherCompiler import WeatherCompiler
from ScheduleReader import ScheduleReader
import shifts

# Load environment variables
dotenv.load_dotenv(os.path.join(WEBEX_DIR, '.env'))

# Timesheets are due 08:00 every other Monday. Anchor is a known due Monday; the
# reminder fires on Mondays whose week count from the anchor is even (biweekly).
TIMESHEETS_ANCHOR = datetime.date(2026, 8, 24)
TIMESHEETS_TITLE = "TIMESHEETS DUE"
SESSION_LOCK = Lock()
AI_TRANSCRIPT_LOCK = Lock()
DIRECTOR_EMAIL = "proutyr1@umbc.edu"
EXPERIENCED_LEVELS = ("intermediate", "expert")
SHIFT_PAIR_RULE = ("You can claim either slot, 1 or 2. Once both slots in a shift pair (ES1/ES2, MS1/MS2, or GS1/GS2) "
                   "are filled, at least one Intermediate or Expert operator must be on the pair.")
SHIFT_NAMES = ['ES1', 'ES2', 'MS1', 'MS2', 'GS1', 'GS2']
SHIFT_LOG_HEADER = ['date', 'shift', 'operator', 'weather_call', 'outcome', 'missed']
SHIFT_CHANGE_HEADER = ['time', 'when', 'shift', 'action', 'old_operator', 'new_operator', 'by']
DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
DAY_FULL_NAMES = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']


def _with_session_lock(method):
    """Serialize session changes from the scheduler and WebEx requests."""
    @wraps(method)
    def locked(*args, **kwargs):
        with SESSION_LOCK:
            return method(*args, **kwargs)

    return locked


class SkyBotWebEx:
    """Main SkyBot WebEx bot class."""

    def __init__(self):
        """Initialize the bot."""
        # WebEx client (bot email is fetched automatically from the token)
        webex_token = os.getenv("WEBEX_BOT_TOKEN")
        self.client = WebExClient(token=webex_token)

        # Session manager (handles threaded messages)
        self.session_manager = SessionManager(client=self.client)

        # Session state (tracks parent IDs for each day)
        self.state = SessionStateManager(
            filepath=os.path.join(WEBEX_DIR, "data/sessions.csv")
        )
        self.state.read_sessions()
        self.recovered_spaces = {s['parent_id'] for s in self.state.sessions_by_date.values() if s['parent_id']}

        # One-night shift trades/claims (they don't change the weekly schedule)
        self.overrides_path = os.path.join(WEBEX_DIR, "data/shift_overrides.csv")
        self.operators_path = os.path.join(WEBEX_DIR, "data/operator_roster.csv")
        if not os.path.exists(self.operators_path):
            seed = os.path.join(WEBEX_DIR, "data/operators.csv")
            save_roster(self.operators_path, read_operators(seed).items())
        self.shift_log_path = os.path.join(WEBEX_DIR, "data/shift_log.csv")
        self.changes_path = os.path.join(WEBEX_DIR, "data/shift_changes.csv")
        self._load_overrides()

        # GO/NO-GO log path (mirrors Discord's report.txt)
        self.report_path = os.path.join(WEBEX_DIR, "report.txt")

        # One weekly schedule per schedule cycle, in data/schedules/ (loaded on demand)
        self.schedules_dir = os.path.join(WEBEX_DIR, "data/schedules")
        self.legacy_schedule_path = os.path.join(WEBEX_DIR, "data/schedule.csv")
        self.readers = {}
        self._reader_for(datetime.date.today())  # load (on the very first run: seed) the current cycle

        # Configuration
        self.ms_mode = 'auto'  # 'auto' follows the handbook calendar (shifts.py); 'on'/'off' are manual overrides
        self.removals_path = os.path.join(WEBEX_DIR, "data/member_removals.csv")
        self.external_path = os.path.join(WEBEX_DIR, "data/external_members.csv")
        self.admins_path = os.path.join(WEBEX_DIR, "data/admins.csv")
        self.admins = self._load_admins()
        self.permanent_space_members = self._load_permanent_space_members()
        self.shift_calling_space_id = normalize_room_id(os.getenv("WEBEX_SHIFT_CALLING_SPACE_ID"))
        self.shift_trading_space_id = normalize_room_id(os.getenv("WEBEX_SHIFT_TRADING_SPACE_ID"))
        self.events_space_id = normalize_room_id(os.getenv("WEBEX_EVENTS_SPACE_ID"))
        self.training_space_id = normalize_room_id(os.getenv("WEBEX_TRAINING_SPACE_ID"))
        self.observing_plans = ("Observing Plans", normalize_room_id(os.getenv("WEBEX_OBSERVING_PLANS_SPACE_ID")))
        self.crew_lounge = ("Crew Lounge", normalize_room_id(os.getenv("WEBEX_CREW_LOUNGE_SPACE_ID")))
        self.ai_space_id = normalize_room_id(os.getenv("OBS_AI_SPACE"))
        self.ai_transcript_path = os.path.join(WEBEX_DIR, "data/obs_ai.jsonl")
        self.ai_gateway = None
        gateway = os.getenv("GATEWAY", "").strip()
        api_key = os.getenv("APIKEY", "").strip()
        rt_token = os.getenv("RT_TOKEN", "").strip()
        if (self.ai_space_id or rt_token) and gateway and api_key:
            try:
                self.ai_gateway = AIGateway(
                    gateway, api_key, os.getenv("AI_MODEL", "").strip(), webex_token=webex_token, rt_token=rt_token
                )
            except ValueError:
                logging.getLogger(__name__).warning("Obs AI requires an HTTPS GATEWAY base URL.")

        self.issues = IssueReports(Path(WEBEX_DIR) / "data" / "issue_reports", self.client, self.ai_gateway,
                                   RequestTracker(rt_token, os.getenv("WEBHOOK_URL", "")) if rt_token else None)
        self.events = EventsManager(self.client, self.events_space_id)

        # Schedule coordinator email (for uncancel notifications)
        self.schedule_coordinator_email = os.getenv(
            "SCHEDULE_COORDINATOR_EMAIL",
            "coordinator@umbc.edu"
        )

        self._read_config()
        print("SkyBot WebEx initialized")

    def _session_for_day(self, day):
        session = self.state.get_session_for_day(day)
        space_id = session['parent_id']
        if space_id in self.recovered_spaces:
            self.client.ensure_session_team(space_id, SessionManager.space_title(session['date']))
            self.recovered_spaces.discard(space_id)
        return session

    def _load_admins(self) -> list:
        """Use the saved admin list once the Director has made a change."""
        try:
            with open(self.admins_path) as f:
                entries = list(f)
        except FileNotFoundError:
            entries = os.getenv("ADMINS", "").split(",")
        admins = {email.strip().lower() for email in entries if email.strip()}
        return sorted(admins | {DIRECTOR_EMAIL})

    def _load_permanent_space_members(self) -> list:
        """Load list of emails always added to new session spaces."""
        members_str = os.getenv("PERMANENT_SPACE_MEMBERS", "")
        return [e.strip() for e in members_str.split(",") if e.strip()]

    def _read_config(self):
        """Read configuration from config.csv"""
        try:
            with open(os.path.join(WEBEX_DIR, "data/config.csv"), "r") as f:
                for line in f.read().splitlines():
                    parts = line.split(',')
                    if parts[0] == "midnight_shifts_mode" and parts[1] in ('auto', 'on', 'off'):
                        self.ms_mode = parts[1]
        except FileNotFoundError:
            self._write_config()

    def _write_config(self):
        """Write configuration to config.csv"""
        with open(os.path.join(WEBEX_DIR, "data/config.csv"), "w") as f:
            f.write(f"midnight_shifts_mode,{self.ms_mode}\n")

    def _ms_active(self, date: datetime.date) -> bool:
        """Whether midnight shifts run on the night starting on `date`."""
        if self.ms_mode == 'auto':
            return shifts.has_midnight_shifts(date)
        return self.ms_mode == 'on'

    def _shift_label(self, date: datetime.date, name: str) -> str:
        """'ES1 (16:00-21:00)' for that night's hours, or just the name if there are none."""
        hours = shifts.describe(date, name)
        return f"{name} ({hours})" if hours else name

    # === Command Handling ===

    def handle_message(
        self,
        room_id: str,
        message_text: str,
        person_email: str,
        parent_id: str = None,
        message_id: str = None,
    ):
        """
        Handle an incoming message.

        Args:
            room_id: Space where message was sent
            message_text: The message content
            person_email: Email of sender
            parent_id: Parent message ID if this is a reply
        """
        # WebEx strips the @mention in group spaces, so the bot may receive
        # "ping" instead of "skybot ping". Strip the "skybot" prefix if present.
        message = message_text.strip()
        parts = message.split(maxsplit=1)
        if parts and parts[0].lower() in ('skybot', '@skybot'):
            message = parts[1] if len(parts) == 2 else 'help'
        parts = message.split(maxsplit=1)
        if message.casefold().split() in (["help", "issue"], ["issue", "help"]):
            self.client.send_message(room_id, ISSUE_HELP, markdown=ISSUE_HELP, parent_id=parent_id)
            return
        explicit_issue = bool(parts and parts[0].casefold() == "issue")
        if explicit_issue or (parent_id and message_id and self.issues.accepts_update(room_id, parent_id, person_email)):
            if not message_id or self.client.is_blocked_room(room_id):
                return
            try:
                details = message
                if explicit_issue:
                    details = parts[1] if len(parts) == 2 else ""
                self.issues.handle(room_id, message_id, parent_id, person_email, details,
                                   self._guardrails(), message_text, explicit_issue)
            except Exception:
                logging.getLogger(__name__).exception("Issue reporting failed for message %s", message_id)
                self.client.send_message(room_id, "Issue reporting was interrupted. Reply here with @skyBot issue "
                                         "to resume your draft or check the ticket status.", parent_id=parent_id or message_id)
            return
        # Preserve the original prompt or announcement and keep its body out of the service log.
        if parts and parts[0].lower() in ('ask', '@operators'):
            cmd, raw = parts[0].lower(), parts[1] if len(parts) == 2 else ''
        else:
            raw = ' '.join(message.split())  # Keep capitalization for event titles and space IDs.
            cmd = raw.lower()

        label = f"skybot {cmd}"
        print(f"{label} called from space {room_id} by user {person_email}")
        try:
            handled = self._dispatch(cmd, raw, room_id, person_email, parent_id)
        except Exception as error:
            print(f"{label} FAILED in space {room_id} for user {person_email}")
            self._report_failure(room_id, parent_id, cmd, error, person_email)
            raise
        if handled:
            print(f"{label} delivered to space {room_id} by user {person_email}")
        else:
            print(f"{label} not recognized in space {room_id} from user {person_email}")
            self.client.send_message(
                room_id, "Command not recognized. Send help for a list of commands.", parent_id=parent_id
            )

    def _report_failure(self, room_id: str, parent_id: str, cmd: str, error: Exception, person_email: str):
        """Tell the sender a command failed and why (the traceback goes to the service log).
        Best effort: if this reply can't be sent either, only the log has it."""
        reason = re.sub(r"\s*\[Tracking ID:[^\]]*\]", "", str(error)).strip().splitlines()[0:1]
        reason = (reason[0] if reason else type(error).__name__)[:300]
        text = f"Sorry, `{cmd}` ran into an error: {reason}\nAn admin can find the details in the service log."
        try:
            if cmd == 'archive session':
                # The requesting admin may already have been removed from the space.
                self.client.send_direct_message(person_email, text)
            else:
                self.client.send_message(room_id, text, parent_id=parent_id)
        except Exception:
            pass

    def _dispatch(self, cmd: str, raw: str, room_id: str, person_email: str, parent_id: str = None) -> bool:
        """Run the matching command handler. `cmd` is lowercased for matching; `raw` keeps the
        sender's capitalization. Returns False if the command isn't recognized."""
        # Basic commands (anyone can use)
        if cmd == 'ping':
            self._cmd_ping(room_id, parent_id)
        elif cmd == 'help':
            self._cmd_help(room_id, parent_id)
        elif cmd in ('help admins', 'help admin'):
            self._cmd_help(room_id, parent_id, admins=True)
        elif cmd == 'graph':
            self._cmd_graph(room_id, parent_id)
        elif cmd == 'details':
            self._cmd_details(room_id, extended=False, parent_id=parent_id)
        elif cmd == 'details extended':
            self._cmd_details(room_id, extended=True, parent_id=parent_id)
        elif cmd == 'details today':
            self._cmd_details_today(room_id, parent_id)
        elif cmd == 'sessions':
            self._cmd_sessions(room_id, parent_id)
        elif cmd in ('roster', 'operators', 'admins', 'external'):
            self._cmd_roster(room_id, cmd, parent_id)
        elif cmd == 'ask':
            self._cmd_ask(room_id, raw, person_email, parent_id)
        elif cmd == 'schedule' or (cmd.startswith('schedule ') and len(cmd.split()) == 2):
            self._cmd_schedule_view(room_id, parent_id, cmd.split()[1] if ' ' in cmd else None)

        elif cmd.startswith('trade'):
            self._cmd_trade_shift(room_id, cmd, person_email, parent_id)
        elif cmd.startswith('claim'):
            self._cmd_claim_shift(room_id, cmd, person_email, parent_id)
        elif cmd == 'drop' or cmd.startswith('drop '):
            self._cmd_drop_shift(room_id, cmd, person_email, parent_id)

        elif cmd == 'admin' or cmd.startswith('admin '):
            self._cmd_admin(room_id, cmd, person_email, parent_id)

        # Admin-only commands
        elif cmd == 'hours' or cmd.startswith('hours '):
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_hours(room_id, cmd, person_email, parent_id)
        elif cmd == '@operators':
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_mention_operators(room_id, raw, person_email, parent_id)
        elif cmd == 'permissions true-up':
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_true_up(room_id, parent_id)
        elif cmd == 'member' or cmd.startswith(('member ', 'external ')):
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_member(room_id, cmd, person_email, parent_id)
        elif cmd == 'operator' or cmd.startswith('operator '):
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_operator(room_id, cmd, parent_id)
        elif cmd == 'check sessions':
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_check_sessions(room_id, parent_id)
        elif cmd == 'archive session':
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_archive_session(room_id, person_email)
        elif cmd == 'leave space':
            if self._check_admin(person_email, room_id, parent_id):
                self.client.leave_space(room_id)
        elif cmd.startswith('create session'):
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_create_session(room_id, cmd, parent_id)
        elif cmd == 'cancel':
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_cancel(room_id, parent_id)
        elif cmd == 'uncancel':
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_uncancel(room_id, parent_id)
        elif cmd in ('enable ms', 'disable ms', 'auto ms'):
            if self._check_admin(person_email, room_id, parent_id):
                modes = {'enable ms': 'on', 'disable ms': 'off', 'auto ms': 'auto'}
                self._cmd_set_ms(room_id, modes[cmd], parent_id)
        elif cmd.startswith('schedule'):
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_schedule(room_id, cmd, person_email, parent_id)
        elif cmd.startswith('link session'):
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_link_session(room_id, raw, parent_id)
        elif cmd.startswith('event'):
            if self._check_admin(person_email, room_id, parent_id):
                self._cmd_event(room_id, raw, parent_id)
        else:
            return False
        return True

    def _check_admin(self, email: str, room_id: str, parent_id: str = None) -> bool:
        """Check if user is authorized and send error if not."""
        if self.client.is_authorized(email, self.admins):
            return True
        self.client.send_message(room_id, "You do not have permission to use this command.", parent_id=parent_id)
        return False

    # === Command Implementations ===

    @staticmethod
    def _guardrails():
        guardrails_path = Path(WEBEX_DIR).resolve() / "genai" / "guardrails.md"
        try:
            guardrails = ""
            if guardrails_path.resolve(strict=True) == guardrails_path:
                guardrails = guardrails_path.read_text(encoding="utf-8").strip()
        except (OSError, RuntimeError, UnicodeError):
            guardrails = ""
        return guardrails

    def _cmd_ask(self, room_id, prompt, person_email, parent_id=None):
        """Send a prompt only from the configured Obs AI space."""
        if not self.ai_space_id or normalize_room_id(room_id) != self.ai_space_id:
            self.client.send_message(room_id, "The ask command is only available in Obs AI.", parent_id=parent_id)
            return
        if self.client.is_blocked_room(room_id):
            return
        if not prompt:
            self.client.send_message(room_id, "Send ask followed by your question.", parent_id=parent_id)
            return
        if self.ai_gateway is None:
            self.client.send_message(room_id, "Obs AI is awaiting gateway configuration.", parent_id=parent_id)
            return
        if prompt.strip().casefold() == "usage":
            self._cmd_ask_usage(room_id, parent_id)
            return

        guardrails = self._guardrails()
        if not guardrails:
            self.client.send_message(room_id, "Obs AI is awaiting guardrails configuration.", parent_id=parent_id)
            return

        try:
            wiki_excerpts = find_excerpts(Path(PAGES_ROOT), prompt)
            answer, counts, cost_cents = self.ai_gateway.ask(
                prompt, guardrails, self._obs_ai_reference(room_id), wiki_excerpts
            )
        except GatewayError as error:
            answer = str(error)
            self._log_ai_exchange(person_email, prompt, answer, status="error")
            self.client.send_message(room_id, answer, parent_id=parent_id)
            return
        self._log_ai_exchange(person_email, prompt, answer, status="ok", counts=counts, cost_cents=cost_cents)
        answer = re.sub(r"<@([^>\n]+)>", r"@\1", answer)
        encoded = answer.encode("utf-8")
        shortened = ""
        if len(encoded) > 6000:
            answer = encoded[:6000].decode("utf-8", errors="ignore").rstrip()
            shortened = "\n\n[Response shortened]"
        usage = "Token usage unavailable."
        if counts is not None:
            input_tokens, output_tokens, total_tokens = counts
            usage = f"Tokens — {input_tokens:,} input · {output_tokens:,} output · {total_tokens:,} total"
        markdown = self._ai_markdown(answer)
        self.client.send_message(
            room_id, f"{answer}{shortened}\n\n{usage}",
            markdown=f"{markdown}{shortened}\n\n_{usage}_", parent_id=parent_id,
        )

    def _cmd_ask_usage(self, room_id, parent_id):
        cost = self._format_ai_cost(self._last_ai_cost())
        cycle_spend, cycle_budget = self.ai_gateway.cycle_budget_cents()
        cycle = self._format_ai_cost(cycle_spend)
        if cycle_spend is not None and cycle_budget is not None:
            cycle += f" of {self._format_ai_cost(cycle_budget)}"
            if cycle_budget > 0:
                cycle += f" ({cycle_spend / cycle_budget:.2%} used)"
        self.client.send_message(
            room_id, f"Last Obs AI run — {cost}\nGateway key cycle spend — {cycle}", parent_id=parent_id,
        )

    def _last_ai_cost(self):
        """Return the cost from the latest successful exchange in the transcript."""
        amount = None
        try:
            with AI_TRANSCRIPT_LOCK:
                flags = os.O_RDONLY | os.O_NOFOLLOW
                with os.fdopen(os.open(self.ai_transcript_path, flags), encoding="utf-8") as transcript:
                    for line in transcript:
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(record, dict) and record.get("status") == "ok":
                            amount = record.get("cost_cents")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            logging.getLogger(__name__).exception("Could not read the Obs AI transcript")
            return None
        try:
            cents = Decimal(str(amount))
            if cents.is_finite() and cents >= 0:
                return cents
        except DecimalException:
            pass
        return None

    @staticmethod
    def _format_ai_cost(cents):
        if cents is None:
            return "unavailable"
        if 0 < cents < Decimal("0.0001"):
            return "<$0.000001 (<0.0001¢)"
        dollars, _, fraction = f"{cents / 100:,.6f}".partition(".")
        fraction = fraction.rstrip("0").ljust(2, "0")
        rounded_cents = f"{cents:,.4f}".rstrip("0").rstrip(".")
        return f"${dollars}.{fraction} ({rounded_cents}¢)"

    @staticmethod
    def _ai_markdown(answer):
        """Close an unfinished code fence to keep the usage footer outside it."""
        fence = None
        for match in re.finditer(r"(?m)^ {0,3}(`{3,}|~{3,})([^\n]*)$", answer):
            marker, rest = match.groups()
            if fence is None:
                fence = marker
            elif marker.startswith(fence) and not rest.strip():
                fence = None
        if fence is not None:
            answer += f"\n{fence}"
        return answer

    def _log_ai_exchange(self, person_email, prompt, answer, *, status, counts=None, cost_cents=None):
        """Append a sanitized exchange without interrupting chat if logging fails."""
        record = {
            "time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "username": self.ai_gateway.redact(person_email.split("@", 1)[0]),
            "status": status,
            "prompt": self.ai_gateway.redact(prompt),
            "response": self.ai_gateway.redact(answer),
            "usage": dict(zip(("input_tokens", "output_tokens", "total_tokens"), counts)) if counts else None,
            "cost_cents": str(cost_cents) if cost_cents is not None else None,
        }
        try:
            line = json.dumps(record, ensure_ascii=False) + "\n"
            with AI_TRANSCRIPT_LOCK:
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
                with os.fdopen(os.open(self.ai_transcript_path, flags, 0o600), "a", encoding="utf-8") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(line)
        except (OSError, UnicodeError):
            logging.getLogger(__name__).exception("Could not write the Obs AI transcript")

    @_with_session_lock
    def _obs_ai_reference(self, room_id):
        """Summarize only information available through SkyBot's public commands."""
        today = datetime.date.today()
        lines = [f"Today's local date: {today}", "Session statuses", *self._session_lines(today),
                 "Assignments for tonight and the next two nights (local time)"]
        for day in range(3):
            date = today + datetime.timedelta(days=day)
            lines.append(str(date))
            midnight_active = self._ms_active(date)
            for index, (name, email) in enumerate(self._schedule_for(date)):
                shift = SHIFT_NAMES[index]
                if shift.startswith("MS") and not midnight_active:
                    continue
                if email == "1":
                    holder = "Operator needed"
                else:
                    holder = str(email if (date, index) in self.shift_overrides else name).split("@", 1)[0]
                lines.append(f"- {self._shift_label(date, shift)}: {holder}")
        lines.extend(("", self._help_text(room_id), self._help_text(room_id, admins=True)))
        return "\n".join(lines)

    def _cmd_check_sessions(self, room_id: str, parent_id: str = None):
        """Run the daily check and report back where it was requested."""
        self.client.send_message(room_id, "Checking tonight and the next two nights…", parent_id=parent_id)
        try:
            self.daily_check(reply_room_id=room_id, reply_parent_id=parent_id)
        except Exception:
            logging.getLogger(__name__).exception("On-demand session check failed")
            self.client.send_message(
                room_id,
                "The session check encountered an error. Some updates may have already been applied. "
                "See the SkyBot service log for details.",
                parent_id=parent_id,
            )

    def _cmd_ping(self, room_id: str, parent_id: str = None):
        """Handle ping command."""
        hostname = socket.getfqdn(socket.gethostname())
        reply = f"O lord, he runnin on {hostname}"
        invocation = os.getenv("INVOCATION_ID")
        if invocation:
            unit = "skybot.service"
            status = f"{unit} start time unavailable"
            try:
                result = subprocess.run(
                    ["systemctl", "show", "-p", "InvocationID", "-p", "ExecMainStartTimestamp", unit],
                    capture_output=True, text=True, check=True, timeout=2,
                )
                properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
                started = properties.get("ExecMainStartTimestamp")
                if properties.get("InvocationID") == invocation and started:
                    status = f"{unit} started {started}"
            except (OSError, subprocess.SubprocessError):
                logging.getLogger(__name__).warning("Could not read %s start time", unit, exc_info=True)
            reply += f"\n{status}"
        else:
            reply += "\nSystem service start time unavailable for this run."
        self.client.send_message(room_id, reply, parent_id=parent_id)

    def _cmd_help(self, room_id: str, parent_id: str = None, admins: bool = False):
        """Handle help (everyone) and help admins (admin-only commands)."""
        help_md = self._help_text(room_id, admins)
        self.client.send_message(room_id, help_md, markdown=help_md, parent_id=parent_id)

    def _help_text(self, room_id, admins=False):
        if admins:
            help_md = (
                "**skyBot - Admin commands**\n"
                "Dates are YYYY-MM-DD.\n\n"
                "**Director only**\n"
                "- `admin add username` / `admin remove username` - Grant or revoke admin access\n\n"
                "**Sessions**\n"
                "- `check sessions` - Run the weather check now for tonight and the next two nights\n"
                "- `create session YYYY-MM-DD` - Make a session space by hand (today through two days out)\n"
                "- `cancel` / `uncancel` - Cancel or restore a session. Send it inside that night's session space\n"
                "- `archive session` - Get moderator access, remove everyone else from this Obs Ses space, then archive it\n"
                "- `leave space` - Remove SkyBot from the group space where you send this command\n\n"
                "**Team membership**\n"
                "- `permissions true-up` - Restore missing roster space access and report any invitations that still need attention\n"
                "- `member add username` - Add a general member to General, Events, Training, Obs AI, and Crew Lounge\n"
                "- `external add email` - Add a guest to General, Observing Plans, and existing observing-session spaces. Guests can read and post.\n"
                "- `external remove email` - Remove a registered guest from the team, their guest spaces, and SkyBot roles\n"
                "- `member remove username|email` - Remove a teammate from the team, roster-managed spaces, and SkyBot roles\n"
                "- Only the Director can fully remove an admin. The Director is protected.\n\n"
                "**Operators and schedule**\n"
                "- `@operators MESSAGE` - Mention the telescope crew in Shift Calling. In a group, mention SkyBot first, then type @operators and your message.\n"
                "- `hours USERNAME YYYY-MM-DD` - Get a DM with logged shift hours for the Sunday–Saturday week containing that date\n"
                "- `operator add username` - Add a new operator as a trainee to the roster, staff team, and operator spaces\n"
                "- `operator remove username` - Remove someone from the operator roster and keep their Webex team membership\n"
                "- `operator level username trainee|beginner|intermediate|expert` - Change an existing operator's level\n"
                "- `schedule [next] mon ES1 username` - Change this cycle's weekly schedule, or the next cycle's with `next` (you can also name any date inside a cycle)\n"
                "- `trade YYYY-MM-DD SHIFT username|email` - Move any shift to someone else, even if it isn't yours\n"
                "- `drop YYYY-MM-DD SHIFT` - Open up any shift and ask for coverage\n"
                "- Every shift change is logged and sent to the other admins as a direct message.\n"
                "- `auto ms` - Midnight shifts follow the handbook calendar (the default: late October to late March)\n"
                "- `enable ms` / `disable ms` - Force midnight shifts on or off for every night (undo with `auto ms`)\n\n"
                "**Events and recovery**\n"
                "- `event add YYYY-MM-DD HH:MM-HH:MM Title` - Add an observatory event (open house, tour). Use `event cancel` to remove one\n"
                "- `link session YYYY-MM-DD SPACE_ID` - Reconnect the bot to an existing session space if it loses track\n\n"
                "Full documentation: https://github.com/umbc-research/skyBot-webex/blob/main/WIKI.md\n"
            )
        else:
            tomorrow = datetime.date.today() + datetime.timedelta(days=1)
            ai_help = ""
            if self.ai_space_id and normalize_room_id(room_id) == self.ai_space_id:
                ai_help = (
                    "**Obs AI**\n- `ask QUESTION` - Send a question to the UMBC AI gateway\n"
                    "- `ask usage` - Show the last run cost and current gateway budget usage\n\n"
                )
            help_md = (
                "**skyBot** - the UMBC Observatory helper\n"
                "skyBot watches the weather for the next three nights, makes a space for every night we can "
                "observe, and helps you pick up or swap shifts.\n\n"
                "**How to use it**\n"
                "In a group space, @mention skyBot and then type a command, like `@skyBot sessions`. "
                "In a direct message, just type the command.\n"
                "For UMBC accounts, use a username or its full @umbc.edu address. Use the full email for outside accounts.\n\n"
                "**Report a problem**\n"
                "- `issue DESCRIPTION` - Start a support ticket draft, for example `@skyBot issue The east mirror door will not open.`\n"
                "Mention @skyBot in each update in the same thread. Use `issue submit` to create the RT ticket or `issue cancel` to discard the draft.\n"
                "- `help issue` - See the full walkthrough.\n\n"
                "**Check the weather**\n"
                "- `details` - Cloud cover for tonight and the next two nights\n"
                "- `details today` - Tonight only\n"
                "- `details extended` - Also includes the early morning hours\n"
                "- `graph` - Weather graph for the next 48 hours\n\n"
                "**Sessions and shifts**\n"
                "- `sessions` - Which upcoming nights are GO, cancelled, or still pending\n"
                "\n**Who’s on the team?**\n"
                "- `roster` - Everyone on the staff team, listed by first name and username with their roles\n"
                "- `operators` - First names and usernames of telescope crew, grouped by experience: trainee, beginner, intermediate, and expert\n"
                "- `admins` - People who can manage SkyBot\n"
                "- `external` - Guests on the staff team\n"
                "General members join General, Events, Training, and Obs AI. Operators also join Shift Calling and Shift Trading. Operators, admins, and guests join Observing Plans. "
                "All members join Crew Lounge for general chatter and updates. Guests join General and can post in observing sessions that already exist when they are added.\n\n"
                "**Shift schedule**\n"
                "- `schedule` - The schedule for this cycle (about a month), plus any one-night changes. `schedule next` shows the next cycle\n"
                f"- `claim {tomorrow} GS1` - Take a shift that has no operator yet\n"
                f"- `trade {tomorrow} GS1 username` - Give your own shift to someone else\n"
                f"- `drop {tomorrow} GS1` - Give up your shift and ask for coverage\n\n"
                "Shifts: ES = Evening Shift, MS = Midnight Shift, GS = Graveyard Shift, each with a 1 and a 2 "
                "(ES1, ES2, MS1, MS2, GS1, GS2). Dates are YYYY-MM-DD, "
                "and `claim`, `trade` and `drop` work for tonight and the next two nights. "
                "Operators of all levels and admins can claim shifts. Nobody can hold both "
                "spots in a shift pair. "
                f"{SHIFT_PAIR_RULE}\n\n"
                "**Shift hours**\n"
                "Shift hours change through the year as the nights get longer and shorter, and the long winter nights "
                "(late October to late March) add the two Midnight shifts. Each session space shows that night's hours next to every shift, "
                "like `ES1 (16:00-21:00)`. The full table is in the [UMBC Observatory Handbook](https://drive.google.com/file/d/1G1tbS53TBHvr76NuH4n1vADuXVu-dCDg/view?usp=drive_link), Appendix A (Observing Shift Table).\n\n"
                "**What skyBot does on its own**\n"
                "- Around 12:05 pm it checks the forecast, creates a space for each clear night, and posts a summary to Shift Calling.\n"
                "- Around 3:05 pm it checks tonight again and cancels the session if the weather turned bad.\n"
                "- A night counts as clear when cloud cover averages 30% or less over a four-hour stretch between sunset and sunrise.\n\n"
                "**Other**\n"
                "- `ping` - Show SkyBot’s host, system service name, and last service start time\n"
                "- `help` - Show this message\n"
                "- `help admins` - All admin commands\n\n"
                f"{ai_help}"
                "Full documentation: https://github.com/umbc-research/skyBot-webex/blob/main/WIKI.md\n"
            )
        return help_md

    def _cmd_graph(self, room_id: str, parent_id: str = None):
        """Handle graph command - send weather graph as an embedded image."""
        from time import time
        url = f"https://forecast.weather.gov/meteograms/Plotter.php?lat=39.2906&lon=-76.6093&wfo=LWX&zcode=MDZ011&gset=18&gdiff=3&unit=0&tinfo=EY5&ahour=0&pcmd=00000100100000000000000000000000000000000000000000000000000&lg=en&indu=1!1!1!&dd=&bw=&hrspan=48&pqpfhr=6&psnwhr=6={int(time())}"
        self.client.send_message(room_id, "48-Hour Weather Forecast", files=[url], parent_id=parent_id)

    def _cmd_details(self, room_id: str, extended: bool = False, parent_id: str = None):
        """Handle details command."""
        wc = WeatherCompiler()
        details = "\n\n".join(wc.ccForecast(day, extended) for day in [1, 2, 3])
        self.client.send_message(room_id, details, details, parent_id=parent_id)

    def _cmd_details_today(self, room_id: str, parent_id: str = None):
        """Handle details today command."""
        wc = WeatherCompiler()
        details = wc.ccForecast(1, False)
        self.client.send_message(room_id, details, details, parent_id=parent_id)

    def _external_sessions(self):
        """Map each external member's email to the rooms open at their first add."""
        try:
            with open(self.external_path, newline="") as f:
                return {email: room_ids for email, *room_ids in csv.reader(f)}
        except FileNotFoundError:
            return {}

    def _cmd_roster(self, room_id: str, cmd: str, parent_id: str = None):
        def section(title, names):
            names = sorted(names)
            return f"**{title}** ({len(names)})\n{', '.join(names) if names else 'none'}"

        def person_label(email, names):
            username = email.split('@', 1)[0]
            first = " ".join(names.get(email, "").split())
            if not first or "@" in first:
                return username
            return f"{first} ({username})"

        if cmd == 'admins':
            msg = section("Admins", {email.split('@')[0].lower() for email in self.admins})
        elif cmd == 'operators':
            operators = read_operators(self.operators_path)
            names = self.client.roster_first_names([operator_email(name) for name in operators])
            msg = "\n\n".join(section(level.capitalize(), (person_label(operator_email(name), names)
                                                         for name, role in operators.items() if role == level))
                              for level in OPERATOR_LEVELS)
        else:
            guests = self._external_sessions()
            if cmd == 'external':
                members = self.client.staff_member_emails()
                msg = section("External members", (email.split('@')[0] for email in members if email in guests))
            else:
                members = self.client.roster_first_names()
                admins = set(self.admins)
                operators = self._operator_levels()
                lines = [f"**Observatory team roster** ({len(members)})",
                         "Each line shows a first name (when available), username, and roles. General members take part in team activities. "
                         "External members are guests. Operators staff telescope shifts. Admins manage SkyBot."]
                for email in sorted(members):
                    roles = []
                    if email in guests:
                        roles.append("External member")
                    if email in operators:
                        roles.append(f"Operator · {operators[email].capitalize()}")
                    if email in admins:
                        roles.append("Admin")
                    lines.append(f"- {person_label(email, members)} — {' | '.join(roles) or 'General member'}")
                msg = "\n".join(lines)
        if cmd in ("roster", "operators"):
            msg += "\n\n" + SHIFT_PAIR_RULE
        self._send_listing(room_id, msg, cmd, parent_id)

    def _send_listing(self, room_id, msg, cmd, parent_id):
        if len(msg.encode("utf-8")) > 7000:
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / f"{cmd}.txt"
                path.write_text(msg.replace("**", ""), encoding="utf-8")
                self.client.send_message(room_id, "The full list is attached.", files=[str(path)], parent_id=parent_id)
        else:
            self.client.send_message(room_id, msg, markdown=msg, parent_id=parent_id)

    def _general_spaces(self):
        return [("Events", self.events_space_id), ("Training", self.training_space_id),
                ("Obs AI", self.ai_space_id)]

    def _removal_states(self):
        try:
            with open(self.removals_path, newline="") as f:
                return dict(csv.reader(f))
        except FileNotFoundError:
            return {}

    def _set_removal_state(self, email, state):
        states = self._removal_states()
        if states.get(email) == state:
            return
        if state is None:
            del states[email]
        else:
            states[email] = state
        save_roster(self.removals_path, states.items())

    def _cmd_mention_operators(self, room_id, message, sender, parent_id):
        destination = self.shift_calling_space_id
        if not message.strip():
            self.client.send_message(room_id, "Use `@operators MESSAGE` to announce something in Shift Calling.",
                                     parent_id=parent_id)
            return
        if not destination:
            self.client.send_message(room_id, "Set WEBEX_SHIFT_CALLING_SPACE_ID before mentioning operators.",
                                     parent_id=parent_id)
            return

        operators = self._operator_levels().keys() - self._removal_states().keys()
        if not operators:
            self.client.send_message(room_id, "There are no operators to mention.", parent_id=parent_id)
            return
        members = self.client.space_member_emails(destination)
        recipients = sorted(operators & members)
        missing = sorted(email.split('@')[0] for email in operators - members)
        gap = ""
        if missing:
            gap = " Missing from Shift Calling: " + ", ".join(missing) + ". Run `permissions true-up` to restore access."
        if not recipients:
            self._send_listing(room_id, "No operator mentions were sent." + gap, "operators", parent_id)
            return

        same_room = normalize_room_id(room_id) == destination
        thread = parent_id if same_room else None
        username = sender.split('@')[0]
        heading = f"**Operator announcement from {username}**"
        body = f"{heading}\n\n{html.escape(message.strip(), quote=False)}\n\n"
        if len(body.encode()) + max(len(self.client.mention_person(e).encode()) for e in recipients) > 7000:
            self.client.send_message(room_id, "Shorten the announcement so it fits in a Webex message.",
                                     parent_id=parent_id)
            return
        # Keep short announcements in one post. Overflow mentions go into the same thread.
        post = body
        batches = []
        for email in recipients:
            mention = self.client.mention_person(email)
            if len((post + mention).encode()) > 7000:
                batches.append(post.rstrip())
                post = ""
            post += mention + " "
        batches.append(post.rstrip())
        for index, markdown in enumerate(batches):
            try:
                fallback = f"Operator announcement from {username}"
                if index == 0:
                    fallback += "\n" + message.strip()
                posted = self.client.send_message(destination, fallback, markdown=markdown, parent_id=thread)
                if not posted:
                    raise RuntimeError("Shift Calling did not accept the post.")
            except Exception:
                logging.exception("Could not confirm operator announcement in Shift Calling")
                self.client.send_message(room_id, f"Webex did not confirm the announcement. {index} of "
                                         f"{len(batches)} posts confirmed. Check Shift Calling before retrying.",
                                         parent_id=parent_id)
                return
            thread = thread or posted
        if not same_room or missing:
            self._send_listing(room_id, f"Mentioned {len(recipients)} operators in Shift Calling." + gap,
                               "operator-mentions", parent_id)

    def _operator_spaces(self):
        return self._general_spaces() + [("Shift Calling", self.shift_calling_space_id),
                                        ("Shift Trading", self.shift_trading_space_id), self.observing_plans]

    @_with_session_lock
    def _cmd_true_up(self, room_id, parent_id):
        members = self.client.staff_member_emails()
        operators = self._operator_levels()
        guests = self._external_sessions()
        sessions = self.client.staff_session_spaces() if guests else {}
        failures = []
        added = 0
        pending_removals = {e for e, state in self._removal_states().items() if state != "removed"}
        team_people = members | operators.keys() | guests.keys()
        people = (team_people | set(self.admins)) - pending_removals
        for email in sorted(people):
            if email in team_people and email not in members:
                try:
                    self.client.ensure_staff_team_member(email)
                except Exception:
                    logging.exception("True-up could not confirm staff team membership for %s", email)
                    failures.append(f"{email.split('@')[0]} — staff team")
                    continue
            if email in operators:
                spaces = self._operator_spaces()
            else:
                spaces = self._general_spaces() if email in members and email not in guests else []
                if email in guests or email in self.admins:
                    spaces.append(self.observing_plans)
            if email in guests:
                spaces += [(sessions[r], r) for r in guests[email] if r in sessions]
            _, pending, invitations = self._ensure_roster_spaces(email, spaces)
            added += invitations
            if pending:
                failures.append(f"{email.split('@')[0]} — {', '.join(pending)}")
        reply = f"Checked {len(people)} people. Added {added} missing space memberships."
        if failures:
            reply += "\nStill needed:\n" + "\n".join(failures)
        else:
            reply += " All required memberships confirmed."
        if pending_removals:
            names = sorted(e.split('@')[0] for e in pending_removals)
            reply += "\nSkipped pending removals: " + ", ".join(names)
        self._send_listing(room_id, reply, "permissions", parent_id)

    @_with_session_lock
    def _cmd_member(self, room_id: str, cmd: str, sender: str, parent_id: str = None):
        args = cmd.split()
        external = args[0] == 'external'
        usage = "external add EMAIL" if external else "member add USERNAME"
        remove_usage = "external remove EMAIL" if external else "member remove USERNAME|EMAIL"
        email = member_email(args[2]) if len(args) == 3 else None
        if len(args) != 3 or args[1] not in ("add", "remove"):
            reply = f"Use `{usage}` or `{remove_usage}`."
        elif args[1] == "remove":
            if not email:
                reply = f"Use `{remove_usage}`."
            elif email == DIRECTOR_EMAIL:
                reply = "The Director is protected from removal."
            else:
                reply = self._remove_member(email, external, sender)
        elif external and not email:
            reply = "Enter the guest’s full Webex email address."
        elif not external and not umbc_username(args[2]):
            reply = "Enter a valid UMBC username or @umbc.edu address."
        else:
            if external:
                rooms = self.client.staff_session_spaces()
                guests = self._external_sessions()
                if email not in guests:
                    guests[email] = sorted(rooms)
                    save_roster(self.external_path, ((guest, *ids) for guest, ids in guests.items()))
                spaces = [(rooms[r], r) for r in guests[email] if r in rooms] + [self.observing_plans]
            else:
                spaces = self._general_spaces()
            reply = self._join_spaces(email, spaces, f"Retry with `{usage}` for the same person.")
        self.client.send_message(room_id, reply, parent_id=parent_id)

    def _remove_member(self, email, external, sender):
        guests = self._external_sessions()
        username = email.split('@')[0]
        state = self._removal_states().get(email)
        if external and email not in guests and state != "pending_guest":
            return f"{username} is not registered as an external member."
        if email in self.admins and sender.lower() != DIRECTOR_EMAIL:
            return "Only the Director can remove an admin from the team."

        operators = read_operators(self.operators_path)
        is_operator = operator_email(username) == email and username in operators
        if (state in (None, "removed") and email not in guests and not is_operator and email not in self.admins
                and email not in self.client.staff_member_emails()):
            return f"{username} is not on the staff team or a SkyBot roster."

        self._set_removal_state(email, "pending_guest" if external else "pending_member")
        sessions = self.client.staff_session_spaces()
        if external and not is_operator:
            spaces = [(sessions[r], r) for r in guests.get(email, []) if r in sessions] + [self.observing_plans]
        else:
            spaces = self._operator_spaces() + [(title, room) for room, title in sessions.items()]
        pending = []
        for name, space_id in (*spaces, self.crew_lounge):
            if space_id and not self.client.remove_person_from_space(space_id, email):
                pending.append(name)
        if pending:
            return f"Still needed for {username}: {', '.join(pending)}. Retry the same removal command."

        # Keep the roster entries until Webex succeeds so the command can be retried.
        self.client.remove_staff_team_member(email)
        if is_operator:
            del operators[username]
            save_roster(self.operators_path, operators.items())
        if email in self.admins:
            admins = set(self.admins) - {email}
            save_roster(self.admins_path, ((address,) for address in admins - {DIRECTOR_EMAIL}))
            self.admins = sorted(admins)
        if email in guests:
            del guests[email]
            save_roster(self.external_path, ((guest, *ids) for guest, ids in guests.items()))
        self._set_removal_state(email, "removed")
        reply = f"Removed {username} from the staff team, roster-managed spaces, and SkyBot roles."
        if is_operator or email in self.permanent_space_members:
            reply += " Review existing shift assignments and permanent session invitations."
        return reply

    @_with_session_lock
    def _cmd_admin(self, room_id: str, cmd: str, person_email: str, parent_id: str = None):
        """Grant or revoke admin access for the Director."""
        if person_email.lower() != DIRECTOR_EMAIL:
            self.client.send_message(room_id, "Only the Director can change admin access.", parent_id=parent_id)
            return

        args = cmd.split()
        if len(args) != 3 or args[1] not in ('add', 'remove'):
            self.client.send_message(room_id, "Use `admin add USERNAME` or `admin remove USERNAME`.",
                                     parent_id=parent_id)
            return

        action, target = args[1:]
        username = umbc_username(target)
        if username:
            email = operator_email(username)
        elif action == 'remove' and target in self.admins:
            email = target  # Allow removal of legacy entries by their exact address.
        else:
            self.client.send_message(room_id, "Enter a valid UMBC username or @umbc.edu address.", parent_id=parent_id)
            return

        username = email.split('@', 1)[0]
        admins = set(self.admins)
        if email == DIRECTOR_EMAIL:
            reply = "The Director always has admin access."
        elif action == 'add' and email in admins:
            reply = f"{username} is already an admin."
        elif action == 'remove' and email not in admins:
            reply = f"{username} is not an admin."
        else:
            if action == 'add':
                admins.add(email)
                reply = f"{username} is now an admin."
            else:
                admins.remove(email)
                reply = f"Removed admin access for {username}."
            save_roster(self.admins_path, ((address,) for address in admins - {DIRECTOR_EMAIL}))
            self.admins = sorted(admins)

        if action == 'add':
            confirmed, pending, _ = self._ensure_roster_spaces(email, [self.observing_plans])
            if confirmed:
                reply += f" Confirmed spaces: {', '.join(confirmed)}."
            if pending:
                reply += f" Still needed: {', '.join(pending)}. Retry with `permissions true-up`."

        self.client.send_message(room_id, reply, parent_id=parent_id)

    @_with_session_lock
    def _cmd_operator(self, room_id: str, cmd: str, parent_id: str = None):
        """Manage operator roster entries and levels."""
        args = cmd.split()
        if len(args) >= 2 and args[1] == 'remove':
            self._cmd_remove_operator(room_id, args, parent_id)
            return
        adding = len(args) == 3 and args[1] == 'add'
        requested_level = TRAINEE if args[-1] == 'training' else args[-1]
        changing = len(args) == 4 and args[1] == 'level' and requested_level in OPERATOR_LEVELS
        if not (adding or changing):
            self.client.send_message(
                room_id, "Use `operator add USERNAME`, `operator remove USERNAME`, or "
                "`operator level USERNAME trainee|beginner|intermediate|expert`.", parent_id=parent_id
            )
            return

        username = umbc_username(args[2])
        if not username or username in ('0', '1'):
            self.client.send_message(room_id, "Enter a valid UMBC username or @umbc.edu address.", parent_id=parent_id)
            return
        roster = read_operators(self.operators_path)
        previous = roster.get(username)
        if changing and previous is None:
            self.client.send_message(room_id, f"{username} is not on the roster.", parent_id=parent_id)
            return
        level = (previous or TRAINEE) if adding else requested_level

        if level not in EXPERIENCED_LEVELS and level != previous:
            levels = {operator_email(name): status for name, status in roster.items()}
            email = operator_email(username)
            levels[email] = level
            conflict = self._level_change_conflict(email, levels)
            if conflict:
                date, first, second = conflict
                self.client.send_message(
                    room_id, f"Changing {username} to {level} would leave {first}/{second} on {date} "
                    "without an Intermediate or Expert operator. Change those assignments first.", parent_id=parent_id
                )
                return

        if adding and previous:
            reply = f"{username} is already on the roster."
        else:
            roster[username] = level
            save_roster(self.operators_path, roster.items())
            reply = f"{username} is now listed as Operator · {level.capitalize()}."

        if adding:
            spaces = self._operator_spaces()
            reply += " " + self._join_spaces(operator_email(username), spaces,
                                             f"Retry with `operator add {username}`.")
        self.client.send_message(room_id, reply, parent_id=parent_id)

    def _join_spaces(self, email, spaces, retry):
        try:
            self.client.ensure_staff_team_member(email)
        except Exception:
            logging.getLogger(__name__).exception("Could not confirm staff team membership for %s", email)
            return f"SkyBot could not confirm membership in {STAFF_TEAM}. {retry}"

        self._set_removal_state(email, None)
        confirmed, pending, _ = self._ensure_roster_spaces(email, spaces)
        confirmed.insert(0, "General")  # Included with staff team membership.
        reply = f"Joined {STAFF_TEAM}. Confirmed spaces: {', '.join(confirmed)}."
        if pending:
            reply += f" Still needed: {', '.join(pending)}. {retry}"
        return reply

    def _ensure_roster_spaces(self, email, spaces):
        """Ensure role-specific spaces plus Crew Lounge for every roster member."""
        confirmed = []
        pending = []
        added = 0
        for name, room_id in (*spaces, self.crew_lounge):
            if not room_id:
                pending.append(f"{name} (space ID missing)")
                continue
            try:
                if self.client.ensure_space_member(room_id, email):
                    added += 1
                confirmed.append(name)
            except Exception:
                logging.getLogger(__name__).exception("Could not confirm %s membership for %s", name, email)
                pending.append(name)
        return confirmed, pending, added

    def _cmd_remove_operator(self, room_id, args, parent_id=None):
        username = umbc_username(args[2]) if len(args) == 3 else None
        if not username or username in ('0', '1'):
            self.client.send_message(room_id, "Use `operator remove USERNAME` with a UMBC username.",
                                     parent_id=parent_id)
            return

        if operator_email(username) == DIRECTOR_EMAIL:
            self.client.send_message(room_id, "The Director is protected from removal.", parent_id=parent_id)
            return
        roster = read_operators(self.operators_path)
        if username in roster:
            del roster[username]
            save_roster(self.operators_path, roster.items())
            reply = f"Removed {username} from the operator roster."
        else:
            reply = f"{username} is not on the roster."
        self.client.send_message(room_id, reply, parent_id=parent_id)

    def _level_change_conflict(self, email, levels):
        """Find an upcoming weekly or one-night pairing that a level change would invalidate."""
        today = datetime.date.today()
        next_start = shifts.cycle_bounds(today)[1] + datetime.timedelta(days=1)
        last = shifts.cycle_bounds(next_start)[1]
        for offset in range((last - today).days + 1):
            date = today + datetime.timedelta(days=offset)
            weekly = self._reader_for(date).getSchedule(date.weekday())
            for schedule in (weekly, self._schedule_for(date)):
                for first in range(0, len(SHIFT_NAMES), 2):
                    second = first + 1
                    holders = (str(schedule[first][1]).lower(), str(schedule[second][1]).lower())
                    if email in holders and self._pair_needs_experience(*holders, levels):
                        return date, SHIFT_NAMES[first], SHIFT_NAMES[second]
        return None

    @_with_session_lock
    def _cmd_schedule_view(self, room_id: str, parent_id: str = None, token: str = None):
        """Handle `schedule` (anyone): the weekly schedule for this cycle and any one-night changes,
        or `schedule next` / `schedule YYYY-MM-DD` for another cycle. Usernames only."""
        today = datetime.date.today()
        this_cycle = shifts.cycle_bounds(today)
        next_cycle = shifts.cycle_bounds(this_cycle[1] + datetime.timedelta(days=1))

        if token is None:
            first, last = this_cycle
            parts = [f"**This schedule cycle: {first} to {last}**", *self._cycle_grid(first)]
            changes = self._one_night_changes(today)
            parts += ["**Changes for specific nights**", *(changes or ["No one-night changes right now."])]
            nxt = "scheduled (`schedule next` to see it)" if self._reader_for(next_cycle[0]).hasAssignments() else "not scheduled yet"
            parts += ["", f"**Next cycle: {next_cycle[0]} to {next_cycle[1]}** - {nxt}.",
                      "Change a single night with `claim`, `trade` or `drop` (see `help`). Admins change the weekly schedule."]
        else:
            cycle = self._pick_cycle(room_id, parent_id, token, this_cycle, next_cycle)
            if not cycle:
                return
            first, last = cycle
            parts = [f"**Schedule cycle {first} to {last}**", *self._cycle_grid(first)]
            if not self._reader_for(first).hasAssignments():
                parts.append("Nobody is scheduled for this cycle yet.")
        msg = "\n".join(parts)
        self.client.send_message(room_id, msg, markdown=msg, parent_id=parent_id)

    def _pick_cycle(self, room_id, parent_id, token, this_cycle, next_cycle):
        """The cycle named by `next` or a date, limited to this cycle and the next one.
        Replies with the reason and returns None otherwise."""
        if token == 'next':
            return next_cycle
        try:
            cycle = shifts.cycle_bounds(datetime.date.fromisoformat(token))
        except ValueError:
            self.client.send_message(
                room_id, "Name a cycle with `next` or a date inside it (YYYY-MM-DD).", parent_id=parent_id
            )
            return None
        if cycle[0] not in (this_cycle[0], next_cycle[0]):
            self.client.send_message(
                room_id,
                f"Only this cycle ({this_cycle[0]} to {this_cycle[1]}) and the next "
                f"({next_cycle[0]} to {next_cycle[1]}) can be used.",
                parent_id=parent_id
            )
            return None
        return cycle

    def _cycle_grid(self, first: datetime.date) -> list:
        """The cycle's weekly schedule as a text grid (usernames only), as a list of lines."""
        reader = self._reader_for(first)
        ms_active = self._ms_active(max(first, datetime.date.today()))
        columns = [i for i, name in enumerate(SHIFT_NAMES) if ms_active or not name.startswith('MS')]
        username = lambda entry: 'open' if entry[1] == '1' else entry[0]
        rows = [[SHIFT_NAMES[i] for i in columns]]
        rows += [[username(reader.schedule[d][i]) for i in columns] for d in range(7)]
        widths = [max(len(row[c]) for row in rows) + 2 for c in range(len(columns))]
        line = lambda label, row: (label.ljust(5) + "".join(cell.ljust(w) for cell, w in zip(row, widths))).rstrip()
        return ["```text", line("", rows[0]), *(line(DAY_NAMES[d], rows[d + 1]) for d in range(7)), "```"]

    def _one_night_changes(self, today: datetime.date) -> list:
        """Upcoming claims/trades/drops that differ from the weekly schedule, one line each."""
        changes = []
        for (date, i), email in sorted(self.shift_overrides.items()):
            if date < today or (SHIFT_NAMES[i].startswith('MS') and not self._ms_active(date)):
                continue
            weekly_entry = self._reader_for(date).schedule[date.weekday()][i]
            weekly = 'open' if weekly_entry[1] == '1' else weekly_entry[0]
            now = 'open' if email == '1' else email.split('@')[0]
            if now != weekly:
                changes.append(f"- {date} {SHIFT_NAMES[i]}: {now} (weekly: {weekly})")
        return changes

    def _cmd_sessions(self, room_id: str, parent_id: str = None):
        """Handle sessions command - list recent sessions."""
        lines = ["**Recent Sessions:**", "", *self._session_lines(datetime.date.today())]
        self.client.send_message(room_id, "\n".join(lines), parent_id=parent_id)

    def _session_lines(self, today):
        lines = []
        for i in range(4):
            date = today + datetime.timedelta(days=i)
            session = self._session_for_day(i + 1)
            if session['archived']:
                lines.append(f"{date}: Archived")
            elif session['parent_id']:
                if session['is_cancelled']:
                    status = "CANCELLED"
                elif session['is_clear']:
                    status = "GO"
                else:
                    status = "Pending"
                lines.append(f"{date}: {status}")
            else:
                lines.append(f"{date}: No session created")

        return lines

    @_with_session_lock
    def _cmd_create_session(self, room_id: str, cmd: str, parent_id: str = None):
        """Handle create session YYYY-MM-DD command."""
        parts = cmd.split()
        if len(parts) != 3:
            self.client.send_message(
                room_id,
                "Usage: create session YYYY-MM-DD (e.g. create session 2026-04-30)",
                parent_id=parent_id
            )
            return

        try:
            target_date = datetime.date.fromisoformat(parts[2])
        except ValueError:
            self.client.send_message(
                room_id,
                "Invalid date format. Use YYYY-MM-DD (e.g. create session 2026-04-30)",
                parent_id=parent_id
            )
            return

        today = datetime.date.today()
        day = (target_date - today).days + 1

        if day < 1 or day > 3:
            self.client.send_message(
                room_id,
                f"Date must be today, tomorrow, or the day after ({today} to {today + datetime.timedelta(days=2)}).",
                parent_id=parent_id
            )
            return

        session = self._session_for_day(day)
        if session['archived']:
            self.client.send_message(room_id, f"The session space for {target_date} was archived.", parent_id=parent_id)
            return
        if session['parent_id'] or self._adopt_existing_space(day):
            self.state.write_sessions()
            self.client.send_message(
                room_id,
                f"A session space already exists for {target_date}.",
                parent_id=parent_id
            )
            return

        wc = WeatherCompiler()
        space_id = self._create_session_thread(day, wc)
        self.state.set_session_for_day(day, parent_id=space_id, is_clear=True)
        self.state.write_sessions()
        if day == 1:
            self._log_tonight()
        self.client.send_message(room_id, f"Session space created for {target_date}.", parent_id=parent_id)

    @_with_session_lock
    def _cmd_archive_session(self, room_id, person_email):
        session_date = self.client.archive_session(room_id)
        day = (session_date - datetime.date.today()).days + 1
        if 1 <= day <= 4 and self.state.get_session_for_day(day)['parent_id'] in (None, room_id):
            self.state.set_session_for_day(day, archived=True)
            self.state.write_sessions()
        try:
            self.client.send_direct_message(person_email, f"Archived Obs Ses {session_date}.")
        except Exception:
            logging.getLogger(__name__).exception("Could not confirm the archive by DM")

    @_with_session_lock
    def _cmd_cancel(self, room_id: str, parent_id: str = None):
        """Handle cancel command."""
        day = self.state.find_day_by_parent_id(room_id)

        if day is None:
            self.client.send_message(
                room_id,
                "Please use this command inside a session space."
            )
            return

        session = self._session_for_day(day)
        if session['is_cancelled']:
            self.client.send_message(room_id, "This session is already cancelled.")
            return

        # Cancel the session
        self.state.set_session_for_day(day, is_cancelled=True, is_clear=False)
        self.state.write_sessions()
        if day == 1:
            self._log_tonight()

        # Post to the session thread
        self.session_manager.post_status_cancelled(session['parent_id'])
        self.client.send_message(room_id, "Session has been cancelled.")

    @_with_session_lock
    def _cmd_uncancel(self, room_id: str, parent_id: str = None):
        """Handle uncancel command."""
        day = self.state.find_day_by_parent_id(room_id)

        if day is None:
            self.client.send_message(
                room_id,
                "Please use this command inside a session space."
            )
            return

        session = self._session_for_day(day)
        if not session['is_cancelled']:
            self.client.send_message(room_id, "This session is not currently cancelled.")
            return

        # Uncancel the session
        self.state.set_session_for_day(day, is_cancelled=False, is_clear=True)
        self.state.write_sessions()
        if day == 1:
            self._log_tonight()

        # Post to the session space
        self.session_manager.post_uncancelled(session['parent_id'])
        self._post_schedule(session['parent_id'], session['date'])

        # Ping the schedule coordinator to restore the calendar shifts
        coord = " ".join(
            self.client.mention_person(e.strip())
            for e in self.schedule_coordinator_email.split(",") if e.strip()
        )
        note = f"{coord} please recreate the calendar shifts for this session."
        self.client.send_message(session['parent_id'], note, markdown=note)

        self.client.send_message(room_id, "Session has been uncancelled.")

    def _cmd_set_ms(self, room_id: str, mode: str, parent_id: str = None):
        """Set the midnight-shift mode: 'on', 'off', or 'auto' (follow the handbook calendar)."""
        self.ms_mode = mode
        self._write_config()
        messages = {
            'on': "Midnight shifts are ON for every night until you run `auto ms`.",
            'off': "Midnight shifts are OFF for every night until you run `auto ms`.",
            'auto': "Midnight shifts now follow the handbook calendar (on from late October to late March).",
        }
        self.client.send_message(room_id, messages[mode], parent_id=parent_id)

    @staticmethod
    def _pair_needs_experience(first_email, second_email, levels):
        return all(email not in ("", "0", "1") and levels.get(email) not in EXPERIENCED_LEVELS
                   for email in (first_email, second_email))

    def _pair_level_conflict(self, email, partner_email, levels, shift, partner, when):
        if self._pair_needs_experience(email, partner_email, levels):
            return f"{shift}/{partner} on {when} needs at least one Intermediate or Expert operator."
        return None

    def _weekly_pair_conflict(self, reader, cycle, day_s: str, shift_s: str, username: str):
        """Explain a conflict with the partner shift in the weekly or one-night schedule."""
        day_s, shift_s = day_s.lower(), shift_s.upper()
        day = next((i for i, n in enumerate(DAY_FULL_NAMES) if day_s in (n, n[:3])), None)
        if day is None or shift_s not in SHIFT_NAMES:
            return None
        index = SHIFT_NAMES.index(shift_s)
        partner = index ^ 1
        partner_name, partner_email = reader.schedule[day][partner]
        partner_shift = SHIFT_NAMES[partner]
        day_name = DAY_FULL_NAMES[day].capitalize()
        levels = self._operator_levels()
        email = operator_email(username.lower())
        if str(partner_name).lower() == username.lower() or email == str(partner_email).lower():
            return (f"{username} already has {partner_shift} on {day_name}s in this cycle, which overlaps "
                    f"{shift_s}. Nobody can hold both shifts of a pair.")

        conflict = self._pair_level_conflict(email, str(partner_email).lower(), levels, shift_s,
                                             partner_shift, f"{day_name}s")
        if conflict:
            return conflict

        today = datetime.date.today()
        for (date, i), holder in sorted(self.shift_overrides.items()):
            if (i != partner or not max(today, cycle[0]) <= date <= cycle[1]
                    or date.weekday() != day or (date, index) in self.shift_overrides):
                continue
            if email == holder.lower():
                return (f"{username} already has {partner_shift} on {date}, which overlaps {shift_s}. "
                        "Nobody can hold both shifts of a pair.")
            conflict = self._pair_level_conflict(email, holder.lower(), levels, shift_s, partner_shift, date)
            if conflict:
                return conflict
        return None

    @_with_session_lock
    def _cmd_schedule(self, room_id: str, cmd: str, person_email: str, parent_id: str = None):
        """Handle `schedule [next|YYYY-MM-DD] DAY SHIFT USERNAME` (admins): change the weekly
        schedule of this cycle, or of the next one (named by `next` or any date inside it)."""
        usage = ("Usage: schedule [next|YYYY-MM-DD] DAY SHIFT USERNAME "
                 "(e.g. schedule mon ES1 broslin1, or schedule next mon ES1 broslin1)")
        args = cmd.split()[1:]
        if len(args) not in (3, 4):
            self.client.send_message(room_id, usage, parent_id=parent_id)
            return

        today = datetime.date.today()
        this_cycle = shifts.cycle_bounds(today)
        cycle = this_cycle
        if len(args) == 4:
            next_cycle = shifts.cycle_bounds(this_cycle[1] + datetime.timedelta(days=1))
            cycle = self._pick_cycle(room_id, parent_id, args[0].lower(), this_cycle, next_cycle)
            if not cycle:
                return
            args = args[1:]
        day_s, shift_s, target = args
        username = umbc_username(target)
        if not username:
            self.client.send_message(room_id, "Enter a valid UMBC username or @umbc.edu address.", parent_id=parent_id)
            return
        reader = self._reader_for(cycle[0])

        conflict = self._weekly_pair_conflict(reader, cycle, day_s, shift_s, username)
        if conflict:
            self.client.send_message(room_id, conflict, parent_id=parent_id)
            return

        before = [[shift[1] for shift in day] for day in reader.schedule]
        result = reader.changeSchedule(f"skybot schedule {day_s} {shift_s} {username}")
        for d, day in enumerate(reader.schedule):
            for i, shift in enumerate(day):
                if shift[1] != before[d][i]:
                    self._record_change('schedule', f"every {DAY_NAMES[d]} (cycle {cycle[0]})",
                                        SHIFT_NAMES[i], before[d][i], shift[1], person_email)
        if result == "Shift successfully set":
            result += f" for the cycle {cycle[0]} to {cycle[1]}."
        self.client.send_message(room_id, result, parent_id=parent_id)

    @_with_session_lock
    def _cmd_link_session(self, room_id: str, cmd: str, parent_id: str = None):
        """Handle link session YYYY-MM-DD SPACE_ID command - recovery for out-of-sync sessions.csv."""
        parts = cmd.split()
        if len(parts) != 4:
            self.client.send_message(
                room_id,
                "Usage: link session YYYY-MM-DD SPACE_ID",
                parent_id=parent_id
            )
            return

        try:
            target_date = datetime.date.fromisoformat(parts[2])
        except ValueError:
            self.client.send_message(
                room_id,
                "Invalid date format. Use YYYY-MM-DD (e.g. link session 2026-04-30 SPACE_ID)",
                parent_id=parent_id
            )
            return

        today = datetime.date.today()
        day = (target_date - today).days + 1

        if day < 1 or day > 4:
            self.client.send_message(
                room_id,
                f"Date must be within the tracked window ({today} to {today + datetime.timedelta(days=3)}).",
                parent_id=parent_id
            )
            return

        space_id = normalize_room_id(parts[3])
        self.client.ensure_session_team(space_id, SessionManager.space_title(target_date))
        self.state.set_session_for_day(day, parent_id=space_id, archived=False)
        self.state.write_sessions()
        self.client.send_message(room_id, f"Linked {target_date} to space {space_id}.", parent_id=parent_id)

    def _cmd_event(self, room_id: str, cmd: str, parent_id: str = None):
        """Handle: event add|cancel YYYY-MM-DD HH:MM[-HH:MM] <title>
        Adds/cancels an observatory event (open house, tour, etc.) on the Events space."""
        usage = "Usage: event add|cancel YYYY-MM-DD HH:MM[-HH:MM] <title>  (e.g. event add 2026-09-15 18:00-20:00 Open House)"
        parts = cmd.split(maxsplit=4)  # ['event', action, date, time, 'title words']
        if len(parts) < 5 or parts[1].lower() not in ('add', 'cancel'):
            self.client.send_message(room_id, usage, parent_id=parent_id)
            return

        _, action, date_s, time_s, title = parts
        action = action.lower()
        try:
            date = datetime.date.fromisoformat(date_s)
            start_s, _, end_s = time_s.partition('-')
            start = datetime.datetime.combine(date, datetime.time.fromisoformat(start_s))
            if end_s:
                end = datetime.datetime.combine(date, datetime.time.fromisoformat(end_s))
            else:
                end = start + datetime.timedelta(hours=1)  # ponytail: default 1h; give HH:MM-HH:MM for longer
        except ValueError:
            self.client.send_message(room_id, usage, parent_id=parent_id)
            return

        if action == 'add':
            self.events.publish_event(title, start, end)
            self.client.send_message(room_id, f"Added '{title}' on {date} to the Events space.", parent_id=parent_id)
        else:
            self.events.cancel_event(title, start, end)
            self.client.send_message(room_id, f"Cancelled '{title}' on {date} in the Events space.", parent_id=parent_id)

    # === Scheduled Tasks ===

    @_with_session_lock
    def daily_check(self, reply_room_id: str = None, reply_parent_id: str = None):
        """
        Daily weather check - runs at 12:05 UTC.
        Creates new session threads and updates existing ones.
        """
        print("Running daily check...")
        wc = WeatherCompiler()

        # Check each of the next 3 days
        for day in [1, 2, 3]:
            self._check_session(day, wc)

        self.state.write_sessions()
        self._log_tonight()

        status_lines = []
        for day in [1, 2, 3]:
            session = self._session_for_day(day)
            date_str = session['date'].strftime('%Y-%m-%d')
            if session['archived']:
                status = "Archived"
            elif session['is_cancelled']:
                status = "Cancelled"
            elif session['is_clear']:
                status = "Go!"
            else:
                status = "Looks bad"
            status_lines.append(f"{date_str}: {status}")

        summary = "\n".join(["Daily checks complete", *status_lines])
        reminder = self._schedule_reminder()
        if reminder:
            summary += "\n\n" + reminder

        if reply_room_id:
            self.client.send_message(reply_room_id, summary, parent_id=reply_parent_id)

        if self.shift_calling_space_id and (self.shift_calling_space_id != reply_room_id or reply_parent_id):
            self.client.send_message(self.shift_calling_space_id, summary)

        print("Daily check complete")

    def _schedule_reminder(self):
        """A warning for the daily summary when this cycle has nobody scheduled, or when it ends
        within 5 days and the next cycle has nobody scheduled yet. None when all is well."""
        today = datetime.date.today()
        first, last = shifts.cycle_bounds(today)
        if not self._reader_for(today).hasAssignments():
            return f"⚠️ Nobody is scheduled for this cycle ({first} to {last}). Admins: `schedule DAY SHIFT USERNAME`."
        next_first = last + datetime.timedelta(days=1)
        days_left = (next_first - today).days
        if days_left <= 5 and not self._reader_for(next_first).hasAssignments():
            next_last = shifts.cycle_bounds(next_first)[1]
            return (f"⚠️ This schedule cycle ends in {days_left} day{'' if days_left == 1 else 's'} (last night {last}), "
                    f"and nobody is scheduled for the next cycle ({next_first} to {next_last}) yet. "
                    f"Admins: `schedule next DAY SHIFT USERNAME`.")
        return None

    @_with_session_lock
    def obs_sess_check(self):
        """
        Evening session check - runs at 15:05 UTC.
        Updates today's session with latest weather.
        """
        print("Running obs session check...")
        wc = WeatherCompiler()

        session = self._session_for_day(1)
        if session['is_clear'] and session['parent_id']:
            # Post weather update
            details = wc.ccForecast(1, False)
            self.session_manager.post_weather_update(session['parent_id'], details)

            # Check if still good
            clear_hours = wc.ccAverage(1)
            if clear_hours[0]:
                # Calculate observing hours
                hours_text = self._calculate_observing_hours(clear_hours, wc, 1)
                self.session_manager.post_observing_hours(session['parent_id'], hours_text)
                status = "GO"
            else:
                self.session_manager.post_status_cancelled(
                    session['parent_id'],
                    "Cloud cover too high"
                )
                self.state.set_session_for_day(1, is_cancelled=True)
                status = "Cancelled"

            # Report evening check result back to Shift Calling space
            if self.shift_calling_space_id:
                date_str = session['date'].strftime('%Y-%m-%d')
                self.client.send_message(
                    self.shift_calling_space_id,
                    f"{date_str} evening check: {status}"
                )

            # Log GO/NO-GO for record keeping (mirrors Discord's report.txt)
            with open(self.report_path, "a") as f:
                log_status = "GO" if status == "GO" else "NO-GO"
                f.write(datetime.date.today().strftime('%Y%m%d') + f" {log_status}\n")

        self.state.write_sessions()
        self._log_tonight()
        print("Obs session check complete")

    def timesheets_reminder(self):
        """Biweekly Timesheets Due reminder - posts a card to the Events space on every
        other Monday at 08:00. Self-renewing: the weekly cron fires each Monday and the
        parity check gates it to every second week."""
        today = datetime.date.today()
        if today.weekday() != 0:  # Mondays only
            return
        if ((today - TIMESHEETS_ANCHOR).days // 7) % 2 != 0:  # off week
            return
        start = datetime.datetime.combine(today, datetime.time(8, 0))
        end = start + datetime.timedelta(hours=1)
        self.events.publish_event(TIMESHEETS_TITLE, start, end, location="")
        print("Posted biweekly timesheets reminder")

    def _check_session(self, day: int, wc: WeatherCompiler):
        """Check/update a session for a specific day."""
        session = self._session_for_day(day)
        if session['archived']:
            return
        thread_date = datetime.date.today() + datetime.timedelta(days=day - 1)
        clear_hours = wc.ccAverage(day)

        # Same rule as Discord checkThread: bad weather cancels (not just "Looks bad")
        # if it's the day of the session, or a weekend session checked on Fri/Sat/Sun.
        should_cancel = day == 1 or (
            thread_date.weekday() > 4 and datetime.date.today().weekday() > 3
        )

        if session['parent_id'] is None:
            session['parent_id'] = self._adopt_existing_space(day)

        if session['parent_id'] is None:
            # No thread exists yet
            if clear_hours[0] and not session['is_cancelled']:
                # Weather is good - create session thread
                parent_id = self._create_session_thread(day, wc)
                self.state.set_session_for_day(day, parent_id=parent_id, is_clear=True)
            else:
                # Weather is bad
                self.state.set_session_for_day(day, is_clear=False)
                if should_cancel:
                    self.state.set_session_for_day(day, is_cancelled=True)
        else:
            # Thread already exists - post update
            if not session['is_cancelled']:
                details = wc.ccForecast(day, False)
                self.session_manager.post_weather_update(session['parent_id'], details)

                if clear_hours[0]:
                    self.session_manager.post_status_go(session['parent_id'])
                    hours_text = self._calculate_observing_hours(clear_hours, wc, day)
                    self.session_manager.post_observing_hours(session['parent_id'], hours_text)
                    self.state.set_session_for_day(day, is_clear=True)
                elif should_cancel:
                    self.session_manager.post_status_cancelled(
                        session['parent_id'], "Cloud cover too high"
                    )
                    self.state.set_session_for_day(day, is_clear=False, is_cancelled=True)
                else:
                    self.session_manager.post_status_looks_bad(session['parent_id'])
                    self.state.set_session_for_day(day, is_clear=False)

    def _adopt_existing_space(self, day: int):
        """If a space for that night already exists but isn't tracked in state, record
        and return it so updates go there instead of creating a duplicate."""
        obs_date = datetime.date.today() + datetime.timedelta(days=day - 1)
        space_id = self.client.find_space_by_title(
            SessionManager.space_title(obs_date)
        )
        if space_id:
            self.state.set_session_for_day(day, parent_id=space_id)
        return space_id

    def _create_session_thread(self, day: int, wc: WeatherCompiler) -> str:
        """Create a new session space for a day."""
        obs_date = datetime.date.today() + datetime.timedelta(days=day - 1)
        schedule = self._schedule_for(obs_date)
        operator_message, operator_emails = self._build_operator_message(schedule, obs_date)
        member_emails = operator_emails + [
            e for e in self.permanent_space_members if e not in operator_emails
        ]

        removals = self._removal_states()
        member_emails = [email for email in member_emails if email.lower() not in removals]
        space_id = self.session_manager.create_session_space(
            date=obs_date,
            operator_message=operator_message,
            operator_emails=member_emails
        )

        # Post initial weather
        details = wc.ccForecast(day, False)
        self.session_manager.post_weather_update(space_id, details)

        # Post shift roster to Shift Trading space
        # Best-effort: a failure here must not lose the already-created session space.
        if self.shift_trading_space_id:
            try:
                roster = f"**Observing Session {obs_date}**\n{operator_message}"
                self.client.send_message(self.shift_trading_space_id, roster, markdown=roster)

                # Call out unfilled shifts in Shift Trading (no operator role to ping in WebEx)
                needed = self._needed_shifts(schedule, obs_date)
                if needed:
                    callout = (
                        f"⚠️ **Open shifts for {obs_date}** needing coverage: "
                        f"{', '.join(self._shift_label(obs_date, n) for n in needed)}.\n"
                        f"To claim one, message skyBot with `@skybot claim {obs_date} {needed[0]}` "
                        f"(use the date and shift you want). "
                        f"Send `@skyBot help` to see the syntax for all commands."
                    )
                    self.client.send_message(self.shift_trading_space_id, callout, markdown=callout)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Could not post roster to the Shift Trading space (is the bot a member?)"
                )

        return space_id

    def _needed_shifts(self, schedule, date: datetime.date) -> list:
        """Names of shifts with no operator assigned (email == '1'), leaving out
        midnight shifts that don't run that night."""
        ms_active = self._ms_active(date)
        return [
            name for i, name in enumerate(SHIFT_NAMES)
            if (ms_active or not name.startswith('MS')) and schedule[i][1] == '1'
        ]

    def _post_schedule(self, space_id: str, date: datetime.date):
        """Post the current operator schedule to a session space."""
        schedule = self._schedule_for(date)
        message, _ = self._build_operator_message(schedule, date)
        header = f"**Updated schedule for {date}:**\n{message}"
        self.client.send_message(space_id, header, markdown=header)

    def _build_operator_message(self, schedule, date: datetime.date) -> tuple:
        """Build operator assignment message with mentions and shift hours. Returns (message, emails)."""
        lines = []
        emails = []
        ms_active = self._ms_active(date)

        for i, shift in enumerate(SHIFT_NAMES):
            if shift.startswith('MS') and not ms_active:
                continue

            label = self._shift_label(date, shift)
            email = schedule[i][1]
            if email == '1':
                lines.append(f"{label}: Operator needed")
            else:
                mention = self.client.mention_person(email)
                lines.append(f"{label}: {mention}")
                if email not in emails:
                    emails.append(email)

        return "\n".join(lines), emails

    def _reader_for(self, date: datetime.date) -> ScheduleReader:
        """The weekly schedule of the cycle that contains `date`. Every cycle has its own file in
        data/schedules/, named by its first night, and starts out with every shift open. The one
        exception is the very first run, which seeds the current cycle from the old single
        data/schedule.csv so the existing assignments aren't lost."""
        start = shifts.cycle_start(date)
        if start not in self.readers:
            os.makedirs(self.schedules_dir, exist_ok=True)
            path = os.path.join(self.schedules_dir, f"{start}.csv")
            reader = ScheduleReader(path, self.operators_path)
            if not os.path.exists(path):
                first_run = not any(name.endswith('.csv') for name in os.listdir(self.schedules_dir))
                if (first_run and start == shifts.cycle_start(datetime.date.today())
                        and os.path.exists(self.legacy_schedule_path)):
                    shutil.copy(self.legacy_schedule_path, path)
                else:
                    reader.writeBlank()
            reader.readScheduleFile()
            self.readers[start] = reader
        return self.readers[start]

    def _schedule_for(self, date: datetime.date) -> list:
        """Weekly schedule for a date with one-night trades/claims applied (a copy)."""
        schedule = [list(shift) for shift in self._reader_for(date).getSchedule(date.weekday())]
        for (d, i), email in self.shift_overrides.items():
            if d == date:
                schedule[i][1] = email
        return schedule

    def _cmd_hours(self, room_id, cmd, person_email, parent_id=None):
        args = cmd.split()
        usage = "Use hours USERNAME YYYY-MM-DD with any date in the Sunday–Saturday week."
        username = umbc_username(args[1]) if len(args) == 3 else None
        if not username or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", args[2]):
            self.client.send_message(room_id, usage, parent_id=parent_id)
            return
        try:
            day = datetime.date.fromisoformat(args[2])
            sunday = day - datetime.timedelta(days=(day.weekday() + 1) % 7)
            saturday = sunday + datetime.timedelta(days=6)
        except (ValueError, OverflowError):
            self.client.send_message(room_id, usage, parent_id=parent_id)
            return

        first, last = sunday.isoformat(), saturday.isoformat()
        email = operator_email(username)
        lines = [f"Logged shift hours for {username}, {first} through {last}"]
        try:
            with SESSION_LOCK, open(self.shift_log_path, newline='') as f:
                assignments = sorted({
                    (row['date'], row['shift']) for row in csv.DictReader(f)
                    if first <= row['date'] <= last and row['operator'].strip().lower() == email
                    and row['outcome'] == 'staffed' and row['missed'] == '0'
                })
        except FileNotFoundError:
            self.client.send_direct_message(person_email, lines[0] + "\nNo shift log is available.")
            return

        now = datetime.datetime.now()
        completed = []
        unknown = []
        for night, shift in assignments:
            window = shifts.shift_windows(datetime.date.fromisoformat(night)).get(shift)
            if window is None:
                unknown.append(f"{night} {shift} — no handbook hours available")
            elif window[1] <= now:
                completed.append((*window, night, shift))

        total = datetime.timedelta()
        previous_end = None
        for start, end, night, shift in sorted(completed):
            hours = (end - start).total_seconds() / 3600
            lines.append(f"{night} {shift} {start:%H:%M}–{end:%H:%M} ({hours:g} h)")
            # Someone can staff consecutive shifts whose handbook windows overlap.
            uncovered_start = max(start, previous_end) if previous_end else start
            if end > uncovered_start:
                total += end - uncovered_start
                previous_end = end
        if not completed and not unknown:
            lines.append("No completed staffed shifts were logged.")
        lines.extend(unknown)
        lines.append(f"Total: {total.total_seconds() / 3600:g} h (completed handbook hours, overlaps counted once)")
        self.client.send_direct_message(person_email, "\n".join(lines))

    def _log_tonight(self):
        """Rewrite tonight's rows in shift_log.csv (one row per shift) from the current state.
        Called whenever tonight's status changes, so the last write before midnight stands.
        Never lets a logging problem break the calling command or job."""
        try:
            today = datetime.date.today()
            cancelled = self._session_for_day(1)['is_cancelled']
            date = str(today)
            schedule = self._schedule_for(today)
            ms_active = self._ms_active(today)

            rows = []
            for i, name in enumerate(SHIFT_NAMES):
                if name.startswith('MS') and not ms_active:
                    continue
                operator = '' if schedule[i][1] == '1' else schedule[i][1]
                if cancelled:
                    outcome = 'cancelled'
                elif not operator:
                    outcome = 'unfilled'
                else:
                    outcome = 'staffed'
                rows.append([date, name, operator, 'CANCELLED' if cancelled else 'GO',
                             outcome, 0 if outcome == 'staffed' else 1])

            kept = []
            try:
                with open(self.shift_log_path, newline='') as f:
                    kept = [r for r in list(csv.reader(f))[1:] if r and r[0] != date]
            except FileNotFoundError:
                pass
            with open(self.shift_log_path, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(SHIFT_LOG_HEADER)
                writer.writerows(kept + rows)
        except Exception:
            logging.getLogger(__name__).exception("Could not update shift_log.csv")

    def _load_overrides(self):
        self.shift_overrides = {}
        try:
            with open(self.overrides_path) as f:
                for line in f.read().splitlines():
                    if line.strip():
                        d, i, email = line.split(',')
                        self.shift_overrides[(datetime.date.fromisoformat(d), int(i))] = email
        except FileNotFoundError:
            pass

    def _save_overrides(self):
        today = datetime.date.today()
        self.shift_overrides = {k: v for k, v in self.shift_overrides.items() if k[0] >= today}
        with open(self.overrides_path, "w") as f:
            for (d, i), email in sorted(self.shift_overrides.items()):
                f.write(f"{d},{i},{email}\n")

    def _resolve_shift(self, room_id: str, parent_id: str, date_s: str, shift_s: str):
        """Validate the date/shift of a trade or claim. Returns
        (date, shift_name, shift_index, space_id), or None after replying with the error."""
        try:
            target_date = datetime.date.fromisoformat(date_s)
        except ValueError:
            self.client.send_message(room_id, "Invalid date format. Use YYYY-MM-DD.", parent_id=parent_id)
            return None

        shift_name = shift_s.upper()
        if shift_name not in SHIFT_NAMES:
            self.client.send_message(
                room_id, f"Invalid shift. Must be one of: {', '.join(SHIFT_NAMES)}", parent_id=parent_id
            )
            return None

        today = datetime.date.today()
        day = (target_date - today).days + 1
        if day < 1 or day > 3:
            self.client.send_message(
                room_id,
                f"Date must be within the next 3 days ({today} to {today + datetime.timedelta(days=2)}).",
                parent_id=parent_id
            )
            return None

        space_id = self._session_for_day(day)['parent_id']
        if not space_id:
            self.client.send_message(room_id, f"No session space exists for {target_date}.", parent_id=parent_id)
            return None

        return target_date, shift_name, SHIFT_NAMES.index(shift_name), space_id

    def _operator_levels(self):
        return {operator_email(name): level for name, level in read_operators(self.operators_path).items()}

    def _night_pair_conflict(self, date, shift_index, email, levels, subject):
        """Explain a conflict with the partner shift after one-night changes are applied."""
        partner_index = shift_index ^ 1
        partner = SHIFT_NAMES[partner_index]
        partner_email = self._schedule_for(date)[partner_index][1].lower()
        shift = SHIFT_NAMES[shift_index]
        if partner_email == email:
            return (f"{subject} {partner} on {date}, which overlaps {shift}. "
                    "Nobody can hold both shifts of a pair.")
        return self._pair_level_conflict(email, partner_email, levels, shift, partner, date)

    def _assign_shift(self, room_id, parent_id, target_date, shift_name, shift_index,
                      space_id, old_email: str, new_email: str, by: str):
        """Move a shift to new_email for one night. old_email '1' means an open shift is being
        claimed; new_email '1' means the holder is giving the shift up."""
        schedule = self._schedule_for(target_date)

        # Remove old person if they have no other shifts that night
        if old_email != '1':
            remaining = sum(
                1 for i, s in enumerate(schedule) if i != shift_index and s[1].lower() == old_email
            )
            if remaining == 0:
                self.client.remove_person_from_space(space_id, old_email)

        if new_email != '1':
            self.client.add_person_to_space(space_id, new_email)
        self.shift_overrides[(target_date, shift_index)] = new_email
        self._save_overrides()

        label = self._shift_label(target_date, shift_name)
        claim_cmd = f"claim {target_date} {shift_name}"
        if new_email == '1':
            action = 'drop'
            old_mention = self.client.mention_person(old_email)
            announcement = (
                f"{label}: {old_mention} gave up this shift. **Coverage needed** - "
                f"claim it with `{claim_cmd}`."
            )
            confirmation = f"You've given up {shift_name} on {target_date}. Coverage has been requested."
        elif old_email == '1':
            action = 'claim'
            announcement = f"{shift_name}: {self.client.mention_person(new_email)} (claimed open shift)"
            confirmation = f"Claimed: {shift_name} on {target_date} is now assigned to {new_email}."
        else:
            action = 'trade'
            announcement = (
                f"{shift_name}: {self.client.mention_person(new_email)} "
                f"(traded from {self.client.mention_person(old_email)})"
            )
            confirmation = f"Trade confirmed: {shift_name} on {target_date} transferred to {new_email}."
        self.client.send_message(space_id, announcement, markdown=announcement)

        if action == 'drop' and self.shift_trading_space_id:
            callout = (
                f"⚠️ **Coverage needed**: {label} on {target_date} "
                f"({self.client.mention_person(old_email)} gave up the shift). "
                f"To claim it, message @skyBot: `{claim_cmd}`"
            )
            try:
                self.client.send_message(self.shift_trading_space_id, callout, markdown=callout)
            except Exception:
                logging.getLogger(__name__).exception("Could not post the coverage request to Shift Trading")

        self._post_schedule(space_id, target_date)
        if target_date == datetime.date.today():
            self._log_tonight()
        self._record_change(action, str(target_date), shift_name, old_email, new_email, by, label)
        self.client.send_message(room_id, confirmation, parent_id=parent_id)

    def _record_change(self, action: str, when: str, shift: str, old: str, new: str, by: str,
                       label: str = None):
        """Append a shift change to shift_changes.csv and DM the other admins.
        '1' (open) is recorded as blank. Never lets a problem here break the calling command."""
        try:
            old, new = ('' if e == '1' else e for e in (old, new))
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            is_new_file = not os.path.exists(self.changes_path)
            with open(self.changes_path, "a", newline="") as f:
                writer = csv.writer(f)
                if is_new_file:
                    writer.writerow(SHIFT_CHANGE_HEADER)
                writer.writerow([stamp, when, shift, action, old, new, by])

            label = label or shift
            if action == 'drop':
                text = f"⚠️ **Coverage needed**: {label} on {when}. {old} gave up the shift (by {by})."
            else:
                text = f"**Shift {action}**: {label} on {when}. {old or '(open)'} -> {new or '(open)'} (by {by})."
            for email in self.admins:
                if email.lower() == by.lower():
                    continue  # they just made the change and got the confirmation
                try:
                    self.client.send_direct_message(email, text, markdown=text)
                except Exception:
                    logging.getLogger(__name__).exception("Could not DM %s about the shift change", email)
        except Exception:
            logging.getLogger(__name__).exception("Could not record the shift change")

    @_with_session_lock
    def _cmd_trade_shift(self, room_id: str, cmd: str, person_email: str, parent_id: str = None):
        """Handle trade YYYY-MM-DD SHIFT USERNAME|EMAIL. Allowed for the shift's owner or an admin."""
        parts = cmd.split()
        if len(parts) != 4:
            self.client.send_message(
                room_id,
                "Usage: trade YYYY-MM-DD SHIFT USERNAME|EMAIL (e.g. trade 2026-05-03 GS1 username)",
                parent_id=parent_id
            )
            return

        resolved = self._resolve_shift(room_id, parent_id, parts[1], parts[2])
        if not resolved:
            return
        target_date, shift_name, shift_index, space_id = resolved

        current_email = self._schedule_for(target_date)[shift_index][1].lower()
        is_admin = self.client.is_authorized(person_email, self.admins)
        if current_email != person_email.lower() and not is_admin:
            if current_email == '1':
                msg = f"{shift_name} on {target_date} is open. Claim it with: claim {target_date} {shift_name}"
            else:
                msg = f"You are not scheduled for {shift_name} on {target_date}."
            self.client.send_message(room_id, msg, parent_id=parent_id)
            return

        new_email = member_email(parts[3])
        if not new_email:
            self.client.send_message(room_id, "Enter a UMBC username or a full email address.", parent_id=parent_id)
            return
        levels = self._operator_levels()
        conflict = self._night_pair_conflict(target_date, shift_index, new_email, levels,
                                             f"{new_email} already has")
        if conflict:
            self.client.send_message(room_id, conflict, parent_id=parent_id)
            return
        if new_email not in levels and not self.client.is_authorized(new_email, self.admins):
            self.client.send_message(
                room_id,
                f"{new_email} is not an operator or admin (see `operators` or `admins`), so they can't be assigned a shift.",
                parent_id=parent_id
            )
            return

        self._assign_shift(
            room_id, parent_id, target_date, shift_name, shift_index,
            space_id, current_email, new_email, person_email
        )

    @_with_session_lock
    def _cmd_drop_shift(self, room_id: str, cmd: str, person_email: str, parent_id: str = None):
        """Handle drop YYYY-MM-DD SHIFT - give up a shift so coverage gets found.
        Allowed for the shift's owner or an admin."""
        parts = cmd.split()
        if len(parts) != 3:
            self.client.send_message(
                room_id, "Usage: drop YYYY-MM-DD SHIFT (e.g. drop 2026-05-03 GS1)", parent_id=parent_id
            )
            return

        resolved = self._resolve_shift(room_id, parent_id, parts[1], parts[2])
        if not resolved:
            return
        target_date, shift_name, shift_index, space_id = resolved

        current_email = self._schedule_for(target_date)[shift_index][1].lower()
        if current_email == '1':
            self.client.send_message(
                room_id, f"{shift_name} on {target_date} is already open.", parent_id=parent_id
            )
            return
        if current_email != person_email.lower() and not self.client.is_authorized(person_email, self.admins):
            self.client.send_message(
                room_id, f"You are not scheduled for {shift_name} on {target_date}.", parent_id=parent_id
            )
            return

        self._assign_shift(
            room_id, parent_id, target_date, shift_name, shift_index,
            space_id, current_email, '1', person_email
        )

    @_with_session_lock
    def _cmd_claim_shift(self, room_id: str, cmd: str, person_email: str, parent_id: str = None):
        """Handle claim YYYY-MM-DD SHIFT - any listed operator or admin can take an open shift."""
        parts = cmd.split()
        if len(parts) != 3:
            self.client.send_message(
                room_id, "Usage: claim YYYY-MM-DD SHIFT (e.g. claim 2026-05-03 GS1)", parent_id=parent_id
            )
            return

        email = person_email.lower()
        levels = self._operator_levels()
        if email not in levels and not self.client.is_authorized(email, self.admins):
            self.client.send_message(
                room_id,
                "Only operators and admins can claim shifts (see `operators` or `admins`). Ask an admin to add you to the operator list.",
                parent_id=parent_id
            )
            return

        resolved = self._resolve_shift(room_id, parent_id, parts[1], parts[2])
        if not resolved:
            return
        target_date, shift_name, shift_index, space_id = resolved

        if self._schedule_for(target_date)[shift_index][1] != '1':
            self.client.send_message(
                room_id,
                f"{shift_name} on {target_date} is already assigned. Ask the current holder to trade it to you.",
                parent_id=parent_id
            )
            return

        conflict = self._night_pair_conflict(target_date, shift_index, email, levels, "You already have")
        if conflict:
            self.client.send_message(room_id, conflict, parent_id=parent_id)
            return

        self._assign_shift(
            room_id, parent_id, target_date, shift_name, shift_index,
            space_id, '1', email, person_email
        )

    def _calculate_observing_hours(self, clear_hours, wc, day: int) -> str:
        """Calculate and format observing hours."""
        hours = "Observing hours("
        sunset = wc.sunsetTime(datetime.date.today() + datetime.timedelta(days=day - 1)).hour
        length = len(clear_hours)
        index = 4
        cont = False
        first = True

        while index < length:
            if (clear_hours[index - 1] and clear_hours[index - 2] and
                    clear_hours[index - 3] and clear_hours[index]):
                if not cont:
                    if not first:
                        hours += ", "
                    hours += f"{(index + sunset - 4) % 24}:00 - "
                    cont = True
                    first = False
                if index == length - 1:
                    hours += f"{(index + sunset - 1) % 24}:00"
                elif not clear_hours[index + 1]:
                    hours += f"{(index + sunset - 1) % 24}:00"
                    cont = False
            index += 1

        hours += ")"
        return hours


def setup_scheduler(bot: SkyBotWebEx) -> BackgroundScheduler:
    """Set up scheduled jobs."""
    scheduler = BackgroundScheduler()

    # Daily weather check at 12:05 UTC
    scheduler.add_job(
        bot.daily_check,
        CronTrigger(hour=12, minute=5),
        id='daily_check',
        name='Daily Weather Check'
    )

    # Evening session check at 15:05 UTC
    scheduler.add_job(
        bot.obs_sess_check,
        CronTrigger(hour=15, minute=5),
        id='obs_sess_check',
        name='Evening Session Check'
    )

    # Timesheets Due reminder: every Monday 08:00; the job self-gates to biweekly
    scheduler.add_job(
        bot.timesheets_reminder,
        CronTrigger(day_of_week='mon', hour=8, minute=0),
        id='timesheets_reminder',
        name='Biweekly Timesheets Reminder'
    )

    return scheduler


def _acquire_instance_lock() -> socket.socket:
    """Bind a loopback socket as a mutex. Exits if another instance is already running."""
    lock_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):  # Windows-only, prevents rebind
        lock_sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        lock_sock.bind(('127.0.0.1', 47382))
        return lock_sock
    except OSError:
        print("ERROR: Another SkyBot instance is already running. Exiting.")
        sys.exit(1)


def main():
    """Main entry point."""
    _lock = _acquire_instance_lock()  # ponytail: must stay assigned — GC would release the port
    print("Starting SkyBot WebEx...")

    # Initialize bot
    bot = SkyBotWebEx()

    # Register webhook with WebEx
    webhook_url = os.getenv('WEBHOOK_URL')
    webhook_secret = secrets.token_hex(24) if webhook_url else None
    set_bot(bot, webhook_secret)
    if webhook_url:
        print("Registering webhook with WebEx...")
        bot.client.delete_all_webhooks()
        webhook_id = bot.client.create_webhook(
            name='SkyBot Message Handler',
            target_url=webhook_url,
            resource='messages',
            event='created',
            secret=webhook_secret
        )
        print(f"Webhook registered: {webhook_url} (ID: {webhook_id})")
    else:
        print("WARNING: WEBHOOK_URL not set - bot won't receive messages!")

    # Set up scheduler
    scheduler = setup_scheduler(bot)
    scheduler.start()
    print("Scheduler started")

    # Run webhook server
    port = int(os.getenv('FLASK_PORT', 8080))
    print(f"Starting webhook server on port {port}")
    print("Bot is ready!")

    # Run Flask in the main thread
    app.run(host='0.0.0.0', port=port, debug=False)


if __name__ == '__main__':
    main()
