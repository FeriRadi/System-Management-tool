from datetime import datetime
from pathlib import Path

import pytest

from src.models.domain import JiraIssue, ParsedUpdate, ReceivedReply, ReminderEmail
from src.storage.central_database import CentralDatabase
from src.users.models import WeeklyScheduleEntry


@pytest.fixture
def db(tmp_path, fake_win32crypt):
    schema_path = Path(__file__).resolve().parent.parent / "database" / "schema.sql"
    database = CentralDatabase(db_path=tmp_path / "app.db", schema_path=schema_path)
    database.initialize_schema()
    return database


def _issue(key="SYS-231", assignee="jane@example.com", name="Jane Doe", status="Open", due="2026-07-01"):
    return JiraIssue(
        jira_key=key, summary="Fix the thing", due_date=due, assignee_email=assignee,
        assignee_display_name=name, status=status, resolution=None,
    )


def test_create_user_and_verify_login(db):
    user_id = db.create_user(
        username="farzad", app_password="hunter2", jira_base_url="https://jira.example.com",
        jira_username="farzad.jira", jira_secret="secret-token",
        report_recipient_email="farzad@example.com", workspace_path="users/farzad",
        outlook_account="Outlook",
    )
    assert isinstance(user_id, int)
    assert db.verify_app_login("farzad", "hunter2") == user_id
    assert db.verify_app_login("farzad", "wrong-password") is None
    assert db.verify_app_login("nonexistent", "hunter2") is None


def test_get_user_profile_decrypts_jira_secret_and_loads_projects(db):
    user_id = db.create_user(
        username="mohsen", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="mohsen.jira", jira_secret="super-secret-token",
        report_recipient_email="mohsen@example.com", workspace_path="users/mohsen",
        outlook_account="Outlook",
    )
    db.add_or_update_project(user_id, "SACU2802", jql_query=None)
    db.add_or_update_project(user_id, "PEPS", jql_query='project = PEPS AND status != Done')
    db.set_reminder_schedule(user_id, [WeeklyScheduleEntry(day="saturday", time="08:00")])
    db.set_reply_poll_interval(user_id, 15)

    profile = db.get_user_profile(user_id)
    assert profile is not None
    assert profile.jira_secret == "super-secret-token"
    assert profile.outlook_account == "Outlook"
    assert {p.project_key for p in profile.jira_projects} == {"SACU2802", "PEPS"}
    assert profile.scheduler.reply_poll_interval_minutes == 15
    assert profile.scheduler.reminder_schedule[0].day == "saturday"


def test_user_timezone_defaults_to_utc_and_is_settable(db):
    user_id = db.create_user(
        username="tzuser", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="tz", jira_secret="s", report_recipient_email="tz@example.com",
        workspace_path="users/tzuser", outlook_account="Outlook",
    )
    assert db.get_user_profile(user_id).timezone == "UTC"

    db.set_user_timezone(user_id, "Europe/Istanbul")
    assert db.get_user_profile(user_id).timezone == "Europe/Istanbul"


def test_job_level_timezone_override_wins_over_user_timezone(db):
    user_id = db.create_user(
        username="tzuser2", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="tz2", jira_secret="s", report_recipient_email="tz2@example.com",
        workspace_path="users/tzuser2", outlook_account="Outlook",
    )
    db.set_user_timezone(user_id, "UTC")
    db.set_reminder_schedule(
        user_id, [WeeklyScheduleEntry(day="saturday", time="08:00")], timezone="America/New_York"
    )
    profile = db.get_user_profile(user_id)
    assert profile.scheduler.timezone == "America/New_York"


def test_create_user_requires_outlook_account(db):
    with pytest.raises(ValueError):
        db.create_user(
            username="no_outlook", app_password="pw", jira_base_url="https://jira.example.com",
            jira_username="x", jira_secret="s", report_recipient_email="x@example.com",
            workspace_path="users/x", outlook_account="",
        )


def test_job_enable_disable(db):
    user_id = db.create_user(
        username="jobuser", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="j", jira_secret="s", report_recipient_email="j@example.com",
        workspace_path="users/jobuser", outlook_account="Outlook",
    )
    db.set_reminder_schedule(user_id, [WeeklyScheduleEntry(day="saturday", time="08:00")])
    db.set_job_enabled(user_id, "send_reminders", False)
    jobs = {j["job_type"]: j["is_enabled"] for j in db.list_scheduler_jobs(user_id)}
    assert jobs["send_reminders"] == 0


