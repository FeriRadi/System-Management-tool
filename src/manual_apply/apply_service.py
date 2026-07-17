"""The ONLY code path in this application that ever writes to Jira.

Triggered exclusively by an explicit "Apply Updates" action where a
project manager has selected specific suggestion(s) to apply (the admin
CLI passes ``suggestion_ids`` chosen by the PM - see Module 5). Nothing
else in the codebase calls ``execute_transition``, ``update_due_date``,
or any other Jira write endpoint.

Guarantees:

* **Idempotent** - re-running ``apply_selected`` with the same
  suggestion IDs after they've already been applied is a safe no-op
  (``"already_applied"``); no duplicate transitions or writes occur.
* **Conflict-safe** - the live issue is always re-fetched immediately
  before applying. If its current status/due date no longer match the
  snapshot captured when the suggestion was computed, nothing is
  applied; the suggestion is flagged ``has_conflict`` instead and must
  be recomputed and re-reviewed by the PM.
* **Transition-validated** - the target transition is re-checked against
  Jira's live transition list immediately before executing it, never
  trusting a possibly-stale cached transition ID.
* **Terminal-status-protected** - a terminal-status issue's status is
  left untouched unless ``jira_sync.allow_terminal_status_override`` is
  enabled.
"""
from __future__ import annotations

import logging
from typing import Optional

from src.config_loader import Settings
from src.jira.client import JiraClient, JiraClientError
from src.models.domain import ApplyOutcome
from src.reminders.lifecycle import InvalidLifecycleTransitionError, ReminderLifecycleStatus
from src.reporting.user_report_generator import UserReportGenerator
from src.storage.central_database import CentralDatabase
from src.users.models import UserProfile

logger = logging.getLogger(__name__)


