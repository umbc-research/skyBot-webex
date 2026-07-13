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

    def send_message(self, room_id, text, markdown=None, files=None, parent_id=None):
        self.sent.append((room_id, text))


class FakeSessionManager:
    def __init__(self):
        self.calls = []  # (method_name, args...)

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name,) + args)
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

    def popScopeCheck(self, day=1):
        return [self.clear] * 4

    def popScopeForecast(self, day=1):
        return "hourly forecast"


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
    bot.popscope_space_id = "POP"
    bot.shift_calling_space_id = "OBS_SESS"
    bot.shift_trading_space_id = None
    bot._create_session_thread = lambda day, wc: "NEWSPACE"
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
    assert any("Cancelled" in t for t in texts), "summary should show day 1 Cancelled"
    assert sum("Looks bad" in t for t in texts) == 2, "days 2-3 should be Looks bad"
    assert texts[-1] == "Daily checks complete"


def test_obs_sess_check_status_post():
    # Clear evening -> GO posted to Shift Calling space
    bot = make_bot(WED, clear=True)
    bot.state.set_session_for_day(1, parent_id="SPACE1", is_clear=True)
    bot.obs_sess_check()
    texts = [t for room, t in bot.client.sent if room == "OBS_SESS"]
    assert any("evening check: GO" in t for t in texts), texts
    assert "post_observing_hours" in bot.session_manager.methods()

    # Cloudy evening -> Cancelled posted, session cancelled
    bot = make_bot(WED, clear=False)
    bot.state.set_session_for_day(1, parent_id="SPACE1", is_clear=True)
    bot.obs_sess_check()
    texts = [t for room, t in bot.client.sent if room == "OBS_SESS"]
    assert any("evening check: Cancelled" in t for t in texts), texts
    assert bot.state.get_session_for_day(1)["is_cancelled"]


def test_popscope_weekday_gating():
    def posts(today, clear=True):
        bot = make_bot(today, clear)
        bot.daily_popscope()
        return [t for room, t in bot.client.sent if room == "POP"]

    # Wednesday: today + tomorrow + day-after + hourly forecast (today clear)
    p = posts(WED)
    assert len(p) == 4 and p[-1] == "hourly forecast", p
    assert p[0].startswith("2026-07-08") and p[1].startswith("2026-07-09") and p[2].startswith("2026-07-10")

    # Friday: today only (+ hourly since clear)
    p = posts(FRI)
    assert len(p) == 2 and p[0].startswith("2026-07-10"), p

    # Saturday: only day-after (Monday)
    p = posts(SAT)
    assert len(p) == 1 and p[0].startswith("2026-07-13"), p

    # Sunday: tomorrow (Mon) + day-after (Tue), no hourly
    p = posts(SUN)
    assert len(p) == 2 and p[0].startswith("2026-07-13") and p[1].startswith("2026-07-14"), p

    # Cloudy Wednesday: 3 x "Looks bad", no hourly
    p = posts(WED, clear=False)
    assert len(p) == 3 and all("Looks bad" in t for t in p), p

    # No popscope space configured -> silently does nothing
    bot = make_bot(WED, clear=True)
    bot.popscope_space_id = None
    bot.daily_popscope()
    assert bot.client.sent == []


if __name__ == "__main__":
    test_check_session_cancel_rules()
    test_daily_check_summary()
    test_obs_sess_check_status_post()
    test_popscope_weekday_gating()
    print("All scheduled-job logic checks passed")
