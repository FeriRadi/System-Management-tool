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
from src.users.models import SchedulerSettings, UserProfile
from src.workflows.reply_polling_workflow import UserReplyPollingWorkflow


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


def _update_row(update_id=1, jira_key="SYS-231", status="Completed", is_valid=1):
    return {
        "update_id": update_id, "jira_key": jira_key, "status": status,
        "requested_due_date": None, "comment": None, "is_valid": is_valid,
    }


def test_no_new_replies_skips_suggestion_computation(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.return_value = iter([])

    reply_matcher = MagicMock()
    reply_matcher.process_messages.return_value = 0

    suggestion_service = MagicMock()

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=reply_matcher, suggestion_service=suggestion_service,
        report_generator=MagicMock(),
    )
    processed = workflow.run()

    assert processed == 0
    suggestion_service.compute_suggestion.assert_not_called()


def test_new_reply_triggers_suggestion_computation_for_its_updates(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()
    # First call (before): empty. Second call (after matching): one new entry.
    database.known_reply_entry_ids.side_effect = [set(), {"entry-1"}]
    database.list_replies.return_value = [{"reply_id": 42, "entry_id": "entry-1"}]
    database.list_parsed_updates_for_reply.return_value = [_update_row()]

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.return_value = iter([MagicMock()])

    reply_matcher = MagicMock()
    reply_matcher.process_messages.return_value = 1

    suggestion_service = MagicMock()
    suggestion_service.compute_suggestion.return_value = {"jira_key": "SYS-231"}

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=reply_matcher, suggestion_service=suggestion_service,
        report_generator=MagicMock(),
    )
    processed = workflow.run()

    assert processed == 1
    suggestion_service.compute_suggestion.assert_called_once()
    database.save_suggested_update.assert_called_once_with(1, 1, {"jira_key": "SYS-231"})


def test_invalid_parsed_update_skips_suggestion_computation(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()
    database.known_reply_entry_ids.side_effect = [set(), {"entry-1"}]
    database.list_replies.return_value = [{"reply_id": 42, "entry_id": "entry-1"}]
    database.list_parsed_updates_for_reply.return_value = [_update_row(is_valid=0)]

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.return_value = iter([MagicMock()])
    reply_matcher = MagicMock()
    reply_matcher.process_messages.return_value = 1
    suggestion_service = MagicMock()

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=reply_matcher, suggestion_service=suggestion_service,
        report_generator=MagicMock(),
    )
    workflow.run()

    suggestion_service.compute_suggestion.assert_not_called()


def test_outlook_read_failure_is_handled_gracefully(tmp_path):
    from src.outlook.client import OutlookClientError

    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.side_effect = OutlookClientError("mailbox unavailable")

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=MagicMock(), suggestion_service=MagicMock(), report_generator=MagicMock(),
    )
    processed = workflow.run()

    assert processed == 0
    database.finish_execution_log.assert_called_once()
    args = database.finish_execution_log.call_args[0]
    assert args[1] == "FAILED"


def test_new_replies_trigger_report_generation(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()
    database.known_reply_entry_ids.side_effect = [set(), {"entry-1"}]
    database.list_replies.return_value = [{"reply_id": 42, "entry_id": "entry-1"}]
    database.list_parsed_updates_for_reply.return_value = [_update_row()]

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.return_value = iter([MagicMock()])
    reply_matcher = MagicMock()
    reply_matcher.process_messages.return_value = 1
    suggestion_service = MagicMock()
    suggestion_service.compute_suggestion.return_value = {"jira_key": "SYS-231"}
    report_generator = MagicMock()

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=reply_matcher, suggestion_service=suggestion_service,
        report_generator=report_generator,
    )
    workflow.run()

    report_generator.generate_new_version.assert_called_once_with(trigger_reason="new_reply")


def test_no_new_replies_does_not_trigger_report_generation(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.return_value = iter([])
    reply_matcher = MagicMock()
    reply_matcher.process_messages.return_value = 0
    report_generator = MagicMock()

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=reply_matcher, suggestion_service=MagicMock(),
        report_generator=report_generator,
    )
    workflow.run()

    report_generator.generate_new_version.assert_not_called()


def test_report_generation_failure_does_not_fail_the_job(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()
    database.known_reply_entry_ids.side_effect = [set(), {"entry-1"}]
    database.list_replies.return_value = [{"reply_id": 42, "entry_id": "entry-1"}]
    database.list_parsed_updates_for_reply.return_value = [_update_row()]

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.return_value = iter([MagicMock()])
    reply_matcher = MagicMock()
    reply_matcher.process_messages.return_value = 1
    suggestion_service = MagicMock()
    suggestion_service.compute_suggestion.return_value = {"jira_key": "SYS-231"}
    report_generator = MagicMock()
    report_generator.generate_new_version.side_effect = RuntimeError("disk full")

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=reply_matcher, suggestion_service=suggestion_service,
        report_generator=report_generator,
    )
    processed = workflow.run()  # should not raise

    assert processed == 1
    from src.jira.client import JiraClientError

    settings = _settings(tmp_path)
    profile = _profile()
    database = MagicMock()
    database.known_reply_entry_ids.side_effect = [set(), {"entry-1"}]
    database.list_replies.return_value = [{"reply_id": 42, "entry_id": "entry-1"}]
    database.list_parsed_updates_for_reply.return_value = [
        _update_row(update_id=1, jira_key="SYS-1"),
        _update_row(update_id=2, jira_key="SYS-2"),
    ]

    outlook_client = MagicMock()
    outlook_client.iter_recent_inbox_messages.return_value = iter([MagicMock()])
    reply_matcher = MagicMock()
    reply_matcher.process_messages.return_value = 1

    suggestion_service = MagicMock()
    suggestion_service.compute_suggestion.side_effect = [JiraClientError("boom"), {"jira_key": "SYS-2"}]

    workflow = UserReplyPollingWorkflow(
        settings, database, profile, jira_client=MagicMock(), outlook_client=outlook_client,
        reply_matcher=reply_matcher, suggestion_service=suggestion_service,
        report_generator=MagicMock(),
    )
    workflow.run()

    assert suggestion_service.compute_suggestion.call_count == 2
    database.save_suggested_update.assert_called_once()  # only the successful one persisted
