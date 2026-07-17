"""Orchestrates one independent :class:`~src.scheduler.user_scheduler.UserScheduler`
per active user.

This is the top-level scheduling object the background service (or,
later, a Windows Service wrapper) starts and stops. It owns no
Jira/Outlook logic itself - it only wires each user's profile to their
own scheduler thread and the two per-user job bodies
(``UserReminderWorkflow`` / ``UserReplyPollingWorkflow``).
"""
from __future__ import annotations

import logging

from src.config_loader import Settings
from src.scheduler.user_scheduler import DEFAULT_CHECK_INTERVAL_SECONDS, UserScheduler
from src.storage.central_database import CentralDatabase
from src.workflows.reminder_workflow import UserReminderWorkflow
from src.workflows.reply_polling_workflow import UserReplyPollingWorkflow
from src.workspace.user_workspace import UserWorkspace

logger = logging.getLogger(__name__)


class MultiUserScheduler:
    """Starts/stops one background scheduler thread per active user."""

    def __init__(
        self,
        settings: Settings,
        database: CentralDatabase,
        check_interval_seconds: int = DEFAULT_CHECK_INTERVAL_SECONDS,
    ) -> None:
        self._settings = settings
        self._database = database
        self._check_interval_seconds = check_interval_seconds
        self._user_schedulers: dict[int, UserScheduler] = {}

    def start_all(self) -> None:
        """Start a scheduler thread for every currently active user."""
        user_ids = self._database.list_active_user_ids()
        logger.info("Starting schedulers for %d active user(s)", len(user_ids))
        for user_id in user_ids:
            self.start_user(user_id)

    def start_user(self, user_id: int) -> bool:
        """Start (or restart) the scheduler for a single user. Returns
        False if the user doesn't exist or is inactive."""
        if user_id in self._user_schedulers:
            self.stop_user(user_id)

        profile = self._database.get_user_profile(user_id)
        if profile is None:
            logger.warning("Cannot start scheduler: user_id=%d not found or inactive", user_id)
            return False

        def _run_send_reminders(p=profile) -> None:
            UserReminderWorkflow(self._settings, self._database, p).run()

        def _run_poll_replies(p=profile) -> None:
            UserReplyPollingWorkflow(self._settings, self._database, p).run()

        workspace = UserWorkspace(self._settings.project_root, profile.username)
        workspace.ensure_exists()

        scheduler = UserScheduler(
            profile=profile,
            on_send_reminders=_run_send_reminders,
            on_poll_replies=_run_poll_replies,
            check_interval_seconds=self._check_interval_seconds,
            workspace=workspace,
        )
        scheduler.start()
        self._user_schedulers[user_id] = scheduler
        return True

    def stop_user(self, user_id: int) -> None:
        scheduler = self._user_schedulers.pop(user_id, None)
        if scheduler is not None:
            scheduler.stop()

    def stop_all(self) -> None:
        for user_id in list(self._user_schedulers.keys()):
            self.stop_user(user_id)

    def is_user_running(self, user_id: int) -> bool:
        scheduler = self._user_schedulers.get(user_id)
        return scheduler is not None and scheduler.is_running

    @property
    def running_user_ids(self) -> list[int]:
        return list(self._user_schedulers.keys())
