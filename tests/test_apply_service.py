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
from src.manual_apply.apply_service import ApplyUpdatesService
from src.models.domain import JiraIssue
from src.users.models import SchedulerSettings, UserProfile


def _settings(tmp_path, **sync_overrides):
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
        validation=ValidationConfig(allowed_statuses=["Completed", "In Progress", "Blocked"]),
        jira_sync=JiraSyncConfig(**sync_overrides),
    )


def _profile():
    return UserProfile(
        user_id=1, username="farzad", jira_base_url="https://jira.example.com",
        jira_username="farzad.jira", jira_secret="secret", outlook_account="Outlook",
        report_recipient_email="farzad@example.com", workspace_path="users/farzad",
        scheduler=SchedulerSettings(),
    )


def _suggestion_row(
    suggestion_id=1, jira_key="SYS-231", update_id=10, applied_at=None,
    current_status="In Progress", suggested_status="Done", status_update_required=True,
    current_due_date=None, suggested_due_date=None, due_date_update_required=False,
    is_terminal_protected=False,
):
    return {
        "suggestion_id": suggestion_id, "jira_key": jira_key, "update_id": update_id,
        "applied_at": applied_at, "current_status": current_status, "suggested_status": suggested_status,
        "status_update_required": status_update_required, "current_due_date": current_due_date,
        "suggested_due_date": suggested_due_date, "due_date_update_required": due_date_update_required,
        "is_terminal_protected": is_terminal_protected,
    }


def _issue(status="In Progress", due_date=None):
    return JiraIssue(
        jira_key="SYS-231", summary="Fix it", due_date=due_date, assignee_email="jane@example.com",
        assignee_display_name="Jane Doe", status=status, resolution=None,
    )


def _service(settings, database, jira_client):
    return ApplyUpdatesService(
        settings, database, _profile(), jira_client=jira_client, report_generator=MagicMock()
    )


def test_already_applied_is_idempotent_and_touches_no_jira(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row(applied_at="2026-07-11 10:00:00")
    jira_client = MagicMock()

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].outcome == "already_applied"
    jira_client.get_issue.assert_not_called()
    jira_client.execute_transition.assert_not_called()


def test_not_found_suggestion(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = None

    service = _service(settings, database, MagicMock())
    outcomes = service.apply_selected([999])

    assert outcomes[0].outcome == "not_found"


def test_conflict_when_live_status_differs_from_snapshot(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row(current_status="In Progress")
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Blocked")  # changed since suggestion computed

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].outcome == "conflict"
    database.mark_suggestion_conflict.assert_called_once()
    jira_client.execute_transition.assert_not_called()
    database.mark_suggestion_applied.assert_not_called()


def test_conflict_when_live_due_date_differs_from_snapshot(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row(
        current_status="In Progress", current_due_date="2026-07-01", status_update_required=False,
    )
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress", due_date="2026-07-05")  # changed

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].outcome == "conflict"


def test_no_conflict_applies_valid_transition(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row()
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].outcome == "applied"
    assert outcomes[0].status_action == "updated"
    jira_client.execute_transition.assert_called_once_with("SYS-231", "31")
    database.mark_suggestion_applied.assert_called_once()


def test_terminal_protected_status_is_not_applied(tmp_path):
    settings = _settings(tmp_path)  # allow_terminal_status_override defaults False
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row(
        current_status="Cancelled", is_terminal_protected=True
    )
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Cancelled")

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].status_action == "skipped_terminal"
    jira_client.find_transition_to_status.assert_not_called()
    jira_client.execute_transition.assert_not_called()


def test_terminal_override_enabled_allows_apply(tmp_path):
    settings = _settings(tmp_path, allow_terminal_status_override=True)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row(
        current_status="Cancelled", is_terminal_protected=True
    )
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="Cancelled")
    jira_client.find_transition_to_status.return_value = {"id": "5", "name": "Reopen", "to_status_name": "Done"}

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].status_action == "updated"


