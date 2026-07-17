"""Runs one user's reminder schedule and reply-polling interval on an
independent background thread.

Each user is fully independent: a slow or failing job for one user never
blocks or affects another user's schedule. All Jira-facing work happens
inside the job callbacks this class is given (``on_send_reminders`` /
``on_poll_replies``); this class itself only decides *when* to call
them, using ``src/scheduler/schedule_matcher.py`` for timezone-aware
weekday/time matching and poll-interval elapsed-time checks.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone as dt_timezone
from typing import Callable, Optional

from src.scheduler.schedule_matcher import InvalidTimezoneError, is_entry_due, is_poll_due, local_now
from src.users.models import UserProfile
from src.utils.user_logging import user_log_context
from src.workspace.user_workspace import UserWorkspace

logger = logging.getLogger(__name__)

DEFAULT_CHECK_INTERVAL_SECONDS = 30


class UserScheduler:
    """Background scheduler loop for a single user."""

    def __init__(
        self,
        profile: UserProfile,
        on_send_reminders: Callable[[], None],
        on_poll_replies: Callable[[], None],
        check_interval_seconds: int = DEFAULT_CHECK_INTERVAL_SECONDS,
        workspace: Optional[UserWorkspace] = None,
    ) -> None:
        self._profile = profile
        self._on_send_reminders = on_send_reminders
        self._on_poll_replies = on_poll_replies
        self._check_interval_seconds = check_interval_seconds
        self._workspace = workspace

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # Guards against re-triggering the same weekly entry more than
        # once within its tolerance window - keyed by entry index since a
        # user can have multiple weekday/time entries.
        self._last_reminder_trigger_date: dict[int, object] = {}
        self._last_poll_run_at: Optional[datetime] = None

    # ------------------------------------------------------------------
    # Lifecycle (service-ready: no console/service-framework dependency -
    # a future Windows Service wrapper's SvcDoRun/SvcStop can call
    # start()/stop() directly)
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return  # already started
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name=f"scheduler-{self._profile.username}"
        )
        self._thread.start()
        logger.info("Started scheduler thread for user '%s'", self._profile.username)

    def stop(self, join_timeout_seconds: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=join_timeout_seconds)
        self._thread = None
        logger.info("Stopped scheduler thread for user '%s'", self._profile.username)

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # Loop body
    # ------------------------------------------------------------------
    def _run_loop(self) -> None:
        if self._workspace is not None:
            with user_log_context(self._workspace):
                self._run_loop_body()
        else:
            self._run_loop_body()

    def _run_loop_body(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_and_run_due_jobs()
            except Exception:
                logger.exception("User '%s': scheduler check failed", self._profile.username)
            self._stop_event.wait(self._check_interval_seconds)

    def check_and_run_due_jobs(self, now_utc: Optional[datetime] = None) -> None:
        """Check both job types against the current time and run
        whichever are due. Public (not prefixed with ``_``) and accepts
        an explicit ``now_utc`` so tests can exercise it deterministically
        without waiting on real wall-clock time or starting a thread."""
        now = now_utc or datetime.now(dt_timezone.utc)
        self._check_reminder_schedule(now)
        self._check_poll_replies(now)

    def _check_reminder_schedule(self, now_utc: datetime) -> None:
        for index, entry in enumerate(self._profile.scheduler.reminder_schedule):
            last_triggered = self._last_reminder_trigger_date.get(index)
            try:
                due = is_entry_due(entry, self._profile.scheduler.timezone, now_utc, last_triggered)
            except InvalidTimezoneError:
                logger.error(
                    "User '%s': invalid timezone '%s' configured - reminder schedule cannot be evaluated",
                    self._profile.username, self._profile.scheduler.timezone,
                )
                return
            except ValueError:
                logger.error(
                    "User '%s': invalid schedule entry time '%s' - skipping this entry",
                    self._profile.username, entry.time,
                )
                continue

            if not due:
                continue

            self._last_reminder_trigger_date[index] = local_now(
                self._profile.scheduler.timezone, now_utc
            ).date()
            logger.info(
                "User '%s': reminder schedule entry (%s %s) is due - running send_reminders",
                self._profile.username, entry.day, entry.time,
            )
            try:
                self._on_send_reminders()
            except Exception:
                logger.exception("User '%s': send_reminders job raised an exception", self._profile.username)

    def _check_poll_replies(self, now_utc: datetime) -> None:
        interval = self._profile.scheduler.reply_poll_interval_minutes
        if not is_poll_due(interval, self._last_poll_run_at, now_utc):
            return

        self._last_poll_run_at = now_utc
        logger.info("User '%s': reply poll interval elapsed - running poll_replies", self._profile.username)
        try:
            self._on_poll_replies()
        except Exception:
            logger.exception("User '%s': poll_replies job raised an exception", self._profile.username)
