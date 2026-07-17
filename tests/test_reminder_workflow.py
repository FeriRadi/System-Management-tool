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
from src.models.domain import JiraIssue
from src.users.models import JiraProjectConfig, SchedulerSettings, UserProfile
from src.workflows.reminder_workflow import UserReminderWorkflow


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


def _profile(projects):
    return UserProfile(
        user_id=1, username="farzad", jira_base_url="https://jira.example.com",
        jira_username="farzad.jira", jira_secret="secret", outlook_account="Outlook",
        report_recipient_email="farzad@example.com", workspace_path="users/farzad",
        jira_projects=projects, scheduler=SchedulerSettings(),
    )


def _issue(key, assignee_email="jane@example.com", assignee_name="Jane Doe"):
    return JiraIssue(
        jira_key=key, summary="Fix it", due_date="2026-07-01", assignee_email=assignee_email,
        assignee_display_name=assignee_name, status="Open", resolution=None,
    )


def test_project_without_jql_is_skipped_with_warning(tmp_path, caplog):
    settings = _settings(tmp_path)
    profile = _profile([JiraProjectConfig(project_key="SACU2802", jql_query=None)])
    database = MagicMock()
    database.count_reminders_sent_today.return_value = 0
    jira_client = MagicMock()
    outlook_client = MagicMock()

    workflow = UserReminderWorkflow(settings, database, profile, jira_client=jira_client, outlook_client=outlook_client)
    with caplog.at_level("WARNING"):
        sent = workflow.run()

    assert sent == 0
    jira_client.search.assert_not_called()
    assert any("no JQL configured" in message for message in caplog.messages)


def test_disabled_project_is_skipped_without_search(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile([JiraProjectConfig(project_key="SACU2802", jql_query="project = SACU2802", is_enabled=False)])
    database = MagicMock()
    database.count_reminders_sent_today.return_value = 0
    jira_client = MagicMock()
    outlook_client = MagicMock()

    workflow = UserReminderWorkflow(settings, database, profile, jira_client=jira_client, outlook_client=outlook_client)
    workflow.run()

    jira_client.search.assert_not_called()


def test_issues_are_grouped_by_assignee_one_email_each(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile([JiraProjectConfig(project_key="SYS", jql_query="project = SYS")])
    database = MagicMock()
    database.count_reminders_sent_today.return_value = 0

    jira_client = MagicMock()
    jira_client.search.return_value = [
        _issue("SYS-1", "jane@example.com", "Jane Doe"),
        _issue("SYS-2", "jane@example.com", "Jane Doe"),
        _issue("SYS-3", "john@example.com", "John Smith"),
    ]
    outlook_client = MagicMock()
    outlook_client.send_html_email.return_value = ("entry-1", "conv-1", "idx-1")

    workflow = UserReminderWorkflow(settings, database, profile, jira_client=jira_client, outlook_client=outlook_client)
    sent = workflow.run()

    assert sent == 2  # one email per assignee
    assert outlook_client.send_html_email.call_count == 2
    assert database.save_reminder.call_count == 2
    database.save_jira_tasks.assert_called_once()


def test_jira_search_failure_for_one_project_does_not_block_others(tmp_path):
    from src.jira.client import JiraClientError

    settings = _settings(tmp_path)
    profile = _profile([
        JiraProjectConfig(project_key="BAD", jql_query="project = BAD"),
        JiraProjectConfig(project_key="GOOD", jql_query="project = GOOD"),
    ])
    database = MagicMock()
    database.count_reminders_sent_today.return_value = 0

    jira_client = MagicMock()
    jira_client.search.side_effect = [
        JiraClientError("boom"),
        [_issue("GOOD-1")],
    ]
    outlook_client = MagicMock()
    outlook_client.send_html_email.return_value = ("e", "c", "i")

    workflow = UserReminderWorkflow(settings, database, profile, jira_client=jira_client, outlook_client=outlook_client)
    sent = workflow.run()

    assert sent == 1
    assert jira_client.search.call_count == 2


def test_reminder_id_sequence_accounts_for_reminders_already_sent_today(tmp_path):
    settings = _settings(tmp_path)
    profile = _profile([JiraProjectConfig(project_key="SYS", jql_query="project = SYS")])
    database = MagicMock()
    database.count_reminders_sent_today.return_value = 5  # 5 already sent today

    jira_client = MagicMock()
    jira_client.search.return_value = [_issue("SYS-1")]
    outlook_client = MagicMock()
    outlook_client.send_html_email.return_value = ("e", "c", "i")

    workflow = UserReminderWorkflow(settings, database, profile, jira_client=jira_client, outlook_client=outlook_client)
    workflow.run()

    saved_reminder = database.save_reminder.call_args[0][1]
    assert saved_reminder.reminder_id.endswith("-006")  # 5 + 1


def test_outlook_send_failure_is_logged_and_does_not_stop_other_sends(tmp_path):
    from src.outlook.client import OutlookClientError

    settings = _settings(tmp_path)
    profile = _profile([JiraProjectConfig(project_key="SYS", jql_query="project = SYS")])
    database = MagicMock()
    database.count_reminders_sent_today.return_value = 0

    jira_client = MagicMock()
    jira_client.search.return_value = [
        _issue("SYS-1", "jane@example.com", "Jane Doe"),
        _issue("SYS-2", "john@example.com", "John Smith"),
    ]
    outlook_client = MagicMock()
    outlook_client.send_html_email.side_effect = [OutlookClientError("failed"), ("e", "c", "i")]

    workflow = UserReminderWorkflow(settings, database, profile, jira_client=jira_client, outlook_client=outlook_client)
    sent = workflow.run()

    assert sent == 1  # one failed, one succeeded
