"""Thin wrapper around the Jira REST API (Server / Data Center).

Covers what this project needs: JQL search, reading a single issue,
listing/executing transitions, updating the due date, and reading/adding
comments. No AI, no heuristics -- just the REST API.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import requests
from requests.auth import HTTPBasicAuth

from src.config_loader import Settings
from src.models.domain import JiraIssue

logger = logging.getLogger(__name__)


class JiraClientError(Exception):
    """Raised for any unrecoverable Jira communication failure."""


class JiraClient:
    """Minimal Jira REST client using JQL search plus a handful of
    single-issue operations needed for reply synchronization.

    Parameters
    ----------
    settings:
        Fully loaded application settings (injected, not read globally).
    session:
        Optional pre-built ``requests.Session`` (mainly for testing).
    base_url, username, api_token:
        Optional overrides. When omitted, the corresponding value from
        ``settings`` is used (the original, "env" auth-mode behaviour).
        Passing these explicitly is how the "interactive" and "api" auth
        modes (see ``src/auth/``) construct a client with credentials
        that were never written to ``.env``.
    """

    SEARCH_ENDPOINT = "/rest/api/2/search"
    MYSELF_ENDPOINT = "/rest/api/2/myself"
    ISSUE_ENDPOINT = "/rest/api/2/issue/{key}"
    TRANSITIONS_ENDPOINT = "/rest/api/2/issue/{key}/transitions"
    COMMENT_ENDPOINT = "/rest/api/2/issue/{key}/comment"

    def __init__(
        self,
        settings: Settings,
        session: requests.Session | None = None,
        base_url: Optional[str] = None,
        username: Optional[str] = None,
        api_token: Optional[str] = None,
    ) -> None:
        self._settings = settings
        self._base_url = (base_url or settings.jira_base_url).rstrip("/")
        self._username = username or settings.jira_username
        self._api_token = api_token or settings.jira_api_token

        self._session = session or requests.Session()
        self._session.auth = HTTPBasicAuth(self._username, self._api_token)
        self._session.headers.update({"Accept": "application/json"})

    # ------------------------------------------------------------------
    # Internal request helper
    # ------------------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        url = self._base_url + path
        kwargs.setdefault("timeout", self._settings.jira.request_timeout_seconds)
        kwargs.setdefault("verify", self._settings.jira.verify_ssl)

        try:
            response = self._session.request(method, url, **kwargs)
        except requests.exceptions.ConnectionError as exc:
            raise JiraClientError(f"Could not connect to Jira at {url}") from exc
        except requests.exceptions.Timeout as exc:
            raise JiraClientError("Jira request timed out") from exc

        if response.status_code == 401:
            raise JiraClientError("Jira authentication failed - check credentials")
        if response.status_code == 403:
            raise JiraClientError("Jira access forbidden - check permissions for this account")
        if not response.ok:
            raise JiraClientError(
                f"Jira request to {path} failed with HTTP {response.status_code}: "
                f"{response.text[:500]}"
            )
        return response

    # ------------------------------------------------------------------
    # Connection check (used by /login and interactive mode)
    # ------------------------------------------------------------------
    def test_connection(self) -> dict[str, Any]:
        """Verify the current credentials work by calling ``/myself``.

        Returns the parsed JSON of the current user on success. Never
        logs the password/token - only the resulting display name.
        """
        response = self._request("GET", self.MYSELF_ENDPOINT)
        try:
            payload = response.json()
        except ValueError as exc:
            raise JiraClientError("Jira /myself response was not valid JSON") from exc
        logger.info("Jira connection OK for user '%s'", payload.get("displayName", self._username))
        return payload

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------
    def search(self, jql: str, max_results: Optional[int] = None) -> list[JiraIssue]:
        """Run an arbitrary JQL query and return validated issues.

        This is the sole search entry point, used for each project's own
        explicit JQL (see ``JiraProjectConfig.effective_jql`` in
        ``src/users/models.py``) - there is no global default JQL; every
        monitored project must define its own.
        """
        logger.info("Querying Jira with JQL: %s", jql)

        params: dict[str, Any] = {
            "jql": jql,
            "fields": ",".join(self._settings.jira.fields),
            "maxResults": max_results or self._settings.jira.max_results,
        }

        response = self._request("GET", self.SEARCH_ENDPOINT, params=params)

        try:
            payload = response.json()
        except ValueError as exc:
            raise JiraClientError("Jira response was not valid JSON") from exc

        issues = payload.get("issues", [])
        logger.info("Jira returned %d issue(s)", len(issues))

        return [self._to_jira_issue(raw) for raw in issues if self._has_assignee(raw)]


    # ------------------------------------------------------------------
    # Single-issue read
    # ------------------------------------------------------------------
    def get_issue(self, jira_key: str) -> JiraIssue:
        """Fetch the latest state of a single issue directly from Jira."""
        path = self.ISSUE_ENDPOINT.format(key=jira_key)
        params = {"fields": ",".join(self._settings.jira.fields)}
        response = self._request("GET", path, params=params)

        try:
            raw_issue = response.json()
        except ValueError as exc:
            raise JiraClientError(f"Jira response for {jira_key} was not valid JSON") from exc

        return self._to_jira_issue(raw_issue)

    # ------------------------------------------------------------------
    # Transitions
    # ------------------------------------------------------------------
    def get_transitions(self, jira_key: str) -> list[dict[str, str]]:
        """Return the list of currently valid transitions for an issue.

        Each entry is ``{"id": ..., "name": ..., "to_status_name": ...}``.
        Only transitions Jira itself currently allows are returned, so
        callers never need to guess.
        """
        path = self.TRANSITIONS_ENDPOINT.format(key=jira_key)
        response = self._request("GET", path)

        try:
            payload = response.json()
        except ValueError as exc:
            raise JiraClientError(f"Jira transitions response for {jira_key} was not valid JSON") from exc

        transitions = []
        for t in payload.get("transitions", []):
            to_field = t.get("to") or {}
            transitions.append(
                {
                    "id": t.get("id"),
                    "name": t.get("name"),
                    "to_status_name": to_field.get("name"),
                }
            )
        return transitions

    def find_transition_to_status(
        self, jira_key: str, target_status_name: str
    ) -> Optional[dict[str, str]]:
        """Return the transition (if any) that leads to ``target_status_name``,
        or ``None`` if no such transition currently exists."""
        for transition in self.get_transitions(jira_key):
            if (transition.get("to_status_name") or "").lower() == target_status_name.lower():
                return transition
        return None

    def execute_transition(
        self, jira_key: str, transition_id: str, comment: Optional[str] = None
    ) -> None:
        """Execute a previously discovered transition by ID.

        Optionally attaches a comment as part of the same transition
        request (Jira supports this natively via the ``update`` block).
        """
        path = self.TRANSITIONS_ENDPOINT.format(key=jira_key)
        body: dict[str, Any] = {"transition": {"id": transition_id}}
        if comment:
            body["update"] = {"comment": [{"add": {"body": comment}}]}

        self._request("POST", path, json=body)
        logger.info("Executed transition %s on %s", transition_id, jira_key)

    # ------------------------------------------------------------------
    # Due date
    # ------------------------------------------------------------------
    def update_due_date(self, jira_key: str, due_date: str) -> None:
        """Set the Due Date field on an issue (``YYYY-MM-DD``)."""
        path = self.ISSUE_ENDPOINT.format(key=jira_key)
        body = {"fields": {"duedate": due_date}}
        self._request("PUT", path, json=body)
        logger.info("Updated due date on %s to %s", jira_key, due_date)

    # ------------------------------------------------------------------
    # Comments
    # ------------------------------------------------------------------
    def get_comments(self, jira_key: str) -> list[str]:
        """Return the plain-text body of every existing comment on an
        issue, used to keep comment-adding idempotent (never post the
        same comment twice)."""
        path = self.COMMENT_ENDPOINT.format(key=jira_key)
        response = self._request("GET", path)

        try:
            payload = response.json()
        except ValueError as exc:
            raise JiraClientError(f"Jira comments response for {jira_key} was not valid JSON") from exc

        return [c.get("body", "") for c in payload.get("comments", [])]

    def add_comment(self, jira_key: str, comment: str) -> None:
        """Add a comment to an issue. Callers are responsible for calling
        :meth:`get_comments` first and skipping this if an identical
        comment already exists (idempotency is a synchronization-layer
        concern, not a transport-layer one)."""
        path = self.COMMENT_ENDPOINT.format(key=jira_key)
        self._request("POST", path, json={"body": comment})
        logger.info("Added comment to %s", jira_key)

    # ------------------------------------------------------------------
    # Parsing helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _has_assignee(raw_issue: dict[str, Any]) -> bool:
        has_assignee = bool(raw_issue.get("fields", {}).get("assignee"))
        if not has_assignee:
            logger.warning(
                "Skipping issue %s: no assignee set", raw_issue.get("key", "UNKNOWN")
            )
        return has_assignee

    @staticmethod
    def _to_jira_issue(raw_issue: dict[str, Any]) -> JiraIssue:
        fields = raw_issue.get("fields", {})
        assignee = fields.get("assignee") or {}
        status = fields.get("status") or {}

        return JiraIssue(
            jira_key=raw_issue["key"],
            summary=fields.get("summary", ""),
            due_date=fields.get("duedate"),
            assignee_email=assignee.get("emailAddress", ""),
            assignee_display_name=assignee.get("displayName", assignee.get("name", "Unknown")),
            status=status.get("name", "Unknown"),
            resolution=(fields.get("resolution") or {}).get("name"),
        )
