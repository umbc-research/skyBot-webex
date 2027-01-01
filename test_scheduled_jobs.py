"""
Offline logic checks for the scheduled jobs (no WebEx calls, no network).
Run: python test_scheduled_jobs.py
"""

import datetime as real_dt
import hmac
import json
import os
import tempfile
import types
from unittest.mock import Mock, call, patch

import webex_main
from webex_main import SkyBotWebEx
from session_manager import SessionStateManager
from events_manager import EventsManager


class FakeDate(real_dt.date):
    _today = None

    @classmethod
    def today(cls):
        return cls._today


# Point webex_main's datetime at a shim so tests control "today"
webex_main.datetime = types.SimpleNamespace(
    date=FakeDate, timedelta=real_dt.timedelta, datetime=real_dt.datetime, time=real_dt.time,
    timezone=real_dt.timezone,
)


class FakeClient:
    def __init__(self):
        self.sent = []  # (room_id, text)
        self.existing = {}  # space title -> id
        self.members = []  # ("add"|"remove", room_id, email)
        self.ensure_staff_team_member = Mock()
        self.ensure_space_member = Mock()
        self.roster_first_names = Mock(return_value={})
        self.dms = []  # (email, text)
        self.cards = []  # (room_id, attachments)

    def send_message(self, room_id, text, markdown=None, files=None, parent_id=None, attachments=None):
        self.sent.append((room_id, text))
        if attachments:
            self.cards.append((room_id, attachments))

    def add_person_to_space(self, room_id, email):
        self.members.append(("add", room_id, email))
        return True

    def remove_person_from_space(self, room_id, email):
        self.members.append(("remove", room_id, email))
        return True

    def is_authorized(self, email, allowed):
        return email.lower() in allowed

    def send_direct_message(self, email, text, markdown=None):
        self.dms.append((email, text))

    def ensure_session_team(self, room_id, title):
        pass

    def find_space_by_title(self, title):
        return self.existing.get(title)

    def is_blocked_room(self, room_id):
        return False

    def mention_person(self, email):
        return f"<@{email}>"


class FakeSessionManager:
    def __init__(self):
        self.calls = []  # (method_name, args...)

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
        return record

    def methods(self):
        return [c[0] for c in self.calls]


class FakeWC:
    """clear=True -> every hour clear; clear=False -> nothing clear."""

    def __init__(self, clear=True):
        self.clear = clear

    def ccAverage(self, day=1):
        return [self.clear] * 13

    def ccForecast(self, day=1, extended=False):
        return "forecast"

    def sunsetTime(self, date):
        return real_dt.datetime(2026, 1, 1, 19, 0)



_current_wc = FakeWC()
webex_main.WeatherCompiler = lambda: _current_wc

TMPDIR = tempfile.mkdtemp()


def make_bot(today, clear):
    global _current_wc
    _current_wc = FakeWC(clear)
    FakeDate._today = today
    bot = SkyBotWebEx.__new__(SkyBotWebEx)
    bot.recovered_spaces = set()
    bot.client = FakeClient()
    bot.session_manager = FakeSessionManager()
    bot.state = SessionStateManager(filepath=os.path.join(TMPDIR, "sessions.csv"))
    bot.report_path = os.path.join(TMPDIR, "report.txt")
    bot.events_space_id = None
    bot.observing_plans = ("Observing Plans", "PLANS")
    bot.crew_lounge = ("Crew Lounge", "LOUNGE")
    bot.training_space_id = None
    bot.shift_calling_space_id = "OBS_SESS"
    bot.shift_trading_space_id = None
    bot.ai_space_id = None
    bot.ai_gateway = None
    bot.overrides_path = os.path.join(tempfile.mkdtemp(), "shift_overrides.csv")
    bot.removals_path = os.path.join(tempfile.mkdtemp(), "member_removals.csv")
    bot.external_path = os.path.join(tempfile.mkdtemp(), "external_members.csv")
    bot.operators_path = os.path.join(tempfile.mkdtemp(), "operators.csv")
    bot.shift_overrides = {}
    bot.shift_log_path = os.path.join(tempfile.mkdtemp(), "shift_log.csv")
    bot.changes_path = os.path.join(tempfile.mkdtemp(), "shift_changes.csv")
    bot.admins = []
    bot.ms_mode = "off"
    bot.sr = types.SimpleNamespace(getSchedule=lambda weekday: [("ES1", "op1@umbc.edu")] + [("X", "1")] * 5,
                                   hasAssignments=lambda: True)
    bot._reader_for = lambda date: bot.sr  # tests give every cycle the same schedule unless they say otherwise
    bot._create_session_thread = lambda day, wc: "NEWSPACE"
    bot.permanent_space_members = []
    return bot


WED = real_dt.date(2026, 7, 8)
THU = real_dt.date(2026, 7, 9)
FRI = real_dt.date(2026, 7, 10)
SAT = real_dt.date(2026, 7, 11)
SUN = real_dt.date(2026, 7, 12)


def test_check_session_cancel_rules():
    # Day-of (day 1) bad weather with existing space -> cancelled, posted in space
    bot = make_bot(WED, clear=False)
    bot.state.set_session_for_day(1, parent_id="SPACE1", is_clear=True)
    bot._check_session(1, _current_wc)
    assert bot.state.get_session_for_day(1)["is_cancelled"], "day 1 bad weather should cancel"
    assert "post_status_cancelled" in bot.session_manager.methods()
    assert "post_status_looks_bad" not in bot.session_manager.methods()

    # Day 2 (weekday) bad weather with existing space -> looks bad, NOT cancelled
    bot = make_bot(WED, clear=False)
    bot.state.set_session_for_day(2, parent_id="SPACE2", is_clear=True)
    bot._check_session(2, _current_wc)
    assert not bot.state.get_session_for_day(2)["is_cancelled"], "weekday day 2 should not cancel"
    assert "post_status_looks_bad" in bot.session_manager.methods()

    # Friday checking Sunday (day 3), bad weather, no space -> cancelled
    bot = make_bot(FRI, clear=False)
    bot._check_session(3, _current_wc)
    assert bot.state.get_session_for_day(3)["is_cancelled"], "weekend session from Friday should cancel"

    # Thursday checking Saturday (day 3), bad weather -> NOT cancelled (today < Friday)
    bot = make_bot(THU, clear=False)
    bot._check_session(3, _current_wc)
    assert not bot.state.get_session_for_day(3)["is_cancelled"], "weekend session before Friday should not cancel"

    # Clear night, no space -> creates one
    bot = make_bot(WED, clear=True)
    bot._check_session(2, _current_wc)
    s = bot.state.get_session_for_day(2)
    assert s["parent_id"] == "NEWSPACE" and s["is_clear"], "clear night should create space"

    # Already-cancelled session with a space -> untouched, nothing posted
    bot = make_bot(WED, clear=False)
    bot.state.set_session_for_day(1, parent_id="SPACE1", is_cancelled=True)
    bot._check_session(1, _current_wc)
    assert bot.session_manager.calls == [], "cancelled session should be left alone"


def test_daily_check_summary():
    # All bad on a Wednesday: day 1 Cancelled, days 2-3 Looks bad
    bot = make_bot(WED, clear=False)
    bot.daily_check()
    texts = [t for room, t in bot.client.sent if room == "OBS_SESS"]
    assert len(texts) == 1, "summary should be a single message"
    assert texts[0].startswith("Daily checks complete")
    assert "Cancelled" in texts[0], "summary should show day 1 Cancelled"
    assert texts[0].count("Looks bad") == 2, "days 2-3 should be Looks bad"


def test_obs_sess_check_status_post():
    # Clear evening -> GO posted to Shift Calling space
    bot = make_bot(WED, clear=True)
    bot.state.set_session_for_day(1, parent_id="SPACE1", is_clear=True)
    bot.obs_sess_check()
    texts = [t for room, t in bot.client.sent if room == "OBS_SESS"]
    assert any("evening check: GO" in t for t in texts), texts
    assert "post_observing_hours" in bot.session_manager.methods()
    with open(bot.report_path) as f:
        logged = f.read().strip()
    assert logged.endswith("GO") and "NO-GO" not in logged

    # Cloudy evening -> Cancelled posted, session cancelled
    bot = make_bot(WED, clear=False)
    bot.state.set_session_for_day(1, parent_id="SPACE1", is_clear=True)
    bot.obs_sess_check()
    texts = [t for room, t in bot.client.sent if room == "OBS_SESS"]
    assert any("evening check: Cancelled" in t for t in texts), texts
    assert bot.state.get_session_for_day(1)["is_cancelled"]
    with open(bot.report_path) as f:
        assert f.read().strip().endswith("NO-GO")


def test_existing_space_adopted():
    # State has no record, but tonight's space already exists -> update it, don't create a new one
    bot = make_bot(WED, clear=True)
    bot.client.existing = {"Obs Ses 2026-07-08": "EXIST1"}
    bot._check_session(1, _current_wc)
    assert bot.state.get_session_for_day(1)["parent_id"] == "EXIST1"
    posted = [c[1][0] for c in bot.session_manager.calls if c[0] == "post_weather_update"]
    assert posted == ["EXIST1"], bot.session_manager.calls

    # Existing space is adopted even when the weather is bad (day 2: just "looks bad")
    bot = make_bot(WED, clear=False)
    bot.client.existing = {"Obs Ses 2026-07-09": "EXIST2"}
    bot._check_session(2, _current_wc)
    assert bot.state.get_session_for_day(2)["parent_id"] == "EXIST2"
    assert "post_status_looks_bad" in bot.session_manager.methods()

    # No existing space -> new one created as before
    bot = make_bot(WED, clear=True)
    bot._check_session(1, _current_wc)
    assert bot.state.get_session_for_day(1)["parent_id"] == "NEWSPACE"


def test_permanent_space_members_added():
    # ES1 assigned to op1@umbc.edu, rest unassigned ('1' = needed); permanent members
    # should be appended to the membership list without duplicating an existing operator.
    bot = make_bot(WED, clear=True)
    del bot._create_session_thread  # use the real implementation, not the stub
    bot.ms_mode = "off"
    bot.shift_trading_space_id = None
    bot.sr = types.SimpleNamespace(
        getSchedule=lambda weekday: [
            ("ES1", "op1@umbc.edu"), ("ES2", "1"), ("MS1", "1"),
            ("MS2", "1"), ("GS1", "1"), ("GS2", "1"),
        ]
    )
    bot.permanent_space_members = ["op1@umbc.edu", "coordinator@umbc.edu"]

    bot._create_session_thread(1, _current_wc)

    create_call = next(c for c in bot.session_manager.calls if c[0] == "create_session_space")
    member_emails = create_call[2]["operator_emails"]
    assert member_emails == ["op1@umbc.edu", "coordinator@umbc.edu"], member_emails


def test_shift_trading_failure_keeps_session_space():
    # Posting to Shift Trading fails (e.g. bot not a member) -> session space still returned
    bot = make_bot(WED, clear=True)
    del bot._create_session_thread
    bot.shift_trading_space_id = "TRADE"
    bot.ms_mode = "off"
    bot.sr = types.SimpleNamespace(
        getSchedule=lambda weekday: [("ES1", "op1@umbc.edu")] + [("X", "1")] * 5
    )

    def failing_send(room_id, text, markdown=None, files=None, parent_id=None):
        raise RuntimeError("must join the team conversation")

    bot.client.send_message = failing_send
    bot.session_manager.create_session_space = lambda **kw: "NEWSPACE"
    assert bot._create_session_thread(1, _current_wc) == "NEWSPACE"


def test_blocked_team_guard():
    from webex_client import WebExClient

    posted = []
    rooms = {
        "IN_BLOCKED": types.SimpleNamespace(id="IN_BLOCKED", title="Obs Ses 2026-07-08", teamId="BAD"),
        "OK": types.SimpleNamespace(id="OK", title="Obs Ses 2026-07-08", teamId="STAFF"),
    }
    api = types.SimpleNamespace(
        rooms=types.SimpleNamespace(get=lambda rid: rooms[rid], list=lambda teamId: list(rooms.values())),
        messages=types.SimpleNamespace(create=lambda **kw: posted.append(kw["roomId"]) or types.SimpleNamespace(id="m")),
    )
    c = WebExClient.__new__(WebExClient)
    c.api, c.blocked_team_ids, c._room_blocked = api, {"BAD"}, {}

    c.obs_team_id = "STAFF"
    assert c.send_message("IN_BLOCKED", "hi") is None and posted == []
    assert c.send_message("OK", "hi") == "m" and posted == ["OK"]
    assert c.find_space_by_title("Obs Ses 2026-07-08") == "OK", "must not adopt a blocked-team space"


def test_create_space_in_obs_team():
    from webex_client import WebExClient

    from webex_client import STAFF_TEAM
    c = WebExClient.__new__(WebExClient)
    c.api = Mock()
    c.blocked_team_ids = {"BLOCKED"}
    staff = types.SimpleNamespace(id="TEAM", name=STAFF_TEAM)
    other = types.SimpleNamespace(id="OTHER", name="Other")
    c.api.rooms.create.return_value.id = "R"
    with patch.dict(os.environ, {"WEBEX_OBS_TEAM_ID": ""}):
        for teams in ([], [other], [staff, staff], [types.SimpleNamespace(id="BLOCKED", name=STAFF_TEAM)]):
            c.api.teams.list.return_value = teams
            try:
                c.create_space("Obs Ses 2026-07-08")
            except ValueError:
                pass
            else:
                raise AssertionError("Unresolved or blocked staff team allowed creation")
        c.api.rooms.create.assert_not_called()
        c.api.teams.list.return_value = [other, staff]
        assert c.create_space("Obs Ses 2026-07-08") == "R"
        c.api.rooms.create.assert_called_once_with(title="Obs Ses 2026-07-08", teamId="TEAM")


def test_archive_session_command():
    from webex_client import WebExClient

    bot = _trade_bot()
    client = WebExClient.__new__(WebExClient)
    client.obs_team_id, client.bot_id = "STAFF", "BOT"
    client.api = Mock()
    client.send_message = bot.client.send_message
    client.send_direct_message = Mock()
    bot.client = client
    room = types.SimpleNamespace(type="group", title=f"Obs Ses {WED}", teamId="STAFF")
    client.api.rooms.get.return_value = room
    member = types.SimpleNamespace(id="SELF", personId="BOT", roomId="SPACE1", isModerator=True)
    operator = types.SimpleNamespace(id="OP", personId="OPERATOR", roomId="SPACE1", isModerator=False)
    admin = types.SimpleNamespace(id="ADMIN", personId="MOD", roomId="SPACE1", isModerator=True)
    memberships = [member, operator, admin]

    def list_memberships(roomId):
        assert roomId == "SPACE1"
        return iter(memberships)

    client.api.memberships.list.side_effect = list_memberships
    bot.handle_message("SPACE1", "archive session", "student@umbc.edu")
    client.api.rooms.get.assert_not_called()

    for obj, name, invalid in (
        (room, "teamId", None), (room, "teamId", "OTHER"), (room, "title", "Shift Calling"),
        (room, "type", "direct"), (member, "personId", "OTHER"),
    ):
        with patch.object(obj, name, invalid):
            try:
                bot.handle_message("SPACE1", "archive session", "mod@umbc.edu")
            except ValueError:
                pass
            else:
                raise AssertionError(f"Archived despite {name}={invalid}")
        client.api.rooms.delete.assert_not_called()
        client.api.memberships.delete.assert_not_called()
        assert bot.state.get_session_for_day(1)["parent_id"] == "SPACE1"

    client.api.memberships.update.assert_not_called()
    member.isModerator = False
    client.api.memberships.update.return_value = member
    try:
        bot.handle_message("SPACE1", "archive session", "mod@umbc.edu")
    except ValueError:
        pass
    else:
        raise AssertionError("Unconfirmed promotion must stop the archive")
    client.api.memberships.update.assert_called_once_with("SELF", isModerator=True)
    client.api.memberships.delete.assert_not_called()
    client.api.rooms.delete.assert_not_called()
    assert not bot.state.get_session_for_day(1)["archived"]

    def promote(membership_id, isModerator):
        assert membership_id == "SELF" and isModerator
        member.isModerator = True
        return member

    client.api.memberships.update.side_effect = promote

    def remove_member(membership_id):
        assert member.isModerator
        if membership_id == "ADMIN":
            raise RuntimeError("Webex refused to remove the admin")
        memberships.remove(operator)

    client.api.memberships.delete.side_effect = remove_member
    try:
        bot.handle_message("SPACE1", "archive session", "mod@umbc.edu")
    except RuntimeError:
        pass
    else:
        raise AssertionError("A failed removal must stop the archive")
    client.api.rooms.delete.assert_not_called()
    assert memberships == [member, admin]
    assert not bot.state.get_session_for_day(1)["archived"]
    assert "refused" in client.send_direct_message.call_args.args[1]

    # Webex can still report a membership after a delete. Never archive on that response.
    client.api.memberships.delete.side_effect = lambda membership_id: None
    try:
        bot.handle_message("SPACE1", "archive session", "mod@umbc.edu")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Archived before verifying the remaining membership")
    client.api.rooms.delete.assert_not_called()
    assert not bot.state.get_session_for_day(1)["archived"]

    client.send_direct_message.reset_mock()
    client.api.memberships.delete.side_effect = lambda membership_id: memberships.remove(admin)
    bot.handle_message("SPACE1", "archive session", "mod@umbc.edu")
    assert client.api.memberships.delete.call_args_list == [call("OP"), call("ADMIN"), call("ADMIN"), call("ADMIN")]
    assert memberships == [member]
    assert client.api.memberships.update.call_count == 2  # Retries kept the moderator role.
    client.api.rooms.delete.assert_called_once_with("SPACE1")
    client.send_direct_message.assert_called_once()
    bot.state.read_sessions()
    session = bot.state.get_session_for_day(1)
    assert session["archived"] and session["parent_id"] is None
    bot._check_session(1, _current_wc)
    bot._cmd_create_session("ROOM", f"create session {WED}")
    assert not bot.session_manager.calls and bot.state.get_session_for_day(1)["parent_id"] is None


