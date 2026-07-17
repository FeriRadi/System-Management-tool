from datetime import date, datetime, timedelta, timezone

import pytest

from src.scheduler.schedule_matcher import (
    InvalidTimezoneError,
    is_entry_due,
    is_poll_due,
    local_now,
    resolve_zone,
)
from src.users.models import WeeklyScheduleEntry


def test_resolve_zone_valid_and_invalid():
    resolve_zone("UTC")  # should not raise
    resolve_zone("Europe/Istanbul")
    with pytest.raises(InvalidTimezoneError):
        resolve_zone("Not/ARealZone")


def test_is_entry_due_within_tolerance_window():
    entry = WeeklyScheduleEntry(day="saturday", time="08:00")
    # 2026-07-11 is a Saturday. 05:02 UTC == 08:02 Istanbul (UTC+3, no DST).
    now_utc = datetime(2026, 7, 11, 5, 2, 0, tzinfo=timezone.utc)
    assert is_entry_due(entry, "Europe/Istanbul", now_utc, last_triggered_date=None) is True


def test_is_entry_due_outside_tolerance_window():
    entry = WeeklyScheduleEntry(day="saturday", time="08:00")
    now_utc = datetime(2026, 7, 11, 5, 10, 0, tzinfo=timezone.utc)  # 08:10 Istanbul
    assert is_entry_due(entry, "Europe/Istanbul", now_utc, last_triggered_date=None) is False


def test_is_entry_due_wrong_weekday():
    entry = WeeklyScheduleEntry(day="saturday", time="08:00")
    now_utc = datetime(2026, 7, 12, 5, 2, 0, tzinfo=timezone.utc)  # Sunday
    assert is_entry_due(entry, "Europe/Istanbul", now_utc, last_triggered_date=None) is False


def test_is_entry_due_already_triggered_today_is_not_due_again():
    entry = WeeklyScheduleEntry(day="saturday", time="08:00")
    now_utc = datetime(2026, 7, 11, 5, 2, 0, tzinfo=timezone.utc)
    today_local = local_now("Europe/Istanbul", now_utc).date()
    assert is_entry_due(entry, "Europe/Istanbul", now_utc, last_triggered_date=today_local) is False


def test_is_entry_due_invalid_time_format_raises():
    entry = WeeklyScheduleEntry(day="saturday", time="not-a-time")
    now_utc = datetime(2026, 7, 11, 5, 2, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        is_entry_due(entry, "Europe/Istanbul", now_utc, last_triggered_date=None)


def test_is_poll_due_disabled_when_none():
    now_utc = datetime.now(timezone.utc)
    assert is_poll_due(None, None, now_utc) is False


def test_is_poll_due_true_when_never_run():
    now_utc = datetime.now(timezone.utc)
    assert is_poll_due(10, None, now_utc) is True


def test_is_poll_due_false_before_interval_elapses():
    now_utc = datetime.now(timezone.utc)
    last_run = now_utc - timedelta(minutes=5)
    assert is_poll_due(10, last_run, now_utc) is False


def test_is_poll_due_true_after_interval_elapses():
    now_utc = datetime.now(timezone.utc)
    last_run = now_utc - timedelta(minutes=11)
    assert is_poll_due(10, last_run, now_utc) is True
