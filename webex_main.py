"""
SkyBot WebEx - Main Entry Point

Observatory session management bot for WebEx.
"""

import os
import sys
import socket
import datetime
import logging
from functools import wraps
from threading import Lock

import dotenv
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from webex_client import WebExClient
from session_manager import SessionManager, SessionStateManager
from gcal_client import GoogleCalendarClient
from events_manager import EventsManager
from webhook_server import app, set_bot

# Store directories
WEBEX_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.join(WEBEX_DIR, '..')

# Add parent directory to path for importing shared modules
sys.path.insert(0, PARENT_DIR)
from WeatherCompiler import WeatherCompiler
from ScheduleReader import ScheduleReader

# Load environment variables
dotenv.load_dotenv(os.path.join(WEBEX_DIR, '.env'))

# Timesheets are due 08:00 every other Monday. Anchor is a known due Monday; the
# reminder fires on Mondays whose week count from the anchor is even (biweekly).
TIMESHEETS_ANCHOR = datetime.date(2026, 8, 24)
TIMESHEETS_TITLE = "TIMESHEETS DUE"
TIMESHEETS_EVENT_ID = "timesheetsdue"  # fixed id -> idempotent recurring-series creation
TIMESHEETS_RRULE = ["RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"]
SESSION_LOCK = Lock()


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
        self.client = WebExClient(token=os.getenv("WEBEX_BOT_TOKEN"))

        # Session manager (handles threaded messages)
        self.session_manager = SessionManager(
            client=self.client,
            space_id=os.getenv("WEBEX_OBSERVING_SPACE_ID")
        )

        # Session state (tracks parent IDs for each day)
        self.state = SessionStateManager(
            filepath=os.path.join(WEBEX_DIR, "data/sessions.csv")
        )
        self.state.read_sessions()

        # GO/NO-GO log path (mirrors Discord's report.txt)
        self.report_path = os.path.join(WEBEX_DIR, "report.txt")

        # Schedule reader - use WebEx-specific schedule.csv in data/
        original_dir = os.getcwd()
        os.chdir(os.path.join(WEBEX_DIR, 'data'))
        self.sr = ScheduleReader()
        self.sr.readScheduleFile()
        os.chdir(original_dir)

        # Configuration
        self.include_midnight_shifts = False
        self.authorized_shifters = self._load_authorized_shifters()
        self.permanent_space_members = self._load_permanent_space_members()
        self.observing_space_id = os.getenv("WEBEX_OBSERVING_SPACE_ID")
        self.shift_calling_space_id = os.getenv("WEBEX_SHIFT_CALLING_SPACE_ID")
        self.shift_trading_space_id = os.getenv("WEBEX_SHIFT_TRADING_SPACE_ID")
        self.popscope_space_id = os.getenv("WEBEX_POPSCOPE_SPACE_ID")
        self.events_space_id = os.getenv("WEBEX_EVENTS_SPACE_ID")

        # Google Calendar + Events board (both optional; no-op if unconfigured)
        self.gcal = GoogleCalendarClient(
            service_account_file=os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE"),
            calendar_id=os.getenv("GOOGLE_CALENDAR_ID"),
        )
        self.events = EventsManager(self.client, self.events_space_id, self.gcal)
        self.team_id = self.client.get_team_id_by_name("UMBC Observatory")
        if self.team_id:
            print(f"Found team: UMBC Observatory (ID: {self.team_id})")
        else:
            print("WARNING: Could not find team 'UMBC Observatory' - sessions will not be added to the team")

        # Schedule coordinator email (for uncancel notifications)
        self.schedule_coordinator_email = os.getenv(
            "SCHEDULE_COORDINATOR_EMAIL",
            "coordinator@umbc.edu"
        )

        self._read_config()
        print("SkyBot WebEx initialized")

    def _load_authorized_shifters(self) -> list:
        """Load list of authorized shifter emails."""
        shifters_str = os.getenv("AUTHORIZED_SHIFTERS", "")
        return [e.strip() for e in shifters_str.split(",") if e.strip()]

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
                    if parts[0] == "midnight_shifts_enabled":
                        self.include_midnight_shifts = parts[1] == '1'
        except FileNotFoundError:
            self._write_config()

    def _write_config(self):
        """Write configuration to config.csv"""
        with open(os.path.join(WEBEX_DIR, "data/config.csv"), "w") as f:
            ms_enabled = '1' if self.include_midnight_shifts else '0'
            f.write(f"midnight_shifts_enabled,{ms_enabled}\n")

    # === Command Handling ===

    def handle_message(
        self,
        room_id: str,
        message_text: str,
        person_email: str,
        message_id: str,
        parent_id: str = None
    ):
        """
        Handle an incoming message.

        Args:
            room_id: Space where message was sent
            message_text: The message content
            person_email: Email of sender
            message_id: ID of the message
            parent_id: Parent message ID if this is a reply
        """
        # WebEx strips the @mention in group spaces, so the bot may receive
        # "ping" instead of "skybot ping". Strip the "skybot" prefix if present.
        cmd = ' '.join(message_text.lower().split())
        if cmd.startswith('skybot '):
            cmd = cmd[7:]  # Remove "skybot " prefix
        elif cmd == 'skybot':
            cmd = 'help'

        # Basic commands (anyone can use)
        if cmd == 'ping':
            self._cmd_ping(room_id, parent_id)
        elif cmd == 'help':
            self._cmd_help(room_id, parent_id)
        elif cmd == 'graph':
            self._cmd_graph(room_id, parent_id)
        elif cmd == 'details':
            self._cmd_details(room_id, extended=False, parent_id=parent_id)
        elif cmd == 'details extended':
            self._cmd_details(room_id, extended=True, parent_id=parent_id)
        elif cmd == 'details today':
            self._cmd_details_today(room_id, parent_id)
        elif cmd == 'popscope':
            self._cmd_popscope(room_id, parent_id)
        elif cmd == 'sessions':
            self._cmd_sessions(room_id, parent_id)

        elif cmd.startswith('trade'):
            self._cmd_trade_shift(room_id, cmd, person_email, parent_id)

        # Shifter-only commands
        elif cmd == 'check sessions':
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_check_sessions(room_id, parent_id)
        elif cmd.startswith('create session'):
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_create_session(room_id, cmd, parent_id)
        elif cmd == 'cancel':
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_cancel(room_id, parent_id)
        elif cmd == 'uncancel':
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_uncancel(room_id, parent_id)
        elif cmd == 'enable ms':
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_enable_ms(room_id, parent_id)
        elif cmd == 'disable ms':
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_disable_ms(room_id, parent_id)
        elif cmd.startswith('schedule'):
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_schedule(room_id, cmd, parent_id)
        elif cmd.startswith('link session'):
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_link_session(room_id, cmd, parent_id)
        elif cmd.startswith('event'):
            if self._check_shifter(person_email, room_id, parent_id):
                self._cmd_event(room_id, cmd, parent_id)

    def _check_shifter(self, email: str, room_id: str, parent_id: str = None) -> bool:
        """Check if user is authorized and send error if not."""
        if self.client.is_authorized(email, self.authorized_shifters):
            return True
        self.client.send_message(room_id, "You do not have permission to use this command.", parent_id=parent_id)
        return False

    # === Command Implementations ===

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
        self.client.send_message(room_id, f"O lord, he runnin on {hostname}", parent_id=parent_id)

    def _cmd_help(self, room_id: str, parent_id: str = None):
        """Handle help command with WebEx-formatted markdown."""
        help_md = (
            "**skyBot** - UMBC Observatory Bot\n"
            "git: https://github.com/outyprouty/skyBot\n\n"
            "skyBot uses NOAA to gather sky data and organize it for easy viewing.\n\n"
            "---\n"
            "**Automatic Actions**\n\n"
            "- **Daily Checks**: Every day at 12:05, skyBot checks the average cloud cover for the next three nights. "
            "It sends a summary and creates observing session threads if the night is clear.\n"
            "- **Obs Session Check**: Every day at 15:05, if an obs session is scheduled, skyBot rechecks cloud cover "
            "and reports if it's still clear.\n"
            "- **Popscope Check**: Every day at 12:04, sends summary of whether the next three days are good for a Popscope event.\n\n"
            "A clear night = NOAA says a 4-hour rolling average of cloud cover (sunset to sunrise) is 30% or less.\n\n"
            "---\n"
            "**General Commands** (anyone)\n\n"
            "- **graph** - Weather graph for the next 48 hours\n"
            "- **details** - Cloud cover for dark hours, next 3 days\n"
            "- **details today** - Cloud cover for dark hours, today only\n"
            "- **details extended** - Cloud cover 18:00-05:00, then 05:00-10:00\n"
            "- **popscope** - Cloud cover sunset to 21:00, next 3 days\n"
            "- **ping** - Show host running skyBot\n"
            "- **help** - This message\n"
            "- **sessions** - Show recent session status\n\n"
            "---\n"
            "**Shifter Commands** (authorized only)\n\n"
            "- **check sessions** - Run the daily weather and session check for tonight and the next two nights\n"
            "- **create session YYYY-MM-DD** - Manually create a session space for a given date (today to day+2)\n"
            "- **trade YYYY-MM-DD SHIFT new_email** - Trade a shift to another person\n"
            "- **cancel** - Cancel an observing session (use inside session space)\n"
            "- **uncancel** - Uncancel a previously cancelled session (use inside session space)\n"
            "- **enable ms** - Enable midnight shift pinging (winter months)\n"
            "- **disable ms** - Disable midnight shift pinging (summer months)\n"
            "- **schedule [day] [shift] [operator]** - Update the schedule\n"
            "- **link session YYYY-MM-DD SPACE_ID** - Manually re-link the bot to an existing session space (recovery use)\n"
            "- **event add|cancel YYYY-MM-DD HH:MM[-HH:MM] Title** - Add or cancel an observatory event (open house, tour, etc.) on the Events space + calendar\n"
        )
        self.client.send_message(room_id, help_md, markdown=help_md, parent_id=parent_id)

    def _cmd_graph(self, room_id: str, parent_id: str = None):
        """Handle graph command - send weather graph as an embedded image."""
        from time import time
        url = f"https://forecast.weather.gov/meteograms/Plotter.php?lat=39.2906&lon=-76.6093&wfo=LWX&zcode=MDZ011&gset=18&gdiff=3&unit=0&tinfo=EY5&ahour=0&pcmd=00000100100000000000000000000000000000000000000000000000000&lg=en&indu=1!1!1!&dd=&bw=&hrspan=48&pqpfhr=6&psnwhr=6={int(time())}"
        self.client.send_message(room_id, "48-Hour Weather Forecast", files=[url], parent_id=parent_id)

    def _cmd_details(self, room_id: str, extended: bool = False, parent_id: str = None):
        """Handle details command."""
        wc = WeatherCompiler()
        for day in [1, 2, 3]:
            details = wc.ccForecast(day, extended)
            self.client.send_message(room_id, details, details, parent_id=parent_id)

    def _cmd_details_today(self, room_id: str, parent_id: str = None):
        """Handle details today command."""
        wc = WeatherCompiler()
        details = wc.ccForecast(1, False)
        self.client.send_message(room_id, details, details, parent_id=parent_id)

    def _cmd_popscope(self, room_id: str, parent_id: str = None):
        """Handle popscope command."""
        wc = WeatherCompiler()
        for day in [1, 2, 3]:
            details = wc.popScopeForecast(day)
            self.client.send_message(room_id, details, details, parent_id=parent_id)

    def _cmd_sessions(self, room_id: str, parent_id: str = None):
        """Handle sessions command - list recent sessions."""
        lines = ["**Recent Sessions:**", ""]
        for i in range(4):
            date = (datetime.date.today() + datetime.timedelta(days=i)).strftime('%Y-%m-%d')
            session = self.state.get_session_for_day(i + 1)
            if session['parent_id']:
                if session['is_cancelled']:
                    status = "CANCELLED"
                elif session['is_clear']:
                    status = "GO"
                else:
                    status = "Pending"
                lines.append(f"{date}: {status}")
            else:
                lines.append(f"{date}: No session created")

        self.client.send_message(room_id, "\n".join(lines), parent_id=parent_id)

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

        session = self.state.get_session_for_day(day)
        if session['parent_id']:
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
        self.client.send_message(room_id, f"Session space created for {target_date}.", parent_id=parent_id)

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

        session = self.state.get_session_for_day(day)
        if session['is_cancelled']:
            self.client.send_message(room_id, "This session is already cancelled.")
            return

        # Cancel the session
        self.state.set_session_for_day(day, is_cancelled=True, is_clear=False)
        self.state.write_sessions()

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

        session = self.state.get_session_for_day(day)
        if not session['is_cancelled']:
            self.client.send_message(room_id, "This session is not currently cancelled.")
            return

        # Uncancel the session
        self.state.set_session_for_day(day, is_cancelled=False, is_clear=True)
        self.state.write_sessions()

        # Post to the session space
        self.session_manager.post_uncancelled(session['parent_id'])
        self._post_schedule(session['parent_id'], session['date'])

        # Ping the schedule coordinator to restore the calendar shifts
        coord = self.client.mention_person(self.schedule_coordinator_email)
        note = f"{coord} please recreate the calendar shifts for this session."
        self.client.send_message(session['parent_id'], note, markdown=note)

        self.client.send_message(room_id, "Session has been uncancelled.")

    def _cmd_enable_ms(self, room_id: str, parent_id: str = None):
        """Enable midnight shifts."""
        self.include_midnight_shifts = True
        self._write_config()
        self.client.send_message(
            room_id,
            "Midnight shifts enabled - MS operators will be pinged in new observing session threads",
            parent_id=parent_id
        )

    def _cmd_disable_ms(self, room_id: str, parent_id: str = None):
        """Disable midnight shifts."""
        self.include_midnight_shifts = False
        self._write_config()
        self.client.send_message(
            room_id,
            "Midnight shifts disabled - MS operators will NOT be pinged in new observing session threads",
            parent_id=parent_id
        )

    @_with_session_lock
    def _cmd_schedule(self, room_id: str, cmd: str, parent_id: str = None):
        """Handle schedule command."""
        original_dir = os.getcwd()
        os.chdir(os.path.join(WEBEX_DIR, 'data'))
        result = self.sr.changeSchedule("skybot " + cmd)
        os.chdir(original_dir)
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

        space_id = parts[3]
        self.state.set_session_for_day(day, parent_id=space_id)
        self.state.write_sessions()
        self.client.send_message(room_id, f"Linked {target_date} to space {space_id}.", parent_id=parent_id)

    def _cmd_event(self, room_id: str, cmd: str, parent_id: str = None):
        """Handle: event add|cancel YYYY-MM-DD HH:MM[-HH:MM] <title>
        Adds/cancels an observatory event (open house, tour, etc.) on the Events space + calendar."""
        usage = "Usage: event add|cancel YYYY-MM-DD HH:MM[-HH:MM] <title>  (e.g. event add 2026-09-15 18:00-20:00 Open House)"
        parts = cmd.split(maxsplit=4)  # ['event', action, date, time, 'title words']
        if len(parts) < 5 or parts[1] not in ('add', 'cancel'):
            self.client.send_message(room_id, usage, parent_id=parent_id)
            return

        _, action, date_s, time_s, title = parts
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

        where = "calendar + Events space" if self.gcal.is_enabled else "Events space (calendar disabled)"
        if action == 'add':
            self.events.publish_event(title, start, end)
            self.client.send_message(room_id, f"Added '{title}' on {date} to the {where}.", parent_id=parent_id)
        else:
            self.events.cancel_event(title, start, end)
            self.client.send_message(room_id, f"Cancelled '{title}' on {date} ({where}).", parent_id=parent_id)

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

        status_lines = []
        for day in [1, 2, 3]:
            session = self.state.get_session_for_day(day)
            date_str = session['date'].strftime('%Y-%m-%d')
            if session['is_cancelled']:
                status = "Cancelled"
            elif session['is_clear']:
                status = "Go!"
            else:
                status = "Looks bad"
            status_lines.append(f"{date_str}: {status}")

        if reply_room_id:
            self.client.send_message(
                reply_room_id,
                "\n".join(["Daily checks complete", *status_lines]),
                parent_id=reply_parent_id,
            )

        if self.shift_calling_space_id and (self.shift_calling_space_id != reply_room_id or reply_parent_id):
            for line in status_lines:
                self.client.send_message(self.shift_calling_space_id, line)
            self.client.send_message(self.shift_calling_space_id, "Daily checks complete")

        print("Daily check complete")

    @_with_session_lock
    def obs_sess_check(self):
        """
        Evening session check - runs at 15:05 UTC.
        Updates today's session with latest weather.
        """
        print("Running obs session check...")
        wc = WeatherCompiler()

        session = self.state.get_session_for_day(1)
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
        print("Obs session check complete")

    def daily_popscope(self):
        """
        Popscope check - runs at 12:04.
        Posts go/no-go for upcoming popscope days (weekdays only, sunset to 21:00).
        """
        if not self.popscope_space_id:
            return
        print("Running popscope check...")
        wc = WeatherCompiler()
        today = datetime.date.today()
        wd = today.weekday()
        today_clear = wc.popScopeCheck(1)[0]

        # Which day offsets to report on which weekdays (mirrors Discord dailyPopScope:
        # only report days that land on a weekday, Mon=0 ... Sun=6)
        post_today = wd < 5
        post_tomorrow = wd < 4 or wd == 6
        post_day_after = wd < 3 or wd > 4

        for day, should_post in [(1, post_today), (2, post_tomorrow), (3, post_day_after)]:
            if not should_post:
                continue
            clear = today_clear if day == 1 else wc.popScopeCheck(day)[0]
            date_str = (today + datetime.timedelta(days=day - 1)).strftime('%Y-%m-%d')
            verdict = "Looks good" if clear else "Looks bad"
            self.client.send_message(self.popscope_space_id, f"{date_str}: {verdict}")

        # If today looks good, post the full hourly forecast
        if post_today and today_clear:
            forecast = wc.popScopeForecast(1)
            self.client.send_message(self.popscope_space_id, forecast, forecast)

        print("Popscope check complete")

    def ensure_timesheets_series(self):
        """Create the recurring 'TIMESHEETS DUE' calendar event (every other Monday
        08:00) once, if calendar is enabled. Idempotent via a fixed event id, so it's
        safe to call on every startup. The Events-space cards are still posted per
        occurrence by timesheets_reminder (WebEx messages can't recur natively)."""
        if not self.gcal.is_enabled:
            return
        start = datetime.datetime.combine(TIMESHEETS_ANCHOR, datetime.time(8, 0))
        end = start + datetime.timedelta(hours=1)
        self.gcal.create_event(
            TIMESHEETS_TITLE, start, end,
            recurrence=TIMESHEETS_RRULE,
            event_id=TIMESHEETS_EVENT_ID,
        )
        print("Ensured recurring timesheets calendar series")

    def timesheets_reminder(self):
        """Biweekly Timesheets Due reminder - posts a card to the Events space on every
        other Monday at 08:00. Self-renewing: the weekly cron fires each Monday and the
        parity check gates it to every second week. Calendar side is the recurring series
        (ensure_timesheets_series), so calendar=False here to avoid duplicate events."""
        today = datetime.date.today()
        if today.weekday() != 0:  # Mondays only
            return
        if ((today - TIMESHEETS_ANCHOR).days // 7) % 2 != 0:  # off week
            return
        start = datetime.datetime.combine(today, datetime.time(8, 0))
        end = start + datetime.timedelta(hours=1)
        self.events.publish_event(TIMESHEETS_TITLE, start, end, location="", calendar=False)
        print("Posted biweekly timesheets reminder")

    def _check_session(self, day: int, wc: WeatherCompiler):
        """Check/update a session for a specific day."""
        session = self.state.get_session_for_day(day)
        thread_date = datetime.date.today() + datetime.timedelta(days=day - 1)
        clear_hours = wc.ccAverage(day)

        # Same rule as Discord checkThread: bad weather cancels (not just "Looks bad")
        # if it's the day of the session, or a weekend session checked on Fri/Sat/Sun.
        should_cancel = day == 1 or (
            thread_date.weekday() > 4 and datetime.date.today().weekday() > 3
        )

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

    def _create_session_thread(self, day: int, wc: WeatherCompiler) -> str:
        """Create a new session space for a day."""
        obs_date = datetime.date.today() + datetime.timedelta(days=day - 1)
        schedule = self.sr.getSchedule(obs_date.weekday())
        operator_message, operator_emails = self._build_operator_message(schedule)
        member_emails = operator_emails + [
            e for e in self.permanent_space_members if e not in operator_emails
        ]

        space_id = self.session_manager.create_session_space(
            date=obs_date,
            operator_message=operator_message,
            operator_emails=member_emails,
            team_id=self.team_id
        )

        # Post initial weather
        details = wc.ccForecast(day, False)
        self.session_manager.post_weather_update(space_id, details)

        # Post shift roster to Shift Trading space
        if self.shift_trading_space_id:
            roster = f"**Observing Session {obs_date}**\n{operator_message}"
            self.client.send_message(self.shift_trading_space_id, roster, markdown=roster)

            # Call out unfilled shifts in Shift Trading (no operator role to ping in WebEx)
            needed = self._needed_shifts(schedule)
            if needed:
                callout = (
                    f"⚠️ **Open shifts for {obs_date}** needing coverage: "
                    f"{', '.join(needed)}. Please claim one here."
                )
                self.client.send_message(self.shift_trading_space_id, callout, markdown=callout)

        return space_id

    def _needed_shifts(self, schedule) -> list:
        """Names of shifts with no operator assigned (email == '1'), respecting the
        midnight-shift toggle so disabled MS shifts aren't reported as needed."""
        shift_names = ['ES1', 'ES2', 'MS1', 'MS2', 'GS1', 'GS2']
        needed = []
        for i, name in enumerate(shift_names):
            if i in [2, 3] and not self.include_midnight_shifts:
                continue
            if schedule[i][1] == '1':
                needed.append(name)
        return needed

    def _post_schedule(self, space_id: str, date: datetime.date):
        """Post the current operator schedule to a session space."""
        # getSchedule() reads the in-memory schedule (no file IO), so no chdir needed.
        schedule = self.sr.getSchedule(date.weekday())
        message, _ = self._build_operator_message(schedule)
        header = f"**Updated schedule for {date}:**\n{message}"
        self.client.send_message(space_id, header, markdown=header)

    def _build_operator_message(self, schedule) -> tuple:
        """Build operator assignment message with mentions. Returns (message, emails)."""
        lines = []
        emails = []
        shift_names = ['ES1', 'ES2', 'MS1', 'MS2', 'GS1', 'GS2']

        for i, shift in enumerate(shift_names):
            # Skip MS shifts if disabled
            if i in [2, 3] and not self.include_midnight_shifts:
                continue

            email = schedule[i][1]
            if email == '1':
                lines.append(f"{shift}: Operator needed")
            else:
                mention = self.client.mention_person(email)
                lines.append(f"{shift}: {mention}")
                if email not in emails:
                    emails.append(email)

        return "\n".join(lines), emails

    @_with_session_lock
    def _cmd_trade_shift(self, room_id: str, cmd: str, person_email: str, parent_id: str = None):
        """Handle trade YYYY-MM-DD SHIFT new_email command."""
        if not self._check_shifter(person_email, room_id, parent_id):
            return
        valid_shifts = ['ES1', 'ES2', 'MS1', 'MS2', 'GS1', 'GS2']
        parts = cmd.split()
        if len(parts) != 4:
            self.client.send_message(
                room_id,
                "Usage: trade YYYY-MM-DD SHIFT new_email (e.g. trade 2026-05-03 GS1 person@umbc.edu)",
                parent_id=parent_id
            )
            return

        try:
            target_date = datetime.date.fromisoformat(parts[1])
        except ValueError:
            self.client.send_message(room_id, "Invalid date format. Use YYYY-MM-DD.", parent_id=parent_id)
            return

        shift_name = parts[2].upper()
        new_email = parts[3].lower()

        if shift_name not in valid_shifts:
            self.client.send_message(
                room_id,
                f"Invalid shift. Must be one of: {', '.join(valid_shifts)}",
                parent_id=parent_id
            )
            return

        today = datetime.date.today()
        day = (target_date - today).days + 1
        if day < 1 or day > 3:
            self.client.send_message(
                room_id,
                f"Date must be within the next 3 days ({today} to {today + datetime.timedelta(days=2)}).",
                parent_id=parent_id
            )
            return

        session = self.state.get_session_for_day(day)
        if not session['parent_id']:
            self.client.send_message(room_id, f"No session space exists for {target_date}.", parent_id=parent_id)
            return

        space_id = session['parent_id']
        shift_index = valid_shifts.index(shift_name)
        schedule = self.sr.getSchedule(target_date.weekday())
        current_email = schedule[shift_index][1].lower()

        # Allow if sender owns the shift or is an authorized shifter
        is_moderator = self.client.is_authorized(person_email, self.authorized_shifters)
        if current_email != person_email.lower() and not is_moderator:
            self.client.send_message(
                room_id,
                f"You are not scheduled for {shift_name} on {target_date}.",
                parent_id=parent_id
            )
            return

        old_email = current_email

        # Remove old person if they have no other shifts that day
        remaining_shifts = sum(1 for i in range(len(valid_shifts)) if i != shift_index and schedule[i][1].lower() == old_email)
        if remaining_shifts == 0:
            self.client.remove_person_from_space(space_id, old_email)

        # Add new person to session space
        self.client.add_person_to_space(space_id, new_email)

        # Post announcement then updated schedule in session space
        new_mention = self.client.mention_person(new_email)
        old_mention = self.client.mention_person(old_email)
        announcement = f"{shift_name}: {new_mention} (traded from {old_mention})"
        self.client.send_message(space_id, announcement, markdown=announcement)
        self._post_schedule(space_id, target_date)

        # Confirm in the channel where command was sent
        self.client.send_message(
            room_id,
            f"Trade confirmed: {shift_name} on {target_date} transferred to {new_email}.",
            parent_id=parent_id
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

    # Popscope check at 12:04 UTC - DISABLED to match Discord (dailyPopScope was never
    # scheduled there either). daily_popscope() is kept; uncomment to enable.
    # scheduler.add_job(
    #     bot.daily_popscope,
    #     CronTrigger(hour=12, minute=4),
    #     id='daily_popscope',
    #     name='Daily Popscope Check'
    # )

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

    # Register bot with webhook server
    set_bot(bot)

    # Register webhook with WebEx
    webhook_url = os.getenv('WEBHOOK_URL')
    if webhook_url:
        print("Registering webhook with WebEx...")
        bot.client.delete_all_webhooks()
        webhook_id = bot.client.create_webhook(
            name='SkyBot Message Handler',
            target_url=webhook_url,
            resource='messages',
            event='created'
        )
        print(f"Webhook registered: {webhook_url} (ID: {webhook_id})")
    else:
        print("WARNING: WEBHOOK_URL not set - bot won't receive messages!")

    # Ensure the recurring timesheets calendar series exists (no-op if calendar disabled)
    bot.ensure_timesheets_series()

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
