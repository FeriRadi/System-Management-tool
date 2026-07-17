import threading
from unittest.mock import MagicMock, patch

import pytest

from src.config_loader import (
    DatabaseConfig,
    EmailConfig,
    JiraConfig,
    JiraSyncConfig,
    LoggingConfig,
    OutlookConfig,
    ReportsConfig,
    ScheduleConfig,
    Settings,
    ValidationConfig,
)
from src.service_runner import BackgroundService


def _settings(tmp_path):
    return Settings(
        project_root=tmp_path,
        jira_base_url="https://jira.example.com",
        jira_username="svc",
        jira_api_token="tok",

        jira=JiraConfig(fields=["key"]),
        outlook=OutlookConfig(),
        email=EmailConfig(
            subject_prefix="[Jira Reminder]", reminder_id_prefix="REM",
            template_file="templates/reminder_email.html", sender_display_name="Bot",
        ),
        schedule=ScheduleConfig(
            send_reminders_day="saturday", send_reminders_time="08:00",
            process_replies_day="saturday", process_replies_time="16:00",
        ),
        database=DatabaseConfig(path="database/test_service.db", schema_file="database/schema.sql"),
        reports=ReportsConfig(output_folder="reports", formats=["html"], filename_prefix="report"),
        logging=LoggingConfig(),
        validation=ValidationConfig(allowed_statuses=["Completed", "In Progress", "Blocked"]), jira_sync=JiraSyncConfig(),
    )


@patch("src.service_runner.MultiUserScheduler")
@patch("src.service_runner.CentralDatabase")
def test_start_initializes_schema_and_starts_scheduler(mock_db_cls, mock_scheduler_cls, tmp_path):
    mock_db = MagicMock()
    mock_db_cls.return_value = mock_db
    mock_scheduler = MagicMock()
    mock_scheduler.running_user_ids = [1, 2]
    mock_scheduler_cls.return_value = mock_scheduler

    service = BackgroundService(settings=_settings(tmp_path))
    service.start()

    mock_db.initialize_schema.assert_called_once()
    mock_scheduler.start_all.assert_called_once()
    mock_db.start_execution_log.assert_called_once_with("service", user_id=None)


@patch("src.service_runner.MultiUserScheduler")
@patch("src.service_runner.CentralDatabase")
def test_stop_is_safe_even_without_start(mock_db_cls, mock_scheduler_cls, tmp_path):
    mock_scheduler = MagicMock()
    mock_scheduler_cls.return_value = mock_scheduler

    service = BackgroundService(settings=_settings(tmp_path))
    service.stop()  # should not raise even though start() was never called

    mock_scheduler.stop_all.assert_called_once()


@patch("src.service_runner.MultiUserScheduler")
@patch("src.service_runner.CentralDatabase")
def test_stop_finishes_the_service_execution_log(mock_db_cls, mock_scheduler_cls, tmp_path):
    mock_db = MagicMock()
    mock_db.start_execution_log.return_value = 99
    mock_db_cls.return_value = mock_db
    mock_scheduler_cls.return_value = MagicMock()

    service = BackgroundService(settings=_settings(tmp_path))
    service.start()
    service.stop()

    mock_db.finish_execution_log.assert_called_once_with(99, "SUCCESS", "Service stopped")


@patch("src.service_runner.MultiUserScheduler")
@patch("src.service_runner.CentralDatabase")
def test_run_forever_blocks_until_stop_is_called(mock_db_cls, mock_scheduler_cls, tmp_path):
    mock_db_cls.return_value = MagicMock()
    mock_scheduler_cls.return_value = MagicMock()

    service = BackgroundService(settings=_settings(tmp_path))
    service.start()

    def _stop_after_delay():
        service.stop()

    timer = threading.Timer(0.1, _stop_after_delay)
    timer.start()

    # Should return once stop() is called from the timer thread, not hang.
    service.run_forever()
    timer.join()
