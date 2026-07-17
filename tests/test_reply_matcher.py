from datetime import datetime, timedelta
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
from src.outlook.client import OutlookMessage
from src.outlook.reply_matcher import ReplyMatcher
from src.reminders.lifecycle import InvalidLifecycleTransitionError


def _make_settings(tmp_path):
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
        jira_sync=JiraSyncConfig(),
    )


VALID_BODY = """Task Update

Employee: Jane Doe
Date: 2026-07-12

| Jira Key | Status | Requested Due Date | Comment |
| SYS-231 | Completed | - | Completed yesterday |
"""


def _message(entry_id="e1", conversation_id="conv-1", subject="RE: Overdue tasks", body=VALID_BODY):
    return OutlookMessage(
        entry_id=entry_id, conversation_id=conversation_id, conversation_index="idx-1",
        subject=subject, sender_email="jane@example.com", received_time=datetime.now(),
        body=body, html_body=f"<p>{body}</p>",
    )


def _reminder_row(reminder_id="REM-20260711-001", conversation_id="conv-1", jira_keys="SYS-231"):
    return {"reminder_id": reminder_id, "conversation_id": conversation_id, "jira_keys": jira_keys}


def test_matches_by_conversation_id(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()
    database.get_reminder_by_conversation_id.return_value = _reminder_row()
    database.save_reply.return_value = 1
    database.save_parsed_updates.return_value = [1]

    matcher = ReplyMatcher(settings, database)
    count = matcher.process_messages(user_id=1, messages=[_message()])

    assert count == 1
    database.get_reminder_by_conversation_id.assert_called_once_with(1, "conv-1")
    database.save_reply.assert_called_once()
    database.mark_reply_processed.assert_called_once_with(1)


def test_matches_by_reminder_id_in_subject_when_no_conversation_match(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()
    database.get_reminder_by_conversation_id.return_value = None
    database.get_reminder_by_id.return_value = _reminder_row(reminder_id="REM-20260711-001")
    database.save_reply.return_value = 1
    database.save_parsed_updates.return_value = [1]

    message = _message(conversation_id=None, subject="RE: Overdue tasks [REM-20260711-001]")
    matcher = ReplyMatcher(settings, database)
    count = matcher.process_messages(user_id=1, messages=[message])

    assert count == 1
    database.get_reminder_by_id.assert_called_once_with(1, "REM-20260711-001")


def test_unrelated_email_is_ignored(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()
    database.get_reminder_by_conversation_id.return_value = None
    database.get_reminder_by_id.return_value = None

    message = _message(conversation_id="unrelated-conv", subject="Lunch plans?")
    matcher = ReplyMatcher(settings, database)
    count = matcher.process_messages(user_id=1, messages=[message])

    assert count == 0
    database.save_reply.assert_not_called()


def test_duplicate_entry_id_is_skipped(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = {"e1"}

    matcher = ReplyMatcher(settings, database)
    count = matcher.process_messages(user_id=1, messages=[_message(entry_id="e1")])

    assert count == 0
    database.get_reminder_by_conversation_id.assert_not_called()
    database.save_reply.assert_not_called()


def test_valid_reply_advances_lifecycle_to_replied(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()
    database.get_reminder_by_conversation_id.return_value = _reminder_row()
    database.save_reply.return_value = 1
    database.save_parsed_updates.return_value = [1]

    matcher = ReplyMatcher(settings, database)
    matcher.process_messages(user_id=1, messages=[_message()])

    database.transition_reminder_lifecycle.assert_called_once()
    args = database.transition_reminder_lifecycle.call_args[0]
    assert args[0] == 1
    assert args[1] == "REM-20260711-001"
    assert args[2].value == "Replied"


def test_invalid_lifecycle_transition_is_logged_not_raised(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()
    database.get_reminder_by_conversation_id.return_value = _reminder_row()
    database.save_reply.return_value = 1
    database.save_parsed_updates.return_value = [1]
    database.transition_reminder_lifecycle.side_effect = InvalidLifecycleTransitionError("closed")

    matcher = ReplyMatcher(settings, database)
    # Should not raise even though the lifecycle transition fails.
    count = matcher.process_messages(user_id=1, messages=[_message()])

    assert count == 1  # reply was still stored


def test_invalid_template_reply_is_still_stored_with_parse_errors(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()
    database.get_reminder_by_conversation_id.return_value = _reminder_row()
    database.save_reply.return_value = 1
    database.save_parsed_updates.return_value = []

    message = _message(body="No task update table in this reply.")
    matcher = ReplyMatcher(settings, database)
    count = matcher.process_messages(user_id=1, messages=[message])

    assert count == 1
    database.save_reply.assert_called_once()
    # save_parsed_updates still called, just with an empty list
    database.save_parsed_updates.assert_called_once()
    call_args = database.save_parsed_updates.call_args[0]
    assert call_args[2] == []


def test_multiple_messages_processed_independently(tmp_path):
    settings = _make_settings(tmp_path)
    database = MagicMock()
    database.known_reply_entry_ids.return_value = set()
    database.get_reminder_by_conversation_id.side_effect = [
        _reminder_row(reminder_id="REM-1", conversation_id="conv-1"),
        None,  # second message unrelated
    ]
    database.get_reminder_by_id.return_value = None
    database.save_reply.return_value = 1
    database.save_parsed_updates.return_value = [1]

    messages = [
        _message(entry_id="e1", conversation_id="conv-1"),
        _message(entry_id="e2", conversation_id="conv-2", subject="Unrelated"),
    ]
    matcher = ReplyMatcher(settings, database)
    count = matcher.process_messages(user_id=1, messages=messages)

    assert count == 1
