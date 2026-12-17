"""
Offline logic checks for the scheduled jobs (no WebEx calls, no network).
Run: python test_scheduled_jobs.py
"""

import datetime as real_dt
import os
import sys
import tempfile
import types

import webex_main
from webex_main import SkyBotWebEx
from session_manager import SessionStateManager


class FakeDate(real_dt.date):
    _today = None

    @classmethod
    def today(cls):
        return cls._today


# Point webex_main's datetime at a shim so tests control "today"
webex_main.datetime = types.SimpleNamespace(
    date=FakeDate, timedelta=real_dt.timedelta, datetime=real_dt.datetime
)


class FakeClient:
    def __init__(self):
        self.sent = []  # (room_id, text)
        self.existing = {}  # space title -> id

    def send_message(self, room_id, text, markdown=None, files=None, parent_id=None):
        self.sent.append((room_id, text))

    def find_space_by_title(self, title):
        return self.existing.get(title)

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
    bot.client = FakeClient()
    bot.session_manager = FakeSessionManager()
    bot.state = SessionStateManager(filepath=os.path.join(TMPDIR, "sessions.csv"))
    bot.report_path = os.path.join(TMPDIR, "report.txt")
    bot.shift_calling_space_id = "OBS_SESS"
    bot.shift_trading_space_id = None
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
    bot.include_midnight_shifts = False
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
    bot.include_midnight_shifts = False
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
        "OK": types.SimpleNamespace(id="OK", title="Obs Ses 2026-07-08", teamId=None),
    }
    api = types.SimpleNamespace(
        rooms=types.SimpleNamespace(get=lambda rid: rooms[rid], list=lambda: list(rooms.values())),
        messages=types.SimpleNamespace(create=lambda **kw: posted.append(kw["roomId"]) or types.SimpleNamespace(id="m")),
    )
    c = WebExClient.__new__(WebExClient)
    c.api, c.blocked_team_ids, c._room_blocked = api, {"BAD"}, {}

    assert c.send_message("IN_BLOCKED", "hi") is None and posted == []
    assert c.send_message("OK", "hi") == "m" and posted == ["OK"]
    assert c.find_space_by_title("Obs Ses 2026-07-08") == "OK", "must not adopt a blocked-team space"


def test_normalize_room_id():
    from webex_client import normalize_room_id

    encoded = "Y2lzY29zcGFyazovL3VzL1JPT00vNTQ3N2M5YjAtNWZiMi0xMWYxLWI5NjItMDExNDhhMjA3NmFm"
    assert normalize_room_id("5477c9b0-5fb2-11f1-b962-01148a2076af") == encoded
    assert normalize_room_id(encoded) == encoded, "encoded IDs pass through unchanged"
    assert normalize_room_id(None) is None and normalize_room_id("") == ""


def test_schedule_change_updates_memory():
    # changeSchedule() must update self.schedule in-memory, not just the CSV on
    # disk, or a running bot keeps using the old assignment until restarted.
    from ScheduleReader import ScheduleReader  # the parent-repo copy webex_main.py actually loads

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
    test_normalize_room_id()
    test_schedule_change_updates_memory()
    test_link_session_command()
    print("All scheduled-job logic checks passed")