def test_disabling_poll_replies_means_no_polling_not_a_silent_default(db):
    """Regression guard: is_enabled=0 on poll_replies must result in
    reply_poll_interval_minutes is None, never a fallback interval that
    would silently keep polling anyway."""
    user_id = db.create_user(
        username="polluser", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="p", jira_secret="s", report_recipient_email="p@example.com",
        workspace_path="users/polluser", outlook_account="Outlook",
    )
    # Never configured at all -> disabled by absence
    assert db.get_user_profile(user_id).scheduler.reply_poll_interval_minutes is None

    db.set_reply_poll_interval(user_id, 15)
    assert db.get_user_profile(user_id).scheduler.reply_poll_interval_minutes == 15

    db.set_job_enabled(user_id, "poll_replies", False)
    assert db.get_user_profile(user_id).scheduler.reply_poll_interval_minutes is None


def test_inactive_user_not_returned(db):
    user_id = db.create_user(
        username="inactive_user", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="x", jira_secret="s", report_recipient_email="x@example.com",
        workspace_path="users/x",
        outlook_account="Outlook",
    )
    db.set_user_active(user_id, False)
    assert db.get_user_profile(user_id) is None
    assert user_id not in db.list_active_user_ids()


def test_business_data_is_isolated_per_user(db):
    user_a = db.create_user(
        username="user_a", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="a", jira_secret="s", report_recipient_email="a@example.com",
        workspace_path="users/user_a",
        outlook_account="Outlook",
    )
    user_b = db.create_user(
        username="user_b", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="b", jira_secret="s", report_recipient_email="b@example.com",
        workspace_path="users/user_b",
        outlook_account="Outlook",
    )

    db.save_jira_tasks(user_a, "SYS", [_issue(key="SYS-1")])
    db.save_jira_tasks(user_b, "SYS", [_issue(key="SYS-2")])

    rows_a = db.fetch_report_rows(user_a)
    rows_b = db.fetch_report_rows(user_b)

    assert [r["jira_key"] for r in rows_a] == ["SYS-1"]
    assert [r["jira_key"] for r in rows_b] == ["SYS-2"]


def test_reminder_and_reply_and_parsed_update_lifecycle(db):
    user_id = db.create_user(
        username="farzad", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="f", jira_secret="s", report_recipient_email="f@example.com",
        workspace_path="users/farzad",
        outlook_account="Outlook",
    )

    reminder = ReminderEmail(
        reminder_id="REM-20260711-001", conversation_id="conv-1",
        recipient_email="jane@example.com", subject="Overdue tasks",
        jira_keys=["SYS-231", "SYS-245"],
    )
    db.save_reminder(user_id, reminder)
    assert db.count_reminders_sent_today(user_id) == 1

    fetched = db.get_reminder_by_conversation_id(user_id, "conv-1")
    assert fetched["reminder_id"] == "REM-20260711-001"

    reply = ReceivedReply(
        reminder_id="REM-20260711-001", conversation_id="conv-1", entry_id="entry-1",
        sender_email="jane@example.com", subject="RE: Overdue tasks",
        received_time=datetime.now(), raw_body="Task Update...",
    )
    reply_id = db.save_reply(user_id, reply)
    assert "entry-1" in db.known_reply_entry_ids(user_id)

    updates = [ParsedUpdate(jira_key="SYS-231", status="Completed")]
    update_ids = db.save_parsed_updates(user_id, reply_id, updates)
    assert len(update_ids) == 1

    db.mark_reply_processed(reply_id)


