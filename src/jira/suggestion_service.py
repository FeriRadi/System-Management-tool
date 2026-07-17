"""Computes suggested Jira updates from a parsed employee reply, WITHOUT
ever writing to Jira.

This is the only place in the application that decides "what Jira update
would make sense here" - and it only computes and returns that decision.
Persisting it (``suggested_updates``) is the caller's job; applying it is
exclusively ``src/manual_apply/apply_service.py``'s job, triggered only
by an explicit, PM-selected "Apply Updates" action.

Every Jira call this service makes is read-only: ``get_issue``,
``get_transitions`` / ``find_transition_to_status``. It never calls
``execute_transition``, ``update_due_date``, or ``add_comment``.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from src.config_loader import Settings
from src.jira.client import JiraClient, JiraClientError
from src.models.domain import ParsedUpdate

logger = logging.getLogger(__name__)


class JiraSuggestionService:
    """Stateless-per-call suggestion computation. One instance can safely
    be reused across many issues/updates for the same user."""

    def __init__(self, settings: Settings, jira_client: JiraClient) -> None:
        self._settings = settings
        self._jira = jira_client
        self._sync_config = settings.jira_sync

    def compute_suggestion(self, jira_key: str, update: ParsedUpdate) -> dict[str, Any]:
        """Return a suggestion dict shaped for
        ``CentralDatabase.save_suggested_update()``:
        ``{jira_key, current_status, suggested_status, status_update_required,
        status_transition_valid, status_transition_id, current_due_date,
        suggested_due_date, due_date_update_required, is_terminal_protected}``.

        Read-only: fetches the current issue and, if a status change is
        being considered, the issue's available transitions - nothing is
        ever written.
        """
        suggestion: dict[str, Any] = {
            "jira_key": jira_key,
            "current_status": None,
            "suggested_status": None,
            "status_update_required": False,
            "status_transition_valid": None,
            "status_transition_id": None,
            "current_due_date": None,
            "suggested_due_date": None,
            "due_date_update_required": False,
            "is_terminal_protected": False,
        }

        try:
            current_issue = self._jira.get_issue(jira_key)
        except JiraClientError as exc:
            logger.error("Could not fetch current state of %s to compute a suggestion: %s", jira_key, exc)
            # Nothing further can be computed without the current issue.
            return suggestion

        suggestion["current_status"] = current_issue.status
        suggestion["current_due_date"] = current_issue.due_date

        self._compute_status_suggestion(current_issue.jira_key, current_issue.status, update, suggestion)
        self._compute_due_date_suggestion(current_issue.due_date, update, suggestion)

        return suggestion

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------
    def _compute_status_suggestion(
        self, jira_key: str, current_status: str, update: ParsedUpdate, suggestion: dict[str, Any]
    ) -> None:
        if not self._sync_config.enable_status_sync:
            return
        if not update.status:
            return

        suggested_status = self._sync_config.status_mapping.get(update.status)
        if not suggested_status:
            logger.warning(
                "No status_mapping entry configured for employee status '%s' (jira_sync.status_mapping "
                "in config.yaml) - no status suggestion computed for %s",
                update.status, jira_key,
            )
            return

        suggestion["suggested_status"] = suggested_status

        if current_status.lower() == suggested_status.lower():
            # Already in the target status - nothing to suggest.
            suggestion["status_update_required"] = False
            return

        suggestion["status_update_required"] = True

        is_terminal = current_status in self._sync_config.terminal_statuses
        if is_terminal and not self._sync_config.allow_terminal_status_override:
            suggestion["is_terminal_protected"] = True
            # Still flagged as "update required" so the PM sees it, but
            # transition validity is intentionally left unchecked (None) -
            # a terminal issue's transition list is irrelevant until the
            # PM explicitly overrides the protection.
            logger.info(
                "%s is in terminal status '%s' - suggestion flagged as terminal-protected", jira_key, current_status
            )
            return

        try:
            transition = self._jira.find_transition_to_status(jira_key, suggested_status)
        except JiraClientError as exc:
            logger.error("Could not fetch transitions for %s: %s", jira_key, exc)
            return

        if transition is None:
            suggestion["status_transition_valid"] = False
            logger.info(
                "%s: no valid transition currently exists from '%s' to '%s'",
                jira_key, current_status, suggested_status,
            )
        else:
            suggestion["status_transition_valid"] = True
            suggestion["status_transition_id"] = transition["id"]

    # ------------------------------------------------------------------
    # Due date
    # ------------------------------------------------------------------
    def _compute_due_date_suggestion(
        self, current_due_date: Optional[str], update: ParsedUpdate, suggestion: dict[str, Any]
    ) -> None:
        if not self._sync_config.enable_due_date_sync:
            return
        if not update.requested_due_date:
            return

        suggestion["suggested_due_date"] = update.requested_due_date
        suggestion["due_date_update_required"] = (current_due_date or "") != update.requested_due_date
