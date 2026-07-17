import threading
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from src.scheduler.user_scheduler import UserScheduler
from src.users.models import JiraProjectConfig, SchedulerSettings, UserProfile, WeeklyScheduleEntry


def _profile(reminder_schedule=None, poll_interval_minutes=None, tz="Europe/Istanbul"):
    return UserProfile(
        user_id=1,
        username="farzad",
        jira_base_url="https://jira.example.com",
        jira_username="farzad.jira",
        jira_secret="secret",
        outlook_account="Outlook",
        report_recipient_email="farzad@example.com",
        workspace_path="users/farzad",
        timezone=tz,
        jira_projects=[JiraProjectConfig(project_key="SYS", jql_query="project = SYS")],
        scheduler=SchedulerSettings(
            reminder_schedule=reminder_schedule or [],
            reply_poll_interval_minutes=poll_interval_minutes,
            timezone=tz,
        ),
    )


def test_check_and_run_due_jobs_triggers_reminder_when_due():
    profile = _profile(reminder_schedule=[WeeklyScheduleEntry(day="saturday", time="08:00")])
    on_send = MagicMock()
    on_poll = MagicMock()
    scheduler = UserScheduler(profile, on_send_reminders=on_send, on_poll_replies=on_poll)

    now_utc = datetime(2026, 7, 11, 5, 2, 0, tzinfo=timezone.utc)  # Saturday 08:02 Istanbul
    scheduler.check_and_run_due_jobs(now_utc)

    on_send.assert_called_once()


def test_check_and_run_due_jobs_does_not_double_trigger_same_day():
    profile = _profile(reminder_schedule=[WeeklyScheduleEntry(day="saturday", time="08:00")])
    on_send = MagicMock()
    on_poll = MagicMock()
    scheduler = UserScheduler(profile, on_send_reminders=on_send, on_poll_replies=on_poll)

    now_utc = datetime(2026, 7, 11, 5, 2, 0, tzinfo=timezone.utc)
    scheduler.check_and_run_due_jobs(now_utc)
    # A second check a minute later, same day, should NOT re-trigger.
    scheduler.check_and_run_due_jobs(now_utc.replace(minute=3))

    on_send.assert_called_once()


def test_check_and_run_due_jobs_no_reminder_schedule_never_triggers():
    profile = _profile(reminder_schedule=[])
    on_send = MagicMock()
    on_poll = MagicMock()
    scheduler = UserScheduler(profile, on_send_reminders=on_send, on_poll_replies=on_poll)

    now_utc = datetime(2026, 7, 11, 5, 2, 0, tzinfo=timezone.utc)
    scheduler.check_and_run_due_jobs(now_utc)

    on_send.assert_not_called()


def test_check_and_run_due_jobs_triggers_poll_when_interval_elapsed():
    profile = _profile(poll_interval_minutes=10)
    on_send = MagicMock()
    on_poll = MagicMock()
    scheduler = UserScheduler(profile, on_send_reminders=on_send, on_poll_replies=on_poll)

    t0 = datetime(2026, 7, 11, 5, 0, 0, tzinfo=timezone.utc)
    scheduler.check_and_run_due_jobs(t0)  # never run before -> due immediately
    on_poll.assert_called_once()

    # 5 minutes later - not yet due again
    scheduler.check_and_run_due_jobs(t0.replace(minute=5))
    on_poll.assert_called_once()

    # 11 minutes after the first run - due again
    scheduler.check_and_run_due_jobs(t0.replace(minute=11))
    assert on_poll.call_count == 2


def test_check_and_run_due_jobs_disabled_poll_never_triggers():
    profile = _profile(poll_interval_minutes=None)
    on_send = MagicMock()
    on_poll = MagicMock()
    scheduler = UserScheduler(profile, on_send_reminders=on_send, on_poll_replies=on_poll)

    now_utc = datetime(2026, 7, 11, 5, 0, 0, tzinfo=timezone.utc)
    scheduler.check_and_run_due_jobs(now_utc)

    on_poll.assert_not_called()


def test_job_exception_does_not_propagate():
    """A failing job callback must not crash the scheduler's check loop."""
    profile = _profile(reminder_schedule=[WeeklyScheduleEntry(day="saturday", time="08:00")])
    on_send = MagicMock(side_effect=RuntimeError("boom"))
    on_poll = MagicMock()
    scheduler = UserScheduler(profile, on_send_reminders=on_send, on_poll_replies=on_poll)

    now_utc = datetime(2026, 7, 11, 5, 2, 0, tzinfo=timezone.utc)
    scheduler.check_and_run_due_jobs(now_utc)  # should not raise

    on_send.assert_called_once()


def test_start_stop_thread_lifecycle_runs_callback():
    """Integration-style test with a real (fast) background thread."""
    profile = _profile(poll_interval_minutes=0)  # 0 minutes -> always due
    called = threading.Event()

    def _on_poll():
        called.set()

    scheduler = UserScheduler(
        profile, on_send_reminders=MagicMock(), on_poll_replies=_on_poll, check_interval_seconds=0.05
    )
    scheduler.start()
    try:
        assert called.wait(timeout=2), "on_poll_replies was not called within the timeout"
        assert scheduler.is_running
    finally:
        scheduler.stop(join_timeout_seconds=2)

    assert not scheduler.is_running
