"""Domain model for a single application user (project manager).

Deliberately separate from ``src/models/domain.py`` (shared Jira/Outlook
business objects) since this is specifically about user/account
management, credentials, and per-user configuration.
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, EmailStr, Field


class JiraProjectConfig(BaseModel):
    """One Jira project this user's scheduler monitors.

    Per the "no global default JQL" requirement, ``jql_query`` is the
    ONLY source of truth for what to search - there is no fallback
    pattern. If it's empty, :meth:`effective_jql` returns ``None`` and
    the caller (the reminder workflow) must skip this project and log a
    warning rather than substitute anything.
    """

    project_key: str
    jql_query: Optional[str] = None
    is_enabled: bool = True

    def effective_jql(self, today_iso: str) -> Optional[str]:
        """Resolve the JQL to run for this project, or ``None`` if none
        is configured (caller must skip + log a warning, never default)."""
        if not self.jql_query:
            return None
        return self.jql_query.format(project_key=self.project_key, today=today_iso)


class WeeklyScheduleEntry(BaseModel):
    """One (day, time) pair for the reminder-sending job, e.g. "saturday
    08:00". A user can have more than one of these (e.g. Saturday AND
    Tuesday)."""

    day: str  # full lowercase weekday name: monday..sunday
    time: str  # 24h "HH:MM"


class SchedulerSettings(BaseModel):
    """Per-user scheduler configuration."""

    reminder_schedule: list[WeeklyScheduleEntry] = Field(default_factory=list)
    # None means "not configured, or explicitly disabled via is_enabled=0" -
    # the scheduler must treat this as "do not poll", not silently default
    # to some interval. See src/storage/central_database.py.get_user_profile().
    reply_poll_interval_minutes: Optional[int] = None
    # IANA tz name (e.g. "Europe/Istanbul", "America/New_York") used to
    # interpret reminder_schedule day/time entries and the poll interval
    # cadence. Falls back to the user's own timezone if a job-level
    # override isn't set (see scheduler_jobs.timezone in schema.sql).
    timezone: str = "UTC"


class UserProfile(BaseModel):
    """A fully resolved user profile as loaded from ``app.db`` plus the
    decrypted Jira secret (only ever held in memory for the duration of
    a scheduled job - never re-serialized to disk in decrypted form).
    """

    user_id: int
    username: str
    jira_base_url: str
    jira_username: str
    jira_secret: str  # decrypted Jira password/API token - IN MEMORY ONLY
    outlook_account: str  # REQUIRED: which Outlook mailbox to send/monitor with
    report_recipient_email: EmailStr
    workspace_path: str
    timezone: str = "UTC"
    jira_projects: list[JiraProjectConfig] = Field(default_factory=list)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    is_active: bool = True

    def __repr__(self) -> str:  # pragma: no cover - defensive: never leak the secret
        return (
            f"UserProfile(username={self.username!r}, jira_base_url={self.jira_base_url!r}, "
            f"jira_username={self.jira_username!r}, jira_secret='***')"
        )
