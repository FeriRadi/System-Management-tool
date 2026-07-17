"""Per-user "poll replies" job body: the actual work a scheduled reply
poll does for ONE user. Invoked by
``src/scheduler/multi_user_scheduler.py``.

Strictly read-only toward Jira: reads the Outlook inbox (via
``ReplyMatcher``), stores parsed replies, and computes suggestions (via
``JiraSuggestionService``) for review. It NEVER calls a Jira write
endpoint - that only ever happens in
``src/manual_apply/apply_service.py``, triggered explicitly by a PM.
"""
from __future__ import annotations

import logging

from src.config_loader import Settings
from src.jira.client import JiraClient, JiraClientError
from src.jira.suggestion_service import JiraSuggestionService
from src.outlook.client import OutlookClient, OutlookClientError
from src.outlook.reply_matcher import ReplyMatcher
from src.reporting.user_report_generator import UserReportGenerator
from src.storage.central_database import CentralDatabase
from src.users.models import UserProfile
from src.workflows.reminder_workflow import _settings_with_outlook_account

logger = logging.getLogger(__name__)


class UserReplyPollingWorkflow:
    """Runs the "poll replies" job for a single user: read Outlook,
    match/parse/store replies, compute (never apply) Jira suggestions.
    """

    def __init__(
        self,
        settings: Settings,
        database: CentralDatabase,
        profile: UserProfile,
        jira_client: JiraClient | None = None,
        outlook_client: OutlookClient | None = None,
        reply_matcher: ReplyMatcher | None = None,
        suggestion_service: JiraSuggestionService | None = None,
        report_generator: UserReportGenerator | None = None,
    ) -> None:
        self._settings = settings
        self._database = database
        self._profile = profile
        self._jira = jira_client or JiraClient(
            settings, base_url=profile.jira_base_url, username=profile.jira_username, api_token=profile.jira_secret
        )
        self._outlook = outlook_client or self._build_outlook_client(settings, profile)
        self._reply_matcher = reply_matcher or ReplyMatcher(settings, database)
        self._suggestion_service = suggestion_service or JiraSuggestionService(settings, self._jira)
        self._report_generator = report_generator or UserReportGenerator(
            settings, database, profile, outlook_client=self._outlook
        )

    @staticmethod
    def _build_outlook_client(settings: Settings, profile: UserProfile) -> OutlookClient:
        client = OutlookClient(settings)
        client._settings = _settings_with_outlook_account(settings, profile.outlook_account)
        return client

    def run(self) -> int:
        """Read the inbox, match/parse/store new replies, and compute a
        suggestion for every newly parsed update. Returns the number of
        newly matched replies."""
        execution_id = self._database.start_execution_log("poll_replies", user_id=self._profile.user_id)
        try:
            try:
                messages = list(self._outlook.iter_recent_inbox_messages())
            except OutlookClientError as exc:
                logger.error("User %s: Outlook read failed during poll_replies: %s", self._profile.username, exc)
                self._database.finish_execution_log(execution_id, "FAILED", str(exc))
                return 0

            reply_ids_before = self._database.known_reply_entry_ids(self._profile.user_id)
            processed_count = self._reply_matcher.process_messages(self._profile.user_id, messages)

            if processed_count > 0:
                self._compute_suggestions_for_new_replies(reply_ids_before)
                self._generate_report_for_new_replies()

            self._database.finish_execution_log(
                execution_id, "SUCCESS", f"Processed {processed_count} new repl(y/ies)"
            )
            return processed_count
        except Exception as exc:  # pragma: no cover - safety net
            logger.exception("User %s: unexpected failure during poll_replies", self._profile.username)
            self._database.finish_execution_log(execution_id, "FAILED", str(exc))
            raise

    def _compute_suggestions_for_new_replies(self, entry_ids_before_this_run: set[str]) -> None:
        """Compute (read-only) suggestions for every parsed update that
        came from a reply matched in THIS run (i.e. wasn't already known
        before we started)."""
        entry_ids_after = self._database.known_reply_entry_ids(self._profile.user_id)
        new_entry_ids = entry_ids_after - entry_ids_before_this_run
        if not new_entry_ids:
            return

        for reply_row in self._new_replies(new_entry_ids):
            for update_row in self._parsed_updates_for_reply(reply_row["reply_id"]):
                self._compute_and_store_suggestion(update_row)

    def _generate_report_for_new_replies(self) -> None:
        """Generate and email a new report version reflecting the
        reply/validation results just processed. A report-generation
        failure is logged but never fails the reply-processing job
        itself - the replies/suggestions are already safely stored."""
        try:
            self._report_generator.generate_new_version(trigger_reason="new_reply")
        except Exception:  # pragma: no cover - reporting failure shouldn't hide reply processing
            logger.exception(
                "User %s: failed to generate report after processing new replies", self._profile.username
            )

    def _new_replies(self, new_entry_ids: set[str]):
        # Thin helper kept separate so it's easy to unit-test with a mocked database.
        return [
            row for row in self._database_list_replies() if row["entry_id"] in new_entry_ids
        ]

    def _database_list_replies(self):
        # CentralDatabase doesn't (yet) expose a generic "list all
        # replies" method - reuse known_reply_entry_ids' underlying table
        # via a light, explicit query on the database object instead of
        # adding new public API surface for this internal need.
        return self._database.list_replies(self._profile.user_id)

    def _parsed_updates_for_reply(self, reply_id: int):
        return self._database.list_parsed_updates_for_reply(self._profile.user_id, reply_id)

    def _compute_and_store_suggestion(self, update_row) -> None:
        from src.models.domain import ParsedUpdate

        update = ParsedUpdate(
            jira_key=update_row["jira_key"],
            status=update_row["status"],
            requested_due_date=update_row["requested_due_date"],
            comment=update_row["comment"],
            is_valid=bool(update_row["is_valid"]),
        )
        if not update.is_valid:
            logger.info(
                "User %s: skipping suggestion computation for invalid parsed update %s (%s)",
                self._profile.username, update.jira_key, update_row["update_id"],
            )
            return

        try:
            suggestion = self._suggestion_service.compute_suggestion(update.jira_key, update)
        except JiraClientError as exc:
            logger.error(
                "User %s: could not compute suggestion for %s: %s", self._profile.username, update.jira_key, exc
            )
            return

        self._database.save_suggested_update(self._profile.user_id, update_row["update_id"], suggestion)