def test_suggested_updates_pending_and_applied(db):
    user_id = db.create_user(
        username="farzad", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="f", jira_secret="s", report_recipient_email="f@example.com",
        workspace_path="users/farzad",
        outlook_account="Outlook",
    )
    reply_id = db.save_reply(
        user_id,
        ReceivedReply(
            entry_id="entry-1", sender_email="jane@example.com", raw_body="x",
        ),
    )
    update_ids = db.save_parsed_updates(
        user_id, reply_id, [ParsedUpdate(jira_key="SYS-231", status="Completed")]
    )

    suggestion_id = db.save_suggested_update(
        user_id, update_ids[0],
        {
            "jira_key": "SYS-231", "current_status": "In Progress", "suggested_status": "Done",
            "status_update_required": True, "status_transition_valid": True,
            "status_transition_id": "31",
        },
    )

    pending = db.get_pending_suggestions(user_id)
    assert len(pending) == 1
    assert pending[0]["suggestion_id"] == suggestion_id

    db.mark_suggestion_applied(suggestion_id, {"status_action": "updated"})
    assert db.get_pending_suggestions(user_id) == []

    row = db.get_suggestion_by_id(user_id, suggestion_id)
    assert row["applied_at"] is not None


def test_project_crud(db):
    user_id = db.create_user(
        username="farzad", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="f", jira_secret="s", report_recipient_email="f@example.com",
        workspace_path="users/farzad",
        outlook_account="Outlook",
    )
    db.add_or_update_project(user_id, "SACU2802")
    db.add_or_update_project(user_id, "PEPS", jql_query="project = PEPS")
    assert {p["project_key"] for p in db.list_projects(user_id)} == {"SACU2802", "PEPS"}

    db.add_or_update_project(user_id, "SACU2802", jql_query="project = SACU2802 AND foo = bar")
    projects = {p["project_key"]: p["jql_query"] for p in db.list_projects(user_id)}
    assert projects["SACU2802"] == "project = SACU2802 AND foo = bar"

    db.remove_project(user_id, "PEPS")
    assert {p["project_key"] for p in db.list_projects(user_id)} == {"SACU2802"}


def test_report_versioning_never_overwrites(db):
    user_id = db.create_user(
        username="farzad", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="f", jira_secret="s", report_recipient_email="f@example.com",
        workspace_path="users/farzad", outlook_account="Outlook",
    )
    r1, v1 = db.reserve_report_version(user_id, trigger_reason="scheduled")
    assert v1 == 1
    db.finalize_report_files(r1, html_path="v1.html", xlsx_path="v1.xlsx", csv_path="v1.csv", row_count=3)

    r2, v2 = db.reserve_report_version(user_id, trigger_reason="new_reply")
    assert v2 == 2
    db.finalize_report_files(r2, html_path="v2.html", xlsx_path="v2.xlsx", csv_path="v2.csv", row_count=4)
    db.mark_report_emailed(r2, "pm@example.com")

    versions = db.list_report_versions(user_id)
    assert [v["version"] for v in versions] == [2, 1]  # newest first
    assert db.get_latest_report(user_id)["report_id"] == r2
    assert db.get_latest_report(user_id)["trigger_reason"] == "new_reply"
    # Old version's row/files are untouched
    old = [v for v in versions if v["version"] == 1][0]
    assert old["html_path"] == "v1.html"


def test_reports_are_isolated_per_user(db):
    user_a = db.create_user(
        username="user_a2", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="a", jira_secret="s", report_recipient_email="a@example.com",
        workspace_path="users/user_a2", outlook_account="Outlook",
    )
    user_b = db.create_user(
        username="user_b2", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="b", jira_secret="s", report_recipient_email="b@example.com",
        workspace_path="users/user_b2", outlook_account="Outlook",
    )
    r_a, v_a = db.reserve_report_version(user_a, trigger_reason="scheduled")
    db.finalize_report_files(r_a, html_path="a.html", xlsx_path=None, csv_path=None, row_count=1)
    r_b, v_b = db.reserve_report_version(user_b, trigger_reason="scheduled")
    db.finalize_report_files(r_b, html_path="b.html", xlsx_path=None, csv_path=None, row_count=1)

    assert v_a == 1
    assert v_b == 1  # independent per-user sequence

    r_a2, v_a2 = db.reserve_report_version(user_a, trigger_reason="new_reply")
    assert v_a2 == 2


