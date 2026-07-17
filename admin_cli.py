"""Command-line administration tool.

Manages users, their Jira credentials/projects/scheduler configuration,
lets a project manager review pending Jira suggestions, and explicitly
apply selected ones (the only Jira-write action in the application).

No web interface or GUI - this is a plain argparse CLI, run with:

    python admin_cli.py <command> [options]

Run ``python admin_cli.py --help`` or ``python admin_cli.py <command>
--help`` for details on any command. See README.md for a full walkthrough.

Passwords and Jira secrets are always entered via hidden ``getpass``
prompts and are never printed or logged.
"""
from __future__ import annotations

import argparse
import getpass
import logging
import sys
from typing import Optional

from src.config_loader import load_settings
from src.jira.client import JiraClient, JiraClientError
from src.manual_apply.apply_service import ApplyUpdatesService
from src.reporting.user_report_generator import UserReportGenerator
from src.storage.central_database import CentralDatabase
from src.users.models import WeeklyScheduleEntry
from src.utils.logging_setup import configure_logging
from src.utils.user_logging import user_log_context
from src.workflows.reminder_workflow import UserReminderWorkflow
from src.workflows.reply_polling_workflow import UserReplyPollingWorkflow
from src.workspace.user_workspace import UserWorkspace

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Bootstrap
# ----------------------------------------------------------------------
def _bootstrap() -> tuple:
    settings = load_settings()
    configure_logging(settings)
    db_path = settings.resolve_path(settings.database.path)
    schema_path = settings.resolve_path(settings.database.schema_file)
    database = CentralDatabase(db_path=db_path, schema_path=schema_path, busy_timeout_ms=settings.database.busy_timeout_ms)
    database.initialize_schema()
    return settings, database


def _resolve_user_id(database: CentralDatabase, args) -> Optional[int]:
    if getattr(args, "user_id", None):
        return args.user_id
    username = getattr(args, "username", None)
    if username:
        for row in database.list_users_summary():
            if row["username"] == username:
                return int(row["user_id"])
        print(f"No user found with username '{username}'")
        return None
    print("Either --user-id or --username is required")
    return None


def _prompt_hidden(label: str, confirm: bool = False) -> str:
    value = getpass.getpass(f"{label}: ")
    if not value:
        raise ValueError(f"{label} cannot be empty")
    if confirm:
        again = getpass.getpass(f"Confirm {label.lower()}: ")
        if again != value:
            raise ValueError(f"{label} entries did not match")
    return value


# ----------------------------------------------------------------------
# User management
# ----------------------------------------------------------------------
def cmd_create_user(args, database: CentralDatabase, settings) -> int:
    app_password = _prompt_hidden("Application password", confirm=True)
    jira_secret = _prompt_hidden("Jira password / API token")

    user_id = database.create_user(
        username=args.username,
        app_password=app_password,
        jira_base_url=args.jira_url,
        jira_username=args.jira_username,
        jira_secret=jira_secret,
        report_recipient_email=args.report_email,
        workspace_path=f"users/{args.username}",
        outlook_account=args.outlook_account,
        timezone=args.timezone,
    )

    UserWorkspace(settings.project_root, args.username).ensure_exists()

    print(f"Created user '{args.username}' (user_id={user_id})")
    print(f"Workspace created at users/{args.username}/ (reports/logs/templates/tmp)")
    return 0


def cmd_list_users(args, database: CentralDatabase) -> int:
    rows = database.list_users_summary()
    if not rows:
        print("No users configured yet.")
        return 0
    print(f"{'ID':<4} {'Username':<16} {'Jira URL':<30} {'Jira User':<16} {'Report Email':<28} {'Active':<6}")
    for row in rows:
        print(
            f"{row['user_id']:<4} {row['username']:<16} {row['jira_base_url']:<30} "
            f"{row['jira_username']:<16} {row['report_recipient_email']:<28} "
            f"{'Yes' if row['is_active'] else 'No':<6}"
        )
    return 0


