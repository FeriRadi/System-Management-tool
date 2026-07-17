from unittest.mock import MagicMock, patch

import pytest

import admin_cli
from src.users.models import WeeklyScheduleEntry


def test_parse_schedule_entries_valid():
    entries = admin_cli._parse_schedule_entries(["saturday:08:00", "tuesday:09:00"])
    assert entries == [
        WeeklyScheduleEntry(day="saturday", time="08:00"),
        WeeklyScheduleEntry(day="tuesday", time="09:00"),
    ]


def test_parse_schedule_entries_invalid_format_raises():
    with pytest.raises(ValueError):
        admin_cli._parse_schedule_entries(["not-valid"])


def test_resolve_user_id_by_user_id():
    args = MagicMock(user_id=5, username=None)
    database = MagicMock()
    assert admin_cli._resolve_user_id(database, args) == 5


def test_resolve_user_id_by_username():
    args = MagicMock(user_id=None, username="farzad")
    database = MagicMock()
    database.list_users_summary.return_value = [{"user_id": 3, "username": "farzad"}]
    assert admin_cli._resolve_user_id(database, args) == 3


def test_resolve_user_id_unknown_username_returns_none():
    args = MagicMock(user_id=None, username="ghost")
    database = MagicMock()
    database.list_users_summary.return_value = [{"user_id": 3, "username": "farzad"}]
    assert admin_cli._resolve_user_id(database, args) is None


def test_prompt_hidden_confirm_mismatch_raises(monkeypatch):
    values = iter(["secret1", "secret2"])
    monkeypatch.setattr("getpass.getpass", lambda _prompt: next(values))
    with pytest.raises(ValueError):
        admin_cli._prompt_hidden("Application password", confirm=True)


def test_prompt_hidden_confirm_match_succeeds(monkeypatch):
    values = iter(["secret1", "secret1"])
    monkeypatch.setattr("getpass.getpass", lambda _prompt: next(values))
    assert admin_cli._prompt_hidden("Application password", confirm=True) == "secret1"


def test_prompt_hidden_rejects_empty(monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda _prompt: "")
    with pytest.raises(ValueError):
        admin_cli._prompt_hidden("Jira secret")


def test_build_parser_create_user_requires_all_fields():
    parser = admin_cli.build_parser()
    args = parser.parse_args([
        "create-user", "--username", "farzad", "--jira-url", "https://jira.example.com",
        "--jira-username", "farzad.jira", "--report-email", "farzad@example.com",
        "--outlook-account", "Outlook",
    ])
    assert args.username == "farzad"
    assert args.timezone == "UTC"  # default


def test_build_parser_user_selector_is_mutually_exclusive():
    parser = admin_cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["list-projects", "--user-id", "1", "--username", "farzad"])


def test_cmd_create_user_calls_database_and_creates_workspace(tmp_path, monkeypatch):
    from src.config_loader import (
        DatabaseConfig, EmailConfig, JiraConfig, JiraSyncConfig, LoggingConfig,
        OutlookConfig, ReportsConfig, ScheduleConfig, Settings, ValidationConfig,
    )

    settings = Settings(
        project_root=tmp_path,
        jira_base_url="https://jira.example.com", jira_username="svc", jira_api_token="tok",
        jira=JiraConfig(fields=["key"]), outlook=OutlookConfig(),
        email=EmailConfig(subject_prefix="[Jira Reminder]", reminder_id_prefix="REM",
                           template_file="templates/reminder_email.html", sender_display_name="Bot"),
        schedule=ScheduleConfig(send_reminders_day="saturday", send_reminders_time="08:00",
                                 process_replies_day="saturday", process_replies_time="16:00"),
        database=DatabaseConfig(path="database/test.db", schema_file="database/schema.sql"),
        reports=ReportsConfig(output_folder="reports", formats=["html"], filename_prefix="report"),
        logging=LoggingConfig(), validation=ValidationConfig(allowed_statuses=["Completed"]),
        jira_sync=JiraSyncConfig(),
    )

    values = iter(["app-pass", "app-pass", "jira-secret"])
    monkeypatch.setattr("getpass.getpass", lambda _prompt: next(values))

    database = MagicMock()
    database.create_user.return_value = 1

    args = MagicMock(
        username="farzad", jira_url="https://jira.example.com", jira_username="farzad.jira",
        report_email="farzad@example.com", outlook_account="Outlook", timezone="UTC",
    )
    result = admin_cli.cmd_create_user(args, database, settings)

    assert result == 0
    database.create_user.assert_called_once()
    kwargs = database.create_user.call_args.kwargs
    assert kwargs["app_password"] == "app-pass"
    assert kwargs["jira_secret"] == "jira-secret"
    assert (tmp_path / "users" / "farzad" / "reports").exists()


def test_cmd_list_suggestions_shows_conflict_flag(capsys):
    database = MagicMock()
    database.get_pending_suggestions.return_value = [
        {
            "suggestion_id": 1, "jira_key": "SYS-231", "current_status": "In Progress",
            "suggested_status": "Done", "status_update_required": 1,
            "current_due_date": None, "suggested_due_date": None, "due_date_update_required": 0,
            "has_conflict": 1, "conflict_details": "status changed",
        }
    ]
    args = MagicMock(user_id=1, username=None)
    result = admin_cli.cmd_list_suggestions(args, database)

    assert result == 0
    captured = capsys.readouterr()
    assert "CONFLICT" in captured.out
    assert "status changed" in captured.out


@patch("admin_cli.ApplyUpdatesService")
def test_cmd_apply_updates_parses_comma_separated_ids(mock_service_cls):
    from src.models.domain import ApplyOutcome

    database = MagicMock()
    database.get_user_profile.return_value = MagicMock()
    mock_service = MagicMock()
    mock_service.apply_selected.return_value = [
        ApplyOutcome(suggestion_id=1, jira_key="SYS-1", outcome="applied", status_action="updated"),
        ApplyOutcome(suggestion_id=2, jira_key="SYS-2", outcome="already_applied"),
    ]
    mock_service_cls.return_value = mock_service

    args = MagicMock(user_id=1, username=None, suggestion_ids="1,2")
    result = admin_cli.cmd_apply_updates(args, database, MagicMock())

    assert result == 0
    mock_service.apply_selected.assert_called_once_with([1, 2])


def test_cmd_run_reminders_now_reports_user_not_found():
    database = MagicMock()
    database.get_user_profile.return_value = None
    args = MagicMock(user_id=99, username=None)

    result = admin_cli.cmd_run_reminders_now(args, database, MagicMock())

    assert result == 1