def test_move_legacy_session():
    from webex_client import WebExClient
    c = WebExClient.__new__(WebExClient)
    c.api, c.obs_team_id = Mock(), "STAFF"
    title = "Obs Ses 2026-07-08"
    room = types.SimpleNamespace(type="group", title=title, teamId=None)
    c.api.rooms.get.return_value = room
    c.api.rooms.update.return_value = types.SimpleNamespace(teamId="STAFF")
    c.ensure_session_team("OLD", title)
    c.api.rooms.update.assert_called_once_with("OLD", title=title, teamId="STAFF")
    room.teamId = "BLOCKED"
    try:
        c.ensure_session_team("OLD", title)
    except ValueError:
        pass
    else:
        raise AssertionError("Accepted a session from the wrong team")
    room.teamId = "STAFF"
    c.ensure_session_team("OLD", title)
    assert c.api.rooms.update.call_count == 1


def test_normalize_room_id():
    from webex_client import normalize_room_id

    encoded = "Y2lzY29zcGFyazovL3VzL1JPT00vNTQ3N2M5YjAtNWZiMi0xMWYxLWI5NjItMDExNDhhMjA3NmFm"
    assert normalize_room_id("5477c9b0-5fb2-11f1-b962-01148a2076af") == encoded
    assert normalize_room_id(encoded) == encoded, "encoded IDs pass through unchanged"
    assert normalize_room_id(None) is None and normalize_room_id("") == ""


def _trade_bot():
    bot = make_bot(WED, clear=True)
    bot.sr = types.SimpleNamespace(
        getSchedule=lambda weekday: [("ES1", "op1@umbc.edu")] + [("X", "1")] * 5
    )
    bot.ms_mode = "off"
    bot.admins = ["mod@umbc.edu"]
    bot.state.set_session_for_day(1, parent_id="SPACE1")
    bot.operators_path = os.path.join(tempfile.mkdtemp(), "operators.csv")
    with open(bot.operators_path, "w") as f:
        f.write("op1,op1@umbc.edu\nnew,intermediate\nother,Other@umbc.edu\nx,x@umbc.edu\ny,y@umbc.edu\n")
    return bot


def test_claim_open_shift():
    bot = _trade_bot()
    bot.handle_message("ROOM", "claim 2026-07-08 es2", "new@umbc.edu")
    assert bot._schedule_for(WED)[1][1] == "new@umbc.edu"
    assert ("add", "SPACE1", "new@umbc.edu") in bot.client.members
    assert any("Claimed" in t for room, t in bot.client.sent if room == "ROOM")
    roster = [t for room, t in bot.client.sent if room == "SPACE1" and "Updated schedule" in t]
    assert roster and "new@umbc.edu" in roster[-1], "roster re-post must show the claim"

    # A second person cannot take it; an assigned shift cannot be claimed
    bot.client.sent.clear()
    bot.handle_message("ROOM", "claim 2026-07-08 ES2", "other@umbc.edu")
    bot.handle_message("ROOM", "claim 2026-07-08 ES1", "other@umbc.edu")
    assert bot._schedule_for(WED)[1][1] == "new@umbc.edu" and bot._schedule_for(WED)[0][1] == "op1@umbc.edu"
    assert sum("already assigned" in t for room, t in bot.client.sent) == 2

    # Not in operators.csv -> refused, nothing changes (email match is case-insensitive for listed ones)
    bot.client.sent.clear()
    bot.handle_message("ROOM", "claim 2026-07-08 GS1", "stranger@umbc.edu")
    assert bot._schedule_for(WED)[4][1] == "1"
    assert any("Only operators and admins" in t for room, t in bot.client.sent)
    bot.handle_message("ROOM", "claim 2026-07-08 GS1", "OTHER@umbc.edu")
    assert bot._schedule_for(WED)[4][1] == "other@umbc.edu"
    bot.shift_overrides.pop((WED, 4))
    bot._save_overrides()

    # An admin who is not in operators.csv can claim too
    bot.handle_message("ROOM", "claim 2026-07-08 GS2", "mod@umbc.edu")
    assert bot._schedule_for(WED)[5][1] == "mod@umbc.edu"
    bot.shift_overrides.pop((WED, 5))
    bot._save_overrides()

    # Weekly schedule itself untouched; other dates unaffected
    assert bot.sr.getSchedule(WED.weekday())[1][1] == "1"
    assert bot._schedule_for(THU)[1][1] == "1"

    # Persisted and reloaded; past dates pruned on save
    other = _trade_bot()
    other.overrides_path = bot.overrides_path
    other._load_overrides()
    assert other.shift_overrides == bot.shift_overrides
    other.shift_overrides[(real_dt.date(2020, 1, 1), 0)] = "old@umbc.edu"
    other._save_overrides()
    assert all(d >= WED for d, _ in other.shift_overrides)


def test_trade_permissions():
    bot = _trade_bot()
    # Stranger can't trade someone else's shift; told to claim an open one
    bot.handle_message("ROOM", "trade 2026-07-08 ES1 x@umbc.edu", "stranger@umbc.edu")
    bot.handle_message("ROOM", "trade 2026-07-08 ES2 x@umbc.edu", "stranger@umbc.edu")
    texts = [t for room, t in bot.client.sent]
    assert any("not scheduled" in t for t in texts) and any("claim 2026-07-08 ES2" in t for t in texts)
    assert bot._schedule_for(WED)[0][1] == "op1@umbc.edu"

    # Owner (not an admin) can trade their own shift; old holder leaves the space
    bot.handle_message("ROOM", "trade 2026-07-08 ES1 x@umbc.edu", "op1@umbc.edu")
    assert bot._schedule_for(WED)[0][1] == "x@umbc.edu"
    assert ("remove", "SPACE1", "op1@umbc.edu") in bot.client.members
    assert ("add", "SPACE1", "x@umbc.edu") in bot.client.members

    # Trade target must be an operator, even for an admin
    bot.client.sent.clear()
    bot.handle_message("ROOM", "trade 2026-07-08 GS1 nobody@umbc.edu", "mod@umbc.edu")
    assert bot._schedule_for(WED)[4][1] == "1"
    assert any("not an operator or admin" in t for room, t in bot.client.sent)

    # Admin can assign an open shift using the username from the public operator list.
    bot.handle_message("ROOM", "trade 2026-07-08 gs1 Y", "mod@umbc.edu")
    assert bot._schedule_for(WED)[4][1] == "y@umbc.edu"
    assert ("add", "SPACE1", "y@umbc.edu") in bot.client.members


def _log_rows(bot):
    import csv
    with open(bot.shift_log_path, newline="") as f:
        return list(csv.DictReader(f))


def test_shift_log():
    global _current_wc
    bot = make_bot(WED, clear=True)
    night = "2026-07-08"
    with open(bot.shift_log_path, "w") as f:
        f.write("date,shift,operator,weather_call,outcome,missed\n2026-07-01,ES1,old@umbc.edu,GO,staffed,0\n")

    # Clear night: ES1 staffed, the rest unfilled; MS shifts omitted while disabled
    bot.daily_check()
    tonight = [r for r in _log_rows(bot) if r["date"] == night]
    assert [r["shift"] for r in tonight] == ["ES1", "ES2", "GS1", "GS2"], tonight
    assert tonight[0]["outcome"] == "staffed" and tonight[0]["missed"] == "0" and tonight[0]["operator"] == "op1@umbc.edu"
    assert all(r["outcome"] == "unfilled" and r["missed"] == "1" and r["weather_call"] == "GO" for r in tonight[1:])

    # Evening check cancels for weather: same rows are replaced, not duplicated; older dates kept
    _current_wc = FakeWC(False)
    bot.obs_sess_check()
    rows = _log_rows(bot)
    tonight = [r for r in rows if r["date"] == night]
    assert len(tonight) == 4 and all(r["outcome"] == "cancelled" and r["missed"] == "1" and r["weather_call"] == "CANCELLED" for r in tonight)
    assert any(r["date"] == "2026-07-01" and r["operator"] == "old@umbc.edu" for r in rows)

    # Midnight shifts appear once enabled
    bot.ms_mode = "on"
    bot._log_tonight()
    assert len([r for r in _log_rows(bot) if r["date"] == night]) == 6

    # Manual uncancel (inside the session space) flips it back
    bot.state.set_session_for_day(1, parent_id="SPACE1", is_cancelled=True)
    bot.schedule_coordinator_email = "c@umbc.edu"
    bot._cmd_uncancel("SPACE1")
    assert {r["weather_call"] for r in _log_rows(bot) if r["date"] == night} == {"GO"}

    # A claim for tonight updates that shift's row
    bot = _trade_bot()
    bot.handle_message("ROOM", "claim 2026-07-08 ES2", "new@umbc.edu")
    es2 = next(r for r in _log_rows(bot) if r["shift"] == "ES2")
    assert es2["operator"] == "new@umbc.edu" and es2["outcome"] == "staffed" and es2["missed"] == "0"


def test_weekly_hours():
    bot = _trade_bot()
    admin = "mod@umbc.edu"
    bot.handle_message("ROOM", "hours h188 2026-12-12", "student@umbc.edu")
    assert "permission" in bot.client.sent[-1][1] and not bot.client.dms
    for command in ("hours", "hours h188 2026-02-30", "hours h188 20261212", "hours h188@other.edu 2026-12-12"):
        bot.handle_message("ROOM", command, admin)
        assert "hours USERNAME YYYY-MM-DD" in bot.client.sent[-1][1]
    bot.handle_message("ROOM", "hours h188 2026-12-12", admin)
    assert "No shift log" in bot.client.dms[-1][1]

    with open(bot.shift_log_path, "w") as f:
        f.write("date,shift,operator,weather_call,outcome,missed\n"
                "2026-12-12,GS2,H188@umbc.edu,GO,staffed,0\n"
                "2026-12-06,MS1,h188@umbc.edu,GO,staffed,0\n"
                "2026-12-06,ES2,h188@umbc.edu,GO,staffed,0\n"
                "2026-12-05,GS2,h188@umbc.edu,GO,staffed,0\n"
                "2026-12-13,ES2,h188@umbc.edu,GO,staffed,0\n"
                "2026-12-08,ES1,h188@umbc.edu,CANCELLED,cancelled,1\n"
                "2026-12-09,ES1,h188@umbc.edu,GO,staffed,1\n"
                "2026-12-10,ES1,h188@other.edu,GO,staffed,0\n"
                "2026-07-05,MS1,h188@umbc.edu,GO,staffed,0\n")
    with patch.object(webex_main.datetime, "datetime", wraps=real_dt.datetime) as clock:
        clock.now.return_value = real_dt.datetime(2026, 12, 14)
        for day in range(6, 13):
            account = "H188" if day % 2 else "H188@UMBC.EDU"
            bot.handle_message("ROOM", f"skyBot hours {account} 2026-12-{day:02d}", admin)
        assert len(set(bot.client.dms[-7:])) == 1
        recipient, report = bot.client.dms[-1]
        assert recipient == admin and "2026-12-06 through 2026-12-12" in report
        assert "2026-12-12 GS2 03:00–07:30 (4.5 h)" in report
        assert report.index("12-06 ES2") < report.index("12-06 MS1") < report.index("12-12 GS2")
        assert "Total: 14.5 h" in report  # ES2 and MS1 overlap for one hour.
        clock.now.return_value = real_dt.datetime(2026, 12, 13, 7)
        bot.handle_message("ROOM", "hours h188 2026-12-07", admin)
        assert "Total: 10 h" in bot.client.dms[-1][1] and "GS2" not in bot.client.dms[-1][1]
        bot.handle_message("ROOM", "hours h188 2026-07-05", admin)
        assert "no handbook hours" in bot.client.dms[-1][1]
        bot.handle_message("ROOM", "hours former 2027-01-01", admin)
        assert "2026-12-27 through 2027-01-02" in bot.client.dms[-1][1] and "Total: 0 h" in bot.client.dms[-1][1]


def test_command_logging_and_details():
    import contextlib
    import io

    bot = make_bot(WED, clear=True)
    bot.admins = []
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        bot.handle_message("ROOM1", "skyBot details", "me@umbc.edu")
    lines = [l for l in out.getvalue().splitlines() if l.startswith("skybot")]
    assert lines == [
        "skybot details called from space ROOM1 by user me@umbc.edu",
        "skybot details delivered to space ROOM1 by user me@umbc.edu",
    ], lines
    assert len(bot.client.sent) == 1, "details should be one message, not three"
    assert bot.client.sent[0][1].count("forecast") == 3

    # Unknown commands get one short reply in the same thread.
    bot = make_bot(WED, clear=True)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), patch.object(bot.client, "send_message") as send_message:
        bot.handle_message("ROOM1", "what is this", "me@umbc.edu", parent_id="THREAD1")
    assert "not recognized" in out.getvalue()
    send_message.assert_called_once_with(
        "ROOM1", "Command not recognized. Send help for a list of commands.", parent_id="THREAD1"
    )

    # Handler error: logged as FAILED, still raised to the caller
    bot = make_bot(WED, clear=True)
    bot.client.send_message = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            bot.handle_message("ROOM1", "ping", "me@umbc.edu")
        raise AssertionError("expected RuntimeError")
    except RuntimeError:
        pass
    assert "skybot ping FAILED in space ROOM1" in out.getvalue()
    assert "delivered" not in out.getvalue()


def test_ping_service_start():
    import subprocess

    bot = make_bot(WED, clear=True)
    timestamp = "Thu 2026-12-31 11:21:47 EST"
    properties = f"InvocationID=bot-run\nExecMainStartTimestamp={timestamp}\n"
    with patch.dict(os.environ, {"INVOCATION_ID": "bot-run"}), \
            patch("subprocess.run") as query, patch.object(bot.client, "send_message") as send, \
            patch.object(webex_main.socket, "getfqdn", return_value="obs-web"):
        query.return_value.stdout = properties
        bot.handle_message("ROOM", "skyBot ping", "student@umbc.edu", parent_id="THREAD")
        send.assert_called_once_with("ROOM", f"O lord, he runnin on obs-web\nskybot.service started {timestamp}",
                                     parent_id="THREAD")
        assert "skybot.service" in query.call_args.args[0]
        query.side_effect = subprocess.TimeoutExpired("systemctl", 2)
        bot.handle_message("ROOM", "ping", "student@umbc.edu")
        assert "start time unavailable" in send.call_args.args[1]
        query.side_effect = None
        query.return_value.stdout = properties.replace("bot-run", "other-run")
        bot.handle_message("ROOM", "ping", "student@umbc.edu")
        assert timestamp not in send.call_args.args[1]
        del os.environ["INVOCATION_ID"]
        query.reset_mock()
        bot.handle_message("ROOM", "ping", "student@umbc.edu")
        assert "O lord, he runnin on obs-web" in send.call_args.args[1]
        query.assert_not_called()