def test_no_valid_transition_at_apply_time_is_skipped(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row()
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = None  # no longer available

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].status_action == "skipped_no_transition"
    jira_client.execute_transition.assert_not_called()


def test_due_date_is_applied_when_required(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row(
        status_update_required=False, due_date_update_required=True,
        suggested_due_date="2026-07-20", current_due_date="2026-07-01",
    )
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress", due_date="2026-07-01")

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].due_date_action == "updated"
    jira_client.update_due_date.assert_called_once_with("SYS-231", "2026-07-20")


def test_transition_execution_failure_is_reported_as_error(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row()
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}
    jira_client.execute_transition.side_effect = JiraClientError("boom")

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].status_action == "error"


def test_reminder_is_closed_when_all_its_suggestions_are_applied(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row()
    database.get_reminder_id_for_update.return_value = "REM-20260711-001"
    database.all_suggestions_applied_for_reminder.return_value = True
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}

    service = _service(settings, database, jira_client)
    service.apply_selected([1])

    database.transition_reminder_lifecycle.assert_called_once()
    args = database.transition_reminder_lifecycle.call_args[0]
    assert args[1] == "REM-20260711-001"
    assert args[2].value == "Closed"


def test_reminder_not_closed_when_other_suggestions_still_pending(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row()
    database.get_reminder_id_for_update.return_value = "REM-20260711-001"
    database.all_suggestions_applied_for_reminder.return_value = False
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}

    service = _service(settings, database, jira_client)
    service.apply_selected([1])

    database.transition_reminder_lifecycle.assert_not_called()


def test_apply_triggers_report_generation_when_something_was_updated(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row()
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}
    report_generator = MagicMock()

    service = ApplyUpdatesService(
        settings, database, _profile(), jira_client=jira_client, report_generator=report_generator
    )
    service.apply_selected([1])

    report_generator.generate_new_version.assert_called_once_with(trigger_reason="manual_update")


def test_apply_does_not_trigger_report_generation_when_nothing_changed(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row(applied_at="2026-07-11 10:00:00")
    report_generator = MagicMock()

    service = ApplyUpdatesService(
        settings, database, _profile(), jira_client=MagicMock(), report_generator=report_generator
    )
    service.apply_selected([1])

    report_generator.generate_new_version.assert_not_called()


def test_get_issue_failure_is_reported_as_error_without_writing(tmp_path):
    settings = _settings(tmp_path)
    database = MagicMock()
    database.get_suggestion_by_id.return_value = _suggestion_row()
    jira_client = MagicMock()
    jira_client.get_issue.side_effect = JiraClientError("unreachable")

    service = _service(settings, database, jira_client)
    outcomes = service.apply_selected([1])

    assert outcomes[0].outcome == "error"
    database.mark_suggestion_applied.assert_not_called()
    database.mark_suggestion_conflict.assert_not_called()


def test_running_apply_twice_never_calls_execute_transition_twice(tmp_path):
    """Core idempotency guarantee: applying the same suggestion twice
    must never result in two Jira writes."""
    settings = _settings(tmp_path)
    database = MagicMock()
    row = _suggestion_row()
    database.get_suggestion_by_id.return_value = row
    database.get_reminder_id_for_update.return_value = None
    jira_client = MagicMock()
    jira_client.get_issue.return_value = _issue(status="In Progress")
    jira_client.find_transition_to_status.return_value = {"id": "31", "name": "Close", "to_status_name": "Done"}

    service = _service(settings, database, jira_client)
    service.apply_selected([1])
    assert jira_client.execute_transition.call_count == 1

    # Second call: simulate the DB now reflecting "already applied".
    database.get_suggestion_by_id.return_value = {**row, "applied_at": "2026-07-11 10:05:00"}
    service.apply_selected([1])

    assert jira_client.execute_transition.call_count == 1  # unchanged
