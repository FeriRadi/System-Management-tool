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
from src.jira.client import JiraClientError
from src.jira.suggestion_service import JiraSuggestionService
from src.models.domain import JiraIssue, ParsedUpdate


def _make_settings(tmp_path, **sync_overrides):
    return Settings(
        project_root=tmp_path,
        jira_base_url="https://jira.example.com",
        jira_username="user",
        jira_api_token="token",

        jira=JiraConfig(fields=["key"]),
        outlook=OutlookConfig(),
        email=EmailConfig(
            subject_prefix="[Jira Reminder]",
            reminder_id_prefix="REM",
            template_file="templates/reminder_email.html",
            sender_display_name="Bot",
        ),
        schedule=ScheduleConfig(
            send_reminders_day="saturday",
            send_reminders_time="08:00",
            process_replies_day="saturday",
            process_replies_time="16:00",
        ),
        database=DatabaseConfig(path="database/test.db", schema_file="database/schema.sql"),
        reports=ReportsConfig(output_folder="reports", formats=["html"], filename_prefix="report"),
        logging=LoggingConfig(),
        validation=ValidationConfig(allowed_statuses=["Completed", "In Progress", "Blocked"]),
        jira_sync=JiraSyncConfig(
            status_mapping={"Completed": "Done", "In Progress": "In Progress", "Blocked": "Blocked"},
            **sync_overrides,
        ),
    )


def _issue(status="In Progress", due_date="2026-07-01"):
    return JiraIssue(
        jira_key="SYS-231", summary="Fix the thing", due_date=due_date,
        assignee_email="jane@example.com", assignee_display_name="Jane Doe",
        status=status, resolution=None,
    )


def test_suggestion_never_calls_any_jira_write_method(tmp_path):
    """The service must ONLY call read methods - this is the core
    architectural guarantee of Module 2."""
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}
    service = JiraSuggestionService(settings, jira_client)

    update = ParsedUpdate(jira_key="SYS-231", status="Completed", requested_due_date="2026-07-20")
    service.compute_suggestion("SYS-231", update)

    jira_client.execute_transition.assert_not_called()
    jira_client.update_due_date.assert_not_called()
    jira_client.add_comment.assert_not_called()


def test_status_already_matches_no_update_required(tmp_path):
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Done")
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion("SYS-231", ParsedUpdate(jira_key="SYS-231", status="Completed"))

    assert suggestion["current_status"] == "Done"
    assert suggestion["suggested_status"] == "Done"
    assert suggestion["status_update_required"] is False
    jira_client.find_transition_to_status.assert_not_called()


def test_valid_transition_is_flagged_valid_with_id(tmp_path):
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion("SYS-231", ParsedUpdate(jira_key="SYS-231", status="Completed"))

    assert suggestion["status_update_required"] is True
    assert suggestion["status_transition_valid"] is True
    assert suggestion["status_transition_id"] == "31"


def test_no_valid_transition_is_flagged_invalid(tmp_path):
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Open")
    jira_client.find_transition_to_status.return_value = None
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion("SYS-231", ParsedUpdate(jira_key="SYS-231", status="Completed"))

    assert suggestion["status_update_required"] is True
    assert suggestion["status_transition_valid"] is False
    assert suggestion["status_transition_id"] is None


def test_terminal_status_is_flagged_protected_and_skips_transition_check(tmp_path):
    settings = _make_settings(tmp_path)  # allow_terminal_status_override defaults False
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Cancelled")
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion("SYS-231", ParsedUpdate(jira_key="SYS-231", status="In Progress"))

    assert suggestion["is_terminal_protected"] is True
    assert suggestion["status_update_required"] is True
    assert suggestion["status_transition_valid"] is None  # never checked
    jira_client.find_transition_to_status.assert_not_called()


def test_terminal_override_enabled_checks_transition_normally(tmp_path):
    settings = _make_settings(tmp_path, allow_terminal_status_override=True)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Cancelled")
    jira_client.find_transition_to_status.return_value = {"id": "5", "name": "Reopen", "to_status_name": "In Progress"}
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion("SYS-231", ParsedUpdate(jira_key="SYS-231", status="In Progress"))

    assert suggestion["is_terminal_protected"] is False
    assert suggestion["status_transition_valid"] is True


def test_unmapped_employee_status_produces_no_status_suggestion(tmp_path):
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Open")
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion("SYS-231", ParsedUpdate(jira_key="SYS-231", status="SomeUnmapped"))

    assert suggestion["suggested_status"] is None
    assert suggestion["status_update_required"] is False


def test_due_date_matches_no_update_required(tmp_path):
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(due_date="2026-07-15")
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion(
        "SYS-231", ParsedUpdate(jira_key="SYS-231", requested_due_date="2026-07-15")
    )

    assert suggestion["due_date_update_required"] is False


def test_due_date_difference_is_flagged(tmp_path):
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(due_date="2026-07-01")
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion(
        "SYS-231", ParsedUpdate(jira_key="SYS-231", requested_due_date="2026-07-20")
    )

    assert suggestion["due_date_update_required"] is True
    assert suggestion["suggested_due_date"] == "2026-07-20"


def test_sync_disabled_features_produce_no_suggestions(tmp_path):
    settings = _make_settings(tmp_path, enable_status_sync=False, enable_due_date_sync=False)
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue()
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion(
        "SYS-231", ParsedUpdate(jira_key="SYS-231", status="Completed", requested_due_date="2026-07-20")
    )

    assert suggestion["status_update_required"] is False
    assert suggestion["suggested_status"] is None
    assert suggestion["due_date_update_required"] is False
    assert suggestion["suggested_due_date"] is None


def test_get_issue_error_returns_empty_suggestion_without_raising(tmp_path):
    settings = _make_settings(tmp_path)
    jira_client = MagicMock()
    jira_client.get_issue.side_effect = JiraClientError("boom")
    service = JiraSuggestionService(settings, jira_client)

    suggestion = service.compute_suggestion("SYS-231", ParsedUpdate(jira_key="SYS-231", status="Completed"))

    assert suggestion["current_status"] is None
    assert suggestion["status_update_required"] is False