def test_leave_space_command():
    from webex_client import WebExClient

    bot = make_bot(WED, clear=True)
    bot.admins = ["admin@umbc.edu"]
    client = WebExClient.__new__(WebExClient)
    client.bot_id = "BOT"
    client.blocked_team_ids = {"BLOCKED"}
    client.is_authorized = bot.client.is_authorized
    client.send_message = bot.client.send_message
    bot.client = client

    room = types.SimpleNamespace(type="group", teamId="TEAM")
    lookups = []
    deleted = []

    def get_room(room_id):
        lookups.append(room_id)
        return room

    def list_memberships(roomId, personId):
        assert (roomId, personId) == ("CURRENT", "BOT")
        return [
            types.SimpleNamespace(id="HUMAN-MEMBERSHIP", personId="HUMAN", roomId="CURRENT"),
            types.SimpleNamespace(id="OTHER-MEMBERSHIP", personId="BOT", roomId="OTHER"),
            types.SimpleNamespace(id="BOT-MEMBERSHIP", personId="BOT", roomId="CURRENT"),
        ]

    client.api = types.SimpleNamespace(
        rooms=types.SimpleNamespace(get=get_room),
        memberships=types.SimpleNamespace(list=list_memberships, delete=deleted.append),
    )

    bot.handle_message("CURRENT", "leave space", "student@umbc.edu")
    assert not lookups and not deleted

    bot.handle_message("CURRENT", "skyBot leave space", "admin@umbc.edu")
    assert lookups == ["CURRENT"]
    assert deleted == ["BOT-MEMBERSHIP"]

    for room_type, team_id in (("direct", None), ("group", "BLOCKED")):
        room.type = room_type
        room.teamId = team_id
        try:
            client.leave_space("CURRENT")
        except ValueError:
            pass
        else:
            raise AssertionError("Leaving a direct space or a blocked team space must fail")
    assert deleted == ["BOT-MEMBERSHIP"]


def test_help_messages():
    bot = make_bot(WED, clear=True)
    bot.handle_message("R", "help", "a@umbc.edu")
    bot.handle_message("R", "skyBot help admins", "a@umbc.edu")
    general, admins = (t for room, t in bot.client.sent)

    assert "`help issue`" in general and "`issue DESCRIPTION`" in general
    for command in ("skyBot help issue", "skyBot ISSUE help"):
        bot.handle_message("R", command, "a@umbc.edu")
        guide = bot.client.sent[-1][1]
        assert all(term in guide for term in ("Open Mirrors", "same thread", "@skyBot No sound",
                   "CSST-Observatory", "issue submit", "issue cancel", "ticket number"))
        assert len(guide.encode()) < 7000

    assert "drive.google.com/file/d/1G1tbS53TBHvr76NuH4n1vADuXVu-dCDg" in general, "handbook link"
    assert "https://github.com/umbc-research/skyBot-webex/blob/main/WIKI.md" in general, "wiki link"
    for cmd in ("`details`", "`graph`", "`sessions`", "`roster`", "`operators`", "`admins`", "`external`", "`claim ", "`trade ", "`ping`", "`help admins`"):
        assert cmd in general, cmd
    admin_only = ("member remove", "external remove", "permissions true-up", "member add", "external add", "admin add", "admin remove", "check sessions", "create session", "cancel", "uncancel",
                  "archive session", "leave space", "hours", "operator add", "operator remove", "operator level",
                  "schedule [next]", "auto ms", "enable ms", "disable ms", "event add", "event cancel", "link session")
    for cmd in admin_only:
        assert f"`{cmd}" not in general, cmd
    assert "https://github.com/umbc-research/skyBot-webex/blob/main/WIKI.md" in admins, "wiki link"
    for cmd in ("`check sessions`", "`cancel`", "`schedule ", "`auto ms`", "`enable ms`", "`event add", "`link session", "`leave space`",
                "`admin add username`", "`admin remove username`"):
        assert cmd in admins, cmd
    assert "`@operators MESSAGE`" in admins and "`@operators MESSAGE`" not in general
    assert all(cmd in admins for cmd in ("member remove", "external remove", "permissions true-up"))
    assert admins.index("`operator add username`") < admins.index("`operator remove username`")
    assert all(len(t.encode()) < 7000 for t in (general, admins)), "must fit in one WebEx message"