def cmd_activate_user(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.set_user_active(user_id, True)
    print(f"User {user_id} activated")
    return 0


def cmd_deactivate_user(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.set_user_active(user_id, False)
    print(f"User {user_id} deactivated - its scheduler will stop on the next service restart")
    return 0


def cmd_update_jira_credentials(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    profile = database.get_user_profile(user_id)
    if profile is None:
        print(f"User {user_id} not found or inactive")
        return 1

    jira_secret = _prompt_hidden("New Jira password / API token")
    database.update_jira_credentials(
        user_id,
        jira_base_url=args.jira_url or profile.jira_base_url,
        jira_username=args.jira_username or profile.jira_username,
        jira_secret=jira_secret,
    )
    print(f"Updated Jira credentials for user {user_id}")
    return 0


def cmd_set_timezone(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.set_user_timezone(user_id, args.timezone)
    print(f"Set timezone for user {user_id} to {args.timezone}")
    return 0


# ----------------------------------------------------------------------
# Jira project management
# ----------------------------------------------------------------------
def cmd_add_project(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.add_or_update_project(
        user_id, project_key=args.project_key, jql_query=args.jql, is_enabled=not args.disabled
    )
    if not args.jql:
        print(
            f"WARNING: project '{args.project_key}' was added WITHOUT a JQL query. "
            f"It will be skipped (with a warning logged) until you set one - there is no "
            f"global default JQL."
        )
    print(f"Project '{args.project_key}' configured for user {user_id}")
    return 0


def cmd_remove_project(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.remove_project(user_id, args.project_key)
    print(f"Project '{args.project_key}' removed for user {user_id}")
    return 0


def cmd_list_projects(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    rows = database.list_projects(user_id)
    if not rows:
        print("No projects configured for this user.")
        return 0
    print(f"{'Project Key':<16} {'Enabled':<8} {'JQL'}")
    for row in rows:
        jql = row["jql_query"] or "(none - will be SKIPPED, no global default)"
        print(f"{row['project_key']:<16} {'Yes' if row['is_enabled'] else 'No':<8} {jql}")
    return 0


# ----------------------------------------------------------------------
# Scheduler management
# ----------------------------------------------------------------------
def _parse_schedule_entries(raw_entries: list[str]) -> list[WeeklyScheduleEntry]:
    entries = []
    for raw in raw_entries:
        day, _, time = raw.partition(":")
        if not day or not time:
            raise ValueError(f"Invalid schedule entry '{raw}' - expected format 'day:HH:MM', e.g. 'saturday:08:00'")
        entries.append(WeeklyScheduleEntry(day=day.lower(), time=time))
    return entries


def cmd_set_reminder_schedule(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    entries = _parse_schedule_entries(args.entries)
    database.set_reminder_schedule(user_id, entries, timezone=args.timezone)
    print(f"Reminder schedule for user {user_id} set to: {', '.join(f'{e.day} {e.time}' for e in entries)}")
    return 0


def cmd_set_poll_interval(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.set_reply_poll_interval(user_id, args.minutes, timezone=args.timezone)
    print(f"Reply poll interval for user {user_id} set to {args.minutes} minute(s)")
    return 0


def cmd_enable_job(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.set_job_enabled(user_id, args.job_type, True)
    print(f"Enabled '{args.job_type}' for user {user_id}")
    return 0


def cmd_disable_job(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    database.set_job_enabled(user_id, args.job_type, False)
    print(f"Disabled '{args.job_type}' for user {user_id}")
    return 0


def cmd_list_jobs(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    rows = database.list_scheduler_jobs(user_id)
    if not rows:
        print("No scheduler jobs configured for this user.")
        return 0
    for row in rows:
        print(
            f"{row['job_type']:<16} enabled={'Yes' if row['is_enabled'] else 'No':<4} "
            f"schedule={row['weekly_schedule_json']} poll_interval={row['poll_interval_minutes']} "
            f"timezone={row['timezone']}"
        )
    return 0


# ----------------------------------------------------------------------
# Operational commands
# ----------------------------------------------------------------------
def cmd_test_connection(args, database: CentralDatabase, settings) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    profile = database.get_user_profile(user_id)
    if profile is None:
        print(f"User {user_id} not found or inactive")
        return 1

    client = JiraClient(
        settings, base_url=profile.jira_base_url, username=profile.jira_username, api_token=profile.jira_secret
    )
    try:
        info = client.test_connection()
    except JiraClientError as exc:
        print(f"Jira connection FAILED for user {user_id}: {exc}")
        return 1
    print(f"Jira connection OK for user {user_id} - authenticated as '{info.get('displayName')}'")
    return 0


def cmd_run_reminders_now(args, database: CentralDatabase, settings) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    profile = database.get_user_profile(user_id)
    if profile is None:
        print(f"User {user_id} not found or inactive")
        return 1
    workspace = UserWorkspace(settings.project_root, profile.username)
    workspace.ensure_exists()
    with user_log_context(workspace):
        sent = UserReminderWorkflow(settings, database, profile).run()
    print(f"Sent {sent} reminder email(s) for user {user_id}")
    return 0


def cmd_poll_replies_now(args, database: CentralDatabase, settings) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    profile = database.get_user_profile(user_id)
    if profile is None:
        print(f"User {user_id} not found or inactive")
        return 1
    workspace = UserWorkspace(settings.project_root, profile.username)
    workspace.ensure_exists()
    with user_log_context(workspace):
        processed = UserReplyPollingWorkflow(settings, database, profile).run()
    print(f"Processed {processed} new repl(y/ies) for user {user_id}")
    return 0


def cmd_generate_report(args, database: CentralDatabase, settings) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    profile = database.get_user_profile(user_id)
    if profile is None:
        print(f"User {user_id} not found or inactive")
        return 1
    workspace = UserWorkspace(settings.project_root, profile.username)
    workspace.ensure_exists()
    with user_log_context(workspace):
        report_id = UserReportGenerator(settings, database, profile).generate_new_version(
            trigger_reason="manual", email_report=not args.no_email
        )
    print(f"Generated report_id={report_id} for user {user_id}")
    return 0


# ----------------------------------------------------------------------
# Suggestions / Manual Apply (the only Jira-write action)
# ----------------------------------------------------------------------
def cmd_list_suggestions(args, database: CentralDatabase) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    rows = database.get_pending_suggestions(user_id)
    if not rows:
        print("No pending suggestions for this user.")
        return 0
    for row in rows:
        conflict = " [CONFLICT]" if row["has_conflict"] else ""
        print(
            f"suggestion_id={row['suggestion_id']:<5} jira_key={row['jira_key']:<12} "
            f"status: {row['current_status']} -> {row['suggested_status']} "
            f"(update_required={bool(row['status_update_required'])}) "
            f"due_date: {row['current_due_date']} -> {row['suggested_due_date']} "
            f"(update_required={bool(row['due_date_update_required'])})"
            f"{conflict}"
        )
        if row["has_conflict"]:
            print(f"    conflict details: {row['conflict_details']}")
    return 0


def cmd_apply_updates(args, database: CentralDatabase, settings) -> int:
    user_id = _resolve_user_id(database, args)
    if user_id is None:
        return 1
    profile = database.get_user_profile(user_id)
    if profile is None:
        print(f"User {user_id} not found or inactive")
        return 1

    suggestion_ids = [int(s) for s in args.suggestion_ids.split(",")]
    service = ApplyUpdatesService(settings, database, profile)
    outcomes = service.apply_selected(suggestion_ids)

    for outcome in outcomes:
        print(
            f"suggestion_id={outcome.suggestion_id} jira_key={outcome.jira_key} "
            f"outcome={outcome.outcome} status_action={outcome.status_action} "
            f"due_date_action={outcome.due_date_action}"
        )
        for detail in outcome.details:
            print(f"    {detail}")
    return 0


# ----------------------------------------------------------------------
# Argument parser
# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Jira Reminder / Outlook Reply Tracking admin CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def _add_user_selector(p: argparse.ArgumentParser) -> None:
        group = p.add_mutually_exclusive_group(required=True)
        group.add_argument("--user-id", type=int)
        group.add_argument("--username")

    p = subparsers.add_parser("create-user", help="Create a new user")
    p.add_argument("--username", required=True)
    p.add_argument("--jira-url", required=True)
    p.add_argument("--jira-username", required=True)
    p.add_argument("--report-email", required=True, help="Email address to send reports to")
    p.add_argument("--outlook-account", required=True, help="Outlook mailbox/account to send/monitor with")
    p.add_argument("--timezone", default="UTC", help="IANA timezone name, e.g. Europe/Istanbul (default: UTC)")

    subparsers.add_parser("list-users", help="List all users")

    p = subparsers.add_parser("activate-user", help="Reactivate a deactivated user")
    _add_user_selector(p)

    p = subparsers.add_parser("deactivate-user", help="Deactivate a user (stops their scheduler)")
    _add_user_selector(p)

    p = subparsers.add_parser("update-jira-credentials", help="Rotate a user's Jira password/API token")
    _add_user_selector(p)
    p.add_argument("--jira-url")
    p.add_argument("--jira-username")

    p = subparsers.add_parser("set-timezone", help="Set a user's timezone")
    _add_user_selector(p)
    p.add_argument("--timezone", required=True)

    p = subparsers.add_parser("add-project", help="Add or update a monitored Jira project (with its own JQL)")
    _add_user_selector(p)
    p.add_argument("--project-key", required=True)
    p.add_argument("--jql", help="Explicit JQL for this project. If omitted, this project is skipped with a warning (no global default).")
    p.add_argument("--disabled", action="store_true", help="Add the project but leave it disabled")

    p = subparsers.add_parser("remove-project", help="Remove a monitored Jira project")
    _add_user_selector(p)
    p.add_argument("--project-key", required=True)

    p = subparsers.add_parser("list-projects", help="List a user's monitored Jira projects")
    _add_user_selector(p)

    p = subparsers.add_parser("set-reminder-schedule", help="Set weekly reminder schedule entries")
    _add_user_selector(p)
    p.add_argument("--entries", nargs="+", required=True, help="e.g. saturday:08:00 tuesday:09:00")
    p.add_argument("--timezone", help="Override timezone for this job only (default: user's own timezone)")

    p = subparsers.add_parser("set-poll-interval", help="Set the Outlook reply-polling interval (minutes)")
    _add_user_selector(p)
    p.add_argument("--minutes", type=int, required=True)
    p.add_argument("--timezone", help="Override timezone for this job only (default: user's own timezone)")

    p = subparsers.add_parser("enable-job", help="Enable a scheduler job")
    _add_user_selector(p)
    p.add_argument("--job-type", required=True, choices=["send_reminders", "poll_replies"])

    p = subparsers.add_parser("disable-job", help="Disable a scheduler job")
    _add_user_selector(p)
    p.add_argument("--job-type", required=True, choices=["send_reminders", "poll_replies"])

    p = subparsers.add_parser("list-jobs", help="List a user's scheduler job configuration")
    _add_user_selector(p)

    p = subparsers.add_parser("test-connection", help="Test a user's Jira connection")
    _add_user_selector(p)

    p = subparsers.add_parser("run-reminders-now", help="Manually run the send-reminders job for a user")
    _add_user_selector(p)

    p = subparsers.add_parser("poll-replies-now", help="Manually run the poll-replies job for a user")
    _add_user_selector(p)

    p = subparsers.add_parser("generate-report", help="Manually generate (and email) a new report version")
    _add_user_selector(p)
    p.add_argument("--no-email", action="store_true", help="Generate the report but don't email it")

    p = subparsers.add_parser("list-suggestions", help="List pending Jira update suggestions for a user")
    _add_user_selector(p)

    p = subparsers.add_parser(
        "apply-updates", help="Apply selected suggestions to Jira (the only Jira-write action)"
    )
    _add_user_selector(p)
    p.add_argument("--suggestion-ids", required=True, help="Comma-separated suggestion IDs, e.g. 1,2,3")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    settings, database = _bootstrap()

    try:
        if args.command == "create-user":
            return cmd_create_user(args, database, settings)
        if args.command == "list-users":
            return cmd_list_users(args, database)
        if args.command == "activate-user":
            return cmd_activate_user(args, database)
        if args.command == "deactivate-user":
            return cmd_deactivate_user(args, database)
        if args.command == "update-jira-credentials":
            return cmd_update_jira_credentials(args, database)
        if args.command == "set-timezone":
            return cmd_set_timezone(args, database)
        if args.command == "add-project":
            return cmd_add_project(args, database)
        if args.command == "remove-project":
            return cmd_remove_project(args, database)
        if args.command == "list-projects":
            return cmd_list_projects(args, database)
        if args.command == "set-reminder-schedule":
            return cmd_set_reminder_schedule(args, database)
        if args.command == "set-poll-interval":
            return cmd_set_poll_interval(args, database)
        if args.command == "enable-job":
            return cmd_enable_job(args, database)
        if args.command == "disable-job":
            return cmd_disable_job(args, database)
        if args.command == "list-jobs":
            return cmd_list_jobs(args, database)
        if args.command == "test-connection":
            return cmd_test_connection(args, database, settings)
        if args.command == "run-reminders-now":
            return cmd_run_reminders_now(args, database, settings)
        if args.command == "poll-replies-now":
            return cmd_poll_replies_now(args, database, settings)
        if args.command == "generate-report":
            return cmd_generate_report(args, database, settings)
        if args.command == "list-suggestions":
            return cmd_list_suggestions(args, database)
        if args.command == "apply-updates":
            return cmd_apply_updates(args, database, settings)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 1

    return 1  # pragma: no cover - argparse choices prevent this


if __name__ == "__main__":
    sys.exit(main())
