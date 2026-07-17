"""Timezone-aware matching of a user's configured weekly schedule
against the current time.

Uses the stdlib ``zoneinfo`` module (Python 3.9+, no new dependency) so
each user's reminder schedule and poll interval are interpreted in
*their* configured timezone, not the host machine's local time.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.users.models import WeeklyScheduleEntry

_WEEKDAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class InvalidTimezoneError(Exception):
    """Raised when a user's configured timezone name isn't recognized."""


def resolve_zone(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise InvalidTimezoneError(f"Unrecognized IANA timezone name: '{timezone_name}'") from exc


def local_now(timezone_name: str, now_utc: datetime) -> datetime:
    """Convert a UTC ``datetime`` into the given timezone."""
    return now_utc.astimezone(resolve_zone(timezone_name))


def is_entry_due(
    entry: WeeklyScheduleEntry,
    timezone_name: str,
    now_utc: datetime,
    last_triggered_date: date | None,
    tolerance_minutes: int = 5,
) -> bool:
    """Return True if ``entry`` (a weekday + HH:MM in the user's
    timezone) is due right now.

    "Due" means: today (in the user's timezone) is the configured
    weekday, the current local time is at or past the configured time
    but within ``tolerance_minutes`` of it (so a scheduler polling every
    30-60 seconds reliably catches it once, even if the check loop isn't
    perfectly aligned to the second), AND it hasn't already been
    triggered today (``last_triggered_date`` guards against re-firing on
    every subsequent check within the same tolerance window).
    """
    local = local_now(timezone_name, now_utc)
    today_name = _WEEKDAY_NAMES[local.weekday()]

    if entry.day.lower() != today_name:
        return False

    if last_triggered_date == local.date():
        return False  # already ran today

    try:
        hour, minute = (int(part) for part in entry.time.split(":"))
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"Invalid time format in schedule entry: '{entry.time}' (expected HH:MM)") from exc

    scheduled = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    window_end = scheduled + timedelta(minutes=tolerance_minutes)

    return scheduled <= local <= window_end


def is_poll_due(
    poll_interval_minutes: int | None,
    last_run_at_utc: datetime | None,
    now_utc: datetime,
) -> bool:
    """Return True if enough time has elapsed since the last poll run.

    ``poll_interval_minutes is None`` means polling is disabled/not
    configured for this user - always returns False.
    """
    if poll_interval_minutes is None:
        return False
    if last_run_at_utc is None:
        return True  # never run yet
    return now_utc - last_run_at_utc >= timedelta(minutes=poll_interval_minutes)