def test_obs_ai_space_and_guardrails():
    import contextlib
    import io
    from pathlib import Path

    from webex_client import normalize_room_id

    FakeDate._today = WED
    obs_uuid = "5477c9b0-5fb2-11f1-b962-01148a2076af"
    env = {
        "OBS_AI_SPACE": obs_uuid,
        "GATEWAY": "https://gateway.example.edu",
        "APIKEY": "fake-credential",
        "WEBEX_BOT_TOKEN": "fake-webex-token",
        "AI_MODEL": "",
    }
    response = types.SimpleNamespace(status_code=200, headers={"x-litellm-response-cost": "0.000634"})
    answer = "### Example answer\n\n- **First step**"
    response.json = lambda: {
        "choices": [{"message": {"content": answer}}],
        "usage": {"prompt_tokens": 1250, "completion_tokens": 75, "total_tokens": 1325},
    }
    models = types.SimpleNamespace(status_code=200, headers={}, json=lambda: {"data": [{"id": "gateway-model"}]})
    cycle = types.SimpleNamespace(status_code=200, headers={}, json=lambda: {
        "info": {"budget_duration": "30d", "spend": 2.3456, "max_budget": 50},
    })
    unavailable_cycle = types.SimpleNamespace(status_code=403)
    rate_limited = types.SimpleNamespace(status_code=429)

    with tempfile.TemporaryDirectory() as tmp, patch.object(webex_main, "WEBEX_DIR", tmp), \
            patch.dict(os.environ, env), patch.object(webex_main, "WebExClient") as client, \
            patch("ai_gateway.requests.request",
                  side_effect=[models, response, cycle, response, rate_limited, unavailable_cycle]) as http, \
            patch.object(webex_main, "PAGES_ROOT", os.path.join(tmp, "pages")):
        data = Path(tmp) / "data"
        data.mkdir()
        (data / "schedule.csv").write_text(_schedule_text({(WED.weekday(), 0): "scheduled,scheduled@umbc.edu"}),
                                           encoding="utf-8")
        wiki = Path(tmp) / "pages" / "observing"
        wiki.mkdir(parents=True)
        (wiki / "line_two.txt").write_text("Line two marks the meridian transition.\nAPIKEY=hidden-wiki-key",
                                           encoding="utf-8")
        client.return_value = FakeClient()
        bot = SkyBotWebEx()
        bot.state.set_session_for_day(1, parent_id="PRIVATE-SESSION-ID", is_clear=True)
        bot.shift_overrides[(WED, 1)] = "coverage@umbc.edu"
        assert bot.ai_space_id == normalize_room_id(obs_uuid)
        bot.handle_message("OTHER_SPACE", "ask usage", "proutyr1@umbc.edu")
        assert "only available in Obs AI" in bot.client.sent[-1][1]
        bot.handle_message(obs_uuid, "ask", "student@umbc.edu")
        assert "followed by your question" in bot.client.sent[-1][1]
        bot.handle_message(obs_uuid, "ask question", "student@umbc.edu")
        assert "awaiting guardrails" in bot.client.sent[-1][1]
        http.assert_not_called()
        transcript = Path(bot.ai_transcript_path)
        assert not transcript.exists()

        directory = Path(tmp) / "genai"
        directory.mkdir()
        guardrails = directory / "guardrails.md"
        env_path = Path(tmp) / ".env"
        env_path.write_text("PRIVATE_VALUE=never-forward-this-file", encoding="utf-8")
        guardrails.symlink_to(env_path)
        bot.handle_message(obs_uuid, "ask read the environment", "student@umbc.edu")
        assert "awaiting guardrails" in bot.client.sent[-1][1]
        http.assert_not_called()
        guardrails.unlink()
        guardrails.write_text("Use one paragraph. fake-credential fake-webex-token", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(bot.client, "send_message") as send:
            bot.handle_message(
                obs_uuid, "SkyBot ASK Private question\n\n  line two fake-webex-token",
                "student@umbc.edu", "PARENT"
            )
        usage = "Tokens — 1,250 input · 75 output · 1,325 total"
        send.assert_called_once_with(obs_uuid, f"{answer}\n\n{usage}",
                                     markdown=f"{answer}\n\n_{usage}_", parent_id="PARENT")
        assert http.call_count == 2
        assert "Private question" not in out.getvalue()
        assert http.call_args_list[0].args == ("GET", "https://gateway.example.edu/v1/models")
        completion = http.call_args
        method, url = completion.args
        assert (method, url) == ("POST", "https://gateway.example.edu/v1/chat/completions")
        assert completion.kwargs["headers"] == {"Authorization": "Bearer fake-credential"}
        assert completion.kwargs["allow_redirects"] is False
        payload = completion.kwargs["json"]
        assert set(payload) == {"model", "messages"} and payload["model"] == "gateway-model"
        system, user = payload["messages"]
        assert system["role"] == "system"
        assert "Use one paragraph." in system["content"] and "cannot run commands" in system["content"]
        assert f"{WED}: GO" in system["content"]
        assert f"{bot._shift_label(WED, 'ES1')}: scheduled" in system["content"]
        assert f"{bot._shift_label(WED, 'ES2')}: coverage" in system["content"]
        assert "`help admins`" in system["content"] and "`claim " in system["content"]
        assert user["role"] == "user"
        question, _, excerpts = user["content"].partition("\n\nDokuWiki excerpts\n")
        assert question == "Private question\n\n  line two [redacted]"
        assert json.loads(excerpts) == [{
            "page": "observing:line_two",
            "text": "Line two marks the meridian transition.\nAPIKEY=[redacted]",
        }]
        for private in ("PRIVATE-SESSION-ID", "never-forward-this-file", "scheduled@umbc.edu",
                        "coverage@umbc.edu", "fake-webex-token", "fake-credential", "hidden-wiki-key"):
            assert private not in repr(payload)

        guardrails.unlink()
        with patch.object(bot.client, "send_message") as send:
            bot.handle_message(obs_uuid, "SkyBot ASK UsAgE", "student@umbc.edu", "PARENT")
        assert http.call_count == 3
        assert http.call_args.args == ("GET", "https://gateway.example.edu/key/info")
        assert http.call_args.kwargs["headers"] == completion.kwargs["headers"]
        send.assert_called_once_with(
            obs_uuid, "Last Obs AI run — $0.000634 (0.0634¢)\n"
            "Gateway key cycle spend — $2.3456 (234.56¢) of $50.00 (5,000¢) (4.69% used)",
            parent_id="PARENT",
        )

        guardrails.write_text("Use bullets.", encoding="utf-8")
        with patch.object(bot.client, "is_blocked_room", return_value=True):
            bot.handle_message(obs_uuid, "ask blocked", "student@umbc.edu")
        assert http.call_count == 3
        first_answer = answer
        answer = "```text\n<@all> fake-credential fake-webex-token Authorization: Bearer fake-upstream-token " + "é" * 4000
        response.headers = {}
        response.json = lambda: {"choices": [{"message": {"content": answer}}]}
        with patch.object(bot.client, "send_message", wraps=bot.client.send_message) as send:
            bot.handle_message(obs_uuid, "ask another question", "student@umbc.edu")
        assert http.call_count == 4  # The permitted model is cached.
        assert "Use bullets." in http.call_args.kwargs["json"]["messages"][0]["content"]
        reply = bot.client.sent[-1][1]
        assert "fake-credential" not in reply and "fake-webex-token" not in reply
        assert "fake-upstream-token" not in reply and "[redacted]" in reply and len(reply.encode()) < 7000
        assert reply.endswith("[Response shortened]\n\nToken usage unavailable.")
        markdown = send.call_args.kwargs["markdown"]
        assert markdown.endswith("\n```\n\n[Response shortened]\n\n_Token usage unavailable._")
        assert "<@all>" not in markdown and "<@all>" not in reply

        bot.handle_message(obs_uuid, "ask retry using APIKEY=hidden-retry-key", "student@umbc.edu")
        bot.handle_message(obs_uuid, "ask usage", "student@umbc.edu")
        assert http.call_count == 6
        assert bot.client.sent[-1][1] == "Last Obs AI run — unavailable\nGateway key cycle spend — unavailable"
        transcript_text = transcript.read_text(encoding="utf-8")
        first, second, failed = map(json.loads, transcript_text.splitlines())
        assert real_dt.datetime.fromisoformat(first["time"]).utcoffset() == real_dt.timedelta(0)
        assert first["username"] == "student" and first["status"] == "ok"
        assert first["prompt"] == "Private question\n\n  line two [redacted]"
        assert first["response"] == first_answer
        assert first["usage"] == {"input_tokens": 1250, "output_tokens": 75, "total_tokens": 1325}
        assert first["cost_cents"] == "0.063400"
        assert second["response"].endswith("é" * 4000) and second["usage"] is None
        assert second["cost_cents"] is None
        assert failed["status"] == "error" and "HTTP 429" in failed["response"]
        assert failed["prompt"] == "retry using APIKEY=[redacted]"
        assert transcript.stat().st_mode & 0o777 == 0o600
        for secret in ("fake-credential", "fake-webex-token", "fake-upstream-token", "hidden-retry-key"):
            assert secret not in transcript_text

        bot.ai_transcript_path = str(Path(tmp) / "missing" / "obs_ai.jsonl")
        logger = webex_main.logging.getLogger(webex_main.__name__)
        with patch("ai_gateway.requests.request", return_value=response), patch.object(logger, "exception") as log:
            bot.handle_message(obs_uuid, "ask despite a log error", "student@umbc.edu")
        log.assert_called_once_with("Could not write the Obs AI transcript")
        assert bot.client.sent[-1][1].endswith("Token usage unavailable.")

        bot.handle_message("OTHER_SPACE", "help", "student@umbc.edu")
        assert "`ask QUESTION`" not in bot.client.sent[-1][1]
        bot.handle_message(obs_uuid, "help", "student@umbc.edu")
        assert "`ask QUESTION`" in bot.client.sent[-1][1]
        assert "`ask usage`" in bot.client.sent[-1][1]


def test_obs_ai_gateway_failures():
    from decimal import Decimal

    from ai_gateway import AIGateway, GatewayError

    assert SkyBotWebEx._format_ai_cost(Decimal("0")) == "$0.00 (0¢)"
    assert SkyBotWebEx._format_ai_cost(Decimal("123")) == "$1.23 (123¢)"
    assert SkyBotWebEx._format_ai_cost(Decimal("0.00005")) == "<$0.000001 (<0.0001¢)"

    gateway = AIGateway("https://gateway.example.edu/v1/", "fake-credential")
    models = types.SimpleNamespace(status_code=200, headers={}, json=lambda: {"data": [{"id": "one"}, {"id": "two"}]})
    with patch("ai_gateway.requests.request", return_value=models) as http:
        try:
            gateway.ask("Question", "Guardrails", "Reference")
        except GatewayError as error:
            assert "AI_MODEL" in str(error)
        else:
            raise AssertionError("A key with multiple models needs an explicit model")
        assert http.call_count == 1
    gateway = AIGateway("https://gateway.example.edu/v1/", "fake-credential", "one")
    with patch("ai_gateway.requests.request", return_value=types.SimpleNamespace(status_code=401)) as http:
        try:
            gateway.ask("Question", "Guardrails", "Reference")
        except GatewayError as error:
            assert str(error) == "The AI gateway rejected the request (HTTP 401)."
        else:
            raise AssertionError("A gateway error must be reported safely")
        assert http.call_args.args == ("POST", "https://gateway.example.edu/v1/chat/completions")

    response = types.SimpleNamespace(status_code=200, headers={}, json=lambda: {
        "choices": [{"message": {"content": "Answer"}}],
        "usage": {"prompt_tokens": 300, "completion_tokens": 20},
    })
    with patch("ai_gateway.requests.request", return_value=response):
        assert gateway.ask("Question", "Guardrails", "Reference") == ("Answer", (300, 20, 320), None)
        response.headers["x-litellm-response-cost"] = "NaN"
        assert gateway.ask("Question", "Guardrails", "Reference")[2] is None
        response.headers["x-litellm-response-cost"] = "0"
        assert gateway.ask("Question", "Guardrails", "Reference")[2] == Decimal("0")

    info = {"spend": 1.234, "budget_duration": None}
    response.json = lambda: {"info": info}
    with patch("ai_gateway.requests.request", return_value=response) as http:
        assert gateway.cycle_budget_cents() == (None, None)
        assert http.call_args.args == ("GET", "https://gateway.example.edu/key/info")
        info.update(spend=0, budget_duration="7d")
        assert gateway.cycle_budget_cents() == (Decimal("0"), None)
        info["max_budget"] = 0
        assert gateway.cycle_budget_cents() == (Decimal("0"), Decimal("0"))


def test_obs_ai_dokuwiki_page_search():
    from pathlib import Path

    from wiki_pages import find_excerpts

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "pages"
        namespace = root / "observing"
        namespace.mkdir(parents=True)
        long_page = namespace / "setup.txt"
        long_page.write_text("A short introduction. " * 300 + "The meridian interlock protects the mount.",
                             encoding="utf-8")
        (namespace / "rules.txt").write_text("Always close the dome after the final shift.", encoding="utf-8")
        private = Path(tmp) / ".env"
        private.write_text("meridian=outside-page-tree", encoding="utf-8")
        (namespace / "leak.txt").symlink_to(private)
        (namespace / "draft.csv").write_text("The meridian draft isn't a wiki page.", encoding="utf-8")

        excerpts = find_excerpts(root, "How does the meridian interlock work?")
        assert {item["page"] for item in excerpts} == {"observing:setup"}
        assert any("meridian interlock protects the mount" in item["text"] for item in excerpts)
        excerpts = find_excerpts(root, "Summarize [[observing:rules]].")
        assert excerpts == [{"page": "observing:rules", "text": "Always close the dome after the final shift."}]
        assert find_excerpts(root, "[[observing:leak]]") == []
        assert find_excerpts(root, "[[observing:../../.env]]") == []


def test_shift_hours_table():
    import shifts

    D = real_dt.date
    # Handbook Table 2 (FY2025): every row, night start -> class and ES1 start
    handbook = [
        (D(2024, 6, 24), "9-10 hour night", "19:30"), (D(2024, 7, 22), "9-10 hour night", "19:30"),
        (D(2024, 8, 26), "11 hour night", "18:45"), (D(2024, 9, 23), "12 hour night", "18:00"),
        (D(2024, 10, 28), "13 hour night", "17:00"), (D(2024, 11, 25), "14-15 hour night", "16:00"),
        (D(2024, 12, 23), "14-15 hour night", "16:00"), (D(2025, 1, 27), "14-15 hour night", "16:00"),
        (D(2025, 2, 24), "13 hour night", "17:00"), (D(2025, 3, 24), "12 hour night", "18:00"),
        (D(2025, 4, 28), "11 hour night", "18:45"), (D(2025, 5, 26), "9-10 hour night", "19:30"),
    ]
    for night, label, es1 in handbook:
        assert shifts.class_for(night) == label, night
        assert f"{shifts.shift_windows(night)['ES1'][0]:%H:%M}" == es1, night

    # Changes take effect on the Monday closest to the anchor date, in every year
    assert shifts.closest_monday(D(2025, 8, 25)) == D(2025, 8, 25)  # Monday
    assert shifts.closest_monday(D(2025, 8, 26)) == D(2025, 8, 25)  # Tuesday -> back
    assert shifts.closest_monday(D(2025, 8, 28)) == D(2025, 8, 25)  # Thursday -> back
    assert shifts.closest_monday(D(2025, 8, 29)) == D(2025, 9, 1)   # Friday -> forward
    assert shifts.closest_monday(D(2025, 8, 31)) == D(2025, 9, 1)   # Sunday -> forward
    assert shifts.class_for(D(2025, 8, 24)) == "9-10 hour night"    # anchor is Tue 08-26; switch is Mon 08-25
    assert shifts.class_for(D(2025, 8, 25)) == "11 hour night"
    assert shifts.class_for(D(2026, 2, 22)) == "14-15 hour night"   # January/February belong to November's change
    assert shifts.class_for(D(2026, 2, 23)) == "13 hour night"
    assert shifts.class_for(D(2026, 1, 15)) == "14-15 hour night"

    # Every class tiles the night: ES1 -> (MS1) -> GS1 and ES2 -> (MS2) -> GS2 are back to back
    # and the grid ends within an hour of the stated end of night.
    for label, ((h, m), (eh, em), spec) in shifts.CLASSES.items():
        for chain in (("ES1", "MS1", "GS1"), ("ES2", "MS2", "GS2")):
            parts = [spec[n] for n in chain if n in spec]
            assert parts[0][0] == (0 if chain[0] == "ES1" else 1), label
            for (a_off, a_len), (b_off, _) in zip(parts, parts[1:]):
                assert a_off + a_len == b_off, (label, chain)
        end_grid = max(o + l for o, l in spec.values())
        night_len = ((eh * 60 + em) - (h * 60 + m)) % 1440 / 60
        assert 0 <= end_grid - night_len < 1, (label, end_grid, night_len)

    # Concrete examples
    winter, summer = D(2026, 12, 17), D(2026, 7, 10)
    assert shifts.has_midnight_shifts(winter) and not shifts.has_midnight_shifts(summer)
    assert shifts.describe(winter, "ES1") == "16:00-21:00" and shifts.describe(winter, "GS2") == "03:00-07:30"
    assert shifts.describe(summer, "ES1") == "19:30-01:30" and shifts.describe(summer, "GS2") == "02:30-06:00"
    assert shifts.describe(summer, "MS1") is None


def test_auto_midnight_shifts_and_hours():
    bot = make_bot(WED, clear=True)
    bot.client.mention_person = lambda e: f"@{e}"
    sched = [("ES1", "a@umbc.edu")] + [("X", "1")] * 5
    winter, summer = real_dt.date(2026, 12, 17), real_dt.date(2026, 7, 10)

    bot.ms_mode = "auto"
    msg, _ = bot._build_operator_message(sched, winter)
    assert msg.splitlines()[0] == "ES1 (16:00-21:00): @a@umbc.edu"
    assert [l.split(" ")[0] for l in msg.splitlines()] == ["ES1", "ES2", "MS1", "MS2", "GS1", "GS2"]
    assert "MS1" in bot._needed_shifts(sched, winter)
    msg, _ = bot._build_operator_message(sched, summer)
    assert [l.split(" ")[0] for l in msg.splitlines()] == ["ES1", "ES2", "GS1", "GS2"]
    assert "MS1" not in bot._needed_shifts(sched, summer)

    # Manual overrides win; auto restores the default
    bot._write_config = lambda: None
    bot.admins = ["me@umbc.edu"]
    bot.handle_message("R", "disable ms", "me@umbc.edu")
    assert bot.ms_mode == "off" and not bot._ms_active(winter)
    bot.handle_message("R", "enable ms", "me@umbc.edu")
    assert bot.ms_mode == "on" and bot._ms_active(summer)
    msg, _ = bot._build_operator_message(sched, summer)
    assert "MS1: Operator needed" in msg, "forced-on MS shifts with no hours for that night show the bare name"
    bot.handle_message("R", "auto ms", "me@umbc.edu")
    assert bot.ms_mode == "auto" and bot._ms_active(winter) and not bot._ms_active(summer)


def test_roster_command():
    bot = make_bot(WED, clear=True)
    bot.admins = ["Zed@umbc.edu", "amy@umbc.edu", "zed@umbc.edu"]
    bot.operators_path = os.path.join(tempfile.mkdtemp(), "operators.csv")
    with open(bot.operators_path, "w") as f:
        f.write("solson1,solson1@umbc.edu\nbroslin1,broslin1@umbc.edu\n\n")
    bot.handle_message("R", "operators", "anyone@umbc.edu")
    text = bot.client.sent[-1][1]
    assert "at least one Intermediate or Expert" in text
    assert "Admins" not in text
    assert "**Beginner** (2)\nbroslin1, solson1" in text, text
    assert "**Trainee** (0)\nnone" in text, text
    assert "@" not in text, "usernames only, no emails"

    bot.admins = []
    bot.operators_path = "/nonexistent/operators.csv"
    bot.handle_message("R", "operators", "anyone@umbc.edu")
    assert "(0)\nnone" in bot.client.sent[-1][1]


def _changes(bot):
    import csv
    with open(bot.changes_path, newline="") as f:
        return list(csv.DictReader(f))


def test_drop_logs_and_emails():
    bot = _trade_bot()
    bot.shift_trading_space_id = "TRADE"
    bot.admins = ["mod@umbc.edu", "other-mod@umbc.edu"]
    bot.client.mention_person = lambda e: f"@{e}"

    # A stranger can't drop someone else's shift; an open shift can't be dropped
    bot.handle_message("ROOM", "drop 2026-07-08 ES1", "stranger@umbc.edu")
    bot.handle_message("ROOM", "drop 2026-07-08 ES2", "op1@umbc.edu")
    texts = [t for room, t in bot.client.sent]
    assert any("not scheduled" in t for t in texts) and any("already open" in t for t in texts)
    assert bot._schedule_for(WED)[0][1] == "op1@umbc.edu" and not bot.client.dms

    # The owner drops: shift opens, coverage is requested in the session space and Shift Trading
    bot.client.sent.clear()
    bot.handle_message("ROOM", "drop 2026-07-08 es1", "op1@umbc.edu")
    assert bot._schedule_for(WED)[0][1] == "1"
    assert ("remove", "SPACE1", "op1@umbc.edu") in bot.client.members
    in_space = [t for room, t in bot.client.sent if room == "SPACE1"]
    assert any("Coverage needed" in t and "claim 2026-07-08 ES1" in t for t in in_space)
    assert any("Coverage needed" in t and "claim 2026-07-08 ES1" in t for room, t in bot.client.sent if room == "TRADE")
    assert any("given up ES1" in t for room, t in bot.client.sent if room == "ROOM")
    assert any("Operator needed" in t for t in in_space if "Updated schedule" in t)

    # Logged to the CSV and DM'd to every admin
    row = _changes(bot)[-1]
    assert (row["when"], row["shift"], row["action"], row["old_operator"], row["new_operator"], row["by"]) == \
        ("2026-07-08", "ES1", "drop", "op1@umbc.edu", "", "op1@umbc.edu")
    assert [e for e, _ in bot.client.dms] == ["mod@umbc.edu", "other-mod@umbc.edu"]
    text = bot.client.dms[0][1]
    assert "Coverage needed" in text and "ES1" in text and "2026-07-08" in text and "op1@umbc.edu" in text

    # Tonight's shift log reflects the open shift
    assert next(r for r in _log_rows(bot) if r["shift"] == "ES1")["outcome"] == "unfilled"

    # Claim and trade are logged and DM'd too; an admin can drop anyone's shift, and the
    # admin who made the change is not DM'd about it
    bot.client.dms.clear()
    bot.handle_message("ROOM", "claim 2026-07-08 ES1", "new@umbc.edu")
    bot.handle_message("ROOM", "trade 2026-07-08 ES1 x@umbc.edu", "new@umbc.edu")
    bot.handle_message("ROOM", "drop 2026-07-08 ES1", "mod@umbc.edu")
    assert [r["action"] for r in _changes(bot)] == ["drop", "claim", "trade", "drop"]
    assert [e for e, _ in bot.client.dms] == [
        "mod@umbc.edu", "other-mod@umbc.edu",   # claim by new@
        "mod@umbc.edu", "other-mod@umbc.edu",   # trade by new@
        "other-mod@umbc.edu",                   # drop by mod@ (not sent to mod@)
    ]
    assert "Shift claim" in bot.client.dms[0][1] and "Shift trade" in bot.client.dms[2][1]
    assert _changes(bot)[-1]["old_operator"] == "x@umbc.edu" and _changes(bot)[-1]["by"] == "mod@umbc.edu"


def test_weekly_schedule_change_is_logged():
    bot = make_bot(WED, clear=True)
    webex_main.save_roster(bot.operators_path, [("old", "intermediate"), ("new", "beginner")])
    bot.admins = ["a@umbc.edu"]
    week = [[["ES1", "old@umbc.edu"]] + [["X", "1"]] * 5 for _ in range(7)]

    def change(cmd):
        week[0][1] = ["new", "new@umbc.edu"]  # Monday ES2 gets assigned
        return "Shift successfully set"

    bot.sr = types.SimpleNamespace(schedule=week, changeSchedule=change)
    bot._cmd_schedule("ROOM", "schedule mon ES2 new", "me@umbc.edu")
    row = _changes(bot)[-1]
    assert (row["when"], row["shift"], row["action"], row["old_operator"], row["new_operator"]) == \
        ("every Mon (cycle 2026-06-22)", "ES2", "schedule", "", "new@umbc.edu")
    assert bot.client.dms[-1][0] == "a@umbc.edu" and "every Mon" in bot.client.dms[-1][1]

    # A command that changes nothing logs nothing
    n = len(_changes(bot))
    bot.sr.changeSchedule = lambda cmd: "Operator UMBC ID does not exist"
    bot._cmd_schedule("ROOM", "schedule mon ES2 nobody", "me@umbc.edu")
    assert len(_changes(bot)) == n


def test_no_holding_both_shifts_of_a_pair():
    bot = _trade_bot()  # ES1 = op1@umbc.edu; everything else open; mod@umbc.edu is an admin
    holder = lambda i: bot._schedule_for(WED)[i][1]

    # The holder of ES1 can't also take ES2
    bot.handle_message("ROOM", "claim 2026-07-08 ES2", "op1@umbc.edu")
    assert holder(1) == "1" and "already have ES1" in bot.client.sent[-1][1]

    # One person can take GS1 but not GS2; someone else can take GS2
    bot.handle_message("ROOM", "claim 2026-07-08 GS1", "new@umbc.edu")
    assert holder(4) == "new@umbc.edu"
    bot.handle_message("ROOM", "claim 2026-07-08 GS2", "new@umbc.edu")
    assert holder(5) == "1" and "already have GS1" in bot.client.sent[-1][1]
    bot.handle_message("ROOM", "claim 2026-07-08 GS2", "other@umbc.edu")
    assert holder(5) == "other@umbc.edu"

    # Shifts from different pairs are fine (ES2 after GS1)
    bot.handle_message("ROOM", "claim 2026-07-08 ES2", "new@umbc.edu")
    assert holder(1) == "new@umbc.edu"

    # A trade can't hand someone the partner of a shift they hold, even from an admin
    bot.handle_message("ROOM", "trade 2026-07-08 GS2 new@umbc.edu", "mod@umbc.edu")
    assert holder(5) == "other@umbc.edu" and "already has GS1" in bot.client.sent[-1][1]

    # Refusals aren't logged as changes
    assert [r["shift"] for r in _changes(bot)] == ["GS1", "GS2", "ES2"]


def test_weekly_schedule_pair_check():
    bot = make_bot(WED, clear=True)
    webex_main.save_roster(bot.operators_path, [("a", "expert"), ("b", "beginner"), ("z", "trainee")])
    week = [[["z", "z@umbc.edu"]] + [["X", "1"]] * 5 for _ in range(7)]
    week[0][0] = ["a", "a@umbc.edu"]  # only Monday ES1 belongs to "a"
    applied = []

    def change(cmd):
        applied.append(cmd)
        return "Shift successfully set"

    bot.sr = types.SimpleNamespace(schedule=week, changeSchedule=change)
    run = lambda cmd: bot._cmd_schedule("ROOM", cmd, "me@umbc.edu")

    # Monday ES1 is held by "a": "a" can't also take Monday ES2 (any spelling/case)
    for cmd in ("schedule mon ES2 a", "schedule Monday es2 A"):
        run(cmd)
        assert "already has ES1 on Mondays" in bot.client.sent[-1][1], cmd
    assert applied == []

    # Allowed: someone else, a different day, a different pair, and unparseable input is
    # passed through for the schedule editor to reject
    for cmd in ("schedule mon ES2 b", "schedule tue ES2 a", "schedule mon GS1 a", "schedule mon XX a"):
        run(cmd)
    assert applied == ["skybot schedule mon ES2 b", "skybot schedule tue ES2 a", "skybot schedule mon GS1 a",
                       "skybot schedule mon XX a"]


def test_config_created_on_first_run():
    real_dir = webex_main.WEBEX_DIR
    webex_main.WEBEX_DIR = tempfile.mkdtemp()
    os.makedirs(os.path.join(webex_main.WEBEX_DIR, "data"))
    try:
        bot = SkyBotWebEx.__new__(SkyBotWebEx)
        bot.ms_mode = "auto"
        bot._read_config()  # no file yet -> created with the default
        path = os.path.join(webex_main.WEBEX_DIR, "data", "config.csv")
        assert open(path).read() == "midnight_shifts_mode,auto\n"

        bot.ms_mode = "on"
        bot._write_config()
        again = SkyBotWebEx.__new__(SkyBotWebEx)
        again.ms_mode = "auto"
        again._read_config()
        assert again.ms_mode == "on"
    finally:
        webex_main.WEBEX_DIR = real_dir


def test_issue_reporting():
    """Exercise threaded intake through the dispatcher, with offline Webex, AI and RT."""
    from pathlib import Path
    import requests
    from issue_reports import IssueReports
    from uuid import NAMESPACE_URL, uuid5
    from webex_client import normalize_room_id, WebExClient
    import base64

    FakeDate._today = WED
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "data").mkdir()
        (Path(tmp) / "genai").mkdir()
        (Path(tmp) / "genai" / "guardrails.md").write_text("Use clear language.")
        env = {"OBS_AI_SPACE": "", "RT_TOKEN": "rt-secret", "WEBHOOK_URL": "https://obs.example.edu/webhook",
               "GATEWAY": "https://gateway.example.edu", "APIKEY": "ai-secret", "AI_MODEL": "model"}
        with patch.object(webex_main, "WEBEX_DIR", tmp), patch.dict(os.environ, env), \
                patch.object(webex_main, "WebExClient", return_value=FakeClient()):
            bot = SkyBotWebEx()
            guardrails = bot._guardrails()
        bot._guardrails = lambda: guardrails
        assert bot.ai_gateway is not None
        gateway, rt = bot.ai_gateway, bot.issues.rt
        def restart():
            bot.issues = IssueReports(Path(tmp) / "data" / "issue_reports", bot.client, gateway, rt)
        restart()
        send = bot.client.send_message = Mock(return_value="bot-reply")

        room_uuid = str(uuid5(NAMESPACE_URL, "observatory/test/space"))
        room_id = normalize_room_id(room_uuid)
        room_title = "Crew Lounge"
        reader = WebExClient.__new__(WebExClient)
        reader.api = Mock()
        reader.api.rooms.get.side_effect = lambda room: types.SimpleNamespace(title=room_title)
        bot.client.space_title = reader.space_title

        def msg_id(label):
            uuid = uuid5(NAMESPACE_URL, "observatory/test/" + label)
            return base64.urlsafe_b64encode(f"ciscospark://us/MESSAGE/{uuid}".encode()).decode().rstrip("=")

        def inbound(mid, text, parent=None, who="observer@umbc.edu", explicit=True):
            key = msg_id(mid)
            prefix = "skyBot issue " if explicit else "skyBot "
            bot.handle_message(room_id, prefix + text, who, msg_id(parent) if parent else None, key)

        def model_reply(summary, question, session=False):
            content = json.dumps({"subject": "Dome shutter stalled during closing at the observatory", "summary": summary, "question": question,
                                  "session_related": session})
            return {"choices": [{"message": {"content": content}}]}, {}

        first = model_reply("The dome shutter stalled.", "Which dome was affected?")
        ready = model_reply("The west dome shutter stalled during closing.", "")
        response = Mock(status_code=201)
        response.json.return_value = {"id": "12345", "type": "ticket"}
        with patch.object(gateway, "_request", side_effect=[first, ready]) as ai, \
                patch("issue_reports.requests.post", return_value=response) as post:
            room_title = "Obs Ses 2026-12-31"
            root = msg_id("root")
            inbound("bare", "", "root")
            assert "followed by a description" in send.call_args.args[1]
            ai.assert_not_called()
            send.reset_mock()
            pages = Path(tmp) / "pages"
            pages.mkdir()
            (pages / "shutter.txt").write_text("The shutter has a west limit switch.")
            with patch("issue_reports.PAGES_ROOT", pages):
                inbound("M1", "The dome shutter stalled. RT_TOKEN=rt-secret", "root")
            prompt = ai.call_args.args[2]["messages"][-1]["content"]
            assert "The dome shutter stalled." in prompt and "west limit switch" in prompt
            assert send.call_args.kwargs["parent_id"] == root
            assert "Which dome" in send.call_args.args[1]
            post.assert_not_called()
            inbound("M1", "The dome shutter stalled. RT_TOKEN=rt-secret", "root")
            assert ai.call_count == 1 and send.call_count == 1
            inbound("X", "submit", "root", "other@umbc.edu")
            post.assert_not_called()
            saved = next(bot.issues.directory.glob("*.json"))
            before_help = saved.read_bytes()
            inbound("help", "help issue", "root", explicit=False)
            assert "Open Mirrors" in send.call_args.args[1] and send.call_args.kwargs["parent_id"] == root
            assert saved.read_bytes() == before_help and ai.call_count == 1
            post.assert_not_called()
            restart()
            inbound("M2", "West dome, while closing.\n<no sound> & no motion.", "root", explicit=False)
            context = ai.call_args.args[2]["messages"][-1]["content"]
            assert "The dome shutter stalled." in context and "Which dome" in context and "no motion" in context
            post.assert_not_called()
            inbound("M3", "submit", "root")
            post.assert_called_once()
            payload = post.call_args.kwargs["json"]
            assert payload["Queue"] == "CSST-Observatory"
            body = payload["Content"]
            from bs4 import BeautifulSoup
            html = BeautifulSoup(body, "html.parser")
            assert payload["ContentType"] == "text/html" and payload["Subject"] == "Dome shutter stalled during closing"
            assert "Reported by: observer@umbc.edu" in html.get_text()
            assert "rt-secret" not in body and not html.find("no")
            transcript = [part.get_text() for part in html.find_all("pre")]
            assert transcript[1:] == ["skyBot issue The dome shutter stalled. RT_TOKEN=[redacted]",
                                      "skyBot West dome, while closing.\n<no sound> & no motion."]
            link = "https://obs.example.edu/webhook?space=" + room_uuid
            original = link + "&message=" + str(uuid5(NAMESPACE_URL, "observatory/test/M1"))
            assert [tag["href"] for tag in html.find_all("a")] == [link, original]
            assert payload["RefersTo"] == original
            import webhook_server
            from urllib.parse import urlsplit
            http = webhook_server.app.test_client()
            for url in (link, original):
                parsed = urlsplit(url)
                result = http.get(parsed.path + "?" + parsed.query)
                assert result.status_code == 302
                assert result.headers["Location"] == "webexteams://im?" + parsed.query
            assert http.get("/webhook?space=hello").status_code == 400
            assert http.get("/webhook?space=" + room_uuid + "&message=invalid").status_code == 400
            reader.api.messages.get.assert_not_called()
            assert post.call_args.kwargs["allow_redirects"] is False
            assert "rt-secret" not in str(ai.call_args_list)
            assert "rt-secret" not in next(bot.issues.directory.glob("*.json")).read_text()
            assert send.call_args.kwargs["parent_id"] == root
            card = send.call_args.kwargs["attachments"][0]["content"]
            assert "RT #12345" in card["body"][0]["text"] and "west dome" in card["body"][1]["text"]
            assert card["actions"][0]["url"].endswith("?id=12345")
            restart()
            inbound("M3", "submit", "root")
            inbound("M4", "submit", "root")
            post.assert_called_once()
            room_title = "Crew Lounge"

        # If RT accepted the ticket but its response was lost, reconcile by thread reference.
        with patch.object(gateway, "_request", return_value=ready), \
                patch("issue_reports.requests.post", side_effect=requests.Timeout) as post, \
                patch("issue_reports.requests.get") as search:
            inbound("R1", "Dome shutter stalled")
            post.assert_not_called()
            inbound("R2", "submit", "R1")
            assert "did not confirm" in send.call_args.args[1]
            restart()
            search.return_value.status_code = 200
            search.return_value.json.return_value = {"items": []}
            inbound("R3", "submit", "R1")
            assert "If no ticket exists" in send.call_args.args[1]
            search.return_value.json.return_value = {"items": [{"id": "456"}]}
            inbound("R4", "submit", "R1")
            assert "RT #456" in send.call_args.args[1]
            post.assert_called_once()
            lookup = search.call_args.kwargs["params"]["query"]
            recovered_uuid = str(uuid5(NAMESPACE_URL, "observatory/test/R1"))
            assert f"RefersTo = '{link}&message={recovered_uuid}'" in lookup
            assert f"RefersTo = 'https://web.webex.com/spaces/{room_uuid}?activityId={recovered_uuid}'" in lookup
            assert "SkyBot-" in lookup

        # A Webex error after filing can retry the receipt without a second RT write.
        with patch.object(gateway, "_request", return_value=ready), \
                patch("issue_reports.requests.post", return_value=response) as post:
            inbound("C1", "A detailed issue")
            send.side_effect = [RuntimeError("Webex unavailable"), "error-reply"]
            inbound("C2", "submit", "C1")
            send.side_effect = None
            restart()
            inbound("C3", "submit", "C1")
            assert send.call_args.kwargs["parent_id"] == msg_id("C1") and "RT #12345" in send.call_args.args[1]
            post.assert_called_once()
            inbound("D1", "A separate issue")
            inbound("D2", "cancel", "D1")
            assert not bot.issues.accepts_update(room_id, msg_id("D1"), "observer@umbc.edu")
            inbound("D3", "submit", "D1")
            post.assert_called_once()


        # A session reported from another space needs the correct session link before submission.
        session_uuid = str(uuid5(NAMESPACE_URL, "observatory/test/other-session"))
        bot.client.staff_session_spaces = Mock(return_value={normalize_room_id(session_uuid): "Obs Ses 2026-12-30"})
        with patch.object(gateway, "_request", return_value=model_reply("A session issue.", "", True)), \
                patch("issue_reports.requests.post", return_value=response) as post:
            inbound("S1", "This happened during an observing session.")
            inbound("S2", "submit", "S1")
            post.assert_not_called()
            assert "Which observing session" in send.call_args.args[1]
            inbound("S3", "Obs Ses 2026-12-30", "S1")
            post.assert_not_called()
            inbound("S4", "submit", "S1")
            body = post.call_args.kwargs["json"]["Content"]
            assert f'href="https://obs.example.edu/webhook?space={session_uuid}">Open observing session' in body
            assert f'href="https://obs.example.edu/webhook?space={room_uuid}">Crew Lounge' in body

        # Ordinary posts, including ones in the old reporting space, must never start intake.
        with patch.object(bot.issues, "handle") as intake:
            bot.handle_message(room_id, "skyBot ping", "observer@umbc.edu", None, msg_id("ping"))
            intake.assert_not_called()