class ApplyUpdatesService:
    """Applies PM-selected suggestions to Jira, one at a time, each
    independently conflict-checked and idempotent."""

    def __init__(
        self,
        settings: Settings,
        database: CentralDatabase,
        profile: UserProfile,
        jira_client: Optional[JiraClient] = None,
        report_generator: Optional[UserReportGenerator] = None,
    ) -> None:
        self._settings = settings
        self._database = database
        self._profile = profile
        self._sync_config = settings.jira_sync
        self._jira = jira_client or JiraClient(
            settings, base_url=profile.jira_base_url, username=profile.jira_username, api_token=profile.jira_secret
        )
        self._report_generator = report_generator or UserReportGenerator(settings, database, profile)

    def apply_selected(self, suggestion_ids: list[int]) -> list[ApplyOutcome]:
        """Apply every suggestion in ``suggestion_ids`` (as explicitly
        selected by the PM). Returns one :class:`ApplyOutcome` per ID, in
        the same order. If at least one suggestion resulted in a real
        Jira write, a new report version (trigger ``"manual_update"``) is
        generated and emailed afterward.
        """
        outcomes = [self._apply_one(suggestion_id) for suggestion_id in suggestion_ids]

        if any(o.status_action == "updated" or o.due_date_action == "updated" for o in outcomes):
            try:
                self._report_generator.generate_new_version(trigger_reason="manual_update")
            except Exception:  # pragma: no cover - reporting failure shouldn't hide apply results
                logger.exception(
                    "User %s: failed to generate report after applying updates", self._profile.username
                )

        return outcomes

    # ------------------------------------------------------------------
    # Single suggestion
    # ------------------------------------------------------------------
    def _apply_one(self, suggestion_id: int) -> ApplyOutcome:
        row = self._database.get_suggestion_by_id(self._profile.user_id, suggestion_id)
        if row is None:
            return ApplyOutcome(
                suggestion_id=suggestion_id, jira_key="UNKNOWN", outcome="not_found",
                details=["Suggestion not found for this user"],
            )

        jira_key = row["jira_key"]

        if row["applied_at"] is not None:
            logger.info(
                "User %s: suggestion %d for %s already applied - idempotent no-op",
                self._profile.username, suggestion_id, jira_key,
            )
            return ApplyOutcome(
                suggestion_id=suggestion_id, jira_key=jira_key, outcome="already_applied",
                details=["Already applied previously; no action taken"],
            )

        try:
            live_issue = self._jira.get_issue(jira_key)
        except JiraClientError as exc:
            return ApplyOutcome(
                suggestion_id=suggestion_id, jira_key=jira_key, outcome="error",
                details=[f"Could not fetch current issue state: {exc}"],
            )

        conflict_details = self._detect_conflict(row, live_issue)
        if conflict_details:
            self._database.mark_suggestion_conflict(suggestion_id, conflict_details)
            return ApplyOutcome(
                suggestion_id=suggestion_id, jira_key=jira_key, outcome="conflict",
                details=[conflict_details],
            )

        outcome = ApplyOutcome(suggestion_id=suggestion_id, jira_key=jira_key, outcome="applied")
        self._apply_status(row, live_issue, outcome)
        self._apply_due_date(row, live_issue, outcome)

        self._database.mark_suggestion_applied(
            suggestion_id,
            {
                "status_action": outcome.status_action,
                "due_date_action": outcome.due_date_action,
                "details": outcome.details,
            },
        )
        self._maybe_close_reminder(row["update_id"])
        return outcome

    # ------------------------------------------------------------------
    # Conflict detection
    # ------------------------------------------------------------------
    @staticmethod
    def _detect_conflict(row, live_issue) -> Optional[str]:
        stored_status = row["current_status"]
        stored_due_date = row["current_due_date"]

        if stored_status is not None and live_issue.status != stored_status:
            return (
                f"Jira status changed from '{stored_status}' to '{live_issue.status}' since this "
                f"suggestion was computed - recompute and review before applying"
            )
        if (stored_due_date or None) != (live_issue.due_date or None):
            return (
                f"Jira due date changed from '{stored_due_date}' to '{live_issue.due_date}' since this "
                f"suggestion was computed - recompute and review before applying"
            )
        return None

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def _apply_status(self, row, live_issue, outcome: ApplyOutcome) -> None:
        if not row["status_update_required"]:
            outcome.status_action = "not_requested"
            return

        suggested_status = row["suggested_status"]

        if row["is_terminal_protected"] and not self._sync_config.allow_terminal_status_override:
            outcome.status_action = "skipped_terminal"
            outcome.details.append(
                f"Status left unchanged - '{live_issue.status}' is terminal-protected"
            )
            logger.warning(
                "User %s: %s status left unchanged - terminal-protected",
                self._profile.username, row["jira_key"],
            )
            return

        # Always re-validate live rather than trusting the cached
        # transition ID from when the suggestion was computed.
        try:
            transition = self._jira.find_transition_to_status(row["jira_key"], suggested_status)
        except JiraClientError as exc:
            outcome.status_action = "error"
            outcome.details.append(f"Could not re-validate transition: {exc}")
            logger.error("User %s: transition re-validation failed for %s: %s",
                         self._profile.username, row["jira_key"], exc)
            return

        if transition is None:
            outcome.status_action = "skipped_no_transition"
            outcome.details.append(f"No valid transition currently exists to '{suggested_status}'")
            logger.warning(
                "User %s: no valid transition to '%s' for %s - skipping",
                self._profile.username, suggested_status, row["jira_key"],
            )
            return

        try:
            self._jira.execute_transition(row["jira_key"], transition["id"])
        except JiraClientError as exc:
            outcome.status_action = "error"
            outcome.details.append(f"Transition failed: {exc}")
            logger.error("User %s: transition failed for %s: %s", self._profile.username, row["jira_key"], exc)
            return

        outcome.status_action = "updated"
        outcome.details.append(f"Status changed to '{suggested_status}'")
        logger.info("User %s: %s status changed to '%s'", self._profile.username, row["jira_key"], suggested_status)

    # ------------------------------------------------------------------
    # Due date
    # ------------------------------------------------------------------
    def _apply_due_date(self, row, live_issue, outcome: ApplyOutcome) -> None:
        if not row["due_date_update_required"]:
            outcome.due_date_action = "not_requested"
            return

        suggested_due_date = row["suggested_due_date"]
        try:
            self._jira.update_due_date(row["jira_key"], suggested_due_date)
        except JiraClientError as exc:
            outcome.due_date_action = "error"
            outcome.details.append(f"Due date update failed: {exc}")
            logger.error("User %s: due date update failed for %s: %s",
                         self._profile.username, row["jira_key"], exc)
            return

        outcome.due_date_action = "updated"
        outcome.details.append(f"Due date changed to '{suggested_due_date}'")
        logger.info(
            "User %s: %s due date changed to '%s'", self._profile.username, row["jira_key"], suggested_due_date
        )

    # ------------------------------------------------------------------
    # Reminder lifecycle closure
    # ------------------------------------------------------------------
    def _maybe_close_reminder(self, update_id: int) -> None:
        reminder_id = self._database.get_reminder_id_for_update(self._profile.user_id, update_id)
        if not reminder_id:
            return
        if not self._database.all_suggestions_applied_for_reminder(self._profile.user_id, reminder_id):
            return
        try:
            self._database.transition_reminder_lifecycle(
                self._profile.user_id, reminder_id, ReminderLifecycleStatus.CLOSED
            )
        except InvalidLifecycleTransitionError as exc:
            logger.info(
                "User %s: reminder %s not transitioned to Closed: %s",
                self._profile.username, reminder_id, exc,
            )
