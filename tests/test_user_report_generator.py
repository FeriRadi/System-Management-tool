from unittest.mock import MagicMock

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
from src.reminders.lifecycle import ReminderLifecycleStatus
from src.reporting.user_report_generator import UserReportGenerator
from src.users.models import SchedulerSettings, UserProfile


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
        database=DatabaseConfig(path="database/test.db", schema_file="database/schema.sql"),
        reports=ReportsConfig(output_folder="reports", formats=["html"], filename_prefix="report"),
        logging=LoggingConfig(),
        validation=ValidationConfig(allowed_statuses=["Completed", "In Progress", "Blocked"]), jira_sync=JiraSyncConfig(),
    )


def _profile():
    return UserProfile(
        user_id=1, username="farzad", jira_base_url="https://jira.example.com",
        jira_username="farzad.jira", jira_secret="secret", outlook_account="Outlook",
        report_recipient_email="farzad@example.com", workspace_path="users/farzad",
        scheduler=SchedulerSettings(),
    )


def _row(**overrides) -> dict:
    """Row of report data, as a plain dict (this is what
    ``_build_dataframe`` actually needs - ``dict(row)`` works identically
    on a real ``sqlite3.Row`` or on a plain dict). Deliberately NOT
    round-tripped through a real SQLite table: a TEXT-affinity column
    would convert an integer 0 to the string '0', which is truthy in
    Python and would silently break every falsy-flag check below.
    """
    base = {
        "employee": "Jane Doe", "jira_key": "SYS-231", "summary": "Fix it",
        "current_jira_status": "In Progress", "current_due_date": "2026-07-01",
        "reminder_id": "REM-20260711-001", "reminder_sent_time": "2026-07-11 08:00:00",
        "reported_status": "Completed", "requested_due_date": None, "comment": "Done",
        "parsed_is_valid": 1, "validation_warnings": "[]",
        "reply_time": "2026-07-11 10:00:00",
        "suggested_status": "Done", "suggested_due_date": None,
        "status_update_required": 1, "due_date_update_required": 0,
        "status_transition_valid": 1, "is_terminal_protected": 0,
        "has_conflict": 0, "conflict_details": None, "applied_at": None,
        "reply_received": "Yes",
    }
    base.update(overrides)
    return base