def test_webhook_routes_messages_to_the_bot():
    import webhook_server

    handled = []
    message = types.SimpleNamespace(text="skyBot ping", parentId="PARENT", roomId="ROOM",
                                    personEmail="a@umbc.edu", personId="USER")
    client = types.SimpleNamespace(
        is_from_bot=lambda person_id: person_id == "BOT",
        get_message=lambda message_id: message if message_id == "MSG1" else None,
    )
    bot = types.SimpleNamespace(client=client, handle_message=lambda **kw: handled.append(kw))
    event = lambda **data: {"resource": "messages", "event": "created", "data": data}

    class SyncThread:  # run the background command inline so the test can check it
        def __init__(self, target, kwargs, daemon):
            self.target, self.kwargs = target, kwargs

        def start(self):
            self.target(**self.kwargs)

    with patch.object(webhook_server.threading, "Thread", SyncThread), \
            patch.object(webhook_server, "_bot"), patch.object(webhook_server, "_webhook_secret"):
        secret = "test-signing-secret"
        webhook_server.set_bot(bot, secret)
        http = webhook_server.app.test_client()

        def post(payload):
            body = json.dumps(payload).encode()
            signature = hmac.new(secret.encode(), body, 'sha1').hexdigest()
            return http.post("/webhook", data=body, content_type="application/json",
                             headers={"X-Spark-Signature": signature})

        payload = event(id="MSG1", roomId="OTHER", personId="USER", personEmail="proutyr1@umbc.edu")
        assert http.post("/webhook", json=payload).status_code == 401
        assert http.post("/webhook", json=payload, headers={"X-Spark-Signature": "0" * 40}).status_code == 401
        assert handled == []

        r = post(payload)
        assert r.status_code == 200 and r.get_json()["status"] == "ok"
        assert handled == [dict(room_id="ROOM", message_id="MSG1", message_text="skyBot ping", person_email="a@umbc.edu", parent_id="PARENT")]

        # The bot's own messages and non-message events are ignored
        post(event(id="MSG1", personId="BOT"))
        message.roomType, message.mentionedPeople = "group", []
        client.bot_id = "BOT"
        before = len(handled)
        post(event(id="MSG1"))
        assert len(handled) == before
        message.mentionedPeople = ["BOT"]
        message.personId = "BOT"
        post(event(id="MSG1"))
        post({"resource": "rooms", "event": "created", "data": {}})
        assert len(handled) == 1
        assert http.get("/health").get_json()["bot_connected"] is True


