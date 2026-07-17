"""Per-user log isolation.

Each user's :class:`~src.scheduler.user_scheduler.UserScheduler` runs on
its own dedicated background thread. This module attaches a per-user
rotating file handler for the duration of that thread's work, so every
log record emitted while a user's jobs are running also lands in
``users/<username>/logs/app.log`` - isolated from every other user -
in addition to the shared service-level log.

How it works: the per-user handler's filter checks a thread-local
"current username" (set only while inside :func:`user_log_context`)
against its own username, directly at filter time. This works because
Python's standard logging handlers (``FileHandler``/``StreamHandler`` and
their rotating subclasses) process a record synchronously on the
emitting thread - there is no cross-thread queueing - so the thread-local
value observed by the filter always belongs to the thread that is
actually emitting the record. Because each user's scheduler thread is
fully dedicated to that one user, this cleanly isolates their log output
without needing every module to accept/use a per-user logger instance.

(An earlier version of this module tried to stamp a filter on the ROOT
Logger object, but Logger-level filters are only applied when a record
is processed by that same logger's own handle() call - they are NOT
applied to records propagating up from a child logger, which is how
every module's ``logging.getLogger(__name__)`` calls actually reach the
root logger's handlers. Filters must be attached to the HANDLER instead,
which is what this version does.)
"""
from __future__ import annotations

import logging
import logging.handlers
import threading
from contextlib import contextmanager
from typing import Iterator, Optional

from src.workspace.user_workspace import UserWorkspace

_thread_local = threading.local()


class _MatchUsernameFilter(logging.Filter):
    """Installed on a per-user handler. Only lets through records emitted
    by a thread whose thread-local "current username" matches this
    handler's username."""

    def __init__(self, username: str) -> None:
        super().__init__()
        self._username = username

    def filter(self, record: logging.LogRecord) -> bool:
        return getattr(_thread_local, "username", None) == self._username


@contextmanager
def user_log_context(
    workspace: UserWorkspace, max_bytes: int = 5_242_880, backup_count: int = 10
) -> Iterator[None]:
    """Attach a per-user rotating log handler for the duration of this
    context (intended to wrap an entire per-user scheduler thread's
    lifetime, not individual log calls).
    """
    previous_username: Optional[str] = getattr(_thread_local, "username", None)
    _thread_local.username = workspace.username

    handler = logging.handlers.RotatingFileHandler(
        filename=str(workspace.log_file_path),
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"))
    handler.addFilter(_MatchUsernameFilter(workspace.username))
    handler.setLevel(logging.DEBUG)

    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        yield
    finally:
        root_logger.removeHandler(handler)
        handler.close()
        _thread_local.username = previous_username