def test_reserve_report_version_is_atomic_under_real_concurrency(tmp_path, fake_win32crypt):
    """Regression guard for the version race condition: many threads
    reserving versions for the SAME user concurrently, against a real
    (file-backed, not in-memory) database, must never produce a
    duplicate version number."""
    import threading

    schema_path = Path(__file__).resolve().parent.parent / "database" / "schema.sql"
    db_path = tmp_path / "concurrent.db"
    database = CentralDatabase(db_path=db_path, schema_path=schema_path)
    database.initialize_schema()

    user_id = database.create_user(
        username="concurrent_user", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="c", jira_secret="s", report_recipient_email="c@example.com",
        workspace_path="users/concurrent_user", outlook_account="Outlook",
    )

    versions_seen: list[int] = []
    lock = threading.Lock()

    def _reserve_several():
        for _ in range(10):
            _, version = database.reserve_report_version(user_id, trigger_reason="scheduled")
            with lock:
                versions_seen.append(version)

    threads = [threading.Thread(target=_reserve_several) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(versions_seen) == 60
    assert len(set(versions_seen)) == 60, "Duplicate version numbers were assigned under concurrency"
    assert sorted(versions_seen) == list(range(1, 61))


def test_reminder_lifecycle_transitions(db):
    from src.reminders.lifecycle import InvalidLifecycleTransitionError, ReminderLifecycleStatus

    user_id = db.create_user(
        username="lifecycle_user", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="l", jira_secret="s", report_recipient_email="l@example.com",
        workspace_path="users/lifecycle_user", outlook_account="Outlook",
    )
    reminder = ReminderEmail(
        reminder_id="REM-LIFECYCLE-001", recipient_email="jane@example.com",
        subject="Overdue tasks", jira_keys=["SYS-1"],
    )
    db.save_reminder(user_id, reminder)

    row = db.get_reminder_by_id(user_id, "REM-LIFECYCLE-001")
    assert row["lifecycle_status"] == "Sent"

    db.transition_reminder_lifecycle(user_id, "REM-LIFECYCLE-001", ReminderLifecycleStatus.REPLIED)
    row = db.get_reminder_by_id(user_id, "REM-LIFECYCLE-001")
    assert row["lifecycle_status"] == "Replied"

    db.transition_reminder_lifecycle(user_id, "REM-LIFECYCLE-001", ReminderLifecycleStatus.REPORT_UPDATED)
    db.transition_reminder_lifecycle(user_id, "REM-LIFECYCLE-001", ReminderLifecycleStatus.CLOSED)
    row = db.get_reminder_by_id(user_id, "REM-LIFECYCLE-001")
    assert row["lifecycle_status"] == "Closed"

    # Closed is terminal - any further transition must be rejected
    with pytest.raises(InvalidLifecycleTransitionError):
        db.transition_reminder_lifecycle(user_id, "REM-LIFECYCLE-001", ReminderLifecycleStatus.SENT)


def test_suggestion_conflict_marking_does_not_apply(db):
    user_id = db.create_user(
        username="conflict_user", app_password="pw", jira_base_url="https://jira.example.com",
        jira_username="c", jira_secret="s", report_recipient_email="c@example.com",
        workspace_path="users/conflict_user", outlook_account="Outlook",
    )
    reply_id = db.save_reply(
        user_id, ReceivedReply(entry_id="entry-conflict", sender_email="jane@example.com", raw_body="x")
    )
    update_ids = db.save_parsed_updates(user_id, reply_id, [ParsedUpdate(jira_key="SYS-1", status="Completed")])
    suggestion_id = db.save_suggested_update(
        user_id, update_ids[0],
        {"jira_key": "SYS-1", "current_status": "In Progress", "suggested_status": "Done",
         "status_update_required": True},
    )

    db.mark_suggestion_conflict(suggestion_id, "Jira status changed to 'Blocked' since suggestion was computed")

    row = db.get_suggestion_by_id(user_id, suggestion_id)
    assert row["has_conflict"] == 1
    assert row["applied_at"] is None  # never applied
    # Still shows up as "pending" (not applied) so the PM knows to review it
    pending_ids = [r["suggestion_id"] for r in db.get_pending_suggestions(user_id)]
    assert suggestion_id in pending_ids


def test_execution_log_lifecycle(db):
    execution_id = db.start_execution_log("send_reminders", user_id=None)
    db.finish_execution_log(execution_id, "SUCCESS", "Sent 2 reminders")