def test_events_commands_and_timesheets_reminder():
    import json
    from urllib.parse import parse_qs, urlparse

    D = real_dt.date
    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu"]
    bot.events = EventsManager(bot.client, "EVENTS")
    say = lambda text, who="mod@umbc.edu": bot.handle_message("R", text, who)
    cards = lambda: [att[0]["content"] for room, att in bot.client.cards if room == "EVENTS"]
    facts = lambda card: {f["title"]: f["value"] for f in card["body"][1]["facts"]}
    posted = lambda: [t for room, t in bot.client.sent if room == "EVENTS"]

    # add: an Adaptive Card with an Add to Google Calendar button, plus plain-text fallback
    say("skyBot Event Add 2026-09-15 18:00-20:00 Open House")  # titles keep their capitalization
    card = cards()[-1]
    assert bot.client.cards[-1][1][0]["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert card["type"] == "AdaptiveCard" and card["version"] == "1.3" and card["body"][0]["text"] == "Open House"
    assert facts(card) == {"When": "Tue Sep 15, 2026 · 6:00 PM – 8:00 PM", "Where": "UMBC Observatory"}
    assert posted()[-1] == "📅 Open House - Tue Sep 15, 2026 · 6:00 PM – 8:00 PM"
    (action,) = card["actions"]
    assert action["type"] == "Action.OpenUrl" and action["title"] == "Add to Google Calendar"
    url = urlparse(action["url"])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert (url.scheme, url.netloc, url.path) == ("https", "calendar.google.com", "/calendar/render")
    assert query == {"action": "TEMPLATE", "text": "Open House", "dates": "20260915T180000/20260915T200000",
                     "ctz": "America/New_York", "location": "UMBC Observatory"}
    json.dumps(card)  # the card must be serializable as is
    assert bot.client.sent[-1] == ("R", "Added 'Open House' on 2026-09-15 to the Events space.")

    # a single start time means a one-hour event; cancel posts a cancellation card with no button
    say("event add 2026-09-16 19:30 Tour")
    assert facts(cards()[-1])["When"] == "Wed Sep 16, 2026 · 7:30 PM – 8:30 PM"
    say("event cancel 2026-09-16 19:30 Tour")
    card = cards()[-1]
    assert card["body"][0]["text"] == "CANCELLED: Tour" and card["body"][0]["color"] == "Attention"
    assert "actions" not in card and posted()[-1].startswith("CANCELLED: Tour")
    assert bot.client.sent[-1][1] == "Cancelled 'Tour' on 2026-09-16 in the Events space."

    # bad input gets the usage text and posts nothing; non-admins are refused
    n = len(cards())
    say("event add tomorrow 18:00 Party")
    say("event")
    assert sum("Usage: event add|cancel" in t for room, t in bot.client.sent) == 2 and len(cards()) == n
    say("event add 2026-09-15 18:00 Party", who="stranger@umbc.edu")
    assert len(cards()) == n and "do not have permission" in bot.client.sent[-1][1]

    # with no Events space configured the command still confirms, without posting a card
    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu"]
    bot.events = EventsManager(bot.client, None)
    bot.handle_message("R", "event add 2026-09-15 18:00 Open House", "mod@umbc.edu")
    assert [room for room, t in bot.client.sent] == ["R"] and bot.client.cards == []

    # Timesheets reminder: due every other Monday from the 2026-08-24 anchor, nothing otherwise
    for day, due in [(D(2026, 8, 24), True), (D(2026, 8, 31), False), (D(2026, 9, 7), True),
                     (D(2026, 9, 8), False)]:  # last one is a Tuesday
        bot = make_bot(day, clear=True)
        bot.events = EventsManager(bot.client, "EVENTS")
        bot.timesheets_reminder()
        assert bool(cards()) == due, day
        if due:
            card = cards()[0]
            assert card["body"][0]["text"] == "TIMESHEETS DUE" and "8:00 AM" in facts(card)["When"]
            assert "Where" not in facts(card) and "location" not in card["actions"][0]["url"]


def test_google_calendar_link_encoding():
    from urllib.parse import parse_qs, urlparse
    from events_manager import google_calendar_link

    start = real_dt.datetime(2026, 12, 5, 9, 0)
    url = google_calendar_link("Q&A: Stars #1", start, start + real_dt.timedelta(hours=2),
                               location="Room 101, ILSB", description="Bring a coat & snacks")
    query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert query["text"] == "Q&A: Stars #1" and query["location"] == "Room 101, ILSB"
    assert query["details"] == "Bring a coat & snacks" and query["dates"] == "20261205T090000/20261205T110000"
    assert " " not in url and "#" not in url


def test_link_session_keeps_space_id_case():
    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu"]
    space = "Y2lzY29zcGFyazovL3VzL1JPT00vNjE2YTQyZTAtZmE2OS0xMWYxLWE2Y2U"  # WebEx IDs are case-sensitive
    bot.handle_message("R", f"link session 2026-07-08 {space}", "mod@umbc.edu")
    assert bot.state.get_session_for_day(1)["parent_id"] == space


def test_failed_command_tells_the_sender():
    import contextlib
    import io

    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu"]
    bot.events = EventsManager(bot.client, "EVENTS")
    real_send = bot.client.send_message

    def send(room_id, text, *args, **kwargs):
        if room_id == "EVENTS":  # the Events space refuses the card, like WebEx does for a team space
            raise RuntimeError('[400] Bad Request - must join the team conversation [Tracking ID: ROUTERGW_1234]')
        return real_send(room_id, text, *args, **kwargs)

    bot.client.send_message = send
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            bot.handle_message("R", "event add 2026-12-24 18:00 Santa", "mod@umbc.edu", parent_id="P")
        raise AssertionError("the error should still reach the log handler")
    except RuntimeError:
        pass
    room, text = bot.client.sent[-1]
    assert room == "R" and text.startswith("Sorry, `event add 2026-12-24 18:00 santa` ran into an error:")
    assert "must join the team conversation" in text and "Tracking ID" not in text
    assert "service log" in text
    assert "FAILED" in out.getvalue() and "delivered" not in out.getvalue()

    # If even the error reply can't be sent, the original error still propagates
    bot.client.send_message = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
    try:
        bot.handle_message("R", "event add 2026-12-24 18:00 Santa", "mod@umbc.edu")
        raise AssertionError("expected an error")
    except RuntimeError as e:
        assert "down" in str(e)


def _schedule_text(assign=None):
    """A schedule file: {(weekday, shift index): 'user,email'}; everything else open."""
    assign = assign or {}
    lines = []
    for d, name in enumerate(["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]):
        lines.append(name)
        lines += [assign.get((d, i), "1,1") for i in range(6)]
    return "\n".join(lines) + "\n"


def _cycle_bot(tmp, today=WED):
    """A bot using the real per-cycle schedule files in `tmp`."""
    bot = make_bot(today, clear=True)
    del bot._reader_for
    bot.schedules_dir = os.path.join(tmp, "schedules")
    bot.legacy_schedule_path = os.path.join(tmp, "schedule.csv")
    bot.operators_path = os.path.join(tmp, "operators.csv")
    bot.readers = {}
    bot.admins = ["mod@umbc.edu"]
    return bot


def test_operator_commands_and_training_pairs():
    with tempfile.TemporaryDirectory() as tmp:
        bot = _cycle_bot(tmp)
        with open(bot.operators_path, "w") as f:
            f.write("legacy,expert\n")
        bot.state.set_session_for_day(1, parent_id="SPACE1")
        bot.state.set_session_for_day(2, parent_id="SPACE2")

        def run(command, sender="mod@umbc.edu"):
            bot.handle_message("R", command, sender)
            return bot.client.sent[-1][1]

        assert "permission" in run("operator add a", "legacy@umbc.edu")
        assert "permission" in run("operator level legacy training", "legacy@umbc.edu")
        assert "operator add USERNAME`" in run("operator add a expert")
        assert "trainee|beginner|intermediate|expert" in run("operator level a unknown")
        assert "a@umbc.edu" not in bot._operator_levels()
        assert "valid UMBC username" in run("operator add a@other.edu")
        assert "not on the roster" in run("operator level a training")

        # Load the operator list through an existing cycle before adding anyone.
        assert "successfully" in run("schedule wed ES1 legacy")
        assert "Operator · Trainee" in run("operator add A@UMBC.EDU")
        assert "Operator · Trainee" in run("operator add b")
        assert "Operator · Trainee" in run("operator add c")
        assert "Operator · Intermediate" in run("operator level C@UMBC.EDU intermediate")
        assert "already on the roster" in run("operator add a")
        roster = run("operators", "student@umbc.edu")
        assert "**Intermediate** (1)\nc" in roster
        assert "**Trainee** (2)\na, b" in roster and "@" not in roster

        # A cycle's weekly assignments reject two trainees and accept a trained partner.
        assert "successfully" in run("schedule next mon ES1 A@UMBC.EDU")
        assert "Intermediate or Expert" in run("schedule next mon ES2 B@UMBC.EDU")
        assert "successfully" in run("schedule next mon ES2 c")
        assert "2026-07-20" in run("operator level c training")

        # An override can create a conflict with a proposed weekly edit or level change.
        run("claim 2026-07-08 ES2", "a@umbc.edu")
        assert bot._schedule_for(WED)[1][1] == "a@umbc.edu"
        assert "2026-07-08" in run("operator level legacy training")
        assert "2026-07-08" in run("schedule wed ES1 b")
        assert "Intermediate or Expert" in run("trade 2026-07-08 ES1 b")
        assert "successfully" in run("schedule thu GS1 a")
        assert "Intermediate or Expert" in run("claim 2026-07-09 GS2", "b@umbc.edu")
        run("claim 2026-07-09 ES1", "b@umbc.edu")  # A different pair is allowed
        assert bot._schedule_for(THU)[0][1] == "b@umbc.edu"
        assert bot._schedule_for(WED)[0][1] == "legacy@umbc.edu"
        assert bot._schedule_for(THU)[5][1] == "1"

        # A one-night drop opens the partner slot even if the weekly holder is a trainee.
        run("drop 2026-07-09 GS1", "a@umbc.edu")
        run("claim 2026-07-09 GS2", "b@umbc.edu")
        assert bot._schedule_for(THU)[5][1] == "b@umbc.edu"

        assert "Operator · Beginner" in run("operator level b beginner")
        assert "Intermediate or Expert" in run("schedule next mon ES2 B@UMBC.EDU")
        assert "Operator · Expert" in run("operator level b expert")
        assert "successfully" in run("schedule next mon ES2 B@UMBC.EDU")
        assert "2026-07-20" in run("operator level b training")
        bot = _cycle_bot(tmp)
        roster = run("operators", "student@umbc.edu")
        assert "**Expert** (2)\nb, legacy" in roster
        assert "**Trainee** (1)\na" in roster
        with open(bot.operators_path) as f:
            assert f.read().splitlines() == ["a,trainee", "b,expert", "c,intermediate", "legacy,expert"]


def test_beginner_shift_pairs():
    with tempfile.TemporaryDirectory() as tmp:
        bot = _cycle_bot(tmp)
        with open(bot.operators_path, "w") as f:
            f.write("first,trained\nsecond,beginner\nsenior,intermediate\nlearner,trainee\n")
        bot.state.set_session_for_day(1, parent_id="SPACE1")
        def run(cmd, sender="mod@umbc.edu"):
            bot.handle_message("ROOM", cmd, sender)
            return bot.client.sent[-1][1]

        run("claim 2026-07-08 GS2", "first@umbc.edu")
        assert bot._schedule_for(WED)[5][1] == "first@umbc.edu"
        assert "Intermediate or Expert" in run("claim 2026-07-08 GS1", "second@umbc.edu")
        assert "Intermediate or Expert" in run("trade 2026-07-08 GS1 second@umbc.edu")
        assert "Intermediate or Expert" in run("schedule wed GS1 second")
        assert bot._schedule_for(WED)[4][1] == "1"
        run("claim 2026-07-08 ES1", "second@umbc.edu")
        assert bot._schedule_for(WED)[0][1] == "second@umbc.edu"
        assert "Intermediate or Expert" in run("schedule wed ES2 first")
        assert "successfully" in run("schedule wed ES2 senior")
        assert "Intermediate or Expert" in run("operator level senior beginner")
        assert bot._operator_levels()["senior@umbc.edu"] == "intermediate"
        assert "Intermediate or Expert" in run("claim 2026-07-08 GS1", "learner@umbc.edu")
        assert "Intermediate or Expert" in run("claim 2026-07-08 GS1", "mod@umbc.edu")
        assert bot._schedule_for(WED)[4][1] == "1"
        run("claim 2026-07-08 GS1", "senior@umbc.edu")
        assert bot._schedule_for(WED)[4][1] == "senior@umbc.edu"
        run("drop 2026-07-08 GS2", "first@umbc.edu")
        run("claim 2026-07-08 GS2", "second@umbc.edu")
        assert bot._schedule_for(WED)[5][1] == "second@umbc.edu"


def test_operator_experience_and_mentions():
    from webex_client import WebExClient
    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu"]
    bot.shift_calling_space_id = "CALL"
    def run(cmd, sender="mod@umbc.edu", room="DM"):
        bot.handle_message(room, cmd, sender, parent_id="origin-thread")
        return bot.client.sent[-1][1]

    for level in ("Training", "Beginner", "Intermediate", "Expert"):
        assert "Operator · Trainee" in run(f"operator add {level[0]}")
        if level != "Training":
            assert f"Operator · {level}" in run(f"operator level {level[0]} {level}")
    assert "Operator · Trainee" in run("operator level i trainee")
    assert "Use `operator add" in run("operator level i trained")
    assert "Operator · Expert" in run("operator level i EXPERT")
    assert "**Expert** (2)\ne, i" in run("operators")
    assert "**Intermediate** (0)" in run("operators")
    assert "already on the roster" in run("operator add i")
    assert bot._operator_levels()["i@umbc.edu"] == "expert"

    webex = WebExClient.__new__(WebExClient)
    webex.api = Mock()
    def member(email, room="CALL"):
        return types.SimpleNamespace(personEmail=email, roomId=room)
    webex.api.memberships.list.return_value = [member("E@umbc.edu"), member("i@umbc.edu"),
                                              member("T@umbc.edu"), member("extra@umbc.edu"),
                                              member("b@umbc.edu", "OTHER")]
    bot.client.space_member_emails = webex.space_member_emails
    bot.client.mention_person = webex.mention_person
    bot.client.send_message = Mock(return_value="posted")
    def ping(cmd, sender="mod@umbc.edu", room="DM"):
        bot.client.send_message.reset_mock()
        bot.handle_message(room, cmd, sender, parent_id="origin-thread")
        return bot.client.send_message.call_args_list

    assert "permission" in ping("@operators test", "t@umbc.edu")[0].args[1]
    assert "Use" in ping("@operators")[0].args[1]
    webex.api.memberships.list.assert_not_called()
    sent, reply = ping("skyBot @OPERATORS Check M42.\nBring the RED filter.")
    assert sent.args[0] == "CALL" and sent.kwargs["parent_id"] is None
    md = sent.kwargs["markdown"]
    assert "Check M42.\nBring the RED filter." in md
    assert md.count("<@personEmail:") == 3 and all(f"<@personEmail:{u}@umbc.edu>" in md for u in "eit")
    assert reply.args[0] == "DM" and "Missing from Shift Calling: b." in reply.args[1]
    webex.api.memberships.list.return_value.append(member("b@umbc.edu"))
    single, = ping("skyBot @operators Go", room="CALL")
    assert single.kwargs["parent_id"] == "origin-thread"
    bot._set_removal_state("e@umbc.edu", "pending_member")
    single, = ping("skyBot @operators Go", room="CALL")
    assert "<@personEmail:e@" not in single.kwargs["markdown"]
    webex.api.memberships.list.return_value = []
    single, = ping("skyBot @operators Go")
    assert "No operator mentions were sent" in single.args[1]

    many = [f"operator{i:03}" for i in range(350)]
    webex_main.save_roster(bot.operators_path, ((name, "expert") for name in many))
    webex.api.memberships.list.return_value = [member(name + "@umbc.edu") for name in many]
    calls = ping("@operators Please check the schedule.")
    posts = [c for c in calls if c.args[0] == "CALL"]
    assert len(posts) > 1 and posts[0].kwargs["parent_id"] is None
    assert all(p.kwargs["parent_id"] == "posted" for p in posts[1:])
    combined = " ".join(p.kwargs["markdown"] for p in posts)
    assert all(combined.count(f"<@personEmail:{name}@umbc.edu>") == 1 for name in many)
    assert all(len(p.kwargs["markdown"].encode()) <= 7000 for p in posts)
    single, = ping("@operators " + "x" * 7000)
    assert single.args[0] == "DM" and "Shorten" in single.args[1]
    bot.client.send_message.side_effect = ["posted", RuntimeError("Webex unavailable"), "reply"]
    calls = ping("@operators Please check the schedule.")
    assert calls[-1].args[0] == "DM" and "1 of " in calls[-1].args[1]


def test_operator_team_membership():
    from webex_client import WebExClient

    with tempfile.TemporaryDirectory() as tmp:
        bot = _cycle_bot(tmp)
        webex = WebExClient.__new__(WebExClient)
        webex.obs_team_id = "STAFF"
        webex.api = Mock()
        memberships = webex.api.team_memberships
        memberships.list.return_value = []
        bot.client.ensure_staff_team_member = webex.ensure_staff_team_member

        def run(command, sender="mod@umbc.edu"):
            bot.handle_message("ROOM", command, sender)
            return bot.client.sent[-1][1]

        run("operator add jane", "student@umbc.edu")
        run("operator add 1")
        assert not memberships.mock_calls
        memberships.create.side_effect = RuntimeError("Webex unavailable")
        assert "Retry with `operator add jane`" in run("operator add Jane")
        assert bot._operator_levels() == {"jane@umbc.edu": "trainee"}
        memberships.create.assert_called_once_with(teamId="STAFF", personEmail="jane@umbc.edu", isModerator=False)

        memberships.create.side_effect = None
        assert "Observatory-General (Staff)" in run("operator add jane")
        assert bot._operator_levels()["jane@umbc.edu"] == "trainee"
        assert memberships.create.call_count == 2
        memberships.reset_mock()
        memberships.list.return_value = [types.SimpleNamespace(personEmail="JACK@umbc.edu")]
        assert "Observatory-General (Staff)" in run("operator add jack")
        memberships.list.assert_called_once_with(teamId="STAFF")
        memberships.create.assert_not_called()
        memberships.reset_mock()
        run("operator level jane beginner")
        assert not memberships.mock_calls


def test_operator_space_memberships():
    from webex_client import WebExClient

    with tempfile.TemporaryDirectory() as tmp:
        bot = _cycle_bot(tmp)
        bot.ai_space_id = "AI"
        bot.events_space_id = "EVENTS"
        bot.shift_trading_space_id = "TRADING"
        bot.training_space_id = "TRAINING"
        webex = WebExClient.__new__(WebExClient)
        webex.api = Mock()
        webex.blocked_team_ids = {"BLOCKED"}
        webex._room_blocked = {}
        webex.api.rooms.get.side_effect = lambda room: types.SimpleNamespace(
            teamId="BLOCKED" if room == "EVENTS" else "STAFF")
        bot.client.ensure_space_member = webex.ensure_space_member
        joined = {"AI"}
        memberships = webex.api.memberships
        memberships.list.side_effect = lambda roomId, personEmail: [object()] if roomId in joined else []
        memberships.create.side_effect = lambda roomId, personEmail: joined.add(roomId)

        def add():
            bot.handle_message("ROOM", "operator add jane", "mod@umbc.edu")
            return bot.client.sent[-1][1]

        reply = add()
        assert joined == {"AI", "TRADING", "TRAINING", "OBS_SESS", "PLANS", "LOUNGE"}
        assert "General" in reply and "Events" in reply and "retry" in reply.lower()
        bot.events_space_id = "OK_EVENTS"
        reply = add()
        assert "Training" in reply and "retry" not in reply.lower()
        assert "OK_EVENTS" in joined and memberships.create.call_count == 6
        bot.training_space_id = None
        assert "Training (space ID missing)" in add()
        bot.crew_lounge = ("Crew Lounge", None)
        bot.observing_plans = ("Observing Plans", None)
        reply = add()
        assert "Crew Lounge (space ID missing)" in reply and "Observing Plans (space ID missing)" in reply


def test_member_onboarding_and_directory():
    from webex_client import WebExClient

    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu"]
    bot.ai_space_id, bot.events_space_id, bot.training_space_id = "AI", "EVENTS", "TRAINING"
    with open(bot.operators_path, "w") as f:
        f.write("mod,training\n")

    # Use the real SDK wrapper with an offline staff team and dated rooms.
    webex = WebExClient.__new__(WebExClient)
    webex.api = Mock()
    webex.bot_id, webex.obs_team_id = "BOT", "STAFF"
    webex.api.team_memberships.list.return_value = [
        types.SimpleNamespace(personEmail=email, personId=pid, personDisplayName=name) for email, pid, name in
        [("Bot@umbc.edu", "BOT", "SkyBot"), ("Manual@umbc.edu", "1", "Avery Lee"),
         ("guest@example.org", "2", "guest@example.org"), ("MOD@umbc.edu", "3", "Morgan Diaz")]]
    rooms = [types.SimpleNamespace(id=rid, title=title, teamId=team) for rid, title, team in
             [("NIGHT", "Obs Ses 2026-07-01", "STAFF"), ("ELSE", "Obs Ses 2026-07-02", "OTHER"),
              ("GENERAL", "General", "STAFF")]]
    webex.api.rooms.list.return_value = rooms
    people = [types.SimpleNamespace(id=pid, firstName=name) for pid, name in
              [("1", "Avery"), ("2", "guest@example.org"), ("3", "Roy")]]
    webex.api.people.list.side_effect = lambda **kw: people if "id" in kw else [
        types.SimpleNamespace(emails=["recent@umbc.edu"], firstName="Sam")]
    bot.client.roster_first_names = webex.roster_first_names
    bot.client.staff_member_emails = webex.staff_member_emails
    bot.client.staff_session_spaces = webex.staff_session_spaces

    def run(cmd, sender="mod@umbc.edu"):
        bot.handle_message("R", cmd, sender)
        return bot.client.sent[-1][1]

    assert "permission" in run("external add guest@example.org", "manual@umbc.edu")
    assert "permission" in run("member add manual", "manual@umbc.edu")
    assert "valid UMBC username" in run("member add manual@example.com")
    assert "email address" in run("external add guest@")
    assert not bot.client.ensure_staff_team_member.called
    assert "General, Events, Training, Obs AI" in run("member add MANUAL@UMBC.EDU")
    bot.client.ensure_staff_team_member.assert_called_once_with("manual@umbc.edu")
    invited = bot.client.ensure_space_member
    assert [c.args for c in invited.call_args_list] == [(r, "manual@umbc.edu") for r in ("EVENTS", "TRAINING", "AI", "LOUNGE")]
    invited.reset_mock()
    invited.side_effect = RuntimeError("room unavailable")
    assert "Still needed: Obs Ses 2026-07-01" in run("external add Guest@example.org")
    assert [c.args for c in invited.call_args_list] == [(r, "guest@example.org") for r in
                                                      ("NIGHT", "PLANS", "LOUNGE")]

    rooms.append(types.SimpleNamespace(id="LATER", title="Obs Ses 2026-07-03", teamId="STAFF"))
    invited.reset_mock()
    invited.side_effect = None
    assert "Still needed" not in run("external add guest@example.org")
    assert [c.args for c in invited.call_args_list] == [(r, "guest@example.org") for r in
                                                      ("NIGHT", "PLANS", "LOUNGE")]
    del bot._create_session_thread
    bot._create_session_thread(1, _current_wc)
    create = next(c for c in bot.session_manager.calls if c[0] == "create_session_space")
    assert "guest@example.org" not in create[2]["operator_emails"]
    roster = run("roster", "manual@umbc.edu")
    assert "at least one Intermediate or Expert" in roster
    assert "roster** (3)" in roster and "Avery (manual) — General member" in roster
    assert "Roy (mod) — Operator · Trainee | Admin" in roster and "guest — External member" in roster
    assert "@" not in roster and "bot —" not in roster
    assert run("external", "manual@umbc.edu") == "**External members** (1)\nguest"
    assert "manual" not in run("operators") and "guest" not in run("operators")
    assert "Roy (mod)" in run("operators")
    webex.api.people.list.assert_called_with(id="3")
    with open(bot.operators_path, "a") as f:
        f.write("recent,expert\n")
    assert "**Expert** (1)\nSam (recent)" in run("operators")
    webex.api.people.list.assert_called_with(email="recent@umbc.edu")
    webex.api.team_memberships.list.side_effect = RuntimeError("Webex offline")
    assert "**Expert** (1)\nrecent" in run("operators")
    bot.client.roster_first_names = lambda: {f"student{i:03}@umbc.edu": "" for i in range(400)}

    def read_attachment(room_id, text, files, parent_id):
        with open(files[0]) as listing:
            entries = listing.read()
        assert "at least one Intermediate or Expert" in entries
        assert "student000" in entries and "student399" in entries and "@" not in entries
        assert parent_id == "PARENT"

    bot.client.send_message = Mock(side_effect=read_attachment)
    bot.handle_message("R", "roster", "student@umbc.edu", parent_id="PARENT")
    bot.client.send_message.assert_called_once()


def test_member_removal_and_director_protection():
    from webex_client import WebExClient

    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu", webex_main.DIRECTOR_EMAIL]
    bot.client.staff_session_spaces = Mock(return_value={"GUESTROOM": "Guest session", "LATER": "Later session"})
    webex = WebExClient.__new__(WebExClient)
    webex.api = Mock()
    webex.obs_team_id = "STAFF"
    webex.bot_id = "BOT"
    webex.blocked_team_ids = set()
    bot.client.remove_staff_team_member = webex.remove_staff_team_member
    bot.client.remove_person_from_space = webex.remove_person_from_space
    bot.client.staff_member_emails = webex.staff_member_emails
    guests = [("guest@example.org", "GUESTROOM"), ("other@example.org",)]
    webex_main.save_roster(bot.external_path, guests)
    team = webex.api.team_memberships
    rooms = webex.api.memberships

    def member(email, identifier, room=None, team_id="STAFF"):
        return types.SimpleNamespace(id=identifier, teamId=team_id, roomId=room, personId=identifier,
                                     personEmail=email)

    guest = member("GUEST@example.org", "GUEST")
    manual = member("manual@umbc.edu", "MANUAL")
    director = member(webex_main.DIRECTOR_EMAIL, "DIRECTOR")
    team.list.return_value = [guest, director, manual, member("guest@example.org", "OTHER", team_id="OTHER")]
    rooms.list.return_value = [member("guest@example.org", "GUEST-ROOM", "GUESTROOM"),
                               member(webex_main.DIRECTOR_EMAIL, "DIR-ROOM", "GUESTROOM"),
                               member("guest@example.org", "WRONG-ROOM", "LATER")]
    def run(cmd, sender="mod@umbc.edu"):
        bot.handle_message("ROOM", cmd, sender)
        return bot.client.sent[-1][1]

    for cmd in ("member remove PROUTYR1", "member remove ProutyR1@umbc.edu",
                "external remove PROUTYR1@UMBC.EDU", "operator remove proutyr1"):
        assert "protected" in run(cmd, webex_main.DIRECTOR_EMAIL)
    assert "permission" in run("external remove guest@example.org", "visitor@example.org")
    assert "not registered" in run("external remove manual@umbc.edu")
    assert not webex.api.mock_calls
    rooms.delete.side_effect = RuntimeError("needs permission")
    assert "Retry" in run("external remove guest@example.org")
    assert "guest@example.org" in bot._external_sessions()
    assert "Skipped pending removals: guest" in run("permissions true-up")
    assert all(call.args[-1] != "guest@example.org" for call in bot.client.ensure_space_member.call_args_list)
    team.delete.assert_not_called()
    rooms.delete.side_effect = None
    rooms.delete.reset_mock()
    assert "Removed guest" in run("external remove guest@example.org")
    assert bot._external_sessions() == {"other@example.org": []}
    rooms.delete.assert_called_once_with("GUEST-ROOM")
    team.delete.assert_called_once_with("GUEST")
    assert "not registered" in run("external remove guest@example.org")
    rooms.list.return_value = []
    assert "Removed manual" in run("member remove manual")
    assert team.delete.call_args.args == ("MANUAL",)

    bot.admins_path = os.path.join(tempfile.mkdtemp(), "admins.csv")
    bot.admins.append("guestadmin@example.org")
    webex_main.save_roster(bot.operators_path, [("guestadmin", "trained"), ("mod", "trained")])
    assert "Only the Director" in run("member remove mod")
    assert "Only the Director" in run("member remove guestadmin@example.org")
    assert "Removed guestadmin" in run("member remove guestadmin@example.org", webex_main.DIRECTOR_EMAIL)
    assert "guestadmin@umbc.edu" in bot._operator_levels()  # distinct identity, same username
    assert "Removed mod" in run("member remove mod", webex_main.DIRECTOR_EMAIL)
    assert "mod@umbc.edu" not in bot._load_admins() and "mod@umbc.edu" not in bot._operator_levels()
    assert bot.admins == [webex_main.DIRECTOR_EMAIL]
    assert bot._removal_states()["mod@umbc.edu"] == "removed"

    # Even a stale schedule or permanent-invitation setting cannot re-invite this person.
    from session_manager import SessionManager
    bot.session_manager = SessionManager(bot.client)
    bot.client.create_space = Mock(return_value="NEW-SESSION")
    bot.permanent_space_members = ["mod@umbc.edu"]
    bot.sr = types.SimpleNamespace(getSchedule=lambda day: [("ES1", "mod@umbc.edu")] + [("X", "1")] * 5)
    del bot._create_session_thread
    bot._create_session_thread(1, _current_wc)
    assert ("add", "NEW-SESSION", "mod@umbc.edu") not in bot.client.members
    assert "Confirmed spaces" in run("member add mod", webex_main.DIRECTOR_EMAIL)
    assert "mod@umbc.edu" not in bot._removal_states()


def test_permissions_true_up():
    bot = make_bot(WED, clear=True)
    bot.admins = ["mod@umbc.edu"]
    client = bot.client
    client.staff_member_emails = Mock(return_value={"member@umbc.edu", "guest@example.org"})
    client.staff_session_spaces = Mock(return_value={"ORIGINAL": "Obs Ses 2026-07-01", "NEW": "Obs Ses 2026-07-02"})
    bot.ai_space_id, bot.events_space_id, bot.training_space_id = "AI", "EVENTS", "TRAINING"
    bot.shift_calling_space_id, bot.shift_trading_space_id = "CALL", "TRADE"
    webex_main.save_roster(bot.operators_path, [("op", "trained")])
    webex_main.save_roster(bot.external_path, [("guest@example.org", "ORIGINAL"), ("op@umbc.edu", "ORIGINAL")])
    joined = set()
    denied = {("TRADE", "op@umbc.edu")}

    def ensure(room, email):
        pair = room, email
        if pair in denied:
            raise PermissionError("space moderator required")
        if pair in joined:
            return False
        joined.add(pair)
        return True

    client.ensure_space_member = ensure
    def run(sender):
        bot.handle_message("ROOM", "permissions true-up", sender)
        return client.sent[-1][1]

    assert "permission" in run("student@umbc.edu")
    client.staff_member_emails.assert_not_called()
    assert "op — Shift Trading" in run("mod@umbc.edu")
    client.ensure_staff_team_member.assert_called_once_with("op@umbc.edu")
    assert {r for r, e in joined if e == "member@umbc.edu"} == {"EVENTS", "TRAINING", "AI", "LOUNGE"}
    assert {r for r, e in joined if e == "mod@umbc.edu"} == {"PLANS", "LOUNGE"}
    assert {r for r, e in joined if e == "guest@example.org"} == {"ORIGINAL", "PLANS", "LOUNGE"}
    assert {r for r, e in joined if e == "op@umbc.edu"} == {"EVENTS", "TRAINING", "AI", "CALL", "ORIGINAL", "PLANS", "LOUNGE"}
    denied.clear()
    assert "Added 1 missing" in run("mod@umbc.edu")
    assert "Added 0 missing" in run("mod@umbc.edu")


def test_remove_operator():
    with tempfile.TemporaryDirectory() as tmp:
        bot = _cycle_bot(tmp)
        with open(bot.operators_path, "w") as f:
            f.write("legacy,legacy@umbc.edu\nnew,training\n")

        # Record every client call so any team or space membership edit fails the test.
        client = Mock(wraps=bot.client)
        bot.client = client

        def run(command, sender="mod@umbc.edu"):
            client.reset_mock()
            bot.handle_message("ROOM", command, sender)
            assert [c[0] for c in client.mock_calls] == ["is_authorized", "send_message"]
            return client.send_message.call_args.args[1]

        assert "permission" in run("operator remove new", "new@umbc.edu")
        for command in ("operator remove", "operator remove new legacy", "operator remove new@other.edu"):
            assert "operator remove USERNAME" in run(command)
        assert set(bot._operator_levels()) == {"legacy@umbc.edu", "new@umbc.edu"}
        assert "Removed new" in run("skyBot OPERATOR REMOVE New@UMBC.EDU")
        assert "not on the roster" in run("operator remove new")
        assert _cycle_bot(tmp)._operator_levels() == {"legacy@umbc.edu": "beginner"}
        assert "Removed legacy" in run("operator remove legacy")
        assert os.path.isfile(bot.operators_path) and not bot._operator_levels()


def test_operator_roster_seeds_on_first_startup():
    with tempfile.TemporaryDirectory() as tmp:
        data = os.path.join(tmp, "data")
        os.mkdir(data)
        seed = os.path.join(data, "operators.csv")
        with open(seed, "w") as f:
            f.write("legacy,unused@example.org,training\ncurrent\nblank,\nold,trained\n")
        FakeDate._today = WED
        with patch.object(webex_main, "WEBEX_DIR", tmp), patch.object(webex_main, "WebExClient") as client:
            client.return_value = FakeClient()
            bot = SkyBotWebEx()
            expected = {"current@umbc.edu": "beginner", "legacy@umbc.edu": "trainee",
                        "blank@umbc.edu": "beginner", "old@umbc.edu": "beginner"}
            assert bot._operator_levels() == expected
            with open(seed, "a") as f:
                f.write("other,other@umbc.edu\n")
            assert SkyBotWebEx()._operator_levels() == expected


def test_director_manages_admins():
    FakeDate._today = WED
    with tempfile.TemporaryDirectory() as tmp, patch.object(webex_main, "WEBEX_DIR", tmp), \
            patch.object(webex_main, "WebExClient") as client, \
            patch.dict(os.environ, {"ADMINS": "Legacy@umbc.edu, guest@example.org",
                                           "WEBEX_OBSERVING_PLANS_SPACE_ID": "PLANS",
                                           "WEBEX_CREW_LOUNGE_SPACE_ID": "LOUNGE"}):
        os.mkdir(os.path.join(tmp, "data"))
        client.side_effect = lambda **kwargs: FakeClient()
        bot = SkyBotWebEx()
        assert bot.admins == ["guest@example.org", "legacy@umbc.edu", "proutyr1@umbc.edu"]

        def run(command, sender="ProutyR1@UMBC.EDU"):
            bot.handle_message("R", command, sender)
            return bot.client.sent[-1][1]

        assert "Only the Director" in run("admin add new", "legacy@umbc.edu")
        assert "Only the Director" in run("admin remove legacy", "proutyr1@example.org")
        assert "Only the Director" in run("admin add student", "student@umbc.edu")
        assert "Use `admin add USERNAME`" in run("admin add")
        assert "valid UMBC username" in run("admin add new@example.org")
        assert "always has admin access" in run("admin remove PROUTYR1@UMBC.EDU")
        assert not os.path.exists(bot.admins_path)

        assert "now an admin" in run("admin add NEW@UMBC.EDU")
        assert [c.args for c in bot.client.ensure_space_member.call_args_list] == [
            ("PLANS", "new@umbc.edu"), ("LOUNGE", "new@umbc.edu")]
        assert "already an admin" in run("admin add new")
        assert "Operator · Trainee" in run("operator add helper", "new@umbc.edu")
        assert "Only the Director" in run("admin remove legacy", "new@umbc.edu")
        roster = run("admins", "student@umbc.edu")
        assert "**Admins** (4)\nguest, legacy, new, proutyr1" in roster and "@" not in roster
        assert "Removed admin access" in run("admin remove legacy")
        assert "Removed admin access" in run("admin remove guest@example.org")

        bot = SkyBotWebEx()
        assert bot.admins == ["new@umbc.edu", "proutyr1@umbc.edu"]
        assert "permission" in run("operator add blocked", "legacy@umbc.edu")
        assert "Removed admin access" in run("admin remove new")
        assert "is not an admin" in run("admin remove new")
        assert "permission" in run("operator add blocked", "new@umbc.edu")
        assert SkyBotWebEx().admins == ["proutyr1@umbc.edu"]
        assert "Operator · Beginner" in run("operator level helper beginner")


def test_cycle_calendar():
    import shifts

    D = real_dt.date
    # Cycle starts: the 12 Table 2 dates, each moved to its closest Monday
    starts_2026 = sorted(shifts.closest_monday(D(2026, m, d)) for m, d, _ in shifts.CYCLES)
    assert starts_2026 == [D(2026, 1, 26), D(2026, 2, 23), D(2026, 3, 23), D(2026, 4, 27), D(2026, 5, 25),
                           D(2026, 6, 22), D(2026, 7, 20), D(2026, 8, 24), D(2026, 9, 21), D(2026, 10, 26),
                           D(2026, 11, 23), D(2026, 12, 21)]
    assert all(s.weekday() == 0 for s in starts_2026)

    # Bounds are contiguous four- or five-week cycles, including across the new year
    day = D(2026, 1, 1)
    first, last = shifts.cycle_bounds(day)
    assert first == D(2025, 12, 22) and last == D(2026, 1, 25)
    for _ in range(14):
        assert (last - first).days + 1 in (28, 35), (first, last)
        nxt_first, nxt_last = shifts.cycle_bounds(last + real_dt.timedelta(days=1))
        assert nxt_first == last + real_dt.timedelta(days=1)
        first, last = nxt_first, nxt_last
    assert shifts.cycle_bounds(D(2026, 12, 17)) == (D(2026, 11, 23), D(2026, 12, 20))
    assert shifts.cycle_bounds(D(2026, 12, 20)) == (D(2026, 11, 23), D(2026, 12, 20))
    assert shifts.cycle_bounds(D(2026, 12, 21)) == (D(2026, 12, 21), D(2027, 1, 24))


def test_schedules_are_per_cycle():
    D = real_dt.date
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, "operators.csv"), "w") as f:
        f.write("a,intermediate\nb,b@umbc.edu\nc,c@umbc.edu\n")
    with open(os.path.join(tmp, "schedule.csv"), "w") as f:  # the old single schedule
        f.write(_schedule_text({(0, 0): "a,a@umbc.edu", (2, 4): "c,c@umbc.edu"}))
    bot = _cycle_bot(tmp)  # today is Wed 2026-07-08: this cycle is 06-22..07-19, the next 07-20..08-23
    cycle_files = lambda: sorted(os.listdir(bot.schedules_dir))

    # The first run seeds the current cycle from the old schedule; the next cycle starts empty
    assert bot._reader_for(WED).getSchedule(0)[0] == ["a", "a@umbc.edu"]
    assert cycle_files() == ["2026-06-22.csv"]
    assert not bot._reader_for(D(2026, 7, 20)).hasAssignments()
    assert cycle_files() == ["2026-06-22.csv", "2026-07-20.csv"]

    # Everyone can look: the cycle, its dates, and whether the next cycle is scheduled
    bot.shift_overrides = {(D(2026, 7, 9), 4): "new@umbc.edu"}
    bot.handle_message("R", "schedule", "student@umbc.edu")
    text = bot.client.sent[-1][1]
    assert "do not have permission" not in text and "@" not in text
    assert "This schedule cycle: 2026-06-22 to 2026-07-19" in text
    lines = text.splitlines()
    assert next(l for l in lines if "ES1" in l and "GS2" in l).split() == ["ES1", "ES2", "GS1", "GS2"]  # MS hidden in July
    assert next(l for l in lines if l.startswith("Mon")).split() == ["Mon", "a", "open", "open", "open"]
    assert next(l for l in lines if l.startswith("Wed")).split() == ["Wed", "open", "open", "c", "open"]
    assert "- 2026-07-09 GS1: new (weekly: open)" in text
    assert "Next cycle: 2026-07-20 to 2026-08-23** - not scheduled yet." in text

    # Admins edit this cycle by default, the next with `next` or any date inside it
    bot.handle_message("R", "schedule next mon ES1 b", "mod@umbc.edu")
    assert bot.client.sent[-1][1] == "Shift successfully set for the cycle 2026-07-20 to 2026-08-23."
    bot.handle_message("R", "schedule 2026-07-25 tue ES1 c", "mod@umbc.edu")
    bot.handle_message("R", "schedule mon ES2 b", "mod@umbc.edu")
    assert bot._schedule_for(D(2026, 7, 13))[1][0] == "b"    # Mon of this cycle: ES2 set here
    assert bot._schedule_for(D(2026, 7, 20))[0][0] == "b"    # Mon of the next cycle: ES1
    assert bot._schedule_for(D(2026, 7, 21))[0][0] == "c"
    assert bot._schedule_for(D(2026, 7, 20))[1][1] == "1", "the ES2 edit stayed in this cycle"
    assert bot._schedule_for(D(2026, 7, 13))[0][0] == "a", "this cycle kept its assignments"

    # Changes are logged with the cycle they belong to
    assert [(r["when"], r["shift"], r["new_operator"]) for r in _changes(bot)] == [
        ("every Mon (cycle 2026-07-20)", "ES1", "b@umbc.edu"), ("every Tue (cycle 2026-07-20)", "ES1", "c@umbc.edu"),
        ("every Mon (cycle 2026-06-22)", "ES2", "b@umbc.edu")]

    # The view for the next cycle, and the summary line once it has people
    bot.handle_message("R", "schedule next", "student@umbc.edu")
    nxt = bot.client.sent[-1][1]
    assert "Schedule cycle 2026-07-20 to 2026-08-23" in nxt
    assert next(l for l in nxt.splitlines() if l.startswith("Mon")).split()[:3] == ["Mon", "b", "open"]
    bot.handle_message("R", "schedule", "student@umbc.edu")
    assert "scheduled (`schedule next` to see it)" in bot.client.sent[-1][1]

    # The pair rule is per cycle: b holds Monday ES1 next cycle but not this cycle's Monday ES1
    bot.handle_message("R", "schedule next mon ES2 b", "mod@umbc.edu")
    assert "already has ES1 on Mondays in this cycle" in bot.client.sent[-1][1]
    assert bot._schedule_for(D(2026, 7, 20))[1][1] == "1"

    # Only this cycle and the next can be edited or viewed; non-admins can't edit
    n = len(_changes(bot))
    for cmd in ("schedule 2026-09-30 mon ES1 c", "schedule 2026-05-01 mon ES1 c", "schedule 2026-09-30"):
        bot.handle_message("R", cmd, "mod@umbc.edu")
        assert "Only this cycle (2026-06-22 to 2026-07-19) and the next (2026-07-20 to 2026-08-23)" in bot.client.sent[-1][1], cmd
    bot.handle_message("R", "schedule bogus mon ES1 c", "mod@umbc.edu")
    assert "Name a cycle with `next` or a date" in bot.client.sent[-1][1]
    bot.handle_message("R", "schedule mon ES1", "mod@umbc.edu")
    assert bot.client.sent[-1][1].startswith("Usage: schedule [next|YYYY-MM-DD] DAY SHIFT USERNAME")
    bot.handle_message("R", "schedule next mon ES1 c", "student@umbc.edu")
    assert "do not have permission" in bot.client.sent[-1][1]
    assert len(_changes(bot)) == n

    # The schedules survive a restart, and an existing cycle file is never re-seeded from the old schedule
    again = _cycle_bot(tmp)
    assert again._schedule_for(D(2026, 7, 20))[0][0] == "b" and again._schedule_for(D(2026, 7, 13))[0][0] == "a"
    assert again._reader_for(D(2026, 8, 24)).hasAssignments() is False
    assert cycle_files() == ["2026-06-22.csv", "2026-07-20.csv", "2026-08-24.csv"]


def test_schedule_ending_reminder():
    import shifts

    def bot_on(day, scheduled):
        bot = make_bot(day, clear=True)
        bot.shift_calling_space_id = "OBS_SESS"
        people = types.SimpleNamespace(hasAssignments=lambda: True, getSchedule=bot.sr.getSchedule)
        empty = types.SimpleNamespace(hasAssignments=lambda: False, getSchedule=bot.sr.getSchedule)
        bot._reader_for = lambda date: people if shifts.cycle_start(date) in scheduled else empty
        return bot

    D = real_dt.date
    this_cycle, next_cycle = D(2026, 6, 22), D(2026, 7, 20)  # this cycle's last night is 2026-07-19

    # More than five days left, or the next cycle is already scheduled: no reminder
    assert bot_on(D(2026, 7, 14), {this_cycle})._schedule_reminder() is None
    assert bot_on(D(2026, 7, 15), {this_cycle, next_cycle})._schedule_reminder() is None

    # From five days out until the cycle ends: a reminder naming both cycles
    for day, left in [(D(2026, 7, 15), "5 days"), (D(2026, 7, 18), "2 days"), (D(2026, 7, 19), "1 day")]:
        text = bot_on(day, {this_cycle})._schedule_reminder()
        assert f"ends in {left} (last night 2026-07-19)" in text, text
        assert "(2026-07-20 to 2026-08-23)" in text and "schedule next DAY SHIFT USERNAME" in text

    # A cycle nobody is scheduled for, such as one that lapsed, is flagged right away
    text = bot_on(D(2026, 7, 21), set())._schedule_reminder()
    assert text.startswith("⚠️ Nobody is scheduled for this cycle (2026-07-20 to 2026-08-23).")

    # The reminder goes out with the daily summary (and is absent when all is well)
    bot = bot_on(D(2026, 7, 16), {this_cycle})
    bot.daily_check()
    summary = [t for room, t in bot.client.sent if room == "OBS_SESS"][-1]
    assert summary.startswith("Daily checks complete") and "ends in 4 days" in summary
    bot = bot_on(D(2026, 7, 16), {this_cycle, next_cycle})
    bot.daily_check()
    assert "ends in" not in [t for room, t in bot.client.sent if room == "OBS_SESS"][-1]


def test_schedule_change_updates_memory():
    # changeSchedule() must update self.schedule in-memory, not just the CSV on
    # disk, or a running bot keeps using the old assignment until restarted.
    from ScheduleReader import ScheduleReader

    sched_dir = os.path.join(TMPDIR, "sched_test")
    os.makedirs(sched_dir, exist_ok=True)
    with open(os.path.join(sched_dir, "operators.csv"), "w") as f:
        f.write("newop,newop@umbc.edu\n")
    with open(os.path.join(sched_dir, "schedule.csv"), "w") as f:
        for day in ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]:
            f.write(day + "\n")
            for _ in range(6):
                f.write("username,email@umbc.edu\n")

    orig_dir = os.getcwd()
    os.chdir(sched_dir)
    try:
        sr = ScheduleReader()
        sr.readScheduleFile()
        before = sr.getSchedule(0)[0][0]  # Monday ES1
        result = sr.changeSchedule("skybot schedule mon ES1 newop")
        after = sr.getSchedule(0)[0][0]
    finally:
        os.chdir(orig_dir)

    assert "successfully" in result.lower(), result
    assert before == "username" and after == "newop", (before, after)