def test_generate_new_version_writes_files_and_saves_metadata(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = [_row()]
    database.list_reminders.return_value = []
    database.reserve_report_version.return_value = (42, 1)

    outlook_client = MagicMock()
    generator = UserReportGenerator(settings, database, _profile(), outlook_client=outlook_client)
    report_id = generator.generate_new_version(trigger_reason="scheduled")

    assert report_id == 42
    database.reserve_report_version.assert_called_once_with(1, "scheduled")
    database.finalize_report_files.assert_called_once()
    kwargs = database.finalize_report_files.call_args.kwargs
    assert kwargs["row_count"] == 1

    html_path = tmp_path / "users" / "farzad" / "reports" / "report_v1.html"
    xlsx_path = tmp_path / "users" / "farzad" / "reports" / "report_v1.xlsx"
    csv_path = tmp_path / "users" / "farzad" / "reports" / "report_v1.csv"
    assert html_path.exists()
    assert xlsx_path.exists()
    assert csv_path.exists()


def test_generate_new_version_emails_the_report_with_attachments(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = [_row()]
    database.list_reminders.return_value = []
    database.reserve_report_version.return_value = (1, 1)

    outlook_client = MagicMock()
    generator = UserReportGenerator(settings, database, _profile(), outlook_client=outlook_client)
    generator.generate_new_version(trigger_reason="new_reply")

    outlook_client.send_html_email.assert_called_once()
    call_kwargs = outlook_client.send_html_email.call_args.kwargs
    assert call_kwargs["to_email"] == "farzad@example.com"
    assert len(call_kwargs["attachments"]) == 2
    database.mark_report_emailed.assert_called_once_with(1, "farzad@example.com")


def test_generate_new_version_skips_emailing_when_disabled(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = [_row()]
    database.list_reminders.return_value = []
    database.reserve_report_version.return_value = (1, 1)

    outlook_client = MagicMock()
    generator = UserReportGenerator(settings, database, _profile(), outlook_client=outlook_client)
    generator.generate_new_version(trigger_reason="scheduled", email_report=False)

    outlook_client.send_html_email.assert_not_called()
    database.mark_report_emailed.assert_not_called()


def test_empty_report_still_generates_valid_files(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = []
    database.list_reminders.return_value = []
    database.reserve_report_version.return_value = (1, 1)

    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    generator.generate_new_version(trigger_reason="scheduled")

    kwargs = database.finalize_report_files.call_args.kwargs
    assert kwargs["row_count"] == 0


def test_validation_result_pending_reply_when_no_reply_yet(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = [_row(reported_status=None, parsed_is_valid=None)]
    database.list_reminders.return_value = []
    database.reserve_report_version.return_value = (1, 1)

    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    df = generator._build_dataframe(database.fetch_report_rows.return_value)

    assert df.iloc[0]["Validation Result"] == "Pending Reply"


def test_validation_result_invalid_includes_warnings(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    row = _row(parsed_is_valid=0, validation_warnings='["Status not in allowed list"]')
    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    df = generator._build_dataframe([row])

    assert "Invalid" in df.iloc[0]["Validation Result"]
    assert "Status not in allowed list" in df.iloc[0]["Validation Result"]


def test_stale_sent_reminder_advances_to_no_reply(tmp_path):
    from datetime import datetime, timedelta, timezone

    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = []
    database.reserve_report_version.return_value = (1, 1)

    old_sent_time = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=100)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    database.list_reminders.side_effect = lambda user_id, lifecycle_status=None: (
        [{"reminder_id": "REM-1", "sent_time": old_sent_time}] if lifecycle_status == "Sent" else []
    )

    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    generator.generate_new_version(trigger_reason="scheduled")

    database.transition_reminder_lifecycle.assert_any_call(1, "REM-1", ReminderLifecycleStatus.NO_REPLY)


def test_recently_sent_reminder_does_not_advance_to_no_reply(tmp_path):
    from datetime import datetime, timedelta, timezone

    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = []
    database.reserve_report_version.return_value = (1, 1)

    recent_sent_time = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    database.list_reminders.side_effect = lambda user_id, lifecycle_status=None: (
        [{"reminder_id": "REM-1", "sent_time": recent_sent_time}] if lifecycle_status == "Sent" else []
    )

    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    generator.generate_new_version(trigger_reason="scheduled")

    for call in database.transition_reminder_lifecycle.call_args_list:
        assert call[0][2] != ReminderLifecycleStatus.NO_REPLY


def test_replied_and_no_reply_reminders_advance_to_report_updated(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = []
    database.reserve_report_version.return_value = (1, 1)

    def _list_reminders(user_id, lifecycle_status=None):
        if lifecycle_status == "Replied":
            return [{"reminder_id": "REM-REPLIED", "sent_time": None}]
        if lifecycle_status == "No Reply":
            return [{"reminder_id": "REM-NOREPLY", "sent_time": None}]
        return []

    database.list_reminders.side_effect = _list_reminders

    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    generator.generate_new_version(trigger_reason="scheduled")

    database.transition_reminder_lifecycle.assert_any_call(1, "REM-REPLIED", ReminderLifecycleStatus.REPORT_UPDATED)
    database.transition_reminder_lifecycle.assert_any_call(1, "REM-NOREPLY", ReminderLifecycleStatus.REPORT_UPDATED)


def test_invalid_lifecycle_transition_during_report_generation_is_not_raised(tmp_path):
    from src.reminders.lifecycle import InvalidLifecycleTransitionError

    settings = _settings(tmp_path)
    database = MagicMock()
    database.fetch_report_rows.return_value = []
    database.reserve_report_version.return_value = (1, 1)
    database.list_reminders.side_effect = lambda user_id, lifecycle_status=None: (
        [{"reminder_id": "REM-1", "sent_time": None}] if lifecycle_status == "Replied" else []
    )
    database.transition_reminder_lifecycle.side_effect = InvalidLifecycleTransitionError("already closed")

    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    generator.generate_new_version(trigger_reason="scheduled")  # should not raise


def test_synchronization_recommendation_no_update_suggested(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    row = _row(status_update_required=0, due_date_update_required=0, has_conflict=0)
    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    df = generator._build_dataframe([row])

    assert df.iloc[0]["Synchronization Recommendation"] == "No Jira update suggested"


def test_synchronization_recommendation_suggests_status_update(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    row = _row(status_update_required=1, suggested_status="Done", applied_at=None, is_terminal_protected=0,
               status_transition_valid=1)
    generator = UserReportGenerator(settings, database, _profile(), outlook_client=MagicMock())
    df = generator._build_dataframe([row])

    assert "Suggest updating status to 'Done'" in df.iloc[0]["Synchronization Recommendation"]


def test_synchronization_recommendation_shows_applied_status():
    row = _row(status_update_required=1, suggested_status="Done", applied_at="2026-07-11 12:00:00")
    from src.reporting.user_report_generator import UserReportGenerator as G
    text = G._format_sync_recommendation(dict(row))
    assert "Status updated to 'Done'" in text


def test_synchronization_recommendation_shows_terminal_protection():
    row = _row(status_update_required=1, suggested_status="Done", is_terminal_protected=1, applied_at=None)
    from src.reporting.user_report_generator import UserReportGenerator as G
    text = G._format_sync_recommendation(dict(row))
    assert "terminal status protection" in text


def test_synchronization_recommendation_shows_conflict_first():
    row = _row(has_conflict=1, conflict_details="status changed", status_update_required=0, due_date_update_required=0)
    from src.reporting.user_report_generator import UserReportGenerator as G
    text = G._format_sync_recommendation(dict(row))
    assert text.startswith("CONFLICT")
    assert "status changed" in text
