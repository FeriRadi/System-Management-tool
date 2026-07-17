"""Per-user "send reminders" job body: the actual work a scheduled
reminder run does for ONE user. Invoked by
``src/scheduler/multi_user_scheduler.py``.

Per the approved architecture:
* Each configured Jira project MUST have its own explicit JQL
  (``JiraProjectConfig.jql_query``). There is no global default - a
  project without JQL is skipped and a warning is logged.
* This job only ever sends Outlook email and performs read-only Jira
  searches. It never writes to Jira.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date
import os
from pathlib import Path

import jinja2

from src.config_loader import Settings
from src.jira.client import JiraClient, JiraClientError
from src.models.domain import JiraIssue, ReminderEmail

# from src.outlook.client import OutlookClient, OutlookClientError
from src.reminders.smtp_client import SmtpEmailSender
from src.storage.central_database import CentralDatabase
from src.users.models import UserProfile
from src.utils.id_generator import generate_reminder_id

logger = logging.getLogger(__name__)


class UserReminderWorkflow:
    """Runs the "send overdue reminders" job for a single user."""

    # def __init__(
    #     self,
    #     settings: Settings,
    #     database: CentralDatabase,
    #     profile: UserProfile,
    #     jira_client: JiraClient | None = None,
    #     outlook_client: OutlookClient | None = None,
    # ) -> None:
    #     self._settings = settings
    #     self._database = database
    #     self._profile = profile
    #     self._jira = jira_client or JiraClient(
    #         settings,
    #         base_url=profile.jira_base_url,
    #         username=profile.jira_username,
    #         api_token=profile.jira_secret,
    #     )
    #     self._outlook = outlook_client or self._build_outlook_client(settings, profile)
    #     current_dir = Path(__file__).resolve().parent
    #     project_root = (
    #         current_dir.parent.parent
    #     )  # رفتن به پوشه ریشه پروژه (پوشه بالا سریِ src)

    #     self._jinja_env = jinja2.Environment(
    #         loader=jinja2.FileSystemLoader(str(project_root)),
    #         autoescape=jinja2.select_autoescape(["html"]),
    #     )

    # @staticmethod
    # def _build_outlook_client(
    #     settings: Settings, profile: UserProfile
    # ) -> OutlookClient:
    #     # OutlookClient reads outlook.send_from_account from settings;
    #     # here we need it to be THIS user's mailbox, so build a
    #     # per-call override rather than mutating shared settings.
    #     client = OutlookClient(settings)
    #     client._settings = _settings_with_outlook_account(
    #         settings, profile.outlook_account
    #     )
    #     return client
    def __init__(
        self,
        settings: Settings,
        database: CentralDatabase,
        profile: UserProfile,
        jira_client: JiraClient | None = None,
        smtp_sender: SmtpEmailSender | None = None,
    ) -> None:
        self._settings = settings
        self._database = database
        self._profile = profile
        self._jira = jira_client or JiraClient(
            settings,
            base_url=profile.jira_base_url,
            username=profile.jira_username,
            api_token=profile.jira_secret,
        )

        # مقداردهی فرستنده SMTP (در صورت عدم پاس دادن، از Mailpit لوکال استفاده می‌کند)
        self._smtp_sender = smtp_sender or SmtpEmailSender(
            host=getattr(settings, "smtp_host", "localhost"),
            port=getattr(settings, "smtp_port", 1025),
        )

        current_dir = Path(__file__).resolve().parent
        project_root = current_dir.parent.parent

        self._jinja_env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(project_root)),
            autoescape=jinja2.select_autoescape(["html"]),
        )

    def run(self) -> int:
        """Fetch overdue issues for every configured, valid project, group
        by assignee, send one email per assignee. Returns the number of
        emails successfully sent."""
        execution_id = self._database.start_execution_log(
            "send_reminders", user_id=self._profile.user_id
        )
        sent_count = 0
        try:
            all_issues: list[tuple[str, JiraIssue]] = []  # (project_key, issue)
            filters = self._database.get_user_filters(self._profile.user_id)
            active_filters = [tracker for tracker in filters if tracker["is_active"]]

            # UserFilters is the web workspace's source of truth. Keep the
            # previous jira_projects path only as a backward-compatible
            # fallback for existing installations that have not added a web
            # tracker yet.
            if active_filters:
                configured_queries = [
                    (tracker["project_key"], tracker["jql_query"])
                    for tracker in active_filters
                ]
            else:
                configured_queries = []
                for project in self._profile.jira_projects:
                    if not project.is_enabled:
                        continue
                    jql = project.effective_jql(today_iso=date.today().isoformat())
                    if jql is None:
                        logger.warning(
                            "User %s: project '%s' has no JQL configured - skipping",
                            self._profile.username,
                            project.project_key,
                        )
                        continue
                    configured_queries.append((project.project_key, jql))

            for project_key, jql in configured_queries:
                try:
                    issues = self._jira.search(jql)
                except JiraClientError:
                    logger.exception(
                        "User %s: Jira search failed for project '%s'",
                        self._profile.username,
                        project_key,
                    )
                    continue
                self._database.save_jira_tasks(
                    self._profile.user_id, project_key, issues
                )
                all_issues.extend((project_key, issue) for issue in issues)

            grouped = self._group_by_assignee([issue for _, issue in all_issues])
            already_sent_today = self._database.count_reminders_sent_today(
                self._profile.user_id
            )

            for i, (assignee_email, assignee_issues) in enumerate(
                grouped.items(), start=1
            ):
                reminder_id = generate_reminder_id(
                    self._settings.email.reminder_id_prefix,
                    sequence=already_sent_today + i,
                )
                # try:
                #     self._send_one_reminder(
                #         reminder_id, assignee_email, assignee_issues
                #     )
                #     sent_count += 1
                # except OutlookClientError:
                #     logger.exception(
                #         "User %s: failed to send reminder to %s",
                #         self._profile.username,
                #         assignee_email,
                #     )
                try:
                    self._send_one_reminder(
                        reminder_id, assignee_email, assignee_issues
                    )
                    sent_count += 1
                except Exception as smtp_exc:
                    logger.exception(
                        "User %s: SMTP failed to send reminder to %s: %s",
                        self._profile.username,
                        assignee_email,
                        smtp_exc,
                    )
            self._database.finish_execution_log(
                execution_id,
                "SUCCESS",
                f"Sent {sent_count} reminder(s) for {len(all_issues)} issue(s) across "
                f"{len(configured_queries)} configured filter(s)",
            )
        except Exception as exc:  # pragma: no cover - safety net
            logger.exception(
                "User %s: unexpected failure during send_reminders",
                self._profile.username,
            )
            self._database.finish_execution_log(execution_id, "FAILED", str(exc))
            raise

        return sent_count

    @staticmethod
    def _group_by_assignee(issues: list[JiraIssue]) -> dict[str, list[JiraIssue]]:
        grouped: dict[str, list[JiraIssue]] = defaultdict(list)
        for issue in issues:
            grouped[issue.assignee_email].append(issue)
        return grouped

    def _send_one_reminder(
        self, reminder_id: str, assignee_email: str, issues: list[JiraIssue]
    ) -> None:
        assignee_name = issues[0].assignee_display_name
        subject = f"{self._settings.email.subject_prefix} Overdue tasks for {assignee_name} ({reminder_id})"
        html_body = self._render_email(reminder_id, assignee_name, issues)

        # entry_id, conversation_id, conversation_index = self._outlook.send_html_email(
        #     to_email=assignee_email, subject=subject, html_body=html_body
        # )
        tracking = self._smtp_sender.send_html_email(
            to_email=assignee_email,
            subject=subject,
            html_body=html_body,
            from_email=self._profile.outlook_account or "jira-reminders@crouse.ir",
        )
        if not isinstance(tracking, tuple) or len(tracking) != 3:
            raise RuntimeError("SMTP sender returned invalid tracking metadata")
        entry_id, conversation_id, conversation_index = tracking
        logger.info(
            "User %s: SMTP tracking entry_id=%s conversation_id=%s",
            self._profile.username, entry_id, conversation_id,
        )

        reminder = ReminderEmail(
            reminder_id=reminder_id,
            conversation_id=conversation_id,
            conversation_index=conversation_index,
            entry_id=entry_id,
            recipient_email=assignee_email,
            subject=subject,
            jira_keys=[i.jira_key for i in issues],
            status="SENT",
        )
        self._database.save_reminder(self._profile.user_id, reminder)
        logger.info(
            "User %s: sent reminder %s to %s covering %d issue(s)",
            self._profile.username,
            reminder_id,
            assignee_email,
            len(issues),
        )

    def _render_email(
        self, reminder_id: str, assignee_name: str, issues: list[JiraIssue]
    ) -> str:
        template = self._jinja_env.get_template(self._settings.email.template_file)
        return template.render(
            reminder_id=reminder_id,
            assignee_name=assignee_name,
            tasks=[
                {
                    "jira_key": i.jira_key,
                    "summary": i.summary,
                    "due_date": i.due_date or "N/A",
                }
                for i in issues
            ],
        )


class MultiUserReminderWorkflow:
    """Run the reminder engine once for every active user.

    Schedulers may still invoke :class:`UserReminderWorkflow` individually;
    this runner is useful for service/CLI executions and makes the multi-user
    iteration explicit at the workflow boundary.
    """

    def __init__(self, settings: Settings, database: CentralDatabase) -> None:
        self._settings = settings
        self._database = database

    def run(self) -> int:
        total_sent = 0
        for user in self._database.list_active_users():
            profile = self._database.get_user_profile(int(user["user_id"]))
            if profile is None:
                continue
            try:
                total_sent += UserReminderWorkflow(self._settings, self._database, profile).run()
            except Exception:
                logger.exception("Reminder execution failed for user %s", user["username"])
        return total_sent


# def _settings_with_outlook_account(
#     settings: Settings, outlook_account: str
# ) -> Settings:
#     """Return a shallow copy of ``settings`` with ``outlook.send_from_account``
#     overridden to this user's configured mailbox, without mutating the
#     shared ``Settings`` instance (which may be reused by other users'
#     workflows running concurrently)."""
#     return settings.model_copy(
#         update={
#             "outlook": settings.outlook.model_copy(
#                 update={"send_from_account": outlook_account}
#             )
#         }
#     )
def _settings_with_outlook_account(
    settings: Settings, outlook_account: str
) -> Settings:
    """
    A temporary stub to prevent ImportErrors in other workflows (like reply polling)
    while transitioning to SMTP.
    """
    return settings