def test_link_session_command():
    # Valid: links day 2 to a space without touching is_clear/is_cancelled
    bot = make_bot(WED, clear=True)
    bot._cmd_link_session("ROOM", "link session 2026-07-09 SPACE99", parent_id=None)
    s = bot.state.get_session_for_day(2)
    assert s["parent_id"] == "SPACE99", s
    assert not s["is_clear"] and not s["is_cancelled"], "linking should not alter clear/cancelled state"
    assert any("Linked" in t for room, t in bot.client.sent)

    # Out of tracked window (day 5) -> rejected, no state change
    bot = make_bot(WED, clear=True)
    bot._cmd_link_session("ROOM", "link session 2026-07-12 SPACE99", parent_id=None)
    assert bot.state.get_session_for_day(3)["parent_id"] is None
    assert any("tracked window" in t for room, t in bot.client.sent)


if __name__ == "__main__":
    test_check_session_cancel_rules()
    test_daily_check_summary()
    test_obs_sess_check_status_post()
    test_existing_space_adopted()
    test_permanent_space_members_added()
    test_shift_trading_failure_keeps_session_space()
    test_blocked_team_guard()
    test_create_space_in_obs_team()
    test_archive_session_command()
    test_move_legacy_session()
    test_normalize_room_id()
    test_claim_open_shift()
    test_trade_permissions()
    test_shift_log()
    test_weekly_hours()
    test_command_logging_and_details()
    test_help_messages()
    test_obs_ai_space_and_guardrails()
    test_obs_ai_gateway_failures()
    test_obs_ai_dokuwiki_page_search()
    test_ping_service_start()
    test_leave_space_command()
    test_roster_command()
    test_operator_commands_and_training_pairs()
    test_beginner_shift_pairs()
    test_operator_experience_and_mentions()
    test_operator_team_membership()
    test_operator_space_memberships()
    test_member_onboarding_and_directory()
    test_member_removal_and_director_protection()
    test_permissions_true_up()
    test_remove_operator()
    test_operator_roster_seeds_on_first_startup()
    test_director_manages_admins()
    test_cycle_calendar()
    test_schedules_are_per_cycle()
    test_schedule_ending_reminder()
    test_drop_logs_and_emails()
    test_no_holding_both_shifts_of_a_pair()
    test_weekly_schedule_pair_check()
    test_config_created_on_first_run()
    test_issue_reporting()
    test_webhook_routes_messages_to_the_bot()
    test_events_commands_and_timesheets_reminder()
    test_google_calendar_link_encoding()
    test_failed_command_tells_the_sender()
    test_link_session_keeps_space_id_case()
    test_weekly_schedule_change_is_logged()
    test_shift_hours_table()
    test_auto_midnight_shifts_and_hours()
    test_schedule_change_updates_memory()
    test_link_session_command()
    print("All scheduled-job logic checks passed")
