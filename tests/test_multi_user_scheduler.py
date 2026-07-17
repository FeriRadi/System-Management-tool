from unittest.mock import MagicMock, patch

import pytest

from src.scheduler.multi_user_scheduler import MultiUserScheduler
from src.users.models import SchedulerSettings, UserProfile


def _profile(user_id):
    return UserProfile(
        user_id=user_id,
        username=f"user{user_id}",
        jira_base_url="https://jira.example.com",
        jira_username="j",
        jira_secret="s",
        outlook_account="Outlook",
        report_recipient_email=f"user{user_id}@example.com",
        workspace_path=f"users/user{user_id}",
        scheduler=SchedulerSettings(),
    )


@patch("src.scheduler.multi_user_scheduler.UserScheduler")
def test_start_all_starts_a_scheduler_per_active_user(mock_user_scheduler_cls):
    database = MagicMock()
    database.list_active_user_ids.return_value = [1, 2]
    database.get_user_profile.side_effect = lambda uid: _profile(uid)

    mock_instances = [MagicMock(), MagicMock()]
    mock_user_scheduler_cls.side_effect = mock_instances

    scheduler = MultiUserScheduler(settings=MagicMock(), database=database)
    scheduler.start_all()

    assert mock_user_scheduler_cls.call_count == 2
    for instance in mock_instances:
        instance.start.assert_called_once()
    assert set(scheduler.running_user_ids) == {1, 2}


@patch("src.scheduler.multi_user_scheduler.UserScheduler")
def test_start_user_returns_false_for_missing_or_inactive_user(mock_user_scheduler_cls):
    database = MagicMock()
    database.get_user_profile.return_value = None

    scheduler = MultiUserScheduler(settings=MagicMock(), database=database)
    result = scheduler.start_user(999)

    assert result is False
    mock_user_scheduler_cls.assert_not_called()


@patch("src.scheduler.multi_user_scheduler.UserScheduler")
def test_stop_user_stops_and_removes_it(mock_user_scheduler_cls):
    database = MagicMock()
    database.get_user_profile.return_value = _profile(1)
    mock_instance = MagicMock()
    mock_user_scheduler_cls.return_value = mock_instance

    scheduler = MultiUserScheduler(settings=MagicMock(), database=database)
    scheduler.start_user(1)
    assert 1 in scheduler.running_user_ids

    scheduler.stop_user(1)
    mock_instance.stop.assert_called_once()
    assert 1 not in scheduler.running_user_ids


@patch("src.scheduler.multi_user_scheduler.UserScheduler")
def test_stop_all_stops_every_running_user(mock_user_scheduler_cls):
    database = MagicMock()
    database.list_active_user_ids.return_value = [1, 2, 3]
    database.get_user_profile.side_effect = lambda uid: _profile(uid)
    instances = [MagicMock() for _ in range(3)]
    mock_user_scheduler_cls.side_effect = instances

    scheduler = MultiUserScheduler(settings=MagicMock(), database=database)
    scheduler.start_all()
    scheduler.stop_all()

    for instance in instances:
        instance.stop.assert_called_once()
    assert scheduler.running_user_ids == []


@patch("src.scheduler.multi_user_scheduler.UserScheduler")
def test_starting_an_already_running_user_restarts_it(mock_user_scheduler_cls):
    database = MagicMock()
    database.get_user_profile.return_value = _profile(1)
    first_instance = MagicMock()
    second_instance = MagicMock()
    mock_user_scheduler_cls.side_effect = [first_instance, second_instance]

    scheduler = MultiUserScheduler(settings=MagicMock(), database=database)
    scheduler.start_user(1)
    scheduler.start_user(1)  # restart

    first_instance.stop.assert_called_once()
    second_instance.start.assert_called_once()
    assert scheduler.running_user_ids == [1]


@patch("src.scheduler.multi_user_scheduler.UserScheduler")
def test_is_user_running_reflects_scheduler_state(mock_user_scheduler_cls):
    database = MagicMock()
    database.get_user_profile.return_value = _profile(1)
    mock_instance = MagicMock()
    mock_instance.is_running = True
    mock_user_scheduler_cls.return_value = mock_instance

    scheduler = MultiUserScheduler(settings=MagicMock(), database=database)
    assert scheduler.is_user_running(1) is False  # not started yet

    scheduler.start_user(1)
    assert scheduler.is_user_running(1) is True
